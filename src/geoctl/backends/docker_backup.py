"""Backups of a Docker install's database: pg_dump into the install's backup folder, and pg_restore from one.

Media (task files) is not copied: upgrades change code and the database, not task files. A dump holds the accounts'
password hashes, so it and the copy of WebODM's .secret_key are made owner-only.
"""

from __future__ import annotations

import shutil
from datetime import datetime
from pathlib import Path
from typing import Any

from geoctl.backends.docker import DockerBackend
from geoctl.output import GeoctlError

DB_NAME = "webodm_dev"
DB_USER = "postgres"
DUMP_GLOB = "webodm-*.dump"
# A dump is smaller than the database; twice its size, plus 10 MB, leaves room to spare (as wo.sh).
SPACE_FACTOR = 2
SPACE_EXTRA = 10 * 1024 * 1024
DUMP_TIMEOUT = 3600


def dumps(folder: Path) -> list[Path]:
    """The complete dumps, oldest first (the names start with the date)."""
    return sorted(folder.glob(DUMP_GLOB)) if folder.is_dir() else []


def plugins_folder(dump: Path) -> Path:
    """Where an upgrade keeps the plugins it changed, next to its dump and pruned with it."""
    return dump.with_suffix(".plugins")


async def _db(b: DockerBackend) -> dict[str, Any]:
    db = (await b.containers()).get("db")
    if db is None or not b.running(db):
        raise GeoctlError("db_not_running", "WebODM's database (db) is not running: geoctl start first")
    return db


def _backup_dir(b: DockerBackend) -> Path:
    if not b.install.backup_dir:
        raise GeoctlError("no_backup_dir", f"install {b.install.name} has no backup_dir in the settings")
    return Path(b.install.backup_dir)


async def backup(b: DockerBackend, commit: str | None = None) -> dict[str, Any]:
    """`commit` names the dump: the commit whose schema the database has (an upgrade dumps after pulling new code)."""
    folder = _backup_dir(b)
    await b.require_docker()
    db = await _db(b)
    folder.mkdir(parents=True, exist_ok=True)
    size = await b.docker(
        "exec", db["Id"], "psql", "-U", DB_USER, "-d", DB_NAME, "-tAc", "select pg_database_size(current_database())"
    )
    if not size.ok or not size.stdout.strip().isdigit():
        raise GeoctlError("db_size", "could not read the database's size")
    need = int(size.stdout.strip()) * SPACE_FACTOR + SPACE_EXTRA
    free = shutil.disk_usage(folder).free
    if free < need:
        raise GeoctlError(
            "disk_full",
            f"not enough free space in {folder} for a dump: {free // 1024} KB free, {need // 1024} KB needed",
        )
    commit = (commit or await b.commit() or "unknown")[:8]
    name = f"webodm-{datetime.now().strftime('%Y%m%d-%H%M%S')}-{commit}.dump"
    final = folder / name
    part = folder / (name + ".partial")
    b.say(f"dumping the database to {final}")
    part.unlink(missing_ok=True)
    part.touch(mode=0o600)  # owner-only before anything is written: the dump holds password hashes
    done = await b.runner.run(
        ["docker", "exec", db["Id"], "pg_dump", "-U", DB_USER, "-Fc", DB_NAME], timeout=DUMP_TIMEOUT, stdout_file=part
    )
    if not done.ok or not part.exists() or part.stat().st_size == 0:
        part.unlink(missing_ok=True)
        b.log_action("backup result=failed reason=pg_dump")
        raise GeoctlError(
            "pg_dump",
            "pg_dump failed; older dumps are kept" + (f": {done.stderr.strip()}" if done.stderr.strip() else ""),
        )
    check = await b.runner.run(
        ["docker", "exec", "-i", db["Id"], "pg_restore", "--list"], timeout=DUMP_TIMEOUT, stdin_file=part
    )
    if not check.ok:
        part.unlink(missing_ok=True)
        b.log_action("backup result=failed reason=unreadable")
        raise GeoctlError("unreadable", "the dump does not read back (pg_restore --list); older dumps are kept")
    part.replace(final)
    secret = Path(b.install.webodm_dir) / ".secret_key"
    kept = folder / "secret_key"
    if secret.exists() and (not kept.exists() or kept.read_bytes() != secret.read_bytes()):
        try:
            tmp = folder / "secret_key.tmp"
            tmp.unlink(missing_ok=True)
            tmp.touch(mode=0o600)
            tmp.write_bytes(secret.read_bytes())
            tmp.replace(kept)
        except OSError as e:
            b.note(f"could not copy .secret_key to {folder}: {e}")
    deleted = []
    existing = dumps(folder)
    for old in existing[: max(0, len(existing) - b.install.backup_keep)]:
        old.unlink()
        shutil.rmtree(plugins_folder(old), ignore_errors=True)
        deleted.append(old.name)
        b.say(f"deleted the old dump {old.name}")
    b.log_action(f"backup result=ok file={final}")
    return {"file": str(final), "bytes": final.stat().st_size, "deleted": deleted}


async def restore(b: DockerBackend, dump: Path, force: bool = False) -> dict[str, Any]:
    if not dump.is_file():
        raise GeoctlError("no_file", f"no file {dump}")
    await b.require_docker()
    db = await _db(b)
    await b.require_idle("restoring the database", force)
    if not await readable(b, db, dump):
        raise GeoctlError("unreadable", f"{dump} is not a readable dump")
    containers = await b.containers()
    for service in ("webapp", "worker"):
        if service in containers:
            await b.docker("stop", containers[service]["Id"], timeout=120)
    b.say(f"restoring the database from {dump}")
    if not await load_dump(b, db, dump):
        b.log_action(f"restore result=failed file={dump}")
        raise GeoctlError(
            "restore_failed",
            f"the restore failed: the server and workers are left stopped; run geoctl restore {dump} again",
        )
    for service in ("webapp", "worker"):
        if service in containers:
            await b.docker("start", containers[service]["Id"], timeout=120)

    async def ready() -> bool:
        code = await b.url_code()
        return code is not None and 200 <= code < 400

    if not await b.wait_for(b.install.ready_timeout, ready):
        raise GeoctlError("not_ready", "WebODM did not answer after the restore: see geoctl logs")
    b.log_action(f"restore result=ok file={dump}")
    return {"restored_from": str(dump)}


async def readable(b: DockerBackend, db: dict[str, Any], dump: Path) -> bool:
    listed = await b.runner.run(
        ["docker", "exec", "-i", db["Id"], "pg_restore", "--list"], timeout=DUMP_TIMEOUT, stdin_file=dump
    )
    return listed.ok


async def load_dump(b: DockerBackend, db: dict[str, Any], dump: Path) -> bool:
    """Replaces the database with the dump's. Nothing else may use the database meanwhile."""
    drop = await b.docker(
        "exec",
        db["Id"],
        "psql",
        "-U",
        DB_USER,
        "-d",
        "postgres",
        "-v",
        "ON_ERROR_STOP=1",
        "-q",
        "-c",
        f"DROP DATABASE IF EXISTS {DB_NAME} WITH (FORCE)",
        "-c",
        f"CREATE DATABASE {DB_NAME}",
    )
    done = (
        drop.ok
        and (
            await b.runner.run(
                ["docker", "exec", "-i", db["Id"], "pg_restore", "-U", DB_USER, "-d", DB_NAME, "--exit-on-error"],
                timeout=DUMP_TIMEOUT,
                stdin_file=dump,
            )
        ).ok
    )
    return done
