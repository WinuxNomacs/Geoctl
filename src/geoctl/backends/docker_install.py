"""A fresh Docker install: WebODM's code from git, its data folders, and Geoctl's settings for it.

Upstream's own steps (docs.webodm.org/installation): Docker and git, then `git clone https://github.com/WebODM/WebODM
--config core.autocrlf=input`, then `webodm.sh start`. Geoctl clones the whole history (rollbacks go back to an earlier
commit) and keeps the data in folders it names, so backups and upgrades know where it is.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from geoctl.backends.docker import DockerBackend, P
from geoctl.config import Config, Install, save
from geoctl.output import GeoctlError, Refused
from geoctl.runner import Runner

REPOSITORY = "https://github.com/WebODM/WebODM"
CLONE_TIMEOUT = 1800


def is_checkout(folder: Path) -> bool:
    return (folder / "webodm.sh").exists() and (folder / "docker-compose.yml").exists() and (folder / ".git").exists()


async def install(
    runner: Runner,
    cfg: Config,
    name: str,
    folder: Path,
    *,
    data_dir: Path | None = None,
    port: int = 8000,
    say: Any = None,
) -> dict[str, Any]:
    say = say or (lambda _: None)
    if name in cfg.installs:
        raise GeoctlError("name_taken", f"an install named {name} exists already: choose another with --name")
    for program, check in (("git", ["git", "--version"]), ("docker", ["docker", "info", "--format", "{{.ID}}"])):
        done = await runner.run(check, timeout=30)
        if not done.ok:
            raise GeoctlError(
                "missing",
                f"{program} is needed and does not work here: " + (done.stderr.strip() or f"exit {done.returncode}"),
            )
    folder = folder.resolve()
    data = (data_dir or folder.with_name(folder.name + "-data")).resolve()
    inst = Install(
        name=name,
        webodm_dir=str(folder),
        media_dir=str(data / "media"),
        db_dir=str(data / "db"),
        backup_dir=str(data / "backups"),
        log_dir=str(data / "logs"),
        port=port,
    )
    inst.check()
    backend = DockerBackend(inst, runner)
    await backend.check_names()
    there = await backend.containers()
    if there:  # started, they would be recreated with these new, empty data folders
        where = next(iter(there.values()))["Config"]["Labels"].get(P + "project.working_dir", "?")
        raise Refused(
            "other_stack",
            f"Docker has a WebODM of Compose project {inst.compose_project} already, from {where}: geoctl adopt "
            "manages it, or give the new one's folder another name",
        )
    if folder.exists() and any(folder.iterdir()):
        if not is_checkout(folder):
            raise GeoctlError("not_a_checkout", f"{folder} exists but is not a WebODM checkout")
        say(f"WebODM already at {folder}")
        cloned = False
    else:
        say(f"cloning WebODM into {folder}")
        folder.parent.mkdir(parents=True, exist_ok=True)
        done = await runner.run(
            ["git", "clone", "--config", "core.autocrlf=input", REPOSITORY, str(folder)], timeout=CLONE_TIMEOUT
        )
        if not done.ok or not is_checkout(folder):
            raise GeoctlError("clone", "git clone failed" + (f": {done.stderr.strip()}" if done.stderr.strip() else ""))
        cloned = True
    for d in (inst.media_dir, inst.db_dir, inst.backup_dir, inst.log_dir):
        Path(d).mkdir(parents=True, exist_ok=True)
    cfg.installs[name] = inst
    save(cfg)
    return {"name": name, "cloned": cloned, "install": inst.to_table(), "config": str(cfg.path)}
