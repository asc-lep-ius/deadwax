"""Read a born-digital PDF into a book: its text without the page furniture (#95, from #68).

A PDF has no reading order and no paragraphs, only glyphs at positions.
:mod:`deadwax.narrate.pdf_layout` makes blocks of them -- clipped to the
visible page, running heads and feet found by repetition, lone page numbers,
footnotes and their markers left out, two columns read in order -- and
:mod:`deadwax.narrate.pdf_reader` runs it on the file in a subprocess with a
memory cap, a page cap and a time budget per page, so a hostile PDF costs that
process and nothing else.

:mod:`deadwax.narrate.pdf_sections` cuts the blocks into sections: at each
outline entry's place on its page, else at headings set large, else one
section with a warning (#96). Then the EPUB issue's skips, checks and language
detection apply unchanged, with two warnings only a PDF gets: a line read at a
page's edge on three or more pages, which is furniture leaking, and fewer than
100 or more than 1,000 words per page, which is slides or not a book. The
independent pass the coverage check measures against is every line the reader
kept, before they were joined into blocks.

**Scans.** A page with under 100 characters over an image covering most of it
is a scan, and a book with more than :data:`SCANNED_SHARE` of them is OCR'd
(:mod:`deadwax.narrate.ocr`, #97) when the extractor is given an
:class:`~deadwax.narrate.ocr.Ocr`, as the watch's intake lane gives it, and the
OCR'd file is read exactly as a born-digital one, its ``versions.ocr_version``
naming ocrmypdf's and Tesseract's, and then checked more strictly, book-wide
(:func:`~deadwax.narrate.checks.ocr_hold`, #98): garbled OCR is held on
``ocr-quality`` with the measured figure rather than read. Without one of them the book
is held on that tool with a reason naming the packages; without an ``Ocr`` it
is held, "scanned PDF: needs OCR", on ``ocrmypdf``. Either way the watch's
start retries it once the tool is there; ``narrate --retry`` and ``--redo``
OCR too. A cancelled OCR raises :class:`~deadwax.narrate.ocr.OcrCancelled`
through the extractor, so nothing is recorded.

**Holds.** The ``narrate`` extra not installed holds the book on pdfplumber; an
encrypted PDF is held, as a DRM-locked EPUB is; so is one over
:data:`MAX_PAGES` pages, one whose opening or any page outruns its time, and
one that needs more than :data:`MEMORY_BYTES` to read. A file the parser
cannot read at all raises :class:`PdfError`, as an unreadable EPUB does.

**Versions.** The extractor's version names pdfplumber's and pypdf's, which
are pinned exactly, so either moving re-reads a held PDF and shows in every
manifest that a different reader made it.
"""

from __future__ import annotations

import importlib.metadata
import json
import subprocess
import sys
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any

from deadwax.narrate import checks, language, ocr, pdf_layout, pdf_reader, pdf_sections, skips
from deadwax.narrate.manifest import HeldOn, Versions
from deadwax.narrate.protocols import ExtractedSection, Extraction
from deadwax.narrate.textcache import Block, Heading, Paragraph, SceneBreak

if TYPE_CHECKING:
    from pathlib import Path

    from deadwax.narrate.ocr import Ocr

#: Bumped when the same PDF, read by the same pdfplumber and pypdf, would come out differently.
LAYOUT_VERSION = "pdf-2"
#: The extra's readers, whose versions are part of the extractor's.
READERS = ("pdfplumber", "pypdf")
#: Replaced by whatever normalises the blocks (:mod:`deadwax.narrate.extract`).
UNNORMALISED = "none"

MAX_PAGES = 5_000
PAGE_SECONDS = 10.0
MEMORY_BYTES = 2 * 1024**3
#: The whole reading, past which the subprocess is killed: the alarms inside it come first.
WHOLE_SECONDS = 3_600.0

INCLUDED = "default"
ONE_SECTION_WARNING = pdf_sections.ONE_SECTION_WARNING
#: More than this share of scanned pages holds the book for OCR (#97).
SCANNED_SHARE = 0.20
SCANNED_REASON = "scanned PDF: needs OCR"
#: Cleared when ocrmypdf is installed, as #69 has the OCR slice retry it.
SCANNED_HOLD = HeldOn(kind="tool", value=ocr.OCRMYPDF)
#: OCR ran, and still left the book's pages without text.
OCR_EMPTY_REASON = "scanned PDF: OCR found no text on most pages"
#: Below or above these, the book's pages are probably slides, or not a book's.
MIN_WORDS_PER_PAGE = 100
MAX_WORDS_PER_PAGE = 1_000
MISSING_REASON = "the narrate extra is not installed: pdfplumber and pypdf read PDFs"
HOLDS: dict[str, HeldOn] = {
    pdf_reader.ENCRYPTED: HeldOn(kind="format", value="encrypted"),
    pdf_reader.PAGES: HeldOn(kind="check", value="pages"),
    pdf_reader.TIME: HeldOn(kind="check", value="time"),
    pdf_reader.MEMORY: HeldOn(kind="check", value="memory"),
}
MISSING_HOLD = HeldOn(kind="tool", value="pdfplumber")


class PdfError(Exception):
    """The file cannot be read as a PDF."""


def reader_versions() -> dict[str, str | None]:
    """Each reader's installed version, read without importing it; None where it is missing."""
    found: dict[str, str | None] = {}
    for name in READERS:
        try:
            found[name] = importlib.metadata.version(name)
        except importlib.metadata.PackageNotFoundError:
            found[name] = None
    return found


def extractor_version() -> str:
    """``pdf-1+pdfplumber-0.11.10+pypdf-7.1.0``: the layout's version and the readers'."""
    named = (f"{name}-{version or 'missing'}" for name, version in reader_versions().items())
    return "+".join((LAYOUT_VERSION, *named))


@dataclass(frozen=True)
class PdfExtractor:
    """An :class:`~deadwax.narrate.protocols.Extractor` for born-digital PDFs."""

    max_pages: int = MAX_PAGES
    page_seconds: float = PAGE_SECONDS
    memory_bytes: int = MEMORY_BYTES
    whole_seconds: float = WHOLE_SECONDS
    #: Runs OCR on a scanned book; None holds it for whatever does (the watch).
    ocr: Ocr | None = None

    def extract(self, source: Path) -> Extraction:
        versions = Versions(extractor=extractor_version(), normaliser=UNNORMALISED, engine=None)
        empty = Extraction(
            title=None, author=None, language=language.UNSURE, versions=versions, sections=()
        )
        if None in reader_versions().values():
            return replace(empty, held=(MISSING_REASON, MISSING_HOLD))
        found = self._found(source, empty)
        if isinstance(found, Extraction):
            return found
        if not _is_scanned(found["scanned"], found["pages"]):
            return _extraction(found, versions)
        scanned = replace(empty, title=found["title"], author=found["author"])
        held = self._scan_hold()
        if held is not None:
            return replace(scanned, held=held)
        assert self.ocr is not None
        try:
            # The kept source is named <id>.pdf: its stem is the book's id.
            text_layer = self.ocr.run(source, source.stem, found["pages"])
        except ocr.OcrFailed as exc:
            return replace(scanned, held=(exc.reason, exc.held_on))
        versions = replace(versions, ocr_version=self.ocr.version())
        found = self._found(text_layer, replace(empty, versions=versions))
        if isinstance(found, Extraction):
            return found
        if _is_scanned(found["scanned"], found["pages"]):
            return replace(scanned, versions=versions, held=(OCR_EMPTY_REASON, ocr.FAILED_HOLD))
        return _extraction(found, versions, ocrd=True)

    def _scan_hold(self) -> tuple[str, HeldOn] | None:
        """Why a scanned book cannot be OCR'd here, or None when it can."""
        if self.ocr is None:
            return (SCANNED_REASON, SCANNED_HOLD)
        missing = self.ocr.missing()
        if missing is not None:
            return (ocr.MISSING_REASON, HeldOn(kind="tool", value=missing))
        return None

    def _found(self, source: Path, empty: Extraction) -> dict[str, Any] | Extraction:
        """The reader's answer for ``source``, or the held extraction it amounts to."""
        found = self._read(source)
        if "held" in found:
            held = found["held"]
            return replace(empty, held=(held["reason"], HOLDS[held["kind"]]))
        if "error" in found:
            raise PdfError(f"{source.name} cannot be read as a PDF: {found['error']}")
        return found

    def _read(self, source: Path) -> dict[str, Any]:
        command = [
            sys.executable,
            "-m",
            "deadwax.narrate.pdf_reader",
            f"--max-pages={self.max_pages}",
            f"--page-seconds={self.page_seconds}",
            f"--memory-bytes={self.memory_bytes}",
            "--",
            str(source),
        ]
        try:
            done = subprocess.run(
                command, capture_output=True, timeout=self.whole_seconds, check=False
            )
        except subprocess.TimeoutExpired:
            reason = f"reading the PDF took over {self.whole_seconds:g} s"
            return {"held": {"kind": pdf_reader.TIME, "reason": reason}}
        try:
            found = json.loads(done.stdout)
        except (json.JSONDecodeError, UnicodeDecodeError):
            found = None
        if not isinstance(found, dict):
            said = done.stderr.decode(errors="replace").strip().splitlines()[-1:] or ["nothing"]
            raise PdfError(
                f"{source.name}: the PDF reader stopped with exit {done.returncode}: {said[0]}"
            )
        return found  # pyright: ignore[reportUnknownVariableType]


def _extraction(found: dict[str, Any], versions: Versions, *, ocrd: bool = False) -> Extraction:
    placed = [
        pdf_sections.Placed(block=_block(kind, text), page=page, size=size)
        for kind, text, page, size in found["blocks"]
    ]
    drafts = pdf_sections.sections(placed, [(title, at) for title, at in found["outline"]])
    drafts = _warned(drafts, found["repeated"], found["pages"])
    skipped = skips.apply(_placed(drafts, found["pages"]))
    sections, held = checks.review(skipped)
    spoken = [_spoken(each.blocks) for each in sections if each.include]
    book_language, unsure = language.main_language(
        [" ".join(lines) for lines in spoken], language.declared(found["language"])
    )
    sections = language.label(sections, book_language)
    read = [line for each in sections for line in _spoken(each.blocks)]
    paragraphs = [
        block.text
        for each in sections
        if each.include
        for block in each.blocks
        if isinstance(block, Paragraph)
    ]
    reference = " ".join(found["lines"])
    # An OCR'd book's own quality speaks before "language unsure", which garbling causes.
    quality = checks.ocr_hold(sections, book_language) if ocrd else None
    held = checks.text_hold(read, reference, paragraphs) or quality or held or language.hold(unsure)
    return Extraction(
        title=found["title"],
        author=found["author"],
        language=book_language,
        versions=versions,
        sections=sections,
        held=held,
    )


def _is_scanned(scanned: int, pages: int) -> bool:
    """Whether more than :data:`SCANNED_SHARE` of the pages are scans."""
    return pages > 0 and scanned > SCANNED_SHARE * pages


def _placed(drafts: list[pdf_sections.Draft], pages: int) -> list[skips.Placed]:
    total = sum(_words(draft.blocks) for draft in drafts) or 1
    placed: list[skips.Placed] = []
    before = 0
    for draft in drafts:
        section = ExtractedSection(
            title=draft.title,
            blocks=draft.blocks,
            language=language.UNSURE,
            include=True,
            include_reason=INCLUDED,
            warnings=draft.warnings,
        )
        start = draft.page / pages if pages else 0.0
        placed.append(skips.Placed(section=section, start=start, word_start=before / total))
        before += _words(draft.blocks)
    return placed


def _warned(
    drafts: list[pdf_sections.Draft], repeated: list[str], pages: int
) -> list[pdf_sections.Draft]:
    """The two PDF-only warnings: furniture that leaked, and a page too sparse or too full.

    A leaked line is named on each section that reads it. Words per page are
    the whole book's, so slides show once, on the first section.
    """
    leaked = {pdf_layout.furniture_key(text): text for text in repeated}
    warned: list[pdf_sections.Draft] = []
    for draft in drafts:
        lines = {
            pdf_layout.furniture_key(line)
            for block in draft.blocks
            if isinstance(block, Paragraph)
            for line in block.text.split("\n")
        }
        found = tuple(
            f'furniture may be read: "{leaked[key]}" stands at a page edge on '
            f"{pdf_layout.FURNITURE_PAGES} or more pages"
            for key in sorted(lines & leaked.keys())
        )
        warned.append(replace(draft, warnings=(*draft.warnings, *found)))
    per_page = sum(_words(draft.blocks) for draft in drafts) / pages if pages else 0.0
    if warned and not MIN_WORDS_PER_PAGE <= per_page <= MAX_WORDS_PER_PAGE:
        first = warned[0]
        warning = (
            f"{per_page:.0f} words per page: outside {MIN_WORDS_PER_PAGE} to "
            f"{MAX_WORDS_PER_PAGE:,}, so maybe slides or not a book"
        )
        warned[0] = replace(first, warnings=(*first.warnings, warning))
    return warned


def _words(blocks: tuple[Block, ...]) -> int:
    return sum(len(text.split()) for text in _spoken(blocks))


def _block(kind: str, text: str) -> Block:
    if kind == "heading":
        return Heading(text)
    if kind == "scene-break":
        return SceneBreak()
    return Paragraph(text)


def _spoken(blocks: tuple[Block, ...]) -> list[str]:
    return [block.text for block in blocks if not isinstance(block, SceneBreak)]
