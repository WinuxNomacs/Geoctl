"""A WebODM install run by Docker Compose from a checkout of WebODM (as upstream's webodm.sh runs it).

Containers are found by their Compose labels (the install's project and the service), never by name alone: another
stack on the same engine may use the same names, and `docker inspect <name>` also matches ID prefixes ("db" is hex).
"""

from __future__ import annotations

import asyncio
import json
import re
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from geoctl.config import Install
from geoctl.output import GeoctlError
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
    """The HTTP status and body; (None, reason) when nothing answers. Only local URLs are asked here."""
    request = urllib.request.Request(url, headers=headers or {})  # noqa: S310 (http to localhost only)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310
            return int(response.status), response.read(1 << 20).decode(errors="replace")
    except urllib.error.HTTPError as e:
        return e.code, ""
    except (urllib.error.URLError, OSError, TimeoutError) as e:
        return None, str(e)


HttpGet = Callable[[str, float, dict[str, str] | None], tuple[int | None, str]]


class DockerBackend:
    def __init__(self, install: Install, runner: Runner, http: HttpGet = _http_get) -> None:
        if install.kind != "docker":
            raise GeoctlError("wrong_kind", f"install {install.name} is a {install.kind} install, not a Docker one")
        self.install = install
        self.runner = runner
        self.http = http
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
            m = re.search(r"^BUSY (\d+)$", done.stdout, re.M) if done.ok else None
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
