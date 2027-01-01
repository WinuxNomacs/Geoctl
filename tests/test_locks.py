"""One changing command at a time for an install."""

import io
import json
import subprocess
import sys
from pathlib import Path

import pytest

from geoctl import cli, config, locks
from geoctl.output import Refused
from tests.fakes import FakeRunner

HOLD = """
import os, sys, time
from pathlib import Path
from geoctl import locks
with locks.only_one(Path(sys.argv[1]), ["prod"], "upgrade"):
    print(os.getpid(), flush=True)
    time.sleep(60)
"""


def settings(tmp_path: Path, *names: str) -> Path:
    path = tmp_path / "config.toml"
    installs = {n: config.Install(name=n, webodm_dir=str(tmp_path / n)) for n in names}
    config.save(config.Config(path=path, installs=installs))
    return path


def run(path: Path, *argv: str) -> dict[str, dict[str, str]]:
    out = io.StringIO()
    cli.main(["--json", "--config", str(path), *argv], runner=FakeRunner(), out=out)
    doc: dict[str, dict[str, str]] = json.loads(out.getvalue())
    return doc


def test_a_second_changing_command_is_refused_and_told_what_runs_until_the_first_process_is_gone(
    tmp_path: Path,
) -> None:
    path = settings(tmp_path, "prod", "other")
    first = subprocess.Popen(  # noqa: S603
        [sys.executable, "-c", HOLD, str(tmp_path / "locks")], stdout=subprocess.PIPE, text=True
    )
    try:
        assert first.stdout
        pid = first.stdout.readline().strip()  # not first.pid: on Windows a venv's python.exe only starts the real one
        assert pid.isdigit()
        for command in (["stop"], ["restore", "x"], ["plugin", "install", "x"], ["fix", "start", "--yes"]):
            error = run(path, *command, "--install", "prod")["error"]
            assert error["code"] == "in_use" and error["refused"], command
            assert "geoctl upgrade is still at work" in error["message"] and f"PID {pid}" in error["message"]
        assert run(path, "stop", "--install", "other")["error"]["code"] != "in_use"
    finally:
        first.kill()
        first.wait()
        first.stdout and first.stdout.read()  # until the real one is gone too
    assert run(path, "stop", "--install", "prod")["error"]["code"] != "in_use"


def test_looking_is_never_refused(tmp_path: Path) -> None:
    path = settings(tmp_path, "prod")
    with locks.only_one(tmp_path / "locks", ["prod", "_settings"], "upgrade"):
        for command in (["installs"], ["status"], ["logs"], ["fix", "start"], ["splatnode", "status"]):
            try:
                doc = run(path, *command)
            except AssertionError as e:
                assert "no rule for docker" in str(e)  # it got past the lock, to Docker
                continue
            assert doc.get("error", {}).get("code") != "in_use", command


def test_two_installs_are_not_added_at_once_since_both_write_the_settings(tmp_path: Path) -> None:
    path = settings(tmp_path)
    with locks.only_one(tmp_path / "locks", ["_settings"], "adopt"):
        assert run(path, "adopt", "x")["error"]["code"] == "in_use"
        assert run(path, "install", str(tmp_path / "w"))["error"]["code"] == "in_use"


def test_a_lock_that_cannot_be_written_does_not_stop_the_command(tmp_path: Path) -> None:
    (tmp_path / "locks").write_text("a file where the folder should be")
    with locks.only_one(tmp_path / "locks", ["prod"], "stop"):
        pass


def test_a_command_that_fails_lets_go(tmp_path: Path) -> None:
    with pytest.raises(ValueError), locks.only_one(tmp_path, ["prod"], "stop"):
        raise ValueError
    with (
        locks.only_one(tmp_path, ["prod"], "start"),
        pytest.raises(Refused),
        locks.only_one(tmp_path, ["prod"], "stop"),
    ):
        pass
