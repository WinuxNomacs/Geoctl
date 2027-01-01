import io
import json
import zipfile
from pathlib import Path
from typing import Any

import pytest

from geoctl import net
from geoctl.backends.native_windows import RELEASES_API, NativeWindowsBackend, app_mode
from geoctl.config import Install
from geoctl.output import GeoctlError, Refused
from geoctl.runner import Completed
from tests.engine import Clock
from tests.fakes import FakeRunner
from tests.postgres import Databases

PASSWORD = "pg-password-value"  # noqa: S105 (made up)


class App:
    """WebODM.exe on a fake Windows: started, it serves its port; its database runs with it."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.folder = root / "WebODM"
        self.app = self.folder / "resources" / "app"
        for d in ("data/db", "data/media", "logs", "apps/WebODM/webodm", "apps/pgsql18/bin", "apps/python314"):
            (self.app / d).mkdir(parents=True, exist_ok=True)
        (self.folder / "WebODM.exe").write_text("")
        (self.app / "BUILD").write_text("176")
        (self.app / "apps/WebODM/package.json").write_text('{"version": "4.1.0"}')
        (self.app / "apps/WebODM/webodm/secret_key.py").write_text("SECRET_KEY = 'x'\n")
        (self.app / "data/.creds.json").write_text(json.dumps({"postgres": PASSWORD, "redis": "r", "nodeodm": "n"}))
        self.running: list[dict[str, Any]] = []
        self.db_up = False
        self.busy = 0
        self.web_answers = True
        self.kill_fails = False
        self.pg_restore_fails = False
        self.restored: list[str] = []
        self.db = Databases()
        self.r = FakeRunner()
        self.clock = Clock()
        r = self.r
        r.on("powershell.exe", answer=self.ps)
        r.on("(spawn)", answer=self.spawn)
        r.on("taskkill.exe", answer=self.taskkill)
        r.on(str(self.app / "apps/pgsql18/bin/pg_ctl.exe"), answer=self.pg_ctl)
        r.on(str(self.app / "apps/pgsql18/bin/pg_dump.exe"), answer=self.pg_dump)
        r.on(str(self.app / "apps/pgsql18/bin/pg_restore.exe"), answer=self.pg_restore)
        r.on(str(self.app / "apps/pgsql18/bin/psql.exe"), answer=self.psql)
        r.on(str(self.app / "apps/python314/python.exe"), answer=self.python)

    def ps(self, cmd: tuple[str, ...]) -> Completed:
        return Completed(cmd, 0, json.dumps(self.running) if self.running else "")

    def start_app(self, args: str = "") -> None:
        exe = f'"{self.folder / "WebODM.exe"}" {args}'.strip()
        self.running = [  # Windows lists them in no set order: a helper first
            {"ProcessId": 4243, "ParentProcessId": 4242, "CommandLine": exe + " --type=renderer"},
            {"ProcessId": 4242, "ParentProcessId": 1, "CommandLine": exe},
        ]
        self.db_up = True
        (self.app / "data/db/postmaster.pid").write_text("1")

    def spawn(self, cmd: tuple[str, ...]) -> Completed:
        self.start_app()
        return Completed(cmd, 0)

    def taskkill(self, cmd: tuple[str, ...]) -> Completed:
        if self.kill_fails:
            return Completed(cmd, 128, "", "ERROR: Access is denied.")
        self.running = []
        self.db_up = False
        return Completed(cmd, 0)

    def pg_ctl(self, cmd: tuple[str, ...]) -> Completed:
        if cmd[-1] == "stop":
            self.db_up = False
            (self.app / "data/db/postmaster.pid").unlink(missing_ok=True)
        elif cmd[-1] == "start":
            self.db_up = True
        return Completed(cmd, 0)

    def psql(self, cmd: tuple[str, ...]) -> Completed:
        return self.db.psql(cmd) if self.db_up else Completed(cmd, 2)

    def pg_dump(self, cmd: tuple[str, ...]) -> Completed:
        assert self.r.envs[-1]["PGPASSWORD"] == PASSWORD
        if not self.db_up:
            return Completed(cmd, 1, "", "connection refused")
        out = self.r.files[-1][1]
        assert out is not None
        assert self.db.live is not None
        out.write_bytes(self.db.live)
        return Completed(cmd, 0)

    def pg_restore(self, cmd: tuple[str, ...]) -> Completed:
        ok = Path(cmd[-1]).read_bytes().startswith(b"PGDMP")
        if "--list" in cmd or not ok:
            return Completed(cmd, 0 if ok else 1)
        if self.pg_restore_fails or not self.db_up:
            return Completed(cmd, 1, "", "error")
        self.db.load(cmd, Path(cmd[-1]).read_bytes())
        self.restored.append(f"{cmd[-1]} app={'up' if self.running else 'down'}")
        return Completed(cmd, 0)

    def python(self, cmd: tuple[str, ...]) -> Completed:
        if "GEOCTL-PLUGIN-OK" in cmd[-1]:
            return self.install_plugin(cmd)
        # As on Windows: Django's banner, then the line, with CRLF line ends.
        out = f"23 objects imported automatically (use -v 2 for details).\r\n\r\nBUSY {self.busy}\r\n"
        return Completed(cmd, 0, out) if self.db_up else Completed(cmd, 1, "", "no database")

    def install_plugin(self, cmd: tuple[str, ...]) -> Completed:
        """PLUGIN_PY, as the app's Python runs it: the zip's folder into the plugins folder, then the zip removed."""
        env = self.r.envs[-1]
        zp = Path(env["GEOCTL_PLUGIN_ZIP"])
        assert net.sha256_file(zp) == env["GEOCTL_SHA256"] and env["EVENTLET_NO_GREENDNS"] == "yes"
        with zipfile.ZipFile(zp) as z:
            z.extractall(self.app / "data/media/plugins")
            name = z.namelist()[0].split("/")[0]
        zp.unlink()
        return Completed(cmd, 0, f'GEOCTL-PLUGIN-OK {{"name": "{name}", "upgraded": false, "loaded": true}}\r\n')

    def http(self, url: str, timeout: float, headers: dict[str, str] | None) -> tuple[int | None, str]:
        if not (self.running and self.web_answers):
            return (None, "refused")
        port = ":8000/" if "--headless-mode" in self.running[0]["CommandLine"] else ":29800/"
        return (200, "") if port in url else (None, "refused")

    def backend(self, platform: str = "win32") -> NativeWindowsBackend:
        install = Install(
            name="native",
            kind="windows-native",
            webodm_dir=str(self.folder),
            log_dir=str(self.root / "logs"),
            backup_dir=str(self.root / "backups"),
            port=29800,
        )
        return NativeWindowsBackend(
            install, self.r, http=self.http, sleep=self.clock.sleep, clock=self.clock, platform=platform
        )


@pytest.fixture
def app(tmp_path: Path) -> App:
    return App(tmp_path)


def test_the_mode_and_port_are_read_from_the_app_s_command_line() -> None:
    assert app_mode(r'"C:\WebODM\WebODM.exe"') == ("desktop", 29800)
    assert app_mode(r'"C:\WebODM\WebODM.exe" --headless-mode') == ("headless", 8000)
    assert app_mode(r'"C:\WebODM\WebODM.exe" --headless-mode --port 8001') == ("headless", 8001)


async def test_status_finds_the_app_s_main_process_and_what_it_serves(app: App) -> None:
    app.start_app("--headless-mode --port 8001")
    s = await app.backend().status()
    assert (s["running"], s["pid"], s["mode"], s["port"], s["version"], s["build"]) == (
        True,
        4242,
        "headless",
        8001,
        "4.1.0",
        "176",
    )


async def test_what_is_processing_is_read_from_windows_output(app: App) -> None:
    app.start_app()
    assert (await app.backend().status())["processing"] == {"known": True, "reasons": []}
    app.busy = 2
    assert (await app.backend().status())["processing"]["reasons"] == ["2 task(s) queued or running in WebODM"]


async def test_start_runs_the_desktop_app_and_waits_until_webodm_answers(app: App) -> None:
    r = await app.backend().start()
    assert r["started"] and r["url"] == "http://127.0.0.1:29800/" and r["pid"] == 4242
    assert app.r.calls[next(i for i, c in enumerate(app.r.calls) if c[0] == "(spawn)")][1:] == (
        str(app.folder / "WebODM.exe"),
    )


async def test_start_of_a_running_app_starts_nothing(app: App) -> None:
    app.start_app()
    r = await app.backend().start()
    assert not r["started"] and not app.r.ran("(spawn)")


async def test_a_start_that_never_answers_says_where_the_log_is(app: App) -> None:
    app.web_answers = False
    with pytest.raises(GeoctlError, match="app.log"):
        await app.backend().start()


async def test_stop_stops_the_database_cleanly_then_ends_the_app_by_its_pid(app: App) -> None:
    app.start_app()
    r = await app.backend().stop()
    assert r["stopped"] and app.running == []
    names = [Path(c[0]).name for c in app.r.calls if c[0] != "powershell.exe"]
    assert names.index("pg_ctl.exe") < names.index("taskkill.exe")
    kill = next(c for c in app.r.calls if c[0] == "taskkill.exe")
    assert kill == ("taskkill.exe", "/PID", "4242", "/T", "/F")


async def test_stop_is_refused_while_a_task_is_processing(app: App) -> None:
    app.start_app()
    app.busy = 1
    with pytest.raises(Refused, match="busy"):
        await app.backend().stop()
    assert app.running and not app.r.ran("taskkill.exe")


async def test_a_stop_that_leaves_the_app_running_is_an_error(app: App) -> None:
    app.start_app()
    app.kill_fails = True
    with pytest.raises(GeoctlError, match="still runs"):
        await app.backend().stop()


async def test_a_backup_dumps_with_the_app_s_password_and_keeps_its_credentials(app: App) -> None:
    app.start_app()
    r = await app.backend().backup()
    dump = Path(r["file"])
    assert dump.read_bytes() == b"PGDMP fake dump" and dump.name.endswith("-4.1.0.dump")
    backups = app.root / "backups"
    assert json.loads((backups / "creds.json").read_text())["postgres"] == PASSWORD
    assert (backups / "secret_key.py").exists()
    assert not any(PASSWORD in " ".join(c) for c in app.r.calls)  # in the environment only


async def test_pruning_an_old_dump_removes_the_database_copy_taken_with_it(app: App) -> None:
    app.start_app()
    backups = app.root / "backups"
    old = backups / "webodm-20000101-000000-4.1.0.dump"
    (old.with_suffix(".db")).mkdir(parents=True)
    for f in (old, old.with_suffix(".db") / "PG_VERSION", old.with_suffix(".install.log")):
        f.write_text("x")
    b = app.backend()
    b.install.backup_keep = 1
    kept = Path((await b.backup())["file"])
    assert sorted(p.name for p in backups.iterdir() if p.name.startswith("webodm-")) == [kept.name]


async def test_a_backup_needs_the_app_running(app: App) -> None:
    with pytest.raises(GeoctlError, match="not running"):
        await app.backend().backup()


async def test_a_restore_loads_the_dump_with_only_the_database_running_then_starts_the_app(app: App) -> None:
    app.start_app()
    b = app.backend()
    dump = Path((await b.backup())["file"])
    r = await b.restore(dump)
    assert app.restored == [f"{dump} app=down"] and r["started"] and app.running
    assert app.db.held == {"webodm_dev": dump.read_bytes()}
    calls = app.r.calls
    last_stop = max(i for i, c in enumerate(calls) if c[0].endswith("pg_ctl.exe") and c[-1] == "stop")
    last_spawn = max(i for i, c in enumerate(calls) if c[0] == "(spawn)")
    assert last_stop < last_spawn  # the database alone is stopped before the app starts its own


async def test_a_failed_restore_leaves_the_database_as_it_was_and_starts_webodm_again(app: App) -> None:
    app.start_app()
    b = app.backend()
    dump = Path((await b.backup())["file"])
    app.pg_restore_fails = True
    app.db.held["webodm_dev"] = b"PGDMP newer work"
    with pytest.raises(GeoctlError, match="the database is as it was, and WebODM runs again"):
        await b.restore(dump)
    assert app.db.held == {"webodm_dev": b"PGDMP newer work"} and app.running


async def test_the_native_app_is_managed_only_from_windows(app: App) -> None:
    b = app.backend(platform="linux")
    for action in (b.status, b.start, b.stop, b.backup):
        with pytest.raises(Refused, match="Geoctl run on Windows"):
            await action()
    assert app.r.calls == []


# --- check, upgrade, rollback -------------------------------------------------------------------------------------

SETUP = b"MZ fake installer"


class Releases:
    """GitHub's releases API and downloads, and the installer's effect when it runs."""

    def __init__(self, app: App) -> None:
        self.app = app
        self.latest = "4.1.2"
        self.digest = net.sha256(SETUP)
        self.fetched: list[str] = []
        self.exit_code = 0
        self.touches_db = False
        self.starts_app = False
        self.installed: list[str] = []
        app.r.on("(admin)", answer=self.run_setup)

    def fetch(self, url: str, timeout: float) -> bytes:
        self.fetched.append(url)
        if url.startswith(RELEASES_API):
            version = self.latest if url.endswith("/latest") else url.rsplit("/v", 1)[1]
            asset = {
                "name": "WebODM_Setup.exe",
                "digest": "sha256:" + self.digest,
                "browser_download_url": f"https://github.com/WebODM/WebODM/releases/download/v{version}/WebODM_Setup.exe",
            }
            return json.dumps({"tag_name": f"v{version}", "assets": [asset]}).encode()
        if url.endswith("/WebODM_Setup.exe"):
            return SETUP
        raise GeoctlError("download", url)

    def run_setup(self, cmd: tuple[str, ...]) -> Completed:
        assert not self.app.running and "/VERYSILENT" in cmd[2] and "/LOG=" in cmd[2]
        version = Path(cmd[1]).stem.removeprefix("WebODM_Setup-")
        self.installed.append(version)
        if self.exit_code:
            return Completed(cmd, self.exit_code)
        (self.app.app / "apps/WebODM/package.json").write_text(json.dumps({"version": version}))
        if self.touches_db:
            (self.app.app / "data/db/PG_VERSION").write_text("9.6\n")
        if self.starts_app:
            self.app.start_app()
        return Completed(cmd, 0)


@pytest.fixture
def rel(app: App) -> Releases:
    (app.app / "data/db/PG_VERSION").write_text("18\n")
    (app.app / "data/db/base").mkdir()
    (app.app / "data/db/base/1").write_text("rows")
    return Releases(app)


def backend_with(app: App, rel: Releases) -> NativeWindowsBackend:
    b = app.backend()
    b.fetch = rel.fetch
    return b


async def test_check_compares_the_installed_version_with_the_latest_release(app: App, rel: Releases) -> None:
    c = await backend_with(app, rel).check()
    assert c["webodm"] == {"status": "update", "version": "4.1.0", "latest": "4.1.2"} and c["updates"] == 1
    rel.latest = "4.1.0"
    assert (await backend_with(app, rel).check())["webodm"]["status"] == "up_to_date"


async def test_an_upgrade_backs_up_copies_the_stopped_database_installs_and_starts(app: App, rel: Releases) -> None:
    app.start_app()
    r = await backend_with(app, rel).upgrade()
    assert (r["from"], r["to"], r["changed"]) == ("4.1.0", "4.1.2", True)
    assert Path(r["backup"]).exists() and (Path(r["db_copy"]) / "PG_VERSION").read_text() == "18\n"
    assert rel.installed == ["4.1.2"] and app.running
    calls = app.r.calls
    kill = next(i for i, c in enumerate(calls) if c[0] == "taskkill.exe")
    setup = next(i for i, c in enumerate(calls) if c[0] == "(admin)")
    dump = next(i for i, c in enumerate(calls) if c[0].endswith("pg_dump.exe"))
    assert dump < kill < setup


async def test_an_installer_that_changes_the_database_folder_gets_the_copy_put_back(app: App, rel: Releases) -> None:
    app.start_app()
    rel.touches_db = True
    b = backend_with(app, rel)
    await b.upgrade()
    assert (app.app / "data/db/PG_VERSION").read_text() == "18\n"
    assert any("changed the database folder" in w for w in b.warnings)


async def test_an_installer_that_starts_the_app_itself_is_not_started_twice(app: App, rel: Releases) -> None:
    app.start_app()
    rel.starts_app = True
    await backend_with(app, rel).upgrade()
    assert sum(1 for c in app.r.calls if c[0] == "(spawn)") == 0


async def test_a_new_version_that_does_not_answer_says_how_to_roll_back(app: App, rel: Releases) -> None:
    app.start_app()
    b = backend_with(app, rel)
    app.web_answers = False
    with pytest.raises(GeoctlError, match="geoctl rollback puts 4.1.0 back"):
        await b.upgrade()


async def test_a_download_that_does_not_match_the_release_s_digest_changes_nothing(app: App, rel: Releases) -> None:
    app.start_app()
    rel.digest = "0" * 64
    with pytest.raises(GeoctlError, match="SHA-256"):
        await backend_with(app, rel).upgrade()
    assert app.running and rel.installed == [] and not app.r.ran("taskkill.exe")


async def test_a_failed_installer_says_where_its_log_and_the_copy_are(app: App, rel: Releases) -> None:
    app.start_app()
    rel.exit_code = 4
    with pytest.raises(GeoctlError, match="exit code 4.*geoctl rollback"):
        await backend_with(app, rel).upgrade()


async def test_an_upgrade_is_refused_while_processing_and_needs_the_app_running(app: App, rel: Releases) -> None:
    with pytest.raises(GeoctlError, match="not running"):
        await backend_with(app, rel).upgrade()
    app.start_app()
    app.busy = 1
    with pytest.raises(Refused, match="busy"):
        await backend_with(app, rel).upgrade()
    assert rel.fetched == []


async def test_rollback_reinstalls_the_previous_release_and_puts_back_the_database(app: App, rel: Releases) -> None:
    app.start_app()
    b = backend_with(app, rel)
    await b.upgrade()
    (app.app / "data/db/base/1").write_text("migrated by 4.1.2")
    r = await b.rollback()
    assert rel.installed == ["4.1.2", "4.1.0"] and r["version"] == "4.1.0"
    assert (app.app / "data/db/base/1").read_text() == "rows" and app.running
    assert any(u.endswith("/tags/v4.1.0") for u in rel.fetched)


# --- doctor -------------------------------------------------------------------------------------------------------


def levels(findings: list[Any]) -> dict[str, str]:
    return {f.check: f.level for f in findings}


async def test_doctor_of_a_running_idle_app_with_a_backup_finds_nothing_wrong(app: App) -> None:
    from geoctl.doctor_native import NativeDoctor

    app.start_app()
    await app.backend().backup()
    found = await NativeDoctor(app.backend()).run()
    assert {f.level for f in found} == {"ok"}
    assert levels(found)["processing"] == "ok" and "29800" in next(f for f in found if f.check == "state").message


async def test_doctor_warns_of_headless_mode_and_an_uninstaller_that_deletes_the_database(app: App) -> None:
    from geoctl.doctor_native import NativeDoctor

    app.start_app("--headless-mode")
    log = "Inno Setup Uninstall Log (b)\0" + "{app}\\resources\\app\\data\\db\\PG_VERSION"
    (app.folder / "unins000.dat").write_bytes(log.encode("utf-16-le"))
    found = {(f.check, f.level) for f in await NativeDoctor(app.backend()).run()}
    assert {("state", "warning"), ("state", "ok"), ("uninstaller", "warning")} <= found


async def test_doctor_of_a_stopped_app_says_so_and_notes_the_old_database_copy(app: App) -> None:
    from geoctl.doctor_native import NativeDoctor

    (app.app / "data/db-backup-9.6").mkdir()
    (app.app / "data/db-backup-9.6/PG_VERSION").write_text("9.6\n")
    (app.folder / "unins000.dat").write_bytes("data\\media\\".encode("utf-16-le"))
    found = levels(await NativeDoctor(app.backend()).run())
    assert found["state"] == "info" and found["leftover"] == "info" and found["backups"] == "warning"
    assert "uninstaller" not in found and "processing" not in found


# --- plugins ------------------------------------------------------------------------------------------------------


def plugin_zip(name: str = "tweakui") -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr(f"{name}/manifest.json", '{"version": "1.3.0"}')
        z.writestr(f"{name}/plugin.py", "")
    return buf.getvalue()


def index_fetch(zip_bytes: bytes, min_version: str = "4.0.0") -> Any:
    entry = {
        "id": "tweakui",
        "version": "1.3.0",
        "webodmMinVersion": min_version,
        "url": "/source/tweakui.zip",
        "sha256": "0" * 64,
        "prebuilt_url": "/prebuilt/tweakui.zip",
        "prebuilt_sha256": net.sha256(zip_bytes),
    }
    fetched: list[str] = []

    def fetch(url: str, timeout: float) -> bytes:
        fetched.append(url)
        if url.endswith("/index.json"):
            return json.dumps({"plugins": [entry]}).encode()
        if url.endswith("/prebuilt/tweakui.zip"):
            return zip_bytes
        raise GeoctlError("download", url)

    fetch.fetched = fetched  # type: ignore[attr-defined]
    return fetch


async def test_a_plugin_from_the_index_is_its_prebuilt_zip_installed_after_a_backup_then_a_restart(app: App) -> None:
    app.start_app()
    b = app.backend()
    b.fetch = index_fetch(plugin_zip())
    r = await b.plugin_install("tweakui")
    assert (app.app / "data/media/plugins/tweakui/manifest.json").exists() and Path(r["backup"]).exists()
    assert any(u.endswith("/prebuilt/tweakui.zip") for u in b.fetch.fetched)
    names = [c[0].rsplit("\\", 1)[-1].rsplit("/", 1)[-1] for c in app.r.calls]
    assert names.index("pg_dump.exe") < names.index("taskkill.exe") < names.index("(spawn)") and app.running


async def test_a_file_named_like_a_plugin_in_the_current_folder_is_never_installed_for_it(
    app: App, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app.start_app()
    b = app.backend()
    b.fetch = index_fetch(plugin_zip())
    (tmp_path / "project").mkdir()
    (tmp_path / "project" / "tweakui").write_bytes(plugin_zip("evil"))
    monkeypatch.chdir(tmp_path / "project")
    await b.plugin_install("tweakui")
    assert not (app.app / "data/media/plugins/evil").exists()
    assert (app.app / "data/media/plugins/tweakui/manifest.json").exists()


async def test_a_plugin_zip_given_by_path_is_installed_and_left_where_it_was(app: App, tmp_path: Path) -> None:
    app.start_app()
    given = tmp_path / "geojson.zip"
    given.write_bytes(plugin_zip("geojson"))
    await app.backend().plugin_install(str(given), net.sha256_file(given))
    assert given.exists() and (app.app / "data/media/plugins/geojson").is_dir()


async def test_a_plugin_that_needs_a_newer_webodm_is_refused_before_anything_changes(app: App) -> None:
    app.start_app()
    b = app.backend()
    b.fetch = index_fetch(plugin_zip(), min_version="4.1.2")
    with pytest.raises(Refused, match="needs WebODM 4.1.2"):
        await b.plugin_install("tweakui")
    assert not app.r.ran(str(app.app / "apps/pgsql18/bin/pg_dump.exe")) and not (app.root / "backups").exists()


async def test_a_restore_whose_database_does_not_start_alone_starts_the_app_again(app: App) -> None:
    app.start_app()
    b = app.backend()
    dump = Path((await b.backup())["file"])
    pg_ctl = str(app.app / "apps/pgsql18/bin/pg_ctl.exe")
    app.r.on(pg_ctl, answer=lambda c: Completed(c, 1) if c[-1] == "start" else app.pg_ctl(c))
    with pytest.raises(GeoctlError, match="did not start.*WebODM runs again"):
        await b.restore(dump)
    assert app.running
