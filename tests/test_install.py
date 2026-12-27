from pathlib import Path

import pytest

from geoctl import config
from geoctl.backends import docker_install
from geoctl.output import GeoctlError, Refused
from geoctl.runner import Completed
from tests import samples
from tests.fakes import FakeRunner, docker_engine


def clone_ok(cmd: tuple[str, ...]) -> Completed:
    folder = Path(cmd[-1])
    (folder / ".git").mkdir(parents=True)
    (folder / "webodm.sh").write_text("")
    (folder / "docker-compose.yml").write_text("")
    return Completed(cmd, 0)


def runner(clone=clone_ok, containers=()) -> FakeRunner:  # type: ignore[no-untyped-def]
    r = docker_engine(FakeRunner(), list(containers))
    r.on("git", "--version", stdout="git version 2.50\n")
    r.on("docker", "info", stdout="abc\n")
    r.on("git", "clone", answer=clone)
    return r


async def test_a_fresh_install_clones_webodm_makes_its_folders_and_records_it(tmp_path: Path) -> None:
    cfg = config.Config(path=tmp_path / "c.toml")
    r = runner()
    result = await docker_install.install(r, cfg, "prod", tmp_path / "apps" / "webodm", port=8001)
    assert result["cloned"] is True
    clone = next(c for c in r.calls if c[:2] == ("git", "clone"))
    assert "core.autocrlf=input" in clone and docker_install.REPOSITORY in clone and "--depth" not in clone
    data = tmp_path / "apps" / "webodm-data"
    for d in ("media", "db", "backups", "logs"):
        assert (data / d).is_dir()
    saved = config.load(tmp_path / "c.toml").installs["prod"]
    assert (saved.webodm_dir, saved.media_dir, saved.port) == (
        str(tmp_path / "apps" / "webodm"),
        str(data / "media"),
        8001,
    )


async def test_an_existing_checkout_is_used_as_it_is(tmp_path: Path) -> None:
    folder = tmp_path / "webodm"
    clone_ok(("git", "clone", str(folder)))
    r = runner()
    result = await docker_install.install(
        r, config.Config(path=tmp_path / "c.toml"), "w", folder, data_dir=tmp_path / "data"
    )
    assert result["cloned"] is False and not r.ran("git", "clone")
    assert (tmp_path / "data" / "db").is_dir()


async def test_a_folder_that_is_not_a_checkout_is_refused(tmp_path: Path) -> None:
    folder = tmp_path / "stuff"
    folder.mkdir()
    (folder / "notes.txt").write_text("mine")
    with pytest.raises(GeoctlError, match="not a WebODM checkout"):
        await docker_install.install(runner(), config.Config(path=tmp_path / "c.toml"), "w", folder)
    assert sorted(p.name for p in tmp_path.iterdir()) == ["stuff"]


async def test_install_needs_git_and_a_docker_that_answers(tmp_path: Path) -> None:
    r = runner()
    r.on("docker", "info", returncode=1, stderr="Cannot connect to the Docker daemon")
    with pytest.raises(GeoctlError, match="docker is needed"):
        await docker_install.install(r, config.Config(path=tmp_path / "c.toml"), "w", tmp_path / "webodm")
    assert not r.ran("git", "clone")


async def test_a_failed_clone_is_reported_and_nothing_is_recorded(tmp_path: Path) -> None:
    r = runner(clone=lambda cmd: Completed(cmd, 128, "", "fatal: unable to access"))
    with pytest.raises(GeoctlError, match="unable to access"):
        await docker_install.install(r, config.Config(path=tmp_path / "c.toml"), "w", tmp_path / "webodm")
    assert not (tmp_path / "c.toml").exists()


async def test_a_taken_name_is_refused(tmp_path: Path) -> None:
    cfg = config.Config(path=tmp_path / "c.toml", installs={"w": config.Install(name="w")})
    with pytest.raises(GeoctlError, match="exists already"):
        await docker_install.install(runner(), cfg, "w", tmp_path / "webodm")


async def test_install_refuses_when_docker_has_a_webodm_of_that_project_name_already(tmp_path: Path) -> None:
    """Started, it would recreate the other one's containers with new, empty data folders."""
    r = runner(containers=samples.stock_stack("webodm", "/srv/webodm"))
    with pytest.raises(Refused, match="from /srv/webodm: geoctl adopt"):
        await docker_install.install(r, config.Config(path=tmp_path / "c.toml"), "w", tmp_path / "webodm")
    assert not r.ran("git", "clone") and not (tmp_path / "c.toml").exists()


async def test_install_refuses_beside_a_webodm_of_another_project(tmp_path: Path) -> None:
    r = runner(containers=samples.stock_stack("other", "/srv/other"))
    with pytest.raises(Refused, match="Only one stock WebODM"):
        await docker_install.install(r, config.Config(path=tmp_path / "c.toml"), "w", tmp_path / "webodm")
    assert not r.ran("git", "clone")
