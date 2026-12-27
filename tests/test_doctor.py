import os
import time
from pathlib import Path
from typing import Any

import pytest

from geoctl import doctor
from geoctl.doctor import Doctor, version_gt
from tests import samples
from tests.test_docker_status import Http, make, splat_setup

UP: dict[str, tuple[int | None, str]] = {"http://127.0.0.1:8000/": (200, "")}


def finding(findings: list[doctor.Finding], check: str, level: str | None = None) -> doctor.Finding:
    matches = [f for f in findings if f.check == check and (level is None or f.level == level)]
    assert matches, f"no {level or ''} {check} finding in {[(f.check, f.level, f.message) for f in findings]}"
    return matches[0]


@pytest.fixture
def checkout(tmp_path: Path) -> Path:
    w = tmp_path / "webodm"
    w.mkdir()
    for name in ("webodm.sh", "docker-compose.yml"):
        (w / name).write_text("")
    (w / "package.json").write_text('{"version": "4.1.2"}')
    return w


def doctor_for(
    checkout: Path, containers: list[dict[str, Any]], *, gpu_host: bool = True, http: Http | None = None, **kw: Any
) -> tuple[Doctor, Any]:
    kw.setdefault("media_dir", "/data/media")
    kw.setdefault("db_dir", "/data/db")
    b, r = make(checkout, containers, http=http or Http(UP), **kw)
    r.on("git", "-C", str(checkout), "status", stdout="")
    if gpu_host:
        r.on("nvidia-smi", stdout="GPU 0: NVIDIA RTX (UUID: x)\n")
        r.on("docker", "info", "--format", "{{json .Runtimes}}", stdout='{"nvidia": {}, "runc": {}}')
    else:
        r.on("nvidia-smi", returncode=127)
    r.on("docker", "logs", stdout="Traceback: boom\n")
    return Doctor(b), r


def stopped_at(containers: list[dict[str, Any]], stamps: list[str], codes: list[int] | None = None) -> None:
    for i, (c, stamp) in enumerate(zip(containers, stamps, strict=True)):
        c["State"].update(Status="exited", Running=False, FinishedAt=stamp, ExitCode=(codes or [0] * 5)[i])


async def test_a_healthy_running_install_is_all_ok(checkout: Path) -> None:
    d, _ = doctor_for(checkout, samples.stock_stack(workdir=str(checkout)))
    findings = await d.run()
    bad = [(f.check, f.message) for f in findings if f.level in ("warning", "problem") and f.check != "backups"]
    assert bad == []
    assert finding(findings, "state").message.startswith("all running")


async def test_a_stack_stopped_all_at_once_is_explained_as_a_shutdown(checkout: Path) -> None:
    stack = samples.stock_stack(workdir=str(checkout))
    stopped_at(
        stack,
        [
            "2026-12-17T18:58:55.3Z",
            "2026-12-17T18:58:55.9Z",
            "2026-12-17T18:58:59.9Z",
            "2026-12-17T18:58:58Z",
            "2026-12-17T18:58:56.3Z",
        ],
        [137, 137, 0, 0, 0],
    )
    d, _ = doctor_for(checkout, stack)
    f = finding(await d.run(), "state", "info")
    assert "stopped together at 2026-12-17 18:58 UTC" in f.message and "webapp, worker" in f.message


async def test_containers_stopped_at_different_times_are_not_called_a_shutdown(checkout: Path) -> None:
    stack = samples.stock_stack(workdir=str(checkout))
    stopped_at(
        stack,
        [
            "2026-12-17T10:00:00Z",
            "2026-12-17T18:58:55Z",
            "2026-12-17T18:58:59Z",
            "2026-12-17T18:58:58Z",
            "2026-12-17T18:58:56Z",
        ],
    )
    d, _ = doctor_for(checkout, stack)
    assert "together" not in finding(await d.run(), "state", "info").message


async def test_a_partly_running_stack_is_a_problem_with_the_failed_service_s_last_lines(checkout: Path) -> None:
    stack = samples.stock_stack(workdir=str(checkout))
    stack[1]["State"].update(Status="exited", Running=False, ExitCode=1)  # the worker
    d, _ = doctor_for(checkout, stack)
    f = finding(await d.run(), "state", "problem")
    assert "worker (exit 1)" in f.message and "Traceback: boom" in f.message


async def test_webodm_not_answering_while_all_run_is_a_problem(checkout: Path) -> None:
    d, _ = doctor_for(checkout, samples.stock_stack(workdir=str(checkout)), http=Http({}))
    assert "does not answer" in finding(await d.run(), "state", "problem").message


async def test_a_cpu_node_on_a_gpu_host_is_a_warning_with_the_last_fallback_reason(checkout: Path) -> None:
    (checkout / "logs").mkdir()
    (checkout / "logs" / "gpu-mode").write_text("cpu-fallback ldconfig was killed\n")
    d, _ = doctor_for(checkout, samples.stock_stack(workdir=str(checkout), gpu=False))
    f = finding(await d.run(), "gpu", "warning")
    assert "ldconfig was killed" in f.message and "restart" in f.fix


async def test_a_cpu_node_set_on_purpose_is_ok(checkout: Path) -> None:
    d, _ = doctor_for(checkout, samples.stock_stack(workdir=str(checkout), gpu=False), gpu="cpu")
    assert finding(await d.run(), "gpu").level == "ok"


async def test_a_gpu_node_whose_gpu_does_not_answer_is_a_problem(checkout: Path) -> None:
    d, r = doctor_for(checkout, samples.stock_stack(workdir=str(checkout)))
    r.on("docker", "exec", "node-odx-1-id", returncode=1, stderr="Failed to initialize NVML")
    assert finding(await d.run(), "gpu", "problem")


async def test_another_stack_holding_webodm_s_fixed_names_is_a_problem(checkout: Path) -> None:
    ours = samples.stock_stack(workdir=str(checkout), state="exited")
    for c in ours:
        c["Name"] = "/old-" + c["Name"].lstrip("/")
    stranger = samples.stock_stack("other", "/elsewhere")
    d, r = doctor_for(checkout, [*ours, *stranger])
    r.on("docker", "ps", "-aq", "--filter", "name=^webapp$", stdout="webapp-id\n")
    assert "webapp (project other)" in finding(await d.run(), "names", "problem").message


async def test_another_container_on_the_port_is_a_problem(checkout: Path) -> None:
    d, r = doctor_for(
        checkout,
        [
            *samples.stock_stack(workdir=str(checkout), state="exited"),
            samples.container("proxy", "web", "nginx", "nginx", workdir="/x"),
        ],
    )
    r.on("docker", "ps", "-aq", "--filter", "publish=8000", stdout="proxy-id\n")
    assert "published by container proxy" in finding(await d.run(), "port", "problem").message


async def test_settings_that_no_longer_match_the_containers_are_a_warning(checkout: Path) -> None:
    d, _ = doctor_for(checkout, samples.stock_stack(workdir=str(checkout)), media_dir="/old/media")
    f = finding(await d.run(), "settings", "warning")
    assert "media_dir is /old/media in the settings but /data/media" in f.message


async def test_a_plugin_needing_a_newer_webodm_is_a_problem(checkout: Path, tmp_path: Path) -> None:
    media = tmp_path / "media"
    for pid, need in (("ok_one", "4.0.0"), ("too_new", "4.2.0")):
        (media / "plugins" / pid).mkdir(parents=True)
        (media / "plugins" / pid / "manifest.json").write_text(f'{{"version": "1.0", "webodmMinVersion": "{need}"}}')
    d, _ = doctor_for(checkout, samples.stock_stack(workdir=str(checkout)), media_dir=str(media))
    f = finding(await d.run(), "plugins", "problem")
    assert "too_new 1.0 (needs WebODM 4.2.0)" in f.message and "ok_one" not in f.message


async def test_backups_missing_old_or_without_the_secret_key_are_reported(checkout: Path, tmp_path: Path) -> None:
    backups = tmp_path / "backups"
    d, _ = doctor_for(checkout, samples.stock_stack(workdir=str(checkout)), backup_dir=str(backups))
    assert finding(await d.run(), "backups", "warning").message.startswith("no database backup")
    backups.mkdir()
    dump = backups / "webodm-20260101-000000-abc.dump"
    dump.write_text("x")
    old = time.time() - 40.5 * 86400  # half a day of margin: Windows rounds file times
    os.utime(dump, (old, old))
    (checkout / ".secret_key").write_text("k")
    d, _ = doctor_for(checkout, samples.stock_stack(workdir=str(checkout)), backup_dir=str(backups))
    findings = await d.run()
    assert "40 day(s) old" in finding(findings, "backups", "info").message
    assert ".secret_key" in finding(findings, "backups", "warning").message


async def test_a_nearly_full_disk_is_a_warning(checkout: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(doctor.shutil, "disk_usage", lambda p: doctor.shutil._ntuple_diskusage(100, 95, 5))  # type: ignore[attr-defined]
    d, _ = doctor_for(checkout, samples.stock_stack(workdir=str(checkout)), media_dir=str(tmp_path))
    assert "(5%)" in finding(await d.run(), "disk", "warning").message


async def test_docker_down_is_the_one_problem_reported(checkout: Path) -> None:
    d, r = doctor_for(checkout, [])
    r.on("docker", "info", "--format", "{{.ServerVersion}}", returncode=1, stderr="Cannot connect")
    findings = await d.run()
    assert finding(findings, "docker", "problem").message == "Cannot connect"
    assert {f.check for f in findings} <= {"docker", "disk"}


async def test_a_splat_node_off_webodm_s_network_is_a_problem(checkout: Path, tmp_path: Path) -> None:
    folder, node = splat_setup(tmp_path)
    node["NetworkSettings"]["Networks"] = {"splatnode_default": {}}
    http = Http({**UP, "http://127.0.0.1:3100/info": (200, '{"running": null}')})
    d, _ = doctor_for(checkout, [*samples.stock_stack(workdir=str(checkout)), node], http=http, splat_dir=folder)
    assert "not on WebODM's network webodm_default" in finding(await d.run(), "splatnode", "problem").message


async def test_changed_files_in_the_checkout_are_a_warning(checkout: Path) -> None:
    d, r = doctor_for(checkout, samples.stock_stack(workdir=str(checkout)))
    r.on("git", "-C", str(checkout), "status", stdout=" M docker-compose.yml\n")
    assert "docker-compose.yml" in finding(await d.run(), "checkout", "warning").message


async def test_doctor_runs_nothing_that_changes_the_install(checkout: Path) -> None:
    d, r = doctor_for(checkout, samples.stock_stack(workdir=str(checkout)))
    await d.run()
    read_only = {
        ("docker", "info"),
        ("docker", "ps"),
        ("docker", "inspect"),
        ("docker", "exec"),
        ("docker", "logs"),
        ("git", "-C"),
        ("nvidia-smi", "-L"),
    }
    assert {c[:2] for c in r.calls} <= read_only
    execs = [c for c in r.calls if c[:2] == ("docker", "exec")]
    assert all(c[3] in ("nvidia-smi", "python") for c in execs)


@pytest.mark.parametrize(
    ("a", "b", "newer"),
    [("4.2.0", "4.1.2", True), ("v4.1.10", "4.1.9", True), ("4.1", "4.1.0", False), ("4.1.2-rc1", "4.1.2", False)],
)
def test_versions_compare_by_number(a: str, b: str, newer: bool) -> None:
    assert version_gt(a, b) is newer


async def test_a_stop_in_the_action_log_is_named_instead_of_a_shutdown(checkout: Path) -> None:
    logs = checkout / "logs"  # the log folder make() gives the install
    logs.mkdir()
    (logs / "wo.log").write_text(
        "2026-12-17T12:30:00-0600 stop mode=gpu result=ok\n2026-12-17T12:59:00-0600 stop mode=gpu result=ok\n"
    )
    stack = samples.stock_stack(workdir=str(checkout))
    stopped_at(stack, ["2026-12-17T18:58:55Z"] * 5, [137, 137, 0, 0, 0])
    d, _ = doctor_for(checkout, stack)
    assert "stopped together at 2026-12-17 18:58 UTC, by wo.sh stop" in finding(await d.run(), "state", "info").message


async def test_a_stop_logged_long_after_the_containers_ended_is_still_a_shutdown(
    checkout: Path, tmp_path: Path
) -> None:
    logs = checkout / "logs"  # the log folder make() gives the install
    logs.mkdir()
    (logs / "geoctl.log").write_text("2026-12-17T19:30:00+00:00 stop mode=gpu result=ok\n")
    stack = samples.stock_stack(workdir=str(checkout))
    stopped_at(stack, ["2026-12-17T18:58:55Z"] * 5)
    d, _ = doctor_for(checkout, stack)
    assert "Docker or the machine was shut down" in finding(await d.run(), "state", "info").message


async def test_another_action_logged_as_the_containers_ended_is_not_taken_for_a_stop(checkout: Path) -> None:
    logs = checkout / "logs"
    logs.mkdir(exist_ok=True)
    (logs / "geoctl.log").write_text("2026-12-17T18:59:10+00:00 backup result=ok file=x.dump\n")
    stack = samples.stock_stack(workdir=str(checkout))
    stopped_at(stack, ["2026-12-17T18:58:55Z"] * 5)
    d, _ = doctor_for(checkout, stack)
    assert "Docker or the machine was shut down" in finding(await d.run(), "state", "info").message


async def test_a_checkout_s_plugins_in_a_volume_are_left_unchecked_while_webodm_is_stopped(checkout: Path) -> None:
    d, _ = doctor_for(checkout, samples.stock_stack(workdir=str(checkout), state="exited"), media_dir="appmedia")
    assert "geoctl start first" in finding(await d.run(), "plugins", "info").message
