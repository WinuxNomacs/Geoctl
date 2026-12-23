import json
from pathlib import Path
from typing import Any

import pytest

from geoctl.backends.native_windows import NativeWindowsBackend, app_mode
from geoctl.config import Install
from geoctl.output import GeoctlError, Refused
from geoctl.runner import Completed
from tests.engine import Clock
from tests.fakes import FakeRunner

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
        self.r = FakeRunner()
        self.clock = Clock()
        r = self.r
        r.on("powershell.exe", answer=self.ps)
        r.on("(spawn)", answer=self.spawn)
        r.on("taskkill.exe", answer=self.taskkill)
        r.on(str(self.app / "apps/pgsql18/bin/pg_ctl.exe"), answer=self.pg_ctl)
        r.on(str(self.app / "apps/pgsql18/bin/pg_dump.exe"), answer=self.pg_dump)
        r.on(str(self.app / "apps/pgsql18/bin/pg_restore.exe"), answer=self.pg_restore)
        r.on(str(self.app / "apps/pgsql18/bin/psql.exe"), answer=lambda c: Completed(c, 0 if self.db_up else 2))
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

    def pg_dump(self, cmd: tuple[str, ...]) -> Completed:
        assert self.r.envs[-1]["PGPASSWORD"] == PASSWORD
        if not self.db_up:
            return Completed(cmd, 1, "", "connection refused")
        out = self.r.files[-1][1]
        assert out is not None
        out.write_bytes(b"PGDMP fake")
        return Completed(cmd, 0)

    def pg_restore(self, cmd: tuple[str, ...]) -> Completed:
        ok = Path(cmd[-1]).read_bytes().startswith(b"PGDMP")
        if "--list" in cmd or not ok:
            return Completed(cmd, 0 if ok else 1)
        if self.pg_restore_fails or not self.db_up:
            return Completed(cmd, 1, "", "error")
        self.restored.append(f"{cmd[-1]} app={'up' if self.running else 'down'}")
        return Completed(cmd, 0)

    def python(self, cmd: tuple[str, ...]) -> Completed:
        # As on Windows: Django's banner, then the line, with CRLF line ends.
        out = f"23 objects imported automatically (use -v 2 for details).\r\n\r\nBUSY {self.busy}\r\n"
        return Completed(cmd, 0, out) if self.db_up else Completed(cmd, 1, "", "no database")

    def http(self, url: str, timeout: float, headers: dict[str, str] | None) -> tuple[int | None, str]:
        return (200, "") if self.running and self.web_answers and ":29800/" in url else (None, "refused")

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
    assert dump.read_bytes() == b"PGDMP fake" and dump.name.endswith("-4.1.0.dump")
    backups = app.root / "backups"
    assert json.loads((backups / "creds.json").read_text())["postgres"] == PASSWORD
    assert (backups / "secret_key.py").exists()
    assert not any(PASSWORD in " ".join(c) for c in app.r.calls)  # in the environment only


async def test_a_backup_needs_the_app_running(app: App) -> None:
    with pytest.raises(GeoctlError, match="not running"):
        await app.backend().backup()


async def test_a_restore_loads_the_dump_with_only_the_database_running_then_starts_the_app(app: App) -> None:
    app.start_app()
    b = app.backend()
    dump = Path((await b.backup())["file"])
    r = await b.restore(dump)
    assert app.restored == [f"{dump} app=down"] and r["started"] and app.running
    calls = app.r.calls
    last_stop = max(i for i, c in enumerate(calls) if c[0].endswith("pg_ctl.exe") and c[-1] == "stop")
    last_spawn = max(i for i, c in enumerate(calls) if c[0] == "(spawn)")
    assert last_stop < last_spawn  # the database alone is stopped before the app starts its own


async def test_a_failed_restore_leaves_webodm_stopped_and_says_how_to_retry(app: App) -> None:
    app.start_app()
    b = app.backend()
    dump = Path((await b.backup())["file"])
    app.pg_restore_fails = True
    with pytest.raises(GeoctlError, match="geoctl restore"):
        await b.restore(dump)
    assert app.running == [] and not app.db_up


async def test_the_native_app_is_managed_only_from_windows(app: App) -> None:
    b = app.backend(platform="linux")
    for action in (b.status, b.start, b.stop, b.backup):
        with pytest.raises(Refused, match="Geoctl run on Windows"):
            await action()
    assert app.r.calls == []
