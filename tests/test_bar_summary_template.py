""" "About me and terms…" in the app settings: the library's and each section's summary template
(live.persist.SUMMARY_TEMPLATE) is edited in a window on the Mac and opened as a file on Linux;
what is saved reaches the summary as the hint."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from mnema.bar.forms import FormEvent
from mnema.bar.protocol import FieldKind, FormAsk, FormFieldKind, FormOp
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

    def submit(self, text: str) -> FormAsk | None:
        self.on_event(FormEvent(op=FormOp.SUBMIT, values={"text": text}, rev=1))
        return self.shown[-1]

    def open(self, path: Path) -> None:
        self.opened.append(path)

    def notify(self, title: str, message: str, path: Any) -> None: ...


@pytest.fixture
def library(monkeypatch, tmp_path) -> Path:
    root = tmp_path / "mnema"
    (root / "Grass" / "2026-12-14_Дейли").mkdir(parents=True)
    (root / "Grass" / "2026-12-14_Дейли" / "transcript.txt").write_text("[0:01] mic: Привет")
    monkeypatch.setenv("MNEMA_LIVE_DIR", str(root))
    return root


def _runtime(tmp_path: Path, *, mac: bool, monkeypatch) -> tuple[BarRuntime, _App]:
    monkeypatch.setattr(base, "STANDALONE", mac)
    app = _App()
    return BarRuntime(platform=app, prefs_file=tmp_path / "bar.json"), app


def test_settings_offer_the_common_text_and_each_section(library, monkeypatch, tmp_path):
    rt, _app = _runtime(tmp_path, mac=True, monkeypatch=monkeypatch)
    model = settings_model(rt.prefs, rt.menu_env(), sections=rt.record_sections())
    buttons = {
        f.key: f.title
        for f in model.tabs[0].sections[1].fields
        if f.kind == FieldKind.BUTTON and f.key.startswith("summary_template")
    }
    assert buttons == {
        "summary_template": "О себе и термины…",
        "summary_template:Grass": "О себе и термины: Grass…",
    }


def test_mac_window_edits_the_text_the_summary_reads(library, monkeypatch, tmp_path) -> None:
    (library / ".mnema-summary.md").write_text("Меня зовут Гриша.\n")
    rt, app = _runtime(tmp_path, mac=True, monkeypatch=monkeypatch)
    rt.handle("summary_template")
    [field] = app.shown[0].fields
    assert (field.kind, field.value) == (FormFieldKind.TEXT, "Меня зовут Гриша.\n")
    assert app.submit("Меня зовут Гриша.") is None  # saved, the window closes

    rt.handle("summary_template:Grass")
    assert app.shown[-1].fields[0].value == ""
    assert app.submit("  Термины: Power BI, SQL.  ") is None

    record = library / "Grass" / "2026-12-14_Дейли"
    assert summary_hint(record, library) == "Меня зовут Гриша.\n\nТермины: Power BI, SQL."


def test_saving_empty_text_removes_it(library, monkeypatch, tmp_path) -> None:
    (library / ".mnema-summary.md").write_text("Меня зовут Гриша.\n")
    rt, app = _runtime(tmp_path, mac=True, monkeypatch=monkeypatch)
    rt.handle("summary_template")
    assert app.submit("   ") is None
    assert summary_hint(library / "Запись", library) is None


def test_too_long_text_keeps_the_window_and_the_file(library, monkeypatch, tmp_path) -> None:
    rt, app = _runtime(tmp_path, mac=True, monkeypatch=monkeypatch)
    rt.handle("summary_template")
    shown = app.submit("а" * 4001)
    assert shown is not None and "4000" in shown.error
    assert shown.fields[0].value == "а" * 4001  # what was typed stays
    assert not (library / ".mnema-summary.md").exists()


def test_linux_opens_the_file_in_the_text_editor(library, monkeypatch, tmp_path) -> None:
    rt, app = _runtime(tmp_path, mac=False, monkeypatch=monkeypatch)
    rt.handle("summary_template:Grass")
    assert app.opened == [library / "Grass" / ".mnema-summary.md"]
    assert app.opened[0].exists() and app.shown == []


def test_a_folder_that_is_not_a_section_is_ignored(library, monkeypatch, tmp_path) -> None:
    rt, app = _runtime(tmp_path, mac=True, monkeypatch=monkeypatch)
    rt.handle("summary_template:../outside")
    assert app.shown == [] and not (tmp_path / ".mnema-summary.md").exists()
