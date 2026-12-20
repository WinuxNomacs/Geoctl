import io
import json
from pathlib import Path
from typing import Any

import pytest

from geoctl.backends.docker import BUSY_PY, DockerBackend
from geoctl.config import Install
from geoctl.output import GeoctlError
from tests import samples
from tests.fakes import FakeRunner, docker_engine

TOKEN = "secret-token-value"  # noqa: S105 (a made-up token, to check it never leaks)


class Http:
    """Answers GET requests from a table of URL -> (status, body); records the headers each request carried."""

    def __init__(self, answers: dict[str, tuple[int | None, str]] | None = None) -> None:
        self.answers = answers or {}
        self.headers: list[dict[str, str]] = []

    def __call__(self, url: str, timeout: float, headers: dict[str, str] | None) -> tuple[int | None, str]:
        self.headers.append(headers or {})
        return self.answers.get(url, (None, "connection refused"))


@pytest.fixture
def checkout(tmp_path: Path) -> Path:
    w = tmp_path / "webodm"
    w.mkdir()
    (w / "webodm.sh").write_text("#!/bin/bash\n")
    (w / "package.json").write_text('{"name": "WebODM", "version": "4.1.2"}')
    return w


def make(
    checkout: Path,
    containers: list[dict[str, Any]],
    *,
    http: Http | None = None,
    busy_count: int = 0,
    splat_dir: Path | None = None,
    **install: Any,
) -> tuple[DockerBackend, FakeRunner]:
    r = FakeRunner()
    r.on("git", stdout="5b3268a8\n")
    r.on("docker", "info", stdout="29.0.0\n")
    r.on("docker", "exec", stdout="GPU 0: NVIDIA GeForce RTX 5060 Laptop GPU (UUID: GPU-x)\n")
    r.on("docker", "exec", "webapp-id", "python", stdout=f"BUSY {busy_count}\n")
    docker_engine(r, containers)
    inst = Install(
        name="prod",
        webodm_dir=str(checkout),
        project="webodm",
        log_dir=str(checkout / "logs"),
        splatnode_dir=str(splat_dir or ""),
        **install,
    )
    return DockerBackend(inst, r, http or Http()), r


async def test_status_shows_the_version_url_gpu_and_containers_when_running(checkout: Path) -> None:
    b, _ = make(checkout, samples.stock_stack(workdir=str(checkout)), http=Http({"http://127.0.0.1:8000/": (200, "")}))
    s = await b.status()
    assert (s["version"], s["commit"], s["http"]) == ("4.1.2", "5b3268a8", 200)
    assert s["node"] == {"mode": "gpu", "running": True, "gpu": "NVIDIA GeForce RTX 5060 Laptop GPU"}
    assert s["processing"] == {"known": True, "reasons": []}
    assert [c["service"] for c in s["containers"]] == ["broker", "db", "node-odx-1", "webapp", "worker"]


async def test_status_says_when_nothing_runs(checkout: Path) -> None:
    b, r = make(checkout, samples.stock_stack(workdir=str(checkout), state="exited"))
    s = await b.status()
    assert s["http"] is None and s["node"] == {"mode": "gpu", "running": False}
    assert s["processing"]["known"] is True
    assert not r.ran("docker", "exec")


async def test_status_says_when_docker_does_not_answer(checkout: Path) -> None:
    b, r = make(checkout, [])
    r.on("docker", "info", returncode=1, timed_out=True)
    s = await b.status()
    assert s["docker"] == {"ok": False, "detail": "Docker does not answer (waited 20s)"}
    assert "node" not in s


async def test_status_without_a_checkout_says_it_is_not_installed(tmp_path: Path) -> None:
    b, r = make(tmp_path / "none", [])
    s = await b.status()
    assert s["installed"] is False and r.calls == []


async def test_status_shows_the_cpu_fallback_and_its_reason(checkout: Path) -> None:
    (checkout / "logs").mkdir()
    (checkout / "logs" / "gpu-mode").write_text("cpu-fallback nvidia-smi does not work inside node-odx-1\n")
    b, _ = make(checkout, samples.stock_stack(workdir=str(checkout), gpu=False))
    s = await b.status()
    assert s["node"]["mode"] == "cpu"
    assert s["node"]["fallback_reason"] == "nvidia-smi does not work inside node-odx-1"


async def test_only_the_install_s_own_project_is_looked_at(checkout: Path) -> None:
    other = samples.stock_stack("dev", "/elsewhere", prefix="wp-")
    b, _ = make(checkout, [*samples.stock_stack(workdir=str(checkout), state="exited"), *other])
    s = await b.status()
    assert {c["name"] for c in s["containers"]} == {"webapp", "worker", "db", "broker", "node-odx-1"}


async def test_a_running_task_makes_it_busy(checkout: Path) -> None:
    b, r = make(checkout, samples.stock_stack(workdir=str(checkout)), busy_count=2)
    busy = await b.busy()
    assert not busy.idle and busy.reasons == ["2 task(s) queued or running in WebODM"]
    assert any(BUSY_PY in c for c in r.calls)


async def test_webodm_that_cannot_be_asked_is_not_taken_for_idle(checkout: Path) -> None:
    b, r = make(checkout, samples.stock_stack(workdir=str(checkout)))
    r.on("docker", "exec", "webapp-id", "python", returncode=1, stderr="OperationalError")
    busy = await b.busy()
    assert busy.known is False and not busy.idle


def splat_setup(tmp_path: Path, running: bool = True) -> tuple[Path, dict[str, Any]]:
    d = tmp_path / "splatnode"
    d.mkdir()
    (d / ".env").write_text(f"SPLATNODE_TOKEN={TOKEN}\nSPLATNODE_PORT=3100\n")
    node = samples.splatnode(workdir=str(d))
    if not running:
        node["State"].update(Status="exited", Running=False)
    return d, node


@pytest.mark.parametrize(
    ("info", "expected"),
    [
        ((200, '{"running": "job-1"}'), (True, ["a splat training on the node"])),
        ((200, '{"running": null}'), (True, [])),
        ((None, "timed out"), (False, [])),
        ((200, "{}"), (False, [])),
    ],
)
async def test_the_splat_node_s_training_counts_as_processing(
    checkout: Path, tmp_path: Path, info: tuple[int | None, str], expected: tuple[bool, list[str]]
) -> None:
    d, node = splat_setup(tmp_path)
    http = Http({"http://127.0.0.1:3100/info": info})
    b, _ = make(checkout, [*samples.stock_stack(workdir=str(checkout)), node], http=http, splat_dir=d)
    busy = await b.busy()
    assert (busy.known, busy.reasons) == expected


async def test_a_stopped_splat_node_counts_as_idle(checkout: Path, tmp_path: Path) -> None:
    d, node = splat_setup(tmp_path, running=False)
    http = Http()
    b, _ = make(checkout, [*samples.stock_stack(workdir=str(checkout)), node], http=http, splat_dir=d)
    assert (await b.busy()).idle and http.headers == []


async def test_a_splat_node_from_another_folder_is_not_ours(checkout: Path, tmp_path: Path) -> None:
    d, _ = splat_setup(tmp_path)
    stranger = samples.splatnode(workdir="/elsewhere/splatnode")
    b, _ = make(checkout, [*samples.stock_stack(workdir=str(checkout)), stranger], splat_dir=d)
    s = await b.status()
    assert s["splatnode"] == {"installed": False, "state": None}


async def test_the_splat_node_s_token_goes_only_in_the_request_header(checkout: Path, tmp_path: Path) -> None:
    d, node = splat_setup(tmp_path)
    http = Http({"http://127.0.0.1:3100/info": (200, '{"running": null}')})
    b, r = make(checkout, [*samples.stock_stack(workdir=str(checkout)), node], http=http, splat_dir=d)
    s = await b.status()
    assert {"Authorization": f"Bearer {TOKEN}"} in http.headers
    assert not any(TOKEN in arg for call in r.calls for arg in call)
    assert TOKEN not in json.dumps(s)


async def test_logs_shows_the_webapp_s_last_200_lines_by_default(checkout: Path) -> None:
    b, r = make(checkout, samples.stock_stack(workdir=str(checkout)))
    r.on("docker", "logs", stdout="line\n")
    assert await b.logs("webapp") == "line\n"
    assert ("docker", "logs", "--tail", "200", "webapp-id") in r.calls


async def test_logs_takes_a_service_a_tail_and_a_since(checkout: Path) -> None:
    b, r = make(checkout, samples.stock_stack(workdir=str(checkout)))
    r.on("docker", "logs", stdout="")
    await b.logs("worker", 5, "10m")
    assert ("docker", "logs", "--tail", "5", "--since", "10m", "worker-id") in r.calls


async def test_logs_refuses_a_service_that_is_not_webodm_s(checkout: Path) -> None:
    b, _ = make(checkout, samples.stock_stack(workdir=str(checkout)))
    with pytest.raises(GeoctlError, match="unknown service"):
        await b.logs("nginx")


def test_status_prints_like_wo_sh_for_a_person(checkout: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from geoctl import cli, config

    path = tmp_path / "c.toml"
    config.save(
        config.Config(path=path, installs={"prod": Install(name="prod", webodm_dir=str(checkout), project="webodm")})
    )
    _, r = make(checkout, samples.stock_stack(workdir=str(checkout), state="exited"))
    out = io.StringIO()
    assert cli.main(["status", "--config", str(path)], runner=r, out=out, err=io.StringIO()) == 0
    text = out.getvalue()
    assert "prod: WebODM 4.1.2 (commit 5b3268a8)" in text and "does not answer" in text
    assert "processing node: GPU (stopped)" in text and "webapp       exited (0)" in text
