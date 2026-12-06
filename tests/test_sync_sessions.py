"""Sessions, and the playlist each was played from: pure functions over plays and sets.

Identities here are made up — ``chill-07``, ``liked-1999`` — since nothing but
membership matters to the attribution.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from deadwax.sync.listening import Play
from deadwax.sync.sessions import (
    GAP_SECONDS,
    RECENT_SECONDS,
    Playlists,
    Session,
    attribute,
    ranks,
    split,
)

MINUTE = 60
HOUR = 60 * MINUTE
DAY = 24 * HOUR
EVENING = int(datetime(2026, 10, 7, 20, 0, tzinfo=UTC).timestamp())

CHILL = [f"chill-{n:02d}" for n in range(40)]
#: Every chill song, and 1,960 more: the superset that must not win by holding them.
LIKED = CHILL + [f"liked-{n:04d}" for n in range(1960)]


def at(minutes: float, key: str = "x") -> Play:
    return Play(EVENING + int(minutes * MINUTE), key)


def played(keys: list[str], *, every: float = 5, start: float = 0) -> list[Play]:
    return [at(start + index * every, key) for index, key in enumerate(keys)]


# --- Scenario: a session is credited to the playlist played from ----------------------


def test_twelve_songs_from_chill_are_credited_to_chill_not_liked_songs() -> None:
    playlists = Playlists({"chill": CHILL, "liked-songs": LIKED})

    (session,) = attribute(played(CHILL[:12]), playlists)

    assert session.credited == "chill"
    assert len(session.plays) == 12


def test_a_session_with_songs_beyond_the_smaller_playlist_is_the_larger_ones() -> None:
    """Shuffling Liked Songs plays songs no smaller playlist holds; holding most decides."""
    playlists = Playlists({"chill": CHILL, "liked-songs": LIKED})

    (session,) = attribute(played([*CHILL[:4], *LIKED[100:108]]), playlists)

    assert session.credited == "liked-songs"


# --- Scenario: a gap splits sessions --------------------------------------------------


def test_plays_at_eight_five_past_and_nine_are_two_sessions() -> None:
    sessions = split([at(0), at(5), at(60)])

    assert sessions == [(at(0), at(5)), (at(60),)]


def test_a_pause_of_exactly_the_gap_is_still_one_session() -> None:
    gap = GAP_SECONDS / MINUTE

    assert len(split([at(0), at(gap), at(2 * gap + 1 / MINUTE)])) == 2
    assert len(split([at(0), at(gap)])) == 1


def test_plays_are_put_in_time_order_first() -> None:
    assert split([at(5, "b"), at(0, "a"), at(10, "c")]) == [(at(0, "a"), at(5, "b"), at(10, "c"))]


# --- Short, scattered and tied sessions credit none ------------------------------------


def test_a_session_of_two_plays_is_kept_but_credits_none() -> None:
    (session,) = attribute(played(CHILL[:2]), Playlists({"chill": CHILL}))

    assert session == Session(tuple(played(CHILL[:2])), credited=None)


def test_a_playlist_must_hold_more_than_half_of_the_session() -> None:
    playlists = Playlists({"chill": CHILL})

    (half,) = attribute(
        played([*CHILL[:3], "elsewhere-1", "elsewhere-2", "elsewhere-3"]), playlists
    )
    (more,) = attribute(
        played([*CHILL[:4], "elsewhere-1", "elsewhere-2", "elsewhere-3"]), playlists
    )

    assert half.credited is None
    assert more.credited == "chill"


def test_two_playlists_holding_different_plays_equally_are_a_tie() -> None:
    """Each holds four of the six: guessing the smaller would read as certain."""
    playlists = Playlists({"chill": ["a", "b", "c", "d"], "focus": ["c", "d", "e", "f", "g"]})

    (session,) = attribute(played(["a", "b", "c", "d", "e", "f"]), playlists)

    assert session.credited is None


def test_leaders_holding_different_plays_tie_however_different_their_sizes() -> None:
    """Size tells apart only playlists holding the same plays: e and f are not chill's."""
    big = ["c", "d", "e", "f", *(f"big-{n}" for n in range(100))]
    playlists = Playlists({"chill": ["a", "b", "c", "d"], "big": big})

    (session,) = attribute(played(["a", "b", "c", "d", "e", "f"]), playlists)

    assert session.credited is None


def test_two_playlists_holding_the_same_plays_at_the_same_size_are_a_tie() -> None:
    playlists = Playlists({"chill": ["a", "b", "c", "x"], "chill-copy": ["a", "b", "c", "y"]})

    (session,) = attribute(played(["a", "b", "c"]), playlists)

    assert session.credited is None


# --- Leaders holding the same plays: the smallest, when the sizes make it clear (#43) ----


def test_two_merely_overlapping_playlists_holding_the_same_plays_are_a_tie() -> None:
    """Five songs against six: three plays give odds of 1.7, far short of clear."""
    playlists = Playlists(
        {"chill": ["a", "b", "c", "x", "y"], "focus": ["a", "b", "c", "u", "v", "w"]}
    )

    (session,) = attribute(played(["a", "b", "c"]), playlists)

    assert session.credited is None


def test_a_catch_all_missing_an_unplayed_song_still_yields_to_the_playlist_played_from() -> None:
    """Liked Songs without chill's first song is no superset, and still 50 times its size."""
    playlists = Playlists({"chill": CHILL, "liked-songs": LIKED[1:]})

    (session,) = attribute(played(CHILL[1:13]), playlists)

    assert session.credited == "chill"


def test_a_near_superset_yields_by_its_size() -> None:
    """harbour (81) is 89% inside harbour lights (255): three plays already give odds of 31."""
    harbour = [f"ark-{n:03d}" for n in range(81)]
    harbour_lights = harbour[:72] + [f"ton-{n:03d}" for n in range(183)]
    playlists = Playlists({"harbour": harbour, "harbour-lights": harbour_lights})

    (session,) = attribute(played(harbour[:3]), playlists)

    assert session.credited == "harbour"


def test_the_smallest_is_credited_against_the_next_smallest_only() -> None:
    playlists = Playlists({"chill": CHILL, "top-2021": CHILL + LIKED[40:100], "liked-songs": LIKED})

    (session,) = attribute(played(CHILL[:5]), playlists)

    assert session.credited == "chill"


def test_a_superset_barely_bigger_than_the_smallest_leaves_it_uncredited() -> None:
    """Forty songs against forty-one cannot say which was played, whatever contains what."""
    playlists = Playlists({"chill": CHILL, "top-2021": CHILL + ["top-1"], "liked-songs": LIKED})

    (session,) = attribute(played(CHILL[:5]), playlists)

    assert session.credited is None


@pytest.mark.parametrize(("plays", "credited"), [(3, None), (19, None), (20, "dread")])
def test_more_plays_make_two_close_sizes_clear(plays: int, credited: str | None) -> None:
    """dread (270) inside dread-plus (315): (315/270)^n reaches 20 at twenty plays."""
    dread = [f"dread-{n:03d}" for n in range(270)]
    playlists = Playlists({"dread": dread, "dread-plus": dread + [f"plus-{n}" for n in range(45)]})

    (session,) = attribute(played(dread[:plays], every=1), playlists)

    assert session.credited == credited


def test_two_playlists_with_the_same_songs_are_a_tie() -> None:
    playlists = Playlists({"chill": CHILL, "chill-again": CHILL})

    (session,) = attribute(played(CHILL[:5]), playlists)

    assert session.credited is None


def test_a_song_played_twice_counts_twice() -> None:
    playlists = Playlists({"chill": ["a", "b"], "focus": ["c"]})

    (session,) = attribute(played(["a", "c", "a", "c", "b"]), playlists)

    assert session.credited == "chill"


def test_a_session_no_playlist_holds_credits_none() -> None:
    (session,) = attribute(played(["a", "b", "c"]), Playlists({}))

    assert session.credited is None


# --- The listened rank -----------------------------------------------------------------


def test_the_playlist_whose_session_ended_last_ranks_highest() -> None:
    playlists = Playlists({"chill": CHILL, "doom": ["doom-1", "doom-2", "doom-3"]})
    plays = [
        *played(CHILL[:5], start=0),
        *played(["doom-1", "doom-2", "doom-3"], start=3 * 60),
        *played(CHILL[5:10], start=-2 * DAY / MINUTE),
    ]

    order = ranks(attribute(plays, playlists), now=EVENING + DAY)

    assert order["doom"] > order["chill"] > 0


def test_uncredited_sessions_rank_nothing() -> None:
    assert ranks(attribute(played(["a", "b"]), Playlists({"chill": ["a", "b"]})), EVENING) == {}


@pytest.mark.parametrize(
    ("recent_for_chill", "recent_for_doom", "expected"),
    [(3, 1, ["chill", "doom"]), (1, 3, ["doom", "chill"]), (2, 2, ["chill", "doom"])],
)
def test_sessions_in_the_last_thirty_days_break_a_tie(
    recent_for_chill: int, recent_for_doom: int, expected: list[str]
) -> None:
    """Two sessions ending at once never happen in one record; ranks takes any sessions."""
    now = EVENING + DAY

    def sessions(slug: str, recent: int) -> list[Session]:
        old = [Session((Play(EVENING - RECENT_SECONDS - DAY, "o"),), slug)] * 2
        return [Session((Play(EVENING, "z"),), slug)] * recent + old

    order = ranks([*sessions("chill", recent_for_chill), *sessions("doom", recent_for_doom)], now)

    assert sorted(order, key=lambda slug: (-order[slug], slug)) == expected
    assert (order["chill"] == order["doom"]) == (recent_for_chill == recent_for_doom)
