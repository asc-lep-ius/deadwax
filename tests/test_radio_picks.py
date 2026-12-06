"""The songs of a vibe's playlist, from three pools (#248 to #250, slices of #194).

Every song, artist, play and genre name here is invented.
"""

from __future__ import annotations

import itertools
from collections import Counter
from dataclasses import dataclass, field
from datetime import date
from typing import TYPE_CHECKING

import pytest

from deadwax.radio import picks
from deadwax.radio.picks import (
    MIN_SCORE,
    MIN_SIZE,
    PER_ARTIST,
    REPEAT_DAYS,
    Build,
    Catalogue,
    Pick,
    Pool,
)
from deadwax.radio.vibes import Vibe, weights
from deadwax.sync.listening import DAY_SECONDS, Play

if TYPE_CHECKING:
    from collections.abc import Collection, Sequence

#: The newest play in every record here.
NEWEST = 1_900_000_000

#: Songs nobody plays, carrying a name nothing else does, so no name is on every song.
FILLER = {f"FILL{n:02d}": ("filler",) for n in range(40)}


@dataclass
class Shelf:
    """A small library: each song's names and artists, and who played what."""

    names: dict[str, tuple[str, ...]] = field(default_factory=lambda: dict(FILLER))
    artists: dict[str, tuple[str, ...]] = field(default_factory=dict[str, tuple[str, ...]])
    heard: list[Play] = field(default_factory=list[Play])
    elsewhere: list[Play] = field(default_factory=list[Play])
    missing: set[str] = field(default_factory=set[str])
    banned: set[str] = field(default_factory=set[str])

    def song(self, key: str, *names: str, by: tuple[str, ...] | None = None) -> str:
        self.names[key] = names
        self.artists[key] = by if by is not None else (f"Artist of {key}",)
        return key

    def play(self, key: str, *, days: float = 2) -> None:
        """A play of ``key`` in the vibe's sessions, so many days before the newest play."""
        self.heard.append(Play(NEWEST - int(days * DAY_SECONDS), key))

    def catalogue(self) -> Catalogue:
        names = {key: frozenset(held) for key, held in self.names.items()}
        plays = [*self.heard, *self.elsewhere, Play(NEWEST, "FILL00")]
        library = set(names) - self.missing
        return Catalogue(
            names=names,
            weights=weights(names),
            artists=picks.folded(self.artists),
            candidates=picks.candidates(names, library, self.banned, plays, NEWEST),
            played=frozenset(play.key for play in plays),
        )

    def vibe(self) -> Vibe:
        heard = tuple(sorted(self.heard))
        return Vibe("aaa", len(heard), 1, (("aaa", 1.0),), NEWEST, 0, 1.0, heard)

    def playlist(self, *builds: Build, taken: Collection[str] = ()) -> tuple[Pick, ...]:
        return picks.playlist(self.vibe(), self.catalogue(), NEWEST, builds, taken)


def pools(chosen: tuple[Pick, ...]) -> dict[Pool, list[str]]:
    found: dict[Pool, list[str]] = {pool: [] for pool in Pool}
    for pick in chosen:
        found[pick.pool].append(pick.key)
    return found


# --- Scenario: the three pools fill their shares -------------------------------


def test_the_three_pools_fill_their_shares_familiar_first() -> None:
    shelf = Shelf()
    for n in range(18):
        shelf.play(shelf.song(f"PLAY{n:02d}", "aaa", by=(f"Played {n}",)))
    for n in range(12):
        shelf.song(f"SAME{n:02d}", "aaa", by=(f"Played {n}",))
    for n in range(30):
        shelf.song(f"NEW{n:02d}", "aaa", by=(f"New {n}",))

    chosen = shelf.playlist()

    assert [len(pools(chosen)[pool]) for pool in Pool] == [15, 10, 25]
    assert [pick.pool for pick in chosen] == [
        *[Pool.FAMILIAR] * 15,
        *[Pool.SAME_ARTISTS] * 10,
        *[Pool.OTHER_ARTISTS] * 25,
    ]
    assert len(chosen) == picks.SIZE


def test_a_familiar_song_ranks_by_its_plays_newer_counting_more() -> None:
    shelf = Shelf()
    shelf.song("OLDOFTEN", "aaa")
    shelf.song("NEWONCE", "aaa")
    shelf.song("OLDONCE", "aaa")
    for _ in range(3):
        shelf.play("OLDOFTEN", days=20)
    shelf.play("NEWONCE", days=2)
    shelf.play("OLDONCE", days=20)

    assert pools(shelf.playlist())[Pool.FAMILIAR] == ["NEWONCE", "OLDOFTEN", "OLDONCE"]


def test_unplayed_songs_rank_by_score_ties_by_key() -> None:
    shelf = Shelf()
    shelf.play(shelf.song("PLAYED", "aaa", "bbb"))
    shelf.song("NEWB", "aaa", "bbb")
    shelf.song("NEWA", "aaa", "bbb")
    shelf.song("NEWHALF", "aaa", "ccc")

    assert pools(shelf.playlist())[Pool.OTHER_ARTISTS] == ["NEWA", "NEWB", "NEWHALF"]


# --- Scenario: other-artist picks are new and by other artists -----------------


def test_other_artist_picks_share_no_artist_have_no_play_and_score_enough() -> None:
    shelf = Shelf()
    shelf.play(shelf.song("PLAYED", "aaa", by=("Played One", "Guest")))
    shelf.song("GUESTS", "aaa", by=("Someone", "guest"))
    shelf.song("OLDPLAY", "aaa")
    shelf.elsewhere.append(Play(NEWEST - 80 * DAY_SECONDS, "OLDPLAY"))
    shelf.song("FAINT", "aaa", *(f"other {n}" for n in range(30)))
    shelf.song("NAMEOTHER")
    shelf.song("FRESH", "aaa")

    catalogue = shelf.catalogue()
    chosen = shelf.playlist()

    other = pools(chosen)[Pool.OTHER_ARTISTS]
    assert other == ["FRESH"]
    assert "GUESTS" in pools(chosen)[Pool.SAME_ARTISTS]
    vibe = shelf.vibe()
    faint = picks.score(catalogue.names["FAINT"], _profile(vibe, catalogue), catalogue.weights)
    assert 0 < faint < MIN_SCORE
    assert picks.score(frozenset(), _profile(vibe, catalogue), catalogue.weights) == 0


# --- Scenario: same-artist picks are unplayed songs of the vibe's artists ------


def test_a_second_credit_on_a_played_first_artist_is_a_same_artist_pick() -> None:
    shelf = Shelf()
    shelf.play(shelf.song("PLAYED", "aaa", by=("Héroïne",)))
    shelf.song("FEATURE", "aaa", by=("Somebody Else", "HÉROÏNE "))

    chosen = pools(shelf.playlist())

    assert chosen[Pool.SAME_ARTISTS] == ["FEATURE"]
    assert "FEATURE" not in chosen[Pool.OTHER_ARTISTS]


def test_a_same_artist_pick_needs_no_score() -> None:
    shelf = Shelf()
    shelf.play(shelf.song("PLAYED", "aaa", by=("Played",)))
    shelf.song("UNLIKE", "zzz", by=("Played",))

    assert pools(shelf.playlist())[Pool.SAME_ARTISTS] == ["UNLIKE"]


def test_a_song_played_outside_the_vibe_is_no_same_artist_pick() -> None:
    shelf = Shelf()
    shelf.play(shelf.song("PLAYED", "aaa", by=("Played",)))
    shelf.song("OLDPLAY", "aaa", by=("Played",))
    shelf.elsewhere.append(Play(NEWEST - 80 * DAY_SECONDS, "OLDPLAY"))

    assert shelf.playlist() == (Pick("PLAYED", Pool.FAMILIAR),)


# --- Scenario: a rarer shared name outranks a common one (#249) ---------------


def test_a_rarer_shared_name_outranks_a_common_one() -> None:
    shelf = Shelf()
    # One play carries both names, so the vibe's plays carry each as often.
    shelf.play(shelf.song("PLAYED", "common", "rare"))
    for n in range(6):
        shelf.song(f"ZCOMMON{n}", "common", "elsewhere")
    shelf.song("ACOMMON", "common")
    shelf.song("ZRARE", "rare")

    catalogue = shelf.catalogue()
    assert catalogue.weights["rare"] > catalogue.weights["common"]
    other = pools(shelf.playlist())[Pool.OTHER_ARTISTS]

    assert other[:2] == ["ZRARE", "ACOMMON"]


# --- Scenario: no more than two unplayed and two familiar songs by one first artist


def test_no_more_than_two_played_and_two_unplayed_songs_by_one_first_artist() -> None:
    shelf = Shelf()
    for n in range(5):
        shelf.play(shelf.song(f"BIGPLAY{n}", "aaa", by=("Big",)), days=2 + n)
    for n in range(9):
        shelf.song(f"BIGNEW{n}", "aaa", by=("Big",))
    for n in range(3):
        shelf.play(shelf.song(f"SMALLPLAY{n}", "aaa", by=(f"Small {n}",)), days=40)

    chosen = pools(shelf.playlist())

    assert chosen[Pool.FAMILIAR] == [
        *["BIGPLAY0", "BIGPLAY1"],
        *["SMALLPLAY0", "SMALLPLAY1", "SMALLPLAY2"],
    ]
    assert chosen[Pool.SAME_ARTISTS] == ["BIGNEW0", "BIGNEW1"]


def test_the_unplayed_cap_counts_both_unplayed_pools_by_first_artist_only() -> None:
    shelf = Shelf()
    shelf.play(shelf.song("PLAYED", "aaa", by=("Played",)))
    shelf.song("FEATA", "aaa", by=("Guest", "Played"))
    shelf.song("FEATB", "aaa", by=("guest", "Played"))
    shelf.song("GUESTSOLO", "aaa", by=("Guest",))
    shelf.song("BACKING", "aaa", by=("Someone", "Guest"))

    chosen = pools(shelf.playlist())

    assert chosen[Pool.SAME_ARTISTS] == ["FEATA", "FEATB"]
    assert chosen[Pool.OTHER_ARTISTS] == ["BACKING"]


def test_a_song_passed_over_for_its_artist_leaves_its_place_to_the_next() -> None:
    shelf = Shelf()
    shelf.play(shelf.song("PLAYED", "aaa", "bbb"))
    for n in range(PER_ARTIST + 3):
        shelf.song(f"CLUMP{n}", "aaa", "bbb", by=("Clump",))
    for n in range(60):
        shelf.song(f"OTHER{n:02d}", "aaa", "bbb", by=(f"Less {n}",))

    other = pools(shelf.playlist())[Pool.OTHER_ARTISTS]

    assert other[:PER_ARTIST] == ["CLUMP0", "CLUMP1"]
    assert len(other) == picks.SIZE - 1
    assert not {f"CLUMP{n}" for n in range(PER_ARTIST, PER_ARTIST + 3)} & set(other)


# --- Scenario: a short pool is made up by the others (#249) --------------------


def _deep_shelf(familiar: int, same: int, other: int) -> Shelf:
    shelf = Shelf()
    for n in range(familiar):
        shelf.play(shelf.song(f"PLAY{n:02d}", "aaa", by=(f"Played {n}",)))
    for n in range(same):
        # Each by an artist of its own, featuring one of the played artists.
        shelf.song(f"SAME{n:02d}", "aaa", by=(f"Same {n}", f"Played {n % familiar}"))
    for n in range(other):
        shelf.song(f"NEW{n:02d}", "aaa", by=(f"New {n}",))
    return shelf


def test_a_short_same_artist_pool_is_made_up_by_other_artists() -> None:
    chosen = pools(_deep_shelf(familiar=15, same=4, other=60).playlist())

    assert [len(chosen[pool]) for pool in Pool] == [15, 4, 31]


def test_the_shortfall_goes_to_other_artists_then_same_artists_then_familiar() -> None:
    short_familiar = pools(_deep_shelf(familiar=5, same=30, other=60).playlist())
    short_other = pools(_deep_shelf(familiar=30, same=30, other=3).playlist())
    short_unplayed = pools(_deep_shelf(familiar=40, same=3, other=3).playlist())

    assert [len(short_familiar[pool]) for pool in Pool] == [5, 10, 35]
    assert [len(short_other[pool]) for pool in Pool] == [17, 30, 3]
    assert [len(short_unplayed[pool]) for pool in Pool] == [40, 3, 3]


# --- Scenario: a playlist too short is not made (#249) -------------------------


def test_a_playlist_of_fewer_than_the_least_songs_is_not_made() -> None:
    short = _deep_shelf(familiar=12, same=0, other=0).playlist()
    enough = _deep_shelf(familiar=MIN_SIZE, same=0, other=0).playlist()

    assert len(short) == 12
    assert not picks.made(short)
    assert len(enough) == MIN_SIZE
    assert picks.made(enough)


# --- Candidates ----------------------------------------------------------------


@pytest.mark.parametrize("left_out", ["banned", "missing"])
def test_a_banned_song_or_one_with_no_file_is_never_picked(left_out: str) -> None:
    shelf = Shelf()
    shelf.play(shelf.song("PLAYED", "aaa"))
    shelf.play(shelf.song("GONE", "aaa"))
    shelf.song("BEST", "aaa")
    shelf.song("SAMEBEST", "aaa", by=("Artist of PLAYED",))
    getattr(shelf, left_out).update({"GONE", "BEST", "SAMEBEST"})

    assert shelf.playlist() == (Pick("PLAYED", Pool.FAMILIAR),)


def test_a_song_played_in_the_last_day_is_left_out() -> None:
    shelf = Shelf()
    shelf.play(shelf.song("JUST", "aaa"), days=0.125)
    shelf.play(shelf.song("DAYAGO", "aaa"), days=1)

    assert shelf.playlist() == (Pick("DAYAGO", Pool.FAMILIAR),)


# --- Scenario: yesterday's songs make room for others (#250) ------------------


def _build(day: int, *keys: str) -> Build:
    return Build(date(2026, 12, day), {"radio-aaa": keys})


def test_a_song_given_in_one_of_the_last_three_builds_is_not_given_again() -> None:
    shelf = _deep_shelf(familiar=20, same=15, other=40)
    before = shelf.playlist()
    given = [before[0].key, before[15].key, before[25].key]

    after = shelf.playlist(_build(1, given[0]), _build(2, given[1]), _build(3, given[2]))

    assert len(after) == picks.SIZE
    assert not set(given) & {pick.key for pick in after}


def test_a_build_older_than_the_last_three_leaves_nothing_out() -> None:
    shelf = _deep_shelf(familiar=20, same=15, other=40)
    before = shelf.playlist()
    builds = [_build(1, *(pick.key for pick in before))]
    builds.extend(_build(2 + n) for n in range(REPEAT_DAYS))

    assert shelf.playlist(*builds) == before


def test_any_playlist_of_a_build_counts() -> None:
    shelf = _deep_shelf(familiar=20, same=15, other=40)
    first = shelf.playlist()[0].key

    elsewhere = Build(date(2026, 12, 1), {"radio-bbb": (first,), "radio-rediscover": ()})

    assert first not in {pick.key for pick in shelf.playlist(elsewhere)}


# --- Scenario: recent songs come back only when the pool runs dry (#250) -------


def test_recent_songs_come_back_oldest_build_first_once_the_rest_are_given() -> None:
    shelf = _deep_shelf(familiar=1, same=0, other=59)
    keys = [f"NEW{n:02d}" for n in range(59)]
    # 30 candidates outside the builds, PLAY00 among them; the newest build holds the
    # best-ranked of the rest, the oldest the worst.
    newest, middle, oldest = keys[29:39], keys[39:49], keys[49:59]

    chosen = pools(shelf.playlist(_build(1, *oldest), _build(2, *middle), _build(3, *newest)))

    assert chosen[Pool.FAMILIAR] == ["PLAY00"]
    assert chosen[Pool.OTHER_ARTISTS] == [*keys[:29], *oldest, *middle]


def test_a_song_in_two_recent_builds_comes_back_with_the_newer() -> None:
    shelf = _deep_shelf(familiar=1, same=0, other=24)
    keys = [f"NEW{n:02d}" for n in range(24)]

    builds = (_build(1, keys[0], keys[1]), _build(2, keys[0]), _build(3))
    chosen = pools(shelf.playlist(*builds))

    assert chosen[Pool.OTHER_ARTISTS] == [*keys[2:], keys[1], keys[0]]


def test_a_returning_song_keeps_its_pool_and_the_artist_cap() -> None:
    shelf = _deep_shelf(familiar=3, same=0, other=20)
    for key in ("BIG1", "BIG2", "BIG3"):
        shelf.song(key, "aaa", by=("Big",))

    chosen = pools(shelf.playlist(_build(1, "PLAY00", "BIG1", "BIG2", "BIG3")))

    assert chosen[Pool.FAMILIAR] == ["PLAY01", "PLAY02", "PLAY00"]
    assert chosen[Pool.OTHER_ARTISTS][-2:] == ["BIG1", "BIG2"]
    assert "BIG3" not in chosen[Pool.OTHER_ARTISTS]


# --- Scenario: a song is given to one playlist only (#251) ---------------------


def test_a_song_an_earlier_slot_gave_is_not_given_again_from_any_pool() -> None:
    shelf = _deep_shelf(familiar=20, same=15, other=40)
    before = shelf.playlist()
    taken = {before[0].key, before[15].key, before[25].key}

    after = shelf.playlist(taken=taken)

    assert len(after) == picks.SIZE
    assert not taken & {pick.key for pick in after}


def test_a_song_an_earlier_slot_gave_does_not_come_back_with_the_recent_builds() -> None:
    shelf = _deep_shelf(familiar=1, same=0, other=24)

    chosen = shelf.playlist(_build(1, "NEW00", "NEW01"), taken={"NEW00"})

    assert [pick.key for pick in chosen][-1] == "NEW01"
    assert "NEW00" not in {pick.key for pick in chosen}


# --- Scenario: neighbours do not share an artist where that can be avoided (#251)


def _picks(*spec: tuple[Pool, int]) -> list[Pick]:
    return [Pick(f"{pool.name}{n:02d}", pool) for pool, count in spec for n in range(count)]


def test_the_pools_are_dealt_in_turn_in_the_proportion_of_their_shares() -> None:
    chosen = _picks((Pool.FAMILIAR, 15), (Pool.SAME_ARTISTS, 10), (Pool.OTHER_ARTISTS, 25))

    dealt = picks.dealt(chosen)

    assert sorted(dealt, key=chosen.index) == chosen
    # Every ten places hold three familiar songs, two by the same artists, five by others.
    for start in range(0, picks.SIZE, 10):
        window = Counter(pick.pool for pick in dealt[start : start + 10])
        assert window == {Pool.FAMILIAR: 3, Pool.SAME_ARTISTS: 2, Pool.OTHER_ARTISTS: 5}
    # Each pool keeps its best first.
    for pool in Pool:
        assert [p.key for p in dealt if p.pool is pool] == [p.key for p in chosen if p.pool is pool]


def test_a_made_up_pool_is_dealt_in_proportion_to_what_it_gave() -> None:
    chosen = _picks((Pool.FAMILIAR, 15), (Pool.OTHER_ARTISTS, 35))

    dealt = picks.dealt(chosen)

    assert len(dealt) == 50
    assert not any(a.pool is b.pool is Pool.FAMILIAR for a, b in itertools.pairwise(dealt))


def test_two_songs_by_one_first_artist_are_never_neighbours() -> None:
    chosen = _picks((Pool.FAMILIAR, 15), (Pool.SAME_ARTISTS, 10), (Pool.OTHER_ARTISTS, 25))
    artists = {pick.key: (f"artist {pick.key}",) for pick in chosen}
    # Dealt, these two would sit side by side: the first familiar and same-artist songs.
    artists["FAMILIAR00"] = artists["SAME_ARTISTS00"] = ("one",)
    assert _neighbours(picks.dealt(chosen), artists, "one")

    ordered = picks.ordered(chosen, artists)

    assert sorted(ordered, key=chosen.index) == chosen
    assert not _neighbours(ordered, artists, "one")


def test_only_the_song_that_would_follow_its_artist_is_moved() -> None:
    chosen = [Pick(key, Pool.OTHER_ARTISTS) for key in ("A1", "A2", "B1", "C1")]
    artists = {"A1": ("a",), "A2": ("a",), "B1": ("b",), "C1": ("c",)}

    assert [pick.key for pick in picks.spread(chosen, artists)] == ["A1", "B1", "A2", "C1"]


def test_an_order_that_cannot_avoid_neighbours_keeps_them_apart_where_it_can() -> None:
    chosen = [Pick(key, Pool.OTHER_ARTISTS) for key in ("A1", "A2", "A3", "B1")]
    artists = {"A1": ("a",), "A2": ("a",), "A3": ("a",), "B1": ("b",)}

    assert [pick.key for pick in picks.spread(chosen, artists)] == ["A1", "B1", "A2", "A3"]


def test_spreading_looks_ahead_so_the_last_songs_are_not_left_together() -> None:
    # Greedily, C1 would follow B1 and leave A2 and A3 to end side by side.
    chosen = [Pick(key, Pool.OTHER_ARTISTS) for key in ("A1", "B1", "C1", "A2", "A3")]
    artists = {key: (key[0].lower(),) for key in ("A1", "B1", "C1", "A2", "A3")}

    ordered = picks.spread(chosen, artists)

    assert [pick.key for pick in ordered] == ["A1", "B1", "A2", "C1", "A3"]


def _neighbours(chosen: Sequence[Pick], artists: dict[str, tuple[str, ...]], artist: str) -> bool:
    return any(
        artists[a.key][0] == artists[b.key][0] == artist for a, b in itertools.pairwise(chosen)
    )


def _profile(vibe: Vibe, catalogue: Catalogue) -> dict[str, float]:
    from deadwax.radio.vibes import profile

    return profile(vibe.heard, catalogue.names, catalogue.weights)
