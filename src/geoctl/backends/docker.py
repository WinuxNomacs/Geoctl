"""A WebODM install run by Docker Compose from a checkout of WebODM (as upstream's webodm.sh runs it).

Containers are found by their Compose labels (the install's project and the service), never by name alone: another
stack on the same engine may use the same names, and `docker inspect <name>` also matches ID prefixes ("db" is hex).
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import re
import secrets
import socket
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from geoctl.config import Install, is_volume
from geoctl.discover import DB_MOUNT, MEDIA_MOUNT, WSL_NOTE, mount_of, wsl_hosted
from geoctl.output import GeoctlError, Refused
from geoctl.runner import Completed, Runner

P = "com.docker.compose."
SERVICES = ("webapp", "worker", "db", "broker", "node-odx-1")
NODE = "node-odx-1"
SPLAT_SERVICE = "splat-node"
# Tasks queued on or running at a node, or with an action pending, in WebODM's database.
BUSY_PY = """from django.db.models import Q
from app.models import Task
from nodeodm import status_codes as s
print("BUSY", Task.objects.filter(Q(status__in=[s.QUEUED, s.RUNNING]) | Q(pending_action__isnull=False)).count())"""


# --- running it: start, stop, restart, down ----------------------------------------------------------------------

GPU_FILE = "docker-compose.nodeodx.gpu.nvidia.yml"
CPU_FILE = "docker-compose.nodeodx.yml"
# The Compose files Geoctl starts WebODM with. Upstream's webodm.sh adds others for options Geoctl does not handle yet
# (SSL, a settings file, worker memory...; their settings live only in the environment of the shell that started them,
# so they cannot be read back from the containers), and people add their own.
KNOWN_FILES = ("docker-compose.yml", GPU_FILE, CPU_FILE)
# `docker compose up` may pull images first: a long deadline, not none.
COMPOSE_UP_TIMEOUT = 3600
COMPOSE_TIMEOUT = 600


# Prints each installed plugin's manifest (null when it does not read), run in webapp when the media is in a volume.
MANIFESTS_PY = """import glob, json, os, sys
found = {}
for path in sorted(glob.glob(os.path.join(sys.argv[1], "*", "manifest.json"))):
    try:
        with open(path, encoding="utf-8") as f:
            doc = json.load(f)
    except (OSError, ValueError):
        doc = None
    found[os.path.basename(os.path.dirname(path))] = doc if isinstance(doc, dict) else None
print("GEOCTL-PLUGINS " + json.dumps(found))"""
PLUGINS_IN_WEBAPP = "/webodm/app/media/plugins"


def unsupported_files(config_files: list[str]) -> list[str]:
    """Those of a stack's Compose files that Geoctl would start it without."""
    names = [re.split(r"[\\/]", f)[-1] for f in config_files if f]
    return [n for n in names if n not in KNOWN_FILES]


def same_folder(a: str, b: str) -> bool:
    if a.rstrip("/\\") == b.rstrip("/\\"):
        return True
    try:
        return Path(a).samefile(b)  # through links, and whatever the case on a disk that ignores it
    except OSError:
        return False


@dataclass
class Busy:
    """What is being processed. `known` is False when WebODM or the splat node runs but could not be asked."""

    known: bool
    reasons: list[str] = field(default_factory=list)

    @property
    def idle(self) -> bool:
        return self.known and not self.reasons


def _env_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return values
    for line in text.splitlines():
        key, sep, value = line.strip().partition("=")
        if sep and not key.startswith("#"):
            values[key.strip()] = value.strip().strip("'\"")
    return values


def _http_get(url: str, timeout: float, headers: dict[str, str] | None = None) -> tuple[int | None, str]:
    """The HTTP status and body; (None, reason) when nothing answers. Only local URLs are asked here, and
    never through a proxy: HTTP_PROXY would hand it these requests, the splat node's token with them."""
    direct = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    request = urllib.request.Request(url, headers=headers or {})  # noqa: S310 (http to localhost only)
    try:
        with direct.open(request, timeout=timeout) as response:
            return int(response.status), response.read(1 << 20).decode(errors="replace")
    except urllib.error.HTTPError as e:
        return e.code, ""
    except (urllib.error.URLError, OSError, TimeoutError) as e:
        return None, str(e)


HttpGet = Callable[[str, float, dict[str, str] | None], tuple[int | None, str]]


def _listening(port: int) -> bool:
    """Whether something accepts connections on this port of this machine."""
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=3):
            return True
    except OSError:
        return False


class DockerBackend:
    def __init__(
        self,
        install: Install,
        runner: Runner,
        http: HttpGet = _http_get,
        say: Callable[[str], None] | None = None,
        warn: Callable[[str], None] | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        clock: Callable[[], float] = time.monotonic,
        platform: str = sys.platform,
    ) -> None:
        if install.kind != "docker":
            raise GeoctlError("wrong_kind", f"install {install.name} is a {install.kind} install, not a Docker one")
        self.install = install
        self.runner = runner
        self.http = http
        self.say = say or (lambda _: None)
        self.warn = warn or (lambda _: None)
        self.sleep = sleep
        self.clock = clock
        self.platform = platform
        self.warnings: list[str] = []
        self.project = install.compose_project
        self.url = f"http://127.0.0.1:{install.port}/"

    # --- Docker -------------------------------------------------------------------------------------------------

    async def docker(self, *args: str, timeout: float | None = None) -> Completed:
        return await self.runner.run(["docker", *args], timeout=timeout or self.install.docker_timeout)

    async def docker_ok(self) -> tuple[bool, str]:
        done = await self.docker("info", "--format", "{{.ServerVersion}}")
        if done.ok:
            return True, done.stdout.strip()
        if done.returncode == 127:
            return False, "docker is not installed (or not on PATH)"
        if done.timed_out:
            return False, f"Docker does not answer (waited {self.install.docker_timeout}s)"
        return False, done.stderr.strip() or f"docker info failed (exit {done.returncode})"

    async def inspect(self, *filters: str) -> list[dict[str, Any]]:
        args = ["ps", "-aq"]
        for f in filters:
            args += ["--filter", f]
        ids = await self.docker(*args)
        if not ids.ok:
            raise GeoctlError("docker", f"docker ps failed: {ids.stderr.strip() or ids.returncode}")
        if not ids.stdout.split():
            return []
        done = await self.docker("inspect", *ids.stdout.split())
        if not done.ok:
            raise GeoctlError("docker", f"docker inspect failed: {done.stderr.strip()}")
        result: list[dict[str, Any]] = json.loads(done.stdout)
        return result

    async def containers(self) -> dict[str, dict[str, Any]]:
        """The install's containers by Compose service."""
        found = await self.inspect(f"label={P}project={self.project}")
        return {c["Config"]["Labels"].get(P + "service", ""): c for c in found}

    async def own_containers(self) -> dict[str, dict[str, Any]]:
        """The install's containers, for a command that changes something. Compose knows a stack by its project's name
        only, and two checkouts in folders of the same name have the same one: this one's files would take over the
        other's containers."""
        containers = await self.containers()
        for c in containers.values():
            folder = c["Config"]["Labels"].get(P + "project.working_dir", "")
            if folder and not same_folder(folder, self.install.webodm_dir) and not self.moved(folder, containers):
                raise Refused(
                    "other_stack",
                    f"the containers of Compose project {self.project} were created from {folder}, not from this "
                    f"install's {self.install.webodm_dir}: Geoctl does not touch them. If this is the same WebODM "
                    "with other data folders, see geoctl doctor",
                )
        return containers

    def moved(self, folder: str, containers: dict[str, dict[str, Any]]) -> bool:
        """Whether these containers are this WebODM's from before its checkout was moved or renamed: the folder they
        were created from is gone, and they hold this install's data."""
        if Path(folder).exists():
            return False
        for service, inside, ours in (
            ("webapp", MEDIA_MOUNT, self.install.media_dir),
            ("db", DB_MOUNT, self.install.db_dir),
        ):
            theirs = mount_of(containers[service], inside, self.project) if service in containers else ""
            if not theirs or not same_folder(theirs, ours):
                return False
        return True

    @staticmethod
    def running(c: dict[str, Any] | None) -> bool:
        return bool(c and c.get("State", {}).get("Running"))

    @staticmethod
    def node_mode(containers: dict[str, dict[str, Any]]) -> str:
        """gpu, cpu or none: what the processing node was created with."""
        node = containers.get(NODE)
        if not node:
            return "none"
        requests = json.dumps((node.get("HostConfig") or {}).get("DeviceRequests"))
        return "gpu" if "nvidia" in requests else "cpu"

    async def node_gpu_name(self, node: dict[str, Any]) -> str | None:
        done = await self.docker("exec", node["Id"], "nvidia-smi", "-L", timeout=self.install.gpu_timeout)
        m = re.search(r"GPU 0: (.*?)(?: \(|$)", done.stdout, re.M) if done.ok else None
        return m.group(1).strip() if m else None

    async def detect_gpu(self) -> tuple[bool, str]:
        """Whether this host has an NVIDIA GPU that Docker can use, and why (or why not)."""
        done = await self.runner.run(["nvidia-smi", "-L"], timeout=self.install.gpu_timeout)
        if done.returncode == 127:
            return False, "no nvidia-smi on this host"
        if not done.ok:
            return False, f"nvidia-smi failed or did not answer within {self.install.gpu_timeout}s"
        m = re.search(r"GPU 0: (.*?)(?: \(|$)", done.stdout, re.M)
        if not m:
            return False, "nvidia-smi lists no GPU"
        runtimes = await self.docker("info", "--format", "{{json .Runtimes}}")
        if '"nvidia"' not in runtimes.stdout:
            return False, "Docker has no nvidia runtime"
        return True, f"found {m.group(1).strip()}"

    # --- the web server -----------------------------------------------------------------------------------------

    async def url_code(self, timeout: float = 5) -> int | None:
        code, _ = await asyncio.to_thread(self.http, self.url, timeout, None)
        return code

    # --- the splat node -----------------------------------------------------------------------------------------

    async def splatnode(self) -> dict[str, Any] | None:
        """The splat node's container, when it was created from the install's splatnode_dir; else None."""
        folder = self.install.splatnode_dir.rstrip("/\\")
        if not folder:
            return None
        for c in await self.inspect(f"label={P}service={SPLAT_SERVICE}"):
            if c["Config"]["Labels"].get(P + "project.working_dir", "").rstrip("/\\") == folder:
                return c
        return None

    @staticmethod
    def health(c: dict[str, Any]) -> str:
        """The container's health (healthy, starting, unhealthy), or its state when it has no health check."""
        state = c.get("State") or {}
        return str((state.get("Health") or {}).get("Status") or state.get("Status") or "unknown")

    @staticmethod
    def describe(c: dict[str, Any]) -> str:
        """Its state, with its health when it has a health check: "running (healthy)", "exited (unhealthy)"."""
        state = c.get("State") or {}
        health = (state.get("Health") or {}).get("Status")
        return str(state.get("Status") or "unknown") + (f" ({health})" if health else "")

    async def splat_state(self, node: dict[str, Any] | None) -> str:
        """training, idle or unknown, from the node's /info. Its token is read from the node's .env and sent only in
        the request header: it never appears on a command line or in output."""
        if not node or not self.running(node):
            return "idle"
        env = _env_file(Path(self.install.splatnode_dir) / ".env")
        token, port = env.get("SPLATNODE_TOKEN"), env.get("SPLATNODE_PORT")
        if not token or not port or not port.isdigit():
            return "unknown"
        code, body = await asyncio.to_thread(
            self.http,
            f"http://127.0.0.1:{port}/info",
            self.install.splat_info_timeout,
            {"Authorization": f"Bearer {token}"},
        )
        if code != 200:
            return "unknown"
        try:
            running = json.loads(body).get("running", ...)
        except (json.JSONDecodeError, AttributeError):
            return "unknown"
        if running is ...:
            return "unknown"
        return "training" if running else "idle"

    # --- what is being processed --------------------------------------------------------------------------------

    async def busy(self, containers: dict[str, dict[str, Any]] | None = None) -> Busy:
        containers = await self.containers() if containers is None else containers
        busy = Busy(known=True)
        webapp = containers.get("webapp")
        if webapp is not None and self.running(webapp):
            done = await self.docker(
                "exec", webapp["Id"], "python", "/webodm/manage.py", "shell", "-c", BUSY_PY, timeout=60
            )
            m = re.search(r"^BUSY (\d+)\r?$", done.stdout, re.M) if done.ok else None
            if not m:
                busy.known = False
            elif int(m.group(1)):
                busy.reasons.append(f"{m.group(1)} task(s) queued or running in WebODM")
        state = await self.splat_state(await self.splatnode())
        if state == "training":
            busy.reasons.append("a splat training on the node")
        elif state == "unknown":
            busy.known = False
        return busy

    # --- read-only commands -------------------------------------------------------------------------------------

    def version(self) -> str:
        try:
            doc = json.loads((Path(self.install.webodm_dir) / "package.json").read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return ""
        return str(doc.get("version", ""))

    async def plugin_manifests(self) -> dict[str, dict[str, Any] | None]:
        """The manifest of each plugin in the media folder (WebODM's own are elsewhere); None for one that does not
        read."""
        found: dict[str, dict[str, Any] | None] = {}
        if not is_volume(self.install.media_dir):
            for path in sorted((Path(self.install.media_dir) / "plugins").glob("*/manifest.json")):
                try:
                    doc = json.loads(path.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    doc = None
                found[path.parent.name] = doc if isinstance(doc, dict) else None
            return found
        webapp = (await self.containers()).get("webapp")
        if webapp is None or not self.running(webapp):
            raise GeoctlError(
                "not_running", "the plugins are in a Docker volume, read through webapp: geoctl start first"
            )
        done = await self.docker("exec", webapp["Id"], "python", "-c", MANIFESTS_PY, PLUGINS_IN_WEBAPP, timeout=60)
        m = re.search(r"^GEOCTL-PLUGINS (\{.*\})\r?$", done.stdout, re.M) if done.ok else None
        if not m:
            raise GeoctlError("plugins", f"could not list the plugins in webapp: {done.stderr.strip()}")
        found.update(json.loads(m.group(1)))
        return found

    async def commit(self) -> str:
        done = await self.runner.run(
            ["git", "-C", self.install.webodm_dir, "rev-parse", "--short", "HEAD"], timeout=self.install.docker_timeout
        )
        return done.stdout.strip() if done.ok else ""

    def mode_state(self) -> str:
        """The GPU mode of the last start, as `start` recorded it (with the reason of a CPU fallback)."""
        try:
            line = (Path(self.install.log_dir) / "gpu-mode").read_text(encoding="utf-8").splitlines()[0]
        except (OSError, IndexError):
            return ""
        return line if line.startswith(("gpu", "cpu")) else ""

    async def status(self) -> dict[str, Any]:
        self.require_local()
        s: dict[str, Any] = {
            "install": self.install.name,
            "project": self.project,
            "url": self.url,
            "webodm_dir": self.install.webodm_dir,
        }
        checkout = Path(self.install.webodm_dir)
        s["installed"] = (checkout / "webodm.sh").exists()
        if not s["installed"]:
            return s
        s["version"], s["commit"] = self.version(), await self.commit()
        ok, why = await self.docker_ok()
        s["docker"] = {"ok": ok, "detail": why}
        if not ok:
            return s
        s["http"] = await self.url_code()
        containers = await self.containers()
        mode = self.node_mode(containers)
        node: dict[str, Any] = {"mode": mode, "running": self.running(containers.get(NODE))}
        if mode == "gpu" and node["running"]:
            node["gpu"] = await self.node_gpu_name(containers[NODE])
        if mode == "cpu" and self.mode_state().startswith("cpu-fallback"):
            node["fallback_reason"] = self.mode_state().removeprefix("cpu-fallback").strip()
        s["node"] = node
        if self.install.splatnode_dir:
            sn = await self.splatnode()
            s["splatnode"] = {"installed": sn is not None, "state": self.describe(sn) if sn else None}
        busy = await self.busy(containers)
        s["processing"] = {"known": busy.known, "reasons": busy.reasons}
        s["containers"] = [
            {
                "service": svc,
                "name": c.get("Name", "").lstrip("/"),
                "state": c["State"].get("Status"),
                "exit_code": c["State"].get("ExitCode"),
                "finished_at": c["State"].get("FinishedAt"),
                "image": c["Config"].get("Image"),
                "image_id": str(c.get("Image", "")).removeprefix("sha256:")[:12],
            }
            for svc, c in sorted(containers.items())
        ]
        return s

    async def logs(self, service: str, tail: int = 200, since: str = "") -> str:
        self.require_local()
        if service not in SERVICES:
            raise GeoctlError("usage", f"unknown service {service!r} (one of: {', '.join(SERVICES)})")
        c = (await self.containers()).get(service)
        if not c:
            raise GeoctlError("not_found", f"no container {service} in project {self.project}")
        args = ["logs", "--tail", str(tail)]
        if since:
            args += ["--since", since]
        done = await self.docker(*args, c["Id"], timeout=60)
        if not done.ok:
            raise GeoctlError("docker", f"docker logs failed: {done.stderr.strip()}")
        # Docker writes the container's stderr to stderr: keep both, as the container wrote them.
        return done.stdout + done.stderr

    # --- running it -----------------------------------------------------------------------------------------------

    def log_action(self, line: str) -> None:
        """One line per action in the install's log folder, as wo.sh's wo.log."""
        try:
            Path(self.install.log_dir).mkdir(parents=True, exist_ok=True)
            with (Path(self.install.log_dir) / "geoctl.log").open("a", encoding="utf-8") as f:
                f.write(f"{datetime.now().astimezone().isoformat(timespec='seconds')} {line}\n")
        except OSError as e:
            self.note(f"could not write to {self.install.log_dir}/geoctl.log: {e}")

    def note(self, warning: str) -> None:
        self.warnings.append(warning)
        self.warn(warning)

    def save_mode_state(self, state: str) -> None:
        try:
            Path(self.install.log_dir).mkdir(parents=True, exist_ok=True)
            (Path(self.install.log_dir) / "gpu-mode").write_text(state + "\n", encoding="utf-8")
        except OSError as e:
            self.note(f"could not write {self.install.log_dir}/gpu-mode: {e}")

    def secret_key(self) -> str:
        """WebODM's Django secret, from the checkout's .secret_key; made once when missing, as webodm.sh does. It is
        handed to Compose in the environment only: never on a command line, never printed."""
        path = Path(self.install.webodm_dir) / ".secret_key"
        if path.exists():
            return path.read_text(encoding="utf-8").strip()
        key = base64.b64encode(secrets.token_bytes(50)).decode()
        path.write_text(key + "\n", encoding="utf-8")
        with contextlib.suppress(OSError):
            path.chmod(0o600)
        self.say(f"made a secret key in {path}")
        return key

    def compose_args(self, mode: str, *args: str) -> list[str]:
        node_file = GPU_FILE if mode == "gpu" else CPU_FILE
        return ["docker", "compose", "-p", self.project, "-f", "docker-compose.yml", "-f", node_file, *args]

    async def compose(self, mode: str, *args: str, timeout: float = COMPOSE_TIMEOUT) -> Completed:
        env = {
            "WO_PORT": str(self.install.port),
            "WO_MEDIA_DIR": self.install.media_dir,
            "WO_DB_DIR": self.install.db_dir,
        }
        if args[:1] == ("up",):
            env["WO_SECRET_KEY"] = self.secret_key()
        if self.platform == "win32":
            env["COMPOSE_CONVERT_WINDOWS_PATHS"] = "1"
        cmd = self.compose_args(mode, *args)
        self.say(" ".join(cmd))
        return await self.runner.run(cmd, timeout=timeout, cwd=self.install.webodm_dir, env=env)

    async def wait_for(self, seconds: float, check: Callable[[], Awaitable[bool]]) -> bool:
        deadline = self.clock() + seconds
        while True:
            if await check():
                return True
            if self.clock() >= deadline:
                return False
            await self.sleep(self.install.poll_interval)

    async def require_idle(self, what: str, force: bool) -> None:
        if force:
            return
        busy = await self.busy()
        if not busy.known:
            raise Refused(
                "busy_unknown", f"cannot tell whether WebODM is processing something; {what} anyway with --force"
            )
        if busy.reasons:
            raise Refused(
                "busy",
                f"WebODM is busy: {'; '.join(busy.reasons)}. {what} would interrupt it: wait until "
                "it is done, or use --force",
            )

    def require_local(self) -> None:
        """A Docker install inside WSL is managed by the Geoctl in that distro, not by one run on Windows."""
        if wsl_hosted(self.install.webodm_dir, self.platform):
            raise Refused(
                "wsl_install",
                f"install {self.install.name} is not managed from Windows: "
                + WSL_NOTE.format(location=self.install.webodm_dir),
            )

    def require_checkout(self) -> None:
        self.require_local()
        if not (Path(self.install.webodm_dir) / "webodm.sh").exists():
            raise GeoctlError("not_installed", f"no WebODM checkout at {self.install.webodm_dir}: run geoctl install")

    async def require_docker(self) -> None:
        ok, why = await self.docker_ok()
        if not ok:
            raise GeoctlError("docker", f"{why}: start Docker Desktop (or the Docker service) and try again")

    async def check_names(self) -> None:
        bad = []
        for name in SERVICES:
            for c in await self.inspect(f"name=^{name}$"):
                project = c["Config"].get("Labels", {}).get(P + "project", "")
                if c.get("Name", "").lstrip("/") == name and project != self.project:
                    bad.append(f"{name} (project {project or 'none'})")
        if bad:
            raise Refused(
                "names",
                "containers with WebODM's fixed names belong to another stack: "
                + ", ".join(bad)
                + ". Only one stock WebODM can run per Docker engine",
            )

    async def check_port(self) -> None:
        port = self.install.port
        ours = {c["Id"] for c in (await self.containers()).values()}
        for c in await self.inspect(f"publish={port}"):
            if c["Id"] in ours:
                return
            if c.get("State", {}).get("Running"):
                raise Refused("port", f"port {port} is published by container {c['Name'].lstrip('/')}")
        if await asyncio.to_thread(_listening, port):
            raise Refused("port", f"something already listens on port {port}")

    async def check_folders(self) -> None:
        for d in (self.install.media_dir, self.install.db_dir):
            if is_volume(d):
                name = f"{self.project}_{d}"
                if not (await self.docker("volume", "inspect", name)).ok:
                    raise GeoctlError("no_volume", f"no Docker volume {name}: Compose would start with an empty one")
                continue
            try:
                there = bool(d) and Path(d).is_dir()
            except OSError as e:  # Docker's own folders are root's
                raise GeoctlError("no_folder", f"cannot read {d}: {e.strerror or e}") from None
            if not there:
                raise GeoctlError("no_folder", f"{d or '(a data folder)'} does not exist: run geoctl install")

    def check_compose_files(self, containers: dict[str, dict[str, Any]]) -> None:
        """An adopted stack started with options Geoctl cannot repeat is not restarted, or removed, without them."""
        c = containers.get("webapp")
        files = c["Config"]["Labels"].get(P + "project.config_files", "") if c else ""
        used = unsupported_files(files.split(","))
        if used:
            raise Refused(
                "options",
                f"this stack was started with {', '.join(used)}: Geoctl does not handle those "
                "options yet, and would drop them. Use webodm.sh for it",
            )

    async def require_startable(self) -> dict[str, dict[str, Any]]:
        """Everything that would refuse a start, asked before anything is stopped: a command that stops WebODM to start
        it again must not find out in between. The install's containers."""
        await self.check_names()
        await self.check_port()
        await self.check_folders()
        containers = await self.own_containers()
        self.check_compose_files(containers)
        return containers

    async def decide_mode(self, flag: str | None) -> tuple[str, str, str]:
        """(mode, how, reason): from --gpu/--cpu, then the settings' gpu, then what this host has."""
        if flag:
            return flag, "forced", f"--{flag}"
        if self.install.gpu != "auto":
            return self.install.gpu, "forced", f"gpu = {self.install.gpu} in the settings"
        has, reason = await self.detect_gpu()
        return ("gpu" if has else "cpu"), "auto", reason

    async def start_mode(self, mode: str) -> tuple[bool, str, str]:
        """compose up, then the node runs and (GPU mode) sees the GPU. (ok, failure reason, GPU name)."""
        done = await self.compose(mode, "up", "-d", timeout=COMPOSE_UP_TIMEOUT)
        if not done.ok:
            tail = (done.stderr.strip().splitlines() or [""])[-1]
            return False, "docker compose up failed" + (f": {tail}" if tail else ""), ""

        async def node_runs() -> bool:
            return self.running((await self.containers()).get(NODE))

        if not await self.wait_for(self.install.node_timeout, node_runs):
            return False, f"{NODE} did not run within {self.install.node_timeout}s", ""
        if mode == "gpu":
            containers = await self.containers()
            if self.node_mode(containers) != "gpu":
                return False, f"{NODE} was created without a GPU", ""
            name = await self.node_gpu_name(containers[NODE])
            if not name:
                return False, f"nvidia-smi does not work inside {NODE}", ""
            return True, "", name
        return True, "", ""

    async def start_db(self, mode: str) -> dict[str, Any]:
        """Only the database, for work on it before the server and workers run (a rollback's restore)."""
        if not (await self.compose(mode, "up", "-d", "db", timeout=COMPOSE_UP_TIMEOUT)).ok:
            raise GeoctlError("compose", "docker compose up db failed")

        async def accepts() -> bool:
            db = (await self.containers()).get("db")
            return db is not None and (await self.docker("exec", db["Id"], "pg_isready", "-U", "postgres")).ok

        if not await self.wait_for(self.install.node_timeout, accepts):
            raise GeoctlError(
                "db_not_ready", f"the database did not accept connections within {self.install.node_timeout}s"
            )
        db: dict[str, Any] = (await self.containers())["db"]
        return db

    async def start(self, flag: str | None = None, force: bool = False) -> dict[str, Any]:
        self.require_checkout()
        await self.require_docker()
        containers = await self.require_startable()
        mode, how, reason = await self.decide_mode(flag)
        self.say(f"GPU mode: {mode} ({reason})")
        current = self.node_mode(containers)
        if current not in ("none", mode):
            await self.require_idle(f"removing the containers to switch to {mode} mode", force)
            self.say(f"the containers were created in {current} mode: removing them before starting in {mode} mode")
            if not (await self.compose(current, "down", "--remove-orphans")).ok:
                raise GeoctlError("compose", "docker compose down failed")
        state = mode
        ok, why, gpu_name = await self.start_mode(mode)
        if not ok and mode == "gpu":
            # A GPU start can fail once and work the next time (NVIDIA's container hook was killed once).
            first = why
            self.note(f"GPU mode failed: {first}. Trying it once more in {self.install.gpu_retry_delay}s")
            await self.require_idle("retrying GPU mode (which removes the containers)", force)
            if not (await self.compose("gpu", "down", "--remove-orphans")).ok:
                self.note("docker compose down failed")
            await self.sleep(self.install.gpu_retry_delay)
            ok, why, gpu_name = await self.start_mode("gpu")
            if ok:
                self.log_action(f'start gpu-retry result=ok first-failure="{first}"')
                self.say("GPU mode worked on the second try")
        if not ok:
            if mode == "gpu" and how == "auto":
                gpu_why = why
                self.note(f"GPU mode failed: {gpu_why}. Falling back to the CPU node: processing will be much slower")
                await self.require_idle("falling back to the CPU node (which removes the containers)", force)
                if not (await self.compose("gpu", "down", "--remove-orphans")).ok:
                    self.note("docker compose down failed")
                ok, why, _ = await self.start_mode("cpu")
                if not ok:
                    self.log_action(f'start mode=cpu-fallback result=failed reason="{gpu_why}; then {why}"')
                    raise GeoctlError("start_failed", f"the CPU start failed too: {why} (see geoctl logs)")
                state, mode = f"cpu-fallback {gpu_why}", "cpu"
            else:
                self.log_action(f'start mode={mode} how={how} result=failed reason="{why}"')
                hint = (
                    f". GPU mode was forced ({reason}); geoctl start --cpu starts without it" if mode == "gpu" else ""
                )
                raise GeoctlError("start_failed", why + hint)
        self.save_mode_state(state)
        self.say(
            f"waiting for {self.url} (up to {self.install.ready_timeout}s; the first start runs database migrations)"
        )

        async def ready() -> bool:
            code = await self.url_code()
            return code is not None and 200 <= code < 400

        if not await self.wait_for(self.install.ready_timeout, ready):
            self.log_action(f"start mode={state} result=not-ready")
            raise GeoctlError(
                "not_ready",
                f"WebODM did not answer at {self.url} within {self.install.ready_timeout}s. "
                "The containers are left running: see geoctl logs",
            )
        self.log_action(f"start mode={state} result=ok")
        if state.startswith("cpu-fallback"):
            self.note("running on the CPU node because GPU mode failed (see above)")
        splat = await self.start_splatnode()
        return {"url": self.url, "mode": mode, "state": state, "gpu": gpu_name or None, "splatnode": splat}

    async def start_splatnode(self) -> str:
        """Starts the splat node after WebODM. Never fails: WebODM runs without it, so trouble is a warning."""
        if not self.install.splatnode_dir:
            return "not set up"
        node = await self.splatnode()
        if node is None:
            self.say("splat node: not installed (geoctl splatnode install)")
            return "not installed"
        if not self.running(node):
            done = await self.docker("start", node["Id"], timeout=self.install.node_timeout)
            if not done.ok:
                self.log_action("start splatnode result=failed")
                self.note("the splat node did not start: see geoctl splatnode status (WebODM runs without it)")
                return "failed"
        self.say(f"waiting for the splat node to be healthy (up to {self.install.node_timeout}s)")

        async def healthy() -> bool:
            n = await self.splatnode()
            return n is not None and self.health(n) in ("healthy", "running")

        if await self.wait_for(self.install.node_timeout, healthy):
            self.log_action("start splatnode result=ok")
            return "running"
        self.log_action("start splatnode result=not-healthy")
        self.note(f"the splat node runs but is not healthy after {self.install.node_timeout}s")
        return "not healthy"

    async def stop_splatnode(self) -> bool:
        node = await self.splatnode()
        if node is None or not self.running(node):
            return True
        if not (await self.docker("stop", node["Id"], timeout=self.install.node_timeout)).ok:
            self.log_action("stop splatnode result=failed")
            return False
        self.log_action("stop splatnode result=ok")
        self.say("splat node stopped")
        return True

    async def stop(self, force: bool = False) -> dict[str, Any]:
        self.require_checkout()
        await self.require_docker()
        containers = await self.own_containers()
        mode = self.node_mode(containers)
        node = await self.splatnode()
        if mode == "none" and not self.running(node):
            self.say(f"WebODM is not running (no {NODE} in project {self.project})")
            return {"stopped": False}
        await self.require_idle("stopping WebODM", force)
        if mode != "none":
            if not (await self.compose(mode, "stop")).ok:
                self.log_action(f"stop mode={mode} result=failed")
                raise GeoctlError("compose", "docker compose stop failed")
            self.log_action(f"stop mode={mode} result=ok")
        if not await self.stop_splatnode():
            raise GeoctlError(
                "splatnode", f"WebODM is stopped, but the splat node did not stop within {self.install.node_timeout}s"
            )
        return {"stopped": True, "mode": mode}

    async def down(self, force: bool = False) -> dict[str, Any]:
        self.require_checkout()
        await self.require_docker()
        containers = await self.own_containers()
        self.check_compose_files(containers)
        mode = self.node_mode(containers)
        if mode == "none":
            mode, _, _ = await self.decide_mode(None)
        await self.require_idle("removing WebODM's containers", force)
        if not (await self.compose(mode, "down", "--remove-orphans")).ok:
            self.log_action(f"down mode={mode} result=failed")
            raise GeoctlError("compose", "docker compose down failed")
        self.log_action(f"down mode={mode} result=ok")
        if not await self.stop_splatnode():
            raise GeoctlError(
                "splatnode",
                f"WebODM's containers are removed, but the splat node did not stop within {self.install.node_timeout}s",
            )
        return {"removed": True, "mode": mode}

    async def restart(self, flag: str | None = None, force: bool = False) -> dict[str, Any]:
        self.require_checkout()
        await self.require_docker()
        await self.require_startable()
        await self.stop(force)
        return await self.start(flag, force)
