"""The people of a recording as its transcript shows them, and naming one of them by hand: the
name goes to the transcript and, with the voiceprint, to the section's voice library."""

from __future__ import annotations

import logging
import re
from collections import Counter
from collections.abc import Iterable
from pathlib import Path

from pydantic import BaseModel

from ..core.speakers import ME, clean_name, named, parse_label
from . import meta
from .meta import SpeakerEntry
from .persist import rename_speaker
from .voices import vote

logger = logging.getLogger(__name__)

SAMPLE_S = 12.0  # a voice to listen to: long enough to tell who it is
_WORDS_PER_S = 2.5  # unhurried speech: a paragraph's words say how much of it is speech
_PARAGRAPH = re.compile(r"\[(?:(\d+):)?(\d+):(\d{2})\] ([^:\n]+): (.*)")


class Sample(BaseModel):
    """Where one person talks: the track's file name and the seconds."""

    track: str  # "system", "mic"
    start: float
    seconds: float


class Person(BaseModel):
    label: str  # "system 3": the first label of this person
    name: str = ""  # empty: nobody named them
    sample: Sample | None = None


def _numbered(entry: SpeakerEntry) -> bool:
    found = parse_label(entry.label)
    return found is not None and found[1] is not None


def _shown(entry: SpeakerEntry) -> str:
    """The speaker as transcript.txt writes them."""
    return named(entry.label, {entry.label: entry.name or ""}) or entry.label


def _samples(text: str) -> dict[str, tuple[float, float]]:
    """Speaker → the start and length of their longest speech, SAMPLE_S at most."""
    found = []
    for paragraph in text.split("\n\n"):
        if m := _PARAGRAPH.match(paragraph.strip()):
            start = int(m[1] or 0) * 3600 + int(m[2]) * 60 + int(m[3])
            found.append((float(start), m[4], len(m[5].split())))
    best: dict[str, tuple[float, float]] = {}
    for i, (start, who, words) in enumerate(found):
        seconds = min(SAMPLE_S, max(1.0, words / _WORDS_PER_S))
        if i + 1 < len(found):
            seconds = min(seconds, max(1.0, found[i + 1][0] - start))
        if seconds > best.get(who, (0.0, 0.0))[1]:
            best[who] = (start, seconds)
    return best


def people(folder: Path) -> list[Person]:
    """The numbered speakers of the last processing, one row per person: labels given one name
    are one person. None when the voices were not told apart."""
    entries = [e for e in meta.voices(folder) if _numbered(e)]
    if not entries:
        return []
    try:
        samples = _samples((folder / "transcript.txt").read_text(encoding="utf-8"))
    except OSError:
        return []
    rows: dict[str, Person] = {}
    for entry in entries:
        who = _shown(entry)
        if who in rows or who not in samples:
            continue
        start, seconds = samples[who]
        track = entry.label.split(" ")[0]
        rows[who] = Person(
            label=entry.label,
            name=entry.name or "",
            sample=Sample(track=track, start=start, seconds=seconds),
        )
    return list(rows.values())


def known_names(entries: Iterable[SpeakerEntry]) -> dict[str, int]:
    """Names of a section's voice library → in how many voiceprints, frequent first."""
    counts = Counter(name for e in entries if (name := vote(e)) and name != ME)
    return dict(counts.most_common())


def name_person(folder: Path, label: str, text: str) -> bool:
    """The user says who `label` is: the person's paragraphs in transcript.txt and their entries
    in the history get the name, marked confirmed. False: no such speaker, or it is no name."""
    name = clean_name(text, mic=label.startswith("mic"))
    if name is None:
        return False
    done = False

    def apply(entries: list[SpeakerEntry]) -> bool:
        nonlocal done
        entry = next((e for e in entries if e.label == label and _numbered(e)), None)
        if entry is None:
            return False
        before = _shown(entry)
        same = [e for e in entries if _numbered(e) and _shown(e) == before]
        after = named(label, {label: name}) or label
        rename_speaker(folder / "transcript.txt", before, after)
        for e in same:
            e.name, e.source, e.llm_name, e.confirmed = name, "llm", None, True
        done = True
        return True

    try:
        meta.name_voices(folder, apply)
    except OSError:
        logger.warning("could not name a speaker in %s", folder, exc_info=True)
        return False
    return done
