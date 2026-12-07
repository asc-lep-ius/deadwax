"""Which recording a Navidrome song is, in deadwax's own terms.

A song is mapped to a deadwax identity by the first of these that answers:

1. its MusicBrainz recording ID, where some manifest row carries the same one;
2. its ``isrc[]``;
3. the key in its file name, read the way :func:`deadwax.library.layout.key_of`
   reads every file name in the library — from Subsonic's path when the player
   reports real paths, and from Navidrome's native API when it does not.

Custom tags such as ``deadwax_key`` would be the direct answer, and Subsonic
does not return them at all, so the file name stands in for the tag: it is the
same key, written by the same code, and it is the one record of identity a
file keeps however it was tagged.

The chain is indexed both ways. A song is filed under *every* identity it
answers to, so a manifest row finds its song whichever tier it names; and it is
read back as the *first*, which is the answer for a song nobody pushed.

A song served from the audiobook library answers to nothing (#300), whatever
its file carries: a publisher's audiobook can hold an ISRC, and narrate keeps
it byte-identical. Its tags are kept aside, only for telling the music library
named as the audiobook one (:func:`deadwax.sync.audiobooks.check_not_music`).
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import TYPE_CHECKING

from deadwax.library import layout
from deadwax.snapshot.manifest import normalise_isrc

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Iterable, Mapping

    from deadwax.sync.subsonic import Song

logger = logging.getLogger(__name__)


def identities_of(song: Song, by_mbid: Mapping[str, str]) -> list[str]:
    """Every identity this song answers to over Subsonic, best first, no repeats."""
    found: list[str] = []
    if song.musicbrainz_id is not None:
        mapped = by_mbid.get(song.musicbrainz_id.lower())
        if mapped is not None:
            found.append(mapped)
    found.extend(isrc for raw in song.isrcs if (isrc := normalise_isrc(raw)) is not None)
    if song.path is not None and (key := key_in_path(song.path)) is not None:
        found.append(key)
    return list(dict.fromkeys(found))


def key_in_path(path: str) -> str | None:
    """The deadwax key in a file name, or ``None``. Directories are ignored.

    Navidrome sees the library under its own mount point, and since 0.58 its
    native API reports paths relative to the library root. Neither matters:
    the key is in the file name, which is the part every mount agrees on.
    """
    return layout.key_of(Path(path))


class Catalogue:
    """Navidrome's library, indexed by deadwax identity.

    ``native`` is the fallback for songs Subsonic leaves unplaced. It is
    consulted at most once, only when an answer is actually missing, and never
    once Subsonic has shown it reports real paths: *Report Real Path* is a
    setting of the calling player, so one real path means every path is real,
    and the native listing would only repeat them. A pending row — a track not
    downloaded yet — then costs nothing but its own absence.
    """

    def __init__(
        self,
        songs: Iterable[Song],
        *,
        by_mbid: Mapping[str, str],
        native: Callable[[], Mapping[str, str]] | None = None,
        parts: Collection[str] = (),
    ) -> None:
        self._native = native
        self._candidates: dict[str, list[str]] = {}
        #: What each audiobook part's tags and name carry: never an identity.
        self._withheld: dict[str, list[str]] = {}
        #: Songs whose file name holds a key, as deadwax names every music file.
        self._named: set[str] = set()
        for song in songs:
            into = self._withheld if song.id in parts else self._candidates
            self._candidates.setdefault(song.id, [])
            into.setdefault(song.id, []).extend(identities_of(song, by_mbid))
            if song.path is not None and key_in_path(song.path) is not None:
                self._named.add(song.id)
                self._native = None
        self._index = self._build_index()

    def __len__(self) -> int:
        return len(self._candidates)

    def __contains__(self, song_id: object) -> bool:
        return song_id in self._candidates

    def identity_of(self, song_id: str) -> str | None:
        """The identity a song is read back as, or ``None`` if nothing places it."""
        known = self.known(song_id)
        if known is None and self._complete():
            known = self.known(song_id)
        return known

    def identities(self, song_id: str) -> tuple[str, ...]:
        """Every identity a song answers to, best first, its real path asked for if need be.

        What finds a deleted song's file (#55): the file is named by whichever
        key acquire filed it under, which need not be the one it is read back as.
        """
        self._complete()
        return tuple(self._candidates.get(song_id, ()))

    def carries_identity(self, song_id: str) -> bool:
        """Whether a song's tags or name carry an identity, an audiobook part's included."""
        self._complete()
        return bool(self._candidates.get(song_id) or self._withheld.get(song_id))

    def named_by_deadwax(self, song_id: str) -> bool:
        """Whether a song's file name holds a key: a music file, never a narrated part."""
        self._complete()
        return song_id in self._named

    def known(self, song_id: str) -> str | None:
        """The identity a song is read back as, from what is already listed: no request."""
        candidates = self._candidates.get(song_id)
        return candidates[0] if candidates else None

    def song_for(self, key: str, *, prefer: Collection[str] = ()) -> str | None:
        """A song holding this identity, or ``None`` if Navidrome has none.

        Two files can hold one identity. ``prefer`` names songs already in the
        playlist, so a duplicate file does not swap one song ID for another on
        every run; otherwise the choice is the smallest ID, for the same reason.
        """
        songs = self._index.get(key)
        if not songs and self._complete():
            songs = self._index.get(key)
        if not songs:
            return None
        preferred = [song_id for song_id in songs if song_id in prefer]
        return min(preferred or songs)

    def _complete(self) -> bool:
        """Ask the native API for every real path, once. Returns whether anything was added."""
        native, self._native = self._native, None
        if native is None:
            return False
        added = False
        for song_id, path in native().items():
            key = key_in_path(path)
            candidates = self._withheld.get(song_id, self._candidates.get(song_id))
            if key is None or candidates is None:
                continue
            self._named.add(song_id)
            if key in candidates:
                continue
            candidates.append(key)
            added = True
        if added:
            self._index = self._build_index()
        return added

    def _build_index(self) -> dict[str, list[str]]:
        index: dict[str, list[str]] = {}
        for song_id, candidates in self._candidates.items():
            for key in candidates:
                index.setdefault(key, []).append(song_id)
        return index
