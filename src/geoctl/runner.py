"""Running other programs (docker, git, bash): the one place Geoctl starts a process.

Backends take a Runner, so tests give them a fake one (tests/fakes.py) with scripted answers instead of putting
fake programs on PATH (which works differently on Windows).
"""

from __future__ import annotations

import asyncio
import contextlib
import os
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class Completed:
    args: tuple[str, ...]
    returncode: int
    stdout: str = ""
    stderr: str = ""
    timed_out: bool = False

    @property
    def ok(self) -> bool:
        return self.returncode == 0 and not self.timed_out


class Runner:
    """Runs a program without a shell and waits for it, up to a deadline.

    `stdin_file` feeds a file to the program's input and `stdout_file` writes its output to a file (binary, streamed:
    a database dump never passes through memory). The output file is made owner-only, since dumps hold password hashes.
    """

    async def run(
        self,
        args: Sequence[str],
        *,
        timeout: float | None = None,
        cwd: str | None = None,
        env: Mapping[str, str] | None = None,
        stdin: bytes | None = None,
        stdin_file: Path | None = None,
        stdout_file: Path | None = None,
    ) -> Completed:
        merged = None if env is None else {**os.environ, **env}
        with contextlib.ExitStack() as files:
            stdin_arg: Any = asyncio.subprocess.DEVNULL
            if stdin is not None:
                stdin_arg = asyncio.subprocess.PIPE
            elif stdin_file is not None:
                stdin_arg = files.enter_context(stdin_file.open("rb"))
            stdout_arg: Any = asyncio.subprocess.PIPE
            if stdout_file is not None:
                fd = os.open(stdout_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_BINARY", 0), 0o600)
                stdout_arg = files.enter_context(os.fdopen(fd, "wb"))
            try:
                proc = await asyncio.create_subprocess_exec(
                    *args, cwd=cwd, env=merged, stdin=stdin_arg, stdout=stdout_arg, stderr=asyncio.subprocess.PIPE
                )
            except FileNotFoundError:
                return Completed(tuple(args), 127, "", f"{args[0]}: not found")
            try:
                out, err = await asyncio.wait_for(proc.communicate(stdin), timeout)
            except TimeoutError:
                with contextlib.suppress(ProcessLookupError):
                    proc.kill()
                out, err = await proc.communicate()
                return Completed(
                    tuple(args),
                    proc.returncode if proc.returncode is not None else -1,
                    (out or b"").decode(errors="replace"),
                    err.decode(errors="replace"),
                    timed_out=True,
                )
        return Completed(
            tuple(args),
            proc.returncode if proc.returncode is not None else -1,
            (out or b"").decode(errors="replace"),
            err.decode(errors="replace"),
        )
