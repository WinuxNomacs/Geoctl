import json
import re
from pathlib import Path
from typing import Any

import pytest

from geoctl.output import GeoctlError, Refused
from geoctl.runner import ERROR_CANCELLED, Completed
from geoctl.wsl import WslCompact, distros_from_reg
from tests.fakes import FakeRunner

UBUNTU_DISK = r"D:\wsl\ubuntu\ext4.vhdx"
DOCKER_DISK = r"D:\Docker\wsl\DockerDesktopWSL\disk\docker_data.vhdx"
REG = r"""
HKEY_CURRENT_USER\Software\Microsoft\Windows\CurrentVersion\Lxss
    DefaultDistribution    REG_SZ    {209b}

HKEY_CURRENT_USER\Software\Microsoft\Windows\CurrentVersion\Lxss\{209b}
    DistributionName    REG_SZ    Ubuntu-26.04
    BasePath    REG_SZ    D:\wsl\ubuntu\
    VhdFileName    REG_SZ    ext4.vhdx

HKEY_CURRENT_USER\Software\Microsoft\Windows\CurrentVersion\Lxss\{ed8c}
    DistributionName    REG_SZ    docker-desktop
    BasePath    REG_SZ    \\?\D:\Docker\wsl\DockerDesktopWSL\main
    VhdFileName    REG_SZ    ext4.vhdx
""".replace("\n", "\r\n")


def test_the_distros_and_their_disks_are_read_from_the_registry() -> None:
    default, disks = distros_from_reg(REG)
    assert default == "Ubuntu-26.04"
    assert disks == {"Ubuntu-26.04": UBUNTU_DISK, "docker-desktop": r"D:\Docker\wsl\DockerDesktopWSL\main\ext4.vhdx"}


class Windows:
    """wsl.exe, the distro's Geoctl, Docker Desktop and diskpart, as seen from Geoctl on Windows."""

    def __init__(self) -> None:
        self.r = FakeRunner()
        self.sizes = {UBUNTU_DISK: 186_000_000_000, DOCKER_DISK: 360_000_000_000}
        self.running = {"production": True, "spare": False}
        self.busy: list[str] = []
        self.uac = 0  # the answer at the UAC prompt: 0 yes (diskpart ran), ERROR_CANCELLED no
        self.compact_fails = False
        self.r.on("reg.exe", stdout=REG)
        self.r.on("wsl.exe", answer=self.wsl)
        self.r.on("docker", "desktop", answer=lambda c: Completed(c, 0))
        self.r.on("(admin)", answer=self.diskpart)

    def wsl(self, cmd: tuple[str, ...]) -> Completed:
        if "--" in cmd and "geoctl" in cmd:
            return self.geoctl(cmd, list(cmd[cmd.index("--json") + 1 :]))
        if cmd[1:] == ("--manage", "Ubuntu-26.04", "--compact"):
            if self.compact_fails:
                return Completed(cmd, 1, "The distribution is running")
            self.sizes[UBUNTU_DISK] = 122_000_000_000
            return Completed(cmd, 0, "The operation completed successfully.\r\n")
        return Completed(cmd, 0)

    def geoctl(self, cmd: tuple[str, ...], args: list[str]) -> Completed:
        def ok(data: dict[str, Any]) -> Completed:
            return Completed(cmd, 0, json.dumps({"ok": True, "data": data}))

        if args == ["installs"]:
            return ok({"installs": {name: {"kind": "docker"} for name in self.running}})
        name = args[args.index("--install") + 1]
        if args[0] == "status":
            state = "running" if self.running[name] else "exited"
            reasons = self.busy if name == "production" else []
            return ok({"containers": [{"state": state}], "processing": {"known": True, "reasons": reasons}})
        if args[0] in ("stop", "start"):
            self.running[name] = args[0] == "start"
        return ok({})

    def diskpart(self, cmd: tuple[str, ...]) -> Completed:
        if self.uac:
            return Completed(cmd, self.uac, "", "declined")
        params = cmd[2]
        script, out = re.findall(r'"([^"]+\.txt)"', params)
        assert f'select vdisk file="{DOCKER_DISK}"' in Path(script).read_text()
        Path(out).write_text("DiskPart successfully compacted the virtual disk file.\r\n")
        self.sizes[DOCKER_DISK] = 138_000_000_000
        return Completed(cmd, 0)

    def compactor(self, **kw: Any) -> WslCompact:
        return WslCompact(
            self.r,
            platform="win32",
            env={},
            size=lambda p: self.sizes.get(p, 0),
            exists=lambda p: p in self.sizes,
            **kw,
        )

    def index(self, match: str) -> int:
        return next(i for i, c in enumerate(self.r.calls) if match in " ".join(c))


@pytest.fixture
def win() -> Windows:
    return Windows()


async def test_the_plan_names_the_disks_and_the_uac_prompt_and_changes_nothing(win: Windows) -> None:
    w = win.compactor()
    steps = w.steps(await w.survey())
    assert any(UBUNTU_DISK in s for s in steps) and any(DOCKER_DISK in s for s in steps)
    assert any("UAC" in s for s in steps)
    assert "stops production, then Docker Desktop (every stack on it stops) and WSL (wsl --shutdown)" in steps
    win.running["production"] = False
    assert "stops Docker Desktop (every stack on it stops) and WSL (wsl --shutdown)" in w.steps(await w.survey())
    changing = ("stop", "--shutdown", "--compact", "backup", "fstrim", "(admin)")
    assert not [c for c in win.r.calls if any(word in c for word in changing)]


async def test_compacting_backs_up_trims_stops_compacts_both_disks_then_starts_what_ran(win: Windows) -> None:
    r = await win.compactor().compact()
    order = [
        "--json backup --install production",
        "fstrim -av",
        "--json stop --install production",
        "docker desktop stop",
        "--shutdown",
        "--manage Ubuntu-26.04 --compact",
        "(admin) cmd.exe",
        "docker desktop start",
        "--json start --install production",
    ]
    assert [win.index(step) for step in order] == sorted(win.index(step) for step in order)
    assert [(d["before"], d["after"]) for d in r["disks"]] == [
        (186_000_000_000, 122_000_000_000),
        (360_000_000_000, 138_000_000_000),
    ]
    assert r["restarted"] == ["production"] and win.running == {"production": True, "spare": False}
    assert "successfully compacted" in r["disks"][1]["output"]


async def test_compacting_is_refused_while_something_processes_before_anything_changes(win: Windows) -> None:
    win.busy = ["1 task(s) queued or running in WebODM"]
    with pytest.raises(Refused, match="production is busy"):
        await win.compactor().compact()
    assert not [c for c in win.r.calls if "stop" in c or "backup" in c or "fstrim" in c]


async def test_a_declined_uac_prompt_leaves_docker_s_disk_and_still_starts_everything_again(win: Windows) -> None:
    win.uac = ERROR_CANCELLED
    w = win.compactor()
    r = await w.compact()
    assert [d["ok"] for d in r["disks"]] == [True, False]
    assert any("declined" in x for x in w.warnings)
    assert win.running["production"] and win.r.ran("docker", "desktop", "start")


async def test_a_failed_distro_compaction_still_starts_docker_desktop_and_webodm(win: Windows) -> None:
    win.compact_fails = True
    r = await win.compactor().compact()
    assert r["disks"][0]["ok"] is False and r["restarted"] == ["production"]


async def test_compacting_is_for_windows_only(win: Windows) -> None:
    w = win.compactor()
    w.platform = "linux"
    with pytest.raises(GeoctlError, match="runs on Windows"):
        await w.compact()
    assert win.r.calls == []


async def test_the_distro_s_geoctl_is_run_as_given_in_a_login_shell(win: Windows) -> None:
    await win.compactor(geoctl=["uv", "run", "geoctl"], cd="/home/me/site").survey()
    call = next(c for c in win.r.calls if c[0] == "wsl.exe")
    assert call[:9] == ("wsl.exe", "-d", "Ubuntu-26.04", "--shell-type", "login", "--cd", "/home/me/site", "--", "uv")
