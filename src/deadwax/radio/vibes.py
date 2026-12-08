"""The vibes of recent listening: listening sessions grouped by the genre names they carry (#193).

Worked out afresh from the record of plays, the live manifests and the genre
cache on every run, and stored nowhere: a vibe has no identity of its own.

*The plays* that count are those of songs a live manifest names and
``banned.csv`` does not: :func:`heard` drops the rest before anything else, so
the window and the sessions are worked out from what is left (#246).

*The window* is the :data:`WINDOW_DAYS` days ending at the newest play in the
record, not at the clock, so a quiet fortnight still has a phase. Its plays are
split into sessions by :func:`deadwax.sync.sessions.split`.

*A name's weight* is ``ln(N / n)``, N the songs the live manifests name and n
how many of them carry the name: a rare name says more about a session than a
common one. *A session's profile* is, for each name, its weight times the
session's plays whose song carries it.

*Grouping.* Sessions are taken newest first. Each joins the vibe whose profile
is most like its own by cosine similarity, when that is at least
:data:`ALIKE`, and adds its profile to the vibe's; otherwise it starts a vibe of
its own. Of two vibes as alike, the one started first takes it. A session with
an all-zero profile -- no song with a name, or only names every song carries --
joins nothing.

*A vibe's name* is the name on the largest share of its plays; a tie goes to the
rarer name, then to the one that sorts first. A vibe is *named* with at least
:data:`MIN_VIBE_PLAYS` plays and its name on at least :data:`NAME_SHARE` of
them, and *mixed* otherwise. Two named vibes that end with one name are one.

*A vibe's strength* is the sum over its plays of ``0.5 ** (age / HALF_LIFE_DAYS)``,
the age counted back from the newest play in the record.

*The slots* (#245). ``now`` holds the named vibe with the most plays in the
:data:`DAY_SECONDS` ending at the newest play; a tie goes to the vibe played
most recently, then to the stronger. When none of those plays is in a named
vibe, the named vibe played most recently holds it. ``vibe-1`` to ``vibe-3``
hold the three strongest named vibes other than now's. A slot with no vibe to
fill it stays empty: nothing is invented to fill one. Nothing here reads the
clock.
"""

from __future__ import annotations

import math
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from deadwax.sync.listening import DAY_SECONDS
from deadwax.sync.sessions import split

if TYPE_CHECKING:
    from collections.abc import Collection, Iterable, Sequence

    from deadwax.sync.listening import Play

#: How far back from the newest play the listening counts.
WINDOW_DAYS = 30

#: The least cosine similarity at which a session joins a vibe.
ALIKE = 0.3

#: The fewest plays a vibe needs to be named.
MIN_VIBE_PLAYS = 10

#: The least share of a vibe's plays its name must be on.
NAME_SHARE = 0.3

#: How many of a vibe's most-carried names are told.
SHOWN_NAMES = 5

#: How many days it takes a play to count half as much toward a vibe's strength.
HALF_LIFE_DAYS = 7

#: The slots a vibe can fill, in order; ``rediscover`` is #194's.
NOW = "now"
SLOTS = (NOW, "vibe-1", "vibe-2", "vibe-3")

#: What every radio playlist's name starts with, so typing it lists them all.
PREFIX = "radio-"

#: Identity key → every genre name the song has.
Names = Mapping[str, frozenset[str]]


@dataclass(frozen=True)
class Vibe:
    """A named vibe: its name, its plays and sessions, and the names most of its plays carry."""

    name: str
    plays: int
    sessions: int
    #: Up to :data:`SHOWN_NAMES` names, with the share of the vibe's plays each is on.
    carried: tuple[tuple[str, float], ...]
    #: When its newest play was.
    last: int
    #: Its plays in the day ending at the newest play in the record.
    recent: int
    #: Its plays, each counting half as much every :data:`HALF_LIFE_DAYS`.
    strength: float
    #: Every play of its sessions, oldest first: what #194's picks are made from.
    heard: tuple[Play, ...] = field(default=(), repr=False)


@dataclass(frozen=True)
class Slot:
    """One of :data:`SLOTS`, and the vibe that fills it, if any does."""

    slot: str
    vibe: Vibe | None

    @property
    def playlist(self) -> str | None:
        """The name its playlist will carry, or None for an empty slot."""
        if self.vibe is None:
            return None
        if self.slot == NOW:
            return f"{PREFIX}{NOW}-{self.vibe.name}"
        return f"{PREFIX}{self.vibe.name}"


@dataclass(frozen=True)
class Vibes:
    """What the window's listening comes to."""

    named: tuple[Vibe, ...]
    #: Every play in the window.
    plays: int
    #: Plays in vibes too small or too mixed to name.
    mixed: int
    #: Plays of songs with no genre name.
    unnamed: int
    #: When the newest play in the record was; 0 with no plays.
    newest: int = 0
    #: Plays in the day ending at the newest play.
    recent: int = 0


@dataclass
class _Group:
    """A vibe while sessions are still joining it."""

    profile: dict[str, float]
    sessions: list[tuple[Play, ...]]

    @property
    def plays(self) -> list[Play]:
        return [play for session in self.sessions for play in session]


def heard(plays: Iterable[Play], names: Names, banned: Collection[str]) -> tuple[Play, ...]:
    """The plays of songs a live manifest names, ``names``' keys, and ``banned`` does not."""
    return tuple(play for play in plays if play.key in names and play.key not in banned)


def window(plays: Sequence[Play]) -> tuple[Play, ...]:
    """The plays of the :data:`WINDOW_DAYS` days ending at the newest of them."""
    if not plays:
        return ()
    newest = max(play.at for play in plays)
    start = newest - WINDOW_DAYS * DAY_SECONDS
    return tuple(sorted(play for play in plays if play.at >= start))


def weights(names: Names) -> dict[str, float]:
    """Each name's weight, ``ln(N / n)``, over the songs ``names`` holds."""
    carriers: Counter[str] = Counter()
    for carried in names.values():
        carriers.update(carried)
    songs = len(names)
    return {name: math.log(songs / count) for name, count in carriers.items()}


def profile(plays: Iterable[Play], names: Names, weighted: Mapping[str, float]) -> dict[str, float]:
    """Each name's weight times the plays whose song carries it; zero entries left out."""
    counts: Counter[str] = Counter()
    for play in plays:
        counts.update(names.get(play.key, frozenset()))
    return {
        name: weighted.get(name, 0.0) * count
        for name, count in sorted(counts.items())
        if weighted.get(name, 0.0) > 0
    }


def cosine(one: Mapping[str, float], other: Mapping[str, float]) -> float:
    """How alike two profiles are, from 0 for nothing in common to 1 for the same mix."""
    dot = sum(value * other.get(name, 0.0) for name, value in one.items())
    norms = math.sqrt(sum(v * v for v in one.values())) * math.sqrt(
        sum(v * v for v in other.values())
    )
    return dot / norms if norms else 0.0


def group(sessions: Iterable[tuple[Play, ...]], names: Names) -> list[_Group]:
    """The sessions, newest first, grouped into vibes as the module says."""
    weighted = weights(names)
    groups: list[_Group] = []
    for session in sorted(sessions, key=lambda run: run[-1].at, reverse=True):
        own = profile(session, names, weighted)
        if not own:
            continue
        best: _Group | None = None
        best_alike = 0.0
        for candidate in groups:
            alike = cosine(own, candidate.profile)
            # Strictly more alike only: of two as alike, the one started first keeps it.
            if best is None or alike > best_alike:
                best, best_alike = candidate, alike
        if best is None or best_alike < ALIKE:
            groups.append(_Group(dict(own), [session]))
            continue
        best.sessions.append(session)
        for name, value in own.items():
            best.profile[name] = best.profile.get(name, 0.0) + value
    return groups


def carried(plays: Sequence[Play], names: Names) -> list[tuple[str, int]]:
    """Each name on ``plays`` and how many carry it, most first.

    A tie goes to the rarer name, the one fewer songs carry, then to the one
    that sorts first.
    """
    counts: Counter[str] = Counter()
    for play in plays:
        counts.update(names.get(play.key, frozenset()))
    songs: Counter[str] = Counter()
    for held in names.values():
        songs.update(held)
    ranked = sorted(counts, key=lambda name: (-counts[name], songs[name], name))
    return [(name, counts[name]) for name in ranked]


def named(groups: Iterable[_Group], names: Names) -> tuple[list[_Group], list[_Group]]:
    """The groups that are named, merged by name, and the mixed ones."""
    by_name: dict[str, _Group] = {}
    mixed: list[_Group] = []
    for candidate in groups:
        plays = candidate.plays
        ranked = carried(plays, names)
        if len(plays) < MIN_VIBE_PLAYS or not ranked or ranked[0][1] < NAME_SHARE * len(plays):
            mixed.append(candidate)
            continue
        held = by_name.setdefault(ranked[0][0], _Group({}, []))
        held.sessions.extend(candidate.sessions)
    return list(by_name.values()), mixed


def find(plays: Sequence[Play], names: Names) -> Vibes:
    """The named vibes of the window's listening, strongest in plays first."""
    recent = window(plays)
    newest = recent[-1].at if recent else 0
    found, mixed = named(group(split(recent), names), names)
    vibes = [_vibe(each, names, newest) for each in found]
    vibes.sort(key=lambda vibe: (-vibe.plays, vibe.name))
    return Vibes(
        named=tuple(vibes),
        plays=len(recent),
        mixed=sum(len(each.plays) for each in mixed),
        unnamed=sum(1 for play in recent if not names.get(play.key)),
        newest=newest,
        recent=sum(1 for play in recent if in_last_day(play, newest)),
    )


def slots(found: Vibes) -> tuple[Slot, ...]:
    """The :data:`SLOTS`, each filled as the module says or left empty."""
    if not found.named:
        return tuple(Slot(slot, None) for slot in SLOTS)
    played = [vibe for vibe in found.named if vibe.recent]
    if played:
        now = min(played, key=lambda vibe: (-vibe.recent, -vibe.last, -vibe.strength, vibe.name))
    else:
        now = min(found.named, key=lambda vibe: (-vibe.last, -vibe.strength, vibe.name))
    others = sorted(
        (vibe for vibe in found.named if vibe is not now),
        key=lambda vibe: (-vibe.strength, vibe.name),
    )
    padded = [*others, *[None] * len(SLOTS)]
    return (Slot(NOW, now), *(Slot(slot, padded[at]) for at, slot in enumerate(SLOTS[1:])))


def decay(play: Play, newest: int) -> float:
    """What one play counts toward a strength: half as much every :data:`HALF_LIFE_DAYS`."""
    return 0.5 ** ((newest - play.at) / (HALF_LIFE_DAYS * DAY_SECONDS))


def in_last_day(play: Play, newest: int) -> bool:
    """Whether ``play`` is in the :data:`DAY_SECONDS` ending at ``newest``."""
    return play.at > newest - DAY_SECONDS


def _vibe(found: _Group, names: Names, newest: int) -> Vibe:
    plays = found.plays
    ranked = carried(plays, names)
    shares = tuple((name, count / len(plays)) for name, count in ranked[:SHOWN_NAMES])
    return Vibe(
        name=ranked[0][0],
        plays=len(plays),
        sessions=len(found.sessions),
        carried=shares,
        last=max(play.at for play in plays),
        recent=sum(1 for play in plays if in_last_day(play, newest)),
        strength=sum(decay(play, newest) for play in plays),
        heard=tuple(sorted(plays)),
    )
