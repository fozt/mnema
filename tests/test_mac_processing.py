"""A Mac processes by itself: the same recording pipeline (recording_client.process → _apply),
with the job run as a registry operation in this process (LocalNode), no server. A refusal
before work is the same on the Mac and the server: no work file with a request, the recording
stays as it was.

External boundaries: recognition (setup.dispatch), ffmpeg (audio.extract_audio, audio.mix),
installed engines (mnema-asr, importlib.util.find_spec), litellm, the provider network; the
server is a real create_app over ASGI.
"""

from __future__ import annotations

import array
import importlib.util
import json
import shutil
import threading
import types
import wave
from pathlib import Path

import httpx
import pytest

from mnema import node_settings
from mnema.client import MnemaClient
from mnema.connection import Connection
from mnema.core import audio, base
from mnema.core.base import MediaError
from mnema.live import meta, recording_client, setup
from mnema.live.setup import PROCESSING_MARK, FinalizeCancelled, LiveConfig
from mnema.llm import claude, limits, providers

NAME = "2026-10-22_13-05"
WORDS = "Обсудили подготовку выпуска и проверку ошибок перед демонстрацией. " * 12


_ASYNC_CLIENT = MnemaClient._make_async_client


class Crash(BaseException):
    """The app crashed mid-processing (not an exception of the operation)."""


class Engines:
    """Parakeet is installed: mnema-asr of Mnema.app on the Mac, ONNX Runtime on the server."""

    def __init__(self, monkeypatch, folder: Path) -> None:
        from tests.mac_helper_stub import install

        self._monkeypatch, self._missing = monkeypatch, folder / "no-mnema-asr"
        self._found: dict = {"onnxruntime": object()}
        find = importlib.util.find_spec
        monkeypatch.setattr(
            importlib.util,
            "find_spec",
            lambda n, *a, **kw: self._found[n] if n in self._found else find(n, *a, **kw),
        )
        install(monkeypatch, folder / "Mnema.app")

    def remove(self) -> None:
        """Neither the Mac nor the server can recognize locally."""
        self._found["onnxruntime"] = None
        self._monkeypatch.setenv("MNEMA_ASR", str(self._missing))


@pytest.fixture
def engines(monkeypatch, tmp_path) -> Engines:
    return Engines(monkeypatch, tmp_path)


@pytest.fixture
def sources(monkeypatch, engines) -> list[Path]:
    """A Mac without a server: no network to a server; where the operation reads the audio."""
    monkeypatch.setattr(base, "STANDALONE", True)
    monkeypatch.setenv("MNEMA_RUNNER", "")
    monkeypatch.setattr(providers, "TRANSPORT", httpx.MockTransport(lambda r: httpx.Response(404)))
    monkeypatch.setattr(limits, "_FETCHED", {})
    read: list[Path] = []

    def extract(src, dst, **kw):
        read.append(Path(src))
        return Path(shutil.copyfile(src, dst))

    monkeypatch.setattr(audio, "extract_audio", extract)
    monkeypatch.setattr(audio, "mix", lambda inputs, dst, **kw: dst.write_bytes(b"ID3") and dst)
    monkeypatch.setattr(
        MnemaClient, "_make_async_client", lambda self: pytest.fail("the Mac has no server")
    )
    return read


def _asr(monkeypatch, crash: list[bool] | None = None) -> None:
    def transcribe(op, path, params, **kw):
        if crash and crash.pop():
            raise Crash
        return {
            "text": WORDS,
            "segments": [{"start": 0, "end": 1, "text": WORDS}],
            "language": "ru",
            "engine": "parakeet",
        }

    monkeypatch.setattr(setup, "dispatch", transcribe)


def _model(monkeypatch, title: str = "Подготовка выпуска") -> list[dict]:
    import litellm

    calls: list[dict] = []
    answer = {"title": title, "about": "Готовим выпуск.", "summary": ["[0:00] Проверить ошибки"]}

    def completion(**kw):
        calls.append(kw)
        delta = types.SimpleNamespace(content=json.dumps(answer, ensure_ascii=False))
        choice = types.SimpleNamespace(delta=delta, finish_reason="stop")
        return iter([types.SimpleNamespace(choices=[choice])])

    monkeypatch.setattr(litellm, "completion", completion)
    monkeypatch.setattr(claude.time, "sleep", lambda s: None)
    return calls


def _recording(root: Path, name: str = NAME) -> Path:
    folder = root / name
    folder.mkdir(parents=True)
    for label in ("mic", "system"):
        with wave.open(str(folder / f"{label}.wav"), "wb") as out:
            out.setnchannels(1)
            out.setsampwidth(2)
            out.setframerate(16000)
            out.writeframes(array.array("h", [3000] * 16000).tobytes())
    return folder


def _files(folder: Path) -> dict[str, bytes]:
    return {p.name: p.read_bytes() for p in folder.iterdir()}


def _server(monkeypatch, tmp_path) -> Connection:
    """A Linux server: a real create_app over ASGI."""
    from mnema.server import create_app

    transport = httpx.ASGITransport(app=create_app(tmp_path / "server"))
    monkeypatch.setattr(MnemaClient, "_make_async_client", _ASYNC_CLIENT)
    monkeypatch.setattr(
        recording_client,
        "MnemaClient",
        lambda url, *, token=None: MnemaClient(url, token=token, transport=transport),
    )
    return Connection(url="http://node:8123")


def test_mac_processes_like_the_server_without_it(monkeypatch, tmp_path, sources) -> None:
    """A recording processed on the Mac has the same files and folder name as after the server;
    no server in the history, no temporary folders next to the recording."""
    _asr(monkeypatch)
    calls = _model(monkeypatch)
    here, there = tmp_path / "mac", tmp_path / "linux"
    result, full = recording_client.recover_on_node(
        _recording(here), LiveConfig(mix_audio=False), None
    )
    assert sorted(sources) == [here / NAME / "mic.wav", here / NAME / "system.wav"]  # in place
    monkeypatch.setattr(base, "STANDALONE", False)
    served, _ = recording_client.recover_on_node(
        _recording(there), LiveConfig(mix_audio=False), _server(monkeypatch, tmp_path)
    )
    assert result.base.name == served.base.name == "2026-10-22_Подготовка выпуска"
    assert sorted(_files(result.base)) == sorted(_files(served.base))
    assert full and "Готовим выпуск." in (result.base / "summary.txt").read_text(encoding="utf-8")
    assert [p.name for p in here.iterdir()] == [result.base.name]
    run = meta.last(result.base)
    assert run is not None and run.status == "ok"
    assert run.settings["server"] is None and meta.last(served.base).settings["server"]
    assert run.settings["node"] == node_settings.machine_name()
    assert len(calls) == 2


def test_mac_summary_has_no_server_and_no_temporary_folder(monkeypatch, tmp_path, sources):
    _model(monkeypatch, "Созвон о релизе")
    folder = tmp_path / "notes" / NAME
    folder.mkdir(parents=True)
    (folder / "transcript.txt").write_text(f"[0:00] mic: {WORDS}\n", encoding="utf-8")
    result = recording_client.summarize_on_node(folder, None, lang="ru")
    assert result.base.name == "2026-10-22_Созвон о релизе" and result.summary_md is not None
    run = meta.last(result.base)
    assert run is not None and (run.kind, run.status) == ("summary", "ok")
    assert run.settings["server"] is None
    assert [p.name for p in (tmp_path / "notes").iterdir()] == [result.base.name]
    assert not (result.base / PROCESSING_MARK).exists()


@pytest.mark.parametrize("step", ["recording", "summary"])
def test_stop_on_mac_leaves_files_and_history(monkeypatch, tmp_path, sources, step) -> None:
    """Stopping processing: the exception from on propagates as is, the recording's files and
    history stay."""
    _asr(monkeypatch)
    calls = _model(monkeypatch)
    folder = _recording(tmp_path / "notes")
    (folder / "transcript.txt").write_text(f"[0:00] mic: {WORDS}\n", encoding="utf-8")
    meta.append(folder, meta.Run(status="ok"))
    before = _files(folder)
    stop = "Распознаю микрофон…" if step == "recording" else "Составляю пересказ и название…"

    def on(fraction, message):
        if message == stop or (step == "summary" and fraction is not None):
            raise FinalizeCancelled

    with pytest.raises(FinalizeCancelled):
        if step == "recording":
            recording_client.recover_on_node(folder, LiveConfig(mix_audio=False), None, on=on)
        else:
            recording_client.summarize_on_node(folder, None, on=on)
    recording_client.drop_request(folder)  # what the app does after a stop
    after = _files(folder)
    runs = [json.loads(f[meta.META_FILE])["runs"] for f in (before, after)]
    assert runs[0] == runs[1] and after.keys() == before.keys()
    assert {k: v for k, v in after.items() if k != meta.META_FILE} == {
        k: v for k, v in before.items() if k != meta.META_FILE
    }
    assert [p.name for p in (tmp_path / "notes").iterdir()] == [NAME]
    assert calls == []


def test_restart_resubmits_and_moved_folder_is_read_from_its_new_place(
    monkeypatch, tmp_path, sources
) -> None:
    """The app crashed mid-processing and the folder moved to a section: the next processing
    submits the job again and reads the audio from the new path."""
    crash = [True]
    _asr(monkeypatch, crash)
    _model(monkeypatch)
    root = tmp_path / "notes"
    folder = _recording(root)
    with pytest.raises(Crash):
        recording_client.recover_on_node(folder, LiveConfig(mix_audio=False), None)
    work = json.loads((folder / PROCESSING_MARK).read_text(encoding="utf-8"))
    assert work["node"] == "" and work["job"]
    moved = root / "Работа" / NAME
    moved.parent.mkdir()
    folder.rename(moved)
    sources.clear()
    result, full = recording_client.recover_on_node(moved, LiveConfig(mix_audio=False), None)
    assert full and result.base.parent == moved.parent
    assert sources and all(p.parent == moved for p in sources)
    run = meta.last(result.base)
    assert run is not None and run.status == "ok" and run.job != work["job"]
    assert not (result.base / PROCESSING_MARK).exists()


def test_folder_in_processing_is_not_processed_again(monkeypatch, tmp_path, sources) -> None:
    """The app processes a recording while `mnema finish` of the same folder runs from a
    terminal: the second is refused, the first one's work file stays, one run in the history."""
    _model(monkeypatch)
    started, release = threading.Event(), threading.Event()

    def transcribe(op, path, params, **kw):
        started.set()
        assert release.wait(timeout=10)
        return {
            "text": WORDS,
            "segments": [{"start": 0, "end": 1, "text": WORDS}],
            "language": "ru",
            "engine": "parakeet",
        }

    monkeypatch.setattr(setup, "dispatch", transcribe)
    folder = _recording(tmp_path / "notes")
    done: list = []
    app = threading.Thread(
        target=lambda: done.append(
            recording_client.recover_on_node(folder, LiveConfig(mix_audio=False), None)
        )
    )
    app.start()
    try:
        assert started.wait(timeout=10)
        work = (folder / PROCESSING_MARK).read_bytes()
        with pytest.raises(MediaError) as busy:
            recording_client.recover_on_node(folder, LiveConfig(lang="en", mix_audio=False), None)
        assert str(busy.value) == "Запись уже обрабатывается"
        assert (folder / PROCESSING_MARK).read_bytes() == work
    finally:
        release.set()
        app.join(timeout=10)
    result, full = done[0]
    assert full and result.base.name == "2026-10-22_Подготовка выпуска"
    runs = json.loads((result.base / meta.META_FILE).read_text(encoding="utf-8"))["runs"]
    assert [run["status"] for run in runs] == ["ok"]


@pytest.mark.parametrize("asr", ["parakeet", "auto", "openai/gpt-transcribe"])
def test_mac_without_mnema_asr_refuses_before_work(monkeypatch, tmp_path, sources, engines, asr):
    """No mnema-asr of Mnema.app and no server: refused before work with what to do, the
    recording as it was; the cloud needs the helper's speech search too."""
    engines.remove()
    monkeypatch.setenv("MNEMA_ASR_API_KEY", "sk-asr")
    _asr(monkeypatch)
    folder = _recording(tmp_path / "notes")
    before = _files(folder)
    with pytest.raises(MediaError) as refused:
        recording_client.recover_on_node(folder, LiveConfig(asr=asr, mix_audio=False), None)
    assert str(refused.value) == "Установите Mnema или подключите сервер"
    assert not (folder / PROCESSING_MARK).exists() and meta.last(folder) is None
    assert set(_files(folder)) <= {*before, meta.META_FILE}
    assert sources == []


def test_mac_cloud_recognition_without_a_key_is_refused_before_work(monkeypatch, tmp_path, sources):
    """A Mac without a server recognizes in the cloud with its own key; without one the
    recording is refused before work and the audio goes nowhere."""
    monkeypatch.delenv("MNEMA_ASR_API_KEY", raising=False)
    _asr(monkeypatch)
    folder = _recording(tmp_path / "notes")
    config = LiveConfig(asr="openai/gpt-transcribe", mix_audio=False)
    with pytest.raises(MediaError) as refused:
        recording_client.recover_on_node(folder, config, None)
    assert str(refused.value) == (
        "Нет ключа OpenAI для распознавания. Задайте его в настройках Mnema на Mac"
    )
    assert not (folder / PROCESSING_MARK).exists() and meta.last(folder) is None
    assert sources == []


def test_cloud_choice_saved_for_mac_records_with_own_engines(
    monkeypatch, tmp_path, sources
) -> None:
    """The Mac's bar.json has cloud recognition while this Mac processes: the recording uses
    its own engines and the settings show "Automatic"."""
    from mnema.bar.runtime import BarRuntime
    from mnema.bar.settings_model import settings_model

    monkeypatch.setenv("MNEMA_LIVE_DIR", str(tmp_path / "notes"))
    _asr(monkeypatch)
    _model(monkeypatch)
    prefs = tmp_path / "bar.json"
    prefs.write_text(json.dumps({"asr": "openai/gpt-transcribe"}), encoding="utf-8")
    folder = _recording(tmp_path / "notes")
    rt = BarRuntime(prefs_file=prefs)
    rt.recover(folder)
    rt.join(timeout=10)
    assert rt.state.error == ""
    run = meta.last(tmp_path / "notes" / "2026-10-22_Подготовка выпуска")
    assert run is not None and run.status == "ok"
    model = settings_model(rt.prefs, rt.menu_env())
    field = next(f for t in model.tabs for s in t.sections for f in s.fields if f.title == "Движок")
    assert field.value == "Автоматически"
    assert [c.title for c in field.choices if c.checked] == ["Автоматически"]


@pytest.mark.parametrize(
    ("saved", "asked"),
    [
        ({"asr": "whisper", "recognition": "server"}, None),  # "On the server", no server now
        ({}, "whisper"),  # "Retry" here of a recording asked from the server's list
    ],
)
def test_a_retired_engine_chosen_elsewhere_records_here_automatically(
    monkeypatch, tmp_path, sources, engines, saved, asked
) -> None:
    """Whisper is gone: processing here with it chosen runs Automatic, as a cloud choice does,
    instead of being refused."""
    from mnema.bar.runtime import BarRuntime

    monkeypatch.setenv("MNEMA_LIVE_DIR", str(tmp_path / "notes"))
    _asr(monkeypatch)
    _model(monkeypatch)
    prefs = tmp_path / "bar.json"
    prefs.write_text(json.dumps(saved), encoding="utf-8")
    folder = _recording(tmp_path / "notes")
    rt = BarRuntime(prefs_file=prefs)
    rt.recover(folder, asr=asked)
    rt.join(timeout=10)
    assert rt.state.error == ""
    run = meta.last(tmp_path / "notes" / "2026-10-22_Подготовка выпуска")
    assert run is not None and run.status == "ok"
    assert run.settings["asr"] == "auto"


def test_server_refusal_drops_the_request(monkeypatch, tmp_path, engines) -> None:
    """The server refused before work (422): the refusal has no commands, there is no work
    file with a request: the recording was not "interrupted", it stays as it was."""
    monkeypatch.setattr(audio, "extract_audio", lambda src, dst, **kw: shutil.copyfile(src, dst))
    engines.remove()
    folder = _recording(tmp_path / "notes")
    with pytest.raises(MediaError) as refused:
        recording_client.recover_on_node(
            folder, LiveConfig(asr="parakeet", mix_audio=False), _server(monkeypatch, tmp_path)
        )
    assert str(refused.value) == "Выбранное распознавание недоступно. Выберите другое"
    assert not (folder / PROCESSING_MARK).exists() and meta.last(folder) is None


@pytest.mark.parametrize("where", ["mac", "server"])
def test_refused_part_leaves_only_the_original_recording(
    monkeypatch, tmp_path, engines, where
) -> None:
    """A refusal before work for a part: no part folder is left, the library as it was."""
    monkeypatch.setattr(audio, "extract_audio", lambda src, dst, **kw: shutil.copyfile(src, dst))
    engines.remove()
    root = tmp_path / "notes"
    folder = _recording(root)
    before = _files(folder)
    if where == "mac":
        monkeypatch.setattr(base, "STANDALONE", True)
        connection = None
    else:
        connection = _server(monkeypatch, tmp_path)
    with pytest.raises(MediaError) as refused:
        recording_client.recover_on_node(
            folder, LiveConfig(asr="parakeet", mix_audio=False), connection, start=0.2, end=0.8
        )
    assert (
        str(refused.value)
        == {
            "mac": "Установите Mnema или подключите сервер",
            "server": "Выбранное распознавание недоступно. Выберите другое",
        }[where]
    )
    assert [p.name for p in root.iterdir()] == [NAME] and _files(folder) == before


def test_busy_server_keeps_the_request_and_its_uploads(monkeypatch, tmp_path, engines) -> None:
    """A full server queue (429) is not a refusal: the request and uploads stay, a retry does
    not upload the audio again."""
    from mnema.server import create_app

    monkeypatch.setattr(audio, "extract_audio", lambda src, dst, **kw: shutil.copyfile(src, dst))
    _asr(monkeypatch)
    _model(monkeypatch)
    server = httpx.ASGITransport(app=create_app(tmp_path / "server"))
    busy, uploads = [True], []

    async def network(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path == "/api/jobs" and busy and busy.pop():
            return httpx.Response(429, json={"detail": "Сервер занят: очередь заполнена"})
        if request.method == "POST" and request.url.path == "/api/uploads":
            uploads.append(request.url.path)
        return await server.handle_async_request(request)

    monkeypatch.setattr(MnemaClient, "_make_async_client", _ASYNC_CLIENT)
    monkeypatch.setattr(
        recording_client,
        "MnemaClient",
        lambda url, *, token=None: MnemaClient(
            url, token=token, transport=httpx.MockTransport(network)
        ),
    )
    connection = Connection(url="http://node:8123")
    folder = _recording(tmp_path / "notes")
    config = LiveConfig(asr="parakeet", mix_audio=False)
    with pytest.raises(MediaError, match="^Сервер занят: очередь заполнена$"):
        recording_client.recover_on_node(folder, config, connection)
    assert (folder / PROCESSING_MARK).is_file() and len(uploads) == 2
    result, _ = recording_client.recover_on_node(folder, config, connection)
    run = meta.last(result.base)
    assert run is not None and run.status == "ok" and len(uploads) == 2


def test_linux_without_server_keeps_the_recording(tmp_path) -> None:
    """Linux processes only on a server: without one it is refused, the recording intact."""
    folder = _recording(tmp_path / "notes")
    before = _files(folder)
    with pytest.raises(MediaError) as refused:
        recording_client.recover_on_node(folder, LiveConfig(mix_audio=False), None)
    assert str(refused.value) == "Сервер не подключён. Запись сохранена, обработайте позже"
    assert _files(folder) == before


def test_silent_track_on_the_mac_is_no_remark(monkeypatch, tmp_path, sources) -> None:
    """The Mac decides silence itself: the silent system track is not recognized, not mixed
    into recording.mp3 and not a remark; the history names it."""
    recognized: list[str] = []

    def transcribe(op, path, params, **kw):
        recognized.append(Path(path).stem)
        return {
            "text": WORDS,
            "segments": [{"start": 0, "end": 1, "text": WORDS}],
            "language": "ru",
        }

    monkeypatch.setattr(setup, "dispatch", transcribe)
    mixed: list[list[str]] = []
    monkeypatch.setattr(
        audio, "mix", lambda inputs, dst, **kw: mixed.append([p.stem for p in inputs]) or dst
    )
    _model(monkeypatch)
    folder = _recording(tmp_path / "notes")
    with wave.open(str(folder / "system.wav"), "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(16000)
        out.writeframes(array.array("h", [0] * 16000).tobytes())
    result, full = recording_client.recover_on_node(folder, LiveConfig(), None)
    assert full and recognized == ["mic"] and mixed == []
    assert result.silent_labels == ["system"] and result.remarks == []
    run = meta.last(result.base)
    assert run is not None and (run.status, run.silent, run.notes) == ("ok", ["system"], [])


def test_mac_with_a_server_that_refuses_the_summary_keeps_the_transcript(
    monkeypatch, tmp_path, sources
) -> None:
    """A Mac connected to a server recognizes here and asks the server for the summary; the
    user has no model there and the server refuses: the transcript stays, there is no summary,
    the remark gives the server's reason instead of "no model on this Mac"."""
    _asr(monkeypatch)
    _server(monkeypatch, tmp_path)
    monkeypatch.setenv("MNEMA_RUNNER", "http://node:8123")
    monkeypatch.delenv("MNEMA_MODEL")
    folder = _recording(tmp_path / "notes")
    result, full = recording_client.recover_on_node(folder, LiveConfig(mix_audio=False), None)
    assert result.base == folder and full and result.summary_md is None
    assert (folder / "transcript.txt").is_file() and not (folder / "summary.txt").exists()
    assert not (folder / PROCESSING_MARK).exists()
    [remark] = result.remarks
    assert (
        remark.cause
        == "Пересказ не составлен: Не настроена модель. Выберите её в настройках Mnema на Mac"
    )
    run = meta.last(folder)
    assert run is not None and (run.kind, run.status) == ("process", "ok")
    assert run.notes == [remark] and run.remarks == [remark.text]


@pytest.mark.parametrize("local", [True, False])
def test_finish_with_local_summarizes_on_this_mac_too(monkeypatch, tmp_path, sources, local):
    """`mnema finish --local` on a Mac connected to a server keeps the whole run here, the
    summary by this Mac's model; without --local the summary is the server's (down here)."""
    import argparse

    import mnema.cli as cli_pkg
    from mnema.cli import commands

    _asr(monkeypatch)
    calls = _model(monkeypatch)
    monkeypatch.setenv("MNEMA_RUNNER", "http://node:8123")
    monkeypatch.setattr(MnemaClient, "health", lambda self, **kw: None)
    monkeypatch.setattr(cli_pkg, "run_streaming", lambda label, fn, **kw: fn(on=lambda *a: None))
    folder = _recording(tmp_path / "notes")
    args = argparse.Namespace(path=str(folder), start=None, end=None, lang="ru", runner=None)
    commands.cmd_finish(argparse.Namespace(**vars(args), local=local))
    [done] = (tmp_path / "notes").iterdir()
    assert (done / "summary.txt").is_file() is local
    assert len(calls) == (1 if local else 0)


def _models_by_place(monkeypatch, title: str = "Подготовка выпуска") -> list[tuple[bool, str]]:
    """One model answers on this Mac and on the server alike (litellm); each call notes where it
    ran (True — on this Mac, LocalNode) and what it was asked: a title, a summary, a translation."""
    import litellm

    calls: list[tuple[bool, str]] = []
    summary = {"title": title, "about": "Готовим выпуск.", "summary": ["[0:00] Проверить ошибки"]}

    def completion(**kw):
        system = kw["messages"][0]["content"]
        if "JSON" in system:
            asked, content = "summary", json.dumps(summary, ensure_ascii=False)
        elif system.startswith("Придумай"):
            asked, content = "title", title
        else:
            asked, content = "translation", "We prepared the release."
        calls.append((base.processed_here(), asked))
        delta = types.SimpleNamespace(content=content)
        choice = types.SimpleNamespace(delta=delta, finish_reason="stop")
        return iter([types.SimpleNamespace(choices=[choice])])

    monkeypatch.setattr(litellm, "completion", completion)
    monkeypatch.setattr(claude.time, "sleep", lambda s: None)
    return calls


def _connected(monkeypatch, tmp_path) -> None:
    """This Mac recognizes here and has a server connected for the user's model."""
    _asr(monkeypatch)
    _server(monkeypatch, tmp_path)
    monkeypatch.setenv("MNEMA_RUNNER", "http://node:8123")


@pytest.mark.parametrize("summary", [True, False], ids=["summary", "title-only"])
def test_connected_mac_titles_and_summarizes_only_with_the_server_model(
    monkeypatch, tmp_path, sources, summary
) -> None:
    """A Mac with a server recognizes here and never asks a model itself: the server titles the
    recording with the user's model, and summarizes it when summaries are on; no "No model
    configured" remark about this Mac."""
    _connected(monkeypatch, tmp_path)
    calls = _models_by_place(monkeypatch)
    folder = _recording(tmp_path / "notes")
    config = LiveConfig(mix_audio=False, summary=summary)
    result, full = recording_client.recover_on_node(folder, config, None)
    assert full and result.base.name == "2026-10-22_Подготовка выпуска"
    assert calls and not [asked for here, asked in calls if here]
    assert (result.base / "summary.txt").is_file() is summary
    assert result.remarks == [] and not (result.base / PROCESSING_MARK).exists()
    runs = json.loads((result.base / meta.META_FILE).read_text(encoding="utf-8"))["runs"]
    assert [(r["kind"], r["status"]) for r in runs] == [("process", "ok"), ("summary", "ok")]
    assert all(r["remarks"] == [] for r in runs)


def test_connected_mac_names_by_content_as_asked(monkeypatch, tmp_path, sources) -> None:
    """ "Process recording…" with an empty title names a titled recording by content: the server's
    title replaces the old one, as when the server processes the whole recording."""
    _connected(monkeypatch, tmp_path)
    _models_by_place(monkeypatch)
    folder = _recording(tmp_path / "notes", "2026-10-22_Релиз")
    result, _full = recording_client.recover_on_node(
        folder, LiveConfig(mix_audio=False), None, retitle=True
    )
    assert result.base.name == "2026-10-22_Подготовка выпуска"
    assert [p.name for p in (tmp_path / "notes").iterdir()] == [result.base.name]


def test_connected_mac_translates_with_the_server_model(monkeypatch, tmp_path, sources) -> None:
    _connected(monkeypatch, tmp_path)
    calls = _models_by_place(monkeypatch)
    folder = _recording(tmp_path / "notes")
    config = LiveConfig(mix_audio=False, translate="en")
    result, _full = recording_client.recover_on_node(folder, config, None)
    assert result.translation_md == result.base / "translation.md"
    assert "We prepared the release." in result.translation_md.read_text(encoding="utf-8")
    assert (False, "translation") in calls and not [asked for here, asked in calls if here]


def test_own_title_names_the_folder_when_the_server_step_fails(
    monkeypatch, tmp_path, sources
) -> None:
    """A title set while the server was asked for the summary names the folder even though the
    server refused (no model there): the transcript stays, the work file goes."""
    _connected(monkeypatch, tmp_path)
    monkeypatch.delenv("MNEMA_MODEL")
    folder = _recording(tmp_path / "notes")

    def on(fraction, message):
        if message == "Отправляю на сервер…":
            recording_client.set_own_title(folder, "Планёрка")

    result, full = recording_client.recover_on_node(
        folder, LiveConfig(mix_audio=False), None, on=on
    )
    named = tmp_path / "notes" / "2026-10-22_Планёрка"
    assert full and result.base == named and result.transcript_txt == named / "transcript.txt"
    assert [p.name for p in (tmp_path / "notes").iterdir()] == [named.name]
    assert not (named / PROCESSING_MARK).exists()
    [remark] = result.remarks
    assert remark.cause.startswith("Пересказ не составлен: ")


def test_mac_recognizes_through_mnema_asr_and_fetches_the_model_first(
    monkeypatch, tmp_path, sources
) -> None:
    """The first recording without the model: mnema-asr downloads it (its share shown as the
    step), then both tracks are recognized and their words become the transcript."""
    import importlib

    from mnema.core import backends
    from mnema.core.probe import MediaInfo
    from tests.mac_helper_stub import Helper

    transcribe_mod = importlib.import_module("mnema.core.transcribe")
    helper = Helper(tmp_path / "app")
    helper.configure(installed={"parakeet": False, "vad": False})
    monkeypatch.setenv("MNEMA_ASR", str(helper.path))
    monkeypatch.setattr(
        transcribe_mod,
        "probe",
        lambda p: MediaInfo(path=p, duration=1.0, size=1, audio_codec="pcm", video_codec=None),
    )
    monkeypatch.setattr(backends, "extract_audio", lambda s, d, **kw: Path(shutil.copyfile(s, d)))
    _model(monkeypatch)
    steps: list[str] = []
    result, _full = recording_client.recover_on_node(
        _recording(tmp_path / "mac"),
        LiveConfig(mix_audio=False),
        None,
        on=lambda fraction, message: steps.append(message),
    )
    transcript = (result.base / "transcript.txt").read_text(encoding="utf-8")
    assert "Привет, как" in transcript
    assert "Скачиваю модель распознавания, только в первый раз…" in steps
    assert helper.config()["installed"]["parakeet"]
    run = meta.last(result.base)
    assert run is not None and {t.engine for t in run.tracks.values()} == {"gigaam"}


def _mac_helper(monkeypatch, tmp_path, **config):
    """mnema-asr of Mnema.app (the stub) with the model downloaded; ffprobe and ffmpeg stubbed."""
    import importlib

    from mnema.core import backends
    from mnema.core.probe import MediaInfo
    from tests.mac_helper_stub import Helper

    transcribe_mod = importlib.import_module("mnema.core.transcribe")
    helper = Helper(tmp_path / "app")
    helper.configure(**config)
    monkeypatch.setenv("MNEMA_ASR", str(helper.path))
    monkeypatch.setattr(
        transcribe_mod,
        "probe",
        lambda p: MediaInfo(path=p, duration=1.0, size=1, audio_codec="pcm", video_codec=None),
    )
    monkeypatch.setattr(backends, "extract_audio", lambda s, d, **kw: Path(shutil.copyfile(s, d)))
    return helper


_TWO_TRACKS = {
    "tracks": [
        {"words": [{"text": "Привет,", "start": 0.0, "end": 0.4}]},
        {"words": [{"text": "Здравствуйте.", "start": 0.5, "end": 0.9}]},
    ]
}


def test_mac_recognizes_both_tracks_with_one_model_load(monkeypatch, tmp_path, sources) -> None:
    """Both tracks of a recording go to mnema-asr in one request of each engine: Parakeet names
    the language, GigaAM recognizes Russian. Each track gets its own words, language, engine
    and progress line."""
    helper = _mac_helper(monkeypatch, tmp_path, result={"transcribe": _TWO_TRACKS})
    _model(monkeypatch)
    steps: list[str] = []
    folder = _recording(tmp_path / "mac")
    result, _full = recording_client.recover_on_node(
        folder,
        LiveConfig(mix_audio=False),
        None,
        on=lambda fraction, message: steps.append(message),
    )
    asked = [c["request"] for c in helper.calls()]
    assert [(r["operation"], r["payload"]["id"], len(r["payload"]["wavs"])) for r in asked] == [
        ("transcribe", "parakeet", 2),
        ("transcribe", "gigaam", 2),
    ]
    transcript = (result.base / "transcript.txt").read_text(encoding="utf-8")
    assert "Привет," in transcript and "Здравствуйте." in transcript
    run = meta.last(result.base)
    assert run is not None and set(run.tracks) == {"mic", "system"}
    assert {(t.engine, t.lang) for t in run.tracks.values()} == {("gigaam", "ru")}
    assert {"Распознаю микрофон…", "Распознаю системный звук…"} <= set(steps)


def test_the_card_counts_recognition_from_zero_after_the_first_model_download(
    monkeypatch, tmp_path, sources
) -> None:
    """The one-off model download shows its message without a share, and the card's
    recognition step starts at 0 % and ends at 100 % of recognition itself."""
    from mnema.bar.state import Job, processing_step

    helper = _mac_helper(monkeypatch, tmp_path, installed={"parakeet": False})
    _model(monkeypatch)
    seen: list[tuple[float | None, str]] = []
    recording_client.recover_on_node(
        _recording(tmp_path / "mac"),
        LiveConfig(mix_audio=False),
        None,
        on=lambda fraction, message: seen.append((fraction, message)),
    )
    assert helper.operations() == ["transcribe", "download", "transcribe"] * 2
    downloads = [f for f, m in seen if m.startswith("Скачиваю модель распознавания")]
    assert downloads and set(downloads) == {None}

    def card(fraction: float) -> float | None:
        job = Job(id="x", folder=tmp_path, stage="Распознаю речь…", progress=fraction)
        return processing_step(job)[1]

    recognized = [card(f) for f, m in seen if f is not None and m.startswith("Распознаю ")]
    assert recognized[0] is not None and recognized[0] <= 0.5  # the first of two tracks
    assert all(share is not None and share < 1.0 for share in recognized)
    assert max(card(f) or 0.0 for f, _m in seen if f is not None) == 1.0  # the step ends full


def test_a_failed_request_of_both_tracks_is_told_per_track(monkeypatch, tmp_path, sources):
    """The helper could not read the audio: each track has its own remark (the second one tried
    alone), the recording keeps its audio."""
    helper = _mac_helper(monkeypatch, tmp_path, fail={"transcribe": "bad_audio"})
    _model(monkeypatch)
    result, _full = recording_client.recover_on_node(
        _recording(tmp_path / "mac"), LiveConfig(mix_audio=False), None
    )
    assert [len(c["request"]["payload"]["wavs"]) for c in helper.calls()] == [2, 1]
    causes = [r.cause for r in result.remarks if r.step == "asr"]
    assert causes == [
        "Не удалось распознать дорожку «Микрофон»: не удалось прочитать звук записи",
        "Не удалось распознать дорожку «Системный звук»: не удалось прочитать звук записи",
    ]


def test_stopping_the_request_of_both_tracks_stops_the_helper(monkeypatch, tmp_path, sources):
    """Stopping while the one request downloads the model: the stop propagates as is and no
    helper is left running."""
    import os

    helper = _mac_helper(monkeypatch, tmp_path, installed={"parakeet": False}, hang=True)

    def on(fraction: float | None, message: str) -> None:
        if message.startswith("Скачиваю модель распознавания"):
            raise FinalizeCancelled

    with pytest.raises(FinalizeCancelled):
        recording_client.recover_on_node(
            _recording(tmp_path / "mac"), LiveConfig(mix_audio=False), None, on=on
        )
    assert [c["request"]["operation"] for c in helper.calls()] == ["transcribe", "download"]
    for call in helper.calls():
        with pytest.raises(ProcessLookupError):
            os.kill(call["pid"], 0)
