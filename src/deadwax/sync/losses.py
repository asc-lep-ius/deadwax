"""Telling a playlist losing songs from somebody taking them out.

Three things look like the owner removing songs on the phone and are not, so
none of them is applied to the manifest as a removal:

* a song whose file has left the library — not under ``--library``, or not in
  Navidrome's listing — which Navidrome drops from every playlist on its own;
* a playlist that answers with no songs at all, after songs were pushed to it;
* a round that would take out more than half the playlist, until a second
  round reads the same.

The first is kept in the manifest and also *withheld*: left out of the push,
so a removal the owner did make is not undone by the sync putting the song
back. It stays withheld until its file is back under ``--library`` — as a
re-download puts it — or the owner adds it to the playlist again.

Pure functions over identities; the round trip decides what to do with them.
"""

from __future__ import annotations

from collections import Counter
from typing import TYPE_CHECKING

from deadwax.library import identity

if TYPE_CHECKING:
    from collections.abc import Sequence

    from deadwax.sync.identify import Catalogue
    from deadwax.sync.merge import Merge
    from deadwax.sync.rows import Library


class LibraryMissing(Exception):
    """No audio file under the library root at all, so no file can be judged gone."""


def gone(
    base: Sequence[str], pulled: Sequence[str], library: Library, catalogue: Catalogue
) -> set[str]:
    """Identities the playlist dropped whose file has left the library.

    A library with no files in it at all raises :class:`LibraryMissing`
    instead: that is an unmounted disk or a wrong ``--library``, and read as
    every file gone at once it would keep every song taken out on the phone.
    """
    missing = set(Counter(base) - Counter(pulled))
    if not missing:
        return set()
    if library.empty():
        raise LibraryMissing(library.root)
    return {key for key in missing if library.find(key) is None or catalogue.song_for(key) is None}


def withheld(
    previous: Sequence[str],
    *,
    base: Sequence[str],
    pulled: Sequence[str],
    merged: Merge,
    library: Library,
) -> tuple[str, ...]:
    """The copies kept in the manifest that the push must not put back, sorted.

    Those withheld before, less any the owner added to the playlist again, and
    those this round kept because their file left — each only while the
    manifest still holds it and its file is still missing from the library.
    """
    readded = Counter(pulled) - Counter(base)
    left = Counter(key for row in merged.left_library if (key := identity.key_for(row)))
    held = Counter(key for row in merged.tracks if (key := identity.key_for(row)))
    candidates = ((Counter(previous) - readded) + left) & held
    return tuple(
        sorted(
            key
            for key, count in candidates.items()
            if library.find(key) is None
            for _ in range(count)
        )
    )


def held_removal(
    merged: Merge, base: Sequence[str], previous: tuple[str, ...] | None
) -> tuple[str, ...] | None:
    """The removal to hold back for a second reading, or ``None`` to apply it now.

    A removal of more than half the playlist is held unless the round before
    held exactly the same one.
    """
    if len(merged.removed) * 2 <= len(base):
        return None
    removing = tuple(sorted(key for row in merged.removed if (key := identity.key_for(row))))
    return None if previous == removing else removing
