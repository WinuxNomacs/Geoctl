"""Geoctl run on Windows sees the Docker stacks started inside WSL (Windows' docker reaches the same engine) but leaves
them to the Geoctl inside that distro: it cannot open their Linux folders."""

from pathlib import Path

import pytest

from geoctl import adopt, discover
from geoctl.backends.docker import DockerBackend
from geoctl.config import Install
from geoctl.doctor import Doctor
from geoctl.output import Refused
from tests import samples
from tests.fakes import FakeRunner
from tests.test_discover import runner_with


async def test_on_windows_a_stack_with_a_linux_folder_is_listed_as_one_for_wsl_s_geoctl() -> None:
    stacks = [*samples.stock_stack(workdir="/site/apps/webodm")]
    found, _ = await discover.discover(runner_with(stacks), platform="win32")
    [stack] = found
    assert stack.details["wsl"] is True and any("inside that WSL distro" in n for n in stack.notes)


async def test_a_stack_with_a_windows_folder_and_any_stack_seen_from_linux_are_not_marked() -> None:
    windows, _ = await discover.discover(runner_with(samples.stock_stack(workdir=r"C:\webodm")), platform="win32")
    linux, _ = await discover.discover(runner_with(samples.stock_stack(workdir="/site/apps/webodm")), platform="linux")
    assert [f.details.get("wsl") for f in windows + linux] == [None, None]


async def test_adopting_a_wsl_hosted_stack_from_windows_is_refused() -> None:
    found, _ = await discover.discover(runner_with(samples.stock_stack(workdir="/site/apps/webodm")), platform="win32")
    with pytest.raises(Refused, match="inside that WSL distro"):
        adopt.install_from(found, found[0], "production")


def wsl_install(tmp_path: Path) -> Install:
    return Install(
        name="production",
        webodm_dir="/site/apps/webodm",
        project="webodm",
        media_dir="/site/data/webodm/media",
        db_dir="/site/data/webodm/db",
        log_dir=str(tmp_path / "logs"),
    )


async def test_settings_naming_a_wsl_folder_are_refused_on_windows_before_anything_runs(tmp_path: Path) -> None:
    r = FakeRunner()
    b = DockerBackend(wsl_install(tmp_path), r, platform="win32")
    for action in (b.start, b.stop, b.status, lambda: b.logs("webapp"), lambda: b.restart(), lambda: b.down()):
        with pytest.raises(Refused, match="not managed from Windows"):
            await action()
    assert r.calls == []


async def test_doctor_on_windows_says_where_a_wsl_install_is_checked_and_runs_nothing(tmp_path: Path) -> None:
    r = FakeRunner()
    findings = await Doctor(DockerBackend(wsl_install(tmp_path), r, platform="win32")).run()
    assert [(f.check, f.level) for f in findings] == [("install", "problem")]
    assert r.calls == []
