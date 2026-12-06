"""An artist found in MusicBrainz by name, for the songs no recording speaks for (#230).

A song with no recording MBID -- a YouTube import, a pasted link, a Spotify row
MusicBrainz has no recording for -- has no lookup keyed by the recording to
give it genres. Its artist is known by name, though, so this pass searches
MusicBrainz for an artist whose name or alias is the song's first artist's,
and caches the one it finds with that artist's genres. :func:`genres.choose`
reads them as rung 5, from the cache alone.

**Which names.** The first credited artist of each song that has no recording
MBID and that rungs 1 to 4 give nothing, and no other artist of it.

**Which artist.** One search, :data:`ARTIST_SEARCH_LIMIT` deep. A candidate is
a hit whose name or one of whose aliases equals the name under
:func:`~deadwax.library.recordings.fold_name`. Exactly one is accepted; none is
cached as unmatched and not asked again for the negative lifetime. A name
several candidates share is settled by a title (#231): one search for
recordings credited to the name whose title is one of up to
:data:`TITLES_PER_NAME` of the library's titles by that artist, and the one
candidate credited on a recording of such a title is accepted. None, or more
than one, and the name is unmatched.

**The cost.** At most three requests a name -- the artist search, the title
search and the accepted artist's genres -- said before the first one is sent.
A name is an artist only for genres: nothing found here reaches a manifest.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from deadwax.library.recordings import credits, fold_name
from deadwax.resolve.cache import CacheError
from deadwax.resolve.genres import ArtistSongs, choose, duration
from deadwax.resolve.musicbrainz import ARTIST_SEARCH_LIMIT, MusicBrainzError

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence
    from pathlib import Path

    from deadwax.library.recordings import Credits
    from deadwax.resolve.cache import Cache
    from deadwax.resolve.musicbrainz import ArtistHit, MusicBrainzClient

#: The artist search, the title search settling a shared name, and the accepted
#: artist's genres when the search did not carry them.
REQUESTS_PER_NAME = 3

#: How many of the library's titles by an artist one title search names.
TITLES_PER_NAME = 3

#: How often the pass's client waits out a shed request, through the limiter.
#: Its transport retries nothing: a retry outside the limiter is a request the
#: cost line never counted, sent with no gap after the refusal it answers.
BUSY_RETRIES = 2

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Name:
    """A first artist to search for, as first credited, and the library's titles by it."""

    name: str
    #: Up to :data:`TITLES_PER_NAME`, in order of identity key, distinct under the fold.
    titles: tuple[str, ...] = ()


@dataclass(frozen=True)
class Accepted:
    """A name accepted, kept for the log to list."""

    name: str
    artist_mbid: str
    #: The library's title it was credited on, where several artists share the name.
    title: str | None = None


@dataclass(frozen=True)
class ByName:
    """What one pass over the names asked and what came of it."""

    asked: int = 0
    from_cache: int = 0
    #: Accepted on their one candidate.
    accepted: tuple[Accepted, ...] = ()
    #: Shared by several candidates and settled by a title (#231).
    settled: tuple[Accepted, ...] = ()
    #: No candidate, or several that no title told apart.
    unmatched: int = 0
    #: Set when MusicBrainz or the cache stopped the pass; what came before is kept.
    reason: str | None = None


@dataclass
class _Tally:
    accepted: list[Accepted] = field(default_factory=list[Accepted])
    settled: list[Accepted] = field(default_factory=list[Accepted])
    unmatched: int = 0


def names_in(paths: Sequence[Path], cache: Cache) -> dict[str, Name]:
    """Each folded first artist rung 5 would ask about, to its name and titles.

    Taken in order of identity key, so the name and titles sent are the same
    every run.

    :raises CacheError: the cache could not be read.
    """
    index = credits(paths)
    others = ArtistSongs(index)
    names: dict[str, Name] = {}
    for key in sorted(index.songs):
        song = index.songs[key]
        folded = fold_name(song.artists[0]) if song.artists else ""
        if folded in names:
            continue
        wanted = _wanted(index, others, cache, key)
        if wanted is not None:
            names[wanted[0]] = wanted[1]
    return names


def _wanted(index: Credits, others: ArtistSongs, cache: Cache, key: str) -> tuple[str, Name] | None:
    """The folded first artist of song ``key`` and its :class:`Name`, if rung 5 would ask."""
    song = index.songs.get(key)
    if song is None or song.recording_mbid is not None or not song.artists:
        return None
    folded = fold_name(song.artists[0])
    if not folded or choose(cache, None, song.isrc, others=others, key=key) is not None:
        return None
    return folded, Name(song.artists[0].strip(), _titles(index, folded))


def ask_one(
    paths: Sequence[Path], key: str, *, client: MusicBrainzClient, cache: Cache
) -> ByName | None:
    """For ``acquire --watch``: the pass for the first artist of the one landed song ``key``.

    ``None``, having asked nothing, where the pass would not ask either: the
    song is in no manifest, has a recording MBID, rungs 1 to 4 answer it, or
    the cache already answers its name.

    :raises MusicBrainzError: MusicBrainz could not be asked, or did not answer.
    :raises CacheError: the cache could not be read or written.
    """
    index = credits(paths)
    wanted = _wanted(index, ArtistSongs(index), cache, key)
    if wanted is None or _answered(cache, wanted[0]):
        return None
    tally = _Tally()
    _find(*wanted, client=client, cache=cache, tally=tally)
    return _result(1, 0, tally)


def _titles(index: Credits, folded: str) -> tuple[str, ...]:
    """Up to :data:`TITLES_PER_NAME` of the library's titles crediting ``folded``, by key."""
    titles: dict[str, str] = {}
    for key in sorted(index.by_artist.get(folded, ())):
        title = (index.songs[key].title or "").strip()
        if fold_name(title):
            titles.setdefault(fold_name(title), title)
        if len(titles) == TITLES_PER_NAME:
            break
    return tuple(titles.values())


def fetch(names: Mapping[str, Name], *, client: MusicBrainzClient, cache: Cache) -> ByName:
    """Search for every name not yet answered, saying first what it costs.

    Stops at the first refusal or failure, keeping what was cached before it:
    a second run asks only the names still unanswered.
    """
    try:
        pending = {folded: name for folded, name in names.items() if not _answered(cache, folded)}
    except CacheError as exc:
        return ByName(reason=str(exc))
    from_cache = len(names) - len(pending)
    most = len(pending) * REQUESTS_PER_NAME
    logger.info(
        "genres by artist name: %d name(s) to search for, %d already answered. That is "
        "at most %d request(s), about %s at one a second, for the songs no recording "
        "speaks for; a request MusicBrainz sheds is sent again at most %d time(s), each "
        "through the same limiter",
        len(pending),
        from_cache,
        most,
        duration(most),
        BUSY_RETRIES,
    )
    tally = _Tally()
    for asked, (folded, wanted) in enumerate(pending.items()):
        try:
            _find(folded, wanted, client=client, cache=cache, tally=tally)
        except (MusicBrainzError, CacheError) as exc:
            return _result(asked, from_cache, tally, reason=str(exc))
    return _result(len(pending), from_cache, tally)


def _answered(cache: Cache, folded: str) -> bool:
    return cache.artist_by_name(folded) is not None


def _find(
    folded: str, wanted: Name, *, client: MusicBrainzClient, cache: Cache, tally: _Tally
) -> None:
    candidates = matching(folded, client.search_artists(wanted.name, limit=ARTIST_SEARCH_LIMIT))
    if len(candidates) == 1:
        hit, title = candidates[0], None
    else:
        found = _settle(wanted, candidates, client=client) if candidates else None
        if found is None:
            cache.put_artist_unmatched(folded)
            tally.unmatched += 1
            return
        hit, title = found
    genres = hit.genres if hit.genres is not None else client.artist_genres(hit.mbid)
    cache.put_artist_name(folded, hit.mbid, genres)
    found_as = Accepted(wanted.name, hit.mbid, title)
    (tally.accepted if title is None else tally.settled).append(found_as)


def _settle(
    wanted: Name, candidates: Sequence[ArtistHit], *, client: MusicBrainzClient
) -> tuple[ArtistHit, str] | None:
    """The one candidate credited on a recording of one of the titles, and that title.

    ``None`` where no title search can be made, where no recording of the
    titles credits a candidate, or where several candidates are credited:
    a guess between two artists of one name is a wrong tag half the time.
    """
    if not wanted.titles:
        return None
    by_title = {fold_name(title): title for title in wanted.titles}
    by_mbid = {candidate.mbid: candidate for candidate in candidates}
    credited: dict[str, str] = {}
    for hit in client.search_titles(wanted.name, wanted.titles):
        title = by_title.get(fold_name(hit.recording.title or ""))
        if title is None:
            continue
        for mbid in hit.recording.artist_mbids:
            if mbid in by_mbid:
                credited.setdefault(mbid, title)
    if len(credited) != 1:
        return None
    ((mbid, title),) = credited.items()
    return by_mbid[mbid], title


def matching(folded: str, hits: Sequence[ArtistHit]) -> tuple[ArtistHit, ...]:
    """The distinct artists among ``hits`` whose name or an alias folds to ``folded``."""
    found: dict[str, ArtistHit] = {}
    for hit in hits:
        if folded in {fold_name(hit.name), *(fold_name(alias) for alias in hit.aliases)}:
            found.setdefault(hit.mbid, hit)
    return tuple(found.values())


def _result(asked: int, from_cache: int, tally: _Tally, *, reason: str | None = None) -> ByName:
    return ByName(
        asked=asked,
        from_cache=from_cache,
        accepted=tuple(tally.accepted),
        settled=tuple(tally.settled),
        unmatched=tally.unmatched,
        reason=reason,
    )
