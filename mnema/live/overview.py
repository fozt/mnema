"""The overview of a section: what is known and current across its recordings, written by the
user's model from their summaries (llm.claude.overview). It lies in the section folder next to the
recordings; each new recording updates it, and its summary is written with the overview at hand."""

from __future__ import annotations

import logging
import re
import tempfile
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

from pydantic import BaseModel

from ..core.base import MediaError, Progress, noop
from ..i18n import _
from ..sync.scan import FILES_LOCK
from . import meta
from .persist import _atomic_bytes, summary_hint

logger = logging.getLogger(__name__)

OVERVIEW_FILE = "overview.md"
LIMIT = 20_000  # characters of an overview a request takes
_TEXT_LIMIT = 280_000  # characters of summaries: the newest ones when there are more
# the first line: up to which recording the overview goes and how many it was made from
_MARK = re.compile(r"\A<!-- mnema: until=(\S+) recordings=(\d+) -->\n+")


class Overview(BaseModel):
    text: str
    until: datetime  # the start of the last recording in it
    recordings: int


class _Told(BaseModel):
    """A recording with a summary."""

    started: datetime
    name: str
    summary: str


def read(section: Path) -> Overview | None:
    """The section's overview; None without one or without its first line."""
    try:
        text = (section / OVERVIEW_FILE).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    if (m := _MARK.match(text)) is None or not text[m.end() :].strip():
        return None
    try:
        until = datetime.fromisoformat(m[1])
    except ValueError:
        return None
    return Overview(text=text[m.end() :].strip(), until=until, recordings=int(m[2]))


def known(base: Path, root: Path) -> str | None:
    """What a recording's section already knows, for its summary; None outside a section."""
    section = base.absolute().parent
    if section.parent != root.absolute():
        return None
    found = read(section)
    return found.text[:LIMIT] if found is not None else None


def _told(section: Path) -> list[_Told]:
    """The section's recordings with summaries, by start."""
    found = []
    for folder in section.iterdir():
        try:
            summary = (folder / "summary.txt").read_text(encoding="utf-8").strip()
            started = datetime.fromisoformat(meta.started(folder) or "")
        except (OSError, ValueError):
            continue
        if summary:
            found.append(_Told(started=started.astimezone(), name=folder.name, summary=summary))
    return sorted(found, key=lambda t: t.started)


def summaries(section: Path) -> int:
    """How many recordings of the section have a summary."""
    try:
        return sum((d / "summary.txt").is_file() for d in section.iterdir())
    except OSError:
        return 0


def refresh(
    section: Path,
    ask: Callable[[Path, dict, Progress], str],
    *,
    whole: bool,
    lang: str | None = None,
    on: Progress = noop,
) -> bool:
    """Write the section's overview by ask(file with the summaries, params, on) and say whether it
    changed. whole: from all the summaries anew; otherwise the current one with the recordings
    after it, and nothing to do without either."""
    current = None if whole else read(section)
    if current is None and not whole:
        return False
    told = _told(section)
    new = told if current is None else [t for t in told if t.started > current.until]
    if not new:
        if whole:
            raise MediaError(_("There are no summaries in this section yet"))
        return False
    text = "\n\n".join(f"# {t.name}\n{t.summary}" for t in new)[-_TEXT_LIMIT:]
    params: dict = {"hint": summary_hint(section / "recording"), "lang": lang}
    if current is not None:
        params["previous"] = current.text[:LIMIT]
    with tempfile.TemporaryDirectory(prefix="mnema-") as tmp:
        source = Path(tmp) / "summaries.txt"
        source.write_text(text, encoding="utf-8")
        got = ask(source, {k: v for k, v in params.items() if v is not None}, on).strip()
    if not got:
        raise MediaError(_("The model returned nothing"))
    mark = f"<!-- mnema: until={new[-1].started.isoformat()} recordings={len(told)} -->\n\n"
    with FILES_LOCK:
        _atomic_bytes(section / OVERVIEW_FILE, (mark + got + "\n").encode("utf-8"))
    return True
