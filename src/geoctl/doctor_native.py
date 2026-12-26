"""`geoctl doctor` for WebODM's native desktop app: read-only, from the app's files and processes, like doctor.py's."""

from __future__ import annotations

import shutil
from datetime import UTC, datetime
from pathlib import Path

from geoctl.backends.macos_keep_awake import KeepAwake
from geoctl.backends.native import DUMP_GLOB, NativeBackend
from geoctl.backends.native_macos import NativeMacBackend
from geoctl.backends.native_windows import NativeWindowsBackend
from geoctl.doctor import LOW_DISK_SHARE, OLD_BACKUP_DAYS, Finding, _size

# Inno Setup's uninstall log names each file it will delete, in UTF-16; one listing the database folder deletes it.
UNINSTALL_LOG = "unins000.dat"
DB_IN_LOG = "data\\db\\".encode("utf-16-le")
# The app's own copy of the database from its Postgres 9.6 to 18 upgrade, which it never removes.
OLD_DB_COPY = "db-backup-9.6"
# A Mac kept awake this long is more likely held by a stuck task than by a real one.
LONG_HOLD_HOURS = 24


def _folder_size(folder: Path) -> int:
    return sum(p.stat().st_size for p in folder.rglob("*") if p.is_file())


class NativeDoctor:
    def __init__(self, backend: NativeBackend) -> None:
        self.b = backend
        self.i = backend.install
        self.findings: list[Finding] = []

    def add(self, check: str, level: str, message: str, fix: str = "") -> None:
        self.findings.append(Finding(check, level, message, fix))

    async def run(self) -> list[Finding]:
        self.b.require_platform()
        folder = Path(self.i.webodm_dir)
        if not self.b.exe.is_file():
            self.add("install", "problem", f"no {self.b.APP} in {folder}", "geoctl discover finds where it is")
            return self.findings
        self.add("install", "ok", f"WebODM {self.b.version() or 'unknown'} (native, build {self.b.build() or '?'})")
        await self.check_state()
        self.check_disks()
        self.check_backups()
        if isinstance(self.b, NativeWindowsBackend):
            self.check_uninstaller()
            self.check_old_db_copy()
        if isinstance(self.b, NativeMacBackend):
            await self.check_signature(self.b)
            await self.check_time_machine()
            await self.check_keep_awake(self.b)
        return self.findings

    async def check_state(self) -> None:
        s = await self.b.status()
        if not s["running"]:
            if isinstance(self.b, NativeMacBackend) and (left := await self.b.processes()):
                pids = ", ".join(map(str, left))
                self.add(
                    "state", "warning", f"processes of an earlier run are left (PIDs {pids})", "geoctl stop --force"
                )
            self.add("state", "info", "WebODM is not running", "geoctl start")
            return
        if s["mode"] == "headless":
            self.add(
                "state",
                "warning",
                f"WebODM runs in headless mode (PID {s['pid']}), serving every address on port {s['port']}",
                "geoctl restart starts the desktop mode (127.0.0.1 only)",
            )
        if s["answers"]:
            self.add("state", "ok", f"WebODM runs (PID {s['pid']}, {s['mode']} mode) and answers at {s['url']}")
        else:
            log = self.b.logs / "app.log"
            self.add("state", "problem", f"WebODM runs (PID {s['pid']}) but {s['url']} does not answer", f"see {log}")
        p = s["processing"]
        if not p["known"]:
            self.add("processing", "warning", "cannot tell whether something is processing: stop and restart refuse")
        elif p["reasons"]:
            self.add("processing", "info", "; ".join(p["reasons"]) + ": stop, restart and upgrade wait for it")
        else:
            self.add("processing", "ok", "nothing is processing")

    def check_disks(self) -> None:
        seen: set[int] = set()
        for what, path in (("data", self.b.data), ("backups", Path(self.i.backup_dir) if self.i.backup_dir else None)):
            if path is None or not path.exists():
                continue
            try:
                usage, dev = shutil.disk_usage(path), path.stat().st_dev
            except OSError:
                continue
            if dev in seen:
                continue
            seen.add(dev)
            share = usage.free / usage.total if usage.total else 0
            msg = f"{what} disk ({path}): {_size(usage.free)} free of {_size(usage.total)} ({share:.0%})"
            if share < LOW_DISK_SHARE:
                self.add("disk", "warning", msg, "free space before processing large datasets or upgrading")
            else:
                self.add("disk", "ok", msg)

    def check_backups(self) -> None:
        if not self.i.backup_dir:
            self.add("backups", "warning", "no backup_dir in the settings: backup and upgrade refuse", "geoctl adopt")
            return
        folder = Path(self.i.backup_dir)
        dumps = sorted(folder.glob(DUMP_GLOB)) if folder.is_dir() else []
        if not dumps:
            self.add("backups", "warning", f"no database backup in {folder}", "geoctl backup (WebODM must run)")
            return
        newest = dumps[-1]
        age = (datetime.now(UTC) - datetime.fromtimestamp(newest.stat().st_mtime, UTC)).days
        old = age > OLD_BACKUP_DAYS
        msg = f"{len(dumps)} backup(s); the newest, {newest.name}, is {age} day(s) old"
        self.add("backups", "info" if old else "ok", msg, "geoctl backup" if old else "")
        missing = [n for n in self.b.kept_files if not (folder / n).exists()]
        if missing:
            self.add(
                "backups", "warning", f"not kept with the backups: {', '.join(missing)}", "geoctl backup copies them"
            )

    async def check_signature(self, b: NativeMacBackend) -> None:
        wrong = await b.signature()
        if wrong:
            self.add("signature", "problem", f"the app's signature does not verify: {wrong}", "install the app again")
        else:
            self.add("signature", "ok", "the app is whole and signed by its developer")

    async def check_time_machine(self) -> None:
        """Geoctl's backups hold the database only: photos and results have no copy unless the Mac itself has one."""
        done = await self.b.runner.run(["/usr/bin/tmutil", "destinationinfo"], timeout=30)
        if "No destinations configured" in done.stdout + done.stderr:
            self.add(
                "time-machine",
                "info",
                "Time Machine is not set up: geoctl backup copies the database only, not the photos and results"
                f" ({self.b.data / 'media'})",
                "System Settings > General > Time Machine, unless another backup covers them",
            )

    async def check_keep_awake(self, b: NativeMacBackend) -> None:
        s = await KeepAwake(b).status()
        again = "geoctl keep-awake install"
        if not s["installed"] and not s["loaded"]:
            self.add("keep-awake", "info", "nothing keeps this Mac awake while WebODM processes", again)
        elif not s["program_exists"]:
            what = s["program"] or f"readable {s['plist']}"
            self.add("keep-awake", "warning", f"the keep-awake helper cannot start: no {what}", again)
        elif not s["loaded"]:
            self.add("keep-awake", "warning", "the keep-awake helper is installed, but macOS has not loaded it", again)
        elif s["last_exit"]:
            self.add(
                "keep-awake",
                "warning",
                f"the keep-awake helper's last run failed (exit code {s['last_exit']})",
                f"see {s['log']}; {again} if Geoctl was moved",
            )
        elif s["held_since"]:
            since = datetime.fromisoformat(s["held_since"])
            hours = (datetime.now(UTC) - since).total_seconds() / 3600
            msg = f"the Mac is kept awake for WebODM's tasks since {since:%Y-%m-%d %H:%M}"
            if hours > LONG_HOLD_HOURS:
                self.add("keep-awake", "warning", f"{msg} ({hours:.0f} hours)", "cancel a stuck task in WebODM")
            else:
                self.add("keep-awake", "ok", msg)
        else:
            self.add("keep-awake", "ok", "the Mac is kept awake while WebODM processes, on AC power")

    def check_uninstaller(self) -> None:
        log = Path(self.i.webodm_dir) / UNINSTALL_LOG
        try:
            lists_db = DB_IN_LOG in log.read_bytes()
        except OSError:
            return
        if lists_db:
            self.add(
                "uninstaller",
                "warning",
                f"the app's uninstaller ({log.with_suffix('.exe').name}) deletes its database: its log lists data\\db",
                f"never run it without a copy of {self.b.data}",
            )

    def check_old_db_copy(self) -> None:
        old = self.b.data / OLD_DB_COPY
        if old.is_dir():
            self.add(
                "leftover",
                "info",
                f"{old} ({_size(_folder_size(old))}) is the app's copy of its database from before Postgres 18",
                "it can be deleted by hand once the database is known good (Geoctl leaves it)",
            )
