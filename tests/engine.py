"""A fake Docker engine with state, for the lifecycle tests: `docker compose up/stop/down` create, stop and remove the
stack's containers; `docker start/stop` act on the splat node; WebODM answers once it runs.

Each test sets what the host and containers do (a GPU on the host, nvidia-smi failing inside the node once, a task
running) and then reads `runner.calls` and the engine's containers to see what Geoctl did.
"""

from __future__ import annotations

import json
import subprocess
import sys
import tarfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from geoctl.backends.docker import DockerBackend
from geoctl.config import Install
from geoctl.runner import Completed
from tests import samples
from tests.fakes import FakeRunner, docker_engine
from tests.postgres import Databases

TOKEN = "splat-token-value"  # noqa: S105 (made up)


class Clock:
    """Time that passes only when the code sleeps, so deadlines are tested without waiting."""

    def __init__(self) -> None:
        self.t = 0.0
        self.slept: list[float] = []

    def __call__(self) -> float:
        return self.t

    async def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.t += seconds


@dataclass
class Engine:
    root: Path
    host_gpu: bool = True
    nvidia_runtime: bool = True
    docker_up: bool = True
    # One entry per GPU start: whether nvidia-smi works inside the node then (the last one repeats).
    gpu_in_node: list[bool] = field(default_factory=lambda: [True])
    # Compose up fails for these modes ("gpu", "cpu").
    up_fails: set[str] = field(default_factory=set)
    # The node is created without a GPU even in GPU mode (as webodm.sh's own detection once did).
    node_without_gpu: bool = False
    web_answers: bool = True
    busy_tasks: int = 0
    splat: str = ""  # "", "stopped", "running"
    splat_training: bool = False
    splat_health: str = "healthy"
    splat_start_fails: bool = False
    splat_stop_fails: bool = False
    db_bytes: int = 5_000_000
    pg_dump_fails: bool = False
    pg_restore_fails: bool = False
    db: Databases = field(default_factory=Databases)
    # The media and the database are in Compose volumes, as in a stock install, not in folders.
    volumes: bool = False
    restored: list[bytes] = field(default_factory=list)
    # The stack's running services at each restore of a dump (a rollback restores with only db up).
    running_at_restore: list[list[str]] = field(default_factory=list)
    # The stack's running services at each one-off `compose run` (a rollback puts plugins back with WebODM stopped).
    running_at_run: list[list[str]] = field(default_factory=list)
    run_fails: bool = False
    containers: list[dict[str, Any]] = field(default_factory=list)
    gpu_starts: int = 0
    runner: FakeRunner = field(default_factory=FakeRunner)
    clock: Clock = field(default_factory=Clock)

    @property
    def webodm_dir(self) -> Path:
        return self.root / "webodm"

    @property
    def splat_dir(self) -> Path:
        return self.root / "splatnode"

    def setup(self) -> None:
        w = self.webodm_dir
        w.mkdir(parents=True, exist_ok=True)
        for name in ("webodm.sh", "docker-compose.yml"):
            (w / name).write_text("")
        (w / "package.json").write_text('{"version": "4.1.2"}')
        for d in ("media", "db"):
            (self.root / d).mkdir(exist_ok=True)
        if self.splat:
            self.splat_dir.mkdir(exist_ok=True)
            (self.splat_dir / ".env").write_text(f"SPLATNODE_TOKEN={TOKEN}\nSPLATNODE_PORT=3100\n")
            node = samples.splatnode(workdir=str(self.splat_dir))
            self.set_state(node, self.splat == "running")
            self.containers.append(node)
        self.rules()

    @staticmethod
    def set_state(c: dict[str, Any], running: bool) -> None:
        c["State"].update(Status="running" if running else "exited", Running=running)
        if running and c["Config"]["Labels"].get("com.docker.compose.service") == "splat-node":
            c["State"]["Health"] = {"Status": "healthy"}

    def stack(self) -> list[dict[str, Any]]:
        return [c for c in self.containers if c["Config"]["Labels"].get("com.docker.compose.project") == "webodm"]

    def rules(self) -> None:
        r = self.runner
        r.on("git", stdout="5b3268a8\n")
        r.on("docker", answer=lambda cmd: Completed(cmd, 1, "", f"unexpected: {' '.join(cmd)}"))
        r.on("nvidia-smi", answer=self.host_nvidia_smi)
        r.on("docker", "info", answer=self.docker_info)
        docker_engine(r, self.containers)
        r.on("docker", "compose", answer=self.compose)
        r.on("docker", "exec", answer=self.exec)
        r.on("docker", "start", answer=self.start_splat)
        r.on("docker", "stop", answer=self.stop_splat)
        there = {"webodm_appmedia", "webodm_dbdata"} if self.volumes else set()
        r.on("docker", "volume", "inspect", answer=lambda c: Completed(c, 0 if c[3] in there else 1))

    def host_nvidia_smi(self, cmd: tuple[str, ...]) -> Completed:
        if not self.host_gpu:
            return Completed(cmd, 127, "", "nvidia-smi: not found")
        return Completed(cmd, 0, "GPU 0: NVIDIA GeForce RTX (UUID: GPU-1)\n")

    def docker_info(self, cmd: tuple[str, ...]) -> Completed:
        if not self.docker_up:
            return Completed(cmd, 1, "", "Cannot connect to the Docker daemon")
        if "{{json .Runtimes}}" in cmd:
            return Completed(cmd, 0, json.dumps({"runc": {}, **({"nvidia": {}} if self.nvidia_runtime else {})}))
        return Completed(cmd, 0, "29.0.0\n")

    def running_services(self) -> list[str]:
        return sorted(
            c["Config"]["Labels"]["com.docker.compose.service"] for c in self.stack() if c["State"]["Running"]
        )

    def compose(self, cmd: tuple[str, ...]) -> Completed:
        mode = "gpu" if "docker-compose.nodeodx.gpu.nvidia.yml" in cmd else "cpu"
        action = cmd[cmd.index(next(a for a in cmd if a in ("up", "stop", "down", "run"))) :]
        if action[0] == "run":
            return self.compose_run(cmd, action)
        services = [a for a in action[1:] if not a.startswith("-")]
        if action[0] == "up" and services:  # only these services, the rest left as they are
            fresh = samples.stock_stack(workdir=str(self.webodm_dir), gpu=mode == "gpu")
            have = {c["Config"]["Labels"]["com.docker.compose.service"] for c in self.stack()}
            for c in fresh:
                service = c["Config"]["Labels"]["com.docker.compose.service"]
                if service in services and service not in have:
                    self.containers.append(c)
            for c in self.stack():
                if c["Config"]["Labels"]["com.docker.compose.service"] in services:
                    self.set_state(c, True)
            return Completed(cmd, 0)
        if action[0] == "up":
            if mode in self.up_fails:
                return Completed(cmd, 1, "", "Error response from daemon: could not select device driver")
            gpu = mode == "gpu" and not self.node_without_gpu
            if mode == "gpu":
                self.gpu_starts += 1
            self.containers[:] = [c for c in self.containers if c not in self.stack()]
            self.containers += samples.stock_stack(workdir=str(self.webodm_dir), gpu=gpu)
        elif action[0] == "stop":
            for c in self.stack():
                self.set_state(c, False)
        else:
            self.containers[:] = [c for c in self.containers if c not in self.stack()]
        return Completed(cmd, 0)

    def compose_run(self, cmd: tuple[str, ...], action: tuple[str, ...]) -> Completed:
        """A one-off webapp container running a Python script: run here for real against the media folder, with the
        mounted host folder and the in-container paths mapped to this test's folders."""
        self.running_at_run.append(self.running_services())
        if self.run_fails:
            return Completed(cmd, 1, "", "Error: no such service")
        volume = action[action.index("-v") + 1]
        host, inside = volume.rsplit(":", 2)[0], volume.rsplit(":", 2)[1]
        script_args = action[action.index("-c") + 1 :]
        code, argv = script_args[0], [a.replace(inside, host) for a in script_args[1:]]
        argv = [a.replace("/webodm/app/media", str(self.root / "media")) for a in argv]
        out = subprocess.run(  # noqa: S603 (the test's own interpreter, on the test's folders)
            [sys.executable, "-c", code, *argv], capture_output=True, text=True, check=False
        )
        return Completed(cmd, out.returncode, out.stdout, out.stderr)

    def exec(self, cmd: tuple[str, ...]) -> Completed:
        args = [a for a in cmd[2:] if a != "-i"]
        program = args[1]
        if program == "pg_isready":
            db = next((c for c in self.stack() if c["Id"] == args[0]), None)
            return Completed(cmd, 0 if db and db["State"]["Running"] else 2)
        if program == "tar":  # tar -C <plugins> -cf - <id>, into the file Geoctl gave for stdout
            out = self.runner.files[-1][1]
            assert out is not None and args[3] == "/webodm/app/media/plugins"
            with tarfile.open(out, "w") as t:
                t.add(self.root / "media" / "plugins" / args[-1], arcname=args[-1])
            return Completed(cmd, 0)
        if program == "psql":
            if "pg_database_size" in cmd[-1]:
                return Completed(cmd, 0, f"{self.db_bytes}\n")
            return self.db.psql(cmd)
        if program == "pg_dump":
            if self.pg_dump_fails:
                return Completed(cmd, 1, "", "pg_dump: error: connection failed")
            out = self.runner.files[-1][1]
            assert out is not None
            assert self.db.live is not None
            out.write_bytes(self.db.live)
            return Completed(cmd, 0)
        if program == "pg_restore":
            data = (self.runner.files[-1][0] or Path("/nonexistent")).read_bytes()
            if not data.startswith(b"PGDMP"):
                return Completed(cmd, 1, "", "pg_restore: error: input file does not appear to be a valid archive")
            if "--list" not in cmd:
                if self.pg_restore_fails:
                    return Completed(cmd, 1, "", "pg_restore: error: could not execute query")
                loaded = self.db.load(cmd, data)
                if not loaded.ok:
                    return loaded
                self.restored.append(data)
                self.running_at_restore.append(self.running_services())
            return Completed(cmd, 0)
        if program == "python" and args[2] == "-c":  # a script on the media folder, run here for real
            media = args[4].replace("/webodm/app/media", str(self.root / "media"))
            done = subprocess.run([sys.executable, "-c", args[3], media], capture_output=True, text=True, check=False)  # noqa: S603
            return Completed(cmd, done.returncode, done.stdout, done.stderr)
        if program == "nvidia-smi":
            works = self.gpu_in_node[min(self.gpu_starts, len(self.gpu_in_node)) - 1] if self.gpu_starts else True
            if not works:
                return Completed(cmd, 1, "", "Failed to initialize NVML")
            return Completed(cmd, 0, "GPU 0: NVIDIA GeForce RTX (UUID: GPU-1)\n")
        return Completed(cmd, 0, f"BUSY {self.busy_tasks}\n")

    def splat_node(self) -> dict[str, Any] | None:
        return next((c for c in self.containers if c["Id"] == "splatnode-id"), None)

    def start_splat(self, cmd: tuple[str, ...]) -> Completed:
        target = next((c for c in self.containers if c["Id"] == cmd[2]), None)
        if target is not None and target["Id"] != "splatnode-id":
            self.set_state(target, True)
            return Completed(cmd, 0)
        node = self.splat_node()
        if self.splat_start_fails or node is None:
            return Completed(cmd, 1, "", "failed")
        self.set_state(node, True)
        node["State"]["Health"] = {"Status": self.splat_health}
        return Completed(cmd, 0)

    def stop_splat(self, cmd: tuple[str, ...]) -> Completed:
        target = next((c for c in self.containers if c["Id"] == cmd[2]), None)
        if target is not None and target["Id"] != "splatnode-id":
            self.set_state(target, False)
            return Completed(cmd, 0)
        node = self.splat_node()
        if self.splat_stop_fails or node is None:
            return Completed(cmd, 1, "", "timeout")
        self.set_state(node, False)
        return Completed(cmd, 0)

    def http(self, url: str, timeout: float, headers: dict[str, str] | None) -> tuple[int | None, str]:
        if url.endswith("/") and ":3100/" not in url:  # WebODM, on whatever port it was given
            webapp = next((c for c in self.stack() if c["Name"] == "/webapp"), None)
            return (200, "") if self.web_answers and webapp and webapp["State"]["Running"] else (None, "refused")
        if url.endswith(":3100/info"):
            node = self.splat_node()
            if not node or not node["State"]["Running"]:
                return None, "refused"
            return 200, json.dumps({"running": "job-1" if self.splat_training else None})
        return None, "refused"

    def backend(self, **install: Any) -> DockerBackend:
        self.setup()
        inst = Install(
            name="prod",
            webodm_dir=str(self.webodm_dir),
            project="webodm",
            media_dir="appmedia" if self.volumes else str(self.root / "media"),
            db_dir="dbdata" if self.volumes else str(self.root / "db"),
            log_dir=str(self.root / "logs"),
            backup_dir=str(self.root / "backups"),
            splatnode_dir=str(self.splat_dir) if self.splat else "",
            **install,
        )
        return DockerBackend(
            inst, self.runner, http=self.http, sleep=self.clock.sleep, clock=self.clock, platform="linux"
        )

    def composed(self, action: str) -> list[tuple[str, ...]]:
        return [c for c in self.runner.calls if c[:2] == ("docker", "compose") and action in c]

    def mode_of(self, call: tuple[str, ...]) -> str:
        return "gpu" if "docker-compose.nodeodx.gpu.nvidia.yml" in call else "cpu"
