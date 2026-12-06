"""The narration lane's order: upload order, with every new book's part 1 first (#93).

Books are read in ``received_at`` order, but a book whose part 1 is not on
disk yet goes before any book already begun, and is read only as far as that
part while another book waits: a 20-hour book narrating when a second one is
extracted gives way once the part in flight lands, the second book's part 1
is read, and the first book carries on.

Nothing here is remembered. Whether a book has begun is read off the disk as
``narrate --list`` reads it (:mod:`~deadwax.narrate.listing`): part 1 stands
at its final name carrying the hash its span gets today. So the order a
restarted watch rebuilds from the manifests and the part tags is the order
it left.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from deadwax.narrate import layout, parts
from deadwax.narrate.lifecycle import part_hash
from deadwax.narrate.textcache import TextCacheError

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable
    from pathlib import Path

    from deadwax.narrate.commits import BookStore
    from deadwax.narrate.manifest import Book
    from deadwax.narrate.textcache import TextCache


@dataclass(frozen=True)
class Waiting:
    """An ``extracted`` book the lane could read now."""

    slug: str
    received_at: str
    #: Whether its part 1 already stands on disk.
    begun: bool


@dataclass(frozen=True)
class Turn:
    """The book to read next, and whether to give way once its part 1 has landed."""

    slug: str
    first_part_only: bool


def next_turn(waiting: Iterable[Waiting]) -> Turn | None:
    """The oldest book not yet begun, else the oldest book; ``None`` when nothing waits."""
    by_age = sorted(waiting, key=lambda each: (each.received_at, each.slug))
    if not by_age:
        return None
    fresh = [each for each in by_age if not each.begun]
    if not fresh:
        return Turn(by_age[0].slug, first_part_only=False)
    return Turn(fresh[0].slug, first_part_only=len(by_age) > 1)


def begun(
    book: Book, store: BookStore, cache: TextCache, hash_of: Callable[[Path], str | None]
) -> bool:
    """Whether the book's part 1 stands at its final name, carrying today's hash for it.

    A book whose parts cannot be planned counts as not begun: it goes first,
    and fails there as narration would fail it anyway.
    """
    try:
        texts = {s.n: cache.read(book.id, s.n) for s in book.sections if s.include}
        planned = parts.plan(book, texts)
        folder = layout.book_folder(book, store.paths.root)
        if not planned:
            return False
        first = planned[0]
        target = layout.part_path(folder, store.paths.root, first.n, first.title)
    except (parts.PlanError, layout.LayoutError, TextCacheError, OSError):
        return False
    return target.is_file() and hash_of(target) == part_hash(book, first.span)
