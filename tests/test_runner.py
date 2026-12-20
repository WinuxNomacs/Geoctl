import sys
import time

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
