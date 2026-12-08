"""A song's genres: read from the kept exports or fetched once from MusicBrainz,
chosen at tagging time (#26, #222).

Two halves, deliberately apart. :func:`fetch` is the slow one -- one request a
second through the same client, limiter and ``cache/mb.sqlite`` as the MBID
lookups -- and caches the raw answer: every genre listed, with its votes, for
the recording and for each artist it credits. :func:`choose` is the fast one,
reading only the cache, and is where the thresholds live. Keeping the rule out
of the cache is what lets the rule change without another pass at the rate of
one request a second.

**The rule.** A song's genres come from the first of eight rungs that yields a
name, and rungs are never mixed:

1. the names a kept Spotify export lists for the song's ISRC, in the export's
   order -- read from files by :func:`read_exports`, never asked of anyone, so
   they answer even where MusicBrainz never was;
2. the recording's own genres with at least :data:`MIN_VOTES` votes;
3. its credited artists' with at least :data:`MIN_VOTES`;
4. the names carried by rungs 1 to 3 on the other songs in the manifests of
   the first of its artists, in credit order, who has any, the artist credited
   in any position and each song counted once (#227, #228) -- see
   :class:`ArtistSongs`;
5. for a song with no recording MBID alone, the genres with at least
   :data:`MIN_VOTES` votes of the MusicBrainz artist found by its first credited
   artist's name (#230) -- searched for by :mod:`deadwax.resolve.by_name`;
6. the recording's with fewer;
7. its credited artists' with fewer (#225);
8. the artist found by its first artist's name, with fewer (#231).

Recording-level genres are sparse, and an artist's are the next most specific
answer; a single vote is one person's opinion, so it is taken only where no
rung with more stands behind the song. A release group is never consulted: the
first one a recording turns up in can be a compilation. Within a MusicBrainz
rung names are ordered as :func:`select` orders them, most votes first and ties
broken by name, so the same cache always yields the same tags, and at most
:data:`MAX_GENRES` of them.
"""

from __future__ import annotations

import logging
from collections import Counter
from dataclasses import dataclass, field
from enum import StrEnum
from typing import TYPE_CHECKING

from deadwax.library.recordings import Credits, credits, fold_name
from deadwax.resolve.cache import CacheError
from deadwax.resolve.musicbrainz import MBID_PATTERN, MusicBrainzError
from deadwax.snapshot import exportify, manifest
from deadwax.snapshot.manifest import ManifestError

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence
    from pathlib import Path

    from deadwax.resolve.cache import Cache, CachedGenres
    from deadwax.resolve.musicbrainz import Genre, MusicBrainzClient

#: Below this a genre is one person's opinion, which is noise rather than a
#: classification worth browsing by.
MIN_VOTES = 2

#: Enough to place a track; more and a genre list turns into a tag cloud.
MAX_GENRES = 3

logger = logging.getLogger(__name__)


class Source(StrEnum):
    """Which rung a song's chosen genres come from, in the order they are walked."""

    #: A kept Spotify export lists names for the song's ISRC.
    EXPORT = "spotify-export"
    #: The recording's own genres with at least :data:`MIN_VOTES` votes.
    RECORDING = "recording"
    #: The recording has none with that many, so its credited artists' are used.
    ARTIST = "artist"
    #: Nothing above answers: the names most of its artist's other songs carry.
    ARTIST_SONGS = "artist-songs"
    #: No recording MBID and nothing above: the artist of its first artist's name.
    ARTIST_BY_NAME = "artist-by-name"
    #: No genre anywhere has that many votes: the recording's with fewer.
    RECORDING_FEW_VOTES = "recording-few-votes"
    #: The recording lists none at all: its credited artists' with fewer.
    ARTIST_FEW_VOTES = "artist-few-votes"
    #: Nothing else at all: the artist of its first artist's name, with fewer.
    ARTIST_BY_NAME_FEW_VOTES = "artist-by-name-few-votes"

    @property
    def from_artist(self) -> bool:
        """Whether the names are the credited artists' rather than the recording's."""
        return self in (
            Source.ARTIST,
            Source.ARTIST_SONGS,
            Source.ARTIST_BY_NAME,
            Source.ARTIST_FEW_VOTES,
            Source.ARTIST_BY_NAME_FEW_VOTES,
        )


@dataclass(frozen=True)
class Choice:
    """The genres to write for one song.

    Empty when the recording and its artists list no genre at all; the source is
    then the last rung walked, which came up empty like the rest.
    """

    source: Source
    names: tuple[str, ...]


def select(genres: Iterable[Genre]) -> tuple[str, ...]:
    """The genres with at least :data:`MIN_VOTES` votes, best first.

    A name listed more than once -- the same genre on two credited artists --
    counts at its highest vote, never the sum: two artists with one vote each
    are still two single opinions.
    """
    return _ranked(genres, enough=True)


def select_few(genres: Iterable[Genre]) -> tuple[str, ...]:
    """The genres with fewer than :data:`MIN_VOTES` votes, ordered as :func:`select` orders."""
    return _ranked(genres, enough=False)


def _ranked(genres: Iterable[Genre], *, enough: bool) -> tuple[str, ...]:
    best: dict[str, int] = {}
    for genre in genres:
        best[genre.name] = max(genre.votes, best.get(genre.name, 0))
    ranked = sorted(
        (name for name, votes in best.items() if (votes >= MIN_VOTES) is enough),
        key=lambda name: (-best[name], name),
    )
    return tuple(ranked[:MAX_GENRES])


def choose(
    cache: Cache,
    recording_mbid: str | None,
    isrc: str | None = None,
    *,
    others: ArtistSongs | None = None,
    key: str | None = None,
) -> Choice | None:
    """The genres for a song from the cache alone, or ``None`` if never fetched.

    Either identity may be missing. ``None`` means no export lists the ISRC,
    and either MusicBrainz was never asked about the recording, or there is no
    recording and neither its artist's other songs nor the artist found by its
    first artist's name supply anything. Both are asked only given ``others``
    and the song's identity ``key``; the other songs never for a recording not
    yet fetched, and the name never for a song with a recording at all.

    :raises CacheError: the cache could not be read.
    """
    cached = cache.recording_genres(recording_mbid.lower()) if recording_mbid else None
    keyed = _keyed(cache, isrc, cached)
    if keyed is not None:
        return keyed
    # A recording not fetched yet may have an answer of its own, and a file
    # tagged meanwhile is never rewritten: it waits for the fetch rather than
    # taking its artist's songs' names over the recording's.
    if others is not None and key is not None and (recording_mbid is None or cached is not None):
        names = others.names(cache, key)
        if names:
            return Choice(Source.ARTIST_SONGS, names)
    # A recording names its own artists, so a search by name could only find
    # them again or find somebody else: the name speaks for a song with none.
    named: tuple[Genre, ...] = ()
    if recording_mbid is None and others is not None and key is not None:
        named = _by_name(cache, others.first_artist(key))
        names = select(named)
        if names:
            return Choice(Source.ARTIST_BY_NAME, names)
    rungs: list[tuple[Source, tuple[str, ...]]] = []
    if cached is not None:
        rungs.append((Source.RECORDING_FEW_VOTES, select_few(cached.genres)))
        rungs.append((Source.ARTIST_FEW_VOTES, select_few(_credited(cache, cached))))
    rungs.append((Source.ARTIST_BY_NAME_FEW_VOTES, select_few(named)))
    for source, names in rungs:
        if names:
            return Choice(source, names)
    return None if cached is None else Choice(Source.ARTIST_FEW_VOTES, ())


def every_name(
    cache: Cache,
    recording_mbid: str | None,
    isrc: str | None,
    *,
    others: ArtistSongs | None = None,
    key: str | None = None,
) -> frozenset[str]:
    """Every genre name a song's own sources give it, for comparing songs (#193).

    Not :func:`choose`, which picks a few names from one rung for a file tag:
    this is the union, uncapped and at any vote count, of the kept export's
    names for the ISRC and the recording's MusicBrainz names -- or, where the
    recording lists none, its credited artists'. Only where all of that is
    empty does the artist stand in (#244), given ``others`` and the song's
    identity ``key``: what rung 4 yields from its artist's other songs, as
    :func:`choose` asks it, and failing that every name the artist found by its
    first artist's name carries, for a song with no recording MBID alone.
    Names are compared trimmed and lowercased as the export stores them, and
    folded no further, so "aaa-bbb" and "aaa bbb" stay two. Empty where no
    source names anything.

    :raises CacheError: the cache could not be read.
    """
    found = list(cache.export_genres(isrc)) if isrc else []
    cached = cache.recording_genres(recording_mbid.lower()) if recording_mbid else None
    if cached is not None:
        listed = cached.genres or _credited(cache, cached)
        found.extend(genre.name for genre in listed)
    own = _compared(found)
    if own or others is None or key is None:
        return own
    if recording_mbid is None or cached is not None:
        borrowed = _compared(others.names(cache, key))
        if borrowed:
            return borrowed
    if recording_mbid is not None:
        return frozenset()
    return _compared(genre.name for genre in _by_name(cache, others.first_artist(key)))


def _compared(names: Iterable[str]) -> frozenset[str]:
    """``names`` trimmed and lowercased, as the export stores them, the empty ones left out."""
    return frozenset(name for raw in names if (name := raw.strip().lower()))


def _keyed(cache: Cache, isrc: str | None, cached: CachedGenres | None) -> Choice | None:
    """Rungs 1 to 3: what the song's own ISRC and recording answer with enough votes."""
    if isrc:
        listed = cache.export_genres(isrc)
        if listed:
            return Choice(Source.EXPORT, listed[:MAX_GENRES])
    if cached is None:
        return None
    rungs = (
        (Source.RECORDING, select(cached.genres)),
        (Source.ARTIST, select(_credited(cache, cached))),
    )
    for source, names in rungs:
        if names:
            return Choice(source, names)
    return None


def _by_name(cache: Cache, folded: str | None) -> tuple[Genre, ...]:
    """Every genre of the artist found by ``folded``, for rungs 5 and 8 to select from."""
    if not folded:
        return ()
    found = cache.artist_by_name(folded)
    if found is None or found.artist_mbid is None:
        return ()
    return cache.artist_genres(found.artist_mbid)


def _credited(cache: Cache, cached: CachedGenres) -> tuple[Genre, ...]:
    return tuple(genre for artist in cached.artists for genre in cache.artist_genres(artist))


class ArtistSongs:
    """Rung 4: a song's artist's other songs in the manifests, and the names they carry.

    Derived from the :class:`~deadwax.library.recordings.Credits` index and the
    cache each time, and stored nowhere. A song's evidence is what rungs 1 to 3
    give it, never this rung, so an inherited genre is never passed on. Each
    song's evidence is worked out once per instance: build one per run, over
    one cache.
    """

    def __init__(self, index: Credits) -> None:
        self._index = index
        self._carried: dict[str, tuple[str, ...]] = {}

    def names(self, cache: Cache, key: str) -> tuple[str, ...]:
        """The names the first credited artist with evidence has on other songs, best first.

        The song's artists are walked in the order its row credits them, and the
        first one credited, in any position, on another song with genres from
        rungs 1 to 3 answers (#228). Each distinct song counts once whatever
        number of manifests list it, and a song never counts for itself. Ties go
        to the name that sorts first, and at most :data:`MAX_GENRES` are given.
        Empty where the song is not in the index, or none of its artists is on
        another song with genres.

        :raises CacheError: the cache could not be read.
        """
        song = self._index.songs.get(key)
        if song is None:
            return ()
        for artist in song.artists:
            names = self._artist(cache, fold_name(artist), key)
            if names:
                return names
        return ()

    def first_artist(self, key: str) -> str | None:
        """The song's first credited artist, folded; ``None`` if it is not indexed or has none."""
        song = self._index.songs.get(key)
        if song is None or not song.artists:
            return None
        return fold_name(song.artists[0]) or None

    def _artist(self, cache: Cache, artist: str, key: str) -> tuple[str, ...]:
        counts: Counter[str] = Counter()
        for other in self._index.by_artist.get(artist, ()):
            if other != key:
                counts.update(self._carries(cache, other))
        ranked = sorted(counts, key=lambda name: (-counts[name], name))
        return tuple(ranked[:MAX_GENRES])

    def _carries(self, cache: Cache, key: str) -> tuple[str, ...]:
        carried = self._carried.get(key)
        if carried is None:
            song = self._index.songs[key]
            mbid = song.recording_mbid
            choice = _keyed(cache, song.isrc, cache.recording_genres(mbid) if mbid else None)
            carried = () if choice is None else tuple(dict.fromkeys(choice.names))
            self._carried[key] = carried
        return carried


#: :data:`MIN_VOTES` and :data:`MAX_GENRES` as the old rule had them, pinned
#: so a change to today's thresholds never moves what the old rule yields.
_OLD_RULE_MIN_VOTES = 2
_OLD_RULE_MAX_GENRES = 3


def choose_old_rule(cache: Cache, recording_mbid: str) -> Choice | None:
    """The genres for a recording from the cache alone, or ``None`` if never fetched.

    **The old rule**, :func:`choose` as it stood at 366aa69, before #179's
    slices changed it, copied verbatim with its own :func:`_select_old_rule`.
    For one check alone (#240): whether a genre tag on a file with no
    ``deadwax_genres`` is one deadwax wrote before that field existed. Never
    used to choose what to write.
    """
    cached = cache.recording_genres(recording_mbid.lower())
    if cached is None:
        return None
    if cached.genres:
        return Choice(Source.RECORDING, _select_old_rule(cached.genres))
    credited = (genre for artist in cached.artists for genre in cache.artist_genres(artist))
    return Choice(Source.ARTIST, _select_old_rule(credited))


def _select_old_rule(genres: Iterable[Genre]) -> tuple[str, ...]:
    """:func:`select` as it stood at 366aa69, for :func:`choose_old_rule` alone."""
    best: dict[str, int] = {}
    for genre in genres:
        best[genre.name] = max(genre.votes, best.get(genre.name, 0))
    ranked = sorted(
        (name for name, votes in best.items() if votes >= _OLD_RULE_MIN_VOTES),
        key=lambda name: (-best[name], name),
    )
    return tuple(ranked[:_OLD_RULE_MAX_GENRES])


def read_exports(path: Path, cache: Cache) -> int:
    """Keep the names the exports in ``path`` list per ISRC. Returns how many ISRCs.

    Where two exports list the same ISRC, the longer list wins, and of two as
    long the one whose names joined sort first, so the answer never depends on
    the order the files were read in.

    :raises CacheError: the names could not be written.
    """
    found: dict[str, tuple[str, ...]] = {}
    for isrc, names in exportify.read_genres(path):
        held = found.get(isrc)
        if held is None or _better(names, held):
            found[isrc] = names
    cache.put_export_genres(found)
    return len(found)


def _better(names: tuple[str, ...], held: tuple[str, ...]) -> bool:
    if len(names) != len(held):
        return len(names) > len(held)
    return ",".join(names) < ",".join(held)


@dataclass(frozen=True)
class Coverage:
    """How many distinct songs each rung supplies, how many get nothing, and the
    names chosen for each song that gets some."""

    supplied: Counter[Source] = field(default_factory=Counter[Source])
    nothing: int = 0
    chosen: tuple[tuple[str, ...], ...] = ()

    @property
    def songs(self) -> int:
        return self.nothing + sum(self.supplied.values())


def coverage(paths: Sequence[Path], cache: Cache) -> Coverage:
    """Which rung answers for each distinct song the readable manifests hold.

    A song is one identity key. Where two rows share one, a row naming a
    recording MBID speaks for it over one that does not. A song nothing was
    fetched for, or whose rungs are all empty, gets nothing.

    :raises CacheError: the cache could not be read.
    """
    index = credits(paths)
    others = ArtistSongs(index)
    supplied: Counter[Source] = Counter()
    nothing = 0
    chosen: list[tuple[str, ...]] = []
    for key, song in index.songs.items():
        choice = choose(cache, song.recording_mbid, song.isrc, others=others, key=key)
        if choice is None or not choice.names:
            nothing += 1
        else:
            supplied[choice.source] += 1
            chosen.append(choice.names)
    return Coverage(supplied, nothing, tuple(chosen))


@dataclass(frozen=True)
class Fetched:
    """What one genre pass asked for and what it already knew."""

    fetched: int = 0
    from_cache: int = 0
    #: Set when MusicBrainz or the cache stopped the pass; what came before is kept.
    reason: str | None = None


def recordings_in(paths: Sequence[Path]) -> tuple[str, ...]:
    """Every distinct recording MBID the readable manifests name, in order.

    An unreadable manifest is skipped here: the MBID pass before this one has
    already reported it, and its recordings cannot be named without reading it.
    """
    seen: dict[str, None] = {}
    for path in paths:
        try:
            tracks = manifest.read(path).tracks
        except ManifestError:
            continue
        for track in tracks:
            mbid = (track.musicbrainz_recording_id or "").strip().lower()
            if MBID_PATTERN.fullmatch(mbid):
                seen.setdefault(mbid)
    return tuple(seen)


def fetch(recordings: Sequence[str], *, client: MusicBrainzClient, cache: Cache) -> Fetched:
    """Fetch the genres of every recording not yet cached, saying first what it costs."""
    try:
        pending = [mbid for mbid in recordings if cache.recording_genres(mbid) is None]
    except CacheError as exc:
        return Fetched(reason=str(exc))
    from_cache = len(recordings) - len(pending)
    logger.info(
        "genres: %d recording(s) to fetch, %d already cached. That is %d request(s), "
        "about %s at one a second; each answer carries the credited artists' genres "
        "too, so the artist fallback costs no request of its own",
        len(pending),
        from_cache,
        len(pending),
        duration(len(pending)),
    )
    for done, mbid in enumerate(pending):
        try:
            cache.put_genres(mbid, client.recording_genres(mbid))
        except (MusicBrainzError, CacheError) as exc:
            return Fetched(fetched=done, from_cache=from_cache, reason=str(exc))
    return Fetched(fetched=len(pending), from_cache=from_cache)


def fetch_one(recording_mbid: str, *, client: MusicBrainzClient, cache: Cache) -> bool:
    """Fetch one recording's genres unless the cache has them, as :func:`fetch` does.

    For ``acquire --watch``, which finishes one landed song at a time (#75).
    Returns whether MusicBrainz was asked.

    :raises MusicBrainzError: MusicBrainz could not be asked, or did not answer.
    :raises CacheError: the cache could not be read or written.
    """
    mbid = recording_mbid.strip().lower()
    if cache.recording_genres(mbid) is not None:
        return False
    cache.put_genres(mbid, client.recording_genres(mbid))
    return True


def duration(requests: int) -> str:
    minutes, seconds = divmod(requests, 60)
    return f"{minutes} min {seconds} s" if minutes else f"{seconds} s"
