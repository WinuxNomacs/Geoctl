import json
import re
import sys
from pathlib import Path

import pytest

from geoctl.backends import docker, docker_backup
from geoctl.output import GeoctlError, Refused
from tests.engine import Engine


@pytest.fixture(autouse=True)
def nothing_listens(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(docker, "_listening", lambda port: False)


@pytest.fixture
async def running(tmp_path: Path) -> tuple[Engine, docker.DockerBackend]:
    e = Engine(tmp_path)
    b = e.backend()
    (e.webodm_dir / ".secret_key").write_text("the-secret\n")
    await b.start()
    return e, b


def dump_names(e: Engine) -> list[str]:
    return sorted(p.name for p in (e.root / "backups").glob("webodm-*.dump"))


async def test_a_backup_is_a_checked_dump_named_by_date_and_commit(
    running: tuple[Engine, docker.DockerBackend],
) -> None:
    e, b = running
    result = await docker_backup.backup(b)
    [name] = dump_names(e)
    assert re.fullmatch(r"webodm-\d{8}-\d{6}-5b3268a8\.dump", name)
    assert (e.root / "backups" / name).read_bytes() == b"PGDMP fake dump" and result["bytes"] == 15
    assert any("pg_restore" in c and "--list" in c for c in e.runner.calls)
    assert not list((e.root / "backups").glob("*.partial"))


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX permissions")
async def test_the_dump_and_the_secret_key_copy_are_owner_only(running: tuple[Engine, docker.DockerBackend]) -> None:
    e, b = running
    await docker_backup.backup(b)
    folder = e.root / "backups"
    assert (folder / dump_names(e)[0]).stat().st_mode & 0o077 == 0
    assert (folder / "secret_key").read_text() == "the-secret\n"
    assert (folder / "secret_key").stat().st_mode & 0o077 == 0


async def test_only_the_newest_dumps_are_kept(running: tuple[Engine, docker.DockerBackend]) -> None:
    e, b = running
    folder = e.root / "backups"
    folder.mkdir()
    for day in range(1, 7):
        (folder / f"webodm-202601{day:02d}-000000-abc.dump").write_text("old")
    result = await docker_backup.backup(b)
    names = dump_names(e)
    assert len(names) == 5 and "webodm-20260101-000000-abc.dump" not in names
    assert len(result["deleted"]) == 2 and Path(result["file"]).name in names


async def test_the_plugins_copied_with_a_dump_are_pruned_with_it(running: tuple[Engine, docker.DockerBackend]) -> None:
    e, b = running
    folder = e.root / "backups"
    for day in range(1, 7):
        (folder / f"webodm-202601{day:02d}-000000-abc.plugins").mkdir(parents=True)
        (folder / f"webodm-202601{day:02d}-000000-abc.dump").write_text("old")
    await docker_backup.backup(b)
    kept = sorted(p.name for p in folder.glob("*.plugins"))
    assert kept == [f"webodm-202601{day:02d}-000000-abc.plugins" for day in range(3, 7)]


async def test_a_backup_refuses_before_writing_when_the_disk_is_too_full(
    running: tuple[Engine, docker.DockerBackend], monkeypatch: pytest.MonkeyPatch
) -> None:
    e, b = running
    e.db_bytes = 10**12
    with pytest.raises(GeoctlError, match="not enough free space"):
        await docker_backup.backup(b)
    assert not any(c[3:4] == ("pg_dump",) for c in e.runner.calls if c[:2] == ("docker", "exec"))


async def test_a_backup_refuses_when_the_database_is_not_running(tmp_path: Path) -> None:
    e = Engine(tmp_path)
    b = e.backend()
    with pytest.raises(GeoctlError, match="is not running"):
        await docker_backup.backup(b)


async def test_a_failed_pg_dump_leaves_no_partial_file_and_keeps_the_older_dumps(
    running: tuple[Engine, docker.DockerBackend],
) -> None:
    e, b = running
    folder = e.root / "backups"
    folder.mkdir()
    (folder / "webodm-20260101-000000-abc.dump").write_text("old")
    e.pg_dump_fails = True
    with pytest.raises(GeoctlError, match="pg_dump failed"):
        await docker_backup.backup(b)
    assert sorted(p.name for p in folder.iterdir()) == ["webodm-20260101-000000-abc.dump"]


async def test_a_restore_stops_the_server_restores_and_starts_it_again(
    running: tuple[Engine, docker.DockerBackend],
) -> None:
    e, b = running
    dump = e.root / "x.dump"
    dump.write_bytes(b"PGDMP the one")
    await docker_backup.restore(b, dump)
    assert e.restored == [b"PGDMP the one"]
    stops = [c[2] for c in e.runner.calls if c[:2] == ("docker", "stop")]
    starts = [c[2] for c in e.runner.calls if c[:2] == ("docker", "start")]
    assert set(stops) == {"webapp-id", "worker-id"} and set(starts) >= {"webapp-id", "worker-id"}
    assert e.db.held == {"webodm_dev": b"PGDMP the one"}


async def test_a_restore_refuses_while_a_task_runs(running: tuple[Engine, docker.DockerBackend]) -> None:
    e, b = running
    dump = e.root / "x.dump"
    dump.write_bytes(b"PGDMP")
    e.busy_tasks = 1
    with pytest.raises(Refused):
        await docker_backup.restore(b, dump)
    assert e.restored == []


async def test_a_restore_refuses_a_file_that_is_not_a_dump_and_changes_nothing(
    running: tuple[Engine, docker.DockerBackend],
) -> None:
    e, b = running
    bad = e.root / "notes.txt"
    bad.write_text("hello")
    with pytest.raises(GeoctlError, match="not a readable dump"):
        await docker_backup.restore(b, bad)
    assert not e.runner.ran("docker", "stop") and not any("psql" in c and "-c" in c for c in e.runner.calls)


async def test_a_failed_restore_leaves_the_database_as_it_was_and_starts_the_server_again(
    running: tuple[Engine, docker.DockerBackend],
) -> None:
    e, b = running
    dump = e.root / "x.dump"
    dump.write_bytes(b"PGDMP")
    e.pg_restore_fails = True
    e.db.held["webodm_dev"] = b"PGDMP today's work"
    with pytest.raises(GeoctlError, match="the database is as it was"):
        await docker_backup.restore(b, dump)
    assert e.db.held == {"webodm_dev": b"PGDMP today's work"} and len(e.running_services()) == 5
    e.pg_restore_fails, e.db.swap_fails = False, True
    with pytest.raises(GeoctlError, match="could not swap"):
        await docker_backup.restore(b, dump)
    assert e.db.held == {"webodm_dev": b"PGDMP today's work"}


async def test_a_restore_works_when_an_earlier_one_was_cut_off_or_the_database_is_missing(
    running: tuple[Engine, docker.DockerBackend],
) -> None:
    e, b = running
    dump = e.root / "x.dump"
    dump.write_bytes(b"PGDMP the one")
    e.db.held = {"webodm_dev_geoctl_new": b"half", "webodm_dev_geoctl_old": b"old", "postgres": b""}
    await docker_backup.restore(b, dump)
    assert e.db.held == {"webodm_dev": b"PGDMP the one", "postgres": b""}


async def test_pruning_deletes_only_dumps_geoctl_named_and_never_the_one_a_rollback_needs(
    running: tuple[Engine, docker.DockerBackend],
) -> None:
    e, b = running
    folder = e.root / "backups"
    folder.mkdir()
    b.install.backup_keep = 1
    theirs = ["webodm-before-the-move.dump", "webodm-20200101-old-laptop.dump", "webodm-20200101-000000-keep me.dump"]
    needed, spare = "webodm-20200102-000000-abc.dump", "webodm-20200103-000000-abc.dump"
    for name in (*theirs, needed, spare):
        (folder / name).write_text("old")
    (e.root / "logs" / "last-upgrade.json").write_text(json.dumps({"backup": str(folder / needed)}))
    result = await docker_backup.backup(b)
    assert result["deleted"] == [spare]
    assert set(dump_names(e)) == {*theirs, needed, Path(result["file"]).name}


async def test_a_backup_never_deletes_the_dump_it_just_wrote(running: tuple[Engine, docker.DockerBackend]) -> None:
    e, b = running
    folder = e.root / "backups"
    folder.mkdir()
    b.install.backup_keep = 1
    (folder / "webodm-29990101-000000-abc.dump").write_text("written while the clock was wrong")
    assert Path((await docker_backup.backup(b))["file"]).exists()
