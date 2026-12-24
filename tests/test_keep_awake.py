import asyncio
import json
import plistlib
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from geoctl import cli, config, discover
from geoctl.backends import macos_keep_awake
from geoctl.backends.macos_keep_awake import INTERVAL, MAX_FAILURES, KeepAwake
from geoctl.backends.native_macos import NativeMacBackend
from geoctl.config import Install
from geoctl.doctor_native import NativeDoctor
from geoctl.output import GeoctlError
from geoctl.runner import Completed, Runner
from tests.test_native_macos import PASSWORD, MacApp

# As `launchctl print` writes it (macOS 26): the agent's own lines have one tab, its parts' lines more.
PRINTED = """gui/501/{label} = {{
	active count = {active}
	path = /Users/x/Library/LaunchAgents/{label}.plist
	type = LaunchAgent
	state = {state}

	program = /x/python

	default environment = {{
		PATH => /usr/bin:/bin:/usr/sbin:/sbin
	}}

	domain = gui/501 [100024]
	runs = 31
{pid}	last exit code = {code}

	event triggers = {{
		x = {{
			pid = 999
			last exit code = 77
		}}
	}}

	run interval = 60 seconds
}}
"""


class AwakeMac(MacApp):
    """A Mac with launchd and caffeinate, and a WebODM whose work changes from one minute to the next."""

    def __init__(self, home: Path) -> None:
        super().__init__(home)
        self.answers: list[int | str | Completed] = []  # what the database says at each question; the last repeats
        self.caffeinates = 0
        self.holding = 0
        self.dies = 0  # how many caffeinates end by themselves
        self.holding_at: list[int] = []  # how many held at each minute's end
        self.agent_loaded = False
        self.agent: dict[str, Any] = {"state": "not running", "code": "0", "pid": "", "active": 0}
        self.bootstrap = Completed((), 0)
        self.lingers = 0  # how often launchd still lists the agent after bootout
        self.log_dir = home / "logs"
        self.r.on(str(self.app / "apps/pgsql18/bin/psql"), answer=self.psql)
        self.r.on("/usr/bin/caffeinate", answer=self.caffeinate)
        self.r.on("/bin/launchctl", answer=self.launchctl)

    def psql(self, cmd: tuple[str, ...]) -> Completed:
        said = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        return said if isinstance(said, Completed) else Completed(cmd, 0, f"{said}\n")

    async def caffeinate(self, cmd: tuple[str, ...]) -> Completed:
        assert cmd == ("/usr/bin/caffeinate", "-s", "-w", "777")
        self.caffeinates += 1
        if self.dies:
            self.dies -= 1
            return Completed(cmd, 1, "", "ended")
        self.holding += 1
        try:
            await asyncio.Event().wait()
        finally:
            self.holding -= 1
        raise AssertionError

    async def minute(self, seconds: float) -> None:
        for _ in range(3):  # lets caffeinate start, or end
            await asyncio.sleep(0)
        self.holding_at.append(self.holding)
        await self.clock.sleep(seconds)
        assert len(self.holding_at) < 50, "the helper does not end"

    def launchctl(self, cmd: tuple[str, ...]) -> Completed:
        if cmd[1] == "print":
            assert cmd[2] == f"gui/501/{self.label}"
            if not self.agent_loaded and self.lingers <= 0:
                return Completed(cmd, 113, "", "Could not find service")
            if not self.agent_loaded:
                self.lingers -= 1
            pid = f"\tpid = {self.agent['pid']}\n" if self.agent["pid"] else ""
            return Completed(cmd, 0, PRINTED.format(**{**self.agent, "pid": pid, "label": self.label}))
        if cmd[1] == "bootout":
            self.agent_loaded = False
        if cmd[1] == "bootstrap":
            assert Path(cmd[3]).is_file()
            self.agent_loaded = self.bootstrap.ok
            return self.bootstrap
        return Completed(cmd, 0)

    label = "io.github.winuxnomacs.geoctl.keep-awake.mac"

    def awake(self, python: str = sys.executable, pid: int = 777) -> KeepAwake:
        install = Install(name="mac", kind="macos-native", webodm_dir=str(self.bundle), log_dir=str(self.log_dir))
        b = NativeMacBackend(install, self.r, http=self.http, platform="darwin", sleep=self.minute, clock=self.clock)
        return KeepAwake(b, self.home / "config.toml", python=python, uid=501, pid=pid)

    def log(self) -> list[str]:
        file = self.log_dir / "keep-awake.log"
        return [line.partition(" ")[2] for line in file.read_text().splitlines()] if file.exists() else []


@pytest.fixture
def mac(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AwakeMac:
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(discover, "HOST_PLATFORM", "darwin")
    return AwakeMac(tmp_path)


NO_ANSWER = Completed((), 2, "", "psql: error: connection refused\n")
HANGS = Completed((), -9, "", "", timed_out=True)


async def test_with_the_app_closed_nothing_is_asked_or_held(mac: AwakeMac) -> None:
    assert (await mac.awake().run())["held"] is False
    assert not mac.r.ran(str(mac.app / "apps/pgsql18/bin/psql")) and not mac.caffeinates and not mac.log()


async def test_with_nothing_to_process_the_helper_ends_at_once(mac: AwakeMac) -> None:
    mac.run_app()
    mac.answers = [0]
    assert (await mac.awake().run())["held"] is False
    assert not mac.caffeinates and not mac.clock.slept and not mac.log()


async def test_the_mac_is_held_awake_until_the_last_task_ends(mac: AwakeMac) -> None:
    mac.run_app()
    mac.answers = [2, 1, 1, 0]
    assert (await mac.awake().run())["held"] is True
    assert mac.holding_at == [1, 1, 1] and mac.caffeinates == 1 and mac.holding == 0
    assert mac.clock.slept == [INTERVAL] * 3
    assert [e.split(":")[0] for e in mac.log()] == ["holding", "released"]


async def test_the_password_is_in_the_environment_and_not_in_the_command(mac: AwakeMac) -> None:
    mac.run_app()
    mac.answers = [0]
    await mac.awake().run()
    i = next(i for i, c in enumerate(mac.r.calls) if c[0].endswith("psql"))
    assert mac.r.envs[i]["PGPASSWORD"] == PASSWORD and not any(PASSWORD in part for part in mac.r.calls[i])


async def test_a_few_unanswered_questions_do_not_let_a_running_task_s_mac_sleep(mac: AwakeMac) -> None:
    mac.run_app()
    mac.answers = [1, *[HANGS] * (MAX_FAILURES - 1), 1, *[NO_ANSWER] * (MAX_FAILURES - 1), 1, 0]
    assert (await mac.awake().run())["held"] is True
    assert set(mac.holding_at) == {1} and mac.caffeinates == 1


async def test_a_database_that_stays_silent_ends_the_hold(mac: AwakeMac) -> None:
    mac.run_app()
    mac.answers = [1, HANGS]
    with pytest.raises(GeoctlError, match="did not answer in time"):
        await mac.awake().run()
    assert len(mac.holding_at) == MAX_FAILURES and mac.holding == 0
    assert mac.log()[-1].startswith("failed: cannot tell")


async def test_without_a_hold_one_failure_ends_the_run_and_is_logged_once(mac: AwakeMac) -> None:
    mac.run_app()
    mac.answers = [NO_ANSWER]
    for _ in range(3):
        with pytest.raises(GeoctlError, match="connection refused"):
            await mac.awake().run()
    assert not mac.caffeinates and not mac.clock.slept and len(mac.log()) == 1


async def test_an_answer_that_is_no_number_is_a_failure(mac: AwakeMac) -> None:
    mac.run_app()
    mac.answers = ["what"]
    with pytest.raises(GeoctlError, match="'what'"):
        await mac.awake().run()


async def test_the_app_quitting_mid_task_lets_the_mac_sleep(mac: AwakeMac) -> None:
    mac.run_app()
    mac.answers = [1]
    k = mac.awake()

    async def quits(seconds: float) -> None:
        await mac.minute(seconds)
        if len(mac.holding_at) == 2:
            mac.procs = {}

    k.b.sleep = quits
    assert (await k.run())["held"] is True
    assert mac.holding_at == [1, 1] and mac.holding == 0


async def test_a_caffeinate_that_ends_is_started_again_the_next_minute(mac: AwakeMac) -> None:
    mac.run_app()
    mac.answers = [1, 1, 1, 0]
    mac.dies = 1
    await mac.awake().run()
    assert mac.holding_at == [0, 1, 1] and mac.caffeinates == 2


async def test_a_log_that_cannot_be_written_does_not_let_the_mac_sleep(mac: AwakeMac) -> None:
    mac.run_app()
    mac.answers = [1, 0]
    mac.log_dir.write_text("a file where the folder should be")
    assert (await mac.awake().run())["held"] is True
    assert mac.holding_at == [1]


async def test_the_log_is_cut_when_it_grows_and_keeps_its_newest_lines(
    mac: AwakeMac, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(macos_keep_awake, "LOG_MAX", 2000)
    k = mac.awake()
    for n in range(500):
        k.log(f"event {n}")
    assert k.log_file.stat().st_size < 3000 and len(mac.log()) > 10
    assert mac.log() == [f"event {n}" for n in range(500 - len(mac.log()), 500)]


@pytest.mark.skipif(sys.platform == "win32", reason="the helper runs on macOS only; Windows has no flock")
async def test_a_second_copy_leaves_the_work_to_the_first(mac: AwakeMac) -> None:
    mac.run_app()
    mac.answers = [1]
    with mac.awake().only_copy() as first:
        assert first
        r = await mac.awake().run()
    assert r == {"held": False, "why": "another copy already runs"} and not mac.caffeinates


async def test_a_program_nobody_waits_for_any_more_is_ended(tmp_path: Path) -> None:
    mark = tmp_path / "pid"
    code = "import os,sys,time; from pathlib import Path as P; t = P(sys.argv[1] + 'x'); t.write_text(str(os.getpid()))"
    code += "; t.rename(sys.argv[1]); time.sleep(60)"
    task = asyncio.create_task(Runner().run([sys.executable, "-c", code, str(mark)]))
    for _ in range(500):
        if mark.exists():
            break
        await asyncio.sleep(0.02)
    pid = int(mark.read_text())
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    if sys.platform != "win32":
        import os

        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)


# --- the LaunchAgent --------------------------------------------------------------------------------------------------


async def test_install_writes_the_agent_and_loads_it(mac: AwakeMac) -> None:
    s = await mac.awake().install()
    agent = plistlib.loads((mac.home / f"Library/LaunchAgents/{mac.label}.plist").read_bytes())
    assert agent["Label"] == mac.label and agent["StartInterval"] == 60
    # What launchd starts is a command this Geoctl understands, for this install and these settings.
    python, dash_m, module, *argv = agent["ProgramArguments"]
    assert (python, dash_m, module) == (sys.executable, "-m", "geoctl")
    args = cli.build_parser().parse_args(argv)
    assert args.handler is cli.cmd_keep_awake and args.keep_awake_command == "run" and args.install == "mac"
    assert args.config == str(mac.home / "config.toml")
    assert s["loaded"] and s["program_exists"]


async def test_installing_again_waits_until_the_old_agent_is_gone(mac: AwakeMac) -> None:
    await mac.awake().install()
    mac.lingers = 3
    await mac.awake().install()
    done = [c[1] for c in mac.r.calls if c[0] == "/bin/launchctl"]
    second = done[done.index("bootout") :]
    assert second[:6] == ["bootout", "print", "print", "print", "print", "enable"] and "bootstrap" in second


async def test_an_agent_macos_does_not_load_is_not_left_behind(mac: AwakeMac) -> None:
    mac.bootstrap = Completed((), 5, "", "Bootstrap failed: 5: Input/output error")
    with pytest.raises(GeoctlError, match="not installed: Bootstrap failed"):
        await mac.awake().install()
    assert not list((mac.home / "Library/LaunchAgents").iterdir())


async def test_uninstall_unloads_the_agent_and_removes_its_file(mac: AwakeMac) -> None:
    await mac.awake().install()
    assert (await mac.awake().uninstall())["uninstalled"] is True
    assert not mac.agent_loaded and not list((mac.home / "Library/LaunchAgents").iterdir())
    assert (await mac.awake().uninstall())["uninstalled"] is False


async def test_running_from_uv_s_cache_is_warned_about(mac: AwakeMac) -> None:
    k = mac.awake(python=str(mac.home / ".cache/uv/archive-v0/abc/bin/python"))
    await k.install()
    assert "uv's cache" in k.b.warnings[0]


async def finding(mac: AwakeMac, monkeypatch: pytest.MonkeyPatch) -> tuple[str, str]:
    monkeypatch.setattr(KeepAwake, "__init__", _with_uid(KeepAwake.__init__))
    found = [f for f in await NativeDoctor(mac.awake().b).run() if f.check == "keep-awake"]
    assert len(found) == 1
    return found[0].level, found[0].message


def _with_uid(init: Any) -> Any:
    return lambda self, *a, **kw: init(self, *a, **{"uid": 501, **kw})


async def test_doctor_tells_a_missing_a_broken_and_a_working_helper_apart(
    mac: AwakeMac, monkeypatch: pytest.MonkeyPatch
) -> None:
    level, message = await finding(mac, monkeypatch)
    assert level == "info" and "nothing keeps this Mac awake" in message

    await mac.awake().install()
    assert (await finding(mac, monkeypatch))[0] == "ok"

    mac.agent["code"] = "1"
    level, message = await finding(mac, monkeypatch)
    assert level == "warning" and "exit code 1" in message

    mac.agent_loaded = False
    level, message = await finding(mac, monkeypatch)
    assert level == "warning" and "not loaded" in message

    await mac.awake(python=str(mac.home / "moved/.venv/bin/python")).install()
    level, message = await finding(mac, monkeypatch)
    assert level == "warning" and "cannot start" in message and "moved" in message


async def test_a_program_never_run_yet_is_no_failure(mac: AwakeMac, monkeypatch: pytest.MonkeyPatch) -> None:
    await mac.awake().install()
    mac.agent["code"] = "(never exited)"
    assert (await finding(mac, monkeypatch))[0] == "ok"


@pytest.mark.parametrize(("hours", "level"), [(3, "ok"), (30, "warning")])
async def test_doctor_names_a_hold_that_lasts_too_long(
    mac: AwakeMac, monkeypatch: pytest.MonkeyPatch, hours: int, level: str
) -> None:
    await mac.awake().install()
    mac.agent.update(state="running", pid=4711)
    began = datetime.now(UTC) - timedelta(hours=hours)
    mac.log_dir.mkdir(exist_ok=True)
    (mac.log_dir / "keep-awake.log").write_text(
        f"{began.isoformat()} holding: WebODM is processing\n{began.isoformat()} holding: caffeinate had ended\n"
    )
    got, message = await finding(mac, monkeypatch)
    assert got == level and "since" in message


def test_keep_awake_is_refused_for_a_docker_install(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = tmp_path / "config.toml"
    config.save(config.Config(path, {"d": Install(name="d", webodm_dir="/x")}))
    assert cli.main(["keep-awake", "install", "--config", str(path), "--json"]) == 2
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "usage"
