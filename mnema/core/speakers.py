"""Speaker labels ("system 2") and laying recognized words out by speaker turns."""

from __future__ import annotations

import math
import re
from collections.abc import Mapping

from pydantic import BaseModel

from .models import Segment, Word

ME = "я"  # a speaker named so is the owner: written to the transcript as "mic"
NEAR_S = 0.5  # a word outside every turn joins the nearest one within this distance
VOICE_SPAN_S = 1.0  # shorter turns say little about the voice
VOICE_LIMIT_S = 120.0  # speech of one speaker a voiceprint is taken from, at most
_LABEL = re.compile(r"^(mic|system)(?: ([1-8]))?$")
NAME_LIMIT = 40
_ME_WORDS = {"я", "me"}
# words of the labels people and the summary model see, and ways of saying "I do not know"
_NOT_NAMES = {
    *("я", "собеседники", "me", "others", "собеседник", "собеседница", "говорящий"),
    *("other", "speaker", "неизвестно", "unknown"),
}
_NOT_IN_NAMES = re.compile(r"[:\[\]<>\x00-\x1f\x7f]")  # would break a transcript.txt label


class Turn(BaseModel):
    start: float  # seconds
    end: float
    speaker: int  # 0..7


def label(track: str, index: int) -> str:
    return f"{track} {index + 1}"


def parse_label(label: str | None) -> tuple[str, int | None] | None:
    """("system", 2) for "system 2", ("system", None) for "system", None for anything else."""
    m = _LABEL.match(label or "")
    if not m:
        return None
    return m.group(1), int(m.group(2)) if m.group(2) else None


def clean_name(text: str, *, mic: bool) -> str | None:
    """A speaker's name as the transcript may write it, None when it is no name. mic: the speaker
    may be the owner ("я" → ME), which only a microphone track can tell."""
    name = text.strip()
    if name.casefold() in _ME_WORDS:
        return ME if mic else None
    if (
        not name
        or len(name) > NAME_LIMIT
        or _NOT_IN_NAMES.search(name)
        or parse_label(name) is not None
        or name.rstrip("0123456789 ").casefold() in _NOT_NAMES
    ):
        return None
    return name


def speaker_count(turns: list[Turn]) -> int:
    return len({t.speaker for t in turns})


def order(turns: list[Turn]) -> dict[int, int]:
    """Speaker → its number from 0, by first appearance in the turns as given."""
    numbers: dict[int, int] = {}
    for t in turns:
        numbers.setdefault(t.speaker, len(numbers))
    return numbers


def named(label: str | None, names: Mapping[str, str]) -> str | None:
    """The name given to a label; the owner's name is written as "mic"; no name: as is."""
    if label is None:
        return None
    name = names.get(label)
    if not name:
        return label
    return "mic" if name == ME else name


def voice_spans(spans: list[tuple[float, float]]) -> list[tuple[float, float]]:
    """The spans of one speaker (seconds, by time) a voiceprint is taken from: those of at
    least VOICE_SPAN_S, about VOICE_LIMIT_S of them evenly over the call."""
    spans = [(s, e) for s, e in spans if e - s >= VOICE_SPAN_S]
    total = sum(e - s for s, e in spans)
    if total <= VOICE_LIMIT_S:
        return spans
    count = int(len(spans) * VOICE_LIMIT_S / total)
    if not count:  # a few long monologues: the start of the first
        start, end = spans[0]
        return [(start, min(end, start + VOICE_LIMIT_S))]
    return [spans[i * len(spans) // count] for i in range(count)]


def _overlap(start: float, end: float, turn: Turn) -> float:
    return min(end, turn.end) - max(start, turn.start)


def _pick(start: float, end: float, turns: list[Turn], within: float) -> int | None:
    """Speaker with the largest overlap, else the nearest turn within `within` s."""
    best = max(turns, key=lambda t: _overlap(start, end, t))
    if _overlap(start, end, best) > 0:
        return best.speaker
    nearest = min(turns, key=lambda t: max(t.start - end, start - t.end))
    if max(nearest.start - end, start - nearest.end) <= within:
        return nearest.speaker
    return None


def _part(
    source: Segment, words: list[Word], track: str, numbers: dict[int, int], who: int
) -> Segment:
    return source.model_copy(
        update={
            "start": words[0].start,
            "end": words[-1].end,
            "text": " ".join(w.text for w in words),
            "speaker": label(track, numbers[who]),
            "words": words,
        }
    )


def assign(segments: list[Segment], turns: list[Turn], track: str) -> list[Segment]:
    """Label segments by speaker turns, cutting a segment where the speaker changes."""
    if speaker_count(turns) <= 1:
        return segments
    numbers = order(turns)
    out: list[Segment] = []
    last: int | None = None  # the speaker the previous segment ended with
    for seg in segments:
        if not seg.words:
            who = _pick(seg.start, seg.end, turns, within=math.inf)
            last = turns[0].speaker if who is None else who
            out.append(seg.model_copy(update={"speaker": label(track, numbers[last])}))
            continue
        found = [_pick(w.start, w.end, turns, within=NEAR_S) for w in seg.words]
        if all(who is None for who in found):  # far from every turn: as the talk before it
            if last is None:
                last = _pick(seg.start, seg.end, turns, within=math.inf)
            found = [last] + [None] * (len(found) - 1)
        # a word with no speaker follows the previous one; leading ones follow the next
        speakers: list[int] = []
        for who in found:
            if who is None and speakers:
                who = speakers[-1]
            speakers.append(-1 if who is None else who)
        for i in range(len(speakers) - 2, -1, -1):
            if speakers[i] == -1:
                speakers[i] = speakers[i + 1]
        last = speakers[-1]
        start = 0
        for i in range(1, len(speakers) + 1):
            if i == len(speakers) or speakers[i] != speakers[start]:
                out.append(_part(seg, seg.words[start:i], track, numbers, speakers[start]))
                start = i
    return out
