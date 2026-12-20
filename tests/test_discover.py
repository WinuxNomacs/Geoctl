from geoctl import discover
from tests import samples
from tests.fakes import FakeRunner

PS = ("docker", "ps", "-aq", "--filter", "label=com.docker.compose.project")


def runner_with(containers: list[dict[str, object]], *, reg: str = "", tasks: str = "") -> FakeRunner:
    names = " ".join(str(c["Name"]).lstrip("/") for c in containers)
    r = FakeRunner()
    r.on(*PS, stdout=names)
    r.on("docker", "inspect", stdout=samples.as_json(containers))
    if reg:
        r.on("reg.exe", returncode=1)
        r.on("reg.exe", "query", discover.UNINSTALL_KEYS[1], stdout=reg)
        r.on("tasklist.exe", stdout=tasks)
    else:
        r.on("reg.exe", returncode=127)
    return r


async def test_a_stock_stack_is_found_with_its_folders_port_and_gpu_node() -> None:
    found, warnings = await discover.discover(runner_with(samples.stock_stack()))
    assert warnings == []
    [stack] = found
    assert (stack.kind, stack.id, stack.location, stack.state) == ("docker", "webodm", "/srv/webodm", "running")
    assert stack.details["port"] == 8000 and stack.details["gpu"] is True
    assert (stack.details["media_dir"], stack.details["db_dir"]) == ("/data/media", "/data/db")
    assert stack.details["stock_names"] is True and stack.notes == []


async def test_a_stack_with_renamed_containers_is_noted_as_changed() -> None:
    found, _ = await discover.discover(runner_with(samples.stock_stack("dev", prefix="wp-", gpu=False, port="8007")))
    [stack] = found
    assert stack.details["stock_names"] is False and stack.details["gpu"] is False and stack.details["port"] == 8007
    assert "wp-webapp" in stack.notes[0]


async def test_stopped_and_partly_running_stacks_say_so() -> None:
    stack = samples.stock_stack(state="exited")
    found, _ = await discover.discover(runner_with(stack))
    assert found[0].state == "stopped"
    stack[0]["State"]["Status"] = "running"
    found, _ = await discover.discover(runner_with(stack))
    assert found[0].state == "partly running"


async def test_other_compose_projects_are_not_taken_for_webodm() -> None:
    other = [
        samples.container("web", "shop", "webapp", "nginx:latest"),
        samples.container("db", "shop", "db", "postgres:18"),
    ]
    found, _ = await discover.discover(runner_with(other))
    assert found == []


async def test_a_splat_node_is_found_with_the_networks_it_joined() -> None:
    found, _ = await discover.discover(runner_with([*samples.stock_stack(), samples.splatnode()]))
    node = next(f for f in found if f.kind == "splatnode")
    assert node.location == "/srv/splatnode" and node.details["port"] == 3100
    assert "webodm_default" in node.details["networks"]


async def test_docker_missing_or_down_is_a_warning_not_an_error() -> None:
    r = FakeRunner().on("docker", returncode=127).on("reg.exe", returncode=127)
    found, warnings = await discover.discover(r)
    assert found == [] and "not installed" in warnings[0]
    r = (
        FakeRunner()
        .on("docker", returncode=1, stderr="Cannot connect to the Docker daemon")
        .on("reg.exe", returncode=127)
    )
    found, warnings = await discover.discover(r)
    assert found == [] and "Cannot connect" in warnings[0]


async def test_no_compose_containers_runs_no_inspect() -> None:
    r = FakeRunner().on(*PS, stdout="\n").on("reg.exe", returncode=127)
    assert await discover.discover(r) == ([], [])
    assert not r.ran("docker", "inspect")


async def test_the_native_windows_install_is_found_in_the_registry_with_its_state() -> None:
    r = runner_with([], reg=samples.REG_NATIVE, tasks='"WebODM.exe","1234","Console","1","300,000 K"\r\n')
    r.on(*PS, stdout="")
    found, _ = await discover.discover(r)
    [native] = found
    assert (native.kind, native.id, native.state) == ("windows-native", "C:\\WebODM", "running")
    assert native.details["version"] == "4.1.0"
    assert native.details["data_dir"] == "C:\\WebODM\\resources\\app\\data"


async def test_a_native_install_whose_app_is_closed_is_stopped() -> None:
    r = runner_with([], reg=samples.REG_NATIVE, tasks="INFO: No tasks are running which match the specified criteria.")
    r.on(*PS, stdout="")
    found, _ = await discover.discover(r)
    assert found[0].state == "stopped"


def test_registry_entries_without_a_folder_are_left_out() -> None:
    assert [f.id for f in discover.native_from_reg(samples.REG_NATIVE)] == ["C:\\WebODM"]
