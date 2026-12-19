"""Nemotron-3 speaker turns on ONNX Runtime (mnema/core/nemotron.py): the front end, the speaker
cache and FIFO of the offline schedule, turns from probabilities, model files. The session is a
fake of the real graph; no model or network."""

from __future__ import annotations

import hashlib
import wave
from pathlib import Path

import numpy as np
import pytest

from mnema.core import nemotron
from mnema.core import parakeet as pk
from tests import onnx_stubs

FIXTURES = Path(__file__).parent / "fixtures"
# transformers' NemotronAsrStreamingFeatureExtractor on the pcm of parakeet-features-v1.npz
# (scripts/nemotron_reference.py features)
REFERENCE_FEATURES = FIXTURES / "nemotron-features-v1.npz"
# transformers' speaker cache over the offline schedule (scripts/nemotron_reference.py cache)
REFERENCE_CACHE = FIXTURES / "nemotron-cache-v1.npz"
SR = 16000
SILENCE = -100.0  # the fake graph's silence embedding


# ─────────────────────────────────────────── features


@pytest.mark.parametrize("name", ["long", "short"])
def test_features_without_normalization_are_the_normalized_ones_before_normalizing(name) -> None:
    ref = np.load(FIXTURES / "parakeet-features-v1.npz")
    pcm = ref[f"{name}_pcm"].astype(np.float32) / 32768
    raw, length = pk.features(pcm, normalize=False)
    assert length == int(ref[f"{name}_length"])
    assert not raw[0, :, length:].any()
    valid = raw[0, :, :length].astype(np.float64)
    mean = valid.mean(1, keepdims=True)
    std = np.sqrt(((valid - mean) ** 2).sum(1, keepdims=True) / max(length - 1, 1))
    normalized = (valid - mean) / (std + 1e-5)
    assert float(np.abs(normalized - pk.features(pcm)[0][0, :, :length]).max()) < 1e-4
    assert float(np.abs(normalized - ref[f"{name}_features"][:, :length]).max()) < 1e-3


@pytest.mark.parametrize("name", ["long", "short"])
def test_features_match_the_nemotron_front_end(name) -> None:
    ref = np.load(REFERENCE_FEATURES)
    pcm = np.load(FIXTURES / "parakeet-features-v1.npz")[f"{name}_pcm"].astype(np.float32) / 32768
    raw, _length = pk.features(pcm, normalize=False)
    assert raw[0].T.shape == ref[f"{name}_features"].shape
    assert float(np.abs(raw[0].T - ref[f"{name}_features"]).max()) < 1e-3


# ─────────────────────────────────────────── speaker cache and FIFO


def _frames(first: int, count: int) -> np.ndarray:
    """Embeddings that tell the frames apart: frame i is all i."""
    return np.repeat(np.arange(first, first + count, dtype=np.float32)[:, None], 512, axis=1)


def _push(cache, chunk: np.ndarray, probs: np.ndarray) -> None:
    """One step as the offline loop makes it: the cached frames and the chunk went through the
    graph, which gave these speaker probabilities to every frame of the input."""
    inputs = np.concatenate([cache.frames(), chunk])
    assert len(probs) == len(inputs)
    logits = np.repeat(np.log(probs / (1 - probs)), 8, axis=0).astype(np.float32)
    mask = np.ones(len(inputs), bool)
    cache.update(inputs, logits, mask, np.full(512, SILENCE, np.float32), len(chunk))


def _quiet(n: int) -> np.ndarray:
    return np.full((n, 8), 0.01, np.float32)


def test_frames_wait_in_the_fifo_until_it_overflows() -> None:
    cache = nemotron.SpeakerCache()
    _push(cache, _frames(0, 30), _quiet(30))
    assert len(cache.embeds) == 0
    assert cache.frames()[:, 0].tolist() == list(range(30))


def test_an_overflowing_fifo_moves_at_least_the_update_period_to_the_cache() -> None:
    """340 frames: the oldest 300 go to the cache, the newest 40 stay in the FIFO; fewer than
    300 waiting: all of them go."""
    cache = nemotron.SpeakerCache()
    _push(cache, _frames(0, 30), _quiet(30))
    _push(cache, _frames(30, 30), _quiet(60))
    assert cache.embeds[:, 0].tolist() == list(range(60))
    assert len(cache.fifo) == 0

    cache = nemotron.SpeakerCache()
    rng = np.random.default_rng(0)
    probs = _quiet(340)
    probs[:150, 0] = rng.uniform(0.6, 0.99, 150)
    _push(cache, _frames(0, 340), probs)
    assert cache.fifo[:, 0].tolist() == list(range(300, 340))
    assert len(cache.embeds) == nemotron.CACHE


def test_a_full_cache_keeps_264_frames_grouped_by_speaker_with_a_silence_slot_each() -> None:
    rng = np.random.default_rng(1)
    probs = _quiet(340)
    probs[:150, 0] = rng.uniform(0.6, 0.99, 150)
    probs[150:300, 1] = rng.uniform(0.6, 0.99, 150)
    cache = nemotron.SpeakerCache()
    _push(cache, _frames(0, 340), probs)
    kept = cache.embeds[:, 0]
    assert len(kept) == 264
    silence = np.flatnonzero(kept == SILENCE)
    assert len(silence) == 8  # one slot for each of the 8 speakers
    groups = np.split(kept, silence + 1)[:-1]  # each group ends with its speaker's silence slot
    for speaker, group in enumerate(groups):
        frames = group[:-1].astype(int)
        assert (np.diff(frames) > 0).all()  # in time order within a speaker
        assert (probs[frames, speaker] > 0.5).all()  # only that speaker's speech
    assert len(groups[0]) > 1 and len(groups[1]) > 1
    assert all(len(g) == 1 for g in groups[2:])

    # the cache stays at 264 as more chunks come
    more = _quiet(len(cache.frames()) + 340)
    more[-340:, 1] = 0.9
    _push(cache, _frames(340, 340), more)
    assert len(cache.embeds) == 264 and len(cache.fifo) == 40


def test_the_cache_keeps_the_frames_transformers_keeps() -> None:
    """Six chunks of noisy speech of four speakers and stray frames of the others: after every
    step the cache holds the same frames in the same order with the same probabilities, and the
    FIFO the same frames, as transformers' Nemotron3DiarizationSpeakerCache."""
    ref = np.load(REFERENCE_CACHE)
    total = int(ref["frames"])
    cache = nemotron.SpeakerCache()
    silence = np.full(512, -1.0, np.float32)
    for step, start in enumerate(range(0, total, nemotron.CHUNK)):
        end = min(start + nemotron.CHUNK, total)
        stop = min(end + nemotron.RIGHT_CONTEXT, total)
        inputs = np.concatenate([cache.frames(), _frames(start + 1, stop - start)])
        logits = ref[f"logits{step}"].astype(np.float32)
        assert len(logits) == len(inputs)
        cache.update(inputs, np.repeat(logits, 8, axis=0), ref[f"mask{step}"], silence, end - start)
        assert cache.embeds[:, 0].astype(int).tolist() == ref[f"cache{step}"].tolist()
        assert float(np.abs(cache.probs - ref[f"probs{step}"]).max()) < 1e-6
        assert cache.fifo[:, 0].astype(int).tolist() == ref[f"fifo{step}"].tolist()


# ─────────────────────────────────────────── turns


def test_turns_are_frames_above_half_and_drop_the_shorter_than_200ms() -> None:
    probs = np.zeros((300, 8), np.float32)
    probs[10:60, 0] = 0.9  # 0.10–0.60
    probs[40:59, 1] = 0.8  # 19 frames: shorter than 0.2 s
    probs[100:120, 1] = 0.51  # exactly 0.2 s
    probs[130:140, 0] = 0.5  # not above the threshold
    probs[200:300, 2] = 0.7  # to the end
    probs[250:280, 0] = 0.6
    assert nemotron._segments(probs) == [
        (0.1, 0.6, 0),
        (1.0, 1.2, 1),
        (2.0, 3.0, 2),
        (2.5, 2.8, 0),
    ]


def _wav(path: Path, audio: np.ndarray) -> Path:
    with wave.open(str(path), "wb") as w:
        w.setparams((1, 2, SR, 0, "NONE", "not compressed"))
        w.writeframes((audio * 32767).astype("<i2").tobytes())
    return path


LOUD = -5.0  # mean log-mel of a frame group: loud noise is above, digital silence far below


def _graph(seen: list[dict]):
    """The fake of the int8 graph: the chunk's frames stacked by 8 (as the graph does) give its
    embeddings; speaker 0 talks in the loud frames, cached or new."""

    def run(feeds: dict) -> dict:
        feats, cached, mask = (
            feeds["input_features"],
            feeds["cached_embeds"],
            feeds["attention_mask"],
        )
        assert feats.dtype == np.float32 and feats.ndim == 3 and feats.shape[2] == 128
        assert cached.dtype == np.float32 and cached.shape[2] == 512
        groups = np.pad(feats[0], ((0, -len(feats[0]) % 8), (0, 0))).reshape(-1, 1024)
        chunk = np.ascontiguousarray(groups[:, :512])
        assert mask.dtype == np.int64 and mask.shape == (1, cached.shape[1] + len(chunk))
        rows = np.concatenate([cached[0], chunk])
        logits = np.full((len(rows), 8), -20.0, np.float32)
        logits[rows.mean(1) > LOUD, 0] = 20.0
        seen.append({k: v.copy() for k, v in feeds.items()} | {"chunk_embeds": chunk})
        return {
            "logits": np.repeat(logits, 8, axis=0)[None],
            "chunk_embeds": chunk[None],
            "silence_embeds": np.full(512, SILENCE, np.float32),
        }

    return run


@pytest.fixture
def model_dir(monkeypatch, tmp_path) -> Path:
    folder = tmp_path / "nemotron"
    for name in nemotron.FILES:
        (folder / name).parent.mkdir(parents=True, exist_ok=True)
        (folder / name).write_bytes(b"graph")
    monkeypatch.setenv("MNEMA_NEMOTRON_ONNX_DIR", str(folder))
    return folder


def test_a_recording_goes_through_the_graph_in_chunks_with_the_cache(
    monkeypatch, tmp_path, model_dir
) -> None:
    """80 s: chunks of 340 encoder frames with 40 of look-ahead; every step gets the cache and
    the FIFO before its chunk (264 + 40 at most), the features of the whole recording without
    normalization; the loud part comes back as one turn of speaker 0."""
    rng = np.random.default_rng(2)
    audio = np.zeros(80 * SR, np.float32)
    audio[5 * SR : 50 * SR] = rng.uniform(-0.3, 0.3, 45 * SR)
    seen: list[dict] = []
    onnx_stubs.install(monkeypatch, model_quantized=_graph(seen))
    steps: list[float | None] = []

    turns = nemotron.OnnxNemotron().turns(
        _wav(tmp_path / "a.wav", audio), on=lambda f, m: steps.append(f)
    )

    assert len(turns) == 1
    start, end, speaker = turns[0]
    assert speaker == 0
    assert start == pytest.approx(5.0, abs=0.1) and end == pytest.approx(50.0, abs=0.1)

    mel_frames = [len(s["input_features"][0]) for s in seen]
    assert mel_frames == [3040, 3040, 2561]  # 8001 frames: 380 + 380 encoder frames, the rest
    assert [s["cached_embeds"].shape[1] for s in seen] == [0, 304, 304]
    # the FIFO before a chunk holds the last 40 frames of the previous one
    for before, after in zip(seen, seen[1:], strict=False):
        assert np.array_equal(after["cached_embeds"][0, -40:], before["chunk_embeds"][300:340])
    # the chunks laid end to end are the features of the whole recording
    pcm = (audio * 32767).astype("<i2").astype(np.float32) / 32768
    raw, _length = pk.features(pcm, normalize=False)
    fed = np.concatenate([s["input_features"][0][:2720] for s in seen])
    assert fed.shape == raw[0].T.shape
    assert float(np.abs(fed - raw[0].T).max()) < 1e-4
    assert steps[-1] == 1.0


def test_a_recording_shorter_than_a_turn_has_no_turns_and_loads_nothing(
    monkeypatch, tmp_path, model_dir
) -> None:
    seen: list[dict] = []
    ort = onnx_stubs.install(monkeypatch, model_quantized=_graph(seen))
    wav = _wav(tmp_path / "a.wav", np.zeros(SR // 10, np.float32))
    assert nemotron.OnnxNemotron().turns(wav) == []
    assert ort.sessions == []


# ─────────────────────────────────────────── model files


@pytest.fixture
def hub(monkeypatch, tmp_path):
    """huggingface_hub.hf_hub_download into local_dir by the repo path of the file."""
    import huggingface_hub

    monkeypatch.delenv("MNEMA_NEMOTRON_ONNX_DIR", raising=False)
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    digest = hashlib.sha256(b"weights").hexdigest()
    pinned = {name: f._replace(sha256=digest) for name, f in nemotron.FILES.items()}
    monkeypatch.setattr(nemotron, "FILES", pinned)
    downloads: list[str] = []

    def download(repo_id, filename, *, revision, local_dir, **kw):
        assert (repo_id, revision) == pinned[filename][:2]
        path = Path(local_dir) / filename
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"weights")
        downloads.append(filename)
        return str(path)

    monkeypatch.setattr(huggingface_hub, "hf_hub_download", download)
    return downloads


def test_the_graph_and_its_data_land_side_by_side_on_the_first_job(hub) -> None:
    """ONNX Runtime finds the weights next to the graph by their name in the export."""
    assert not nemotron.downloaded()
    folder = nemotron.model_dir()
    assert nemotron.downloaded()
    assert sorted(hub) == sorted(nemotron.FILES)
    graph, data = (folder / name for name in sorted(nemotron.FILES))
    assert graph.parent == data.parent and graph.is_file() and data.is_file()
    assert data.name == graph.name + "_data"


def test_a_ready_folder_is_used_without_a_download(monkeypatch, model_dir) -> None:
    assert nemotron.downloaded()
    assert nemotron.model_dir() == model_dir
