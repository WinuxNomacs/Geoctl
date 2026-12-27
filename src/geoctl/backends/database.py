"""What the Docker and the native backends share about WebODM's database: which dumps a backup may delete, and putting
a dump in the live database's place without a moment in which neither is there."""

from __future__ import annotations

import json
import re
import tempfile
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from geoctl.output import GeoctlError
from geoctl.runner import Completed

DB_NAME = "webodm_dev"
DB_USER = "postgres"
NEW_DB = DB_NAME + "_geoctl_new"
OLD_DB = DB_NAME + "_geoctl_old"
DUMP_TIMEOUT = 3600
# The names Geoctl gives its dumps: the time, then the commit (Docker) or the version (native). Any other file in the
# folder, a dump someone named by hand included, is not Geoctl's to delete.
DUMP_NAME = re.compile(r"^webodm-\d{8}-\d{6}-(?:[0-9a-f]{1,40}|\d+(?:\.\d+)+|unknown)\.dump$")


def dumps(folder: Path) -> list[Path]:
    """Geoctl's complete dumps, oldest first (the names start with the date)."""
    return sorted(p for p in folder.glob("webodm-*.dump") if DUMP_NAME.match(p.name)) if folder.is_dir() else []


def recorded_dumps(record: Path) -> list[str]:
    """The names of the dumps the last upgrade's record needs: the one `rollback` restores, and the one an unfinished
    rollback made of the work since the upgrade."""
    try:
        doc = json.loads(record.read_text(encoding="utf-8"))
        return [Path(str(doc[key])).name for key in ("backup", "dump", "before") if doc.get(key)]
    except (OSError, ValueError, AttributeError):
        return []


def to_prune(folder: Path, keep: int, *needed: str) -> list[Path]:
    """The dumps beyond the newest `keep`, without those named in `needed`."""
    existing = dumps(folder)
    return [d for d in existing[: max(0, len(existing) - keep)] if d.name not in needed]


def require_writable(folder: Path, what: str) -> None:
    """Fails now, before anything is downloaded or stopped, when a file cannot be written in this folder."""
    try:
        folder.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryFile(dir=folder):
            pass
    except OSError as e:
        raise GeoctlError("not_writable", f"cannot write in the {what} folder {folder}: {e}") from None


def looks_like_a_dump(dump: Path) -> bool:
    try:
        with dump.open("rb") as f:
            return f.read(5) == b"PGDMP"
    except OSError as e:
        raise GeoctlError("no_dump", f"cannot read the upgrade's dump ({e}): nothing was changed") from None


async def back_up_first(
    backup: Callable[[], Awaitable[dict[str, Any]]],
    force: bool,
    say: Callable[[str], None],
    note: Callable[[str], None],
) -> str:
    """A dump of the work since the upgrade, which a rollback is about to replace. Its file; "" when forced without."""
    say("a backup first: the rollback puts back the database from before the upgrade")
    try:
        return str((await backup())["file"])
    except GeoctlError as e:
        if not force:
            raise GeoctlError(
                e.code,
                f"could not back up the work since the upgrade ({e.message}): nothing was changed. --force rolls back "
                "without it",
            ) from None
        note(f"rolling back without a backup of the work since the upgrade ({e.message})")
        return ""


def write_whole(path: Path, text: str) -> None:
    """Through a temporary file, so a failed write leaves the old one."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(path)


async def replace_database(
    psql: Callable[[list[str]], Awaitable[Completed]], load: Callable[[str], Awaitable[Completed]]
) -> str:
    """Loads a dump into a new database, then swaps it in by renaming both in one transaction. What went wrong, or "".
    Whatever fails, the live database is still there, as it was. WebODM must be stopped meanwhile."""

    def why(done: Completed, what: str) -> str:
        return f"{what}: {(done.stderr.strip().splitlines() or [f'exit {done.returncode}'])[-1]}"

    def drop(name: str) -> list[str]:
        return ["-c", f"DROP DATABASE IF EXISTS {name} WITH (FORCE)"]

    made = await psql([*drop(NEW_DB), *drop(OLD_DB), "-c", f"CREATE DATABASE {NEW_DB}"])
    if not made.ok:
        return why(made, "could not make a database for the dump")
    loaded = await load(NEW_DB)
    if not loaded.ok:
        await psql(drop(NEW_DB))
        return why(loaded, "pg_restore failed")
    live = await psql(["-tAc", f"SELECT 1 FROM pg_database WHERE datname = '{DB_NAME}'"])  # noqa: S608 (a constant)
    end_sessions = f"SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = '{DB_NAME}'"  # noqa: S608
    swap = ["-1", "-c", end_sessions]
    if not live.ok or live.stdout.strip():
        swap += ["-c", f"ALTER DATABASE {DB_NAME} RENAME TO {OLD_DB}"]
    swapped = await psql([*swap, "-c", f"ALTER DATABASE {NEW_DB} RENAME TO {DB_NAME}"])
    if not swapped.ok:
        await psql(drop(NEW_DB))
        return why(swapped, "could not swap the databases")
    await psql(drop(OLD_DB))  # left behind if this fails: the next restore removes it
    return ""
