"""A landed song's genres, asked of MusicBrainz before its tags are written (#75, #232).

A song with a recording MBID has that recording's genres fetched unless the
cache holds them. A song with none -- a pasted link, a row MusicBrainz has no
recording for -- that rungs 1 to 4 give nothing has its first artist searched
for by name, as ``resolve --genres`` would (:func:`~deadwax.resolve.by_name.ask_one`),
unless the cache already answers the name. The tag step after this one reads
whatever either put in the cache.

A failure is logged against the song and never fails it. MusicBrainz failing
:data:`FAILURES_TO_REST` times in a row rests the step for :data:`REST_SECONDS`,
so a drain while MusicBrainz refuses asks it nothing for every song after the
fifth.

A song the step failed or skipped is owed, not forgotten: once a later landing
finds MusicBrainz answering, up to :data:`CATCH_UP_PER_SONG` owed songs are
asked again and their files tagged, before that landing's scan. The debt is
held in memory, at most :data:`OWED_MAX` songs; a restart, or a song pushed out
of a full list, is caught up only by ``resolve --genres`` and then
``library --write``, and the log names each one.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path
    from typing import Literal

    from deadwax.resolve.musicbrainz import MusicBrainzClient
    from deadwax.snapshot.manifest import Track

#: Failed MusicBrainz asks in a row before the genre step rests.
FAILURES_TO_REST = 5

#: How long the genre step asks MusicBrainz nothing once it rests.
REST_SECONDS = 3600.0

#: How many songs the step owes at most; the oldest is let go past it, said in the log.
OWED_MAX = 200

#: How many owed songs one landing that finds MusicBrainz answering asks again.
#: Bounded so a catch-up never holds a drain back by more than a few seconds a song.
CATCH_UP_PER_SONG = 5

#: What catches up a song the step could not ask about.
BACKFILL = "`deadwax resolve --genres` asks again and `deadwax library --write` tags it"

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Genres:
    """Where a landed song's genres are fetched from and cached, as ``resolve --genres``."""

    client: MusicBrainzClient
    cache_path: Path
    now: Callable[[], datetime] = lambda: datetime.now(UTC)


@dataclass(frozen=True)
class _Owed:
    held: Path
    track: Track


class GenreStep:
    """The genre step of :class:`~deadwax.acquire.watch.Finish`, its rest and its debt.

    ``retag`` writes a file's tags again, for an owed song caught up.
    """

    def __init__(
        self, genres: Genres, manifest_dir: Path, *, retag: Callable[[Path], None]
    ) -> None:
        self._genres = genres
        self._manifest_dir = manifest_dir
        self._retag = retag
        self._failures = 0
        self._rest_until: datetime | None = None
        self._owed: dict[str, _Owed] = {}

    @property
    def owed(self) -> tuple[str, ...]:
        """The identity keys of the songs owed an ask, oldest first."""
        return tuple(self._owed)

    def __call__(self, held: Path, key: str, track: Track) -> None:
        """Ask MusicBrainz what the tag step will need for ``held``, unless resting.

        A song whose ask did not fail then catches up the songs owed: while
        MusicBrainz still refuses, that costs one failed ask a landing, counted
        towards the rest like any other.
        """
        if self._resting(held):
            self._owe(key, held, track)
            return
        if self._try(held, key, track) != "failed":
            self._catch_up()

    def _try(self, held: Path, key: str, track: Track) -> Literal["answered", "failed", "idle"]:
        from deadwax.resolve.cache import CacheError
        from deadwax.resolve.musicbrainz import MusicBrainzError

        try:
            said = self._ask(key, track)
        except MusicBrainzError as exc:
            _failed(held, str(exc))
            self._count_failure()
            self._owe(key, held, track)
            return "failed"
        except CacheError as exc:
            _failed(held, str(exc))
            return "failed"
        self._owed.pop(key, None)
        if said is None:
            return "idle"
        self._failures = 0
        logger.info("%s: %s", held, said)
        return "answered"

    def _catch_up(self) -> None:
        """Ask again about up to :data:`CATCH_UP_PER_SONG` owed songs, oldest first."""
        for key in list(self._owed)[:CATCH_UP_PER_SONG]:
            owed = self._owed[key]
            if not owed.held.exists():
                del self._owed[key]
                logger.info("%s: owed genres dropped: the file is gone; %s", owed.held, BACKFILL)
                continue
            outcome = self._try(owed.held, key, owed.track)
            if outcome == "failed":
                return
            self._retag(owed.held)

    def _owe(self, key: str, held: Path, track: Track) -> None:
        self._owed.pop(key, None)
        self._owed[key] = _Owed(held, track)
        if len(self._owed) <= OWED_MAX:
            return
        oldest = next(iter(self._owed))
        let_go = self._owed.pop(oldest)
        logger.warning(
            "%s: the genre step owes more than %d songs and lets this one go; %s",
            let_go.held,
            OWED_MAX,
            BACKFILL,
        )

    def _ask(self, key: str, track: Track) -> str | None:
        """What was asked and found, or ``None`` where MusicBrainz was not asked."""
        from deadwax.resolve import by_name
        from deadwax.resolve.cache import Cache
        from deadwax.resolve.genres import fetch_one
        from deadwax.resolve.musicbrainz import MBID_PATTERN

        mbid = (track.musicbrainz_recording_id or "").strip().lower()
        with Cache.open(self._genres.cache_path) as cache:
            if MBID_PATTERN.fullmatch(mbid):
                fetched = fetch_one(mbid, client=self._genres.client, cache=cache)
                return f"genres of {mbid} fetched" if fetched else None
            paths = sorted(self._manifest_dir.glob("*.json"))
            named = by_name.ask_one(paths, key, client=self._genres.client, cache=cache)
        if named is None:
            return None
        found = (*named.accepted, *named.settled)
        if not found:
            return "no artist of its first artist's name was told apart in MusicBrainz"
        return f"genres of {found[0].name} found by name ({found[0].artist_mbid})"

    def _resting(self, held: Path) -> bool:
        until = self._rest_until
        if until is None:
            return False
        if self._genres.now() >= until:
            self._rest_until = None
            return False
        logger.info(
            "%s: genres not asked: the genre step rests until %s; %s",
            held,
            until.isoformat(timespec="seconds"),
            BACKFILL,
        )
        return True

    def _count_failure(self) -> None:
        self._failures += 1
        if self._failures < FAILURES_TO_REST:
            return
        self._failures = 0
        self._rest_until = self._genres.now() + timedelta(seconds=REST_SECONDS)
        logger.warning(
            "MusicBrainz failed %d genre asks in a row: the genre step rests, asking "
            "nothing before %s; songs landing meanwhile go on with the genres the cache "
            "already holds, and %s",
            FAILURES_TO_REST,
            self._rest_until.isoformat(timespec="seconds"),
            BACKFILL,
        )


def _failed(held: Path, reason: str) -> None:
    """The one line naming the file, as every failed step of a landing has (``watch._failed``)."""
    logger.warning(
        "%s: the genres step failed, and the song goes on without it: %s; %s",
        held,
        reason,
        BACKFILL,
    )
