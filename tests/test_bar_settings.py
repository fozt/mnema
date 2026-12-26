"""Settings as one model (mnema/bar/settings_model.py): the macOS and Linux settings windows are
built from it; the shortcut and summary language are BarRuntime.handle actions."""

from __future__ import annotations

import json
import queue
import re
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
from dotenv import dotenv_values

from mnema import __version__
from mnema.bar.forms import FormEvent, ServerFlow
from mnema.bar.protocol import (
    FieldKind,
    FormAsk,
    FormOp,
    Role,
    SettingsField,
    SettingsModel,
    Tone,
)
from mnema.bar.runtime import BarRuntime
from mnema.bar.settings_model import HOTKEY_BUSY, HOTKEY_INVALID, settings_model
from mnema.bar.state import (
    BarPrefs,
    MenuEnv,
    Phase,
    Recognition,
    asr_options,
    discreet_title,
    load_prefs,
    save_prefs,
    valid_hotkey,
)
from mnema.i18n import using
from mnema.install_setup import NEW_INVITE, PASTE_INVITE
from mnema.llm import providers

HOTKEYS = json.loads(
    (Path(__file__).parent / "fixtures/hotkeys-v1.json").read_text(encoding="utf-8")
)


def _fields(model: SettingsModel) -> list[SettingsField]:
    return [f for t in model.tabs for s in t.sections for f in s.fields]


def _field(model: SettingsModel, title: str) -> SettingsField:
    return next(f for f in _fields(model) if f.title == title)


@pytest.fixture
def rt(monkeypatch, tmp_path) -> BarRuntime:
    monkeypatch.setenv("MNEMA_LIVE_DIR", str(tmp_path / "notes"))
    return BarRuntime(prefs_file=tmp_path / "bar.json")


_ASR = [
    ("auto", "Автоматически"),
    ("parakeet", "Parakeet"),
    ("gigaam", "GigaAM"),
    ("cohere", "Cohere"),
]
HOME = MenuEnv(
    mac=True, server="http://srv:8123", server_ok=True, server_name="Дом", server_records=128,
    server_llm=True, server_model="gemini/gemini-flash-latest", asr_choices=_ASR,
)  # fmt: skip


@pytest.mark.parametrize("idle", [True, False], ids=["idle", "busy"])
def test_mac_settings_are_what_the_app_fixtures_show(monkeypatch, idle) -> None:
    """The Mac's Recording and Server tabs with the server "Дом" and a model match the Fixtures
    Swift draws the settings and checks the layout from."""
    from mnema.bar.protocol import _settings_sample
    from mnema.core import base

    monkeypatch.setattr(base, "STANDALONE", True)
    built = settings_model(BarPrefs(hotkey="ctrl+opt+R", autostart=True), HOME, idle=idle)
    sample = _settings_sample(idle=idle)
    assert [t.id for t in built.tabs] == ["record", "server", "general"]
    assert built.tabs[:2] == sample.tabs[:2]


def test_record_tab_and_server_buttons_locked_while_busy() -> None:
    """While recording or processing the Recording tab is unavailable with its options (handle does
    not change it then), and so are the server buttons; the Model row, the server state, the
    shortcut, hiding the recording, autostart and quit always stay."""
    prefs = BarPrefs()
    idle = _fields(settings_model(prefs, HOME))
    assert [f.key for f in idle if not f.enabled] == []
    busy = _fields(settings_model(prefs, HOME, idle=False))
    assert [f.title for f in busy if not f.enabled] == [
        "Микрофон", "Системный звук", "Экран", "Качество видео", "Распознавание", "Движок",
        "Выбрать модель…", "Составлять пересказ", "Язык пересказа", "Разделять собеседников",
        "Подключить другой…",
        "Отключить", "Задать ключ DeepL…",
    ]  # fmt: skip
    assert [c.key for f in busy for c in f.choices if c.enabled] == []
    assert [f.title for f in busy if f.enabled] == [
        "Модель", "О себе и термины", "Дом", "Записей на сервере", "Живой перевод",
        "Начать или остановить запись",
        "Скрывать запись в строке меню", "Открывать при входе в систему", "Завершить Mnema",
        f"Mnema {__version__}", "Проверить обновления",
    ]  # fmt: skip


def test_model_row_and_choice_only_on_the_mac() -> None:
    """On the Mac the Model row and "Choose model…" are above the toggle, with no note on it: the
    Mac's own model without a server, the user's on the connected server; Linux summarizes with
    the server's model, with no row or button and the note "Model not set up"."""

    def processing(env: MenuEnv) -> list[tuple]:
        [tab] = [t for t in settings_model(BarPrefs(), env).tabs if t.id == "record"]
        [section] = [s for s in tab.sections if s.title == "Обработка"]
        return [(f.title, f.value, f.detail, f.tone, f.key) for f in section.fields]

    assert processing(MenuEnv(mac=True))[:5] == [
        ("Распознавание", "на этом Mac", "", Tone.NONE, None),
        ("Движок", "Автоматически", "", Tone.NONE, None),
        ("Модель", "Не настроена", "", Tone.WARN, None),
        ("Выбрать модель…", "", "", Tone.NONE, "model_setup"),
        ("Составлять пересказ", "", "", Tone.NONE, "summary"),
    ]
    alone = processing(MenuEnv(mac=True, model="deepseek/deepseek-chat"))[2]
    assert alone == ("Модель", "deepseek/deepseek-chat", "", Tone.OK, None)
    assert processing(HOME)[2:4] == [
        ("Модель", "gemini/gemini-flash-latest", "", Tone.OK, None),
        ("Выбрать модель…", "", "", Tone.NONE, "model_setup"),
    ]
    linux = processing(MenuEnv(server="http://srv:8123"))
    assert [row[0] for row in linux] == [
        "Распознавание", "Движок", "Составлять пересказ", "Язык пересказа", "О себе и термины",
        "Разделять собеседников",
    ]  # fmt: skip
    assert linux[2][2] == "Модель не настроена"
    assert processing(MenuEnv(server="http://srv:8123", server_llm=True))[2][2] == ""


def test_server_states() -> None:
    """Connection: the server by name with the address as a note; the recordings of the last sync
    with it; "Connect…" without a server and after a token refusal, otherwise "Connect another…".
    """

    def server(env: MenuEnv) -> list[tuple]:
        [tab] = [t for t in settings_model(BarPrefs(), env).tabs if t.id == "server"]
        return [(f.kind, f.title, f.value, f.detail, f.key, f.role) for f in tab.sections[0].fields]

    status, button = FieldKind.STATUS, FieldKind.BUTTON
    for env in (MenuEnv(), MenuEnv(mac=True)):
        assert server(env) == [
            (status, "Сервер", "Не подключён", "", None, Role.NORMAL),
            (button, "Подключить…", "", "", "server_setup", Role.NORMAL),
        ]
    assert server(HOME) == [
        (status, "Дом", "Подключён", "srv:8123", None, Role.NORMAL),
        (status, "Записей на сервере", "128", "", None, Role.NORMAL),
        (button, "Подключить другой…", "", "", "server_setup", Role.NORMAL),
        (button, "Отключить", "", "", "server_off", Role.DESTRUCTIVE),
    ]
    unnamed = server(MenuEnv(server="http://srv:8123/", server_ok=True))
    assert unnamed[0][1:4] == ("srv:8123", "Подключён", "") and len(unnamed) == 3
    down = server(MenuEnv(server="https://srv", server_name="Дом"))
    assert (down[0][2], down[1][1]) == ("Недоступен", "Подключить другой…")
    refused = server(MenuEnv(server="https://srv", server_name="Дом", server_auth=False))
    assert (refused[0][2], refused[1][1]) == ("Нужно новое приглашение", "Подключить…")
    tones = [
        settings_model(BarPrefs(), env).tabs[1].sections[0].fields[0].tone
        for env in (
            MenuEnv(), MenuEnv(mac=True), MenuEnv(server="http://s", server_ok=True),
            MenuEnv(server="http://s"), MenuEnv(server="http://s", server_auth=False),
        )
    ]  # fmt: skip
    assert tones == [Tone.WARN, Tone.NONE, Tone.OK, Tone.WARN, Tone.ERROR]


def _checkpoint(server: str, count: int, foreign: str = "") -> None:
    """sync.json of the last sync with server: count recordings."""
    from uuid import uuid4

    from mnema.sync.state import Checkpoint, checkpoint_path, save

    ids = [str(uuid4()) for _ in range(count)]
    records = {
        i: {"id": i, "path": f"Запись {n}", "files": {}, "tag": "t"} for n, i in enumerate(ids)
    }
    save(
        checkpoint_path(),
        Checkpoint.model_validate({"server": server, "records": records, "foreign": foreign}),
    )


def test_records_on_server_only_from_the_sync_with_this_server(monkeypatch, tmp_path) -> None:
    """Recordings on the server is the count of the last sync when it was with the connected
    server; another server or none, or another library on it, no row."""
    rt = BarRuntime(prefs_file=tmp_path / "bar.json")
    _checkpoint("http://srv:8123", 3)
    assert rt.menu_env().server_records is None  # no server connected
    monkeypatch.setenv("MNEMA_RUNNER", "http://srv:8123")
    assert rt.menu_env().server_records == 3
    _checkpoint("http://srv:8123", 5)  # synced again
    assert rt.menu_env().server_records == 5
    _checkpoint("http://srv:8123", 5, foreign="L2")  # the server has another library now
    assert rt.menu_env().server_records is None
    monkeypatch.setenv("MNEMA_RUNNER", "http://other:8000")
    assert rt.menu_env().server_records is None


def test_records_on_server_wait_for_a_sync_after_a_new_invitation(monkeypatch, tmp_path) -> None:
    """A new invitation at the address of the last sync (another device token, maybe another
    user): no row until a sync tells whose library the server has; saving the same address with
    the saved token again keeps it."""
    tokens = iter(["first", "second"])

    def node(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/devices/claim":
            return httpx.Response(200, json={"token": next(tokens), "device": {"id": "d1"}})
        return _mnema_server(request)

    _transport(monkeypatch, node)
    rt = BarRuntime(prefs_file=tmp_path / "bar.json")
    assert ServerFlow().submit({"connection": "http://srv:8123#invite=a"}, force=False) is None
    _checkpoint("http://srv:8123", 3)
    assert ServerFlow().submit({"connection": "http://srv:8123"}, force=False) is None
    assert rt.menu_env().server_records == 3
    assert ServerFlow().submit({"connection": "http://srv:8123#invite=b"}, force=False) is None
    assert rt.menu_env().server_records is None


@pytest.mark.parametrize(
    ("mac", "place"), [(True, "на этом Mac"), (False, "на этом компьютере")], ids=["mac", "linux"]
)
def test_disconnect_asks_first_and_keeps_the_library(
    monkeypatch, tmp_path, env_file, mac, place
) -> None:
    """Disconnect asks first, naming the server; Cancel changes nothing; Disconnect empties the
    address and token in .env (owner only), sync from the previous point stays intact, no
    notification. While recording the button does nothing."""
    from mnema.config import set_env
    from mnema.core import base
    from mnema.sync.state import checkpoint_path

    monkeypatch.setattr(base, "STANDALONE", mac)
    monkeypatch.delenv("MNEMA_RUNNER")
    monkeypatch.delenv("MNEMA_TOKEN")
    set_env({"MNEMA_RUNNER": "http://srv:8123", "MNEMA_TOKEN": "s3cret-token"})
    _checkpoint("http://srv:8123", 2)
    platform = _LiveForms()
    rt = BarRuntime(platform=platform, prefs_file=tmp_path / "bar.json")
    rt.server_name = "Дом"
    rt.state.phase = Phase.RECORDING
    rt.handle("server_off")
    assert platform.confirms == []
    rt.state.phase = Phase.IDLE
    platform.yes = False
    rt.handle("server_off")
    assert platform.confirms == [
        (
            "Отключиться от сервера «Дом»?",
            f"Записи останутся {place} и на сервере. Подключиться снова можно по новому "
            "приглашению с сервера",
            "Отключить",
        )
    ]
    assert rt.server == "http://srv:8123"
    rt.server_name = "Сервер"  # the default name is not repeated
    rt.handle("server_off")
    assert platform.confirms[-1][0] == "Отключиться от сервера?"
    platform.yes = True
    sync = checkpoint_path().read_bytes()
    rt.handle("server_off")
    env = dotenv_values(env_file)
    assert (env["MNEMA_RUNNER"], env["MNEMA_TOKEN"]) == ("", "")
    assert env_file.stat().st_mode & 0o777 == 0o600 and rt.server is None
    assert checkpoint_path().read_bytes() == sync and platform.notes == []
    [tab] = [t for t in settings_model(rt.prefs, rt.menu_env()).tabs if t.id == "server"]
    assert [f.title for f in tab.sections[0].fields] == ["Сервер", "Подключить…"]


def test_disconnect_answer_after_another_server_was_connected_changes_nothing(
    monkeypatch, tmp_path, env_file
) -> None:
    """Another server was connected while the question was open: the Disconnect answer belongs to
    the former one."""
    from mnema.config import set_env

    monkeypatch.delenv("MNEMA_RUNNER")
    set_env({"MNEMA_RUNNER": "http://srv:8123"})
    answers: list[Callable[[bool], None]] = []
    platform = _LiveForms()
    platform.confirm = lambda title, message, ok, on_done: answers.append(on_done)
    rt = BarRuntime(platform=platform, prefs_file=tmp_path / "bar.json")
    rt.handle("server_off")
    set_env({"MNEMA_RUNNER": "http://other:8000"})
    answers[0](True)
    assert dotenv_values(env_file)["MNEMA_RUNNER"] == "http://other:8000"


def _hotkey_field(rt: BarRuntime) -> SettingsField:
    model = settings_model(rt.prefs, MenuEnv(mac=True), hotkey_error=rt.hotkey_error)
    return _field(model, "Начать или остановить запись")


def test_hotkey_actions(rt: BarRuntime, tmp_path) -> None:
    """A shortcut from the settings field: a valid one is remembered; an invalid one (the Mac only
    parses the press) keeps the old one with an error on the field; one taken by the system is
    dropped with an error; an empty one is dropped."""
    prefs_file = tmp_path / "bar.json"
    rt.handle("hotkey:ctrl+opt+R")
    assert rt.prefs.hotkey == "ctrl+opt+R" and load_prefs(prefs_file).hotkey == "ctrl+opt+R"
    for bad in HOTKEYS["invalid"]:
        rt.handle(f"hotkey:{bad}")
        field = _hotkey_field(rt)
        assert (field.value, bool(field.error)) == ("ctrl+opt+R", True), bad
    assert load_prefs(prefs_file).hotkey == "ctrl+opt+R"
    rt.handle("hotkey_busy:cmd+F5")  # a stale answer: what is taken is not what is set now
    assert rt.prefs.hotkey == "ctrl+opt+R"

    rt.handle("hotkey_busy:ctrl+opt+R")
    field = _hotkey_field(rt)
    assert rt.prefs.hotkey is None and load_prefs(prefs_file).hotkey is None
    assert field.value == "" and field.error

    rt.handle("hotkey:cmd+shift+Space")
    assert rt.prefs.hotkey == "cmd+shift+Space" and not _hotkey_field(rt).error
    rt.handle("hotkey:")
    assert rt.prefs.hotkey is None and load_prefs(prefs_file).hotkey is None


def test_hotkey_rule_is_shared_with_the_mac_app() -> None:
    """Which shortcuts the engine accepts is tests/fixtures/hotkeys-v1.json, also read by
    HotKeyTests.swift: a key the engine accepts the Mac has too, and the other way round."""
    assert all(valid_hotkey(f"ctrl+opt+{key}") for key in HOTKEYS["keys"])
    assert not any(valid_hotkey(f"ctrl+opt+{key}") for key in HOTKEYS["unknown"])
    assert all(valid_hotkey(spec) for spec in HOTKEYS["valid"])
    assert not any(valid_hotkey(spec) for spec in HOTKEYS["invalid"])


@pytest.mark.parametrize(
    ("written", "shown"),
    [("shift+R", ""), ("ctrl+ctrl+R", ""), ("R", ""), ("cmd+ctrl+R", "cmd+ctrl+R")],
)
def test_hotkey_written_into_bar_json_by_hand_follows_the_same_rule(tmp_path, written, shown):
    """A shortcut written into bar.json by hand follows the field's rule: an invalid one is neither
    shown nor passed to the Mac (which only parses it)."""
    import json

    path = tmp_path / "bar.json"
    path.write_text(json.dumps({"hotkey": written}))
    field = _field(
        settings_model(load_prefs(path), MenuEnv(mac=True)), "Начать или остановить запись"
    )
    assert field.value == shown


def test_summary_lang_choice(rt: BarRuntime, tmp_path) -> None:
    rt.handle("summary_lang:en")
    assert rt.prefs.summary_lang == "en" and load_prefs(tmp_path / "bar.json").summary_lang == "en"
    assert _field(settings_model(rt.prefs, MenuEnv()), "Язык пересказа").value == ("английский")
    rt.handle("summary_lang:auto")
    assert rt.prefs.summary_lang is None
    rt.state.phase = Phase.RECORDING
    rt.handle("summary_lang:ru")  # the next recording's settings do not change while recording
    assert rt.prefs.summary_lang is None


# windows with a check: address, states


@pytest.fixture
def env_file(monkeypatch, tmp_path):
    """The test's ~/.config/mnema/.env; the window also writes the process environment, which
    teardown restores."""
    for name in ("MNEMA_RUNNER", "MNEMA_TOKEN", "HF_TOKEN", "HUGGING_FACE_HUB_TOKEN"):
        monkeypatch.setenv(name, "")
    monkeypatch.setenv("MNEMA_ASR_THREADS", "4")
    monkeypatch.setenv("MNEMA_LIVE_DIR", str(tmp_path / "notes"))  # connecting opens it
    return tmp_path / ".config/mnema/.env"


def _transport(monkeypatch, handler: Callable[[httpx.Request], httpx.Response]) -> None:
    monkeypatch.setattr(providers, "TRANSPORT", httpx.MockTransport(handler))


def _mnema_server(request: httpx.Request) -> httpx.Response:
    """Servers by name: down does not answer, locked is 401, other is not Mnema, srv is Mnema."""
    host = request.url.host
    if host == "down":
        raise httpx.ConnectError("нет связи", request=request)
    if host == "locked":
        return httpx.Response(401)
    if host == "other":
        return httpx.Response(200, json={"service": "other"})
    return httpx.Response(200, json={"ok": True, "llm": False})


def test_server_window_checks_before_saving(monkeypatch, tmp_path, env_file) -> None:
    """The Server window: an invitation or an open server's address, a line with a token is
    refused; saves what passed the check, or on "Save anyway"."""
    _transport(monkeypatch, _mnema_server)
    flow = ServerFlow()
    first = flow.ask()
    assert [(f.id, f.placeholder) for f in first.fields] == [
        ("connection", "Приглашение с сервера"),
    ]
    assert first.ok == "Проверить и сохранить" and not first.force

    def error(connection: str, *, force: bool = False) -> tuple[str, str]:
        ask = flow.submit({"connection": connection}, force=force)
        assert ask is not None
        return ask.error, ask.force

    assert error(" ") == (PASTE_INVITE, "")
    assert error("srv 8000")[1] == ""
    for force in (False, True):
        assert error("srv:8000#token=s3cret-token", force=force) == (PASTE_INVITE, "")
    again = "Сохранить всё равно"
    assert error("down:8000") == ("Сервер не отвечает. Проверьте адрес и запущен ли сервер", again)
    assert error("locked") == (PASTE_INVITE, again)
    assert error("other:8000") == ("По этому адресу нет сервера Mnema", again)
    assert not env_file.exists()

    assert flow.submit({"connection": "srv:8000"}, force=False) is None
    env = dotenv_values(env_file)
    assert (env["MNEMA_RUNNER"], env["MNEMA_TOKEN"]) == ("http://srv:8000", "")
    assert env_file.stat().st_mode & 0o777 == 0o600 and flow.result == (True, True)
    rt = BarRuntime(prefs_file=tmp_path / "bar.json")
    assert rt.menu_env().server == "http://srv:8000"
    assert [f.placeholder for f in ServerFlow().ask().fields] == ["http://srv:8000"]
    assert ServerFlow().submit({"connection": "down"}, force=True) is None
    env = dotenv_values(env_file)
    assert (env["MNEMA_RUNNER"], env["MNEMA_TOKEN"]) == ("http://down", "")


def test_server_window_keeps_the_saved_token_for_the_same_address(
    monkeypatch, tmp_path, env_file
) -> None:
    """A saved device token goes only to the same address: an empty field and the same address are
    checked with it, a refused one gives "New invitation needed". The token never reaches the
    window or the app settings."""
    seen: list[tuple[str, str | None]] = []

    def server(request: httpx.Request) -> httpx.Response:
        seen.append((request.url.host, request.headers.get("authorization")))
        return _mnema_server(request)

    _transport(monkeypatch, server)
    monkeypatch.setenv("MNEMA_RUNNER", "http://locked")
    monkeypatch.setenv("MNEMA_TOKEN", "s3cret-token")
    flow = ServerFlow()
    assert "s3cret-token" not in flow.ask().model_dump_json()
    for typed in ("", "locked"):
        ask = flow.submit({"connection": typed}, force=False)
        assert ask is not None and ask.error == NEW_INVITE
    assert seen == [("locked", "Bearer s3cret-token")] * 2
    rt = BarRuntime(prefs_file=tmp_path / "bar.json")
    for idle in (True, False):
        shown = settings_model(rt.prefs, rt.menu_env(), idle=idle).model_dump_json()
        assert "s3cret-token" not in shown
    assert flow.submit({"connection": "locked"}, force=True) is None
    assert dotenv_values(env_file)["MNEMA_TOKEN"] == "s3cret-token"


class _LiveForms:
    """The macOS app with a live form window: every window state goes to a queue."""

    def __init__(self) -> None:
        self.shown: queue.Queue[FormAsk | None] = queue.Queue()
        self.on_event: Callable[[FormEvent | None], None] = lambda ev: None
        self.notes: list[tuple[str, str]] = []
        self.confirms: list[tuple[str, str, str]] = []
        self.yes = True

    def open_form(self, ask: FormAsk, on_event: Callable[[FormEvent | None], None]) -> Any:
        self.on_event = on_event
        self.shown.put(ask)
        return self.shown.put

    def next(self) -> FormAsk | None:
        return self.shown.get(timeout=10)

    def notify(self, title: str, message: str, path: Any) -> None:
        self.notes.append((title, message))

    def confirm(self, title: str, message: str, ok: str, on_done: Callable[[bool], None]) -> None:
        self.confirms.append((title, message, ok))
        on_done(self.yes)

    def open(self, path: Any) -> None: ...

    def reveal(self, path: Any) -> None: ...


def _join(name: str) -> None:
    for t in threading.enumerate():
        if t.name == name:
            t.join(timeout=10)


def test_server_window_busy_then_result_one_check_at_a_time(monkeypatch, tmp_path, env_file):
    """A window event: "Checking…" at once, then the result with the event number; while a check
    runs, other window events are ignored; "Save anyway" saves and closes the window, and the menu
    is reread at once. A window closed during the check gets no result."""
    gate, hosts = threading.Event(), []

    def slow(request: httpx.Request) -> httpx.Response:
        hosts.append(request.url.host)
        assert gate.wait(10)
        raise httpx.ConnectError("нет связи", request=request)

    _transport(monkeypatch, slow)
    platform = _LiveForms()
    rt = BarRuntime(platform=platform, prefs_file=tmp_path / "bar.json")
    rt.handle("server_setup")
    assert platform.next().title == "Подключение к серверу"
    values = {"connection": "srv:8000"}
    platform.on_event(FormEvent(op=FormOp.SUBMIT, values=values, rev=1))
    busy = platform.next()
    assert busy is not None and (busy.busy, busy.rev, busy.error) == ("Проверяю…", 1, "")
    platform.on_event(FormEvent(op=FormOp.SUBMIT, values=values, rev=2))
    gate.set()
    failed = platform.next()
    assert failed is not None and (failed.rev, failed.busy, failed.force) == (
        1, "", "Сохранить всё равно",
    )  # fmt: skip
    assert failed.error == "Сервер не отвечает. Проверьте адрес и запущен ли сервер"
    assert hosts == ["srv"]
    rev = rt.env_rev
    platform.on_event(FormEvent(op=FormOp.FORCE, values=values, rev=3))
    assert platform.next().busy == "Проверяю…"
    assert platform.next() is None  # saved: close the window
    _join("mnema-bar-form")  # the window closes before the menu environment updates
    assert dotenv_values(env_file)["MNEMA_RUNNER"] == "http://srv:8000" and hosts == ["srv"]
    assert rt.server == "http://srv:8000" and not rt.server_ok and rt.env_rev > rev

    gate.clear()
    rt.handle("server_setup")
    platform.next()
    platform.on_event(FormEvent(op=FormOp.SUBMIT, values={"connection": "other"}, rev=1))
    platform.next()  # "Checking…"
    platform.on_event(None)  # window closed
    gate.set()
    _join("mnema-bar-form")
    assert platform.shown.empty() and dotenv_values(env_file)["MNEMA_RUNNER"] == "http://srv:8000"

    rt.state.phase = Phase.RECORDING
    rt.handle("server_setup")  # no server window while recording
    assert platform.shown.empty()


def test_invite_with_line_breaks_is_refused_before_any_request(monkeypatch, env_file) -> None:
    """An invitation copied with a line break inside is a red line without a request: it never goes
    into a request (or whole into the error text and the log)."""
    sent: list[str] = []
    _transport(monkeypatch, lambda r: sent.append(str(r.url)) or httpx.Response(200, json={}))
    ask = ServerFlow().submit({"connection": "srv:8000#invite=abc%0Adef"}, force=False)
    assert ask is not None and ask.error and "abc" not in ask.error and sent == []


def test_general_tab_shows_the_update_state_and_its_actions() -> None:
    """General → Updates: the state now, never when it was checked; "Update" only when there is
    something to install, and not while recording, processing or updating."""
    from mnema import __version__

    title = f"Mnema {__version__}"

    def section(env: MenuEnv, idle: bool = True):
        [tab] = [t for t in settings_model(BarPrefs(), env, idle=idle).tabs if t.id == "general"]
        return {f.title: f for f in tab.sections[-1].fields}

    def row(env: MenuEnv):
        status = section(env)[title]
        return status.value, status.detail, status.progress

    assert row(MenuEnv(mac=True)) == ("", "", None)
    assert "Обновить" not in section(MenuEnv(mac=True))
    assert row(MenuEnv(mac=True, update_checked=True)) == ("Последняя версия", "", None)
    checking = section(MenuEnv(mac=True, update_checked=True, update_checking=True))
    assert checking[title].value == "Проверяю…" and checking[title].tone == Tone.BUSY
    assert not checking["Проверить обновления"].enabled
    found = section(MenuEnv(mac=True, update="0.4.0", update_checked=True))
    assert (found[title].value, found[title].tone) == ("Доступна версия 0.4.0", Tone.WARN)
    assert found["Обновить"].key == "update" and found["Обновить"].enabled
    assert not section(MenuEnv(mac=True, update="0.4.0"), idle=False)["Обновить"].enabled
    rechecking = MenuEnv(mac=True, update="0.4.0", update_checked=True, update_checking=True)
    assert not section(rechecking)["Обновить"].enabled  # the click would be dropped
    downloading = MenuEnv(
        mac=True, update="0.4.0", update_step="Скачиваю Mnema 0.4.0…", update_progress=0.42
    )
    assert row(downloading) == ("Скачиваю Mnema 0.4.0… 42\u00a0%", "", 0.42)
    going = section(MenuEnv(mac=True, update="0.4.0", update_step="Устанавливаю Mnema 0.4.0…"))
    assert (going[title].value, going[title].progress) == ("Устанавливаю Mnema 0.4.0…", None)
    assert not going["Обновить"].enabled and not going["Проверить обновления"].enabled
    unavailable = section(MenuEnv(update_checked=True, update_error="Канал ещё не опубликован"))
    assert row(MenuEnv(update_checked=True, update_error="Канал ещё не опубликован")) == (
        "Не удалось проверить",
        "Канал ещё не опубликован",
        None,
    )
    assert unavailable["Проверить снова"].key == "update_check"
    failed = MenuEnv(update="0.4.0", update_checked=True, update_error="Нет места на диске")
    assert row(failed) == ("Не удалось обновить", "Нет места на диске", None)
    assert section(failed)["Обновить"].enabled


def test_updates_are_checked_every_12_hours_of_the_clock_and_an_hour_after_a_failure(
    monkeypatch, tmp_path
) -> None:
    """The app checks for updates on its own: at start, then every 12 hours by the wall clock (it
    runs on while the Mac sleeps); a failed check, such as no network right after login, is
    retried in an hour; a clock set back does not stop the checks."""
    from mnema import update

    asked = []
    online = threading.Event()

    def manifest(request: httpx.Request) -> httpx.Response:
        asked.append(request.url.path)
        if not online.is_set():
            raise httpx.ConnectError("no network", request=request)
        return httpx.Response(200, json={"version": "0.0.1", "archive": "https://r.test/a",
                                         "sha256": "0" * 64})  # fmt: skip

    monkeypatch.setenv("MNEMA_UPDATE_URL", "https://r.test/latest")
    monkeypatch.setattr(update, "TRANSPORT", httpx.MockTransport(manifest))
    clock = [1_000_000.0]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    rt = BarRuntime(prefs_file=tmp_path / "bar.json")

    def tick(hours: float = 0) -> int:
        clock[0] += hours * 3600
        rt.tick()
        _join("mnema-bar-update-check")
        return len(asked)

    assert tick() == 1  # at start, and the network is not up yet
    assert rt.menu_env().update_error == "Нет связи с сервером обновлений"
    assert tick(0.5) == 1
    online.set()
    assert tick(0.6) == 2  # an hour after the failure
    assert rt.menu_env().update_checked and not rt.menu_env().update_error
    assert tick(11) == 2
    assert tick(1.1) == 3  # 12 hours after the answer
    assert tick(-48) == 4  # the clock went back


def test_processing_tab_offers_local_and_cloud_speech_models() -> None:
    """Linux recognition: the list comes from the server; the saved choice shows while the server
    is unavailable too."""
    env = MenuEnv(
        asr_choices=[("auto", "Автоматически"), ("parakeet", "Parakeet")],
    )
    field = _field(settings_model(BarPrefs(), env), "Движок")
    assert [(c.key, c.title) for c in field.choices] == [
        ("asr:auto", "Автоматически"), ("asr:parakeet", "Parakeet"),
    ]  # fmt: skip
    assert field.value == "Автоматически"
    cloud = BarPrefs(recognition="cloud", asr="openai/gpt-4o-mini-transcribe")
    gone = _field(settings_model(cloud, MenuEnv()), "Движок")
    assert gone.value == "OpenAI" and gone.choices[-1].checked


def test_speech_model_choice_is_remembered(tmp_path) -> None:
    """The recognition choice is remembered between launches (bar.json)."""
    from mnema.bar.runtime import BarRuntime

    rt = BarRuntime(prefs_file=tmp_path / "bar.json")
    rt.handle("asr:parakeet")
    assert BarRuntime(prefs_file=tmp_path / "bar.json").prefs.asr == "parakeet"


@pytest.mark.parametrize(
    ("missing", "configured"),
    [
        (MenuEnv(mac=True), MenuEnv(mac=True, model="gemini/gemini-flash-latest")),  # own model
        (MenuEnv(model="gemini/gemini-flash-latest"), MenuEnv(server_llm=True)),  # server's
    ],
    ids=["mac", "linux"],
)
def test_summary_settings_require_a_model_but_preserve_preference(missing, configured):
    """Summaries come from this Mac's model, on Linux from the server's; without one the toggle is
    unavailable and the choice in bar.json stays."""
    prefs = BarPrefs(summary=True)
    toggle = _field(settings_model(prefs, missing), "Составлять пересказ")
    assert not toggle.enabled and not toggle.checked
    assert not _field(settings_model(prefs, missing), "Язык пересказа").enabled
    toggle = _field(settings_model(prefs, configured), "Составлять пересказ")
    assert toggle.enabled and toggle.checked
    assert _field(settings_model(prefs, configured), "Язык пересказа").enabled
    off = settings_model(BarPrefs(summary=False), configured)
    assert not _field(off, "Язык пересказа").enabled  # summaries off


def test_server_token_survives_configuration_reload(monkeypatch, env_file):
    """A device token with characters like ${SHELL} goes into .env as is, without substitution."""
    from mnema.config import Settings, load_env

    token = "literal-${SHELL}-token"

    def node(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/devices/claim":
            return httpx.Response(200, json={"token": token, "device": {"id": "d1"}})
        return _mnema_server(request)

    _transport(monkeypatch, node)
    assert ServerFlow().submit({"connection": "http://srv#invite=code"}, force=False) is None
    monkeypatch.delenv("MNEMA_TOKEN")
    load_env()
    assert Settings().token == token


def test_quit_keeps_settings_written_while_running(rt: BarRuntime, tmp_path) -> None:
    """Settings changed while the app was running (the installer, another window): quitting does
    not bring back the old ones from the app's memory."""
    path = tmp_path / "bar.json"
    outside = load_prefs(path)
    outside.asr = "parakeet"
    save_prefs(outside, path)
    rt.handle("quit")
    assert rt.quit_requested and load_prefs(path).asr == "parakeet"


_MODEL = {"model": "deepseek/deepseek-chat", "key": "…a1B2", "asr_key": None, "deepl_key": None}


def _home_server(monkeypatch, handler: Callable[[httpx.Request], httpx.Response] | None = None):
    """The connected server "Дом" with the user's model, its engines and cloud recognition,
    through MockTransport."""
    import mnema.client as client_mod

    real = client_mod.MnemaClient
    answers = {
        "/api/capabilities": {"ok": True, "llm": True, "name": "Дом"},
        "/api/model": _MODEL,
        "/api/node/asr": {
            "choices": [
                {"id": "auto", "title": "Автоматически"},
                {"id": "parakeet", "title": "Parakeet"},
                {"id": "openai/gpt-transcribe", "title": "OpenAI"},
            ]
        },
    }
    transport = httpx.MockTransport(
        handler or (lambda r: httpx.Response(200, json=answers[r.url.path]))
    )
    monkeypatch.setattr(
        client_mod,
        "MnemaClient",
        lambda url, *, token=None: real(url, token=token, transport=transport),
    )


def _processing(rt: BarRuntime) -> dict[str, SettingsField]:
    [tab] = [t for t in settings_model(rt.prefs, rt.menu_env()).tabs if t.id == "record"]
    [section] = [s for s in tab.sections if s.title == "Обработка"]
    return {f.title: f for f in section.fields}


def _settled() -> None:
    for name in ("mnema-bar-ping", "mnema-bar-asr-choices"):
        _join(name)


def test_mac_switches_where_recognition_runs(monkeypatch, tmp_path) -> None:
    """Recognition on the Mac: On this Mac lists its own engines, On the server the server's
    engines, In the cloud the cloud models with "Set the OpenAI key…" while the user has no key;
    the choice goes to bar.json and does not change while recording. The Model row is the
    user's model on the connected server in every place."""
    from mnema import node_settings
    from mnema.core import base
    from tests.mac_helper_stub import install

    monkeypatch.setattr(base, "STANDALONE", True)
    install(monkeypatch, tmp_path / "Mnema.app")
    monkeypatch.setenv("MNEMA_LIVE_DIR", str(tmp_path / "notes"))
    monkeypatch.setenv("MNEMA_RUNNER", "http://srv:8123")
    _home_server(monkeypatch)
    rt = BarRuntime(prefs_file=tmp_path / "bar.json")
    _settled()
    rows = _processing(rt)
    assert [(c.key, c.title, c.checked, c.enabled) for c in rows["Распознавание"].choices] == [
        ("recognition:mac", "На этом Mac", True, True),
        ("recognition:server", "На сервере", False, True),
        ("recognition:cloud", "В облаке", False, True),
    ]
    assert (rows["Модель"].value, rows["Модель"].tone) == ("deepseek/deepseek-chat", Tone.OK)
    assert "Выбрать модель…" in rows and "Задать ключ OpenAI…" not in rows
    own = [f"asr:{c['id']}" for c in node_settings.local_asr_choices()]
    assert own and [c.key for c in rows["Движок"].choices] == own
    assert rt.processing_connection() is None and rt.summary_connection() is not None

    rt.state.phase = Phase.RECORDING
    rt.handle("recognition:server")
    assert rt.prefs.recognition == "mac"
    rt.state.phase = Phase.IDLE
    rt.handle("recognition:server")
    _settled()
    saved = json.loads((tmp_path / "bar.json").read_text(encoding="utf-8"))
    assert saved["recognition"] == "server" and "where" not in saved
    rows = _processing(rt)
    assert rows["Распознавание"].value == "на сервере"
    assert [c.key for c in rows["Движок"].choices] == ["asr:auto", "asr:parakeet"]
    assert rows["Составлять пересказ"].enabled and "Выбрать модель…" in rows
    assert rt.processing_connection() is not None

    rt.handle("asr:parakeet")
    rt.handle("recognition:cloud")
    _settled()
    rows = _processing(rt)
    assert rows["Распознавание"].value == "в облаке"
    assert [c.key for c in rows["Движок"].choices] == ["asr:openai/gpt-transcribe"]
    assert rt.prefs.asr == "openai/gpt-transcribe"
    assert rows["Задать ключ OpenAI…"].key == "asr_key_setup"
    assert rt.processing_connection() is not None

    rt.handle("recognition:mac")
    _settled()
    rows = _processing(rt)
    assert rows["Распознавание"].value == "на этом Mac" and "Выбрать модель…" in rows
    assert rt.prefs.asr == "auto"  # a cloud model is not an engine of this Mac
    assert rt.processing_connection() is None


def test_a_mac_without_mnema_asr_processes_on_the_connected_server(monkeypatch, tmp_path):
    """Without mnema-asr of Mnema.app, On this Mac still goes to the connected server, with the
    server's engines."""
    from mnema.core import base

    monkeypatch.setattr(base, "STANDALONE", True)
    monkeypatch.setenv("MNEMA_ASR", str(tmp_path / "none" / "mnema-asr"))
    monkeypatch.setenv("MNEMA_LIVE_DIR", str(tmp_path / "notes"))
    monkeypatch.setenv("MNEMA_RUNNER", "http://srv:8123")
    _home_server(monkeypatch)
    rt = BarRuntime(prefs_file=tmp_path / "bar.json")
    _settled()
    rows = _processing(rt)
    assert rt.prefs.recognition == "mac"
    assert [c.key for c in rows["Движок"].choices] == ["asr:auto", "asr:parakeet"]
    assert rt.processing_connection() is not None and rt.summary_connection() is not None


def test_old_where_on_the_server_reads_as_recognition_on_the_server(tmp_path) -> None:
    """bar.json of an earlier version: "where": "server" is recognition on the server; any other
    value, or none, is this Mac; the next save writes only "recognition"."""
    from mnema.core import base

    path = tmp_path / "bar.json"
    for where, place in [("server", "server"), ("mac", "mac"), ("x", "mac"), (None, "mac")]:
        path.write_text(json.dumps({"where": where} if where else {}), encoding="utf-8")
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(base, "STANDALONE", True)
            prefs = load_prefs(path)
        assert prefs.recognition == place
    save_prefs(load_prefs(path), path)
    assert "where" not in json.loads(path.read_text(encoding="utf-8"))
    path.write_text(json.dumps({"where": "mac"}), encoding="utf-8")
    assert load_prefs(path).recognition == Recognition.SERVER  # Linux has no "On this Mac"


@pytest.mark.parametrize("old", ["groq/whisper-large-v3", "openai/whisper-1"])
def test_old_cloud_recognition_reads_as_automatic_or_the_cloud_model(tmp_path, old) -> None:
    """A cloud model of an earlier version is no engine any more: on the server it is automatic,
    in the cloud the first cloud model."""
    path = tmp_path / "bar.json"
    for place, asr in [("server", "auto"), ("cloud", "openai/gpt-transcribe")]:
        path.write_text(json.dumps({"recognition": place, "asr": old}), encoding="utf-8")
        assert load_prefs(path).asr == asr


def test_linux_recognizes_on_the_server_or_in_the_cloud(monkeypatch, tmp_path) -> None:
    """Linux has two places, both on the server: On this Mac is not taken, In the cloud is, and
    either way processing goes to the connected server."""
    monkeypatch.setenv("MNEMA_LIVE_DIR", str(tmp_path / "notes"))
    monkeypatch.setenv("MNEMA_RUNNER", "http://srv:8123")
    _home_server(monkeypatch)
    rt = BarRuntime(prefs_file=tmp_path / "bar.json")
    rt.handle("recognition:mac")
    assert rt.prefs.recognition == "server" and rt.processing_connection() is not None
    rt.handle("recognition:cloud")
    _settled()
    assert rt.prefs.recognition == "cloud" and rt.processing_connection() is not None
    assert json.loads((tmp_path / "bar.json").read_text(encoding="utf-8"))["recognition"] == "cloud"
    assert [c.key for c in _processing(rt)["Движок"].choices] == ["asr:openai/gpt-transcribe"]


def test_mac_server_without_a_model_and_without_a_server() -> None:
    """The user has no model on the server: "Model · Not set up" with "Choose model…", summaries
    unavailable; no server: On the server is unavailable and recognition stays on this Mac;
    Linux has no On this Mac."""
    prefs = BarPrefs(recognition="server")
    rows = {f.title: f for f in _fields(settings_model(prefs, HOME.model_copy(update={
        "server_llm": False, "server_model": None})))}  # fmt: skip
    assert (rows["Модель"].value, rows["Модель"].tone) == ("Не настроена", Tone.WARN)
    assert not rows["Составлять пересказ"].enabled and "Выбрать модель…" in rows
    alone = _field(settings_model(prefs, MenuEnv(mac=True)), "Распознавание")
    assert alone.value == "на этом Mac"
    assert [(c.title, c.checked, c.enabled, c.detail) for c in alone.choices] == [
        ("На этом Mac", True, True, ""),
        ("На сервере", False, False, "Сервер не подключён"),
        ("В облаке", False, True, ""),
    ]
    linux = settings_model(BarPrefs(), MenuEnv(server="http://srv:8123", server_name="Дом"))
    place = _field(linux, "Распознавание")
    assert [(c.key, c.checked) for c in place.choices] == [
        ("recognition:server", True),
        ("recognition:cloud", False),
    ]
    assert "Задать ключ OpenAI…" not in [f.title for f in _fields(linux)]


def test_disconnect_returns_recognition_to_this_mac(monkeypatch, tmp_path, env_file) -> None:
    """Disconnect with On the server chosen turns the choice back to On this Mac, in bar.json
    too."""
    from mnema.config import set_env
    from mnema.core import base

    monkeypatch.setattr(base, "STANDALONE", True)
    set_env({"MNEMA_RUNNER": "http://srv:8123", "MNEMA_TOKEN": "s3cret-token"})
    _home_server(monkeypatch)
    rt = BarRuntime(platform=_LiveForms(), prefs_file=tmp_path / "bar.json")
    rt.handle("recognition:server")
    _settled()
    assert rt.processing_connection() is not None
    rt.handle("server_off")
    _settled()
    assert rt.prefs.recognition == "mac" and rt.processing_connection() is None
    saved = json.loads((tmp_path / "bar.json").read_text(encoding="utf-8"))
    assert saved["recognition"] == "mac"
    place = _field(settings_model(rt.prefs, rt.menu_env()), "Распознавание")
    assert [(c.checked, c.enabled) for c in place.choices] == [
        (True, True),
        (False, False),
        (False, True),
    ]


def test_mac_on_server_while_the_server_is_away(monkeypatch, tmp_path) -> None:
    """A Mac set to On the server started while the server "Дом" did not answer: the Model row does
    not claim there is no model and summaries stay available (processing will ask anyway). Once the
    server answers, the app learns its name, the user's model and the engines itself; when it goes
    away again, what is known stays."""
    import mnema.bar.runtime as runtime_mod
    from mnema.core import base

    monkeypatch.setattr(base, "STANDALONE", True)
    monkeypatch.setenv("MNEMA_LIVE_DIR", str(tmp_path / "notes"))
    monkeypatch.setenv("MNEMA_RUNNER", "http://srv:8123")
    save_prefs(BarPrefs(recognition="server"), tmp_path / "bar.json")
    up = threading.Event()
    answers = {
        "/api/capabilities": {"ok": True, "llm": True, "name": "Дом"},
        "/api/model": _MODEL,
        "/api/node/asr": {"choices": [{"id": "parakeet", "title": "Parakeet"}]},
    }

    def handler(request: httpx.Request) -> httpx.Response:
        if not up.is_set():
            raise httpx.ConnectError("нет сети", request=request)
        return httpx.Response(200, json=answers[request.url.path])

    _home_server(monkeypatch, handler)
    rt = BarRuntime(prefs_file=tmp_path / "bar.json")
    rt._update_next = time.time() + 3600  # update checks are not this test's business
    _settled()
    rows = _processing(rt)
    assert rows["Модель"].value != "Не настроена"
    assert rows["Составлять пересказ"].enabled and rows["Составлять пересказ"].checked

    up.set()
    monkeypatch.setattr(runtime_mod, "_REPING_EVERY", 0.0)
    rt.tick()
    _settled()
    _settled()  # the engines come after the server answers
    rows = _processing(rt)
    assert rows["Распознавание"].value == "на сервере"
    assert (rows["Модель"].value, rows["Модель"].tone) == ("deepseek/deepseek-chat", Tone.OK)
    assert "asr:parakeet" in [c.key for c in rows["Движок"].choices]

    up.clear()
    rt.handle("recognition:server")  # ask the server again, and it does not answer
    _settled()
    rows = _processing(rt)
    assert not rt.server_ok
    assert rows["Распознавание"].value == "на сервере"
    assert rows["Модель"].value == "deepseek/deepseek-chat"


def test_mac_server_model_name_unknown_is_not_a_missing_model() -> None:
    """The server summarizes (llm) but the model name is unknown: the Model row does not say "Not
    set up" and summaries stay available."""
    env = HOME.model_copy(update={"server_llm": True, "server_model": None})
    rows = {f.title: f for f in _fields(settings_model(BarPrefs(recognition="server"), env))}
    assert rows["Модель"].value != "Не настроена"
    assert rows["Модель"].tone != Tone.WARN
    assert rows["Составлять пересказ"].enabled


_CYRILLIC = re.compile(r"[А-Яа-яЁё]")
_HOME_EN = HOME.model_copy(update={"server_name": "Home"})


def _texts(model: SettingsModel) -> list[str]:
    texts = [model.title]
    for tab in model.tabs:
        texts += [tab.title, *(s.title for s in tab.sections)]
        for f in (x for s in tab.sections for x in s.fields):
            texts += [f.title, f.value, f.detail, f.placeholder, f.error]
            texts += [t for c in f.choices for t in (c.title, c.detail)]
    return [t for t in texts if t]


@pytest.mark.parametrize(
    ("env", "prefs"),
    [
        (_HOME_EN, BarPrefs(hotkey="ctrl+opt+R")),
        (MenuEnv(mac=True), BarPrefs()),
        (_HOME_EN, BarPrefs(recognition=Recognition.SERVER)),
        (MenuEnv(mac=False), BarPrefs()),
        (MenuEnv(mac=False, server="http://srv:8123", server_auth=False), BarPrefs()),
    ],
    ids=["mac-home", "mac-alone", "mac-on-server", "linux-alone", "linux-new-invite"],
)
def test_settings_render_in_english(env: MenuEnv, prefs: BarPrefs) -> None:
    with using("en"):
        model = settings_model(prefs, env, hotkey_error=HOTKEY_BUSY, idle=False)
        # the discreet toggle and recognition names come from state.py
        foreign = {discreet_title(env.mac), *(t for _k, t in asr_options(env, prefs.asr))}
    texts = [t for t in _texts(model) if t not in foreign]
    assert not [t for t in texts if _CYRILLIC.search(t)]
    assert model.title == "Settings"
    assert [t.title for t in model.tabs] == ["Recording", "Server", "General"]


def test_hotkey_error_is_shown_in_the_interface_language() -> None:
    def error(lang: str) -> str:
        with using(lang):
            model = settings_model(BarPrefs(), HOME, hotkey_error=HOTKEY_INVALID)
        return next(f.error for f in _fields(model) if f.key == "hotkey")

    assert (error("en"), error("ru")) == ("Add ⌃, ⌥ or ⌘", "Добавьте ⌃, ⌥ или ⌘")


def test_forms_render_in_english(env_file) -> None:
    from mnema.bar.forms import ModelFlow, checking

    with using("en"):
        server = ServerFlow().ask()
        flow = ModelFlow()
        provider = flow.ask()
        key = flow.submit({"provider": "gemini"}, force=False)
        busy = checking()
    assert key is not None
    assert (server.title, server.fields[0].label, server.ok) == (
        "Connect to server",
        "Invitation",
        "Check and save",
    )
    assert (provider.title, provider.fields[0].label, provider.ok) == (
        "Summary model",
        "Provider",
        "Next",
    )
    assert key.message.startswith("Get a Gemini key: ") and key.fields[0].label == "API key"
    assert busy == "Checking…"
    # the provider step's message is llm.config.current_line
    for ask in (server, key, provider.model_copy(update={"message": ""})):
        shown = [ask.title, ask.message, ask.ok, ask.cancel]
        shown += [t for f in ask.fields for t in (f.label, f.placeholder)]
        assert not [t for t in shown if _CYRILLIC.search(t)], shown


@pytest.fixture
def mac_helper(monkeypatch, tmp_path):
    """A Mac without a server whose Mnema.app has mnema-asr (a real stub process) and no model."""
    from mnema.core import base
    from tests.mac_helper_stub import Helper

    monkeypatch.setattr(base, "STANDALONE", True)
    monkeypatch.setenv("MNEMA_LIVE_DIR", str(tmp_path / "notes"))
    helper = Helper(tmp_path / "app")
    helper.configure(installed={"parakeet": False, "vad": False})
    monkeypatch.setenv("MNEMA_ASR", str(helper.path))
    return helper


_MAC_ENGINES = ["asr:auto", "asr:parakeet", "asr:gigaam", "asr:cohere"]


def _settled_model() -> None:
    _settled()
    _join("mnema-bar-asr-model")


def _model_row(rt: BarRuntime) -> SettingsField | None:
    return _processing(rt).get("Модель распознавания")


def _until(check: Callable[[], bool]) -> None:
    deadline = time.monotonic() + 10
    while not check():
        assert time.monotonic() < deadline, "the state did not come"
        time.sleep(0.02)


def test_choosing_this_mac_downloads_the_model_with_progress(mac_helper, tmp_path) -> None:
    """Nothing is downloaded until recognition on this Mac is chosen; then the model row shows
    the download, and once it is there the row goes."""
    (tmp_path / "bar.json").write_text(json.dumps({"recognition": "cloud"}), encoding="utf-8")
    gate = tmp_path / "go-on"
    mac_helper.configure(wait_for=str(gate))
    rt = BarRuntime(prefs_file=tmp_path / "bar.json")
    _settled_model()
    assert "Модель распознавания" not in _processing(rt)
    assert not mac_helper.config()["installed"]["parakeet"]

    try:
        rt.handle("recognition:mac")
        _until(lambda: _model_row(rt) is not None and _model_row(rt).progress)
        assert _processing(rt)["Модель распознавания"].value == "Скачиваю… 14\u00a0%"
    finally:
        gate.write_text("")  # the download goes on
    _settled_model()
    rows = _processing(rt)
    assert "Модель распознавания" not in rows and "Скачать" not in rows
    installed = mac_helper.config()["installed"]
    assert installed["parakeet"] and installed["gigaam"] and "cohere" not in installed
    assert [c.key for c in rows["Движок"].choices] == _MAC_ENGINES


def test_choosing_this_mac_with_the_model_there_downloads_nothing(mac_helper, tmp_path) -> None:
    """The model is there: choosing this Mac only reads its state, nothing shows a download."""
    mac_helper.configure(installed={"parakeet": True, "gigaam": True, "vad": True})
    (tmp_path / "bar.json").write_text(json.dumps({"recognition": "cloud"}), encoding="utf-8")
    rt = BarRuntime(prefs_file=tmp_path / "bar.json")
    _settled_model()

    rt.handle("recognition:mac")
    _settled_model()
    rt.handle("asr_model_download")
    _settled_model()

    assert "download" not in mac_helper.operations()
    assert "Модель распознавания" not in _processing(rt)


def test_a_mac_without_the_model_offers_to_download_it_and_tells_why_it_failed(
    mac_helper, tmp_path
) -> None:
    """On this Mac by default: the model is not fetched at start, the row says so with the
    download size; a failed download tells why and offers to try again."""
    rt = BarRuntime(prefs_file=tmp_path / "bar.json")
    _settled_model()
    rows = _processing(rt)
    row = rows["Модель распознавания"]
    assert (row.value, row.detail) == ("Не скачана", "1118 МБ")  # Parakeet and GigaAM
    assert rows["Скачать"].key == "asr_model_download"
    assert not mac_helper.config()["installed"]["parakeet"]

    mac_helper.configure(fail={"download": "no_space"})
    rt.handle("asr_model_download")
    _settled_model()
    rows = _processing(rt)
    row = rows["Модель распознавания"]
    assert (row.value, row.detail, row.tone) == (
        "Не удалось скачать",
        "Не хватает места на диске для модели распознавания",
        Tone.WARN,
    )
    assert rows["Скачать ещё раз"].key == "asr_model_download"

    mac_helper.configure(fail={})
    rt.handle("asr_model_download")
    _settled_model()
    assert "Модель распознавания" not in _processing(rt)


def test_choosing_an_engine_downloads_its_model(mac_helper, tmp_path) -> None:
    mac_helper.configure(installed={"parakeet": True, "gigaam": True, "vad": True})
    rt = BarRuntime(prefs_file=tmp_path / "bar.json")
    _settled_model()
    assert "Модель распознавания" not in _processing(rt)
    rt.handle("asr:cohere")
    _until(lambda: mac_helper.config()["installed"].get("cohere"))
    _settled_model()
    assert "Модель распознавания" not in _processing(rt)
    assert mac_helper.operations().count("download") == 1


def _speakers_rows(env: MenuEnv, prefs: BarPrefs | None = None) -> dict[str, SettingsField]:
    model = settings_model(prefs or BarPrefs(speakers=True), env)
    [tab] = [t for t in model.tabs if t.id == "record"]
    [section] = [s for s in tab.sections if s.title == "Обработка"]
    return {f.title: f for f in section.fields}


def test_telling_speakers_apart_is_off_by_default() -> None:
    rows = _speakers_rows(MenuEnv(mac=True), BarPrefs())
    assert rows["Разделять собеседников"].key == "speakers"
    assert not rows["Разделять собеседников"].checked
    assert "Модель собеседников" not in rows


def test_speaker_model_row_follows_the_download() -> None:
    from mnema.bar.state import LocalModel

    def rows(model: LocalModel):
        return _speakers_rows(MenuEnv(mac=True, speakers_model=model))

    missing = rows(LocalModel(size=25_000_000))
    assert missing["Модель собеседников"].value == "Не скачана"
    assert missing["Скачать"].key == "speakers_model_download"
    assert rows(LocalModel(downloading=True, progress=0.4))["Модель собеседников"].value == (
        "Скачиваю… 40\u00a0%"
    )
    failed = rows(LocalModel(error="no space"))
    assert failed["Скачать ещё раз"].key == "speakers_model_download"
    assert "Модель собеседников" not in rows(LocalModel(installed=True))


def test_no_speaker_model_rows_without_the_switch_or_on_linux_or_off_this_mac() -> None:
    from mnema.bar.state import LocalModel

    model = LocalModel(size=1)
    assert "Модель собеседников" not in _speakers_rows(
        MenuEnv(mac=True, speakers_model=model), BarPrefs()
    )
    linux = _speakers_rows(
        MenuEnv(speakers_model=model), BarPrefs(speakers=True, recognition="server")
    )
    assert linux["Разделять собеседников"].checked and "Модель собеседников" not in linux
    on_server = BarPrefs(speakers=True, recognition="server")
    assert "Модель собеседников" not in _speakers_rows(
        MenuEnv(mac=True, server="http://s", speakers_model=model), on_server
    )


def test_turning_speakers_on_downloads_the_model_and_off_keeps_it(mac_helper, tmp_path) -> None:
    entry = {"id": "speakers", "title": "Speakers", "langs": [], "size": 25_000_000}
    mac_helper.configure(installed={"parakeet": True, "gigaam": True, "vad": True})
    models = json.loads(
        (Path(__file__).parent / "fixtures/asr-helper-v1.json").read_text(encoding="utf-8")
    )["replies"]["models"]["value"]
    mac_helper.configure(result={"models": [*models, {**entry, "installed": False}]})
    rt = BarRuntime(prefs_file=tmp_path / "bar.json")
    _settled_model()
    assert "Модель собеседников" not in _processing(rt)

    rt.handle("speakers")
    _until(lambda: "download" in mac_helper.operations())
    _join("mnema-bar-speakers-model")
    ids = [
        c["request"]["payload"]["id"]
        for c in mac_helper.calls()
        if c["request"]["operation"] == "download"
    ]
    assert "speakers" in ids and rt.prefs.speakers

    rt.handle("speakers")
    _join("mnema-bar-speakers-model")
    assert not rt.prefs.speakers
    assert mac_helper.operations().count("download") == len(ids)


def test_speaker_model_rows_where_processing_runs_on_this_mac() -> None:
    """The cloud without a server still processes on this Mac: the speaker model is offered
    there; with a server the server processes, so no rows."""
    from mnema.bar.state import LocalModel

    model = LocalModel(size=1)
    cloud = BarPrefs(speakers=True, recognition="cloud")
    alone = _speakers_rows(MenuEnv(mac=True, speakers_model=model), cloud)
    assert alone["Скачать"].key == "speakers_model_download"
    with_server = MenuEnv(mac=True, server="http://s", speakers_model=model)
    assert "Модель собеседников" not in _speakers_rows(with_server, cloud)


def test_turning_speakers_on_in_the_cloud_without_a_server_downloads_the_model(
    mac_helper, tmp_path
) -> None:
    entry = {"id": "speakers", "title": "Speakers", "langs": [], "size": 25_000_000}
    mac_helper.configure(result={"models": [{**entry, "installed": False}]})
    (tmp_path / "bar.json").write_text(json.dumps({"recognition": "cloud"}), encoding="utf-8")
    rt = BarRuntime(prefs_file=tmp_path / "bar.json")
    _settled_model()
    assert rt.processing_connection() is None and rt.menu_env().speakers_model is not None

    rt.handle("speakers")
    _until(lambda: "download" in mac_helper.operations())
    _join("mnema-bar-speakers-model")
    ids = [
        c["request"]["payload"]["id"]
        for c in mac_helper.calls()
        if c["request"]["operation"] == "download"
    ]
    assert ids == ["speakers"]


def test_group_calls_are_picked_by_section(monkeypatch, tmp_path) -> None:
    """With speakers told apart, one click leaves group calls in a section only, the next adds
    another; the row is not there while the speakers are not told apart or without sections."""
    root = tmp_path / "notes"
    for name in ("Работа", "Учёба"):
        (root / name / "2026-10-01_08-00").mkdir(parents=True)
        (root / name / "2026-10-01_08-00" / "transcript.txt").write_text("mic: план\n")
    monkeypatch.setenv("MNEMA_LIVE_DIR", str(root))
    rt = BarRuntime(prefs_file=tmp_path / "bar.json")
    rt.prefs.speakers = True

    def row() -> SettingsField | None:
        model = settings_model(rt.prefs, MenuEnv(mac=True), sections=["Работа", "Учёба"])
        fields = [f for tab in model.tabs for s in tab.sections for f in s.fields]
        return next((f for f in fields if f.title == "Групповые созвоны"), None)

    def there(section: str) -> bool:
        return rt._group_calls(root / section / "2026-10-01_08-00")

    assert (r := row()) and r.many and r.value == "Во всех разделах"
    assert there("Работа") and there("Учёба") and there("")
    rt.handle("group_calls:/Работа")
    assert (r := row()) and r.value == "Работа"
    assert [c.title for c in r.choices if c.checked] == ["Работа"]
    assert there("Работа") and not there("Учёба") and not there("")
    rt.handle("group_calls:/")
    assert (r := row()) and r.value == "Без раздела, Работа" and there("")
    rt.handle("group_calls:/Нет такого")
    rt.handle("group_calls:none")
    assert (r := row()) and r.value == "Нигде" and not there("Работа")
    assert load_prefs(tmp_path / "bar.json").group_calls == []
    assert not any(
        f.title == "Групповые созвоны"
        for tab in settings_model(BarPrefs(), MenuEnv(mac=True), sections=["Работа"]).tabs
        for s in tab.sections
        for f in s.fields
    )
