"""The book manifest: what was extracted from a book, what will be read, and why it is held.

``manifests/books/<slug>.json`` is the truth of one narrated book, together with
the source kept byte-identical under ``DEADWAX_AUDIOBOOK_SOURCES``. It holds the
section choices, the versions of the tools that made each part, and the hashes
of the parts -- never the book's text, which is cached uncommitted under
``cache/books/`` and rebuilt from the source.

The reader is strict where the playlist reader is lenient, because the owner is
expected to edit this file by hand: a state, a kind or a language this build does
not know is refused with the field named, rather than read as a default and
written back as one. Paths are held to their roots -- ``source.kept_as`` to the
kept sources, each part's ``file`` to the audiobook library -- and a manifest
naming anywhere else is refused whole. A newer ``book_schema_version`` is refused
too, rather than read and rewritten without the fields this build does not know.

The slug is only a file name. The stable key is :attr:`Book.id`, the SHA-256 of
the uploaded bytes: the same bytes are the same book, under whatever name.
"""

from __future__ import annotations

import json
import logging
import os
import re
import stat
import tempfile
import unicodedata
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from deadwax.narrate.paths import OutsideRootError, inside

if TYPE_CHECKING:
    from deadwax.narrate.paths import BookPaths

#: Bumped when the on-disk shape changes in a way a reader must notice.
BOOK_SCHEMA_VERSION = 1
READABLE_VERSIONS = (BOOK_SCHEMA_VERSION,)

MANIFEST_SUFFIX = ".json"

KINDS = ("text", "audio")
#: "Narrating" is never stored: it is read off the part tags on disk, so the
#: manifest is never left modified while a book is being read.
STATES = ("extracted", "narrated", "held")
#: The book's main language, which picks the one voice for the whole book.
#: ``und`` is "unsure", and holds the book until the owner names one.
LANGUAGES = ("en", "de", "und")
#: What would clear a hold, which the automatic retry matches against.
HOLD_KINDS = ("tool", "format", "check", "language")

#: The ``include_reason`` an owner's choice carries, which a retry keeps.
OWNER = "owner"
DEFAULT_BITRATE_KBPS = 64

#: A new manifest is meant to be committed and read, not private to narrate.
NEW_MANIFEST_MODE = 0o644

SHA256_PATTERN = re.compile(r"^[0-9a-f]{64}$")
SLUG_PATTERN = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
#: Appended to a slug another book already holds.
CLASH_ID_LENGTH = 8
FALLBACK_SLUG = "book"
#: The most UTF-8 bytes a new manifest's file name may take, its clash suffix and
#: ``.json`` included -- the library's folder segment cap (#91), well inside the
#: 255 bytes a file name can take, so a long title never fails extraction (#114).
SLUG_NAME_BYTES = 120
#: The longest file name a filesystem takes, so a longer slug cannot be on disk.
NAME_MAX_BYTES = 255

_SLUG_SEPARATORS = re.compile(r"[^a-z0-9]+")

logger = logging.getLogger(__name__)


class BookManifestError(Exception):
    """A file that should hold a book manifest cannot be read, or written, as one."""


@dataclass(frozen=True)
class Source:
    """The uploaded file, and where its bytes are kept."""

    name: str
    format: str
    bytes: int
    #: Relative to ``DEADWAX_AUDIOBOOK_SOURCES``, so the root can move.
    kept_as: str


@dataclass(frozen=True)
class HeldOn:
    """What would clear a hold: ``tool: pandoc``, ``format: pdf``, ``language: und``."""

    kind: str
    value: str


@dataclass(frozen=True)
class Versions:
    """The tools that made this book, as they were when it was extracted."""

    extractor: str
    normaliser: str
    #: The installed sherpa-onnx, or ``None`` until the first narration fills it.
    engine: str | None
    converter: str | None = None
    converter_version: str | None = None
    ocr_version: str | None = None


@dataclass(frozen=True)
class Voice:
    """The voice recorded at extraction, which narration reads instead of the configuration."""

    engine: str
    voice: str
    speed: float
    bitrate_kbps: int = DEFAULT_BITRATE_KBPS


@dataclass(frozen=True)
class Section:
    """One section of the book, and whether it is read."""

    n: int
    title: str | None
    words: int
    language: str
    include: bool
    include_reason: str
    text_sha256: str
    preview: str
    unknown_word_rate: float | None
    warnings: tuple[str, ...] = ()


@dataclass(frozen=True)
class SpanEnd:
    """One end of a part: a section, and a paragraph offset when the part splits it."""

    section: int
    paragraph: int | None = None


@dataclass(frozen=True)
class Span:
    first: SpanEnd
    last: SpanEnd


@dataclass(frozen=True)
class Part:
    """One narrated file, filled in by narration."""

    n: int
    title: str | None
    span: Span
    hash: str
    seconds: float
    #: Relative to ``DEADWAX_AUDIOBOOK_ROOT``, as the source's ``kept_as`` is to its root.
    file: str


@dataclass(frozen=True)
class Book:
    """A book, as its manifest records it."""

    id: str
    kind: str
    received_at: str
    source: Source
    title: str | None
    author: str | None
    language: str
    state: str
    held_reason: str | None
    held_on: HeldOn | None
    versions: Versions
    #: ``None`` for a book whose language is ``und``, until the owner names one.
    voice: Voice | None
    sections: tuple[Section, ...] = ()
    parts: tuple[Part, ...] = ()


def kept_source(book: Book, paths: BookPaths) -> Path:
    """Where the book's source is kept, refused unless it is inside the kept sources."""
    try:
        return inside(paths.sources, book.source.kept_as)
    except OutsideRootError as exc:
        raise BookManifestError(f"source.kept_as {exc}") from exc


def part_file(part: Part, paths: BookPaths) -> Path:
    """Where a part is written, refused unless it is inside the audiobook library."""
    try:
        return inside(paths.root, part.file)
    except OutsideRootError as exc:
        raise BookManifestError(f"parts[{part.n}].file {exc}") from exc


def check_paths(book: Book, paths: BookPaths) -> None:
    """Refuse a book naming any path outside the root it belongs to."""
    kept_source(book, paths)
    for part in book.parts:
        part_file(part, paths)


# --- writing -----------------------------------------------------------------


def to_json(book: Book) -> str:
    """Serialise a book. Byte-identical for identical input."""
    document = {
        "book_schema_version": BOOK_SCHEMA_VERSION,
        "id": book.id,
        "kind": book.kind,
        "received_at": book.received_at,
        "source": {
            "name": book.source.name,
            "format": book.source.format,
            "bytes": book.source.bytes,
            "kept_as": book.source.kept_as,
        },
        "title": book.title,
        "author": book.author,
        "language": book.language,
        "state": book.state,
        "held_reason": book.held_reason,
        "held_on": None if book.held_on is None else {book.held_on.kind: book.held_on.value},
        "versions": _versions_document(book.versions),
        "voice": None if book.voice is None else _voice_document(book.voice),
        "sections": [_section_document(section) for section in book.sections],
        "parts": [_part_document(part) for part in book.parts],
    }
    return json.dumps(document, indent=2, ensure_ascii=False) + "\n"


def _versions_document(versions: Versions) -> dict[str, object]:
    document: dict[str, object] = {
        "extractor": versions.extractor,
        "normaliser": versions.normaliser,
        "engine": versions.engine,
    }
    # Only when used: a converter or an OCR pass is the exception, not the rule.
    optional = {
        "converter": versions.converter,
        "converter_version": versions.converter_version,
        "ocr_version": versions.ocr_version,
    }
    document.update({key: value for key, value in optional.items() if value is not None})
    return document


def _voice_document(voice: Voice) -> dict[str, object]:
    return {
        "engine": voice.engine,
        "voice": voice.voice,
        "speed": voice.speed,
        "bitrate_kbps": voice.bitrate_kbps,
    }


def _section_document(section: Section) -> dict[str, object]:
    return {
        "n": section.n,
        "title": section.title,
        "words": section.words,
        "language": section.language,
        "include": section.include,
        "include_reason": section.include_reason,
        "text_sha256": section.text_sha256,
        "preview": section.preview,
        "unknown_word_rate": section.unknown_word_rate,
        "warnings": list(section.warnings),
    }


def _part_document(part: Part) -> dict[str, object]:
    return {
        "n": part.n,
        "title": part.title,
        "span": {
            "first": {"section": part.span.first.section, "paragraph": part.span.first.paragraph},
            "last": {"section": part.span.last.section, "paragraph": part.span.last.paragraph},
        },
        "hash": part.hash,
        "seconds": part.seconds,
        "file": part.file,
    }


def write(path: Path, book: Book, paths: BookPaths) -> None:
    """Write a book atomically, refusing one this build would refuse to read back."""
    _validate(book)
    check_paths(book, paths)
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    temporary = Path(name)
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            stream.write(to_json(book))
            stream.flush()
            os.fsync(stream.fileno())
        _relax_mode(temporary, path)
        os.replace(temporary, path)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise


def _relax_mode(temporary: Path, path: Path) -> None:
    """mkstemp makes 0600; a committed file wants the ordinary mode. Best-effort."""
    try:
        mode = stat.S_IMODE(path.stat().st_mode) if path.exists() else NEW_MANIFEST_MODE
        os.chmod(temporary, mode)
    except (OSError, NotImplementedError) as exc:
        logger.debug("could not set the mode on %s: %s", temporary, exc)


def _validate(book: Book) -> None:
    """The same rules :func:`read` applies, so nothing is written that would not read back."""
    where = Path(f"<book {book.id}>")
    _parse(as_document(json.loads(to_json(book)), where), where)


# --- reading -----------------------------------------------------------------


def read(path: Path, paths: BookPaths) -> Book:
    """Load a book manifest. Never writes: a refused file is left exactly as it was."""
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise BookManifestError(f"could not read {path}: {exc}") from exc
    return parse_text(text, path, paths)


def parse_text(text: str, path: Path, paths: BookPaths) -> Book:
    """A book from a manifest's text -- such as ``HEAD``'s copy -- read as :func:`read` reads."""
    try:
        document: Any = json.loads(text)
    except json.JSONDecodeError as exc:
        raise BookManifestError(f"{path} is not valid JSON: {exc}") from exc
    book = _parse(as_document(document, path), path)
    try:
        check_paths(book, paths)
    except BookManifestError as exc:
        raise BookManifestError(f"{path}: {exc}") from exc
    return book


def as_document(value: Any, path: Path) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise BookManifestError(f"{path} holds {type(value).__name__}, not a book manifest")
    return cast("dict[str, Any]", value)


def _parse(document: dict[str, Any], path: Path) -> Book:
    version: Any = document.get("book_schema_version")
    # type() as well, because True == 1 and 1.0 == 1 in Python.
    if type(version) is not int or version not in READABLE_VERSIONS:
        readable = ", ".join(str(known) for known in READABLE_VERSIONS)
        raise BookManifestError(
            f"{path} is book_schema_version {version}; this build of deadwax writes "
            f"version {BOOK_SCHEMA_VERSION} and reads {readable}. Nothing was changed: "
            "upgrade deadwax rather than let an older build rewrite it"
        )
    fields = _Fields(document, str(path))
    held_on = fields.optional_child("held_on")
    voice = fields.optional_child("voice")
    book = Book(
        id=fields.sha256("id"),
        kind=fields.choice("kind", KINDS),
        received_at=fields.timestamp("received_at"),
        source=_source(fields.child("source")),
        title=fields.optional_text("title"),
        author=fields.optional_text("author"),
        language=fields.choice("language", LANGUAGES),
        state=fields.choice("state", STATES),
        held_reason=fields.optional_text("held_reason"),
        held_on=None if held_on is None else _held_on(held_on),
        versions=_versions(fields.child("versions")),
        voice=None if voice is None else _voice(voice),
        sections=tuple(_section(each) for each in fields.children("sections")),
        parts=tuple(_part(each) for each in fields.children("parts")),
    )
    _check_unique("sections", [section.n for section in book.sections], path)
    _check_unique("parts", [part.n for part in book.parts], path)
    return book


def _check_unique(name: str, numbers: list[int], path: Path) -> None:
    repeated = sorted({n for n in numbers if numbers.count(n) > 1})
    if repeated:
        raise BookManifestError(f"{path}: {name} numbers {repeated} more than once")


def _source(fields: _Fields) -> Source:
    return Source(
        name=fields.text("name"),
        format=fields.text("format"),
        bytes=fields.count("bytes"),
        kept_as=fields.text("kept_as"),
    )


def _held_on(fields: _Fields) -> HeldOn:
    keys = list(fields.document)
    if len(keys) != 1 or keys[0] not in HOLD_KINDS:
        raise BookManifestError(
            f"{fields.where} has {keys}; it names exactly one of {', '.join(HOLD_KINDS)}"
        )
    return HeldOn(kind=keys[0], value=fields.text(keys[0]))


def _versions(fields: _Fields) -> Versions:
    return Versions(
        extractor=fields.text("extractor"),
        normaliser=fields.text("normaliser"),
        engine=fields.optional_text("engine"),
        converter=fields.optional_text("converter"),
        converter_version=fields.optional_text("converter_version"),
        ocr_version=fields.optional_text("ocr_version"),
    )


def _voice(fields: _Fields) -> Voice:
    return Voice(
        engine=fields.text("engine"),
        voice=fields.text("voice"),
        speed=fields.number("speed"),
        bitrate_kbps=fields.count("bitrate_kbps"),
    )


def _section(fields: _Fields) -> Section:
    return Section(
        n=fields.count("n"),
        title=fields.optional_text("title"),
        words=fields.count("words"),
        language=fields.text("language"),
        include=fields.flag("include"),
        include_reason=fields.text("include_reason"),
        text_sha256=fields.sha256("text_sha256"),
        preview=fields.text("preview"),
        unknown_word_rate=fields.optional_number("unknown_word_rate"),
        warnings=fields.texts("warnings"),
    )


def _part(fields: _Fields) -> Part:
    span = fields.child("span")
    return Part(
        n=fields.count("n"),
        title=fields.optional_text("title"),
        span=Span(first=_span_end(span.child("first")), last=_span_end(span.child("last"))),
        hash=fields.text("hash"),
        seconds=fields.number("seconds"),
        file=fields.text("file"),
    )


def _span_end(fields: _Fields) -> SpanEnd:
    return SpanEnd(section=fields.count("section"), paragraph=fields.optional_count("paragraph"))


class _Fields:
    """Typed reads from one JSON object, each refusal naming the field it is about."""

    def __init__(self, document: dict[str, Any], where: str) -> None:
        self.document = document
        self.where = where

    def _refuse(self, key: str, wanted: str) -> BookManifestError:
        found: Any = self.document.get(key)
        return BookManifestError(f"{self.where}.{key} is {found!r}, not {wanted}")

    def text(self, key: str) -> str:
        value: Any = self.document.get(key)
        if not isinstance(value, str):
            raise self._refuse(key, "a string")
        return value

    def optional_text(self, key: str) -> str | None:
        return None if self.document.get(key) is None else self.text(key)

    def count(self, key: str) -> int:
        value: Any = self.document.get(key)
        # bool is an int in Python, and never a count or a position here.
        if not isinstance(value, int) or isinstance(value, bool) or value < 0:
            raise self._refuse(key, "a whole number of at least 0")
        return value

    def optional_count(self, key: str) -> int | None:
        return None if self.document.get(key) is None else self.count(key)

    def number(self, key: str) -> float:
        value: Any = self.document.get(key)
        if not isinstance(value, int | float) or isinstance(value, bool):
            raise self._refuse(key, "a number")
        return float(value)

    def optional_number(self, key: str) -> float | None:
        return None if self.document.get(key) is None else self.number(key)

    def flag(self, key: str) -> bool:
        value: Any = self.document.get(key)
        if not isinstance(value, bool):
            raise self._refuse(key, "true or false")
        return value

    def texts(self, key: str) -> tuple[str, ...]:
        value: Any = self.document.get(key)
        if not isinstance(value, list):
            raise self._refuse(key, "a list of strings")
        items = cast("list[Any]", value)
        if not all(isinstance(item, str) for item in items):
            raise self._refuse(key, "a list of strings")
        return tuple(cast("list[str]", items))

    def choice(self, key: str, allowed: tuple[str, ...]) -> str:
        value = self.text(key)
        if value not in allowed:
            raise self._refuse(key, f"one of {', '.join(allowed)}")
        return value

    def sha256(self, key: str) -> str:
        value = self.text(key)
        if not SHA256_PATTERN.match(value):
            raise self._refuse(key, "a SHA-256 in lowercase hex")
        return value

    def timestamp(self, key: str) -> str:
        value = self.text(key)
        try:
            datetime.fromisoformat(value)
        except ValueError as exc:
            raise self._refuse(key, "an ISO 8601 time") from exc
        return value

    def child(self, key: str) -> _Fields:
        value: Any = self.document.get(key)
        if not isinstance(value, dict):
            raise self._refuse(key, "an object")
        return _Fields(cast("dict[str, Any]", value), f"{self.where}.{key}")

    def optional_child(self, key: str) -> _Fields | None:
        return None if self.document.get(key) is None else self.child(key)

    def children(self, key: str) -> list[_Fields]:
        value: Any = self.document.get(key)
        if not isinstance(value, list):
            raise self._refuse(key, "a list")
        found: list[_Fields] = []
        for index, item in enumerate(cast("list[Any]", value)):
            if not isinstance(item, dict):
                raise BookManifestError(f"{self.where}.{key}[{index}] is not an object")
            found.append(_Fields(cast("dict[str, Any]", item), f"{self.where}.{key}[{index}]"))
        return found


# --- slugs -------------------------------------------------------------------


def slugify(text: str) -> str:
    """A file-name stem: ASCII, lowercase, hyphen-separated, possibly empty."""
    folded = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    return _SLUG_SEPARATORS.sub("-", folded.lower()).strip("-")


def path_for(directory: Path, slug: str) -> Path:
    """The manifest for ``slug``, refused unless the slug is one this module could make.

    A slug arrives from the command line, so it is checked before it becomes a
    path: nothing with a separator, a dot or an upper-case letter names a book.
    """
    if not SLUG_PATTERN.match(slug):
        raise BookManifestError(f"{slug!r} is not a book's slug")
    return directory / f"{slug}{MANIFEST_SUFFIX}"


def choose_slug(directory: Path, title: str, book_id: str) -> str:
    """The file name for a new book: its title's slug, or that plus 8 characters of its id.

    The same book keeps the slug it has, even one made before slugs were capped.
    A new slug is cut to :data:`SLUG_NAME_BYTES` with room left for the clash
    suffix. A slug another book holds -- or a file there that cannot be read as
    one, whose owner nobody can tell -- is a clash, and the id's first characters
    tell the two apart.
    """
    full = slugify(title) or FALLBACK_SLUG
    base = _capped(full)
    if base != full:
        for slug in _with_clash_suffix(full, book_id):
            if _name_bytes(slug) > NAME_MAX_BYTES:
                break
            held = path_for(directory, slug)
            if held.exists() and _id_in(held) == book_id:
                return slug
    for slug in _with_clash_suffix(base, book_id):
        path = path_for(directory, slug)
        if not path.exists() or _id_in(path) == book_id:
            return slug
    raise BookManifestError(
        f"both {base!r} and its id-suffixed form are held by other books in {directory}"
    )


def _with_clash_suffix(slug: str, book_id: str) -> tuple[str, str]:
    return slug, f"{slug}-{book_id[:CLASH_ID_LENGTH]}"


def _capped(slug: str) -> str:
    """``slug`` cut to leave room for ``.json`` and a clash suffix.

    The cut falls between words where one ends in the latter half of the room,
    and inside a word only when none does. A slug is ASCII, so no cut falls
    inside a character.
    """
    room = SLUG_NAME_BYTES - _name_bytes(f"-{'0' * CLASH_ID_LENGTH}")
    if len(slug.encode()) <= room:
        return slug
    cut = slug.encode()[:room].decode("utf-8", "ignore")
    if slug[len(cut)] == "-":
        return cut.rstrip("-")
    head = cut.rpartition("-")[0]
    return head if len(head) >= room // 2 else cut


def _name_bytes(slug: str) -> int:
    return len(f"{slug}{MANIFEST_SUFFIX}".encode())


def _id_in(path: Path) -> str | None:
    try:
        document: Any = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(document, dict):
        return None
    found: Any = cast("dict[str, Any]", document).get("id")
    return found if isinstance(found, str) else None
