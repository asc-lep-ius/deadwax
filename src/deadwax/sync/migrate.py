"""``sync --migrate``: hand the playlists Navidrome imports from files over to the sync.

Navidrome imported every rendered ``<library>/Playlists/*.m3u8`` as a
file-synced playlist, which nobody can edit in a player. This turns each one
into an ordinary playlist the sync owns, keeping its ID, owner, visibility and
plays: the file sync is switched off and the ``deadwax:<slug>`` marker written
in one native write (see :class:`~deadwax.sync.subsonic.NativePlaylists`).

*A playlist is never both, and never neither.* Its sync state is seeded first,
and taken back if the handover write fails; from the write on, the marker and
the state are there together. Auto-import must already be off on the server,
or a playlist deleted here comes back on the next scan.

*The base is what the playlist holds.* A file-synced playlist cannot be edited,
so whatever it holds is the last render of its manifest, never somebody's
edit. That is the base the first round trip is diffed against: manifest rows
it lacks are pushed, and nothing it lacks is read as a removal.

*A manifest that already has a synced playlist keeps that one.* The file-synced
copy beside it is a duplicate and is deleted: one playlist per manifest.

Each playlist is matched to its manifest by its file's name — ``chill.m3u8`` is
``manifests/chill.json`` — and one that matches nothing, belongs to another
account, or holds a song that cannot be identified is refused and left as it
is. ``--dry-run`` lists every change and makes none.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import TYPE_CHECKING

from deadwax.snapshot import manifest
from deadwax.sync import state
from deadwax.sync.runner import (
    carries_marker,
    check_listed,
    comment_for,
    find_marked,
    map_pulled,
    marker_for,
    resolve,
)
from deadwax.sync.state import State

if TYPE_CHECKING:
    from collections.abc import Sequence
    from pathlib import Path

    from deadwax.sync.runner import Context
    from deadwax.sync.subsonic import FileSynced, NativePlaylists, PlaylistSummary

#: The suffixes ``render`` writes, and Navidrome imports.
PLAYLIST_SUFFIXES = (".m3u8", ".m3u")

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Handover:
    """A file-synced playlist to be made the sync's, and the base to seed it with."""

    playlist: FileSynced
    manifest: Path
    pushed: tuple[str, ...]


@dataclass(frozen=True)
class Duplicate:
    """A file-synced playlist whose manifest already has a synced one: deleted."""

    playlist: FileSynced
    manifest: Path
    kept: PlaylistSummary


@dataclass(frozen=True)
class Refusal:
    playlist: FileSynced
    reason: str


@dataclass(frozen=True)
class Plan:
    handovers: tuple[Handover, ...]
    duplicates: tuple[Duplicate, ...]
    refusals: tuple[Refusal, ...]


def plan(context: Context, native: NativePlaylists, state_dir: Path) -> Plan:
    """What the migration would do to every file-synced playlist, changing nothing."""
    file_synced = native.file_synced()
    claimed: dict[str, list[FileSynced]] = {}
    owner = context.server.user.casefold()
    # Only the owner's: an admin's listing holds every account's playlists, and
    # another account's file of the same name is refused for itself, not a rival.
    for playlist in file_synced:
        if (playlist.owner or "").casefold() == owner:
            claimed.setdefault(_slug(playlist), []).append(playlist)
    handovers: list[Handover] = []
    duplicates: list[Duplicate] = []
    refusals: list[Refusal] = []
    for playlist in file_synced:
        decided = _decide(context, playlist, claimed.get(_slug(playlist), []), state_dir)
        if isinstance(decided, Handover):
            handovers.append(decided)
        elif isinstance(decided, Duplicate):
            duplicates.append(decided)
        else:
            refusals.append(decided)
    return Plan(tuple(handovers), tuple(duplicates), tuple(refusals))


def _decide(
    context: Context, playlist: FileSynced, rivals: Sequence[FileSynced], state_dir: Path
) -> Handover | Duplicate | Refusal:
    slug = _slug(playlist)
    path = manifest.path_for(context.manifest_dir, slug)
    owner = context.server.user
    if (playlist.owner or "").casefold() != owner.casefold():
        return Refusal(playlist, f"it belongs to {playlist.owner}, not to {owner}")
    if not path.is_file():
        return Refusal(playlist, f"no manifest {path} is rendered as {playlist.path}")
    if len(rivals) > 1:
        return Refusal(playlist, f"{len(rivals)} file-synced playlists are rendered from {path}")
    kept = find_marked(context.playlists(), owner, slug)
    if kept is not None and kept.id != playlist.id:
        return Duplicate(playlist, path, kept)
    if kept is None and state.path_for(state_dir, slug).exists():
        return Refusal(
            playlist,
            f"{slug} has a sync state but no playlist carrying its marker; "
            "'deadwax sync --once' sorts that out first",
        )
    pulled = context.server.playlist(playlist.id)
    catalogue = context.catalogue()
    check_listed(pulled, catalogue)
    resolved = resolve(manifest.read(path).tracks, catalogue, set(pulled.song_ids))
    keys, unmapped = map_pulled(pulled.songs, resolved, catalogue)
    if unmapped:
        first = unmapped[0]
        return Refusal(
            playlist,
            f"{len(unmapped)} of its songs cannot be identified (first, at position "
            f"{first.position}: {first.song.describe()}), so it has no base to seed",
        )
    return Handover(playlist, path, tuple(keys))


def _slug(playlist: FileSynced) -> str:
    """The manifest a rendered playlist file came from: ``chill.m3u8`` is ``chill``."""
    name = PurePosixPath(playlist.path)
    return name.stem if name.suffix.lower() in PLAYLIST_SUFFIXES else name.name


def report(found: Plan) -> None:
    """Log every planned change, and every playlist left alone with why."""
    for handover in found.handovers:
        logger.info(
            "hand over %r to manifests/%s: %d song(s) as its base, public=%s",
            handover.playlist.name,
            handover.manifest.name,
            len(handover.pushed),
            handover.playlist.public,
        )
    for duplicate in found.duplicates:
        logger.info(
            "delete %r: manifests/%s already has its synced playlist %r",
            duplicate.playlist.name,
            duplicate.manifest.name,
            duplicate.kept.name,
        )
    for refusal in found.refusals:
        logger.warning("leave %r as it is: %s", refusal.playlist.name, refusal.reason)
    logger.info(
        "%d to hand over, %d duplicate(s) to delete, %d refused",
        len(found.handovers),
        len(found.duplicates),
        len(found.refusals),
    )


def carry_out(found: Plan, context: Context, native: NativePlaylists, state_dir: Path) -> None:
    """Hand over every planned playlist, then delete the duplicates. Stops at a failure."""
    for handover in found.handovers:
        _hand_over(handover, context, native, state_dir)
    for duplicate in found.duplicates:
        context.server.delete_playlist(duplicate.playlist.id)
        logger.info("deleted %r, a copy of %r", duplicate.playlist.name, duplicate.kept.name)


def _hand_over(
    handover: Handover, context: Context, native: NativePlaylists, state_dir: Path
) -> None:
    """Seed the state, then end the file sync and mark it; take the state back on failure.

    Taken back only if the playlist does not carry the marker after all: a write
    the server applied but whose answer was lost leaves it marked, and a marked
    playlist with no state is one the sync cannot round-trip.
    """
    slug = handover.manifest.stem
    state_path = state.path_for(state_dir, slug)
    playlist = handover.playlist
    seeded = State(pushed=handover.pushed, playlist_id=playlist.id, name=playlist.name)
    state.save(state_path, seeded)
    try:
        native.hand_over(playlist.id, comment_for(slug, handover.manifest.name))
    except BaseException:
        if not _marked_now(context, slug, playlist.id):
            state_path.unlink(missing_ok=True)
        raise
    logger.info("handed %r over to manifests/%s", playlist.name, handover.manifest.name)


def _marked_now(context: Context, slug: str, playlist_id: str) -> bool:
    """Whether the server, asked again, has this playlist carrying the marker."""
    from deadwax.sync.subsonic import NavidromeError

    try:
        summaries = context.server.playlists()
    except NavidromeError:
        return False
    return any(
        summary.id == playlist_id and carries_marker(summary.comment, marker_for(slug))
        for summary in summaries
    )
