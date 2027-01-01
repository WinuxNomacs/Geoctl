"""Keeping a Docker install current: `check` (what is newer), `upgrade` (WebODM, then its plugins, then the splat node,
with a backup first and a rollback when the new version does not start), `rollback`, plugin installs and the splat node.

WebODM's code follows upstream's `master` with `git pull origin master`, and its images are pulled, as upstream's
`webodm.sh update` does. A plugin is installed the way WebODM's own Install Plugins page does it (app/admin.py
plugin_upload), in the webapp container's Django shell.
"""

from __future__ import annotations

import json
import re
import shutil
import sys
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any

from geoctl import net
from geoctl.backends import database, docker_backup
from geoctl.backends.docker import PLUGINS_IN_WEBAPP, SERVICES, DockerBackend
from geoctl.backends.docker_backup import RECORD
from geoctl.output import GeoctlError, Refused
from geoctl.runner import Completed

PLUGIN_INDEX = "https://plugins.webodm.org"
SPLATME_RELEASES = "https://github.com/WinuxNomacs/webodm-splatme/releases"
GIT_TIMEOUT = 300
REGISTRY_TIMEOUT = 60
DOWNLOAD_TIMEOUT = 600
SNAPSHOTS_IN_RUN = "/geoctl-plugins"
PLUGIN_ID = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]*$")

# Puts back the plugin folders of a snapshot (one <id>.tar each, made by tar -C plugins -cf - <id>), each extracted
# beside the plugins folder first and moved in once whole. Run in a one-off webapp container, before WebODM starts.
RESTORE_PLUGINS_PY = """import os, shutil, sys, tarfile, tempfile
src, dest = sys.argv[1], sys.argv[2]
for tar in sorted(n for n in os.listdir(src) if n.endswith(".tar")):
    pid = tar[:-4]
    with tarfile.open(os.path.join(src, tar)) as t:
        names = t.getnames()
        assert names and all(n == pid or n.startswith(pid + "/") for n in names), "unexpected paths in " + tar
        tmp = tempfile.mkdtemp(".geoctl", dir=dest)
        try:
            t.extractall(tmp, filter="data")
            target = os.path.join(dest, pid)
            if os.path.exists(target):
                shutil.rmtree(target)
            shutil.move(os.path.join(tmp, pid), target)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
    print("GEOCTL-PLUGIN-RESTORED " + pid)"""

# WebODM's own steps for a plugin upload with upgrade=1 (app/admin.py plugin_upload): the zip's one folder is the
# plugin; an installed one is moved aside and put back if the move fails. Prints the plugin's name when done.
PLUGIN_PY = """import hashlib, json, os, shutil, tempfile, zipfile
from django.conf import settings
from app.plugins.functions import valid_plugin, get_plugins_persistent_path, clear_plugins_cache, init_plugins
from app.plugins.functions import get_plugins
zp = os.environ["GEOCTL_PLUGIN_ZIP"]
try:
    assert hashlib.sha256(open(zp, "rb").read()).hexdigest() == os.environ["GEOCTL_SHA256"], "checksum"
    ex = tempfile.mkdtemp("plugin", dir=settings.MEDIA_TMP)
    try:
        with zipfile.ZipFile(zp) as z:
            z.extractall(ex)
        folders = os.listdir(ex)
        assert len(folders) == 1, "the zip should hold one folder, not %s" % folders
        name = folders[0]
        want = os.environ.get("GEOCTL_PLUGIN", "")
        assert not want or name == want, "the zip holds %s, not %s" % (name, want)
        src = os.path.join(ex, name)
        assert valid_plugin(src), "not a plugin (plugin.py and manifest.json)"
        dest = get_plugins_persistent_path(name)
        old = None
        if os.path.exists(dest):
            old = tempfile.mkdtemp("plugin_old", dir=settings.MEDIA_TMP)
            shutil.move(dest, old)
        try:
            shutil.move(src, get_plugins_persistent_path())
        except Exception:
            if old is not None:
                if os.path.exists(dest):
                    shutil.rmtree(dest)
                shutil.move(os.path.join(old, name), get_plugins_persistent_path())
            raise
        if old is not None:
            shutil.rmtree(old, ignore_errors=True)
    finally:
        shutil.rmtree(ex, ignore_errors=True)
    clear_plugins_cache()
    init_plugins()
    loaded = name in [p.get_name() for p in get_plugins()]
    print("GEOCTL-PLUGIN-OK " + json.dumps({"name": name, "upgraded": old is not None, "loaded": loaded}))
finally:
    os.remove(zp)"""


def plugin_result(done: Completed) -> dict[str, Any]:
    """What PLUGIN_PY did. WebODM only logs that it skips a plugin it cannot load, so `problem` says why it did."""
    m = re.search(r"^GEOCTL-PLUGIN-OK (\{.*\})\r?$", done.stdout, re.M)
    if not m:
        why = (done.stderr.strip().splitlines() or ["the install failed"])[-1]
        raise GeoctlError("plugin_install", f"the plugin install failed: {why}")
    info: dict[str, Any] = json.loads(m.group(1))
    info["problem"] = ""
    if not info["loaded"]:
        said = re.search(rf"Failed to instantiate plugin {re.escape(info['name'])}: (.+)", done.stderr)
        info["problem"] = f"WebODM cannot load it: {said.group(1).strip() if said else 'see its log'}"
    return info


def _version_gt(a: str, b: str) -> bool:
    from geoctl.doctor import version_gt

    return version_gt(a, b)


def plugin_entry(index: dict[str, Any], plugin_id: str, can_build: bool) -> dict[str, str] | None:
    """The index's entry: version, min version, zip URL and SHA-256 (the source zip when WebODM can build plugins,
    the prebuilt one otherwise, as Install Plugins chooses)."""
    for p in index.get("plugins", []):
        if p.get("id") == plugin_id:
            url, sha = ("url", "sha256") if can_build else ("prebuilt_url", "prebuilt_sha256")
            link = str(p.get(url) or p.get("url") or "")
            return {
                "version": str(p.get("version", "")),
                "min": str(p.get("webodmMinVersion", "") or ""),
                "url": PLUGIN_INDEX + link if link.startswith("/") else link,
                "sha256": str(p.get(sha) or p.get("sha256") or ""),
            }
    return None


class Upgrader:
    def __init__(self, backend: DockerBackend, fetch: net.Fetch = net.fetch) -> None:
        self.b = backend
        self.i = backend.install
        self.fetch = fetch

    async def git(self, *args: str, timeout: float = GIT_TIMEOUT) -> Completed:
        return await self.b.runner.run(["git", "-C", self.i.webodm_dir, *args], timeout=timeout)

    # --- check ----------------------------------------------------------------------------------------------------

    async def db_image_at(self, rev: str) -> str:
        done = await self.git("show", f"{rev}:docker-compose.yml")
        m = re.search(r"^\s*image:\s*(webodm/webodm_db\S*)", done.stdout, re.M) if done.ok else None
        return m.group(1) if m else ""

    async def check_webodm(self) -> dict[str, Any]:
        fetched = await self.git("fetch", "-q", "origin", "master")
        if not fetched.ok:
            return {
                "status": "unknown",
                "detail": "git fetch failed" + (f": {fetched.stderr.strip()}" if fetched.stderr.strip() else ""),
            }
        head = (await self.git("describe", "--tags", "--always", "HEAD")).stdout.strip()
        master = (await self.git("describe", "--tags", "--always", "origin/master")).stdout.strip()
        behind_out = (await self.git("rev-list", "--count", "HEAD..origin/master")).stdout.strip()
        behind = int(behind_out) if behind_out.isdigit() else 0
        result: dict[str, Any] = {
            "status": "update" if behind else "up_to_date",
            "head": head,
            "master": master,
            "behind": behind,
            "version": self.b.version(),
        }
        now, nxt = await self.db_image_at("HEAD"), await self.db_image_at("origin/master")
        if nxt and now != nxt:
            result["db_image_change"] = f"{now} -> {nxt}"
        return result

    async def registry_digest(self, ref: str) -> str:
        done = await self.b.docker(
            "buildx", "imagetools", "inspect", ref, "--format", "{{.Manifest.Digest}}", timeout=REGISTRY_TIMEOUT
        )
        return done.stdout.strip() if done.ok else ""

    async def has_digest(self, ref: str, digest: str) -> bool:
        done = await self.b.docker("image", "inspect", "-f", '{{join .RepoDigests " "}}', ref)
        return done.ok and any(d.endswith("@" + digest) for d in done.stdout.split())

    async def check_image(self, ref: str) -> str:
        digest = await self.registry_digest(ref)
        if not digest:
            return "unknown"
        return "up_to_date" if await self.has_digest(ref, digest) else "update"

    async def check_images(self, containers: dict[str, dict[str, Any]]) -> list[dict[str, str]]:
        seen, items = set(), []
        for service in SERVICES:
            c = containers.get(service)
            if not c:
                continue
            ref = c["Config"]["Image"]
            if ref in seen:
                continue
            seen.add(ref)
            items.append({"image": ref, "status": await self.check_image(ref)})
        return items

    async def can_build_plugins(self, containers: dict[str, dict[str, Any]]) -> bool:
        webapp = containers.get("webapp")
        if not webapp or not self.b.running(webapp):
            return True
        return (await self.b.docker("exec", webapp["Id"], "sh", "-c", "command -v webpack")).ok

    async def plugin_index(self) -> dict[str, Any] | None:
        try:
            doc = json.loads(await net.fetch_async(PLUGIN_INDEX + "/index.json", 60, self.fetch))
        except (GeoctlError, json.JSONDecodeError):
            return None
        return doc if isinstance(doc, dict) and "plugins" in doc else None

    async def check_plugins(self, containers: dict[str, dict[str, Any]]) -> list[dict[str, Any]] | None:
        index = await self.plugin_index()
        if index is None:
            return None
        can_build = await self.can_build_plugins(containers)
        version = self.b.version()
        items = []
        try:
            manifests = await self.b.plugin_manifests()
        except GeoctlError as e:
            self.b.note(f"the plugins were not checked: {e.message}")
            return None
        for pid, manifest in manifests.items():
            have = str((manifest or {}).get("version", "0"))
            entry = plugin_entry(index, pid, can_build)
            item: dict[str, Any] = {"id": pid, "installed": have}
            if entry is None:
                item["status"] = "not_in_index"
            elif not _version_gt(entry["version"], have):
                item["status"] = "up_to_date"
            elif entry["min"] and _version_gt(entry["min"], version):
                item.update(status="needs_newer_webodm", available=entry["version"], needs=entry["min"])
            else:
                item.update(status="update", available=entry["version"], url=entry["url"], sha256=entry["sha256"])
            items.append(item)
        return items

    def splat_image(self) -> str:
        env = (Path(self.i.splatnode_dir) / ".env") if self.i.splatnode_dir else None
        if env is None or not env.exists():
            return ""
        for line in env.read_text(encoding="utf-8").splitlines():
            if line.startswith("SPLATNODE_IMAGE="):
                return line.partition("=")[2].strip()
        return ""

    async def check(self) -> dict[str, Any]:
        self.b.require_checkout()
        await self.b.require_docker()
        containers = await self.b.containers()
        result: dict[str, Any] = {"webodm": await self.check_webodm(), "images": await self.check_images(containers)}
        plugins = await self.check_plugins(containers)
        result["plugins"] = plugins if plugins is not None else "unknown"
        ref = self.splat_image()
        if ref:
            result["splatnode"] = {"image": ref, "status": await self.check_image(ref)}
        statuses = [
            result["webodm"]["status"],
            *(i["status"] for i in result["images"]),
            *(p["status"] for p in plugins or []),
            result.get("splatnode", {}).get("status", ""),
        ]
        result["updates"] = statuses.count("update")
        result["unknown"] = statuses.count("unknown") + (plugins is None)
        return result

    # --- upgrade and rollback ---------------------------------------------------------------------------------------

    @property
    def record_path(self) -> Path:
        return Path(self.i.log_dir) / RECORD

    def read_record(self) -> dict[str, Any]:
        try:
            record: dict[str, Any] = json.loads(self.record_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            raise GeoctlError("no_upgrade", f"no upgrade to roll back ({self.record_path})") from None
        return record

    def write_record(self, record: dict[str, Any]) -> None:
        database.write_whole(self.record_path, json.dumps(record, indent=2))

    async def restore_code_and_images(self, record: dict[str, Any]) -> bool:
        """The commit and the image tags of the record. Edits to files in the checkout that are not committed stay:
        `reset --keep` leaves them, or changes nothing when they are in the way."""
        for unfinished in ("merge", "rebase"):  # a pull that stopped half way; git says so when there is none
            await self.git(unfinished, "--abort")
        ok = (await self.git("reset", "-q", "--keep", record["commit"])).ok
        for image in record.get("images", []):
            ok = (await self.b.docker("tag", image["id"], image["ref"])).ok and ok
        return ok

    async def images_changed(self, record: dict[str, Any]) -> bool:
        for image in record.get("images", []):
            done = await self.b.docker("image", "inspect", "-f", "{{.Id}}", image["ref"])
            if done.stdout.strip() != image["id"]:
                return True
        return False

    async def liveupdate(self, mode: str) -> bool:
        """Upstream's `webodm.sh liveupdate`: the new code and images, while WebODM keeps running."""
        locale = Path(self.i.webodm_dir) / "locale"
        if locale.is_dir() and any(locale.iterdir()):
            await self.git("submodule", "sync")
        if not (await self.git("pull", "origin", "master")).ok:
            return False
        return (await self.b.compose(mode, "pull", timeout=3600)).ok

    async def snapshot_plugin(self, webapp: dict[str, Any], folder: Path, plugin_id: str) -> bool:
        """A copy of a plugin's folder, made in webapp (the folder belongs to root), before an upgrade changes it."""
        if not PLUGIN_ID.match(plugin_id):
            return False
        folder.mkdir(mode=0o700, exist_ok=True)
        part = folder / f"{plugin_id}.tar.partial"
        part.unlink(missing_ok=True)
        done = await self.b.runner.run(
            ["docker", "exec", webapp["Id"], "tar", "-C", PLUGINS_IN_WEBAPP, "-cf", "-", plugin_id],
            timeout=600,
            stdout_file=part,
        )
        if not done.ok or not part.exists() or part.stat().st_size == 0:
            part.unlink(missing_ok=True)
            return False
        part.replace(folder / f"{plugin_id}.tar")
        return True

    async def restore_plugins(self, mode: str, folder: Path) -> list[str]:
        """Puts back the snapshot's plugins in a one-off webapp container, while the server and workers are stopped."""
        done = await self.b.compose(
            mode,
            "run",
            "--rm",
            "--no-deps",
            "-v",
            f"{folder}:{SNAPSHOTS_IN_RUN}:ro",
            "--entrypoint",
            "python",
            "webapp",
            "-c",
            RESTORE_PLUGINS_PY,
            SNAPSHOTS_IN_RUN,
            PLUGINS_IN_WEBAPP,
            timeout=600,
        )
        restored = re.findall(r"^GEOCTL-PLUGIN-RESTORED (\S+)$", done.stdout, re.M)
        if not done.ok:
            why = (done.stderr.strip().splitlines() or ["failed"])[-1]
            raise GeoctlError("plugins", f"putting back the plugins failed ({why}); restored: {restored or 'none'}")
        return restored

    async def do_rollback(self, record: dict[str, Any]) -> dict[str, Any]:
        """The old code, images, database and plugins (`check_rollback` has looked at them), restored with only the
        database running, then a start: the old code never meets the upgraded schema."""
        b = self.b
        b.note(f"rolling back to commit {record['commit']} and the images before the upgrade")
        mode = str(record.get("mode")) if record.get("mode") in ("gpu", "cpu") else "cpu"
        containers = await b.containers()
        now = b.node_mode(containers)
        if containers and not (await b.compose(mode if now == "none" else now, "down", "--remove-orphans")).ok:
            b.note("docker compose down failed")
        dump = record.get("backup", "")
        if not await self.restore_code_and_images(record):
            raise GeoctlError(
                "rollback_failed",
                f"could not put back the commit or the image tags: see {self.record_path}; dump: {dump or 'none'}",
            )
        plugins_left = False
        result: dict[str, Any] = {"rolled_back_to": record["commit"], "dump": dump, "plugins": []}
        if dump and not record.get("database_back"):
            try:
                db = await b.start_db(mode)
                if not await docker_backup.readable(b, db, Path(dump)):
                    raise GeoctlError("unreadable", f"{dump} is not a readable dump")
                b.say(f"restoring the database from {dump}, before the server and workers start")
                why = await docker_backup.load_dump(b, db, Path(dump))
                if why:
                    raise GeoctlError("restore_failed", why)
            except GeoctlError as e:
                b.log_action(f"rollback result=failed step=restore commit={record['commit']}")
                raise GeoctlError(
                    "rollback_failed",
                    f"the old code and images are back, but the dump could not be restored ({e.message}); only the "
                    "database runs: geoctl rollback again finishes it",
                ) from None
            record["database_back"] = True  # from here on, a second run must not replace what is done since
            try:
                self.write_record(record)
            except OSError as e:
                b.note(f"could not write {self.record_path} ({e}): do not run this rollback again")
        if dump:
            snapshot = docker_backup.plugins_folder(Path(dump))
            if record.get("plugins_changed") and snapshot.is_dir():
                b.say(f"putting back the plugins the upgrade changed, from {snapshot}")
                try:
                    result["plugins"] = await self.restore_plugins(mode, snapshot)
                except GeoctlError as e:
                    plugins_left = True
                    b.note(f"{e.message}: they stay at their upgraded versions; geoctl rollback again tries once more")
        try:
            await b.start(force=True)
        except GeoctlError as e:
            b.log_action(f"rollback result=failed step=start commit={record['commit']}")
            raise GeoctlError(
                "rollback_failed", f"the old version and its database are back, but it did not start ({e.message})"
            ) from None
        try:
            if not plugins_left:
                self.record_path.unlink(missing_ok=True)  # done: there is nothing left to go back from
        except OSError as e:
            b.note(f"could not delete {self.record_path} ({e}): do not roll back again, it would undo newer work")
        b.log_action(f"rollback result=ok commit={record['commit']} plugins={len(result['plugins'])}")
        return result

    async def check_rollback(self, record: dict[str, Any]) -> None:
        """That everything a rollback puts back is there, before it stops anything."""
        b, commit = self.b, str(record.get("commit", ""))
        dump = Path(str(record.get("backup", "")))
        if not record.get("backup"):
            raise GeoctlError("no_upgrade", "the last upgrade stopped before it changed anything: nothing to roll back")
        if not record.get("database_back"):
            whole = database.looks_like_a_dump(dump)
            db = (await b.containers()).get("db")
            if not whole or (db is not None and b.running(db) and not await docker_backup.readable(b, db, dump)):
                raise GeoctlError("unreadable", f"{dump} is not a readable dump: nothing was changed")
        if not commit or not (await self.git("cat-file", "-e", commit + "^{commit}")).ok:
            raise GeoctlError("no_commit", f"the checkout has no commit {commit or '?'}: nothing was changed")
        for image in record.get("images", []):
            if not (await b.docker("image", "inspect", "-f", "{{.Id}}", image["id"])).ok:
                raise GeoctlError(
                    "no_image", f"the old image of {image['ref']} is gone from Docker (pruned?): nothing was changed"
                )
        edited = set((await self.git("diff", "--name-only", "--ignore-submodules", "HEAD")).stdout.split("\n"))
        differ = set((await self.git("diff", "--name-only", "HEAD", commit)).stdout.split("\n"))
        clash = sorted((edited & differ) - {""})
        if clash:
            raise Refused(
                "edited",
                f"files edited in {self.i.webodm_dir} are different in the old version: {', '.join(clash)}. Commit the "
                "edits or put them aside (git stash) first; nothing was changed",
            )

    async def rollback(self, force: bool = False) -> dict[str, Any]:
        b = self.b
        b.require_checkout()
        await b.require_docker()
        record = self.read_record()
        containers = await b.require_startable()
        await b.require_idle("rolling back", force)
        await self.check_rollback(record)
        if record.get("database_back"):
            b.say("the last rollback put the database back already: finishing the rest")
        else:

            async def back_up() -> dict[str, Any]:
                if b.running(containers.get("db")):
                    return await docker_backup.backup(b)
                now = b.node_mode(containers)
                mode = "cpu" if now == "none" else now
                try:
                    await b.start_db(mode)
                    return await docker_backup.backup(b)
                except GeoctlError:
                    await b.compose(mode, "stop")
                    raise

            record["before"] = await database.back_up_first(back_up, force, b.say, b.note)
            self.write_record(record)
        return {**await self.do_rollback(record), "before": record.get("before", "")}

    async def upgrade(self, force: bool = False) -> dict[str, Any]:
        b = self.b
        b.require_checkout()
        await b.require_docker()
        if not self.i.backup_dir:
            raise GeoctlError("no_backup_dir", f"install {self.i.name} has no backup_dir: a backup comes first")
        containers = await b.containers()
        if not b.running(containers.get("webapp")):
            raise GeoctlError("not_running", "WebODM is not running: geoctl start first")
        await b.require_startable()
        await b.require_idle("upgrading", force)
        database.require_writable(Path(self.i.backup_dir), "backup")
        database.require_writable(Path(self.i.log_dir), "log")
        mode = b.node_mode(containers)
        old = (await self.git("rev-parse", "HEAD")).stdout.strip()
        if not old:
            raise GeoctlError("git", "could not read the WebODM checkout's commit")
        record: dict[str, Any] = {
            "commit": old,
            "mode": mode,
            "started": datetime.now().astimezone().isoformat(timespec="seconds"),
            "images": [
                {"service": s, "ref": c["Config"]["Image"], "id": c["Image"]}
                for s, c in sorted(containers.items())
                if s in SERVICES
            ],
        }
        webodm = await self.check_webodm()
        if webodm["status"] == "unknown":
            raise GeoctlError("unreachable", "could not reach WebODM's repository; nothing was changed")
        if webodm.get("db_image_change"):
            raise Refused(
                "db_image_change",
                f"WebODM's database image changes ({webodm['db_image_change']}): a "
                "Postgres upgrade needs its own plan; nothing was changed",
            )
        b.say("downloading the new version while WebODM keeps running")
        step = "download"
        try:
            if not await self.liveupdate(mode):
                raise GeoctlError("download", "git pull or docker compose pull failed")
            step = "busy-after-download"
            await b.require_idle("upgrading", force)
            step = "backup"
            backup = await docker_backup.backup(b, commit=old)
            record["backup"] = backup["file"]
            new = (await self.git("rev-parse", "HEAD")).stdout.strip()
            changed = new != old or await self.images_changed(record)
            if changed:  # until then, the last upgrade's record is the one that counts
                self.write_record(record)
        except BaseException as e:  # an interrupt too: the new code must not wait there for the next start
            back = await self.restore_code_and_images(record)
            b.log_action(f"upgrade result=failed step={step}")
            if not back:
                b.note(f"the commit {old} or the image tags could not be put back: do that before the next start")
            if not isinstance(e, GeoctlError | OSError):
                raise
            state = (
                "the commit and image tags are back as they were, WebODM never stopped"
                if back
                else f"WebODM never stopped, but the commit {old} or the image tags could not be put back: do that "
                "before the next start"
            )
            why = e.message if isinstance(e, GeoctlError) else str(e)
            if isinstance(e, Refused):
                raise Refused(e.code, f"{why} (during the download); {state}. Run geoctl upgrade again later") from None
            raise GeoctlError(step, f"the {step} failed ({why}); {state}") from None
        result: dict[str, Any] = {"from": old, "to": new, "backup": backup["file"], "webodm_changed": changed}
        if changed:
            b.say("restarting on the new version")
            try:
                if not (await b.compose(mode, "down", "--remove-orphans")).ok:
                    raise GeoctlError("compose", "docker compose down failed")
                await b.start(force=True)
            except (GeoctlError, OSError) as e:
                why = e.message if isinstance(e, GeoctlError) else str(e)
                b.log_action(f"upgrade result=failed step=start commit={new}")
                await self.do_rollback(record)
                raise GeoctlError("upgrade_failed", f"the upgrade failed ({why}) and was rolled back") from None
            result["version"] = b.version()
        else:
            b.say("WebODM and its images were already up to date")
        updated = []
        containers = await b.containers()
        snapshot = docker_backup.plugins_folder(Path(backup["file"]))
        for item in await self.check_plugins(containers) or []:
            if item["status"] != "update":
                continue
            webapp = containers.get("webapp")
            try:
                copied = webapp is not None and await self.snapshot_plugin(webapp, snapshot, item["id"])
                if copied:
                    record.setdefault("plugins_changed", []).append(item["id"])
                    self.write_record(record)
            except OSError:
                copied = False
            if not copied:
                b.note(
                    f"plugin {item['id']}: could not copy it first (for a rollback); it stays at {item['installed']}"
                )
                continue
            try:
                await self.install_plugin_from(item["url"], item["sha256"], item["id"])
                updated.append(f"{item['id']} {item['installed']} -> {item['available']}")
            except (GeoctlError, OSError) as e:
                b.note(f"plugin {item['id']}: {e}; it stays at {item['installed']}")
        result["plugins"] = updated
        if updated:
            b.say("restarting once for the updated plugins")
            try:
                await b.restart(force=True)
            except GeoctlError as e:
                b.note(f"WebODM did not come back after the plugin updates ({e.message}); the dump: {backup['file']}")
        ref = self.splat_image()
        if ref and await self.check_image(ref) == "update":
            try:
                await self.splatnode("upgrade", [])
                result["splatnode"] = "upgraded"
            except GeoctlError as e:
                b.note(f"the splat node upgrade failed ({e.message}); splatnode.sh keeps the old node")
        b.log_action(f"upgrade result=ok from={old} to={new} plugins={len(updated)}")
        return result

    # --- plugins ----------------------------------------------------------------------------------------------------

    async def install_plugin_zip(self, zip_path: Path, sha256: str, plugin_id: str = "") -> dict[str, Any]:
        """Installs or updates a plugin from a zip in the webapp container, as Install Plugins does."""
        webapp = (await self.b.containers()).get("webapp")
        if not webapp or not self.b.running(webapp):
            raise GeoctlError("not_running", "WebODM is not running: geoctl start first")
        if net.sha256_file(zip_path) != sha256.lower():
            raise GeoctlError("checksum", f"{zip_path}'s SHA-256 does not match {sha256}")
        inside = "/tmp/geoctl-plugin.zip"  # noqa: S108 (inside the container; PLUGIN_PY removes it)
        if not (await self.b.docker("cp", str(zip_path), f"{webapp['Id']}:{inside}", timeout=300)).ok:
            raise GeoctlError("docker", "could not copy the plugin into webapp")
        env = {"GEOCTL_PLUGIN_ZIP": inside, "GEOCTL_SHA256": sha256.lower(), "GEOCTL_PLUGIN": plugin_id}
        done = await self.b.runner.run(
            [
                "docker",
                "exec",
                "-e",
                "GEOCTL_PLUGIN_ZIP",
                "-e",
                "GEOCTL_SHA256",
                "-e",
                "GEOCTL_PLUGIN",
                webapp["Id"],
                "python",
                "/webodm/manage.py",
                "shell",
                "-c",
                PLUGIN_PY,
            ],
            timeout=600,
            env=env,
        )
        info = plugin_result(done)
        if info["problem"]:
            self.b.note(f"plugin {info['name']} is in place, but {info['problem']}")
        result = "not-loaded" if info["problem"] else "ok"
        self.b.log_action(f"plugin {info['name']} result={result} upgraded={info['upgraded']}")
        return info

    async def install_plugin_from(self, url: str, sha256: str, plugin_id: str = "") -> dict[str, Any]:
        data = await net.fetch_async(url, DOWNLOAD_TIMEOUT, self.fetch)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "plugin.zip"
            path.write_bytes(data)
            return await self.install_plugin_zip(path, sha256, plugin_id)

    async def plugin_install(self, target: str, sha256: str = "", force: bool = False) -> dict[str, Any]:
        """A plugin from WebODM's index (by id) or from a zip file: a backup first, then the install, then one
        restart (the running server builds its URL table at start, so even a plugin that needs no restart needs one
        for its pages)."""
        b = self.b
        b.require_checkout()
        await b.require_docker()
        await b.require_startable()
        await b.require_idle("installing a plugin (which restarts WebODM)", force)
        zip_path = Path(target)
        # Never an id because a file of that name happens to be in the current folder.
        if zip_path.suffix.lower() == ".zip" or "/" in target or "\\" in target:
            if not zip_path.is_file():
                raise GeoctlError("no_file", f"no file {zip_path}")
            sha = sha256 or net.sha256_file(zip_path)
            if not sha256:
                b.note(f"no --sha256 given: installing {zip_path.name} as it is (SHA-256 {sha})")
            install = None
        else:
            index = await self.plugin_index()
            if index is None:
                raise GeoctlError("unreachable", f"{PLUGIN_INDEX} does not answer")
            entry = plugin_entry(index, target, await self.can_build_plugins(await b.containers()))
            if entry is None:
                raise GeoctlError("not_found", f"no plugin {target!r} in WebODM's plugin index")
            if entry["min"] and _version_gt(entry["min"], b.version()):
                raise Refused(
                    "needs_newer_webodm",
                    f"{target} {entry['version']} needs WebODM {entry['min']} (this "
                    f"one is {b.version()}): upgrade WebODM first",
                )
            sha, install = entry["sha256"], entry
        backup = await docker_backup.backup(b)
        if install is None:
            info = await self.install_plugin_zip(zip_path, sha)
        else:
            info = await self.install_plugin_from(install["url"], sha, target)
        b.say("restarting so the plugin's pages answer")
        await b.restart(force=True)
        return {**info, "backup": backup["file"]}

    # --- the splat node ---------------------------------------------------------------------------------------------

    async def splatme_version(self) -> str:
        return str(((await self.b.plugin_manifests()).get("splatme") or {}).get("version", ""))

    @staticmethod
    def find_bash() -> str:
        found = shutil.which("bash")
        if found:
            return found
        if sys.platform == "win32":
            for candidate in (r"C:\Program Files\Git\bin\bash.exe", r"C:\Program Files (x86)\Git\bin\bash.exe"):
                if Path(candidate).exists():
                    return candidate
        raise GeoctlError("no_bash", "SplatMe's splatnode.sh needs bash: install Git for Windows (Git Bash) or use WSL")

    async def splatnode(self, command: str, args: list[str]) -> dict[str, Any]:
        """Runs SplatMe's splatnode.sh from the release matching the installed SplatMe."""
        if not self.i.splatnode_dir:
            raise GeoctlError("no_splatnode_dir", f"install {self.i.name} has no splatnode_dir in the settings")
        version = await self.splatme_version()
        if not version:
            raise GeoctlError("no_splatme", "SplatMe is not installed in this WebODM: install it first")
        if command == "install":
            mode, _, reason = await self.b.decide_mode(None)
            if mode != "gpu":
                raise Refused(
                    "no_gpu",
                    f"the splat node needs an NVIDIA GPU that Docker can use, and this host has "
                    f"none ({reason}). A node on another machine can serve this WebODM: see SplatMe's docs",
                )
        if command in ("install", "connect") and not {"--webodm", "--standalone"} & set(args):
            args = [*args, "--webodm", "webapp"]
        bash = self.find_bash()
        url = f"{SPLATME_RELEASES}/download/v{version}/splatnode.sh"
        script = await net.fetch_async(url, 120, self.fetch)
        if not script.startswith(b"#!/usr/bin/env bash"):
            raise GeoctlError("bad_script", f"{url} is not the expected script")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "splatnode.sh"
            path.write_bytes(script)
            self.b.say(f"splatnode.sh {command} {' '.join(args)} (SplatMe {version})")
            done = await self.b.runner.run(
                [bash, str(path), command, *args], timeout=3600, env={"SPLATNODE_DIR": self.i.splatnode_dir}
            )
        self.b.log_action(f"splatnode {command} version={version} result={'ok' if done.ok else 'failed'}")
        # splatnode.sh may print the node's token (on install, and connect --standalone): it is masked, and stays
        # readable in the node's .env for whoever needs it.
        output = self.mask_token(done.stdout + done.stderr)
        if not done.ok:
            raise GeoctlError("splatnode", f"splatnode.sh {command} failed (exit {done.returncode}):\n{output.strip()}")
        return {"command": command, "splatme": version, "output": output}

    def mask_token(self, text: str) -> str:
        env = Path(self.i.splatnode_dir) / ".env"
        try:
            lines = env.read_text(encoding="utf-8").splitlines()
        except OSError:
            return text
        for line in lines:
            key, _, value = line.partition("=")
            if key.strip() == "SPLATNODE_TOKEN" and len(value.strip()) >= 8:
                text = text.replace(value.strip(), "[REDACTED: see SPLATNODE_TOKEN in the node's .env]")
        return text
