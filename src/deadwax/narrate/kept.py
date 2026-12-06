"""A book's narrated parts found by their ``DEADWAX_PART_HASH``, wherever its folders hold them.

A part is identified by its hash, never its file name (#115). A title edit
renames a part (a section's title) or moves every part to another folder (the
book's title or author) without changing what any of them speaks, so a rerun
looks for each hash it wants in the book's folder and in every folder the
manifest's parts name, not only at today's final name.

Only a regular file directly in one of those folders is looked at: never a
symlink, never a dot-prefixed one -- a part still being encoded already
carries its tags -- and, where a reader for it is given, never one whose
``DEADWAX_BOOK`` is another book's, since two books that speak the same text
in the same voice share their hashes. Each file is handed out once, and a hash
settled by a part already standing is never handed out again, so a stale copy
cannot land in a second slot.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from deadwax.narrate.layout import WRITING_PREFIX
from deadwax.narrate.paths import OutsideRootError, inside

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Sequence
    from pathlib import Path

    from deadwax.narrate.manifest import Book

    TagReader = Callable[[Path], str | None]

logger = logging.getLogger(__name__)


def earlier_folders(book: Book, root: Path, folder: Path) -> list[Path]:
    """The folders the manifest's parts name other than ``folder``, each inside ``root``."""
    root = root.resolve()
    found: set[Path] = set()
    for part in book.parts:
        try:
            earlier = inside(root, part.file).parent
        except OutsideRootError:
            logger.warning(
                "%s: part %d names %r, outside the library", book.id[:8], part.n, part.file
            )
            continue
        if earlier != root and earlier != folder.resolve() and earlier.is_dir():
            found.add(earlier)
    return sorted(found)


@dataclass
class Found:
    """The files in ``folders`` carrying a ``wanted`` hash, read once, when first asked."""

    book_id: str
    folders: Sequence[Path]
    wanted: Collection[str]
    hash_of: TagReader
    #: Reads a file's ``DEADWAX_BOOK``; ``None`` takes every file's hash at its word.
    book_of: TagReader | None = None
    _index: dict[str, list[Path]] | None = field(default=None, init=False)

    def has(self, digest: str) -> bool:
        return bool(self._read().get(digest))

    def claim(self, digest: str) -> Path | None:
        """A file still carrying ``digest``, handed out at most once, or ``None``."""
        candidates = self._read().get(digest, [])
        while candidates:
            path = candidates.pop(0)
            if path.is_file() and not path.is_symlink() and self.hash_of(path) == digest:
                return path
        return None

    def take(self, path: Path) -> str | None:
        """Hand out the file at ``path``, returning the hash it carries, if it is still wanted."""
        for digest, paths in self._read().items():
            if path in paths:
                paths.remove(path)
                return digest if self.hash_of(path) == digest else None
        return None

    def settle(self, digest: str) -> None:
        """A part with ``digest`` stands in its slot: any other copy of it is stale."""
        self._read().pop(digest, None)

    def _read(self) -> dict[str, list[Path]]:
        if self._index is None:
            self._index = {}
            for folder in self.folders:
                for path in _parts_in(folder):
                    digest = self.hash_of(path)
                    if digest is None or digest not in self.wanted:
                        continue
                    if not self._of_this_book(path):
                        continue
                    self._index.setdefault(digest, []).append(path)
        return self._index

    def _of_this_book(self, path: Path) -> bool:
        return self.book_of is None or self.book_of(path) == self.book_id


def _parts_in(folder: Path) -> list[Path]:
    if not folder.is_dir():
        return []
    return [
        path
        for path in sorted(folder.iterdir())
        if not path.name.startswith(WRITING_PREFIX) and path.is_file() and not path.is_symlink()
    ]
