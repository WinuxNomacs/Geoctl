"""A made-up Postgres server: its databases by name, changed by the statements Geoctl gives psql, as Postgres would."""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from geoctl.runner import Completed

LIVE = "webodm_dev"


@dataclass
class Databases:
    held: dict[str, bytes] = field(default_factory=lambda: {LIVE: b"PGDMP fake dump"})
    swap_fails: bool = False

    @property
    def live(self) -> bytes | None:
        return self.held.get(LIVE)

    def psql(self, cmd: tuple[str, ...]) -> Completed:
        """Each -c in turn, stopping at the first that fails (ON_ERROR_STOP); with -1, all of them or none."""
        before = dict(self.held)
        out = ""
        for sql in [cmd[i + 1] for i, a in enumerate(cmd) if a in ("-c", "-tAc")]:
            error = self.run(sql)
            if error is None:
                out += "1\n" if self.held.get(sql.split("'")[1]) is not None else ""
            elif error:
                if "-1" in cmd:
                    self.held = before
                return Completed(cmd, 1, "", f"ERROR:  {error}")
        return Completed(cmd, 0, out)

    def run(self, sql: str) -> str | None:
        """What went wrong, or ""; None for a query."""
        if m := re.fullmatch(r"DROP DATABASE IF EXISTS (\w+) WITH \(FORCE\)", sql):
            self.held.pop(m[1], None)
        elif m := re.fullmatch(r"CREATE DATABASE (\w+)", sql):
            if m[1] in self.held:
                return f'database "{m[1]}" already exists'
            self.held[m[1]] = b""
        elif m := re.fullmatch(r"ALTER DATABASE (\w+) RENAME TO (\w+)", sql):
            if m[1] not in self.held or m[2] in self.held or (self.swap_fails and m[2] == LIVE):
                return f'cannot rename "{m[1]}"'
            self.held[m[2]] = self.held.pop(m[1])
        elif sql.startswith("SELECT 1 FROM pg_database"):
            return None
        elif not sql.startswith("SELECT pg_terminate_backend"):
            raise AssertionError(f"unexpected SQL: {sql}")
        return ""

    def load(self, cmd: tuple[str, ...], data: bytes) -> Completed:
        """pg_restore -d <name>."""
        name = cmd[cmd.index("-d") + 1]
        if name not in self.held:
            return Completed(cmd, 1, "", f'pg_restore: error: database "{name}" does not exist')
        self.held[name] = data
        return Completed(cmd, 0)
