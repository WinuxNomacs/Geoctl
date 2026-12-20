"""Test doubles: a Runner that answers from rules instead of running programs."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field

from geoctl.runner import Completed, Runner

Answer = Completed | Callable[[tuple[str, ...]], Completed]


@dataclass
class FakeRunner(Runner):
    """Answers each command from rules: the first rule whose prefix matches the command's start answers it.

    A command no rule matches fails the test, so nothing is run by accident. Every command is recorded in `calls`.
    """

    rules: list[tuple[tuple[str, ...], Answer]] = field(default_factory=list)
    calls: list[tuple[str, ...]] = field(default_factory=list)

    def on(
        self,
        *prefix: str,
        returncode: int = 0,
        stdout: str = "",
        stderr: str = "",
        timed_out: bool = False,
        answer: Callable[[tuple[str, ...]], Completed] | None = None,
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
    ) -> Completed:
        cmd = tuple(args)
        self.calls.append(cmd)
        for prefix, answer in self.rules:
            if cmd[: len(prefix)] == prefix:
                if callable(answer):
                    return answer(cmd)
                return Completed(cmd, answer.returncode, answer.stdout, answer.stderr, answer.timed_out)
        raise AssertionError(f"FakeRunner: no rule for {' '.join(cmd)}")

    def ran(self, *prefix: str) -> bool:
        return any(c[: len(prefix)] == prefix for c in self.calls)
