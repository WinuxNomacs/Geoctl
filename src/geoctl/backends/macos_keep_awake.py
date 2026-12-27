"""Keeps a Mac awake while WebODM's native app processes, however the app was started.

macOS sleeps soon after the display turns off, in the middle of a task. A LaunchAgent (the user's own, no administrator
rights) runs `geoctl keep-awake run` every minute. With nothing to process it ends at once; with work it holds
`caffeinate -s` (valid on AC power only: on battery the Mac sleeps as usual), asks again each minute, and ends with the
work. Nobody watches it, so:
- `caffeinate -w` ends with this process, however that ends: the Mac is never kept awake by a helper that is gone.
- Every command has a deadline. When WebODM's database does not answer, a hold outlasts MAX_FAILURES - 1 failures.
- launchd starts the next run whatever this one ended with; `geoctl doctor` reads its last exit code.
- The log says only what changed, and a log that cannot be written stops nothing.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import plistlib
import sys
from collections.abc import Iterator
from datetime import datetime
from pathlib import Path
from typing import Any
from xml.parsers.expat import ExpatError

from geoctl import config
from geoctl.backends.database import DB_NAME
from geoctl.backends.native_macos import NativeMacBackend
from geoctl.output import GeoctlError

LABEL = "io.github.winuxnomacs.geoctl.keep-awake"
LAUNCHCTL = "/bin/launchctl"
NOT_LOADED = 113  # launchctl print's exit code for a service it does not know
INTERVAL = 60
QUERY_TIMEOUT = 10
MAX_FAILURES = 5
UNLOAD_TIMEOUT = 20
LOG_MAX = 1_000_000
# The same tasks as BUSY_PY's: queued (10) or running (20) at a node, or with an action pending. Asked of the database
# directly, since starting WebODM's Python every minute would cost far more.
WORK_SQL = "SELECT count(*) FROM app_task WHERE status IN (10, 20) OR pending_action IS NOT NULL"
# Folders of uv's cache, which `uvx` runs programs from: uv may empty them at any time.
UV_CACHE = {"archive-v0", "environments-v2", "builds-v0"}


class KeepAwake:
    def __init__(
        self,
        backend: NativeMacBackend,
        config_path: Path | None = None,
        *,
        python: str = sys.executable,
        uid: int | None = None,
        pid: int | None = None,
    ) -> None:
        self.b = backend
        self.config_path = config_path or config.default_path()
        self.python = python
        self.pid = pid or os.getpid()
        name = backend.install.name
        self.label = f"{LABEL}.{name}"
        self.domain = f"gui/{getattr(os, 'getuid', lambda: 0)() if uid is None else uid}"
        self.plist = Path.home() / "Library" / "LaunchAgents" / f"{self.label}.plist"
        folder = Path(backend.install.log_dir) if backend.install.log_dir else config.default_data_dir(name)
        self.log_file = folder / "keep-awake.log"

    # --- the helper itself --------------------------------------------------------------------------------------------

    async def run(self) -> dict[str, Any]:
        self.b.require_platform()
        with self.only_copy() as only:
            if not only:
                return {"held": False, "why": "another copy already runs"}
            try:
                return await self.hold_while_working()
            except GeoctlError as e:
                self.log(f"failed: {e.message}")
                raise

    async def hold_while_working(self) -> dict[str, Any]:
        awake: asyncio.Task[Any] | None = None
        failures = 0
        try:
            while True:
                try:
                    tasks = await self.work()
                    failures = 0
                except (GeoctlError, OSError) as e:
                    failures += 1
                    if awake is None or failures >= MAX_FAILURES:
                        raise GeoctlError("keep_awake", f"cannot tell whether WebODM is processing: {e}") from None
                else:
                    if not tasks:
                        if awake is None:
                            return {"held": False, "why": "nothing is processing"}
                        self.log("released: the work is done, or the app has quit")
                        return {"held": True, "why": "the work is done, or the app has quit"}
                if awake is None:
                    awake = self.caffeinate()
                    self.log("holding: WebODM is processing")
                elif awake.done():
                    awake = self.caffeinate()
                    self.log("holding: caffeinate had ended and was started again")
                await self.b.sleep(INTERVAL)
        finally:
            if awake is not None:
                awake.cancel()
                await asyncio.gather(awake, return_exceptions=True)

    def caffeinate(self) -> asyncio.Task[Any]:
        return asyncio.create_task(self.b.runner.run(["/usr/bin/caffeinate", "-s", "-w", str(self.pid)]))

    async def work(self) -> int:
        """How many tasks WebODM has queued or running; 0 when the app does not run."""
        self.b.require_installed()
        if await self.b.main_process() is None:
            return 0
        done = await self.b.runner.run(
            [self.b.pg_tool("psql"), "-XAtqw", "-d", DB_NAME, "-c", WORK_SQL],
            timeout=QUERY_TIMEOUT,
            env={**self.b.pg_env(), "PGCONNECT_TIMEOUT": "5"},
        )
        if done.timed_out:
            raise GeoctlError("keep_awake", "its database did not answer in time")
        answer = done.stdout.strip()
        if not done.ok or not answer.isdigit():
            said = done.stderr.strip().splitlines()
            raise GeoctlError("keep_awake", said[-1] if said else f"its database answered {answer!r}")
        return int(answer)

    @contextlib.contextmanager
    def only_copy(self) -> Iterator[bool]:
        """launchd runs one copy at a time; the lock, which ends with the process, covers one started by hand."""
        if sys.platform == "win32":
            yield True
            return
        import fcntl

        try:
            self.log_file.parent.mkdir(parents=True, exist_ok=True)
            lock = self.log_file.with_suffix(".lock").open("w")
        except OSError:  # a full or read-only disk: two holds do no harm, none would
            yield True
            return
        with lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                yield False
                return
            yield True

    # --- its log ------------------------------------------------------------------------------------------------------

    def events(self) -> list[tuple[str, str]]:
        """(time, what happened) from the log, oldest first."""
        try:
            lines = self.log_file.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            return []
        return [(stamp, event) for stamp, _, event in (line.partition(" ") for line in lines) if event]

    def log(self, event: str) -> None:
        """Only what changed: a run that fails every minute says so once."""
        event = " ".join(event.split())
        events = self.events()
        if events and events[-1][1] == event and not event.startswith("holding: WebODM"):
            return
        stamp = datetime.now().astimezone().isoformat(timespec="seconds")
        with contextlib.suppress(OSError):
            self.log_file.parent.mkdir(parents=True, exist_ok=True)
            if self.log_file.exists() and self.log_file.stat().st_size > LOG_MAX:
                kept = events[len(events) // 2 :]
                self.log_file.write_text("".join(f"{s} {e}\n" for s, e in kept), encoding="utf-8")
            with self.log_file.open("a", encoding="utf-8") as f:
                f.write(f"{stamp} {event}\n")

    def held_since(self) -> datetime | None:
        """When the hold of the copy that runs now began."""
        for stamp, event in reversed(self.events()):
            if event.startswith("holding: WebODM"):
                with contextlib.suppress(ValueError):
                    return datetime.fromisoformat(stamp)
            if event.startswith(("released", "failed")):
                break
        return None

    # --- the LaunchAgent ----------------------------------------------------------------------------------------------

    def agent(self) -> dict[str, Any]:
        return {
            "Label": self.label,
            "ProgramArguments": [
                *(self.python, "-m", "geoctl", "keep-awake", "run"),
                *("--install", self.b.install.name, "--config", str(self.config_path.absolute())),
            ],
            "StartInterval": INTERVAL,
        }

    async def loaded(self) -> dict[str, Any] | None:
        """What launchd says about the agent: its state, PID and last exit code; None when it is not loaded."""
        done = await self.b.runner.run([LAUNCHCTL, "print", f"{self.domain}/{self.label}"], timeout=30)
        if done.returncode == NOT_LOADED:
            return None
        if not done.ok:
            raise GeoctlError("launchctl", f"launchctl does not answer: {done.stderr.strip()}")
        said: dict[str, str] = {}
        for line in done.stdout.splitlines():
            key, found, value = line.partition(" = ")
            if found and key.startswith("\t") and not key.startswith("\t\t"):  # deeper lines are of its parts
                said[key.strip()] = value.strip()
        code = said.get("last exit code", "").split(":")[0]
        return {
            "pid": int(said["pid"]) if said.get("pid", "").isdigit() else None,
            "last_exit": int(code) if code.isdigit() else None,
        }

    async def status(self) -> dict[str, Any]:
        self.b.require_platform()
        s: dict[str, Any] = {
            "label": self.label,
            "plist": str(self.plist),
            "log": str(self.log_file),
            "installed": self.plist.is_file(),
            "loaded": False,
            "program": "",
            "program_exists": False,
            "pid": None,
            "last_exit": None,
            "held_since": None,
        }
        if s["installed"]:
            with contextlib.suppress(OSError, plistlib.InvalidFileException, ExpatError, LookupError, TypeError):
                s["program"] = str(plistlib.loads(self.plist.read_bytes())["ProgramArguments"][0])
                s["program_exists"] = Path(s["program"]).is_file()
        said = await self.loaded()
        if said is not None:
            s.update(said, loaded=True)
            if s["pid"] and (since := self.held_since()):
                s["held_since"] = since.isoformat()
        return s

    async def install(self) -> dict[str, Any]:
        self.b.require_installed()
        if UV_CACHE & set(Path(self.python).parts):
            self.b.note(
                "this Geoctl runs from uv's cache, which uv may empty: the helper then stops working. Install Geoctl "
                "(uv tool install, or a project's environment) and run this again from there"
            )
        await self.unload()
        self.plist.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.plist.with_suffix(".tmp")
        tmp.write_bytes(plistlib.dumps(self.agent()))
        tmp.replace(self.plist)
        # An agent switched off earlier with `launchctl disable` stays off, and does not load, until it is enabled.
        await self.b.runner.run([LAUNCHCTL, "enable", f"{self.domain}/{self.label}"], timeout=30)
        done = await self.b.runner.run([LAUNCHCTL, "bootstrap", self.domain, str(self.plist)], timeout=30)
        if not done.ok or await self.loaded() is None:
            self.plist.unlink(missing_ok=True)
            why = done.stderr.strip() or "launchctl does not list it"
            raise GeoctlError("keep_awake", f"macOS did not load the helper, so it is not installed: {why}")
        self.b.log_action("keep-awake install result=ok")
        return await self.status()

    async def uninstall(self) -> dict[str, Any]:
        self.b.require_platform()
        was = await self.unload() or self.plist.is_file()
        self.plist.unlink(missing_ok=True)
        if was:
            self.b.log_action("keep-awake uninstall result=ok")
        return {"uninstalled": was, "plist": str(self.plist)}

    async def unload(self) -> bool:
        """Stops the agent when it is loaded; launchd answers before it is gone, so this waits for it."""
        if await self.loaded() is None:
            return False
        done = await self.b.runner.run([LAUNCHCTL, "bootout", f"{self.domain}/{self.label}"], timeout=30)

        async def gone() -> bool:
            return await self.loaded() is None

        if not await self.b.wait_for(UNLOAD_TIMEOUT, gone):
            raise GeoctlError("launchctl", f"macOS did not unload the helper: {done.stderr.strip() or 'still loaded'}")
        return True
