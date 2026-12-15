"""The newest yt-dlp for link downloads, ahead of the one installed with Mnema, if any.

Sites (YouTube first) change often and yt-dlp follows within days, while the copy installed with
Mnema waits for a Mnema release. Before a download the newest yt-dlp on PyPI goes to the cache
(the wheels of yt-dlp and of the yt-dlp-ejs it pins, checked against PyPI's sha256) and is
imported instead of the installed one. No network or a failed check leaves what is there. deno,
which YouTube needs, comes the same way when this machine has none: links work in every install.
"""

from __future__ import annotations

import hashlib
import importlib
import importlib.metadata
import logging
import platform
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
_MAX_WHEEL = 100 * 1024 * 1024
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
    on(None, _("Downloading yt-dlp {version}…", version=version))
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
    """Bring the newest yt-dlp from PyPI into the cache when it is newer than ours or we have
    none."""
    installed, cached = _installed(), _cached()
    current = max(installed or "0", cached[0] if cached else "0", key=_key)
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
    """Import yt-dlp from the cache when its version there is newer than the installed one, or
    none is installed."""
    installed, cached = _installed() or "0", _cached()
    if cached is None or _key(cached[0]) <= _key(installed):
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


def cached_deno() -> Path | None:
    found = sorted((folder().parent / "deno").glob("*/deno"), key=lambda p: _key(p.parent.name))
    return found[-1] if found else None


def fetch_deno(on: Progress = noop) -> Path | None:
    """deno of this system from PyPI (the wheel holds the official binary), kept in the cache;
    None when it could not be brought."""
    system = {"Darwin": "macosx", "Linux": "manylinux"}.get(platform.system())
    machine = platform.machine()
    root = folder().parent / "deno"
    try:
        with _client() as client:
            latest = _release(client, "deno")
            version = latest["info"]["version"]
            file = next(
                f
                for f in latest["urls"]
                if system and system in f["filename"] and f["filename"].endswith(f"{machine}.whl")
            )
            on(None, _("Downloading deno for YouTube, only the first time…"))
            root.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(prefix=".new-", dir=root) as tmp:
                _unpack(client, file, Path(tmp))
                binary = next(Path(tmp).glob("*.data/scripts/deno"))
                binary.chmod(0o755)
                target = root / version / "deno"
                target.parent.mkdir(exist_ok=True)
                return binary.replace(target)
    except Exception as e:  # no network, a system without a wheel: node or bun may still do
        logger.info("deno was not brought from PyPI: %s", e or type(e).__name__)
        return None
