import io
import json
import socket
import sys
from pathlib import Path

import pytest

from geoctl import cli, config
from geoctl.backends import docker
from geoctl.doctor import Doctor
from geoctl.output import EXIT_REFUSED, GeoctlError, Refused
from tests import samples
from tests.engine import TOKEN, Engine

GPU = "docker-compose.nodeodx.gpu.nvidia.yml"
CPU = "docker-compose.nodeodx.yml"


@pytest.fixture(autouse=True)
def nothing_listens(monkeypatch: pytest.MonkeyPatch) -> None:
    """The tests must not depend on what listens on this machine's ports."""
    monkeypatch.setattr(docker, "_listening", lambda port: False)


@pytest.fixture
def engine(tmp_path: Path) -> Engine:
    return Engine(tmp_path)


def gpu_mode_file(e: Engine) -> str:
    return (e.root / "logs" / "gpu-mode").read_text().strip()


# --- choosing the node -------------------------------------------------------------------------------------------


async def test_start_uses_the_gpu_node_when_the_host_has_a_gpu_and_docker_the_nvidia_runtime(engine: Engine) -> None:
    result = await engine.backend().start()
    [up] = engine.composed("up")
    assert engine.mode_of(up) == "gpu" and result["gpu"] == "NVIDIA GeForce RTX" and gpu_mode_file(engine) == "gpu"


async def test_start_passes_the_port_and_data_folders_and_runs_in_the_checkout(engine: Engine) -> None:
    b = engine.backend(port=8001)
    engine.containers.clear()
    await b.start()
    i = engine.runner.calls.index(engine.composed("up")[0])
    env = engine.runner.envs[i]
    assert (env["WO_PORT"], env["WO_MEDIA_DIR"], env["WO_DB_DIR"]) == (
        "8001",
        str(engine.root / "media"),
        str(engine.root / "db"),
    )
    assert engine.runner.cwds[i] == str(engine.webodm_dir)
    assert engine.composed("up")[0][:4] == ("docker", "compose", "-p", "webodm")


@pytest.mark.parametrize(("host_gpu", "runtime"), [(False, True), (True, False)])
async def test_start_uses_the_cpu_node_without_a_usable_gpu(engine: Engine, host_gpu: bool, runtime: bool) -> None:
    engine.host_gpu, engine.nvidia_runtime = host_gpu, runtime
    result = await engine.backend().start()
    assert engine.mode_of(engine.composed("up")[0]) == "cpu" and result["gpu"] is None


async def test_start_cpu_uses_the_cpu_node_even_with_a_gpu(engine: Engine) -> None:
    await engine.backend().start("cpu")
    assert engine.mode_of(engine.composed("up")[0]) == "cpu"


async def test_start_gpu_uses_the_gpu_files_even_when_detection_finds_none(engine: Engine) -> None:
    engine.host_gpu = False
    await engine.backend().start("gpu")
    assert engine.mode_of(engine.composed("up")[0]) == "gpu"
    assert not engine.runner.ran("nvidia-smi")


async def test_the_settings_gpu_value_chooses_the_node_without_detection(engine: Engine) -> None:
    await engine.backend(gpu="cpu").start()
    assert engine.mode_of(engine.composed("up")[0]) == "cpu" and not engine.runner.ran("nvidia-smi")


# --- when the GPU fails -------------------------------------------------------------------------------------------


async def test_start_tries_the_gpu_once_more_and_stays_on_it_when_the_first_start_fails(engine: Engine) -> None:
    engine.gpu_in_node = [False, True]
    b = engine.backend()
    result = await b.start()
    assert [engine.mode_of(c) for c in engine.composed("up")] == ["gpu", "gpu"]
    assert result["mode"] == "gpu" and gpu_mode_file(engine) == "gpu"
    assert engine.clock.slept[0] == b.install.gpu_retry_delay
    assert "gpu-retry result=ok" in (engine.root / "logs" / "geoctl.log").read_text()


async def test_start_falls_back_to_the_cpu_node_when_the_gpu_fails_twice(engine: Engine) -> None:
    engine.gpu_in_node = [False]
    b = engine.backend()
    result = await b.start()
    assert [engine.mode_of(c) for c in engine.composed("up")] == ["gpu", "gpu", "cpu"]
    assert result["state"] == "cpu-fallback nvidia-smi does not work inside node-odx-1"
    assert gpu_mode_file(engine).startswith("cpu-fallback nvidia-smi does not work")
    assert any("Falling back to the CPU node" in w for w in b.warnings)


async def test_start_falls_back_when_compose_cannot_start_the_gpu_node(engine: Engine) -> None:
    engine.up_fails = {"gpu"}
    result = await engine.backend().start()
    assert result["state"].startswith("cpu-fallback docker compose up failed: Error response")


async def test_start_falls_back_when_the_node_was_created_without_a_gpu(engine: Engine) -> None:
    engine.node_without_gpu = True
    result = await engine.backend().start()
    assert result["state"] == "cpu-fallback node-odx-1 was created without a GPU"


async def test_start_gpu_fails_with_no_fallback_when_the_gpu_does_not_work(engine: Engine) -> None:
    engine.gpu_in_node = [False]
    with pytest.raises(GeoctlError, match="GPU mode was forced") as info:
        await engine.backend().start("gpu")
    assert info.value.code == "start_failed"
    assert [engine.mode_of(c) for c in engine.composed("up")] == ["gpu", "gpu"]


async def test_start_reports_when_the_cpu_start_after_a_fallback_fails_too(engine: Engine) -> None:
    engine.up_fails = {"gpu", "cpu"}
    with pytest.raises(GeoctlError, match="the CPU start failed too"):
        await engine.backend().start()
    assert "cpu-fallback result=failed" in (engine.root / "logs" / "geoctl.log").read_text()


# --- stop, down, restart ------------------------------------------------------------------------------------------


async def test_stop_and_down_use_the_running_node_s_files_even_if_detection_now_finds_none(engine: Engine) -> None:
    b = engine.backend()
    await b.start()
    engine.host_gpu = False
    await b.stop()
    assert engine.mode_of(engine.composed("stop")[0]) == "gpu"
    await b.down()
    assert engine.mode_of(engine.composed("down")[0]) == "gpu"
    assert engine.stack() == [] and engine.composed("down")[0][-1] == "--remove-orphans"


async def test_stop_says_so_and_calls_nothing_when_webodm_is_not_running(engine: Engine) -> None:
    assert await engine.backend().stop() == {"stopped": False}
    assert engine.composed("stop") == []


async def test_start_removes_cpu_containers_before_starting_in_gpu_mode(engine: Engine) -> None:
    b = engine.backend()
    await b.start("cpu")
    await b.start()
    downs = engine.composed("down")
    assert [engine.mode_of(c) for c in downs] == ["cpu"]
    assert engine.runner.calls.index(downs[0]) < engine.runner.calls.index(engine.composed("up")[1])


async def test_restart_stops_then_starts_detecting_the_gpu_again(engine: Engine) -> None:
    b = engine.backend()
    await b.start("cpu")
    await b.restart()
    calls = [c for c in engine.runner.calls if c[:2] == ("docker", "compose")]
    actions = [next(a for a in c if a in ("up", "stop", "down")) for c in calls]
    assert actions == ["up", "stop", "down", "up"] and engine.mode_of(calls[-1]) == "gpu"


# --- checks before starting ---------------------------------------------------------------------------------------


async def test_start_fails_and_starts_nothing_when_docker_does_not_answer(engine: Engine) -> None:
    engine.docker_up = False
    with pytest.raises(GeoctlError, match="Cannot connect"):
        await engine.backend().start()
    assert engine.composed("up") == []


async def test_start_refuses_when_another_stack_holds_a_fixed_name(engine: Engine) -> None:
    engine.containers += samples.stock_stack("other", "/elsewhere", state="exited")
    with pytest.raises(Refused, match=r"webapp \(project other\)"):
        await engine.backend().start()
    assert engine.composed("up") == []


async def test_start_is_not_fooled_by_names_that_only_contain_a_fixed_name(engine: Engine) -> None:
    engine.containers += samples.stock_stack("dev", "/elsewhere", prefix="wp-", state="exited")
    await engine.backend().start()
    assert engine.composed("up")


async def test_start_refuses_when_another_container_publishes_the_port(engine: Engine) -> None:
    proxy = samples.container(
        "proxy", "web", "nginx", "nginx", workdir="/x", ports={"80/tcp": [{"HostIp": "", "HostPort": "8000"}]}
    )
    engine.containers.append(proxy)
    with pytest.raises(Refused, match="published by container proxy"):
        await engine.backend().start()


async def test_start_refuses_when_another_program_listens_on_the_port(
    engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(docker, "_listening", lambda port: port == 8000)
    with pytest.raises(Refused, match="something already listens on port 8000"):
        await engine.backend().start()


async def test_start_accepts_the_port_when_its_own_webapp_holds_it(
    engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    b = engine.backend()
    await b.start()
    monkeypatch.setattr(docker, "_listening", lambda port: True)
    await b.start()
    assert len(engine.composed("up")) == 2


async def test_start_refuses_when_a_data_folder_or_the_checkout_is_missing(engine: Engine) -> None:
    b = engine.backend()
    (engine.root / "db").rmdir()
    with pytest.raises(GeoctlError, match="does not exist"):
        await b.start()
    (engine.webodm_dir / "webodm.sh").unlink()
    with pytest.raises(GeoctlError, match="no WebODM checkout"):
        await b.start()
    assert engine.composed("up") == []


async def test_start_refuses_a_stack_started_with_options_geoctl_cannot_repeat(engine: Engine) -> None:
    stack = samples.stock_stack(workdir=str(engine.webodm_dir), state="exited")
    for c in stack:
        c["Config"]["Labels"]["com.docker.compose.project.config_files"] += (
            f",{engine.webodm_dir}/docker-compose.ssl.yml"
        )
    engine.containers += stack
    with pytest.raises(Refused, match="docker-compose.ssl.yml"):
        await engine.backend().start()


async def test_start_reports_and_leaves_the_containers_running_when_webodm_never_answers(engine: Engine) -> None:
    engine.web_answers = False
    b = engine.backend()
    with pytest.raises(GeoctlError, match="did not answer") as info:
        await b.start()
    assert info.value.code == "not_ready" and all(c["State"]["Running"] for c in engine.stack())
    assert engine.clock.t >= b.install.ready_timeout


async def test_start_still_succeeds_and_warns_when_the_log_folder_cannot_be_written(engine: Engine) -> None:
    b = engine.backend()
    (engine.root / "logs").write_text("a file where the folder should be")
    await b.start()
    assert any("could not write" in w for w in b.warnings)


async def test_the_secret_key_is_made_once_and_passed_only_in_the_environment(engine: Engine) -> None:
    b = engine.backend()
    await b.start()
    key = (engine.webodm_dir / ".secret_key").read_text().strip()
    assert len(key) >= 60
    await b.start()
    assert (engine.webodm_dir / ".secret_key").read_text().strip() == key
    ups = [i for i, c in enumerate(engine.runner.calls) if c in engine.composed("up")]
    assert all(engine.runner.envs[i]["WO_SECRET_KEY"] == key for i in ups)
    assert not any(key in arg for call in engine.runner.calls for arg in call)


# --- what is being processed --------------------------------------------------------------------------------------


async def test_stop_refuses_while_a_task_runs_and_force_stops_anyway(engine: Engine) -> None:
    b = engine.backend()
    await b.start()
    engine.busy_tasks = 1
    with pytest.raises(Refused, match="1 task"):
        await b.stop()
    assert engine.composed("stop") == []
    await b.stop(force=True)
    assert engine.composed("stop")


async def test_restart_refuses_while_the_splat_node_trains(engine: Engine) -> None:
    engine.splat = "running"
    b = engine.backend()
    await b.start()
    engine.splat_training = True
    with pytest.raises(Refused, match="splat training"):
        await b.restart()


async def test_stop_refuses_when_it_cannot_tell_whether_webodm_is_busy(engine: Engine) -> None:
    b = engine.backend()
    await b.start()
    engine.runner.on("docker", "exec", "webapp-id", "python", returncode=1)
    with pytest.raises(Refused, match="cannot tell"):
        await b.stop()


async def test_down_refuses_while_a_task_is_queued_or_running(engine: Engine) -> None:
    b = engine.backend()
    await b.start()
    engine.busy_tasks = 2
    with pytest.raises(Refused):
        await b.down()
    assert engine.stack()


async def test_start_refuses_to_remove_busy_containers_to_switch_gpu_mode(engine: Engine) -> None:
    b = engine.backend()
    await b.start("cpu")
    engine.busy_tasks = 1
    with pytest.raises(Refused, match="switch to gpu mode"):
        await b.start()
    assert engine.composed("down") == []


def test_a_refusal_exits_3_with_its_reason_in_json(engine: Engine, tmp_path: Path) -> None:
    b = engine.backend()
    path = tmp_path / "c.toml"
    config.save(config.Config(path=path, installs={"prod": b.install}))
    engine.containers += samples.stock_stack(workdir=str(engine.webodm_dir))
    engine.busy_tasks = 1
    out = io.StringIO()
    code = cli.main(["stop", "--json", "--config", str(path)], runner=engine.runner, out=out, err=io.StringIO())
    doc = json.loads(out.getvalue())
    assert code == EXIT_REFUSED and doc["error"]["code"] == "busy"


# --- the splat node -----------------------------------------------------------------------------------------------


async def test_start_starts_a_stopped_splat_node_after_webodm_and_waits_until_healthy(engine: Engine) -> None:
    engine.splat = "stopped"
    result = await engine.backend().start()
    starts = [i for i, c in enumerate(engine.runner.calls) if c[:2] == ("docker", "start")]
    up = engine.runner.calls.index(engine.composed("up")[0])
    assert result["splatnode"] == "running" and starts and starts[0] > up


async def test_start_leaves_a_running_splat_node_as_it_is(engine: Engine) -> None:
    engine.splat = "running"
    await engine.backend().start()
    assert not engine.runner.ran("docker", "start")


async def test_start_only_warns_when_the_splat_node_does_not_start(engine: Engine) -> None:
    engine.splat, engine.splat_start_fails = "stopped", True
    b = engine.backend()
    result = await b.start()
    assert result["splatnode"] == "failed" and any("did not start" in w for w in b.warnings)


async def test_start_warns_when_the_splat_node_does_not_become_healthy(engine: Engine) -> None:
    engine.splat, engine.splat_health = "stopped", "unhealthy"
    b = engine.backend()
    result = await b.start()
    assert result["splatnode"] == "not healthy" and any("not healthy" in w for w in b.warnings)


async def test_start_and_stop_never_touch_a_splat_node_another_folder_created(engine: Engine) -> None:
    engine.containers.append(samples.splatnode(workdir="/elsewhere/splatnode"))
    engine.splat = "stopped"
    b = engine.backend()
    engine.containers[:] = [
        c
        for c in engine.containers
        if c["Config"]["Labels"]["com.docker.compose.project.working_dir"] != str(engine.splat_dir)
    ]
    result = await b.start()
    await b.stop()
    assert result["splatnode"] == "not installed"
    assert not engine.runner.ran("docker", "start") and not engine.runner.ran("docker", "stop")


async def test_stop_stops_the_splat_node_after_webodm_even_when_webodm_is_not_running(engine: Engine) -> None:
    engine.splat = "running"
    b = engine.backend()
    await b.stop()
    assert engine.runner.ran("docker", "stop", "splatnode-id") and engine.composed("stop") == []


async def test_stop_fails_and_says_so_when_the_splat_node_does_not_stop(engine: Engine) -> None:
    engine.splat, engine.splat_stop_fails = "running", True
    b = engine.backend()
    await b.start()
    with pytest.raises(GeoctlError, match="splat node did not stop"):
        await b.stop()


async def test_down_stops_the_splat_node_but_does_not_remove_it(engine: Engine) -> None:
    engine.splat = "running"
    b = engine.backend()
    await b.start()
    await b.down()
    node = engine.splat_node()
    assert node is not None and not node["State"]["Running"]


async def test_the_splat_node_s_token_stays_out_of_commands_and_results(engine: Engine) -> None:
    engine.splat = "running"
    result = await engine.backend().start()
    assert TOKEN not in json.dumps(result)
    assert not any(TOKEN in arg for call in engine.runner.calls for arg in call)


# --- refusals that come before anything is stopped or taken over ----------------------------------------------------


async def test_another_checkout_s_stack_with_the_same_project_name_is_never_touched(engine: Engine) -> None:
    b = engine.backend()
    engine.containers += samples.stock_stack(workdir="/srv/elsewhere/webodm")
    for action in (b.start, b.stop, b.restart, b.down):
        with pytest.raises(Refused, match="created from /srv/elsewhere/webodm"):
            await action()
    assert not engine.runner.ran("docker", "compose") and len(engine.running_services()) == 5


@pytest.mark.skipif(sys.platform == "win32", reason="making a link needs a permission on Windows")
async def test_a_checkout_reached_through_a_link_is_the_same_checkout(engine: Engine) -> None:
    b = engine.backend()
    link = engine.root / "link"
    link.symlink_to(engine.webodm_dir)
    engine.containers += samples.stock_stack(workdir=str(link))
    assert (await b.stop())["stopped"]


@pytest.mark.parametrize("extra", ["docker-compose.ssl.yml", "docker-compose.settings.yml", "my-own.yml"])
async def test_restart_and_down_refuse_before_stopping_a_stack_whose_options_they_would_drop(
    engine: Engine, extra: str
) -> None:
    b = engine.backend()
    engine.containers += samples.stock_stack(workdir=str(engine.webodm_dir))
    for c in engine.containers:
        c["Config"]["Labels"]["com.docker.compose.project.config_files"] += f",{engine.webodm_dir}/{extra}"
    for action in (b.restart, b.down):
        with pytest.raises(Refused, match=extra):
            await action()
    assert len(engine.running_services()) == 5 and not engine.runner.ran("docker", "compose")


async def test_a_restart_that_could_not_start_again_does_not_stop_webodm(engine: Engine) -> None:
    b = engine.backend()
    await b.start()
    (engine.root / "db").rmdir()
    with pytest.raises(GeoctlError, match="does not exist"):
        await b.restart()
    assert len(engine.running_services()) == 5


async def test_a_data_folder_that_may_not_be_read_is_a_plain_error(
    engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    b = engine.backend()

    def denied(self: Path) -> bool:
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(Path, "is_dir", denied)
    with pytest.raises(GeoctlError, match="cannot read .*Permission denied"):
        await b.check_folders()


async def test_a_stack_with_its_data_in_volumes_is_started_with_those_volumes(engine: Engine) -> None:
    engine.volumes = True
    b = engine.backend()
    await b.start()
    await b.restart()
    env = engine.runner.envs[engine.runner.calls.index(engine.composed("up")[-1])]
    assert (env["WO_MEDIA_DIR"], env["WO_DB_DIR"]) == ("appmedia", "dbdata")


async def test_start_refuses_when_a_volume_is_gone_instead_of_starting_with_an_empty_one(engine: Engine) -> None:
    engine.volumes = True
    b = engine.backend()
    b.install.db_dir = "dbdata16"
    with pytest.raises(GeoctlError, match="no Docker volume webodm_dbdata16"):
        await b.start()
    assert not engine.composed("up")


def test_local_requests_never_go_through_a_proxy(monkeypatch: pytest.MonkeyPatch) -> None:
    """HTTP_PROXY without NO_PROXY would hand the proxy the splat node's token."""
    asked: list[object] = []

    def connect(address: object, *args: object, **kwargs: object) -> None:
        asked.append(address)
        raise ConnectionRefusedError("refused")

    monkeypatch.setattr(socket, "create_connection", connect)
    for name in ("http_proxy", "HTTP_PROXY"):
        monkeypatch.setenv(name, "http://proxy.invalid:3128")
    for name in ("no_proxy", "NO_PROXY"):
        monkeypatch.delenv(name, raising=False)
    status, _ = docker._http_get("http://127.0.0.1:3100/info", 5, {"Authorization": "Bearer t"})
    assert status is None and asked == [("127.0.0.1", 3100)]


def test_a_file_error_is_a_sentence_not_a_traceback(
    engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    b = engine.backend()
    path = tmp_path / "c.toml"
    config.save(config.Config(path=path, installs={"prod": b.install}))

    async def full(self: object, force: bool = False) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(docker.DockerBackend, "stop", full)
    out = io.StringIO()
    code = cli.main(["stop", "--json", "--config", str(path)], runner=engine.runner, out=out, err=io.StringIO())
    assert code == 1 and "No space left" in json.loads(out.getvalue())["error"]["message"]


def moved_stack(engine: Engine, *, media: str, folder: str = "/srv/before-the-move/webodm") -> None:
    engine.containers += samples.stock_stack(workdir=folder)
    for c in engine.containers:
        for m in c["Mounts"]:
            m["Source"] = media if "media" in m["Destination"] else str(engine.root / "db")


async def test_a_checkout_that_was_moved_keeps_its_containers(engine: Engine) -> None:
    b = engine.backend()
    moved_stack(engine, media=str(engine.root / "media"))
    assert not [f for f in await Doctor(b).run() if f.fix_id == "readopt"]  # it would name the folder that is gone
    await b.restart()
    assert len(engine.running_services()) == 5


async def test_a_second_checkout_on_the_same_data_is_not_a_moved_one(engine: Engine) -> None:
    b = engine.backend()
    other = engine.root / "other" / "webodm"
    other.mkdir(parents=True)
    moved_stack(engine, media=str(engine.root / "media"), folder=str(other))
    with pytest.raises(Refused, match="other"):
        await b.stop()


async def test_a_stack_from_a_folder_that_is_gone_with_other_data_is_not_ours(engine: Engine) -> None:
    b = engine.backend()
    moved_stack(engine, media="/data/of/another")
    with pytest.raises(Refused, match="before-the-move"):
        await b.stop()
    assert len(engine.running_services()) == 5
