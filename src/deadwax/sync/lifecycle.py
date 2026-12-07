"""Playlists that appear in the app, or disappear from it.

``deadwax sync --watch`` keeps every marked playlist in step with its manifest.
This is what it does with the rest of the owner's playlists, and with a
manifest whose playlist is no longer there.

*Created in the app by the owner: adopted.* Its songs become a new manifest,
``manifests/<slug>.json``, committed, and the playlist's comment gets the
marker that makes it that manifest's from then on. Never adopted is a playlist
something other than the owner fills: one the server reports ``readonly`` —
smart, file-synced from a rendered ``.m3u8``, or another account's — a smart
one, one auto-imported from a file, and one whose name matches a pattern the
playlist generators' names fall under. Nor is one whose slug a manifest
already has: that is a name clash for the owner to settle, and settling it by
guessing would put one playlist's songs into another's manifest. Nor is the
delete queue of :mod:`deadwax.sync.deletion`. A banned song in an adopted
playlist is left out of its manifest, as a round trip leaves it out.

*Renamed in the app:* the round trip's, in :mod:`deadwax.sync.runner`.

*Deleted in the app: archived.* The manifest moves to ``manifests/archive/``
with ``git mv``, and the move is committed. Every run over the manifests reads
``manifests/*.json`` and nothing below it, so an archived manifest is neither
synced nor rendered, and moving it back restores it. Its sync state is kept
beside the archive and comes back with that manifest, moved back unchanged, so
a playlist found gone that turns out not to be is synced again from where it
was, and ``deadwax sync --once <name>`` makes one that is really gone again.
A playlist still marked for a manifest that is not there is reported, never
synced or adopted.

*Losing the server is not a deletion.* A manifest is archived only once two
consecutive rounds agree its playlist is gone, so one ``getPlaylists`` that
leaves it out — a scan, a restart — archives nothing. A playlist answering with
no songs is still there, and is refilled rather than archived. And a server
missing more than half of the synced playlists at once — wiped, restored, or
asked with the wrong account — stops the watch before it changes anything;
``sync --push-all`` puts them all back.
"""

from __future__ import annotations

import fnmatch
import logging
from dataclasses import replace
from typing import TYPE_CHECKING

from deadwax.snapshot import manifest
from deadwax.snapshot.manifest import SOURCE_NAVIDROME, Manifest, ManifestError
from deadwax.sync import state
from deadwax.sync.runner import (
    MARKER_PREFIX,
    RADIO_MARKER_PREFIX,
    Outcome,
    SyncError,
    check_listed,
    comment_for,
    listed,
    map_pulled,
    marker_for,
    still_there,
    templates_for,
)
from deadwax.sync.state import State
from deadwax.sync.subsonic import NavidromeError

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence
    from pathlib import Path

    from deadwax.sync.repository import Repository
    from deadwax.sync.runner import Context
    from deadwax.sync.subsonic import PlaylistSummary, Subsonic

#: Where a deleted playlist's manifest goes, beside the manifests.
ARCHIVE_DIR = state.ARCHIVE_DIR

#: The fewest synced playlists among which losing most can be told from deleting one.
LOSS_NEEDS_SYNCED = 2

#: How Navidrome comments a playlist it imported from a file. Such a playlist
#: is the rendered copy of a manifest, not one the owner made; the server
#: reports it ``readonly`` too, and this is the second, independent check.
AUTO_IMPORTED = "Auto-imported from "

logger = logging.getLogger(__name__)


class ServerLost(Exception):
    """Navidrome misses most of the marked playlists at once: a lost server, not deletions."""


def check_not_lost(
    paths: Sequence[Path], playlists: Sequence[PlaylistSummary], owner: str, state_dir: Path
) -> None:
    """Raise :class:`ServerLost` if more than half of the synced playlists are gone at once.

    Only a manifest this checkout has synced counts as having had a playlist;
    with none of those, an empty server is simply one nothing was pushed to.
    The owner deletes playlists one or two at a time; a server wiped, restored
    from an older backup, or asked with the wrong account loses most of them in
    one go. With a single synced playlist the two cannot be told apart, and its
    going is read as a deletion: an archive is a ``git mv``, undone by moving
    the manifest back, where stopping would leave that playlist unarchivable.
    """
    synced = [path.stem for path in paths if state.path_for(state_dir, path.stem).exists()]
    present = _markers(playlists, owner)
    gone = [
        slug
        for slug in synced
        if marker_for(slug) not in present and not _listed(slug, playlists, owner, state_dir)
    ]
    if len(synced) < LOSS_NEEDS_SYNCED or len(gone) * 2 <= len(synced):
        return
    shown = ", ".join(gone[:5]) + (", …" if len(gone) > 5 else "")
    raise ServerLost(
        f"Navidrome reports {len(gone)} of the {len(synced)} playlists the sync keeps as gone "
        f"({shown}). More than half at once is a wiped or restored server, or the wrong "
        "account in the credentials, not playlists deleted in the app, so nothing was "
        "archived, adopted or recreated, and the watch stopped. If the server lost them, "
        "'deadwax sync --push-all' recreates every one: run it before starting the watch "
        "again, which would read any still missing as deleted. If they really were deleted "
        "in the app, 'git mv' their manifests to manifests/archive/."
    )


def unclaimed(paths: Sequence[Path], playlists: Iterable[PlaylistSummary], owner: str) -> list[str]:
    """The slugs the owner's playlists are marked for that no manifest has.

    The manifest was archived while its playlist lived on, or renamed on disk.
    Such a playlist is neither synced, having no manifest, nor adopted, having
    a marker; saying so is the only way the owner hears of it.
    """
    slugs = {path.stem for path in paths}
    marked = {word.removeprefix(MARKER_PREFIX) for word in _markers(playlists, owner)}
    return sorted(marked - slugs)


def adoptable(
    playlists: Iterable[PlaylistSummary], owner: str, never_adopt: Sequence[str]
) -> list[PlaylistSummary]:
    """The owner's playlists without a marker that the owner, and nothing else, fills."""
    return [
        playlist
        for playlist in playlists
        if _owned(playlist, owner)
        and not _markers([playlist], owner)
        and not radio(playlist)
        and not generated(playlist, never_adopt)
    ]


def radio(playlist: PlaylistSummary) -> bool:
    """Whether its comment holds a radio marker: a view radio rebuilds, never a manifest's."""
    return any(word.startswith(RADIO_MARKER_PREFIX) for word in (playlist.comment or "").split())


def never_adopted_by_name(playlist: PlaylistSummary, never_adopt: Sequence[str]) -> bool:
    """Whether its name alone, matched against the never-adopt patterns, keeps it out."""
    name = (playlist.name or "").casefold()
    return any(fnmatch.fnmatchcase(name, pattern.casefold()) for pattern in never_adopt)


def generated(playlist: PlaylistSummary, never_adopt: Sequence[str]) -> bool:
    """Whether something other than the owner fills it: a rule, a file, or a plugin."""
    if playlist.readonly or playlist.valid_until is not None:
        return True
    if (playlist.comment or "").startswith(AUTO_IMPORTED):
        return True
    return never_adopted_by_name(playlist, never_adopt)


def adopt(
    playlist: PlaylistSummary,
    context: Context,
    *,
    manifest_dir: Path,
    repository: Repository,
    state_dir: Path,
) -> Outcome:
    """Write the playlist as a new manifest, mark it as that manifest's, and commit.

    As a round trip does, it writes nothing when a song cannot be identified
    or given a row, and reports which; the playlist is left unmarked, so the
    next look at it tries again.
    """
    slug = manifest.slugify(playlist.name or "") or "playlist"
    path = manifest.path_for(manifest_dir, slug)
    _check_free(playlist, path, context)
    repository.check_can_commit(path)
    pulled = context.server.playlist(playlist.id)
    catalogue = context.catalogue()
    check_listed(pulled, catalogue)
    keys, unmapped = map_pulled(pulled.songs, (), catalogue)
    if unmapped:
        return Outcome(path, unmapped=tuple(unmapped), song_ids=tuple(pulled.song_ids))
    banned_keys = context.bans().keys
    refused = tuple(sorted(key for key in keys if key in banned_keys))
    listed_keys, keys = keys, [key for key in keys if key not in banned_keys]
    others = tuple(context.manifests().values())
    templates, unbuildable = templates_for(
        set(keys), pulled, listed_keys, manifests=others, library=context.library
    )
    if unbuildable:
        return Outcome(path, unbuildable=tuple(unbuildable))
    added_at = context.stamp()
    document = Manifest(
        name=pulled.summary.name or playlist.name or slug,
        spotify_id=None,
        owner=pulled.summary.owner,
        snapshot_id=None,
        tracks=tuple(
            replace(templates[key], position=position, added_at=added_at, requested=False)
            for position, key in enumerate(keys)
        ),
        source=SOURCE_NAVIDROME,
    )
    commit = _mark_and_commit(pulled.summary, path, document, context.server, repository)
    adopted = State(pushed=tuple(keys), playlist_id=playlist.id, name=document.name)
    state.save(state.path_for(state_dir, slug), adopted)
    context.manifests()[path.name] = document
    return Outcome(
        path, adopted=True, commit=commit, song_ids=tuple(pulled.song_ids), refused=refused
    )


def archive(path: Path, *, repository: Repository, state_dir: Path) -> Outcome:
    """Move a manifest whose playlist was deleted in the app to the archive, and commit.

    Under the manifest lock, so a song requested into it meanwhile is committed
    first and moves with it, rather than being written back beside the archive.
    """
    with repository.lock():
        repository.check_can_commit(path)
        destination = _free(path.parent / ARCHIVE_DIR, path.stem)
        destination.parent.mkdir(exist_ok=True)
        commit = repository.move(path, destination, *archive_message(path, destination))
    state.archive(state_dir, path.stem, destination.read_bytes())
    return Outcome(path, archived=destination, commit=commit)


def adoption_message(slug: str, document: Manifest) -> tuple[str, str]:
    subject = f"chore(manifests): adopt {slug} from navidrome"
    if not document.tracks:
        return subject, f"Created in Navidrome as {document.name!r}, with no songs yet."
    heading = f"Created in Navidrome as {document.name!r}, with:"
    return subject, "\n".join([heading, *map(listed, document.tracks)])


def archive_message(path: Path, destination: Path) -> tuple[str, str]:
    try:
        name = repr(manifest.read(path).name)
    except ManifestError:
        name = path.stem
    moved_to = f"{path.parent.name}/{ARCHIVE_DIR}/{destination.name}"
    body = (
        f"The playlist {name} was deleted in Navidrome, and two rounds of the sync in a row "
        f"found it gone. Move {moved_to} back to {path.parent.name}/ to restore it; "
        f"'deadwax sync --once {path.stem}' then makes it a playlist again."
    )
    return f"chore(manifests): archive {path.stem}, deleted in navidrome", body


def _check_free(playlist: PlaylistSummary, path: Path, context: Context) -> None:
    """Refuse a slug a manifest, or another playlist's marker, already has."""
    if path.exists():
        raise SyncError(
            f"the playlist {playlist.name!r} is not adopted: {path} already exists. Rename "
            "the playlist in the app, and it is adopted under its new name."
        )
    if context.marked(path.stem) is not None:
        raise SyncError(
            f"the playlist {playlist.name!r} is not adopted: another playlist already "
            f"carries {marker_for(path.stem)}, with no manifest beside it. Rename one of them."
        )


def _mark_and_commit(
    playlist: PlaylistSummary,
    path: Path,
    document: Manifest,
    server: Subsonic,
    repository: Repository,
) -> str:
    """Mark the playlist, then write and commit its manifest; neither stays if the other fails.

    The write and the commit are made under the manifest lock, so they cannot
    collide with a song being requested into another manifest.
    """
    server.describe_playlist(playlist.id, comment=_marked(playlist.comment, path))
    try:
        with repository.lock():
            manifest.write(path, document)
            return repository.add(path, *adoption_message(path.stem, document))
    except Exception:
        path.unlink(missing_ok=True)
        _unmark(server, playlist, path)
        raise


def _marked(comment: str | None, path: Path) -> str:
    """The marker sentence, after whatever the owner wrote there."""
    marker = comment_for(path.stem, path.name)
    kept = (comment or "").strip()
    return f"{kept}\n\n{marker}" if kept else marker


def _unmark(server: Subsonic, playlist: PlaylistSummary, path: Path) -> None:
    try:
        server.describe_playlist(playlist.id, comment=playlist.comment or "")
    except NavidromeError as exc:
        logger.error(
            "%s: could not take %s back off the playlist %r (%s). Remove it from the "
            "playlist's comment, or the next run takes the playlist for a deleted manifest's.",
            path.stem,
            marker_for(path.stem),
            playlist.name,
            exc,
        )


def _free(directory: Path, stem: str) -> Path:
    """``<stem>.json`` in ``directory``, or ``<stem>-2.json`` and on if that is taken."""
    candidate = manifest.path_for(directory, stem)
    suffix = 2
    while candidate.exists():
        candidate = manifest.path_for(directory, f"{stem}-{suffix}")
        suffix += 1
    return candidate


def _listed(slug: str, playlists: Sequence[PlaylistSummary], owner: str, state_dir: Path) -> bool:
    """Whether the playlist last synced for ``slug`` is listed, marked or not.

    One whose marker was edited out of its comment is still there: the watch
    reports it and leaves it alone, and it is no part of a lost server.
    """
    try:
        previous = state.load(state.path_for(state_dir, slug))
    except state.StateError:
        return False
    playlist_id = previous.playlist_id if previous is not None else None
    return still_there(playlist_id, playlists, owner) is not None


def _owned(playlist: PlaylistSummary, owner: str) -> bool:
    return (playlist.owner or "").casefold() == owner.casefold()


def _markers(playlists: Iterable[PlaylistSummary], owner: str) -> set[str]:
    """Every deadwax marker the owner's playlists carry."""
    return {
        word
        for playlist in playlists
        if _owned(playlist, owner)
        for word in (playlist.comment or "").split()
        if word.startswith(MARKER_PREFIX)
    }
