"""Geoctl: install, run, back up, upgrade and troubleshoot WebODM installs. Not officially associated with WebODM."""

from importlib.metadata import PackageNotFoundError, version

try:
    __version__ = version("geoctl-cli")
except PackageNotFoundError:  # running from a source tree that is not installed
    __version__ = "0+unknown"
