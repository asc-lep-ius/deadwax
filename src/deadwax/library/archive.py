"""Where a deleted song's file goes: out of the library, never out of existence.

A song the owner deletes from the phone (#55) leaves the library so Navidrome
stops serving it, and goes to the archive root at the same relative path, as
the very bytes it was: the move is a rename, or, across filesystems, a copy
whose bytes are compared before the original is unlinked. Nothing is ever
re-encoded and nothing is ever removed without its copy in place.

The archive root is ``DEADWAX_ARCHIVE_ROOT``, or ``<library>-archive`` beside
the library — on the same disk as far as the layout can make it, so the move
is one atomic rename. Nothing reads the archive: it is there to be moved back
from by hand.

This lives in ``library`` because the library's layout is ``library``'s to
own; ``sync`` decides *when* a file goes, and calls this to move it.

A directory the move leaves empty — the album of a single, its artist — is
taken out too, so the library does not fill with folders of nothing; only an
empty one, which ``rmdir`` alone can remove.

Each move is safe to repeat. A file already in the archive and gone from the
library is done; one in both places is refused rather than overwritten either
way, since one of the two is not the file the ban recorded.
"""

from __future__ import annotations

import errno
import hashlib
import os
import shutil
import tempfile
from pathlib import Path, PurePosixPath

#: Beside the library, under its name: ``/srv/music`` archives to ``/srv/music-archive``.
DEFAULT_SUFFIX = "-archive"

#: Read through the file a megabyte at a time when comparing a copy.
_CHUNK = 1 << 20


class ArchiveError(Exception):
    """A file could not be moved to the archive; the library is as it was."""


def default_root(library_root: Path) -> Path:
    """``<library>-archive``, beside the library."""
    return library_root.parent / f"{library_root.name}{DEFAULT_SUFFIX}"


def relative_to_library(library_root: Path, path: Path) -> PurePosixPath:
    """A library file's path as the ban records it: relative, with forward slashes."""
    return PurePosixPath(path.relative_to(library_root).as_posix())


def archived(archive_root: Path, relative: PurePosixPath) -> bool:
    return (archive_root / relative).is_file()


def move(library_root: Path, archive_root: Path, relative: PurePosixPath) -> Path:
    """Move ``<library>/<relative>`` to ``<archive>/<relative>``. Returns where it is now.

    Raises :class:`ArchiveError`, having moved nothing, when the file is in
    neither place or in both.
    """
    if relative.is_absolute() or ".." in relative.parts:
        raise ArchiveError(f"{relative} is not a path inside the library")
    source, target = library_root / relative, archive_root / relative
    if target.exists():
        if not source.exists():
            return target
        raise ArchiveError(
            f"{target} is already in the archive and {source} is still in the library. "
            "Neither was touched: one of them is not the file that was deleted, and only a "
            "person can say which."
        )
    if not source.is_file():
        raise ArchiveError(f"{source} is not in the library, nor {target} in the archive")
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.rename(source, target)
        except OSError as exc:
            if exc.errno != errno.EXDEV:
                raise
            _copy_across(source, target)
    except OSError as exc:
        raise ArchiveError(f"could not move {source} to {target}: {exc}") from exc
    _prune(source.parent, library_root)
    return target


def _prune(directory: Path, library_root: Path) -> None:
    """Take out the album and artist directories the move left empty, up to the library."""
    while directory != library_root and library_root in directory.parents:
        try:
            directory.rmdir()
        except OSError:
            return
        directory = directory.parent


def _copy_across(source: Path, target: Path) -> None:
    """Copy to another filesystem, check every byte arrived, and only then unlink."""
    handle, name = tempfile.mkstemp(dir=target.parent, prefix=f".{target.name}.", suffix=".tmp")
    os.close(handle)
    temporary = Path(name)
    try:
        shutil.copy2(source, temporary)
        with temporary.open("rb") as stream:
            os.fsync(stream.fileno())
        if _digest(temporary) != _digest(source):
            raise OSError(f"the copy at {temporary} differs from {source}")
        os.replace(temporary, target)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise
    source.unlink()


def _digest(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(_CHUNK):
            digest.update(chunk)
    return digest.hexdigest()
