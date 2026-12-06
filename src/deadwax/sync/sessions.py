"""Which playlist each listening session was played from, and which were played lately.

The plays :mod:`deadwax.sync.listening` records say what was played and when,
never from where. A playlist is a set of songs, though, and an evening spent
in one plays songs it holds one after another. So:

*A session* is plays in time order, split wherever two are more than
:data:`GAP_SECONDS` apart.

*A session is credited* to the playlist it was played from, as far as its songs
can tell, and to none where they cannot: a guessed playlist would read as
certain, and bury the ones really played.

1. A session of fewer than :data:`MIN_PLAYS` plays credits none: too short to
   tell anything.
2. The playlists holding the most of its plays are the candidates, and they
   must hold more than half of them.
3. Candidates holding different plays as often as each other are a tie, and a
   tie credits none.
4. Candidates holding the same plays are told apart by size (#43). Twelve
   songs that "chill" (40 songs) and "Liked Songs" (584) both hold were far
   likelier drawn from chill: every play is a draw, and the odds for the
   smaller playlist are (next smallest ÷ smallest) to the power of the plays.
   The smallest is credited when those odds reach :data:`CLEAR_ODDS`, and
   none is otherwise — two overlapping playlists of about one size stay
   uncredited until enough plays tell them apart, and two of one size never
   are. A catch-all lacking some of chill's songs yields as surely as one
   holding them all.

An uncredited session is kept as one, credited to nobody.

*A playlist's listened rank* is the time its latest credited session ended;
the number of its sessions in the last :data:`RECENT_SECONDS` breaks a tie.
The playlists are every manifest in ``manifests/``, never the archive, synced
or not.
"""

from __future__ import annotations

import logging
import math
import threading
import time
from collections import Counter
from dataclasses import dataclass
from typing import TYPE_CHECKING

from deadwax.library import identity
from deadwax.snapshot import manifest
from deadwax.snapshot.manifest import MANIFEST_SUFFIX, ManifestError
from deadwax.sync import listening
from deadwax.sync.listening import DAY_SECONDS, Unreadable

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
    from pathlib import Path

    from deadwax.sync.listening import Play

#: The longest pause inside one session: a skip, a call, the kettle.
GAP_SECONDS = 15 * 60

#: The fewest plays a session needs to say where it was played from.
MIN_PLAYS = 3

#: How far back a session counts towards breaking a tie in the rank.
RECENT_SECONDS = 30 * DAY_SECONDS

#: The odds the smallest of playlists holding the same plays must have over the
#: next smallest to be credited: about 95% sure it was the one played from.
CLEAR_ODDS = 20

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Session:
    """Plays with no long pause between them, and the playlist they came from."""

    plays: tuple[Play, ...]
    #: The slug of the playlist played from, or ``None`` if the songs cannot say.
    credited: str | None = None

    @property
    def ended(self) -> int:
        return self.plays[-1].at


def split(plays: Iterable[Play], gap: int = GAP_SECONDS) -> list[tuple[Play, ...]]:
    """The plays in time order, cut wherever two are more than ``gap`` seconds apart."""
    runs: list[list[Play]] = []
    for play in sorted(plays):
        if runs and play.at - runs[-1][-1].at <= gap:
            runs[-1].append(play)
        else:
            runs.append([play])
    return [tuple(run) for run in runs]


class Playlists:
    """Which identities each playlist holds, and which playlists hold each identity."""

    def __init__(self, members: Mapping[str, Collection[str]]) -> None:
        self._members = {slug: frozenset(keys) for slug, keys in members.items()}
        self._holding: dict[str, list[str]] = {}
        for slug, keys in self._members.items():
            for key in keys:
                self._holding.setdefault(key, []).append(slug)

    def credit(self, plays: Sequence[Play]) -> str | None:
        """The playlist ``plays`` were played from, or ``None``: see the module's rules."""
        if len(plays) < MIN_PLAYS:
            return None
        counts: Counter[str] = Counter()
        for play in plays:
            counts.update(self._holding.get(play.key, ()))
        most = max(counts.values(), default=0)
        if most * 2 <= len(plays):
            return None
        leaders = [slug for slug, count in counts.items() if count == most]
        if len(leaders) == 1:
            return leaders[0]
        held = {frozenset(p.key for p in plays if p.key in self._members[slug]) for slug in leaders}
        if len(held) > 1:
            return None
        smallest, runner_up = sorted(leaders, key=lambda slug: len(self._members[slug]))[:2]
        odds = len(self._members[runner_up]) / len(self._members[smallest])
        return smallest if most * math.log(odds) >= math.log(CLEAR_ODDS) else None


def attribute(plays: Iterable[Play], playlists: Playlists) -> list[Session]:
    """Every session, credited where its songs say where it was played from."""
    return [Session(run, playlists.credit(run)) for run in split(plays)]


def ranks(sessions: Iterable[Session], now: float) -> dict[str, float]:
    """Slug → its place in the listened order, higher for listened later; ties share one."""
    latest: dict[str, int] = {}
    recent: Counter[str] = Counter()
    for session in sessions:
        slug = session.credited
        if slug is None:
            continue
        latest[slug] = max(latest.get(slug, 0), session.ended)
        if now - session.ended <= RECENT_SECONDS:
            recent[slug] += 1
    scores = {slug: (latest[slug], recent[slug]) for slug in latest}
    places = {score: float(place) for place, score in enumerate(sorted(set(scores.values())), 1)}
    return {slug: places[score] for slug, score in scores.items()}


class ListenedOrder:
    """Slug → its listened rank, for ``request`` to order the playlists by.

    Worked out again only when the record of plays or a manifest changed, or
    a day went by. A record that cannot be read orders nothing, and says why
    once, not on every list the phone asks for.
    """

    def __init__(
        self, record: Path, manifest_dir: Path, *, clock: Callable[[], float] = time.time
    ) -> None:
        self._record = record
        self._manifest_dir = manifest_dir
        self._clock = clock
        self._lock = threading.Lock()
        self._stamp: object = None
        self._order: dict[str, float] = {}
        self._warned: str | None = None

    def __call__(self) -> Mapping[str, float]:
        with self._lock:
            now = self._clock()
            paths = sorted(self._manifest_dir.glob(f"*{MANIFEST_SUFFIX}"))
            stamp = (
                _stat(self._record),
                [(path, _stat(path)) for path in paths],
                now // DAY_SECONDS,
            )
            if stamp != self._stamp:
                self._order = self._work_out(paths, now)
                self._stamp = stamp
            return self._order

    def _work_out(self, paths: Sequence[Path], now: float) -> dict[str, float]:
        try:
            plays = listening.read(self._record).plays
        except Unreadable as exc:
            if str(exc) != self._warned:
                self._warned = str(exc)
                logger.warning("playlists are not ordered by listening: %s", exc)
            return {}
        self._warned = None
        if not plays:
            return {}
        return ranks(attribute(plays, Playlists(members(paths))), now)


def members(paths: Iterable[Path]) -> dict[str, set[str]]:
    """Slug → the identities its manifest holds. One that cannot be read holds none."""
    held: dict[str, set[str]] = {}
    for path in paths:
        try:
            tracks = manifest.read(path).tracks
        except ManifestError as exc:
            logger.debug("not crediting plays to %s: %s", path, exc)
            continue
        held[path.stem] = {key for track in tracks if (key := identity.key_for(track))}
    return held


def _stat(path: Path) -> tuple[int, int, int] | None:
    """Enough of a file's status to tell it was replaced: both files are written by rename."""
    try:
        status = path.stat()
    except OSError:
        return None
    return (status.st_ino, status.st_mtime_ns, status.st_size)
