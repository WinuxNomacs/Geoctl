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
    """Runs a program without a shell and waits for it, up to a deadline."""

    async def run(
        self,
        args: Sequence[str],
        *,
        timeout: float | None = None,
        cwd: str | None = None,
        env: Mapping[str, str] | None = None,
        stdin: bytes | None = None,
    ) -> Completed:
        merged = None if env is None else {**os.environ, **env}
        try:
            proc = await asyncio.create_subprocess_exec(
                *args,
                cwd=cwd,
                env=merged,
                stdin=asyncio.subprocess.PIPE if stdin is not None else asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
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
                out.decode(errors="replace"),
                err.decode(errors="replace"),
                timed_out=True,
            )
        return Completed(
            tuple(args),
            proc.returncode if proc.returncode is not None else -1,
            out.decode(errors="replace"),
            err.decode(errors="replace"),
        )
