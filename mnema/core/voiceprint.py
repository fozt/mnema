"""Voiceprints on ONNX Runtime: a speaker's spans of a track → one vector of the voice.

The model is WeSpeaker's VoxCeleb ResNet34-LM in WeSpeaker's own ONNX export, pinned by revision
and sha256: the checkpoint pyannote wraps (pyannote/wespeaker-voxceleb-resnet34-LM) and FluidAudio
converts to Core ML (wespeaker_v2), so the Mac's voiceprints are of the same model. The graph
takes our numpy kaldi fbank (80 bands, mean-free) and answers a 256-number embedding.

A voiceprint is stored as text: L2-normalized, float16 little-endian, base64. The module imports
without numpy and onnxruntime: heavy work happens inside functions.
"""

from __future__ import annotations

import base64
import binascii
import os
from pathlib import Path
from typing import Any

from . import weights
from .asr_engine import read_wav
from .base import Progress, noop
from .weights import OnnxFile

REPO = "Wespeaker/wespeaker-voxceleb-resnet34-LM"
REVISION = "f0c48c298fd835726c27956a5d617bad7115627e"
MODEL_ID = f"{REPO}@{REVISION}"
ONNX = "voxceleb_resnet34_LM.onnx"
FILES = {
    ONNX: OnnxFile(
        REPO, REVISION, "7bb2f06e9df17cdf1ef14ee8a15ab08ed28e8d0ef5054ee135741560df2ec068"
    ),
}
SR = 16000
DIM = 256
MIN_SPAN_S = 1.0  # shorter spans say little about the voice
MIN_SPEECH_S = 5.0  # less speech of a speaker gives no voiceprint
WINDOW_S = 10.0  # a longer span goes in equal pieces, as FluidAudio's embedSpans

_FRAME, _HOP, _FFT, _MELS = 400, 160, 512, 80
_PREEMPHASIS = 0.97
_LOW_HZ = 20.0


# ─────────────────────────────────────────── the stored form


def encode(vector: Any) -> str:
    """float32[256] → L2 norm 1 → float16 little-endian → base64."""
    import numpy as np

    v = np.asarray(vector, np.float64).reshape(-1)
    norm = float(np.linalg.norm(v))
    if v.shape != (DIM,) or not np.isfinite(norm) or norm == 0:
        raise ValueError(f"a voiceprint is {DIM} finite numbers, not all zero")
    return base64.b64encode((v / norm).astype("<f2").tobytes()).decode("ascii")


def decode(text: str) -> Any:
    """encode() back: float32[256]; ValueError for anything else."""
    import numpy as np

    try:
        raw = base64.b64decode(text, validate=True)
    except binascii.Error as e:
        raise ValueError("a voiceprint is base64") from e
    if len(raw) != DIM * 2:
        raise ValueError(f"a voiceprint is {DIM} float16 numbers")
    return np.frombuffer(raw, "<f2").astype(np.float32)


# ─────────────────────────────────────────── features (kaldi fbank, as pyannote's WeSpeaker)


def _mel_banks() -> Any:
    """Kaldi's mel triangles (20 Hz to Nyquist) over the 257 FFT bins: [80, 257]."""
    import numpy as np

    def mel(hz: Any) -> Any:
        return 1127.0 * np.log(1.0 + hz / 700.0)

    low, high = mel(_LOW_HZ), mel(SR / 2)
    delta = (high - low) / (_MELS + 1)
    left = low + np.arange(_MELS)[:, None] * delta
    center, right = left + delta, left + 2 * delta
    bins = mel(np.arange(_FFT // 2) * SR / _FFT)[None, :]
    banks = np.maximum(0.0, np.minimum((bins - left) / (center - left), (right - bins) / delta))
    return np.pad(banks, ((0, 0), (0, 1)))


_BANKS: Any = None


def fbank(audio: Any) -> Any:
    """Audio [n] float32 16 kHz in [-1..1] → log mel [frames, 80] float32 with the mean over
    time taken away: torchaudio's kaldi.fbank on the int16 scale, 25 ms hamming frames every
    10 ms without padding, dither 0, DC removed, pre-emphasis 0.97, power spectrum of 512."""
    import numpy as np

    global _BANKS
    if _BANKS is None:
        _BANKS = _mel_banks()
    x = np.asarray(audio, np.float64) * 32768
    frames = max(0, 1 + (len(x) - _FRAME) // _HOP)
    if not frames:
        return np.zeros((0, _MELS), np.float32)
    f = x[np.arange(_FRAME)[None, :] + _HOP * np.arange(frames)[:, None]]
    f -= f.mean(axis=1, keepdims=True)
    f -= _PREEMPHASIS * np.concatenate([f[:, :1], f[:, :-1]], axis=1)
    f *= np.hamming(_FRAME)
    spec = np.fft.rfft(f, n=_FFT, axis=1)
    energies = (spec.real**2 + spec.imag**2) @ _BANKS.T
    logs = np.log(np.maximum(energies, np.finfo(np.float32).eps))
    return (logs - logs.mean(axis=0)).astype(np.float32)


# ─────────────────────────────────────────── model files


def _given() -> Path | None:
    folder = os.environ.get("MNEMA_WESPEAKER_ONNX_DIR")
    return Path(folder) if folder else None


def model_dir(on: Progress = noop) -> Path:
    """The folder with FILES: MNEMA_WESPEAKER_ONNX_DIR as is, otherwise the pinned file in the
    cache (downloaded once, ~27 MB)."""
    return weights.ensure("wespeaker", FILES, _given(), on)


def downloaded() -> bool:
    """Whether model_dir() goes without a download."""
    return weights.downloaded("wespeaker", FILES, _given())


# ─────────────────────────────────────────── voiceprints


def _pieces(start: int, end: int, window: int) -> list[tuple[int, int]]:
    """Samples [start, end) in the fewest equal pieces of at most window samples."""
    size = end - start
    count = -(-size // window)
    return [(start + size * i // count, start + size * (i + 1) // count) for i in range(count)]


def _spans(group: list[tuple[float, float]], samples: int) -> list[tuple[int, int]]:
    """A speaker's spans (seconds) → sample ranges within the audio, each ≥ MIN_SPAN_S; none
    when they hold less than MIN_SPEECH_S."""
    out = []
    for start, end in group:
        s, e = max(0, round(start * SR)), min(samples, round(end * SR))
        if e - s >= MIN_SPAN_S * SR:
            out.append((s, e))
    return out if sum(e - s for s, e in out) >= MIN_SPEECH_S * SR else []


class OnnxVoices:
    """Voiceprints of the server and Linux, on ONNX Runtime."""

    model: str = MODEL_ID

    def available(self) -> bool:
        """Whether the packages are installed; the weights come with the first voiceprint."""
        return weights.installed()

    def voices(self, wav: Path, groups: list[list[tuple[float, float]]]) -> list[str | None]:
        """A voiceprint per group of a speaker's spans (seconds): the mean embedding of the
        spans ≥ 1.0 s, each the mean of its pieces; None with less than 5.0 s of them."""
        import numpy as np

        audio = read_wav(wav)
        spans = [_spans(group, len(audio)) for group in groups]
        if not any(spans):
            return [None] * len(groups)
        session = _session()
        window = int(WINDOW_S * SR)
        out: list[str | None] = []
        for group in spans:
            if not group:
                out.append(None)
                continue
            embeddings = []
            for s, e in group:
                parts = [
                    session.run(["embs"], {"feats": fbank(audio[a:b])[None]})[0][0]
                    for a, b in _pieces(s, e, window)
                ]
                embeddings.append(np.mean(parts, axis=0))
            out.append(encode(np.mean(embeddings, axis=0)))
        return out


def _session() -> Any:
    import onnxruntime as ort

    from .backends import _asr_cpu_threads
    from .parakeet import session_options

    return ort.InferenceSession(
        str(model_dir() / ONNX),
        session_options(ort, _asr_cpu_threads()),
        providers=["CPUExecutionProvider"],
    )
