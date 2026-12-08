"""One round trip between a manifest and its Navidrome playlist.

Pull, merge, write and commit, then push — in that order. A run never
overwrites a playlist somebody was editing on their phone: it pushes only
after it has pulled, and only if the playlist still holds exactly what the merge
was computed against when the push is about to happen. Nor does it overwrite a
manifest something else wrote meanwhile — a ``snapshot``, a hand edit, a song
requested from the phone: it writes only if the file still holds what the merge
read, and otherwise leaves it for the next round, which merges the new version.
The comparison, the write and the commit are made under the checkout's manifest
lock, which ``request`` takes too, so a requested row cannot land between them.
A ``snapshot`` or a hand edit does not take it, and one landing in that moment
is committed with the sync's change.

The playlist is found by the marker ``deadwax:<slug>`` in its comment and by
nothing else. Navidrome 0.64.0 re-encoded every internal ID, so an ID kept
from an earlier run is a hint at best.

*A mapping failure is never a removal.* Every song in the pulled playlist must
come back as a deadwax identity — through the song IDs this run resolved for
the push, or through the identity chain — before anything is written. One that
does not is reported by position, and the manifest is neither written nor
committed, because the alternative is reading "could not tell what this is" as
"somebody took it out".

*Nor is a banned song an addition.* A song the owner deleted (#55) and that
is added to a playlist again — a copy some other checkout downloaded, or one
added before the deletion's rescan — is not carried into the manifest, and the
push leaves it out of the playlist. ``banned.csv`` is read once a pass.

*Nor is a loss.* :mod:`deadwax.sync.losses` names the three things that look
like somebody taking songs out and are not. A song whose file left the library
stays in the manifest and out of the playlist; a playlist answering with no
songs is refilled from the manifest; a removal of more than half the playlist
waits for a second reading.

A playlist renamed in the app renames its manifest: the ``name`` field
changes, in the same commit as the round's edits, and the file keeps its name.
Only the playlist's renames are carried; a manifest renamed on disk keeps its
new name and leaves the playlist's alone.

A playlist that is gone is recreated from the manifest by a run that names the
manifest, and the manifest is left as it is. Archiving the manifest of one
deleted in the app, and adopting one created there, is :mod:`deadwax.sync.lifecycle`'s.
"""

from __future__ import annotations

import logging
from collections import Counter
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from deadwax.library import banned, identity
from deadwax.snapshot import manifest
from deadwax.snapshot.manifest import ManifestError
from deadwax.sync import losses, state
from deadwax.sync.identify import Catalogue
from deadwax.sync.merge import Merge, additions, banned_additions, merge, without_additions
from deadwax.sync.rows import Unbuildable, template_for
from deadwax.sync.state import State

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
    from pathlib import Path

    from deadwax.snapshot.manifest import Manifest, Track
    from deadwax.sync.audiobooks import AudiobookLibrary, Parts
    from deadwax.sync.listening import Listening
    from deadwax.sync.repository import Repository
    from deadwax.sync.rows import Library
    from deadwax.sync.subsonic import NavidromeError, Playlist, PlaylistSummary, Song, Subsonic

MARKER_PREFIX = "deadwax:"

#: The prefix of the marker a radio playlist carries, ``deadwax-radio:<slot>``.
#: It lives here because the sync must recognise it and must not import
#: ``radio``. It does not begin with :data:`MARKER_PREFIX`, so a radio playlist
#: is never read as a manifest's.
RADIO_MARKER_PREFIX = "deadwax-radio:"

NOT_IN_NAVIDROME = "not in Navidrome's library yet"
NO_IDENTITY = "the row has no ISRC, title or artist to identify it by"

logger = logging.getLogger(__name__)


class SyncError(Exception):
    """The round trip stopped before changing anything it could not stand behind."""


@dataclass(frozen=True)
class Resolved:
    """One manifest row, and the song that stands for it on the server, if any."""

    track: Track
    key: str | None
    song_id: str | None


@dataclass(frozen=True)
class Unmapped:
    """A song in the playlist that nothing could identify."""

    position: int
    song: Song
    #: A part of a narrated book, served from the audiobook library (#298).
    audiobook: bool = False


@dataclass(frozen=True)
class Outcome:
    """What one round trip did."""

    path: Path
    created: bool = False
    #: How many songs were pushed, or ``None`` if the playlist was left alone.
    pushed: int | None = None
    commit: str | None = None
    merged: Merge | None = None
    #: Rows left out of the playlist, with why. They stay in the manifest.
    pending: tuple[tuple[Track, str], ...] = ()
    unmapped: tuple[Unmapped, ...] = ()
    unbuildable: tuple[Unbuildable, ...] = ()
    #: The playlist changed between the pull and the push, so nothing was pushed.
    raced: bool = False
    #: Songs had been pushed and the playlist answered with none: refilled.
    refilled: bool = False
    #: The rows a removal of more than half the playlist would take out. Nothing
    #: was changed; the next round applies it if it reads the same.
    held: tuple[Track, ...] = ()
    #: The manifest changed on disk during the round trip, so nothing was written.
    manifest_changed: bool = False
    #: The song IDs the playlist holds once the round trip is done, if known.
    song_ids: tuple[str, ...] | None = None
    #: Copies kept in the manifest and left out of the playlist until their
    #: file is back in the library.
    withheld: tuple[str, ...] = ()
    #: The name the manifest took from the playlist, renamed in the app.
    renamed: str | None = None
    #: The manifest was written from a playlist the owner created in the app.
    adopted: bool = False
    #: Where the manifest of a playlist deleted in the app was moved to.
    archived: Path | None = None
    #: Banned identities added to the playlist and kept out of the manifest.
    refused: tuple[str, ...] = ()
    #: Why no unmapped song could be told to be an audiobook part, if none could.
    audiobooks_unknown: str | None = None

    @property
    def again(self) -> bool:
        """Whether the next round must take this manifest up whatever it sees."""
        return self.raced or self.manifest_changed or bool(self.held)

    @property
    def waiting(self) -> bool:
        """Whether a row can become pushable with neither side changing: a file arriving."""
        return bool(self.withheld) or any(reason == NOT_IN_NAVIDROME for _, reason in self.pending)


def marker_for(slug: str) -> str:
    return f"{MARKER_PREFIX}{slug}"


def carries_marker(comment: str | None, marker: str) -> bool:
    """Whether the marker is a whole word of the comment: ``chill`` is not ``chill-2``."""
    return comment is not None and marker in comment.split()


def comment_for(slug: str, filename: str) -> str:
    return (
        f"{marker_for(slug)} · kept in sync with manifests/{filename} by deadwax. "
        "Edits made here are carried into the manifest."
    )


@dataclass(frozen=True)
class _Trip:
    """What every step of one round trip needs."""

    path: Path
    #: The manifest's bytes as this round trip read them.
    original: bytes
    server: Subsonic
    repository: Repository
    library: Library
    state_path: Path
    #: This manifest first, then every other readable one beside it.
    manifests: tuple[Manifest, ...]
    catalogue: Catalogue
    listening: Listening | None = None
    #: Identities ``banned.csv`` names: never carried in from the playlist.
    banned: frozenset[str] = frozenset()

    @property
    def document(self) -> Manifest:
        return self.manifests[0]


class Context:
    """What every round trip in one pass over the manifests shares.

    One ``getPlaylists``, one reading of every manifest and at most one listing
    of the library per pass, however many manifests it syncs — and the listing
    only once some round trip asks for it, since it is the expensive call.
    The audiobook library's parts are listed once a pass too, with the library
    and before any song is identified, so a part is never mapped whatever its
    file carries (#300).
    The plays heard in the pass are recorded by :meth:`record_plays`, once it
    is over.
    """

    def __init__(
        self,
        manifest_dir: Path,
        *,
        server: Subsonic,
        native: Callable[[], Mapping[str, str]] | None,
        repository: Repository,
        state_dir: Path,
        library: Library,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
        listening: Listening | None = None,
        audiobooks: AudiobookLibrary | None = None,
    ) -> None:
        self.server = server
        self._audiobooks = audiobooks
        self._parts: Parts | None = None
        #: Whether the parts were found not to be the music library's songs.
        self._parts_checked = False
        self._manifest_dir = manifest_dir
        self._listening = listening
        self._native = native
        self._repository = repository
        self._state_dir = state_dir
        self._library = library
        self._now = now
        self._playlists: list[PlaylistSummary] | None = None
        self._manifests: dict[str, Manifest] | None = None
        self._catalogue: Catalogue | NavidromeError | None = None
        self._bans: banned.Bans | None = None

    @property
    def manifest_dir(self) -> Path:
        return self._manifest_dir

    @property
    def banned_path(self) -> Path:
        """``banned.csv``, at the root of the checkout the manifests are committed in."""
        return self._repository.root / banned.BANNED_NAME

    def bans(self) -> banned.Bans:
        """``banned.csv``, read once a pass. A malformed one fails every round trip."""
        if self._bans is None:
            self._bans = banned.load(self.banned_path)
        return self._bans

    def forget(self) -> None:
        """Read the manifests and the bans again: a deletion just rewrote them."""
        self._bans = None
        self._manifests = None

    def playlists(self) -> list[PlaylistSummary]:
        if self._playlists is None:
            self._playlists = self.server.playlists()
        return self._playlists

    def marked(self, slug: str) -> PlaylistSummary | None:
        """The owner's playlist carrying this manifest's marker, or ``None``."""
        return find_marked(self.playlists(), self.server.user, slug)

    def sync(self, path: Path) -> Outcome:
        """Carry the playlist's edits into the manifest, and the manifest's into the playlist."""
        # The bytes before the parse: a write landing between the two then
        # fails the comparison before the write, rather than being written over.
        try:
            original = path.read_bytes()
        except OSError as exc:
            raise ManifestError(f"could not read {path}: {exc}") from exc
        document = manifest.read(path)
        self._repository.check_can_commit(path)
        state.unarchive(self._state_dir, path.stem, original)
        state_path = state.path_for(self._state_dir, path.stem)
        previous = state.load(state_path)
        found = self.marked(path.stem)
        others = [other for name, other in self.manifests().items() if name != path.name]
        catalogue = self.catalogue()
        # Only a playlist that exists can be emptied by a failed listing. One not
        # made yet is made empty and fills as songs arrive, which is the fresh
        # install's first round: nothing downloaded, nothing listed (#149).
        if len(catalogue) == 0 and document.tracks and found is not None:
            if _never_filled(previous, found):
                # Made empty by this sync and still waiting for the first song to be
                # downloaded: a fresh install's normal state, not a failed listing.
                resolved = resolve(document.tracks, catalogue, ())
                return Outcome(path, pending=_pending(resolved))
            raise SyncError(
                "Navidrome listed no songs at all, so nothing in the manifest could be placed. "
                "Nothing was pushed: a playlist emptied by a failed listing is not a sync."
            )
        trip = _Trip(
            path,
            original,
            self.server,
            self._repository,
            self._library,
            state_path,
            (document, *others),
            catalogue,
            self._listening,
            self.bans().keys,
        )
        if found is None:
            _check_unmarked(path.stem, previous, self.playlists(), self.server.user)
            # Rare enough to check every time: never make a playlist the books' name emptied.
            self._check_parts()
            return _create(trip)
        _note_new_id(path.stem, previous, found)
        outcome = _round_trip(trip, found.id, previous, added_at=self.stamp())
        if outcome.commit is not None:
            self.manifests()[path.name] = manifest.read(path)
        if outcome.unmapped and (parts := self.audiobook_parts()) is not None:
            from deadwax.sync.audiobooks import classify

            outcome = classify(outcome, parts)
        if any(entry.audiobook for entry in outcome.unmapped) or outcome.waiting:
            self._check_parts()
        return outcome

    def _check_parts(self) -> None:
        """Raise :class:`~deadwax.sync.audiobooks.WrongLibrary` if the parts are music files.

        Asked before a playlist is made, and once a round names a part or finds
        a row missing, which is what the music library named for the books looks
        like and which has already listed every real path, so costs no request.
        """
        parts = self._parts
        if self._parts_checked or self._audiobooks is None or not parts or not parts.ids:
            return
        from deadwax.sync.audiobooks import check_named

        check_named(self._audiobooks.name, parts, self.catalogue().named_by_deadwax)
        self._parts_checked = True

    def audiobook_parts(self) -> Parts | None:
        """The audiobook library's parts, listed once a pass; ``None`` with no library to ask."""
        if self._parts is None and self._audiobooks is not None:
            self._parts = self._audiobooks.parts(self.server)
        return self._parts

    @property
    def library(self) -> Library:
        return self._library

    def stamp(self) -> str:
        """Now, as the ``added_at`` of a row this pass adds."""
        return _stamp(self._now())

    def manifests(self) -> dict[str, Manifest]:
        """Every readable manifest in the directory: where added rows are copied from."""
        if self._manifests is None:
            self._manifests = {}
            for path in sorted(self._manifest_dir.glob(f"*{manifest.MANIFEST_SUFFIX}")):
                try:
                    self._manifests[path.name] = manifest.read(path)
                except ManifestError as exc:
                    logger.debug("not copying rows from %s: %s", path, exc)
        return self._manifests

    def record_plays(self) -> None:
        """Record the plays heard in this pass, mapped as the pass mapped their songs."""
        if self._listening is not None:
            listed = self._catalogue if isinstance(self._catalogue, Catalogue) else None
            self._listening.record(listed)

    def catalogue(self) -> Catalogue:
        """The library listing, fetched once. A failed one fails the rest of the pass too.

        So does an audiobook library that could not be listed: which songs are
        parts cannot be told then, and a part must never be mapped (#300). A
        library Navidrome does not list holds no parts, and fails nothing.
        """
        from deadwax.sync.subsonic import NavidromeError

        if isinstance(self._catalogue, NavidromeError):
            raise self._catalogue
        if self._catalogue is None:
            by_mbid = _by_mbid(list(self.manifests().values()))
            try:
                parts = self.audiobook_parts()
                if parts is not None and parts.failed:
                    raise NavidromeError(parts.unknown)
                self._catalogue = Catalogue(
                    self.server.songs(),
                    by_mbid=by_mbid,
                    native=self._native,
                    parts=parts.ids if parts is not None else (),
                )
            except NavidromeError as exc:
                self._catalogue = exc
                raise
        return self._catalogue


def sync_once(
    path: Path,
    *,
    server: Subsonic,
    native: Callable[[], Mapping[str, str]] | None,
    repository: Repository,
    state_dir: Path,
    library: Library,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
    listening: Listening | None = None,
    audiobooks: AudiobookLibrary | None = None,
) -> Outcome:
    """One manifest's round trip, creating its playlist if there is none."""
    context = Context(
        path.parent,
        server=server,
        native=native,
        repository=repository,
        state_dir=state_dir,
        library=library,
        now=now,
        listening=listening,
        audiobooks=audiobooks,
    )
    try:
        return context.sync(path)
    finally:
        context.record_plays()


def _round_trip(trip: _Trip, playlist_id: str, previous: State | None, *, added_at: str) -> Outcome:
    """Pull, merge, write and commit, then push."""
    pulled = trip.server.playlist(playlist_id)
    check_listed(pulled, trip.catalogue)
    prefer = set(pulled.song_ids)
    resolved = resolve(trip.document.tracks, trip.catalogue, prefer)
    pulled_keys, unmapped = map_pulled(pulled.songs, resolved, trip.catalogue)
    if unmapped:
        return Outcome(trip.path, unmapped=tuple(unmapped))
    if trip.listening is not None:
        trip.listening.learn(pulled.songs, pulled_keys)
    if previous is not None:
        base, withheld = previous.pushed, previous.withheld
    else:
        base, withheld = _adopt(pulled_keys, resolved, trip.path.stem), ()
    refused = banned_additions(base, pulled_keys, trip.banned)
    last_name = previous.name if previous is not None else None
    if base and not pulled_keys:
        # Songs were pushed and none are there: the server lost them, and an
        # owner emptying a playlist is not told apart from that, so the
        # manifest is what fills it again.
        refilling = Outcome(trip.path, refilled=True, pending=_pending(resolved), withheld=withheld)
        kept = State(pushed=(), playlist_id=playlist_id, withheld=withheld, name=last_name)
        return _push(trip, pulled, resolved, refilling, kept)
    merging = without_additions(pulled_keys, refused)
    added = additions(base, merging)
    templates, unbuildable = templates_for(
        added, pulled, pulled_keys, manifests=trip.manifests, library=trip.library
    )
    if unbuildable:
        return Outcome(trip.path, unbuildable=tuple(unbuildable))
    merged = merge(
        trip.document.tracks,
        base=base,
        pulled=merging,
        templates=templates,
        added_at=added_at,
        gone=_gone(base, merging, trip),
    )
    held = _hold(trip, playlist_id, merged, base, previous)
    if held is not None:
        return held
    withheld = losses.withheld(
        withheld, base=base, pulled=pulled_keys, merged=merged, library=trip.library
    )
    renamed = renamed_to(trip.document.name, pulled.summary.name, last_name)
    outcome = _settle(trip, pulled, pulled_keys, merged, resolved, withheld, renamed)
    return replace(outcome, refused=tuple(sorted(refused.elements()))) if refused else outcome


def renamed_to(current: str, pulled: str | None, last: str | None) -> str | None:
    """The playlist's new name, if it was renamed in the app since the sync last read it.

    A name the playlist still has from then means the manifest is the side
    that changed, and is left alone. With no name recorded, the playlist's
    wins, as its order does when both sides moved.
    """
    if not pulled or pulled in (current, last):
        return None
    return pulled


def _settle(
    trip: _Trip,
    pulled: Playlist,
    pulled_keys: Sequence[str],
    merged: Merge,
    resolved: Sequence[Resolved],
    withheld: tuple[str, ...],
    renamed: str | None,
) -> Outcome:
    """Write and commit the merge and any rename, move the base to what was pulled, then push."""
    commit = None
    if merged.changed or renamed is not None:
        document = replace(trip.document, tracks=merged.tracks, name=renamed or trip.document.name)
        message = commit_message(trip.path.stem, merged, renamed=_renaming(trip, renamed))
        with trip.repository.lock():
            if trip.path.read_bytes() != trip.original:
                return Outcome(trip.path, manifest_changed=True)
            commit = write_and_commit(trip.path, document, trip.repository, message)
        resolved = resolve(document.tracks, trip.catalogue, set(pulled.song_ids))
    # The manifest now holds the playlist as pulled, so that is the base from
    # here on -- saved before the push, which can race the phone or fail. Left
    # at the push before last, the next run would replay edits the manifest
    # already carries: a kept duplicate removed twice, a later removal undone.
    saved = State(
        pushed=tuple(pulled_keys),
        playlist_id=pulled.summary.id,
        withheld=withheld,
        name=pulled.summary.name,
    )
    state.save(trip.state_path, saved)
    outcome = Outcome(
        trip.path,
        commit=commit,
        merged=merged,
        pending=_pending(resolved),
        withheld=withheld,
        renamed=renamed,
    )
    return _push(trip, pulled, resolved, outcome, saved)


def _renaming(trip: _Trip, renamed: str | None) -> tuple[str, str] | None:
    return None if renamed is None else (trip.document.name, renamed)


def _gone(base: Sequence[str], pulled: Sequence[str], trip: _Trip) -> set[str]:
    try:
        return losses.gone(base, pulled, trip.library, trip.catalogue)
    except losses.LibraryMissing as exc:
        raise SyncError(
            f"no audio files under {exc}, so a song taken out of the playlist cannot be told "
            "from one whose file is gone. Nothing was synced: check --library, and that the "
            "disk is mounted."
        ) from exc


def _hold(
    trip: _Trip, playlist_id: str, merged: Merge, base: Sequence[str], previous: State | None
) -> Outcome | None:
    """Hold back a round taking out more than half the playlist, unless the last one agreed."""
    removing = losses.held_removal(merged, base, previous.held if previous else None)
    if removing is None:
        return None
    held = State(
        pushed=tuple(base),
        playlist_id=playlist_id,
        held=removing,
        withheld=previous.withheld if previous else (),
        name=previous.name if previous else None,
    )
    state.save(trip.state_path, held)
    return Outcome(trip.path, held=merged.removed)


def _push(
    trip: _Trip, pulled: Playlist, resolved: Sequence[Resolved], outcome: Outcome, kept: State
) -> Outcome:
    """Push the manifest's songs, unless the playlist moved since it was pulled.

    ``kept`` is the state to remember beside what was pushed: the playlist's
    ID, the withheld copies and the name.
    """
    playlist_id = pulled.summary.id
    pushing = _without([entry for entry in resolved if entry.song_id is not None], kept.withheld)
    song_ids = [entry.song_id for entry in pushing if entry.song_id is not None]
    if song_ids != pulled.song_ids:
        if trip.server.playlist(playlist_id).song_ids != pulled.song_ids:
            # Changed under us. The manifest already holds what was pulled, and
            # the next run diffs the phone's newer edit against exactly that.
            return replace(outcome, raced=True)
        trip.server.replace_songs(playlist_id, song_ids)
        outcome = replace(outcome, pushed=len(song_ids))
    _remember(trip.state_path, pushing, kept)
    return replace(outcome, song_ids=tuple(song_ids))


def _without(entries: Sequence[Resolved], withheld: Sequence[str]) -> list[Resolved]:
    """``entries`` less one per withheld copy, taken from the end as removals are."""
    left = Counter(withheld)
    kept: list[Resolved] = []
    for entry in reversed(entries):
        if entry.key is not None and left[entry.key] > 0:
            left[entry.key] -= 1
        else:
            kept.append(entry)
    kept.reverse()
    return kept


def resolve(
    tracks: Sequence[Track], catalogue: Catalogue, prefer: Collection[str]
) -> list[Resolved]:
    """Each row's identity and song, in manifest order. Rows Navidrome lacks have no song."""
    resolved: list[Resolved] = []
    for track in tracks:
        key = identity.key_for(track)
        song_id = None if key is None else catalogue.song_for(key, prefer=prefer)
        resolved.append(Resolved(track, key, song_id))
    return resolved


def map_pulled(
    songs: Sequence[Song], resolved: Sequence[Resolved], catalogue: Catalogue
) -> tuple[list[str], list[Unmapped]]:
    """Each pulled song's identity: as pushed where this run pushed it, else by the chain.

    The push's own mapping comes first because it is the one that cannot
    disagree with the manifest. A song filed under two identities — an ISRC
    tag and a different key in its name — reads back as the one the row named.
    """
    pushed_as: dict[str, str] = {}
    for entry in resolved:
        if entry.song_id is not None and entry.key is not None:
            pushed_as.setdefault(entry.song_id, entry.key)
    keys: list[str] = []
    unmapped: list[Unmapped] = []
    for position, song in enumerate(songs):
        key = pushed_as.get(song.id) or catalogue.identity_of(song.id)
        if key is None:
            unmapped.append(Unmapped(position, song))
        else:
            keys.append(key)
    return keys, unmapped


def _create(trip: _Trip) -> Outcome:
    """Push the manifest as a new playlist. Never-pushed and wiped-server alike."""
    from deadwax.sync.subsonic import NavidromeError

    resolved = resolve(trip.document.tracks, trip.catalogue, ())
    pushing = [entry for entry in resolved if entry.song_id is not None]
    song_ids = [entry.song_id for entry in pushing if entry.song_id is not None]
    playlist_id = trip.server.create_playlist(trip.document.name, song_ids)
    try:
        trip.server.describe_playlist(
            playlist_id, comment=comment_for(trip.path.stem, trip.path.name), public=True
        )
    except NavidromeError as exc:
        raise SyncError(
            f"created playlist {playlist_id} for {trip.path.name} but could not mark it as "
            f"deadwax's ({exc}). Delete it in Navidrome before the next run, which would "
            "otherwise not find it and create another."
        ) from exc
    _remember(trip.state_path, pushing, State((), playlist_id, name=trip.document.name))
    return Outcome(
        trip.path,
        created=True,
        pushed=len(pushing),
        pending=_pending(resolved),
        song_ids=tuple(song_ids),
    )


def still_there(
    playlist_id: str | None, playlists: Iterable[PlaylistSummary], owner: str
) -> PlaylistSummary | None:
    """The owner's playlist with this ID: one whose marker is gone, not the playlist."""
    if playlist_id is None:
        return None
    return next(
        (
            playlist
            for playlist in playlists
            if playlist.id == playlist_id and (playlist.owner or "").casefold() == owner.casefold()
        ),
        None,
    )


def find_marked(
    playlists: Sequence[PlaylistSummary], owner: str, slug: str
) -> PlaylistSummary | None:
    """The owner's one playlist carrying the marker for ``slug``, or ``None``."""
    marker = marker_for(slug)
    matches = [
        playlist
        for playlist in playlists
        if (playlist.owner or "").casefold() == owner.casefold()
        and carries_marker(playlist.comment, marker)
    ]
    if len(matches) > 1:
        ids = ", ".join(playlist.id for playlist in matches)
        raise SyncError(
            f"{len(matches)} playlists owned by {owner} carry {marker} ({ids}). The "
            "sync will not guess which one is the manifest's; remove the marker from all "
            "but one."
        )
    return matches[0] if matches else None


def _note_new_id(slug: str, previous: State | None, found: PlaylistSummary) -> None:
    if previous is not None and previous.playlist_id not in (None, found.id):
        logger.info(
            "%s: the playlist's ID changed from %s to %s; found it by its marker",
            slug,
            previous.playlist_id,
            found.id,
        )


def check_listed(pulled: Playlist, catalogue: Catalogue) -> None:
    """Every song in the playlist must be in the library listing, or the listing is short.

    A short listing is what would make the push drop songs the manifest still
    names, so it stops the run before anything is decided from it.
    """
    missing = [song for song in pulled.songs if song.id not in catalogue]
    if missing:
        raise SyncError(
            f"{len(missing)} song(s) in the playlist are missing from Navidrome's song "
            f"listing (first: {missing[0].describe()}). The listing is incomplete, so "
            "nothing was synced."
        )


def _check_unmarked(
    slug: str, previous: State | None, playlists: Sequence[PlaylistSummary], owner: str
) -> None:
    """Refuse to make a playlist beside the one this manifest's marker was edited off."""
    unmarked = still_there(previous.playlist_id if previous else None, playlists, owner)
    if unmarked is not None:
        raise SyncError(
            f"its playlist {unmarked.name!r} no longer carries {marker_for(slug)} in its "
            "comment, so it is neither synced nor made again beside it. Put the marker back "
            "to sync it."
        )


def _adopt(pulled: Sequence[str], resolved: Sequence[Resolved], slug: str) -> tuple[str, ...]:
    """A base for a playlist this checkout has no record of pushing.

    Taken only when the playlist holds exactly what the manifest would push —
    a run that died between creating the playlist and saving its state. Any
    other difference cannot be told apart from an edit, and guessing either way
    loses somebody's change.
    """
    would_push = [entry.key for entry in resolved if entry.song_id is not None]
    if list(pulled) == would_push:
        return tuple(pulled)
    raise SyncError(
        f"a playlist carrying {marker_for(slug)} exists, but this checkout has no record of "
        f"pushing it (no {slug}.json in the sync state), and it differs from the manifest. "
        "Without that record an edit cannot be told from a track not yet downloaded. Run "
        "the sync from the checkout that created the playlist."
    )


def templates_for(
    added: Collection[str],
    pulled: Playlist,
    pulled_keys: Sequence[str],
    *,
    manifests: Sequence[Manifest],
    library: Library,
) -> tuple[dict[str, Track], list[Unbuildable]]:
    """A row to copy for each added identity, and the songs no row could be written for."""
    songs: dict[str, Song] = {}
    for song, key in zip(pulled.songs, pulled_keys, strict=True):
        songs.setdefault(key, song)
    templates: dict[str, Track] = {}
    unbuildable: list[Unbuildable] = []
    for key in sorted(added):
        made = template_for(key, songs[key], manifests=manifests, library=library)
        if isinstance(made, Unbuildable):
            unbuildable.append(made)
        else:
            templates[key] = made
    return templates, unbuildable


def write_and_commit(
    path: Path, document: Manifest, repository: Repository, message: tuple[str, str]
) -> str:
    """Write the manifest and commit it, or leave the checkout as it was.

    Called under :meth:`~deadwax.sync.repository.Repository.lock`.
    """
    from deadwax.sync.repository import RefusedError

    original = path.read_bytes()
    manifest.write(path, document)
    try:
        return repository.commit(path, *message)
    except RefusedError:
        # Put the manifest back rather than leave an uncommitted change that
        # the next run would refuse to start over. The state is untouched, so
        # the next run arrives at this same merge again.
        path.write_bytes(original)
        raise


def commit_message(
    slug: str, merged: Merge, *, renamed: tuple[str, str] | None = None
) -> tuple[str, str]:
    """The subject names the playlist and the change; ``renamed`` is (from, to)."""
    counts = f"+{len(merged.added)} -{len(merged.removed)}"
    if renamed is None:
        subject = f"chore(manifests): {slug} {counts} from navidrome"
    elif merged.changed:
        subject = f"chore(manifests): {slug} {counts} and renamed from navidrome"
    else:
        subject = f"chore(manifests): {slug} renamed in navidrome"
    paragraphs: list[str] = []
    if renamed is not None:
        paragraphs.append(f"Renamed in Navidrome from {renamed[0]!r} to {renamed[1]!r}.")
    if merged.added:
        paragraphs.append("\n".join(["Added in Navidrome:", *map(listed, merged.added)]))
    if merged.removed:
        paragraphs.append("\n".join(["Removed in Navidrome:", *map(listed, merged.removed)]))
    if merged.reordered:
        paragraphs.append("Order taken from the playlist.")
    return subject, "\n\n".join(paragraphs)


def listed(track: Track) -> str:
    """One row as a commit body lists it."""
    artists = ", ".join(track.artists) or "unknown artist"
    return f"  {artists} - {track.title or 'untitled'} [{identity.key_for(track)}]"


def _never_filled(previous: State | None, found: PlaylistSummary) -> bool:
    """Whether this sync made the playlist and has never pushed a song into it."""
    return previous is not None and previous.playlist_id == found.id and not previous.pushed


def _pending(resolved: Sequence[Resolved]) -> tuple[tuple[Track, str], ...]:
    return tuple(
        (entry.track, NO_IDENTITY if entry.key is None else NOT_IN_NAVIDROME)
        for entry in resolved
        if entry.song_id is None
    )


def _remember(state_path: Path, pushing: Sequence[Resolved], kept: State) -> None:
    pushed = tuple(entry.key for entry in pushing if entry.key is not None)
    state.save(state_path, replace(kept, pushed=pushed, held=None))


def _by_mbid(manifests: Sequence[Manifest]) -> dict[str, str]:
    """MusicBrainz recording ID to identity, from every row that carries one.

    An MBID two identities claim — one recording, two ISRCs — answers nothing,
    and the chain moves on to the song's ISRCs.
    """
    claims: dict[str, set[str]] = {}
    for document in manifests:
        for track in document.tracks:
            mbid, key = track.musicbrainz_recording_id, identity.key_for(track)
            if mbid and key:
                claims.setdefault(mbid.lower(), set()).add(key)
    return {mbid: next(iter(keys)) for mbid, keys in claims.items() if len(keys) == 1}


def _stamp(moment: datetime) -> str:
    """``added_at`` in the shape Spotify writes it, so every row reads the same."""
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
