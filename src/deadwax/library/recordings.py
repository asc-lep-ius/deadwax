"""Which recording MBID each identity resolved to, across every manifest (#25).

The library backfill copies a recording MBID from the manifests into the files,
and the two are shaped differently: a manifest is a playlist, a file is a
recording. One recording in twelve playlists is twelve rows that ought to agree.
When they do not -- a manifest resolved before a MusicBrainz merge, a row edited
by hand -- nothing here knows which of them is right, so the identity is marked
as disputed and no file gets either answer until the manifests agree.

The MBID is a property of the recording, never its key. The key is still the
ISRC or the derived one, and this only answers "what does MusicBrainz call the
recording behind this key".

:func:`credits` answers the other question asked across every manifest: which
songs an artist is credited on (#227), with two names taken as one artist when
they agree under :func:`fold_name`.
"""

from __future__ import annotations

import unicodedata
from dataclasses import dataclass
from typing import TYPE_CHECKING

from deadwax.library import identity
from deadwax.resolve.musicbrainz import MBID_PATTERN
from deadwax.snapshot import manifest
from deadwax.snapshot.manifest import ManifestError

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping, Sequence
    from pathlib import Path


@dataclass(frozen=True)
class Recordings:
    """Every identity some manifest resolved, and the ones they disagree about."""

    #: Identity to the one MBID every manifest naming it agrees on.
    resolved: Mapping[str, str]
    #: Identity to each MBID claimed for it, and the manifests claiming it.
    disputed: Mapping[str, Mapping[str, tuple[str, ...]]]


def collect(paths: Iterable[Path]) -> Recordings:
    """Read every manifest in ``paths`` and gather what they resolved.

    Raises :class:`~deadwax.snapshot.manifest.ManifestError` for a manifest that
    cannot be read: skipping it could hide the one row that disagrees.
    """
    claims: dict[str, dict[str, set[str]]] = {}
    for path in paths:
        for track in manifest.read(path).tracks:
            mbid = (track.musicbrainz_recording_id or "").strip()
            key = identity.key_for(track)
            if not mbid or key is None:
                continue
            claims.setdefault(key, {}).setdefault(mbid, set()).add(path.name)
    return Recordings(
        resolved={key: next(iter(by)) for key, by in claims.items() if len(by) == 1},
        disputed={
            key: {mbid: tuple(sorted(names)) for mbid, names in sorted(by.items())}
            for key, by in claims.items()
            if len(by) > 1
        },
    )


def fold_name(name: str) -> str:
    """A title or artist name as two names are compared: NFKC, case folded and trimmed.

    Not :mod:`identity`'s fold, which drops everything outside ASCII: two
    artists written in kana would both fold to nothing there. A name empty
    after folding names nobody, and callers match it to nothing.
    """
    return unicodedata.normalize("NFKC", name).casefold().strip()


@dataclass(frozen=True)
class Credited:
    """One song as the manifests credit it."""

    #: The ISRC, where the song's key is one.
    isrc: str | None
    #: The first recording MBID a row of the song names, in path order.
    recording_mbid: str | None
    #: The artists of the song's row in the manifest whose path sorts first.
    artists: tuple[str, ...]
    #: That row's title, which settles which of several artists a name means (#231).
    title: str | None = None


@dataclass(frozen=True)
class Credits:
    """Every song the manifests hold, and the songs each artist is credited on."""

    #: Identity key to the song.
    songs: Mapping[str, Credited]
    #: Folded artist name to the keys of every song crediting it, in any position.
    by_artist: Mapping[str, tuple[str, ...]]


def credits(paths: Sequence[Path]) -> Credits:
    """Index the songs of every readable manifest in ``paths`` by key and by artist.

    Built once per run and stored nowhere. A song held by several manifests is
    one key; where their credits differ, the row of the manifest whose path
    sorts first counts. An unreadable manifest is skipped: what it would add is
    evidence for a genre, and the pass that reads manifests for state reports it.
    """
    songs: dict[str, Credited] = {}
    for path in sorted(paths):
        try:
            tracks = manifest.read(path).tracks
        except ManifestError:
            continue
        for track in tracks:
            key = identity.key_for(track)
            if key is None:
                continue
            mbid = _mbid(track.musicbrainz_recording_id)
            held = songs.get(key)
            if held is None:
                isrc = None if identity.is_local(key) else key
                songs[key] = Credited(isrc, mbid, track.artists, track.title)
            elif held.recording_mbid is None and mbid is not None:
                songs[key] = Credited(held.isrc, mbid, held.artists, held.title)
    by_artist: dict[str, dict[str, None]] = {}
    for key, song in songs.items():
        for artist in song.artists:
            folded = fold_name(artist)
            if folded:
                by_artist.setdefault(folded, {}).setdefault(key)
    return Credits(songs, {artist: tuple(keys) for artist, keys in by_artist.items()})


def _mbid(value: str | None) -> str | None:
    mbid = (value or "").strip().lower()
    return mbid if MBID_PATTERN.fullmatch(mbid) else None
