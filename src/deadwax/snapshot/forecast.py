"""What an imported catalogue will cost to download, said before anything is fetched (#139).

A Spotify catalogue is thousands of songs, and ``acquire`` fetches them at the
pacer's pace, which is set by what kept the home address from being refused
rather than by what would be quick. Nobody arriving with an Exportify zip knows
that, so the import says it: how many songs, how many are already on disk, and
roughly how long the rest take at the pacer's gap.

The figures are the pacer's own constants, read from :mod:`deadwax.acquire.pacing`
rather than copied, so the forecast moves when the pacing does. Nothing here
fetches, pins or writes anything: the library is only listed by filename, the
way ``acquire`` lists it to find a song present.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING

from deadwax.library import identity, layout
from deadwax.snapshot import manifest

if TYPE_CHECKING:
    from collections.abc import Sequence
    from pathlib import Path

#: A searched song is a search and a fetch: two of the pacer's operations.
OPERATIONS_PER_SONG = 2
SECONDS_PER_MINUTE = 60
SECONDS_PER_HOUR = 3600
SECONDS_PER_DAY = 86400

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Playlist:
    """One imported manifest, and how much of it is on disk now."""

    stem: str
    songs: int
    present: int


@dataclass(frozen=True)
class Forecast:
    playlists: tuple[Playlist, ...]
    #: Distinct recordings across every imported manifest.
    songs: int
    #: Of those, the ones the library already holds.
    present: int
    #: Distinct recordings missing from the library across every live manifest,
    #: this import's included: what acquire is waiting to fetch, in all.
    backlog: int

    @property
    def fetches(self) -> int:
        return self.songs - self.present

    @property
    def seconds(self) -> float:
        """The least time ``acquire`` takes to fetch the backlog, at the pacer's gap and rests."""
        from deadwax.acquire.pacing import (
            OPERATIONS_BEFORE_REST,
            SECONDS_BETWEEN_VIDEO_FETCHES,
            SECONDS_OF_REST,
        )

        rests = self.backlog * OPERATIONS_PER_SONG // OPERATIONS_BEFORE_REST
        return self.backlog * SECONDS_BETWEEN_VIDEO_FETCHES + rests * SECONDS_OF_REST


def forecast(paths: Sequence[Path], library_root: Path, *, others: Sequence[Path] = ()) -> Forecast:
    """Count the songs in ``paths`` and how many of them ``library_root`` holds.

    ``others`` are the checkout's other live manifests. acquire walks them under
    the same cap, so the songs they still wait for are part of the backlog
    whatever this import holds; one that will not read is left out of it.
    """
    present = layout.index(library_root).keys()
    playlists: list[Playlist] = []
    imported: set[str] = set()
    for path in paths:
        keys = _keys(path)
        imported |= keys
        playlists.append(Playlist(path.stem, len(keys), len(keys & present)))
    waiting = set(imported)
    for path in others:
        try:
            waiting |= _keys(path)
        except manifest.ManifestError as exc:
            logger.debug("not counting %s in the backlog: %s", path, exc)
    return Forecast(
        tuple(playlists), len(imported), len(imported & present), len(waiting - present)
    )


def _keys(path: Path) -> set[str]:
    document = manifest.read(path)
    return {key for track in document.tracks if (key := identity.key_for(track)) is not None}


def _elsewhere(found: Forecast) -> str:
    """The songs other manifests still wait for, which acquire takes under the same cap."""
    if found.backlog == found.fetches:
        return ""
    return (
        f" With the songs the other manifests are still waiting for, {found.backlog} are to "
        "fetch in all."
    )


def report(found: Forecast, *, selection: Path, limit: int) -> None:
    """Say what the import holds, what fetching it costs, and how to choose an order.

    ``limit`` is ``acquire --watch``'s cap per run. A run that reaches it
    with songs still waiting starts the next at once (#147), so a backlog
    larger than the cap drains on its own, run after run, at the same pace.
    """
    if not found.playlists:
        return
    if found.fetches == 0:
        logger.info(
            "%d playlist(s) imported, holding %d song(s), every one already in the library",
            len(found.playlists),
            found.songs,
        )
        return
    from deadwax.acquire.pacing import (
        OPERATIONS_BEFORE_REST,
        SECONDS_BETWEEN_VIDEO_FETCHES,
        SECONDS_OF_REST,
    )

    logger.info(
        "%d playlist(s) imported, holding %d unique song(s): %d already in the library and "
        "%d to fetch.%s acquire fetches at most one video every %g seconds and rests %g minutes "
        "every %d songs -- the pace that keeps YouTube from refusing this address, and not "
        "one to raise -- so the whole backlog is at least %s of downloading. %s To choose "
        "which playlists download first, name them in %s (see selection.txt.example); the "
        "rest wait until it names them or is removed.",
        len(found.playlists),
        found.songs,
        found.present,
        found.fetches,
        _elsewhere(found),
        SECONDS_BETWEEN_VIDEO_FETCHES,
        SECONDS_OF_REST / 60,
        OPERATIONS_BEFORE_REST // OPERATIONS_PER_SONG,
        duration(found.seconds),
        draining(found.backlog, limit),
        selection,
    )


def draining(fetches: int, limit: int) -> str:
    """What ``acquire --watch`` does with ``fetches`` songs, capped at ``limit`` a run."""
    if fetches <= limit:
        return "acquire --watch fetches them in one run, started by this commit."
    return (
        f"acquire --watch fetches them all, {limit} a run (its --limit), starting at this "
        "commit and going straight on to the next run until none are left or a run gets no "
        "further, at the same pace. "
        "If YouTube refuses, it pauses and fetches nothing more until you run "
        "'deadwax acquire --resume'."
    )


def duration(seconds: float) -> str:
    """``seconds`` in days, and in hours beside it while that is the plainer figure."""
    days = seconds / SECONDS_PER_DAY
    hours = seconds / SECONDS_PER_HOUR
    if seconds < SECONDS_PER_MINUTE:
        return f"{seconds:.0f} seconds"
    if hours < 1:
        return f"{seconds / SECONDS_PER_MINUTE:.0f} minute(s)"
    if days >= 2:
        return f"{days:.1f} days"
    return f"{days:.1f} days ({hours:.0f} hours)"


def report_playlist(entry: Playlist) -> str:
    """How full one imported playlist is now, so a half-empty one never reads as done."""
    if entry.present == entry.songs:
        return f"all {entry.songs} song(s) on disk now"
    return (
        f"{entry.present} of {entry.songs} song(s) on disk now; the rest arrive as acquire "
        "fetches them"
    )
