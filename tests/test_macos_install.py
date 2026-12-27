import json
import plistlib
import shutil
from pathlib import Path
from typing import Any

import pytest

from geoctl import cli, config, discover, net
from geoctl.backends import macos_install
from geoctl.backends.native import RELEASES_API
from geoctl.backends.native_macos import FRESH_NAME, NativeMacBackend
from geoctl.output import GeoctlError, Refused
from geoctl.runner import Completed
from tests.fakes import FakeRunner
from tests.test_native_macos import make_bundle

DMG = b"fake dmg"
NOTARIZED = "source=Notarized Developer ID\norigin=Developer ID Application: Piero Toffanin (A43476BK95)\n"


class Mac:
    """A fake Mac: GitHub's release, and hdiutil, ditto, codesign and spctl with their effects."""

    def __init__(self, home: Path) -> None:
        self.home = home
        self.apps = home / "Apps"
        self.apps.mkdir()
        self.master = make_bundle(home / "image")
        self.digest = net.sha256(DMG)
        self.mounted: list[Path] = []
        self.copy_signed = True
        self.cfg = config.Config(path=home / "c.toml")
        self.r = FakeRunner()
        self.r.on("/usr/bin/hdiutil", "attach", answer=self.attach)
        self.r.on("/usr/bin/hdiutil", "detach", answer=self.detach)
        self.r.on("/usr/bin/ditto", answer=self.ditto)
        self.r.on("/usr/bin/codesign", answer=self.codesign)
        self.r.on("/usr/sbin/spctl", stderr=NOTARIZED)
        self.r.on("/bin/ps", stdout="1 /sbin/launchd\n")

    def fetch(self, url: str, timeout: float) -> bytes:
        if url.startswith(RELEASES_API):
            asset = {"name": "WebODM.dmg", "digest": "sha256:" + self.digest, "browser_download_url": "https://x/W.dmg"}
            return json.dumps({"tag_name": "v4.1.2", "assets": [asset]}).encode()
        return DMG

    def attach(self, cmd: tuple[str, ...]) -> Completed:
        assert "-readonly" in cmd and Path(cmd[-1]).read_bytes() == DMG
        at = Path(cmd[cmd.index("-mountpoint") + 1])
        shutil.copytree(self.master, at / "WebODM.app")
        self.mounted.append(at)
        return Completed(cmd, 0)

    def detach(self, cmd: tuple[str, ...]) -> Completed:
        shutil.rmtree(Path(cmd[-1]) / "WebODM.app")
        self.mounted.remove(Path(cmd[-1]))
        return Completed(cmd, 0)

    def ditto(self, cmd: tuple[str, ...]) -> Completed:
        shutil.copytree(cmd[1], cmd[2])
        return Completed(cmd, 0)

    def codesign(self, cmd: tuple[str, ...]) -> Completed:
        bad = not self.copy_signed and str(self.apps) in cmd[-1]
        return Completed(cmd, 1 if bad else 0, "", "code object is not signed at all" if bad else "")

    async def install(self, **options: Any) -> dict[str, Any]:
        given = {"machine": "arm64", "macos": "26.7.3", **options}
        return await macos_install.install(self.r, self.cfg, "production", folder=self.apps, fetch=self.fetch, **given)

    def nothing_left(self) -> bool:
        """No app placed, no half-made copy, no image still mounted, nothing recorded."""
        return not list(self.apps.iterdir()) and not self.mounted and not self.cfg.path.exists()


@pytest.fixture
def mac(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Mac:
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(discover, "HOST_PLATFORM", "darwin")
    monkeypatch.setattr(discover, "macos_folders", list)
    monkeypatch.setattr(macos_install, "NEEDED_BYTES", 0)
    return Mac(tmp_path)


async def test_the_app_is_placed_recorded_and_not_started(mac: Mac) -> None:
    r = await mac.install()
    assert [p.name for p in mac.apps.iterdir()] == ["WebODM.app"]
    assert (r["version"], r["existing_data"]) == ("4.1.2", False)
    saved = config.load(mac.cfg.path).installs["production"]
    assert (saved.kind, saved.webodm_dir) == ("macos-native", str(mac.apps / "WebODM.app"))
    b = NativeMacBackend(saved, mac.r, platform="darwin", fetch=mac.fetch)
    assert (await b.check())["webodm"]["status"] == "up_to_date"  # its build is known from the install
    assert not mac.mounted and not mac.r.ran("/usr/bin/env")
    assert not list((Path(saved.backup_dir) / "installers").iterdir())  # the image is not kept


async def test_an_image_that_is_not_the_release_s_is_never_opened(mac: Mac) -> None:
    mac.digest = net.sha256(b"another")
    with pytest.raises(GeoctlError, match="SHA-256"):
        await mac.install()
    assert mac.nothing_left() and not mac.r.ran("/usr/bin/hdiutil")


@pytest.mark.parametrize(
    ("wrong", "why"),
    [("id", "not WebODM"), ("version", "not 4.1.2"), ("signature", "developer"), ("notarization", "macOS does not")],
)
async def test_an_app_that_fails_a_check_is_not_copied(mac: Mac, wrong: str, why: str) -> None:
    plist = mac.master / "Contents/Info.plist"
    if wrong == "id":
        plist.write_bytes(plistlib.dumps({"CFBundleIdentifier": "org.other", "CFBundleShortVersionString": "4.1.2"}))
    elif wrong == "version":
        info = {"CFBundleIdentifier": "org.webodm.desktop", "CFBundleShortVersionString": "4.1.1"}
        plist.write_bytes(plistlib.dumps(info))
    elif wrong == "signature":
        mac.r.on("/usr/bin/codesign", returncode=3, stderr="failed to satisfy specified code requirement(s)")
    else:  # with macOS's own checks turned off, spctl accepts anything
        mac.r.on("/usr/sbin/spctl", stderr="accepted\noverride=security disabled\n")
    with pytest.raises(GeoctlError, match=why):
        await mac.install()
    assert mac.nothing_left() and not mac.r.ran("/usr/bin/ditto")


async def test_a_copy_that_does_not_verify_is_removed(mac: Mac) -> None:
    mac.copy_signed = False
    with pytest.raises(GeoctlError, match="copied app"):
        await mac.install()
    assert mac.nothing_left()


async def test_a_copy_cut_off_earlier_does_not_stop_the_next_install(mac: Mac) -> None:
    (mac.apps / FRESH_NAME / "Contents").mkdir(parents=True)
    await mac.install()
    assert [p.name for p in mac.apps.iterdir()] == ["WebODM.app"]


async def test_an_app_that_is_there_already_is_left_alone(mac: Mac) -> None:
    make_bundle(mac.apps, "Drone maps.app")
    with pytest.raises(Refused, match="adopt"):
        await mac.install()
    assert not mac.cfg.path.exists() and not mac.r.ran("/usr/bin/hdiutil")


async def test_data_from_an_earlier_install_is_kept_and_reported(mac: Mac) -> None:
    db = mac.home / "Library/Application Support/WebODM/data/db"
    db.mkdir(parents=True)
    assert (await mac.install())["existing_data"] is True and db.is_dir()


async def test_a_mac_the_app_does_not_run_on_is_refused_before_any_download(mac: Mac) -> None:
    for host, why in (({"machine": "x86_64"}, "Apple Silicon"), ({"macos": "13.6"}, "macOS 14")):
        with pytest.raises(Refused, match=why):
            await mac.install(**host)
    assert mac.nothing_left() and mac.r.calls == []


async def test_too_little_disk_is_refused(mac: Mac, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(macos_install, "NEEDED_BYTES", 10**18)
    with pytest.raises(Refused, match="GB free"):
        await mac.install()


def test_the_options_of_the_two_kinds_of_install_do_not_mix(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GEOCTL_CONFIG", str(tmp_path / "c.toml"))
    for args in (["--native", "folder"], ["--native", "--port", "8001"], [], ["folder", "--app-dir", "x"]):
        assert cli.main(["install", *args], runner=FakeRunner()) == 2
