"""WebODM's native Windows install: `WebODM.exe`, run only by a Geoctl on Windows. What it shares with the
macOS app is in `native.py`.

It has no stop command: Quit runs `pg_ctl -m fast stop`, then ends the children. Geoctl does the same: Postgres stopped
cleanly with the bundled `pg_ctl`, then the app's process tree by its own PID. Its data is in its install folder.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any

from geoctl import net
from geoctl.backends.native import RELEASES_API, AppProcess, NativeBackend, app_mode
from geoctl.output import GeoctlError, Refused

__all__ = ["RELEASES_API", "NativeWindowsBackend", "app_mode"]

EXE = "WebODM.exe"
INSTALLER = "WebODM_Setup.exe"
INSTALL_TIMEOUT = 3600
RECORD = "last-upgrade.json"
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

    def installers_dir(self) -> Path:
        return self.backup_dir() / "installers"

    async def download_installer(self, release: dict[str, str]) -> Path:
        """The release's installer, kept beside the backups (the last two versions), checked by its SHA-256."""
        folder = self.installers_dir()
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"WebODM_Setup-{release['version']}.exe"
        if not path.exists() or net.sha256_file(path) != release["sha256"]:
            self.say(f"downloading {release['url']}")
            data = await net.fetch_async(release["url"], INSTALL_TIMEOUT, self.fetch)
            if net.sha256(data) != release["sha256"]:
                raise GeoctlError("checksum", f"the downloaded {INSTALLER} does not match the release's SHA-256")
            part = path.with_suffix(".partial")
            part.write_bytes(data)
            part.replace(path)
        for old in sorted(folder.glob("WebODM_Setup-*.exe"), key=lambda p: p.stat().st_mtime)[:-2]:
            if old != path:
                old.unlink()
        return path

    async def run_installer(self, installer: Path, log: Path) -> None:
        self.say("Windows will now ask for administrator rights (a UAC prompt), for WebODM's installer")
        params = f'{INSTALLER_OPTIONS} /LOG="{log}" /DIR="{self.install.webodm_dir}"'
        done = await self.runner.run_as_admin(str(installer), params, timeout=INSTALL_TIMEOUT)
        if done.returncode != 0:
            why = done.stderr.strip() or f"Setup's exit code {done.returncode}"
            raise GeoctlError("installer", f"the installer did not complete ({why}); its log: {log}")

    def copy_db(self, dest: Path) -> None:
        """The database folder as it is with the app stopped (a consistent copy), for putting it back as a whole."""
        if dest.exists():
            shutil.rmtree(dest)
        shutil.copytree(self.data / "db", dest)
        shutil.copy2(self.data / ".creds.json", dest / "geoctl-creds.json")

    def put_back_db(self, copy: Path) -> None:
        db = self.data / "db"
        if db.exists():
            shutil.rmtree(db)
        shutil.copytree(copy, db, ignore=shutil.ignore_patterns("geoctl-creds.json"))
        shutil.copy2(copy / "geoctl-creds.json", self.data / ".creds.json")

    def db_fingerprint(self) -> list[tuple[str, int, int]]:
        """Each file of the stopped database folder: its path, size and time. An installer must change none."""
        db = self.data / "db"
        return sorted(
            (str(p.relative_to(db)), p.stat().st_size, p.stat().st_mtime_ns) for p in db.rglob("*") if p.is_file()
        )

    @property
    def record_path(self) -> Path:
        return Path(self.install.log_dir or self.backup_dir()) / RECORD

    async def upgrade(self, force: bool = False) -> dict[str, Any]:
        """A backup, a copy of the stopped database, the new installer, then a start (the app migrates)."""
        from geoctl.doctor import version_gt

        self.require_installed()
        if await self.main_process() is None:
            raise GeoctlError("not_running", "WebODM is not running: geoctl start first (the backup needs it)")
        await self.require_idle("upgrading", force)
        have = self.version()
        latest = await self.release()
        if not version_gt(latest["version"], have):
            self.say(f"WebODM {have} is the latest release")
            return {"from": have, "to": have, "changed": False}
        installer = await self.download_installer(latest)
        dump = Path((await self.backup())["file"])
        await self.stop(force)
        copy = dump.with_suffix(".db")
        self.say(f"copying the stopped database to {copy}")
        self.copy_db(copy)
        before = self.db_fingerprint()
        record = {"from": have, "to": latest["version"], "dump": str(dump), "db_copy": str(copy)}
        self.record_path.parent.mkdir(parents=True, exist_ok=True)
        self.record_path.write_text(json.dumps(record, indent=2), encoding="utf-8")
        try:
            await self.run_installer(installer, dump.with_suffix(".install.log"))
        except GeoctlError as e:
            self.log_action(f"upgrade result=failed step=installer from={have}")
            raise GeoctlError(
                e.code, f"{e.message}. The database copy is {copy}; geoctl rollback puts {have} back"
            ) from None
        if self.db_fingerprint() != before:
            self.note("the installer changed the database folder: putting back the copy taken before it ran")
            self.put_back_db(copy)
        try:
            await self.start(force)  # nothing to do when the installer started the app at its end
        except GeoctlError as e:
            self.log_action(f"upgrade result=failed step=start from={have} to={self.version()}")
            raise GeoctlError(e.code, f"{e.message}. geoctl rollback puts {have} back") from None
        self.log_action(f"upgrade result=ok from={have} to={self.version()}")
        return {"from": have, "to": self.version(), "changed": True, "backup": str(dump), "db_copy": str(copy)}

    async def rollback(self, force: bool = False) -> dict[str, Any]:
        """The previous release's installer (from GitHub, checked), then the database copy from before the upgrade."""
        self.require_installed()
        try:
            record: dict[str, Any] = json.loads(self.record_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            raise GeoctlError("no_upgrade", f"no upgrade to roll back ({self.record_path})") from None
        copy = Path(record["db_copy"])
        if not (copy / "PG_VERSION").exists():
            raise GeoctlError("no_copy", f"the database copy {copy} is gone: restore the dump {record['dump']} instead")
        installer = await self.download_installer(await self.release(f"v{record['from']}"))
        if await self.main_process() is not None:
            await self.stop(force)
        await self.run_installer(installer, Path(record["dump"]).with_suffix(".rollback.log"))
        if await self.main_process() is not None:
            await self.stop(True)
        self.say(f"putting back the database as it was before the upgrade, from {copy}")
        self.put_back_db(copy)
        await self.start(force)
        self.log_action(f"rollback result=ok to={record['from']}")
        return {"rolled_back_to": record["from"], "version": self.version()}
