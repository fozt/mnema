"""Nemotron-3 Diarization on ONNX Runtime: a track → speaker turns (start, end, speaker).

The graph is the public int8 export of onnx-community, pinned by revision and sha256: one chunk of
log-mel features (Parakeet's front end without per-band normalization) with the frames the model
keeps in memory → speaker logits every 10 ms and the chunk's embeddings. That memory (speaker
cache and FIFO) and the offline schedule live here in numpy.
Cache logic follows transformers' Nemotron3DiarizationSpeakerCache (Apache-2.0).

The module imports without numpy and onnxruntime: heavy work happens inside functions.
"""

from __future__ import annotations

import math
from collections.abc import Callable
from pathlib import Path
from typing import Any

from ..i18n import _
from . import weights
from .asr_engine import read_wav
from .base import Progress, noop
from .weights import OnnxFile

MODEL = "nemotron3"

# Nemotron-3-Diarization (OpenMDW-1.1) exported by onnx-community; MatMulNBits 8-bit weights.
_EXPORT = ("onnx-community/Nemotron-3-Diarization-ONNX", "353b6f8ad2cac3580e982d7fbdf0a010786b0406")
GRAPH = "onnx/model_quantized.onnx"
DATA = "onnx/model_quantized.onnx_data"  # the name the graph refers to, next to it
FILES: weights.Files = {
    GRAPH: OnnxFile(*_EXPORT, "fff7d18c7439c9fdc1c6c4dfec924cb42d3344264ca879780dfaf7ee886e6c1e"),
    DATA: OnnxFile(*_EXPORT, "002d7483e1c865c35c82220fdb378f185ff213c6d35922b38ae421c8ec72c338"),
}

SR = 16000
HOP = 160  # samples per feature frame (10 ms)
SUBSAMPLING = 8  # feature frames per encoder frame
WIDTH = 512  # encoder embedding size
SPEAKERS = 8
# offline schedule of the model (config.json), in encoder frames
CHUNK = 340
RIGHT_CONTEXT = 40
FIFO = 40
UPDATE_PERIOD = 300
# speaker cache policy (streaming_config)
CACHE = 264
_SILENCE_SLOTS = 1  # per speaker
_SCORE_FLOOR = 0.25
_LATEST_BOOST = 0.05
_BUDGET = CACHE // SPEAKERS - _SILENCE_SLOTS
_MIN_POSITIVE = math.floor(_BUDGET * 0.5)
_STRONG = math.floor(_BUDGET * 0.75)
_WEAK = math.floor(_BUDGET * 1.5)
# turns, as FluidAudio's Nemotron3Diarizer.segments
THRESHOLD = 0.5
FRAMES_PER_S = 100
MIN_TURN_FRAMES = 20  # 0.2 s
_MARGIN = 2  # feature frames around a piece: a window reaches 256 samples (1.6 frames) out

TELLING = "Telling speakers apart…"


def _sigmoid(x: Any) -> Any:
    import numpy as np

    return np.exp(-np.logaddexp(0, -x)).astype(np.float32)


class SpeakerCache:
    """The memory between chunks (batch of one): the arrival-order speaker cache and the FIFO of
    the latest encoder frames, both fed to the graph before every chunk."""

    def __init__(self) -> None:
        import numpy as np

        self.embeds = np.zeros((0, WIDTH), np.float32)
        self.probs = np.zeros((0, SPEAKERS), np.float32)
        self.fifo = np.zeros((0, WIDTH), np.float32)
        self.compressed = False

    def frames(self) -> Any:
        """[cache + FIFO, 512]: what the next chunk attends to before its own frames."""
        import numpy as np

        return np.concatenate([self.embeds, self.fifo])

    def update(self, inputs: Any, logits: Any, mask: Any, silence: Any, chunk: int) -> None:
        """Push a processed chunk to the FIFO; when it overflows, at least UPDATE_PERIOD of its
        oldest frames move to the cache, which is compressed to CACHE frames once over it.
        inputs [frames(), chunk + look-ahead]; logits [8 × that, 8]; mask: valid inputs."""
        import numpy as np

        cached, waiting = len(self.embeds), len(self.fifo)
        probs = _sigmoid(logits).reshape(-1, SUBSAMPLING, SPEAKERS).mean(1)
        probs = probs * np.asarray(mask, np.float32)[:, None]
        start = cached + waiting
        fifo = np.concatenate([self.fifo, inputs[start : start + chunk]])
        popped = 0
        if len(fifo) > FIFO:
            popped = min(max(UPDATE_PERIOD, len(fifo) - FIFO), len(fifo))
        if popped:
            # a compressed cache is out of order: only the probabilities kept with it hold
            stored = self.probs if self.compressed else probs[:cached]
            embeds = np.concatenate([self.embeds, fifo[:popped]])
            kept = np.concatenate([stored, probs[cached : cached + popped]])  # FIFO, then chunk
            if len(embeds) > CACHE:
                embeds, kept = _compress(embeds, kept, np.asarray(silence, np.float32))
                self.compressed = True
            self.embeds, self.probs = embeds, kept
            fifo = fifo[popped:]
        self.fifo = fifo


def _frame_scores(probs: Any) -> Any:
    """How much a frame tells about each speaker: −inf where the speaker is silent, and where
    the score is not positive for a speaker with enough positive frames."""
    import numpy as np

    log_p = np.log(np.maximum(probs, _SCORE_FLOOR))
    log_c = np.log(np.maximum(1 - probs, _SCORE_FLOOR))
    scores = log_p - log_c + log_c.sum(1, keepdims=True) - math.log(0.5)
    speech = probs > 0.5
    scores = np.where(speech, scores, -np.inf)
    positive = scores > 0
    enough = positive.sum(0, keepdims=True) >= _MIN_POSITIVE
    return np.where(~positive & speech & enough, -np.inf, scores)


def _boost(scores: Any, count: int, boost: float) -> Any:
    """+boost to the best `count` frames of every speaker."""
    import numpy as np

    top = np.argpartition(-scores, count - 1, axis=0)[:count]
    scores = scores.copy()
    scores[top, np.arange(scores.shape[1])] += boost
    return scores


def _compress(embeds: Any, probs: Any, silence: Any) -> tuple[Any, Any]:
    """The CACHE most telling frames, grouped by speaker and in time order within a speaker;
    every speaker gets a slot of the learned silence embedding."""
    import numpy as np

    frames = len(probs)
    scores = _frame_scores(probs)
    scores[CACHE:] += _LATEST_BOOST  # the frames just popped from the FIFO
    scores = _boost(scores, _STRONG, -2.0 * math.log(0.5))
    scores = _boost(scores, _WEAK, -math.log(0.5))
    scores = np.concatenate([scores, np.full((_SILENCE_SLOTS, SPEAKERS), np.inf, np.float32)])
    embeds = np.concatenate([embeds, silence[None]])
    probs = np.concatenate([probs, np.zeros((1, SPEAKERS), np.float32)])
    scored = frames + _SILENCE_SLOTS
    flat = scores.T.reshape(-1)  # speaker by speaker
    top = np.argpartition(-flat, CACHE - 1)[:CACHE]
    sentinel = scored * SPEAKERS
    top = np.sort(np.where(flat[top] == -np.inf, sentinel, top))
    index = np.where(top == sentinel, frames, np.minimum(top % scored, frames))
    return embeds[index], probs[index]


def _probabilities(
    session: Any, mel: Callable[[int, int], Any], frames: int, length: int, on: Progress = noop
) -> Any:
    """Speaker probabilities [length, 8] of a recording of `frames` feature frames (`length`
    valid), chunk by chunk as the offline forward of transformers; mel(a, b) → [b - a, 128]."""
    import numpy as np

    encoder_frames = -(-frames // SUBSAMPLING)
    valid = np.arange(encoder_frames) * SUBSAMPLING < length
    cache = SpeakerCache()
    starts = range(0, encoder_frames, CHUNK)
    out = []
    for i, start in enumerate(starts, 1):
        end = min(start + CHUNK, encoder_frames)
        stop = min(end + RIGHT_CONTEXT, encoder_frames)
        feats = mel(start * SUBSAMPLING, min(stop * SUBSAMPLING, frames))
        cached = cache.frames()
        mask = np.concatenate([np.ones(len(cached), bool), valid[start:stop]])
        logits, chunk, silence = session.run(
            ["logits", "chunk_embeds", "silence_embeds"],
            {
                "input_features": np.ascontiguousarray(feats[None], np.float32),
                "cached_embeds": np.ascontiguousarray(cached[None], np.float32),
                "attention_mask": mask[None].astype(np.int64),
            },
        )
        cache.update(np.concatenate([cached, chunk[0]]), logits[0], mask, silence, end - start)
        first = len(cached) * SUBSAMPLING
        out.append(logits[0, first : first + (end - start) * SUBSAMPLING])
        on(i / len(starts), _(TELLING))
    return _sigmoid(np.concatenate(out)[:length])


def _mel_reader(audio: Any) -> tuple[Callable[[int, int], Any], int, int]:
    """Unnormalized log-mel frames of a recording by piece, equal to the whole-recording pass
    (a whole hour at once would take gigabytes): (mel(a, b) → [b - a, 128], frames, valid)."""
    from .parakeet import features

    n = len(audio)

    def mel(first: int, last: int) -> Any:
        lo = max(0, (first - _MARGIN) * HOP)
        hi = min(n, (last + _MARGIN) * HOP)
        feats, _valid = features(audio[lo:hi], normalize=False)
        skip = first - lo // HOP
        return feats[0, :, skip : skip + last - first].T

    return mel, 1 + n // HOP, max(1, n // HOP)


def _segments(probs: Any) -> list[tuple[float, float, int]]:
    """Probabilities [frames, 8] → (start, end, speaker) where the speaker is above THRESHOLD
    for at least 0.2 s, by start."""
    import numpy as np

    active = np.pad(probs > THRESHOLD, ((1, 1), (0, 0))).astype(np.int8)
    edges = np.diff(active, axis=0)
    turns: list[tuple[float, float, int]] = []
    for speaker in range(probs.shape[1]):
        starts = np.flatnonzero(edges[:, speaker] == 1)
        ends = np.flatnonzero(edges[:, speaker] == -1)
        turns += [
            (int(a) / FRAMES_PER_S, int(b) / FRAMES_PER_S, speaker)
            for a, b in zip(starts, ends, strict=True)
            if b - a >= MIN_TURN_FRAMES
        ]
    return sorted(turns, key=lambda t: (t[0], t[2]))


# ─────────────────────────────────────────── model files


def _given() -> Path | None:
    from .settings import RuntimeSettings

    return RuntimeSettings().nemotron_onnx_dir


def model_dir(on: Progress = noop) -> Path:
    """The folder with FILES: MNEMA_NEMOTRON_ONNX_DIR as is, otherwise the pinned files in the
    cache (downloaded once, ~120 MB)."""
    return weights.ensure(MODEL, FILES, _given(), on)


def downloaded() -> bool:
    """Whether model_dir() goes without a download."""
    return weights.downloaded(MODEL, FILES, _given())


class OnnxNemotron:
    """Speaker turns of the server and Linux: Nemotron-3 on ONNX Runtime. The model is
    downloaded by the first job that needs it."""

    id: str = MODEL

    def available(self) -> bool:
        return weights.installed()

    def turns(self, wav: Path, *, on: Progress = noop) -> list[tuple[float, float, int]]:
        audio = read_wav(wav)
        if len(audio) < MIN_TURN_FRAMES * HOP:
            return []
        folder = model_dir(on)
        on(None, _(TELLING))
        import onnxruntime as ort

        from .backends import _asr_cpu_threads
        from .parakeet import session_options

        session = ort.InferenceSession(
            str(folder / GRAPH),
            session_options(ort, _asr_cpu_threads()),
            providers=["CPUExecutionProvider"],
        )
        mel, frames, length = _mel_reader(audio)
        return _segments(_probabilities(session, mel, frames, length, on))
