"""The one way a book manifest is written: made and committed in one step, under the lock.

narrate never leaves a book manifest modified in the working tree. Every write
takes the checkout-wide lock ``sync`` and ``request`` already share
(:meth:`Repository.lock`), re-reads the manifest once the lock is held so a
change made while it waited is built on, writes, and commits that one file. A
commit that fails puts the file back as it was, so the tree is clean either way.

Because narrate never leaves one dirty, a dirty book manifest is always the
owner's edit: every write but ``--apply``'s refuses it, naming the command that
commits it.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from deadwax.narrate import manifest
from deadwax.sync.repository import RefusedError

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from deadwax.narrate.manifest import Book
    from deadwax.narrate.paths import BookPaths
    from deadwax.sync.repository import Repository

SUBJECT_PREFIX = "narrate:"


class OwnerEditError(RefusedError):
    """The manifest holds an owner's edit nobody has applied yet."""


class BookStore:
    """``manifests/books/`` in one checkout, read freely and written only through :meth:`save`."""

    def __init__(self, directory: Path, paths: BookPaths, repository: Repository) -> None:
        self.directory = directory
        self.paths = paths
        self.repository = repository

    def path(self, slug: str) -> Path:
        return manifest.path_for(self.directory, slug)

    def read(self, slug: str) -> Book:
        return manifest.read(self.path(slug), self.paths)

    def committed(self, slug: str) -> Book | None:
        """The book as ``HEAD`` records it, held to the same rules as the file on disk."""
        path = self.path(slug)
        text = self.repository.committed(path)
        if text is None:
            return None
        return manifest.parse_text(text, path, self.paths)

    def save(
        self,
        slug: str,
        make: Callable[[Book | None], Book | None],
        verb: str,
        body: str | Callable[[], str],
        *,
        owner_edit: bool = False,
    ) -> str | None:
        """Write and commit what ``make`` builds from the book as it stands once locked.

        ``make`` is given the manifest as it is on disk -- ``None`` for a new
        book -- and returns the book to record, or ``None`` to record nothing.
        Returns the commit's short hash, or ``None`` when nothing changed.
        Refuses a manifest with uncommitted changes unless ``owner_edit``. A
        callable ``body`` is asked once ``make`` has run, so it can say what
        ``make`` found.
        """
        path = self.path(slug)
        with self.repository.lock():
            self.repository.check_branch()
            if not owner_edit and path.exists() and self.repository.changed(path):
                raise OwnerEditError(
                    f"{path} has changes narrate did not make, so they are the owner's: "
                    f"run narrate --apply {slug} to commit them first"
                )
            previous = path.read_bytes() if path.exists() else None
            current = None if previous is None else manifest.read(path, self.paths)
            book = make(current)
            if book is None:
                return None
            # From the write to the commit, any failure -- an interrupt included --
            # puts the file back, or narrate's own write would later read as the owner's.
            try:
                manifest.write(path, book, self.paths)
                if not self.repository.changed(path):
                    return None
                message = body if isinstance(body, str) else body()
                return self._commit(path, f"{SUBJECT_PREFIX} {slug} {verb}", message)
            except BaseException:
                _restore(path, previous)
                raise

    def _commit(self, path: Path, subject: str, body: str) -> str:
        if self.repository.committed(path) is None:
            return self.repository.add(path, subject, body)
        return self.repository.commit(path, subject, body)


def _restore(path: Path, previous: bytes | None) -> None:
    if previous is None:
        path.unlink(missing_ok=True)
    else:
        path.write_bytes(previous)
