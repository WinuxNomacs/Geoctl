"""What a command answers, for a person (text) or a program (JSON with --json).

Every command returns a Result. Text output prints its lines; JSON output prints one object:
    {"ok": true, "command": "...", "data": {...}, "warnings": [...]}
or, when the command failed or refused:
    {"ok": false, "command": "...", "error": {"code": "...", "message": "..."}, "warnings": [...]}
with "refused": true in the error when Geoctl declined (exit code 3).
"""

from __future__ import annotations

import json
import sys
from dataclasses import dataclass, field
from typing import Any, TextIO

# Exit codes. A refusal (something is processing, a check failed) is not a crash: agents read the code to tell
# them apart.
EXIT_OK = 0
EXIT_ERROR = 1
EXIT_USAGE = 2
EXIT_REFUSED = 3


class GeoctlError(Exception):
    """A failure to report to the user: a short code for programs, a message for people."""

    exit_code = EXIT_ERROR

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class Refused(GeoctlError):
    """An action Geoctl declined to take, such as a stop while a task is processing."""

    exit_code = EXIT_REFUSED


@dataclass
class Result:
    """A command's answer; the CLI fills in `command` from what was typed."""

    data: dict[str, Any] = field(default_factory=dict)
    lines: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    command: str = ""


def result_doc(result: Result) -> dict[str, Any]:
    return {"ok": True, "command": result.command, "data": result.data, "warnings": result.warnings}


def error_doc(command: str, error: GeoctlError) -> dict[str, Any]:
    refused = {"refused": True} if isinstance(error, Refused) else {}
    said = {"code": error.code, "message": error.message, **refused}
    return {"ok": False, "command": command, "error": said, "warnings": []}


def emit(result: Result, as_json: bool, out: TextIO | None = None, err: TextIO | None = None) -> None:
    out = out or sys.stdout
    err = err or sys.stderr
    if as_json:
        out.write(json.dumps(result_doc(result), indent=2, sort_keys=True, default=str) + "\n")
        return
    for line in result.lines:
        out.write(line + "\n")
    for warning in result.warnings:
        err.write(f"geoctl: warning: {warning}\n")


def emit_error(
    command: str, error: GeoctlError, as_json: bool, out: TextIO | None = None, err: TextIO | None = None
) -> None:
    out = out or sys.stdout
    err = err or sys.stderr
    if as_json:
        out.write(json.dumps(error_doc(command, error), indent=2, sort_keys=True) + "\n")
        return
    err.write(f"geoctl: error: {error.message}\n")
