import hashlib
import io
import json
import zipfile
from pathlib import Path
from typing import Any

import pytest

from geoctl import net
from geoctl.backends import docker
from geoctl.backends.docker_upgrade import PLUGIN_INDEX, PLUGIN_PY, SPLATME_RELEASES, Upgrader
from geoctl.output import GeoctlError, Refused
from geoctl.runner import Completed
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
