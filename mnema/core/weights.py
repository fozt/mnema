"""Pinned model files: a public export → a folder in the cache, checked by sha256.

A set of files is {file name: OnnxFile}; another file or revision is another folder, so an update
never mixes with what an earlier version downloaded.
"""

from __future__ import annotations

import errno
import fcntl
import hashlib
import logging
import shutil
from collections.abc import Mapping
from pathlib import Path
from typing import NamedTuple

from ..i18n import _
from .base import MediaError, Progress, cache_home, noop

logger = logging.getLogger(__name__)

DOWNLOAD_FAILED = "Could not download the recognition model. Check the connection and try again"
NO_SPACE = "Not enough disk space for the recognition model"
DOWNLOADING = "Downloading the recognition model, only the first time…"


class OnnxFile(NamedTuple):
    repo: str
    revision: str
    sha256: str


Files = Mapping[str, OnnxFile]


def installed() -> bool:
    """Whether the packages of an ONNX recognizer are here (without importing them)."""
    import importlib.util

    return all(
        importlib.util.find_spec(m) is not None for m in ("onnxruntime", "numpy", "huggingface_hub")
    )


def cached(model: str, files: Files) -> Path:
    """The cache folder of exactly these pins."""
    pins = "".join(f"{name} {f.repo} {f.revision} {f.sha256}\n" for name, f in files.items())
    return cache_home() / "mnema" / model / hashlib.sha256(pins.encode()).hexdigest()[:16]


def downloaded(model: str, files: Files, given: Path | None) -> bool:
    """Whether ensure() goes without a download: a given folder (ensure checks it) or the
    pinned files already in the cache."""
    if given is not None:
        return True
    return all((cached(model, files) / name).is_file() for name in files)


def ensure(model: str, files: Files, given: Path | None, on: Progress = noop) -> Path:
    """The folder with the files: the given one as is, otherwise the pinned files in the cache
    (downloaded once). A file gets there only after its sha256 matched: the download lands next
    to it first, so one cut short or never checked is not taken."""
    if given is not None:
        folder = given.expanduser()
        for name in files:
            if not (folder / name).is_file():
                raise MediaError(_("No {name} in {folder}", name=name, folder=folder))
        return folder
    folder = cached(model, files)
    if all((folder / name).is_file() for name in files):
        return folder
    on(None, _(DOWNLOADING))
    try:
        _fetch(folder, files)
    except OSError as e:  # the cache: no space, read-only, another owner after a reinstall
        logger.warning("could not place the recognition model in %s: %s", folder, e)
        raise MediaError(_(NO_SPACE) if e.errno == errno.ENOSPC else _(DOWNLOAD_FAILED)) from e
    return folder


def _fetch(folder: Path, files: Files) -> None:
    staging = folder.with_name(f".{folder.name}.partial")
    staging.mkdir(parents=True, exist_ok=True)
    with (staging.parent / f".{folder.name}.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)  # one download at a time: jobs of the server, the Mac
        for name, file in files.items():
            if (folder / name).is_file():  # checked earlier, maybe by another job
                continue
            path = _download(name, file, staging)
            if _sha256(path) != file.sha256:
                path.unlink(missing_ok=True)
                raise MediaError(_("The recognition model did not download correctly. Try again"))
            (folder / name).parent.mkdir(parents=True, exist_ok=True)  # a name may hold a folder
            path.replace(folder / name)
        shutil.rmtree(staging, ignore_errors=True)


def _download(name: str, file: OnnxFile, staging: Path) -> Path:
    """One file of the pinned revision into staging (huggingface_hub: proxy, token, resuming);
    the network, HTTP and offline mode refuse in the user's words."""
    try:
        import httpx
        import huggingface_hub
        from huggingface_hub.errors import EntryNotFoundError
    except ImportError as e:
        logger.warning("huggingface_hub is missing")
        raise MediaError(_("Mnema is not fully installed. Reinstall it")) from e
    try:
        return Path(
            huggingface_hub.hf_hub_download(
                file.repo, name, revision=file.revision, local_dir=staging
            )
        )
    except (OSError, EntryNotFoundError, httpx.HTTPError) as e:
        logger.warning("could not download %s of %s: %s", name, file.repo, e)
        no_space = isinstance(e, OSError) and e.errno == errno.ENOSPC
        raise MediaError(_(NO_SPACE) if no_space else _(DOWNLOAD_FAILED)) from e


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as f:
        while block := f.read(1 << 20):
            digest.update(block)
    return digest.hexdigest()
