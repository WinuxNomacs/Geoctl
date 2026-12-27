"""`check`, `upgrade` and `rollback` of WebODM's native macOS app."""

import json
import platform
import shutil
from pathlib import Path

import pytest

from geoctl import cli, discover, net
from geoctl.backends import macos_install
from geoctl.backends.native import RELEASES_API
from geoctl.backends.native_macos import FRESH_NAME, KEPT_NAME, NativeMacBackend
from geoctl.output import GeoctlError, Refused
from geoctl.runner import Completed
from tests.test_macos_install import NOTARIZED
from tests.test_native_macos import MacApp, make_bundle


class Upgrades:
    """A Mac that runs 4.1.2 (build 185), and GitHub with a release whose image holds another build."""

    def __init__(self, mac: MacApp) -> None:
        self.mac = mac
        self.folder = mac.bundle.parent
        self.fresh, self.kept = self.folder / FRESH_NAME, self.folder / KEPT_NAME
        self.db = mac.data / "db"
        self.db.mkdir()
        (self.db / "PG_VERSION").write_text("18\n")
        (self.db / "rows").write_text("before")
        self.offer("4.2.0", "190")
        self.fetched: list[str] = []
        self.migrates = True  # a started new version changes the database
        self.web_answers = True
        self.bad: Path | None = None  # a bundle whose signature does not verify
        self.b = mac.backend()
        self.b.install.backup_dir = str(mac.home / "backups")
        self.b.install.log_dir = str(mac.home / "geoctl-logs")
        self.b.fetch = self.fetch
        self.b.http = lambda url, t, h: mac.http(url, t, h) if self.web_answers else (None, "refused")
        r = mac.r
        r.on("/usr/bin/hdiutil", "attach", answer=self.attach)
        r.on("/usr/bin/hdiutil", "detach", answer=self.detach)
        r.on("/usr/bin/ditto", answer=self.ditto)
        r.on("/usr/bin/codesign", answer=lambda c: Completed(c, int(str(self.bad) == c[-1]), "", "altered"))
        r.on("/usr/sbin/spctl", stderr=NOTARIZED)
        r.on("/usr/bin/env", answer=self.open)
        self.alone = False  # the database runs without the app
        r.on(str(mac.app / "apps/pgsql18/bin/pg_ctl"), answer=self.pg_ctl)
        r.on(str(mac.app / "apps/pgsql18/bin/pg_dump"), answer=self.pg_dump)
        r.on(str(mac.app / "apps/pgsql18/bin/pg_restore"))
        mac.run_app()

    def offer(self, version: str, build: str) -> None:
        self.version, self.dmg = version, f"dmg {version} {build}".encode()
        image = self.mac.home / f"image-{build}"
        self.master = image / "WebODM.app"
        if not image.exists():
            make_bundle(image, version=version, build=build)

    def fetch(self, url: str, timeout: float) -> bytes:
        self.fetched.append(url)
        if not url.startswith(RELEASES_API):
            return self.dmg
        asset = {
            "name": "WebODM.dmg",
            "digest": "sha256:" + net.sha256(self.dmg),
            "browser_download_url": "https://x/W.dmg",
        }
        return json.dumps({"tag_name": f"v{self.version}", "assets": [asset]}).encode()

    def attach(self, cmd: tuple[str, ...]) -> Completed:
        shutil.copytree(self.master, Path(cmd[cmd.index("-mountpoint") + 1]) / "WebODM.app")
        return Completed(cmd, 0)

    def detach(self, cmd: tuple[str, ...]) -> Completed:
        shutil.rmtree(Path(cmd[-1]) / "WebODM.app")
        return Completed(cmd, 0)

    def ditto(self, cmd: tuple[str, ...]) -> Completed:
        assert self.mac.procs, "the new app is copied while WebODM still runs"
        shutil.copytree(cmd[1], cmd[2])
        return Completed(cmd, 0)

    def open(self, cmd: tuple[str, ...]) -> Completed:
        assert self.mac.bundle.is_dir()
        self.mac.run_app()
        if self.migrates and self.installed() != ("4.1.2", "185"):
            (self.db / "rows").write_text(f"migrated by {self.installed()[1]}")
        return Completed(cmd, 0)

    def pg_dump(self, cmd: tuple[str, ...]) -> Completed:
        assert self.mac.procs or self.alone
        out = self.mac.r.files[-1][1]
        assert out is not None
        out.write_bytes(b"PGDMP " + self.rows().encode())
        return Completed(cmd, 0)

    def pg_ctl(self, cmd: tuple[str, ...]) -> Completed:
        if cmd[-1] == "start":
            self.alone = self.mac.bundle.is_dir() and (self.db / "PG_VERSION").exists()
            return Completed(cmd, int(not self.alone))
        self.alone = False
        return self.mac.pg_ctl(cmd)

    def installed(self) -> tuple[str, str]:
        return NativeMacBackend.identity(self.mac.bundle)

    def rows(self) -> str:
        return (self.db / "rows").read_text()

    def untouched(self) -> bool:
        """The old app in place and running on its old data, and nothing half-made beside it."""
        return (
            self.installed() == ("4.1.2", "185")
            and bool(self.mac.procs)
            and self.rows() == "before"
            and not self.fresh.exists()
        )

    def fail_rename(self, monkeypatch: pytest.MonkeyPatch, source: Path, error: OSError) -> None:
        real = Path.rename

        def rename(path: Path, target: Path) -> Path:
            if path == source and target == self.mac.bundle or path == source == self.mac.bundle:
                raise error
            return real(path, target)

        monkeypatch.setattr(Path, "rename", rename)


@pytest.fixture
def up(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Upgrades:
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(discover, "HOST_PLATFORM", "darwin")
    monkeypatch.setattr(discover, "macos_folders", lambda: [tmp_path / "Applications"])
    monkeypatch.setattr(macos_install, "NEEDED_BYTES", 0)
    return Upgrades(MacApp(tmp_path))


async def test_an_upgrade_keeps_the_old_app_and_a_copy_of_the_stopped_database(up: Upgrades) -> None:
    r = await up.b.upgrade()
    assert (r["from"], r["from_build"], r["to"], r["to_build"]) == ("4.1.2", "185", "4.2.0", "190")
    assert up.installed() == ("4.2.0", "190") and up.mac.procs
    assert NativeMacBackend.identity(up.kept) == ("4.1.2", "185") and not up.fresh.exists()
    assert (Path(r["db_copy"]) / "rows").read_text() == "before"
    assert not (Path(r["db_copy"]) / "postmaster.pid").exists()  # copied after the database was stopped
    assert not list((Path(up.b.install.backup_dir) / "installers").iterdir())


async def test_a_release_replaced_under_the_same_version_is_seen_and_installed(up: Upgrades) -> None:
    up.offer("4.1.2", "185")
    up.b.remember_build(up.mac.bundle, net.sha256(up.dmg))
    assert (await up.b.check())["webodm"]["status"] == "up_to_date"
    up.offer("4.1.2", "187")
    c = await up.b.check()
    assert (c["webodm"]["status"], c["updates"]) == ("rebuilt", 1)
    assert "build 185" in cli.native_check_lines(c)[0]
    r = await up.b.upgrade()
    assert cli.upgraded_from_to(r) == "4.1.2 (build 185) -> build 187"
    assert (await up.b.check())["webodm"]["status"] == "up_to_date"


async def test_an_app_geoctl_did_not_install_is_compared_with_the_release_s_build_and_left_alone(up: Upgrades) -> None:
    up.offer("4.1.2", "185")
    c = await up.b.check()
    assert (c["webodm"]["status"], c["updates"], c["unknown"]) == ("unknown_build", 0, 1)
    assert (await up.b.upgrade())["changed"] is False
    assert up.untouched() and not up.mac.r.ran("/bin/kill") and not up.mac.r.ran("/usr/bin/ditto")
    assert (await up.b.check())["webodm"]["status"] == "up_to_date"  # known from now on


async def test_a_newer_app_than_the_latest_release_is_not_downgraded(up: Upgrades) -> None:
    up.offer("4.1.0", "170")
    assert (await up.b.check())["webodm"]["status"] == "up_to_date"
    assert (await up.b.upgrade())["changed"] is False and up.untouched()


async def test_a_new_app_that_fails_its_checks_stops_nothing(up: Upgrades, monkeypatch: pytest.MonkeyPatch) -> None:
    up.bad = up.fresh
    with pytest.raises(GeoctlError, match="copied app"):
        await up.b.upgrade()
    monkeypatch.setattr(platform, "mac_ver", lambda: ("15.0", ("", "", ""), "arm64"))
    plist = up.master / "Contents/Info.plist"
    plist.write_bytes(
        plist.read_bytes().replace(b"</dict>", b"<key>LSMinimumSystemVersion</key><string>27.0</string></dict>")
    )
    with pytest.raises(Refused, match="needs macOS 27.0"):
        await up.b.upgrade()
    assert up.untouched() and not up.mac.r.ran("/bin/kill")


async def test_an_upgrade_is_refused_before_any_download_when_it_cannot_go_through(
    up: Upgrades, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(macos_install, "NEEDED_BYTES", 10**18)
    with pytest.raises(Refused, match="GB"):
        await up.b.upgrade()
    up.mac.busy = 1
    with pytest.raises(Refused, match="busy"):
        await up.b.upgrade()
    assert up.untouched() and "https://x/W.dmg" not in up.fetched


async def test_a_task_started_during_the_download_is_not_interrupted(up: Upgrades) -> None:
    def ditto(cmd: tuple[str, ...]) -> Completed:
        up.mac.busy = 1
        return up.ditto(cmd)

    up.mac.r.on("/usr/bin/ditto", answer=ditto)
    with pytest.raises(Refused, match="busy"):
        await up.b.upgrade()
    assert up.untouched() and not up.mac.r.ran("/bin/kill")


@pytest.mark.parametrize("step", ["old app aside", "new app in"])
async def test_an_app_that_cannot_be_replaced_is_started_again_as_it_was(
    up: Upgrades, monkeypatch: pytest.MonkeyPatch, step: str
) -> None:
    denied = PermissionError(1, "Operation not permitted")
    up.fail_rename(monkeypatch, up.mac.bundle if step == "old app aside" else up.fresh, denied)
    with pytest.raises(GeoctlError, match="App Management.*runs again"):
        await up.b.upgrade()
    assert up.untouched() and not up.kept.exists()
    with pytest.raises(GeoctlError, match="no upgrade"):  # a rollback now would only lose work
        await up.b.rollback()


async def test_a_database_that_cannot_be_copied_leaves_the_old_version_running(
    up: Upgrades, monkeypatch: pytest.MonkeyPatch
) -> None:
    def full(dest: Path) -> None:
        dest.mkdir()
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(up.b, "copy_db", full)
    with pytest.raises(GeoctlError, match="No space left.*runs again"):
        await up.b.upgrade()
    assert up.untouched() and not list(Path(up.b.install.backup_dir).glob("*.db"))


async def test_a_new_version_that_does_not_answer_can_be_rolled_back(up: Upgrades) -> None:
    up.web_answers = False
    with pytest.raises(GeoctlError, match="geoctl rollback puts 4.1.2 back"):
        await up.b.upgrade()
    up.web_answers = True
    await up.b.rollback()
    assert up.untouched()


async def test_a_rollback_puts_back_the_kept_app_and_its_database_without_a_download(up: Upgrades) -> None:
    await up.b.upgrade()
    assert up.rows() == "migrated by 190"
    up.fetched.clear()
    r = await up.b.rollback()
    assert (r["version"], r["build"]) == ("4.1.2", "185")
    assert up.untouched() and not up.kept.exists() and up.fetched == []
    (up.db / "rows").write_text("work done since")
    with pytest.raises(GeoctlError, match="no upgrade"):
        await up.b.rollback()
    assert up.rows() == "work done since"


async def test_a_rollback_is_refused_while_processing(up: Upgrades) -> None:
    await up.b.upgrade()
    up.mac.busy = 1
    with pytest.raises(Refused, match="busy"):
        await up.b.rollback()
    assert up.installed()[0] == "4.2.0" and up.rows() == "migrated by 190" and up.mac.procs


async def test_a_rollback_never_replaces_the_database_under_a_postgres_left_running(up: Upgrades) -> None:
    await up.b.upgrade()
    up.mac.procs = {4243: up.mac.procs[4243]}  # the app crashed, its database did not
    with pytest.raises(Refused, match="--force"):
        await up.b.rollback()
    assert up.rows() == "migrated by 190"
    await up.b.rollback(force=True)
    assert up.untouched() and up.mac.r.ran(str(up.mac.app / "apps/pgsql18/bin/pg_ctl"))


async def test_a_kept_app_that_was_altered_or_replaced_is_not_put_back(up: Upgrades) -> None:
    await up.b.upgrade()
    up.bad = up.kept
    with pytest.raises(GeoctlError, match="does not verify"):
        await up.b.rollback()
    shutil.rmtree(up.kept)
    make_bundle(up.folder, KEPT_NAME, version="4.1.1", build="180")
    with pytest.raises(GeoctlError, match="not kept any more"):
        await up.b.rollback()
    assert up.installed()[0] == "4.2.0" and up.mac.procs and up.rows() == "migrated by 190"


async def test_a_rollback_that_cannot_replace_the_app_leaves_the_new_version_running(
    up: Upgrades, monkeypatch: pytest.MonkeyPatch
) -> None:
    await up.b.upgrade()
    with monkeypatch.context() as m:
        up.fail_rename(m, up.kept, PermissionError(1, "Operation not permitted"))
        with pytest.raises(GeoctlError, match="Nothing was rolled back"):
            await up.b.rollback()
    assert up.installed()[0] == "4.2.0" and up.mac.procs and up.rows() == "migrated by 190"
    await up.b.rollback()
    assert up.untouched()


async def test_an_upgrade_cut_off_between_the_two_renames_is_put_right_by_a_rollback(up: Upgrades) -> None:
    await up.b.upgrade()
    up.mac.procs = {}
    shutil.rmtree(up.mac.bundle)
    with pytest.raises(GeoctlError, match="cut off.*geoctl rollback"):
        await up.b.start()
    await up.b.rollback()
    assert up.untouched()


async def test_an_upgrade_cut_off_before_it_replaced_the_app_leaves_nothing_to_roll_back(
    up: Upgrades, monkeypatch: pytest.MonkeyPatch
) -> None:
    def cut_off(new: Path, aside: Path) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(up.b, "swap", cut_off)
    with pytest.raises(KeyboardInterrupt):
        await up.b.upgrade()
    await up.b.start()
    (up.db / "rows").write_text("work done since")
    with pytest.raises(GeoctlError, match="never replaced"):
        await up.b.rollback()
    assert up.rows() == "work done since" and up.mac.procs


async def test_a_rollback_cut_off_before_the_database_was_back_is_finished_by_a_second_one(
    up: Upgrades, monkeypatch: pytest.MonkeyPatch
) -> None:
    await up.b.upgrade()

    def fails(copy: Path) -> None:
        shutil.rmtree(up.db)
        raise OSError(28, "No space left on device")

    with monkeypatch.context() as m:
        m.setattr(up.b, "put_back_db", fails)
        with pytest.raises(GeoctlError, match="again"):
            await up.b.rollback()
    assert not up.mac.procs
    await up.b.rollback()
    assert up.untouched()


async def test_the_app_kept_for_a_rollback_is_not_found_as_another_install(up: Upgrades) -> None:
    await up.b.upgrade()
    assert [Path(f.location) for f in await discover.native_macos(up.mac.r)] == [up.mac.bundle]


async def test_a_second_upgrade_keeps_only_the_version_before_it(up: Upgrades) -> None:
    await up.b.upgrade()
    up.offer("4.3.0", "200")
    await up.b.upgrade()
    assert NativeMacBackend.identity(up.kept) == ("4.2.0", "190")
    assert sorted(p.name for p in up.folder.iterdir()) == sorted([KEPT_NAME, "WebODM.app"])


async def test_a_rollback_first_dumps_the_work_since_the_upgrade_and_prunes_neither_its_dump_nor_its_copy(
    up: Upgrades,
) -> None:
    up.b.install.backup_keep = 1
    upgraded = await up.b.upgrade()
    r = await up.b.rollback()
    assert Path(r["before"]).exists() and r["before"] != upgraded["backup"] and up.untouched()
    assert Path(upgraded["backup"]).exists() and Path(upgraded["db_copy"]).is_dir()


async def test_a_rollback_whose_backup_first_fails_changes_nothing_unless_forced(up: Upgrades) -> None:
    await up.b.upgrade()
    up.mac.r.on(str(up.mac.app / "apps/pgsql18/bin/pg_dump"), returncode=1, stderr="no space")
    with pytest.raises(GeoctlError, match="nothing was changed. --force"):
        await up.b.rollback()
    assert up.installed()[0] == "4.2.0" and up.mac.procs and up.rows() == "migrated by 190"
    await up.b.rollback(force=True)
    assert up.untouched()


async def test_a_rollback_of_a_stopped_app_dumps_the_work_since_the_upgrade_first(up: Upgrades) -> None:
    await up.b.upgrade()
    (up.db / "rows").write_text("a week of work")
    await up.b.stop()
    r = await up.b.rollback()
    assert Path(r["before"]).read_bytes() == b"PGDMP a week of work" and up.untouched() and not up.alone


async def test_work_done_after_a_rollback_that_could_not_replace_the_app_is_dumped_by_the_next_one(
    up: Upgrades, monkeypatch: pytest.MonkeyPatch
) -> None:
    await up.b.upgrade()
    with monkeypatch.context() as m:
        up.fail_rename(m, up.kept, PermissionError(1, "Operation not permitted"))
        with pytest.raises(GeoctlError, match="Nothing was rolled back"):
            await up.b.rollback()
    (up.db / "rows").write_text("a week of work")
    await up.b.stop()
    up.mac.r.on(str(up.mac.app / "apps/pgsql18/bin/pg_dump"), returncode=1, stderr="no space")
    with pytest.raises(GeoctlError, match="nothing was changed. --force"):
        await up.b.rollback()
    assert up.rows() == "a week of work"
