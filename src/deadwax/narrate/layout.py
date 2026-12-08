"""Where a book's parts go in the audiobook library, and nowhere else.

``<root>/<Author>/<Title> [<id first 8>]/NNN - <part title>.opus``: the id
suffix keeps two editions with one title out of each other's folders, and three
digits sort a forty-hour book. A part is spoken into a dot-prefixed name beside
its final one, which Navidrome's scanner and watcher both ignore, and renamed
only once it is whole.

Title and author are metadata from the book, so each becomes a path segment
only after it is NFC-normalised, the separators, control characters and leading
dots are taken out of it, and it is cut to :data:`SEGMENT_BYTES` -- the folder's
id suffix and a part's number and extension kept whole inside that cut, so two
long titles that agree on their first 120 bytes still get two folders. Every
path is then resolved and asserted to be inside ``DEADWAX_AUDIOBOOK_ROOT``
before it is touched.
"""

from __future__ import annotations

import re
import unicodedata
from typing import TYPE_CHECKING

from deadwax.narrate.manifest import CLASH_ID_LENGTH
from deadwax.narrate.paths import OutsideRootError, inside

if TYPE_CHECKING:
    from pathlib import Path

    from deadwax.narrate.manifest import Book

UNKNOWN_AUTHOR = "Unknown author"
PART_SUFFIX = ".opus"
WRITING_PREFIX = "."
#: The most UTF-8 bytes one path segment may take, suffixes included.
SEGMENT_BYTES = 120
_SEPARATORS = frozenset("/\\")
#: Leading dots and the whitespace between them, so ". .x" cannot hide behind a space.
_LEADING = re.compile(r"^[.\s]+")
#: The UTC stamp ``request``'s ``/upload`` puts in front of a shared file's name
#: (#295), and nothing else: it is when the file arrived, never part of a title.
REQUEST_STAMP = re.compile(r"\A[0-9]{8}T[0-9]{6}Z-")


class LayoutError(Exception):
    """A book whose files would land outside the audiobook library."""


def segment(text: str | None, room: int = SEGMENT_BYTES) -> str:
    """``text`` as one path segment of at most ``room`` UTF-8 bytes.

    NFC, then no separator, control character or leading dot; ``.`` and ``..``
    come out empty, as does anything with nothing left, for the caller's fallback.
    """
    if text is None:
        return ""
    kept = "".join(
        char
        for char in unicodedata.normalize("NFC", text)
        if char not in _SEPARATORS and unicodedata.category(char) != "Cc"
    )
    return _cut(_LEADING.sub("", kept).rstrip(), room)


def unstamped(name: str) -> str:
    """An uploaded file's name without the stamp request put in front of it, if any.

    What a book with no title of its own is named by. The manifest keeps the
    stamped name as its source: that is the file's real name in the inbox.
    """
    return REQUEST_STAMP.sub("", name, count=1)


def book_folder(book: Book, root: Path) -> Path:
    """The book's own folder, refused unless it resolves inside ``root``."""
    author = segment(book.author) or UNKNOWN_AUTHOR
    suffix = f" [{book.id[:CLASH_ID_LENGTH]}]"
    room = SEGMENT_BYTES - _size(suffix)
    stem = unstamped(book.source.name).rsplit(".", 1)[0]
    title = segment(book.title, room) or segment(stem, room) or book.id[:CLASH_ID_LENGTH]
    return _inside(root, f"{author}/{title}{suffix}")


def part_name(n: int, title: str | None) -> str:
    prefix = f"{n:03d} - "
    room = SEGMENT_BYTES - _size(prefix) - _size(PART_SUFFIX) - _size(WRITING_PREFIX)
    return f"{prefix}{segment(title, room) or f'Part {n}'}{PART_SUFFIX}"


def part_path(folder: Path, root: Path, n: int, title: str | None) -> Path:
    """A part's final path in ``folder``, refused unless it resolves inside ``root``."""
    path = folder / part_name(n, title)
    _inside(root, path)
    return path


def writing_path(path: Path) -> Path:
    """Where a part is written until it is whole: the same name, dot-prefixed."""
    return path.with_name(f"{WRITING_PREFIX}{path.name}")


def _size(text: str) -> int:
    return len(text.encode("utf-8"))


def _cut(text: str, room: int) -> str:
    """``text`` cut to ``room`` UTF-8 bytes, never inside a character."""
    return text.encode("utf-8")[:room].decode("utf-8", "ignore").rstrip()


def _inside(root: Path, name: str | Path) -> Path:
    try:
        return inside(root, name)
    except OutsideRootError as exc:
        raise LayoutError(f"refused to write {exc}") from exc
