"""The vibes of recent listening: weights, profiles, grouping and naming (#193, #243).

Every name, song and play here is invented.
"""

from __future__ import annotations

import math

import pytest

from deadwax.radio import vibes
from deadwax.sync.listening import DAY_SECONDS, Play
from deadwax.sync.sessions import split

#: The newest play in every record here.
NEWEST = 1_900_000_000

#: Filler songs, so that no name is carried by every song and so weighs nothing.
FILLER = {f"filler-{n}": frozenset({f"filler name {n}"}) for n in range(20)}


def session(start: int, *keys: str) -> list[Play]:
    """Plays of ``keys`` one after another, three minutes apart, from ``start``."""
    return [Play(start + 180 * at, key) for at, key in enumerate(keys)]


def hours_before_newest(hours: float) -> int:
    return NEWEST - int(hours * 3600)


def library(**songs: set[str]) -> dict[str, frozenset[str]]:
    return {**FILLER, **{key: frozenset(names) for key, names in songs.items()}}


def test_a_rare_name_weighs_more_than_a_common_one() -> None:
    names = {"a": frozenset({"aaa", "bbb"}), "b": frozenset({"bbb"}), "c": frozenset[str]()}

    weights = vibes.weights(names)

    assert weights["aaa"] == pytest.approx(math.log(3))
    assert weights["bbb"] == pytest.approx(math.log(3 / 2))


def test_a_profile_is_weight_times_the_plays_carrying_the_name() -> None:
    names = library(a={"aaa"}, b={"aaa", "bbb"})
    weights = vibes.weights(names)

    own = vibes.profile(session(0, "a", "b", "b"), names, weights)

    assert own == pytest.approx({"aaa": 3 * weights["aaa"], "bbb": 2 * weights["bbb"]})


def test_a_name_every_song_carries_weighs_nothing() -> None:
    names = {"a": frozenset({"aaa"}), "b": frozenset({"aaa"})}

    assert vibes.profile(session(0, "a", "b"), names, vibes.weights(names)) == {}


# --- Scenario: sessions that sound alike make one vibe ------------------------


def test_sessions_that_sound_alike_make_one_vibe() -> None:
    names = library(a={"aaa", "bbb"}, b={"aaa"}, c={"bbb"}, d={"aaa", "bbb"})
    plays = [
        *session(hours_before_newest(48), *"abcdabcdab"),
        *session(hours_before_newest(0.5), *"dcbadcbad"),
    ]

    found = vibes.find(plays, names)

    assert [(vibe.name, vibe.sessions, vibe.plays) for vibe in found.named] == [("aaa", 2, 19)]


# --- Scenario: sessions that do not sound alike make two ----------------------


def test_sessions_with_no_name_in_common_make_two_vibes() -> None:
    names = library(a={"aaa"}, z={"zzz"})
    plays = [
        *session(hours_before_newest(48), *"a" * 10),
        *session(hours_before_newest(0.5), *"z" * 10),
    ]

    found = vibes.find(plays, names)

    assert sorted((vibe.name, vibe.sessions) for vibe in found.named) == [("aaa", 1), ("zzz", 1)]


def test_a_session_joins_the_vibe_most_like_it() -> None:
    names = library(a={"aaa"}, z={"zzz"}, m={"aaa", "mmm"})
    groups = vibes.group(
        [
            tuple(session(hours_before_newest(1), *"a" * 5)),
            tuple(session(hours_before_newest(5), *"z" * 5)),
            tuple(session(hours_before_newest(9), *"m" * 5)),
        ],
        names,
    )

    assert [len(group.sessions) for group in groups] == [2, 1]
    assert {play.key for play in groups[0].plays} == {"a", "m"}


def test_a_session_too_unlike_every_vibe_starts_its_own() -> None:
    names = library(a={"aaa"}, b={"bbb", "ccc", "ddd"})
    # One play in four carrying aaa, against a vibe of aaa alone, is below ALIKE.
    first = tuple(session(hours_before_newest(1), *"a" * 5))
    second = tuple(session(hours_before_newest(5), "a", "b", "b", "b"))

    assert vibes.cosine(vibes.profile(second, names, vibes.weights(names)), {"aaa": 1.0}) < (
        vibes.ALIKE
    )
    assert len(vibes.group([first, second], names)) == 2


def test_of_two_vibes_as_alike_the_one_started_first_takes_the_session() -> None:
    names = library(a={"aaa"}, b={"bbb"}, ab={"aaa", "bbb"})
    newer = tuple(session(hours_before_newest(1), *"a" * 5))
    older = tuple(session(hours_before_newest(5), *"b" * 5))
    oldest = tuple(session(hours_before_newest(9), *["ab"] * 5))

    groups = vibes.group([oldest, older, newer], names)

    assert [len(group.sessions) for group in groups] == [2, 1]
    assert groups[0].sessions == [newer, oldest]


def test_a_session_of_unnamed_songs_joins_nothing_and_counts_as_unnamed() -> None:
    names = library(a={"aaa"})
    plays = [
        *session(hours_before_newest(48), *"a" * 10),
        *session(hours_before_newest(0.5), *["nameless"] * 4),
    ]

    found = vibes.find(plays, names)

    assert [(vibe.name, vibe.plays) for vibe in found.named] == [("aaa", 10)]
    assert (found.plays, found.unnamed, found.mixed) == (14, 4, 0)


def test_only_plays_of_listed_unbanned_songs_are_heard() -> None:
    names = library(a={"aaa"}, b={"bbb"}, n=set())
    plays = session(0, "a", "b", "n", "unlisted")

    assert [play.key for play in vibes.heard(plays, names, {"b"})] == ["a", "n"]


# --- Scenario: a vibe is named for the name most of its plays carry -----------


def test_a_vibe_is_named_for_the_name_most_of_its_plays_carry() -> None:
    # 20 plays: 14 carry aaa, 9 carry bbb (3 of them both), 0 neither.
    names = library(a={"aaa"}, b={"bbb"}, ab={"aaa", "bbb"})
    keys = ["a"] * 11 + ["ab"] * 3 + ["b"] * 6
    found = vibes.find(session(hours_before_newest(1), *keys), names)

    assert [vibe.name for vibe in found.named] == ["aaa"]
    assert found.named[0].carried[:2] == (("aaa", 0.7), ("bbb", 0.45))


def test_a_vibe_too_small_or_too_mixed_is_not_named() -> None:
    small = library(a={"aaa"})
    assert vibes.find(session(hours_before_newest(1), *"a" * 6), small).named == ()

    mixed = {f"s{n}": frozenset({f"name {n % 8}", "shared"}) for n in range(40)}
    mixed.update(FILLER)
    # Every play carries "shared", so it is named; with it dropped none is.
    found = vibes.find(session(hours_before_newest(1), *mixed), mixed)
    assert [vibe.name for vibe in found.named] == ["shared"]

    spread = {f"s{n}": frozenset({f"name {n % 8}"}) for n in range(40)} | FILLER
    unnamed = vibes.find(session(hours_before_newest(1), *spread)[:40], spread)
    assert (unnamed.named, unnamed.mixed) == ((), 40)


def test_two_named_vibes_with_one_name_are_merged() -> None:
    # Each song carries aaa and a name of its own: too little in common to group
    # the sessions, yet aaa is on every play of each.
    xs = [f"x{n}" for n in range(10)]
    ys = [f"y{n}" for n in range(10)]
    names = library(**{key: {"aaa", f"{key} name"} for key in (*xs, *ys)})
    plays = [*session(hours_before_newest(48), *xs), *session(hours_before_newest(0.5), *ys)]
    assert len(vibes.group(split(plays), names)) == 2

    found = vibes.find(plays, names)

    assert [(vibe.name, vibe.sessions, vibe.plays) for vibe in found.named] == [("aaa", 2, 20)]


def test_only_the_window_ending_at_the_newest_play_counts() -> None:
    names = library(a={"aaa"}, z={"zzz"})
    old = NEWEST - (vibes.WINDOW_DAYS + 1) * DAY_SECONDS
    plays = [*session(old, *"z" * 10), *session(hours_before_newest(1), *"a" * 10)]

    found = vibes.find(plays, names)

    assert [vibe.name for vibe in found.named] == ["aaa"]
    assert found.plays == 10


def test_the_same_plays_give_the_same_vibes() -> None:
    names = library(a={"aaa", "bbb"}, b={"bbb"}, z={"zzz"})
    plays = [
        *session(hours_before_newest(70), *"abab" * 3),
        *session(hours_before_newest(40), *"z" * 12),
        *session(hours_before_newest(2), *"baba" * 3),
    ]

    assert vibes.find(plays, names) == vibes.find(list(reversed(plays)), dict(names))


# --- Scenario: a tie in the name goes to the rarer one (#244) -----------------


def test_a_tie_in_the_name_goes_to_the_rarer_one() -> None:
    # Every play carries both; "aaa" is also on three more songs in the library.
    names = library(ab={"aaa", "bbb"}, **{f"a{n}": {"aaa"} for n in range(3)})
    found = vibes.find(session(hours_before_newest(1), *["ab"] * 12), names)

    assert [vibe.name for vibe in found.named] == ["bbb"]


def test_of_two_names_as_rare_the_one_that_sorts_first_names_the_vibe() -> None:
    names = library(ab={"aaa", "bbb"})
    found = vibes.find(session(hours_before_newest(1), *["ab"] * 12), names)

    assert [vibe.name for vibe in found.named] == ["aaa"]


# --- #245: strength and the slots ---------------------------------------------


def slot_names(found: vibes.Vibes) -> list[str | None]:
    return [slot.playlist for slot in vibes.slots(found)]


def test_a_play_counts_half_as_much_each_half_life() -> None:
    names = library(a={"aaa"}, b={"bbb"})
    week = vibes.HALF_LIFE_DAYS * DAY_SECONDS
    plays = [*session(NEWEST - 2 * week, *"b" * 10), *session(NEWEST - 1620, *"a" * 10)]

    found = {vibe.name: vibe for vibe in vibes.find(plays, names).named}

    assert found["bbb"].strength == pytest.approx(
        sum(0.5 ** (2 - 180 * at / week) for at in range(10))
    )
    assert found["aaa"].strength == pytest.approx(10, rel=0.01)


def test_the_three_strongest_other_vibes_follow_now() -> None:
    names = library(a={"aaa"}, b={"bbb"}, c={"ccc"}, d={"ddd"})
    plays = [
        *session(hours_before_newest(21 * 24), *"c" * 60),
        *session(hours_before_newest(48), *"b" * 30),
        *session(hours_before_newest(36), *"d" * 12),
        *session(hours_before_newest(2), *"a" * 12),
    ]

    assert slot_names(vibes.find(plays, names)) == [
        "radio-now-aaa",
        "radio-bbb",
        "radio-ddd",
        "radio-ccc",
    ]


def test_now_goes_to_the_most_plays_of_the_last_day_not_the_strongest() -> None:
    names = library(a={"aaa"}, b={"bbb"})
    plays = [
        *session(hours_before_newest(23), *"a" * 12),
        *session(hours_before_newest(1), *"b" * 11),
        *session(hours_before_newest(30), *"b" * 30),
    ]

    assert slot_names(vibes.find(plays, names))[:2] == ["radio-now-aaa", "radio-bbb"]


def test_a_tie_for_now_goes_to_the_vibe_played_most_recently() -> None:
    names = library(a={"aaa"}, b={"bbb"})
    # aaa is far the stronger, so only "played most recently" can give bbb the slot.
    plays = [
        *session(hours_before_newest(48), *"a" * 40),
        *session(hours_before_newest(20), *"a" * 12),
        *session(hours_before_newest(1), *"b" * 12),
    ]

    assert slot_names(vibes.find(plays, names))[:2] == ["radio-now-bbb", "radio-aaa"]


def test_with_no_named_vibe_in_the_last_day_now_is_the_one_played_most_recently() -> None:
    names = library(a={"aaa"}, b={"bbb"})
    plays = [
        *session(hours_before_newest(30), *"a" * 10),
        *session(hours_before_newest(72), *"b" * 50),
        *session(hours_before_newest(1), *["nameless"] * 5),
    ]

    found = vibes.find(plays, names)

    assert found.recent == 5
    assert slot_names(found)[:2] == ["radio-now-aaa", "radio-bbb"]


def test_a_slot_with_no_vibe_stays_empty() -> None:
    names = library(a={"aaa"})

    assert slot_names(vibes.find(session(hours_before_newest(1), *"a" * 10), names)) == [
        "radio-now-aaa",
        None,
        None,
        None,
    ]
    assert slot_names(vibes.find([], names)) == [None] * len(vibes.SLOTS)
