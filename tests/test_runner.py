import asyncio
import os
import signal
import sys
import time
from pathlib import Path

import pytest

from geoctl.runner import Runner


async def test_a_program_answers_its_exit_code_and_output() -> None:
    done = await Runner().run(
        [sys.executable, "-c", "import sys; print('out'); print('err', file=sys.stderr); sys.exit(3)"]
    )
    assert (done.returncode, done.stdout.strip(), done.stderr.strip(), done.ok) == (3, "out", "err", False)


async def test_input_and_environment_reach_the_program() -> None:
    done = await Runner().run(
        [sys.executable, "-c", "import os, sys; print(sys.stdin.read() + os.environ['GX'])"],
        stdin=b"in-",
        env={"GX": "env"},
    )
    assert done.ok and done.stdout.strip() == "in-env"


async def test_a_program_past_its_deadline_is_killed() -> None:
    started = time.monotonic()
    done = await Runner().run([sys.executable, "-c", "import time; time.sleep(30)"], timeout=0.5)
    assert done.timed_out and not done.ok
    assert time.monotonic() - started < 10


async def test_a_missing_program_answers_127() -> None:
    done = await Runner().run(["geoctl-no-such-program-xyz"])
    assert done.returncode == 127 and "not found" in done.stderr


async def test_output_can_go_to_a_file_byte_for_byte_and_owner_only(tmp_path: Path) -> None:
    out = tmp_path / "out.bin"
    done = await Runner().run(
        [sys.executable, "-c", "import sys; sys.stdout.buffer.write(bytes(range(256)))"], stdout_file=out
    )
    assert done.ok and out.read_bytes() == bytes(range(256))
    if sys.platform != "win32":
        assert out.stat().st_mode & 0o077 == 0


async def test_input_can_come_from_a_file(tmp_path: Path) -> None:
    src = tmp_path / "in.bin"
    src.write_bytes(b"\x00\xffdata")
    done = await Runner().run(
        [sys.executable, "-c", "import sys; print(sys.stdin.buffer.read().hex())"], stdin_file=src
    )
    assert done.stdout.strip() == "00ff64617461"


async def test_a_program_left_running_is_not_in_the_session_that_ends_with_its_starter() -> None:
    if sys.platform == "win32":
        pytest.skip("sessions are POSIX's")
    pid = await Runner().spawn([sys.executable, "-c", "import time; time.sleep(20)"])
    assert pid
    try:
        assert os.getsid(pid) == pid
    finally:
        os.kill(pid, signal.SIGKILL)
        await asyncio.to_thread(os.waitpid, pid, 0)
