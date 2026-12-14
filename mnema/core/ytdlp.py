"""The newest yt-dlp for link downloads, ahead of the one installed with Mnema.

Sites (YouTube first) change often and yt-dlp follows within days, while the copy installed with
Mnema waits for a Mnema release. Before a download the newest yt-dlp on PyPI goes to the cache
(the wheels of yt-dlp and of the yt-dlp-ejs it pins, checked against PyPI's sha256) and is
imported instead of the installed one. No network or a failed check leaves what is there.
"""

from __future__ import annotations

import hashlib
import importlib
import importlib.metadata
import logging
import re
import shutil
import sys
import tempfile
import zipfile
from pathlib import Path

import httpx

from ..i18n import _
from .base import Progress, cache_home, noop

logger = logging.getLogger(__name__)

TRANSPORT: httpx.BaseTransport | None = None  # tests: httpx.MockTransport
FOLDER: Path | None = None  # tests: a temporary folder; None is the cache
_PYPI = "https://pypi.org/pypi/{name}/{version}json"
_TIMEOUT = 5.0
_MAX_WHEEL = 50 * 1024 * 1024
_EJS_PIN = re.compile(r"^yt-dlp-ejs\s*==\s*([\w.]+)\s*;\s*extra\s*==\s*['\"]default['\"]")
_checked = False  # one check per process: the cookies and the download share it


def folder() -> Path:
    """Versions of yt-dlp from PyPI, one folder each (yt_dlp and yt_dlp_ejs side by side)."""
    return FOLDER if FOLDER is not None else cache_home() / "mnema" / "yt-dlp"


def _key(version: str) -> tuple[int, ...]:
    """2026.12.06 and 2026.12.6 are one version; a part that is not a number counts as 0."""
    return tuple(int(part) if part.isdigit() else 0 for part in version.split("."))


def _installed() -> str | None:
    """The version installed with Mnema, not one from the cache."""
    cache = folder().resolve()
    for dist in importlib.metadata.distributions(name="yt-dlp"):
        path = Path(str(dist.locate_file(""))).resolve()
        if not path.is_relative_to(cache):
            return dist.version
    return None


def _cached() -> tuple[str, Path] | None:
    """The newest complete version in the cache."""
    found = [
        (entry.name, entry)
        for entry in folder().glob("*")
        if entry.is_dir() and not entry.name.startswith(".") and (entry / "yt_dlp").is_dir()
    ]
    return max(found, key=lambda item: _key(item[0])) if found else None


def _client() -> httpx.Client:
    return httpx.Client(transport=TRANSPORT, timeout=_TIMEOUT, follow_redirects=True)


def _release(client: httpx.Client, name: str, version: str = "") -> dict:
    response = client.get(_PYPI.format(name=name, version=f"{version}/" if version else ""))
    response.raise_for_status()
    return response.json()


def _wheel(release: dict) -> dict:
    """The pure-Python wheel of a release (yt-dlp and yt-dlp-ejs ship one)."""
    for file in release["urls"]:
        if file["packagetype"] == "bdist_wheel" and file["filename"].endswith("-none-any.whl"):
            return file
    raise ValueError(f"no pure-Python wheel in {release['info']['version']}")


def _unpack(client: httpx.Client, file: dict, into: Path) -> None:
    """Download a wheel, check PyPI's sha256 and unpack it."""
    data = client.get(file["url"]).raise_for_status().content
    if len(data) > _MAX_WHEEL:
        raise ValueError(f"{file['filename']} is too large")
    if hashlib.sha256(data).hexdigest() != file["digests"]["sha256"]:
        raise ValueError(f"{file['filename']} does not match its sha256")
    archive = into / file["filename"]
    archive.write_bytes(data)
    with zipfile.ZipFile(archive) as wheel:
        for member in wheel.namelist():
            if not (into / member).resolve().is_relative_to(into.resolve()):
                raise ValueError(f"{file['filename']} has a path outside the folder")
        wheel.extractall(into)
    archive.unlink()


def _install(client: httpx.Client, latest: dict, on: Progress) -> None:
    version = latest["info"]["version"]
    pins = [
        match.group(1)
        for line in latest["info"].get("requires_dist") or []
        if (match := _EJS_PIN.match(line))
    ]
    files = [_wheel(latest)]
    if pins:
        files.append(_wheel(_release(client, "yt-dlp-ejs", pins[0])))
    on(None, _("Updating yt-dlp to {version}…", version=version))
    root = folder()
    root.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix=".new-", dir=root))
    try:
        for file in files:
            _unpack(client, file, work)
        target = root / version
        if target.exists():  # another process got there first
            return
        work.rename(target)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    for entry in root.glob("*"):  # older versions
        if entry.is_dir() and entry.name != version and not entry.name.startswith("."):
            shutil.rmtree(entry, ignore_errors=True)
    logger.info("yt-dlp %s from PyPI is in %s", version, target)


def refresh(on: Progress = noop) -> None:
    """Bring the newest yt-dlp from PyPI into the cache when it is newer than ours."""
    installed = _installed()
    if installed is None:  # no yt-dlp here at all: the download says what to install
        return
    cached = _cached()
    current = max([installed, *([cached[0]] if cached else [])], key=_key)
    try:
        with _client() as client:
            latest = _release(client, "yt-dlp")
            if _key(latest["info"]["version"]) > _key(current):
                _install(client, latest, on)
    except Exception as e:  # no network, PyPI down, a broken wheel: the download goes on
        logger.info("yt-dlp update skipped: %s", e)


def _forget() -> None:
    for name in list(sys.modules):
        if name.split(".")[0] in ("yt_dlp", "yt_dlp_ejs"):
            del sys.modules[name]


def activate() -> None:
    """Import yt-dlp from the cache when its version there is newer than the installed one."""
    installed, cached = _installed(), _cached()
    if installed is None or cached is None or _key(cached[0]) <= _key(installed):
        return
    path = str(cached[1])
    if path in sys.path:
        return
    sys.path.insert(0, path)
    _forget()
    importlib.invalidate_caches()
    try:
        importlib.import_module("yt_dlp")
    except Exception as e:  # it needs something newer than what is installed
        logger.warning(
            "yt-dlp %s from the cache does not load, the installed one is used: %s", cached[0], e
        )
        sys.path.remove(path)
        _forget()


def ensure(on: Progress = noop) -> None:
    """Once per process, before yt-dlp is used: the newest version, then imported from it."""
    global _checked
    if not _checked:
        _checked = True
        refresh(on)
    activate()
