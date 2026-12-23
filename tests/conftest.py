import pytest

from geoctl import discover


@pytest.fixture(autouse=True)
def linux_host(monkeypatch: pytest.MonkeyPatch) -> None:
    """The sample stacks have Linux folders: seen from Windows those would be WSL's, so tests run as on Linux unless
    they name a platform (tests/test_wsl_hosted.py)."""
    monkeypatch.setattr(discover, "HOST_PLATFORM", "linux")
