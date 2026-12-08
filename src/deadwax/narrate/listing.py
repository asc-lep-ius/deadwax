"""``narrate --list``: one line per book -- its state, its parts done, and why it is held.

"Narrating" is never stored, so how far an ``extracted`` book has got is read
off the disk: its parts are planned from the text cache as narration would plan
them, and a part counts as done when a file in the book's folders carries the
``DEADWAX_PART_HASH`` its span would get today -- at its final name, or where a
title edit left it for the next run to rename (#115). A file left by an earlier
narration, in another voice or of other text, is not counted.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, cast

from deadwax.narrate import kept, layout, parts
from deadwax.narrate.lifecycle import part_hash
from deadwax.narrate.manifest import MANIFEST_SUFFIX, BookManifestError
from deadwax.narrate.textcache import TextCacheError

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from deadwax.narrate.commits import BookStore
    from deadwax.narrate.manifest import Book
    from deadwax.narrate.textcache import TextCache

    #: Reads a part file's ``DEADWAX_PART_HASH`` tag, or ``None`` when it carries none.
    HashReader = Callable[[Path], str | None]


@dataclass(frozen=True)
class Line:
    slug: str
    state: str
    #: Parts done and parts in all, ``None`` where they cannot be known.
    done: int | None
    total: int | None
    held_reason: str | None = None

    def render(self) -> str:
        if self.total is None:
            progress = "parts unknown" if self.done is None else f"{self.done} parts"
        else:
            progress = f"{self.done} of {self.total} parts"
        text = f"{self.slug}  {self.state}  {progress}"
        if self.held_reason is not None:
            text += f"  held: {self.held_reason}"
        return text


def lines(store: BookStore, cache: TextCache, hash_of: HashReader) -> list[Line]:
    """Every book under ``store``, by slug. One that cannot be read says so in its line."""
    found: list[Line] = []
    for path in sorted(store.directory.glob(f"*{MANIFEST_SUFFIX}")):
        slug = path.name.removesuffix(MANIFEST_SUFFIX)
        try:
            book = store.read(slug)
        except BookManifestError as exc:
            found.append(Line(slug, "unreadable", None, None, held_reason=str(exc)))
            continue
        found.append(line(slug, book, store, cache, hash_of))
    return found


def line(slug: str, book: Book, store: BookStore, cache: TextCache, hash_of: HashReader) -> Line:
    if book.state == "narrated":
        return Line(slug, book.state, len(book.parts), len(book.parts))
    if book.state == "held":
        return Line(slug, book.state, 0, None, held_reason=book.held_reason)
    try:
        texts = {s.n: cache.read(book.id, s.n) for s in book.sections if s.include}
        planned = parts.plan(book, texts)
        folder = layout.book_folder(book, store.paths.root)
    except (parts.PlanError, layout.LayoutError, TextCacheError, OSError):
        return Line(slug, book.state, None, None)
    wanted = {part_hash(book, each.span) for each in planned}
    earlier = kept.earlier_folders(book, store.paths.root, folder)
    found = kept.Found(book.id, [folder, *earlier], wanted, hash_of)
    return Line(slug, book.state, sum(found.has(digest) for digest in wanted), len(planned))


def part_hash_tag(path: Path) -> str | None:
    """The hash a part was spoken for, as the encoder tagged it."""
    from deadwax.narrate.narrator import PART_HASH_TAG

    return tag(path, PART_HASH_TAG)


def tag(path: Path, name: str) -> str | None:
    """The first value of the tag ``name`` in an audio file, or ``None`` when it has none."""
    import mutagen

    # mutagen ships incomplete annotations; nothing leaves here but a str or None.
    try:
        audio = mutagen.File(path)  # pyright: ignore[reportUnknownMemberType]
    except Exception:  # mutagen raises a different type per format
        return None
    if audio is None:
        return None
    values: object = audio.get(name)  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
    if not isinstance(values, list) or not values:
        return None
    return str(cast("list[object]", values)[0])
