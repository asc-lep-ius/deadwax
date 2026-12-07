"""One pass of ``deadwax lyrics``: which songs, which duration, and what is kept.

*Which songs.* Every library file whose key a live manifest names. A file no
manifest names is skipped and counted. Title, first credited artist and album
come from the manifest row -- the first manifest by slug, where several name
the key.

*Which duration.* The file's own length, rounded to whole seconds, never the
row's ``duration_ms``: timed lyrics must fit the audio on disk, which is not
always the cut Spotify described.

*What is asked.* The client's exact lookup, then one search when it misses
(:meth:`deadwax.lyrics.lrclib.LrclibClient.get`): a song costs one request or
two, and what the two together found is what is kept. A song whose length
LRCLIB refuses to be asked about (:func:`deadwax.lyrics.lrclib.askable`) costs
none: it is kept as nothing at that length before the limit is counted, so it
takes no slot and is no failure, and a later cut of it inside the bound is
asked afresh (#221).

*What is written.* Nothing but the cache, unless the run was told to write:
then, once the asking is over however it ended, each kept lyric goes into a
file whose lyric is not the owner's (:mod:`deadwax.lyrics.writer`) -- a pass
that asked nothing because LRCLIB refused before included. The writes hold the
library's YouTube lock, the one every download run holds, so a download never
saves a file at the same moment; while a download holds it nothing is written.
Without ``write`` the pass only counts the files it would write. A refusal ends
the pass at once, and so does a run of :data:`MAX_FAILURES_IN_A_ROW` failures;
neither is ever kept as an answer, because an outage must not read as "no
lyrics".

*After a refusal, nobody asks.* A refusal is kept in the cache with the time
before which LRCLIB is not to be asked (:func:`deadwax.lyrics.cache.next_wait`).
A pass started before then asks nothing and says when it may; a 200 or a 404
clears it. The row is in the cache rather than in memory so that a restart, or
the other process that asks (``acquire --watch``, #192), honours it too, and a
running pass reads it again before each song, so a refusal the other process
records mid-pass ends the pass as its own would (#220).

*One asker at a time.* Each song is asked inside the deployment's turn
(:mod:`deadwax.lyrics.pace`): the pass and the watch's step take turns, a
second apart between them, and a refusal is kept before the other may ask
(#219).
"""

from __future__ import annotations

import logging
from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, Protocol

from deadwax.library import identity, layout, tagging
from deadwax.lyrics import writer
from deadwax.lyrics.lrclib import (
    MIN_REQUEST_INTERVAL_SECONDS,
    NOTHING,
    Kind,
    LrclibError,
    Refused,
    Song,
    askable,
)
from deadwax.lyrics.pace import TurnTimeout
from deadwax.snapshot import manifest
from deadwax.snapshot.manifest import ManifestError

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence
    from contextlib import AbstractContextManager
    from pathlib import Path

    from deadwax.lyrics.cache import Kept, LyricsCache
    from deadwax.lyrics.lrclib import Answer
    from deadwax.snapshot.manifest import Track

MAX_FAILURES_IN_A_ROW = 5

#: The coverage line's last bucket: a named song with no answer kept.
NOT_ASKED = "not asked yet"

logger = logging.getLogger(__name__)


class Asker(Protocol):
    """What the pass needs of the client: :meth:`LrclibClient.get`, its search included."""

    def get(self, song: Song) -> Answer: ...

    def turn(self, within: float | None = None) -> AbstractContextManager[Any]:
        """The deployment's turn to ask LRCLIB, held across one song (#219).

        Waited for at most ``within`` seconds, else
        :class:`~deadwax.lyrics.pace.TurnTimeout` (#279).
        """
        ...


@dataclass
class Summary:
    """What one pass did."""

    asked: int = 0
    #: Library files no live manifest names.
    skipped: int = 0
    #: Each named song's kept answer after the pass, or :data:`NOT_ASKED`.
    coverage: Counter[str] = field(default_factory=Counter[str])
    #: Why the pass ended early, or ``None`` when it ran to the end.
    stopped: str | None = None
    #: Set when the pass asked nothing because LRCLIB refused before: when it may ask.
    wait_until: datetime | None = None
    #: The files that hold no lyric and have one kept for them, up to the limit.
    owed: int = 0
    #: The files written, by kind; empty without ``write``.
    written: Counter[Kind] = field(default_factory=Counter[Kind])
    #: The files a write was refused for.
    failed: int = 0
    #: The files with a lyric kept for them in a format lyrics are not written to.
    foreign: int = 0
    #: Why ``write`` wrote nothing: the YouTube lock could not be taken.
    unwritten: str | None = None
    #: Whether that was because a download holds it.
    busy: bool = False


@dataclass(frozen=True)
class _Named:
    key: str
    path: Path
    track: Track


def file_length(path: Path) -> float | None:
    """The file's length in seconds, read from its container."""
    read = tagging.read_fields_and_length(path, ())
    return None if read is None else read[1]


def run(
    *,
    library_root: Path,
    manifests: Sequence[Path],
    cache: LyricsCache,
    client: Asker,
    limit: int | None = None,
    write: bool = False,
    fingerprint_cache: Path | None = None,
    length_of: Callable[[Path], float | None] = file_length,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> Summary:
    """Ask LRCLIB about every named song without a fresh answer, then write or count the files.

    ``limit`` caps both the songs asked and the files written. A file written
    keeps its row in ``fingerprint_cache``, when one is named.
    """
    summary = Summary()
    refusal = cache.refusal()
    if refusal is not None and now() < refusal.until:
        summary.wait_until = refusal.until
        if not write:
            return summary
    named, summary.skipped = _named(layout.index(library_root), manifests)
    songs = [(song, asked) for song in named if (asked := _song(song, length_of)) is not None]
    if summary.wait_until is None:
        _settle_unaskable(songs, cache, now)
        due = _due(songs, cache, now, limit)
        seconds = len(due) * MIN_REQUEST_INTERVAL_SECONDS
        logger.info(
            "%d song(s) to ask LRCLIB, between %s and %s of requests, a miss costing a search"
            " (reading the files is not counted)",
            len(due),
            _duration(seconds),
            _duration(2 * seconds),
        )
        summary.stopped = _ask(due, cache, client, now, summary)
    if write:
        _write(songs, cache, summary, library_root, limit=limit, fingerprints=fingerprint_cache)
    else:
        summary.owed, summary.foreign = _count(songs, cache, limit)
    for song in named:
        kept = cache.get(song.key)
        summary.coverage[NOT_ASKED if kept is None else kept.answer.kind.value] += 1
    return summary


def land(
    path: Path,
    key: str,
    track: Track,
    *,
    cache: LyricsCache,
    client: Asker,
    fingerprint_cache: Path | None = None,
    asking: bool = True,
    within: float | None = None,
    length_of: Callable[[Path], float | None] = file_length,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> str:
    """Ask about one landed file and write it, as a pass would; what became of it, for the log.

    The song is asked with the row that landed it, at the file's own length,
    unless the cache answers it freshly, a kept refusal says not yet, the
    caller is resting (``asking`` false) or the deployment's turn is not
    granted ``within`` seconds (#279); what is kept is written either way,
    as ``--write`` writes during a refusal. A song not asked is kept as
    nothing new, so it stays owed and the next pass asks it.
    Called by ``acquire --watch`` inside its download run, which already holds
    the library's YouTube lock that :func:`_write` takes, so it does not take
    it again. Raises :class:`LrclibError` when LRCLIB brought no answer, a
    refusal kept first, and :class:`~deadwax.lyrics.cache.CacheError`.
    """
    song = _song(_Named(key, path, track), length_of)
    if song is None:
        return "not asked: its row or its length cannot be read"
    kept, unasked = cache.get(key), None
    if _owed(kept, song, now()):
        if not askable(song.duration):
            kept = _settle(_Named(key, path, track), song, cache, now)
        elif asking:
            kept, unasked = _ask_landed(key, song, cache, client, now, within)
    planned = writer.plan([(path, song.duration, kept)])
    writer.log_left(planned)
    written, _ = writer.write(planned.owed, fingerprint_cache)
    said = "nothing kept" if kept is None else f"LRCLIB's answer: {kept.answer.kind.value}"
    if unasked is not None:
        said = f"{said}; not asked: {unasked}"
    return f"{'lyrics written' if written.total() else 'no lyrics written'}; {said}"


def _owed(kept: Kept | None, song: Song, now: datetime) -> bool:
    """Whether a song's kept answer no longer holds, so it is owed an answer.

    A nothing kept at a length LRCLIB is not asked about never stands for a
    length it is, however close: that nothing came from no request.
    """
    if kept is None or not kept.fresh(song.duration, now):
        return True
    return askable(song.duration) and not askable(kept.duration)


def _settle_unaskable(
    songs: Sequence[tuple[_Named, Song]], cache: LyricsCache, now: Callable[[], datetime]
) -> None:
    """Keep nothing for each song LRCLIB is not asked about and owed an answer."""
    for named, song in songs:
        if not askable(song.duration) and _owed(cache.get(named.key), song, now()):
            _settle(named, song, cache, now)


def _settle(
    named: _Named, song: Song, cache: LyricsCache, now: Callable[[], datetime]
) -> Kept | None:
    """Keep nothing for a song LRCLIB is not asked about, at its length, and say so once."""
    logger.info(
        "%s: %d s is outside the lengths LRCLIB is asked about; kept as nothing, not asked",
        named.path.name,
        song.duration,
    )
    cache.put(named.key, NOTHING, song.duration, now())
    return cache.get(named.key)


def _ask_landed(
    key: str,
    song: Song,
    cache: LyricsCache,
    client: Asker,
    now: Callable[[], datetime],
    within: float | None,
) -> tuple[Kept | None, str | None]:
    """Ask about one song unless a kept refusal or a held turn says not now: what is kept, why not.

    The refusal is read and recorded inside the deployment's turn, so a pass
    refused a moment ago has kept its refusal before this step may send (#219).
    A turn another asker holds past ``within`` seconds sends and keeps nothing
    (#279): the song stays owed. Only taking the turn waits; inside it, the
    client's own turns are the same one, taken again without a wait.
    """
    try:
        with client.turn(within):
            unasked = _ask_in_turn(key, song, cache, client, now)
    except TurnTimeout as exc:
        unasked = f"{exc}; owed, and the next `deadwax lyrics --write` asks it and writes its lyric"
    return cache.get(key), unasked


def _ask_in_turn(
    key: str, song: Song, cache: LyricsCache, client: Asker, now: Callable[[], datetime]
) -> str | None:
    """Ask about one song, the caller holding the turn; why it was not asked, or ``None``."""
    refusal = cache.refusal()
    if refusal is not None and now() < refusal.until:
        return f"LRCLIB refused a request and is not asked before {when(refusal.until)}"
    try:
        answer = client.get(song)
    except Refused as exc:
        until = cache.refuse(now(), exc.retry_after).until
        raise LrclibError(f"{exc}; LRCLIB is not asked before {when(until)}") from exc
    if refusal is not None:
        cache.clear_refusal(refusal)
    cache.put(key, answer, song.duration, now())
    return None


def _ask(
    due: Sequence[tuple[_Named, Song]],
    cache: LyricsCache,
    client: Asker,
    now: Callable[[], datetime],
    summary: Summary,
) -> str | None:
    """Ask about each due song, reading the kept refusal afresh before each one.

    The row is read per song, not once per pass, so a refusal another asker
    (``acquire --watch``) records while this pass runs stops it before its next
    song, exactly as one of its own would (#220). A refusal whose time has
    passed is no reason to stop; the next answer clears that row and no other,
    so a refusal recorded while a request was in flight, over an expired one
    included, is never cleared by that request's answer.

    Each song is asked inside the deployment's turn (#219): the row read, the
    requests sent and a refusal kept before another asker may send, so the
    watch's step never asks between a refusal of this pass and its keeping.
    """
    failures = 0
    for named, song in due:
        try:
            with client.turn():
                stopped = _ask_one(named, song, cache, client, now, summary)
        except LrclibError as exc:
            failures += 1
            logger.warning("%s: %s; not kept", named.path.name, exc)
            if failures >= MAX_FAILURES_IN_A_ROW:
                return f"{failures} requests in a row failed; nothing more was asked"
            continue
        if stopped is not None:
            return stopped
        failures = 0
    return None


def _ask_one(
    named: _Named,
    song: Song,
    cache: LyricsCache,
    client: Asker,
    now: Callable[[], datetime],
    summary: Summary,
) -> str | None:
    """Ask about one song, the caller holding the turn; why the pass stops, or ``None``."""
    refusal = cache.refusal()
    if refusal is not None and now() < refusal.until:
        return (
            "LRCLIB refused another asker's request; nothing more was asked, "
            f"nor will be before {when(refusal.until)}"
        )
    summary.asked += 1
    try:
        answer = client.get(song)
    except Refused as exc:
        kept = cache.refuse(now(), exc.retry_after)
        return f"{exc}; nothing more was asked, nor will be before {when(kept.until)}"
    if refusal is not None:
        cache.clear_refusal(refusal)
    cache.put(named.key, answer, song.duration, now())
    return None


def _due(
    songs: Sequence[tuple[_Named, Song]],
    cache: LyricsCache,
    now: Callable[[], datetime],
    limit: int | None,
) -> list[tuple[_Named, Song]]:
    """The songs with no answer kept, or none fresh at the file's length, up to the limit."""
    due: list[tuple[_Named, Song]] = []
    for song, asked in songs:
        if _owed(cache.get(song.key), asked, now()):
            due.append((song, asked))
    return due if limit is None else due[:limit]


def _plan(
    songs: Sequence[tuple[_Named, Song]], cache: LyricsCache, limit: int | None
) -> tuple[writer.Plan, list[writer.Write]]:
    planned = writer.plan(
        (named.path, song.duration, cache.get(named.key)) for named, song in songs
    )
    return planned, planned.owed if limit is None else planned.owed[:limit]


def _count(
    songs: Sequence[tuple[_Named, Song]], cache: LyricsCache, limit: int | None
) -> tuple[int, int]:
    """The files ``--write`` would write, and those in a format it leaves."""
    planned, owed = _plan(songs, cache, limit)
    return len(owed), len(planned.foreign)


def _write(
    songs: Sequence[tuple[_Named, Song]],
    cache: LyricsCache,
    summary: Summary,
    library_root: Path,
    *,
    limit: int | None,
    fingerprints: Path | None,
) -> None:
    """Write the kept lyrics, holding the library's YouTube lock so no download saves a file then.

    Ownership is read under the lock, so a file a download landed a moment
    before is judged as it now is. A lock that is held writes nothing and keeps
    every answer the pass asked: they are already in the cache.
    """
    from deadwax.acquire import pacing

    try:
        with pacing.one_client(library_root):
            planned, owed = _plan(songs, cache, limit)
            summary.owed, summary.foreign = len(owed), len(planned.foreign)
            writer.log_left(planned)
            logger.info("%d file(s) to write lyrics into", len(owed))
            summary.written, summary.failed = writer.write(owed, fingerprints)
    except pacing.ClientBusy as exc:
        summary.busy = isinstance(exc.__cause__, BlockingIOError)
        summary.unwritten = str(exc)


def _named(index: dict[str, Path], manifests: Sequence[Path]) -> tuple[list[_Named], int]:
    """The library files a live manifest names, each with its first row; and the rest's count."""
    rows: dict[str, Track] = {}
    for path in sorted(manifests, key=lambda p: p.stem):
        try:
            document = manifest.read(path)
        except ManifestError as exc:
            logger.warning("%s; its rows are not asked about", exc)
            continue
        for track in document.tracks:
            key = identity.key_for(track)
            if key is not None:
                rows.setdefault(key, track)
    named = [_Named(key, path, rows[key]) for key, path in index.items() if key in rows]
    return named, len(index) - len(named)


def _song(named: _Named, length_of: Callable[[Path], float | None]) -> Song | None:
    track = named.track
    if not track.title or not track.artists:
        logger.debug("%s: its row names no title or artist; not asked", named.path.name)
        return None
    length = length_of(named.path)
    if length is None:
        logger.warning("%s: its length cannot be read; not asked", named.path.name)
        return None
    return Song(track.title, track.artists[0], track.album or None, round(length))


def _duration(seconds: float) -> str:
    minutes, rest = divmod(round(seconds), 60)
    hours, minutes = divmod(minutes, 60)
    if hours:
        return f"{hours}h {minutes:02d}m"
    if minutes:
        return f"{minutes}m {rest:02d}s"
    return f"{rest}s"


def when(moment: datetime) -> str:
    """A time the owner reads in the log: UTC, rounded up to the second, so a run then may ask."""
    if moment.microsecond:
        moment = moment.replace(microsecond=0) + timedelta(seconds=1)
    return moment.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S UTC")


def coverage_line(summary: Summary) -> str:
    """Each answer's count and share among the named songs; the skipped files apart."""
    total = sum(summary.coverage.values())
    parts = [
        f"{summary.coverage[name]} {name} ({_share(summary.coverage[name], total)})"
        for name in (*(kind.value for kind in Kind), NOT_ASKED)
    ]
    return f"{total} song(s): {', '.join(parts)}; {summary.skipped} file(s) no manifest names"


def write_line(summary: Summary, *, write: bool) -> str:
    """How many files were written, by kind; or, without ``write``, how many would be."""
    if not write:
        line = f"{summary.owed} file(s) would be written; --write writes them"
    else:
        counts = ", ".join(f"{summary.written[kind]} {kind.value}" for kind in writer.WRITTEN_KINDS)
        line = f"{summary.written.total()} file(s) written: {counts}"
        if summary.failed:
            line = f"{line}; {summary.failed} could not be written"
    if summary.foreign:
        line = f"{line}; {summary.foreign} left in a format lyrics are not written to"
    return line


def _share(count: int, total: int) -> str:
    return f"{count * 100 / total:.0f}%" if total else "0%"
