"""Session artifacts in the folder `base`: transcript.txt (with source labels), summary.txt and
optionally translation.md. The `translate` command reads the transcript as is via
ops._transcript_text.
"""

from __future__ import annotations

import os
import re
import tempfile
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING

from ..core.models import Segment, Transcript
from ..core.speakers import named
from .models import LiveResult, Track

if TYPE_CHECKING:
    from ..llm.claude import SummaryBlock


def _transcript(
    tracks: list[Track], language: str | None, names: Mapping[str, str] = {}
) -> Transcript:
    segments: list[Segment] = sorted(
        (s for t in tracks for s in t.committed), key=lambda s: s.start
    )
    if names:
        segments = [s.model_copy(update={"speaker": named(s.speaker, names)}) for s in segments]
    text = " ".join(s.text.strip() for s in segments)
    return Transcript(text=text, segments=segments, language=language)


def dialogue_text(tracks: list[Track], language: str | None, names: Mapping[str, str] = {}) -> str:
    """All tracks interleaved by time, with a speaker label at every change of turn: the
    transcript.txt form. names: speaker label → name, written instead of the label."""
    return _transcript(tracks, language, names).with_speakers(timed=True)


def _umask() -> int:
    current = os.umask(0)
    os.umask(current)
    return current


def _atomic_bytes(path: Path, content: bytes) -> None:
    """A failed write never truncates the old file; the temporary file is on the same disk."""
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    temporary = Path(name)
    try:
        # mkstemp creates 0600; the transcript must stay readable like an ordinary file
        mode = path.stat().st_mode & 0o777 if path.exists() else 0o666 & ~_umask()
        os.chmod(temporary, mode)
        with os.fdopen(fd, "wb") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def write_transcript(
    tracks: list[Track],
    base: Path,
    language: str | None,
    names: Mapping[str, str] = {},
) -> Path | None:
    """Replace transcript.txt atomically; names: speaker label → name."""
    body = dialogue_text(tracks, language, names)
    if not body.strip():
        return None
    txt = base / "transcript.txt"
    content = (body + "\n").encode("utf-8")
    try:
        previous = txt.read_bytes()
    except FileNotFoundError:
        previous = b""
    if previous == content:
        return txt
    _atomic_bytes(txt, content)
    return txt


_STARTS = re.compile(r"(\[[0-9:]+\] )([^:\n]+)(?=: )")  # "[5:55] system 2: …" of a paragraph


def _starts(text: str, rename: Callable[[str], str]) -> str:
    """The text with each paragraph's speaker (after its time) renamed."""

    def start(paragraph: str) -> str:
        m = _STARTS.match(paragraph)
        return paragraph if m is None else m[1] + rename(m[2]) + paragraph[m.end() :]

    return "\n\n".join(map(start, text.split("\n\n")))


def name_transcript(path: Path, names: Mapping[str, str]) -> None:
    """transcript.txt with names in place of the labels at its paragraph starts; the words stay
    as recognized. names: speaker label → name."""
    text = path.read_text(encoding="utf-8")
    if (named_text := _starts(text, lambda who: named(who, names) or who)) != text:
        _atomic_bytes(path, named_text.encode("utf-8"))


def rename_speaker(path: Path, before: str, after: str) -> None:
    """transcript.txt with one speaker's paragraphs under another name."""
    text = path.read_text(encoding="utf-8")
    if (new := relabel(text, {before: after})) != text:
        _atomic_bytes(path, new.encode("utf-8"))


def relabel(text: str, labels: Mapping[str, str]) -> str:
    """A transcript text with the speakers at its paragraph starts replaced: name → label."""
    return _starts(text, lambda who: labels.get(who, who)) if labels else text


SUMMARY_TEMPLATE = ".mnema-summary.md"  # the user's summary guidance: in the library, a section
TEMPLATE_LIMIT = 4000  # characters of one template file


def summary_hint(base: Path, root: Path | None = None) -> str | None:
    """The user's summary template for the recording in base: the library's own, then its
    section's; None without either. Plain text the user writes (who they are, what matters
    in these calls); it goes to the model with the transcript."""
    from ..config import library_root

    root = (root or library_root()).absolute()
    folder = base.absolute().parent
    if folder == root:
        places = [root]
    elif folder.parent == root:  # a recording in a section
        places = [root, folder]
    else:  # outside the library (a CLI folder): no template
        places = []
    texts = []
    for place in places:
        try:
            text = (place / SUMMARY_TEMPLATE).read_text(encoding="utf-8").strip()
        except (OSError, UnicodeDecodeError):
            continue
        if text:
            texts.append(text[:TEMPLATE_LIMIT])
    return "\n\n".join(texts) or None


def write_summary(
    base: Path, about: str, points: list[str], blocks: Sequence[SummaryBlock] = ()
) -> Path:
    """summary.txt: the gist of the call, the points (a topic with its details indented below
    it), then each block under its own heading line. The recording's title is the folder name
    and is not in the file. The gist stays the first paragraph: the panel and the phone show
    it (fixture summary-v1)."""
    path = base / "summary.txt"
    lead = f"{about}\n\n" if about else ""
    text = lead + "\n".join(f"- {p}" for p in points) + "\n"
    for block in blocks:
        text += f"\n{block.title}:\n" + "\n".join(f"- {p}" for p in block.points) + "\n"
    path.write_text(text, encoding="utf-8")
    return path


def save(
    tracks: list[Track],
    *,
    base: Path,
    recordings: Sequence[Path] = (),
    translation: str | None = None,
    language: str | None = None,
    keep_transcript: bool = False,
    names: Mapping[str, str] = {},
) -> LiveResult:
    """Write transcript.txt (and translation.md) into `base`; return a LiveResult with the paths.

    keep_transcript: this processing already wrote transcript.txt right after recognition, so it
    is not rewritten (it may have been edited while the summary was being made).

    An empty transcript (recognition failed or did not run) creates no file
    (transcript_txt=None): an empty transcript.txt looks like a finished transcript and breaks
    `translate` downstream.
    """
    base.mkdir(parents=True, exist_ok=True)
    early = base / "transcript.txt"
    if keep_transcript and early.exists():
        txt: Path | None = early
    else:
        txt = write_transcript(tracks, base, language, names)

    translation_md: Path | None = None
    if translation:
        translation_md = base / "translation.md"
        translation_md.write_text(translation.strip() + "\n", encoding="utf-8")

    return LiveResult(
        tracks=tracks,
        recordings=list(recordings),
        transcript_txt=txt,
        translation_md=translation_md,
    )
