"""The manifest: an ordered list of recording identities, and how it reaches disk.

A manifest is the source of truth for a playlist, so this module is deliberately
conservative about two things.

*Nothing is dropped.* A track Spotify has no ISRC for still occupies its
position, with ``isrc`` set to ``null``; the run summary reports it as needing
manual identification. Losing a row would lose the one record of the playlist
that exists outside Spotify.

*Nothing is half-written.* A manifest is written to a temporary file in the same
directory and renamed over the target, so a run that dies mid-flight leaves the
previous manifest exactly as it was.

``position`` is zero-based, matching the indices Spotify's own playlist-editing
endpoints take, so a manifest row can be pointed back at the playlist it came
from without an off-by-one conversion.

*Written by ``snapshot``, amended by ``resolve``, read by everything else.*
:func:`read` is what makes the middle of that possible, and it is why the
version check is strict: a manifest this build cannot fully represent is refused
rather than read, amended and written back one field lighter. Within a version
the round trip is faithful to every field the schema names and only those — a
field somebody added by hand does not survive being rewritten.

*A playlist is not always Spotify's.* ``source`` says which upstream a manifest
came from, and a track imported from YouTube carries the video id it came from
as :attr:`Track.youtube_id`. That id is **provenance and never identity** —
see :mod:`deadwax.library.identity` for why the two must not be confused.
"""

from __future__ import annotations

import json
import logging
import os
import re
import stat
import tempfile
import unicodedata
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from deadwax.snapshot.jsonread import (
    as_object,
    read_bool,
    read_int,
    read_object,
    read_objects,
    read_str,
    read_strs,
)

if TYPE_CHECKING:
    from collections.abc import Sequence

    from deadwax.snapshot.jsonread import JsonObject

#: Bumped when the on-disk shape changes in a way a reader must notice.
#: Version 2 added ``source`` and ``Track.youtube_id`` for the YouTube import.
#: Version 3 added ``Track.explicit``, so a censored upload cannot satisfy a
#: track the label released uncensored.
#: Version 4 added ``Track.requested``, so ``acquire`` can fetch what the phone
#: asked for before whatever bulk import it is walking (#53).
SCHEMA_VERSION = 4

#: Versions this build understands well enough to read without losing a field.
#: Reading an older one costs nothing — the fields it does not have are the
#: ones that default to ``None`` — so the 71 manifests written before the
#: YouTube import need no migration, and a version 3 row reads as one nobody
#: requested, which is what every row written before #53 was. Writing is always at
#: :data:`SCHEMA_VERSION`, which is what stops an *older* build from reading a
#: manifest it would silently rewrite one field lighter.
READABLE_VERSIONS = (1, 2, 3, SCHEMA_VERSION)

#: Where a manifest came from. Not a download strategy: ``acquire`` decides that
#: per track from what the row carries, because a Spotify playlist can hold a
#: track pinned to a YouTube video and a YouTube import can hold one that later
#: turns out to have an ISRC.
SOURCE_SPOTIFY = "spotify"
SOURCE_YOUTUBE = "youtube"
#: A playlist the owner created in a player app, adopted by ``sync``. Nothing
#: branches on the value, so a build that predates it reads it unchanged.
SOURCE_NAVIDROME = "navidrome"

MANIFEST_SUFFIX = ".json"
LIKED_SONGS_NAME = "Liked Songs"

#: mkstemp creates at 0600, and os.replace carries that onto the manifest. These
#: files are meant to be committed and read by later pipeline stages, so a fresh
#: one gets the ordinary mode instead; an existing one keeps whatever it has.
NEW_MANIFEST_MODE = 0o644

#: Two country/registrant letters, three alphanumerics, a five-digit designation
#: code and a two-digit year — the ISO 3901 shape, with separators already
#: stripped. Anything else is not an ISRC and must not be passed off as one.
ISRC_PATTERN = re.compile(r"^[A-Z]{2}[A-Z0-9]{3}[0-9]{7}$")

_SLUG_SEPARATORS = re.compile(r"[^a-z0-9]+")

logger = logging.getLogger(__name__)


class ManifestError(Exception):
    """A file that should hold a manifest cannot be read as one."""


@dataclass(frozen=True)
class Track:
    """One row of a manifest: an identity, its position, and enough to re-find it."""

    position: int
    isrc: str | None
    spotify_id: str | None
    title: str | None
    artists: tuple[str, ...]
    album: str | None
    album_artist: str | None
    duration_ms: int | None
    added_at: str | None
    #: Filled in by ``resolve``. Defaulted, so ``snapshot`` never has to name it.
    musicbrainz_recording_id: str | None = None
    #: Where the audio was found, for a track that came from YouTube rather than
    #: Spotify. Provenance only: the identity is derived from the recording, so
    #: a re-upload under a new id is still the same track. Never written into a
    #: filename and never hashed into a key.
    youtube_id: str | None = None
    #: Whether the label released this recording uncensored, as Spotify has it.
    #: ``None`` means nobody said, which is a third state and not the same as
    #: ``False``: ``acquire`` refuses a censored upload only on a positive
    #: answer, because a track with no explicit content has no censored variant
    #: to be confused with.
    explicit: bool | None = None
    #: Set by ``request`` on every row it appends, and by nothing else: a song
    #: somebody asked for from the phone, which ``acquire`` fetches before the
    #: manifests it was given. Says who asked for the row, never what it is.
    requested: bool = False

    @property
    def needs_identification(self) -> bool:
        """No ISRC means nothing outside Spotify can name this recording."""
        return self.isrc is None

    @property
    def lookup_isrc(self) -> str | None:
        """The ISRC to resolve against MusicBrainz, or ``None`` if there is none.

        A manifest is meant to be hand-editable, so what is on disk is external
        input however it got there: only a well-formed ISRC is ever pasted into
        a URL, and the raw value is left in the manifest either way.
        """
        return normalise_isrc(self.isrc) if self.isrc is not None else None

    def describe(self) -> str:
        """A one-line label for the run summary."""
        artists = ", ".join(self.artists) or "unknown artist"
        return f"{self.position}. {self.title or 'untitled'} — {artists}"


@dataclass(frozen=True)
class Manifest:
    """A playlist, captured."""

    name: str
    spotify_id: str | None
    owner: str | None
    snapshot_id: str | None
    tracks: tuple[Track, ...]
    #: Which upstream this came from. Defaulted, so every existing caller and
    #: every manifest written before the YouTube import still means "spotify".
    source: str = SOURCE_SPOTIFY
    #: The YouTube playlist this was imported from. What makes a re-import
    #: land on the manifest it wrote last time instead of beside it, and what
    #: lets an import tell "I wrote this" from "something else owns this name".
    youtube_id: str | None = None

    @property
    def unidentified(self) -> tuple[Track, ...]:
        return tuple(track for track in self.tracks if track.needs_identification)


def build(
    name: str,
    items: Sequence[JsonObject],
    *,
    spotify_id: str | None = None,
    owner: str | None = None,
    snapshot_id: str | None = None,
) -> Manifest:
    """Assemble a manifest from playlist or saved-track items, in their API order."""
    return Manifest(
        name=name,
        spotify_id=spotify_id,
        owner=owner,
        snapshot_id=snapshot_id,
        tracks=tuple(track_from_item(item, position) for position, item in enumerate(items)),
    )


def track_from_item(item: JsonObject, position: int) -> Track:
    """Read one playlist item. A missing ``track`` object still yields a row."""
    track = read_object(item, "track")
    album = read_object(track, "album")
    return Track(
        position=position,
        isrc=_isrc(read_object(track, "external_ids")),
        spotify_id=read_str(track, "id"),
        title=read_str(track, "name"),
        artists=_names(track),
        album=read_str(album, "name"),
        album_artist=", ".join(_names(album)) or None,
        duration_ms=read_int(track, "duration_ms"),
        added_at=read_str(item, "added_at"),
        explicit=read_bool(track, "explicit"),
    )


def _names(payload: JsonObject) -> tuple[str, ...]:
    return tuple(
        name for artist in read_objects(payload, "artists") if (name := read_str(artist, "name"))
    )


def normalise_isrc(raw: str) -> str | None:
    """An ISRC in its canonical form, or ``None`` if the value is not one.

    Separators are cosmetic — ISO 3901 prints them and databases rarely store
    them — so they are stripped rather than treated as a malformed identifier.
    """
    candidate = re.sub(r"[^A-Za-z0-9]", "", raw).upper()
    return candidate if ISRC_PATTERN.match(candidate) else None


def _isrc(external_ids: JsonObject) -> str | None:
    """Normalise Spotify's ISRC, refusing anything that is not one."""
    raw = read_str(external_ids, "isrc")
    if raw is None:
        return None
    normalised = normalise_isrc(raw)
    if normalised is None:
        logger.warning("discarding %r: not a well-formed ISRC", raw)
    return normalised


def to_json(manifest: Manifest) -> str:
    """Serialise a manifest. Byte-identical for identical input — no run metadata."""
    document = {
        "schema_version": SCHEMA_VERSION,
        "source": manifest.source,
        "playlist": _playlist_document(manifest),
        "tracks": [_track_document(track) for track in manifest.tracks],
    }
    return json.dumps(document, indent=2, ensure_ascii=False) + "\n"


def _playlist_document(manifest: Manifest) -> dict[str, object]:
    document: dict[str, object] = {
        "name": manifest.name,
        "spotify_id": manifest.spotify_id,
        "owner": manifest.owner,
        "snapshot_id": manifest.snapshot_id,
    }
    if manifest.youtube_id is not None:
        document["youtube_id"] = manifest.youtube_id
    return document


def _track_document(track: Track) -> dict[str, object]:
    document: dict[str, object] = {
        "position": track.position,
        "isrc": track.isrc,
        "musicbrainz_recording_id": track.musicbrainz_recording_id,
        "spotify_id": track.spotify_id,
        "title": track.title,
        "artists": list(track.artists),
        "album": track.album,
        "album_artist": track.album_artist,
        "duration_ms": track.duration_ms,
        "added_at": track.added_at,
    }
    if track.youtube_id is not None:
        # Written only when there is one. A null on every row of all 71 Spotify
        # manifests would be thousands of lines of diff saying nothing, in a
        # directory whose whole value is that its diffs are readable.
        document["youtube_id"] = track.youtube_id
    if track.explicit is not None:
        document["explicit"] = track.explicit
    if track.requested:
        # Written only when set, for youtube_id's reason: a false on every row
        # of every manifest would be a diff the size of the library saying
        # nothing, the first time sync or resolve rewrote each one.
        document["requested"] = True
    return document


def read(path: Path) -> Manifest:
    """Load a manifest previously written by :func:`write`."""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ManifestError(f"could not read {path}: {exc}") from exc
    try:
        document: Any = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ManifestError(f"{path} is not valid JSON: {exc}") from exc
    if not isinstance(document, dict):
        raise ManifestError(f"{path} holds {type(document).__name__}, not a manifest")
    return _parse(as_object(document), path)


def _parse(document: JsonObject, path: Path) -> Manifest:
    version = read_int(document, "schema_version")
    if version not in READABLE_VERSIONS:
        readable = ", ".join(str(known) for known in READABLE_VERSIONS)
        raise ManifestError(
            f"{path} is schema_version {version}; this build of deadwax writes "
            f"version {SCHEMA_VERSION} and reads {readable}"
        )
    if not isinstance(document.get("tracks"), list):
        # read_objects would hand back an empty list here, and a corrupt manifest
        # reported as a playlist with no tracks is exactly the silent breakage
        # this project would rather fail on.
        raise ManifestError(f"{path} has no tracks array")
    playlist = read_object(document, "playlist")
    return Manifest(
        name=read_str(playlist, "name") or path.stem,
        spotify_id=read_str(playlist, "spotify_id"),
        owner=read_str(playlist, "owner"),
        snapshot_id=read_str(playlist, "snapshot_id"),
        source=read_str(document, "source") or SOURCE_SPOTIFY,
        youtube_id=read_str(playlist, "youtube_id"),
        tracks=tuple(
            _track_from_document(track, position)
            for position, track in enumerate(read_objects(document, "tracks"))
        ),
    )


def _track_from_document(document: JsonObject, position: int) -> Track:
    """One row back off disk. A stored ``position`` wins over the array index.

    Only the index is guaranteed to exist, but only the stored value carries
    what a hand-edit meant, and rewriting someone's numbering as a side effect
    of resolving an ISRC would be a surprising thing for this to do.
    """
    stored = read_int(document, "position")
    return Track(
        position=position if stored is None else stored,
        isrc=read_str(document, "isrc"),
        spotify_id=read_str(document, "spotify_id"),
        title=read_str(document, "title"),
        artists=read_strs(document, "artists"),
        album=read_str(document, "album"),
        album_artist=read_str(document, "album_artist"),
        duration_ms=read_int(document, "duration_ms"),
        added_at=read_str(document, "added_at"),
        musicbrainz_recording_id=read_str(document, "musicbrainz_recording_id"),
        youtube_id=read_str(document, "youtube_id"),
        explicit=read_bool(document, "explicit"),
        requested=read_bool(document, "requested") is True,
    )


def write(path: Path, manifest: Manifest) -> None:
    """Write a manifest atomically: a failed run leaves the previous one intact."""
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    temporary = Path(name)
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            stream.write(to_json(manifest))
            stream.flush()
            os.fsync(stream.fileno())
        _relax_mode(temporary, path)
        os.replace(temporary, path)
    except BaseException:
        # Not just OSError: a surrogate in a playlist name raises
        # UnicodeEncodeError on write, and a leaked temp file is litter in a
        # directory whose whole contents are meant to be reviewable in a diff.
        temporary.unlink(missing_ok=True)
        raise


def _relax_mode(temporary: Path, path: Path) -> None:
    """Best-effort: the mode is cosmetic, and the write is not.

    vfat, exFAT and some CIFS mounts answer chmod with EPERM, and a platform
    without chmod raises NotImplementedError. A manifest directory on a USB
    stick is unusual but legal, and neither must turn a write that would have
    succeeded into a reported failure. Covers the stat in _mode_for too, which
    is reached from here.
    """
    try:
        os.chmod(temporary, _mode_for(path))
    except (OSError, NotImplementedError) as exc:
        logger.debug("could not set the mode on %s: %s", temporary, exc)


def _mode_for(path: Path) -> int:
    try:
        return stat.S_IMODE(path.stat().st_mode)
    except FileNotFoundError:
        return NEW_MANIFEST_MODE


def slugify(name: str) -> str:
    """A filename stem: ASCII, lowercase, hyphen-separated, possibly empty."""
    folded = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode()
    return _SLUG_SEPARATORS.sub("-", folded.lower()).strip("-")


def unique_stems(playlists: Sequence[tuple[str, str | None]]) -> list[str]:
    """One filename stem per ``(name, spotify_id)``, in the order given.

    Two playlists can share a name, and a name can slugify to nothing at all.
    Both are resolved with the Spotify id, and applied to *every* member of a
    colliding group rather than to the later ones, so the filenames a run picks
    do not depend on the order the API happened to list the playlists in.
    """
    stems = [slugify(name) or "playlist" for name, _ in playlists]
    collisions = {stem for stem, count in Counter(stems).items() if count > 1}
    return [
        f"{stem}-{spotify_id}" if stem in collisions and spotify_id else stem
        for stem, (_, spotify_id) in zip(stems, playlists, strict=True)
    ]


def path_for(directory: Path, stem: str) -> Path:
    return directory / f"{stem}{MANIFEST_SUFFIX}"
