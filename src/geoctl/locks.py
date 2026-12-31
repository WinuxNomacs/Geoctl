"""One changing command at a time for an install, whoever starts it: a person, an agent, the MCP server.

The operating system holds the lock and drops it when the process ends, however it ends, so there is never a stale one
to clear. The file says who holds it and stays there: deleting it would let two processes lock two different files.
"""

from __future__ import annotations

import contextlib
import json
import os
import sys
import time
from collections.abc import Iterator, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any

from geoctl.output import Refused

# Windows locks bytes, and nobody else may read a locked one: a byte far behind the text.
LOCKED_BYTE = 1 << 30


def _lock(fd: int) -> bool:
    try:
        if sys.platform == "win32":
            import msvcrt

            os.lseek(fd, LOCKED_BYTE, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return False
    return True


class Lock:
    """A lock on a file, until it is let go or the process ends. Programs this one starts do not hold it."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._fd: int | None = None

    def take(self, holder: dict[str, Any], wait: float = 0) -> bool:
        """Whether this process has it now; OSError when the file cannot be made. `wait`: seconds to keep trying."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT | getattr(os, "O_BINARY", 0), 0o600)
        until = time.monotonic() + wait
        while not _lock(fd):
            if time.monotonic() >= until:
                os.close(fd)
                return False
            time.sleep(0.05)
        self._fd = fd
        with contextlib.suppress(OSError):  # a full disk: the lock holds all the same
            os.ftruncate(fd, 0)
            os.lseek(fd, 0, os.SEEK_SET)
            os.write(fd, json.dumps(holder).encode())
        return True

    def let_go(self) -> None:
        if self._fd is not None:
            os.close(self._fd)
            self._fd = None

    def holder(self) -> dict[str, Any]:
        """What the last one to take it said about itself; empty when that does not read."""
        with contextlib.suppress(OSError, ValueError):
            said = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(said, dict):
                return said
        return {}


@contextlib.contextmanager
def only_one(folder: Path, names: Sequence[str], command: str) -> Iterator[None]:
    """Holds the locks named for as long as `command` runs; refuses when another command has one of them."""
    held: list[Lock] = []
    me = {"command": command, "pid": os.getpid(), "since": datetime.now().astimezone().isoformat(timespec="seconds")}
    try:
        for name in sorted(names):
            lock = Lock(folder / f"{name}.lock")
            try:
                taken = lock.take(me, wait=0.3)
            except OSError:  # a full or read-only disk must not stop a stop or a restore
                continue
            if not taken:
                other = lock.holder()
                what = f"geoctl {other['command']}" if other.get("command") else "another geoctl command"
                since = f" since {other['since']}, PID {other.get('pid')}" if other.get("since") else ""
                raise Refused("in_use", f"{what} is still at work here{since}: wait until it is done")
            held.append(lock)
        yield
    finally:
        for lock in held:
            lock.let_go()
