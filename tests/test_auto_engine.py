"""Automatic choice of the recognition engine (core/backends.py): by the given language, or by the
language Parakeet hears in a sample of the track. The recognizers are stand-ins: what they hear is
written in the test, what they were asked is logged."""

from __future__ import annotations

import shutil
import wave
from pathlib import Path

import numpy as np
import pytest

from mnema.core import asr_engine, backends, base
from mnema.core.asr_engine import SR, Word
from mnema.core.base import MediaError, noop

RU = "Привет, это мы вчера обсуждали: эту задачу закрыли, а новые вынесли в следующий спринт."
UK = "Привіт, ми вчора це обговорювали: її задачу закрили, а нові винесли в наступний спринт."
EN = "Hello, this is what we discussed and they said that the task is done, so you can move on."
DE = "Hallo, wir haben gestern darüber gesprochen und die Aufgabe ist jetzt fertig geworden."


class Machine:
    """What each engine would hear by the level of the track's samples, and what it was asked."""

    def __init__(self, texts: dict[int, str], missing: tuple[str, ...] = ()) -> None:
        self.texts, self.missing = texts, missing
        self.failing: set[str] = set()
        self.asked: list[tuple[str, float]] = []  # (engine, seconds of audio)

    def recognizer(self, engine: str = "parakeet"):
        machine = self

        class Recognizer:
            id = engine

            def available(self) -> bool:
                return engine not in machine.missing

            def words(self, wav: Path, *, on=noop) -> list[Word]:
                audio = asr_engine.read_wav(wav)
                machine.asked.append((engine, round(len(audio) / SR, 1)))
                if engine in machine.failing:
                    raise MediaError("no model")
                level = round(float(np.abs(audio).max()) * 100)
                words = machine.texts.get(level, "").split()
                return [
                    Word(text=w, start=0.3 + i * 0.4, end=0.6 + i * 0.4)
                    for i, w in enumerate(words)
                ]

            def speech(self, wav: Path, *, max_s: float) -> list[tuple[int, int]]:
                sounding = np.flatnonzero(asr_engine.read_wav(wav))
                if not len(sounding):
                    return []
                start, end, step = int(sounding[0]), int(sounding[-1]) + 1, int(max_s * SR)
                return [(s, min(s + step, end)) for s in range(start, end, step)]

        return Recognizer()


@pytest.fixture
def machine(monkeypatch):
    def install(texts: dict[int, str], *, mac: bool = False, missing: tuple[str, ...] = ()):
        found = Machine(texts, missing)
        monkeypatch.setattr(base, "STANDALONE", mac)
        monkeypatch.setattr(asr_engine, "local_recognizer", found.recognizer)
        monkeypatch.setattr(
            backends, "extract_audio", lambda s, d, **kw: Path(shutil.copyfile(s, d))
        )
        return found

    return install


def _wav(path: Path, level: int, seconds: float = 5.0, silence: float = 0.0) -> Path:
    """Samples of one level, after some silence."""
    samples = np.full(int(seconds * SR), level / 100 * 32768, np.int16)
    samples[: int(silence * SR)] = 0
    with wave.open(str(path), "wb") as out:
        out.setparams((1, 2, SR, 0, "NONE", "not compressed"))
        out.writeframes(samples.tobytes())
    return path


def _auto(src: Path, lang: str | None = None):
    return backends.select_backend("auto", lang=lang).run(src, lang=lang)


@pytest.mark.parametrize(
    ("heard", "mac", "engine", "lang"),
    [
        (RU, False, "gigaam", "ru"),
        (RU, True, "gigaam", "ru"),
        ("Привет, как дела?", False, "gigaam", "ru"),  # short, but nothing else it could be
        (EN, False, "parakeet", "en"),
        (EN, True, "cohere", "en"),
        (UK, False, "parakeet", "uk"),
        (UK, True, "parakeet", "uk"),
        (DE, True, "parakeet", None),
        ("", False, "parakeet", None),
    ],
)
def test_the_language_heard_picks_the_engine(machine, tmp_path, heard, mac, engine, lang) -> None:
    found = machine({30: heard}, mac=mac)
    result = _auto(_wav(tmp_path / "mic.wav", 30))
    assert (result.engine, result.language) == (engine, lang)
    assert result.text == heard
    asked = [e for e, _seconds in found.asked]
    assert asked == ["parakeet"] + ([engine] if engine != "parakeet" else [])


def test_a_long_track_is_sampled_not_heard_twice(machine, tmp_path) -> None:
    """The sample is about a minute of speech and skips the silence before it."""
    found = machine({30: RU})
    _auto(_wav(tmp_path / "system.wav", 30, seconds=600, silence=200))
    [(first, sample), (second, whole)] = found.asked
    assert (first, second, whole) == ("parakeet", "gigaam", 600)
    assert 50 <= sample <= 70


def test_a_long_track_of_another_language_is_then_heard_whole(machine, tmp_path) -> None:
    found = machine({30: UK})
    assert _auto(_wav(tmp_path / "system.wav", 30, seconds=300)).engine == "parakeet"
    assert [e for e, _s in found.asked] == ["parakeet", "parakeet"]
    assert found.asked[-1] == ("parakeet", 300)


@pytest.mark.parametrize(
    ("lang", "mac", "engine"),
    [
        ("ru", False, "gigaam"),
        ("en", False, "parakeet"),
        ("en", True, "cohere"),
        ("uk", True, "parakeet"),
        ("ja", True, "cohere"),
    ],
)
def test_a_given_language_goes_straight_to_its_engine(machine, tmp_path, lang, mac, engine) -> None:
    found = machine({30: "text"}, mac=mac)
    result = _auto(_wav(tmp_path / "mic.wav", 30), lang)
    assert (result.engine, result.language) == (engine, lang)
    assert [e for e, _s in found.asked] == [engine]


def test_japanese_without_cohere_is_for_the_cloud_only(machine) -> None:
    machine({}, mac=False)
    with pytest.raises(backends.OnlyCloud):
        backends.select_backend("auto", lang="ja")


def test_parakeet_takes_over_when_the_better_engine_fails(machine, tmp_path) -> None:
    """Its model did not download, or Mnema.app is older than the command: automatic choice
    still recognizes; a choice by name is refused."""
    found = machine({30: RU})
    found.failing.add("gigaam")
    src = _wav(tmp_path / "mic.wav", 30)
    result = _auto(src)
    assert (result.engine, result.text) == ("parakeet", RU)
    with pytest.raises(MediaError, match="no model"):
        backends.select_backend("gigaam").run(src)


def test_tracks_of_one_recording_each_get_their_engine(machine, tmp_path) -> None:
    """On the Mac the tracks go together: each by its own language, and one too quiet to tell
    takes the other's."""
    machine({30: RU, 50: EN, 70: "Мгм."}, mac=True)
    mic, system = _wav(tmp_path / "mic.wav", 30), _wav(tmp_path / "system.wav", 50)
    with backends.recognized_together([mic, system]):
        assert [_auto(mic).engine, _auto(system).engine] == ["gigaam", "cohere"]
    noise = _wav(tmp_path / "noise.wav", 10)
    with backends.recognized_together([mic, noise]):
        assert [_auto(mic).engine, _auto(noise).engine] == ["gigaam", "gigaam"]


def test_an_engine_that_lacks_the_language_says_to_choose_another(machine, tmp_path) -> None:
    machine({30: DE}, mac=True)
    with pytest.raises(backends.LanguageRefused, match="^GigaAM не распознаёт этот язык"):
        backends.select_backend("gigaam").run(_wav(tmp_path / "mic.wav", 30), lang="de")


def test_macos_14_has_no_gigaam(machine, tmp_path, monkeypatch) -> None:
    """Its CoreML models need macOS 15: there Russian stays with Parakeet."""
    machine({30: RU}, mac=True)
    monkeypatch.setattr(base, "macos_version", lambda: 14)
    assert _auto(_wav(tmp_path / "mic.wav", 30)).engine == "parakeet"
    assert "gigaam" not in backends.backend_choices()


def test_gigaam_answers_to_noise_are_dropped_in_russian(machine, tmp_path) -> None:
    """A click on a Russian track comes back as "Okay."; a reply that has anything else stays."""

    class Heard:
        def words(self, wav, *, on=noop):
            texts = ["Привет.", "Okay.", "Окей.", "GitHub.", "Yeah."]
            return [Word(text=w, start=1.0 + i * 2, end=1.3 + i * 2) for i, w in enumerate(texts)]

    machine({})
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(asr_engine, "local_recognizer", lambda engine: Heard())
        src = _wav(tmp_path / "mic.wav", 30)
        russian = backends.GigaamBackend().run(src, lang="ru")
        english = backends.GigaamBackend().run(src, lang="en")
    assert [s.text for s in russian.segments] == ["Привет.", "Окей.", "GitHub."]
    assert len(english.segments) == 5
