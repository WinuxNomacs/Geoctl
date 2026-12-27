"""`geoctl doctor`: a read-only health report of an install. Each check answers a Finding; none changes anything.

A finding may carry a suggested fix (a command or a step for a person). One with a safe remedy also carries a fix id:
`geoctl fix <id>` shows what that remedy would change, and applies it only with --yes (geoctl/fix.py). What needs the
network (newer WebODM, images, plugins) is `geoctl check`'s.
"""

from __future__ import annotations

import re
import shutil
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from geoctl.backends.database import dumps
from geoctl.backends.docker import NODE, SERVICES, DockerBackend, P, same_folder
from geoctl.config import is_volume
from geoctl.discover import WSL_NOTE, Found, docker_stacks, wsl_hosted
from geoctl.output import GeoctlError

LEVELS = ("ok", "info", "warning", "problem")
# Containers that stopped within this many seconds of each other stopped together (Docker or the machine shut down).
TOGETHER_SECONDS = 60
# Free space below this share of a disk is a warning: processing writes large files.
LOW_DISK_SHARE = 0.10
OLD_BACKUP_DAYS = 30


@dataclass
class Finding:
    check: str
    level: str
    message: str
    fix: str = ""
    fix_id: str = ""

    def to_dict(self) -> dict[str, str]:
        return asdict(self)


# Action logs a stop is looked up in: Geoctl's, and wo.sh's (the script Geoctl grew from) when it shares the folder.
ACTION_LOGS = ("geoctl.log", "wo.log")


def _stopped_by(log_dir: str, when: datetime) -> str | None:
    """The deliberate stop an action log records just after `when`, as "geoctl stop" or "wo.sh stop"; else None."""
    for name in ACTION_LOGS:
        try:
            lines = (Path(log_dir) / name).read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        for line in reversed(lines):
            parts = line.split()
            if len(parts) < 3 or parts[1] != "stop" or "result=ok" not in parts[2:]:
                continue
            try:
                t = datetime.fromisoformat(parts[0])
            except ValueError:
                continue
            if t.tzinfo and 0 <= (t - when).total_seconds() <= TOGETHER_SECONDS:
                return f"{'geoctl' if name == 'geoctl.log' else 'wo.sh'} stop"
    return None


def _when(stamp: str) -> datetime | None:
    """A Docker timestamp (nanoseconds, Z) as a datetime; None for Docker's zero time."""
    m = re.match(r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(\.\d+)?(Z|[+-]\d\d:\d\d)?$", stamp or "")
    if not m or stamp.startswith("0001-"):
        return None
    zone = m.group(3) or "Z"
    return datetime.fromisoformat(m.group(1) + ("+00:00" if zone == "Z" else zone))


def _version_tuple(v: str) -> tuple[int, ...]:
    return tuple(int(re.match(r"\d*", part).group() or 0) for part in v.lstrip("v").split("."))  # type: ignore[union-attr]


def version_gt(a: str, b: str) -> bool:
    """True when version a is newer than b (dotted numbers; a leading v and suffixes are ignored), as wo.sh's."""
    ta, tb = _version_tuple(a), _version_tuple(b)
    n = max(len(ta), len(tb))
    return ta + (0,) * (n - len(ta)) > tb + (0,) * (n - len(tb))


def _existing(path: str) -> Path | None:
    p = Path(path)
    while not p.exists():
        if p.parent == p:
            return None
        p = p.parent
    return p


def _size(n: int) -> str:
    return f"{n / 1e9:.1f} GB"


class Doctor:
    def __init__(self, backend: DockerBackend) -> None:
        self.b = backend
        self.i = backend.install
        self.findings: list[Finding] = []

    def add(self, check: str, level: str, message: str, fix: str = "", fix_id: str = "") -> None:
        self.findings.append(Finding(check, level, message, fix, fix_id))

    async def run(self) -> list[Finding]:
        if wsl_hosted(self.i.webodm_dir, self.b.platform):
            self.add("install", "problem", "not checked from Windows: " + WSL_NOTE.format(location=self.i.webodm_dir))
            return self.findings
        ok, why = await self.b.docker_ok()
        if not ok:
            self.add("docker", "problem", why, "start Docker Desktop (or the Docker service), then run doctor again")
            self.check_disks()
            return self.findings
        self.add("docker", "ok", f"Docker {why} answers")
        if not await self.check_checkout():
            return self.findings
        containers = await self.b.containers()
        await self.check_settings()
        await self.check_names(containers)
        await self.check_port(containers)
        await self.check_state(containers)
        await self.check_gpu(containers)
        self.check_disks()
        self.check_backups()
        await self.check_plugins()
        await self.check_splatnode()
        await self.check_busy(containers)
        return self.findings

    async def check_checkout(self) -> bool:
        w = Path(self.i.webodm_dir)
        if not (w / "webodm.sh").exists() or not (w / "docker-compose.yml").exists():
            self.add(
                "checkout", "problem", f"no WebODM checkout at {w}", "geoctl install, or fix webodm_dir in the settings"
            )
            return False
        version, commit = self.b.version(), await self.b.commit()
        if not commit:
            self.add(
                "checkout",
                "warning",
                f"{w} is not a git checkout: WebODM cannot be updated with git",
                "a fresh install from git, with the data folders kept",
            )
            return True
        self.add("checkout", "ok", f"WebODM {version or 'unknown'} at commit {commit}")
        done = await self.b.runner.run(
            ["git", "-C", str(w), "status", "--porcelain", "--untracked-files=no"], timeout=self.i.docker_timeout
        )
        if done.ok and done.stdout.strip():
            changed = [line[3:] for line in done.stdout.splitlines() if line.strip()]
            self.add(
                "checkout",
                "warning",
                f"files changed in the checkout: {', '.join(changed[:5])}"
                + (" and more" if len(changed) > 5 else "")
                + ": an update (git pull) may stop on them",
                f"look at them with: git -C {w} diff",
            )
        return True

    async def check_settings(self) -> None:
        """Whether the settings still match the stack Docker has (after someone changed it by hand)."""
        stacks, _ = await docker_stacks(self.b.runner, self.i.docker_timeout)
        stack: Found | None = next((s for s in stacks if s.kind == "docker" and s.id == self.b.project), None)
        if stack is None:
            self.add("settings", "info", f"no containers of project {self.b.project} yet: nothing to compare")
            return
        drift = []
        for key, found in (
            ("port", stack.details.get("port")),
            ("media_dir", stack.details.get("media_dir")),
            ("db_dir", stack.details.get("db_dir")),
        ):
            have = getattr(self.i, key)
            if found and str(found).rstrip("/\\") != str(have).rstrip("/\\"):
                drift.append(f"{key} is {have} in the settings but {found} in the containers")
        if Path(stack.location).exists() and not same_folder(stack.location, self.i.webodm_dir):
            drift.append(f"the containers were created from {stack.location}, not {self.i.webodm_dir}")
        if drift:
            self.add(
                "settings",
                "warning",
                "; ".join(drift),
                "take the containers' values into the settings, if they are this WebODM's",
                "readopt",
            )
        else:
            self.add("settings", "ok", "the settings match the containers")

    async def check_names(self, containers: dict[str, dict[str, Any]]) -> None:
        """Upstream's Compose files fix the container names: another stack using one blocks a start."""
        clashes = []
        for name in SERVICES:
            for c in await self.b.inspect(f"name=^{name}$"):
                project = c["Config"].get("Labels", {}).get(P + "project", "")
                if c.get("Name", "").lstrip("/") == name and project != self.b.project:
                    clashes.append(f"{name} (project {project or 'none'})")
        if clashes:
            self.add(
                "names",
                "problem",
                "containers with WebODM's fixed names belong to another stack: "
                + ", ".join(clashes)
                + ". Only one stock WebODM can run per Docker engine",
                "stop or rename the other stack (Geoctl does not touch it)",
            )

    async def check_port(self, containers: dict[str, dict[str, Any]]) -> None:
        port = str(self.i.port)
        ours = {c["Id"] for c in containers.values()}
        for c in await self.b.inspect("publish=" + port):
            if c["Id"] not in ours and c.get("State", {}).get("Running"):
                self.add(
                    "port",
                    "problem",
                    f"port {port} is published by container {c['Name'].lstrip('/')}",
                    "stop that container, or choose another port in the settings",
                )
                return
        self.add("port", "ok", f"no other container publishes port {port}")

    async def check_state(self, containers: dict[str, dict[str, Any]]) -> None:
        if not containers:
            self.add("state", "info", "no containers yet", "geoctl start", "start")
            return
        running = [s for s, c in containers.items() if self.b.running(c)]
        stopped = sorted(set(containers) - set(running))
        missing = sorted(set(SERVICES) - set(containers))
        if missing:
            self.add(
                "state", "problem", f"services missing: {', '.join(missing)}", "geoctl start recreates them", "start"
            )
        if not stopped:
            code = await self.b.url_code()
            if code is not None and 200 <= code < 400:
                self.add("state", "ok", f"all running; {self.b.url} answers (HTTP {code})")
            else:
                self.add(
                    "state",
                    "problem",
                    f"all containers run but {self.b.url} "
                    + ("does not answer" if code is None else f"answers HTTP {code}"),
                    "geoctl logs webapp",
                )
            return
        ends = {s: _when(containers[s]["State"].get("FinishedAt", "")) for s in stopped}
        times = [t for t in ends.values() if t]
        codes = {s: containers[s]["State"].get("ExitCode") for s in stopped}
        if not running:
            together = bool(times) and (max(times) - min(times)).total_seconds() <= TOGETHER_SECONDS
            when = max(times).strftime("%Y-%m-%d %H:%M UTC") if times else "an unknown time"
            killed = [s for s, code in codes.items() if code in (137, 143)]
            by = _stopped_by(self.i.log_dir, max(times)) if together and self.i.log_dir else None
            if by:
                why = f"all stopped together at {when}, by {by} (in the action log)"
            elif together:
                why = f"all stopped together at {when}: Docker or the machine was shut down"
                if killed:
                    why += f" ({', '.join(killed)} were killed after Docker's grace period, as on a normal stop)"
            else:
                why = f"all stopped (last at {when})"
            self.add("state", "info", why, "geoctl start, when WebODM is wanted", "start")
            return
        crashed = [f"{s} (exit {codes[s]})" for s in stopped]
        tail = ""
        first = next((s for s in stopped if codes[s] not in (0, None)), stopped[0])
        done = await self.b.docker("logs", "--tail", "15", containers[first]["Id"], timeout=30)
        if done.ok:
            tail = (done.stdout + done.stderr).strip()
        self.add(
            "state",
            "problem",
            f"partly running: {', '.join(crashed)} stopped while "
            f"{', '.join(running)} run" + (f". Last lines of {first}:\n{tail}" if tail else ""),
            f"geoctl logs {first}; geoctl restart once the cause is clear",
        )

    async def check_gpu(self, containers: dict[str, dict[str, Any]]) -> None:
        has_gpu, reason = await self.b.detect_gpu()
        mode = self.b.node_mode(containers)
        state = self.b.mode_state()
        if mode == "none":
            self.add("gpu", "info", f"no processing node yet; this host: {reason}")
        elif mode == "gpu":
            node = containers.get(NODE)
            if node and self.b.running(node):
                name = await self.b.node_gpu_name(node)
                if name:
                    self.add("gpu", "ok", f"processing on {name}")
                else:
                    self.add(
                        "gpu",
                        "problem",
                        "the GPU node runs but nvidia-smi does not work inside it",
                        "geoctl restart (a GPU start can fail once); if it stays, update the NVIDIA driver",
                    )
            else:
                self.add(
                    "gpu",
                    "ok" if has_gpu else "warning",
                    "GPU node (stopped)" + ("" if has_gpu else f", but this host now has no usable GPU: {reason}"),
                )
        elif has_gpu and self.i.gpu != "cpu":
            why = state.removeprefix("cpu-fallback").strip() if state.startswith("cpu-fallback") else ""
            self.add(
                "gpu",
                "warning",
                f"processing on the CPU although this host has a GPU ({reason})"
                + (f"; GPU mode failed at the last start: {why}" if why else ""),
                "geoctl restart (it tries the GPU again)",
                "gpu-restart",
            )
        else:
            self.add("gpu", "ok", f"CPU node ({reason})" if self.i.gpu == "auto" else "CPU node, as set")

    def check_disks(self) -> None:
        seen: set[int] = set()
        for what, path in (("media", self.i.media_dir), ("database", self.i.db_dir), ("backups", self.i.backup_dir)):
            p = _existing(path) if path and not is_volume(path) else None
            if p is None:
                continue
            try:
                usage = shutil.disk_usage(p)
                dev = p.stat().st_dev
            except OSError:
                continue
            if dev in seen:
                continue
            seen.add(dev)
            share = usage.free / usage.total if usage.total else 0
            msg = f"{what} disk ({p}): {_size(usage.free)} free of {_size(usage.total)} ({share:.0%})"
            if share < LOW_DISK_SHARE:
                self.add("disk", "warning", msg, "free space before processing large datasets")
            else:
                self.add("disk", "ok", msg)

    def check_backups(self) -> None:
        folder = Path(self.i.backup_dir)
        kept = dumps(folder)
        if not kept:
            self.add(
                "backups", "warning", f"no database backup in {folder}", "geoctl backup (WebODM must run)", "backup"
            )
            return
        newest = kept[-1]
        age = (datetime.now(UTC) - datetime.fromtimestamp(newest.stat().st_mtime, UTC)).days
        level = "info" if age > OLD_BACKUP_DAYS else "ok"
        self.add(
            "backups",
            level,
            f"{len(kept)} backup(s); the newest, {newest.name}, is {age} day(s) old",
            "geoctl backup" if level == "info" else "",
            "backup" if level == "info" else "",
        )
        if not (folder / "secret_key").exists() and (Path(self.i.webodm_dir) / ".secret_key").exists():
            self.add(
                "backups",
                "warning",
                "WebODM's .secret_key is not kept with the backups",
                "geoctl backup copies it",
                "backup",
            )

    async def check_plugins(self) -> None:
        version = self.b.version()
        if not version:
            return
        try:
            manifests = await self.b.plugin_manifests()
        except GeoctlError as e:
            self.add("plugins", "info", f"not checked: {e.message}")
            return
        blocked, count = [], 0
        for plugin, doc in manifests.items():
            if doc is None:
                self.add("plugins", "warning", f"plugin {plugin}: its manifest.json does not read as JSON")
                continue
            count += 1
            need = str(doc.get("webodmMinVersion", "") or "")
            if need and version_gt(need, version):
                blocked.append(f"{plugin} {doc.get('version', '?')} (needs WebODM {need})")
        if blocked:
            self.add(
                "plugins",
                "problem",
                f"not loaded by WebODM {version}: {', '.join(blocked)}",
                "geoctl upgrade (WebODM first, then its plugins)",
            )
        elif count:
            self.add("plugins", "ok", f"{count} plugin(s), all for this WebODM version")

    async def check_splatnode(self) -> None:
        if not self.i.splatnode_dir:
            return
        node = await self.b.splatnode()
        if node is None:
            self.add(
                "splatnode",
                "warning",
                f"no splat node created from {self.i.splatnode_dir}",
                "geoctl splatnode install, or clear splatnode_dir in the settings",
            )
            return
        health = self.b.health(node)
        networks = (node.get("NetworkSettings") or {}).get("Networks") or {}
        net = f"{self.b.project}_default"
        if net not in networks:
            self.add(
                "splatnode",
                "problem",
                f"the splat node is not on WebODM's network {net}",
                "geoctl splatnode connect",
                "splatnode-connect",
            )
        if not self.b.running(node):
            webodm_runs = self.b.running((await self.b.containers()).get("webapp"))
            self.add(
                "splatnode",
                "info",
                f"the splat node is stopped ({self.b.describe(node)})",
                "start it" if webodm_runs else "it starts with geoctl start",
                "splatnode-start" if webodm_runs else "",
            )
        elif health == "unhealthy":
            self.add("splatnode", "problem", "the splat node runs but is unhealthy", "geoctl splatnode status")
        else:
            self.add("splatnode", "ok", f"the splat node is {self.b.describe(node)}")

    async def check_busy(self, containers: dict[str, dict[str, Any]]) -> None:
        busy = await self.b.busy(containers)
        if not busy.known:
            self.add(
                "processing",
                "warning",
                "cannot tell whether something is processing: stop and restart will refuse",
                "geoctl logs webapp",
            )
        elif busy.reasons:
            self.add("processing", "info", "; ".join(busy.reasons) + ": stop, restart and upgrade wait for it")
        else:
            self.add("processing", "ok", "nothing is processing")


def summary(findings: list[Finding]) -> dict[str, int]:
    return {level: sum(f.level == level for f in findings) for level in LEVELS}
