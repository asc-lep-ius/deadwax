"""The inbox side of ``narrate --watch``: what has arrived, and what becomes of it (#83).

**Arrival.** A file has arrived once its size and mtime read the same at two
polls in a row, so an upload still being written is never read. Dot-files are
uploads in progress and never touched, and the ``done/`` and ``rejected/``
folders are not uploads.

**Taking a file in**, one at a time, oldest first:

- A file whose SHA-256 is a book's id already is that book uploaded again: it
  moves to ``done/`` and nothing is extracted or narrated. A *held* book
  uploaded again is extracted again from its kept source first, as
  ``narrate --retry`` would (#94), and a dropped audiobook whose file never
  reached the library -- the watch stopped between its commit and its move --
  is placed there now.
- A text format is kept byte-identical under ``DEADWAX_AUDIOBOOK_SOURCES``,
  extracted and committed, and only then leaves the inbox. A text format with
  no extractor yet is kept and committed *held*, "format not supported yet",
  ``held_on`` naming the format, so it is retried when one ships.
- Dropped audio (:mod:`deadwax.narrate.dropped`) is kept, recorded as a
  ``kind: audio`` book and committed, then moved byte-identical into the
  audiobook library, and a scan of its folder is wanted.
- Anything else, a name that is not UTF-8, and a text file that cannot be
  read or recorded at all move to ``rejected/`` with a ``.txt`` beside it
  saying why, so one bad upload never stops the watch or meets it again after
  a restart. Nothing is deleted. A file squatting on the ``done`` or
  ``rejected`` name is moved into the folder it stood in the way of.

A scanned PDF is OCR'd here, on the intake lane, never the narration lane
(#97): the watch hands its PDF extractor an :class:`~deadwax.narrate.ocr.Ocr`
on its stop event. A stop mid-OCR records nothing: the upload stays in the
inbox, a source only this upload kept is dropped again, and a held book stays
held, so the next start runs OCR again.

A held book is logged once, when its manifest is committed: the owner learns of
it from ``narrate.log`` and the manifest, and nothing appears in Navidrome.
When the watch starts, every held book whose ``held_on`` has since moved -- a
tool installed, an extractor registered for its format, or that extractor's
version moved -- is extracted again (:meth:`Intake.retry_held`). A book
manifest with uncommitted changes is the owner's edit and is never retried:
the log says to run ``narrate --apply``.
"""

from __future__ import annotations

import hashlib
import logging
import os
import shutil
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING

from deadwax.narrate import dropped, lifecycle
from deadwax.narrate.dropped import AUDIO_FORMATS, PlacementError
from deadwax.narrate.epub_container import EpubError
from deadwax.narrate.extract import (
    CHUNK_BYTES,
    EXTRACTOR_VERSIONS,
    EXTRACTORS,
    NORMALISER_VERSION,
    ExtractError,
    Normalised,
    keep,
    lexicon_for,
)
from deadwax.narrate.lifecycle import LifecycleError
from deadwax.narrate.manifest import MANIFEST_SUFFIX, BookManifestError, HeldOn, Source, Versions
from deadwax.narrate.ocr import OcrCancelled
from deadwax.narrate.paths import OutsideRootError, inside
from deadwax.narrate.pdf import PdfError
from deadwax.narrate.protocols import Extraction
from deadwax.narrate.textcache import TextCacheError

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Mapping
    from pathlib import Path

    from deadwax.narrate.commits import BookStore
    from deadwax.narrate.manifest import Book
    from deadwax.narrate.protocols import Extractor
    from deadwax.narrate.textcache import TextCache

#: Every format a book is extracted from, as the later extraction issues land.
TEXT_FORMATS = ("epub", "pdf", "mobi", "azw3", "docx", "odt", "html", "htm", "md", "txt")
DONE = "done"
REJECTED = "rejected"
NOTE_SUFFIX = ".txt"
UNSUPPORTED_REASON = "format not supported yet"
UNSUPPORTED_EXTRACTOR = "none"
#: How many numbered names a clash in done/ or rejected/ tries before giving up.
MAX_CLASHES = 1000

#: What extracting one book can raise; anything else is the checkout's or the box's.
_EXTRACT_ERRORS = (
    BookManifestError,
    EpubError,
    ExtractError,
    LifecycleError,
    PdfError,
    TextCacheError,
    UnicodeError,
)

logger = logging.getLogger(__name__)


class IntakeError(Exception):
    """An upload could not be set aside without overwriting something."""


# --- arrival -----------------------------------------------------------------


class Arrivals:
    """The inbox's files, each reported once its size and mtime held across two polls."""

    def __init__(self, inbox: Path) -> None:
        self.inbox = inbox
        self._seen: dict[Path, tuple[int, int]] = {}

    def poll(self) -> list[Path]:
        """The files that have arrived, oldest first. A missing inbox has none yet."""
        current: dict[Path, tuple[int, int]] = {}
        for entry in self._entries():
            try:
                status = entry.lstat()
            except FileNotFoundError:
                continue
            current[entry] = (status.st_size, status.st_mtime_ns)
        arrived = [path for path, mark in current.items() if self._seen.get(path) == mark]
        self._seen = current
        return sorted(arrived, key=lambda path: (current[path][1], path.name))

    def _entries(self) -> Iterator[Path]:
        try:
            entries = list(self.inbox.iterdir())
        except FileNotFoundError:
            return
        for entry in entries:
            # A file squatting on done/ or rejected/ is moved in when the folder is made.
            if entry.name.startswith(".") or entry.name in (DONE, REJECTED):
                continue
            if entry.is_dir() and not entry.is_symlink():
                continue
            yield entry


# --- taking a file in --------------------------------------------------------


@dataclass(frozen=True)
class Unsupported:
    """The extractor for a text format with none yet: no text, and a hold naming the format."""

    format: str

    def extract(self, source: Path) -> Extraction:
        del source
        return Extraction(
            title=None,
            author=None,
            language=lifecycle.UNSURE,
            versions=Versions(
                extractor=UNSUPPORTED_EXTRACTOR, normaliser=NORMALISER_VERSION, engine=None
            ),
            sections=(),
            held=(UNSUPPORTED_REASON, HeldOn(kind="format", value=self.format)),
        )


class Intake:
    """Takes one arrived upload into the books, sets it aside, or leaves it, as its kind says."""

    def __init__(
        self,
        store: BookStore,
        cache: TextCache,
        *,
        engine: str | None,
        extractors: Mapping[str, Callable[[], Extractor]] = EXTRACTORS,
        versions: Mapping[str, str] = EXTRACTOR_VERSIONS,
        installed: Callable[[str], bool] = lambda tool: shutil.which(tool) is not None,
        landed: Callable[[Path], None] | None = None,
        now: Callable[[], datetime] = lambda: datetime.now().astimezone(),
        environ: Mapping[str, str] | None = None,
    ) -> None:
        self._store = store
        self._environ = environ
        self._cache = cache
        self._engine = engine
        self._extractors = extractors
        self._versions = versions
        self._installed = installed
        #: Told of each dropped audiobook placed in the library, so its folder is scanned.
        self._landed = landed
        self._now = now
        self._said: set[tuple[str, str]] = set()

    @property
    def inbox(self) -> Path:
        return self._store.paths.inbox

    def take(self, upload: Path) -> str | None:
        """Deal with one arrived upload. Returns the slug of a book it made readable, if any."""
        format_ = upload.suffix.lower().removeprefix(".")
        if not _utf8(upload.name):
            self._reject(upload, "its name is not UTF-8, which a manifest cannot record")
            return None
        if upload.is_symlink() or not upload.is_file():
            self._reject(upload, "it is not a regular file, so it was not read")
            return None
        if format_ not in TEXT_FORMATS and format_ not in AUDIO_FORMATS:
            shown = f".{format_}" if format_ else "a file with no extension"
            self._reject(upload, f"{shown} is not a book format deadwax reads")
            return None
        digest = _sha256(upload)
        existing = self._existing(digest)
        if existing is not None:
            return self._again(upload, *existing)
        if format_ in AUDIO_FORMATS:
            self._drop(upload, format_, digest)
            return None
        return self._extract(upload, format_, digest)

    def retry_held(self) -> list[str]:
        """Extract again every held book whose hold has moved; returns those now readable."""
        readable: list[str] = []
        for slug, book in self._books():
            if book.state != "held":
                continue
            why = lifecycle.retry_due(book, self._versions, self._installed)
            try:
                if why is not None and self._retry(slug, why):
                    readable.append(slug)
            except OcrCancelled:
                logger.info("%s: OCR stopped with the watch; still held, retried next start", slug)
                break
        return readable

    def _again(self, upload: Path, slug: str, book: Book) -> str | None:
        """The same bytes as ``book``: retried if held, placed if never placed, else set aside."""
        readable = None
        if book.state == "held":
            if not inside(self._store.paths.sources, book.source.kept_as).exists():
                keep(upload, self._store.paths.sources, book.source.format)
            try:
                if self._retry(slug, f"{upload.name} was uploaded again"):
                    readable = slug
            except OcrCancelled:
                logger.info("%s: OCR stopped with the watch; left in the inbox", upload.name)
                return None
        elif book.kind == "audio" and not self._placed(slug, book):
            self._place(upload, slug, book)
            return None
        self._set_aside(upload, DONE)
        logger.info(
            "%s: the same bytes as %s (%s); nothing extracted, moved to %s/",
            upload.name,
            slug,
            self._store.read(slug).state,
            DONE,
        )
        return readable

    def _retry(self, slug: str, why: str) -> bool:
        """``narrate --retry`` for a held book; returns whether it is now ``extracted``."""
        path = self._store.path(slug)
        if self._store.repository.changed(path):
            self._once(slug, f"{path} has the owner's changes: run narrate --apply {slug}")
            return False
        book = self._store.read(slug)
        make = self._extractors.get(book.source.format)
        if make is None:
            self._once(slug, f"{slug}: still held, no extractor reads .{book.source.format} yet")
            return False
        logger.info("%s: extracted again, since %s", slug, why)
        try:
            lifecycle.retry(
                self._store,
                self._cache,
                Normalised(make(), lexicon_for(self._store)),
                slug,
                engine=self._engine,
                environ=self._environ,
            )
        except _EXTRACT_ERRORS as exc:
            logger.error("%s: not extracted again: %s", slug, exc)
            return False
        book = self._store.read(slug)
        if book.state == "held":
            logger.warning("%s: still held, %s", slug, book.held_reason)
            return False
        logger.info("%s: %d sections extracted, for the narration", slug, len(book.sections))
        return True

    def _drop(self, upload: Path, format_: str, digest: str) -> None:
        """Keep, record and place a dropped audiobook, then want a scan of its folder."""
        described = dropped.describe(upload)
        if described.from_name:
            named = " and ".join(described.from_name)
            logger.warning("%s: no %s in its tags, so its file name gave it", upload.name, named)
        sources = self._store.paths.sources
        fresh = not (sources / f"{digest}.{format_}").exists()
        try:
            kept_as = dropped.keep_linked(upload, sources, digest, format_)
            source = Source(
                name=upload.name, format=format_, bytes=upload.stat().st_size, kept_as=kept_as
            )
            slug = lifecycle.dropped(
                self._store,
                book_id=digest,
                received_at=self._now().isoformat(timespec="seconds"),
                source=source,
                title=described.title,
                author=described.author,
            )
        except (BookManifestError, LifecycleError, PlacementError) as exc:
            if fresh:
                self._unkeep(f"{digest}.{format_}")
            self._reject(upload, f"it could not be taken in as .{format_}: {exc}")
            return
        self._place(upload, slug, self._store.read(slug))

    def _placed(self, slug: str, book: Book) -> bool:
        try:
            return dropped.placed(book, self._store.paths.root)
        except PlacementError as exc:
            raise IntakeError(f"{slug} has nowhere to be placed: {exc}") from exc

    def _place(self, upload: Path, slug: str, book: Book) -> None:
        try:
            placed = dropped.place(upload, book, self._store.paths.root)
        except PlacementError as exc:
            raise IntakeError(f"{slug} is recorded but its file is not placed: {exc}") from exc
        logger.info("%s: dropped audio kept as it is, at %s", slug, placed)
        if self._landed is not None:
            self._landed(placed)

    def _books(self) -> Iterator[tuple[str, Book]]:
        for path in sorted(self._store.directory.glob(f"*{MANIFEST_SUFFIX}")):
            slug = path.name.removesuffix(MANIFEST_SUFFIX)
            try:
                yield slug, self._store.read(slug)
            except BookManifestError as exc:
                self._once(slug, f"{path} cannot be read, so it is passed over: {exc}")

    def _once(self, slug: str, message: str) -> None:
        if (slug, message) not in self._said:
            self._said.add((slug, message))
            logger.warning("%s", message)

    def _extract(self, upload: Path, format_: str, digest: str) -> str | None:
        make = self._extractors.get(format_)
        extractor = Unsupported(format_) if make is None else make()
        received_at = self._now().isoformat(timespec="seconds")
        # Only a copy this upload made is ever taken back: one already kept may be
        # the source of a book whose manifest this build cannot read.
        fresh = not (self._store.paths.sources / f"{digest}.{format_}").exists()
        book_id, size = keep(upload, self._store.paths.sources, format_)
        source = Source(
            name=upload.name, format=format_, bytes=size, kept_as=f"{book_id}.{format_}"
        )
        try:
            slug = lifecycle.extract(
                self._store,
                self._cache,
                Normalised(extractor, lexicon_for(self._store)),
                book_id=book_id,
                received_at=received_at,
                source=source,
                engine=self._engine,
                environ=self._environ,
            )
        except OcrCancelled:
            if fresh:
                self._unkeep(source.kept_as)
            logger.info("%s: OCR stopped with the watch; left in the inbox", upload.name)
            return None
        except _EXTRACT_ERRORS as exc:
            if fresh:
                self._unkeep(source.kept_as)
            self._reject(upload, f"it could not be taken in as .{format_}: {exc}")
            return None
        # Kept byte-identical and committed: the inbox's copy has done its work.
        upload.unlink()
        book = self._store.read(slug)
        if book.state == "held":
            logger.warning("%s: held, %s; see %s", slug, book.held_reason, self._store.path(slug))
        else:
            logger.info("%s: %d sections extracted from %s", slug, len(book.sections), upload.name)
        return slug

    def _unkeep(self, kept_as: str) -> None:
        """Drop the copy an upload no book was made from just kept; rejected/ holds its bytes."""
        try:
            inside(self._store.paths.sources, kept_as).unlink(missing_ok=True)
        except OutsideRootError:
            return

    def _existing(self, book_id: str) -> tuple[str, Book] | None:
        for slug, book in self._books():
            if book.id == book_id:
                return slug, book
        return None

    def _reject(self, upload: Path, why: str) -> None:
        moved = self._set_aside(upload, REJECTED)
        _note(moved, f"{_shown(upload.name)}: {why}.")
        logger.warning("%s: rejected, %s; moved to %s/", _shown(upload.name), why, REJECTED)

    def _set_aside(self, upload: Path, folder: str) -> Path:
        """Move ``upload`` into ``<inbox>/<folder>/``, under a new name if its own is taken."""
        directory = self._folder(folder)
        target = _free_name(directory, upload.name)
        os.rename(upload, target)
        return target

    def _folder(self, name: str) -> Path:
        """``<inbox>/<name>/``, made if missing, with anything squatting on the name moved in."""
        directory = self.inbox / name
        if directory.is_symlink() or (directory.exists() and not directory.is_dir()):
            aside = _free_name(self.inbox, f".{name}-squatting")
            os.rename(directory, aside)
            directory.mkdir()
            moved = _free_name(directory, name)
            os.rename(aside, moved)
            _note(moved, f"{name}: it stood where the {name}/ folder goes, so it was moved in.")
            logger.warning("a file named %s was in the way of %s/; moved into it", name, name)
        directory.mkdir(exist_ok=True)
        return directory


def _free_name(directory: Path, name: str) -> Path:
    """``directory/name``, or ``name (2)`` and on, never one that exists, nor its note's."""
    stem, dot, suffix = name.rpartition(".")
    if not dot:
        stem, suffix = name, ""
    for n in range(1, MAX_CLASHES + 1):
        candidate = name if n == 1 else f"{stem} ({n}){dot}{suffix}"
        path = directory / candidate
        if not path.exists() and not path.with_name(candidate + NOTE_SUFFIX).exists():
            return path
    raise IntakeError(f"{directory} already holds {MAX_CLASHES} files named like {name}")


def _note(moved: Path, text: str) -> None:
    moved.with_name(moved.name + NOTE_SUFFIX).write_text(text + "\n", encoding="utf-8")


def _utf8(name: str) -> bool:
    try:
        name.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _shown(name: str) -> str:
    """A file name as text, its undecodable bytes written as escapes rather than refused."""
    return os.fsencode(name).decode("utf-8", "backslashreplace")


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as reading:
        while chunk := reading.read(CHUNK_BYTES):
            digest.update(chunk)
    return digest.hexdigest()
