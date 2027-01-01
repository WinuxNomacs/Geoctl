"""`geoctl mcp`: the protocol, the tools, and the official MCP client against the real server."""

import argparse
import asyncio
import json
import os
import re
import subprocess
import sys
import time
from collections.abc import Awaitable, Callable, Sequence
from pathlib import Path
from typing import Any

import pytest

from geoctl import cli, config, mcp_server, mcp_tools
from geoctl.jobs import Jobs
from geoctl.mcp_server import META, Server
from geoctl.runner import Runner
from tests.fakes import FakeRunner
from tests.test_jobs import STAND_IN

ROOT = Path(__file__).parent.parent
MODERN: dict[str, Any] = {"_meta": {META + "protocolVersion": "2026-07-28", META + "clientCapabilities": {}}}


class RecordedJobs(Jobs):
    """Starts nothing: keeps what would have run, and says it is still at work."""

    def __init__(self, folder: Path) -> None:
        super().__init__(folder, FakeRunner())
        self.started: list[tuple[str, list[str]]] = []

    async def start(self, tool: str, argv: Sequence[str]) -> str:
        self.started.append((tool, list(argv)))
        return "20260101-000000-000001"

    async def wait(self, job: str, seconds: float) -> dict[str, Any]:
        return {"job": job, "state": "running", "progress": []}


class Talk:
    """A server without pipes: messages in, answers by id."""

    def __init__(self, folder: Path, platform: str = "darwin", options: list[str] | None = None) -> None:
        self.said: list[dict[str, Any]] = []
        self.jobs = RecordedJobs(folder)
        self.options = options or [f"--config={folder / 'config.toml'}"]
        self.server = Server(self.said.append, self.jobs, FakeRunner(), platform=platform, options=self.options)

    async def ask(self, method: str, params: dict[str, Any] | None = None, id_: int | str = 1) -> dict[str, Any]:
        self.server.receive(
            json.dumps({"jsonrpc": "2.0", "id": id_, "method": method, "params": params or {}}).encode()
        )
        await asyncio.gather(*self.server.at_work.values())
        return self.said.pop()

    async def call(self, tool: str, **args: Any) -> tuple[bool, Any]:
        """(whether it is an error, its answer)."""
        result = (await self.ask("tools/call", {"name": tool, "arguments": args}))["result"]
        text = result["content"][0]["text"]
        return result["isError"], json.loads(text) if text.startswith("{") else text


# --- the protocol -----------------------------------------------------------------------------------------------------


async def test_an_older_client_gets_the_version_it_asks_for_or_else_the_newest_with_a_handshake(tmp_path: Path) -> None:
    talk = Talk(tmp_path)
    for asked, given in (("2025-06-18", "2025-06-18"), ("2025-11-25", "2025-11-25"), ("1999-01-01", "2025-11-25")):
        result = (await talk.ask("initialize", {"protocolVersion": asked}))["result"]
        assert result["protocolVersion"] == given and "force" in result["instructions"]
    listed = (await talk.ask("tools/list"))["result"]
    assert "resultType" not in listed and (await talk.ask("ping"))["result"] == {}


async def test_a_newer_client_needs_no_handshake_and_gets_what_its_version_requires(tmp_path: Path) -> None:
    talk = Talk(tmp_path)
    found = (await talk.ask("server/discover", MODERN))["result"]
    assert found["supportedVersions"] == ["2026-07-28"] and found["resultType"] == "complete"
    listed = (await talk.ask("tools/list", MODERN))["result"]
    assert listed["ttlMs"] > 0 and listed["cacheScope"] == "private" and listed["resultType"] == "complete"
    assert listed["_meta"][META + "serverInfo"]["name"] == "geoctl"


async def test_a_version_nobody_knows_is_answered_with_the_ones_there_are(tmp_path: Path) -> None:
    params = {"_meta": {META + "protocolVersion": "2030-01-01", META + "clientCapabilities": {}}}
    error = (await Talk(tmp_path).ask("tools/list", params))["error"]
    assert error["code"] == -32022 and error["data"] == {"supported": ["2026-07-28"], "requested": "2030-01-01"}
    params = {"_meta": {META + "protocolVersion": "2026-07-28"}}
    assert (await Talk(tmp_path).ask("tools/list", params))["error"]["code"] == -32602


@pytest.mark.parametrize(
    ("line", "code"),
    [
        (b"{", -32700),
        (b"[" * 100_000, -32700),
        (b"\xff\xfe", -32700),
        (b"[]", -32600),
        (b'{"id": 1, "method": "ping"}', -32600),
        (b'{"jsonrpc": "2.0", "id": 1}', -32600),
        (b'{"jsonrpc": "2.0", "id": null, "method": "ping"}', -32600),
        (b'{"jsonrpc": "2.0", "id": true, "method": "ping"}', -32600),
        (b'{"jsonrpc": "2.0", "id": 1, "method": "ping", "params": []}', -32602),
        (b'{"jsonrpc": "2.0", "id": 1, "method": "nope"}', -32601),
        (b'{"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "nope"}}', -32602),
        (b'{"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "stop", "arguments": 1}}', -32602),
    ],
)
async def test_a_message_that_makes_no_sense_gets_an_error_and_the_server_goes_on(
    tmp_path: Path, line: bytes, code: int
) -> None:
    talk = Talk(tmp_path)
    talk.server.receive(line)
    await asyncio.gather(*talk.server.at_work.values())
    assert talk.said.pop()["error"]["code"] == code
    assert (await talk.ask("ping"))["result"] == {}


async def test_notifications_and_answers_get_no_answer(tmp_path: Path) -> None:
    talk = Talk(tmp_path)
    for message in (
        {"method": "notifications/initialized"},
        {"method": "notifications/cancelled", "params": {"requestId": [1]}},
        {"method": "tools/call", "params": {"name": "stop"}},
        {"id": 5, "result": {}},
    ):
        talk.server.receive(json.dumps({"jsonrpc": "2.0", **message}).encode())
    await asyncio.sleep(0)
    assert talk.said == [] and talk.jobs.started == []


async def test_a_cancelled_call_gets_no_answer_and_a_slow_one_holds_up_no_other(tmp_path: Path) -> None:
    talk = Talk(tmp_path)
    never = asyncio.Event()

    async def slow(tool: Any, args: Any) -> dict[str, Any]:
        await never.wait()
        return {}

    talk.server.call = slow  # type: ignore[method-assign]
    talk.server.receive(b'{"jsonrpc": "2.0", "id": "a", "method": "tools/call", "params": {"name": "status"}}')
    talk.server.receive(b'{"jsonrpc": "2.0", "id": 2, "method": "ping"}')
    await asyncio.sleep(0.01)
    assert [m["id"] for m in talk.said] == [2]
    talk.server.receive(b'{"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": "a"}}')
    await asyncio.sleep(0.01)
    assert [m["id"] for m in talk.said] == [2] and not talk.server.at_work


# --- the tools --------------------------------------------------------------------------------------------------------

EXAMPLES: dict[str, Any] = {
    "dump": "/b/x.dump",
    "target": "webodm",
    "fix_id": "start",
    "plugin": "splatme",
    "action": "install",
    "id": "20260101-000000-000001",
    "page": "rules",
    "options": ["--trainer", "x"],
    "geoctl": "uvx geoctl-cli",
}
SERVER_S_OWN = ("job", "job_stop", "guide")


def every_tool() -> list[mcp_tools.Tool]:
    return [*mcp_tools.TOOLS, mcp_tools.JOB, mcp_tools.JOB_STOP, mcp_tools.GUIDE]


def example(name: str, schema: dict[str, Any]) -> Any:
    if name in EXAMPLES:
        return EXAMPLES[name]
    if "enum" in schema:
        return schema["enum"][0]
    return {"string": "/a/b", "integer": schema.get("minimum", 1), "boolean": True}[schema["type"]]


@pytest.mark.parametrize("tool", mcp_tools.TOOLS, ids=lambda t: t.name)
def test_every_tool_is_a_command_geoctl_has_whatever_arguments_it_is_given(tool: mcp_tools.Tool) -> None:
    schema = tool.listed()["inputSchema"]
    every = {name: example(name, s) for name, s in schema["properties"].items()}
    needed = {name: every[name] for name in tool.required}
    for args in (needed, every):
        parsed = cli.build_parser().parse_args(tool.command(args))
        assert callable(parsed.handler)
    if "force" in every:
        assert parsed.force is True  # what an agent may do is its user's to say: force is never dropped on the way


def commands(parser: argparse.ArgumentParser, words: tuple[str, ...] = ()) -> list[tuple[str, ...]]:
    subs = [a for a in parser._actions if isinstance(a, argparse._SubParsersAction)]
    if not subs:
        return [words]
    return [c for a in subs for name, p in a.choices.items() for c in commands(p, (*words, name))]


def test_every_command_has_its_tool() -> None:
    not_tools = {("mcp",), ("config", "path"), ("keep-awake", "run")}  # `installs` says where the settings are
    have = {tuple(t.command({n: EXAMPLES[n] for n in t.required})) for t in mcp_tools.TOOLS}
    for command in set(commands(cli.build_parser())) - not_tools:
        assert any(h[: len(command)] == command for h in have) or command[0] == "keep-awake", command


def test_the_tools_that_change_something_are_marked_and_the_ones_that_lose_something_say_what() -> None:
    marks = {t.name: t.listed()["annotations"] for t in every_tool()}
    looking = {n for n, m in marks.items() if m["readOnlyHint"]}
    assert looking == {
        *("installs", "discover", "status", "doctor", "check", "logs", "fix_preview", "splatnode_status"),
        *("keep_awake_status", "wsl_compact_preview", "job", "guide"),
    }
    harmless = {n for n, m in marks.items() if not m["readOnlyHint"] and not m["destructiveHint"]}
    assert harmless == {"adopt", "install", "keep_awake"}
    for tool in every_tool():
        assert tool.changes or "--yes" not in tool.command({n: EXAMPLES[n] for n in tool.required})
        if "force" in tool.properties:
            assert "interrupted" in tool.properties["force"]["description"]
            assert "efused while something is processing" in tool.description or tool.name == "fix"


def test_each_system_is_shown_the_tools_that_work_on_it() -> None:
    assert "keep_awake" in mcp_tools.available("darwin") and "wsl_compact" not in mcp_tools.available("darwin")
    assert "wsl_compact" in mcp_tools.available("win32") and "keep_awake" not in mcp_tools.available("win32")
    assert not {"keep_awake", "wsl_compact"} & set(mcp_tools.available("linux"))


async def test_a_changing_tool_runs_as_a_job_with_the_server_s_own_settings(tmp_path: Path) -> None:
    talk = Talk(tmp_path, options=["--config=/s/config.toml", "--install=prod"])
    is_error, answer = await talk.call("restore", dump="/b/x.dump", force=True, install="other")
    assert not is_error and answer["state"] == "running" and "do not start it again" in answer["note"]
    ((tool, argv),) = talk.jobs.started
    assert tool == "restore"
    parsed = cli.build_parser().parse_args(argv)
    assert (parsed.config, parsed.install, parsed.dump, parsed.force) == ("/s/config.toml", "other", "/b/x.dump", True)


@pytest.mark.parametrize(
    ("tool", "args", "why"),
    [
        ("stop", {"force": "yes"}, "type boolean"),
        ("stop", {"forse": True}, "no argument 'forse'"),
        ("restore", {}, "needs 'dump'"),
        ("restore", {"dump": "x.dump"}, "full path"),
        ("restore", {"dump": "--force"}, "begin with a dash"),
        ("adopt", {"target": "--config=/x"}, "begin with a dash"),
        ("start", {"node": "tpu"}, "one of: gpu, cpu"),
        ("logs", {"tail": 0}, "from 1 to 2000"),
        ("logs", {"tail": True}, "type integer"),
        ("logs", {"service": ""}, "not be empty"),
        ("splatnode", {"action": "install", "options": [1]}, "strings only"),
        ("plugin_install", {"plugin": "a.zip"}, "full path"),
        ("job", {"id": "../../x"}, "no job"),
        ("job_stop", {"id": "20260101-000000-00000a"}, "no job"),
    ],
)
async def test_wrong_arguments_are_explained_to_the_agent_and_start_nothing(
    tmp_path: Path, tool: str, args: dict[str, Any], why: str
) -> None:
    talk = Talk(tmp_path)
    talk.jobs.wait = Jobs(tmp_path, FakeRunner()).wait  # type: ignore[method-assign]
    is_error, answer = await talk.call(tool, **args)
    assert is_error and why in answer["error"]["message"] and talk.jobs.started == []


@pytest.mark.skipif(sys.platform == "win32", reason="Windows guesses a folder for any name")
async def test_a_home_folder_nobody_has_is_explained_too(tmp_path: Path) -> None:
    is_error, answer = await Talk(tmp_path).call("restore", dump="~nobody-of-this-name/x.dump")
    assert is_error and "no home folder" in answer["error"]["message"]


async def test_a_refusal_reaches_the_agent_as_one(tmp_path: Path) -> None:
    folder = str(tmp_path / "w")
    native = config.Install(name="win", kind="windows-native", webodm_dir=folder)
    config.save(config.Config(path=tmp_path / "config.toml", installs={"win": native}))
    is_error, answer = await Talk(tmp_path).call("status")
    assert is_error and answer["error"]["refused"] and "run on Windows" in answer["error"]["message"]


async def test_a_program_that_fails_in_a_new_way_is_an_error_of_that_call_only(tmp_path: Path) -> None:
    talk = Talk(tmp_path)

    async def broken(*_: Any) -> dict[str, Any]:
        raise ValueError("odd")

    talk.server.call = broken  # type: ignore[method-assign, assignment]
    assert "odd" in (await talk.ask("tools/call", {"name": "status"}))["error"]["message"]
    assert (await talk.ask("ping"))["result"] == {}


# --- the guide --------------------------------------------------------------------------------------------------------


async def test_the_guide_is_the_skill_s_own_text(tmp_path: Path) -> None:
    skill = ROOT / "skills" / "geoctl"
    pages = {"rules": skill / "SKILL.md", **{p.stem: p for p in (skill / "references").glob("*.md")}}
    assert set(pages) == set(mcp_tools.PAGES)
    for page, source in pages.items():
        copy = ROOT / "src" / "geoctl" / "guide" / f"{page}.md"
        assert copy.read_text(encoding="utf-8") == source.read_text(encoding="utf-8"), f"copy {source} to {copy}"
        is_error, text = await Talk(tmp_path).call("guide", page=page)
        assert not is_error and source.read_text(encoding="utf-8") in text


def test_the_tools_name_only_tools_there_are() -> None:
    names = {t.name for t in every_tool()}
    fields = {p for t in every_tool() for p in t.properties} | {"install", "gpu", "cpu", "unknown"}
    fields |= {v for t in every_tool() for s in t.properties.values() for v in s.get("enum", [])}
    states = {"running", "done", "lost"}
    for tool in every_tool():
        for word in re.findall(r"`([a-z_]+)`", tool.description):
            assert word in names | fields | states, f"{tool.name}: {word}"
    for word in re.findall(r"`([a-z_]+)`", mcp_tools.INSTRUCTIONS):
        assert word in names | fields | states, word


# --- the real server --------------------------------------------------------------------------------------------------


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Settings of its own for the real server, and jobs that run a stand-in command."""
    (tmp_path / "python").mkdir()
    (tmp_path / "python" / "sitecustomize.py").write_text(
        STAND_IN.replace("what = argv[0]", "what = 'wait'; argv = ['wait', os.environ['GO']]").replace(
            "cli.answer = answer", "import sys\nif '_job' in sys.orig_argv:\n    cli.answer = answer"
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("PYTHONPATH", str(tmp_path / "python"))
    monkeypatch.setenv("GO", str(tmp_path / "go"))
    return tmp_path


def command(home: Path) -> list[str]:
    return [sys.executable, "-m", "geoctl", "mcp", "--config", str(home / "config.toml")]


async def until(true: Callable[[], Awaitable[bool]]) -> None:
    for _ in range(200):
        if await true():
            return
        await asyncio.sleep(0.1)
    raise AssertionError("it did not happen in 20 s")


@pytest.mark.parametrize("mode", ["legacy", "auto"])
async def test_the_official_client_gets_on_with_it_and_a_job_outlives_the_server(home: Path, mode: str) -> None:
    from mcp import Client, StdioServerParameters

    env = {k: v for k, v in os.environ.items() if k in ("PYTHONPATH", "GO")}
    argv = command(home)
    server = StdioServerParameters(command=argv[0], args=argv[1:], env=env)
    async with Client(server, mode=mode) as client:
        assert client.protocol_version == ("2025-11-25" if mode == "legacy" else "2026-07-28")
        tools = {t.name: t for t in (await client.list_tools()).tools}
        assert tools["stop"].annotations and tools["stop"].annotations.destructive_hint
        done = await client.call_tool("installs", {})
        assert not done.is_error and "config.toml" in done.content[0].text  # type: ignore[union-attr]
        refused = await client.call_tool("status", {})
        assert refused.is_error and "no install is set up" in refused.content[0].text  # type: ignore[union-attr]
        call = asyncio.create_task(client.call_tool("upgrade", {}))
        jobs = Jobs(home / "jobs", Runner())

        async def begun() -> bool:
            return bool(jobs.ids()) and jobs.look(jobs.ids()[0])["state"] == "running"

        try:
            await until(begun)
        except AssertionError:  # say what there is: on another system this is all there is to go by
            files = {p.name: p.read_text(errors="replace") for p in sorted((home / "jobs").glob("*"))}
            answer = call.result().content if call.done() else "no answer yet"
            pytest.fail(json.dumps({"files": files, "answer": str(answer)}))
        call.cancel()
    (job,) = jobs.ids()
    await asyncio.sleep(1)
    seen = jobs.look(job)
    if seen["state"] != "running" or "ends it too" in str(seen):  # the app and its server are gone, the job is not
        pytest.fail(json.dumps(seen))
    (home / "go").touch()
    result = (await jobs.wait(job, 20))["result"]
    assert result["ok"] and Path(result["data"]["cwd"]) == Path.home()  # not the folder the app has open


def test_the_server_ends_when_its_app_does_and_prints_nothing_but_answers(home: Path) -> None:
    ask = b"".join(b'{"jsonrpc":"2.0","id":%d,"method":"ping"}\n' % n for n in range(3))
    started = time.monotonic()
    done = subprocess.run(command(home), input=ask + b"\n\r\nnot json\n", capture_output=True, timeout=30)  # noqa: S603
    assert done.returncode == 0 and time.monotonic() - started < 15
    answers = [json.loads(line) for line in done.stdout.splitlines()]
    assert sorted(str(a["id"]) for a in answers) == ["0", "1", "2", "None"]


def test_a_download_nobody_waits_for_does_not_keep_the_server_alive(home: Path) -> None:
    slow = (
        "import asyncio, time\nfrom geoctl import cli\n"
        "async def answer(*_):\n    await asyncio.to_thread(time.sleep, 20)\ncli.answer = answer\n"
    )
    (home / "python" / "sitecustomize.py").write_text(slow, encoding="utf-8")
    ask = b'{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"check"}}\n'
    started = time.monotonic()
    done = subprocess.run(command(home), input=ask, capture_output=True, timeout=40)  # noqa: S603
    assert done.returncode == 0 and time.monotonic() - started < 12


def test_a_client_that_never_reads_its_answers_cannot_keep_the_server_alive(home: Path) -> None:
    server = subprocess.Popen(command(home), stdin=subprocess.PIPE, stdout=subprocess.PIPE)  # noqa: S603
    assert server.stdin and server.stdout
    try:
        for n in range(100):  # 2 MB of answers: more than any pipe holds
            server.stdin.write(b'{"jsonrpc":"2.0","id":%d,"method":"tools/list"}\n' % n)
        server.stdin.close()
        assert server.wait(20) == 0
    finally:
        server.kill()
        server.stdout.close()


def test_a_message_without_end_is_refused_and_the_next_one_answered() -> None:
    source, end = os.pipe()
    lines: list[bytes] = []
    too_long: list[int] = []
    big = mcp_server.MAX_LINE + 200_000

    async def go() -> None:
        reading = asyncio.create_task(
            asyncio.to_thread(mcp_server.read_lines, source, lines.append, lambda: too_long.append(1))
        )
        await asyncio.to_thread(mcp_server.write_all, end, b"a\n" + b"x" * big + b"\nb\nc")
        os.close(end)
        await reading

    asyncio.run(go())
    os.close(source)
    assert lines == [b"a", b"b"] and too_long == [1]


def test_what_a_program_prints_never_gets_among_the_answers(tmp_path: Path) -> None:
    script = (
        "import os, subprocess, sys\nfrom geoctl.mcp_server import claim_pipes, write_all\n"
        "source, sink = claim_pipes()\nprint('stray', flush=True)\n"
        "subprocess.run([sys.executable, '-c', 'import sys; print(repr(sys.stdin.read()))'])\n"
        "write_all(sink, b'answer ' + os.read(source, 9))\n"
    )
    done = subprocess.run([sys.executable, "-c", script], input=b"question", capture_output=True, timeout=30)  # noqa: S603
    assert done.stdout == b"answer question" and b"stray" in done.stderr and b"''" in done.stderr


async def test_an_answer_that_is_nearly_there_still_goes_out_when_the_requests_end() -> None:
    source, questions = os.pipe()
    answers, sink = os.pipe()

    def make(send: Callable[[dict[str, Any]], None]) -> Server:
        server = Server(send, RecordedJobs(ROOT), FakeRunner())

        async def slow(tool: Any, args: Any) -> str:
            await asyncio.sleep(0.2)
            return "late"

        server.call = slow  # type: ignore[method-assign]
        return server

    os.write(questions, b'{"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "status"}}\n')
    os.close(questions)
    await mcp_server.serve(source, sink, make)
    os.close(sink)
    assert b"late" in os.read(answers, 10_000)
    os.close(answers)
    os.close(source)
