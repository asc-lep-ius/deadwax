"""``narrate --extract``: keep an uploaded file, read it for its format, and commit the book.

The upload is copied byte-identical into ``DEADWAX_AUDIOBOOK_SOURCES`` as
``<id>.<format>``, where the id is the SHA-256 of the bytes copied -- hashed
while copying, so the id names exactly the bytes kept. The kept copy, never the
upload, is what the extractor reads, and :func:`deadwax.narrate.lifecycle.extract`
caches the text and commits the manifest once.

Between the extractor and the cache sits :class:`Normalised`, which passes each
section through :func:`deadwax.narrate.speech.normalise` in that section's own
language, so the cached text is what is spoken, and records the normaliser's
version. It runs after the extractor's checks: coverage and duplicates measure
the text as the source held it, so a rule that deletes text can neither cause a
false hold nor hide a real loss. Each English section's unknown-word rate is
then measured against Kokoro's lexicon (:mod:`deadwax.narrate.lexicon`), which
can exclude it; an OCR'd English book with more than 30% of its included
sections excluded that way is held on ``ocr-quality`` (#98). A book left
with no section to read is held for having no text, as the extractor's own
checks would have held it.
"""

from __future__ import annotations

import hashlib
import os
import tempfile
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING

from deadwax.narrate import checks, convert, epub, language, lifecycle, pdf, plaintext, speech
from deadwax.narrate import lexicon as lexicons
from deadwax.narrate.epub import EpubExtractor
from deadwax.narrate.manifest import Source
from deadwax.narrate.paths import TTS_CACHE_DIR, OutsideRootError, inside
from deadwax.narrate.pdf import PdfExtractor
from deadwax.narrate.plaintext import PlainTextExtractor

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from deadwax.narrate.commits import BookStore
    from deadwax.narrate.lexicon import Lexicon
    from deadwax.narrate.ocr import Ocr
    from deadwax.narrate.protocols import ExtractedSection, Extraction, Extractor
    from deadwax.narrate.textcache import TextCache

#: Recorded as ``versions.normaliser`` when no lexicon was read; see :func:`speech.version_with`.
NORMALISER_VERSION = speech.NORMALISER_VERSION
#: The formats an extractor exists for, by the upload's lower-case suffix. The rest are
#: converted into an EPUB or HTML by an external tool first (:mod:`deadwax.narrate.convert`).
EXTRACTORS: dict[str, Callable[[], Extractor]] = {
    "epub": EpubExtractor,
    "pdf": PdfExtractor,
    "txt": PlainTextExtractor,
    **dict.fromkeys(convert.CALIBRE_FORMATS, convert.CalibreExtractor),
    **dict.fromkeys(convert.PANDOC_READERS, convert.PandocExtractor),
}
#: Each registered extractor's version, which a held book's ``held_on`` is matched against.
#: The PDF one names the installed pdfplumber and pypdf, read once when this is imported.
EXTRACTOR_VERSIONS: dict[str, str] = {
    "epub": epub.EXTRACTOR_VERSION,
    "pdf": pdf.extractor_version(),
    "txt": plaintext.EXTRACTOR_VERSION,
    **dict.fromkeys(convert.CALIBRE_FORMATS, convert.CALIBRE_EXTRACTOR_VERSION),
    **dict.fromkeys(convert.PANDOC_READERS, convert.PANDOC_EXTRACTOR_VERSION),
}
CHUNK_BYTES = 1024 * 1024


class ExtractError(Exception):
    """The upload cannot be kept or has no extractor."""


@dataclass(frozen=True)
class Normalised:
    """Any extractor, its sections made sayable before they are cached."""

    extractor: Extractor
    #: Kokoro's, from ``cache/tts/``; None when the model has not been fetched.
    lexicon: Lexicon | None = None

    def extract(self, source: Path) -> Extraction:
        found = self.extractor.extract(source)
        sections = tuple(self._sayable(each) for each in found.sections)
        versions = replace(found.versions, normaliser=speech.version_with(self.lexicon))
        held = found.held
        if held is None and found.versions.ocr_version and found.language == lexicons.LANGUAGE:
            held = checks.unknown_words_hold(found.sections, sections, self._unmeasured)
        if held is None and _all_excluded(found.sections, sections):
            held = (checks.NO_TEXT_REASON, checks.NO_TEXT_HOLD)
        return replace(found, sections=sections, versions=versions, held=held)

    def _unmeasured(self, section: ExtractedSection) -> bool:
        """An included section too garbled to read as any language, that the lexicon would exclude.

        A section reads as ``und`` only past :data:`language.SECTION_MIN_TOKENS`;
        a shorter one takes the book's language and is measured as usual.
        """
        if self.lexicon is None or not section.include or section.language != language.UNSURE:
            return False
        rate = lexicons.unknown_word_rate(section.blocks, self.lexicon)
        return lexicons.excludes(rate, len(lexicons.words(section.blocks)))

    def _sayable(self, section: ExtractedSection) -> ExtractedSection:
        sayable = replace(
            section,
            blocks=speech.normalise(section.blocks, section.language, self.lexicon),
            warnings=(*section.warnings, *speech.warnings(section.blocks)),
        )
        return lexicons.measured(sayable, self.lexicon)


def _all_excluded(before: Sequence[ExtractedSection], after: Sequence[ExtractedSection]) -> bool:
    return any(section.include for section in before) and not any(
        section.include for section in after
    )


def lexicon_for(store: BookStore) -> Lexicon | None:
    """Kokoro's lexicon in the checkout's ``cache/tts/``, if the model has been fetched."""
    try:
        return lexicons.find(store.repository.root / TTS_CACHE_DIR)
    except lexicons.LexiconError as exc:
        raise ExtractError(str(exc)) from exc


def extract_file(
    upload: Path,
    store: BookStore,
    cache: TextCache,
    *,
    engine: str | None,
    received_at: datetime | None = None,
) -> str:
    """Keep ``upload``, extract it and commit its manifest; returns the book's slug."""
    format_ = upload.suffix.lower().removeprefix(".")
    make = EXTRACTORS.get(format_)
    if make is None:
        known = ", ".join(f".{name}" for name in EXTRACTORS)
        raise ExtractError(f"{upload.name}: no extractor reads this format yet (only {known})")
    book_id, size = keep(upload, store.paths.sources, format_)
    when = received_at or datetime.now().astimezone()
    return lifecycle.extract(
        store,
        cache,
        Normalised(make(), lexicon_for(store)),
        book_id=book_id,
        received_at=when.isoformat(timespec="seconds"),
        source=Source(name=upload.name, format=format_, bytes=size, kept_as=f"{book_id}.{format_}"),
        engine=engine,
    )


def extractor_for(
    format_: str, lexicon: Lexicon | None = None, ocr: Ocr | None = None
) -> Extractor:
    """The registered extractor for ``format_``, normalised as extraction caches it.

    Given ``ocr``, a PDF's extractor OCRs a scan rather than holding it (#97).
    """
    make = EXTRACTORS.get(format_)
    if make is None:
        known = ", ".join(f".{name}" for name in EXTRACTORS)
        raise ExtractError(f"no extractor reads .{format_} yet (only {known})")
    extractor = PdfExtractor(ocr=ocr) if format_ == "pdf" and ocr is not None else make()
    return Normalised(extractor, lexicon)


def keep(upload: Path, sources: Path, format_: str) -> tuple[str, int]:
    """Copy ``upload`` to ``sources/<sha256>.<format>``; returns the id and the size.

    The same bytes kept before are kept once: the name is their hash.
    """
    sources.mkdir(parents=True, exist_ok=True)
    handle, name = tempfile.mkstemp(dir=sources, prefix=".upload-", suffix=".tmp")
    temporary = Path(name)
    digest = hashlib.sha256()
    size = 0
    try:
        with upload.open("rb") as reading, os.fdopen(handle, "wb") as writing:
            while chunk := reading.read(CHUNK_BYTES):
                digest.update(chunk)
                writing.write(chunk)
                size += len(chunk)
            writing.flush()
            os.fsync(writing.fileno())
        book_id = digest.hexdigest()
        try:
            target = inside(sources, f"{book_id}.{format_}")
        except OutsideRootError as exc:
            raise ExtractError(str(exc)) from exc
        if target.exists():
            temporary.unlink()
        else:
            os.replace(temporary, target)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise
    return book_id, size
