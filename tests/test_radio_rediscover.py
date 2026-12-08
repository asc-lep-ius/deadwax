"""``radio-rediscover``: songs never played, every named vibe taking a turn (#251, a slice of #194).

Every song, artist, play and genre name here is invented.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from datetime import date

from deadwax.radio import picks
from deadwax.radio.picks import MIN_SIZE, PER_ARTIST, SIZE, Build, Catalogue
from deadwax.radio.rediscover import PLAYLIST, Turn, rediscover
from deadwax.radio.vibes import Vibe, weights
from deadwax.sync.listening import DAY_SECONDS, Play

#: The newest play in every record here.
NEWEST = 1_900_000_000

#: Songs nobody plays, carrying a name nothing else does, so no name is on every song.
FILLER = {f"FILL{n:02d}": ("filler",) for n in range(40)}


@dataclass
class Shelf:
    """A small library and the vibes of its plays."""

    names: dict[str, tuple[str, ...]] = field(default_factory=lambda: dict(FILLER))
    artists: dict[str, tuple[str, ...]] = field(default_factory=dict[str, tuple[str, ...]])
    vibes: list[Vibe] = field(default_factory=list[Vibe])

    def song(self, key: str, *names: str, by: str | None = None) -> str:
        self.names[key] = names
        self.artists[key] = (by if by is not None else f"Artist of {key}",)
        return key

    def vibe(self, name: str, strength: float, played: int = 3) -> None:
        """A vibe ``name`` of ``played`` songs carrying it, each played once."""
        heard = tuple(
            Play(NEWEST - 2 * DAY_SECONDS + at, self.song(f"{name.upper()}PLAYED{at}", name))
            for at in range(played)
        )
        self.vibes.append(Vibe(name, len(heard), 1, ((name, 1.0),), NEWEST, 0, strength, heard))

    def unplayed(self, name: str, count: int) -> list[str]:
        return [self.song(f"{name.upper()}NEW{n:02d}", name) for n in range(count)]

    def catalogue(self) -> Catalogue:
        names = {key: frozenset(held) for key, held in self.names.items()}
        plays = [play for vibe in self.vibes for play in vibe.heard]
        return Catalogue(
            names=names,
            weights=weights(names),
            artists=picks.folded(self.artists),
            candidates=picks.candidates(names, set(names), (), plays, NEWEST),
            played=frozenset(play.key for play in plays),
        )

    def rediscover(self, *builds: Build, taken: frozenset[str] = frozenset()) -> list[Turn]:
        return list(rediscover(self.vibes, self.catalogue(), builds, taken))


# --- Scenario: rediscover takes turns between vibes ----------------------------


def test_rediscover_takes_turns_between_vibes_strongest_first() -> None:
    shelf = Shelf()
    shelf.vibe("bbb", strength=1.0)
    shelf.vibe("aaa", strength=5.0)
    aaa, bbb = shelf.unplayed("aaa", 30), shelf.unplayed("bbb", 30)

    chosen = shelf.rediscover()

    assert len(chosen) == SIZE
    assert [turn.vibe for turn in chosen] == ["aaa", "bbb"] * (SIZE // 2)
    assert [turn.key for turn in chosen[::2]] == aaa[:25]
    assert [turn.key for turn in chosen[1::2]] == bbb[:25]


def test_a_named_vibe_without_a_slot_takes_its_turn_too() -> None:
    shelf = Shelf()
    # Five named vibes: four fill the slots, the weakest has none.
    for name, strength in (("aaa", 5.0), ("bbb", 4.0), ("ccc", 3.0), ("ddd", 2.0), ("eee", 1.0)):
        shelf.vibe(name, strength)
        shelf.unplayed(name, 12)

    chosen = shelf.rediscover()

    assert [turn.vibe for turn in chosen[:5]] == ["aaa", "bbb", "ccc", "ddd", "eee"]
    assert Counter(turn.vibe for turn in chosen) == dict.fromkeys(
        ("aaa", "bbb", "ccc", "ddd", "eee"), 10
    )


def test_a_vibe_out_of_songs_leaves_the_turns_to_the_others() -> None:
    shelf = Shelf()
    shelf.vibe("aaa", strength=5.0)
    shelf.vibe("bbb", strength=1.0)
    shelf.unplayed("aaa", 40)
    shelf.unplayed("bbb", 3)

    chosen = shelf.rediscover()

    assert [turn.vibe for turn in chosen[:6]] == ["aaa", "bbb"] * 3
    assert Counter(turn.vibe for turn in chosen) == {"aaa": 40, "bbb": 3}


def test_a_song_two_vibes_rank_is_given_once() -> None:
    shelf = Shelf()
    shelf.vibe("aaa", strength=5.0)
    shelf.vibe("bbb", strength=1.0)
    both = shelf.song("BOTH", "aaa", "bbb")
    shelf.unplayed("aaa", 30)
    shelf.unplayed("bbb", 30)

    keys = [turn.key for turn in shelf.rediscover()]

    assert keys.count(both) <= 1
    assert len(keys) == len(set(keys))


def test_songs_scoring_under_the_least_are_not_given() -> None:
    shelf = Shelf()
    shelf.vibe("aaa", strength=1.0)
    shelf.unplayed("aaa", 25)
    faint = shelf.song("FAINT", "aaa", *(f"other {n}" for n in range(30)))

    assert faint not in {turn.key for turn in shelf.rediscover()}


def test_no_more_than_two_songs_share_a_first_artist() -> None:
    shelf = Shelf()
    shelf.vibe("aaa", strength=1.0)
    for n in range(6):
        shelf.song(f"BIG{n}", "aaa", by="Big")
    shelf.unplayed("aaa", 30)

    chosen = shelf.rediscover()

    big = [turn.key for turn in chosen if turn.key.startswith("BIG")]
    assert big == ["BIG0", "BIG1"]
    assert len(big) == PER_ARTIST


# --- Scenario: rediscover holds only songs never played in the record ----------


def test_rediscover_holds_only_songs_never_played_in_the_record() -> None:
    shelf = Shelf()
    shelf.vibe("aaa", strength=5.0, played=30)
    shelf.vibe("bbb", strength=1.0, played=30)
    shelf.unplayed("aaa", 10)
    shelf.unplayed("bbb", 10)
    catalogue = shelf.catalogue()

    chosen = shelf.rediscover()

    assert len(chosen) == 20
    assert not {turn.key for turn in chosen} & catalogue.played


# --- One playlist per song, the rotation and the least size --------------------


def test_songs_an_earlier_slot_gave_are_left_out() -> None:
    shelf = Shelf()
    shelf.vibe("aaa", strength=1.0)
    aaa = shelf.unplayed("aaa", 30)

    chosen = shelf.rediscover(taken=frozenset(aaa[:5]))

    assert [turn.key for turn in chosen] == aaa[5:]


def test_recent_builds_songs_come_back_last_oldest_build_first() -> None:
    shelf = Shelf()
    shelf.vibe("aaa", strength=1.0)
    aaa = shelf.unplayed("aaa", 30)
    oldest = Build(date(2026, 12, 1), {PLAYLIST: tuple(aaa[20:25])})
    newest = Build(date(2026, 12, 2), {"radio-aaa": tuple(aaa[:5])})

    chosen = [turn.key for turn in shelf.rediscover(oldest, newest)]

    assert chosen == [*aaa[5:20], *aaa[25:], *aaa[20:25], *aaa[:5]]


def test_a_list_of_fewer_than_the_least_songs_is_not_made() -> None:
    shelf = Shelf()
    shelf.vibe("aaa", strength=1.0)
    shelf.unplayed("aaa", MIN_SIZE - 1)

    assert not picks.made(shelf.rediscover())
