"""Telling the speakers of a track apart and taking their voiceprints, on this machine.

The Mac asks mnema-asr of Mnema.app (Nemotron-3 and FluidAudio's embedding on CoreML); the server
and Linux run Nemotron-3 and WeSpeaker on ONNX Runtime in a recognition process (core/worker.py).
Processing never downloads the Mac's model: it comes with the setting. The server's weights come
with its first such job, inside the worker.
"""

from __future__ import annotations

from pathlib import Path
from typing import Protocol

from ..i18n import _
from . import base
from .base import Progress, noop
from .nemotron import TELLING
from .speakers import Turn

MAC_VOICE_MODEL = "fluidaudio-community1-embedding"  # voiceprints of mnema-asr


class Speakers(Protocol):
    voice_model: str  # id of the model the voiceprints come from: only equal ids are compared

    def available(self) -> bool:
        """The model is here (the Mac) or can be fetched by the job (the server); no download."""
        ...

    def turns(self, wav: Path, *, on: Progress = noop) -> list[Turn]: ...

    def voices(
        self, wav: Path, groups: list[list[tuple[float, float]]], *, on: Progress = noop
    ) -> list[str | None]: ...


def _turns(raw: list) -> list[Turn]:
    found = [Turn(start=float(s), end=float(e), speaker=int(k)) for s, e, k in raw]
    return sorted(found, key=lambda t: (t.start, t.end))


class _MacSpeakers:
    voice_model = MAC_VOICE_MODEL

    def available(self) -> bool:
        from . import mac_helper

        if mac_helper.problem() is not None:
            return False
        return any(m.id == mac_helper.SPEAKERS and m.installed for m in mac_helper.models())

    def turns(self, wav: Path, *, on: Progress = noop) -> list[Turn]:
        from .mac_helper import MacHelper

        on(None, _(TELLING))
        return _turns(MacHelper().diarize(wav, on=on))

    def voices(
        self, wav: Path, groups: list[list[tuple[float, float]]], *, on: Progress = noop
    ) -> list[str | None]:
        from .mac_helper import MacHelper

        return MacHelper().voices(wav, groups, on=on)


class _OnnxSpeakers:
    """Nemotron-3 and WeSpeaker in a recognition process: one job, one process."""

    def __init__(self) -> None:
        from .voiceprint import MODEL_ID

        self.voice_model = MODEL_ID

    def available(self) -> bool:
        from . import weights

        return weights.installed()

    def turns(self, wav: Path, *, on: Progress = noop) -> list[Turn]:
        from .worker import run

        on(None, _(TELLING))
        return _turns(run("diarize", {"wav": str(wav)}, on=on)["turns"])

    def voices(
        self, wav: Path, groups: list[list[tuple[float, float]]], *, on: Progress = noop
    ) -> list[str | None]:
        from .worker import run

        if not groups:
            return []
        payload = {"wav": str(wav), "groups": [[[s, e] for s, e in g] for g in groups]}
        voices = run("voices", payload, on=on)["voices"]
        if len(voices) != len(groups):
            raise ValueError(f"{len(voices)} voiceprints for {len(groups)} speakers")
        return voices


def local_speakers() -> Speakers:
    """This machine's speaker separation: mnema-asr on the Mac, ONNX Runtime elsewhere."""
    return _MacSpeakers() if base.STANDALONE else _OnnxSpeakers()
