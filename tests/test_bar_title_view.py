"""The panel's title field (the next recording or the one being made), a title edited in place on
a card, and a recording opened in the panel with its whole summary."""

from __future__ import annotations

import base64
import io
import unicodedata
from datetime import datetime
from pathlib import Path

import pytest
from test_bar import _AskPlatform, _job_key, _patch_record
from test_bar_headless import _engine, _line, _Out
from test_bar_panel import _action, _card, _panel, _Platform, _rec

from mnema.bar.panel import panel_model
from mnema.bar.protocol import ActionMsg, AskMsg, PanelMsg, StateMsg, SummaryLine
from mnema.bar.recordings import Speakers
from mnema.bar.runtime import BarRuntime
from mnema.bar.settings_model import settings_model
from mnema.bar.state import BarPrefs, BarState, MenuEnv, Phase
from mnema.live import meta
from mnema.live.meta import SpeakerEntry
from mnema.live.people import Person, Sample


@pytest.fixture
def root(monkeypatch, tmp_path) -> Path:
    """The library root of the engine tests."""
    folder = tmp_path / "notes"
    folder.mkdir()
    monkeypatch.setenv("MNEMA_LIVE_DIR", str(folder))
    return folder


# ── the section's titles ────────────────────────────────────────────────────────


def test_titles_of_a_section_frequent_first_then_recent(tmp_path) -> None:
    """Per section, frequent first, a tie goes to the recent one; a part label and the "(2)" of
    a taken name do not count, the letter case is the latest one's; time-named recordings have
    no title."""

    def rec(name: str, title: str | None, day: int, section: str = "Garden"):
        return _card(
            tmp_path / name, title=title, section=section, started=datetime(2026, 12, day, 11)
        )

    cards = [
        rec("a", "летучка", 1),
        rec("b", "Летучка (2)", 2),
        rec("c", "Летучка (0.10–1.35)", 3),
        rec("d", "Летучка", 4),
        rec("e", "Планёрка", 5),
        rec("f", "Планёрка", 9),
        rec("g", "Встреча", 6),
        rec("h", "Встреча", 7),
        rec("i", "Планирование", 8),
        rec("n", unicodedata.normalize("NFD", "Летучка"), 1),  # a folder named in Finder
        rec("j", None, 10),
        rec("k", "Разговор", 2, section="Личное"),
    ]
    titles = {s.section: [(t.title, t.count) for t in s.titles] for s in _panel(cards=cards).titles}
    assert titles == {
        "Garden": [("Летучка", 5), ("Планёрка", 2), ("Встреча", 2), ("Планирование", 1)],
        "Личное": [("Разговор", 1)],
    }


# ── a recording opened in the panel ─────────────────────────────────────────────


SUMMARY = (
    "Команда сверила генерацию изображений\nи ошибки ТСД.\n\n"
    "- [0:00] Редактирование изображений\n"
    "  - Смена модели создаёт новую картинку,\n    предложили ограничить выбор\n"
    "  - Файлы внешней модели не видны\n"
    "- [1:02:03] Интеграция с Боссом\n"
    "- Без времени\n"
)


def test_card_click_opens_the_whole_summary_by_points(tmp_path) -> None:
    """The view: title, date · length · section, the summary as paragraphs, points with their
    time and points under them (continued lines joined); Copy takes summary.txt as is; then
    the transcript and the folder, and the card's menu."""
    card = _card(
        tmp_path / "a",
        title="Летучка",
        section="Garden",
        has_summary=True,
        gist="Суть",
        summary=SUMMARY,
    )
    panel = _panel(cards=[card])
    assert panel.view is None
    [shown] = panel.cards
    view = _panel(BarState(viewing=card.id), cards=[card]).view
    assert view is not None
    assert (view.title, view.subtitle) == ("Летучка", "Сегодня, 9:15 · 14 мин · Garden")
    assert view.lines == [
        SummaryLine(kind="text", text="Команда сверила генерацию изображений и ошибки ТСД."),
        SummaryLine(kind="point", text="Редактирование изображений", at="0:00"),
        SummaryLine(
            kind="sub", text="Смена модели создаёт новую картинку, предложили ограничить выбор"
        ),
        SummaryLine(kind="sub", text="Файлы внешней модели не видны"),
        SummaryLine(kind="point", text="Интеграция с Боссом", at="1:02:03"),
        SummaryLine(kind="point", text="Без времени"),
    ]
    assert (view.text, view.copy_title, view.detail) == (SUMMARY.strip(), "Копировать", "")
    assert [(b.key, b.title) for b in view.buttons] == [
        (f"record:{card.id}:transcript", "Расшифровка"),
        (f"record:{card.id}:folder", "Папка"),
    ]
    assert view.menu == shown.menu and view.rename_key == f"record:{card.id}:rename"
    assert (view.back.key, view.back.title) == ("view_close", "Записи")


def test_view_without_summary_shows_the_state_and_its_button(tmp_path) -> None:
    """An unprocessed recording opens too: its state instead of the summary, Process… and the
    folder; nothing to copy."""
    from mnema.live.meta import RecordState

    card = _card(tmp_path / "u", has_text=False, state=RecordState.UNPROCESSED)
    view = _panel(BarState(viewing=card.id), cards=[card]).view
    assert view is not None
    assert (view.lines, view.copy_title, view.detail, view.detail_warn) == (
        [], "", "Не обработана", True,
    )  # fmt: skip
    assert [b.title for b in view.buttons] == ["Обработать…", "Папка"]


def test_click_opens_the_view_back_closes_it_and_a_gone_recording_has_none(
    monkeypatch, tmp_path
) -> None:
    notes = tmp_path / "notes"
    folder = _rec(notes, "2026-09-30_Летучка", datetime(2026, 9, 30, 9, 0))
    monkeypatch.setenv("MNEMA_LIVE_DIR", str(notes))
    platform = _Platform()
    rt = BarRuntime(platform=platform, prefs_file=tmp_path / "bar.json")
    rt.handle(_action(folder, "view"))
    assert rt.state.viewing is not None and platform.opened == []  # nothing opens outside
    assert _panel(rt.state, cards=[]).view is None  # the recording is gone: the feed
    rt.handle("view_close")
    assert rt.state.viewing is None


def test_panel_opens_on_the_feed_again(tmp_path, root) -> None:
    """The engine: a click opens the view; closing the panel returns it to the feed."""
    _rec(root, "2026-09-30_Летучка", datetime(2026, 9, 30, 9, 0))
    out = _Out()
    engine = _engine(tmp_path, root, out)
    engine.send_state()
    [card] = out.rest()[-1].panel.cards
    engine.run(
        io.StringIO(
            _line(PanelMsg(open=True)) + _line(ActionMsg(key=card.open_key or ""))
            + _line(PanelMsg(open=False))
        )
    )  # fmt: skip
    views = [m.panel.view for m in out.rest() if isinstance(m, StateMsg)]
    assert any(v is not None and v.title == "Летучка" for v in views) and views[-1] is None


# ── a title edited in place ─────────────────────────────────────────────────────


def test_rename_with_a_typed_title_opens_no_window(monkeypatch, tmp_path) -> None:
    """The card's title edited in place renames the folder at once; an emptied field changes
    nothing; without a typed title the key still opens the window (Linux)."""
    notes = tmp_path / "notes"
    folder = _rec(notes, "2026-09-30_10-05", datetime(2026, 9, 30, 10, 5))
    monkeypatch.setenv("MNEMA_LIVE_DIR", str(notes))
    platform = _Platform("Из окна")
    rt = BarRuntime(platform=platform, prefs_file=tmp_path / "bar.json")
    key = _action(folder, "rename")
    rt.handle(key, "  Летучка  ")
    assert platform.asked == [] and (notes / "2026-09-30_Летучка").is_dir()
    rt.handle(key, "   ")
    assert (notes / "2026-09-30_Летучка").is_dir()
    rt.handle(key)
    assert platform.asked == ["Летучка"] and (notes / "2026-09-30_Из окна").is_dir()


def test_typed_title_of_a_recording_being_processed_names_its_folder(monkeypatch, tmp_path) -> None:
    """ "Set title…" edited in place on the processing card: no window, the folder gets it."""
    import mnema.live.setup as setup_mod

    captured: dict = {}
    _patch_record(monkeypatch, tmp_path, captured)
    monkeypatch.setattr(
        setup_mod.claude, "title_ex", lambda *a, **k: pytest.fail("название задано")
    )
    rt: BarRuntime | None = None
    typed: list[bool] = []

    def on_change() -> None:  # the processing card's title was edited in place, once
        if rt is not None and rt.state.running and not typed:
            typed.append(True)
            rt.handle(_job_key(rt, "title"), "Летучка с командой")

    platform = _AskPlatform(None)
    rt = BarRuntime(on_change=on_change, platform=platform, prefs_file=tmp_path / "bar.json")
    rt.handle("start")
    assert captured["started"].wait(timeout=10)
    rt.handle("stop")
    rt.join(timeout=20)
    assert platform.asked == []
    assert rt.state.last_result is not None
    assert rt.state.last_result.parent.name.endswith("_Летучка с командой")


# ── the title field ─────────────────────────────────────────────────────────────


def _record(monkeypatch, tmp_path, *, before: str | None, during: str | None):
    """Record once with a title typed before the start and/or while recording."""
    import mnema.live.setup as setup_mod

    captured: dict = {}
    _patch_record(monkeypatch, tmp_path, captured)
    monkeypatch.setattr(setup_mod.claude, "title_ex", lambda *a, **k: ("Модель", "cloud", None))
    platform = _AskPlatform(None)
    rt = BarRuntime(platform=platform, prefs_file=tmp_path / "bar.json")
    rt.prefs.summary = False
    if before is not None:
        rt.handle("record_title", before)
    rt.handle("start")
    assert captured["started"].wait(timeout=10)
    if during is not None:
        rt.handle("record_title", during)
    rt.handle("stop")
    rt.join(timeout=20)
    assert rt.state.last_result is not None
    return rt, platform, rt.state.last_result.parent.name


@pytest.mark.parametrize(
    ("before", "during", "name"),
    [
        ("Летучка", None, "Летучка"),  # typed before the start
        (None, "Планёрка", "Планёрка"),  # typed while recording
        ("Летучка", "Летучка с командой", "Летучка с командой"),  # changed while recording
    ],
)
def test_typed_title_names_the_recording_and_asks_nothing(
    monkeypatch, tmp_path, before, during, name
) -> None:
    rt, platform, folder = _record(monkeypatch, tmp_path, before=before, during=during)
    assert folder.endswith("_" + name)
    assert platform.asked == []  # no title window after processing
    assert rt.state.title == ""  # the next recording starts untitled


def test_cleared_title_leaves_naming_to_the_model(monkeypatch, tmp_path) -> None:
    """A title typed and then cleared while recording: the model names it, the window asks."""
    rt, platform, folder = _record(monkeypatch, tmp_path, before="Летучка", during="")
    assert folder.endswith("_Модель") and platform.asked == ["Модель"]


def test_title_field_shows_the_typed_title_and_the_recording_section(tmp_path) -> None:
    from mnema.bar.state import BarPrefs, Phase

    prefs = BarPrefs(record_section="Garden")
    panel = _panel(BarState(title="Летучка"), prefs=prefs)
    assert panel.idle is not None and panel.idle.title is not None
    field = panel.idle.title
    assert (field.key, field.value, field.placeholder) == (
        "record_title",
        "Летучка",
        "Придумает модель",
    )
    assert field.section == ""  # «Garden» is not a library section here: the root
    recording = _panel(BarState(phase=Phase.RECORDING, title="Летучка"), prefs=prefs).recording
    assert recording is not None and recording.title == field


def test_engine_takes_the_typed_title(tmp_path, root) -> None:
    """The app sends the field's text with its key; the next state shows it."""
    out = _Out()
    engine = _engine(tmp_path, root, out)
    engine.run(io.StringIO(_line(ActionMsg(key="record_title", value="Летучка"))))
    msgs = out.rest()
    assert not [m for m in msgs if isinstance(m, AskMsg)]
    states = [m for m in msgs if isinstance(m, StateMsg)]
    assert states[-1].panel.idle.title.value == "Летучка"
    assert engine.rt.state.title == "Летучка"


# ── the speakers of an opened recording ─────────────────────────────────────────


def test_a_speaker_named_in_the_opened_recording(tmp_path, root) -> None:
    """The engine: the opened recording lists its speakers with a stretch of the track to listen
    to; a typed name goes to the transcript and is suggested in the section from then on."""
    folder = _rec(root, "2026-09-30_Летучка", datetime(2026, 9, 30, 9, 0))
    (folder / "transcript.txt").write_text(
        "[0:00] system 1: Привет, начнём с задач на сегодня.\n\n[0:04] system 2: Давай.\n",
        encoding="utf-8",
    )
    (folder / "system.wav").write_bytes(bytes(100))
    voices = [
        SpeakerEntry(label=f"system {n}", voice=base64.b64encode(half).decode(), model="m")
        for n, half in ((1, b"\x00\x3c" + bytes(510)), (2, bytes(2) + b"\x00\x3c" + bytes(508)))
    ]
    meta.append(folder, meta.Run(voices=voices))
    out = _Out()
    engine = _engine(tmp_path, root, out)
    engine.send_state()
    [card] = out.rest()[-1].panel.cards
    engine.rt.handle(f"record:{card.id}:view")
    engine.send_state()
    view = out.rest()[-1].panel.view
    assert [(s.title, s.name) for s in view.speakers] == [
        ("Собеседник 1", ""),
        ("Собеседник 2", ""),
    ]
    sample = view.speakers[0].sample
    assert (Path(sample.path).name, sample.start) == ("system.wav", 0.0) and sample.seconds <= 4

    engine.rt.handle(view.speakers[1].key, "Роман")
    engine.send_state()
    view = out.rest()[-1].panel.view
    assert [s.title for s in view.speakers] == ["Собеседник 1", "Роман"]
    assert [(n.title, n.count) for n in view.names] == [("Роман", 1)]
    assert "[0:04] Роман: Давай." in (folder / "transcript.txt").read_text(encoding="utf-8")

    engine.rt.handle(view.speakers[0].key, "a: b")
    assert "до 40 знаков" in engine.rt.state.error


def test_no_voice_plays_while_a_recording_is_made(tmp_path) -> None:
    """The system track would record it."""
    card = _card(tmp_path / "a", title="Летучка")
    found = Speakers(
        people=[Person(label="system 1", sample=Sample(track="system", start=0, seconds=3))],
        audio={"system": tmp_path / "system.wav"},
    )

    def row(phase: Phase):
        state, prefs, env = BarState(viewing=card.id, phase=phase), BarPrefs(), MenuEnv(mac=True)
        view = panel_model(
            state, prefs, env, [card], settings_model(prefs, env), speakers=found
        ).view  # fmt: skip
        return view.speakers[0]

    assert row(Phase.IDLE).sample is not None
    assert row(Phase.RECORDING).sample is None
