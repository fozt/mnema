"""Processing tells the speakers of a track apart and names them: by voice from the section's
recordings, then by the summary model.

The whole recording pipeline runs as on a Mac without a server (recording_client → LocalNode →
process_recording) and as on the server (process_recording). External boundaries: mnema-asr (the
stub of tests/mac_helper_stub.py), the recognition process (worker.run) or onnxruntime behind
it, ffprobe and ffmpeg, litellm.
"""

from __future__ import annotations

import array
import base64
import importlib
import json
import shutil
import types
import wave
from datetime import UTC, datetime
from pathlib import Path

import httpx
import numpy as np
import pytest

from mnema.client import MnemaClient
from mnema.connection import Connection
from mnema.core import audio, backends, base, worker
from mnema.core.base import noop
from mnema.core.diarize import MAC_VOICE_MODEL, local_speakers
from mnema.core.probe import MediaInfo
from mnema.core.speakers import ME
from mnema.core.voiceprint import MODEL_ID
from mnema.live import meta, recording_client
from mnema.live.meta import Run, SpeakerEntry
from mnema.live.node_process import process_recording
from mnema.live.setup import LiveConfig
from mnema.llm import claude, limits, providers
from tests.mac_helper_stub import Helper

NAME = "2026-12-18_10-00"


def _w(text: str, start: float, end: float) -> dict:
    return {"text": text, "start": start, "end": end}


# three people on the call, one after another; the owner on the microphone at the end
SYSTEM_WORDS = [
    _w("Привет,", 0.0, 0.5), _w("коллеги.", 0.5, 1.0),
    _w("Добрый", 3.2, 3.6), _w("день.", 3.6, 4.0),
    _w("Всем", 6.2, 6.6), _w("привет.", 6.6, 7.0),
]  # fmt: skip
MIC_WORDS = [_w("Отлично,", 9.0, 9.6), _w("начинаем.", 9.6, 11.0)]
THREE = [[0.0, 3.0, 0], [3.1, 6.0, 1], [6.1, 9.0, 2]]
ONE = [[0.0, 9.0, 0]]


def _vec(*head: float) -> np.ndarray:
    v = np.zeros(256, dtype=np.float32)
    v[: len(head)] = head
    return v / np.linalg.norm(v)


def _enc(v: np.ndarray) -> str:
    return base64.b64encode(v.astype("<f2").tobytes()).decode("ascii")


ANTON, IVAN, PETR, OWNER = _vec(1, 0.1), _vec(0, 1), _vec(0, 0, 1), _vec(0, 0, 0, 1)


class Mac:
    """Mnema.app's mnema-asr (the stub) with every model downloaded; the voiceprints it gives
    per track file, by group."""

    def __init__(self, monkeypatch, folder: Path) -> None:
        transcribe_mod = importlib.import_module("mnema.core.transcribe")
        self.helper = Helper(folder / "app")
        monkeypatch.setenv("MNEMA_ASR", str(self.helper.path))
        monkeypatch.setattr(base, "STANDALONE", True)
        monkeypatch.setattr(
            transcribe_mod,
            "probe",
            lambda p: MediaInfo(path=p, duration=12.0, size=1, audio_codec="pcm", video_codec=None),
        )
        monkeypatch.setattr(backends, "extract_audio", _copy)
        self.prints(system=[ANTON, IVAN, PETR], mic=[OWNER])
        self.hear(system=SYSTEM_WORDS, mic=MIC_WORDS)
        self.turns(THREE)

    def prints(self, **tracks: list[np.ndarray]) -> None:
        """The voiceprints the helper gives per track file, by group."""
        voices = {f"{k}.wav": [_enc(v) for v in given] for k, given in tracks.items()}
        self.helper.configure(voices=voices)

    @property
    def asked(self) -> list[tuple[str, list]]:
        """The voices requests: track file and its groups of spans."""
        return [
            (Path(c["request"]["payload"]["wav"]).name, c["request"]["payload"]["groups"])
            for c in self.helper.calls()
            if c["request"]["operation"] == "voices"
        ]

    def hear(self, **tracks: list[dict]) -> None:
        """The words of the tracks in the order the recording gives them (mic, system)."""
        heard = [{"words": tracks[k]} for k in ("mic", "system") if k in tracks]
        self.helper.configure(result={**self.helper.config().get("result", {}), "transcribe": {
            "tracks": heard}})  # fmt: skip

    def turns(self, turns: list) -> None:
        result = self.helper.config().get("result", {})
        self.helper.configure(result={**result, "diarize": {"turns": turns}})


def _copy(src, dst, **kw) -> Path:
    return Path(shutil.copyfile(src, dst))


@pytest.fixture
def mac(monkeypatch, tmp_path) -> Mac:
    """A Mac without a server: the library in tmp_path/lib, no network."""
    monkeypatch.setenv("MNEMA_LIVE_DIR", str(tmp_path / "lib"))
    monkeypatch.setenv("MNEMA_RUNNER", "")
    monkeypatch.setattr(providers, "TRANSPORT", httpx.MockTransport(lambda r: httpx.Response(404)))
    monkeypatch.setattr(limits, "_FETCHED", {})
    monkeypatch.setattr(audio, "extract_audio", _copy)
    return Mac(monkeypatch, tmp_path)


def _model(monkeypatch, speakers: dict[str, str] | None = None) -> list[str]:
    """The summary model: the texts it was given; it names speakers as told."""
    import litellm

    seen: list[str] = []
    answer = {"title": "Летучка", "about": "Обсудили задачи.", "summary": ["[0:00] Задачи"]}
    if speakers:
        answer = {"speakers": speakers, **answer}

    def completion(**kw):
        seen.append("\n".join(m["content"] for m in kw["messages"]))
        delta = types.SimpleNamespace(content=json.dumps(answer, ensure_ascii=False))
        choice = types.SimpleNamespace(delta=delta, finish_reason="stop")
        return iter([types.SimpleNamespace(choices=[choice])])

    monkeypatch.setattr(litellm, "completion", completion)
    monkeypatch.setattr(claude.time, "sleep", lambda s: None)
    return seen


def _recording(
    folder: Path, labels: tuple[str, ...] = ("mic", "system"), *, silent: tuple[str, ...] = ()
) -> Path:
    folder.mkdir(parents=True)
    for label in labels:
        with wave.open(str(folder / f"{label}.wav"), "wb") as out:
            out.setnchannels(1)
            out.setsampwidth(2)
            out.setframerate(16000)
            level = 0 if label in silent else 3000
            out.writeframes(array.array("h", [level] * 16000 * 12).tobytes())
    return folder


def _known(folder: Path, *entries: SpeakerEntry) -> None:
    """An earlier recording of the section with its speakers."""
    folder.mkdir(parents=True)
    meta.append(folder, Run(status="ok", voices=list(entries)))


def _process(folder: Path, *, speakers: bool = True, calls: bool = True):
    result, _full = recording_client.recover_on_node(
        folder, LiveConfig(mix_audio=False, speakers=speakers, speakers_calls=calls), None
    )
    run = meta.last(result.base)
    assert run is not None and run.status == "ok"
    return result, run, (result.base / "transcript.txt").read_text(encoding="utf-8")


def _labels(transcript: str) -> list[str]:
    return [line.split("] ", 1)[1].split(":", 1)[0] for line in transcript.split("\n\n") if line]


def test_one_voice_keeps_plain_labels(monkeypatch, tmp_path, mac) -> None:
    """One person found on the call: the transcript is byte for byte the one without telling
    speakers apart, even when the voice is known; the library still learns both voices: the
    owner's and the other one, named only by voice."""
    _known(
        tmp_path / "lib" / "B" / "2026-12-17_10-00",
        SpeakerEntry(
            label="system 2", name="Антон", source="llm", voice=_enc(ANTON),
            model=MAC_VOICE_MODEL,
        ),
    )  # fmt: skip
    _model(monkeypatch)
    mac.turns(ONE)
    _r, plain_run, plain = _process(_recording(tmp_path / "lib" / "A" / NAME), speakers=False)
    assert "diarize" not in mac.helper.operations()  # the flag is off: an old client's job
    _r, run, told = _process(_recording(tmp_path / "lib" / "B" / NAME))
    assert told == plain and _labels(told) == ["system", "system", "system", "mic"]
    assert run.tracks["system"].speakers == 1 and plain_run.tracks["system"].speakers is None
    assert [(e.label, e.name, e.source, e.voice) for e in run.voices] == [
        ("system", "Антон", "voice", _enc(ANTON)),
        ("mic", ME, "track", _enc(OWNER)),
    ]
    assert run.remarks == []


def test_one_on_one_calls_are_told_apart_by_their_tracks(monkeypatch, tmp_path, mac) -> None:
    """A section without group calls: when both sides speak, each has a track and the slow step is
    skipped; when all the voices are in one track (the other is silent or is not there), they are
    told apart all the same."""
    _model(monkeypatch)
    lib = tmp_path / "lib"
    _r, run, told = _process(_recording(lib / "A" / NAME), calls=False)
    assert "diarize" not in mac.helper.operations()
    assert set(_labels(told)) == {"mic", "system"} and run.remarks == []
    mac.hear(system=SYSTEM_WORDS)
    _process(_recording(lib / "B" / NAME, silent=("mic",)), calls=False)
    assert mac.helper.operations().count("diarize") == 1
    mac.hear(mic=MIC_WORDS)
    _process(_recording(lib / "C" / NAME, silent=("system",)), calls=False)
    _process(_recording(lib / "D" / NAME, ("mic",)), calls=False)
    assert mac.helper.operations().count("diarize") == 3


def test_three_speakers_are_numbered_with_their_voiceprints(monkeypatch, tmp_path, mac) -> None:
    """Three people on the system track: numbered by first appearance, word by word; every one
    has a voiceprint of the Mac's model, the owner's comes from the whole mic track."""
    seen = _model(monkeypatch)
    steps: list[str] = []
    result, _full = recording_client.recover_on_node(
        _recording(tmp_path / "lib" / "Garden" / NAME),
        LiveConfig(mix_audio=False, speakers=True),
        None,
        on=lambda fraction, message: steps.append(message),
    )
    run = meta.last(result.base)
    transcript = (result.base / "transcript.txt").read_text(encoding="utf-8")
    assert _labels(transcript) == ["system 1", "system 2", "system 3", "mic"]
    assert "system 2: Добрый день." in transcript
    assert run is not None and run.tracks["system"].speakers == 3
    assert [(e.label, e.name, e.source, e.model) for e in run.voices] == [
        ("system 1", None, None, MAC_VOICE_MODEL),
        ("system 2", None, None, MAC_VOICE_MODEL),
        ("system 3", None, None, MAC_VOICE_MODEL),
        ("mic", ME, "track", MAC_VOICE_MODEL),
    ]
    assert [e.voice for e in run.voices] == [_enc(v) for v in (ANTON, IVAN, PETR, OWNER)]
    system, mic = mac.asked
    assert system == ("system.wav", [[[0.0, 3.0]], [[3.1, 6.0]], [[6.1, 9.0]]])
    [[[start, end]]] = mic[1]  # the owner's one reply, as recognition timed it
    assert mic[0] == "mic.wav" and end - start == pytest.approx(2.0)
    assert "Собеседник 2: Добрый день." in seen[0]  # the summary tells them apart too
    assert "Разделяю собеседников…" in steps


def test_a_long_call_sends_about_two_minutes_of_each_voice(monkeypatch, tmp_path, mac) -> None:
    """Two hours of two people taking turns: each voiceprint is asked from about two minutes of
    the speaker, picked from the whole call."""
    _model(monkeypatch)
    hours = [[i * 10.0, i * 10.0 + 4.0, 0] for i in range(720)]
    hours += [[i * 10.0 + 5.0, i * 10.0 + 9.0, 1] for i in range(720)]
    mac.turns(sorted(hours))
    _process(_recording(tmp_path / "lib" / NAME))
    (_wav, groups), _mic = mac.asked
    for group in groups:
        assert 100 <= sum(e - s for s, e in group) <= 120
        assert group[0][0] < 600 and group[-1][0] > 6600


def test_voice_names_from_the_section_and_the_summary_names_the_rest(
    monkeypatch, tmp_path, mac
) -> None:
    """Anton's voice is known in the section: his name is in the transcript; the summary sees
    him numbered with the voice's name as a hint, and its own name for him is kept apart as
    its vote. The summary model names another speaker: both names are in the file with their
    sources; a third stays numbered. A later "Summarize" changes neither."""
    section = tmp_path / "lib" / "Garden"
    _known(
        section / "2026-12-17_10-00",
        SpeakerEntry(
            label="system 2",
            name="Антон",
            source="llm",
            voice=_enc(_vec(1, 0.12)),
            model=MAC_VOICE_MODEL,
        ),  # fmt: skip
        SpeakerEntry(label="system 1", name="Олег", voice=_enc(OWNER), model="another-model"),
    )
    _known(
        tmp_path / "lib" / "Other" / "2026-12-17_11-00",
        SpeakerEntry(label="system 1", name="Чужой", voice=_enc(IVAN), model=MAC_VOICE_MODEL),
    )
    seen = _model(
        monkeypatch,
        speakers={"Собеседник 1": "Тоша", "Собеседник 2": "Иван", "Собеседник 3": "Антон"},
    )
    result, run, transcript = _process(_recording(section / NAME))

    assert "Собеседник 1: Привет, коллеги." in seen[0] and "«Собеседник 1» — Антон" in seen[0]
    assert _labels(transcript) == ["Антон", "Иван", "system 3", "mic"]
    assert [(e.label, e.name, e.source, e.llm_name) for e in run.voices] == [
        ("system 1", "Антон", "voice", "Тоша"),
        ("system 2", "Иван", "llm", None),
        ("system 3", None, None, None),  # the name is Anton's already
        ("mic", ME, "track", None),
    ]

    _model(monkeypatch, speakers={"Собеседник 3": "Пётр"})
    summarized = recording_client.summarize_on_node(result.base, None, lang="ru")
    assert (summarized.base / "transcript.txt").read_text(encoding="utf-8") == transcript
    data = json.loads((summarized.base / meta.META_FILE).read_text(encoding="utf-8"))
    kinds = [(r.get("kind", "process"), bool(r.get("voices"))) for r in data["runs"]]
    assert kinds == [("process", True), ("summary", False)]


def _connected(monkeypatch, tmp_path, *, older: bool = False) -> Connection:
    """This Mac recognizes here and has a server connected for the user's model: a real
    create_app over ASGI. An older server answers a summary without the speakers it named."""
    from mnema.server import create_app

    server = httpx.ASGITransport(app=create_app(tmp_path / "server"))

    async def network(request: httpx.Request) -> httpx.Response:
        response = await server.handle_async_request(request)
        if not older or request.method != "GET" or not request.url.path.startswith("/api/jobs/"):
            return response
        body = json.loads(await response.aread())
        if isinstance(body, dict) and isinstance(body.get("result"), dict):
            body["result"].pop("speakers", None)
        return httpx.Response(response.status_code, json=body)

    monkeypatch.setenv("MNEMA_RUNNER", "http://node:8123")
    monkeypatch.setattr(
        recording_client,
        "MnemaClient",
        lambda url, *, token=None: MnemaClient(
            url, token=token, transport=httpx.MockTransport(network)
        ),
    )
    return Connection(url="http://node:8123")


def _process_voices(folder: Path) -> list[tuple[str, str | None, str | None]]:
    data = json.loads((folder / meta.META_FILE).read_text(encoding="utf-8"))
    [process] = [r for r in data["runs"] if r.get("kind", "process") == "process"]
    return [(v["label"], v["name"], v["source"]) for v in process["voices"]]


@pytest.mark.parametrize("older", [False, True], ids=["server", "older-server"])
def test_a_mac_with_a_server_learns_the_names_its_summary_gives(
    monkeypatch, tmp_path, mac, older
) -> None:
    """A Mac with a server recognizes here and the server's model summarizes: a speaker it names
    gets the name in the transcript and in the history's voices, as with the summary on this
    Mac; an older server that does not tell the names changes nothing. A later "Summarize"
    changes neither."""
    connection = _connected(monkeypatch, tmp_path, older=older)
    seen = _model(monkeypatch, speakers={"Собеседник 2": "Иван"})
    result, _run, transcript = _process(_recording(tmp_path / "lib" / "Garden" / NAME))

    data = json.loads((result.base / meta.META_FILE).read_text(encoding="utf-8"))
    places = [(r.get("kind", "process"), r["settings"].get("server")) for r in data["runs"]]
    assert places == [("process", None), ("summary", "node:8123")]
    assert "Собеседник 2: Добрый день." in seen[0]
    if older:
        assert _labels(transcript) == ["system 1", "system 2", "system 3", "mic"]
        assert _process_voices(result.base) == [
            ("system 1", None, None),
            ("system 2", None, None),
            ("system 3", None, None),
            ("mic", ME, "track"),
        ]
    else:
        assert _labels(transcript) == ["system 1", "Иван", "system 3", "mic"]
        assert "Иван: Добрый день." in transcript
        assert _process_voices(result.base) == [
            ("system 1", None, None),
            ("system 2", "Иван", "llm"),
            ("system 3", None, None),
            ("mic", ME, "track"),
        ]
    voices = _process_voices(result.base)

    _model(monkeypatch, speakers={"Собеседник 1": "Пётр"})
    summarized = recording_client.summarize_on_node(result.base, connection, lang="ru")
    assert (summarized.base / "transcript.txt").read_text(encoding="utf-8") == transcript
    assert _process_voices(summarized.base) == voices


def test_the_servers_summary_still_votes_on_a_speaker_the_voice_named(
    monkeypatch, tmp_path, mac
) -> None:
    """A Mac with a server: the server's model sees the speaker the voice named as a number with
    the hint, as on this Mac, and its name for him is kept as its vote; the transcript keeps
    the voice's name."""
    section = tmp_path / "lib" / "Garden"
    _known(
        section / "2026-12-17_10-00",
        SpeakerEntry(
            label="system 2", name="Антон", source="llm", voice=_enc(ANTON),
            model=MAC_VOICE_MODEL,
        ),
    )  # fmt: skip
    _connected(monkeypatch, tmp_path)
    seen = _model(monkeypatch, speakers={"Собеседник 1": "Тоша", "Собеседник 2": "Иван"})
    result, _run, transcript = _process(_recording(section / NAME))

    assert "Собеседник 1: Привет, коллеги." in seen[0] and "«Собеседник 1» — Антон" in seen[0]
    assert _labels(transcript) == ["Антон", "Иван", "system 3", "mic"]
    data = json.loads((result.base / meta.META_FILE).read_text(encoding="utf-8"))
    [process] = [r for r in data["runs"] if r.get("kind", "process") == "process"]
    assert [(v["label"], v["name"], v["source"], v["llm_name"]) for v in process["voices"]] == [
        ("system 1", "Антон", "voice", "Тоша"),
        ("system 2", "Иван", "llm", None),
        ("system 3", None, None, None),
        ("mic", ME, "track", None),
    ]


def test_owner_on_a_mic_only_recording_is_written_as_mic(monkeypatch, tmp_path, mac) -> None:
    """A recording without headphones: only the microphone, two people on it. The one whose
    voice is the owner's in the section is "mic", the other stays numbered."""
    section = tmp_path / "lib" / "Личное"
    _known(
        section / "2026-12-17_10-00",
        SpeakerEntry(
            label="mic", name=ME, source="track", voice=_enc(OWNER), model=MAC_VOICE_MODEL
        ),
    )
    _model(monkeypatch)
    mac.hear(mic=SYSTEM_WORDS)
    mac.turns([[0.0, 3.0, 0], [3.1, 9.0, 1]])
    mac.prints(mic=[IVAN, _vec(0.05, 0, 0, 1)])
    _r, run, transcript = _process(_recording(section / NAME, labels=("mic",)))
    assert _labels(transcript) == ["mic 1", "mic", "mic"]
    assert run.tracks["mic"].speakers == 2
    assert [(e.label, e.name, e.source) for e in run.voices] == [
        ("mic 1", None, None),
        ("mic 2", ME, "voice"),
    ]


def test_mic_is_told_apart_when_the_system_track_is_silent(monkeypatch, tmp_path, mac) -> None:
    """The Mac with system audio off writes a silent system.wav: the call came through the
    speaker, so the microphone is the track to tell apart."""
    _model(monkeypatch)
    mac.hear(mic=SYSTEM_WORDS)
    _r, run, transcript = _process(_recording(tmp_path / "lib" / NAME, silent=("system",)))
    assert run.silent == ["system"]
    assert _labels(transcript) == ["mic 1", "mic 2", "mic 3"]
    assert run.tracks["mic"].speakers == 3


def test_without_the_model_there_are_no_numbers_and_nothing_is_downloaded(
    monkeypatch, tmp_path, mac
) -> None:
    _model(monkeypatch)
    installed = mac.helper.config()["installed"]
    mac.helper.configure(installed={**installed, "speakers": False})
    result, run, transcript = _process(_recording(tmp_path / "lib" / NAME))
    assert _labels(transcript) == ["system", "system", "system", "mic"]
    assert not {"download", "diarize"} & set(mac.helper.operations())
    assert [r.cause for r in result.remarks] == ["Собеседники не разделены: модель не скачана"]
    assert run.voices == [] and run.tracks["system"].speakers is None


@pytest.mark.parametrize("broken", ["diarize", "voices"])
def test_a_failure_leaves_the_recording_processed_without_numbers(
    monkeypatch, tmp_path, mac, broken
) -> None:
    _model(monkeypatch)
    mac.helper.configure(fail={broken: "failed" if broken == "diarize" else "bad_audio"})
    result, run, transcript = _process(_recording(tmp_path / "lib" / NAME))
    assert _labels(transcript) == ["system", "system", "system", "mic"]
    assert [r.cause for r in result.remarks] == ["Собеседники не разделены"]
    assert run.voices == [] and run.tracks["system"].speakers is None
    assert (result.base / "summary.txt").is_file()


def test_server_tells_speakers_apart_in_its_recognition_process(monkeypatch, tmp_path) -> None:
    """A Linux server: words of the recognition process survive to the speaker turns; the
    turns and voiceprints come from the same process, the known voices with the job."""
    monkeypatch.setattr(audio, "extract_audio", _copy)
    _model(monkeypatch)
    asked: list[tuple[str, dict]] = []
    words = {"mic.wav": MIC_WORDS, "system.wav": SYSTEM_WORDS}

    def run(operation, payload, *, on=noop):
        asked.append((operation, payload))
        if operation == "transcribe":
            found = words[Path(payload["src"]).name]
            segments = [
                {"start": w["start"], "end": w["end"], "text": w["text"], "words": [w]}
                for w in found
            ]
            return {"text": "", "segments": segments, "language": "ru", "engine": "parakeet"}
        if operation == "diarize":
            return {"turns": THREE}
        return {"voices": [_enc(v) for v in (ANTON, IVAN, PETR)][: len(payload["groups"])]}

    monkeypatch.setattr(worker, "run", run)
    folder = _recording(tmp_path / "upload")
    values = {
        "started": datetime(2026, 12, 18, 10, tzinfo=UTC).isoformat(),
        "name": NAME,
        "tracks": {"mic": str(folder / "mic.wav"), "system": str(folder / "system.wav")},
        "speakers": True,
        "voices": [
            SpeakerEntry(
                label="system 1", name="Пётр", source="llm", voice=_enc(PETR), model=MODEL_ID
            ).model_dump()
        ],
    }
    answer = process_recording(tmp_path / "server", values, noop)

    transcript = answer["files"]["transcript.txt"]
    assert _labels(transcript) == ["system 1", "system 2", "Пётр", "mic"]
    assert [op for op, _p in asked].count("diarize") == 1
    voices = Run.model_validate(answer["run"]).voices
    assert {e.model for e in voices} == {MODEL_ID}
    assert [(e.label, e.name) for e in voices][2] == ("system 3", "Пётр")


def _onnx_graphs(monkeypatch, tmp_path) -> None:
    """onnxruntime with fakes of both graphs in folders of their own (as MNEMA_*_ONNX_DIR): the
    Nemotron-3 graph hears speaker 0 in every frame, the WeSpeaker graph answers OWNER."""
    from mnema.core import nemotron, voiceprint
    from tests import onnx_stubs

    for env, files in (
        ("MNEMA_NEMOTRON_ONNX_DIR", nemotron.FILES),
        ("MNEMA_WESPEAKER_ONNX_DIR", voiceprint.FILES),
    ):
        folder = tmp_path / env
        for name in files:
            (folder / name).parent.mkdir(parents=True, exist_ok=True)
            (folder / name).write_bytes(b"graph")
        monkeypatch.setenv(env, str(folder))

    def turns(feeds: dict) -> dict:
        feats, cached = feeds["input_features"], feeds["cached_embeds"]
        chunk = np.pad(feats[0], ((0, -len(feats[0]) % 8), (0, 0))).reshape(-1, 1024)[:, :512]
        logits = np.full((cached.shape[1] + len(chunk), 8), -20.0, np.float32)
        logits[:, 0] = 20.0
        return {
            "logits": np.repeat(logits, 8, axis=0)[None],
            "chunk_embeds": np.ascontiguousarray(chunk)[None],
            "silence_embeds": np.full(512, -100.0, np.float32),
        }

    onnx_stubs.install(
        monkeypatch,
        model_quantized=turns,
        voxceleb=lambda feeds: {"embs": OWNER[None]},
    )


def test_the_recognition_process_answers_what_the_server_reads(monkeypatch, tmp_path) -> None:
    """diarize and voices of core.worker behind onnxruntime: the shapes the parent reads."""
    _onnx_graphs(monkeypatch, tmp_path)
    wav = tmp_path / "system.wav"
    with wave.open(str(wav), "wb") as out:
        out.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
        noise = np.random.default_rng(0).normal(0, 3000, 16000 * 8).astype("<i2")
        out.writeframes(noise.tobytes())

    def run(operation, payload, *, on=noop):  # a round trip over the pipe is JSON
        return json.loads(
            json.dumps(worker._execute(operation, json.loads(json.dumps(payload)), on))
        )

    monkeypatch.setattr(worker, "run", run)
    speakers = local_speakers()
    assert speakers.voice_model == MODEL_ID
    [turn] = speakers.turns(wav)
    assert turn.speaker == 0 and turn.start == pytest.approx(0, abs=0.2)
    assert turn.end == pytest.approx(8, abs=0.2)
    assert speakers.voices(wav, [[(0.0, 6.0)], [(6.0, 7.0)]]) == [_enc(OWNER), None]
