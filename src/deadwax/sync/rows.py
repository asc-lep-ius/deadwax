"""A manifest row for a song somebody added in the app.

The best row is one that already exists: the same identity in another manifest
(or this one) carries Spotify's metadata, the MBID ``resolve`` found, and the
``explicit`` flag ``acquire`` relies on. Only failing that is a row written
from tags — the file's own, read through the library index, or failing that
the ones Navidrome read from it.

A row built from tags is checked before it is used. An ISRC row is its ISRC
whatever else it says, but a derived key is a hash of the title, artists and a
coarse duration, and tags rarely reproduce the exact values it was minted from.
A row that hashes to some other key would name a recording the library does
not hold, so it is refused and reported instead of written.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from deadwax.library import identity, layout, tagging
from deadwax.snapshot.manifest import Track

if TYPE_CHECKING:
    from collections.abc import Sequence
    from pathlib import Path

    from deadwax.snapshot.manifest import Manifest
    from deadwax.sync.subsonic import Song


class Library:
    """The library index, walked only if some row actually needs a file."""

    def __init__(self, root: Path) -> None:
        self._root = root
        self._index: dict[str, Path] | None = None

    @property
    def root(self) -> Path:
        return self._root

    def find(self, key: str) -> Path | None:
        return self._indexed().get(key)

    def empty(self) -> bool:
        """Whether no audio file is indexed at all: an unmounted disk, or the wrong root."""
        return not self._indexed()

    def _indexed(self) -> dict[str, Path]:
        if self._index is None:
            self._index = layout.index(self._root)
        return self._index


@dataclass(frozen=True)
class Unbuildable:
    """An added song no row could be written for, and why."""

    key: str
    song: Song
    reason: str


def template_for(
    key: str, song: Song, *, manifests: Sequence[Manifest], library: Library
) -> Track | Unbuildable:
    """A row standing for ``key``, copied where possible and built only if not."""
    for document in manifests:
        for row in document.tracks:
            if identity.key_for(row) == key:
                return row
    path = library.find(key)
    recording = tagging.read_recording(path) if path is not None else None
    built = from_recording(key, recording) if recording is not None else from_song(key, song)
    if identity.key_for(built) == key:
        return built
    return Unbuildable(key, song, _would_not_hash(key, built))


def from_recording(key: str, recording: tagging.Recording) -> Track:
    return Track(
        position=0,
        isrc=None if identity.is_local(key) else key,
        spotify_id=None,
        title=recording.title,
        artists=recording.artists,
        album=recording.album,
        album_artist=recording.album_artist,
        duration_ms=recording.duration_ms,
        added_at=None,
        musicbrainz_recording_id=recording.musicbrainz_recording_id,
    )


def from_song(key: str, song: Song) -> Track:
    """A row from Navidrome's reading of the tags, for a file the library index lacks."""
    seconds = song.duration_seconds
    return Track(
        position=0,
        isrc=None if identity.is_local(key) else key,
        spotify_id=None,
        title=song.title,
        artists=song.artists,
        album=song.album,
        album_artist=song.album_artist,
        duration_ms=None if seconds is None else seconds * 1000,
        added_at=None,
        musicbrainz_recording_id=song.musicbrainz_id,
    )


def _would_not_hash(key: str, built: Track) -> str:
    return (
        f"no manifest holds {key}, and a row written from the file's tags would be "
        f"{identity.key_for(built) or 'unidentifiable'} instead, so it would name a "
        "recording the library does not hold. Add the row to the manifest by hand."
    )
