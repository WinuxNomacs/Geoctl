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
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, ClassVar

from geoctl import discover, net
from geoctl.backends.docker import BUSY_PY, Busy, HttpGet, _http_get
from geoctl.backends.docker_upgrade import DOWNLOAD_TIMEOUT, PLUGIN_INDEX, PLUGIN_PY, plugin_entry
from geoctl.config import Install
from geoctl.output import GeoctlError, Refused
from geoctl.runner import Completed, Runner

DESKTOP_PORT = 29800
HEADLESS_PORT = 8000
PG_PORT = "29543"
DB_NAME = "webodm_dev"
DB_USER = "postgres"
DUMP_GLOB = "webodm-*.dump"
DUMP_TIMEOUT = 3600
INSTALL_TIMEOUT = 3600
RELEASES_API = "https://api.github.com/repos/WebODM/WebODM/releases"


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

    async def upgrade(self, force: bool = False) -> dict[str, Any]:
        raise NotImplementedError

    async def rollback(self, force: bool = False) -> dict[str, Any]:
        raise NotImplementedError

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
        if not (await self.runner.run([self.pg_tool("pg_restore"), "--list", str(dump)], timeout=600)).ok:
            raise GeoctlError("unreadable", f"{dump} is not a readable dump")
        was_running = await self.main_process() is not None
        if was_running:
            await self.stop(force)
        self.say("starting the database alone")
        log = self.logs / "pgsql.log"
        if not (await self.pg_ctl("-o", f"-F -p {PG_PORT}", "-l", str(log), "-w", "start", timeout=300)).ok:
            raise GeoctlError("db_start", f"the database did not start: see {log}")
        try:
            self.say(f"restoring the database from {dump}")
            env = self.pg_env()
            psql = [self.pg_tool("psql"), "-d", "postgres", "-v", "ON_ERROR_STOP=1", "-q"]
            drop = await self.runner.run(
                [*psql, "-c", f"DROP DATABASE IF EXISTS {DB_NAME} WITH (FORCE)", "-c", f"CREATE DATABASE {DB_NAME}"],
                timeout=600,
                env=env,
            )
            loaded = (
                drop.ok
                and (
                    await self.runner.run(
                        [self.pg_tool("pg_restore"), "-d", DB_NAME, "--exit-on-error", str(dump)],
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
        newer = version_gt(latest["version"], have)
        webodm = {"status": "update" if newer else "up_to_date", "version": have, "latest": latest["version"]}
        return {"webodm": webodm, "updates": int(newer), "unknown": 0}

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
