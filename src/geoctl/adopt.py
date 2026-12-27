"""Turning an install `discover` found into settings Geoctl can manage it with. Changes nothing in the install."""

from __future__ import annotations

import re
from pathlib import Path

from geoctl.backends.docker import unsupported_files
from geoctl.config import Config, Install, default_data_dir
from geoctl.discover import NATIVE_NOTE, WSL_NOTE, Found
from geoctl.output import GeoctlError, Refused

# The native app's own web port when it runs with its window (resources/app/main.js).
NATIVE_PORT = 29800


def managed_name(cfg: Config, found: Found) -> str | None:
    """The name of the install in the settings that is this one, if any."""
    for name, install in cfg.installs.items():
        if install.kind == found.kind and install.webodm_dir == found.location:
            return name
    return None


def pick(found: list[Found], wanted: str) -> Found:
    """The found install named by its id (Compose project or folder) or its location."""
    matches = [f for f in found if f.kind != "splatnode" and wanted in (f.id, f.location)]
    if not matches:
        ids = ", ".join(f.id for f in found if f.kind != "splatnode") or "none"
        raise GeoctlError("not_found", f"no WebODM install {wanted!r} on this machine (found: {ids})")
    if len(matches) > 1:
        raise GeoctlError("ambiguous", f"{wanted!r} names several installs: give the folder instead")
    return matches[0]


def default_name(found: Found) -> str:
    """The name to manage it as when none is given: the Compose project, or the folder's or app's own name."""
    last = re.split(r"[\\/]", found.id)[-1]
    return last.removesuffix(".app").replace(" ", "-").lower()


def full_path(given: str) -> str:
    """As typed on the command line, from the folder it was typed in: the settings are read from any folder."""
    return str(Path(given).expanduser().resolve())


def splatnode_for(found: list[Found], stack: Found) -> Found | None:
    """The splat node that joined this stack's Docker network, if one did."""
    network = stack.details.get("network")
    return next(
        (f for f in found if f.kind == "splatnode" and network and network in f.details.get("networks", [])), None
    )


def install_from(found: list[Found], stack: Found, name: str, *, backup_dir: str = "", log_dir: str = "") -> Install:
    data = default_data_dir(name)
    if stack.details.get("windows_only"):
        raise Refused("windows_only", f"{stack.id} is not adopted here: {NATIVE_NOTE}")
    if stack.details.get("wsl"):
        raise Refused("wsl_install", f"{stack.id} is not adopted here: " + WSL_NOTE.format(location=stack.location))
    if stack.kind == "docker":
        used = unsupported_files(stack.details.get("compose_files", []))
        if used:
            raise Refused(
                "options",
                f"{stack.id} is not adopted: it runs with {', '.join(used)}, options Geoctl does not handle yet, so "
                "its first restart would drop them. Keep running it with webodm.sh",
            )
        node = splatnode_for(found, stack)
        install = Install(
            name=name,
            kind="docker",
            webodm_dir=stack.location,
            project=stack.id,
            media_dir=stack.details.get("media_dir", ""),
            db_dir=stack.details.get("db_dir", ""),
            port=stack.details.get("port") or 8000,
            gpu="auto",
            splatnode_dir=node.location if node else "",
        )
    elif stack.kind == "windows-native":
        data_dir = stack.details["data_dir"]
        install = Install(
            name=name,
            kind="windows-native",
            webodm_dir=stack.location,
            media_dir=data_dir + "\\media",
            db_dir=data_dir + "\\db",
            port=NATIVE_PORT,
        )
    elif stack.kind == "macos-native":  # its data is always in the user's Library: the app has no setting for it
        app_data = Path.home() / "Library" / "Application Support" / "WebODM" / "data"
        install = Install(
            name=name,
            kind="macos-native",
            webodm_dir=stack.location,
            media_dir=str(app_data / "media"),
            db_dir=str(app_data / "db"),
            port=NATIVE_PORT,
        )
    else:
        raise GeoctlError("not_webodm", f"{stack.id} is a {stack.kind}, not a WebODM install")
    install.backup_dir = full_path(backup_dir) if backup_dir else str(Path(data) / "backups")
    install.log_dir = full_path(log_dir) if log_dir else str(Path(data) / "logs")
    install.check()
    return install
