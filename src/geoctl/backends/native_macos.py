"""WebODM's native macOS app: `WebODM.app` (Apple Silicon), run only by a Geoctl on macOS. What it shares with the
Windows app is in `native.py`.

Read from the app's own scripts (`paths.js`, `utils.js`, `nodeodm.js`, `main.js`) at 4.1.2, its first macOS release:
- The app never writes into its bundle, which is signed: its data is in `~/Library/Application Support/WebODM/data`, its
  logs in `~/Library/Logs/WebODM`, Python's bytecode in `~/Library/Caches/WebODM`. Geoctl must run WebODM's Python with
  the same environment: without it Python writes bytecode, and WebODM a `secret_key.py`, into the bundle, which breaks
  its signature.
- NodeODX runs from the same program as the app itself (Electron run as Node), so a process of `WebODM.app` is not
  always the app.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from geoctl import discover
from geoctl.backends.native import AppProcess, NativeBackend
from geoctl.output import GeoctlError, Refused

# The developer's Apple team, as in the signature of the 4.1.2 release (Developer ID Application: Piero Toffanin).
TEAM_ID = "A43476BK95"
REQUIREMENT = f'anchor apple generic and certificate leaf[subject.OU] = "{TEAM_ID}"'


class NativeMacBackend(NativeBackend):
    KIND = "macos-native"
    APP = "WebODM.app"
    ASSET = "WebODM.dmg"

    def set_paths(self) -> None:
        library = Path.home() / "Library"
        self.bundle = Path(self.install.webodm_dir)
        self.exe = self.bundle / discover.MACOS_EXE
        self.app = self.bundle / "Contents" / "Resources" / "app"
        self.data = library / "Application Support" / "WebODM" / "data"
        self.logs = library / "Logs" / "WebODM"
        self.cache = library / "Caches" / "WebODM"
        self.python_dir = self.app / "apps" / "python314"
        self.python = self.python_dir / "bin" / "python"
        self.kept_files = {"creds.json": self.data / ".creds.json"}  # Django's secret key is in it too

    def require_platform(self) -> None:
        if self.platform != "darwin":
            raise Refused(
                "macos_only",
                f"install {self.install.name} is WebODM's native macOS app: manage it with Geoctl run on that Mac",
            )

    def pg_tool(self, name: str) -> str:
        return str(self.app / "apps" / "pgsql18" / "bin" / name)

    def python_env(self) -> dict[str, str]:
        secret = str(self.creds().get("secret") or "")
        if not secret:  # WebODM would make its own and write it into the signed app
            raise GeoctlError(
                "no_creds", f"no secret in {self.data / '.creds.json'}: the app makes it at its first start"
            )
        odx = self.app / "apps" / "ODX" / "SuperBuild" / "install" / "bin"
        return {
            "PATH": f"{self.python_dir / 'bin'}:{odx}:/usr/bin:/bin:/usr/sbin:/sbin",
            "LANG": "en_US.UTF-8",
            "PYTHONNOUSERSITE": "1",
            "PYTHONPYCACHEPREFIX": str(self.cache / "pycache"),
            "WO_DATA_DIR": str(self.data),
            "WO_SECRET_KEY": secret,
        }

    async def main_process(self) -> AppProcess | None:
        done = await self.runner.run(discover.MACOS_PS, timeout=30)
        if not done.ok:
            raise GeoctlError("processes", f"cannot list the running processes: {done.stderr.strip()}")
        main = discover.macos_main(done.stdout, str(self.exe))
        return AppProcess(*main) if main else None

    async def signature(self) -> str:
        """What is wrong with the app's signature; empty when it is whole and its developer's."""
        done = await self.runner.run(
            ["/usr/bin/codesign", "--verify", "--deep", "--strict", f"-R={REQUIREMENT}", str(self.bundle)], timeout=300
        )
        if done.ok:
            return ""
        return "codesign did not answer in time" if done.timed_out else done.stderr.strip() or "codesign refused it"

    # --- not built yet ------------------------------------------------------------------------------------------------

    def _not_yet(self, what: str) -> GeoctlError:
        return GeoctlError("not_yet", f"{self.install.name} is a {self.KIND} install: Geoctl does not {what} it yet")

    async def launch(self) -> None:
        raise self._not_yet("start")

    async def end_app(self, main: AppProcess) -> str:
        raise self._not_yet("stop")

    async def upgrade(self, force: bool = False) -> dict[str, Any]:
        raise self._not_yet("upgrade")

    async def rollback(self, force: bool = False) -> dict[str, Any]:
        raise self._not_yet("roll back")
