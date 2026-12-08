"""``radio-rediscover``: songs never played, every named vibe taking a turn (#194, slice #251).

Ranked against all recent listening at once, a rediscover list collapses onto
the strongest vibe, so it takes turns instead. Every named vibe of the window
takes one, strongest first, those without a slot included: each gives its
best-scoring candidate with no play in the whole record that no turn and no
earlier slot of this build gave yet, of any artist, scoring at least
:data:`~deadwax.radio.picks.MIN_SCORE`. The turns go round until
:data:`~deadwax.radio.picks.SIZE` songs are chosen or no vibe has one left.

No more than :data:`~deadwax.radio.picks.PER_ARTIST` of its songs share a first
artist. Songs the last :data:`~deadwax.radio.picks.REPEAT_DAYS` builds gave
come back only when the rest fall short, oldest build first, the turns going
round again over each build's in turn; and a list of fewer than
:data:`~deadwax.radio.picks.MIN_SIZE` songs is not made
(:func:`deadwax.radio.picks.made`).
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from typing import TYPE_CHECKING

from deadwax.radio.picks import MIN_SCORE, PER_ARTIST, SIZE, recently_given, score
from deadwax.radio.vibes import PREFIX, profile

if TYPE_CHECKING:
    from collections.abc import Collection, Iterable, Mapping, Sequence

    from deadwax.radio.picks import Build, Catalogue
    from deadwax.radio.vibes import Vibe

#: The rediscover list's slot, and its playlist's name.
SLOT = "rediscover"
PLAYLIST = f"{PREFIX}{SLOT}"


@dataclass(frozen=True)
class Turn:
    """One song of the list, and the vibe whose turn gave it."""

    key: str
    vibe: str


def turns(vibes: Iterable[Vibe]) -> list[Vibe]:
    """The order vibes take their turns in: strongest first, a tie to the name that sorts first."""
    return sorted(vibes, key=lambda vibe: (-vibe.strength, vibe.name))


def rediscover(
    named: Iterable[Vibe],
    catalogue: Catalogue,
    builds: Sequence[Build],
    taken: Collection[str] = frozenset(),
) -> tuple[Turn, ...]:
    """The rediscover list, in the order its turns gave it."""
    unplayed = catalogue.candidates - catalogue.played - set(taken)
    ranked: list[tuple[str, list[str]]] = []
    for vibe in turns(named):
        vibe_profile = profile(vibe.heard, catalogue.names, catalogue.weights)
        scored = {
            key: score(catalogue.names.get(key, frozenset()), vibe_profile, catalogue.weights)
            for key in unplayed
        }
        best = sorted(
            (key for key, value in scored.items() if value >= MIN_SCORE),
            key=lambda key: (-scored[key], key),
        )
        ranked.append((vibe.name, best))
    age = recently_given(builds)
    # Fresh songs first, then each recent build's, oldest first.
    phases: list[int | None] = [None, *sorted(set(age.values()))]
    chosen: list[Turn] = []
    given: set[str] = set()
    by_first: Counter[str] = Counter()
    for phase in phases:
        queues = [(name, [key for key in keys if age.get(key) == phase]) for name, keys in ranked]
        _go_round(queues, catalogue.artists, chosen, given, by_first)
    return tuple(chosen)


def _go_round(
    queues: Sequence[tuple[str, list[str]]],
    artists: Mapping[str, tuple[str, ...]],
    chosen: list[Turn],
    given: set[str],
    by_first: Counter[str],
) -> None:
    """Turns over ``queues``, strongest first, until the list is full or none gives a song."""
    places = [0] * len(queues)
    gave = True
    while gave and len(chosen) < SIZE:
        gave = False
        for at, (name, keys) in enumerate(queues):
            if len(chosen) >= SIZE:
                return
            while places[at] < len(keys):
                key = keys[places[at]]
                places[at] += 1
                first = next(iter(artists.get(key, ())), None)
                if key in given or (first is not None and by_first[first] >= PER_ARTIST):
                    continue
                chosen.append(Turn(key, name))
                given.add(key)
                if first is not None:
                    by_first[first] += 1
                gave = True
                break
