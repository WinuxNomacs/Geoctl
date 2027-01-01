"""`geoctl mcp`: Geoctl's commands for AI apps, over the Model Context Protocol on stdin and stdout: no network.

Our own small part of the protocol: a server that has tools and nothing else needs few messages. It answers both of the
protocol's eras: 2026-07-28 (every request names its version, no handshake) and the ones before it (`initialize` first).
What each tool does is in mcp_tools.py; how a command outlives this server, in jobs.py.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import queue
import sys
import threading
import traceback
from collections.abc import Callable
from pathlib import Path
from typing import Any

from geoctl import __version__, config, mcp_tools
from geoctl.jobs import Jobs, error
from geoctl.output import EXIT_OK, GeoctlError
from geoctl.runner import Runner

MODERN = ("2026-07-28",)
LEGACY = ("2025-11-25", "2025-06-18", "2024-11-05")
META = "io.modelcontextprotocol/"
SERVER = {"name": "geoctl", "title": "Geoctl", "version": __version__}
MAX_LINE = 4 * 1024 * 1024
LIST_TTL = 3_600_000  # ms: the tools change only with Geoctl itself

PARSE_ERROR, INVALID_REQUEST, NO_METHOD, INVALID_PARAMS, INTERNAL = -32700, -32600, -32601, -32602, -32603
UNSUPPORTED_VERSION = -32022
Message = dict[str, Any]


class ProtocolError(Exception):
    def __init__(self, code: int, message: str, data: Any = None) -> None:
        super().__init__(message)
        self.error = {"code": code, "message": message} | ({} if data is None else {"data": data})


class Server:
    """Answers messages. `send` gets each answer; nothing here knows about pipes."""

    def __init__(
        self,
        send: Callable[[Message], None],
        jobs: Jobs,
        runner: Runner,
        *,
        options: list[str] | None = None,
        platform: str = sys.platform,
        wait: float = mcp_tools.WAIT,
    ) -> None:
        self.send = send
        self.jobs = jobs
        self.runner = runner
        self.options = options or []  # --config and --install, as `geoctl mcp` got them
        self.tools = mcp_tools.available(platform)
        self.wait = wait
        self.at_work: dict[str | int, asyncio.Task[None]] = {}
        self.starting: set[asyncio.Task[str]] = set()

    def receive(self, line: bytes) -> None:
        """One message; a request is answered by a task of its own, so that a slow one holds up no other."""
        try:
            message = json.loads(line)
        except (ValueError, RecursionError):
            return self.fail(None, PARSE_ERROR, "not valid JSON")
        if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
            return self.fail(None, INVALID_REQUEST, "not a JSON-RPC 2.0 message")
        method, params, id_ = message.get("method"), message.get("params", {}), message.get("id")
        if not isinstance(method, str):
            if "result" in message or "error" in message:
                return None  # an answer, and this server asks nothing
            return self.fail(None, INVALID_REQUEST, "no method")
        if "id" not in message:
            if method == "notifications/cancelled" and isinstance(params, dict):
                self.cancel(params.get("requestId"))
            return None
        if isinstance(id_, bool) or not isinstance(id_, str | int):
            return self.fail(None, INVALID_REQUEST, "an id is a string or a whole number")
        if id_ in self.at_work:
            return self.fail(id_, INVALID_REQUEST, "this id is in use")
        if not isinstance(params, dict):
            return self.fail(id_, INVALID_PARAMS, "params should be an object")
        task = asyncio.get_running_loop().create_task(self.reply(id_, method, params))
        self.at_work[id_] = task
        task.add_done_callback(lambda _: self.at_work.pop(id_, None))
        return None

    def fail(self, id_: str | int | None, code: int, message: str) -> None:
        self.send({"jsonrpc": "2.0", "id": id_, "error": {"code": code, "message": message}})

    def cancel(self, id_: Any) -> None:
        """Nobody waits for this answer any more. A job it started goes on."""
        if isinstance(id_, str | int) and (task := self.at_work.get(id_)):
            task.cancel()

    async def reply(self, id_: str | int, method: str, params: Message) -> None:
        answer: Message = {"jsonrpc": "2.0", "id": id_}
        try:
            modern = self.era(method, params)
            result = await self.handle(method, params)
            if modern:
                result = {"resultType": "complete", **result, "_meta": {META + "serverInfo": SERVER}}
                if method in ("tools/list", "server/discover"):
                    result |= {"ttlMs": LIST_TTL, "cacheScope": "private"}
            answer["result"] = result
        except ProtocolError as e:
            answer["error"] = e.error
        except Exception as e:  # every request is answered, whatever goes wrong
            traceback.print_exc(file=sys.stderr)
            answer["error"] = {"code": INTERNAL, "message": f"{type(e).__name__}: {e}"}
        self.send(answer)

    def era(self, method: str, params: Message) -> bool:
        """Whether a request is of the protocol without a handshake."""
        meta = params.get("_meta")
        version = meta.get(META + "protocolVersion") if isinstance(meta, dict) else None
        if version is None:
            if method == "server/discover":
                raise ProtocolError(INVALID_PARAMS, f"_meta needs {META}protocolVersion")
            return False
        if version not in MODERN:
            data = {"supported": list(MODERN), "requested": version}
            raise ProtocolError(UNSUPPORTED_VERSION, "Unsupported protocol version", data)
        if not isinstance(meta, dict) or not isinstance(meta.get(META + "clientCapabilities"), dict):
            raise ProtocolError(INVALID_PARAMS, f"_meta needs {META}clientCapabilities")
        return True

    async def handle(self, method: str, params: Message) -> Message:
        about = {"capabilities": {"tools": {}}, "instructions": mcp_tools.INSTRUCTIONS}
        if method == "initialize":
            asked = params.get("protocolVersion")
            return {"protocolVersion": asked if asked in LEGACY else LEGACY[0], "serverInfo": SERVER, **about}
        if method == "server/discover":
            return {"supportedVersions": list(MODERN), **about}
        if method == "ping":
            return {}
        if method == "tools/list":
            if params.get("cursor"):
                raise ProtocolError(INVALID_PARAMS, "there is only one page")
            return {"tools": [t.listed() for t in self.tools.values()]}
        if method == "tools/call":
            tool, args = self.tools.get(str(params.get("name"))), params.get("arguments", {})
            if tool is None:
                raise ProtocolError(INVALID_PARAMS, f"no tool {params.get('name')!r}")
            if not isinstance(args, dict):
                raise ProtocolError(INVALID_PARAMS, "arguments should be an object")
            return content(await self.call(tool, args))
        raise ProtocolError(NO_METHOD, f"no method {method!r}")

    # --- the tools ----------------------------------------------------------------------------------------------------

    async def call(self, tool: mcp_tools.Tool, args: Message) -> Message | str:
        """A tool's answer. What goes wrong is in it, so that the agent sees it, and not only the app."""
        try:
            words = tool.command(args)
            if tool is mcp_tools.GUIDE:
                return mcp_tools.guide(args["page"])
            if tool is mcp_tools.JOB:
                return await self.follow(args)
            if tool is mcp_tools.JOB_STOP:
                self.jobs.stop(args["id"])
                return self.outcome(await self.jobs.wait(args["id"], self.wait))
            words = [*self.options, *words]
            if not tool.changes:
                from geoctl import cli  # it imports this module

                return await cli.answer(words, self.runner)
            # Shielded: a job that is being started when its caller gives up is started all the same, or not at all.
            starting = asyncio.create_task(self.jobs.start(tool.name, words))
            self.starting.add(starting)
            starting.add_done_callback(self.starting.discard)
            job = await asyncio.shield(starting)
            return self.outcome(await self.jobs.wait(job, self.wait))
        except GeoctlError as e:
            return error(e.code, e.message)
        except OSError as e:
            return error("os_error", str(e))

    async def follow(self, args: Message) -> Message:
        if "id" in args:
            return self.outcome(await self.jobs.wait(args["id"], args.get("wait", self.wait)))
        seen = []
        for job in self.jobs.ids()[:10]:
            with contextlib.suppress(GeoctlError):  # a record that does not read
                look = self.jobs.look(job, lines=1)
                result = look.pop("result", None)
                seen.append(look if result is None else {**look, "ok": result.get("ok")})
        return {"ok": True, "data": {"jobs": seen}}

    def outcome(self, seen: Message) -> Message:
        """The command's own answer once there is one, with the job's id; else how the job stands."""
        if seen["state"] == "done":
            result: Message = seen["result"]
            return {"job": seen["job"], "state": "done", **result}
        if seen["state"] == "lost":
            message = "the job's process ended without an answer (a crash, a shutdown?): look at status and doctor"
            return {**seen, **error("lost", message)}
        return {**seen, "ok": True, "note": "It goes on by itself. Ask `job` with this id; do not start it again."}


def content(answer: Message | str) -> Message:
    if isinstance(answer, str):
        return {"content": [{"type": "text", "text": answer}], "isError": False}
    text = json.dumps(answer, indent=1, sort_keys=True, default=str, ensure_ascii=False)
    return {"content": [{"type": "text", "text": text}], "isError": not answer.get("ok")}


# --- pipes ------------------------------------------------------------------------------------------------------------


def read_lines(fd: int, line: Callable[[bytes], None], too_long: Callable[[], None]) -> None:
    """Each line of a pipe until its end. Read with os.read: a thread inside sys.stdin would hang Python's exit."""
    held, skipping = b"", False
    while chunk := os.read(fd, 65536):
        *lines, held = (held + chunk).split(b"\n")
        for one in lines:
            if skipping:
                skipping = False
            elif one.strip():
                line(one)
        if len(held) > MAX_LINE:
            if not skipping:
                too_long()
            held, skipping = b"", True


def write_all(fd: int, data: bytes) -> None:
    while data:
        data = data[os.write(fd, data) :]


def claim_pipes() -> tuple[int, int]:
    """stdin and stdout for the protocol alone: whatever else this process or a program it runs prints goes to stderr,
    and reads nothing."""
    source, sink = os.dup(0), os.dup(1)
    nothing = os.open(os.devnull, os.O_RDONLY)
    os.dup2(nothing, 0)
    os.close(nothing)
    os.dup2(2, 1)
    return source, sink


async def serve(source: int, sink: int, make: Callable[[Callable[[Message], None]], Server]) -> None:
    """Until stdin ends. Reading and writing have a thread each: a client that does not read its answers must not keep
    the server from seeing that it left."""
    loop = asyncio.get_running_loop()
    ended = asyncio.Event()
    answers: queue.Queue[Message | None] = queue.Queue()
    server = make(answers.put)

    def write() -> None:
        with contextlib.suppress(OSError):  # it left
            while (message := answers.get()) is not None:
                write_all(sink, json.dumps(message, ensure_ascii=False).encode("utf-8", "replace") + b"\n")

    def read() -> None:
        with contextlib.suppress(RuntimeError):  # the loop is closed: too late for more
            with contextlib.suppress(OSError):
                read_lines(
                    source,
                    lambda one: void(loop.call_soon_threadsafe(server.receive, one)),
                    lambda: void(loop.call_soon_threadsafe(server.fail, None, INVALID_REQUEST, "too long a message")),
                )
            loop.call_soon_threadsafe(ended.set)

    writer = threading.Thread(target=write, daemon=True)
    writer.start()
    threading.Thread(target=read, daemon=True).start()
    await ended.wait()
    if server.at_work:  # answers that are nearly there still go out: a pipe that ends right after its requests
        await asyncio.wait(list(server.at_work.values()), timeout=1)
    for task in list(server.at_work.values()):
        task.cancel()
    if server.starting:  # a job on its way: its record is written, its process must follow
        await asyncio.wait(list(server.starting))
    answers.put(None)
    await asyncio.to_thread(writer.join, 1)


def void(_: object) -> None:
    return None


def find_programs() -> None:
    """An app started from macOS's Dock gives its servers a PATH without the folders docker is in."""
    if sys.platform != "darwin":
        return
    have = os.environ.get("PATH", "").split(os.pathsep)
    more = ("/usr/local/bin", "/opt/homebrew/bin", str(Path.home() / ".docker" / "bin"))
    os.environ["PATH"] = os.pathsep.join([*have, *(p for p in more if p not in have and Path(p).is_dir())])


def main(config_file: str | None, install: str | None) -> int:
    find_programs()
    settings = Path(config_file).absolute() if config_file else config.default_path().absolute()
    options = [f"--config={settings}", *([f"--install={install}"] if install else [])]
    runner = Runner()
    jobs = Jobs(settings.parent / "jobs", runner)
    source, sink = claim_pipes()
    # Not the folder the app has open: Windows looks for programs there first, and a job would keep it in use.
    os.chdir(Path.home())

    async def session() -> None:
        await serve(source, sink, lambda send: Server(send, jobs, runner, options=options))
        # At once: a download that somebody asked for and left would hold up Python's own exit for up to a minute.
        os._exit(EXIT_OK)

    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(session())
    return EXIT_OK
