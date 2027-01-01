import asyncio
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from geoctl.runner import Runner


async def there(path: Path) -> None:
    for _ in range(500):
        if path.exists():
            return
        await asyncio.sleep(0.02)
    raise AssertionError(f"{path} did not appear")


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


async def test_a_program_nobody_waits_for_any_more_may_put_its_things_in_order(tmp_path: Path) -> None:
    """git leaves its lock file when it is killed, and every later git command fails on it."""
    if sys.platform == "win32":
        pytest.skip("Windows has no way to ask")
    lock = tmp_path / "index.lock"
    program = (
        "import signal, sys, time, pathlib\nlock = pathlib.Path(sys.argv[1])\n"
        "def end(*_):\n    lock.unlink()\n    sys.exit(1)\n"
        "signal.signal(signal.SIGTERM, end)\nlock.touch()\ntime.sleep(30)\n"
    )
    run = asyncio.create_task(Runner().run([sys.executable, "-c", program, str(lock)]))
    await there(lock)
    run.cancel()
    await asyncio.wait({run}, timeout=8)
    assert run.cancelled() and not lock.exists()


async def test_what_a_program_left_behind_does_not_hold_up_the_end(tmp_path: Path) -> None:
    child = f"import time, pathlib; pathlib.Path({str(tmp_path / 'begun')!r}).touch(); time.sleep(6)"
    program = f"import subprocess, sys; subprocess.run([sys.executable, '-c', {child!r}])"
    run = asyncio.create_task(Runner().run([sys.executable, "-c", program]))
    await there(tmp_path / "begun")
    started = time.monotonic()
    run.cancel()
    await asyncio.wait({run}, timeout=20)
    assert run.cancelled() and time.monotonic() - started < 4


async def test_a_program_is_started_outside_from_an_app_that_gives_few_variables_too(tmp_path: Path) -> None:
    if sys.platform != "win32":
        pytest.skip("job objects are Windows'")
    from mcp.client.stdio import get_default_environment

    said = tmp_path / "said"
    inner = f"open({str(said)!r}, 'w').write('x')"
    program = (
        "import asyncio, sys, time; from geoctl.runner import Runner; started = time.monotonic()\n"
        f"print(asyncio.run(Runner().spawn_outside([sys.executable, '-c', {inner!r}])), time.monotonic() - started)"
    )
    run = subprocess.run(  # noqa: ASYNC221, S603
        [sys.executable, "-c", program], env=get_default_environment(), capture_output=True, text=True, timeout=70
    )
    await there(said)
    assert float(run.stdout.split()[-1]) < 10, run.stdout


async def test_a_program_started_outside_an_app_s_job_object_has_our_environment_folder_and_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if sys.platform != "win32":
        pytest.skip("job objects are Windows'")
    monkeypatch.setenv("GX", "a 'quoted' value; $x")
    session = (
        "import ctypes; n = ctypes.c_ulong(); ctypes.windll.kernel32.ProcessIdToSessionId(os.getpid(), ctypes.byref(n))"
    )
    program = (
        f"import os, sys; {session}\n"
        "text = repr((os.environ['GX'], os.getcwd(), n.value, 'GEOCTL_RUN' in os.environ, sys.argv[2]))\n"
        "open(sys.argv[1] + '.part', 'w').write(text); os.replace(sys.argv[1] + '.part', sys.argv[1])"
    )
    said = tmp_path / "said it"
    pid, why = await Runner().spawn_outside([sys.executable, "-c", program, str(said), 'a "b"'], cwd=str(tmp_path))
    assert pid, why
    await there(said)
    import ctypes

    mine = ctypes.c_ulong()
    ctypes.windll.kernel32.ProcessIdToSessionId(os.getpid(), ctypes.byref(mine))
    assert said.read_text() == repr(("a 'quoted' value; $x", str(tmp_path), mine.value, False, 'a "b"'))
