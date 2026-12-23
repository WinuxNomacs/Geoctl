"""`geoctl wsl compact` (Windows only): gives Windows back the space WSL2's virtual disks keep after files inside them
are deleted. A disk grows as it fills and never shrinks by itself.

Two disks: the WSL distro's own (its WebODM, media and database), compacted by `wsl --manage <distro> --compact`
(WSL 3.0 and later), and Docker Desktop's data disk (`docker_data.vhdx`: every image, volume and build cache), which
`wsl --manage` cannot reach, compacted by `diskpart` as administrator. Both must be offline: WebODM is stopped first
(by the distro's own Geoctl, which manages it), then Docker Desktop, then WSL.

The order: refuse while something processes; a backup of each running install; `fstrim` in both distros (Windows
cannot see ext4's free space, so only trimmed blocks come back); stop; compact; start Docker Desktop and the installs
that were running. Other stacks on the engine stop with Docker Desktop and are not started again. No copy of a disk is
made first: a backup holds the database, not media or Docker's volumes.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path, PureWindowsPath
from typing import Any

from geoctl.output import GeoctlError, Refused
from geoctl.runner import ERROR_CANCELLED, Runner

LXSS = r"HKCU\Software\Microsoft\Windows\CurrentVersion\Lxss"
DOCKER_DISTRO = "docker-desktop"
DOCKER_DISK = "docker_data.vhdx"
# Docker Desktop's data disk is mounted here inside its own distro (Docker Desktop 4.x, seen 2026-11-29).
DOCKER_DISK_MOUNT = "/mnt/docker-desktop-disk"
WSL_ENV = {"WSL_UTF8": "1"}  # wsl.exe's own messages in UTF-8 instead of UTF-16
COMPACT_TIMEOUT = 3 * 3600
GEOCTL_TIMEOUT = 3600


@dataclass
class Disk:
    what: str
    path: str
    size: int = 0


@dataclass
class Compaction:
    distro: str
    distro_disk: Disk
    docker_disk: Disk | None
    installs: list[dict[str, Any]] = field(default_factory=list)  # name, running, processing


def _clean(text: str) -> str:
    """wsl.exe's output, UTF-16 when WSL_UTF8 did not reach it, read as UTF-8: drop the NULs."""
    return text.replace("\x00", "").replace("\r", "")


def _windows_path(p: str) -> str:
    return p.removeprefix("\\\\?\\")


def distros_from_reg(output: str) -> tuple[str, dict[str, str]]:
    """(the default distro's key, {name: disk path}) from `reg query HKCU\\...\\Lxss /s`."""
    default, key, disks = "", "", {}
    entry: dict[str, dict[str, str]] = {}
    for line in output.replace("\r", "").splitlines():
        if line.startswith("HKEY_"):
            key = line.strip().rsplit("\\", 1)[-1]
            entry[key] = {}
            continue
        parts = line.strip().split(None, 2)
        if len(parts) == 3 and parts[1].startswith("REG_"):
            if parts[0] == "DefaultDistribution":
                default = parts[2]
            elif key:
                entry[key][parts[0]] = parts[2]
    names = {}
    for k, values in entry.items():
        if "DistributionName" in values and "BasePath" in values:
            name = values["DistributionName"]
            names[k] = name
            disks[name] = str(
                PureWindowsPath(_windows_path(values["BasePath"])) / values.get("VhdFileName", "ext4.vhdx")
            )
    return names.get(default, ""), disks


class WslCompact:
    def __init__(
        self,
        runner: Runner,
        *,
        distro: str = "",
        geoctl: list[str] | None = None,
        cd: str = "",
        say: Any = None,
        warn: Any = None,
        platform: str = "",
        env: dict[str, str] | None = None,
        size: Callable[[str], int] | None = None,
        exists: Callable[[str], bool] | None = None,
    ) -> None:
        self.runner = runner
        self.distro = distro
        self.geoctl = geoctl or ["geoctl"]
        self.cd = cd
        self.say = say or (lambda line: None)
        self.warnings: list[str] = []
        self._warn = warn
        self.platform = platform or sys.platform
        self.env = os.environ if env is None else env
        # Tests give their own: the disks are Windows paths.
        self.size = size or _size
        self.exists = exists or (lambda p: Path(p).is_file())

    def note(self, warning: str) -> None:
        self.warnings.append(warning)
        if self._warn:
            self._warn(warning)

    # --- finding the disks and the installs --------------------------------------------------------------------------

    async def wsl(self, *args: str, timeout: float = 600) -> tuple[int, str]:
        done = await self.runner.run(["wsl.exe", *args], timeout=timeout, env=WSL_ENV)
        return done.returncode, _clean(done.stdout + done.stderr).strip()

    def docker_disk(self, distro_disks: dict[str, str]) -> Disk | None:
        """Docker Desktop's data disk: beside its distro's folder, where its settings put it, or its default place."""
        candidates = []
        if DOCKER_DISTRO in distro_disks:
            candidates.append(PureWindowsPath(distro_disks[DOCKER_DISTRO]).parent.parent / "disk" / DOCKER_DISK)
        settings = Path(self.env.get("APPDATA", "")) / "Docker" / "settings-store.json"
        try:
            custom = json.loads(settings.read_text(encoding="utf-8")).get("CustomWslDistroDir", "")
        except (OSError, json.JSONDecodeError):
            custom = ""
        if custom:
            candidates.append(PureWindowsPath(custom) / "disk" / DOCKER_DISK)
        if self.env.get("LOCALAPPDATA"):
            candidates.append(PureWindowsPath(self.env["LOCALAPPDATA"]) / "Docker" / "wsl" / "disk" / DOCKER_DISK)
        for c in candidates:
            if self.exists(str(c)):
                return Disk("Docker Desktop's data", str(c))
        return None

    async def distro_geoctl(self, *args: str, timeout: float = GEOCTL_TIMEOUT) -> dict[str, Any]:
        """Runs the distro's own Geoctl (in a login shell, so a uv-installed one is on PATH) and reads its JSON."""
        cmd = ["-d", self.distro, "--shell-type", "login"] + (["--cd", self.cd] if self.cd else [])
        done = await self.runner.run(
            ["wsl.exe", *cmd, "--", *self.geoctl, "--json", *args], timeout=timeout, env=WSL_ENV
        )
        try:
            doc: dict[str, Any] = json.loads(done.stdout)
        except json.JSONDecodeError:
            raise GeoctlError(
                "distro_geoctl",
                f"Geoctl in {self.distro} did not answer ({' '.join(self.geoctl)} {' '.join(args)}: "
                f"{_clean(done.stderr).strip() or f'exit {done.returncode}'}); give its command with --geoctl",
            ) from None
        if not doc.get("ok"):
            error = doc.get("error", {})
            cls = Refused if done.returncode == 3 else GeoctlError
            raise cls(str(error.get("code", "distro_geoctl")), f"in {self.distro}: {error.get('message', '')}")
        data: dict[str, Any] = doc.get("data", {})
        return data

    async def survey(self) -> Compaction:
        if self.platform != "win32":
            raise GeoctlError("windows_only", "geoctl wsl compact runs on Windows (WSL is shut down while it runs)")
        reg = await self.runner.run(["reg.exe", "query", LXSS, "/s"], timeout=30)
        default, disks = distros_from_reg(reg.stdout if reg.ok else "")
        self.distro = self.distro or default
        if not self.distro or self.distro not in disks:
            known = ", ".join(n for n in disks if n != DOCKER_DISTRO) or "none"
            raise GeoctlError("no_distro", f"no WSL distro {self.distro or '(default)'} (found: {known})")
        plan = Compaction(self.distro, Disk(f"{self.distro}'s", disks[self.distro]), self.docker_disk(disks))
        for disk in (plan.distro_disk, plan.docker_disk):
            if disk is not None:
                disk.size = self.size(disk.path)
        installs = await self.distro_geoctl("installs")
        for name, table in sorted(installs.get("installs", {}).items()):
            if table.get("kind") != "docker":
                continue
            status = await self.distro_geoctl("status", "--install", name)
            running = any(c.get("state") == "running" for c in status.get("containers", []))
            plan.installs.append({"name": name, "running": running, "processing": status.get("processing", {})})
        return plan

    def steps(self, plan: Compaction) -> list[str]:
        running = [i["name"] for i in plan.installs if i["running"]]
        disks = [plan.distro_disk] + ([plan.docker_disk] if plan.docker_disk else [])
        out = [
            f"backs up {', '.join(running)} (geoctl backup in {plan.distro})"
            if running
            else "no install runs: no backup",
            f"trims the free space inside {plan.distro} and {DOCKER_DISTRO} (fstrim)",
            "stops "
            + (f"{', '.join(running)}, then " if running else "")
            + "Docker Desktop (every stack on it stops) and WSL (wsl --shutdown)",
            *(f"compacts {d.what} disk {d.path} ({_gb(d.size)})" for d in disks),
        ]
        if plan.docker_disk:
            out.append(
                "Windows asks once for administrator rights (a UAC prompt): diskpart needs them for Docker's disk"
            )
        else:
            out.append("Docker Desktop's data disk was not found: only the distro's disk is compacted")
        out.append(
            "starts Docker Desktop" + (f" and {', '.join(running)} again" if running else "") + "; other stacks stay "
            "stopped"
        )
        return out

    # --- the compaction ---------------------------------------------------------------------------------------------

    def refuse_if_busy(self, plan: Compaction, force: bool) -> None:
        if force:
            return
        for i in plan.installs:
            p = i["processing"]
            if not p.get("known", False) and i["running"]:
                raise Refused("busy_unknown", f"cannot tell whether {i['name']} is processing; --force to go on")
            if p.get("reasons"):
                raise Refused(
                    "busy", f"{i['name']} is busy: {'; '.join(p['reasons'])}. Compacting stops it: wait, or --force"
                )

    async def diskpart(self, disk: Disk) -> tuple[bool, str]:
        """diskpart, as administrator, on a Geoctl-written script; its output goes to a file Geoctl reads after."""
        with tempfile.TemporaryDirectory(prefix="geoctl-") as tmp:
            script, out = Path(tmp) / "compact.txt", Path(tmp) / "diskpart.txt"
            script.write_text(
                f'select vdisk file="{disk.path}"\nattach vdisk readonly\ncompact vdisk\ndetach vdisk\nexit\n',
                encoding="utf-8",
            )
            # cmd.exe is there only to send diskpart's output to a file: the line holds no one's input, only the two
            # paths of Geoctl's own temporary folder. /s strips the outer quotes and keeps the rest as it is.
            done = await self.runner.run_as_admin(
                "cmd.exe", f'/d /s /c ""diskpart.exe" /s "{script}" > "{out}" 2>&1"', timeout=COMPACT_TIMEOUT
            )
            text = _clean(_console_text(out.read_bytes())) if out.exists() else ""
        if done.returncode == ERROR_CANCELLED:
            return False, "the administrator prompt was declined: Docker's disk was not compacted"
        if not done.ok:
            return False, f"diskpart failed (exit {done.returncode}):\n{text.strip()}"
        return True, text.strip()

    async def compact(self, force: bool = False) -> dict[str, Any]:
        plan = await self.survey()
        self.refuse_if_busy(plan, force)
        running = [i["name"] for i in plan.installs if i["running"]]
        result: dict[str, Any] = {"distro": plan.distro, "disks": [], "restarted": []}
        for name in running:
            self.say(f"backing up {name}")
            await self.distro_geoctl("backup", "--install", name)
        self.say(f"trimming the free space in {plan.distro} and {DOCKER_DISTRO}")
        for distro, args in (
            (plan.distro, ["-u", "root", "--", "fstrim", "-av"]),
            (DOCKER_DISTRO, ["--", "fstrim", "-v", DOCKER_DISK_MOUNT]),
        ):
            code, text = await self.wsl("-d", distro, *args, timeout=1800)
            if code != 0:
                self.note(f"fstrim in {distro} failed ({text or f'exit {code}'}): less space comes back")
        for name in running:
            self.say(f"stopping {name}")
            await self.distro_geoctl("stop", "--install", name, *(["--force"] if force else []))
        self.say("stopping Docker Desktop, then WSL")
        if not (await self.runner.run(["docker", "desktop", "stop"], timeout=600)).ok:
            self.note("docker desktop stop failed: wsl --shutdown stops its distro")
        code, text = await self.wsl("--shutdown", timeout=300)
        if code != 0:
            again = f", then geoctl start in {plan.distro} for {', '.join(running)}" if running else ""
            raise GeoctlError(
                "wsl", f"wsl --shutdown failed ({text}); nothing was compacted. Start Docker Desktop again{again}"
            )
        try:
            self.say(f"compacting {plan.distro_disk.path} (wsl --manage {plan.distro} --compact)")
            code, text = await self.wsl("--manage", plan.distro, "--compact", timeout=COMPACT_TIMEOUT)
            result["disks"].append(self.measured(plan.distro_disk, code == 0, text))
            if plan.docker_disk:
                self.say("Windows will now ask for administrator rights (UAC), for diskpart on Docker's disk")
                ok, text = await self.diskpart(plan.docker_disk)
                result["disks"].append(self.measured(plan.docker_disk, ok, text))
        finally:
            self.say("starting Docker Desktop")
            if not (await self.runner.run(["docker", "desktop", "start"], timeout=900)).ok:
                self.note("Docker Desktop did not start: start it, then geoctl start in the distro")
            else:
                for name in running:
                    try:
                        await self.distro_geoctl("start", "--install", name)
                        result["restarted"].append(name)
                    except GeoctlError as e:
                        self.note(f"{name} did not start again: {e.message}")
        return result

    def measured(self, disk: Disk, ok: bool, text: str) -> dict[str, Any]:
        after = self.size(disk.path)
        if not ok:
            self.note(f"{disk.what} disk was not compacted: {text}")
        return {"disk": disk.path, "what": disk.what, "ok": ok, "before": disk.size, "after": after, "output": text}


def _console_text(raw: bytes) -> str:
    """A console program's output redirected to a file: the console's OEM code page on Windows."""
    if raw[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return raw.decode("utf-16", errors="replace")
    return raw.decode("oem" if sys.platform == "win32" else "utf-8", errors="replace")


def _size(path: str) -> int:
    try:
        return Path(path).stat().st_size
    except OSError:
        return 0


def _gb(n: int) -> str:
    return f"{n / 1e9:.1f} GB" if n else "size unknown"
