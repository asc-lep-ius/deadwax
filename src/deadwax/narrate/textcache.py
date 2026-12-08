"""A book's extracted text, cached uncommitted, and the owner's edits that win over it.

``cache/books/<id>/NN.txt`` holds one section, one block per line:

- ``# Title`` is a heading;
- ``*`` alone is a scene break (``* `` with a trailing space reads the same);
- any other line is a paragraph.

Blank lines are ignored, so an editor that adds one changes nothing. There is no
escape: a paragraph that would read back as a heading or a scene break is refused
when written, so what is written always reads back as the same blocks.

An owner's edit lives at ``cache/books/<id>/edited/NN.txt`` in the same format,
and wins over the extracted text whenever it exists. Re-extraction rewrites
``NN.txt`` and never touches ``edited/``, which is why edits go there.

Uncommitted and rebuildable: the source kept beside the audiobook library is the
truth, and this is only what the extractor last made of it.
"""

from __future__ import annotations

import hashlib
import os
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from deadwax.narrate.manifest import SHA256_PATTERN

if TYPE_CHECKING:
    from collections.abc import Sequence

HEADING_MARK = "# "
SCENE_BREAK_MARK = "*"
EDITED_DIR = "edited"
SECTION_SUFFIX = ".txt"


class TextCacheError(Exception):
    """A section's text cannot be read or written as the cache format says."""


@dataclass(frozen=True)
class Heading:
    text: str


@dataclass(frozen=True)
class SceneBreak:
    pass


@dataclass(frozen=True)
class Paragraph:
    text: str


Block = Heading | SceneBreak | Paragraph


def parse(text: str) -> tuple[Block, ...]:
    """The blocks a section file holds."""
    blocks: list[Block] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line == SCENE_BREAK_MARK:
            blocks.append(SceneBreak())
        elif raw.lstrip().startswith(HEADING_MARK) and (heading := line[1:].strip()):
            blocks.append(Heading(heading))
        else:
            blocks.append(Paragraph(line))
    return tuple(blocks)


def render(blocks: Sequence[Block]) -> str:
    """The section file for ``blocks``, refusing any block that would not read back as itself."""
    return "".join(f"{_line(block)}\n" for block in blocks)


def _line(block: Block) -> str:
    if isinstance(block, SceneBreak):
        return SCENE_BREAK_MARK
    _check_one_line(block.text)
    if isinstance(block, Heading):
        return f"{HEADING_MARK}{block.text}"
    if block.text == SCENE_BREAK_MARK or block.text.startswith(HEADING_MARK):
        raise TextCacheError(
            f"the paragraph {block.text!r} would read back as a heading or a scene break"
        )
    return block.text


def _check_one_line(text: str) -> None:
    # splitlines(), not "\n": parse() splits on every separator it knows, and a
    # PDF's form feed or an EPUB's U+2028 would read back as two paragraphs.
    if not text or text != text.strip() or text.splitlines() != [text]:
        raise TextCacheError(
            f"{text!r} is not one line of text without surrounding space, as a block must be"
        )


def digest(blocks: Sequence[Block]) -> str:
    """The SHA-256 of a section's text, as a book manifest's ``text_sha256`` records it."""
    return hashlib.sha256(render(blocks).encode("utf-8")).hexdigest()


class TextCache:
    """``cache/books/``: one directory per book, keyed by the book's id rather than its slug."""

    def __init__(self, directory: Path) -> None:
        self.directory = directory

    def extracted_path(self, book_id: str, n: int) -> Path:
        return self._book(book_id) / _name(n)

    def edited_path(self, book_id: str, n: int) -> Path:
        return self._book(book_id) / EDITED_DIR / _name(n)

    def is_edited(self, book_id: str, n: int) -> bool:
        return self.edited_path(book_id, n).is_file()

    def write(self, book_id: str, n: int, blocks: Sequence[Block]) -> Path:
        """Store the extracted text of section ``n``. An owner's edit is left as it is."""
        path = self.extracted_path(book_id, n)
        _write_atomically(path, render(blocks))
        return path

    def read(self, book_id: str, n: int) -> tuple[Block, ...]:
        """The text narration reads for section ``n``: the owner's edit if there is one."""
        edited = self.edited_path(book_id, n)
        path = edited if edited.is_file() else self.extracted_path(book_id, n)
        try:
            return parse(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError) as exc:
            raise TextCacheError(f"could not read section {n} of {book_id}: {exc}") from exc

    def _book(self, book_id: str) -> Path:
        # The id becomes a directory name, so it is held to its shape first.
        if not SHA256_PATTERN.match(book_id):
            raise TextCacheError(f"{book_id!r} is not a book's id")
        return self.directory / book_id


def _name(n: int) -> str:
    if n < 0:
        raise TextCacheError(f"there is no section {n}")
    return f"{n:02d}{SECTION_SUFFIX}"


def _write_atomically(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    temporary = Path(name)
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            stream.write(text)
        os.replace(temporary, path)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise
