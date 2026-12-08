"""Putting kept lyrics into the files, through :mod:`deadwax.library.tagging`.

Whose lyric is in a file is read from the file alone, never from the cache
(:attr:`deadwax.library.tagging.LyricFields.whose`), and decides everything:

- nothing ever written: the kept answer is written;
- deadwax's own: replaced only when it is plain and the kept answer is timed;
- the owner's, or another tool's: left, ever;
- removed by the owner, its ``deadwax_lyrics`` kept: left, ever.

A file left as the owner's or as removed gets a log line saying so, and so
does one in a container that takes no Vorbis comment (``.m4a``, ``.mp3``,
``.wav``, ``.webm``): lyrics are written into Opus, Ogg and FLAC alone, and any
other file is counted, named and left unopened.

Only a timed or a plain answer is written, and only one asked at the file's
present length: an answer kept for another cut would put that cut's timing
into this one, so it waits for the asking to catch up.
"""

from __future__ import annotations

import contextlib
import logging
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from deadwax.library import fingerprint_index, tagging
from deadwax.library.tagging import Whose
from deadwax.lyrics.cache import DURATION_TOLERANCE_SECONDS
from deadwax.lyrics.lrclib import TIMED_LINE, Kind

if TYPE_CHECKING:
    import os
    from collections.abc import Iterable

    from deadwax.lyrics.cache import Kept

#: The answers that carry text to write.
WRITTEN_KINDS = (Kind.TIMED, Kind.PLAIN)

#: The containers that hold Vorbis comments, the only ones lyrics are written to.
VORBIS_SUFFIXES = frozenset({".opus", ".ogg", ".flac"})

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Write:
    """One file to write, and the kept answer's kind and text."""

    path: Path
    kind: Kind
    text: str
    #: The file holds a plain lyric deadwax wrote, which this timed one replaces.
    replaces: bool = False


@dataclass(frozen=True)
class Left:
    """One file left because its lyric is the owner's or was removed."""

    path: Path
    whose: Whose


@dataclass(frozen=True)
class Plan:
    """The writes owed, and the files left: their lyric is not deadwax's, or their format."""

    owed: list[Write] = field(default_factory=list[Write])
    left: list[Left] = field(default_factory=list[Left])
    #: Files with a lyric kept for them, in a container that takes no Vorbis comment.
    foreign: list[Path] = field(default_factory=list[Path])


def plan(files: Iterable[tuple[Path, int, Kept | None]]) -> Plan:
    """What a write owes: each file, its present length in seconds and its kept answer."""
    planned = Plan()
    for path, length, kept in files:
        if kept is None or kept.answer.kind not in WRITTEN_KINDS:
            continue
        text = (kept.answer.text or "").strip()
        if not text or abs(kept.duration - length) > DURATION_TOLERANCE_SECONDS:
            continue
        if path.suffix.lower() not in VORBIS_SUFFIXES:
            planned.foreign.append(path)
            continue
        fields = tagging.read_lyric_fields(path)
        if fields is None:
            logger.warning("%s: its tags cannot be read; not written", path.name)
            continue
        whose = fields.whose
        if whose is Whose.NOBODY:
            planned.owed.append(Write(path, kept.answer.kind, text))
        elif whose is Whose.DEADWAX:
            if _upgrades(fields.lyric or "", kept.answer.kind):
                planned.owed.append(Write(path, kept.answer.kind, text, replaces=True))
        else:
            planned.left.append(Left(path, whose))
    return planned


def _upgrades(lyric: str, kind: Kind) -> bool:
    """A timed answer replacing a plain lyric deadwax wrote: the one replacement allowed."""
    return kind is Kind.TIMED and TIMED_LINE.search(lyric) is None


def write(owed: Iterable[Write], fingerprints: Path | None = None) -> tuple[Counter[Kind], int]:
    """Write each file, one log line apiece; the count written by kind, and the failures.

    ``fingerprints`` is the fingerprint cache: a file written keeps its row
    there, under its new size and time, so no download run reads it again.
    """
    written: Counter[Kind] = Counter()
    failed = 0
    rewritten: list[tuple[Path, os.stat_result, os.stat_result]] = []
    for one in owed:
        try:
            before = one.path.stat()
            tagging.write_lyrics(one.path, one.text)
        except (OSError, tagging.TaggingError) as exc:
            failed += 1
            logger.warning("%s; not written", exc)
            continue
        with contextlib.suppress(OSError):
            rewritten.append((one.path, before, one.path.stat()))
        written[one.kind] += 1
        verb = "replaced by" if one.replaces else "written"
        logger.info("%s: %s %s", one.path.name, verb, one.kind.value)
    if fingerprints is not None:
        fingerprint_index.carry(rewritten, fingerprints)
    return written, failed


def log_left(planned: Plan) -> None:
    """One log line per file left: its lyric is the owner's or was removed, or its format."""
    for one in planned.left:
        logger.info("%s: left as %s", one.path.name, one.whose.value)
    for path in planned.foreign:
        logger.info(
            "%s: left, a %s file; lyrics are written only to Vorbis comments (%s)",
            path.name,
            path.suffix.lower(),
            ", ".join(sorted(VORBIS_SUFFIXES)),
        )
