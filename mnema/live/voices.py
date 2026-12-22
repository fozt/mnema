"""A section's voice library: the named voiceprints in its recordings' metadata, and matching
new voiceprints against them. Voiceprints never leave the user's own metadata."""

from __future__ import annotations

import json
import logging
from collections import defaultdict
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from ..core.diarize import MAC_VOICE_MODEL
from ..core.speakers import ME
from ..core.voiceprint import MODEL_ID as ONNX_VOICE_MODEL
from .meta import META_FILE, SpeakerEntry

logger = logging.getLogger(__name__)

VOICE_MATCH = 0.70  # minimal cosine of two voiceprints of one person
MARGIN = 0.08  # the chosen name beats every other name's best cosine by this much
NEAREST = 5  # known voiceprints that vote for a name
SURE = 0.80  # this close to a voice the user named, the summary model's other name is a mistake
# model pairs with comparable voiceprints: the Mac's CoreML and the server's ONNX WeSpeaker give
# the same print (cosine 0.98-1.00 on the same spans of a daily, 2026-12-19)
COMPATIBLE: frozenset[frozenset[str]] = frozenset({frozenset({MAC_VOICE_MODEL, ONNX_VOICE_MODEL})})


def same_space(a: str, b: str) -> bool:
    return a == b or frozenset((a, b)) in COMPATIBLE


def vote(entry: SpeakerEntry) -> str | None:
    """The name this voiceprint votes for: the summary model's or the owner's own track, never
    one the voice gave (it would only repeat the library)."""
    return entry.name if entry.source in ("llm", "track") else entry.llm_name


def _entries(path: Path, *, confirmed: bool = False) -> list[SpeakerEntry]:
    """Voiceprints with a vote of the last run that has any; broken data gives none. confirmed:
    only those the user named."""
    try:
        runs = json.loads((path / META_FILE).read_text(encoding="utf-8"))["runs"]
    except (OSError, ValueError, LookupError, TypeError):
        return []
    for run in reversed(runs if isinstance(runs, list) else []):
        raw = run.get("voices") if isinstance(run, dict) else None
        if not isinstance(raw, list) or not raw:
            continue
        found = []
        for item in raw:
            try:
                entry = SpeakerEntry.model_validate(item)
            except ValueError:
                continue
            if vote(entry) and entry.voice and (entry.confirmed or not confirmed):
                found.append(entry)
        return found
    return []


def section_voices(base: Path, root: Path) -> list[SpeakerEntry]:
    """Named voiceprints of the recordings in base's section (the library root is its own
    circle). Of base itself only those the user named: they outlive processing it again. A
    folder outside the library has no section."""
    root = root.absolute()
    folder = base.absolute().parent
    if folder != root and folder.parent != root:
        return []
    try:
        siblings = sorted(p for p in folder.iterdir() if p.is_dir() and p != base.absolute())
    except OSError:
        logger.warning("could not read the section %s", folder, exc_info=True)
        return []
    found = [e for p in siblings if (p / META_FILE).is_file() for e in _entries(p)]
    return [*found, *_entries(base, confirmed=True)]


def _decode(voice: str | None) -> Any:
    """Unit float32 vector from base64 float16, or None when it is not a voiceprint."""
    import base64
    import binascii

    import numpy as np

    if not voice:
        return None
    try:
        v = np.frombuffer(base64.b64decode(voice, validate=True), dtype="<f2").astype(np.float32)
    except (binascii.Error, ValueError):
        return None
    if v.size != 256 or not np.isfinite(v).all():
        return None
    norm = float(np.linalg.norm(v))
    return v / norm if norm > 0 else None


def _corrected(pool: list[tuple[str, Any, bool]]) -> list[tuple[str, Any]]:
    """Votes (name, voice, whether the user gave the name) with the summary model's mistakes put
    right: a voice this close to one the user named, and to no other they named, is that person."""
    sure = [(name, v) for name, v, confirmed in pool if confirmed]
    votes = []
    for name, v, confirmed in pool:
        if sure and not confirmed:
            scored = sorted(((float(v @ u), n) for n, u in sure), reverse=True)
            best, who = scored[0]
            rival = max((s for s, n in scored if n != who), default=-1.0)
            if best >= SURE and best - rival >= MARGIN:
                name = who
        votes.append((name, v))
    return votes


def match(
    found: Mapping[str, str | None],
    model: str,
    known: list[SpeakerEntry],
    *,
    track: str,
    threshold: float = VOICE_MATCH,
) -> dict[str, str]:
    """Names for the found voiceprints (label → base64) from the known ones of the same model
    space: the name most of the nearest voiceprints above the threshold vote for (a tie goes to
    the higher mean cosine) when no other name comes within MARGIN, one name to one speaker (the
    closest), ME only on the mic track."""
    import numpy as np

    voices = [
        (name, v, e.confirmed)
        for e in known
        if (name := vote(e))
        and e.model is not None
        and same_space(e.model, model)
        and (name != ME or track == "mic")
        and (v := _decode(e.voice)) is not None
    ]
    pool = _corrected(voices)
    candidates: list[tuple[float, str, str]] = []  # (best cosine, label, name)
    for label, voice in found.items():
        vec = _decode(voice)
        if vec is None or not pool:
            continue
        scored = sorted(((float(vec @ v), name) for name, v in pool), reverse=True)
        near = [(s, n) for s, n in scored if s >= threshold][:NEAREST]
        if not near:
            continue
        by_name: dict[str, list[float]] = defaultdict(list)
        for s, n in near:
            by_name[n].append(s)
        name = max(by_name, key=lambda n: (len(by_name[n]), float(np.mean(by_name[n]))))
        best, votes = max(by_name[name]), len(by_name[name])
        # a name not outvoted by the chosen one (or any, when it has a single vote) as close as it:
        # two people sound alike here, better a number than a wrong name
        rival = max(
            (s for s, n in scored if n != name and (votes == 1 or len(by_name[n]) >= votes)),
            default=-1.0,
        )
        if best - rival < MARGIN:
            continue
        candidates.append((best, label, name))
    result: dict[str, str] = {}
    for _, label, name in sorted(candidates, reverse=True):
        if name not in result.values():
            result[label] = name
    return result
