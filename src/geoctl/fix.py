"""`geoctl fix <id>`: the remedy for a doctor finding that has a safe one. Without --yes it only says what it would
change; with --yes it applies it, through the same backend calls and refusals as the command it stands for (nothing
that would interrupt processing, unless --force).

What has no safe remedy is reported by doctor and left to a person: files changed in the checkout, a port another
program holds, low disk space, another stack using WebODM's container names.
"""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any

from geoctl import config
from geoctl.backends import database, docker_backup
from geoctl.backends.docker import DockerBackend
from geoctl.backends.docker_upgrade import Upgrader
from geoctl.discover import Found, docker_stacks
from geoctl.doctor import Doctor, Finding
from geoctl.output import GeoctlError

FIX_IDS = ("start", "backup", "readopt", "splatnode-start", "splatnode-connect", "gpu-restart")


class Fixer:
    def __init__(self, backend: DockerBackend, cfg: config.Config) -> None:
        self.b = backend
        self.i = backend.install
        self.cfg = cfg

    async def findings(self, fix_id: str) -> list[Finding]:
        return [f for f in await Doctor(self.b).run() if f.fix_id == fix_id]

    # --- what each fix would change ---------------------------------------------------------------------------------

    async def drift(self) -> list[tuple[str, Any, Any]]:
        """(setting, now, the containers' value) for each setting that differs from the stack Docker has."""
        stacks, _ = await docker_stacks(self.b.runner, self.i.docker_timeout)
        stack: Found | None = next((s for s in stacks if s.kind == "docker" and s.id == self.b.project), None)
        if stack is None:
            return []
        changes: list[tuple[str, Any, Any]] = []
        for key, found in (
            ("webodm_dir", stack.location if Path(stack.location).exists() else None),  # gone: this one was moved
            ("port", stack.details.get("port")),
            ("media_dir", stack.details.get("media_dir")),
            ("db_dir", stack.details.get("db_dir")),
        ):
            have = getattr(self.i, key)
            if found and str(found).rstrip("/\\") != str(have).rstrip("/\\"):
                changes.append((key, have, found))
        return changes

    def doomed_dumps(self) -> list[str]:
        """The dumps a new backup would prune, keeping the newest backup_keep with it."""
        if not self.i.backup_dir:
            return []
        needed = database.recorded_dumps(Path(self.i.log_dir) / docker_backup.RECORD)
        return [d.name for d in database.to_prune(Path(self.i.backup_dir), self.i.backup_keep - 1, *needed)]

    async def plan(self, fix_id: str) -> list[str]:
        url = self.b.url
        if fix_id == "start":
            return [
                "starts WebODM, as geoctl start does: docker compose up (the GPU node if this host has one), "
                f"waits for {url}, then starts the splat node"
                + (" (if it is installed)" if self.i.splatnode_dir else ""),
                "changes no data",
            ]
        if fix_id == "backup":
            steps = [
                f"dumps the database into {self.i.backup_dir}, as geoctl backup does, and keeps WebODM's .secret_key "
                "with it (both owner-only)",
                f"keeps the newest {self.i.backup_keep} dumps"
                + (f": deletes {', '.join(self.doomed_dumps())}" if self.doomed_dumps() else ""),
                "WebODM's database must run; nothing in WebODM changes",
            ]
            return steps
        if fix_id == "readopt":
            changes = await self.drift()
            return [
                *(f"sets {key} from {old} to {new} (what the containers use)" for key, old, new in changes),
                f"in install {self.i.name}'s table of {self.cfg.path}; the file as it is now is kept as "
                f"{self.cfg.path.name}.bak",
                "changes nothing in WebODM or its containers",
            ]
        if fix_id == "splatnode-start":
            return [
                f"starts the splat node's container (docker start), and waits up to {self.i.node_timeout}s for it to "
                "be healthy",
                "WebODM keeps running",
            ]
        if fix_id == "splatnode-connect":
            return [
                f"runs SplatMe's splatnode.sh connect --webodm webapp: the splat node is recreated on WebODM's network "
                f"{self.b.project}_default (its jobs, token and port stay), and SplatMe's settings get its address",
                "refused while something is processing (a training would be cut), unless --force",
            ]
        if fix_id == "gpu-restart":
            return [
                "restarts WebODM (stop, then start), which tries the GPU node again; the CPU node if it fails again",
                "refused while something is processing, unless --force",
            ]
        raise GeoctlError("usage", f"no fix {fix_id!r}: the fixes are {', '.join(FIX_IDS)}")

    # --- applying it --------------------------------------------------------------------------------------------------

    async def apply(self, fix_id: str, force: bool) -> dict[str, Any]:
        b = self.b
        if fix_id == "start":
            return await b.start(None, force)
        if fix_id == "backup":
            return await docker_backup.backup(b)
        if fix_id == "readopt":
            return self.readopt(await self.drift())
        if fix_id == "splatnode-start":
            return {"splatnode": await b.start_splatnode()}
        if fix_id == "splatnode-connect":
            await b.require_idle("moving the splat node to WebODM's network", force)
            return await Upgrader(b).splatnode("connect", [])
        if fix_id == "gpu-restart":
            return await b.restart(None, force)
        raise GeoctlError("usage", f"no fix {fix_id!r}: the fixes are {', '.join(FIX_IDS)}")

    def readopt(self, changes: list[tuple[str, Any, Any]]) -> dict[str, Any]:
        install = self.cfg.installs[self.i.name]
        for key, _, new in changes:
            setattr(install, key, int(new) if key == "port" else str(new))
        backup = self.cfg.path.with_name(self.cfg.path.name + ".bak")
        if self.cfg.path.exists():
            shutil.copy2(self.cfg.path, backup)
        config.save(self.cfg)
        self.b.log_action(f"fix readopt result=ok changed={','.join(k for k, _, _ in changes)}")
        return {"changed": {k: new for k, _, new in changes}, "kept": str(backup)}

    async def run(self, fix_id: str, yes: bool, force: bool) -> dict[str, Any]:
        """The plan, and with yes the fix applied and doctor asked again whether the finding is gone."""
        if fix_id not in FIX_IDS:
            raise GeoctlError("usage", f"no fix {fix_id!r}: the fixes are {', '.join(FIX_IDS)}")
        found = await self.findings(fix_id)
        if not found:
            return {"fix": fix_id, "needed": False, "applied": False}
        result: dict[str, Any] = {
            "fix": fix_id,
            "needed": True,
            "findings": [f.to_dict() for f in found],
            "plan": await self.plan(fix_id),
            "applied": False,
        }
        if not yes:
            return result
        result["result"] = await self.apply(fix_id, force)
        result["applied"] = True
        result["still_found"] = [f.to_dict() for f in await self.findings(fix_id)]
        return result
