"""WebODM's native Windows install (no Docker): `WebODM.exe`, an Electron app that starts NodeODX, valkey, Postgres
and WebODM's own Python as its children, from the files of its install folder. Run only by a Geoctl on Windows.

Read from the app's own scripts (`resources/app/main.js`, `utils.js`, `pgsql.js`, `security.js`) at 4.1.0 and 4.1.2:
- Started without options it is a desktop window serving 127.0.0.1:29800 with no login; `--headless-mode` serves every
  address. Geoctl starts the desktop mode only (the maintainer's choice), and reads the mode a running app was given.
- It has no stop command: Quit runs `pg_ctl -m fast stop`, then ends the children. Geoctl does the same: Postgres
  stopped cleanly with the bundled `pg_ctl`, then the app's process tree by its own PID.
- Credentials are in `data/.creds.json` (made at the first start); WebODM's `local_settings.py` reads them too, so
  WebODM's own Python finds the database by itself. Geoctl passes the database password to `pg_dump` and `psql` in
  their environment only, and never shows it.
- Postgres 18 listens on 127.0.0.1:29543; the database is `webodm_dev`.
"""

from __future__ import annotations

import asyncio
import json
import re
import shutil
import sys
import time
from collections.abc import Awaitable, Callable
from datetime import datetime
from pathlib import Path
from typing import Any

from geoctl.backends.docker import BUSY_PY, Busy, HttpGet, _http_get
from geoctl.config import Install
from geoctl.output import GeoctlError, Refused
from geoctl.runner import Completed, Runner

EXE = "WebODM.exe"
DESKTOP_PORT = 29800
HEADLESS_PORT = 8000
PG_PORT = "29543"
DB_NAME = "webodm_dev"
DB_USER = "postgres"
DUMP_GLOB = "webodm-*.dump"
DUMP_TIMEOUT = 3600
# Lists the app's processes as JSON; a fixed command with nothing of anyone's in it.
PROCESSES_PS = (
    "Get-CimInstance Win32_Process -Filter \"Name='WebODM.exe'\" | "
    "Select-Object ProcessId,ParentProcessId,CommandLine | ConvertTo-Json -Compress"
)


def app_mode(command_line: str) -> tuple[str, int]:
    """(desktop|headless, web port) from the main process's command line, as main.js reads its options."""
    args = command_line.split()
    if "--headless-mode" not in args:
        return "desktop", DESKTOP_PORT
    m = re.search(r"--port\s+(\d+)", command_line)
    return "headless", int(m.group(1)) if m else HEADLESS_PORT


class NativeWindowsBackend:
    def __init__(
        self,
        install: Install,
        runner: Runner,
        *,
        http: HttpGet = _http_get,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        clock: Callable[[], float] = time.monotonic,
        platform: str = sys.platform,
        say: Callable[[str], None] | None = None,
        warn: Callable[[str], None] | None = None,
    ) -> None:
        self.install = install
        self.runner = runner
        self.http = http
        self.sleep = sleep
        self.clock = clock
        self.platform = platform
        self.say = say or (lambda line: None)
        self._warn = warn
        self.warnings: list[str] = []
        self.app = Path(install.webodm_dir) / "resources" / "app"
        self.data = self.app / "data"
        self.pg_bin = self.app / "apps" / "pgsql18" / "bin"
        self.python_dir = self.app / "apps" / "python314"
        self.webodm = self.app / "apps" / "WebODM"

    # --- helpers --------------------------------------------------------------------------------------------------

    def note(self, warning: str) -> None:
        self.warnings.append(warning)
        if self._warn:
            self._warn(warning)

    def log_action(self, line: str) -> None:
        if not self.install.log_dir:
            return
        folder = Path(self.install.log_dir)
        folder.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().astimezone().isoformat(timespec="seconds")
        with (folder / "geoctl.log").open("a", encoding="utf-8") as f:
            f.write(f"{stamp} {line}\n")

    def require_windows(self) -> None:
        if self.platform != "win32":
            raise Refused(
                "windows_only",
                f"install {self.install.name} is WebODM's native Windows app: manage it with Geoctl run on Windows",
            )

    def require_installed(self) -> None:
        self.require_windows()
        if not (Path(self.install.webodm_dir) / EXE).is_file():
            raise GeoctlError("not_installed", f"no {EXE} in {self.install.webodm_dir}")

    def version(self) -> str:
        try:
            doc = json.loads((self.webodm / "package.json").read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return ""
        return str(doc.get("version", ""))

    def build(self) -> str:
        try:
            return (self.app / "BUILD").read_text(encoding="utf-8").strip()
        except OSError:
            return ""

    def password(self) -> str:
        try:
            creds = json.loads((self.data / ".creds.json").read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            raise GeoctlError(
                "no_creds", f"cannot read {self.data / '.creds.json'} (made at the app's first start)"
            ) from None
        return str(creds.get("postgres", ""))

    def pg_env(self) -> dict[str, str]:
        return {"PGPASSWORD": self.password(), "PGPORT": PG_PORT, "PGHOST": "127.0.0.1", "PGUSER": DB_USER}

    def python_env(self) -> dict[str, str]:
        """What main.js gives WebODM's Python (launchPythonEnv)."""
        py = str(self.python_dir)
        return {
            "PATH": f"{py}\\Scripts;{py};",
            "PROJ_LIB": f"{py}\\Lib\\site-packages\\rasterio\\proj_data",
            "EVENTLET_NO_GREENDNS": "yes",
        }

    async def processes(self) -> list[dict[str, Any]]:
        done = await self.runner.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", PROCESSES_PS], timeout=30
        )
        if not done.ok:
            raise GeoctlError("processes", f"cannot list the running processes: {done.stderr.strip()}")
        text = done.stdout.strip()
        if not text:
            return []
        found = json.loads(text)
        return found if isinstance(found, list) else [found]

    async def main_process(self) -> dict[str, Any] | None:
        """The app's own process: Electron's helpers carry --type=..., the main one does not."""
        for p in await self.processes():
            if "--type=" not in (p.get("CommandLine") or ""):
                return p
        return None

    def url_for(self, port: int) -> str:
        return f"http://127.0.0.1:{port}/"

    async def answers(self, port: int) -> bool:
        code, _ = await asyncio.to_thread(self.http, self.url_for(port), 5, None)
        return code is not None and 200 <= code < 400

    async def wait_for(self, seconds: float, check: Callable[[], Awaitable[bool]]) -> bool:
        deadline = self.clock() + seconds
        while True:
            if await check():
                return True
            if self.clock() >= deadline:
                return False
            await self.sleep(self.install.poll_interval)

    # --- what runs and what is processed ----------------------------------------------------------------------------

    async def busy(self) -> Busy:
        busy = Busy(known=True)
        if await self.main_process() is None:
            return busy
        done = await self.runner.run(
            [str(self.python_dir / "python.exe"), "manage.py", "shell", "-c", BUSY_PY],
            timeout=120,
            cwd=str(self.webodm),
            env=self.python_env(),
        )
        m = re.search(r"^BUSY (\d+)\r?$", done.stdout, re.M) if done.ok else None
        if not m:
            busy.known = False
        elif int(m.group(1)):
            busy.reasons.append(f"{m.group(1)} task(s) queued or running in WebODM")
        return busy

    async def require_idle(self, what: str, force: bool) -> None:
        if force:
            return
        busy = await self.busy()
        if not busy.known:
            raise Refused(
                "busy_unknown", f"cannot tell whether WebODM is processing something; {what} anyway with --force"
            )
        if busy.reasons:
            raise Refused(
                "busy", f"WebODM is busy: {'; '.join(busy.reasons)}. {what} would interrupt it: wait, or use --force"
            )

    async def status(self) -> dict[str, Any]:
        self.require_windows()
        s: dict[str, Any] = {
            "install": self.install.name,
            "kind": "windows-native",
            "webodm_dir": self.install.webodm_dir,
            "installed": (Path(self.install.webodm_dir) / EXE).is_file(),
        }
        if not s["installed"]:
            return s
        s.update(version=self.version(), build=self.build())
        main = await self.main_process()
        s["running"] = main is not None
        if main is not None:
            mode, port = app_mode(main.get("CommandLine") or "")
            s.update(
                pid=main["ProcessId"], mode=mode, port=port, url=self.url_for(port), answers=await self.answers(port)
            )
            busy = await self.busy()
            s["processing"] = {"known": busy.known, "reasons": busy.reasons}
        return s

    # --- start and stop -------------------------------------------------------------------------------------------

    async def start(self, force: bool = False) -> dict[str, Any]:
        self.require_installed()
        main = await self.main_process()
        if main is not None:
            mode, port = app_mode(main.get("CommandLine") or "")
            self.say(f"WebODM already runs ({mode} mode, {self.url_for(port)})")
            return {"started": False, "mode": mode, "url": self.url_for(port), "pid": main["ProcessId"]}
        self.say(f"starting {EXE} (its window opens; WebODM at {self.url_for(DESKTOP_PORT)})")
        pid = await self.runner.spawn([str(Path(self.install.webodm_dir) / EXE)], cwd=self.install.webodm_dir)
        if pid is None:
            raise GeoctlError("start_failed", f"{EXE} did not start")
        self.say(f"waiting for {self.url_for(DESKTOP_PORT)} (up to {self.install.ready_timeout}s: it migrates first)")

        async def ready() -> bool:
            return await self.answers(DESKTOP_PORT)

        if not await self.wait_for(self.install.ready_timeout, ready):
            self.log_action("start result=not-ready")
            raise GeoctlError(
                "not_ready",
                f"WebODM did not answer within {self.install.ready_timeout}s: see {self.app / 'logs' / 'app.log'}",
            )
        self.log_action("start mode=desktop result=ok")
        main = await self.main_process()
        return {
            "started": True,
            "mode": "desktop",
            "url": self.url_for(DESKTOP_PORT),
            "pid": main and main["ProcessId"],
        }

    async def pg_ctl(self, *args: str, timeout: float = 120) -> Completed:
        return await self.runner.run(
            [str(self.pg_bin / "pg_ctl.exe"), "-D", str(self.data / "db"), *args], timeout=timeout
        )

    async def stop(self, force: bool = False) -> dict[str, Any]:
        self.require_installed()
        main = await self.main_process()
        if main is None:
            self.say("WebODM is not running")
            return {"stopped": False}
        await self.require_idle("stopping WebODM", force)
        if (self.data / "db" / "postmaster.pid").exists():
            self.say("stopping the database (pg_ctl -m fast stop), as the app's own Quit does")
            if not (await self.pg_ctl("-m", "fast", "stop")).ok:
                self.note("pg_ctl stop failed: the app's next start clears the database's stale lock")
        pid = str(main["ProcessId"])
        self.say(f"ending {EXE} and its children (PID {pid})")
        done = await self.runner.run(["taskkill.exe", "/PID", pid, "/T", "/F"], timeout=60)

        async def gone() -> bool:
            return await self.main_process() is None

        if not await self.wait_for(60, gone):
            self.log_action("stop result=failed")
            raise GeoctlError("stop_failed", f"{EXE} (PID {pid}) still runs: {done.stderr.strip()}")
        self.log_action("stop result=ok")
        return {"stopped": True, "pid": main["ProcessId"]}

    async def restart(self, force: bool = False) -> dict[str, Any]:
        await self.stop(force)
        return await self.start(force)

    # --- backups --------------------------------------------------------------------------------------------------

    def backup_dir(self) -> Path:
        if not self.install.backup_dir:
            raise GeoctlError("no_backup_dir", f"install {self.install.name} has no backup_dir in the settings")
        return Path(self.install.backup_dir)

    def keep(self, folder: Path, name: str) -> None:
        """A copy of an app file the database needs (credentials, the secret key), next to the dumps, owner-only."""
        source = self.data / ".creds.json" if name == "creds.json" else self.webodm / "webodm" / "secret_key.py"
        kept = folder / name
        if source.exists() and (not kept.exists() or kept.read_bytes() != source.read_bytes()):
            tmp = folder / (name + ".tmp")
            tmp.unlink(missing_ok=True)
            tmp.touch(mode=0o600)
            tmp.write_bytes(source.read_bytes())
            tmp.replace(kept)

    async def backup(self) -> dict[str, Any]:
        self.require_installed()
        folder = self.backup_dir()
        if await self.main_process() is None:
            raise GeoctlError("not_running", "WebODM is not running: geoctl start first (its database runs with it)")
        folder.mkdir(parents=True, exist_ok=True)
        name = f"webodm-{datetime.now().strftime('%Y%m%d-%H%M%S')}-{self.version() or 'unknown'}.dump"
        final, part = folder / name, folder / (name + ".partial")
        part.unlink(missing_ok=True)
        part.touch(mode=0o600)
        self.say(f"dumping the database to {final}")
        done = await self.runner.run(
            [str(self.pg_bin / "pg_dump.exe"), "-Fc", DB_NAME],
            timeout=DUMP_TIMEOUT,
            env=self.pg_env(),
            stdout_file=part,
        )
        if not done.ok or part.stat().st_size == 0:
            part.unlink(missing_ok=True)
            self.log_action("backup result=failed reason=pg_dump")
            raise GeoctlError("pg_dump", f"pg_dump failed; older dumps are kept: {done.stderr.strip()}")
        listed = await self.runner.run([str(self.pg_bin / "pg_restore.exe"), "--list", str(part)], timeout=DUMP_TIMEOUT)
        if not listed.ok:
            part.unlink(missing_ok=True)
            self.log_action("backup result=failed reason=unreadable")
            raise GeoctlError("unreadable", "the dump does not read back (pg_restore --list); older dumps are kept")
        part.replace(final)
        for kept in ("creds.json", "secret_key.py"):
            try:
                self.keep(folder, kept)
            except OSError as e:
                self.note(f"could not copy {kept} to {folder}: {e}")
        existing = sorted(folder.glob(DUMP_GLOB))
        deleted = []
        for old in existing[: max(0, len(existing) - self.install.backup_keep)]:
            old.unlink()
            deleted.append(old.name)
        self.log_action(f"backup result=ok file={final}")
        return {"file": str(final), "bytes": final.stat().st_size, "deleted": deleted}

    async def restore(self, dump: Path, force: bool = False) -> dict[str, Any]:
        """The app stopped, Postgres alone started with the bundled pg_ctl, the dump loaded, then the app started."""
        self.require_installed()
        if not dump.is_file():
            raise GeoctlError("no_file", f"no file {dump}")
        if not (await self.runner.run([str(self.pg_bin / "pg_restore.exe"), "--list", str(dump)], timeout=600)).ok:
            raise GeoctlError("unreadable", f"{dump} is not a readable dump")
        was_running = await self.main_process() is not None
        if was_running:
            await self.stop(force)
        self.say("starting the database alone")
        log = self.app / "logs" / "pgsql.log"
        if not (await self.pg_ctl("-o", f"-F -p {PG_PORT}", "-l", str(log), "-w", "start", timeout=300)).ok:
            raise GeoctlError("db_start", f"the database did not start: see {log}")
        try:
            self.say(f"restoring the database from {dump}")
            env = self.pg_env()
            psql = [str(self.pg_bin / "psql.exe"), "-d", "postgres", "-v", "ON_ERROR_STOP=1", "-q"]
            drop = await self.runner.run(
                [*psql, "-c", f"DROP DATABASE IF EXISTS {DB_NAME} WITH (FORCE)", "-c", f"CREATE DATABASE {DB_NAME}"],
                timeout=600,
                env=env,
            )
            loaded = (
                drop.ok
                and (
                    await self.runner.run(
                        [str(self.pg_bin / "pg_restore.exe"), "-d", DB_NAME, "--exit-on-error", str(dump)],
                        timeout=DUMP_TIMEOUT,
                        env=env,
                    )
                ).ok
            )
        finally:
            await self.pg_ctl("-m", "fast", "stop")
        if not loaded:
            self.log_action(f"restore result=failed file={dump}")
            raise GeoctlError("restore_failed", f"the restore failed; WebODM is left stopped: geoctl restore {dump}")
        self.log_action(f"restore result=ok file={dump}")
        if was_running:
            await self.start(force)
        return {"restored_from": str(dump), "started": was_running}

    def disk_free(self) -> tuple[int, int]:
        usage = shutil.disk_usage(self.data if self.data.exists() else self.install.webodm_dir)
        return usage.free, usage.total
