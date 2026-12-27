"""`geoctl install --native`: WebODM's macOS app, from the latest release's WebODM.dmg into an Applications folder.
`geoctl upgrade` checks and copies a new app with the same steps.

Nothing is put in place before it is checked: the image's SHA-256 against the release's, then, in the mounted image, the
app's signature (its developer's team) and Apple's notarization, then the copy's signature. The copy is made beside its
final place under a name of Geoctl's own and renamed, so a half-made copy is never the app. A file Geoctl downloads has
no quarantine mark, so macOS itself may not check the app when it is first opened: these checks stand in for that.
"""

from __future__ import annotations

import os
import platform as host
import plistlib
import shutil
import tempfile
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from geoctl import adopt, discover, net
from geoctl.backends.native_macos import NativeMacBackend
from geoctl.config import Config, save
from geoctl.doctor import version_gt
from geoctl.output import GeoctlError, Refused
from geoctl.runner import Runner

MIN_MACOS = 14  # LSMinimumSystemVersion of the 4.1.2 app
NEEDED_BYTES = 5 * 1000**3  # the image (0.5 GB) and the app (1.5 GB), with room to work


@asynccontextmanager
async def mounted(runner: Runner, dmg: Path) -> AsyncIterator[Path]:
    """The image's files, mounted read-only out of the Finder's sight, unmounted at the end whatever happens."""
    with tempfile.TemporaryDirectory(prefix="geoctl-dmg-") as tmp:
        at = Path(tmp) / "image"
        at.mkdir()
        done = await runner.run(
            ["/usr/bin/hdiutil", "attach", "-readonly", "-nobrowse", "-noautoopen", "-mountpoint", str(at), str(dmg)],
            timeout=300,
        )
        if not done.ok:
            raise GeoctlError("mount", f"could not open {dmg.name}: {done.stderr.strip()}")
        try:
            yield at
        finally:
            if not (await runner.run(["/usr/bin/hdiutil", "detach", str(at)], timeout=60)).ok:
                await runner.run(["/usr/bin/hdiutil", "detach", "-force", str(at)], timeout=60)


async def check_app(b: NativeMacBackend, bundle: Path, version: str) -> None:
    """The app in the image is the release's: WebODM by its identifier and version, its developer's, notarized."""
    try:
        info = plistlib.loads((bundle / "Contents" / "Info.plist").read_bytes())
    except (OSError, ValueError, plistlib.InvalidFileException):
        raise GeoctlError("not_webodm", "the release's image holds no WebODM.app") from None
    if info.get("CFBundleIdentifier") != discover.MACOS_BUNDLE_ID:
        raise GeoctlError("not_webodm", f"the app in the image is {info.get('CFBundleIdentifier')}, not WebODM")
    if info.get("CFBundleShortVersionString") != version:
        raise GeoctlError(
            "wrong_version", f"the app in the image is {info.get('CFBundleShortVersionString')}, not {version}"
        )
    needs, has = str(info.get("LSMinimumSystemVersion") or ""), host.mac_ver()[0]
    if needs and has and version_gt(needs, has):
        raise Refused("old_macos", f"WebODM {version} needs macOS {needs} or later (this is {has})")
    wrong = await b.signature(bundle)
    if wrong:
        raise GeoctlError("signature", f"the app in the image is not signed by WebODM's developer: {wrong}")
    said = await b.runner.run(["/usr/sbin/spctl", "-a", "-t", "exec", "-vv", str(bundle)], timeout=300)
    if not said.ok or "source=Notarized Developer ID" not in said.stdout + said.stderr:
        raise GeoctlError("notarization", f"macOS does not accept the app: {(said.stderr or said.stdout).strip()}")


async def copy_app(b: NativeMacBackend, source: Path, copy: Path) -> None:
    """A checked copy of the image's app at `copy`, or nothing there."""
    shutil.rmtree(copy, ignore_errors=True)  # left by a run that was cut off
    whole = False
    try:
        done = await b.runner.run(["/usr/bin/ditto", str(source), str(copy)], timeout=900)
        if not done.ok:
            raise GeoctlError("copy", f"could not copy the app to {copy.parent}: {done.stderr.strip()}")
        wrong = await b.signature(copy)
        if wrong:
            raise GeoctlError("copy", f"the copied app does not verify: {wrong}")
        whole = True
    finally:
        if not whole:
            shutil.rmtree(copy, ignore_errors=True)


async def place_app(b: NativeMacBackend, dmg: Path, version: str, dest: Path) -> None:
    """The image's app at `dest`, which must not exist yet."""
    async with mounted(b.runner, dmg) as image:
        source = image / b.APP
        b.say("checking the app's signature and notarization")
        await check_app(b, source, version)
        b.say(f"copying it to {dest}")
        await copy_app(b, source, b.fresh)
        try:
            if dest.exists():
                raise Refused("exists", f"{dest} appeared meanwhile: nothing was replaced")
            b.fresh.rename(dest)
        finally:
            shutil.rmtree(b.fresh, ignore_errors=True)


def check_folder(folder: Path) -> None:
    if not folder.is_dir() or not os.access(folder, os.W_OK):
        raise Refused("no_access", f"{folder} is not a folder this user can write to: choose one with --app-dir")
    free = shutil.disk_usage(folder).free
    if free < NEEDED_BYTES:
        raise Refused("disk", f"{folder} has {free / 1000**3:.1f} GB free: {NEEDED_BYTES // 1000**3} GB are needed")


def check_host(folder: Path, platform: str, machine: str, macos: str) -> None:
    if platform != "darwin":
        raise Refused(
            "macos_only", "--native installs WebODM's macOS app: on Windows, run WebODM_Setup.exe, then adopt"
        )
    if machine != "arm64":
        raise Refused("needs_apple_silicon", f"WebODM's macOS app runs on Apple Silicon only (this Mac is {machine})")
    if int(macos.split(".")[0] or 0) < MIN_MACOS:
        raise Refused("old_macos", f"WebODM's macOS app needs macOS {MIN_MACOS} or later (this is {macos})")
    check_folder(folder)


async def install(
    runner: Runner,
    cfg: Config,
    name: str,
    *,
    folder: Path = Path("/Applications"),
    say: Callable[[str], None] | None = None,
    fetch: net.Fetch = net.fetch,
    machine: str | None = None,
    macos: str | None = None,
) -> dict[str, Any]:
    """Downloads, checks and places the app, and records it. It is not started, and data already there is kept."""
    check_host(folder, discover.HOST_PLATFORM, machine or host.machine(), macos or host.mac_ver()[0])
    if name in cfg.installs:
        raise GeoctlError("name_taken", f"an install named {name} exists already: choose another with --name")
    there = await discover.native_macos(runner, folders=[*discover.macos_folders(), folder])
    if there:
        raise Refused("already_installed", f"WebODM is already at {there[0].location}: geoctl adopt manages it")
    dest = folder / NativeMacBackend.APP
    if dest.exists():
        raise Refused("exists", f"{dest} exists and is not WebODM's app: nothing was replaced")
    entry = adopt.install_from([], discover.Found("macos-native", str(dest), str(dest), "stopped"), name)
    b = NativeMacBackend(entry, runner, say=say, fetch=fetch)
    release = await b.release()
    dmg = await b.download_installer(release)
    await place_app(b, dmg, release["version"], dest)
    cfg.installs[name] = entry
    save(cfg)
    b.remember_build(dest, release["sha256"])
    dmg.unlink(missing_ok=True)  # checked and placed: 0.5 GB nothing needs any more
    had_data = (b.data / "db").exists()
    b.log_action(f"install result=ok version={release['version']} at={dest}")
    return {
        "name": name,
        "version": release["version"],
        "install": entry.to_table(),
        "config": str(cfg.path),
        "existing_data": had_data,
    }
