"""The `geoctl` command: parses the arguments, runs one command, prints its Result as text or JSON."""

from __future__ import annotations

import argparse
import asyncio
import sys
from collections.abc import Callable, Coroutine, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TextIO

from geoctl import __version__, config
from geoctl.output import EXIT_OK, EXIT_USAGE, GeoctlError, Result, emit, emit_error
from geoctl.runner import Runner


@dataclass
class Context:
    args: argparse.Namespace
    config_path: Path
    runner: Runner

    def load_config(self) -> config.Config:
        return config.load(self.config_path)


Handler = Callable[[Context], Coroutine[Any, Any, Result]]


async def cmd_installs(ctx: Context) -> Result:
    cfg = ctx.load_config()
    result = Result(
        data={
            "config": str(cfg.path),
            "installs": {name: install.to_table() for name, install in sorted(cfg.installs.items())},
        },
    )
    if not cfg.installs:
        result.lines.append(f"No install is set up yet ({cfg.path}). Run `geoctl discover`, then `geoctl adopt`.")
    for name, install in sorted(cfg.installs.items()):
        result.lines.append(f"{name}: {install.kind}, {install.webodm_dir or '(no folder)'}, port {install.port}")
    return result


async def cmd_config_path(ctx: Context) -> Result:
    return Result(
        data={"path": str(ctx.config_path), "exists": ctx.config_path.exists()},
        lines=[str(ctx.config_path)],
    )


class _Parser(argparse.ArgumentParser):
    """Raises instead of exiting, so a usage error is reported like any other (as JSON with --json)."""

    def error(self, message: str) -> None:  # type: ignore[override]
        raise _UsageError(message)


class _UsageError(Exception):
    pass


def build_parser() -> argparse.ArgumentParser:
    common = _Parser(add_help=False)
    common.add_argument(
        "--json", action="store_true", default=argparse.SUPPRESS, help="print one JSON object instead of text"
    )
    common.add_argument(
        "--config",
        metavar="FILE",
        default=argparse.SUPPRESS,
        help="the settings file (default: the user's, or GEOCTL_CONFIG)",
    )

    parser = _Parser(
        prog="geoctl", parents=[common], description="Install, run, back up, upgrade and troubleshoot WebODM installs."
    )
    parser.add_argument("--version", action="version", version=f"geoctl {__version__}")
    sub = parser.add_subparsers(dest="command", metavar="<command>", parser_class=_Parser)

    p = sub.add_parser("installs", parents=[common], help="list the installs Geoctl manages")
    p.set_defaults(handler=cmd_installs)

    p = sub.add_parser("config", parents=[common], help="Geoctl's settings file")
    config_sub = p.add_subparsers(dest="config_command", metavar="<what>", parser_class=_Parser, required=True)
    q = config_sub.add_parser("path", parents=[common], help="print where the settings file is")
    q.set_defaults(handler=cmd_config_path)

    return parser


def _command_name(args: argparse.Namespace) -> str:
    return " ".join(w for w in (getattr(args, "command", None), getattr(args, "config_command", None)) if w)


def main(
    argv: Sequence[str] | None = None,
    *,
    runner: Runner | None = None,
    out: TextIO | None = None,
    err: TextIO | None = None,
) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    as_json = "--json" in argv
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except _UsageError as e:
        emit_error("", GeoctlError("usage", str(e)), as_json, out, err)
        return EXIT_USAGE
    handler: Handler | None = getattr(args, "handler", None)
    if handler is None:
        parser.print_help(out or sys.stdout)
        return EXIT_USAGE
    path = Path(args.config) if getattr(args, "config", None) else config.default_path()
    ctx = Context(args=args, config_path=path, runner=runner or Runner())
    command = _command_name(args)
    try:
        result = asyncio.run(handler(ctx))
    except GeoctlError as e:
        emit_error(command, e, as_json, out, err)
        return e.exit_code
    result.command = command
    emit(result, as_json, out, err)
    return EXIT_OK
