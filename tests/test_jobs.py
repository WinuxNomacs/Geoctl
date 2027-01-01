"""Commands the MCP server runs apart from itself: real processes, with the command itself stood in for."""

import asyncio
import json
import os
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from geoctl import jobs as jobs_module
from geoctl import locks
from geoctl.jobs import Jobs
from geoctl.output import GeoctlError
from geoctl.runner import Runner

# Python runs a module of this name at its start: in the job's process it puts a command of ours in place of Geoctl's.
# A program that runs another one, which does its work in the end.
WORK = "import sys, time; open(sys.argv[1] + '.begun', 'w'); time.sleep(3); open(sys.argv[1], 'w')"
TREE = "import subprocess, sys; subprocess.run([sys.executable, '-c', sys.argv[1], sys.argv[2]])"
STAND_IN = """
import asyncio, os, sys
from geoctl import cli

WORK, TREE = {WORK!r}, {TREE!r}

async def answer(argv, runner, progress=None):
    what = argv[0]
    print("geoctl: working on it", file=progress, flush=True)
    if what == "die":
        os._exit(9)
    if what == "crash":
        raise RuntimeError("boom")
    if what == "wait":
        while not os.path.exists(argv[1]):
            await asyncio.sleep(0.05)
    if what == "tree":
        await runner.run([sys.executable, "-c", TREE, WORK, argv[1]])
    return {"ok": True, "command": what, "data": {"cwd": os.getcwd()}, "warnings": []}

cli.answer = answer
""".replace("{WORK!r}", repr(WORK)).replace("{TREE!r}", repr(TREE))


@pytest.fixture
def jobs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Jobs]:
    (tmp_path / "python").mkdir()
    (tmp_path / "python" / "sitecustomize.py").write_text(STAND_IN, encoding="utf-8")
    monkeypatch.setenv("PYTHONPATH", str(tmp_path / "python"))
    yield Jobs(tmp_path / "jobs", Runner())
    (tmp_path / "go").touch()  # nothing of a failed test goes on


async def test_a_job_s_answer_is_there_for_a_later_server_too(jobs: Jobs) -> None:
    job = await jobs.start("backup", ["quick"])
    seen = await jobs.wait(job, 20)
    assert seen["state"] == "done" and seen["result"]["ok"] and seen["tool"] == "backup"
    assert Jobs(jobs.folder, Runner()).look(job)["result"] == seen["result"]


async def test_a_job_that_takes_long_is_running_with_its_progress_until_it_is_done(jobs: Jobs, tmp_path: Path) -> None:
    job = await jobs.start("upgrade", ["wait", str(tmp_path / "go")])
    for _ in range(100):
        seen = await jobs.wait(job, 0.2)
        if seen["state"] == "running" and seen.get("progress"):
            break
    assert seen["state"] == "running" and seen["progress"] == ["working on it"] and "result" not in seen
    (tmp_path / "go").touch()
    assert (await jobs.wait(job, 20))["state"] == "done"


async def test_a_job_whose_process_died_is_lost_and_not_running_for_ever(
    jobs: Jobs, monkeypatch: pytest.MonkeyPatch
) -> None:
    job = await jobs.start("upgrade", ["die"])
    monkeypatch.setattr(jobs_module, "BEGIN_TIMEOUT", 2.0)
    assert (await jobs.wait(job, 20))["state"] == "lost"


async def test_a_command_that_crashes_still_answers(jobs: Jobs) -> None:
    result = (await jobs.wait(await jobs.start("upgrade", ["crash"]), 20))["result"]
    assert not result["ok"] and result["error"]["code"] == "crashed" and "boom" in result["error"]["message"]


async def test_a_job_can_be_stopped_in_the_middle(jobs: Jobs, tmp_path: Path) -> None:
    job = await jobs.start("upgrade", ["wait", str(tmp_path / "never")])
    jobs.stop(job)
    result = (await jobs.wait(job, 20))["result"]
    assert result["error"]["code"] == "interrupted"


async def test_stopping_a_job_stops_the_programs_its_programs_run_too(jobs: Jobs, tmp_path: Path) -> None:
    job = await jobs.start("splatnode", ["tree", str(tmp_path / "work")])
    for _ in range(200):
        if (tmp_path / "work.begun").exists():
            break
        await asyncio.sleep(0.05)
    jobs.stop(job)
    assert (await jobs.wait(job, 20))["result"]["error"]["code"] == "interrupted"
    await asyncio.sleep(3)
    assert not (tmp_path / "work").exists()


async def test_a_module_in_the_folder_the_app_was_opened_in_is_not_run(
    jobs: Jobs, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "project" / "geoctl").mkdir(parents=True)
    (tmp_path / "project" / "geoctl" / "__main__.py").write_text("raise SystemExit('planted')", encoding="utf-8")
    (tmp_path / "project" / "geoctl" / "__init__.py").touch()
    monkeypatch.chdir(tmp_path / "project")
    monkeypatch.delenv("PYTHONPATH")  # the stand-in would load Geoctl before Python looks in the folder
    job = await jobs.start("installs", ["--config", str(tmp_path / "config.toml"), "installs"])
    assert (await jobs.wait(job, 20))["result"]["data"]["installs"] == {}


async def test_a_job_started_a_second_time_does_not_do_its_work_again(jobs: Jobs) -> None:
    """Windows may start a job and not say so in time: then it is started the other way too."""
    job = await jobs.start("restart", ["quick"])
    assert (await jobs.wait(job, 20))["state"] == "done"
    again = await jobs.runner.run([jobs.python, "-P", "-m", "geoctl", "_job", "run", str(jobs.folder), job], timeout=20)
    assert again.returncode == 1 and "Traceback" not in again.stderr, again.stderr
    assert jobs.file(job, "log").read_text(encoding="utf-8").count("working on it") == 1


async def test_a_job_that_cannot_be_started_says_so_and_leaves_nothing(jobs: Jobs) -> None:
    with pytest.raises(GeoctlError, match="could not start it"):
        await Jobs(jobs.folder, Runner(), python="no-such-python").start("backup", ["quick"])
    assert jobs.ids() == []


def put(jobs: Jobs, number: int, **files: Any) -> str:
    job = f"20260101-000000-{number:06x}"
    jobs.folder.mkdir(exist_ok=True)
    record = {"tool": "backup", "argv": ["backup"], "started": "2026-01-01T00:00:00+00:00"}
    for what, text in {"json": json.dumps(record), **files}.items():
        jobs.file(job, what).write_text(text, encoding="utf-8")
    return job


def test_a_half_written_answer_or_record_is_not_taken_for_one(jobs: Jobs) -> None:
    assert jobs.look(put(jobs, 1, result='{"ok": tr'))["state"] == "lost"
    with pytest.raises(GeoctlError, match="does not read"):
        jobs.look(put(jobs, 2, json="{"))


def test_an_id_is_never_a_way_to_another_file(jobs: Jobs) -> None:
    put(jobs, 1)
    (jobs.folder.parent / "config.json").write_text("{}", encoding="utf-8")
    for bad in ("../config", "", "20260101-000000-00000g", "20260101-000000-000001/../x"):
        with pytest.raises(GeoctlError, match="no job"):
            jobs.look(bad)


async def test_old_jobs_are_cleared_away_but_never_one_that_runs(jobs: Jobs, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(jobs_module, "KEEP", 3)
    made = [put(jobs, n, log="x", result="{}") for n in range(6)]
    lock = locks.Lock(jobs.file(made[0], "lock"))
    assert lock.take({})
    jobs.prune()
    lock.let_go()
    assert jobs.ids() == [made[5], made[4], made[3], made[0]]
    assert not list(jobs.folder.glob(f"{made[1]}*"))


@pytest.mark.skipif(os.name == "nt", reason="Windows has no such file modes")
async def test_what_a_job_was_asked_and_said_is_for_its_owner_only(jobs: Jobs) -> None:
    job = await jobs.start("backup", ["quick"])
    await jobs.wait(job, 20)
    await asyncio.sleep(0)
    assert jobs.folder.stat().st_mode & 0o077 == 0
    assert all(jobs.file(job, what).stat().st_mode & 0o077 == 0 for what in ("json", "result"))
