"""What was typed on the phone, searched for, and the answer as a pick list.

The owner types a song the way they would say it, on a phone keyboard, and
often badly: ``teardorp masive atack``. Two searches forgive that (#42), the
better one first:

1. *Deezer's*, only where the ``deezer`` switch in ``deadwax.toml`` is on (it is
   off unless turned on: see :mod:`deadwax.features`), for the ISRCs of its first
   ten hits, and then one MusicBrainz search for every recording carrying any of
   them. Deezer's order is kept.
   Where one ISRC is several recordings on MusicBrainz — the same take entered
   twice, most often — every one of them is offered, ranked by
   :mod:`~deadwax.request.rerank`: nothing here picks one silently.
2. *MusicBrainz's own*, when Deezer is switched off, finds nothing MusicBrainz
   has, could not be asked, or is cooling down: the query :mod:`~deadwax.request.query` builds,
   and only if that finds nothing, the same words with none required. Its hits
   are ranked by :mod:`~deadwax.request.rerank` too.

Either way what is offered is MusicBrainz's recordings, each saying which
search surfaced it, and an add looks the chosen one up again by its MBID.

*A search costs at most one Deezer request and two MusicBrainz ones*, and the
MusicBrainz ones go through the client every phone request shares, at one a
second. Nothing waits through a backoff: a phone waiting through one is a phone
that gave up. The one exception is a MusicBrainz shed of a second or two, which
its global limiter answers about half of all requests with whoever sent them:
each request waits out up to :data:`MUSICBRAINZ_BUSY_RETRIES` of those, through
the same limiter, before it counts as busy. A 503 or a 429 is not "no match",
either. Once one outlasts those retries, a search that would reach that service
is refused for a minute and the phone is told to try again. Something else on
the same IP may be what made it busy — a ``resolve --genres`` pass has a limiter
of its own — and asking again at once only adds to it. A Deezer cooldown goes
straight to MusicBrainz instead.

*A recording with no length is not offered.* ``acquire`` finds a requested song
by searching on its title, artists and length, and refuses a row with no
length rather than guess (#30), so such a recording could be added but never
downloaded. It is left out, and counted, so a search where every match lacks
a length says so rather than that nothing matched.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING

from deadwax.request import query, rerank
from deadwax.request.deezer import DeezerBusy, DeezerError
from deadwax.request.query import QueryError
from deadwax.resolve.musicbrainz import MusicBrainzError, is_busy

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

    from deadwax.request.deezer import Deezer
    from deadwax.resolve.musicbrainz import Hit, MusicBrainzClient, Recording

__all__ = ["Busy", "Found", "Match", "QueryError", "Searcher", "Source"]

#: Enough to hold the one meant among its covers, live takes and compilations;
#: few enough to read through on a phone.
MATCHES = 10

#: MusicBrainz's most. At ten, the top of a forgiving search is ties among live
#: takes and covers, and the one meant is further down.
MUSICBRAINZ_HITS = 100

#: One for the ISRCs or the forgiving query, one for whichever comes next.
MUSICBRAINZ_REQUESTS = 2

#: Each MusicBrainz request may wait out this many short sheds of a second or
#: two. Its global limiter turns away about half of all requests, so with none a
#: search mostly failed; with two, a search answers within about six seconds.
MUSICBRAINZ_BUSY_RETRIES = 2

#: How long a service that said it was busy is left alone.
COOLDOWN_SECONDS = 60.0

BUSY_MESSAGE = "MusicBrainz is busy. Nothing was changed; try again in a minute."

logger = logging.getLogger(__name__)


class Source(StrEnum):
    """Which search surfaced a match."""

    DEEZER = "deezer"
    MUSICBRAINZ = "musicbrainz"
    #: A pasted link, read as that one video: see :mod:`deadwax.request.youtube`.
    YOUTUBE = "youtube"


class Busy(Exception):
    """MusicBrainz said it was busy a moment ago, so this search does not ask it."""


@dataclass(frozen=True)
class Found:
    """The pick list for one search, and how many matches were left off it."""

    matches: list[Match]
    #: Recordings that matched but have no length on MusicBrainz.
    lengthless: int = 0

    def message(self, typed: str) -> str | None:
        """What to tell the phone when there is nothing to pick from."""
        if self.matches:
            return None
        if self.lengthless:
            return (
                f"MusicBrainz has {self.lengthless} recording(s) matching {typed!r}, but none "
                "has a length there, so none could be downloaded."
            )
        return f"Nothing on MusicBrainz matches {typed!r}."


@dataclass(frozen=True)
class Match:
    """One recording on the pick list."""

    mbid: str
    title: str | None
    artists: tuple[str, ...]
    duration_ms: int | None
    first_release: str | None
    year: str | None
    source: Source

    @property
    def label(self) -> str:
        """One line telling this recording from the others with the same name."""
        parts = [f"{self.title or 'untitled'} — {', '.join(self.artists) or 'unknown artist'}"]
        if self.duration_ms is not None:
            parts.append(duration(self.duration_ms))
        release = ", ".join(part for part in (self.first_release, self.year) if part)
        if release:
            parts.append(release)
        return " · ".join(parts)

    def to_json(self) -> dict[str, object]:
        return {
            "mbid": self.mbid,
            "title": self.title,
            "artists": list(self.artists),
            "duration_ms": self.duration_ms,
            "first_release": self.first_release,
            "year": self.year,
            "label": self.label,
            "source": str(self.source),
        }


class Cooldown:
    """Whether a service that said it was busy is still being left alone."""

    def __init__(self, clock: Callable[[], float]) -> None:
        self._clock = clock
        self._until: float | None = None

    def start(self) -> None:
        self._until = self._clock() + COOLDOWN_SECONDS

    @property
    def cooling(self) -> bool:
        return self._until is not None and self._clock() < self._until


@dataclass
class _Asked:
    """What one search has asked so far, for its log line and its budget."""

    deezer: int = 0
    musicbrainz: int = 0
    source: Source | None = None


class Searcher:
    """Deezer first where it is on, MusicBrainz when it has to; one per server, shared."""

    def __init__(
        self,
        musicbrainz: MusicBrainzClient,
        deezer: Deezer | None,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._musicbrainz = musicbrainz
        self._deezer = deezer
        self._musicbrainz_cooldown = Cooldown(clock)
        self._deezer_cooldown = Cooldown(clock)

    def search(self, typed: str) -> Found:
        """The best matches for what was typed that can be downloaded, best first."""
        words = query.words(typed)
        if self._musicbrainz_cooldown.cooling:
            logger.info("search refused: MusicBrainz said it was busy under a minute ago")
            raise Busy(BUSY_MESSAGE)
        asked = _Asked()
        try:
            return self._search(typed, words, asked)
        except MusicBrainzError as exc:
            self.heard(exc)
            raise
        finally:
            logger.info(
                "search answered from %s after %d Deezer and %d MusicBrainz request(s)",
                asked.source or "nowhere",
                asked.deezer,
                asked.musicbrainz,
            )

    def heard(self, exc: MusicBrainzError) -> None:
        """Note a MusicBrainz failure, from a search or an add: busy starts the cooldown."""
        if is_busy(exc):
            self._musicbrainz_cooldown.start()

    def _search(self, typed: str, words: list[str], asked: _Asked) -> Found:
        lengthless: set[str] = set()
        isrcs = self._deezer_isrcs(typed, asked)
        if isrcs:
            hits = self._ask(query.by_isrc(isrcs), asked)
            offered = _offer(rerank.by_isrc_order(hits, isrcs, typed), Source.DEEZER, lengthless)
            if offered:
                asked.source = Source.DEEZER
                return Found(offered)
        for lucene in dict.fromkeys((query.fuzzy(words), query.any_word(words))):
            if asked.musicbrainz == MUSICBRAINZ_REQUESTS:
                break
            hits = self._ask(lucene, asked)
            offered = _offer(rerank.ranked(hits, typed), Source.MUSICBRAINZ, lengthless)
            if offered:
                asked.source = Source.MUSICBRAINZ
                return Found(offered)
        return Found([], len(lengthless))

    def _deezer_isrcs(self, typed: str, asked: _Asked) -> list[str]:
        """Deezer's ISRCs for what was typed, or none when it cannot be asked.

        Only the reason is logged: nothing Deezer said outlives the request.
        """
        if self._deezer is None or self._deezer_cooldown.cooling:
            return []
        asked.deezer += 1
        try:
            return self._deezer.isrcs(typed)
        except DeezerBusy as exc:
            self._deezer_cooldown.start()
            logger.warning("%s; searching MusicBrainz alone for a minute", exc)
        except DeezerError as exc:
            logger.warning("%s; searching MusicBrainz alone", exc)
        return []

    def _ask(self, lucene: str, asked: _Asked) -> tuple[Hit, ...]:
        asked.musicbrainz += 1
        return self._musicbrainz.search_recordings(lucene, limit=MUSICBRAINZ_HITS)


def _offer(ordered: Iterable[Hit], source: Source, lengthless: set[str]) -> list[Match]:
    """The first :data:`MATCHES` that can be downloaded, noting the ones that cannot."""
    offered: list[Match] = []
    for hit in ordered:
        if not downloadable(hit.recording):
            lengthless.add(hit.recording.mbid)
        elif len(offered) < MATCHES:
            offered.append(_match(hit.recording, source))
    return offered


def downloadable(recording: Recording) -> bool:
    """Whether ``acquire`` could search for it: it needs the recording's length."""
    return recording.length_ms is not None and recording.length_ms > 0


def duration(milliseconds: int) -> str:
    seconds = round(milliseconds / 1000)
    return f"{seconds // 60}:{seconds % 60:02d}"


def _match(recording: Recording, source: Source) -> Match:
    date = recording.first_release_date
    return Match(
        mbid=recording.mbid,
        title=recording.title,
        artists=recording.artists,
        duration_ms=recording.length_ms,
        first_release=recording.first_release,
        year=date[:4] if date else None,
        source=source,
    )
