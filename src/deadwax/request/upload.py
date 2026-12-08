"""A book shared from the phone, into narrate's inbox: its name, its type, and its bytes.

``POST /upload`` (#295) is the first route that writes bytes from the network to
the server's disk, so everything about the file is checked before a byte of it
is: the name the shortcut sends in ``X-Filename``, cut down to a base name that
cannot leave the inbox; the type, by the extension and then by the first bytes
(#297), since the server never parses the file; and the size, under
``REQUEST_UPLOAD_MAX_BYTES``.

The first bytes are checked as they arrive, before the staged file is linked:
a zip's header for an EPUB, DOCX or ODT, ``%PDF-`` for a PDF, ``BOOKMOBI`` at
offset 60 for a MOBI or AZW3, each audio container's own header, and, for a
text format, no NUL byte in the first 64 KB. That narrows what reaches the
extractors; it is not a parser, and a well-formed malicious book passes it.

The body comes with a ``Content-Length``, refused up front when it is over the
cap, or chunked (#296), its chunk-size lines read with a bound and the cap
counted as the chunks arrive. Either way the bytes are streamed to
``.<stamp>-<name>.part``, made with ``O_EXCL``, then ``fsync``\\ ed and linked to
``<stamp>-<name>``, which never replaces a file already there. Narrate's watch
skips dot-files, so it never takes in a half-written upload, and a body that
breaks off -- short of its length, before its last chunk, or by a timeout or a
reset -- is never given a stamped name: its staged file is removed and the
phone told why. One a crash left behind is removed at the server's next start,
once it is a day old (:func:`sweep`).
"""

from __future__ import annotations

import contextlib
import logging
import os
import re
import stat
import unicodedata
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from http import HTTPStatus
from typing import TYPE_CHECKING, BinaryIO
from urllib.parse import unquote_to_bytes

from deadwax.narrate.dropped import AUDIO_FORMATS
from deadwax.narrate.intake import TEXT_FORMATS

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator
    from pathlib import Path

#: The header the shortcut names the shared file in, percent-encoded UTF-8. It is
#: not CORS-safelisted, so no web page can send it cross-site without a preflight
#: this server never approves: it is ``/upload``'s guard against a browser, as
#: the JSON content type is ``/add``'s.
FILENAME_HEADER = "X-Filename"

#: Every type narrate's watch takes in, text and audio alike.
ACCEPTED_FORMATS = (*TEXT_FORMATS, *AUDIO_FORMATS)

#: Where an install sets the largest file ``/upload`` takes.
MAX_BYTES_VARIABLE = "REQUEST_UPLOAD_MAX_BYTES"

#: The largest file ``/upload`` takes unless :data:`MAX_BYTES_VARIABLE` says
#: otherwise: room for a long ``.m4b``, and not for a video shared by mistake.
DEFAULT_MAX_BYTES = 2 * 1000**3

#: How much of the body is held in memory at once.
CHUNK_BYTES = 64 * 1024

#: The longest chunk-size line a chunked body may send, extensions included.
CHUNK_LINE_BYTES = 1024

#: A chunk size: hex, and never more digits than a 64-bit length needs.
CHUNK_SIZE = re.compile(rb"[0-9A-Fa-f]{1,16}")

#: The most trailer lines a chunked body may end with; none is ever read.
TRAILER_LINES = 32

#: The size units :func:`parse_size` reads, by their lower-cased name.
SIZE_UNITS = {
    "": 1,
    "b": 1,
    **{
        f"{prefix}{suffix}": 1000**power
        for power, prefix in enumerate("kmgt", 1)
        for suffix in ("", "b")
    },
    **{
        f"{prefix}i{suffix}": 1024**power
        for power, prefix in enumerate("kmgt", 1)
        for suffix in ("", "b")
    },
}

#: A size as an install writes it: ``2000000000``, ``2GB``, ``1.5 GiB``.
SIZE = re.compile(r"\s*([0-9]+(?:\.[0-9]+)?)\s*([A-Za-z]*)\s*")

#: What :func:`parse_size` takes, for a refusal to name.
SIZE_FORMS = "a number of bytes, or one with a unit such as 2GB, 500MB or 1.5GiB"

#: The decimal units a size is told in, largest first.
SHOWN_UNITS = (("TB", 1000**4), ("GB", 1000**3), ("MB", 1000**2), ("KB", 1000))

#: The longest name a stored upload keeps after its stamp, in UTF-8 bytes.
NAME_BYTES = 150

#: The UTC time an upload arrived, in front of its name. ``narrate.dropped``
#: strips exactly this shape from a dropped audio file's name.
STAMP_FORMAT = "%Y%m%dT%H%M%SZ"

#: Where a refusal tells the owner to look to fix the shortcut.
SHORTCUT_DOC = "docs/phone/shortcut.md"

#: The mode a stored upload gets: the owner's, and narrate's in the owner's group.
FILE_MODE = 0o640

#: The name :func:`store` stages an upload under, and the only name :func:`sweep` removes.
STAGED = re.compile(r"\.[0-9]{8}T[0-9]{6}Z-.+\.part", re.DOTALL)

#: How old a staged file is before :func:`sweep` takes it for a crash's leftover.
STALE_AFTER = timedelta(days=1)

#: How far into a text format :func:`signature_refusal` looks for a NUL byte.
TEXT_HEAD_BYTES = 64 * 1024

#: The zip local-file header an EPUB, DOCX and ODT all start with.
_ZIP = (0, b"PK\x03\x04")
_ID3 = (0, b"ID3")
_OGG = (0, b"OggS")
_MP4 = (4, b"ftyp")

#: Each signed format: the name a refusal gives it, and the ``(offset, bytes)``
#: any one of which its first bytes must carry. An MP3 may open on a bare frame
#: sync rather than ID3, which :func:`_frame_sync` reads; a FLAC may carry an
#: ID3 tag in front of ``fLaC``, as some taggers write it.
SIGNATURES: dict[str, tuple[str, tuple[tuple[int, bytes], ...]]] = {
    "epub": ("an EPUB", (_ZIP,)),
    "docx": ("a DOCX document", (_ZIP,)),
    "odt": ("an ODT document", (_ZIP,)),
    "pdf": ("a PDF", ((0, b"%PDF-"),)),
    "mobi": ("a MOBI ebook", ((60, b"BOOKMOBI"),)),
    "azw3": ("an AZW3 ebook", ((60, b"BOOKMOBI"),)),
    "m4b": ("an M4B audiobook", (_MP4,)),
    "m4a": ("an M4A audio file", (_MP4,)),
    "mp3": ("an MP3", (_ID3,)),
    "opus": ("an Opus audio file", (_OGG,)),
    "ogg": ("an Ogg audio file", (_OGG,)),
    "flac": ("a FLAC audio file", ((0, b"fLaC"), _ID3)),
}

#: The text formats, checked only for being text: their encoding is the extractor's.
PLAIN_FORMATS = {
    "html": "an HTML page",
    "htm": "an HTML page",
    "md": "a Markdown file",
    "txt": "a text file",
}

#: What an upload with no bytes in it is told.
_EMPTY = "the file is empty; nothing was queued"

logger = logging.getLogger(__name__)


class UploadRefused(Exception):
    """An upload not taken, with the status and the message the phone is shown."""

    def __init__(self, status: HTTPStatus, message: str) -> None:
        super().__init__(message)
        self.status = status


def declared_length(
    content_length: str | None, transfer_encoding: str | None, cap: int
) -> int | None:
    """The body's declared length, ``None`` for a chunked one; refused unless this route reads it.

    A length over ``cap`` is refused here, before a byte of the body is read.
    """
    if transfer_encoding is not None:
        if content_length is not None:
            raise UploadRefused(
                HTTPStatus.BAD_REQUEST,
                "the upload is both chunked and of a declared length; send one or the other",
            )
        if transfer_encoding.strip().lower() != "chunked":
            raise UploadRefused(
                HTTPStatus.NOT_IMPLEMENTED,
                f"Transfer-Encoding {transfer_encoding} is not read here: send the file chunked "
                "or with a Content-Length",
            )
        return None
    if content_length is None:
        raise UploadRefused(HTTPStatus.LENGTH_REQUIRED, "send the file with a Content-Length")
    try:
        length = int(content_length)
    except ValueError:
        length = -1
    if length < 0:
        raise UploadRefused(HTTPStatus.BAD_REQUEST, "Content-Length is not a length")
    if length == 0:
        raise UploadRefused(HTTPStatus.BAD_REQUEST, _EMPTY)
    if length > cap:
        raise too_large(cap, length)
    return length


def too_large(cap: int, size: int | None = None) -> UploadRefused:
    """The refusal of a file over ``cap``, saying the cap and where it is set."""
    what = f"the file is {shown(size)}, more" if size is not None else "the file is more"
    return UploadRefused(
        HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
        f"{what} than the {shown(cap)} this server takes ({MAX_BYTES_VARIABLE}); "
        "nothing was queued",
    )


def shown(size: int) -> str:
    """``size`` in decimal units, as a person reads it: ``2 GB``, ``1.5 KB``, ``999 bytes``."""
    for unit, scale in SHOWN_UNITS:
        if size >= scale:
            return f"{size / scale:.1f}".removesuffix(".0") + f" {unit}"
    return f"{size} bytes"


def parse_size(value: str) -> int | None:
    """A positive number of bytes from ``2000000000``, ``2GB`` or ``1.5 GiB``; else ``None``.

    A unit is decimal (``KB``, ``MB``, ``GB``, ``TB``, or their first letter) or
    binary (``KiB`` .. ``TiB``), in any case.
    """
    found = SIZE.fullmatch(value)
    if found is None:
        return None
    scale = SIZE_UNITS.get(found.group(2).lower())
    if scale is None:
        return None
    try:
        size = int(Decimal(found.group(1)) * scale)
    except InvalidOperation:
        return None
    return size if size >= 1 else None


def body(stream: BinaryIO, length: int | None, cap: int) -> Iterator[bytes]:
    """The upload's bytes, read as they are asked for: ``length`` of them, or chunked."""
    return _fixed(stream, length) if length is not None else _chunked(stream, cap)


def file_name(header: str | None) -> str:
    """The base name to store an upload under, from its ``X-Filename`` header.

    ``http.server`` hands the header over decoded as latin-1, so it is taken back
    to bytes that way, percent-decoded, and read as UTF-8. Only the part after
    the last separator is kept, NFC-normalised and stripped of control
    characters, and refused unless its extension is a type narrate takes in.
    """
    if header is None:
        raise UploadRefused(
            HTTPStatus.BAD_REQUEST,
            f"no {FILENAME_HEADER} header: the Narrate shortcut sends the shared file's name "
            f"in it, as {SHORTCUT_DOC} says",
        )
    try:
        decoded = unquote_to_bytes(header.encode("latin-1")).decode("utf-8")
    except (UnicodeEncodeError, UnicodeDecodeError):
        raise UploadRefused(
            HTTPStatus.BAD_REQUEST,
            f"{FILENAME_HEADER} is not a file name in percent-encoded UTF-8: percent-encode "
            f"the file name in the Narrate shortcut's script, as {SHORTCUT_DOC} says",
        ) from None
    base = decoded.replace("\\", "/").rsplit("/", 1)[-1]
    kept = "".join(c for c in unicodedata.normalize("NFC", base) if not _is_control(c)).strip()
    stem, dot, extension = kept.rpartition(".")
    if not dot or extension.lower() not in ACCEPTED_FORMATS:
        raise UploadRefused(
            HTTPStatus.UNSUPPORTED_MEDIA_TYPE,
            f"{kept or 'the file'} is not a book narrate reads; it takes "
            f"{', '.join('.' + format_ for format_ in ACCEPTED_FORMATS)}",
        )
    return _capped(stem, f".{extension}")


def stamp(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime(STAMP_FORMAT)


def store(inbox: Path, name: str, chunks: Iterable[bytes], moment: datetime) -> str:
    """Write ``chunks`` into ``inbox`` as ``<stamp>-<name>``; that name.

    Staged under a dot-name first and linked into place only once every byte
    is on disk, so the watch never sees a part of a book. Raises
    :class:`UploadRefused` for a clash, an empty file, first bytes that are not
    the type ``name`` says (checked as soon as they arrive), or a body that breaks
    off, and lets any other :class:`OSError` through, removing what it staged either way.
    """
    if not inbox.is_dir():
        raise UploadRefused(
            HTTPStatus.SERVICE_UNAVAILABLE,
            f"the inbox {inbox} is not a folder on the server; nothing was queued",
        )
    stored = f"{stamp(moment)}-{name}"
    extension = name.rpartition(".")[2].lower()
    wanted = head_bytes(extension)
    staged = inbox / f".{stored}.part"
    try:
        descriptor = os.open(staged, os.O_WRONLY | os.O_CREAT | os.O_EXCL, FILE_MODE)
    except FileExistsError:
        raise UploadRefused(HTTPStatus.CONFLICT, _clash(name)) from None
    try:
        with os.fdopen(descriptor, "wb") as out:
            written = 0
            head = bytearray()
            for chunk in chunks:
                if len(head) < wanted:
                    head += chunk[: wanted - len(head)]
                    if len(head) == wanted:
                        _check_signature(name, extension, bytes(head))
                out.write(chunk)
                written += len(chunk)
            if not written:
                raise UploadRefused(HTTPStatus.BAD_REQUEST, _EMPTY)
            if len(head) < wanted:
                _check_signature(name, extension, bytes(head))
            out.flush()
            os.fsync(out.fileno())
        _link(staged, inbox / stored, name)
    finally:
        with contextlib.suppress(FileNotFoundError):
            staged.unlink()
    return stored


def head_bytes(extension: str) -> int:
    """How many first bytes of a file of ``extension`` its check reads; 0 for an unchecked one."""
    if extension in PLAIN_FORMATS:
        return TEXT_HEAD_BYTES
    if extension in SIGNATURES:
        return max(offset + len(magic) for offset, magic in SIGNATURES[extension][1])
    return 0


def signature_refusal(name: str, extension: str, head: bytes) -> str | None:
    """Why ``head``, a file's first bytes, is not the ``extension`` it is named; ``None`` if it is.

    ``head`` is :func:`head_bytes` long, or the whole file where it is shorter: a
    file too short to carry its signature is refused.
    """
    if extension in PLAIN_FORMATS:
        if b"\0" not in head:
            return None
        return (
            f"{name} is not {PLAIN_FORMATS[extension]}: it holds binary bytes, as a photo, "
            "a video or UTF-16 text does; nothing was queued"
        )
    if extension not in SIGNATURES:
        return None
    expected, magics = SIGNATURES[extension]
    if any(head[offset : offset + len(magic)] == magic for offset, magic in magics):
        return None
    if extension == "mp3" and _frame_sync(head):
        return None
    return f"{name} is not {expected}: its first bytes are another kind of file; nothing was queued"


def sweep(inbox: Path, now: datetime) -> list[str]:
    """Remove the staged uploads a crash left in ``inbox``, a day old or more; their names.

    Only a regular file named as :func:`store` stages one is taken, never through
    a symlink: everything else in the inbox is narrate's or the owner's.
    """
    oldest = (now - STALE_AFTER).timestamp()
    removed: list[str] = []
    with os.scandir(inbox) as entries:
        for entry in entries:
            if not STAGED.fullmatch(entry.name):
                continue
            found = entry.stat(follow_symlinks=False)
            if not stat.S_ISREG(found.st_mode) or found.st_mtime > oldest:
                continue
            try:
                os.unlink(entry.path)
            except OSError as exc:
                logger.warning("could not remove the stale upload %s: %s", entry.path, exc)
                continue
            removed.append(entry.name)
    return sorted(removed)


def _check_signature(name: str, extension: str, head: bytes) -> None:
    refusal = signature_refusal(name, extension, head)
    if refusal is not None:
        raise UploadRefused(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, refusal)


def _frame_sync(head: bytes) -> bool:
    """An MPEG audio frame's sync, eleven set bits, as an MP3 with no ID3 tag opens on."""
    return len(head) >= 2 and head[0] == 0xFF and head[1] & 0xE0 == 0xE0


def _fixed(stream: BinaryIO, length: int) -> Iterator[bytes]:
    remaining = length
    while remaining:
        chunk = _read(stream, min(CHUNK_BYTES, remaining))
        if not chunk:
            raise _broken(f"after {length - remaining} of {length} bytes")
        remaining -= len(chunk)
        yield chunk


def _chunked(stream: BinaryIO, cap: int) -> Iterator[bytes]:
    """A chunked body's data, its framing checked and the cap counted chunk by chunk."""
    received = 0
    while size := _chunk_size(stream, received):
        if received + size > cap:
            raise too_large(cap)
        remaining = size
        while remaining:
            data = _read(stream, min(CHUNK_BYTES, remaining))
            if not data:
                raise _broken(f"in a chunk, after {received} bytes")
            remaining -= len(data)
            received += len(data)
            yield data
        if _line(stream, received) != b"":
            raise UploadRefused(
                HTTPStatus.BAD_REQUEST,
                f"a chunk ran on past the size it declared, after {received} bytes; "
                "nothing was queued",
            )
    for _ in range(TRAILER_LINES):
        if _line(stream, received) == b"":
            return
    raise UploadRefused(
        HTTPStatus.BAD_REQUEST, "the upload's trailer never ends; nothing was queued"
    )


def _chunk_size(stream: BinaryIO, received: int) -> int:
    line = _line(stream, received)
    digits = line.split(b";", 1)[0].strip(b" \t")
    if not CHUNK_SIZE.fullmatch(digits):
        raise UploadRefused(
            HTTPStatus.BAD_REQUEST,
            f"a chunk's size is not a hex number, after {received} bytes; nothing was queued",
        )
    return int(digits, 16)


def _line(stream: BinaryIO, received: int) -> bytes:
    """One framing line, its line end gone, read no further than :data:`CHUNK_LINE_BYTES`."""
    try:
        line = stream.readline(CHUNK_LINE_BYTES + 1)
    except (TimeoutError, ConnectionError) as exc:
        raise _broken(f"after {received} bytes ({exc})") from None
    if len(line) > CHUNK_LINE_BYTES:
        raise UploadRefused(
            HTTPStatus.BAD_REQUEST,
            f"a chunk's size line is longer than {CHUNK_LINE_BYTES} bytes; nothing was queued",
        )
    if not line.endswith(b"\n"):
        raise _broken(f"after {received} bytes, before its last chunk")
    return line.removesuffix(b"\n").removesuffix(b"\r")


def _read(stream: BinaryIO, size: int) -> bytes:
    try:
        return stream.read(size)
    except (TimeoutError, ConnectionError) as exc:
        raise _broken(f"({exc})") from None


def _broken(where: str) -> UploadRefused:
    return UploadRefused(
        HTTPStatus.BAD_REQUEST,
        f"the upload stopped {where}; nothing was queued, so share the file again",
    )


def _link(staged: Path, stored: Path, name: str) -> None:
    """``staged`` at ``stored`` too, never over a file already there, made durable."""
    try:
        os.link(staged, stored)
    except FileExistsError:
        raise UploadRefused(HTTPStatus.CONFLICT, _clash(name)) from None
    directory = os.open(stored.parent, os.O_RDONLY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def _clash(name: str) -> str:
    return f"{name} was shared twice in one second; nothing was queued the second time"


def _capped(stem: str, extension: str) -> str:
    """``stem`` and ``extension`` within :data:`NAME_BYTES`, never splitting a character."""
    room = NAME_BYTES - len(extension.encode())
    encoded = stem.encode()
    if len(encoded) > room:
        # A cut through a character leaves its first bytes, which "ignore" drops.
        stem = encoded[:room].decode("utf-8", "ignore").rstrip()
    return f"{stem}{extension}"


def _is_control(character: str) -> bool:
    return unicodedata.category(character) == "Cc"
