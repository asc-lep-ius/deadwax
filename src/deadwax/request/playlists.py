"""The manifests a song can be requested into, and the row a request adds to one.

A row a request mints is metadata only: the MusicBrainz recording, its ISRC
if it has one, its title, artists and length, and when it was asked for. No
Spotify id and no video, so ``acquire`` finds it by searching on what the row
says it is (#30). Its identity is the ISRC where MusicBrainz lists one, and
the derived key otherwise, exactly as for any other row. Every row a request
appends, minted or copied, is marked ``requested``, which is what puts it at
the front of ``acquire``'s queue (#53).

A row for a pasted YouTube link (#54) is the video's own naming instead, pinned
to the video by ``youtube_id``, with no ISRC and no MBID: its identity is the
derived key, as for any row imported from YouTube.

*A recording already in the playlist is not added again*, whether it is there
by the same identity, by any other ISRC MusicBrainz lists for it, or by the
same MBID: a recording often has several ISRCs, a Spotify row carries whichever
one Spotify had, and a second copy of a song somebody asked for once is not
what they asked for.

*A recording another manifest already holds is added as that row*, live or
archived, found the same three ways. A recording often has several ISRCs, and
MusicBrainz's first in sorted order is often not the one Spotify gave the row
that fetched the song: minting a row under it would be a second identity for
one recording — a second download, and a file ``render`` cannot find.

*A banned recording is refused* (#55): one the owner deleted from the phone,
known by any of the ways above, is never added again, whether by its
MusicBrainz recording or a pasted link, and the refusal says how to undo the
ban. Nothing is written for it.

*A pasted YouTube playlist link* (#77) is the one thing that makes a whole new
manifest here: :func:`import_youtube` writes exactly what ``snapshot
--from-youtube`` writes for that playlist, through ``snapshot``'s own reader,
naming and writer, at the path it would choose. One already imported from the
playlist is answered instead, and a path another manifest holds is refused,
never overwritten.

*The add is one commit*, made the way the sync makes its own: under the
checkout's manifest lock, on the default branch with nothing staged, committing
that manifest and nothing else. The manifest is read again once the lock is
held, so a sync or another request that wrote it meanwhile is built on rather
than written over.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

from deadwax.library import banned, identity
from deadwax.snapshot import manifest
from deadwax.snapshot import youtube as snapshot_youtube
from deadwax.snapshot.manifest import MANIFEST_SUFFIX, ManifestError, Track, normalise_isrc
from deadwax.sync import imports
from deadwax.sync.runner import listed, write_and_commit
from deadwax.sync.state import ARCHIVE_DIR

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Sequence
    from pathlib import Path

    from deadwax.library.banned import Ban
    from deadwax.request.youtube import Video
    from deadwax.resolve.musicbrainz import Recording
    from deadwax.snapshot.youtube import Playlist as YouTubePlaylist
    from deadwax.sync.repository import Repository

logger = logging.getLogger(__name__)


class PlaylistGone(Exception):
    """The manifest asked for is not among the playlists, or no longer is."""


class NotDownloadable(Exception):
    """The row an add would write has no length, so ``acquire`` could never fetch it."""


class Banned(Exception):
    """The recording was deleted from the phone and is banned: nothing was added."""


class SlugTaken(Exception):
    """The manifest an import would write is another playlist's: nothing was imported."""


@dataclass(frozen=True)
class Playlist:
    """One manifest a song can be requested into."""

    slug: str
    name: str


@dataclass(frozen=True)
class Added:
    """What became of one request."""

    path: Path
    #: The playlist's name, as the manifest has it.
    playlist: str
    #: The row added, or the one already standing for the recording.
    row: Track
    #: ``None`` when the recording was already there and nothing was written.
    commit: str | None
    #: The playlist whose row for the recording was copied, if one was.
    held_in: str | None = None

    @property
    def already(self) -> bool:
        return self.commit is None


def listing(manifest_dir: Path) -> list[Playlist]:
    """Every readable manifest, by name. The archive is a directory below and is never read."""
    playlists: list[Playlist] = []
    for path in sorted(manifest_dir.glob(f"*{MANIFEST_SUFFIX}")):
        try:
            playlists.append(Playlist(path.stem, manifest.read(path).name))
        except ManifestError as exc:
            logger.warning("not offering %s: %s", path, exc)
    return sorted(playlists, key=lambda playlist: (playlist.name.casefold(), playlist.slug))


def find(manifest_dir: Path, slug: str) -> Path:
    """The manifest for ``slug``, found among the files rather than built from the input."""
    for path in manifest_dir.glob(f"*{MANIFEST_SUFFIX}"):
        if path.stem == slug:
            return path
    raise PlaylistGone(f"there is no playlist {slug!r}; ask /playlists for the ones there are")


def imported_from(manifest_dir: Path, playlist_id: str) -> Playlist | None:
    """The live manifest imported from YouTube playlist ``playlist_id``, if there is one."""
    for path in sorted(manifest_dir.glob(f"*{MANIFEST_SUFFIX}")):
        try:
            document = manifest.read(path)
        except ManifestError as exc:
            logger.warning("not looking in %s for the playlist: %s", path, exc)
            continue
        if document.youtube_id == playlist_id:
            return Playlist(path.stem, document.name)
    return None


@dataclass(frozen=True)
class Import:
    """What became of one YouTube playlist import."""

    playlist: Playlist
    #: ``None`` when the playlist was imported before and nothing was written.
    commit: str | None

    @property
    def already(self) -> bool:
        return self.commit is None


def import_youtube(
    listed: YouTubePlaylist,
    manifest_dir: Path,
    *,
    repository: Repository,
    requested_by: str,
    noting: Path | None = None,
) -> Import:
    """Write ``listed`` as ``snapshot --from-youtube`` would and commit it, unless it is there.

    Looked for again once the lock is held, so a second tap that waited on the
    first answers the first's manifest rather than writing a second. Once
    committed, it is noted in ``noting`` for ``sync --watch`` to create its
    playlist on the server (see :mod:`deadwax.sync.imports`).
    """
    converted = snapshot_youtube.to_manifest(listed)
    document = converted.manifest
    path = snapshot_youtube.manifest_path(manifest_dir, listed)
    with repository.lock():
        earlier = imported_from(manifest_dir, listed.playlist_id)
        if earlier is not None:
            return Import(earlier, commit=None)
        refusal = snapshot_youtube.conflict(path, listed.playlist_id)
        if refusal is not None:
            raise SlugTaken(f"Nothing was imported: {refusal}")
        repository.check_can_commit(path)
        existed = path.exists()
        manifest.write(path, document)
        try:
            commit = repository.add(path, *import_message(converted, requested_by))
        except BaseException:
            if not existed:
                path.unlink(missing_ok=True)
            raise
        if noting is not None:
            _note(noting, path.stem, imports.source_of(document))
    return Import(Playlist(path.stem, document.name), commit)


def _note(noting: Path, slug: str, source: str) -> None:
    """Ask the watch for the server playlist. A failure here costs the push, not the import."""
    try:
        imports.ask(noting, slug, source)
    except OSError as exc:
        logger.error(
            "imported %s, but could not ask sync --watch to create its playlist (%s); "
            "'deadwax sync --once %s' creates it",
            slug,
            exc,
            slug,
        )


def import_message(imported: snapshot_youtube.Imported, requested_by: str) -> tuple[str, str]:
    """The subject names the playlist; the body its source, what it holds and who asked."""
    document = imported.manifest
    subject = f"chore(manifests): import {' '.join(document.name.split())} from YouTube"
    lines = [
        f"Imported by {requested_by} from YouTube playlist "
        f"{snapshot_youtube.playlist_url(document.youtube_id or '')}:",
        f"{len(document.tracks)} rows, waiting for acquire to download them.",
    ]
    if imported.unavailable:
        lines.append(f"{len(imported.unavailable)} of them YouTube would not serve when read.")
    if imported.needs_naming:
        lines.append(
            f"{len(imported.needs_naming)} named after the channel: their titles would not split."
        )
    return subject, "\n".join(lines)


def row_for(recording: Recording, *, position: int, added_at: str) -> Track:
    """A metadata-only row for ``recording``, for ``acquire`` to search for.

    The ISRC is the first well-formed one in sorted order, so the identity a
    request mints does not depend on the order MusicBrainz listed them in.
    """
    isrcs = isrcs_of(recording)
    return Track(
        position=position,
        isrc=isrcs[0] if isrcs else None,
        spotify_id=None,
        title=recording.title,
        artists=recording.artists,
        album=None,
        album_artist=None,
        duration_ms=recording.length_ms,
        added_at=added_at,
        musicbrainz_recording_id=recording.mbid,
        requested=True,
    )


def isrcs_of(recording: Recording) -> list[str]:
    """Every well-formed ISRC MusicBrainz lists for ``recording``, normalised and sorted."""
    return sorted({isrc for raw in recording.isrcs if (isrc := normalise_isrc(raw))})


@dataclass(frozen=True)
class Held:
    """The row another manifest has for a recording, and that manifest's name."""

    row: Track
    playlist: str


def held_elsewhere(path: Path, row: Track, isrcs: Collection[str]) -> Held | None:
    """The row another manifest, live or archived, holds the recording ``row`` is under."""
    directory = path.parent
    others = (
        *sorted(directory.glob(f"*{MANIFEST_SUFFIX}")),
        *sorted((directory / ARCHIVE_DIR).glob(f"*{MANIFEST_SUFFIX}")),
    )
    for other in others:
        if other == path:
            continue
        try:
            document = manifest.read(other)
        except ManifestError as exc:
            logger.warning("not looking in %s for the song: %s", other, exc)
            continue
        found = holding(document.tracks, row, isrcs)
        if found is not None:
            return Held(found, document.name)
    return None


def holding(tracks: Sequence[Track], row: Track, isrcs: Collection[str]) -> Track | None:
    """The row already standing for the recording ``row`` is.

    By its identity, by any of the recording's ``isrcs``, by its MBID, or by
    the video it is pinned to: a second row for one video is one download of
    the same audio under a second name.
    """
    key = identity.key_for(row)
    mbid = (row.musicbrainz_recording_id or "").lower()
    for track in tracks:
        if key is not None and identity.key_for(track) == key:
            return track
        if row.youtube_id is not None and track.youtube_id == row.youtube_id:
            return track
        if track.lookup_isrc is not None and track.lookup_isrc in isrcs:
            return track
        if mbid and (track.musicbrainz_recording_id or "").lower() == mbid:
            return track
    return None


def add(
    recording: Recording,
    path: Path,
    *,
    repository: Repository,
    requested_by: str,
    added_at: str,
) -> Added:
    """Append ``recording`` to the manifest at ``path`` and commit it, unless it is there."""

    def minted(position: int) -> Track:
        return row_for(recording, position=position, added_at=added_at)

    def message(row: Track, held: Held | None) -> tuple[str, str]:
        source = f"MusicBrainz recording {recording.mbid}."
        return commit_message(path.stem, row, requested_by, source, held)

    return _append(path, minted, set(isrcs_of(recording)), repository, message)


def add_video(
    video: Video,
    path: Path,
    *,
    repository: Repository,
    requested_by: str,
    added_at: str,
) -> Added:
    """Append the YouTube ``video`` to the manifest at ``path`` and commit it, unless it is there.

    Found already there, or held elsewhere, exactly as a recording is: by the
    identity its row derives, and by the video it is pinned to.
    """

    def minted(position: int) -> Track:
        return video.row(position=position, added_at=added_at)

    def message(row: Track, held: Held | None) -> tuple[str, str]:
        source = f"YouTube video {video.url}."
        return commit_message(path.stem, row, requested_by, source, held)

    return _append(path, minted, set(), repository, message)


def _append(
    path: Path,
    minted: Callable[[int], Track],
    isrcs: Collection[str],
    repository: Repository,
    message: Callable[[Track, Held | None], tuple[str, str]],
) -> Added:
    """Append the row ``minted`` makes, or the one another manifest holds, and commit it."""
    with repository.lock():
        if not path.is_file():
            raise PlaylistGone(f"the playlist {path.stem!r} is gone: archived, or renamed")
        repository.check_can_commit(path)
        document = manifest.read(path)
        bans = banned.load(repository.root / banned.BANNED_NAME)
        row = minted(len(document.tracks))
        _check_not_banned(bans, row, isrcs, document.name)
        held: Held | None = None
        already = holding(document.tracks, row, isrcs)
        if already is None and (held := held_elsewhere(path, row, isrcs)) is not None:
            # Copied, the row has that manifest's identity and MBID: look again by those.
            row = replace(held.row, position=row.position, added_at=row.added_at, requested=True)
            _check_not_banned(bans, row, isrcs, document.name)
            already = holding(document.tracks, row, isrcs)
        if already is not None:
            return Added(path, document.name, already, commit=None)
        if held is None:
            _check_downloadable(row, document.name)
        amended = replace(document, tracks=(*document.tracks, row))
        commit = write_and_commit(path, amended, repository, message(row, held))
    return Added(path, document.name, row, commit, held.playlist if held else None)


def _check_not_banned(bans: banned.Bans, row: Track, isrcs: Collection[str], playlist: str) -> None:
    """Refuse a recording ``banned.csv`` bans, by its identity, any ISRC, or its MBID."""
    ban = bans.matching(identity.key_for(row), isrcs, row.musicbrainz_recording_id)
    if ban is not None:
        raise Banned(banned_message(ban, playlist))


def banned_message(ban: Ban, playlist: str) -> str:
    return (
        f"{ban.describe()} is banned: it was deleted from the phone on {ban.banned_at}, so it "
        f"is never added again. Nothing was added to {playlist}. To undo the ban, "
        f"{ban.undo()}."
    )


def _check_downloadable(row: Track, playlist: str) -> None:
    """Refuse a minted row ``acquire`` could never search for. A copied row is the other's."""
    if row.duration_ms is not None and row.duration_ms > 0:
        return
    song = f"{row.title or 'untitled'} — {', '.join(row.artists) or 'unknown artist'}"
    raise NotDownloadable(
        f"MusicBrainz has no length for {song}, and a song is searched for by its length, "
        f"so it could never be downloaded. Nothing was added to {playlist}; pick another "
        "recording of it."
    )


def commit_message(
    slug: str, row: Track, requested_by: str, source: str, held: Held | None = None
) -> tuple[str, str]:
    """The subject names the playlist; the body names the song, its source and who asked."""
    subject = f"chore(manifests): {slug} +1 requested"
    if held is None:
        coming = "Waiting for acquire to download it."
    else:
        coming = f"Copied from the row {held.playlist!r} has for it, so it is not downloaded twice."
    body = "\n".join(
        [
            f"Requested by {requested_by}:",
            listed(row),
            "",
            f"{source} {coming}",
        ]
    )
    return subject, body
