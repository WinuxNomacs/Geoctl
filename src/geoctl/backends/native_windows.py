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
import tempfile
import time
from collections.abc import Awaitable, Callable
from datetime import datetime
from pathlib import Path
from typing import Any

from geoctl import discover, net
from geoctl.backends.docker import BUSY_PY, Busy, HttpGet, _http_get
from geoctl.backends.docker_upgrade import DOWNLOAD_TIMEOUT, PLUGIN_INDEX, PLUGIN_PY, plugin_entry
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
RELEASES_API = "https://api.github.com/repos/WebODM/WebODM/releases"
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
        platform: str | None = None,
        say: Callable[[str], None] | None = None,
        warn: Callable[[str], None] | None = None,
        fetch: net.Fetch = net.fetch,
    ) -> None:
        self.fetch = fetch
        self.install = install
        self.runner = runner
        self.http = http
        self.sleep = sleep
        self.clock = clock
        self.platform = platform or discover.HOST_PLATFORM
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
            shutil.rmtree(old.with_suffix(".db"), ignore_errors=True)  # an upgrade's database copy goes with its dump
            for log in (".install.log", ".rollback.log"):
                old.with_suffix(log).unlink(missing_ok=True)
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

    # --- check, upgrade, rollback ---------------------------------------------------------------------------------

    async def release(self, tag: str = "latest") -> dict[str, str]:
        """A WebODM release on GitHub with its Windows installer: version, URL, SHA-256."""
        url = f"{RELEASES_API}/latest" if tag == "latest" else f"{RELEASES_API}/tags/{tag}"
        try:
            doc = json.loads(await net.fetch_async(url, 60, self.fetch))
        except (GeoctlError, json.JSONDecodeError):
            raise GeoctlError("unreachable", f"could not read WebODM's release {tag} from GitHub") from None
        asset = next((a for a in doc.get("assets", []) if a.get("name") == INSTALLER), None)
        digest = str((asset or {}).get("digest") or "")
        if asset is None or not digest.startswith("sha256:"):
            raise GeoctlError("no_installer", f"WebODM's release {doc.get('tag_name', tag)} has no checked {INSTALLER}")
        return {
            "version": str(doc.get("tag_name", "")).lstrip("v"),
            "url": str(asset["browser_download_url"]),
            "sha256": digest.removeprefix("sha256:"),
        }

    async def check(self) -> dict[str, Any]:
        from geoctl.doctor import version_gt

        self.require_installed()
        have = self.version()
        try:
            latest = await self.release()
        except GeoctlError as e:
            return {"webodm": {"status": "unknown", "detail": e.message, "version": have}, "updates": 0, "unknown": 1}
        newer = version_gt(latest["version"], have)
        webodm = {"status": "update" if newer else "up_to_date", "version": have, "latest": latest["version"]}
        return {"webodm": webodm, "updates": int(newer), "unknown": 0}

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

    # --- plugins ----------------------------------------------------------------------------------------------------

    async def install_plugin_zip(self, zip_path: Path, sha256: str, plugin_id: str = "") -> dict[str, Any]:
        """WebODM's own Install Plugins steps (PLUGIN_PY), run by the app's Python on a copy of the zip it removes."""
        if net.sha256_file(zip_path) != sha256.lower():
            raise GeoctlError("checksum", f"{zip_path}'s SHA-256 does not match {sha256}")
        with tempfile.TemporaryDirectory() as tmp:
            copy = Path(tmp) / "plugin.zip"
            shutil.copyfile(zip_path, copy)
            env = {
                **self.python_env(),
                "GEOCTL_PLUGIN_ZIP": str(copy),
                "GEOCTL_SHA256": sha256.lower(),
                "GEOCTL_PLUGIN": plugin_id,
            }
            done = await self.runner.run(
                [str(self.python_dir / "python.exe"), "manage.py", "shell", "-c", PLUGIN_PY],
                timeout=600,
                cwd=str(self.webodm),
                env=env,
            )
        m = re.search(r"^GEOCTL-PLUGIN-OK (\{.*\})\r?$", done.stdout, re.M)
        if not m:
            why = (done.stderr.strip().splitlines() or ["the install failed"])[-1]
            raise GeoctlError("plugin_install", f"the plugin install failed: {why}")
        info: dict[str, Any] = json.loads(m.group(1))
        self.log_action(f"plugin {info['name']} result=ok upgraded={info['upgraded']}")
        return info

    async def plugin_install(self, target: str, sha256: str = "", force: bool = False) -> dict[str, Any]:
        """A plugin from WebODM's index (by id, its prebuilt zip: the app cannot build plugins) or from a zip file:
        a backup first, then the install, then a restart so its pages answer."""
        from geoctl.doctor import version_gt

        self.require_installed()
        if await self.main_process() is None:
            raise GeoctlError("not_running", "WebODM is not running: geoctl start first")
        await self.require_idle("installing a plugin (which restarts WebODM)", force)
        zip_path = Path(target)
        if zip_path.suffix.lower() == ".zip" or zip_path.exists():
            if not zip_path.is_file():
                raise GeoctlError("no_file", f"no file {zip_path}")
            sha = sha256 or net.sha256_file(zip_path)
            if not sha256:
                self.note(f"no --sha256 given: installing {zip_path.name} as it is (SHA-256 {sha})")
            entry = None
        else:
            try:
                index = json.loads(await net.fetch_async(PLUGIN_INDEX + "/index.json", 60, self.fetch))
            except (GeoctlError, json.JSONDecodeError):
                raise GeoctlError("unreachable", f"{PLUGIN_INDEX} does not answer") from None
            entry = plugin_entry(index if isinstance(index, dict) else {}, target, can_build=False)
            if entry is None:
                raise GeoctlError("not_found", f"no plugin {target!r} in WebODM's plugin index")
            if entry["min"] and version_gt(entry["min"], self.version()):
                raise Refused(
                    "needs_newer_webodm",
                    f"{target} {entry['version']} needs WebODM {entry['min']} (this one is {self.version()}): "
                    "geoctl upgrade first",
                )
            sha = entry["sha256"]
        backup = await self.backup()
        if entry is None:
            info = await self.install_plugin_zip(zip_path, sha)
        else:
            data = await net.fetch_async(entry["url"], DOWNLOAD_TIMEOUT, self.fetch)
            with tempfile.TemporaryDirectory() as tmp:
                downloaded = Path(tmp) / "plugin.zip"
                downloaded.write_bytes(data)
                info = await self.install_plugin_zip(downloaded, sha, target)
        self.say("restarting so the plugin's pages answer")
        await self.restart(force=True)
        return {**info, "backup": backup["file"]}
