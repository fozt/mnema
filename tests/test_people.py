"""Naming a recording's speakers by hand: the transcript, the history and the voice library."""

from __future__ import annotations

import base64
from pathlib import Path

import numpy as np
import pytest

from mnema.live import meta, voices
from mnema.live.meta import Run, SpeakerEntry
from mnema.live.people import name_person, people

MODEL = "wespeaker"
TEXT = (
    "[0:00] system 1: Да.\n\n"
    "[0:02] system 2: Вчера делал выгрузку, сегодня доделаю и отправлю на проверку до обеда.\n\n"
    "[0:12] system 1: Хорошо, тогда я посмотрю её вечером и отвечу в задаче.\n\n"
    "[1:00] mic: Спасибо, system 2: не забудь.\n\n"
    "[1:05] system 3: Угу.\n"
)


def _voice(*head: float) -> str:
    v = np.zeros(256, dtype=np.float32)
    v[: len(head)] = head
    return base64.b64encode((v / np.linalg.norm(v)).astype("<f2").tobytes()).decode()


def _entry(label: str, voice: str, **more) -> SpeakerEntry:
    return SpeakerEntry(label=label, voice=voice, model=MODEL, **more)


def _recording(folder: Path, *entries: SpeakerEntry, text: str = TEXT) -> Path:
    folder.mkdir(parents=True)
    (folder / "transcript.txt").write_text(text, encoding="utf-8")
    meta.append(folder, Run(voices=list(entries)))
    return folder


@pytest.fixture
def daily(tmp_path) -> Path:
    return _recording(
        tmp_path / "Работа" / "2026-12-21_Дейли",
        _entry("system 1", _voice(1)),
        _entry("system 2", _voice(0, 1)),
        _entry("system 3", _voice(0, 0, 1)),
        _entry("mic", _voice(0, 0, 0, 1), name="я", source="track"),
    )


def _text(folder: Path) -> str:
    return (folder / "transcript.txt").read_text(encoding="utf-8")


def test_people_are_the_numbered_speakers_with_their_longest_speech(daily) -> None:
    found = people(daily)

    assert [(p.label, p.name) for p in found] == [
        ("system 1", ""),
        ("system 2", ""),
        ("system 3", ""),
    ]
    first, second = found[0].sample, found[1].sample
    assert first is not None and second is not None
    assert (first.track, first.start) == ("system", 12.0)  # not the short "Да."
    assert second.start == 2.0 and 1 <= second.seconds <= 10  # ends before the next person


def test_a_name_goes_to_the_transcript_and_stays_after_another_name(daily) -> None:
    assert name_person(daily, "system 2", " Сергей ")
    assert "[0:02] Сергей: Вчера делал" in _text(daily)
    assert "[1:00] mic: Спасибо, system 2: не забудь." in _text(daily)  # words stay
    assert name_person(daily, "system 2", "Саша")
    assert "Сергей" not in _text(daily) and "[0:02] Саша: Вчера" in _text(daily)
    assert [p.name for p in people(daily)] == ["", "Саша", ""]


def test_one_name_for_two_speakers_makes_them_one_person(daily) -> None:
    name_person(daily, "system 1", "Сергей")
    name_person(daily, "system 3", "Сергей")

    assert [(p.label, p.name) for p in people(daily)] == [("system 1", "Сергей"), ("system 2", "")]
    name_person(daily, "system 1", "Саша")  # and they are renamed together
    assert _text(daily).count("Саша:") == 3 and "Сергей" not in _text(daily)


@pytest.mark.parametrize(
    "bad", ["", "  ", "a: b", "x\ny", "[Сергей]", "system 2", "mic", "я" * 41, "Я"]
)
def test_what_is_no_name_changes_nothing(daily, bad) -> None:
    before = _text(daily)

    assert not name_person(daily, "system 2", bad)
    assert _text(daily) == before and people(daily)[1].name == ""


def test_me_on_a_microphone_only_recording(tmp_path) -> None:
    folder = _recording(
        tmp_path / "2026-12-21_Встреча",
        _entry("mic 1", _voice(1)),
        _entry("mic 2", _voice(0, 1)),
        text="[0:00] mic 1: Привет.\n\n[0:03] mic 2: Здравствуйте.\n",
    )

    assert name_person(folder, "mic 2", "Я")
    assert _text(folder) == "[0:00] mic 1: Привет.\n\n[0:03] mic: Здравствуйте.\n"
    assert name_person(folder, "mic 2", "Иван")  # a slip is put right
    assert "[0:03] Иван: Здравствуйте." in _text(folder)


def test_a_named_voice_is_known_in_the_next_recording(daily, tmp_path) -> None:
    name_person(daily, "system 2", "Сергей")
    after = tmp_path / "Работа" / "2026-12-22_Дейли"

    known = voices.section_voices(after, tmp_path)
    got = voices.match({"system 1": _voice(0.1, 1)}, MODEL, known, track="system")

    assert got == {"system 1": "Сергей"}


def test_the_name_survives_processing_the_recording_again(daily, tmp_path) -> None:
    name_person(daily, "system 2", "Сергей")

    known = voices.section_voices(daily, tmp_path)

    assert [(e.name, e.confirmed) for e in known] == [("Сергей", True)]


def test_the_users_name_outweighs_the_summary_models_repeated_mistake() -> None:
    wrong = [
        _entry(f"system {i}", _voice(1, 0.1 * i), name="Иван", source="llm") for i in (1, 2, 3)
    ]
    right = _entry("system 1", _voice(1), name="Сергей", source="llm", confirmed=True)

    got = voices.match({"system 1": _voice(1, 0.1)}, MODEL, [*wrong, right], track="system")

    assert got == {"system 1": "Сергей"}


def test_another_person_who_sounds_alike_keeps_their_name() -> None:
    """0.75 to a confirmed voice is another person, not a mistake of the summary model."""
    alike = _voice(0.75, 0.66)
    known = [
        _entry("system 1", _voice(1), name="Саша", source="llm", confirmed=True),
        _entry("system 2", alike, name="Сергей", source="llm"),
    ]

    assert voices.match({"system 1": alike}, MODEL, known, track="system") == {"system 1": "Сергей"}
