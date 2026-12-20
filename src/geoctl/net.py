"""Fetching from the internet (WebODM's plugin index, plugin zips, SplatMe's node script), with the standard library.

Only https is fetched, with a deadline and a size limit; what is downloaded is checked by its caller (a SHA-256 from
the index, the script's first line) before anything uses it.
"""

from __future__ import annotations

import asyncio
import hashlib
import urllib.error
import urllib.request
from collections.abc import Callable
from pathlib import Path

from geoctl import __version__
from geoctl.output import GeoctlError

MAX_BYTES = 2 * 1024**3
USER_AGENT = f"geoctl/{__version__}"

Fetch = Callable[[str, float], bytes]


def fetch(url: str, timeout: float, limit: int = MAX_BYTES) -> bytes:
    if not url.startswith("https://"):
        raise GeoctlError("not_https", f"refusing to fetch {url}: only https")
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})  # noqa: S310 (https only, above)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310
            data: bytes = response.read(limit + 1)
    except (urllib.error.URLError, OSError, TimeoutError) as e:
        raise GeoctlError("download", f"could not download {url}: {e}") from None
    if len(data) > limit:
        raise GeoctlError("download", f"{url} is larger than {limit} bytes")
    return data


async def fetch_async(url: str, timeout: float, getter: Fetch = fetch) -> bytes:
    return await asyncio.to_thread(getter, url, timeout)


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()
