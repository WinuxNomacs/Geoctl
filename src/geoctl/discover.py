"""Finding the WebODM installs on this machine, whoever made them. Read-only: nothing here changes anything.

Docker installs are found from the labels Docker Compose puts on each container (project, service, working folder,
Compose files), so a stack is found whether it was started by webodm.sh, by hand or by another tool. A stack is a WebODM
stack when its `webapp` service runs a `webodm_webapp` image. SplatMe's splat node is found the same way.

WebODM's native Windows install (no Docker) is found from its Inno Setup uninstall entry in the registry, read with
`reg.exe` (on Windows, and from WSL through its Windows interop). Its macOS app is found in the Applications
folders, by its bundle identifier.
"""

from __future__ import annotations

import json
import plistlib
import re
import sys
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from geoctl.runner import Runner

P = "com.docker.compose."
WEBODM_IMAGE = re.compile(r"(^|/)webodm_webapp([:@]|$)")
SPLATNODE_IMAGE = re.compile(r"(^|/)splatme-node([:@]|$)")
# Upstream's Compose files fix these container names: a stack with other names was changed from stock.
STOCK_NAMES = {"webapp": "webapp", "worker": "worker", "db": "db", "broker": "broker", "node-odx-1": "node-odx-1"}
# Where upstream's containers keep their data.
MEDIA_MOUNT = "/webodm/app/media"
DB_MOUNT = "/var/lib/postgresql/data"
GPU_COMPOSE_FILE = "docker-compose.nodeodx.gpu.nvidia.yml"
UNINSTALL_KEYS = (
    r"HKLM\Software\Microsoft\Windows\CurrentVersion\Uninstall",
    r"HKLM\Software\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall",
    r"HKCU\Software\Microsoft\Windows\CurrentVersion\Uninstall",
)


@dataclass
class Container:
    name: str
    service: str
    image: str
    state: str
    exit_code: int
    finished_at: str
    started_at: str
    ports: list[str] = field(default_factory=list)
    networks: list[str] = field(default_factory=list)
    gpu: bool = False


@dataclass
class Found:
    """One install found: what it is, where, what state it is in, and what Geoctl could manage of it."""

    kind: str  # docker | splatnode | windows-native | macos-native
    id: str  # Compose project name, or the install folder
    location: str  # the Compose working folder, or the install folder
    state: str  # running | partly running | stopped | unknown
    details: dict[str, Any] = field(default_factory=dict)
    containers: list[Container] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _container(c: dict[str, Any]) -> Container:
    labels = c.get("Config", {}).get("Labels") or {}
    host = c.get("HostConfig") or {}
    ports = []
    for port, binds in sorted((host.get("PortBindings") or {}).items()):
        for b in binds or []:
            ports.append(f"{b.get('HostIp') or '0.0.0.0'}:{b.get('HostPort')}->{port}")  # noqa: S104 (a label)
    state = c.get("State") or {}
    return Container(
        name=c.get("Name", "").lstrip("/"),
        service=labels.get(P + "service", ""),
        image=c.get("Config", {}).get("Image", ""),
        state=state.get("Status", "unknown"),
        exit_code=int(state.get("ExitCode") or 0),
        finished_at=state.get("FinishedAt", ""),
        started_at=state.get("StartedAt", ""),
        ports=ports,
        networks=sorted((c.get("NetworkSettings") or {}).get("Networks") or {}),
        gpu=any("gpu" in cap for req in host.get("DeviceRequests") or [] for cap in req.get("Capabilities") or []),
    )


def _state(containers: list[Container]) -> str:
    running = sum(c.state == "running" for c in containers)
    if running == len(containers):
        return "running"
    return "partly running" if running else "stopped"


def mount_of(c: dict[str, Any], destination: str, project: str) -> str:
    """The folder mounted there, or the volume by the name Compose's files give it (without the project's name)."""
    for m in c.get("Mounts") or []:
        if m.get("Destination") == destination:
            if m.get("Type") == "volume":
                return str(m.get("Name", "")).removeprefix(project + "_")
            return str(m.get("Source", ""))
    return ""


def stacks_from_inspect(inspected: list[dict[str, Any]]) -> list[Found]:
    """WebODM stacks and splat nodes from `docker inspect` output of the Compose containers."""
    projects: dict[str, list[dict[str, Any]]] = {}
    for c in inspected:
        project = (c.get("Config", {}).get("Labels") or {}).get(P + "project")
        if project:
            projects.setdefault(project, []).append(c)
    found: list[Found] = []
    for project, raw in sorted(projects.items()):
        pairs = sorted(((_container(r), r) for r in raw), key=lambda pair: pair[0].service)
        containers = [c for c, _ in pairs]
        by_service = {c.service: (c, r) for c, r in pairs}
        labels = raw[0]["Config"]["Labels"]
        location = labels.get(P + "project.working_dir", "")
        config_files = [f for f in labels.get(P + "project.config_files", "").split(",") if f]
        webapp = by_service.get("webapp")
        splat = next((c for c in containers if SPLATNODE_IMAGE.search(c.image)), None)
        if webapp and WEBODM_IMAGE.search(webapp[0].image):
            details: dict[str, Any] = {
                "compose_files": config_files,
                "port": _host_port(webapp[0], "8000/tcp"),
                "media_dir": mount_of(webapp[1], MEDIA_MOUNT, project),
                "db_dir": mount_of(by_service["db"][1], DB_MOUNT, project) if "db" in by_service else "",
                "gpu": any(f.replace("\\", "/").endswith("/" + GPU_COMPOSE_FILE) for f in config_files),
                "network": (webapp[0].networks or [""])[0],
            }
            item = Found("docker", project, location, _state(containers), details, containers)
            renamed = [c.name for c in containers if c.service in STOCK_NAMES and c.name != STOCK_NAMES[c.service]]
            item.details["stock_names"] = not renamed
            if renamed:
                item.notes.append(
                    "container names differ from upstream's (" + ", ".join(renamed) + "): a changed or "
                    "development stack"
                )
            missing = sorted(set(STOCK_NAMES) - set(by_service))
            if missing:
                item.notes.append("services missing: " + ", ".join(missing))
            found.append(item)
        elif splat:
            details = {"port": _host_port(splat, "3100/tcp"), "networks": splat.networks, "image": splat.image}
            found.append(Found("splatnode", project, location, _state(containers), details, containers))
    return found


def _host_port(c: Container, port: str) -> int | None:
    for p in c.ports:
        if p.endswith("->" + port):
            return int(p.split("->")[0].rsplit(":", 1)[1])
    return None


async def docker_stacks(runner: Runner, timeout: float = 20) -> tuple[list[Found], list[str]]:
    """The WebODM stacks and splat nodes on this machine's Docker engine, and warnings (Docker missing or down)."""
    ids = await runner.run(["docker", "ps", "-aq", "--filter", "label=" + P + "project"], timeout=timeout)
    if ids.returncode == 127:
        return [], ["docker is not installed (or not on PATH): no Docker installs looked for"]
    if not ids.ok:
        why = "timed out" if ids.timed_out else (ids.stderr.strip() or f"exit {ids.returncode}")
        return [], [f"Docker does not answer ({why}): no Docker installs looked for"]
    names = ids.stdout.split()
    if not names:
        return [], []
    inspected = await runner.run(["docker", "inspect", *names], timeout=timeout)
    if not inspected.ok:
        return [], [f"docker inspect failed: {inspected.stderr.strip()}"]
    return stacks_from_inspect(json.loads(inspected.stdout)), []


def native_from_reg(output: str) -> list[Found]:
    """Native Windows installs from `reg.exe query <key> /s /f WebODM /d` output."""
    found: list[Found] = []
    entry: dict[str, str] = {}

    def flush() -> None:
        name = entry.get("DisplayName", "")
        if name.startswith("WebODM") and entry.get("InstallLocation"):
            folder = entry["InstallLocation"].rstrip("\\")
            m = re.search(r"(\d+(\.\d+)+)", entry.get("DisplayVersion", "") or name)
            found.append(
                Found(
                    "windows-native",
                    folder,
                    folder,
                    "unknown",
                    {
                        "version": m.group(1) if m else "",
                        "display_name": name,
                        "registry_key": entry.get("_key", ""),
                    },
                )
            )

    for line in output.replace("\r", "").splitlines():
        if line.startswith("HKEY_"):
            flush()
            entry = {"_key": line.strip()}
        else:
            parts = line.strip().split(None, 2)
            if len(parts) == 3 and parts[1].startswith("REG_"):
                entry[parts[0]] = parts[2]
    flush()
    return found


async def native_windows(runner: Runner, timeout: float = 20) -> list[Found]:
    """Native installs from the Windows registry; none where reg.exe is not there (Linux, macOS).

    The app runs WebODM while `WebODM.exe` runs, so its state is whether that process is running.
    """
    found: list[Found] = []
    for key in UNINSTALL_KEYS:
        done = await runner.run(["reg.exe", "query", key, "/s", "/f", "WebODM", "/d"], timeout=timeout)
        if done.returncode == 127:
            return []
        if done.ok:
            found += [f for f in native_from_reg(done.stdout) if f.id not in {g.id for g in found}]
    if found:
        tasks = await runner.run(
            ["tasklist.exe", "/FI", "IMAGENAME eq WebODM.exe", "/FO", "CSV", "/NH"], timeout=timeout
        )
        state = "unknown" if not tasks.ok else ("running" if '"WebODM.exe"' in tasks.stdout else "stopped")
        for f in found:
            f.state = state
            f.details["data_dir"] = f.location + "\\resources\\app\\data"
    return found


# WebODM's macOS app: its bundle identifier, and its program inside the bundle.
MACOS_BUNDLE_ID = "org.webodm.desktop"
MACOS_EXE = "Contents/MacOS/WebODM"
# Each process's program only (its arguments can be rewritten by the process, as Postgres does).
MACOS_COMM = ("/bin/ps", "-axww", "-o", "pid=,comm=")
MACOS_PS = ("/bin/ps", "-axww", "-o", "pid=,command=")


def macos_main(ps_output: str, exe: str) -> tuple[int, str] | None:
    """(PID, options) of the app itself among `MACOS_PS`'s lines, or None when it does not run.

    NodeODX runs from the same program (Electron as Node, with its index.js), and Electron's helpers may carry --type=.
    """
    for line in ps_output.splitlines():
        pid, _, command = line.strip().partition(" ")
        command = command.strip()
        if not pid.isdigit() or not (command == exe or command.startswith(exe + " ")):
            continue
        options = command[len(exe) :].strip()
        if "--type=" not in options and "/NodeODX/index.js" not in options:
            return int(pid), options
    return None


def macos_folders() -> list[Path]:
    return [Path("/Applications"), Path.home() / "Applications"]


async def native_macos(runner: Runner, timeout: float = 20, folders: list[Path] | None = None) -> list[Found]:
    """WebODM's native macOS apps, by the bundle identifier in their Info.plist (whatever the app was renamed to)."""
    found: list[Found] = []
    for folder in macos_folders() if folders is None else folders:
        for bundle in sorted(folder.glob("*.app")):
            if bundle.name.startswith("."):
                continue  # one Geoctl keeps for a rollback, or was putting in place
            try:
                info = plistlib.loads((bundle / "Contents" / "Info.plist").read_bytes())
            except (OSError, ValueError, plistlib.InvalidFileException):
                continue  # not readable, or not an app: not WebODM's
            if not isinstance(info, dict) or info.get("CFBundleIdentifier") != MACOS_BUNDLE_ID:
                continue
            details = {"version": str(info.get("CFBundleShortVersionString", ""))}
            found.append(Found("macos-native", str(bundle), str(bundle), "unknown", details))
    if found:
        ps = await runner.run(MACOS_PS, timeout=timeout)
        for f in found:
            if ps.ok:
                f.state = "running" if macos_main(ps.stdout, str(Path(f.location) / MACOS_EXE)) else "stopped"
    return found


# The platform Geoctl runs on; tests set it, as the stacks they describe have Linux folders.
HOST_PLATFORM = sys.platform


def wsl_hosted(location: str, platform: str | None = None) -> bool:
    """Seen from Windows, a stack whose Compose folder is a Linux path was started inside WSL: Windows' docker reaches
    the same engine, but Geoctl on Windows cannot open that folder. It is managed by the Geoctl inside that distro."""
    return (platform or HOST_PLATFORM) == "win32" and location.startswith("/")


WSL_NOTE = (
    "it runs inside WSL ({location} is a Linux path): manage it with Geoctl inside that WSL distro "
    "(wsl -d <distro>, then geoctl ...); Geoctl on Windows manages native Windows installs"
)


NATIVE_NOTE = "WebODM's native Windows app: manage it with Geoctl run on Windows"


async def discover(runner: Runner, timeout: float = 20, platform: str | None = None) -> tuple[list[Found], list[str]]:
    stacks, warnings = await docker_stacks(runner, timeout)
    for f in stacks:
        if wsl_hosted(f.location, platform):
            f.details["wsl"] = True
            f.notes.append(WSL_NOTE.format(location=f.location))
    natives = await native_windows(runner, timeout)
    if (platform or HOST_PLATFORM) != "win32":
        for f in natives:  # seen from WSL through Windows interop
            f.details["windows_only"] = True
            f.notes.append(NATIVE_NOTE)
    if (platform or HOST_PLATFORM) == "darwin":
        natives += await native_macos(runner, timeout)
    return stacks + natives, warnings
