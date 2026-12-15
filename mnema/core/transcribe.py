"""Transcription: pick a backend and recognize, in a separate process."""

from __future__ import annotations

from pathlib import Path

from ..i18n import _
from . import base
from .backends import (
    AUTO,
    CloudBackend,
    NoCloudKey,
    engine,
    is_cloud,
    not_installed,
    select_backend,
)
from .base import MediaError, Progress, noop
from .models import Transcript
from .probe import probe
from .settings import requested_asr_threads


def transcribe(
    src: Path,
    *,
    backend: str = AUTO,
    model: str | None = None,
    lang: str | None = None,
    on: Progress = noop,
) -> Transcript:
    """Recognize in a separate process, so all ASR memory is freed before the result returns:
    a Python child, on the Mac mnema-asr itself. The cloud key goes with the job through the
    pipe: the process cannot tell whose it is."""
    from .worker import run

    payload = {
        "src": str(src.resolve()),
        "backend": str(backend),
        "model": model,
        "lang": lang,
        "threads": requested_asr_threads(),
    }
    if is_cloud(backend):
        from ..llm.config import LLMSettings

        payload["key"] = LLMSettings().asr_api_key
        if not payload["key"]:
            raise NoCloudKey
    if backend != AUTO and not select_backend(backend, model=model).available():
        found = engine(backend)
        title = found.title if found is not None else backend
        raise MediaError(not_installed(title))
    if base.STANDALONE and not is_cloud(backend):
        select_backend(backend, model=model, lang=lang)  # refuses before the audio is read
        # mnema-asr is the recognition process: no Python child in between
        return _transcribe(src, backend=backend, model=model, lang=lang, on=on)
    return Transcript.model_validate(run("transcribe", payload, on=on))


def _transcribe(
    src: Path,
    *,
    backend: str = AUTO,
    model: str | None = None,
    lang: str | None = None,
    key: str | None = None,
    on: Progress = noop,
) -> Transcript:
    """Worker body: pick the engine and recognize.

    A given language picks the local engine under automatic choice, cleans the replies and is
    told to Cohere and the cloud. Without one Parakeet names it from a sample, and the cloud
    detects it itself and tells short windows the one the longer ones leave no doubt about.
    """
    info = probe(src)
    if not info.has_audio:
        raise MediaError(_("The file has no audio track: {name}", name=src.name))
    be = select_backend(backend, model=model, lang=lang)
    if isinstance(be, CloudBackend):
        be.key = key
    tr = be.run(src, lang=lang, total_duration=info.duration, on=on)
    tr.engine = tr.engine or be.name
    return tr
