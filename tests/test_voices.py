"""A section's voice library from its recordings' metadata (tmp_path, no models)."""

from __future__ import annotations

import base64
import json
from pathlib import Path

import numpy as np
import pytest

from mnema.live import meta, voices
from mnema.live.meta import Run, SpeakerEntry

MODEL = "wespeaker-v2-coreml"


def _vec(*head: float) -> np.ndarray:
    v = np.zeros(256, dtype=np.float32)
    v[: len(head)] = head
    return v / np.linalg.norm(v)


def _enc(v: np.ndarray) -> str:
    return base64.b64encode(v.astype("<f2").tobytes()).decode("ascii")


def _entry(name: str | None, v: np.ndarray, model: str = MODEL, label: str = "system 1"):
    return SpeakerEntry(label=label, name=name, source="llm", voice=_enc(v), model=model)


def _record(folder: Path, *entries: SpeakerEntry) -> Path:
    folder.mkdir(parents=True)
    meta.append(folder, Run(voices=list(entries)))
    return folder


VALERY = _vec(1, 0.1)
IVAN = _vec(0, 1)


def test_section_voices_read_the_section_without_the_recording_itself(tmp_path) -> None:
    _record(tmp_path / "Grass" / "a", _entry("Валерий", VALERY))
    _record(tmp_path / "Grass" / "b", _entry("Иван", IVAN), _entry(None, IVAN))
    _record(tmp_path / "Grass" / "me", _entry("Я", IVAN))
    _record(tmp_path / "Other" / "c", _entry("Пётр", IVAN))
    _record(tmp_path / "rootrec", _entry("Корень", IVAN))
    base = _record(tmp_path / "Grass" / "new")

    names = sorted(e.name for e in voices.section_voices(base, tmp_path))

    assert names == ["Валерий", "Иван", "Я"]


def test_root_recording_sees_only_root_recordings(tmp_path) -> None:
    _record(tmp_path / "Grass" / "a", _entry("Валерий", VALERY))
    _record(tmp_path / "r1", _entry("Корень", IVAN))
    base = _record(tmp_path / "r2")

    assert [e.name for e in voices.section_voices(base, tmp_path)] == ["Корень"]


def test_last_run_with_voices_wins_and_broken_meta_is_skipped(tmp_path) -> None:
    old = _record(tmp_path / "S" / "a", _entry("Старый", VALERY))
    meta.append(old, Run(voices=[_entry("Новый", VALERY)]))
    meta.append(old, Run(kind="summary"))
    bad = tmp_path / "S" / "bad"
    bad.mkdir()
    (bad / meta.META_FILE).write_text("{not json", encoding="utf-8")
    odd = tmp_path / "S" / "odd"
    odd.mkdir()
    (odd / meta.META_FILE).write_text(json.dumps({"runs": [{"voices": "x"}]}), encoding="utf-8")
    base = _record(tmp_path / "S" / "new")

    assert [e.name for e in voices.section_voices(base, tmp_path)] == ["Новый"]


def test_new_voice_close_to_valery_gets_his_name() -> None:
    known = [
        _entry("Валерий", _vec(1, 0.15)),
        _entry("Валерий", _vec(1, 0.05)),
        _entry("Иван", IVAN),
    ]

    got = voices.match({"system 1": _enc(VALERY)}, MODEL, known, track="system")

    assert got == {"system 1": "Валерий"}


def test_one_wrong_name_is_outvoted_by_two() -> None:
    known = [
        _entry("Иван", _vec(1, 0.2)),
        _entry("Валерий", _vec(1, 0.1)),
        _entry("Валерий", VALERY),
    ]

    got = voices.match({"system 1": _enc(VALERY)}, MODEL, known, track="system")

    assert got == {"system 1": "Валерий"}


def test_names_given_by_voice_do_not_vote() -> None:
    """A name copied from voice to voice proves nothing: only the summary model's names and the
    owner's own track vote."""
    copied = SpeakerEntry(
        label="system 1", name="Иван", source="voice", voice=_enc(VALERY), model=MODEL
    )
    known = [copied, copied, _entry("Валерий", _vec(1, 0.12))]

    got = voices.match({"system 1": _enc(VALERY)}, MODEL, known, track="system")

    assert got == {"system 1": "Валерий"}
    assert voices.match({"system 1": _enc(VALERY)}, MODEL, [copied], track="system") == {}


def test_a_wrong_summary_name_is_outvoted_by_later_summaries() -> None:
    """The summary model once named Valery "Иван"; later recordings named him by voice from
    that, and their own summaries said "Валерий": those answers outvote the first one."""
    wrong = _entry("Иван", _vec(1, 0.11))
    later = [
        SpeakerEntry(
            label="system 2",
            name="Иван",
            source="voice",
            llm_name="Валерий",
            voice=_enc(v),
            model=MODEL,
        )
        for v in (_vec(1, 0.09), _vec(1, 0.1))
    ]

    got = voices.match({"system 1": _enc(VALERY)}, MODEL, [wrong, *later], track="system")

    assert got == {"system 1": "Валерий"}


def test_older_metadata_without_the_summarys_own_name_still_loads(tmp_path) -> None:
    folder = tmp_path / "lib" / "S" / "2026-12-17_10-00"
    _record(folder, _entry("Валерий", VALERY))
    data = json.loads((folder / meta.META_FILE).read_text(encoding="utf-8"))
    data["runs"][0]["voices"][0].pop("llm_name", None)
    (folder / meta.META_FILE).write_text(json.dumps(data), encoding="utf-8")

    [entry] = voices.section_voices(tmp_path / "lib" / "S" / "new", tmp_path / "lib")

    assert entry.name == "Валерий" and entry.llm_name is None


def test_one_name_goes_to_the_closest_speaker_only() -> None:
    known = [_entry("Валерий", VALERY)]
    found = {"system 1": _enc(_vec(1, 0.5)), "system 2": _enc(_vec(1, 0.12))}

    got = voices.match(found, MODEL, known, track="system")

    assert got == {"system 2": "Валерий"}


def test_other_model_is_not_compared() -> None:
    known = [_entry("Валерий", VALERY, model="other")]

    assert voices.match({"system 1": _enc(VALERY)}, MODEL, known, track="system") == {}


def test_compatible_models_are_compared(monkeypatch) -> None:
    monkeypatch.setattr(voices, "COMPATIBLE", frozenset({frozenset({"a", "b"})}))
    known = [_entry("Валерий", VALERY, model="b")]

    assert voices.match({"system 1": _enc(VALERY)}, "a", known, track="system") == {
        "system 1": "Валерий"
    }


def test_two_close_names_leave_the_voice_unnamed() -> None:
    known = [_entry("Алексей", _vec(1, 0.30)), _entry("Иван", _vec(1, 0.45))]

    got = voices.match({"system 1": _enc(_vec(1, 0.37))}, MODEL, known, track="system")

    assert got == {}


def test_mac_and_server_voiceprints_are_one_library() -> None:
    from mnema.core.diarize import MAC_VOICE_MODEL
    from mnema.core.voiceprint import MODEL_ID

    known = [_entry("Валерий", VALERY, model=MAC_VOICE_MODEL)]

    got = voices.match({"system 1": _enc(VALERY)}, MODEL_ID, known, track="system")

    assert got == {"system 1": "Валерий"}


def test_far_voice_and_missing_voice_stay_unnamed() -> None:
    known = [_entry("Валерий", VALERY)]
    found = {"system 1": _enc(IVAN), "system 2": None}

    assert voices.match(found, MODEL, known, track="system") == {}


def test_me_is_given_only_on_the_mic_track() -> None:
    known = [_entry(voices.ME, VALERY)]
    found = {"mic 1": _enc(VALERY)}

    assert voices.match(found, MODEL, known, track="mic") == {"mic 1": voices.ME}
    assert voices.match({"system 1": _enc(VALERY)}, MODEL, known, track="system") == {}


@pytest.mark.parametrize("bad", [np.inf, -np.inf, np.nan])
def test_a_voiceprint_with_infinities_or_nan_is_no_voiceprint(bad: float) -> None:
    broken = VALERY.astype("<f2")
    broken[3] = bad

    assert voices._decode(base64.b64encode(broken.tobytes()).decode("ascii")) is None
    assert voices._decode(_enc(VALERY)) is not None
