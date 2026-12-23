import os
from pathlib import Path

import pytest

from geoctl import config
from geoctl.backends import docker
from geoctl.backends.docker import DockerBackend
from geoctl.fix import Fixer
from geoctl.output import Refused
from tests.engine import Engine
from tests.test_cli import run


@pytest.fixture(autouse=True)
def nothing_listens(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(docker, "_listening", lambda port: False)


def fixer(e: Engine, b: DockerBackend) -> Fixer:
    cfg = config.Config(path=e.root / "config.toml", installs={b.install.name: b.install})
    config.save(cfg)
    return Fixer(b, cfg)


def changing_calls(e: Engine) -> list[tuple[str, ...]]:
    return [
        c
        for c in e.runner.calls
        if c[:2] in (("docker", "compose"), ("docker", "start"), ("docker", "stop")) or "pg_dump" in c
    ]


async def test_a_fix_without_yes_shows_its_plan_and_changes_nothing(tmp_path: Path) -> None:
    e = Engine(tmp_path)
    b = e.backend()
    r = await fixer(e, b).run("start", yes=False, force=False)
    assert r["needed"] and not r["applied"]
    assert any("docker compose up" in step for step in r["plan"])
    assert changing_calls(e) == [] and e.stack() == []


async def test_fix_start_starts_webodm_and_doctor_no_longer_reports_it(tmp_path: Path) -> None:
    e = Engine(tmp_path)
    b = e.backend()
    r = await fixer(e, b).run("start", yes=True, force=False)
    assert r["applied"] and r["still_found"] == []
    assert "webapp" in e.running_services()


async def test_a_fix_doctor_has_no_finding_for_does_nothing(tmp_path: Path) -> None:
    e = Engine(tmp_path)
    b = e.backend()
    await b.start()
    before = len(changing_calls(e))
    r = await fixer(e, b).run("gpu-restart", yes=True, force=False)
    assert not r["needed"] and not r["applied"] and len(changing_calls(e)) == before


async def test_readopt_takes_the_containers_values_and_keeps_the_old_settings(tmp_path: Path) -> None:
    e = Engine(tmp_path)
    b = e.backend()
    await b.start()  # the sample containers mount /data/media and /data/db, not the settings' folders
    f = fixer(e, b)
    before = f.cfg.path.read_text()
    plan = await f.run("readopt", yes=False, force=False)
    assert any("media_dir" in step and "/data/media" in step for step in plan["plan"])
    assert f.cfg.path.read_text() == before
    r = await f.run("readopt", yes=True, force=False)
    saved = config.load(f.cfg.path).installs["prod"]
    assert (saved.media_dir, saved.db_dir) == ("/data/media", "/data/db")
    assert (e.root / "config.toml.bak").read_text() == before
    assert r["still_found"] == []


async def test_a_fix_that_would_interrupt_processing_is_refused_without_force(tmp_path: Path) -> None:
    e = Engine(tmp_path, host_gpu=True)
    b = e.backend()
    await b.start("cpu")
    e.busy_tasks = 1
    b.install.gpu = "auto"
    b.save_mode_state("cpu-fallback nvidia-smi failed")
    with pytest.raises(Refused, match="busy"):
        await fixer(e, b).run("gpu-restart", yes=True, force=False)
    assert e.running_services() == ["broker", "db", "node-odx-1", "webapp", "worker"]
    assert e.mode_of(e.composed("up")[-1]) == "cpu"


async def test_the_backup_plan_names_the_dumps_it_would_delete(tmp_path: Path) -> None:
    e = Engine(tmp_path)
    b = e.backend()
    await b.start()
    folder = e.root / "backups"
    folder.mkdir()
    for day in range(1, 6):
        (folder / f"webodm-202601{day:02d}-000000-abc.dump").write_text("old")
    for p in folder.iterdir():  # old enough for doctor to suggest a new backup
        os.utime(p, (1_700_000_000, 1_700_000_000))
    r = await fixer(e, b).run("backup", yes=False, force=False)
    assert any("deletes webodm-20260101-000000-abc.dump" in step for step in r["plan"])
    assert len(list(folder.iterdir())) == 5


def test_an_unknown_fix_is_a_usage_error_that_lists_the_fixes() -> None:
    code, out, _ = run("fix", "everything", "--json")
    assert code == 2 and "start" in out and "readopt" in out
