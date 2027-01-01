"""Running other programs (docker, git, bash): the one place Geoctl starts a process.

Backends take a Runner, so tests give them a fake one (tests/fakes.py) with scripted answers instead of putting
fake programs on PATH (which works differently on Windows).
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import sys
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class Completed:
    args: tuple[str, ...]
    returncode: int
    stdout: str = ""
    stderr: str = ""
    timed_out: bool = False

    @property
    def ok(self) -> bool:
        return self.returncode == 0 and not self.timed_out


class Runner:
    """Runs a program without a shell and waits for it, up to a deadline.

    `stdin_file` feeds a file to the program's input and `stdout_file` writes its output to a file (binary, streamed:
    a database dump never passes through memory). The output file is made owner-only, since dumps hold password hashes.
    """

    # Whether a program `spawn` started may end with the app that runs this one: nothing let it out.
    tied = False

    async def run(
        self,
        args: Sequence[str],
        *,
        timeout: float | None = None,
        cwd: str | None = None,
        env: Mapping[str, str] | None = None,
        stdin: bytes | None = None,
        stdin_file: Path | None = None,
        stdout_file: Path | None = None,
    ) -> Completed:
        merged = None if env is None else {**os.environ, **env}
        with contextlib.ExitStack() as files:
            stdin_arg: Any = asyncio.subprocess.DEVNULL
            if stdin is not None:
                stdin_arg = asyncio.subprocess.PIPE
            elif stdin_file is not None:
                stdin_arg = files.enter_context(stdin_file.open("rb"))
            stdout_arg: Any = asyncio.subprocess.PIPE
            if stdout_file is not None:
                fd = os.open(stdout_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_BINARY", 0), 0o600)
                stdout_arg = files.enter_context(os.fdopen(fd, "wb"))
            try:
                proc = await asyncio.create_subprocess_exec(
                    *args, cwd=cwd, env=merged, stdin=stdin_arg, stdout=stdout_arg, stderr=asyncio.subprocess.PIPE
                )
            except FileNotFoundError:
                return Completed(tuple(args), 127, "", f"{args[0]}: not found")
            try:
                out, err = await asyncio.wait_for(proc.communicate(stdin), timeout)
            except TimeoutError:
                with contextlib.suppress(ProcessLookupError):
                    proc.kill()
                out, err = await proc.communicate()
                return Completed(
                    tuple(args),
                    proc.returncode if proc.returncode is not None else -1,
                    (out or b"").decode(errors="replace"),
                    err.decode(errors="replace"),
                    timed_out=True,
                )
            except asyncio.CancelledError:  # nobody waits for it any more
                await _end(proc)
                raise
        return Completed(
            tuple(args),
            proc.returncode if proc.returncode is not None else -1,
            (out or b"").decode(errors="replace"),
            err.decode(errors="replace"),
        )

    async def spawn(self, args: Sequence[str], *, cwd: str | None = None) -> int | None:
        """Starts a program that keeps running (an app that serves until it is quit) without waiting for it, detached
        from this process and its terminal; its PID, or None when it is not there."""
        import subprocess

        def start(flags: int) -> int:
            return subprocess.Popen(
                list(args),
                cwd=cwd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=flags,
                start_new_session=sys.platform != "win32",
            ).pid

        flags = 0
        try:
            if sys.platform == "win32":
                # A console that is never shown: without any, each console program it starts would open a window.
                flags = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
                # Out of the job object an app may hold its programs in, which would end this one with the app.
                with contextlib.suppress(PermissionError):
                    return await asyncio.to_thread(start, flags | subprocess.CREATE_BREAKAWAY_FROM_JOB)
                if pid := await self.spawn_outside(args, cwd=cwd):  # that job object lets nobody out
                    return pid
                self.tied = True
            return await asyncio.to_thread(start, flags)
        except FileNotFoundError:
            return None

    async def spawn_outside(self, args: Sequence[str], *, cwd: str | None = None) -> int | None:
        """Windows only: started by Windows' own management service, which is in no app's job object; None when it
        does not do that. The program gets this one's environment, and a console that is never shown."""
        import subprocess

        what = {"GEOCTL_RUN": subprocess.list2cmdline(args), "GEOCTL_RUN_IN": cwd or str(Path.cwd())}
        shell = ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", SPAWN_PS]
        done = await self.run(shell, timeout=45, env=what)
        pid = done.stdout.strip()
        return int(pid) if done.ok and pid.isdigit() else None

    async def run_as_admin(self, program: str, parameters: str, *, timeout: float | None = None) -> Completed:
        """Windows only: runs a program as administrator through one UAC prompt (say first that it is coming), and
        waits for it. Only its exit code comes back. `parameters` is the command line after the program, as Windows
        passes it on (quoted by the caller: cmd.exe and other programs parse it their own way)."""
        return await asyncio.to_thread(_run_as_admin, program, parameters, timeout)


# CreateFlags: a console of its own (16) and out of the job object (0x1000000). What to run comes in the environment,
# where nothing has to be quoted.
SPAWN_PS = """
$ErrorActionPreference = 'Stop'
$all = @(Get-ChildItem env: | Where-Object { $_.Name -notlike 'GEOCTL_RUN*' } |
    ForEach-Object { "$($_.Name)=$($_.Value)" })
$how = New-CimInstance -ClassName Win32_ProcessStartup -ClientOnly -Property @{
    CreateFlags = [uint32]16777232; ShowWindow = [uint16]0; EnvironmentVariables = [string[]]$all }
$made = Invoke-CimMethod -ClassName Win32_Process -MethodName Create -Arguments @{
    CommandLine = $env:GEOCTL_RUN; CurrentDirectory = $env:GEOCTL_RUN_IN; ProcessStartupInformation = $how }
if ($made.ReturnValue -ne 0) { throw "Win32_Process.Create answered $($made.ReturnValue)" }
$made.ProcessId
"""

END_GRACE = 10.0  # seconds to end in when asked


async def _end(proc: asyncio.subprocess.Process) -> None:
    """Asks a program to end, then makes it: git removes its lock files when asked, and leaves them when killed (then
    the next git command fails). Looks at the exit code and does not wait(): that also waits for whatever the program
    started and left behind with its output."""
    for end, grace in ((proc.terminate, END_GRACE), (proc.kill, END_GRACE)):
        with contextlib.suppress(ProcessLookupError):
            end()
        until = time.monotonic() + grace
        while proc.returncode is None and time.monotonic() < until:  # noqa: ASYNC110
            await asyncio.sleep(0.05)
        if proc.returncode is not None:
            break
    transport = getattr(proc, "_transport", None)  # asyncio has no public way to let go of the pipes
    if transport is not None:
        transport.close()


SW_HIDE = 0
SEE_MASK_NOCLOSEPROCESS = 0x40
SEE_MASK_NOASYNC = 0x100
ERROR_CANCELLED = 1223  # the person said no at the administrator prompt
WAIT_TIMEOUT = 0x102


def _run_as_admin(program: str, parameters: str, timeout: float | None) -> Completed:
    """Windows only: one UAC prompt, then the program runs elevated and hidden; this waits for it and reads its exit
    code. An elevated program cannot write to this process's pipes, so its output is not captured."""
    cmd = (program, parameters)
    if sys.platform != "win32":
        return Completed(cmd, 1, "", "administrator rights are asked for on Windows only")
    import ctypes
    from ctypes import wintypes

    class ShellExecuteInfo(ctypes.Structure):
        _fields_ = (
            ("cbSize", wintypes.DWORD),
            ("fMask", wintypes.ULONG),
            ("hwnd", wintypes.HWND),
            ("lpVerb", wintypes.LPCWSTR),
            ("lpFile", wintypes.LPCWSTR),
            ("lpParameters", wintypes.LPCWSTR),
            ("lpDirectory", wintypes.LPCWSTR),
            ("nShow", ctypes.c_int),
            ("hInstApp", wintypes.HINSTANCE),
            ("lpIDList", ctypes.c_void_p),
            ("lpClass", wintypes.LPCWSTR),
            ("hkeyClass", wintypes.HKEY),
            ("dwHotKey", wintypes.DWORD),
            ("hIconOrMonitor", wintypes.HANDLE),
            ("hProcess", wintypes.HANDLE),
        )

    shell32 = ctypes.WinDLL("shell32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    info = ShellExecuteInfo()
    info.cbSize = ctypes.sizeof(info)
    info.fMask = SEE_MASK_NOCLOSEPROCESS | SEE_MASK_NOASYNC
    info.lpVerb = "runas"
    info.lpFile = program
    info.lpParameters = parameters
    info.nShow = SW_HIDE
    if not shell32.ShellExecuteExW(ctypes.byref(info)):
        error = ctypes.get_last_error()
        if error == ERROR_CANCELLED:
            return Completed(cmd, ERROR_CANCELLED, "", "the administrator prompt was declined")
        return Completed(cmd, 1, "", f"could not start it as administrator (Windows error {error})")
    try:
        ms = 0xFFFFFFFF if timeout is None else int(timeout * 1000)
        if kernel32.WaitForSingleObject(info.hProcess, ms) == WAIT_TIMEOUT:
            return Completed(cmd, -1, "", "still running", timed_out=True)
        code = wintypes.DWORD()
        kernel32.GetExitCodeProcess(info.hProcess, ctypes.byref(code))
        return Completed(cmd, int(code.value))
    finally:
        kernel32.CloseHandle(info.hProcess)
