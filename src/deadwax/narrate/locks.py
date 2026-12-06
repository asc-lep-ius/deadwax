"""One lock file per book, so two narrations of one book never run at once (#66's step 10).

The lock is an ``flock`` on ``<root>/.locks/<book id>.lock``, inside the
audiobook library whose files it guards, so every checkout on the box shares it
and narrate still writes nowhere but under ``DEADWAX_AUDIOBOOK_ROOT``. The
directory is dot-prefixed, so Navidrome's scanner skips it as it skips a part
still being written. It is taken without waiting: a book already being
narrated is refused, naming the lock, rather than narrated a second time once
the first has finished -- the watch tries it again on its next look, and the
owner's ``--book`` says so.

The file is left in place when the lock is released: removing it would race a
second process that has opened it and is about to lock it.
"""

from __future__ import annotations

import errno
import fcntl
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING

from deadwax.narrate.layout import LayoutError
from deadwax.narrate.paths import OutsideRootError, inside

if TYPE_CHECKING:
    from collections.abc import Generator

LOCK_DIR = ".locks"
LOCK_SUFFIX = ".lock"


class BookBusyError(Exception):
    """Another narration of the same book holds its lock."""


def lock_path(root: Path, book_id: str) -> Path:
    """Where ``book_id``'s lock lives, refused unless it resolves inside ``root``."""
    if not book_id.isalnum():
        raise ValueError(f"{book_id!r} is not a book id")
    try:
        return inside(root, Path(LOCK_DIR) / f"{book_id}{LOCK_SUFFIX}")
    except OutsideRootError as exc:
        raise LayoutError(f"refused to lock {exc}") from exc


@contextmanager
def book_lock(root: Path, book_id: str) -> Generator[None]:
    """Hold ``book_id``'s lock for the block, or raise :class:`BookBusyError` at once."""
    path = lock_path(root, book_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno not in (errno.EAGAIN, errno.EACCES):
                raise
            raise BookBusyError(
                f"book {book_id[:8]} is already being narrated (it holds {path})"
            ) from exc
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)
