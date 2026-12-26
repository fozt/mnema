"""The overview of a section: made from its summaries by the user's model, kept up to date by each
new recording, given to the model with the next transcript, shown in the panel."""

import json
from pathlib import Path

import pytest

from mnema.bar.panel import panel_model
from mnema.bar.recordings import library
from mnema.bar.runtime import BarRuntime
from mnema.bar.settings_model import settings_model
from mnema.bar.state import MenuEnv
from mnema.live import meta, overview
from mnema.llm import claude

FIRST = "## Люди\n- Оля — моя сестра (02.10).\n\n## Открыто\n- Отчёт (01.10)."


def _record(section: Path, day: int, summary: str) -> Path:
    folder = section / f"2026-10-{day:02d}_Созвон"
    folder.mkdir(parents=True)
    (folder / "transcript.txt").write_text("[0:00] mic: привет, Толя\n", encoding="utf-8")
    if summary:
        (folder / "summary.txt").write_text(summary + "\n", encoding="utf-8")
    meta.append(folder, meta.Run(status="ok"))
    meta.set_started(folder, f"2026-10-{day:02d}T10:00:00+03:00")
    return folder


@pytest.fixture
def model(monkeypatch, tmp_path) -> list[tuple[str, str]]:
    """The Mac's own model: what it was asked; it answers with an overview or a summary."""
    monkeypatch.setenv("MNEMA_LIVE_DIR", str(tmp_path / "lib"))
    monkeypatch.delenv("MNEMA_RUNNER", raising=False)
    monkeypatch.setattr("mnema.core.base.STANDALONE", True)
    monkeypatch.setenv("MNEMA_MODEL", "openai/gpt-x")
    monkeypatch.setenv("MNEMA_API_KEY", "k")
    asked: list[tuple[str, str]] = []

    def answer(system, content, **k):
        asked.append((system, content))
        if "Ты ведёшь сводку" in system:
            made = sum("Ты ведёшь сводку" in s for s, _c in asked)
            return FIRST if made == 1 else f"## Открыто\n- Ничего, версия {made}."
        return json.dumps({"title": "Т", "about": "Отчёт сдан.", "topics": []}, ensure_ascii=False)

    monkeypatch.setattr(claude, "_stream_text", answer)
    return asked


def _join(rt: BarRuntime) -> None:
    import threading

    rt.join(timeout=10)
    for thread in threading.enumerate():
        if thread.name == "mnema-bar-overview":
            thread.join(timeout=10)


def test_overview_is_put_together_then_follows_each_new_recording(model, tmp_path) -> None:
    """The button makes it from all the summaries with the user's own text; a new recording is
    summarized with it at hand and updates it by its own summary only; one made earlier than the
    overview's last recording does not touch it. Nothing appears until the button is pressed."""
    lib = tmp_path / "lib"
    section = lib / "Семья"
    _record(section, 1, "Отчёт взял я.")
    _record(section, 2, "Говорили с Олей.")
    (section / ".mnema-summary.md").write_text("Оля — моя сестра.", encoding="utf-8")
    rt = BarRuntime(prefs_file=tmp_path / "bar.json")
    old = _record(section, 1 + 28, "")
    rt.summarize(old)
    _join(rt)
    assert overview.read(section) is None and len(model) == 1  # not asked for yet
    (old / "summary.txt").unlink()

    rt.handle("overview:update:Семья")
    _join(rt)
    system, content = model[-1]
    assert "Оля — моя сестра." in system
    assert content.index("Отчёт взял я.") < content.index("Говорили с Олей.")
    made = overview.read(section)
    assert made is not None and made.text == FIRST and made.recordings == 2

    new = _record(section, 5, "")
    rt.summarize(new)
    _join(rt)
    (summary, _text), (update, news) = model[-2:]
    assert FIRST in summary  # the summary was written knowing who is who
    assert FIRST in news and "Отчёт сдан." in news and "Отчёт взял я." not in news
    assert "Ты ведёшь сводку" in update
    made = overview.read(section)
    assert made is not None and made.text.endswith("версия 2.") and made.until.day == 5

    asked = len(model)
    rt.summarize(section / "2026-10-02_Созвон")
    _join(rt)
    assert len(model) == asked + 1  # its summary alone


def test_the_panel_shows_the_overview_with_the_own_text_and_a_refusal(model, tmp_path) -> None:
    """The section's row says how fresh the overview is; opened, it has the user's own text, then
    the model's headings and points; when the model refuses, the reason is there and the overview
    stays."""
    lib = tmp_path / "lib"
    _record(lib / "Семья", 2, "Говорили с Олей.")
    rt = BarRuntime(prefs_file=tmp_path / "bar.json")

    def shown(about: str = ""):
        cards = library(lib).cards
        env = MenuEnv(mac=True)
        found = {"Семья": overview.read(lib / "Семья")}
        return panel_model(
            rt.state, rt.prefs, env, cards, settings_model(rt.prefs, env),
            sections=["Семья"], overviews=found, about=about,
        )  # fmt: skip

    [row] = shown().overviews
    assert (row.section, row.busy) == ("Семья", False)
    rt.handle(row.key)
    view = shown().view
    assert view is not None and view.lines == [] and view.buttons[0].title == "Собрать"
    rt.handle(view.buttons[0].key)
    _join(rt)
    view = shown("Я работаю в бюро.").view
    assert view is not None and view.text == FIRST and view.buttons[0].title == "Обновить"
    assert [(x.kind, x.text) for x in view.lines][:4] == [
        ("head", "О себе и термины"),
        ("text", "Я работаю в бюро."),
        ("head", "Люди"),
        ("point", "Оля — моя сестра (02.10)."),
    ]
    assert "из 1 записи" in shown().overviews[0].detail

    def refuse(*a, **k):
        raise RuntimeError("insufficient_quota")

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(claude, "_stream_text", refuse)
        rt.handle(view.buttons[0].key)
        _join(rt)
    view = shown().view
    assert view is not None and view.detail.startswith("Сводка не составлена") and view.detail_warn
    assert view.text == FIRST and not view.busy
    rt.handle("overview:view:../x")
    assert rt.state.viewing == "overview:Семья"
