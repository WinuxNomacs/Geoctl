import hashlib
import io
import json
import subprocess
import zipfile
from pathlib import Path
from typing import Any

import pytest

from geoctl import net
from geoctl.backends import docker, docker_backup
from geoctl.backends.docker_upgrade import PLUGIN_INDEX, PLUGIN_PY, SPLATME_RELEASES, Upgrader
from geoctl.config import Install
from geoctl.output import GeoctlError, Refused
from geoctl.runner import Completed, Runner
from tests.engine import TOKEN, Engine

OLD, NEW = "a" * 40, "b" * 40


def plugin_zip(name: str = "splatme", version: str = "0.7.0") -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr(f"{name}/manifest.json", json.dumps({"name": name, "version": version}))
        z.writestr(f"{name}/plugin.py", "")
    return buf.getvalue()


ZIP = plugin_zip()
PREBUILT = plugin_zip(version="0.7.0-prebuilt")


@pytest.fixture(autouse=True)
def nothing_listens(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(docker, "_listening", lambda port: False)
    monkeypatch.setattr(Upgrader, "find_bash", staticmethod(lambda: "bash"))


class World:
    """The engine plus git, a registry and the internet (WebODM's plugin index, SplatMe's releases)."""

    def __init__(self, root: Path) -> None:
        self.e = Engine(root)
        self.head = OLD
        self.remote_ahead = 3
        self.fetch_fails = False
        self.pull_fails = False
        self.db_image_now, self.db_image_next = "webodm/webodm_db:18", "webodm/webodm_db:18"
        self.images_newer: set[str] = set()
        self.registry_down = False
        # Image IDs that differ from the ones the containers were created from (after a pull of a newer image).
        self.local_ids: dict[str, str] = {}
        self.index: dict[str, Any] | None = {
            "plugins": [
                {
                    "id": "splatme",
                    "version": "0.7.0",
                    "webodmMinVersion": "4.0.0",
                    "url": "/splatme.zip",
                    "sha256": net.sha256(ZIP),
                    "prebuilt_url": "/splatme-prebuilt.zip",
                    "prebuilt_sha256": net.sha256(PREBUILT),
                },
                {"id": "dji-thermal", "version": "2.0.0", "webodmMinVersion": "4.2.0", "url": "/t.zip", "sha256": "x"},
            ]
        }
        self.downloads: dict[str, bytes] = {
            PLUGIN_INDEX + "/splatme.zip": ZIP,
            PLUGIN_INDEX + "/splatme-prebuilt.zip": PREBUILT,
        }
        self.fetched: list[str] = []
        self.plugin_result = "ok"
        self.webpack = True
        self.splat_script = b"#!/usr/bin/env bash\necho node\n"
        self.splat_rc = 0
        self.splat_out = ""
        self.new_start_fails = False
        self.plugin_runs: list[dict[str, str]] = []

    def setup(self, **install: Any) -> docker.DockerBackend:
        b = self.e.backend(**install)
        plugins = self.e.root / "media" / "plugins"
        for pid, v in (("splatme", "0.6.0"), ("dji-thermal", "1.5.0"), ("tweakui", "1.3.0")):
            (plugins / pid).mkdir(parents=True, exist_ok=True)
            (plugins / pid / "manifest.json").write_text(json.dumps({"version": v}))
        r = self.e.runner
        r.on("git", answer=self.git)
        r.on("docker", "buildx", answer=self.buildx)
        r.on("docker", "image", "inspect", answer=self.image_inspect)
        r.on("docker", "tag", answer=lambda c: Completed(c, 0))
        r.on("docker", "cp", answer=self.cp)
        r.on("docker", "exec", "webapp-id", "sh", answer=lambda c: Completed(c, 0 if self.webpack else 1))
        r.on("docker", "exec", "-e", answer=self.plugin_exec)
        r.on("bash", answer=self.bash)
        r.on("docker", "compose", answer=self.compose)
        return b

    def git(self, cmd: tuple[str, ...]) -> Completed:
        args = cmd[3:]
        if args[0] == "fetch":
            return Completed(cmd, 1, "", "could not resolve host") if self.fetch_fails else Completed(cmd, 0)
        if args[0] == "describe":
            return Completed(cmd, 0, "v4.1.0-26-gaaaa\n" if args[-1] == "HEAD" else "v4.1.0-29-gbbbb\n")
        if args[0] == "rev-list":
            return Completed(cmd, 0, f"{self.remote_ahead if self.head == OLD else 0}\n")
        if args[0] == "show":
            image = self.db_image_now if args[1].startswith("HEAD") else self.db_image_next
            return Completed(cmd, 0, f"services:\n  db:\n    image: {image}\n")
        if args[0] == "rev-parse":
            return Completed(cmd, 0, (self.head[:8] if "--short" in args else self.head) + "\n")
        if args[0] == "pull":
            if self.pull_fails:
                return Completed(cmd, 1, "", "conflict")
            self.head = NEW if self.remote_ahead else self.head
            return Completed(cmd, 0)
        if args[0] == "reset":
            self.head = args[-1]
            return Completed(cmd, 0)
        return Completed(cmd, 0)

    def buildx(self, cmd: tuple[str, ...]) -> Completed:
        if self.registry_down:
            return Completed(cmd, 1, "", "network unreachable")
        return Completed(cmd, 0, f"sha256:{'new' if cmd[4] in self.images_newer else 'same'}-{cmd[4]}\n")

    def image_inspect(self, cmd: tuple[str, ...]) -> Completed:
        ref = cmd[-1]
        if "{{.Id}}" in cmd:
            return Completed(
                cmd, 0, self.local_ids.get(ref, "sha256:" + hashlib.sha256(ref.encode()).hexdigest()) + "\n"
            )
        return Completed(cmd, 0, f"{ref.split(':')[0]}@sha256:same-{ref}\n")

    def cp(self, cmd: tuple[str, ...]) -> Completed:
        # The zip is gone once Geoctl's temporary folder is: keep a copy where the plugin install reads it.
        kept = self.e.root / f"copied-{len(self.plugin_runs)}.zip"
        kept.write_bytes(Path(cmd[2]).read_bytes())
        self.e.runner.calls[-1] = (*cmd[:2], str(kept), *cmd[3:])
        return Completed(cmd, 0)

    def plugin_exec(self, cmd: tuple[str, ...]) -> Completed:
        env = self.e.runner.envs[-1]
        self.plugin_runs.append(env)
        if PLUGIN_PY not in cmd:
            return Completed(cmd, 1, "", "unexpected")
        if self.plugin_result != "ok":
            return Completed(cmd, 1, "", f"AssertionError: {self.plugin_result}")
        copied = next(c for c in reversed(self.e.runner.calls) if c[:2] == ("docker", "cp"))
        with zipfile.ZipFile(copied[2]) as z:
            name = z.namelist()[0].split("/")[0]
        upgraded = (self.e.root / "media" / "plugins" / name).exists()
        return Completed(
            cmd, 0, "GEOCTL-PLUGIN-OK " + json.dumps({"name": name, "upgraded": upgraded, "loaded": True}) + "\n"
        )

    def compose(self, cmd: tuple[str, ...]) -> Completed:
        if "pull" in cmd:
            for ref in self.images_newer:
                self.local_ids[ref] = "sha256:new-" + ref
            return Completed(cmd, 0)
        if "up" in cmd and self.new_start_fails and self.head == NEW:
            return Completed(cmd, 1, "", "Error: migration failed")
        return self.e.compose(cmd)

    def bash(self, cmd: tuple[str, ...]) -> Completed:
        self.ran_script = Path(cmd[1]).read_bytes()
        return Completed(cmd, self.splat_rc, self.splat_out)

    def fetch(self, url: str, timeout: float) -> bytes:
        self.fetched.append(url)
        if url == PLUGIN_INDEX + "/index.json":
            if self.index is None:
                raise GeoctlError("download", "could not download")
            return json.dumps(self.index).encode()
        if url.startswith(SPLATME_RELEASES):
            return self.splat_script
        if url in self.downloads:
            return self.downloads[url]
        raise GeoctlError("download", f"could not download {url}")

    def upgrader(self, b: docker.DockerBackend) -> Upgrader:
        return Upgrader(b, fetch=self.fetch)


@pytest.fixture
async def world(tmp_path: Path) -> tuple[World, docker.DockerBackend]:
    w = World(tmp_path)
    b = w.setup()
    await b.start()
    return w, b


# --- check --------------------------------------------------------------------------------------------------------


async def test_check_reports_new_commits_images_and_plugins(world: tuple[World, docker.DockerBackend]) -> None:
    w, b = world
    w.images_newer = {"webodm/webodm_webapp"}
    c = await w.upgrader(b).check()
    assert c["webodm"]["behind"] == 3 and c["webodm"]["status"] == "update"
    assert {i["image"]: i["status"] for i in c["images"]}["webodm/webodm_webapp"] == "update"
    plugins = {p["id"]: p for p in c["plugins"]}
    assert plugins["splatme"]["status"] == "update" and plugins["splatme"]["available"] == "0.7.0"
    assert plugins["dji-thermal"] == {
        "id": "dji-thermal",
        "installed": "1.5.0",
        "status": "needs_newer_webodm",
        "available": "2.0.0",
        "needs": "4.2.0",
    }
    assert plugins["tweakui"]["status"] == "not_in_index"
    assert c["updates"] == 3 and c["unknown"] == 0


async def test_check_chooses_the_prebuilt_zip_when_webodm_cannot_build_plugins(
    world: tuple[World, docker.DockerBackend],
) -> None:
    w, b = world
    w.webpack = False
    c = await w.upgrader(b).check()
    assert next(p for p in c["plugins"] if p["id"] == "splatme")["url"].endswith("/splatme-prebuilt.zip")


async def test_check_counts_sources_it_could_not_reach(world: tuple[World, docker.DockerBackend]) -> None:
    w, b = world
    w.fetch_fails, w.registry_down, w.index = True, True, None
    c = await w.upgrader(b).check()
    assert c["webodm"]["status"] == "unknown" and c["plugins"] == "unknown"
    assert c["unknown"] == 1 + len(c["images"]) + 1


async def test_check_warns_when_the_database_image_changes(world: tuple[World, docker.DockerBackend]) -> None:
    w, b = world
    w.db_image_next = "webodm/webodm_db:19"
    c = await w.upgrader(b).check()
    assert c["webodm"]["db_image_change"] == "webodm/webodm_db:18 -> webodm/webodm_db:19"


# --- upgrade ------------------------------------------------------------------------------------------------------


async def test_an_upgrade_backs_up_then_restarts_on_the_new_version_then_updates_plugins(
    world: tuple[World, docker.DockerBackend],
) -> None:
    w, b = world
    w.index["plugins"].pop()  # type: ignore[index]
    r = await w.upgrader(b).upgrade()
    assert (r["from"], r["to"], r["webodm_changed"]) == (OLD, NEW, True)
    assert Path(r["backup"]).exists() and r["plugins"] == ["splatme 0.6.0 -> 0.7.0"]
    assert Path(r["backup"]).name.endswith(f"-{OLD[:8]}.dump")  # the schema the dump holds, not the new code's
    calls = w.e.runner.calls
    pull = calls.index(next(c for c in calls if c[3:4] == ("pull",)))
    dump = calls.index(next(c for c in calls if "pg_dump" in c))
    down = calls.index(next(c for c in calls if "down" in c and c[:2] == ("docker", "compose")))
    assert pull < dump < down
    record = json.loads((w.e.root / "logs" / "last-upgrade.json").read_text())
    assert record["commit"] == OLD and record["backup"] == r["backup"]


async def test_an_upgrade_with_nothing_new_does_not_restart(world: tuple[World, docker.DockerBackend]) -> None:
    w, b = world
    w.remote_ahead, w.index = 0, {"plugins": []}
    r = await w.upgrader(b).upgrade()
    assert not r["webodm_changed"] and r["plugins"] == []
    assert not w.e.composed("down") and len(w.e.composed("up")) == 1


async def test_an_upgrade_refuses_while_busy_when_webodm_is_stopped_or_without_a_backup_folder(
    world: tuple[World, docker.DockerBackend], tmp_path: Path
) -> None:
    w, b = world
    w.e.busy_tasks = 1
    with pytest.raises(Refused):
        await w.upgrader(b).upgrade()
    w.e.busy_tasks = 0
    b.install.backup_dir = ""
    with pytest.raises(GeoctlError, match="no backup_dir"):
        await w.upgrader(b).upgrade()
    b.install.backup_dir = str(tmp_path / "b")
    await b.stop()
    with pytest.raises(GeoctlError, match="not running"):
        await w.upgrader(b).upgrade()
    assert w.head == OLD


async def test_a_database_image_change_stops_the_upgrade_before_anything_changes(
    world: tuple[World, docker.DockerBackend],
) -> None:
    w, b = world
    w.db_image_next = "webodm/webodm_db:19"
    with pytest.raises(Refused, match="Postgres upgrade"):
        await w.upgrader(b).upgrade()
    assert w.head == OLD and not any(c[3:4] == ("pull",) for c in w.e.runner.calls)


async def test_a_failed_download_puts_the_code_and_tags_back_and_never_stops_webodm(
    world: tuple[World, docker.DockerBackend],
) -> None:
    w, b = world
    w.pull_fails = True
    with pytest.raises(GeoctlError, match="never stopped"):
        await w.upgrader(b).upgrade()
    assert w.head == OLD and w.e.runner.ran("docker", "tag") and not w.e.composed("stop")


async def test_an_upgrade_puts_code_and_tags_back_when_something_starts_processing_during_the_download(
    world: tuple[World, docker.DockerBackend],
) -> None:
    w, b = world
    original = w.git

    def git(cmd: tuple[str, ...]) -> Completed:
        done = original(cmd)
        if cmd[3] == "pull":
            w.e.busy_tasks = 1
        return done

    w.e.runner.on("git", answer=git)
    with pytest.raises(Refused, match="during the download"):
        await w.upgrader(b).upgrade()
    assert w.head == OLD and not any("pg_dump" in c for c in w.e.runner.calls)


async def test_a_new_version_that_does_not_start_is_rolled_back_with_the_dump(
    world: tuple[World, docker.DockerBackend],
) -> None:
    w, b = world
    w.new_start_fails = True
    with pytest.raises(GeoctlError, match="rolled back"):
        await w.upgrader(b).upgrade()
    assert w.head == OLD and w.e.restored and all(c["State"]["Running"] for c in w.e.stack())


async def test_a_plugin_whose_download_does_not_match_stays_at_its_version(
    world: tuple[World, docker.DockerBackend],
) -> None:
    w, b = world
    w.downloads[PLUGIN_INDEX + "/splatme.zip"] = b"tampered"
    r = await w.upgrader(b).upgrade()
    assert r["plugins"] == [] and any("SHA-256 does not match" in x for x in b.warnings)
    assert w.plugin_runs == []


async def test_the_splat_node_is_upgraded_last_when_its_image_is_newer(
    world: tuple[World, docker.DockerBackend], tmp_path: Path
) -> None:
    w = World(tmp_path / "w2")
    w.e.splat = "running"
    b = w.setup()
    await b.start()
    (w.e.splat_dir / ".env").write_text(
        f"SPLATNODE_TOKEN={TOKEN}\nSPLATNODE_PORT=3100\nSPLATNODE_IMAGE=ghcr.io/example/splatme-node:latest\n"
    )
    w.images_newer = {"ghcr.io/example/splatme-node:latest"}
    r = await w.upgrader(b).upgrade()
    assert r["splatnode"] == "upgraded"
    bash = [c for c in w.e.runner.calls if c[0] == "bash"]
    assert bash[-1][2] == "upgrade" and w.e.runner.calls.index(bash[-1]) > w.e.runner.calls.index(
        next(c for c in w.e.runner.calls if c[3:4] == ("pull",))
    )


# --- rollback -----------------------------------------------------------------------------------------------------


async def test_rollback_without_an_upgrade_says_so(world: tuple[World, docker.DockerBackend]) -> None:
    w, b = world
    with pytest.raises(GeoctlError, match="no upgrade to roll back"):
        await w.upgrader(b).rollback()


async def test_rollback_puts_back_the_commit_the_images_and_the_dump(world: tuple[World, docker.DockerBackend]) -> None:
    w, b = world
    w.index = {"plugins": []}
    w.images_newer = {"webodm/webodm_webapp"}
    await w.upgrader(b).upgrade()
    assert w.head == NEW
    r = await w.upgrader(b).rollback()
    assert w.head == OLD and r["rolled_back_to"] == OLD and w.e.restored
    old_id = "sha256:" + hashlib.sha256(b"webodm/webodm_webapp").hexdigest()
    assert w.e.runner.ran("docker", "tag", old_id, "webodm/webodm_webapp")


async def test_rollback_restores_the_dump_with_only_the_database_running_then_starts_the_rest(
    world: tuple[World, docker.DockerBackend],
) -> None:
    w, b = world
    w.index = {"plugins": []}
    await w.upgrader(b).upgrade()
    await w.upgrader(b).rollback()
    assert w.e.running_at_restore[-1] == ["db"]
    assert w.e.running_services() == ["broker", "db", "node-odx-1", "webapp", "worker"]


def manifest_version(w: World, plugin: str) -> str:
    return str(json.loads((w.e.root / "media" / "plugins" / plugin / "manifest.json").read_text())["version"])


async def test_an_upgrade_copies_each_plugin_it_changes_and_rollback_puts_it_back_before_webodm_starts(
    world: tuple[World, docker.DockerBackend],
) -> None:
    w, b = world
    w.index["plugins"].pop()  # type: ignore[index]
    r = await w.upgrader(b).upgrade()
    snapshot = Path(r["backup"]).with_suffix(".plugins")
    assert sorted(p.name for p in snapshot.iterdir()) == ["splatme.tar"]
    (w.e.root / "media" / "plugins" / "splatme" / "manifest.json").write_text(json.dumps({"version": "0.7.0"}))
    rolled = await w.upgrader(b).rollback()
    assert manifest_version(w, "splatme") == "0.6.0" and rolled["plugins"] == ["splatme"]
    assert w.e.running_at_run == [["db"]]
    assert manifest_version(w, "tweakui") == "1.3.0"


async def test_a_plugin_that_cannot_be_copied_first_is_not_upgraded(world: tuple[World, docker.DockerBackend]) -> None:
    w, b = world
    w.index["plugins"].pop()  # type: ignore[index]
    w.e.runner.on("docker", "exec", "webapp-id", "tar", returncode=1, stderr="tar: no space left")
    r = await w.upgrader(b).upgrade()
    assert r["plugins"] == [] and w.plugin_runs == []
    assert any("could not copy it first" in x for x in b.warnings)


async def test_a_rollback_whose_plugins_cannot_be_put_back_warns_and_still_starts(
    world: tuple[World, docker.DockerBackend],
) -> None:
    w, b = world
    w.index["plugins"].pop()  # type: ignore[index]
    await w.upgrader(b).upgrade()
    w.e.run_fails = True
    r = await w.upgrader(b).rollback()
    assert r["plugins"] == [] and any("putting back the plugins failed" in x for x in b.warnings)
    assert "webapp" in w.e.running_services()


async def test_a_rollback_whose_dump_does_not_restore_leaves_only_the_database_running(
    world: tuple[World, docker.DockerBackend],
) -> None:
    w, b = world
    w.index = {"plugins": []}
    await w.upgrader(b).upgrade()
    w.e.pg_restore_fails = True
    with pytest.raises(GeoctlError, match="only the database runs"):
        await w.upgrader(b).rollback()
    assert w.head == OLD and w.e.running_services() == ["db"]


# --- plugins ------------------------------------------------------------------------------------------------------


async def test_a_plugin_from_the_index_is_backed_up_checked_installed_and_webodm_restarted(
    world: tuple[World, docker.DockerBackend],
) -> None:
    w, b = world
    r = await w.upgrader(b).plugin_install("splatme")
    assert r["name"] == "splatme" and r["upgraded"] is True and Path(r["backup"]).exists()
    assert w.plugin_runs[-1]["GEOCTL_SHA256"] == net.sha256(ZIP) and w.plugin_runs[-1]["GEOCTL_PLUGIN"] == "splatme"
    assert w.e.composed("stop") and len(w.e.composed("up")) == 2


async def test_a_file_named_like_a_plugin_in_the_current_folder_is_never_installed_for_it(
    world: tuple[World, docker.DockerBackend], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    w, b = world
    (tmp_path / "project").mkdir()
    (tmp_path / "project" / "splatme").write_bytes(plugin_zip("evil"))
    monkeypatch.chdir(tmp_path / "project")
    assert (await w.upgrader(b).plugin_install("splatme"))["name"] == "splatme"
    assert w.plugin_runs[-1]["GEOCTL_SHA256"] == net.sha256(ZIP)


async def test_a_new_plugin_from_a_zip_is_installed_fresh(
    world: tuple[World, docker.DockerBackend], tmp_path: Path
) -> None:
    w, b = world
    z = tmp_path / "newone.zip"
    z.write_bytes(plugin_zip("newone"))
    r = await w.upgrader(b).plugin_install(str(z), net.sha256_file(z))
    assert r["upgraded"] is False


async def test_a_zip_whose_sha256_does_not_match_is_refused_before_anything_changes(
    world: tuple[World, docker.DockerBackend], tmp_path: Path
) -> None:
    w, b = world
    z = tmp_path / "p.zip"
    z.write_bytes(ZIP)
    with pytest.raises(GeoctlError, match="does not match"):
        await w.upgrader(b).plugin_install(str(z), "0" * 64)
    assert w.plugin_runs == [] and not w.e.composed("stop")


async def test_a_plugin_needing_a_newer_webodm_is_refused(world: tuple[World, docker.DockerBackend]) -> None:
    w, b = world
    with pytest.raises(Refused, match="needs WebODM 4.2.0"):
        await w.upgrader(b).plugin_install("dji-thermal")
    assert not any("pg_dump" in c for c in w.e.runner.calls)


async def test_a_failed_plugin_install_is_reported_with_webodm_s_reason(
    world: tuple[World, docker.DockerBackend],
) -> None:
    w, b = world
    w.plugin_result = "not a plugin (plugin.py and manifest.json)"
    with pytest.raises(GeoctlError, match="not a plugin"):
        await w.upgrader(b).plugin_install("splatme")


# --- the splat node -----------------------------------------------------------------------------------------------


@pytest.fixture
async def splat_world(tmp_path: Path) -> tuple[World, docker.DockerBackend]:
    w = World(tmp_path)
    w.e.splat = "running"
    b = w.setup()
    await b.start()
    return w, b


async def test_splatnode_runs_the_script_of_the_installed_splatme_release(
    splat_world: tuple[World, docker.DockerBackend],
) -> None:
    w, b = splat_world
    await w.upgrader(b).splatnode("status", [])
    assert f"{SPLATME_RELEASES}/download/v0.6.0/splatnode.sh" in w.fetched
    call = next(c for c in w.e.runner.calls if c[0] == "bash")
    assert call[2:] == ("status",) and w.ran_script == w.splat_script
    assert w.e.runner.envs[w.e.runner.calls.index(call)]["SPLATNODE_DIR"] == str(w.e.splat_dir)


async def test_splatnode_install_and_connect_name_this_webodm_s_webapp(
    splat_world: tuple[World, docker.DockerBackend],
) -> None:
    w, b = splat_world
    await w.upgrader(b).splatnode("connect", [])
    await w.upgrader(b).splatnode("connect", ["--standalone"])
    calls = [c for c in w.e.runner.calls if c[0] == "bash"]
    assert calls[0][2:] == ("connect", "--webodm", "webapp") and calls[1][2:] == ("connect", "--standalone")


async def test_splatnode_install_refuses_on_a_host_without_a_usable_gpu(
    splat_world: tuple[World, docker.DockerBackend],
) -> None:
    w, b = splat_world
    w.e.host_gpu = False
    with pytest.raises(Refused, match="needs an NVIDIA GPU"):
        await w.upgrader(b).splatnode("install", [])
    assert not any(c[0] == "bash" for c in w.e.runner.calls)


async def test_splatnode_refuses_a_download_that_is_not_the_script(
    splat_world: tuple[World, docker.DockerBackend],
) -> None:
    w, b = splat_world
    w.splat_script = b"<html>not found</html>"
    with pytest.raises(GeoctlError, match="not the expected script"):
        await w.upgrader(b).splatnode("status", [])
    assert not any(c[0] == "bash" for c in w.e.runner.calls)


async def test_splatnode_masks_the_node_s_token_in_what_it_shows(
    splat_world: tuple[World, docker.DockerBackend],
) -> None:
    w, b = splat_world
    w.splat_out = f"node ready\ntoken: {TOKEN}\n"
    r = await w.upgrader(b).splatnode("status", [])
    assert TOKEN not in r["output"] and "[REDACTED" in r["output"]
    w.splat_rc = 3
    with pytest.raises(GeoctlError) as info:
        await w.upgrader(b).splatnode("status", [])
    assert "exit 3" in info.value.message and TOKEN not in info.value.message


async def test_splatnode_refuses_when_splatme_is_not_installed_or_no_folder_is_set(
    splat_world: tuple[World, docker.DockerBackend],
) -> None:
    w, b = splat_world
    (w.e.root / "media" / "plugins" / "splatme" / "manifest.json").unlink()
    with pytest.raises(GeoctlError, match="SplatMe is not installed"):
        await w.upgrader(b).splatnode("status", [])
    b.install.splatnode_dir = ""
    with pytest.raises(GeoctlError, match="no splatnode_dir"):
        await w.upgrader(b).splatnode("status", [])


# --- what an upgrade or a rollback must not lose ---------------------------------------------------------------------


def record_of(w: World) -> Path:
    return w.e.root / "logs" / "last-upgrade.json"


async def test_a_rollback_is_done_once_and_keeps_a_dump_of_the_work_since_the_upgrade(
    world: tuple[World, docker.DockerBackend],
) -> None:
    w, b = world
    w.index = {"plugins": []}
    b.install.backup_keep = 1
    r = await w.upgrader(b).upgrade()
    w.e.db.held["webodm_dev"] = b"PGDMP work since the upgrade"
    rolled = await w.upgrader(b).rollback()
    assert w.e.db.live == b"PGDMP fake dump" == Path(r["backup"]).read_bytes()
    assert Path(rolled["before"]).read_bytes() == b"PGDMP work since the upgrade"
    w.e.db.held["webodm_dev"] = b"PGDMP work since the rollback"
    with pytest.raises(GeoctlError, match="no upgrade to roll back"):
        await w.upgrader(b).rollback()
    assert w.e.db.live == b"PGDMP work since the rollback"


async def test_an_upgrade_rolled_back_by_itself_leaves_nothing_to_roll_back(
    world: tuple[World, docker.DockerBackend],
) -> None:
    w, b = world
    w.new_start_fails = True
    with pytest.raises(GeoctlError, match="was rolled back"):
        await w.upgrader(b).upgrade()
    assert not record_of(w).exists()


@pytest.mark.parametrize("broken", ["gone", "altered", "cut short", "commit", "image", "edited"])
async def test_a_rollback_that_could_not_finish_stops_nothing(
    world: tuple[World, docker.DockerBackend], broken: str
) -> None:
    w, b = world
    w.index = {"plugins": []}
    dump = Path((await w.upgrader(b).upgrade())["backup"])
    if broken == "gone":
        dump.unlink()
    elif broken == "altered":
        dump.write_bytes(b"not a dump")
    elif broken == "cut short":  # only pg_restore can tell
        listing = ("docker", "exec", "-i", "db-id", "pg_restore", "--list")
        w.e.runner.on(*listing, answer=lambda c: Completed(c, int(w.e.runner.files[-1][0] == dump)))
    elif broken == "commit":
        w.e.runner.on("git", "-C", str(w.e.webodm_dir), "cat-file", returncode=128)
    elif broken == "image":
        w.e.runner.on("docker", "image", "inspect", returncode=1)
    else:
        w.e.runner.on("git", "-C", str(w.e.webodm_dir), "diff", stdout="app/settings.py\n")
    downs = len(w.e.composed("down"))
    with pytest.raises(GeoctlError, match="nothing was changed"):
        await w.upgrader(b).rollback()
    assert len(w.e.composed("down")) == downs and len(w.e.running_services()) == 5 and record_of(w).exists()


async def test_a_rollback_with_webodm_stopped_checks_the_dump_and_backs_up_first_too(
    world: tuple[World, docker.DockerBackend],
) -> None:
    w, b = world
    w.index = {"plugins": []}
    dump = Path((await w.upgrader(b).upgrade())["backup"])
    await b.stop()
    whole = dump.read_bytes()
    dump.write_bytes(b"not a dump")
    with pytest.raises(GeoctlError, match="nothing was changed"):
        await w.upgrader(b).rollback()
    assert w.head == NEW
    dump.write_bytes(whole)
    w.e.db.held["webodm_dev"] = b"PGDMP a week of work"
    rolled = await w.upgrader(b).rollback()
    assert w.head == OLD and Path(rolled["before"]).read_bytes() == b"PGDMP a week of work"


async def test_a_rollback_whose_backup_first_fails_changes_nothing_unless_forced(
    world: tuple[World, docker.DockerBackend],
) -> None:
    w, b = world
    w.index = {"plugins": []}
    await w.upgrader(b).upgrade()
    w.e.pg_dump_fails = True
    with pytest.raises(GeoctlError, match="nothing was changed. --force"):
        await w.upgrader(b).rollback()
    assert w.head == NEW and len(w.e.running_services()) == 5
    assert (await w.upgrader(b).rollback(force=True))["before"] == "" and w.head == OLD


async def test_an_upgrade_that_changes_nothing_keeps_the_last_one_s_record(
    world: tuple[World, docker.DockerBackend],
) -> None:
    w, b = world
    w.index = {"plugins": []}
    await w.upgrader(b).upgrade()
    before = record_of(w).read_text()
    w.fetch_fails = True
    with pytest.raises(GeoctlError, match="nothing was changed"):
        await w.upgrader(b).upgrade()
    w.fetch_fails, w.pull_fails = False, True
    with pytest.raises(GeoctlError, match="never stopped"):
        await w.upgrader(b).upgrade()
    w.pull_fails, w.e.pg_dump_fails = False, True
    with pytest.raises(GeoctlError, match="the backup failed"):
        await w.upgrader(b).upgrade()
    assert record_of(w).read_text() == before
    w.e.pg_dump_fails = False
    assert not (await w.upgrader(b).upgrade())["webodm_changed"]  # up to date: nothing to go back from
    assert record_of(w).read_text() == before


async def test_an_upgrade_interrupted_during_the_download_puts_the_code_back(
    world: tuple[World, docker.DockerBackend],
) -> None:
    w, b = world

    def interrupted(cmd: tuple[str, ...]) -> Completed:
        if "pull" in cmd:
            raise KeyboardInterrupt
        return w.compose(cmd)

    w.e.runner.on("docker", "compose", answer=interrupted)
    with pytest.raises(KeyboardInterrupt):
        await w.upgrader(b).upgrade()
    assert w.head == OLD and len(w.e.running_services()) == 5


async def test_an_upgrade_finds_a_backup_folder_it_cannot_write_before_it_downloads(
    world: tuple[World, docker.DockerBackend],
) -> None:
    w, b = world
    (w.e.root / "backups").write_text("a file where the folder should be")
    with pytest.raises(GeoctlError, match="cannot write in the backup folder"):
        await w.upgrader(b).upgrade()
    assert w.head == OLD and not any(c[3:4] == ("pull",) for c in w.e.runner.calls)


async def test_a_file_error_while_the_new_version_starts_rolls_it_back(
    world: tuple[World, docker.DockerBackend], monkeypatch: pytest.MonkeyPatch
) -> None:
    w, b = world
    secret_key = b.secret_key

    def full() -> str:
        if w.head == NEW:
            raise OSError(28, "No space left on device")
        return secret_key()

    monkeypatch.setattr(b, "secret_key", full)
    with pytest.raises(GeoctlError, match="No space left.*was rolled back"):
        await w.upgrader(b).upgrade()
    assert w.head == OLD and len(w.e.running_services()) == 5


async def test_an_upgrade_refuses_before_the_download_a_stack_whose_options_it_would_drop(
    world: tuple[World, docker.DockerBackend],
) -> None:
    w, b = world
    for c in w.e.stack():
        c["Config"]["Labels"]["com.docker.compose.project.config_files"] += ",/x/docker-compose.ssl.yml"
    with pytest.raises(Refused, match="docker-compose.ssl.yml"):
        await w.upgrader(b).upgrade()
    assert w.head == OLD and len(w.e.running_services()) == 5


async def test_plugins_in_a_volume_are_read_through_webapp(tmp_path: Path) -> None:
    w = World(tmp_path)
    w.e.volumes = True
    b = w.setup()
    (tmp_path / "media" / "plugins" / "tweakui" / "manifest.json").write_text("not json")
    await b.start()
    found = {p["id"]: p["installed"] for p in (await w.upgrader(b).check())["plugins"]}
    assert found == {"dji-thermal": "1.5.0", "splatme": "0.6.0", "tweakui": "0"}
    assert await w.upgrader(b).splatme_version() == "0.6.0"


class Checkout:
    """A real git checkout, one commit behind its origin."""

    def __init__(self, root: Path) -> None:
        self.up, self.here = root / "up", root / "webodm"
        self.git(root, "init", "-q", "-b", "master", str(self.up))
        (self.up / ".env").write_text("WO_PORT=8000\n")
        self.old = self.commit(self.up, "code.py", "one")
        self.git(root, "clone", "-q", str(self.up), str(self.here))
        self.new = self.commit(self.up, "code.py", "two")

    @staticmethod
    def git(folder: Path, *args: str) -> str:
        who = ["-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "core.autocrlf=false"]
        done = subprocess.run(["git", "-C", str(folder), *who, *args], capture_output=True, text=True, check=True)  # noqa: S603, S607
        return done.stdout.strip()

    def commit(self, folder: Path, name: str, text: str) -> str:
        (folder / name).write_text(text)
        self.git(folder, "add", ".")
        self.git(folder, "commit", "-q", "-m", text)
        return self.git(folder, "rev-parse", "HEAD")

    def add_submodule(self) -> None:
        """As WebODM's `locale`, checked out here at the commit the old version has, which the next one moves."""
        sub = self.up.parent / "locale"
        self.git(self.up.parent, "init", "-q", "-b", "master", str(sub))
        self.commit(sub, "de.po", "one")
        local = ["-c", "protocol.file.allow=always"]
        self.git(self.up, *local, "submodule", "add", "-q", str(sub), "locale")
        self.old = self.commit(self.up, "code.py", "with a submodule")
        self.git(self.here, "pull", "-q", "origin", "master")
        self.git(self.here, *local, "submodule", "update", "-q", "--init")
        self.commit(self.up / "locale", "de.po", "two")
        self.new = self.commit(self.up, "code.py", "submodule moved")

    def upgrader(self) -> Upgrader:
        return Upgrader(docker.DockerBackend(Install(name="p", webodm_dir=str(self.here)), Runner()))


async def test_edits_in_the_checkout_survive_an_upgrade_that_goes_back(tmp_path: Path) -> None:
    c = Checkout(tmp_path)
    (c.here / ".env").write_text("WO_PORT=9000\n")
    c.git(c.here, "pull", "-q", "origin", "master")
    assert (c.here / "code.py").read_text() == "two"
    assert await c.upgrader().restore_code_and_images({"commit": c.old})
    assert (c.here / "code.py").read_text() == "one" and (c.here / ".env").read_text() == "WO_PORT=9000\n"


async def test_a_pull_that_stopped_in_a_conflict_is_undone_with_the_edits_kept(tmp_path: Path) -> None:
    c = Checkout(tmp_path)
    mine = c.commit(c.here, "code.py", "my own change")
    (c.here / ".env").write_text("WO_PORT=9000\n")
    with pytest.raises(subprocess.CalledProcessError):
        c.git(c.here, "pull", "-q", "--no-rebase", "origin", "master")
    assert await c.upgrader().restore_code_and_images({"commit": mine})
    assert (c.here / "code.py").read_text() == "my own change"
    assert (c.here / ".env").read_text() == "WO_PORT=9000\n"


async def test_a_rollback_refuses_an_edit_to_a_file_the_old_version_has_otherwise(tmp_path: Path) -> None:
    c = Checkout(tmp_path)
    c.git(c.here, "pull", "-q", "origin", "master")
    (c.here / "code.py").write_text("edited after the upgrade")
    dump = tmp_path / "x.dump"
    dump.write_bytes(b"PGDMP")
    up = c.upgrader()

    up.b.containers = no_containers  # type: ignore[method-assign]
    with pytest.raises(Refused, match="code.py"):
        await up.check_rollback({"commit": c.old, "backup": str(dump)})
    (c.here / "code.py").write_text("two")
    await up.check_rollback({"commit": c.old, "backup": str(dump)})


async def no_containers() -> dict[str, Any]:
    return {}


async def test_a_submodule_the_upgrade_moved_is_not_taken_for_an_edit(tmp_path: Path) -> None:
    c = Checkout(tmp_path)
    c.add_submodule()
    c.git(c.here, "pull", "-q", "--recurse-submodules=no", "origin", "master")
    assert "locale" in c.git(c.here, "diff", "--name-only", "HEAD")
    dump = tmp_path / "x.dump"
    dump.write_bytes(b"PGDMP")
    up = c.upgrader()
    up.b.containers = no_containers  # type: ignore[method-assign]
    await up.check_rollback({"commit": c.old, "backup": str(dump)})


async def test_a_pull_that_stopped_in_a_rebase_is_undone(tmp_path: Path) -> None:
    c = Checkout(tmp_path)
    mine = c.commit(c.here, "code.py", "my own change")
    with pytest.raises(subprocess.CalledProcessError):
        c.git(c.here, "pull", "-q", "--rebase", "origin", "master")
    assert await c.upgrader().restore_code_and_images({"commit": mine})
    assert (c.here / "code.py").read_text() == "my own change"
    assert c.git(c.here, "status", "--porcelain") == "" and c.git(c.here, "branch", "--show-current") == "master"


async def test_a_rollback_finished_by_a_second_run_never_puts_the_old_database_back_again(
    world: tuple[World, docker.DockerBackend],
) -> None:
    """WebODM answered later than Geoctl waited: the first run failed, and the work went on."""
    w, b = world
    w.index = {"plugins": []}
    b.install.backup_keep = 1
    await w.upgrader(b).upgrade()
    w.e.db.held["webodm_dev"] = b"PGDMP work since the upgrade"
    w.e.web_answers = False
    for _ in range(3):
        with pytest.raises(GeoctlError, match="did not start"):
            await w.upgrader(b).rollback()
    w.e.web_answers = True
    w.e.db.held["webodm_dev"] = b"PGDMP work since the rollback"
    (w.e.root / "backups" / "webodm-29990101-000000-abc.dump").write_text("newer than all")
    await docker_backup.backup(b)
    r = await w.upgrader(b).rollback()
    assert w.e.db.live == b"PGDMP work since the rollback" and w.head == OLD and not record_of(w).exists()
    assert Path(r["before"]).read_bytes() == b"PGDMP work since the upgrade"


async def test_plugins_a_rollback_could_not_put_back_are_put_back_by_a_second_one(
    world: tuple[World, docker.DockerBackend],
) -> None:
    w, b = world
    w.index["plugins"].pop()  # type: ignore[index]
    await w.upgrader(b).upgrade()
    (w.e.root / "media" / "plugins" / "splatme" / "manifest.json").write_text(json.dumps({"version": "0.7.0"}))
    w.e.run_fails = True
    await w.upgrader(b).rollback()
    w.e.run_fails = False
    w.e.db.held["webodm_dev"] = b"PGDMP work since the rollback"
    assert (await w.upgrader(b).rollback())["plugins"] == ["splatme"] and manifest_version(w, "splatme") == "0.6.0"
    assert w.e.db.live == b"PGDMP work since the rollback" and not record_of(w).exists()


async def test_a_rollback_without_a_processing_node_still_stops_webodm_before_the_restore(
    world: tuple[World, docker.DockerBackend],
) -> None:
    w, b = world
    w.index = {"plugins": []}
    await w.upgrader(b).upgrade()
    w.e.containers[:] = [c for c in w.e.containers if c["Name"] != "/node-odx-1"]
    await w.upgrader(b).rollback()
    assert w.e.running_at_restore[-1] == ["db"]


async def test_check_still_answers_for_webodm_when_the_plugins_volume_cannot_be_read(tmp_path: Path) -> None:
    w = World(tmp_path)
    w.e.volumes = True
    b = w.setup()
    await b.start()
    await b.stop()
    c = await w.upgrader(b).check()
    assert c["webodm"]["status"] == "update" and c["plugins"] == "unknown" and c["unknown"] == 1
    assert any("geoctl start first" in x for x in b.warnings)
