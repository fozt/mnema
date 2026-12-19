"""Speaker labels ("system 2") and laying recognized words out by speaker turns."""

from __future__ import annotations

import math
import re
from collections.abc import Mapping

from pydantic import BaseModel

from .models import Segment, Word

ME = "я"  # a speaker named so is the owner: written to the transcript as "mic"
NEAR_S = 0.5  # a word outside every turn joins the nearest one within this distance
_LABEL = re.compile(r"^(mic|system)(?: ([1-8]))?$")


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
    for seg in segments:
        if not seg.words:
            who = _pick(seg.start, seg.end, turns, within=math.inf)
            out.append(seg.model_copy(update={"speaker": label(track, numbers[who or 0])}))
            continue
        found = [_pick(w.start, w.end, turns, within=NEAR_S) for w in seg.words]
        # a word with no speaker follows the previous one; leading ones follow the next
        speakers: list[int] = []
        for who in found:
            if who is None and speakers:
                who = speakers[-1]
            speakers.append(-1 if who is None else who)
        for i in range(len(speakers) - 2, -1, -1):
            if speakers[i] == -1:
                speakers[i] = speakers[i + 1]
        start = 0
        for i in range(1, len(speakers) + 1):
            if i == len(speakers) or speakers[i] != speakers[start]:
                out.append(_part(seg, seg.words[start:i], track, numbers, speakers[start]))
                start = i
    return out
