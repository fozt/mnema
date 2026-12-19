"""Transcription data models."""

from __future__ import annotations

from pydantic import BaseModel, Field

from .base import fmt_stamp, speaker_word

PAUSE_S = 1.0  # a pause after a finished sentence starts a new paragraph
LONG_PAUSE_S = 3.0  # a longer one starts it even in the middle of a sentence
_SENTENCE_END = (".", "?", "!", "…")


_ASIDE_WORDS = 2  # a reply this short ("Да.", "Угу.") inside another track's sentence
_ASIDE_S = 1.5


def _finished(text: str) -> bool:
    return text.rstrip("\"'»”)]").endswith(_SENTENCE_END)


def _breaks(pause: float, last: str, paragraph_gap: float) -> bool:
    """Whether a pause after the text `last` starts a new paragraph of the same track."""
    return pause >= LONG_PAUSE_S or (pause >= paragraph_gap and _finished(last))


def _aside(
    reply: Segment, after: list[Segment], speaker: str | None, end: float | None, last: str,
    paragraph_gap: float,
) -> bool:  # fmt: skip
    """A short reply of another track in the middle of an unfinished sentence that the speaker
    goes on with: it does not split the sentence and follows its paragraph."""
    return (
        end is not None
        and not _finished(last)
        and len(reply.text.split()) <= _ASIDE_WORDS
        and reply.end - reply.start <= _ASIDE_S
        and bool(after)
        and after[0].speaker == speaker
        and not _breaks(after[0].start - end, last, paragraph_gap)
    )


class Word(BaseModel):
    text: str  # the word with punctuation, as the model gave it
    start: float  # seconds from the track start
    end: float


class Segment(BaseModel):
    start: float
    end: float
    text: str
    speaker: str | None = None
    words: list[Word] = Field(default_factory=list)  # empty when the engine gives no word times


class Transcript(BaseModel):
    text: str
    segments: list[Segment] = Field(default_factory=list)
    language: str | None = None
    engine: str | None = None  # recognizing engine (gigaam, a cloud model); None if unknown

    @property
    def words(self) -> list[Word]:
        return [w for s in self.segments for w in s.words]

    def as_text(self, *, paragraph_gap: float = PAUSE_S) -> str:
        """Readable text: segments joined, a new paragraph at a pause ≥ `paragraph_gap` s after a
        finished sentence or at any pause ≥ LONG_PAUSE_S.

        Without segments returns `text` as is.
        """
        if not self.segments:
            return self.text
        return "\n\n".join(text for _, _, text in self._paragraphs(paragraph_gap))

    def _paragraphs(
        self, paragraph_gap: float, *, by_speaker: bool = False
    ) -> list[tuple[str | None, float, str]]:
        segments = [s for s in self.segments if s.text.strip()]
        paragraphs: list[tuple[str | None, float, str]] = []
        current: list[str] = []
        asides: list[Segment] = []  # short replies of another track, shown after this paragraph
        speaker: str | None = None
        start = 0.0
        prev_end: float | None = None
        for i, s in enumerate(segments):
            text = s.text.strip()
            if (
                current
                and by_speaker
                and s.speaker != speaker
                and _aside(
                    s, segments[i + 1 : i + 2], speaker, prev_end, current[-1], paragraph_gap
                )
            ):
                asides.append(s)
                continue
            pause = s.start - prev_end if prev_end is not None else 0.0
            if current and (
                (by_speaker and s.speaker != speaker) or _breaks(pause, current[-1], paragraph_gap)
            ):
                paragraphs.append((speaker, start, " ".join(current)))
                paragraphs += [(a.speaker, a.start, a.text.strip()) for a in asides]
                current, asides, prev_end = [], [], None
            if not current:
                start = s.start
            speaker = s.speaker
            current.append(text)
            prev_end = max(prev_end, s.end) if prev_end is not None else s.end
        if current:
            paragraphs.append((speaker, start, " ".join(current)))
            paragraphs += [(a.speaker, a.start, a.text.strip()) for a in asides]
        return paragraphs

    def with_speakers(self, *, paragraph_gap: float = PAUSE_S, timed: bool = False) -> str:
        """Paragraphs by pauses (as in as_text) and track changes; every paragraph repeats its
        track label.

        One track may hold several people, so a paragraph break does not tell who speaks.
        Without labels the same pause-based split is kept.
        """
        labelled = any(s.speaker for s in self.segments)
        if not self.segments or (not labelled and not timed):
            return self.as_text(paragraph_gap=paragraph_gap)
        unknown = f"{speaker_word(self.language)} ?"
        return "\n\n".join(
            (f"[{fmt_stamp(start)}] " if timed else "")
            + (f"{speaker or unknown}: " if labelled else "")
            + text
            for speaker, start, text in self._paragraphs(paragraph_gap, by_speaker=True)
        )
