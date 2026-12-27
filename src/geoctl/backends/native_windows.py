"""WebODM's native Windows install: `WebODM.exe`, run only by a Geoctl on Windows. What it shares with the
macOS app is in `native.py`.

It has no stop command: Quit runs `pg_ctl -m fast stop`, then ends the children. Geoctl does the same: Postgres stopped
cleanly with the bundled `pg_ctl`, then the app's process tree by its own PID. Its data is in its install folder.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from geoctl.backends.native import INSTALL_TIMEOUT, RELEASES_API, AppProcess, NativeBackend, app_mode
from geoctl.output import GeoctlError, Refused

__all__ = ["RELEASES_API", "NativeWindowsBackend", "app_mode"]

EXE = "WebODM.exe"
INSTALLER = "WebODM_Setup.exe"
# Inno Setup's own options (jrsoftware.org/ishelp, topic_setupcmdline): no wizard, no message boxes, no restart, no
# cancel, no opening prompt; its log to a file Geoctl names. Its exit code is 0 only when it ran to completion.
INSTALLER_OPTIONS = "/VERYSILENT /SUPPRESSMSGBOXES /NORESTART /NOCANCEL /SP-"
# Lists the app's processes as JSON; a fixed command with nothing of anyone's in it.
PROCESSES_PS = (
    "Get-CimInstance Win32_Process -Filter \"Name='WebODM.exe'\" | "
    "Select-Object ProcessId,ParentProcessId,CommandLine | ConvertTo-Json -Compress"
)


class NativeWindowsBackend(NativeBackend):
    KIND = "windows-native"
    APP = EXE
    ASSET = INSTALLER

    def set_paths(self) -> None:
        self.exe = Path(self.install.webodm_dir) / EXE
        self.app = Path(self.install.webodm_dir) / "resources" / "app"
        self.data = self.app / "data"
        self.logs = self.app / "logs"
        self.python_dir = self.app / "apps" / "python314"
        self.python = self.python_dir / "python.exe"
        self.kept_files = {
            "creds.json": self.data / ".creds.json",
            "secret_key.py": self.app / "apps" / "WebODM" / "webodm" / "secret_key.py",
        }

    def require_platform(self) -> None:
        if self.platform != "win32":
            raise Refused(
                "windows_only",
                f"install {self.install.name} is WebODM's native Windows app: manage it with Geoctl run on Windows",
            )

    def pg_tool(self, name: str) -> str:
        return str(self.app / "apps" / "pgsql18" / "bin" / f"{name}.exe")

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

    async def main_process(self) -> AppProcess | None:
        """The app's own process: Electron's helpers carry --type=..., the main one does not."""
        for p in await self.processes():
            command = p.get("CommandLine") or ""
            if "--type=" not in command:
                return AppProcess(p["ProcessId"], command)
        return None

    async def launch(self) -> None:
        if await self.runner.spawn([str(self.exe)], cwd=self.install.webodm_dir) is None:
            raise GeoctlError("start_failed", f"{EXE} did not start")

    async def end_app(self, main: AppProcess) -> str:
        if (self.data / "db" / "postmaster.pid").exists():
            self.say("stopping the database (pg_ctl -m fast stop), as the app's own Quit does")
            if not (await self.pg_ctl("-m", "fast", "stop")).ok:
                self.note("pg_ctl stop failed: the app's next start clears the database's stale lock")
        pid = str(main.pid)
        self.say(f"ending {EXE} and its children (PID {pid})")
        done = await self.runner.run(["taskkill.exe", "/PID", pid, "/T", "/F"], timeout=60)
        return done.stderr.strip()

    # --- upgrade, rollback ------------------------------------------------------------------------------------------

    async def run_installer(self, installer: Path, log: Path) -> None:
        self.say("Windows will now ask for administrator rights (a UAC prompt), for WebODM's installer")
        params = f'{INSTALLER_OPTIONS} /LOG="{log}" /DIR="{self.install.webodm_dir}"'
        done = await self.runner.run_as_admin(str(installer), params, timeout=INSTALL_TIMEOUT)
        if done.returncode != 0:
            why = done.stderr.strip() or f"Setup's exit code {done.returncode}"
            raise GeoctlError("installer", f"the installer did not complete ({why}); its log: {log}")

    async def get_ready(self, latest: dict[str, str]) -> Path | None:
        from geoctl.doctor import version_gt

        return await self.download_installer(latest) if version_gt(latest["version"], self.version()) else None

    async def put_in_place(self, ready: Path, dump: Path) -> None:
        await self.run_installer(ready, dump.with_suffix(".install.log"))

    async def previous(self, record: dict[str, Any]) -> Path:
        self.require_installed()
        return await self.download_installer(await self.release(f"v{record['from']}"))

    async def go_back(self, previous: Path, record: dict[str, Any]) -> None:
        await self.run_installer(previous, Path(record["dump"]).with_suffix(".rollback.log"))
        if await self.main_process() is not None:  # the installer may start the app at its end
            await self.stop(True)
