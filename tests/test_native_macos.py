import json
import plistlib
from pathlib import Path

import pytest

from geoctl import adopt, cli, config, discover
from geoctl.backends.native_macos import TEAM_ID, NativeMacBackend
from geoctl.config import Install
from geoctl.doctor_native import NativeDoctor
from geoctl.output import GeoctlError, Refused
from geoctl.runner import Completed
from tests.fakes import FakeRunner

SECRET = "django-secret-value"  # noqa: S105 (made up)
PASSWORD = "pg-password-value"  # noqa: S105 (made up)


def make_bundle(folder: Path, name: str = "WebODM.app", bundle_id: str = "org.webodm.desktop") -> Path:
    bundle = folder / name
    app = bundle / "Contents/Resources/app"
    (app / "apps/WebODM").mkdir(parents=True)
    (bundle / "Contents/MacOS").mkdir()
    (bundle / "Contents/MacOS/WebODM").write_text("")
    (app / "BUILD").write_text("185")
    (app / "apps/WebODM/package.json").write_text('{"version": "4.1.2"}')
    info = {"CFBundleIdentifier": bundle_id, "CFBundleShortVersionString": "4.1.2", "CFBundleVersion": "185"}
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
        self.ps: list[str] = []
        self.busy = 0
        self.r = FakeRunner()
        self.r.on("/bin/ps", answer=lambda c: Completed(c, 0, "\n".join(["    1 /sbin/launchd", *self.ps]) + "\n"))
        self.r.on(
            str(self.bundle / "Contents/Resources/app/apps/python314/bin/python"),
            answer=lambda c: Completed(c, 0, f"BUSY {self.busy}\n"),
        )
        self.r.on("/usr/bin/codesign")
        self.r.on("/usr/bin/tmutil", stdout="tmutil: No destinations configured.\n")

    def write_creds(self, creds: dict[str, str]) -> None:
        (self.data / ".creds.json").write_text(json.dumps(creds))

    def run_app(self, options: str = "") -> None:
        # The app's children first: NodeODX runs from the app's own program.
        node = f"{self.bundle}/Contents/Resources/app/apps/NodeODX/index.js --config /x/config.json --port 29301"
        self.ps = [
            f" 4240 {self.exe} {node}",
            f" 4241 {self.exe} --type=gpu-process",
            f" 4242 {self.exe} {options}".rstrip(),
        ]

    def http(self, url: str, timeout: float, headers: dict[str, str] | None) -> tuple[int | None, str]:
        return (200, "") if self.ps and ":29800/" in url else (None, "refused")

    def backend(self, platform: str = "darwin") -> NativeMacBackend:
        install = Install(name="mac", kind="macos-native", webodm_dir=str(self.bundle), port=29800)
        return NativeMacBackend(install, self.r, http=self.http, platform=platform)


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
    mac.ps = mac.ps[:1]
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


async def test_what_is_not_built_yet_says_so_and_stops_nothing(mac: MacApp) -> None:
    mac.run_app()
    for call in (mac.backend().stop, mac.backend().upgrade, mac.backend().rollback):
        with pytest.raises(GeoctlError, match="yet"):
            await call()
