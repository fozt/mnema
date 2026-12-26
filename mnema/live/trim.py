"""Trimming a processed recording: its tracks and its transcript are cut by time, nothing is
recognized again. Only the summary has to be written anew."""

from __future__ import annotations

import logging
import re
import shutil
import tempfile
from collections.abc import Callable
from pathlib import Path

from ..core.base import STAMP, MediaError, Progress, fmt_stamp, noop, parse_stamp
from ..i18n import _
from ..sync.scan import FILES_LOCK
from . import meta
from .naming import WAV_HEADER, free_name, part_of
from .remarks import Remark
from .setup import _mix_recording, _slice_wav, fmt_clock, wav_seconds

logger = logging.getLogger(__name__)

_STAMPED = re.compile(rf"({STAMP})[ \t]*")
_TEXTS = ("transcript.txt", "translation.md")


def cut_text(text: str, start: float, end: float) -> str:
    """Paragraphs said from start to end, their times counted from start. A paragraph under way
    at start stays whole: its time says where it began, not where it is cut. Empty when nothing
    was said there or the text has no times."""
    paragraphs = [p.strip() for p in text.split("\n\n") if p.strip()]
    found = [_STAMPED.match(p) for p in paragraphs]
    times = [parse_stamp(m[1]) if m else None for m in found]
    kept: list[str] = []
    for i, (paragraph, m, at) in enumerate(zip(paragraphs, found, times, strict=True)):
        if m is None or at is None:
            continue
        following = next((t for t in times[i + 1 :] if t is not None), None)
        if at < end and (at >= start or following is None or following > start):
            kept.append(f"[{fmt_stamp(at - start)}] {paragraph[m.end() :]}")
    return "\n\n".join(kept) + "\n" if kept else ""


def can_trim(base: Path) -> bool:
    """The recording has a transcript with times to cut."""
    try:
        return bool(cut_text((base / "transcript.txt").read_text(encoding="utf-8"), 0, 1e9))
    except (OSError, UnicodeDecodeError):
        return False


def trim(
    base: Path,
    start: float,
    end: float,
    *,
    trash: Callable[[Path], None] | None = None,
    on: Progress = noop,
) -> Path:
    """Cut the recording to start–end and return its folder. trash: the same recording gets
    shorter in place and the full one goes there; without it the part becomes a recording of its
    own next to the full one. The cut is prepared aside first, so a failure leaves the recording
    as it was."""
    from .recording_client import alone

    with alone(base):
        wavs = [w for w in sorted(base.glob("*.wav")) if w.stat().st_size > WAV_HEADER]
        length = max((wav_seconds(w) for w in wavs), default=0.0)
        end = min(end, length)
        if end <= start:
            raise MediaError(_("The end of the range is before its start"))
        texts = {
            name: cut
            for name in _TEXTS
            if (base / name).is_file()
            and (cut := cut_text((base / name).read_text(encoding="utf-8"), start, end))
        }
        if "transcript.txt" not in texts:
            raise MediaError(_("Nothing was said in this part of the recording"))
        need = len(wavs) * int((end - start) * 16000 * 2) + 16 * 2**20  # PCM16 mono 16 kHz
        if shutil.disk_usage(base.parent).free < need:
            raise MediaError(
                _(
                    "Not enough disk space: the part of the recording needs ~{size} MB",
                    size=need // 2**20,
                )
            )
        info = [
            _(
                "Part of the recording {start}–{end} of {length}",
                start=fmt_clock(start),
                end=fmt_clock(end),
                length=fmt_clock(length),
            )
        ]
        # hidden: the library and sync do not see it; next to the recording: moving is a rename
        aside = Path(tempfile.mkdtemp(prefix=".mnema-trim-", dir=base.parent))
        try:
            part = aside / "part"
            part.mkdir()
            for wav in wavs:
                _slice_wav(wav, part / wav.name, start, end)
            notes: list[Remark] = []
            if (base / "recording.mp3").exists():
                _mix_recording(sorted(part.glob("*.wav")), part, notes, on=on)
            for name, text in texts.items():
                (part / name).write_text(text, encoding="utf-8")
            with FILES_LOCK:
                if trash is None:
                    shutil.copy2(base / meta.META_FILE, part / meta.META_FILE)
                    target = free_name(base.with_name(f"{base.name} ({part_of(start, end)})"))
                    part.rename(target)
                else:
                    target = base
                    _replace(base, part, aside / base.name, trash)
                    info.append(_("Full recording moved to the Trash"))
                meta.trimmed(target, end - start, info=info, notes=notes, copy=trash is None)
            return target
        finally:
            if not (aside / base.name).exists():  # the full one could not go back: keep it
                shutil.rmtree(aside, ignore_errors=True)


def _replace(base: Path, part: Path, full: Path, trash: Callable[[Path], None]) -> None:
    """The files of part take their place in base; full, a folder with the former ones under the
    recording's name, goes to the Trash. The summary stays until the new one is written."""
    moved = [p for p in base.iterdir() if p.suffix == ".wav" or p.name == "recording.mp3"]
    moved += [base / name for name in _TEXTS if (base / name).exists()]
    full.mkdir()
    try:
        for name in ("summary.txt", "summary.md", meta.META_FILE):
            if (base / name).exists():
                shutil.copy2(base / name, full / name)
        for path in moved:
            path.rename(full / path.name)
        for path in list(part.iterdir()):
            path.rename(base / path.name)
        trash(full)
    except BaseException:
        for path in moved:
            if (full / path.name).exists():
                (full / path.name).replace(path)
        shutil.rmtree(full, ignore_errors=True)  # only copies are left there
        raise
