"""The `geoctl` command: parses the arguments, runs one command, prints its Result as text or JSON."""

from __future__ import annotations

import argparse
import asyncio
import shlex
import sys
from collections.abc import Callable, Coroutine, Sequence
from contextlib import AbstractContextManager, nullcontext, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TextIO

from geoctl import __version__, adopt, config, discover, doctor, doctor_native, fix, jobs, locks, mcp_server, wsl
from geoctl.backends import docker_backup, docker_install, docker_upgrade, macos_install, macos_keep_awake
from geoctl.backends.docker import DockerBackend
from geoctl.backends.native import NativeBackend
from geoctl.backends.native_macos import NativeMacBackend
from geoctl.backends.native_windows import NativeWindowsBackend
from geoctl.output import EXIT_OK, EXIT_USAGE, GeoctlError, Result, emit, emit_error, error_doc, result_doc
from geoctl.runner import Runner

NATIVE_BACKENDS: dict[str, type[NativeBackend]] = {b.KIND: b for b in (NativeWindowsBackend, NativeMacBackend)}


@dataclass
class Context:
    args: argparse.Namespace
    config_path: Path
    runner: Runner
    err: TextIO
    as_json: bool = False
    # Where progress goes with --json, which otherwise prints none: a job of the MCP server keeps it in a file.
    progress_to: TextIO | None = None

    def load_config(self) -> config.Config:
        return config.load(self.config_path)

    def install(self) -> config.Install:
        return self.load_config().get(getattr(self.args, "install", None))

    def native(self) -> NativeBackend | None:
        """The backend of WebODM's native app when the install is one; None for a Docker install."""
        install = self.install()
        cls = NATIVE_BACKENDS.get(install.kind)
        if cls is None:
            return None
        return cls(install, self.runner, say=self.progress, warn=lambda w: self.progress("warning: " + w))

    def backend(self, install: config.Install | None = None) -> DockerBackend:
        install = install or self.install()
        if install.kind != "docker":
            command = " ".join(
                w for w in (getattr(self.args, "command", ""), getattr(self.args, "plugin_command", "")) if w
            )
            raise GeoctlError(
                "not_yet", f"{install.name} is a {install.kind} install: geoctl {command} does not handle those yet"
            )
        return DockerBackend(install, self.runner, say=self.progress, warn=lambda w: self.progress("warning: " + w))

    def progress(self, line: str) -> None:
        """To stderr as it happens, for a person; with --json, warnings go in the result instead."""
        to = self.progress_to if self.as_json else self.err
        if to is not None:
            with suppress(OSError, ValueError):  # a full disk or a closed terminal must not end an upgrade half way
                to.write(f"geoctl: {line}\n")
                to.flush()


Handler = Callable[[Context], Coroutine[Any, Any, Result]]


async def cmd_installs(ctx: Context) -> Result:
    cfg = ctx.load_config()
    result = Result(
        data={
            "config": str(cfg.path),
            "installs": {name: install.to_table() for name, install in sorted(cfg.installs.items())},
        },
    )
    if not cfg.installs:
        result.lines.append(f"No install is set up yet ({cfg.path}). Run `geoctl discover`, then `geoctl adopt`.")
    for name, install in sorted(cfg.installs.items()):
        result.lines.append(f"{name}: {install.kind}, {install.webodm_dir or '(no folder)'}, port {install.port}")
    return result


async def cmd_config_path(ctx: Context) -> Result:
    return Result(
        data={"path": str(ctx.config_path), "exists": ctx.config_path.exists()},
        lines=[str(ctx.config_path)],
    )


async def cmd_discover(ctx: Context) -> Result:
    cfg = ctx.load_config()
    found, warnings = await discover.discover(ctx.runner)
    result = Result(data={"installs": []}, warnings=warnings)
    for f in found:
        item = f.to_dict()
        item["managed_as"] = adopt.managed_name(cfg, f) if f.kind != "splatnode" else None
        result.data["installs"].append(item)
        where = f"{f.kind} {f.id}" + (f" in {f.location}" if f.location != f.id else "")
        extra = []
        if f.kind == "docker":
            extra.append(f"port {f.details.get('port')}")
            extra.append("GPU node" if f.details.get("gpu") else "CPU node")
        if f.details.get("version"):
            extra.append(f"version {f.details['version']}")
        managed = f", managed as {item['managed_as']}" if item["managed_as"] else ""
        result.lines.append(f"{where}: {f.state}" + (" (" + ", ".join(extra) + ")" if extra else "") + managed)
        result.lines += [f"  note: {n}" for n in f.notes]
    if not found:
        result.lines.append("No WebODM install found on this machine.")
    return result


async def cmd_adopt(ctx: Context) -> Result:
    cfg = ctx.load_config()
    found, warnings = await discover.discover(ctx.runner)
    stack = adopt.pick(found, ctx.args.target)
    already = adopt.managed_name(cfg, stack)
    if already:
        raise GeoctlError("already_managed", f"{stack.id} is already managed as {already}")
    name = ctx.args.name or adopt.default_name(stack)
    if name in cfg.installs:
        raise GeoctlError("name_taken", f"an install named {name} exists already: choose another with --name")
    install = adopt.install_from(
        found, stack, name, backup_dir=ctx.args.backup_dir or "", log_dir=ctx.args.log_dir or ""
    )
    cfg.installs[name] = install
    config.save(cfg)
    lines = [f"Adopted {stack.kind} {stack.id} as {name}; settings in {cfg.path}."]
    lines += [f"  {k} = {v}" for k, v in install.to_table().items() if v not in ("", None)]
    if stack.kind == NativeMacBackend.KIND:
        lines.append(f"To keep this Mac awake while it processes: geoctl keep-awake install --install {name}")
    return Result(
        data={"name": name, "install": install.to_table(), "config": str(cfg.path)},
        lines=lines,
        warnings=warnings + stack.notes,
    )


def status_lines(s: dict[str, Any]) -> list[str]:
    if not s["installed"]:
        return [f"{s['install']}: WebODM is not installed at {s['webodm_dir']}"]
    lines = [
        f"{s['install']}: WebODM {s['version'] or 'unknown'} (commit {s['commit'] or 'unknown'}) at {s['webodm_dir']}"
    ]
    if not s["docker"]["ok"]:
        return [*lines, f"Docker: {s['docker']['detail']}"]
    code = s["http"]
    if code is None:
        lines.append(f"{s['url']} does not answer")
    elif 200 <= code < 400:
        lines.append(f"{s['url']} answers (HTTP {code})")
    else:
        lines.append(f"{s['url']} answers with HTTP {code} (not ready)")
    node = s["node"]
    if node["mode"] == "none":
        lines.append("processing node: none")
    elif node["mode"] == "gpu":
        if not node["running"]:
            lines.append("processing node: GPU (stopped)")
        else:
            lines.append(f"processing node: GPU ({node.get('gpu') or 'nvidia-smi does not work inside the node'})")
    else:
        why = node.get("fallback_reason")
        lines.append("processing node: CPU" + (f", fallback because GPU mode failed: {why}" if why else ""))
    if "splatnode" in s:
        sn = s["splatnode"]
        lines.append(f"splat node: {sn['state']}" if sn["installed"] else "splat node: not installed")
    p = s["processing"]
    lines.append("processing: " + (("; ".join(p["reasons"]) or "nothing") if p["known"] else "cannot tell"))
    lines.append(f"containers (project {s['project']}):")
    for c in s["containers"]:
        state = c["state"] + (f" ({c['exit_code']})" if c["state"] == "exited" else "")
        lines.append(f"  {c['name']:<12} {state:<14} {c['image']} {c['image_id']}")
    if not s["containers"]:
        lines.append("  none")
    return lines


def native_status_lines(s: dict[str, Any]) -> list[str]:
    if not s["installed"]:
        return [f"{s['install']}: no {s['app']} in {s['webodm_dir']}"]
    lines = [
        f"{s['install']}: WebODM {s['version'] or 'unknown'} (native, build {s['build'] or '?'}) at {s['webodm_dir']}"
    ]
    if not s["running"]:
        return [*lines, "not running"]
    lines.append(
        f"running (PID {s['pid']}, {s['mode']} mode): {s['url']} " + ("answers" if s["answers"] else "does not answer")
    )
    p = s["processing"]
    lines.append("processing: " + (("; ".join(p["reasons"]) or "nothing") if p["known"] else "cannot tell"))
    return lines


async def cmd_status(ctx: Context) -> Result:
    native = ctx.native()
    if native is not None:
        ns = await native.status()
        return Result(data=ns, lines=native_status_lines(ns))
    s = await ctx.backend().status()
    return Result(data=s, lines=status_lines(s))


async def cmd_logs(ctx: Context) -> Result:
    native = ctx.native()
    if native is not None:
        if ctx.args.since:
            raise GeoctlError("usage", "--since is for Docker installs: the native app's logs are read by --tail")
        service = ctx.args.service or "app"
        text = native.read_log(service, ctx.args.tail)
    else:
        service = ctx.args.service or "webapp"
        text = await ctx.backend().logs(service, ctx.args.tail, ctx.args.since or "")
    return Result(data={"service": service, "logs": text}, lines=[text.rstrip("\n")])


async def cmd_doctor(ctx: Context) -> Result:
    native = ctx.native()
    if native is not None:
        findings = await doctor_native.NativeDoctor(native).run()
    else:
        findings = await doctor.Doctor(ctx.backend()).run()
    counts = doctor.summary(findings)
    lines = []
    for f in findings:
        first, *rest = f.message.splitlines()
        lines.append(f"{f.level:<8} {f.check}: {first}")
        lines += [f"         {line}" for line in rest]
        if f.fix:
            lines.append(f"         fix: {f.fix}" + (f" (geoctl fix {f.fix_id})" if f.fix_id else ""))
    lines.append(", ".join(f"{n} {level}" for level, n in counts.items()))
    return Result(data={"findings": [f.to_dict() for f in findings], "summary": counts}, lines=lines)


async def cmd_fix(ctx: Context) -> Result:
    cfg = ctx.load_config()
    b = ctx.backend(cfg.get(getattr(ctx.args, "install", None)))
    r = await fix.Fixer(b, cfg).run(ctx.args.fix_id, ctx.args.yes, ctx.args.force)
    if not r["needed"]:
        return Result(data=r, lines=[f"doctor finds nothing that fix {r['fix']} is for: nothing to do"])
    lines = [f"{f['level']} {f['check']}: {f['message'].splitlines()[0]}" for f in r["findings"]]
    if not r["applied"]:
        lines.append(f"geoctl fix {r['fix']} --yes would:")
        lines += [f"  - {step}" for step in r["plan"]]
        return Result(data=r, lines=lines)
    lines.append(f"fix {r['fix']} applied")
    lines += [f"still found: {f['message'].splitlines()[0]}" for f in r["still_found"]]
    if not r["still_found"]:
        lines.append("doctor no longer reports it")
    return Result(data=r, lines=lines, warnings=b.warnings if ctx.as_json else [])


async def cmd_wsl_compact(ctx: Context) -> Result:
    a = ctx.args
    w = wsl.WslCompact(
        ctx.runner,
        distro=a.distro or "",
        geoctl=shlex.split(a.geoctl) if a.geoctl else None,
        cd=a.cd or "",
        say=ctx.progress,
        warn=lambda line: ctx.progress("warning: " + line),
    )
    if not a.yes:
        plan = await w.survey()
        steps = w.steps(plan)
        data = {"distro": plan.distro, "plan": steps, "installs": plan.installs, "applied": False}
        return Result(data=data, lines=["geoctl wsl compact --yes would:", *(f"  - {s}" for s in steps)])
    r = await w.compact(a.force)
    lines = []
    for d in r["disks"]:
        gained = (d["before"] - d["after"]) / 1e9
        state = (
            f"{d['before'] / 1e9:.1f} GB -> {d['after'] / 1e9:.1f} GB ({gained:.1f} GB back)"
            if d["ok"]
            else "not compacted"
        )
        lines.append(f"{d['what']} disk {d['disk']}: {state}")
    if r["restarted"]:
        lines.append(f"started again: {', '.join(r['restarted'])}")
    return Result(data=r, lines=lines, warnings=w.warnings if ctx.as_json else [])


async def _native_lifecycle(ctx: Context, n: NativeBackend, action: str) -> Result:
    if action == "down":
        raise GeoctlError("usage", "the native app has no containers to remove: geoctl stop stops it")
    if getattr(ctx.args, "mode", None):
        raise GeoctlError("usage", "--gpu and --cpu are for Docker installs: the native app picks its own")
    force = ctx.args.force
    data = await (n.start(force) if action == "start" else n.restart(force) if action == "restart" else n.stop(force))
    if action == "stop":
        line = "WebODM stopped" if data["stopped"] else "WebODM was not running"
    else:
        line = f"WebODM runs at {data['url']} ({data['mode']} mode)"
    return Result(data=data, lines=[line], warnings=n.warnings if ctx.as_json else [])


async def _lifecycle(ctx: Context, action: str) -> Result:
    native = ctx.native()
    if native is not None:
        return await _native_lifecycle(ctx, native, action)
    b = ctx.backend()
    force, flag = ctx.args.force, getattr(ctx.args, "mode", None)
    if action == "start":
        data = await b.start(flag, force)
    elif action == "restart":
        data = await b.restart(flag, force)
    elif action == "stop":
        data = await b.stop(force)
    else:
        data = await b.down(force)
    if action in ("start", "restart"):
        where = f"processing on {data['gpu']}" if data["gpu"] else "processing on the CPU"
        line = f"WebODM is up at {data['url']}, {where}"
    elif action == "stop":
        line = "WebODM stopped" if data["stopped"] else "WebODM was not running"
    else:
        line = "WebODM's containers are removed (its data is kept)"
    return Result(data=data, lines=[line], warnings=b.warnings if ctx.as_json else [])


async def cmd_start(ctx: Context) -> Result:
    return await _lifecycle(ctx, "start")


async def cmd_stop(ctx: Context) -> Result:
    return await _lifecycle(ctx, "stop")


async def cmd_restart(ctx: Context) -> Result:
    return await _lifecycle(ctx, "restart")


async def cmd_down(ctx: Context) -> Result:
    return await _lifecycle(ctx, "down")


async def cmd_backup(ctx: Context) -> Result:
    native = ctx.native()
    if native is not None:
        nd = await native.backup()
        return Result(data=nd, lines=[f"backup done: {nd['file']}"], warnings=native.warnings if ctx.as_json else [])
    b = ctx.backend()
    data = await docker_backup.backup(b)
    return Result(data=data, lines=[f"backup done: {data['file']}"], warnings=b.warnings if ctx.as_json else [])


async def cmd_restore(ctx: Context) -> Result:
    native = ctx.native()
    if native is not None:
        nr = await native.restore(Path(ctx.args.dump), ctx.args.force)
        return Result(data=nr, lines=[f"restored from {nr['restored_from']}"])
    b = ctx.backend()
    data = await docker_backup.restore(b, Path(ctx.args.dump), ctx.args.force)
    return Result(data=data, lines=[f"restored from {data['restored_from']}"])


def check_lines(c: dict[str, Any]) -> list[str]:
    w, lines = c["webodm"], []
    if w["status"] == "unknown":
        lines.append(f"WebODM: could not check ({w['detail']})")
    elif w["behind"]:
        lines.append(f"WebODM: {w['behind']} new commit(s) on master ({w['head']} -> {w['master']})")
    else:
        lines.append(f"WebODM: up to date ({w['head']}, version {w['version']})")
    if w.get("db_image_change"):
        lines.append(
            f"WebODM's database image changes: {w['db_image_change']} (a Postgres upgrade: geoctl upgrade "
            "will not do it by itself)"
        )
    words = {"up_to_date": "up to date", "update": "newer image available", "unknown": "could not check"}
    lines += [f"image {i['image']}: {words[i['status']]}" for i in c["images"]]
    if c["plugins"] == "unknown":
        lines.append("plugins: could not check (WebODM's plugin index does not answer)")
    else:
        for p in c["plugins"]:
            if p["status"] == "update":
                lines.append(f"plugin {p['id']}: {p['installed']} -> {p['available']}")
            elif p["status"] == "needs_newer_webodm":
                lines.append(f"plugin {p['id']}: {p['available']} available, but it needs WebODM {p['needs']}")
            elif p["status"] == "not_in_index":
                lines.append(f"plugin {p['id']} {p['installed']}: not in WebODM's plugin index")
            else:
                lines.append(f"plugin {p['id']}: up to date ({p['installed']})")
    if "splatnode" in c:
        lines.append(f"splat node {c['splatnode']['image']}: {words[c['splatnode']['status']]}")
    if c["unknown"]:
        lines.append(f"{c['updates']} update(s) found; {c['unknown']} source(s) could not be checked")
    elif c["updates"]:
        lines.append(f"{c['updates']} update(s): geoctl upgrade applies them")
    else:
        lines.append("everything is up to date")
    return lines


def native_check_lines(c: dict[str, Any]) -> list[str]:
    w = c["webodm"]
    if w["status"] == "unknown":
        return [f"WebODM {w['version']}: could not check ({w['detail']})"]
    if w["status"] == "update":
        return [f"WebODM: {w['version']} -> {w['latest']}: geoctl upgrade applies it"]
    if w["status"] == "rebuilt":
        return [
            f"WebODM: {w['version']} was released again under the same number (build {w['build']} is installed): "
            "geoctl upgrade applies it"
        ]
    if w["status"] == "unknown_build":
        return [
            f"WebODM: {w['version']} is the latest version, but whether build {w['build']} is its latest build "
            "is not known: geoctl upgrade compares them, and upgrades only if they differ"
        ]
    return [f"WebODM: up to date ({w['version']}, the latest release)"]


async def cmd_check(ctx: Context) -> Result:
    native = ctx.native()
    if native is not None:
        nc = await native.check()
        return Result(data=nc, lines=native_check_lines(nc))
    c = await docker_upgrade.Upgrader(ctx.backend()).check()
    return Result(data=c, lines=check_lines(c))


def upgraded_from_to(u: dict[str, Any]) -> str:
    if u["from"] == u["to"]:  # the same version, built again
        return f"{u['from']} (build {u['from_build']}) -> build {u['to_build']}"
    return f"{u['from']} -> {u['to']}"


async def cmd_upgrade(ctx: Context) -> Result:
    native = ctx.native()
    if native is not None:
        nu = await native.upgrade(ctx.args.force)
        lines = (
            [f"WebODM: {upgraded_from_to(nu)}", f"upgrade done (backup: {nu['backup']})"]
            if nu["changed"]
            else [f"WebODM {nu['from']} is already the latest release"]
        )
        return Result(data=nu, lines=lines, warnings=native.warnings if ctx.as_json else [])
    b = ctx.backend()
    r = await docker_upgrade.Upgrader(b).upgrade(ctx.args.force)
    lines = [
        f"WebODM: {r['from'][:8]} -> {r['to'][:8]}" + (f", version {r['version']}" if r.get("version") else "")
        if r["webodm_changed"]
        else "WebODM and its images were already up to date"
    ]
    lines += [f"plugin {p}" for p in r["plugins"]]
    lines.append(f"upgrade done (backup: {r['backup']})")
    return Result(data=r, lines=lines, warnings=b.warnings if ctx.as_json else [])


def _kept_before(rolled: dict[str, Any]) -> list[str]:
    return [f"the work since the upgrade is in {rolled['before']}"] if rolled["before"] else []


async def cmd_rollback(ctx: Context) -> Result:
    native = ctx.native()
    if native is not None:
        nr = await native.rollback(ctx.args.force)
        return Result(data=nr, lines=[f"rolled back to WebODM {nr['rolled_back_to']}", *_kept_before(nr)])
    r = await docker_upgrade.Upgrader(ctx.backend()).rollback(ctx.args.force)
    return Result(data=r, lines=[f"rolled back to commit {r['rolled_back_to'][:8]}", *_kept_before(r)])


async def cmd_plugin_install(ctx: Context) -> Result:
    native = ctx.native()
    b: DockerBackend | NativeBackend
    if native is not None:
        b = native
        r = await native.plugin_install(ctx.args.target, ctx.args.sha256 or "", ctx.args.force)
    else:
        b = ctx.backend()
        r = await docker_upgrade.Upgrader(b).plugin_install(ctx.args.target, ctx.args.sha256 or "", ctx.args.force)
    word = "updated" if r["upgraded"] else "installed"
    if r["problem"]:
        word += ", but WebODM cannot load it: it does not work"
    return Result(
        data=r,
        lines=[f"plugin {r['name']} {word} (backup first: {r['backup']})"],
        warnings=b.warnings if ctx.as_json else [],
    )


async def cmd_splatnode(ctx: Context) -> Result:
    r = await docker_upgrade.Upgrader(ctx.backend()).splatnode(ctx.args.splat_command, ctx.args.splat_args)
    return Result(data=r, lines=[r["output"].rstrip("\n")])


async def cmd_install(ctx: Context) -> Result:
    cfg = ctx.load_config()
    a = ctx.args
    if a.native:
        if a.folder or a.data_dir or a.port:
            raise GeoctlError("usage", "--native takes no folder, --data-dir or --port: the app has its own")
        folder = Path(a.app_dir).expanduser().resolve() if a.app_dir else Path("/Applications")
        n = await macos_install.install(ctx.runner, cfg, a.name, folder=folder, say=ctx.progress)
        lines = [f"WebODM {n['version']} installed at {n['install']['webodm_dir']}, managed as {n['name']}."]
        if n["existing_data"]:
            lines.append(f"It will use the data already in {Path(n['install']['media_dir']).parent}.")
        lines.append(f"Next: geoctl start --install {n['name']}")
        lines.append(f"To keep this Mac awake while it processes: geoctl keep-awake install --install {n['name']}")
        return Result(data=n, lines=lines)
    if not a.folder or a.app_dir:
        raise GeoctlError("usage", "a Docker install needs its folder; --app-dir goes with --native")
    r = await docker_install.install(
        ctx.runner,
        cfg,
        a.name,
        Path(a.folder).expanduser(),
        data_dir=Path(a.data_dir).expanduser() if a.data_dir else None,
        port=a.port or 8000,
        say=ctx.progress,
    )
    word = "cloned into" if r["cloned"] else "found at"
    return Result(
        data=r,
        lines=[
            f"WebODM {word} {r['install']['webodm_dir']}, data in "
            f"{Path(r['install']['media_dir']).parent}, managed as {r['name']}.",
            f"Next: geoctl start --install {r['name']}",
        ],
    )


async def cmd_keep_awake(ctx: Context) -> Result:
    native = ctx.native()
    if not isinstance(native, NativeMacBackend):
        raise GeoctlError("usage", "keep-awake is for WebODM's native macOS app")
    k = macos_keep_awake.KeepAwake(native, ctx.config_path)
    what = ctx.args.keep_awake_command
    if what == "run":
        r = await k.run()
        return Result(data=r, lines=[("the Mac was kept awake: " if r["held"] else "not needed: ") + r["why"]])
    if what == "uninstall":
        r = await k.uninstall()
        return Result(data=r, lines=["keep-awake helper removed" if r["uninstalled"] else "it was not installed"])
    s = await (k.install() if what == "install" else k.status())
    if not s["installed"]:
        lines = ["not installed: this Mac may sleep while WebODM processes (geoctl keep-awake install)"]
    elif not s["loaded"] or not s["program_exists"]:
        lines = ["installed, but it does not work: geoctl doctor says why"]
    elif s["held_since"]:
        lines = [f"the Mac is kept awake for WebODM's tasks since {s['held_since']}"]
    else:
        lines = ["installed: the Mac stays awake while WebODM processes, on AC power"]
    return Result(data=s, lines=[*lines, f"log: {s['log']}"], warnings=native.warnings if ctx.as_json else [])


class _Parser(argparse.ArgumentParser):
    """Raises instead of exiting, so a usage error is reported like any other (as JSON with --json)."""

    def error(self, message: str) -> None:  # type: ignore[override]
        raise _UsageError(message)


class _UsageError(Exception):
    pass


def build_parser() -> argparse.ArgumentParser:
    common = _Parser(add_help=False)
    common.add_argument(
        "--json", action="store_true", default=argparse.SUPPRESS, help="print one JSON object instead of text"
    )
    common.add_argument(
        "--config",
        metavar="FILE",
        default=argparse.SUPPRESS,
        help="the settings file (default: the user's, or GEOCTL_CONFIG)",
    )
    common.add_argument(
        "--install",
        metavar="NAME",
        default=argparse.SUPPRESS,
        help="which install (needed when Geoctl manages several)",
    )

    parser = _Parser(
        prog="geoctl", parents=[common], description="Install, run, back up, upgrade and troubleshoot WebODM installs."
    )
    parser.add_argument("--version", action="version", version=f"geoctl {__version__}")
    sub = parser.add_subparsers(dest="command", metavar="<command>", parser_class=_Parser)

    p = sub.add_parser("installs", parents=[common], help="list the installs Geoctl manages")
    p.set_defaults(handler=cmd_installs)

    p = sub.add_parser("discover", parents=[common], help="find the WebODM installs on this machine (read-only)")
    p.set_defaults(handler=cmd_discover)

    p = sub.add_parser(
        "adopt", parents=[common], help="manage an install discover found (writes only Geoctl's settings)"
    )
    p.add_argument("target", help="the install's id or folder, as discover shows it")
    p.add_argument("--name", help="the name to manage it as (default: from its id)")
    p.add_argument("--backup-dir", help="where its database backups go (default: Geoctl's data folder)")
    p.add_argument("--log-dir", help="where Geoctl logs what it does to it (default: Geoctl's data folder)")
    p.set_defaults(handler=cmd_adopt)

    p = sub.add_parser("install", parents=[common], help="a new install: Docker, or --native for WebODM's macOS app")
    p.add_argument("folder", nargs="?", help="Docker: where WebODM's code goes (an existing checkout is used as it is)")
    p.add_argument("--native", action="store_true", help="macOS: WebODM's own app, checked, instead of Docker")
    p.add_argument("--app-dir", help="with --native: where the app goes (default: /Applications)")
    p.add_argument("--name", default="webodm", help="the name to manage it as (default: webodm)")
    p.add_argument("--data-dir", help="where its media, database, backups and logs go (default: <folder>-data)")
    p.add_argument("--port", type=int, help="the web port (default 8000)")
    p.set_defaults(handler=cmd_install)

    p = sub.add_parser("status", parents=[common], help="what runs, what is processed, which versions (read-only)")
    p.set_defaults(handler=cmd_status)

    force = _Parser(add_help=False)
    force.add_argument("--force", action="store_true", help="go on even while something is processing (interrupts it)")
    mode = _Parser(add_help=False)
    group = mode.add_mutually_exclusive_group()
    group.add_argument("--gpu", dest="mode", action="store_const", const="gpu", help="the GPU node, or fail")
    group.add_argument("--cpu", dest="mode", action="store_const", const="cpu", help="the CPU node")
    for name, handler, helptext, parents in (
        (
            "start",
            cmd_start,
            "start WebODM (GPU node if this host has one), then the splat node",
            [common, mode, force],
        ),
        ("stop", cmd_stop, "stop WebODM and the splat node (refused while something is processing)", [common, force]),
        ("restart", cmd_restart, "stop, then start (refused while something is processing)", [common, mode, force]),
        ("down", cmd_down, "remove WebODM's containers, keeping its data (refused while processing)", [common, force]),
    ):
        p = sub.add_parser(name, parents=parents, help=helptext)
        p.set_defaults(handler=handler)

    p = sub.add_parser("backup", parents=[common], help="dump the database into the backup folder (WebODM must run)")
    p.set_defaults(handler=cmd_backup)
    p = sub.add_parser("restore", parents=[common, force], help="replace the database with a dump (refused while busy)")
    p.add_argument("dump", help="the dump file, from geoctl backup")
    p.set_defaults(handler=cmd_restore)

    p = sub.add_parser("check", parents=[common], help="what is newer: WebODM, its images, plugins, the splat node")
    p.set_defaults(handler=cmd_check)
    p = sub.add_parser(
        "upgrade",
        parents=[common, force],
        help="back up, then upgrade WebODM, its plugins and the splat node (rolls back if it fails)",
    )
    p.set_defaults(handler=cmd_upgrade)
    p = sub.add_parser("rollback", parents=[common, force], help="go back to before the last upgrade")
    p.set_defaults(handler=cmd_rollback)
    p = sub.add_parser("plugin", parents=[common], help="install or update a plugin")
    plugin_sub = p.add_subparsers(dest="plugin_command", metavar="<what>", parser_class=_Parser, required=True)
    q = plugin_sub.add_parser(
        "install",
        parents=[common, force],
        help="from WebODM's plugin index (by id) or a zip; backs up first, restarts once",
    )
    q.add_argument("target", help="the plugin's id in WebODM's plugin index, or a .zip file")
    q.add_argument("--sha256", help="the zip's expected SHA-256 (the index gives its own)")
    q.set_defaults(handler=cmd_plugin_install)
    p = sub.add_parser("splatnode", parents=[common], help="SplatMe's splat node: runs SplatMe's splatnode.sh")
    p.add_argument("splat_command", choices=["install", "upgrade", "status", "connect", "uninstall"])
    p.add_argument("splat_args", nargs=argparse.REMAINDER, help="passed on to splatnode.sh")
    p.set_defaults(handler=cmd_splatnode)

    p = sub.add_parser("doctor", parents=[common], help="check an install's health and suggest fixes (read-only)")
    p.set_defaults(handler=cmd_doctor)

    p = sub.add_parser(
        "fix", parents=[common, force], help="show what the fix for a doctor finding would change; --yes applies it"
    )
    p.add_argument(
        "fix_id", choices=fix.FIX_IDS, metavar="<id>", help="the fix id doctor gives: " + ", ".join(fix.FIX_IDS)
    )
    p.add_argument("--yes", action="store_true", help="apply it (without --yes nothing is changed)")
    p.set_defaults(handler=cmd_fix)

    p = sub.add_parser("logs", parents=[common], help="a service's recent logs (read-only)")
    p.add_argument(
        "service",
        nargs="?",
        help="Docker: webapp (default), worker, db, broker or node-odx-1; native app: app (default), NodeODX, pgsql",
    )
    p.add_argument("--tail", type=int, default=200, help="how many lines (default 200)")
    p.add_argument("--since", help="only since then (as docker logs takes it: 10m, 2026-12-20T10:00)")
    p.set_defaults(handler=cmd_logs)

    p = sub.add_parser("keep-awake", parents=[common], help="macOS: keep the Mac awake while WebODM's app processes")
    awake_sub = p.add_subparsers(dest="keep_awake_command", metavar="<what>", parser_class=_Parser, required=True)
    for what, helptext in (
        ("install", "add the background helper (a LaunchAgent of yours: no administrator rights)"),
        ("uninstall", "remove it"),
        ("status", "whether it is there and works (read-only)"),
        ("run", "what the helper runs every minute: holds the Mac awake until the work ends"),
    ):
        q = awake_sub.add_parser(what, parents=[common], help=helptext)
        q.set_defaults(handler=cmd_keep_awake)

    p = sub.add_parser("wsl", parents=[common], help="Windows only: WSL's and Docker Desktop's virtual disks")
    wsl_sub = p.add_subparsers(dest="wsl_command", metavar="<what>", parser_class=_Parser, required=True)
    q = wsl_sub.add_parser(
        "compact",
        parents=[common, force],
        help="give Windows back the space the disks keep (stops WebODM, Docker Desktop and WSL); --yes applies it",
    )
    q.add_argument("--yes", action="store_true", help="do it (without --yes it only says what it would do)")
    q.add_argument("--distro", help="the WSL distro WebODM runs in (default: the default distro)")
    q.add_argument("--geoctl", help='how to run Geoctl inside the distro (default "geoctl"), e.g. "uvx geoctl-cli"')
    q.add_argument("--cd", help="the folder inside the distro to run it from")
    q.set_defaults(handler=cmd_wsl_compact)

    sub.add_parser(
        "mcp", parents=[common], help="serve these commands to an AI app, as an MCP server on stdin and stdout"
    )

    p = sub.add_parser("config", parents=[common], help="Geoctl's settings file")
    config_sub = p.add_subparsers(dest="config_command", metavar="<what>", parser_class=_Parser, required=True)
    q = config_sub.add_parser("path", parents=[common], help="print where the settings file is")
    q.set_defaults(handler=cmd_config_path)

    return parser


def _own_options(args: argparse.Namespace) -> None:
    """`splatnode` passes what follows it to splatnode.sh: Geoctl's own options among it are taken back out."""
    rest, kept = list(getattr(args, "splat_args", None) or []), []
    while rest:
        a = rest.pop(0)
        if a == "--json":
            args.json = True
        elif a in ("--config", "--install") and rest:
            setattr(args, a[2:], rest.pop(0))
        elif a.startswith(("--config=", "--install=")):
            key, _, value = a[2:].partition("=")
            setattr(args, key, value)
        else:
            kept.append(a)
    if hasattr(args, "splat_args"):
        args.splat_args = kept


def _command_name(args: argparse.Namespace) -> str:
    words = (
        getattr(args, "command", None),
        getattr(args, "config_command", None),
        getattr(args, "plugin_command", None),
        getattr(args, "wsl_command", None),
        getattr(args, "keep_awake_command", None),
    )
    return " ".join(w for w in words if w)


LOCK_INSTALL = ("start", "stop", "restart", "down", "backup", "restore", "upgrade", "rollback", "plugin")
LOCK_SETTINGS = ("adopt", "install")


def _alone(args: argparse.Namespace, ctx: Context) -> AbstractContextManager[None]:
    """The locks a command that changes something holds while it runs, so that no other one does the same meanwhile."""
    command = args.command
    changes = {
        "fix": getattr(args, "yes", False),
        "splatnode": getattr(args, "splat_command", "") != "status",
        "keep-awake": getattr(args, "keep_awake_command", "") in ("install", "uninstall"),
    }
    names: list[str] = []
    if command in LOCK_INSTALL or changes.get(command):
        names.append(ctx.install().name)
    if command in LOCK_SETTINGS or (command == "fix" and args.yes and args.fix_id == "readopt"):
        names.append("_settings")  # no install can have this name
    if command == "wsl" and args.yes:
        names.append("_wsl")
    if not names:
        return nullcontext()
    return locks.only_one(ctx.config_path.parent / "locks", names, _command_name(args))


async def execute(args: argparse.Namespace, ctx: Context) -> Result:
    """Runs the command `args` holds; every failure comes out as a GeoctlError."""
    try:
        with _alone(args, ctx):
            result: Result = await args.handler(ctx)
    except OSError as e:  # a full disk, a folder that may not be read: a sentence, not a traceback
        raise GeoctlError("os_error", str(e)) from e
    result.command = _command_name(args)
    return result


def context(args: argparse.Namespace, runner: Runner, err: TextIO, as_json: bool) -> Context:
    path = Path(args.config) if getattr(args, "config", None) else config.default_path()
    return Context(args=args, config_path=path, runner=runner, err=err, as_json=as_json)


async def answer(argv: Sequence[str], runner: Runner, progress: TextIO | None = None) -> dict[str, Any]:
    """What `geoctl --json <argv>` prints, for the MCP server and its jobs."""
    try:
        args = build_parser().parse_args(list(argv))
    except _UsageError as e:
        return error_doc("", GeoctlError("usage", str(e)))
    _own_options(args)
    ctx = context(args, runner, sys.stderr, as_json=True)
    ctx.progress_to = progress
    try:
        return result_doc(await execute(args, ctx))
    except GeoctlError as e:
        return error_doc(_command_name(args), e)


def main(
    argv: Sequence[str] | None = None,
    *,
    runner: Runner | None = None,
    out: TextIO | None = None,
    err: TextIO | None = None,
) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv[:1] == [jobs.COMMAND]:  # the MCP server's own: a command run apart from it
        return jobs.main(argv[1:])
    as_json = "--json" in argv
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except _UsageError as e:
        emit_error("", GeoctlError("usage", str(e)), as_json, out, err)
        return EXIT_USAGE
    _own_options(args)
    as_json = as_json or bool(getattr(args, "json", False))
    if args.command == "mcp":
        return mcp_server.main(getattr(args, "config", None), getattr(args, "install", None))
    if getattr(args, "handler", None) is None:
        parser.print_help(out or sys.stdout)
        return EXIT_USAGE
    ctx = context(args, runner or Runner(), err or sys.stderr, as_json)
    try:
        result = asyncio.run(execute(args, ctx))
    except GeoctlError as e:
        emit_error(_command_name(args), e, as_json, out, err)
        return EXIT_USAGE if e.code == "usage" else e.exit_code
    emit(result, as_json, out, err)
    return EXIT_OK
