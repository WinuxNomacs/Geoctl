"""WebODM's native desktop app (no Docker), whatever the OS: an Electron app that starts NodeODX, valkey, Postgres and
WebODM's own Python as its children. What differs between Windows and macOS (where files are, how processes are listed
and ended, how a version is put in place) is in `native_windows.py` and `native_macos.py`.

Read from the app's own scripts (`main.js`, `utils.js`, `pgsql.js`, `security.js`) at 4.1.0 and 4.1.2:
- Started without options it is a desktop window serving 127.0.0.1:29800 with no login; `--headless-mode` serves every
  address. Geoctl starts the desktop mode only (the maintainer's choice), and reads the mode a running app was given.
- Credentials are in `.creds.json` in its data folder (made at the first start); WebODM's `local_settings.py` reads them
  too, so WebODM's own Python finds the database by itself. Geoctl passes the database password to `pg_dump` and `psql`
  in their environment only, and never shows it.
- Postgres 18 listens on 127.0.0.1:29543; the database is `webodm_dev`.
"""

from __future__ import annotations

import asyncio
import json
import re
import shutil
import tempfile
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, ClassVar

from geoctl import discover, net
from geoctl.backends import database
from geoctl.backends.database import DB_NAME, DB_USER, DUMP_TIMEOUT
from geoctl.backends.docker import BUSY_PY, Busy, HttpGet, _http_get
from geoctl.backends.docker_upgrade import DOWNLOAD_TIMEOUT, PLUGIN_INDEX, PLUGIN_PY, plugin_entry, plugin_result
from geoctl.config import Install
from geoctl.output import GeoctlError, Refused
from geoctl.runner import Completed, Runner

DESKTOP_PORT = 29800
HEADLESS_PORT = 8000
PG_PORT = "29543"
INSTALL_TIMEOUT = 3600
RELEASES_API = "https://api.github.com/repos/WebODM/WebODM/releases"
RECORD = "last-upgrade.json"


class NotReplaced(GeoctlError):
    """Another version could not be put in place, and the one that was there still is, untouched."""


@dataclass(frozen=True)
class AppProcess:
    """The app's own (main) process."""

    pid: int
    command: str


def app_mode(command_line: str) -> tuple[str, int]:
    """(desktop|headless, web port) from the main process's command line, as main.js reads its options."""
    args = command_line.split()
    if "--headless-mode" not in args:
        return "desktop", DESKTOP_PORT
    m = re.search(r"--port\s+(\d+)", command_line)
    return "headless", int(m.group(1)) if m else HEADLESS_PORT


LOG_READ = 2_000_000  # bytes from a log's end: enough for any tail worth reading


class NativeBackend:
    KIND: ClassVar[str]
    APP: ClassVar[str]  # the app as this OS shows it
    ASSET: ClassVar[str]  # its download in a WebODM release
    # Set by each OS's class: the app's scripts, its data and logs, its program, its Python.
    app: Path
    data: Path
    logs: Path
    exe: Path
    python: Path
    # What goes with the dumps: the name it is kept under, and where the app has it.
    kept_files: dict[str, Path]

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
        self.set_paths()
        self.webodm = self.app / "apps" / "WebODM"

    # --- what each OS does its own way --------------------------------------------------------------------------------

    def set_paths(self) -> None:
        raise NotImplementedError

    def require_platform(self) -> None:
        raise NotImplementedError

    def pg_tool(self, name: str) -> str:
        """The path of one of the app's own Postgres programs."""
        raise NotImplementedError

    def python_env(self) -> dict[str, str]:
        """What main.js gives WebODM's Python (launchPythonEnv)."""
        raise NotImplementedError

    async def main_process(self) -> AppProcess | None:
        raise NotImplementedError

    async def launch(self) -> None:
        """Starts the app in its desktop mode, without waiting for WebODM."""
        raise NotImplementedError

    async def end_app(self, main: AppProcess) -> str:
        """Stops the database cleanly and ends the app and its children; what went wrong, if anything did."""
        raise NotImplementedError

    async def get_ready(self, latest: dict[str, str]) -> Path | None:
        """The latest release, downloaded and checked while WebODM still runs; None when it is what is installed."""
        raise NotImplementedError

    async def put_in_place(self, ready: Path, dump: Path) -> None:
        """What `get_ready` gave, in the place of the stopped app; `dump` names the logs."""
        raise NotImplementedError

    async def previous(self, record: dict[str, Any]) -> Path:
        """What puts back the version an upgrade replaced, checked, before anything is stopped."""
        raise NotImplementedError

    async def go_back(self, previous: Path, record: dict[str, Any]) -> None:
        raise NotImplementedError

    def discard(self) -> None:
        """Removes a version made ready, or taken out, that is not needed any more."""

    def same_version(self, latest: dict[str, str]) -> str:
        """`check`'s status when the latest release has the installed version's number."""
        return "up_to_date"

    # --- helpers --------------------------------------------------------------------------------------------------

    def note(self, warning: str) -> None:
        self.warnings.append(warning)
        if self._warn:
            self._warn(warning)

    def log_action(self, line: str) -> None:
        if not self.install.log_dir:
            return
        folder = Path(self.install.log_dir)
        stamp = datetime.now().astimezone().isoformat(timespec="seconds")
        try:
            folder.mkdir(parents=True, exist_ok=True)
            with (folder / "geoctl.log").open("a", encoding="utf-8") as f:
                f.write(f"{stamp} {line}\n")
        except OSError as e:
            self.note(f"could not write to {folder / 'geoctl.log'}: {e}")

    def read_log(self, name: str, tail: int) -> str:
        """The last lines of one of the app's own logs."""
        self.require_installed()
        there = {p.stem: p for p in sorted(self.logs.glob("*.log"))}
        if name not in there:
            raise GeoctlError("not_found", f"no log {name!r} in {self.logs} (there: {', '.join(there) or 'none'})")
        with there[name].open("rb") as f:
            size = f.seek(0, 2)
            f.seek(max(0, size - LOG_READ))
            lines = f.read().decode(errors="replace").splitlines()
        return "\n".join(lines[-tail:] if tail > 0 else [])

    def require_installed(self) -> None:
        self.require_platform()
        if not self.exe.is_file():
            raise GeoctlError("not_installed", f"no {self.APP} in {self.install.webodm_dir}")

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

    def creds(self) -> dict[str, Any]:
        try:
            creds: dict[str, Any] = json.loads((self.data / ".creds.json").read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            raise GeoctlError(
                "no_creds", f"cannot read {self.data / '.creds.json'} (made at the app's first start)"
            ) from None
        return creds

    def password(self) -> str:
        return str(self.creds().get("postgres", ""))

    def pg_env(self) -> dict[str, str]:
        return {"PGPASSWORD": self.password(), "PGPORT": PG_PORT, "PGHOST": "127.0.0.1", "PGUSER": DB_USER}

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
            [str(self.python), "manage.py", "shell", "-c", BUSY_PY],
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
        self.require_platform()
        s: dict[str, Any] = {
            "install": self.install.name,
            "kind": self.KIND,
            "webodm_dir": self.install.webodm_dir,
            "app": self.APP,
            "installed": self.exe.is_file(),
        }
        if not s["installed"]:
            return s
        s.update(version=self.version(), build=self.build())
        main = await self.main_process()
        s["running"] = main is not None
        if main is not None:
            mode, port = app_mode(main.command)
            s.update(pid=main.pid, mode=mode, port=port, url=self.url_for(port), answers=await self.answers(port))
            busy = await self.busy()
            s["processing"] = {"known": busy.known, "reasons": busy.reasons}
        return s

    # --- start and stop -------------------------------------------------------------------------------------------

    async def start(self, force: bool = False) -> dict[str, Any]:
        self.require_installed()
        main = await self.main_process()
        if main is not None:
            mode, port = app_mode(main.command)
            self.say(f"WebODM already runs ({mode} mode, {self.url_for(port)})")
            return {"started": False, "mode": mode, "url": self.url_for(port), "pid": main.pid}
        self.say(f"starting {self.APP} (its window opens; WebODM at {self.url_for(DESKTOP_PORT)})")
        await self.launch()
        self.say(f"waiting for {self.url_for(DESKTOP_PORT)} (up to {self.install.ready_timeout}s: it migrates first)")

        async def ready() -> bool:
            return await self.answers(DESKTOP_PORT)

        if not await self.wait_for(self.install.ready_timeout, ready):
            self.log_action("start result=not-ready")
            raise GeoctlError(
                "not_ready",
                f"WebODM did not answer within {self.install.ready_timeout}s: see {self.logs / 'app.log'}",
            )
        self.log_action("start mode=desktop result=ok")
        main = await self.main_process()
        return {
            "started": True,
            "mode": "desktop",
            "url": self.url_for(DESKTOP_PORT),
            "pid": main and main.pid,
        }

    async def pg_ctl(self, *args: str, timeout: float = 120) -> Completed:
        return await self.runner.run([self.pg_tool("pg_ctl"), "-D", str(self.data / "db"), *args], timeout=timeout)

    async def stop(self, force: bool = False) -> dict[str, Any]:
        self.require_installed()
        main = await self.main_process()
        if main is None:
            self.say("WebODM is not running")
            return {"stopped": False}
        await self.require_idle("stopping WebODM", force)
        why = await self.end_app(main)

        async def gone() -> bool:
            return await self.main_process() is None

        if not await self.wait_for(60, gone):
            self.log_action("stop result=failed")
            raise GeoctlError("stop_failed", f"{self.APP} (PID {main.pid}) still runs: {why}")
        self.log_action("stop result=ok")
        return {"stopped": True, "pid": main.pid}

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
        source = self.kept_files[name]
        kept = folder / name
        if source.exists() and (not kept.exists() or kept.read_bytes() != source.read_bytes()):
            tmp = folder / (name + ".tmp")
            tmp.unlink(missing_ok=True)
            tmp.touch(mode=0o600)
            tmp.write_bytes(source.read_bytes())
            tmp.replace(kept)

    async def backup(self) -> dict[str, Any]:
        self.require_installed()
        self.backup_dir()
        if await self.main_process() is None:
            raise GeoctlError("not_running", "WebODM is not running: geoctl start first (its database runs with it)")
        return await self.dump_database()

    @asynccontextmanager
    async def database_alone(self) -> AsyncIterator[None]:
        """Postgres by itself, with the app stopped."""
        self.say("starting the database alone")
        log = self.logs / "pgsql.log"
        if not (await self.pg_ctl("-o", f"-F -p {PG_PORT}", "-l", str(log), "-w", "start", timeout=300)).ok:
            raise GeoctlError("db_start", f"the database did not start: see {log}")
        try:
            yield
        finally:
            await self.pg_ctl("-m", "fast", "stop")

    async def dump_alone(self) -> dict[str, Any]:
        async with self.database_alone():
            return await self.dump_database()

    async def dump_database(self) -> dict[str, Any]:
        folder = self.backup_dir()
        database.require_writable(folder, "backup")
        name = f"webodm-{datetime.now().strftime('%Y%m%d-%H%M%S')}-{self.version() or 'unknown'}.dump"
        final, part = folder / name, folder / (name + ".partial")
        part.unlink(missing_ok=True)
        part.touch(mode=0o600)
        self.say(f"dumping the database to {final}")
        done = await self.runner.run(
            [self.pg_tool("pg_dump"), "-Fc", DB_NAME],
            timeout=DUMP_TIMEOUT,
            env=self.pg_env(),
            stdout_file=part,
        )
        if not done.ok or part.stat().st_size == 0:
            part.unlink(missing_ok=True)
            self.log_action("backup result=failed reason=pg_dump")
            raise GeoctlError("pg_dump", f"pg_dump failed; older dumps are kept: {done.stderr.strip()}")
        listed = await self.runner.run([self.pg_tool("pg_restore"), "--list", str(part)], timeout=DUMP_TIMEOUT)
        if not listed.ok:
            part.unlink(missing_ok=True)
            self.log_action("backup result=failed reason=unreadable")
            raise GeoctlError("unreadable", "the dump does not read back (pg_restore --list); older dumps are kept")
        part.replace(final)
        for kept in self.kept_files:
            try:
                self.keep(folder, kept)
            except OSError as e:
                self.note(f"could not copy {kept} to {folder}: {e}")
        deleted = []
        needed = database.recorded_dumps(self.record_path)  # a rollback needs it, and the database copy beside it
        for old in database.to_prune(folder, self.install.backup_keep, name, *needed):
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
        if not (await self.runner.run([self.pg_tool("pg_restore"), "--list", str(dump)], timeout=600)).ok:
            raise GeoctlError("unreadable", f"{dump} is not a readable dump")
        env = self.pg_env()
        base = [self.pg_tool("psql"), "-d", "postgres", "-v", "ON_ERROR_STOP=1", "-q"]

        async def psql(args: list[str]) -> Completed:
            return await self.runner.run([*base, *args], timeout=600, env=env)

        async def load(name: str) -> Completed:
            return await self.runner.run(
                [self.pg_tool("pg_restore"), "-d", name, "--exit-on-error", str(dump)], timeout=DUMP_TIMEOUT, env=env
            )

        was_running = await self.main_process() is not None
        if was_running:
            await self.stop(force)
        try:
            async with self.database_alone():
                self.say(f"restoring the database from {dump}")
                why = await database.replace_database(psql, load)
        except GeoctlError as e:
            why = e.message
        if why:
            self.log_action(f"restore result=failed file={dump}")
            if was_running:
                await self.start(force)
            raise GeoctlError(
                "restore_failed",
                f"the restore failed ({why}): the database is as it was"
                + (", and WebODM runs again" if was_running else ""),
            )
        self.log_action(f"restore result=ok file={dump}")
        if was_running:
            await self.start(force)
        return {"restored_from": str(dump), "started": was_running}

    def disk_free(self) -> tuple[int, int]:
        usage = shutil.disk_usage(self.data if self.data.exists() else self.install.webodm_dir)
        return usage.free, usage.total

    # --- releases -------------------------------------------------------------------------------------------------

    async def release(self, tag: str = "latest") -> dict[str, str]:
        """A WebODM release on GitHub with its download for this OS: version, URL, SHA-256."""
        url = f"{RELEASES_API}/latest" if tag == "latest" else f"{RELEASES_API}/tags/{tag}"
        try:
            doc = json.loads(await net.fetch_async(url, 60, self.fetch))
        except (GeoctlError, json.JSONDecodeError):
            raise GeoctlError("unreachable", f"could not read WebODM's release {tag} from GitHub") from None
        asset = next((a for a in doc.get("assets", []) if a.get("name") == self.ASSET), None)
        digest = str((asset or {}).get("digest") or "")
        if asset is None or not digest.startswith("sha256:"):
            raise GeoctlError(
                "no_installer", f"WebODM's release {doc.get('tag_name', tag)} has no checked {self.ASSET}"
            )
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
        status = "update" if version_gt(latest["version"], have) else "up_to_date"
        if latest["version"] == have:
            status = self.same_version(latest)
        webodm = {"status": status, "version": have, "latest": latest["version"]}
        if status in ("rebuilt", "unknown_build"):
            webodm["build"] = self.build()
        return {
            "webodm": webodm,
            "updates": int(status in ("update", "rebuilt")),
            "unknown": int(status == "unknown_build"),
        }

    def installers_dir(self) -> Path:
        return self.backup_dir() / "installers"

    async def download_installer(self, release: dict[str, str]) -> Path:
        """The release's download checked by its SHA-256, kept beside the backups (the last two versions)."""
        folder = self.installers_dir()
        folder.mkdir(parents=True, exist_ok=True)
        stem, ext = Path(self.ASSET).stem, Path(self.ASSET).suffix
        path = folder / f"{stem}-{release['version']}{ext}"
        if not path.exists() or net.sha256_file(path) != release["sha256"]:
            self.say(f"downloading {release['url']}")
            data = await net.fetch_async(release["url"], INSTALL_TIMEOUT, self.fetch)
            if net.sha256(data) != release["sha256"]:
                raise GeoctlError("checksum", f"the downloaded {self.ASSET} does not match the release's SHA-256")
            part = path.with_suffix(".partial")
            part.write_bytes(data)
            part.replace(path)
        for old in sorted(folder.glob(f"{stem}-*{ext}"), key=lambda p: p.stat().st_mtime)[:-2]:
            if old != path:
                old.unlink()
        return path

    # --- upgrade, rollback ------------------------------------------------------------------------------------------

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

    def write_record(self, record: dict[str, Any]) -> None:
        database.write_whole(self.record_path, json.dumps(record, indent=2))

    async def upgrade(self, force: bool = False) -> dict[str, Any]:
        """The new version made ready, a backup, a copy of the stopped database, the new version in place, then a start
        (the app migrates)."""
        self.require_installed()
        if await self.main_process() is None:
            raise GeoctlError("not_running", "WebODM is not running: geoctl start first (the backup needs it)")
        await self.require_idle("upgrading", force)
        have = self.version()
        latest = await self.release()
        try:
            ready = await self.get_ready(latest)
            if ready is None:
                self.say(f"WebODM {have} is the latest release")
                return {"from": have, "to": have, "changed": False}
            return await self.replace_with(ready, latest["version"], force)
        finally:
            self.discard()

    async def replace_with(self, ready: Path, version: str, force: bool) -> dict[str, Any]:
        have, build = self.version(), self.build()
        dump = Path((await self.backup())["file"])
        await self.stop(force)
        copy = dump.with_suffix(".db")
        self.say(f"copying the stopped database to {copy}")
        try:
            self.copy_db(copy)
            before = self.db_fingerprint()
            self.write_record(
                {"from": have, "from_build": build, "to": version, "dump": str(dump), "db_copy": str(copy)}
            )
        except OSError as e:
            shutil.rmtree(copy, ignore_errors=True)
            self.log_action(f"upgrade result=failed step=copy from={have}")
            await self.start(force)
            raise GeoctlError(
                "db_copy", f"could not copy the database ({e}): nothing was upgraded, and WebODM {have} runs again"
            ) from None
        try:
            await self.put_in_place(ready, dump)
        except NotReplaced as e:
            self.log_action(f"upgrade result=failed step=replace from={have}")
            await self.start(force)
            raise GeoctlError(e.code, f"{e.message}. Nothing was upgraded, and WebODM {have} runs again") from None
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
        self.log_action(f"upgrade result=ok from={have} build={build} to={self.version()} build={self.build()}")
        return {
            "from": have,
            "from_build": build,
            "to": self.version(),
            "to_build": self.build(),
            "changed": True,
            "backup": str(dump),
            "db_copy": str(copy),
        }

    async def make_stopped(self, force: bool) -> None:
        if await self.main_process() is not None:
            await self.stop(force)

    async def rollback(self, force: bool = False) -> dict[str, Any]:
        """The version from before the last upgrade, then the database copy taken before it, then a start."""
        self.require_platform()
        try:
            record: dict[str, Any] = json.loads(self.record_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            raise GeoctlError("no_upgrade", f"no upgrade to roll back ({self.record_path})") from None
        copy = Path(record["db_copy"])
        if not (copy / "PG_VERSION").exists():
            raise GeoctlError("no_copy", f"the database copy {copy} is gone: restore the dump {record['dump']} instead")
        previous = await self.previous(record)
        database.require_writable(self.record_path.parent, "log")
        before = str(record.get("before", ""))
        if await self.main_process() is not None:
            await self.require_idle("rolling back", force)
            before = await database.back_up_first(self.backup, force, self.say, self.note)
            await self.make_stopped(force)
        else:
            await self.make_stopped(force)
            if self.exe.is_file():  # else an upgrade was cut off between the two apps: nothing was done since
                # A rollback cut off before may have left the database half put back: then there is nothing to dump.
                go_on = force or bool(record.get("rolling_back"))
                now = await database.back_up_first(self.dump_alone, go_on, self.say, self.note)
                before = before or now
        self.write_record({**record, "rolling_back": True, "before": before})  # cut off now, a second run finishes it
        try:
            await self.go_back(previous, record)
        except NotReplaced as e:
            self.log_action("rollback result=failed step=replace")
            self.write_record(record)
            await self.start(force)
            raise GeoctlError(
                e.code, f"{e.message}. Nothing was rolled back, and WebODM {self.version()} runs again"
            ) from None
        self.say(f"putting back the database as it was before the upgrade, from {copy}")
        try:
            self.put_back_db(copy)
        except OSError as e:
            self.log_action("rollback result=failed step=database")
            raise GeoctlError(
                "db_copy", f"could not put back the database ({e}): WebODM is left stopped. Run geoctl rollback again"
            ) from None
        self.record_path.unlink()  # done: a second rollback would undo the work done since this one
        self.discard()
        await self.start(force)
        self.log_action(f"rollback result=ok to={record['from']}")
        return {
            "rolled_back_to": record["from"],
            "version": self.version(),
            "build": self.build(),
            "before": before,
        }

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
                [str(self.python), "manage.py", "shell", "-c", PLUGIN_PY],
                timeout=600,
                cwd=str(self.webodm),
                env=env,
            )
        info = plugin_result(done)
        if info["problem"]:
            self.note(f"plugin {info['name']} is in place, but {info['problem']}")
        result = "not-loaded" if info["problem"] else "ok"
        self.log_action(f"plugin {info['name']} result={result} upgraded={info['upgraded']}")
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
        # Never an id because a file of that name happens to be in the current folder.
        if zip_path.suffix.lower() == ".zip" or "/" in target or "\\" in target:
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
