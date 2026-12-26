"""Trimming a processed recording: tracks and transcript are cut, only the summary is new."""

import json
import wave
from pathlib import Path

import pytest

from mnema.bar.panel import panel_model
from mnema.bar.range_pick import RangeAnswer
from mnema.bar.recordings import library
from mnema.bar.runtime import BarRuntime
from mnema.bar.settings_model import settings_model
from mnema.bar.state import MenuEnv
from mnema.core.base import MediaError
from mnema.live import meta
from mnema.live.setup import LiveResult
from mnema.live.trim import cut_text, trim
from mnema.llm import claude

TEXT = (
    "[0:00] mic: Начали.\n\n[0:20] system: Длинный рассказ до сороковой секунды.\n\n"
    "[0:45] mic: Главное.\n\n[1:10] system: Пока.\n\n[1:40] mic: Забыл выключить.\n"
)


def _tone(path: Path, seconds: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as w:
        w.setparams((1, 2, 16000, 0, "NONE", ""))
        for second in range(seconds):  # every second is its own number: a cut shows in it
            w.writeframes((second + 1).to_bytes(2, "little") * 16000)


def _seconds(path: Path) -> list[int]:
    with wave.open(str(path)) as w:
        data = w.readframes(w.getnframes())
    return [int.from_bytes(data[i : i + 2], "little") for i in range(0, len(data), 32000)]


@pytest.fixture
def folder(tmp_path, monkeypatch) -> Path:
    root = tmp_path / "notes"
    monkeypatch.setenv("MNEMA_LIVE_DIR", str(root))
    monkeypatch.delenv("MNEMA_RUNNER", raising=False)
    base = root / "Работа" / "2026-10-01_Созвон"
    _tone(base / "mic.wav", 120)
    _tone(base / "system.wav", 120)
    (base / "transcript.txt").write_text(TEXT, encoding="utf-8")
    (base / "summary.txt").write_text("Прежний пересказ.\n", encoding="utf-8")
    track = {"engine": "gigaam", "lang": "ru", "seconds": 120.0}
    run = meta.Run(status="ok", started=meta.now(), finished=meta.now())
    data = run.model_dump(mode="json") | {"tracks": {"mic": track, "system": dict(track)}}
    (base / meta.META_FILE).write_text(
        json.dumps({"version": 1, "id": "11111111-1111-4111-8111-111111111111",
                    "started": "2026-10-01T10:00:00+03:00", "runs": [data]})
    )  # fmt: skip
    return base


def _data(base: Path) -> dict:
    return json.loads((base / meta.META_FILE).read_text(encoding="utf-8"))


def test_text_is_cut_by_time_and_counted_from_the_new_start() -> None:
    """What was said before the start is gone, a paragraph under way at the start stays whole,
    later times shift; text without times cannot be cut."""
    assert cut_text(TEXT, 0, 100) == TEXT.rpartition("\n\n")[0] + "\n"
    assert cut_text(TEXT, 30, 100) == (
        "[0:00] system: Длинный рассказ до сороковой секунды.\n\n[0:15] mic: Главное.\n\n"
        "[0:40] system: Пока.\n"
    )
    assert cut_text("[1:00:05] mic: Поздно.\n", 3600, 3700) == "[0:05] mic: Поздно.\n"
    assert cut_text("mic: Без времени.\n", 0, 100) == ""


def test_trim_in_place_keeps_the_recording_and_trashes_the_full_one(folder, tmp_path) -> None:
    """The same recording gets shorter: its folder, id and start stay; the full one with its
    texts lies in the Trash under its name; nothing else is left next to it."""
    bin = tmp_path / "bin"
    bin.mkdir()
    before = _data(folder)
    assert trim(folder, 30, 90, trash=lambda p: p.rename(bin / p.name)) == folder
    assert _seconds(folder / "mic.wav") == _seconds(folder / "system.wav") == list(range(31, 91))
    assert "Главное" in (folder / "transcript.txt").read_text(encoding="utf-8")
    after = _data(folder)
    assert (after["id"], after["started"]) == (before["id"], before["started"])
    assert after["runs"][-1]["tracks"]["mic"]["seconds"] == 60.0
    full = bin / folder.name
    assert _seconds(full / "mic.wav") == list(range(1, 121))
    assert (full / "transcript.txt").read_text(encoding="utf-8") == TEXT
    assert [p.name for p in folder.parent.iterdir()] == [folder.name]


def test_failed_trash_or_empty_part_leaves_the_recording_as_it_was(folder) -> None:
    def no_trash(path: Path) -> None:
        raise OSError("no access")

    before = {p.name: p.read_bytes() for p in folder.iterdir()}
    with pytest.raises(OSError, match="no access"):
        trim(folder, 0, 60, trash=no_trash)
    with pytest.raises(MediaError):
        trim(folder, 200, 300)  # past the end
    assert {p.name: p.read_bytes() for p in folder.iterdir()} == before


class _Window:
    """The Mac side: the window's answer, the Trash is a folder."""

    def __init__(self, bin: Path, answer) -> None:
        self.bin, self.answer = bin, answer

    def ask_range(self, req, on_done) -> None:
        on_done(self.answer(req))

    def trash(self, path: Path) -> None:
        self.bin.mkdir(exist_ok=True)
        path.rename(self.bin / path.name)

    def __getattr__(self, name):
        return lambda *a, **k: None


@pytest.mark.parametrize("replace", [True, False])
def test_new_end_in_the_window_redoes_only_the_summary(
    folder, tmp_path, monkeypatch, replace
) -> None:
    """Moving the end in "Process recording" recognizes nothing: the transcript is cut and the
    summary is written from it. While it is written there is one card per recording and none is
    "Not processed"; the full recording is replaced, or kept with the part next to it."""
    import mnema.live.setup as setup_mod

    monkeypatch.setattr("mnema.core.base.STANDALONE", True)  # the Mac: no server needed
    monkeypatch.setenv("MNEMA_MODEL", "openai/gpt-x")
    monkeypatch.setenv("MNEMA_API_KEY", "k")
    monkeypatch.setattr(setup_mod, "dispatch", lambda *a, **k: pytest.fail("recognized again"))
    root = folder.parents[1]
    seen: list = []
    asked: list[str] = []

    def model(system, content, **k):
        cards = rt.shown(library(root).cards)
        env, prefs = MenuEnv(), rt.prefs
        panel = panel_model(rt.state, prefs, env, cards, settings_model(prefs, env))
        rt._scan_unfinished()
        seen.append(([(c.busy, c.status) for c in panel.cards], rt.state.unfinished))
        asked.append(content)
        return json.dumps({"title": "Новое", "about": "Короче.", "summary": ["Главное."]})

    monkeypatch.setattr(claude, "_stream_text", model)
    platform = _Window(
        tmp_path / "bin",
        lambda req: RangeAnswer(start="0:00:00", end="0:01:30", title=req.name, replace=replace),
    )
    rt = BarRuntime(platform=platform, prefs_file=tmp_path / "bar.json")  # ty: ignore[invalid-argument-type]
    rt._ask_range_for(folder)
    rt.join(timeout=10)

    assert rt.state.error == "" and len(asked) == 1
    assert "Пока." in asked[0] and "Забыл выключить" not in asked[0]
    [(cards, unfinished)] = seen
    assert unfinished == [] and not any("Не обработана" in status for _busy, status in cards)
    assert sorted(busy for busy, _status in cards) == ([True] if replace else [False, True])
    done = [p for p in folder.parent.iterdir() if p != folder] if not replace else [folder]
    assert len(done) == 1
    assert (done[0] / "summary.txt").read_text(encoding="utf-8").startswith("Короче.")
    assert _seconds(done[0] / "mic.wav") == list(range(1, 91))
    assert (tmp_path / "bin").exists() is replace
    if not replace:
        assert _seconds(folder / "mic.wav") == list(range(1, 121))
        assert _data(done[0])["id"] != _data(folder)["id"]


def test_part_recognized_again_is_not_a_second_card(folder, tmp_path, monkeypatch) -> None:
    """Another language chosen for the part: it is recognized in a folder of its own, but the list
    shows one recording, in progress, until the part is ready."""
    root = folder.parents[1]
    seen: list = []

    def recover(base, config, connection, *, on_base, **kw):
        part = base.with_name(f"{base.name} (0.00–0.01)")
        _tone(part / "mic.wav", 5)
        on_base(part)
        seen.append([c.path for c in rt.shown(library(root).cards)])
        return LiveResult(base=part), ""

    monkeypatch.setattr("mnema.live.recording_client.recover_on_node", recover)
    rt = BarRuntime(prefs_file=tmp_path / "bar.json")
    rt.recover(folder, start=0.0, end=60.0, lang="en", replace=True)
    rt.join(timeout=10)
    assert seen == [[folder]]
    assert len(rt.shown(library(root).cards)) == 2  # it is over: both are there
