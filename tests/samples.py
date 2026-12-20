"""Made-up `docker inspect` and `reg.exe` output, shaped like the real thing."""

from __future__ import annotations

import hashlib
import json
from typing import Any

P = "com.docker.compose."


def container(
    name: str,
    project: str,
    service: str,
    image: str,
    *,
    state: str = "running",
    workdir: str = "/w",
    files: str = "",
    ports: dict[str, Any] | None = None,
    mounts: list[dict[str, str]] | None = None,
    networks: tuple[str, ...] = ("webodm_default",),
    gpu: bool = False,
    exit_code: int = 0,
) -> dict[str, Any]:
    return {
        "Id": name + "-id",
        "Image": "sha256:" + hashlib.sha256(image.encode()).hexdigest(),
        "Name": "/" + name,
        "Config": {
            "Image": image,
            "Labels": {
                P + "project": project,
                P + "service": service,
                P + "project.working_dir": workdir,
                P + "project.config_files": files or f"{workdir}/docker-compose.yml",
            },
        },
        "State": {
            "Status": state,
            "Running": state == "running",
            "ExitCode": exit_code,
            "StartedAt": "2026-01-01T00:00:00Z",
            "FinishedAt": "0001-01-01T00:00:00Z",
        },
        "HostConfig": {
            "PortBindings": ports or {},
            "DeviceRequests": [{"Driver": "nvidia", "Capabilities": [["gpu"]]}] if gpu else None,
        },
        "Mounts": mounts or [],
        "NetworkSettings": {"Networks": {n: {} for n in networks}},
    }


def stock_stack(
    project: str = "webodm",
    workdir: str = "/srv/webodm",
    *,
    prefix: str = "",
    gpu: bool = True,
    state: str = "running",
    port: str = "8000",
) -> list[dict[str, Any]]:
    files = f"{workdir}/docker-compose.yml," + (
        f"{workdir}/docker-compose.nodeodx.gpu.nvidia.yml" if gpu else f"{workdir}/docker-compose.nodeodx.yml"
    )
    net = (f"{project}_default",)

    def c(service: str, image: str, **kw: Any) -> dict[str, Any]:
        return container(
            prefix + service, project, service, image, state=state, workdir=workdir, files=files, networks=net, **kw
        )

    return [
        c(
            "webapp",
            "webodm/webodm_webapp",
            ports={"8000/tcp": [{"HostIp": "", "HostPort": port}]},
            mounts=[{"Source": "/data/media", "Destination": "/webodm/app/media"}],
        ),
        c("worker", "webodm/webodm_webapp"),
        c("db", "webodm/webodm_db:18", mounts=[{"Source": "/data/db", "Destination": "/var/lib/postgresql/data"}]),
        c("broker", "valkey/valkey:9.1-alpine"),
        c("node-odx-1", "webodm/nodeodx:gpu" if gpu else "webodm/nodeodx", gpu=gpu),
    ]


def splatnode(network: str = "webodm_default", workdir: str = "/srv/splatnode") -> dict[str, Any]:
    return container(
        "splatnode",
        "splatnode",
        "splat-node",
        "ghcr.io/example/splatme-node:latest",
        workdir=workdir,
        ports={"3100/tcp": [{"HostIp": "127.0.0.1", "HostPort": "3100"}]},
        networks=("splatnode_default", network),
        gpu=True,
    )


def as_json(containers: list[dict[str, Any]]) -> str:
    return json.dumps(containers)


REG_NATIVE = (
    "\r\nHKEY_LOCAL_MACHINE\\Software\\WOW6432Node\\Microsoft\\Windows\\CurrentVersion\\Uninstall\\{ABC}_is1\r\n"
    "    InstallLocation    REG_SZ    C:\\WebODM\\\r\n"
    "    DisplayName    REG_SZ    WebODM version 4.1.0\r\n"
    "    Publisher    REG_SZ    WebODM\r\n"
    "\r\nHKEY_LOCAL_MACHINE\\Software\\WOW6432Node\\Microsoft\\Windows\\CurrentVersion\\Uninstall\\{DEF}_is1\r\n"
    "    DisplayName    REG_SZ    WebODM Lightning helper\r\n"
    "\r\nEnd of search: 2 match(es) found.\r\n"
)
