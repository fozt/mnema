"""Voiceprints on ONNX Runtime (mnema/core/voiceprint.py): kaldi fbank, the stored form of a
voiceprint, which spans of a speaker make one. The session is a fake of the real graph; no
model or network."""

from __future__ import annotations

import base64
import wave
from pathlib import Path

import numpy as np
import pytest

from mnema.core import voiceprint
from tests import onnx_stubs

FIXTURES = Path(__file__).parent / "fixtures"
FBANK_FIXTURE = FIXTURES / "voiceprint-fbank-v1.npz"
SR = 16000


@pytest.mark.skipif(
    not FBANK_FIXTURE.exists(), reason="scripts/voiceprint_reference.py has not been run yet"
)
@pytest.mark.parametrize("name", ["long", "short"])
def test_fbank_matches_the_torchaudio_reference(name) -> None:
    """numpy fbank = torchaudio's kaldi fbank with pyannote's WeSpeaker settings, mean-free."""
    ref = np.load(FBANK_FIXTURE)
    feats = voiceprint.fbank(ref[f"{name}_pcm"].astype(np.float32) / 32768)
    assert feats.dtype == np.float32 and feats.shape == ref[f"{name}_fbank"].shape
    assert float(np.abs(feats - ref[f"{name}_fbank"]).max()) < 1e-3


def _tones(*hz: float, seconds: float = 0.5) -> np.ndarray:
    t = np.arange(int(seconds * SR)) / SR
    return np.concatenate([0.3 * np.sin(2 * np.pi * f * t) for f in hz]).astype(np.float32)


def test_fbank_frames_bands_and_level() -> None:
    """25 ms frames every 10 ms without padding, 80 bands with zero mean over time; a higher
    tone lands in a higher band; the level of the audio does not matter."""
    audio = _tones(500, 3000)
    feats = voiceprint.fbank(audio)
    assert feats.shape == (1 + (len(audio) - 400) // 160, 80)
    assert np.abs(feats.mean(axis=0)).max() < 1e-4
    low, high = feats[5].argmax(), feats[-5].argmax()
    assert high > low + 20
    np.testing.assert_allclose(voiceprint.fbank(audio * 0.1), feats, atol=1e-3)


# ─────────────────────────────────────────── the stored form


def test_a_voiceprint_is_a_unit_float16_vector_in_base64() -> None:
    """256 numbers → L2 norm 1 → float16 little-endian (512 bytes) → base64; decode gives the
    unit vector back, whatever the length of the vector given."""
    rng = np.random.default_rng(1)
    vector = rng.normal(size=256).astype(np.float32) * 7
    text = voiceprint.encode(vector)
    assert isinstance(text, str) and len(text) == 684
    assert len(base64.b64decode(text)) == 512
    back = voiceprint.decode(text)
    assert back.dtype == np.float32 and back.shape == (256,)
    assert float(np.linalg.norm(back)) == pytest.approx(1.0, abs=1e-3)
    np.testing.assert_allclose(back, vector / np.linalg.norm(vector), atol=1e-3)
    assert voiceprint.encode(vector / 7) == text


def test_a_broken_voiceprint_is_refused() -> None:
    with pytest.raises(ValueError):
        voiceprint.decode(base64.b64encode(b"\0" * 100).decode())
    with pytest.raises(ValueError):
        voiceprint.decode("not base64!")
    with pytest.raises(ValueError):
        voiceprint.encode(np.ones(128, np.float32))
    with pytest.raises(ValueError):
        voiceprint.encode(np.zeros(256, np.float32))


# ─────────────────────────────────────────── voiceprints of speakers on a fake session


@pytest.fixture
def model_dir(monkeypatch, tmp_path):
    """Ready model files (MNEMA_WESPEAKER_ONNX_DIR): a fake of the graph."""
    folder = tmp_path / "onnx"
    folder.mkdir()
    for name in voiceprint.FILES:
        (folder / name).write_bytes(b"graph")
    monkeypatch.setenv("MNEMA_WESPEAKER_ONNX_DIR", str(folder))
    return folder


def _wav(path: Path, seconds: float) -> Path:
    noise = np.random.default_rng(0).normal(0, 3000, int(seconds * SR)).astype("<i2")
    with wave.open(str(path), "wb") as w:
        w.setparams((1, 2, SR, 0, "NONE", "not compressed"))
        w.writeframes(noise.tobytes())
    return path


def _embedding(frames: int) -> np.ndarray:
    """What the fake graph answers for a piece: tells pieces apart by their length."""
    out = np.zeros(256, np.float32)
    out[0], out[1] = frames, 100.0
    return out


def _install(monkeypatch, fed: list[int]):
    def run(feeds: dict) -> dict:
        x = feeds["feats"]
        assert x.dtype == np.float32 and x.ndim == 3 and x.shape[0] == 1 and x.shape[2] == 80
        fed.append(x.shape[1])
        return {"embs": _embedding(x.shape[1])[None]}

    return onnx_stubs.install(monkeypatch, voxceleb=run)


def _frames(seconds: float) -> int:
    return 1 + (round(seconds * SR) - 400) // 160


def test_a_voiceprint_comes_from_the_long_spans_of_a_speaker(monkeypatch, tmp_path, model_dir):
    """Spans under 1.0 s are dropped; a speaker with less than 5.0 s left has no voiceprint; a
    span longer than 10 s goes in equal pieces; the voiceprint is the mean of the spans, each
    the mean of its pieces."""
    fed: list[int] = []
    _install(monkeypatch, fed)
    groups = [
        [(0.0, 0.9), (1.0, 4.0), (5.0, 7.5)],  # 5.5 s of long spans
        [(8.0, 8.9), (9.0, 9.9), (10.0, 10.9), (11.0, 11.9), (12.0, 12.9), (13.0, 13.9)],
        [(14.0, 18.5)],  # 4.5 s
        [(30.0, 55.0)],  # 25 s: three pieces of 8.33 s
        [(56.0, 61.0)],  # past the end of the audio: 4 s of it
    ]
    voices = voiceprint.OnnxVoices().voices(_wav(tmp_path / "a.wav", 60.0), groups)

    assert voices[1:3] == [None, None] and voices[4] is None
    piece = _frames(25 / 3)
    assert fed == [_frames(3.0), _frames(2.5), piece, piece, piece]
    first = (_embedding(_frames(3.0)) + _embedding(_frames(2.5))) / 2
    np.testing.assert_allclose(
        voiceprint.decode(voices[0]), first / np.linalg.norm(first), atol=1e-3
    )
    long = _embedding(piece)
    np.testing.assert_allclose(voiceprint.decode(voices[3]), long / np.linalg.norm(long), atol=1e-3)


def test_too_little_speech_needs_no_model(monkeypatch, tmp_path):
    """No speaker has enough speech: nothing is loaded or downloaded."""
    monkeypatch.setenv("MNEMA_WESPEAKER_ONNX_DIR", str(tmp_path / "missing"))
    ort = onnx_stubs.install(monkeypatch, voxceleb=lambda feeds: {})
    voices = voiceprint.OnnxVoices().voices(
        _wav(tmp_path / "a.wav", 10.0), [[(0.0, 3.0)], [(4.0, 4.5)], []]
    )
    assert voices == [None, None, None]
    assert ort.sessions == []
