import io
import json
import sys
from pathlib import Path

import pytest

from geoctl import config, discover
from geoctl.cli import main
from tests import samples
from tests.test_discover import PS, runner_with


def run(runner: object, *argv: str) -> tuple[int, dict[str, object]]:
    out = io.StringIO()
    code = main([*argv, "--json"], runner=runner, out=out, err=io.StringIO())  # type: ignore[arg-type]
    return code, json.loads(out.getvalue())


@pytest.fixture
def cfg_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "state"))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))  # macOS has no variable for it: its folder is under the home
    return tmp_path / "config.toml"


def test_adopting_a_stack_writes_its_settings_from_what_was_found(cfg_path: Path) -> None:
    r = runner_with([*samples.stock_stack(), samples.splatnode()])
    code, doc = run(r, "adopt", "webodm", "--name", "prod", "--backup-dir", "/b", "--config", str(cfg_path))
    assert code == 0, doc
    install = config.load(cfg_path).installs["prod"]
    assert (install.webodm_dir, install.media_dir, install.db_dir) == ("/srv/webodm", "/data/media", "/data/db")
    assert (install.port, install.gpu, install.splatnode_dir, install.backup_dir) == (
        8000,
        "auto",
        "/srv/splatnode",
        str(Path("/b").resolve()),  # on Windows, with its drive
    )
    state = cfg_path.parent / ("home/Library/Application Support" if sys.platform == "darwin" else "state")
    assert Path(install.log_dir) == state / "geoctl" / "prod" / "logs"


def test_adopting_changes_nothing_but_the_settings(cfg_path: Path) -> None:
    r = runner_with(samples.stock_stack())
    run(r, "adopt", "/srv/webodm", "--config", str(cfg_path))
    assert {c[:2] for c in r.calls} == {("docker", "ps"), ("docker", "inspect"), ("reg.exe", "query")}


def test_a_splat_node_on_another_network_is_not_taken_for_the_stacks(cfg_path: Path) -> None:
    r = runner_with([*samples.stock_stack(), samples.splatnode(network="other_default")])
    run(r, "adopt", "webodm", "--config", str(cfg_path))
    assert config.load(cfg_path).installs["webodm"].splatnode_dir == ""


def test_an_install_already_managed_or_a_taken_name_is_refused(cfg_path: Path) -> None:
    r = runner_with(samples.stock_stack())
    assert run(r, "adopt", "webodm", "--config", str(cfg_path))[0] == 0
    code, doc = run(r, "adopt", "webodm", "--name", "again", "--config", str(cfg_path))
    assert code == 1 and doc["error"]["code"] == "already_managed"  # type: ignore[index]
    r2 = runner_with(samples.stock_stack("other", "/srv/other"))
    code, doc = run(r2, "adopt", "other", "--name", "webodm", "--config", str(cfg_path))
    assert code == 1 and doc["error"]["code"] == "name_taken"  # type: ignore[index]


def test_an_unknown_install_names_those_found(cfg_path: Path) -> None:
    code, doc = run(runner_with(samples.stock_stack()), "adopt", "nope", "--config", str(cfg_path))
    assert code == 1 and "found: webodm" in doc["error"]["message"]  # type: ignore[index]


def test_the_native_install_is_adopted_on_windows_with_its_data_folders(
    cfg_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(discover, "HOST_PLATFORM", "win32")
    r = runner_with([], reg=samples.REG_NATIVE, tasks="")
    r.on(*PS, stdout="")
    code, doc = run(r, "adopt", "C:\\WebODM", "--config", str(cfg_path))
    assert code == 0, doc
    install = config.load(cfg_path).installs["webodm"]
    assert install.kind == "windows-native" and install.port == 29800
    assert install.media_dir == "C:\\WebODM\\resources\\app\\data\\media"


def test_the_native_install_seen_from_wsl_is_listed_but_not_adopted(cfg_path: Path) -> None:
    r = runner_with([], reg=samples.REG_NATIVE, tasks="")
    r.on(*PS, stdout="")
    code, doc = run(r, "discover", "--config", str(cfg_path))
    [native] = doc["data"]["installs"]  # type: ignore[index]
    assert "Geoctl run on Windows" in native["notes"][0]
    code, doc = run(r, "adopt", "C:\\WebODM", "--config", str(cfg_path))
    assert code == 3 and not cfg_path.exists()


def test_discover_shows_which_installs_are_managed(cfg_path: Path) -> None:
    r = runner_with(samples.stock_stack())
    run(r, "adopt", "webodm", "--name", "prod", "--config", str(cfg_path))
    code, doc = run(r, "discover", "--config", str(cfg_path))
    assert code == 0 and doc["data"]["installs"][0]["managed_as"] == "prod"  # type: ignore[index]


def in_volumes(stack: list[dict[str, object]]) -> list[dict[str, object]]:
    for c in stack:
        for m in c["Mounts"]:  # type: ignore[attr-defined]
            name = "webodm_appmedia" if "media" in m["Destination"] else "webodm_dbdata"
            m.update(Type="volume", Name=name, Source=f"/var/lib/docker/volumes/{name}/_data")
    return stack


def test_a_stock_stack_with_its_data_in_volumes_is_adopted_with_the_volumes_names(cfg_path: Path) -> None:
    """Their folders are Docker's own (root's): given to Compose as folders, WebODM would not start again."""
    code, doc = run(runner_with(in_volumes(samples.stock_stack())), "adopt", "webodm", "--config", str(cfg_path))
    assert code == 0, doc
    install = config.load(cfg_path).installs["webodm"]
    assert (install.media_dir, install.db_dir) == ("appmedia", "dbdata")


def test_a_stack_run_with_options_geoctl_would_drop_is_not_adopted(cfg_path: Path) -> None:
    stack = samples.stock_stack()
    for c in stack:
        c["Config"]["Labels"]["com.docker.compose.project.config_files"] += ",/srv/webodm/docker-compose.ssl.yml"
    code, doc = run(runner_with(stack), "adopt", "webodm", "--config", str(cfg_path))
    assert code == 3 and "docker-compose.ssl.yml" in doc["error"]["message"]  # type: ignore[index]
    assert not cfg_path.exists()


def test_folders_given_to_adopt_are_kept_in_full(cfg_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(cfg_path.parent)
    r = runner_with(samples.stock_stack())
    code, doc = run(r, "adopt", "webodm", "--backup-dir", "b", "--log-dir", "../l", "--config", str(cfg_path))
    assert code == 0, doc
    install = config.load(cfg_path).installs["webodm"]
    here = cfg_path.parent.resolve()
    assert (Path(install.backup_dir), Path(install.log_dir)) == (here / "b", here.parent / "l")
