"""Geoctl's settings: one TOML file per user, one table per install Geoctl manages.

    [installs.production]
    kind = "docker"
    webodm_dir = "/site/apps/webodm"
    ...

`geoctl adopt` writes a table from what it finds; a person may edit the file too. GEOCTL_CONFIG names another file.
"""

from __future__ import annotations

import json
import os
import re
import sys
import tomllib
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Any

from geoctl.output import GeoctlError

KINDS = ("docker", "windows-native", "macos-native")
GPU_MODES = ("auto", "gpu", "cpu")
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,62}$")
FULL_PATH = re.compile(r"^(?:/|[A-Za-z]:[\\/]|\\\\)")
FOLDERS = ("webodm_dir", "media_dir", "db_dir", "log_dir", "backup_dir", "splatnode_dir")
VOLUME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")


def is_volume(data_dir: str) -> bool:
    """Whether a Docker install's media_dir or db_dir names one of Compose's volumes, as upstream's .env does
    (WO_MEDIA_DIR=appmedia), instead of a folder."""
    return bool(VOLUME.match(data_dir))


@dataclass
class Install:
    """One WebODM install. Paths are the host's own, as its OS writes them."""

    name: str
    kind: str = "docker"
    webodm_dir: str = ""
    # Docker: the Compose project (by default Compose's own: the checkout folder's name, lowercased).
    project: str = ""
    media_dir: str = ""
    db_dir: str = ""
    log_dir: str = ""
    backup_dir: str = ""
    backup_keep: int = 5
    splatnode_dir: str = ""
    port: int = 8000
    gpu: str = "auto"
    # Seconds.
    docker_timeout: int = 20
    gpu_timeout: int = 15
    gpu_retry_delay: int = 10
    node_timeout: int = 120
    ready_timeout: int = 600
    poll_interval: int = 2
    splat_info_timeout: int = 45

    def check(self) -> None:
        if not NAME_RE.match(self.name):
            raise GeoctlError("bad_config", f"install name {self.name!r}: use letters, digits, - and _ only")
        if self.kind not in KINDS:
            raise GeoctlError("bad_config", f"install {self.name}: kind {self.kind!r} is not one of {', '.join(KINDS)}")
        if self.gpu not in GPU_MODES:
            raise GeoctlError(
                "bad_config", f"install {self.name}: gpu {self.gpu!r} is not one of {', '.join(GPU_MODES)}"
            )
        if not 1 <= self.port <= 65535:
            raise GeoctlError("bad_config", f"install {self.name}: port {self.port} is out of range")
        if self.backup_keep < 1:
            raise GeoctlError("bad_config", f"install {self.name}: backup_keep must be at least 1")
        for key in FOLDERS:
            value = getattr(self, key)
            volume = self.kind == "docker" and key in ("media_dir", "db_dir") and is_volume(value)
            if value and not volume and not FULL_PATH.match(value):
                raise GeoctlError("bad_config", f"install {self.name}: {key} {value!r} is not a full path")

    @property
    def compose_project(self) -> str:
        if self.project:
            return self.project
        base = re.split(r"[\\/]", self.webodm_dir.rstrip("\\/"))[-1].lower()
        return re.sub(r"[^a-z0-9_-]", "", base)

    def to_table(self) -> dict[str, Any]:
        return {f.name: getattr(self, f.name) for f in fields(self) if f.name != "name"}


@dataclass
class Config:
    path: Path
    installs: dict[str, Install] = field(default_factory=dict)

    def check(self) -> None:
        """Each install by itself, and that no two share a folder in which each would overwrite the other's files (the
        dumps and the secret key; the last upgrade's record)."""
        used: dict[tuple[str, str], str] = {}
        for name, install in self.installs.items():
            install.check()
            for key in ("backup_dir", "log_dir"):
                folder = getattr(install, key).rstrip("/\\")
                other = used.setdefault((key, folder), name) if folder else name
                if other != name:
                    raise GeoctlError(
                        "bad_config", f"installs {other} and {name} share the {key} {folder}: give each its own"
                    )

    def get(self, name: str | None) -> Install:
        """The install named, or the only one when no name is given."""
        if name is None:
            if len(self.installs) == 1:
                return next(iter(self.installs.values()))
            if not self.installs:
                raise GeoctlError("no_install", "no install is set up yet: run `geoctl discover`, then `geoctl adopt`")
            raise GeoctlError(
                "which_install",
                f"several installs are set up: name one with --install ({', '.join(sorted(self.installs))})",
            )
        try:
            return self.installs[name]
        except KeyError:
            have = ", ".join(sorted(self.installs)) or "none yet"
            raise GeoctlError(
                "no_install",
                f"Geoctl manages no install named {name!r} (there: {have}; settings: {self.path}). One that discover "
                "found is managed after adopt, under the name it gets then",
            ) from None


def default_path(env: dict[str, str] | None = None, platform: str | None = None, home: Path | None = None) -> Path:
    """Where the settings file lives on this OS, unless GEOCTL_CONFIG says otherwise."""
    env = dict(os.environ) if env is None else env
    platform = sys.platform if platform is None else platform
    home = Path.home() if home is None else home
    if env.get("GEOCTL_CONFIG"):
        return Path(env["GEOCTL_CONFIG"])
    if platform == "win32":
        base = Path(env["APPDATA"]) if env.get("APPDATA") else home / "AppData" / "Roaming"
    elif platform == "darwin":
        base = home / "Library" / "Application Support"
    else:
        base = Path(env["XDG_CONFIG_HOME"]) if env.get("XDG_CONFIG_HOME") else home / ".config"
    return base / "geoctl" / "config.toml"


def default_data_dir(
    name: str, env: dict[str, str] | None = None, platform: str | None = None, home: Path | None = None
) -> Path:
    """Where an adopted install's action log and backups go unless its settings say otherwise."""
    env = dict(os.environ) if env is None else env
    platform = sys.platform if platform is None else platform
    home = Path.home() if home is None else home
    if platform == "win32":
        base = Path(env["LOCALAPPDATA"]) if env.get("LOCALAPPDATA") else home / "AppData" / "Local"
    elif platform == "darwin":
        base = home / "Library" / "Application Support"
    else:
        base = Path(env["XDG_STATE_HOME"]) if env.get("XDG_STATE_HOME") else home / ".local" / "state"
    return base / "geoctl" / name


def load(path: Path) -> Config:
    if not path.exists():
        return Config(path=path)
    try:
        doc = tomllib.loads(path.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as e:
        raise GeoctlError("bad_config", f"{path}: {e}") from None
    keys = {f.name for f in fields(Install)} - {"name"}
    installs: dict[str, Install] = {}
    for name, table in (doc.get("installs") or {}).items():
        if not isinstance(table, dict):
            raise GeoctlError("bad_config", f"{path}: installs.{name} is not a table")
        unknown = sorted(k for k in table if k not in keys)
        if unknown:
            raise GeoctlError("bad_config", f"{path}: installs.{name}: unknown keys {', '.join(unknown)}")
        defaults = Install(name=name)
        for key, value in table.items():
            if type(value) is not type(getattr(defaults, key)):
                raise GeoctlError(
                    "bad_config", f"{path}: installs.{name}.{key} should be a {type(getattr(defaults, key)).__name__}"
                )
        install = Install(name=name, **table)
        installs[name] = install
    cfg = Config(path=path, installs=installs)
    cfg.check()
    return cfg


def _toml_value(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, str):
        # A JSON string is a valid TOML basic string.
        return json.dumps(value, ensure_ascii=False)
    raise TypeError(f"cannot write {type(value).__name__} to TOML")


def dumps(config: Config) -> str:
    out = ["# Geoctl's settings: one [installs.<name>] table per WebODM install. Written by geoctl adopt.", ""]
    for name in sorted(config.installs):
        out.append(f"[installs.{name}]")
        defaults = Install(name=name).to_table()
        for key, value in config.installs[name].to_table().items():
            # Defaults are left out, so the file shows what is particular to the install.
            if key in ("kind", "webodm_dir") or value != defaults[key]:
                out.append(f"{key} = {_toml_value(value)}")
        out.append("")
    return "\n".join(out)


def save(config: Config) -> None:
    """Write the file whole, through a temporary file, so a failed write leaves the old one."""
    config.check()
    config.path.parent.mkdir(parents=True, exist_ok=True)
    tmp = config.path.with_name(config.path.name + ".tmp")
    tmp.write_text(dumps(config), encoding="utf-8")
    tmp.replace(config.path)
