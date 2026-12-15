"""GigaAM-v4 on ONNX Runtime (mnema/core/gigaam.py): features, greedy RNN-T, windows of speech,
word times, model files. The sessions are fakes of the real graphs; no model or network."""

from __future__ import annotations

import gc
import hashlib
import json
import wave
import weakref
from pathlib import Path

import numpy as np
import pytest

from mnema.core import gigaam
from mnema.core.base import MediaError
from tests import onnx_stubs

FIXTURES = Path(__file__).parent / "fixtures"
SR = 16000
PIECES = ["<unk>", "▁При", "вет", ",", "▁как", "▁де", "ла", "▁угу", "<blk>"]
TOKEN = {p: i for i, p in enumerate(PIECES)}
BLANK = len(PIECES) - 1


def test_features_match_the_torch_reference() -> None:
    """tests/fixtures/gigaam-features-v1.json, the file the Swift side reads too: the answer of
    gigaam's own FeatureExtractor."""
    ref = json.loads((FIXTURES / "gigaam-features-v1.json").read_text(encoding="utf-8"))
    feats = gigaam.features(np.array(ref["samples"], np.float32))
    assert feats.dtype == np.float32 and feats.shape == (1, 64, ref["frames"])
    assert float(np.abs(feats[0].T - np.array(ref["mel"])).max()) < 1e-3


def test_greedy_rnnt_stays_on_a_frame_until_blank_or_the_limit() -> None:
    """A blank moves to the next frame, a token stays; a model looping on a frame is forced on
    after max_symbols tokens."""
    answers = {0: [4], 1: [1, 2, 4], 2: [3, 3, 3], 3: [1, 4]}
    asked: list[int] = []
    fed: list[int] = []

    def joint(t: int):
        logits = np.zeros(5, np.float32)
        logits[answers[t][asked.count(t)]] = 1
        asked.append(t)
        return logits

    out = gigaam.greedy_rnnt(4, joint=joint, step=fed.append, blank=4, max_symbols=3)
    assert out == [(1, 1), (2, 1), (3, 2), (3, 2), (3, 2), (1, 3)]
    assert asked == [0, 1, 1, 1, 2, 2, 2, 3, 3]
    assert fed == [1, 2, 3, 3, 3, 1]


# ─────────────────────────────────────────── the recognizer on fake sessions


@pytest.fixture
def model_dir(monkeypatch, tmp_path):
    """Ready model files (MNEMA_GIGAAM_ONNX_DIR): fakes of the graphs, a small vocabulary."""
    folder = tmp_path / "onnx"
    folder.mkdir()
    for name in gigaam.ONNX_FILES:
        (folder / name).write_bytes(b"graph")
    (folder / gigaam.VOCAB).write_text(
        "".join(f"{p} {i}\n" for i, p in enumerate(PIECES)), encoding="utf-8"
    )
    monkeypatch.setenv("MNEMA_GIGAAM_ONNX_DIR", str(folder))
    return folder


def _wav(path: Path, seconds: float) -> Path:
    with wave.open(str(path), "wb") as w:
        w.setparams((1, 2, SR, 0, "NONE", "not compressed"))
        w.writeframes(b"\x01\x00" * int(seconds * SR))
    return path


def _install(monkeypatch, script, *, speech, seconds, encoded=None, decoded=None):
    return onnx_stubs.install(
        monkeypatch,
        silero_vad=onnx_stubs.silero(onnx_stubs.speech_probs(speech, seconds)),
        encoder=onnx_stubs.gigaam_encoder(script, encoded),
        decoder=onnx_stubs.gigaam_decoder(decoded),
        joint=onnx_stubs.gigaam_joint(len(PIECES)),
    )


def test_words_are_timed_by_their_tokens_frames(monkeypatch, tmp_path, model_dir):
    """A word is its pieces from "▁" to the next one, from its first token's frame (40 ms) to
    the token after its last one, at most 0.32 s later; service tokens are dropped."""
    t = TOKEN
    script = [{0: [t["▁При"]], 2: [t["вет"], t[","]], 4: [t["<unk>"]], 20: [t["▁как"]]}]
    _install(monkeypatch, script, speech=[(0, 5)], seconds=5)
    words = gigaam.OnnxGigaam().words(_wav(tmp_path / "a.wav", 5.0))
    assert [(w.text, w.start, w.end) for w in words] == [
        ("Привет,", 0.0, pytest.approx(0.16)),
        ("как", pytest.approx(0.8), pytest.approx(1.12)),
    ]


def test_the_decoder_runs_from_blank_and_a_zero_state_once_per_token(
    monkeypatch, tmp_path, model_dir
):
    """Blanks leave the prediction and the state as they are; every window starts anew."""
    decoded: list[dict] = []
    script = [{3: [TOKEN["▁де"]], 9: [TOKEN["ла"]]}, {1: [TOKEN["▁угу"]]}]
    _install(monkeypatch, script, speech=[(0, 20), (30, 35)], seconds=40, decoded=decoded)
    gigaam.OnnxGigaam().words(_wav(tmp_path / "a.wav", 40.0))
    assert [(d["token"], d["state"]) for d in decoded] == [
        (BLANK, 0.0), (TOKEN["▁де"], 1.0), (TOKEN["ла"], 2.0),
        (BLANK, 0.0), (TOKEN["▁угу"], 1.0),
    ]  # fmt: skip


def test_a_long_recording_goes_in_windows_of_speech(monkeypatch, tmp_path, model_dir):
    """Speech joined up to 25 s across short pauses, with a little audio around it; words are
    timed from the recording start."""
    encoded: list[int] = []
    speech = [(2, 10), (10.5, 20), (22, 27)]
    script = [{0: [TOKEN["▁как"]]}, {10: [TOKEN["▁угу"]]}]
    _install(monkeypatch, script, speech=speech, seconds=30, encoded=encoded)
    steps: list[tuple[float | None, str]] = []
    words = gigaam.OnnxGigaam().words(
        _wav(tmp_path / "a.wav", 30.0), on=lambda f, m: steps.append((f, m))
    )
    assert [frames / 100 for frames in encoded] == [
        pytest.approx(19.0, abs=0.15),
        pytest.approx(6.0, abs=0.15),
    ]
    assert [w.text for w in words] == ["как", "угу"]
    assert words[0].start == pytest.approx(1.5, abs=0.1)
    assert words[1].start == pytest.approx(21.9, abs=0.1)
    assert "Ищу речь…" in [m for _f, m in steps] and steps[-1] == (1.0, "Распознаю…")


def test_silence_is_not_recognized(monkeypatch, tmp_path, model_dir):
    encoded: list[int] = []
    _install(monkeypatch, [], speech=[], seconds=8, encoded=encoded)
    assert gigaam.OnnxGigaam().words(_wav(tmp_path / "a.wav", 8.0)) == []
    assert encoded == []


def test_windows_never_share_audio() -> None:
    """Context stops at the middle of a short pause and at the recording's edges."""
    speech = [(1000, 24 * SR), (24 * SR + 2000, 40 * SR), (42 * SR, 50 * SR)]
    assert gigaam.windows(speech, 50 * SR) == [
        (0, 24 * SR + 1000),
        (24 * SR + 1000, 40 * SR + 8000),
        (42 * SR - 8000, 50 * SR),
    ]


def test_sessions_use_the_job_threads(monkeypatch, tmp_path, model_dir):
    """The encoder gets the job's CPU budget; the decoder and the joint, one thread."""
    from mnema.core import settings
    from mnema.core.settings import asr_thread_budget

    monkeypatch.setattr(settings, "available_cpu_threads", lambda: 8)
    ort = _install(monkeypatch, [], speech=[], seconds=1)
    with asr_thread_budget(6):
        gigaam.OnnxGigaam().words(_wav(tmp_path / "a.wav", 1.0))
    threads = {s.name: s.options.intra_op_num_threads for s in ort.sessions if s.options.entries}
    assert threads == {gigaam.ENCODER: 6, gigaam.DECODER: 1, gigaam.JOINT: 1}


def test_release_frees_the_model_and_the_next_call_loads_it_again(monkeypatch, model_dir):
    _install(monkeypatch, [], speech=[], seconds=1)
    model = weakref.ref(gigaam.model())
    assert gigaam.model() is model()
    gigaam.release()
    gc.collect()
    assert model() is None
    assert gigaam.model() is not None


# ─────────────────────────────────────────── model files


def test_ready_folder_without_a_file_is_refused(model_dir):
    (model_dir / gigaam.JOINT).unlink()
    with pytest.raises(MediaError, match=gigaam.JOINT):
        gigaam.model_dir()


@pytest.fixture
def hub(monkeypatch, tmp_path):
    """huggingface_hub.hf_hub_download into local_dir, writing `content` (default "weights")."""
    import huggingface_hub

    monkeypatch.delenv("MNEMA_GIGAAM_ONNX_DIR", raising=False)
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    weights = hashlib.sha256(b"weights").hexdigest()
    pinned = {name: f._replace(sha256=weights) for name, f in gigaam.ONNX_FILES.items()}
    monkeypatch.setattr(gigaam, "ONNX_FILES", pinned)
    content: dict[str, bytes] = {}

    def download(repo_id, filename, *, revision, local_dir, **kw):
        assert (repo_id, revision) == pinned[filename][:2]
        path = Path(local_dir) / filename
        path.write_bytes(content.get(filename, b"weights"))
        return str(path)

    monkeypatch.setattr(huggingface_hub, "hf_hub_download", download)
    return content


def test_the_download_survives_the_cleanup_of_the_earlier_gigaam(hub, tmp_path):
    """Earlier versions kept other GigaAM weights in the cache; their removal at the start must
    not take these along."""
    from mnema.cleanup import remove_old_weights

    assert not gigaam.downloaded()
    folder = gigaam.model_dir()
    remove_old_weights(server=True)
    assert gigaam.downloaded() and gigaam.model_dir() == folder
    assert sorted(p.name for p in folder.iterdir()) == sorted(gigaam.ONNX_FILES)


def test_a_file_that_differs_from_its_pin_is_refused(hub):
    hub[gigaam.ENCODER] = b"another export"
    with pytest.raises(MediaError, match="скачалась с ошибкой"):
        gigaam.model_dir()
    assert not gigaam.downloaded()
