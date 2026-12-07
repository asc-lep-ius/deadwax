"""A dropped audiobook: who wrote it, what it is called, and its place in the library (#94).

A file in one of :data:`AUDIO_FORMATS` is an audiobook already, and is never
read for its audio, let alone re-encoded. Its author and title come from its
tags, else from its file name -- ``Author - Title.m4b``, or the whole stem as
the title -- and the log says so when the name was used, since a guess from a
file name is what the owner will find in Navidrome.

Like every upload it is kept byte-identical under ``DEADWAX_AUDIOBOOK_SOURCES``
as ``<id>.<format>``, as a hard link where the two share a disk, so the two
copies cost one. It is then placed, unchanged, at
``<root>/<Author>/<Title> [<id8>]/<its name>``, through the narration's
sanitising and containment (:mod:`deadwax.narrate.layout`). The folder is
unique by id, so nothing is overwritten; a file already there under that name
is checked anyway, and anything but the same bytes is refused.
"""

from __future__ import annotations

import errno
import hashlib
import logging
import os
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, cast

from deadwax.narrate.extract import CHUNK_BYTES
from deadwax.narrate.layout import (
    SEGMENT_BYTES,
    WRITING_PREFIX,
    LayoutError,
    book_folder,
    segment,
    unstamped,
)
from deadwax.narrate.manifest import CLASH_ID_LENGTH
from deadwax.narrate.paths import OutsideRootError, inside

if TYPE_CHECKING:
    from deadwax.narrate.manifest import Book

#: An audiobook dropped as it is.
AUDIO_FORMATS = ("m4b", "mp3", "opus", "ogg", "m4a", "flac")
#: Tags are uploaded text: anything longer is cut before it names a manifest or a folder.
TAG_CHARACTERS = 200
#: ``Author - Title`` in a file name with no tags.
NAME_SEPARATOR = " - "
logger = logging.getLogger(__name__)


class PlacementError(Exception):
    """A dropped audiobook could not be placed without overwriting or leaving the library."""


@dataclass(frozen=True)
class Described:
    """A dropped audiobook's author and title, and whether its file name gave either."""

    title: str | None
    author: str | None
    from_name: tuple[str, ...] = ()


def describe(upload: Path) -> Described:
    """Author and title from the file's tags, each falling back to its file name."""
    tags = _tags(upload)
    title = _first(tags, "title", "album")
    author = _first(tags, "artist", "albumartist")
    if title is not None and author is not None:
        return Described(title, author)
    named_author, named_title = _from_name(upload.name)
    from_name: list[str] = []
    if author is None and named_author is not None:
        author = named_author
        from_name.append("author")
    if title is None:
        title = named_title
        from_name.append("title")
    return Described(title, author, tuple(from_name))


def _tags(upload: Path) -> dict[str, list[str]]:
    import mutagen

    # mutagen ships incomplete annotations, and raises a different type per format
    # on a hostile file; nothing leaves here but strings, and a bad file has no tags.
    try:
        audio: object = mutagen.File(upload, easy=True)  # pyright: ignore[reportUnknownMemberType]
    except Exception as exc:  # noqa: BLE001 -- see above
        logger.info("%s: tags unreadable (%s); its name is used", upload.name, exc)
        return {}
    # Each format's tags are a mapping of its own, not a collections.abc.Mapping.
    lookup: object = getattr(getattr(audio, "tags", None), "get", None)
    found: dict[str, list[str]] = {}
    if not callable(lookup):
        return found
    for key in ("title", "album", "artist", "albumartist"):
        try:
            values: object = lookup(key)
        except (KeyError, ValueError):
            continue
        if isinstance(values, list) and values:
            found[key] = [str(value) for value in cast("list[object]", values)]
    return found


def _first(tags: dict[str, list[str]], *keys: str) -> str | None:
    for key in keys:
        for value in tags.get(key, ()):
            cleaned = _clean(value)
            if cleaned:
                return cleaned
    return None


def _from_name(name: str) -> tuple[str | None, str | None]:
    stem = unstamped(name).rsplit(".", 1)[0]
    author, separator, title = stem.partition(NAME_SEPARATOR)
    if separator and _clean(author) and _clean(title):
        return _clean(author), _clean(title)
    return None, _clean(stem)


def _clean(text: str) -> str | None:
    kept = " ".join(text.split())[:TAG_CHARACTERS].strip()
    return kept or None


def keep_linked(upload: Path, sources: Path, book_id: str, format_: str) -> str:
    """``upload`` kept as ``sources/<id>.<format>``; returns the name it is kept as.

    A hard link where the inbox and the sources share a disk, else a copy whose
    bytes are hashed against the id as they are written.
    """
    kept_as = f"{book_id}.{format_}"
    try:
        target = inside(sources, kept_as)
    except OutsideRootError as exc:
        raise PlacementError(str(exc)) from exc
    if target.exists():
        return kept_as
    sources.mkdir(parents=True, exist_ok=True)
    _link_or_copy(upload, target, book_id)
    return kept_as


def destination(book: Book, root: Path) -> Path:
    """Where a dropped audiobook lives: its book folder, under its own sanitised name."""
    try:
        folder = book_folder(book, root)
        # The extension is kept whole outside the cut: Navidrome finds audio by it.
        suffix = f".{book.source.format}"
        stem = unstamped(book.source.name).rsplit(".", 1)[0]
        room = SEGMENT_BYTES - len(suffix.encode("utf-8"))
        return inside(folder, (segment(stem, room) or book.id[:CLASH_ID_LENGTH]) + suffix)
    except (LayoutError, OutsideRootError) as exc:
        raise PlacementError(f"refused to place {book.source.name}: {exc}") from exc


def placed(book: Book, root: Path) -> bool:
    """Whether the book's file is in the library already, as the same bytes."""
    path = destination(book, root)
    return path.is_file() and _sha256(path) == book.id


def place(upload: Path, book: Book, root: Path) -> Path:
    """Put ``upload`` at its destination, byte-identical, then let the inbox's copy go.

    Never overwrites: a file already there with other bytes is refused.
    """
    target = destination(book, root)
    if target.exists():
        if not (target.is_file() and _sha256(target) == book.id):
            raise PlacementError(
                f"{target} already holds other bytes than {book.source.name}; not overwritten"
            )
    else:
        target.parent.mkdir(parents=True, exist_ok=True)
        _link_or_copy(upload, target, book.id)
    upload.unlink()
    return target


def _link_or_copy(upload: Path, target: Path, book_id: str) -> None:
    """``upload`` at ``target``, never over a file already there."""
    try:
        os.link(upload, target)
        return
    except FileExistsError as exc:
        raise PlacementError(f"{target} appeared meanwhile; not overwritten") from exc
    except OSError as exc:
        if exc.errno not in (errno.EXDEV, errno.EPERM, errno.ENOTSUP, errno.EMLINK):
            raise
    handle, name = tempfile.mkstemp(dir=target.parent, prefix=f"{WRITING_PREFIX}drop-")
    temporary = Path(name)
    try:
        digest = hashlib.sha256()
        with upload.open("rb") as reading, os.fdopen(handle, "wb") as writing:
            while chunk := reading.read(CHUNK_BYTES):
                digest.update(chunk)
                writing.write(chunk)
            writing.flush()
            os.fsync(writing.fileno())
        if digest.hexdigest() != book_id:
            raise PlacementError(f"{upload.name} changed while it was copied; left in the inbox")
        shutil.copymode(upload, temporary)
        os.link(temporary, target)
    except FileExistsError as exc:
        raise PlacementError(f"{target} appeared meanwhile; not overwritten") from exc
    finally:
        temporary.unlink(missing_ok=True)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as reading:
        while chunk := reading.read(CHUNK_BYTES):
            digest.update(chunk)
    return digest.hexdigest()
