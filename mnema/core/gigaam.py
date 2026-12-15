"""GigaAM-v4 on ONNX Runtime: a Russian or English track → words with times.

The graphs are a public ONNX export of the e2e RNN-T (text with punctuation and numbers), pinned
by revision and sha256: the encoder takes our numpy log-mel features, the greedy RNN-T decoder
steps through the decoder (an LSTM) and the joint. Tracks go in windows of speech up to ~25 s
(silero, core/vad.py); silence is never sent: on short noise the model says "Okay.".

The module imports without numpy and onnxruntime: heavy work happens inside functions.
"""

from __future__ import annotations

import re
import threading
from pathlib import Path
from typing import Any

from ..i18n import _
from . import vad, weights
from .asr_engine import Word, group_speech, read_wav
from .base import Progress, noop
from .models import Segment
from .parakeet import read_vocab, session_options, timed_words
from .weights import OnnxFile

MODEL = "gigaam-v4"
LANGS = frozenset({"ru", "en"})

_EXPORT = ("istupakov/gigaam-v4-onnx", "fd46e027c4be9f94f56d2aa53443aacf7dad340d")
ENCODER = "v4_rnnt_encoder.int8.onnx"
DECODER = "v4_rnnt_e2e_decoder.onnx"
JOINT = "v4_rnnt_e2e_joint.onnx"
VOCAB = "v4_rnnt_e2e_vocab.txt"
ONNX_FILES = {
    ENCODER: OnnxFile(*_EXPORT, "3abfdcb3eb0d5577b217c3e5ccb7ce7a758aa3d44e8f4b5e3ebe27d03d39c157"),
    DECODER: OnnxFile(*_EXPORT, "96f20b9d08dc73cade6fff548d430a531927fb427ed630a8fbf5d6cfc5256852"),
    JOINT: OnnxFile(*_EXPORT, "9e7bc2bd45894466793dfae330a332b9cd1b8ec4ba00b270fe3cc2d71bbf7d55"),
    VOCAB: OnnxFile(*_EXPORT, "4af4f59269ff664ea6a55838b12fa0cb5e07bd5e019202b4d38b3fbc9275e923"),
}
SR = 16000
FRAME_S = 0.04  # encoder frame: 10 ms feature hop × subsampling 4
WINDOW_S = 25.0
PAUSE_S = 1.0  # joined across a longer pause, the model loses words
CONTEXT_S = 0.5  # audio around a window, never past the middle of the pause before its neighbour

_N_FFT, _HOP, _MELS = 320, 160, 64
_STATE = (1, 1, 320)  # LSTM state of the decoder
_TOKEN_FRAMES = 8  # the longest token
_MAX_SYMBOLS = 10  # tokens on one frame before the decoder moves on


# ─────────────────────────────────────────── features (log-mel, as gigaam's FeatureExtractor)


def mel_filters() -> Any:
    """HTK mel triangles without normalization (as torchaudio): [64, 161]."""
    import numpy as np

    freqs = np.linspace(0, SR / 2, _N_FFT // 2 + 1)
    top = 2595 * np.log10(1 + SR / 2 / 700)
    points = 700 * (10 ** (np.linspace(0, top, _MELS + 2) / 2595) - 1)
    steps = np.diff(points)
    slopes = points[:, None] - freqs[None, :]
    down, up = -slopes[:-2] / steps[:-1, None], slopes[2:] / steps[1:, None]
    return np.maximum(0, np.minimum(down, up)).astype(np.float32)


_MEL: Any = None


def features(audio: Any) -> Any:
    """Audio [n] float32 16 kHz (at least 320 samples) → features [1, 64, T] float32."""
    import numpy as np

    global _MEL
    if _MEL is None:
        _MEL = mel_filters()
    x = np.asarray(audio, np.float32)
    frames = 1 + (len(x) - _N_FFT) // _HOP
    index = np.arange(_N_FFT)[None, :] + _HOP * np.arange(frames)[:, None]
    window = np.hanning(_N_FFT + 1)[:-1].astype(np.float32)
    spec = np.fft.rfft(x[index] * window, axis=1)
    power = (spec.real**2 + spec.imag**2).astype(np.float32)
    return np.log(np.clip(power @ _MEL.T, 1e-9, 1e9)).T[None].astype(np.float32)


# ─────────────────────────────────────────── greedy RNN-T


def greedy_rnnt(
    frames: int, *, joint: Any, step: Any, blank: int, max_symbols: int = _MAX_SYMBOLS
) -> list[tuple[int, int]]:
    """Greedy RNN-T pass → (token, frame): a blank moves to the next frame, a token goes to the
    decoder and stays, at most max_symbols tokens on a frame. joint(t) → logits; step(token)
    updates the decoder state."""
    out: list[tuple[int, int]] = []
    for t in range(frames):
        for _symbol in range(max_symbols):
            token = int(joint(t).argmax())
            if token == blank:
                break
            out.append((token, t))
            step(token)
    return out


def token_times(tokens: list[tuple[str, int]]) -> list[tuple[str, float, float]]:
    """Tokens (piece, frame) → (piece, start, end) in seconds. The model gives no durations: a
    token lasts until the next one, at most Parakeet's longest, 0.32 s, so replies break at the
    same pauses. One rule with the Mac (Transducer.times)."""
    times = []
    for i, (piece, frame) in enumerate(tokens):
        following = tokens[i + 1][1] if i + 1 < len(tokens) else frame + _TOKEN_FRAMES
        end = min(max(following, frame + 1), frame + _TOKEN_FRAMES)
        times.append((piece, frame * FRAME_S, end * FRAME_S))
    return times


# On a click or a breath the model answers with one of these; "окей" said in Russian it writes in
# Cyrillic.
_NOISE = frozenset("okay ok yeah yes yep oh ohh uh um mm hmm sure true perfect see she".split())


def tidy(segments: list[Segment], lang: str | None) -> list[Segment]:
    """In Russian speech, drops the replies that are only such answers."""
    if lang != "ru":
        return segments

    def noise(text: str) -> bool:
        words = re.findall(r"\w+", text.lower())
        return bool(words) and all(w in _NOISE for w in words)

    return [s for s in segments if not noise(s.text)]


# ─────────────────────────────────────────── model files


def available() -> bool:
    """Whether everything GigaAM needs is installed (without importing modules or weights)."""
    return weights.installed()


def _given() -> Path | None:
    from .settings import RuntimeSettings

    return RuntimeSettings().gigaam_onnx_dir


def model_dir(on: Progress = noop) -> Path:
    """The folder with ONNX_FILES: MNEMA_GIGAAM_ONNX_DIR as is, otherwise the pinned files in
    the cache (downloaded once, ~255 MB)."""
    return weights.ensure(MODEL, ONNX_FILES, _given(), on)


def downloaded() -> bool:
    """Whether model_dir() goes without a download."""
    return weights.downloaded(MODEL, ONNX_FILES, _given())


# ─────────────────────────────────────────── model


class OnnxModel:
    """The three GigaAM graphs and the vocabulary: an audio window → timed words."""

    def __init__(self, folder: Path, threads: int) -> None:
        import onnxruntime as ort

        def session(name: str, threads: int) -> Any:
            return ort.InferenceSession(
                str(folder / name),
                session_options(ort, threads),
                providers=["CPUExecutionProvider"],
            )

        self.encoder = session(ENCODER, threads)
        self.decoder = session(DECODER, 1)
        self.joint = session(JOINT, 1)
        self.pieces = read_vocab(folder / VOCAB)
        self.blank = self.pieces.index("<blk>")

    def words(self, audio: Any, offset: float = 0.0) -> list[Word]:
        """A window (≤ ~30 s) → its words, timed from offset (seconds)."""
        import numpy as np

        feats = features(audio)
        enc, enc_len = self.encoder.run(
            ["encoded", "encoded_len"],
            {"audio_signal": feats, "length": np.array([feats.shape[2]], np.int64)},
        )
        emitted = self._decode(enc[0, :, : int(enc_len[0])])
        return timed_words(token_times([(self.pieces[i], t) for i, t in emitted]), offset)

    def _decode(self, enc: Any) -> list[tuple[int, int]]:
        """Greedy RNN-T from blank and a zero state; the decoder runs, and its new state is
        taken, only after an emitted token."""
        import numpy as np

        state = [np.zeros(_STATE, np.float32), np.zeros(_STATE, np.float32)]
        predicted: list[Any] = [None]

        def step(token: int) -> None:
            out, state[0], state[1] = self.decoder.run(
                ["dec", "h", "c"],
                {"x": np.array([[token]], np.int64), "h.1": state[0], "c.1": state[1]},
            )
            predicted[0] = out.transpose(0, 2, 1)

        def joint(t: int) -> Any:
            frame = np.ascontiguousarray(enc[None, :, t : t + 1])
            return self.joint.run(["joint"], {"enc": frame, "dec": predicted[0]})[0].reshape(-1)

        step(self.blank)
        return greedy_rnnt(enc.shape[1], joint=joint, step=step, blank=self.blank)


_LOCK = threading.Lock()
_MODEL: OnnxModel | None = None


def model(on: Progress = noop) -> OnnxModel:
    """One model per process (lazy, under a lock), as parakeet.model()."""
    global _MODEL
    with _LOCK:
        if _MODEL is None:
            folder = model_dir(on)
            on(None, _("Loading the recognition model…"))
            from .backends import _asr_cpu_threads

            _MODEL = OnnxModel(folder, _asr_cpu_threads())
        return _MODEL


def release() -> None:
    """Free this process's model; the next call loads it again."""
    global _MODEL
    with _LOCK:
        _MODEL = None


def windows(speech: list[tuple[int, int]], samples: int) -> list[tuple[int, int]]:
    """Speech spans → windows up to ~WINDOW_S, joined across pauses ≤ PAUSE_S, with a little
    audio around each; two windows never share audio, so no word comes twice."""
    context = int(CONTEXT_S * SR)
    spans = group_speech(speech, int(WINDOW_S * SR), int(PAUSE_S * SR))
    out: list[tuple[int, int]] = []
    for i, (s, e) in enumerate(spans):
        before = (spans[i - 1][1] + s) // 2 if i else 0
        after = (e + spans[i + 1][0]) // 2 if i + 1 < len(spans) else samples
        out.append((max(before, s - context), min(after, e + context)))
    return out


class OnnxGigaam:
    """GigaAM-v4 of the server and Linux, on ONNX Runtime."""

    id: str = "gigaam"
    model: str = MODEL
    langs: frozenset[str] = LANGS

    def available(self) -> bool:
        return available()

    def words(self, wav: Path, *, on: Progress = noop) -> list[Word]:
        recognizer = model(on)
        audio = read_wav(wav)
        on(None, _("Looking for speech…"))
        spans = windows(self._speech(audio, WINDOW_S), len(audio))
        on(None, _("Recognizing…"))
        words: list[Word] = []
        for i, (s, e) in enumerate(spans, 1):
            words += recognizer.words(audio[s:e], offset=s / SR)
            on(i / len(spans), _("Recognizing…"))
        return words

    def speech(self, wav: Path, *, max_s: float) -> list[tuple[int, int]]:
        return self._speech(read_wav(wav), max_s)

    @staticmethod
    def _speech(audio: Any, max_s: float) -> list[tuple[int, int]]:
        found = vad.speech_timestamps(audio, max_speech_duration_s=max_s)
        return [(int(x["start"]), int(x["end"])) for x in found]
