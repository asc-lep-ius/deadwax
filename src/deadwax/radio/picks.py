"""The songs of a vibe's playlist, from three pools (#194, slices #248 to #250).

Worked out afresh on every run from what :mod:`deadwax.radio.vibes` found, the
live manifests and the library index, and stored nowhere.

*A candidate* is a song a live manifest names, which the library holds a file
for and ``banned.csv`` does not name, and which was not played in the day
ending at the newest play in the record -- #193's anchor, not the clock, so the
lists do not change with the hour they are worked out at.

*A song's score* for a vibe is the cosine similarity between the song's names,
each at its weight (:func:`deadwax.radio.vibes.weights`), and the vibe's
profile. A song with no name scores 0.

*The pools*, filled in this order, each up to its share of :data:`SHARES`:

- **familiar**: songs played in the vibe's sessions, ranked by the vibe's
  strength formula over that song's plays there;
- **same artists**: songs with no play in the whole record that share an artist
  of any credit with a song played in the vibe's sessions, ranked by score;
- **other artists**: songs with no play in the record that share no artist
  with those songs and score at least :data:`MIN_SCORE`, ranked by score.

Artists are compared after :func:`deadwax.library.recordings.fold_name`, and
every tie goes to the identity key that sorts first. There is no random choice.

No more than :data:`PER_ARTIST` familiar songs share a first artist, and no more
than that of the unplayed songs, the other two pools counted together; a song
passed over for its artist leaves its place to the next in its pool. A pool
that cannot fill its share passes the rest on in :data:`MAKE_UP`'s order, and a
playlist of fewer than :data:`MIN_SIZE` songs is not made (:func:`made`).

*The rotation.* A song given to any radio playlist in the last
:data:`REPEAT_DAYS` builds is left out, so a playlist changes from one build to
the next without any random choice. When the three pools, made up, still fall
short, those songs come back, oldest build first: a song given in two of those
builds belongs to the newer one. Within one build they come back in
:data:`MAKE_UP`'s order, each pool's best first, under the same artist cap.
The builds are an argument, oldest first; where they are kept is #195's.

*One playlist per song* (#251). The slots are filled in #193's order, and a
song given to an earlier slot of the same build, ``taken``, is not given again.

*The order* (:func:`ordered`). The three pools are dealt in turn, each in
proportion to the songs it gave, its best first; a song is then moved later
when it would follow one with the same first artist and another order avoids it.

Fork: which songs radio may play. Taken: only songs already in the library.
Rejected for now: songs the owner does not have. Source: owner, 2026-11-29 (#194).
"""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING

from deadwax.library.recordings import fold_name
from deadwax.radio.vibes import cosine, decay, in_last_day, profile

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
    from datetime import date

    from deadwax.radio.vibes import Names, Vibe
    from deadwax.sync.listening import Play


class Pool(StrEnum):
    """Where a pick came from; #196's log line counts them."""

    FAMILIAR = "familiar"
    SAME_ARTISTS = "same artists"
    OTHER_ARTISTS = "other artists"


#: How many songs each pool gives a playlist, in the order they are filled.
SHARES: Mapping[Pool, int] = {Pool.FAMILIAR: 15, Pool.SAME_ARTISTS: 10, Pool.OTHER_ARTISTS: 25}

#: The songs a vibe's playlist holds when every pool fills its share.
SIZE = sum(SHARES.values())

#: The least score at which a song by another artist is given.
MIN_SCORE = 0.2

#: The most familiar songs, and the most unplayed songs, sharing one first artist.
PER_ARTIST = 2

#: The pools that take up the places a pool could not fill, in the order they do.
MAKE_UP: tuple[Pool, ...] = (Pool.OTHER_ARTISTS, Pool.SAME_ARTISTS, Pool.FAMILIAR)

#: The fewest songs a playlist is made with; a vibe with fewer to give gets none.
MIN_SIZE = 20

#: How many of the newest builds a song given in is left out of the next.
REPEAT_DAYS = 3


@dataclass(frozen=True)
class Pick:
    """One song given to a playlist, and the pool that gave it."""

    key: str
    pool: Pool


@dataclass(frozen=True)
class Build:
    """One past build: its date and the songs it gave each playlist."""

    day: date
    #: Playlist → the identity keys it was given.
    given: Mapping[str, tuple[str, ...]]

    @property
    def keys(self) -> frozenset[str]:
        """Every song this build gave any playlist."""
        return frozenset(key for keys in self.given.values() for key in keys)


@dataclass(frozen=True)
class Catalogue:
    """What the picks of every vibe are made from, worked out once a run."""

    #: Identity key → every genre name the song has.
    names: Names
    #: Each name's weight over the songs ``names`` holds.
    weights: Mapping[str, float]
    #: Identity key → every artist the song credits, folded, in credit order.
    artists: Mapping[str, tuple[str, ...]]
    #: The songs that may be given at all.
    candidates: frozenset[str]
    #: Every song with a play in the record.
    played: frozenset[str]


def candidates(
    names: Names,
    library: Collection[str],
    banned: Collection[str],
    plays: Iterable[Play],
    newest: int,
) -> frozenset[str]:
    """The songs ``names`` holds with a file in ``library``, not banned, not just played."""
    just_played = {play.key for play in plays if in_last_day(play, newest)}
    return frozenset(
        key for key in names if key in library and key not in banned and key not in just_played
    )


def folded(artists: Mapping[str, Iterable[str]]) -> dict[str, tuple[str, ...]]:
    """Each song's artists of every credit, folded, first credit first.

    A name empty after folding names nobody, and a name credited twice counts once.
    """
    return {
        key: tuple(dict.fromkeys(name for name in map(fold_name, credited) if name))
        for key, credited in artists.items()
    }


def made(chosen: Collection[object]) -> bool:
    """Whether a playlist, or the rediscover list, of ``chosen`` is made at all."""
    return len(chosen) >= MIN_SIZE


def score(
    carried: Iterable[str], vibe_profile: Mapping[str, float], weights: Mapping[str, float]
) -> float:
    """How much a song carrying ``carried`` sounds like a vibe of ``vibe_profile``."""
    song = {name: weights.get(name, 0.0) for name in carried}
    return cosine(song, vibe_profile)


def recently_given(builds: Sequence[Build]) -> dict[str, int]:
    """Each song the last :data:`REPEAT_DAYS` of ``builds`` gave → its newest such build.

    Builds are counted from 0, the oldest of those kept; ``builds`` is oldest first.
    """
    age: dict[str, int] = {}
    for at, build in enumerate(builds[-REPEAT_DAYS:]):
        age.update(dict.fromkeys(build.keys, at))
    return age


def playlist(
    vibe: Vibe,
    catalogue: Catalogue,
    newest: int,
    builds: Sequence[Build],
    taken: Collection[str] = frozenset(),
) -> tuple[Pick, ...]:
    """A vibe's songs: each pool's best, up to its share and made up, familiar first.

    Songs ``builds`` gave lately come last, and only where the rest fall short;
    songs ``taken`` by an earlier slot of this build are never given.
    """
    vibe_profile = profile(vibe.heard, catalogue.names, catalogue.weights)
    familiarity: dict[str, float] = defaultdict(float)
    for play in vibe.heard:
        familiarity[play.key] += decay(play, newest)
    vibe_artists: set[str] = set()
    for key in familiarity:
        vibe_artists.update(catalogue.artists.get(key, ()))
    unplayed = catalogue.candidates - catalogue.played - set(taken)
    scored = {
        key: score(catalogue.names.get(key, frozenset()), vibe_profile, catalogue.weights)
        for key in unplayed
    }
    same = {key for key in unplayed if vibe_artists.intersection(catalogue.artists.get(key, ()))}
    pools = {
        Pool.FAMILIAR: _ranked(
            {
                key: value
                for key, value in familiarity.items()
                if key in catalogue.candidates and key not in taken
            }
        ),
        Pool.SAME_ARTISTS: _ranked({key: scored[key] for key in same}),
        Pool.OTHER_ARTISTS: _ranked(
            {key: value for key, value in scored.items() if key not in same and value >= MIN_SCORE}
        ),
    }
    age = recently_given(builds)
    fresh = {pool: [key for key in keys if key not in age] for pool, keys in pools.items()}
    returning = [
        {pool: [key for key in keys if age.get(key) == at] for pool, keys in pools.items()}
        for at in sorted(set(age.values()))
    ]
    return _filled(fresh, catalogue.artists, returning)


def _filled(
    ranked: Mapping[Pool, list[str]],
    artists: Mapping[str, tuple[str, ...]],
    returning: Iterable[Mapping[Pool, list[str]]],
) -> tuple[Pick, ...]:
    """Each pool's best up to its share, the shortfall made up, then ``returning`` in turn.

    All of it under the artist cap.
    """
    given: dict[Pool, list[str]] = {pool: [] for pool in SHARES}
    # Familiar songs count against their own cap; the two unplayed pools share one.
    by_first: dict[bool, Counter[str]] = {True: Counter(), False: Counter()}

    def take(pool: Pool, keys: Iterable[str], room: int) -> None:
        counted = by_first[pool is Pool.FAMILIAR]
        for key in keys:
            if room <= 0:
                return
            first = next(iter(artists.get(key, ())), None)
            if key in given[pool] or (first is not None and counted[first] >= PER_ARTIST):
                continue
            given[pool].append(key)
            room -= 1
            if first is not None:
                counted[first] += 1

    def room() -> int:
        return SIZE - sum(map(len, given.values()))

    for pool, share in SHARES.items():
        take(pool, ranked[pool], share)
    for pool in MAKE_UP:
        take(pool, ranked[pool], room())
    for build in returning:
        for pool in MAKE_UP:
            take(pool, build[pool], room())
    return tuple(Pick(key, pool) for pool, keys in given.items() for key in keys)


def ordered(chosen: Sequence[Pick], artists: Mapping[str, tuple[str, ...]]) -> tuple[Pick, ...]:
    """``chosen`` in playing order: the pools dealt in turn, then artists spread apart."""
    return spread(dealt(chosen), artists)


def dealt(chosen: Sequence[Pick]) -> tuple[Pick, ...]:
    """The pools dealt in turn, each in proportion to the songs it gave, each its best first.

    Each place goes to the pool furthest behind its proportion; a tie goes to the
    pool filled first.
    """
    by_pool: dict[Pool, list[Pick]] = {pool: [] for pool in SHARES}
    for pick in chosen:
        by_pool[pick.pool].append(pick)
    given = Counter[Pool]()
    order: list[Pick] = []
    for _ in chosen:
        pool = min(
            (pool for pool, held in by_pool.items() if given[pool] < len(held)),
            key=lambda pool: (given[pool] + 0.5) / len(by_pool[pool]),
        )
        order.append(by_pool[pool][given[pool]])
        given[pool] += 1
    return tuple(order)


def spread(songs: Sequence[Pick], artists: Mapping[str, tuple[str, ...]]) -> tuple[Pick, ...]:
    """``songs`` with each moved later when it would follow its own first artist.

    Each place takes the first song left whose first artist differs from the one
    before and leaves the rest still arrangeable so; where no song can, it takes
    the first song left that differs, and failing that the first song left.
    """

    def first(song: Pick) -> str | None:
        return next(iter(artists.get(song.key, ())), None)

    left = list(songs)
    order: list[Pick] = []
    while left:
        before = first(order[-1]) if order else None
        differ = [at for at, song in enumerate(left) if before is None or first(song) != before]
        fits = [
            at for at in differ if _arrangeable(left[:at] + left[at + 1 :], first(left[at]), first)
        ]
        at = fits[0] if fits else differ[0] if differ else 0
        order.append(left.pop(at))
    return tuple(order)


def _arrangeable(
    songs: Sequence[Pick], before: str | None, first: Callable[[Pick], str | None]
) -> bool:
    """Whether ``songs`` can follow a song by ``before`` with no first artist twice in a row.

    A song with no first artist follows anything.
    """
    counts = Counter(artist for artist in map(first, songs) if artist is not None)
    if not counts:
        return True
    artist, most = counts.most_common(1)[0]
    limit = (len(songs) + 1) // 2
    return most < limit or (most == limit and (len(songs) % 2 == 0 or artist != before))


def _ranked(values: Mapping[str, float]) -> list[str]:
    """Highest first; a tie goes to the key that sorts first."""
    return sorted(values, key=lambda key: (-values[key], key))
