"""Processing tells the speakers of a track apart and names them: by voice from the section's
recordings, then by the summary model.

The whole recording pipeline runs as on a Mac without a server (recording_client → LocalNode →
process_recording) and as on the server (process_recording). External boundaries: mnema-asr (the
stub of tests/mac_helper_stub.py; its voiceprints through MacHelper.voices), the recognition
process (worker.run), ffprobe and ffmpeg, litellm.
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
from mnema.core import audio, backends, base, mac_helper, worker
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


VALERY, IVAN, PETR, OWNER = _vec(1, 0.1), _vec(0, 1), _vec(0, 0, 1), _vec(0, 0, 0, 1)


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
        self.prints: dict[str, list[str]] = {"system.wav": [_enc(v) for v in (VALERY, IVAN, PETR)]}
        self.asked: list[tuple[str, list]] = []

        def voices(helper, wav, groups):
            self.asked.append((Path(wav).name, groups))
            given = self.prints.get(Path(wav).name, [_enc(OWNER)])
            return [given[i % len(given)] for i in range(len(groups))]

        monkeypatch.setattr(mac_helper.MacHelper, "voices", voices)
        self.hear(system=SYSTEM_WORDS, mic=MIC_WORDS)
        self.turns(THREE)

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
    answer = {"title": "Дейли", "about": "Обсудили задачи.", "summary": ["[0:00] Задачи"]}
    if speakers:
        answer = {"speakers": speakers, **answer}

    def completion(**kw):
        seen.append(kw["messages"][1]["content"])
        delta = types.SimpleNamespace(content=json.dumps(answer, ensure_ascii=False))
        choice = types.SimpleNamespace(delta=delta, finish_reason="stop")
        return iter([types.SimpleNamespace(choices=[choice])])

    monkeypatch.setattr(litellm, "completion", completion)
    monkeypatch.setattr(claude.time, "sleep", lambda s: None)
    return seen


def _recording(folder: Path, labels: tuple[str, ...] = ("mic", "system")) -> Path:
    folder.mkdir(parents=True)
    for label in labels:
        with wave.open(str(folder / f"{label}.wav"), "wb") as out:
            out.setnchannels(1)
            out.setsampwidth(2)
            out.setframerate(16000)
            out.writeframes(array.array("h", [3000] * 16000 * 12).tobytes())
    return folder


def _known(folder: Path, *entries: SpeakerEntry) -> None:
    """An earlier recording of the section with its speakers."""
    folder.mkdir(parents=True)
    meta.append(folder, Run(status="ok", voices=list(entries)))


def _process(folder: Path, *, speakers: bool = True):
    result, _full = recording_client.recover_on_node(
        folder, LiveConfig(mix_audio=False, speakers=speakers), None
    )
    run = meta.last(result.base)
    assert run is not None and run.status == "ok"
    return result, run, (result.base / "transcript.txt").read_text(encoding="utf-8")


def _labels(transcript: str) -> list[str]:
    return [line.split("] ", 1)[1].split(":", 1)[0] for line in transcript.split("\n\n") if line]


def test_one_voice_keeps_plain_labels(monkeypatch, tmp_path, mac) -> None:
    """One person found on the call: the transcript is byte for byte the one without telling
    speakers apart, and no voiceprints are taken."""
    _model(monkeypatch)
    mac.turns(ONE)
    _r, plain_run, plain = _process(_recording(tmp_path / "lib" / "A" / NAME), speakers=False)
    assert "diarize" not in mac.helper.operations()  # the flag is off: an old client's job
    _r, run, told = _process(_recording(tmp_path / "lib" / "B" / NAME))
    assert told == plain and _labels(told) == ["system", "system", "system", "mic"]
    assert run.tracks["system"].speakers == 1 and plain_run.tracks["system"].speakers is None
    assert run.voices == [] and mac.asked == []
    assert run.remarks == []


def test_three_speakers_are_numbered_with_their_voiceprints(monkeypatch, tmp_path, mac) -> None:
    """Three people on the system track: numbered by first appearance, word by word; every one
    has a voiceprint of the Mac's model, the owner's comes from the whole mic track."""
    seen = _model(monkeypatch)
    steps: list[str] = []
    result, _full = recording_client.recover_on_node(
        _recording(tmp_path / "lib" / "Grass" / NAME),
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
    assert [e.voice for e in run.voices] == [_enc(v) for v in (VALERY, IVAN, PETR, OWNER)]
    system, mic = mac.asked
    assert system == ("system.wav", [[(0.0, 3.0)], [(3.1, 6.0)], [(6.1, 9.0)]])
    [[(start, end)]] = mic[1]  # the owner's one reply, as recognition timed it
    assert mic[0] == "mic.wav" and end - start == pytest.approx(2.0)
    assert "Собеседник 2: Добрый день." in seen[0]  # the summary tells them apart too
    assert "Разделяю собеседников…" in steps


def test_voice_names_from_the_section_and_the_summary_names_the_rest(
    monkeypatch, tmp_path, mac
) -> None:
    """Valery's voice is known in the section: his name is in the transcript and in the text
    for the summary. The summary model names another speaker: both names are in the file with
    their sources; a third stays numbered. A later "Summarize" changes neither."""
    section = tmp_path / "lib" / "Grass"
    _known(
        section / "2026-12-17_10-00",
        SpeakerEntry(
            label="system 2",
            name="Валерий",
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
    seen = _model(monkeypatch, speakers={"Собеседник 2": "Иван", "Собеседник 3": "Валерий"})
    result, run, transcript = _process(_recording(section / NAME))

    assert "Валерий: Привет, коллеги." in seen[0]
    assert _labels(transcript) == ["Валерий", "Иван", "system 3", "mic"]
    assert [(e.label, e.name, e.source) for e in run.voices] == [
        ("system 1", "Валерий", "voice"),
        ("system 2", "Иван", "llm"),
        ("system 3", None, None),  # the name is Valery's already
        ("mic", ME, "track"),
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
    result, _run, transcript = _process(_recording(tmp_path / "lib" / "Grass" / NAME))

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
    mac.prints = {"mic.wav": [_enc(IVAN), _enc(_vec(0.05, 0, 0, 1))]}
    _r, run, transcript = _process(_recording(section / NAME, labels=("mic",)))
    assert _labels(transcript) == ["mic 1", "mic", "mic"]
    assert run.tracks["mic"].speakers == 2
    assert [(e.label, e.name, e.source) for e in run.voices] == [
        ("mic 1", None, None),
        ("mic 2", ME, "voice"),
    ]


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
    if broken == "diarize":
        mac.helper.configure(fail={"diarize": "failed"})
    else:

        def voices(helper, wav, groups):
            raise mac_helper.HelperError("bad_audio")

        monkeypatch.setattr(mac_helper.MacHelper, "voices", voices)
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
        return {"voices": [_enc(v) for v in (VALERY, IVAN, PETR)][: len(payload["groups"])]}

    monkeypatch.setattr(worker, "run", run)
    folder = _recording(tmp_path / "upload")
    values = {
        "started": datetime(2026, 12, 18, 10, tzinfo=UTC).isoformat(),
        "name": NAME,
        "tracks": {"mic": str(folder / "mic.wav"), "system": str(folder / "system.wav")},
        "speakers": True,
        "voices": [
            SpeakerEntry(
                label="system 1", name="Пётр", voice=_enc(PETR), model=MODEL_ID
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


def test_the_recognition_process_answers_what_the_server_reads(monkeypatch, tmp_path) -> None:
    """diarize and voices of core.worker, behind onnxruntime: the shapes the parent reads."""
    from mnema.core import nemotron, voiceprint

    monkeypatch.setattr(nemotron.OnnxNemotron, "turns", lambda self, wav, on=noop: [(0.0, 1.5, 1)])
    monkeypatch.setattr(
        voiceprint.OnnxVoices, "voices", lambda self, wav, groups: [None] * len(groups)
    )

    def run(operation, payload, *, on=noop):  # a round trip over the pipe is JSON
        return json.loads(
            json.dumps(worker._execute(operation, json.loads(json.dumps(payload)), on))
        )

    monkeypatch.setattr(worker, "run", run)
    speakers = local_speakers()
    assert speakers.voice_model == MODEL_ID
    assert [t.model_dump() for t in speakers.turns(tmp_path / "x.wav")] == [
        {"start": 0.0, "end": 1.5, "speaker": 1}
    ]
    assert speakers.voices(tmp_path / "x.wav", [[(0.0, 2.0)], []]) == [None, None]
