import json
import plistlib
from pathlib import Path

import pytest

from geoctl import adopt, cli, config, discover, net
from geoctl.backends.docker_upgrade import PLUGIN_PY, plugin_result
from geoctl.backends.native_macos import TEAM_ID, NativeMacBackend
from geoctl.config import Install
from geoctl.doctor_native import NativeDoctor
from geoctl.output import GeoctlError, Refused
from geoctl.runner import Completed
from tests.engine import Clock
from tests.fakes import FakeRunner

SECRET = "django-secret-value"  # noqa: S105 (made up)
PASSWORD = "pg-password-value"  # noqa: S105 (made up)


def make_bundle(
    folder: Path,
    name: str = "WebODM.app",
    bundle_id: str = "org.webodm.desktop",
    version: str = "4.1.2",
    build: str = "185",
) -> Path:
    bundle = folder / name
    app = bundle / "Contents/Resources/app"
    (app / "apps/WebODM").mkdir(parents=True)
    (bundle / "Contents/MacOS").mkdir()
    (bundle / "Contents/MacOS/WebODM").write_text("")
    (app / "BUILD").write_text(build)
    (app / "apps/WebODM/package.json").write_text(json.dumps({"version": version}))
    info = {"CFBundleIdentifier": bundle_id, "CFBundleShortVersionString": version, "CFBundleVersion": build}
    (bundle / "Contents/Info.plist").write_bytes(plistlib.dumps(info))
    return bundle


class MacApp:
    """WebODM.app on a fake Mac, under a home of its own."""

    def __init__(self, home: Path) -> None:
        self.home = home
        (home / "Applications").mkdir()
        self.bundle = make_bundle(home / "Applications")
        self.exe = str(self.bundle / "Contents/MacOS/WebODM")
        self.data = home / "Library/Application Support/WebODM/data"
        self.data.mkdir(parents=True)
        self.write_creds({"postgres": PASSWORD, "redis": "r", "nodeodm": "n", "secret": SECRET})
        self.app = self.bundle / "Contents/Resources/app"
        self.procs: dict[int, tuple[str, str]] = {}  # PID: its program, its arguments
        self.busy = 0
        self.quits = True  # the app quits when asked
        self.outlive: dict[int, str] = {}  # PIDs that outlive the app, and the signal that ends them ("" for none)
        self.clock = Clock()
        self.r = FakeRunner()
        self.r.on("/bin/ps", answer=self.ps)
        self.r.on("/bin/kill", answer=self.kill)
        self.r.on("/usr/bin/env", answer=self.open)
        self.r.on(str(self.app / "apps/pgsql18/bin/pg_ctl"), answer=self.pg_ctl)
        self.r.on(
            str(self.bundle / "Contents/Resources/app/apps/python314/bin/python"),
            answer=lambda c: Completed(c, 0, f"BUSY {self.busy}\n"),
        )
        self.r.on("/usr/bin/codesign")
        self.r.on("/bin/launchctl", "print", returncode=113)  # no keep-awake helper
        self.r.on("/usr/bin/tmutil", stdout="tmutil: No destinations configured.\n")

    def write_creds(self, creds: dict[str, str]) -> None:
        (self.data / ".creds.json").write_text(json.dumps(creds))

    def run_app(self, options: str = "") -> None:
        # The app's children first: NodeODX runs from the app's own program.
        node = f"{self.bundle}/Contents/Resources/app/apps/NodeODX/index.js --config /x/config.json --port 29301"
        self.procs = {
            4240: (self.exe, node),
            4241: (self.exe, "--type=gpu-process"),
            4242: (self.exe, options),
            4243: (str(self.app / "apps/pgsql18/bin/postgres"), "-D x"),
        }
        (self.data / "db").mkdir(exist_ok=True)
        (self.data / "db/postmaster.pid").write_text("4243")

    def ps(self, cmd: tuple[str, ...]) -> Completed:
        lines = [
            f"{pid:>5} {program} {'' if 'comm=' in cmd[-1] else args}" for pid, (program, args) in self.procs.items()
        ]
        return Completed(cmd, 0, "\n".join(["    1 /sbin/launchd", *lines]) + "\n")

    def open(self, cmd: tuple[str, ...]) -> Completed:
        assert cmd == ("/usr/bin/env", "-u", "ELECTRON_RUN_AS_NODE", "/usr/bin/open", str(self.bundle))
        self.run_app()
        return Completed(cmd, 0)

    def kill(self, cmd: tuple[str, ...]) -> Completed:
        for pid in map(int, cmd[2:]):
            if pid == 4242 and cmd[1] == "-TERM":
                if self.quits:
                    self.procs = {p: v for p, v in self.procs.items() if p in self.outlive}
                    if 4243 not in self.procs:
                        (self.data / "db/postmaster.pid").unlink(missing_ok=True)
            elif self.outlive.get(pid, "-TERM") == cmd[1]:
                self.procs.pop(pid, None)
        return Completed(cmd, 0)

    def pg_ctl(self, cmd: tuple[str, ...]) -> Completed:
        self.procs.pop(4243, None)
        (self.data / "db/postmaster.pid").unlink(missing_ok=True)
        return Completed(cmd, 0)

    def http(self, url: str, timeout: float, headers: dict[str, str] | None) -> tuple[int | None, str]:
        return (200, "") if self.procs and ":29800/" in url else (None, "refused")

    def backend(self, platform: str = "darwin") -> NativeMacBackend:
        install = Install(name="mac", kind="macos-native", webodm_dir=str(self.bundle), port=29800)
        return NativeMacBackend(
            install, self.r, http=self.http, platform=platform, sleep=self.clock.sleep, clock=self.clock
        )


@pytest.fixture
def mac(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> MacApp:
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(discover, "HOST_PLATFORM", "darwin")
    monkeypatch.setattr(discover, "macos_folders", lambda: [tmp_path / "Applications"])
    return MacApp(tmp_path)


async def test_the_app_is_told_from_the_node_and_helpers_that_run_from_its_program(mac: MacApp) -> None:
    mac.run_app("--headless-mode --port 8001")
    s = await mac.backend().status()
    assert (s["pid"], s["mode"], s["port"], s["version"], s["build"]) == (4242, "headless", 8001, "4.1.2", "185")


async def test_a_node_left_running_without_the_app_does_not_count_as_the_app(mac: MacApp) -> None:
    mac.run_app()
    mac.procs = {4240: mac.procs[4240]}
    assert (await mac.backend().status())["running"] is False


def test_an_app_whose_path_only_starts_the_same_is_another_app() -> None:
    exe = "/Applications/WebODM.app/Contents/MacOS/WebODM"
    assert discover.macos_main(f" 7 {exe}-old\n 8 vim {exe}\n", exe) is None
    assert discover.macos_main(f" 9 {exe}\n", exe) == (9, "")


async def test_webodm_s_python_is_run_so_that_it_writes_nothing_into_the_signed_app(mac: MacApp) -> None:
    mac.run_app()
    mac.busy = 2
    assert (await mac.backend().status())["processing"]["reasons"] == ["2 task(s) queued or running in WebODM"]
    env = mac.r.envs[-1]
    assert env["PYTHONPYCACHEPREFIX"] == str(mac.home / "Library/Caches/WebODM/pycache")
    assert env["WO_SECRET_KEY"] == SECRET and env["WO_DATA_DIR"] == str(mac.data)
    assert not any(SECRET in " ".join(c) for c in mac.r.calls)  # in the environment only


async def test_webodm_s_python_is_not_run_without_the_app_s_secret(mac: MacApp) -> None:
    mac.write_creds({"postgres": PASSWORD})
    with pytest.raises(GeoctlError, match="no secret"):
        mac.backend().python_env()


async def test_the_macos_app_is_managed_only_on_a_mac(mac: MacApp) -> None:
    with pytest.raises(Refused, match="on that Mac"):
        await mac.backend("linux").status()


async def test_discover_finds_the_app_by_its_identifier_whatever_its_name(mac: MacApp) -> None:
    mac.bundle.rename(mac.bundle.with_name("Maps.app"))
    make_bundle(mac.home / "Applications", "WebODM Manager.app", "com.masseranolabs.WebODM-Manager")
    broken = mac.home / "Applications/Broken.app/Contents"
    broken.mkdir(parents=True)
    (broken / "Info.plist").write_text("not a plist")
    found = await discover.native_macos(mac.r)
    assert [(Path(f.location).name, f.state, f.details["version"]) for f in found] == [("Maps.app", "stopped", "4.1.2")]


async def test_discover_says_a_running_app_runs(mac: MacApp) -> None:
    mac.run_app()
    assert [f.state for f in await discover.native_macos(mac.r)] == ["running"]


async def test_the_macos_app_is_looked_for_on_a_mac_only(mac: MacApp) -> None:
    mac.r.on("docker", returncode=127).on("reg.exe", returncode=127)
    assert [f.kind for f in (await discover.discover(mac.r))[0]] == ["macos-native"]
    assert (await discover.discover(mac.r, platform="linux"))[0] == []


async def test_adopting_the_app_records_where_it_keeps_its_data(mac: MacApp) -> None:
    [found] = await discover.native_macos(mac.r)
    assert adopt.default_name(found) == "webodm"
    install = adopt.install_from([found], found, "production")
    assert (install.kind, install.webodm_dir, install.port) == ("macos-native", str(mac.bundle), 29800)
    assert (install.media_dir, install.db_dir) == (str(mac.data / "media"), str(mac.data / "db"))
    cfg = config.Config(path=mac.home / "c.toml", installs={"production": install})
    config.save(cfg)
    assert config.load(cfg.path).installs["production"] == install
    assert adopt.managed_name(cfg, found) == "production"
    assert isinstance(cli.NATIVE_BACKENDS[install.kind](install, mac.r), NativeMacBackend)


async def test_doctor_checks_the_signature_against_the_developer_s_team(mac: MacApp) -> None:
    findings = {f.check: f for f in await NativeDoctor(mac.backend()).run()}
    assert findings["signature"].level == "ok"
    sign = next(c for c in mac.r.calls if c[0] == "/usr/bin/codesign")
    assert any(TEAM_ID in a for a in sign)
    mac.r.on("/usr/bin/codesign", returncode=1, stderr="a sealed resource is missing or invalid")
    findings = {f.check: f for f in await NativeDoctor(mac.backend()).run()}
    assert findings["signature"].level == "problem" and "sealed resource" in findings["signature"].message


async def test_doctor_says_the_photos_have_no_copy_without_time_machine(mac: MacApp) -> None:
    assert "time-machine" in {f.check for f in await NativeDoctor(mac.backend()).run()}
    mac.r.on("/usr/bin/tmutil", stdout="Name          : Backup\nKind          : Local\n")
    assert "time-machine" not in {f.check for f in await NativeDoctor(mac.backend()).run()}


async def test_start_opens_the_app_as_macos_does_and_waits_until_webodm_answers(mac: MacApp) -> None:
    r = await mac.backend().start()
    assert (r["started"], r["pid"], r["url"]) == (True, 4242, "http://127.0.0.1:29800/")


async def test_start_does_not_open_the_app_over_the_remains_of_an_earlier_run(mac: MacApp) -> None:
    mac.run_app()
    mac.procs = {4240: mac.procs[4240]}
    with pytest.raises(GeoctlError, match="4240"):
        await mac.backend().start()
    assert not mac.r.ran("/usr/bin/env")


async def test_stop_asks_the_app_to_quit_and_kills_nothing_when_it_does(mac: MacApp) -> None:
    mac.run_app()
    r = await mac.backend().stop()
    assert r == {"stopped": True, "pid": 4242} and mac.procs == {}
    assert [c for c in mac.r.calls if c[0] == "/bin/kill"] == [("/bin/kill", "-TERM", "4242")]


async def test_stop_is_refused_while_a_task_is_processing(mac: MacApp) -> None:
    mac.run_app()
    mac.busy = 1
    with pytest.raises(Refused, match="busy"):
        await mac.backend().stop()
    assert not mac.r.ran("/bin/kill")


async def test_an_app_that_does_not_quit_has_its_database_stopped_cleanly_before_it_is_killed(mac: MacApp) -> None:
    mac.run_app()
    mac.quits = False
    mac.outlive = {4242: "-KILL"}
    assert (await mac.backend().stop())["stopped"] and mac.procs == {}
    order = [c[1] if c[0] == "/bin/kill" else Path(c[0]).name for c in mac.r.calls if c[0] != "/bin/ps"]
    assert order.index("pg_ctl") < order.index("-KILL")


async def test_a_node_that_outlives_the_app_is_ended_too(mac: MacApp) -> None:
    mac.run_app()
    mac.outlive = {4240: "-KILL"}
    await mac.backend().stop()
    assert mac.procs == {} and mac.r.ran("/bin/kill", "-KILL", "4240")


async def test_a_stop_that_leaves_a_process_running_is_an_error(mac: MacApp) -> None:
    mac.run_app()
    mac.outlive = {4240: "none"}
    with pytest.raises(GeoctlError, match="still run"):
        await mac.backend().stop()


async def test_the_remains_of_an_earlier_run_are_ended_only_with_force(mac: MacApp) -> None:
    mac.run_app()
    mac.procs = {4240: mac.procs[4240]}
    assert any("4240" in f.message for f in await NativeDoctor(mac.backend()).run())
    with pytest.raises(Refused, match="--force"):
        await mac.backend().stop()
    assert mac.procs
    assert (await mac.backend().stop(force=True))["stopped"] and mac.procs == {}


async def test_another_program_s_processes_are_never_the_app_s(mac: MacApp) -> None:
    mac.procs = {77: (f"{mac.bundle}-old/Contents/MacOS/WebODM", ""), 78: ("/usr/bin/vim", f"{mac.bundle}/x")}
    assert await mac.backend().processes() == []


async def test_a_plugin_that_webodm_cannot_load_is_not_reported_as_working(mac: MacApp, tmp_path: Path) -> None:
    zip_path = tmp_path / "mission_planner.zip"
    zip_path.write_bytes(b"zip")
    # What WebODM 4.1.2 on macOS answered for Mission Planner 2.2.0.
    why = 'Could not find the GDAL library (tried "gdal", "GDAL"). Is GDAL installed?: None'
    mac.r.on(
        str(mac.app / "apps/python314/bin/python"),
        stdout='GEOCTL-PLUGIN-OK {"name": "mission_planner", "upgraded": false, "loaded": false}\n',
        stderr=f"WARNING Failed to instantiate plugin mission_planner: {why}\n",
    )
    b = mac.backend()
    info = await b.install_plugin_zip(zip_path, net.sha256_file(zip_path))
    assert not info["loaded"] and "GDAL" in info["problem"]
    assert any("mission_planner" in w and "GDAL" in w for w in b.warnings)


def test_a_plugin_that_loads_has_no_problem_whatever_others_log() -> None:
    done = Completed(
        (),
        0,
        'GEOCTL-PLUGIN-OK {"name": "tweakui", "upgraded": true, "loaded": true}\r\n',
        "WARNING Failed to instantiate plugin mission_planner: x\n",
    )
    assert plugin_result(done)["problem"] == ""
    compile(PLUGIN_PY, "PLUGIN_PY", "exec")


async def test_logs_gives_the_last_lines_of_the_app_s_own_logs_and_names_the_ones_there_are(mac: MacApp) -> None:
    b = mac.backend()
    b.logs.mkdir(parents=True, exist_ok=True)
    (b.logs / "app.log").write_text("one\ntwo\nthree\n", encoding="utf-8")
    (b.logs / "pgsql.log").touch()
    assert b.read_log("app", 2) == "two\nthree" and b.read_log("app", 0) == ""
    with pytest.raises(GeoctlError, match="there: app, pgsql"):
        b.read_log("../../secret", 2)
