"""WebODM's native macOS app: `WebODM.app` (Apple Silicon), run only by a Geoctl on macOS. What it shares with the
Windows app is in `native.py`.

Read from the app's own scripts (`paths.js`, `utils.js`, `nodeodm.js`, `main.js`) at 4.1.2, its first macOS release:
- The app never writes into its bundle, which is signed: its data is in `~/Library/Application Support/WebODM/data`, its
  logs in `~/Library/Logs/WebODM`, Python's bytecode in `~/Library/Caches/WebODM`. Geoctl must run WebODM's Python with
  the same environment: without it Python writes bytecode, and WebODM a `secret_key.py`, into the bundle, which breaks
  its signature.
- NodeODX runs from the same program as the app itself (Electron run as Node), so a process of `WebODM.app` is not
  always the app.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from geoctl import discover
from geoctl.backends.native import AppProcess, NativeBackend
from geoctl.output import GeoctlError, Refused

# The developer's Apple team, as in the signature of the 4.1.2 release (Developer ID Application: Piero Toffanin).
TEAM_ID = "A43476BK95"
# How long the app gets to quit by itself, then its last processes after being asked, before they are killed.
QUIT_TIMEOUT = 90
LAST_TIMEOUT = 15
REQUIREMENT = f'anchor apple generic and certificate leaf[subject.OU] = "{TEAM_ID}"'


class NativeMacBackend(NativeBackend):
    KIND = "macos-native"
    APP = "WebODM.app"
    ASSET = "WebODM.dmg"

    def set_paths(self) -> None:
        library = Path.home() / "Library"
        self.bundle = Path(self.install.webodm_dir)
        self.exe = self.bundle / discover.MACOS_EXE
        self.app = self.bundle / "Contents" / "Resources" / "app"
        self.data = library / "Application Support" / "WebODM" / "data"
        self.logs = library / "Logs" / "WebODM"
        self.cache = library / "Caches" / "WebODM"
        self.python_dir = self.app / "apps" / "python314"
        self.python = self.python_dir / "bin" / "python"
        self.kept_files = {"creds.json": self.data / ".creds.json"}  # Django's secret key is in it too

    def require_platform(self) -> None:
        if self.platform != "darwin":
            raise Refused(
                "macos_only",
                f"install {self.install.name} is WebODM's native macOS app: manage it with Geoctl run on that Mac",
            )

    def pg_tool(self, name: str) -> str:
        return str(self.app / "apps" / "pgsql18" / "bin" / name)

    def python_env(self) -> dict[str, str]:
        secret = str(self.creds().get("secret") or "")
        if not secret:  # WebODM would make its own and write it into the signed app
            raise GeoctlError(
                "no_creds", f"no secret in {self.data / '.creds.json'}: the app makes it at its first start"
            )
        odx = self.app / "apps" / "ODX" / "SuperBuild" / "install" / "bin"
        return {
            "PATH": f"{self.python_dir / 'bin'}:{odx}:/usr/bin:/bin:/usr/sbin:/sbin",
            "LANG": "en_US.UTF-8",
            "PYTHONNOUSERSITE": "1",
            "PYTHONPYCACHEPREFIX": str(self.cache / "pycache"),
            "WO_DATA_DIR": str(self.data),
            "WO_SECRET_KEY": secret,
        }

    async def main_process(self) -> AppProcess | None:
        done = await self.runner.run(discover.MACOS_PS, timeout=30)
        if not done.ok:
            raise GeoctlError("processes", f"cannot list the running processes: {done.stderr.strip()}")
        main = discover.macos_main(done.stdout, str(self.exe))
        return AppProcess(*main) if main else None

    async def signature(self, bundle: Path | None = None) -> str:
        """What is wrong with the app's signature; empty when it is whole and its developer's."""
        done = await self.runner.run(
            ["/usr/bin/codesign", "--verify", "--deep", "--strict", f"-R={REQUIREMENT}", str(bundle or self.bundle)],
            timeout=300,
        )
        if done.ok:
            return ""
        return "codesign did not answer in time" if done.timed_out else done.stderr.strip() or "codesign refused it"

    # --- start and stop ---------------------------------------------------------------------------------------------

    async def processes(self) -> list[int]:
        """The PIDs of everything that runs from inside the app: the app, its node, databases and Python."""
        done = await self.runner.run(discover.MACOS_COMM, timeout=30)
        if not done.ok:
            raise GeoctlError("processes", f"cannot list the running processes: {done.stderr.strip()}")
        found = []
        for line in done.stdout.splitlines():
            pid, _, program = line.strip().partition(" ")
            if pid.isdigit() and Path(program.strip()).is_relative_to(self.bundle):
                found.append(int(pid))
        return found

    async def launch(self) -> None:
        """Through `open`, so that the app is macOS's and not a child of the terminal. `open` passes its environment on
        to the app: VS Code's terminal may carry ELECTRON_RUN_AS_NODE, which would make the app start as plain Node."""
        left = await self.processes()
        if left:
            raise GeoctlError(
                "leftovers",
                f"processes of an earlier run are left (PIDs {', '.join(map(str, left))}): geoctl stop --force",
            )
        done = await self.runner.run(
            ["/usr/bin/env", "-u", "ELECTRON_RUN_AS_NODE", "/usr/bin/open", str(self.bundle)], timeout=60
        )
        if not done.ok:
            raise GeoctlError("start_failed", f"{self.APP} did not start: {done.stderr.strip()}")

    async def signal(self, name: str, pids: list[int]) -> None:
        if pids:  # one may be gone by now: what still runs is looked up again, not read from kill's answer
            await self.runner.run(["/bin/kill", f"-{name}", *map(str, pids)], timeout=10)

    async def end_app(self, main: AppProcess) -> str:
        """Asks the app to quit (SIGTERM: Electron runs its normal Quit, which stops the database), then makes sure."""
        self.say(f"asking {self.APP} to quit (PID {main.pid})")
        await self.signal("TERM", [main.pid])

        async def gone() -> bool:
            return await self.main_process() is None

        if not await self.wait_for(QUIT_TIMEOUT, gone):
            self.note(f"{self.APP} did not quit within {QUIT_TIMEOUT}s: ending it")
        await self.end_left()
        return "it could not be ended"

    async def end_left(self) -> None:
        """Ends what still runs from the app: the database cleanly first, then the rest, asked and then killed."""

        async def none_left() -> bool:
            return not await self.processes()

        if await self.wait_for(LAST_TIMEOUT, none_left):
            return
        if (self.data / "db" / "postmaster.pid").exists() and not (await self.pg_ctl("-m", "fast", "stop")).ok:
            self.note("pg_ctl stop failed: the app's next start clears the database's stale lock")
        for name in ("TERM", "KILL"):
            await self.signal(name, await self.processes())
            if await self.wait_for(LAST_TIMEOUT, none_left):
                return
        left = await self.processes()
        self.log_action("stop result=failed")
        raise GeoctlError("stop_failed", f"processes of {self.APP} still run (PIDs {', '.join(map(str, left))})")

    async def stop(self, force: bool = False) -> dict[str, Any]:
        self.require_installed()
        if await self.main_process() is None and (left := await self.processes()):
            if not force:
                raise Refused(
                    "leftovers",
                    f"the app does not run, but processes it left do (PIDs {', '.join(map(str, left))}) "
                    "and may still be working: end them with --force",
                )
            await self.end_left()
            self.log_action("stop result=ok leftovers")
            return {"stopped": True, "pid": None}
        return await super().stop(force)

    # --- not built yet ------------------------------------------------------------------------------------------------

    def _not_yet(self, what: str) -> GeoctlError:
        return GeoctlError("not_yet", f"{self.install.name} is a {self.KIND} install: Geoctl does not {what} it yet")

    async def upgrade(self, force: bool = False) -> dict[str, Any]:
        raise self._not_yet("upgrade")

    async def rollback(self, force: bool = False) -> dict[str, Any]:
        raise self._not_yet("roll back")
