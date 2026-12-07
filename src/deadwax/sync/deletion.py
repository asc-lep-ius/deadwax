"""Deleting a song from the phone: the owner adds it to the Delete playlist (#55).

One of the owner's playlists is the delete queue, named by
``DEADWAX_DELETE_PLAYLIST`` (``Delete`` by default), matched by name ignoring
case. Every client can add a song to a playlist, so this is how a song is
deleted from Tempus, the Navidrome web UI or anything else. The queue is never
a playlist in the sync's sense: it is never adopted, never given a manifest,
never pushed to, and its contents are never read as an edit. Only the owner's
playlist is the queue — another account's ``Delete`` is not read — and one
carrying a deadwax marker is a manifest's playlist and is left alone, reported.

Each ``sync --watch`` round takes every song in it through these steps, in this
order, and each step can be repeated, so a round that dies anywhere is finished
by the next one without a second commit:

1. *Identify it*, as the sync identifies any song: through the library
   listing, and Navidrome's native listing for a path Subsonic withholds, to a
   deadwax identity. One that maps to none is left in the queue and reported,
   never guessed at. So is one whose file is under no name in ``--library``:
   a ban with nothing to archive would be a ban nobody could undo by moving
   the file back. A part of a narrated book stays too (#299), and the report
   names it as one: an audiobook cannot be deleted this way.
2. *Ban it and take it out of every playlist*, as one commit: a row in
   ``banned.csv`` (:mod:`deadwax.library.banned`) and the removal of every live
   manifest row with that identity, written and committed under the checkout's
   manifest lock with both re-read once it is held. An identity already banned
   skips this step: that is a round which died after the commit.
3. *Archive the file*, every file holding the recording, by
   :func:`deadwax.library.archive.move`: same relative path, same bytes, never
   deleted. A file already in the archive is done.
4. *Clear it from the queue*, and ask Navidrome to rescan, so the song stops
   being served. The queue is read again just before it is written, so a song
   added meanwhile is kept for the next round.

A song in two of the synced playlists is pushed out of both by the same
round's round trips: the deletion runs first, and their manifests changed.

*A mass delete waits for a second reading.* More than :data:`MASS_DELETE`
songs in the queue at once is an album or a playlist added by accident as
easily as a decision, so nothing is done until the next round reads the very
same songs. That memory is in this process only: a restart reads them afresh,
and waits again.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

from deadwax.library import archive, banned, identity, layout
from deadwax.library.archive import ArchiveError
from deadwax.library.banned import Ban
from deadwax.snapshot import manifest
from deadwax.snapshot.manifest import MANIFEST_SUFFIX
from deadwax.sync.runner import MARKER_PREFIX, SyncError, listed

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence
    from pathlib import Path, PurePosixPath

    from deadwax.snapshot.manifest import Manifest, Track
    from deadwax.sync.repository import Repository
    from deadwax.sync.runner import Context
    from deadwax.sync.subsonic import PlaylistSummary, Song, Subsonic

DELETE_PLAYLIST_VARIABLE = "DEADWAX_DELETE_PLAYLIST"
DEFAULT_DELETE_PLAYLIST = "Delete"
ARCHIVE_ROOT_VARIABLE = "DEADWAX_ARCHIVE_ROOT"

#: The most songs one round deletes on a single reading.
MASS_DELETE = 20

UNIDENTIFIED = (
    "no MusicBrainz ID a manifest carries, no ISRC, and no deadwax key in its file name, so "
    "nothing says which recording it is"
)

AUDIOBOOK_PART = (
    "an audiobook part, from the audiobook library: audiobooks cannot be deleted through this "
    "playlist, so it stays here. Take it out of the playlist"
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Deleted:
    """A song banned, out of every playlist, archived and out of the queue."""

    song: Song
    ban: Ban
    #: The commit of the ban, or ``None`` if an earlier round made it.
    commit: str | None
    #: The manifests it was taken out of, by slug.
    removed_from: tuple[str, ...] = ()


@dataclass(frozen=True)
class Left:
    """A song left in the queue, and why."""

    song: Song
    reason: str


@dataclass(frozen=True)
class Emptied:
    """What one round did with the delete queue."""

    name: str
    deleted: tuple[Deleted, ...] = ()
    left: tuple[Left, ...] = ()
    #: More than :data:`MASS_DELETE` songs, seen for the first time: nothing done.
    held: tuple[Song, ...] = ()
    archive_root: Path | None = None

    @property
    def standing(self) -> tuple[str, ...]:
        """What stays true round after round while nobody acts: reported once."""
        return (
            *(f"left {entry.song.id}: {entry.reason}" for entry in self.left),
            *(f"held {song.id}" for song in self.held),
        )


class Queue:
    """The owner's delete-queue playlist, and what a round does with its songs."""

    def __init__(self, name: str, archive_root: Path) -> None:
        self.name = name.strip()
        self.archive_root = archive_root
        #: The songs a round held back as a mass delete, for the next to compare.
        self._held: frozenset[str] | None = None

    def is_queue(self, playlist: PlaylistSummary, owner: str) -> bool:
        """Whether this is the owner's playlist by the queue's name, marked or not."""
        return (playlist.owner or "").casefold() == owner.casefold() and (
            playlist.name or ""
        ).strip().casefold() == self.name.casefold()

    def find(self, playlists: Iterable[PlaylistSummary], owner: str) -> PlaylistSummary | None:
        """The queue, or ``None`` if the owner has none. Two of them, or a marked one, raise."""
        matches = [p for p in playlists if self.is_queue(p, owner) and not _generated(p)]
        if len(matches) > 1:
            ids = ", ".join(playlist.id for playlist in matches)
            raise SyncError(
                f"{len(matches)} of {owner}'s playlists are called {self.name!r} ({ids}), so "
                "none of them is read as the delete queue. Rename all but one."
            )
        if not matches:
            return None
        found = matches[0]
        if any(word.startswith(MARKER_PREFIX) for word in (found.comment or "").split()):
            raise SyncError(
                f"the playlist {found.name!r} carries a deadwax marker, so it is a manifest's "
                "playlist and not the delete queue; nothing in it was deleted. Archive that "
                f"manifest and take the marker out of the comment, or set "
                f"{DELETE_PLAYLIST_VARIABLE} to another name."
            )
        return found

    def round(self, context: Context, repository: Repository) -> Emptied | None:
        """Delete every song in the queue. ``None`` if there is no queue, or it is empty."""
        found = self.find(context.playlists(), context.server.user)
        songs = _distinct(context.server.playlist(found.id).songs) if found else []
        if found is None or not songs:
            self._held = None
            return None
        ids = frozenset(song.id for song in songs)
        if len(ids) > MASS_DELETE and ids != self._held:
            self._held = ids
            return Emptied(self.name, held=tuple(songs))
        self._held = None
        deleting = _Deleting(context, repository, self.archive_root)
        outcomes = [deleting.one(song) for song in songs]
        deleted = tuple(outcome for outcome in outcomes if isinstance(outcome, Deleted))
        left = tuple(outcome for outcome in outcomes if isinstance(outcome, Left))
        if deleted:
            _clear(context.server, found.id, {entry.song.id for entry in deleted})
            context.server.start_scan()
        return Emptied(self.name, deleted, left, archive_root=self.archive_root)


class _Deleting:
    """One round's deletions: the listing, the library's files, and the checkout."""

    def __init__(self, context: Context, repository: Repository, archive_root: Path) -> None:
        self._context = context
        self._repository = repository
        self._library_root = context.library.root
        self._archive_root = archive_root
        self._files: dict[str, list[Path]] | None = None

    def one(self, song: Song) -> Deleted | Left:
        catalogue = self._context.catalogue()
        if song.id not in catalogue:
            return Left(song, "it is missing from Navidrome's song listing; tried again next round")
        keys = catalogue.identities(song.id)
        if not keys:
            parts = self._context.audiobook_parts()
            return Left(song, AUDIOBOOK_PART if parts and song.id in parts.ids else UNIDENTIFIED)
        # Every identity the song answers to is the song: banning one would leave
        # a manifest row under another whose file had just been archived, which
        # acquire would fetch again. An identity already banned is a round that
        # died after the commit; the rows it removed may be what named the other
        # keys, so a round that finds some of them banned bans only the rest.
        bans = self._context.bans()
        standing = [ban for key in keys if (ban := bans.get(key)) is not None]
        commit, removed_from = None, ()
        if len(standing) < len(keys):
            held = {relative: None for ban in standing for relative in ban.archived}
            files = list(dict.fromkeys([*self._holding(keys), *held]))
            if not files:
                return Left(
                    song,
                    f"it is {', '.join(keys)}, and no file under {self._library_root} holds it, "
                    "so there is nothing to archive. Check --library, and that the disk is "
                    "mounted.",
                )
            standing, commit, removed_from = self._ban(song, keys, files)
        ban = standing[0]
        for relative in dict.fromkeys(path for each in standing for path in each.archived):
            try:
                archive.move(self._library_root, self._archive_root, relative)
            except ArchiveError as exc:
                done = f"banned in {commit}" if commit else "banned by an earlier round"
                return Left(song, f"{done}, but not archived: {exc}. Tried again next round.")
        return Deleted(song, ban, commit, removed_from)

    def _holding(self, keys: Sequence[str]) -> list[PurePosixPath]:
        """Every library file named for any of the song's identities, relative to the library."""
        if self._files is None:
            self._files = {}
            for path in layout.audio_files(self._library_root):
                if (named := layout.key_of(path)) is not None:
                    self._files.setdefault(named, []).append(path)
        found = dict.fromkeys(path for key in keys for path in self._files.get(key, ()))
        return [archive.relative_to_library(self._library_root, path) for path in found]

    def _ban(
        self, song: Song, keys: Sequence[str], files: Sequence[PurePosixPath]
    ) -> tuple[list[Ban], str | None, tuple[str, ...]]:
        """Ban every one of ``keys`` and take them out of every manifest, in one commit.

        Under the lock, with ``banned.csv`` re-read once it is held. Returns the
        bans in ``keys``' order, the commit, and the manifests the song left. A
        key another process banned while this one waited is returned as it is.
        """
        path = self._context.banned_path
        with self._repository.lock():
            loaded = banned.load(path)
            missing = [key for key in keys if key not in loaded]
            if not missing:
                return [ban for key in keys if (ban := loaded.get(key))], None, ()
            changes = _removals(self._context.manifest_dir, frozenset(keys))
            for change in changes:
                self._repository.check_can_commit(change.path)
            self._repository.check_can_commit(path)
            when = self._context.stamp()
            made = {key: _ban_for(song, key, files, changes, when) for key in missing}
            commit = _write_and_commit(path, list(made.values()), changes, self._repository)
        self._context.forget()
        bans = [made.get(key) or loaded.get(key) for key in keys]
        return [ban for ban in bans if ban], commit, tuple(change.path.stem for change in changes)


@dataclass(frozen=True)
class _Removal:
    """One manifest that holds the deleted recording, before and after."""

    path: Path
    original: bytes
    document: Manifest
    keys: frozenset[str]
    removed: tuple[Track, ...]

    @property
    def without(self) -> Manifest:
        kept = [track for track in self.document.tracks if identity.key_for(track) not in self.keys]
        return replace(
            self.document,
            tracks=tuple(replace(track, position=index) for index, track in enumerate(kept)),
        )


def _removals(manifest_dir: Path, keys: frozenset[str]) -> list[_Removal]:
    """Every live manifest holding any of ``keys``. One that cannot be read stops the deletion."""
    found: list[_Removal] = []
    for path in sorted(manifest_dir.glob(f"*{MANIFEST_SUFFIX}")):
        original = path.read_bytes()
        document = manifest.read(path)
        removed = tuple(track for track in document.tracks if identity.key_for(track) in keys)
        if removed:
            found.append(_Removal(path, original, document, keys, removed))
    return found


def _ban_for(
    song: Song, key: str, files: Sequence[PurePosixPath], changes: Sequence[_Removal], when: str
) -> Ban:
    """The row to ban ``key`` with: named as a manifest names it, or as Navidrome does."""
    rows = (track for change in changes for track in change.removed)
    row = next((track for track in rows if identity.key_for(track) == key), None)
    mbid = (row.musicbrainz_recording_id if row else None) or song.musicbrainz_id
    return Ban(
        key=key,
        isrc=None if identity.is_local(key) else key,
        mbid=mbid,
        title=(row.title if row else None) or song.title or "",
        artists=(row.artists if row else ()) or song.artists,
        banned_at=when,
        archived=tuple(files),
    )


def _write_and_commit(
    path: Path, bans: Sequence[Ban], changes: Sequence[_Removal], repository: Repository
) -> str:
    """Write the bans and the removals and commit them, or put every file back as it was."""
    original = path.read_bytes() if path.exists() else None
    text = banned.with_ban(path, *bans)
    try:
        for change in changes:
            manifest.write(change.path, change.without)
        banned.write(path, text)
        return repository.commit_files(
            [*(change.path for change in changes), path], *commit_message(bans, changes)
        )
    except BaseException:
        for change in changes:
            change.path.write_bytes(change.original)
        if original is None:
            path.unlink(missing_ok=True)
        else:
            path.write_bytes(original)
        raise


def commit_message(bans: Sequence[Ban], changes: Sequence[_Removal]) -> tuple[str, str]:
    ban = bans[0]
    artists = ", ".join(ban.artists) or "unknown artist"
    subject = f"chore(manifests): delete {ban.title or 'untitled'} — {artists}"
    if changes:
        heading = "Added to the Delete playlist in Navidrome, so removed from every playlist:"
        lines = [
            f"{change.path.stem}:\n{listed(track)}"
            for change in changes
            for track in change.removed
        ]
        removal = "\n".join([heading, *lines])
    else:
        removal = "Added to the Delete playlist in Navidrome. No playlist held it."
    files = "\n".join(f"  {relative}" for relative in ban.archived)
    keys = ", ".join(each.key for each in bans)
    rows = "row" if len(bans) == 1 else f"{len(bans)} rows, one per identity"
    paragraphs = [
        removal,
        f"Banned in {banned.BANNED_NAME} as {keys} ({rows}), so it is never downloaded, "
        "requested or added back. Its file moves from the library to the archive, at the "
        f"same path:\n{files}",
        f"To undo: {_undo(bans)}. This commit has the rows it took out.",
    ]
    return subject, "\n\n".join(paragraphs)


def _undo(bans: Sequence[Ban]) -> str:
    """One ban's undo, or the same steps naming every row a multi-identity ban wrote."""
    if len(bans) == 1:
        return bans[0].undo()
    keys = ", ".join(ban.key for ban in bans)
    files = ", ".join(str(path) for path in bans[0].archived) or "its file"
    return (
        f"delete the {keys} rows from {banned.BANNED_NAME}, move {files} from the archive back "
        "into the library at the same path, and add it to the playlists you want it in"
    )


def report(emptied: Emptied) -> None:
    """Log what the round did with the queue, and what it left there and why."""
    for entry in emptied.deleted:
        where = ", ".join(entry.removed_from) or "no playlist"
        logger.info(
            "deleted %s: banned%s, taken out of %s, its file moved to %s",
            entry.ban.describe(),
            f" in {entry.commit}" if entry.commit else " by an earlier round",
            where,
            emptied.archive_root,
        )
    if emptied.held:
        logger.warning(
            "%d songs are in the %r playlist at once, more than %d. That is as likely an "
            "album or a playlist added by accident as a decision, so nothing was deleted: the "
            "next round deletes them if it finds the very same songs there. Take out the ones "
            "you want to keep.\n%s",
            len(emptied.held),
            emptied.name,
            MASS_DELETE,
            "\n".join(f"  {song.describe()}" for song in emptied.held),
        )
    if emptied.left:
        logger.warning(
            "%d song(s) are left in the %r playlist, not deleted:\n%s",
            len(emptied.left),
            emptied.name,
            "\n".join(f"  {entry.song.describe()} — {entry.reason}" for entry in emptied.left),
        )


def _clear(server: Subsonic, playlist_id: str, done: set[str]) -> None:
    """Take the deleted songs out of the queue, as it is now: a song added since stays."""
    now = server.playlist(playlist_id).song_ids
    keeping = [song_id for song_id in now if song_id not in done]
    if keeping != now:
        server.replace_songs(playlist_id, keeping)


def _distinct(songs: Iterable[Song]) -> list[Song]:
    """Each song once, in the queue's order."""
    first: dict[str, Song] = {}
    for song in songs:
        first.setdefault(song.id, song)
    return list(first.values())


def _generated(playlist: PlaylistSummary) -> bool:
    """A smart or file-synced playlist: filled by something other than the owner."""
    return bool(playlist.readonly) or playlist.valid_until is not None
