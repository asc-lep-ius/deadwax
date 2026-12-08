"""``narrate --extract`` on born-digital PDFs (#95 and #96, the two slices of #68).

The PDFs under ``tests/fixtures/pdf/`` were written once by
``tests/pdf_fixtures.py`` and are committed: synthetic text set
in Helvetica, so nothing copyrighted enters the repository and no PDF writer
becomes a dependency. The strings a test looks for come from that script.
"""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import signal
import subprocess
import sys
import time
import tomllib
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pdf_fixtures as made
import pytest

from deadwax.cli import main
from deadwax.narrate import pdf, pdf_layout, pdf_reader
from deadwax.narrate.commits import BookStore
from deadwax.narrate.extract import EXTRACTOR_VERSIONS, Normalised
from deadwax.narrate.manifest import HeldOn, Versions
from deadwax.narrate.paths import BookPaths
from deadwax.narrate.pdf import PdfError, PdfExtractor
from deadwax.narrate.textcache import Block, Heading, Paragraph
from deadwax.sync.repository import Repository

if TYPE_CHECKING:
    from deadwax.narrate.protocols import Extraction

FIXTURES = Path(__file__).parent / "fixtures" / "pdf"
PYPROJECT = Path(__file__).parents[1] / "pyproject.toml"
VERSIONS = Versions(extractor="pdf-test", normaliser="none", engine=None)


def lines_of(extraction: Extraction) -> list[str]:
    """Every source line of every paragraph, and every heading, as extraction gave them."""
    found: list[str] = []
    for section in extraction.sections:
        for block in section.blocks:
            if isinstance(block, Paragraph):
                found.extend(block.text.split("\n"))
            elif isinstance(block, Heading):
                found.append(block.text)
    return found


def text_of(extraction: Extraction) -> str:
    return "\n".join(lines_of(extraction))


@pytest.fixture(scope="module")
def book() -> Extraction:
    return PdfExtractor().extract(FIXTURES / "book.pdf")


# --- the scenarios ------------------------------------------------------------------


def test_running_heads_and_page_numbers_are_gone(book: Extraction) -> None:
    lines = lines_of(book)

    assert made.BOOK_TITLE not in lines
    assert not [line for line in lines if re.fullmatch(r"\d+", line)]
    # A chapter's name heads every odd page of it, and is read once: as its heading.
    for name in made.CHAPTERS:
        assert lines.count(name) == 1, name


def test_a_heading_at_the_same_height_on_every_chapter_is_not_furniture(
    book: Extraction,
) -> None:
    headings = [b.text for s in book.sections for b in s.blocks if isinstance(b, Heading)]

    chapters = [f"Chapter {n}" for n in range(1, len(made.CHAPTERS) + 1)]
    assert [text for text in headings if text.startswith("Chapter")] == chapters
    assert book.title == made.BOOK_TITLE
    assert book.language == "en"


@pytest.fixture(scope="module")
def outlined() -> Extraction:
    return PdfExtractor().extract(FIXTURES / "outlined.pdf")


def section_text(extraction: Extraction, title: str) -> str:
    (section,) = [each for each in extraction.sections if each.title == title]
    return " ".join(" ".join(lines_of_blocks(section.blocks)).split())


def lines_of_blocks(blocks: tuple[Block, ...]) -> list[str]:
    return [b.text for b in blocks if isinstance(b, Paragraph | Heading)]


def test_chapters_are_cut_where_the_outline_points_on_the_page(outlined: Extraction) -> None:
    before, opening = made.OUTLINED_CHAPTERS[1], made.OUTLINED_CHAPTERS[2]

    assert [each.title for each in outlined.sections] == list(made.OUTLINED_CHAPTERS)
    assert section_text(outlined, before).endswith(made.TOP_OF_41)
    assert made.BOTTOM_OF_41 not in section_text(outlined, before)
    assert section_text(outlined, opening).startswith(f"{opening} {made.BOTTOM_OF_41}")
    assert made.TOP_OF_41 not in section_text(outlined, opening)
    assert outlined.held is None


def test_outline_sections_tile_the_page_text_with_no_gap_and_no_duplicate(
    outlined: Extraction,
) -> None:
    found = pdf_reader.read(str(FIXTURES / "outlined.pdf"), max_pages=99, page_seconds=10)

    sectioned = [
        line
        for section in outlined.sections
        for block in section.blocks
        if isinstance(block, Paragraph | Heading)
        for line in block.text.split("\n")
    ]
    assert sectioned == found["lines"]
    assert all(section.include for section in outlined.sections)


def test_without_an_outline_each_large_heading_starts_a_section(book: Extraction) -> None:
    titles = [section.title for section in book.sections]

    assert titles == [f"Chapter {n}" for n in range(1, len(made.CHAPTERS) + 1)]
    for section, name in zip(book.sections, made.CHAPTERS, strict=True):
        assert section.blocks[:2] == (Heading(section.title or ""), Heading(name))
        assert pdf.ONE_SECTION_WARNING not in section.warnings


def test_a_scanned_book_is_held_for_ocr() -> None:
    extraction = PdfExtractor().extract(FIXTURES / "scanned.pdf")

    assert extraction.held == ("scanned PDF: needs OCR", HeldOn(kind="tool", value="ocrmypdf"))
    assert extraction.sections == ()


@pytest.mark.parametrize(
    ("scanned", "pages", "held"), [(2, 10, False), (3, 10, True), (0, 0, False)]
)
def test_more_than_a_fifth_of_pages_scanned_makes_a_scanned_book(
    scanned: int, pages: int, held: bool
) -> None:
    assert pdf._is_scanned(scanned, pages) == held  # pyright: ignore[reportPrivateUsage]


def test_a_paper_reads_its_abstract_and_leaves_out_its_references() -> None:
    extraction = PdfExtractor().extract(FIXTURES / "article.pdf")

    by_title = {section.title: section for section in extraction.sections}
    numbered = [f"{n} {name}" for n, name in enumerate(made.ARTICLE_SECTIONS, start=1)]
    assert {"Abstract", *numbered, "References"} <= set(by_title)
    assert by_title["Abstract"].include
    assert made.ABSTRACT_START in section_text(extraction, "Abstract")
    assert all(by_title[title].include for title in numbered)
    references = by_title["References"]
    assert not references.include
    assert references.include_reason.startswith("bibliography")


def test_two_columns_read_in_order() -> None:
    extraction = PdfExtractor().extract(FIXTURES / "paper.pdf")

    tags = [
        (int(page), side, int(n))
        for side, page, n in re.findall(r"(Lefttag|Righttag) (\d+) (\d+)", text_of(extraction))
    ]
    assert {page for page, _, _ in tags} == {1, 2, 3}
    assert tags == sorted(tags), "a right column's paragraph came before its page's left one"
    assert "Journal of Coastal Studies" not in text_of(extraction)
    first = extraction.sections[0].blocks[0]
    assert first == Heading("Light Stations and the Measure of Tides")


def test_footnotes_and_their_markers_are_not_read() -> None:
    raw = PdfExtractor().extract(FIXTURES / "footnotes.pdf")
    spoken = Normalised(PdfExtractor()).extract(FIXTURES / "footnotes.pdf")

    assert "his log³, and the gallery was 80 m² around." in text_of(raw)
    assert made.FOOTNOTE not in text_of(raw)
    assert "catalogued" not in text_of(raw)
    said = text_of(spoken)
    assert "in his log, and the gallery" in said
    assert "log3" not in said and "³" not in said
    assert made.FOOTNOTE not in said


def test_text_outside_the_crop_and_trim_boxes_is_not_read() -> None:
    extraction = PdfExtractor().extract(FIXTURES / "slugs.pdf")

    text = text_of(extraction)
    assert "indd" not in text
    assert "Harrow and Sons" not in text
    assert len(text.split()) > 200


# --- the guards -----------------------------------------------------------------------


def test_a_line_repeated_mid_page_is_read_every_time() -> None:
    extraction = PdfExtractor().extract(FIXTURES / "refrain.pdf")

    lines = lines_of(extraction)
    assert lines.count(made.REFRAIN) == 4
    assert made.BOOK_TITLE not in lines


def test_an_encrypted_pdf_is_held() -> None:
    extraction = PdfExtractor().extract(FIXTURES / "encrypted.pdf")

    assert extraction.held == (
        "encrypted PDF: cannot be narrated",
        HeldOn(kind="format", value="encrypted"),
    )
    assert extraction.sections == ()


def test_a_pdf_over_the_page_cap_is_held() -> None:
    extraction = PdfExtractor(max_pages=2).extract(FIXTURES / "footnotes.pdf")

    assert extraction.held == ("3 pages: over the cap of 2", HeldOn(kind="check", value="pages"))


def test_a_page_over_its_time_budget_holds_the_book() -> None:
    extraction = PdfExtractor(page_seconds=0.000001).extract(FIXTURES / "footnotes.pdf")

    assert extraction.held is not None
    assert extraction.held[1] == HeldOn(kind="check", value="time")


def test_a_reader_killed_by_the_whole_budget_holds_the_book() -> None:
    extraction = PdfExtractor(whole_seconds=0.001).extract(FIXTURES / "book.pdf")

    assert extraction.held is not None
    assert extraction.held[1] == HeldOn(kind="check", value="time")


def test_the_reader_caps_its_memory_and_holds_a_book_that_needs_more(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    capped: list[tuple[int, tuple[int, int]]] = []

    def cap(resource: int, limits: tuple[int, int]) -> None:
        capped.append((resource, limits))

    def wrapped(path: str, *, max_pages: int, page_seconds: float) -> dict[str, Any]:
        try:
            raise MemoryError
        except MemoryError as exc:
            raise RuntimeError("pdfminer wraps it") from exc

    monkeypatch.setattr(pdf_reader.resource, "setrlimit", cap)
    monkeypatch.setattr(pdf_reader, "read", wrapped)

    pdf_reader.main(["x.pdf", "--max-pages=9", "--page-seconds=1", "--memory-bytes=1048576"])

    assert capped == [(pdf_reader.resource.RLIMIT_AS, (1048576, 1048576))]
    found = json.loads(capsys.readouterr().out)
    assert found == {"held": {"kind": "memory", "reason": "reading the PDF needed over 1 MiB"}}


def test_a_file_that_is_not_a_pdf_raises(tmp_path: Path) -> None:
    broken = tmp_path / "broken.pdf"
    broken.write_bytes(b"%PDF-1.4\nnothing else here\n")

    with pytest.raises(PdfError, match="broken.pdf cannot be read as a PDF"):
        PdfExtractor().extract(broken)


def test_without_the_extra_a_pdf_is_held_on_pdfplumber(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pdf, "reader_versions", lambda: {"pdfplumber": None, "pypdf": None})

    extraction = PdfExtractor().extract(FIXTURES / "footnotes.pdf")

    assert extraction.held == (pdf.MISSING_REASON, HeldOn(kind="tool", value="pdfplumber"))
    assert extraction.versions.extractor == f"{pdf.LAYOUT_VERSION}+pdfplumber-missing+pypdf-missing"


def test_nothing_but_the_reader_imports_pdfplumber_or_pypdf() -> None:
    blocked = "import sys; sys.modules['pdfplumber'] = sys.modules['pypdf'] = None; "
    imports = "import deadwax.cli, deadwax.narrate.intake, deadwax.narrate.extract"
    done = subprocess.run(
        [sys.executable, "-c", blocked + imports], capture_output=True, text=True, check=False
    )

    assert done.returncode == 0, done.stderr


# --- the versions ---------------------------------------------------------------------


def test_the_extractor_version_names_the_exact_pins() -> None:
    project = tomllib.loads(PYPROJECT.read_text())
    requirements = (
        spec.split(";")[0].strip()
        for spec in project["project"]["optional-dependencies"]["narrate"]
    )
    pins = dict(requirement.split("==") for requirement in requirements if "==" in requirement)

    assert set(pdf.READERS) <= set(pins)
    assert pdf.reader_versions() == {name: pins[name] for name in pdf.READERS}
    expected = f"{pdf.LAYOUT_VERSION}+pdfplumber-{pins['pdfplumber']}+pypdf-{pins['pypdf']}"
    assert pdf.extractor_version() == expected
    assert EXTRACTOR_VERSIONS["pdf"] == expected


def test_extract_commits_a_pdf_with_its_readers_versions(
    checkout: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = BookPaths(
        root=tmp_path / "audiobooks",
        inbox=tmp_path / "audiobooks-inbox",
        sources=tmp_path / "audiobooks-sources",
    )
    paths.root.mkdir()
    monkeypatch.chdir(checkout)
    monkeypatch.setenv("DEADWAX_AUDIOBOOK_ROOT", str(paths.root))
    monkeypatch.setenv("DEADWAX_AUDIOBOOK_INBOX", str(paths.inbox))
    monkeypatch.setenv("DEADWAX_AUDIOBOOK_SOURCES", str(paths.sources))
    upload = tmp_path / "keeper.pdf"
    shutil.copyfile(FIXTURES / "footnotes.pdf", upload)

    assert main(["narrate", "--extract", str(upload)]) == 0

    store = BookStore(checkout / "manifests" / "books", paths, Repository(checkout))
    book = store.read("the-keeper-of-saltmarsh-light")
    assert book.source.format == "pdf"
    assert book.versions.extractor == pdf.extractor_version()
    book_id = hashlib.sha256(upload.read_bytes()).hexdigest()
    assert (paths.sources / f"{book_id}.pdf").read_bytes() == upload.read_bytes()


# --- the layout, glyph by glyph -------------------------------------------------------


def glyphs(text: str, x: float, top: float, size: float) -> list[pdf_layout.Glyph]:
    width = size * 0.5
    return [
        pdf_layout.Glyph(ch, x + n * width, x + (n + 1) * width, top, top + size, size)
        for n, ch in enumerate(text)
    ]


def test_a_small_raised_digit_is_marked_and_a_small_digit_on_the_line_is_not() -> None:
    line = [
        *glyphs("word", 0, 100, 10),
        *glyphs("7", 20.5, 98, 6),
        *glyphs(" and", 24, 100, 10),
        *glyphs("2", 44, 104, 6),
    ]

    assert [found.text for found in pdf_layout.lines(line)] == ["word⁷ and2"]


def test_only_glyphs_centred_inside_the_box_are_visible() -> None:
    inside = glyphs("in", 50, 50, 10)
    outside = glyphs("out", 50, 5, 10)

    assert pdf_layout.visible([*inside, *outside], (36, 36, 400, 600)) == inside


def page_of(*rows: tuple[str, float, float]) -> pdf_layout.Page:
    """A page from (text, top, size) rows, each set from x 50."""
    placed = [glyph for text, top, size in rows for glyph in glyphs(text, 50, top, size)]
    return pdf_layout.Page(lines=pdf_layout.lines(placed), height=600)


BODY_TEXT = "the keeper climbed the iron stair before the light was lit"
#: Different on every page, so no body line is a running head by repetition.
WORDS = ("first", "second", "third", "fourth", "fifth")


def body(n: int, line: int) -> str:
    return f"{BODY_TEXT} on the {WORDS[n]} night, line {WORDS[line]}"


def test_a_number_read_with_the_pages_is_a_folio_wherever_it_stands() -> None:
    pages = [
        page_of(
            (body(n, 0), 100, 11),
            (body(n, 1), 120, 11),
            # A chapter opens on page 3, its folio set lower than any other.
            (str(n + 1), 580 if n != 2 else 560, 9),
        )
        for n in range(5)
    ]

    read = pdf_layout.blocks(pages).lines

    assert not [line for line in read if line.isdigit()]
    assert len(read) == 10


def test_a_widow_that_looks_like_a_number_is_read() -> None:
    pages = [
        page_of(("IV", 80, 11), (body(0, 0), 100, 11), ("did.", 120, 11), ("1", 580, 9)),
        page_of((body(1, 0), 100, 11), ("1969.", 120, 11), ("2", 580, 9)),
        page_of((body(2, 0), 100, 11), (body(2, 1), 120, 11), ("3", 580, 9)),
        page_of((body(3, 0), 100, 11), ("mix.", 120, 11)),
    ]

    read = pdf_layout.blocks(pages).lines

    assert {"IV", "did.", "1969.", "mix."} <= set(read)
    assert not {"1", "2", "3"} & set(read)


def test_small_type_at_the_foot_is_a_footnote_only_when_the_body_cites_it() -> None:
    quoted = "and so the tide came in over the flats as it always had"
    noted = page_of(
        (BODY_TEXT, 100, 11),
        (BODY_TEXT, 114, 11),
        ("1 A note on the keeper", 500, 8),
        ("that runs to a second line", 510, 8),
    )
    cited = [glyph for glyph in glyphs("he wrote", 50, 130, 11)]
    cited += glyphs("1", 92, 128, 6)
    marked = pdf_layout.Page(lines=(*noted.lines, *pdf_layout.lines(cited)), height=600)
    quotation = page_of(
        (BODY_TEXT, 100, 11), (BODY_TEXT, 114, 11), (quoted, 500, 9), (quoted, 512, 9)
    )

    read_marked = pdf_layout.blocks([marked]).lines
    read_quoted = pdf_layout.blocks([quotation]).lines

    assert "he wrote¹" in read_marked
    assert not [line for line in read_marked if "note" in line or "second line" in line]
    assert read_quoted.count(quoted) == 2


def test_a_page_slow_inside_the_interpreter_is_held_not_rejected(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from pdfminer.pdfinterp import PDFPageInterpreter

    def slow(self: PDFPageInterpreter, page: object) -> None:
        time.sleep(2)

    monkeypatch.setattr(PDFPageInterpreter, "process_page", slow)

    def uncapped(resource: int, limits: tuple[int, int]) -> None:
        del resource, limits

    monkeypatch.setattr(pdf_reader.resource, "setrlimit", uncapped)
    before = signal.getsignal(signal.SIGALRM)
    try:
        pdf_reader.main(
            [
                "--max-pages=9",
                "--page-seconds=0.05",
                "--memory-bytes=1",
                "--",
                str(FIXTURES / "footnotes.pdf"),
            ]
        )
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, before)

    found = json.loads(capsys.readouterr().out)
    assert found == {"held": {"kind": "time", "reason": "page 1 took over 0.05 s to read"}}


def found_with(blocks: list[list[Any]], pages: int, repeated: list[str]) -> dict[str, Any]:
    texts = [line for _, text, _, _ in blocks for line in text.split("\n")]
    return {
        "title": None,
        "author": None,
        "language": "en",
        "pages": pages,
        "scanned": 0,
        "blocks": blocks,
        "lines": texts,
        "outline": [],
        "repeated": repeated,
    }


def test_a_running_head_that_survived_is_warned_of_on_the_section_reading_it() -> None:
    leaked = "Saltmarsh Light, Volume 2"
    blocks = [
        ["paragraph", f"{body(n % 5, 0)}\n{leaked if n % 3 == 0 else body(n % 5, 1)}", n, 11.0]
        for n in range(12)
    ]

    extraction = pdf._extraction(found_with(blocks, 3, [leaked]), VERSIONS)  # pyright: ignore[reportPrivateUsage]

    (section,) = extraction.sections
    assert any(f'"{leaked}"' in warning for warning in section.warnings)


@pytest.mark.parametrize(
    ("pages", "count", "warned"), [(1, 20, False), (40, 20, True), (1, 80, True)]
)
def test_words_per_page_outside_a_book_s_are_warned_of(
    pages: int, count: int, warned: bool
) -> None:
    blocks = [["paragraph", body(n % 5, n % 5), 0, 11.0] for n in range(count)]

    extraction = pdf._extraction(found_with(blocks, pages, []), VERSIONS)  # pyright: ignore[reportPrivateUsage]

    warnings = extraction.sections[0].warnings
    assert any("words per page" in warning for warning in warnings) == warned


LEAKED = "the saltmarsh light volume two"


def test_an_edge_line_furniture_missed_on_three_pages_is_reported_as_repeated() -> None:
    # Twenty points apart each time, too far for the repetition rule to call it furniture.
    pages = [
        page_of(
            (LEAKED, 80 + 20 * n, 11),
            (body(n, 0), 120 + 20 * n, 11),
            (body(n, 1), 134 + 20 * n, 11),
            ("and so the night ended.", 300 + 20 * n, 11),
        )
        for n in range(3)
    ]

    layout = pdf_layout.blocks(pages)

    assert layout.lines.count(LEAKED) == 3
    assert layout.repeated == (LEAKED,)


def test_a_heading_at_a_page_edge_on_three_pages_is_not_reported_as_repeated() -> None:
    pages = [
        page_of(("Saltmarsh Notes", 80 + 20 * n, 14), (body(n, 0), 120, 11), (body(n, 1), 134, 11))
        for n in range(3)
    ]

    assert pdf_layout.blocks(pages).repeated == ()


def test_outline_cuts_on_two_columns_land_in_their_own_column() -> None:
    """'3 Method' low in the left column, '4 Results' high in the right one."""
    placed: list[pdf_layout.Glyph] = []
    for row in range(28):
        top = 100 + 14 * row
        left = "3 Method" if top == 394 else f"left line {row:02d} of the keeper"
        right = "4 Results" if top == 156 else f"right line {row:02d} of the keeper"
        placed += glyphs(left, 50, top, 14 if left[0].isdigit() else 11)
        placed += glyphs(right, 320, top, 14 if right[0].isdigit() else 11)
    page = pdf_layout.Page(lines=pdf_layout.lines(placed), height=600)
    cuts = [
        pdf_layout.Cut(page=0, top=392, left=50),
        pdf_layout.Cut(page=0, top=154, left=320),
    ]

    layout = pdf_layout.blocks([page], cuts)

    method, results = layout.cuts
    assert method is not None and results is not None
    assert layout.blocks[method] == Heading("3 Method")
    assert layout.blocks[results] == Heading("4 Results")
    assert method < results
