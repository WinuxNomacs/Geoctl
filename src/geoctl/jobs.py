"""Commands run apart from the program that asked for them, so that they outlive it.

An AI app ends its MCP server when it closes or a session ends (Claude Code gives it half a second), and may give up
on a slow call. An upgrade must not end with it. So the server starts a changing command as a process of its own,
detached, and reads the outcome from files; a later server finds them too.

Each job has files named after its id, in the `jobs` folder beside Geoctl's settings:
    <id>.json     what was asked, by which tool, when
    <id>.lock     held by the job's process for as long as it runs: nothing else says as surely that it still does
    <id>.log      its progress, line by line
    <id>.stop     asks it to stop, as Ctrl+C does in a terminal
    <id>.result   the command's JSON answer, there only once it is whole
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import secrets
import signal
import sys
import traceback
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path
from typing import Any

from geoctl import locks
from geoctl.output import GeoctlError
from geoctl.runner import Runner

COMMAND = "_job"
KEEP = 50
# How long a job may take from being asked for to holding its lock, on a slow machine: after that it never began.
BEGIN_TIMEOUT = 60.0
JOB_ID = re.compile(r"^\d{8}-\d{6}-[0-9a-f]{6}$")


class Jobs:
    def __init__(self, folder: Path, runner: Runner, *, python: str = sys.executable) -> None:
        self.folder = folder
        self.runner = runner
        self.python = python

    def file(self, job: str, what: str) -> Path:
        if not JOB_ID.match(job):  # it becomes a file name
            raise GeoctlError("no_job", f"no job {job!r}")
        return self.folder / f"{job}.{what}"

    # --- starting and stopping ----------------------------------------------------------------------------------------

    async def start(self, tool: str, argv: Sequence[str]) -> str:
        """Starts `geoctl <argv>` on its own; its id."""
        self.prune()
        now = datetime.now().astimezone()
        job = f"{now:%Y%m%d-%H%M%S}-{secrets.token_hex(3)}"
        self.folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        record = {"tool": tool, "argv": list(argv), "started": now.isoformat(timespec="seconds")}
        write_whole(self.file(job, "json"), record)
        # Two steps: the first process starts the job and ends, so no line of parents leads from the job to the app.
        # -P: the folder the app was opened in must not lend Python its modules.
        me = [self.python, "-P", "-m", "geoctl", COMMAND]
        done = await self.runner.run([*me, "start", str(self.folder), job], timeout=BEGIN_TIMEOUT)
        if not done.ok:
            self.remove(job)
            said = done.stderr.strip().splitlines()
            raise GeoctlError("job", f"could not start it: {said[-1] if said else 'no reason given'}")
        return job

    def stop(self, job: str) -> None:
        self.record(job)
        self.file(job, "stop").touch()

    # --- looking ------------------------------------------------------------------------------------------------------

    def record(self, job: str) -> dict[str, Any]:
        record = read_json(self.file(job, "json"))
        if record is None:
            raise GeoctlError("no_job", f"no job {job!r} (or its record does not read)")
        return record

    def ids(self) -> list[str]:
        """Newest first."""
        with contextlib.suppress(OSError):
            return sorted((p.stem for p in self.folder.glob("*.json") if JOB_ID.match(p.stem)), reverse=True)
        return []

    def running(self, job: str) -> bool:
        lock = locks.Lock(self.file(job, "lock"))
        if not lock.path.exists():
            return False
        try:
            free = lock.take({})
        except OSError:
            return True  # nobody can tell: not a reason to call it dead
        lock.let_go()
        return not free

    def look(self, job: str, lines: int = 20) -> dict[str, Any]:
        """A job's state: `starting`, `running`, `done` (with its result), or `lost`: its process ended without one."""
        record = self.record(job)
        seen: dict[str, Any] = {"job": job, "tool": record.get("tool"), "started": record.get("started")}
        result = read_json(self.file(job, "result"))
        if result is None:
            state = "running" if self.running(job) else ""
            # It may have ended between the two looks.
            result = None if state else read_json(self.file(job, "result"))
            if result is None:
                seen["state"] = state or ("starting" if self.age(record) < BEGIN_TIMEOUT else "lost")
        if result is not None:
            seen.update(state="done", result=result)
            return seen
        seen["seconds"] = round(self.age(record))
        with contextlib.suppress(OSError):
            text = self.file(job, "log").read_text(encoding="utf-8", errors="replace")
            seen["progress"] = [line.removeprefix("geoctl: ") for line in text.splitlines()[-lines:]]
        return seen

    def age(self, record: dict[str, Any]) -> float:
        with contextlib.suppress(ValueError, TypeError, KeyError):
            return (datetime.now().astimezone() - datetime.fromisoformat(record["started"])).total_seconds()
        return BEGIN_TIMEOUT

    async def wait(self, job: str, seconds: float) -> dict[str, Any]:
        """The job's state once it is over, or as it is after `seconds`."""
        loop = asyncio.get_running_loop()
        until = loop.time() + seconds
        while True:
            seen = self.look(job)
            left = until - loop.time()
            if seen["state"] in ("done", "lost") or left <= 0:
                return seen
            await asyncio.sleep(min(0.25, left))

    # --- keeping few --------------------------------------------------------------------------------------------------

    def prune(self) -> None:
        for job in self.ids()[KEEP:]:
            if not self.running(job):
                self.remove(job)

    def remove(self, job: str) -> None:
        for what in ("lock", "log", "stop", "result", "json"):
            with contextlib.suppress(OSError):
                self.file(job, what).unlink(missing_ok=True)


def read_json(path: Path) -> dict[str, Any] | None:
    with contextlib.suppress(OSError, ValueError):
        said = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(said, dict):
            return said
    return None


def write_whole(path: Path, doc: dict[str, Any]) -> None:
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(doc, f, default=str)
    tmp.replace(path)


# --- in the job's own processes ---------------------------------------------------------------------------------------


def main(argv: Sequence[str]) -> int:
    step, folder, job = argv
    jobs = Jobs(Path(folder), Runner())
    if step == "start":
        me = [jobs.python, "-P", "-m", "geoctl", COMMAND, "run", folder, job]
        return 0 if asyncio.run(_start(jobs, job, me)) else 1
    # What `interrupt` sends reaches this process too. A function, since programs would inherit "ignore".
    if sys.platform == "win32":
        signal.signal(signal.SIGBREAK, lambda *_: None)
    else:
        signal.signal(signal.SIGINT, lambda *_: None)
    lock = locks.Lock(jobs.file(job, "lock"))
    try:  # A job begins once: Windows may have started it without saying so in time, and `_start` then did so again.
        os.close(os.open(lock.path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
    except FileExistsError:
        return 1
    if not lock.take({"pid": os.getpid()}, wait=5):  # somebody looking holds it for a moment
        return 1
    try:
        with jobs.file(job, "log").open("a", encoding="utf-8") as log:
            result = asyncio.run(_run(jobs, job, log))
        write_whole(jobs.file(job, "result"), result)
    finally:
        lock.let_go()
    return 0


async def _start(jobs: Jobs, job: str, me: Sequence[str]) -> int | None:
    if sys.platform == "win32":
        pid, why = await jobs.runner.spawn_outside(me)
        if pid:
            return pid
        with jobs.file(job, "log").open("a", encoding="utf-8") as log:
            log.write(
                f"note: closing the app that asked for this job ends it too: Windows did not start it apart: {why}\n"
            )
    return await jobs.runner.spawn(me)


async def _run(jobs: Jobs, job: str, log: Any) -> dict[str, Any]:
    from geoctl import cli  # it imports this module

    argv = [str(a) for a in jobs.record(job)["argv"]]
    work = asyncio.create_task(cli.answer(argv, jobs.runner, log))
    stop = jobs.file(job, "stop")
    while not (await asyncio.wait({work}, timeout=0.5))[0]:
        if stop.exists():
            interrupt()
            work.cancel()  # before the command sees its program fail, and starts to put things right
            await asyncio.wait({work})
            break
    try:
        return work.result()
    except asyncio.CancelledError:
        message = "it was stopped before it was done: look at status and doctor before anything else"
        return error("interrupted", message)
    except Exception as e:
        log.write(traceback.format_exc())
        return error("crashed", f"Geoctl failed in a way it does not know ({type(e).__name__}: {e})")


def interrupt() -> None:
    """Ctrl+C for the programs this job runs, and for those they run: cancelling reaches only the first ones."""
    if sys.platform == "win32":
        os.kill(0, signal.CTRL_BREAK_EVENT)  # 0: all that share this job's own console
    elif os.getpgrp() == os.getpid():  # a job leads a group of its own; never signal another's
        os.killpg(os.getpid(), signal.SIGINT)


def error(code: str, message: str) -> dict[str, Any]:
    return {"ok": False, "error": {"code": code, "message": message}, "warnings": []}
