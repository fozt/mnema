""" "About me and terms" in the app settings: the summary templates of the library and its sections
(live.persist.SUMMARY_TEMPLATE) are edited in one window on the Mac; Linux opens the common file;
what is saved reaches the summary as the hint."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from mnema.bar.forms import FormEvent
from mnema.bar.protocol import FormAsk, FormFieldKind, FormOp
from mnema.bar.runtime import BarRuntime
from mnema.bar.settings_model import settings_model
from mnema.core import base
from mnema.live.persist import summary_hint


class _App:
    """The app: the form window's states and the files it was asked to open."""

    def __init__(self) -> None:
        self.shown: list[FormAsk | None] = []
        self.opened: list[Path] = []
        self.on_event: Callable[[FormEvent | None], None] = lambda ev: None

    def open_form(self, ask: FormAsk, on_event: Callable[[FormEvent | None], None]) -> Any:
        self.on_event = on_event
        self.shown.append(ask)
        return self.shown.append

    def submit(self, values: dict[str, str]) -> FormAsk | None:
        self.on_event(FormEvent(op=FormOp.SUBMIT, values=values, rev=1))
        return self.shown[-1]

    def open(self, path: Path) -> None:
        self.opened.append(path)

    def notify(self, title: str, message: str, path: Any) -> None: ...


@pytest.fixture
def library(monkeypatch, tmp_path) -> Path:
    root = tmp_path / "mnema"
    (root / "Garden" / "2026-12-14_Летучка").mkdir(parents=True)
    (root / "Garden" / "2026-12-14_Летучка" / "transcript.txt").write_text("[0:01] mic: Привет")
    monkeypatch.setenv("MNEMA_LIVE_DIR", str(root))
    return root


def _runtime(tmp_path: Path, *, mac: bool, monkeypatch) -> tuple[BarRuntime, _App]:
    monkeypatch.setattr(base, "STANDALONE", mac)
    app = _App()
    return BarRuntime(platform=app, prefs_file=tmp_path / "bar.json"), app


def _texts(ask: FormAsk | None) -> dict[str, str]:
    assert ask is not None
    return {f.id: f.value for f in ask.fields if f.kind == FormFieldKind.TEXT}


def test_settings_have_one_row_however_many_sections(library, monkeypatch, tmp_path) -> None:
    for n in range(10):
        (library / f"Раздел {n}" / "2026-12-14_Летучка").mkdir(parents=True)
    rt, _app = _runtime(tmp_path, mac=True, monkeypatch=monkeypatch)
    fields = settings_model(rt.prefs, rt.menu_env()).tabs[0].sections[1].fields
    rows = [(f.title, f.value) for f in fields if (f.key or "").startswith("summary_template")]
    assert rows == [("О себе и термины", "Изменить…")]


def test_one_window_edits_the_common_text_and_the_section(library, monkeypatch, tmp_path) -> None:
    (library / ".mnema-summary.md").write_text("Меня зовут Аня.\n")
    rt, app = _runtime(tmp_path, mac=True, monkeypatch=monkeypatch)
    rt.handle("summary_template")
    ask = app.shown[0]
    assert ask is not None
    choice = ask.fields[0]
    assert [(c.key, c.title, c.checked) for c in choice.choices] == [
        ("text", "Все записи", True),
        ("text:Garden", "Garden", False),
    ]
    assert _texts(ask) == {"text": "Меня зовут Аня.\n", "text:Garden": ""}
    assert {f.shown_by for f in ask.fields[1:]} == {choice.id}

    values = {
        "section": "text:Garden",
        "text": "Я Аня.",
        "text:Garden": "  Термины: Figma, SQL.  ",
    }
    assert app.submit(values) is None  # saved, the window closes
    record = library / "Garden" / "2026-12-14_Летучка"
    assert summary_hint(record, library) == "Я Аня.\n\nТермины: Figma, SQL."


def test_a_library_without_sections_has_just_the_text(monkeypatch, tmp_path) -> None:
    root = tmp_path / "mnema"
    root.mkdir()
    monkeypatch.setenv("MNEMA_LIVE_DIR", str(root))
    rt, app = _runtime(tmp_path, mac=True, monkeypatch=monkeypatch)
    rt.handle("summary_template")
    ask = app.shown[0]
    assert ask is not None
    assert [(f.id, f.shown_by) for f in ask.fields] == [("text", "")]


def test_emptied_text_is_removed_and_the_others_stay(library, monkeypatch, tmp_path) -> None:
    common, section = library / ".mnema-summary.md", library / "Garden" / ".mnema-summary.md"
    common.write_text("Меня зовут Аня.\n")
    section.write_text("Термины: SQL.\n")
    rt, app = _runtime(tmp_path, mac=True, monkeypatch=monkeypatch)
    rt.handle("summary_template")
    section.write_text("Термины: SQL, MR.\n")  # edited in a text editor meanwhile
    assert app.submit({"text": "   ", "text:Garden": "Термины: SQL.\n"}) is None
    assert not common.exists()
    assert section.read_text() == "Термины: SQL, MR.\n"


def test_too_long_text_keeps_the_window_and_the_files(library, monkeypatch, tmp_path) -> None:
    rt, app = _runtime(tmp_path, mac=True, monkeypatch=monkeypatch)
    rt.handle("summary_template")
    typed = {"text": "Меня зовут Аня.", "text:Garden": "а" * 4001}
    shown = app.submit(typed)
    assert shown is not None and shown.error.startswith("Garden") and "4000" in shown.error
    assert _texts(shown) == typed  # what was typed stays
    assert not list(library.rglob(".mnema-summary.md"))


def test_linux_opens_the_file_in_the_text_editor(library, monkeypatch, tmp_path) -> None:
    rt, app = _runtime(tmp_path, mac=False, monkeypatch=monkeypatch)
    rt.handle("summary_template")
    assert app.opened == [library / ".mnema-summary.md"]
    assert app.opened[0].exists() and app.shown == []
