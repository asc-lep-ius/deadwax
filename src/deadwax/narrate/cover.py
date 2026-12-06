"""A book's cover, read from its kept source and embedded in each narrated part (#110).

Only an EPUB's cover is read: the package names it, either as the manifest item
whose ``properties`` carry ``cover-image`` (EPUB 3) or as the item a
``<meta name="cover">`` points at (EPUB 2). A JPEG or PNG is taken; anything
else -- an SVG, an XHTML cover page -- is no cover. A cover that cannot be read
is logged and left out, never a reason to stop narrating.

The picture goes in after the encode, through mutagen, as a front-cover
``METADATA_BLOCK_PICTURE``: ffmpeg cannot add art to an Opus stream, and the
audio is never encoded a second time to carry it (#12 settled the same for
songs in :func:`deadwax.library.tagging.write_artwork`).
"""

from __future__ import annotations

import logging
import zipfile
from dataclasses import dataclass
from typing import TYPE_CHECKING

from deadwax.narrate.epub_container import (
    CONTAINER,
    Container,
    named,
    resolve,
)
from deadwax.narrate.manifest import kept_source

if TYPE_CHECKING:
    from pathlib import Path

    from deadwax.narrate.manifest import Book
    from deadwax.narrate.paths import BookPaths

logger = logging.getLogger(__name__)

IMAGE_TYPES = frozenset({"image/jpeg", "image/png"})
PICTURE_FIELD = "metadata_block_picture"
#: The FLAC picture type for a front cover, which Vorbis comments borrow.
FRONT_COVER = 3


class CoverError(Exception):
    """A cover could not be embedded in a part."""


@dataclass(frozen=True)
class Cover:
    data: bytes
    mime: str


def of_book(book: Book, paths: BookPaths) -> Cover | None:
    """The cover of ``book``'s kept source, or ``None`` when it has none it can give."""
    if book.source.format != "epub":
        return None
    try:
        return epub_cover(kept_source(book, paths))
    # An uploaded EPUB is untrusted, and a corrupt member raises zlib's or EOF's
    # errors as readily as the container's own: a cover is never worth a book.
    except Exception as exc:
        logger.warning("%s: its cover cannot be read, so no part carries one: %s", book.id[:8], exc)
        return None


def epub_cover(path: Path) -> Cover | None:
    """The cover image the EPUB at ``path`` names, or ``None`` when it names no image."""
    with zipfile.ZipFile(path) as archive:
        container = Container(archive)
        rootfiles = named(container.xml(CONTAINER), "rootfile")
        package = next((each.get("full-path") for each in rootfiles if each.get("full-path")), None)
        if package is None:
            return None
        opf = container.xml(package)
        items = {item.get("id", ""): item for item in named(opf, "item")}
        flagged = (
            item for item in items.values() if "cover-image" in item.get("properties", "").split()
        )
        cover = next(flagged, None)
        if cover is None:
            meta = (m.get("content", "") for m in named(opf, "meta") if m.get("name") == "cover")
            cover = next((items[ref] for ref in meta if ref in items), None)
        if cover is None:
            return None
        mime = cover.get("media-type", "")
        member = resolve(package, cover.get("href", ""))
        if mime not in IMAGE_TYPES or member is None or member[0] not in container.names:
            return None
        data = container.read(member[0])
        return Cover(data, mime) if data else None


def embed(path: Path, cover: Cover) -> None:
    """Write ``cover`` into the Opus file at ``path`` as its front cover, in place."""
    import base64

    from mutagen.flac import Picture
    from mutagen.oggopus import OggOpus

    picture = Picture()
    picture.type = FRONT_COVER
    picture.mime = cover.mime
    picture.data = cover.data
    try:
        audio = OggOpus(path)
        audio[PICTURE_FIELD] = [base64.b64encode(picture.write()).decode("ascii")]
        audio.save()  # pyright: ignore[reportUnknownMemberType]
    except Exception as exc:  # mutagen raises a different type per failure
        raise CoverError(f"could not embed the cover into {path.name}: {exc}") from exc
