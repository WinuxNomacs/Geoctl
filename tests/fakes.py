"""Test doubles: a Runner that answers from rules instead of running programs."""

from __future__ import annotations

import json
import re
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from geoctl.runner import Completed, Runner

# An answer may be a coroutine, for a program that keeps running.
Answer = Completed | Callable[[tuple[str, ...]], Completed | Awaitable[Completed]]


@dataclass
class FakeRunner(Runner):
    """Answers each command from rules: the first rule whose prefix matches the command's start answers it.

    A command no rule matches fails the test, so nothing is run by accident. Every command is recorded in `calls`.
    """

    rules: list[tuple[tuple[str, ...], Answer]] = field(default_factory=list)
    calls: list[tuple[str, ...]] = field(default_factory=list)
    # The environment and folder each command was given, in the order of `calls`.
    envs: list[dict[str, str]] = field(default_factory=list)
    cwds: list[str | None] = field(default_factory=list)
    # (stdin_file, stdout_file) of each command. An answer that writes `stdout_file` reads it from here.
    files: list[tuple[Path | None, Path | None]] = field(default_factory=list)

    def on(
        self,
        *prefix: str,
        returncode: int = 0,
        stdout: str = "",
        stderr: str = "",
        timed_out: bool = False,
        answer: Callable[[tuple[str, ...]], Completed | Awaitable[Completed]] | None = None,
    ) -> FakeRunner:
        """Add a rule; a rule added later is tried first, so a test can override a default."""
        self.rules.insert(0, (prefix, answer or Completed(prefix, returncode, stdout, stderr, timed_out)))
        return self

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
        cmd = tuple(args)
        self.calls.append(cmd)
        self.envs.append(dict(env or {}))
        self.cwds.append(cwd)
        self.files.append((stdin_file, stdout_file))
        for prefix, answer in self.rules:
            if cmd[: len(prefix)] == prefix:
                if callable(answer):
                    said = answer(cmd)
                    return said if isinstance(said, Completed) else await said
                return Completed(cmd, answer.returncode, answer.stdout, answer.stderr, answer.timed_out)
        raise AssertionError(f"FakeRunner: no rule for {' '.join(cmd)}")

    async def spawn(self, args: Sequence[str], *, cwd: str | None = None) -> int | None:
        """Recorded like any command, as ("(spawn)", *args); a rule's return code 0 gives PID 4242, else None."""
        done = await self.run(["(spawn)", *args], cwd=cwd)
        return 4242 if done.ok else None

    async def run_as_admin(self, program: str, parameters: str, *, timeout: float | None = None) -> Completed:
        """Recorded and answered like any command, as ("(admin)", program, parameters)."""
        return await self.run(["(admin)", program, parameters], timeout=timeout)

    def ran(self, *prefix: str) -> bool:
        return any(c[: len(prefix)] == prefix for c in self.calls)


def docker_engine(runner: FakeRunner, containers: list[dict[str, Any]]) -> FakeRunner:
    """Answers `docker ps -aq --filter label=K=V ...` and `docker inspect <ids>` from these containers, as Docker would.

    The list is read at each call, so a test can change a container's state between commands.
    """

    def labels_match(c: dict[str, Any], filters: list[str]) -> bool:
        labels = c["Config"]["Labels"]
        for f in filters:
            kind, _, rest = f.partition("=")
            if kind == "name":
                if not re.search(rest, c["Name"].lstrip("/")):
                    return False
            elif kind == "publish":
                ports = (c.get("HostConfig") or {}).get("PortBindings") or {}
                if not any(b.get("HostPort") == rest for binds in ports.values() for b in binds or []):
                    return False
            else:
                key, _, value = rest.partition("=")
                if key not in labels or (value and labels[key] != value):
                    return False
        return True

    def ps(cmd: tuple[str, ...]) -> Completed:
        filters = [cmd[i + 1] for i, a in enumerate(cmd) if a == "--filter"]
        return Completed(cmd, 0, "\n".join(c["Id"] for c in containers if labels_match(c, filters)) + "\n")

    def inspect(cmd: tuple[str, ...]) -> Completed:
        ids = set(cmd[2:])
        found = [c for c in containers if c["Id"] in ids]
        if not found:
            return Completed(cmd, 1, "[]", "Error: No such object")
        return Completed(cmd, 0, json.dumps(found))

    runner.on("docker", "ps", answer=ps)
    runner.on("docker", "inspect", answer=inspect)
    return runner
