"""Make the PDF fixtures under ``tests/fixtures/pdf/`` once; the PDFs are committed (#95).

Run ``uv run python tests/pdf_fixtures.py`` to remake them; the tests import
the strings it sets. The writer is this file: plain PDF 1.4 objects with the
standard Helvetica fonts, which every reader knows the metrics of, so no PDF
writer becomes a dependency.
Only the encrypted fixture borrows pypdf, the extra's own reader, to encrypt a
file this script wrote. The text is generated from a fixed seed, so a remake
writes the same bytes.

Every page is laid out by hand: positions are PDF points from the bottom left,
as the format has them. What each fixture holds is described where it is made.
"""

from __future__ import annotations

import random
import zlib
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING

from pdfminer.fontmetrics import FONT_METRICS
from pypdf import PdfReader, PdfWriter

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

HERE = Path(__file__).parent / "fixtures" / "pdf"
FONTS = {"F1": "Helvetica", "F2": "Helvetica-Bold"}
Box = tuple[float, float, float, float]

BOOK_TITLE = "The Keeper of Saltmarsh Light"
CHAPTERS = (
    "The Lamp Room",
    "Winter Tides",
    "A Letter from the Mainland",
    "The Wreck of the Margaret",
    "Fog Signals",
    "The Inspector Comes",
    "Gulls and Ledgers",
    "The Long Night",
    "Spring Supplies",
    "The Last Watch",
)
REFRAIN = "The lamp must burn until the morning comes."
FOOTNOTE = "The log survives in the county archive at Hallow Cross."
SLUG = "keeper_final.indd 12 3/4/2026 10:15 AM"
TRIM_SLUG = "Printed by Harrow and Sons, plate four"


@dataclass(frozen=True)
class Text:
    x: float
    y: float
    size: float
    text: str
    font: str = "F1"


@dataclass
class Page:
    texts: list[Text] = field(default_factory=list[Text])
    media: Box = (0, 0, 432, 648)
    crop: Box | None = None
    trim: Box | None = None
    #: Whether a scanned image covers the whole page.
    scan: bool = False


@dataclass(frozen=True)
class Bookmark:
    """An outline entry: its title, its page index, and the y it points at (None: /Fit)."""

    title: str
    page: int
    y: float | None = None


def width(text: str, size: float, font: str = "F1") -> float:
    widths = FONT_METRICS[FONTS[font]][1]
    return sum(widths.get(ch, 556) for ch in text) * size / 1000


def wrap(words: Sequence[str], measure: float, size: float, indent: float = 0) -> list[str]:
    lines: list[str] = []
    line: list[str] = []
    room = measure - indent
    for word in words:
        trial = " ".join([*line, word])
        if line and width(trial, size) > room:
            lines.append(" ".join(line))
            line, room = [word], measure
        else:
            line.append(word)
    if line:
        lines.append(" ".join(line))
    return lines


# --- the writer ------------------------------------------------------------------


def _escape(text: str) -> str:
    return text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def _content(page: Page) -> bytes:
    ops = [
        f"BT /{t.font} {t.size:g} Tf 1 0 0 1 {t.x:.2f} {t.y:.2f} Tm ({_escape(t.text)}) Tj ET"
        for t in page.texts
    ]
    if page.scan:
        x0, y0, x1, y1 = page.media
        ops.insert(0, f"q {x1 - x0:g} 0 0 {y1 - y0:g} {x0:g} {y0:g} cm /Im1 Do Q")
    return "\n".join(ops).encode("latin-1")


def _box(box: Box) -> str:
    return "[" + " ".join(f"{v:g}" for v in box) + "]"


def write(
    path: Path,
    pages: list[Page],
    *,
    title: str,
    author: str,
    lang: str = "en",
    outline: tuple[Bookmark, ...] = (),
) -> None:
    objects: list[bytes] = []

    def add(body: bytes) -> int:
        objects.append(body)
        return len(objects)

    fonts = {
        name: add(f"<< /Type /Font /Subtype /Type1 /BaseFont /{base} >>".encode())
        for name, base in FONTS.items()
    }
    resources = " ".join(f"/{name} {n} 0 R" for name, n in fonts.items())
    resources = f"/Font << {resources} >>"
    if any(page.scan for page in pages):
        # A 2x2 grey bitmap, stretched over a scanned page as a scanner's image would be.
        pixels = zlib.compress(bytes([40, 200, 200, 40]))
        image = add(
            f"<< /Type /XObject /Subtype /Image /Width 2 /Height 2 /ColorSpace /DeviceGray "
            f"/BitsPerComponent 8 /Length {len(pixels)} /Filter /FlateDecode >>\nstream\n".encode()
            + pixels
            + b"\nendstream"
        )
        resources += f" /XObject << /Im1 {image} 0 R >>"
    pages_n = len(objects) + 1 + 2 * len(pages) + 1
    kids: list[int] = []
    for page in pages:
        data = zlib.compress(_content(page), 9)
        stream = add(
            f"<< /Length {len(data)} /Filter /FlateDecode >>\nstream\n".encode()
            + data
            + b"\nendstream"
        )
        boxes = f"/MediaBox {_box(page.media)}"
        if page.crop is not None:
            boxes += f" /CropBox {_box(page.crop)}"
        if page.trim is not None:
            boxes += f" /TrimBox {_box(page.trim)}"
        kids.append(
            add(
                f"<< /Type /Page /Parent {pages_n} 0 R {boxes} "
                f"/Resources << {resources} >> /Contents {stream} 0 R >>".encode()
            )
        )
    info = add(f"<< /Title ({_escape(title)}) /Author ({_escape(author)}) >>".encode())
    refs = " ".join(f"{n} 0 R" for n in kids)
    assert add(f"<< /Type /Pages /Kids [{refs}] /Count {len(kids)} >>".encode()) == pages_n
    outlines = ""
    if outline:
        root = len(objects) + 1 + len(outline)
        first = len(objects) + 1
        for n, mark in enumerate(outline):
            here = first + n
            where = "/Fit" if mark.y is None else f"/XYZ 0 {mark.y:g} 0"
            links = f"/Parent {root} 0 R"
            if n:
                links += f" /Prev {here - 1} 0 R"
            if n < len(outline) - 1:
                links += f" /Next {here + 1} 0 R"
            dest = f"/Dest [{kids[mark.page]} 0 R {where}]"
            body = f"<< /Title ({_escape(mark.title)}) {links} {dest} >>"
            assert add(body.encode()) == here
        last = first + len(outline) - 1
        body = f"<< /Type /Outlines /First {first} 0 R /Last {last} 0 R /Count {len(outline)} >>"
        assert add(body.encode()) == root
        outlines = f" /Outlines {root} 0 R"
    catalog = add(f"<< /Type /Catalog /Pages {pages_n} 0 R /Lang ({lang}){outlines} >>".encode())
    out = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets: list[int] = []
    for n, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += f"{n} 0 obj\n".encode() + body + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode()
    out += b"".join(f"{offset:010d} 00000 n \n".encode() for offset in offsets)
    out += (
        f"trailer\n<< /Size {len(objects) + 1} /Root {catalog} 0 R /Info {info} 0 R >>\n"
        f"startxref\n{xref}\n%%EOF\n"
    ).encode()
    path.write_bytes(bytes(out))


# --- the prose -------------------------------------------------------------------

_SUBJECTS = (
    "the keeper",
    "his daughter",
    "the old boatman",
    "a grey heron",
    "the inspector",
    "the cook from the village",
    "the relief man",
    "a stranger in oilskins",
    "the curate",
)
_VERBS = (
    "climbed",
    "watched",
    "remembered",
    "crossed",
    "mended",
    "counted",
    "carried",
    "measured",
    "painted",
    "described",
    "polished",
    "followed",
)
_OBJECTS = (
    "the iron stair",
    "the brass rail of the gallery",
    "the narrow causeway",
    "the oil store",
    "a basket of driftwood",
    "the long shadow of the tower",
    "the salt flats",
    "the tide table",
    "the broken shutter",
    "a letter with a black border",
    "the window above the sea",
)
_TAILS = (
    "before the light was lit",
    "while the wind rose in the west",
    "as the gulls came in",
    "with more care than usual",
    "without a word to anyone",
    "until his hands were cold",
    "and thought of the winter ahead",
    "because nobody else would do it",
    "in the grey hour after supper",
    "as though the house were listening",
)


def sentence(rng: random.Random) -> str:
    text = " ".join(
        (rng.choice(_SUBJECTS), rng.choice(_VERBS), rng.choice(_OBJECTS), rng.choice(_TAILS))
    )
    return text[0].upper() + text[1:] + "."


def paragraph(rng: random.Random, sentences: int) -> list[str]:
    return " ".join(sentence(rng) for _ in range(sentences)).split()


# --- the book: 200 pages, running heads and page numbers ---------------------------

BODY = 11
LEADING = 14
INDENT = 18


def book() -> list[Page]:
    """A 6x9 inch novel: a running head atop each page, a number at each foot.

    The head is the book's title on even pages and the chapter's on odd ones; a
    chapter's opening page has neither head and sets "Chapter N" in 18 pt bold
    at the same height every time, its name in 14 pt below.
    The number sits at the outer corner, so its x alternates. Each page holds a
    dozen lines, so the suite reads all 200 in a few seconds.
    """
    rng = random.Random(95)
    left, right, top, bottom = 54.0, 378.0, 590.0, 420.0
    pages: list[Page] = []
    for chapter, name in enumerate(CHAPTERS, start=1):
        for leaf in range(20):
            number = len(pages) + 1
            page = Page()
            y = top
            if leaf == 0:
                page.texts.append(Text(left, 540, 18, f"Chapter {chapter}", "F2"))
                page.texts.append(Text(left, 515, 14, name, "F2"))
                y = 480
            else:
                head = BOOK_TITLE if number % 2 == 0 else name
                page.texts.append(Text(left + 80, 612, 9, head))
            foot_x = right - width(str(number), 9) if number % 2 else left
            page.texts.append(Text(foot_x, 36, 9, str(number)))
            while y > bottom:
                lines = wrap(paragraph(rng, rng.randint(2, 5)), right - left, BODY, INDENT)
                for n, line in enumerate(lines):
                    if y <= bottom:
                        break
                    page.texts.append(Text(left + (INDENT if n == 0 else 0), y, BODY, line))
                    y -= LEADING
            pages.append(page)
    return pages


# --- the refrain: a body line repeated at one y on every page -----------------------


def refrain() -> list[Page]:
    """Four pages, each with a running head, a page number and the same line mid-page."""
    rng = random.Random(9500)
    pages: list[Page] = []
    for number in range(1, 5):
        page = Page()
        page.texts.append(Text(134, 612, 9, BOOK_TITLE))
        page.texts.append(Text(207, 36, 9, str(number)))
        y = 560.0
        for paragraph_n in range(3):
            if paragraph_n == 1:
                page.texts.append(Text(54 + INDENT, 324, BODY, REFRAIN))
                y = 324 - 2 * LEADING
            for n, line in enumerate(wrap(paragraph(rng, 3), 324, BODY, INDENT)):
                page.texts.append(Text(54 + (INDENT if n == 0 else 0), y, BODY, line))
                y -= LEADING
            if paragraph_n == 0:
                y = max(y, 324 + LEADING)
        pages.append(page)
    return pages


# --- the paper: two columns ---------------------------------------------------------


def paper() -> list[Page]:
    """Three letter-size pages: a full-width title, then two columns of tagged paragraphs.

    Each paragraph starts with a tag naming its page, column and place --
    ``Lefttag 2 3`` is page 2's left column, third paragraph -- so a test can
    read the order back. A journal name heads each page and a number foots it.
    """
    rng = random.Random(9501)
    columns = ((54.0, 294.0), (318.0, 558.0))
    pages: list[Page] = []
    for number in range(1, 4):
        page = Page(media=(0, 0, 612, 792))
        page.texts.append(Text(220, 760, 9, "Journal of Coastal Studies"))
        page.texts.append(Text(300, 36, 9, str(number)))
        start = 730.0
        if number == 1:
            page.texts.append(Text(54, 720, 16, "Light Stations and the Measure of Tides", "F2"))
            page.texts.append(Text(54, 700, BODY, "A. Harrow and M. Quill, Saltmarsh Institute"))
            start = 670.0
        for side, (x0, x1) in zip(("Lefttag", "Righttag"), columns, strict=True):
            y = start
            n = 1
            while y > 90:
                words = [side, str(number), str(n), *paragraph(rng, 2)]
                for k, line in enumerate(wrap(words, x1 - x0, 10, 12)):
                    if y <= 90:
                        break
                    page.texts.append(Text(x0 + (12 if k == 0 else 0), y, 10, line))
                    y -= 13
                y -= 6
                n += 1
        pages.append(page)
    return pages


# --- footnotes ----------------------------------------------------------------------


def footnotes() -> list[Page]:
    """Three pages; page 1 cites footnote 3 with a raised 7 pt "3" and sets the note at its foot.

    Page 1 also gives an area as "80 m" and a raised "2": a superscript after a
    number is content, and is marked rather than dropped.
    """
    rng = random.Random(9502)
    pages: list[Page] = []
    for number in (1, 2, 3):
        page = Page()
        page.texts.append(Text(134, 612, 9, BOOK_TITLE))
        page.texts.append(Text(207, 36, 9, str(number)))
        y = 580.0
        for _ in range(4):
            for n, line in enumerate(wrap(paragraph(rng, 3), 324, BODY, INDENT)):
                page.texts.append(Text(54 + (INDENT if n == 0 else 0), y, BODY, line))
                y -= LEADING
        if number == 1:
            cited = "So the keeper set it down in his log"
            page.texts.append(Text(54 + INDENT, y, BODY, cited))
            after = 54 + INDENT + width(cited, BODY)
            page.texts.append(Text(after + 0.5, y + 4, 7, "3"))
            page.texts.append(Text(after + 5, y, BODY, ", and the gallery was 80 m"))
            unit = after + 5 + width(", and the gallery was 80 m", BODY)
            page.texts.append(Text(unit + 0.5, y + 4, 7, "2"))
            page.texts.append(Text(unit + 5, y, BODY, " around."))
            page.texts.append(Text(54, 92, 6, "3"))
            page.texts.append(Text(58, 88, 8, FOOTNOTE))
            page.texts.append(Text(58, 78, 8, "It was catalogued in the spring of the year after."))
        pages.append(page)
    return pages


# --- the CropBox and the TrimBox ----------------------------------------------------


def slugs() -> list[Page]:
    """Two pages with a printer's slug outside the visible page.

    Page 1 has a CropBox, the slug above it; page 2 a TrimBox inside its
    CropBox, a plate note between the two. Both stand at the top, where small
    type is not taken for a footnote, so only the boxes keep them out.
    """
    rng = random.Random(9503)
    pages: list[Page] = []
    for number in (1, 2):
        page = Page(media=(0, 0, 504, 720), crop=(36, 36, 468, 684))
        if number == 2:
            page.trim = (54, 54, 450, 666)
            page.texts.append(Text(60, 672, 7, TRIM_SLUG))
        else:
            page.texts.append(Text(60, 700, 7, SLUG))
        y = 620.0
        for _ in range(4):
            for n, line in enumerate(wrap(paragraph(rng, 3), 324, BODY, INDENT)):
                page.texts.append(Text(90 + (INDENT if n == 0 else 0), y, BODY, line))
                y -= LEADING
        pages.append(page)
    return pages


# --- the outline: chapters that open mid-page (#96) --------------------------------

OUTLINED_CHAPTERS = ("The Causeway", "The Oil Store", "The Gallery", "The Relief Boat", "Fog")
#: Page index 40 is the book's page 41: chapter 3 opens halfway down it.
MID_PAGE = 40
TOP_OF_41 = "The second log closed with the tide at its lowest that spring."
BOTTOM_OF_41 = "The gallery rail was cold under his hand that first night."


def outlined() -> tuple[list[Page], tuple[Bookmark, ...]]:
    """A 46-page book whose chapters run on, each opening where the last one ends.

    Every chapter's heading is set in 13 pt bold, not large enough to cut the
    book without its outline. Chapter 3 opens halfway down page 41 (index
    :data:`MID_PAGE`): :data:`TOP_OF_41` is the last paragraph above its heading
    and :data:`BOTTOM_OF_41` the first below it. The other chapters open where
    the text before them happens to end, except the last, which takes a fresh
    page and whose bookmark is a /Fit with no height.
    """
    rng = random.Random(9600)
    left, right, top, bottom = 54.0, 378.0, 590.0, 80.0
    pages: list[Page] = []
    marks: list[Bookmark] = []
    y = bottom

    def place(text: Text) -> None:
        nonlocal y
        if y <= bottom:
            pages.append(Page())
            pages[-1].texts.append(Text(134, 612, 9, BOOK_TITLE))
            pages[-1].texts.append(Text(207, 36, 9, str(len(pages))))
            y = top
        pages[-1].texts.append(replace(text, y=y))
        y -= LEADING

    def para(words: Sequence[str]) -> None:
        for n, line in enumerate(wrap(words, right - left, BODY, INDENT)):
            place(Text(left + (INDENT if n == 0 else 0), 0, BODY, line))

    def heading(n: int) -> None:
        nonlocal y
        if y - 3 * LEADING <= bottom:
            y = bottom
        place(Text(left, 0, 13, OUTLINED_CHAPTERS[n], "F2"))
        marks.append(Bookmark(OUTLINED_CHAPTERS[n], len(pages) - 1, y + LEADING + 13))
        y -= LEADING

    # (page index, height) each chapter's text runs until, before the next heading.
    ends = ((19, 400.0), (MID_PAGE, 340.0), (43, 300.0), (44, bottom))
    for n in range(len(OUTLINED_CHAPTERS)):
        if n == len(OUTLINED_CHAPTERS) - 1:
            y = bottom
            place(Text(left, 0, 13, OUTLINED_CHAPTERS[n], "F2"))
            marks.append(Bookmark(OUTLINED_CHAPTERS[n], len(pages) - 1, None))
            y -= LEADING
        else:
            heading(n)
        para(BOTTOM_OF_41.split() if n == 2 else paragraph(rng, 3))
        if n == len(ends):
            for _ in range(6):
                para(paragraph(rng, 3))
            break
        end_page, end_y = ends[n]
        last = TOP_OF_41 if n == 1 else None
        while len(pages) - 1 < end_page or (len(pages) - 1 == end_page and y > end_y + 60):
            para(paragraph(rng, 2))
        if last is not None:
            para(last.split())
    return pages, tuple(marks)


# --- the paper: Abstract, five numbered sections and References ---------------------

ABSTRACT_START = "We measured the tides at nine light stations."
ARTICLE_SECTIONS = ("Introduction", "Stations", "Method", "Results", "Discussion")
REFERENCE = "Harrow, A. (1911). Tide Tables of the Saltmarsh Coast. Hallow Cross Press."


def article() -> list[Page]:
    """Four letter pages: a 16 pt title, then 13 pt bold headings over 10 pt text.

    The abstract runs to some sixty words, short enough that only its title keeps it.
    """
    rng = random.Random(9601)
    left, right = 72.0, 540.0
    pages = [Page(media=(0, 0, 612, 792)) for _ in range(4)]
    texts: list[tuple[str, float, str]] = [
        ("Tide Records of the Saltmarsh Light Stations", 16, "F2"),
        ("A. Harrow and M. Quill, Saltmarsh Institute", 10, "F1"),
        ("Abstract", 13, "F2"),
        (f"{ABSTRACT_START} {' '.join(paragraph(rng, 4))}", 10, "F1"),
    ]
    for n, name in enumerate(ARTICLE_SECTIONS, start=1):
        texts.append((f"{n} {name}", 13, "F2"))
        texts.extend((" ".join(paragraph(rng, 7)), 10, "F1") for _ in range(4))
    texts.append(("References", 13, "F2"))
    texts.extend((f"{REFERENCE.replace('1911', str(1911 + k))}", 10, "F1") for k in range(6))
    p, y = 0, 720.0
    for text, size, font in texts:
        lines = [text] if font == "F2" else wrap(text.split(), right - left, size, 12)
        if font == "F2" and y < 120:
            p, y = p + 1, 720.0
        y -= 8 if font == "F2" else 0
        for k, line in enumerate(lines):
            if y < 72:
                p, y = p + 1, 720.0
            indent = 12 if k == 0 and font == "F1" else 0
            pages[p].texts.append(Text(left + indent, y, size, line, font))
            y -= size + 3
        y -= 6
    return [page for page in pages if page.texts]


# --- the scan: images and no text layer ---------------------------------------------


def scanned() -> list[Page]:
    """Five pages, each one full-page image and no text: a scanned book."""
    return [Page(scan=True) for _ in range(5)]


# --- OCR (#97): what a fake ocrmypdf lays over a scan, and a book half scanned -------

GERMAN_TITLE = "Das Haus am Fluss"
_DE_SUBJECTS = (
    "der alte Lehrer",
    "die junge Frau",
    "ein Fischer aus dem Dorf",
    "der Pfarrer",
    "die Nachbarin",
    "das Kind",
    "der Wirt",
)
_DE_VERBS = ("sah", "trug", "suchte", "fand", "holte", "zeigte", "kannte", "malte")
_DE_OBJECTS = (
    "den langen Weg",
    "die alte Kirche",
    "einen Brief",
    "das kleine Haus",
    "den Garten",
    "die Karte",
    "ein Buch",
)
_DE_TAILS = (
    "nach dem Abendessen",
    "und sagte nichts",
    "bevor es dunkel wurde",
    "mit der Hand",
    "an einem kalten Morgen",
    "in der Stadt",
    "weil es niemand sonst tat",
    "und dachte an den Winter",
)


def _german_sentence(rng: random.Random) -> str:
    parts = (rng.choice(_DE_SUBJECTS), rng.choice(_DE_VERBS), rng.choice(_DE_OBJECTS))
    text = " ".join((*parts, rng.choice(_DE_TAILS)))
    return text[0].upper() + text[1:] + "."


def _prose_page(lines_of: Callable[[], list[str]], heading: str | None = None) -> Page:
    """One page of body text at the book's measure, under a heading if one is given."""
    left, right = 54.0, 378.0
    page = Page()
    y = 590.0
    if heading is not None:
        page.texts.append(Text(left, 540, 18, heading, "F2"))
        y = 500.0
    while y > 420.0:
        for n, line in enumerate(wrap(lines_of(), right - left, BODY, INDENT)):
            if y <= 420.0:
                break
            page.texts.append(Text(left + (INDENT if n == 0 else 0), y, BODY, line))
            y -= LEADING
    return page


def german() -> list[Page]:
    """Five pages of German prose, two chapters: the text layer OCR gives a German scan."""
    rng = random.Random(97)

    def lines() -> list[str]:
        return " ".join(_german_sentence(rng) for _ in range(rng.randint(2, 5))).split()

    return [
        _prose_page(lines, "Kapitel 1" if n == 0 else "Kapitel 2" if n == 3 else None)
        for n in range(5)
    ]


def mixed() -> list[Page]:
    """Twenty pages: 1-10 with a text layer, 11-20 scans with none."""
    rng = random.Random(970)
    text = [_prose_page(lambda: paragraph(rng, rng.randint(2, 5))) for _ in range(10)]
    return [*text, *(Page(scan=True) for _ in range(10))]


def mixed_layer() -> list[Page]:
    """What OCR of every page of :func:`mixed` would read, pages 1-10 read differently.

    A fake ocrmypdf takes a page from here only for a page with no text, as
    ``--skip-text`` does; one that took pages 1-10 too would read these instead.
    """
    rng = random.Random(971)
    return [_prose_page(lambda: paragraph(rng, rng.randint(2, 5))) for _ in range(20)]


SCAN_PAGE_TEXT = "The lamp must burn until the morning comes"


def scan_page(path: Path) -> None:
    """One page that is nothing but a picture of a line of text, for the opt-in real OCR.

    Drawn here rather than borrowed, so it is no one's but the project's. Pillow
    comes with pdfplumber, and the dates are fixed so a remake writes the same bytes.
    """
    from PIL import Image, ImageDraw, ImageFont

    image = Image.new("L", (1700, 600), 255)
    font = ImageFont.load_default(size=64)
    ImageDraw.Draw(image).text((100, 260), SCAN_PAGE_TEXT, fill=0, font=font)
    fixed = "2026-11-18T00:00:00Z"
    image.save(path, "PDF", resolution=200, creationDate=fixed, modDate=fixed)


def encrypt(plain: Path, path: Path) -> None:
    writer = PdfWriter(clone_from=PdfReader(plain))
    writer.encrypt(user_password="keeper", owner_password="saltmarsh", algorithm="AES-128")
    with path.open("wb") as out:
        writer.write(out)


def main() -> None:
    write(HERE / "book.pdf", book(), title=BOOK_TITLE, author="Ada Harrow")
    write(HERE / "refrain.pdf", refrain(), title=BOOK_TITLE, author="Ada Harrow")
    write(HERE / "paper.pdf", paper(), title="Light Stations", author="A. Harrow")
    write(HERE / "footnotes.pdf", footnotes(), title=BOOK_TITLE, author="Ada Harrow")
    write(HERE / "slugs.pdf", slugs(), title=BOOK_TITLE, author="Ada Harrow")
    encrypt(HERE / "footnotes.pdf", HERE / "encrypted.pdf")
    pages, marks = outlined()
    write(HERE / "outlined.pdf", pages, title=BOOK_TITLE, author="Ada Harrow", outline=marks)
    write(HERE / "article.pdf", article(), title="Tide Records", author="A. Harrow")
    write(HERE / "scanned.pdf", scanned(), title=BOOK_TITLE, author="Ada Harrow")
    write(HERE / "german.pdf", german(), title=GERMAN_TITLE, author="Anna Weber", lang="de")
    write(HERE / "mixed.pdf", mixed(), title=BOOK_TITLE, author="Ada Harrow")
    write(HERE / "mixed-layer.pdf", mixed_layer(), title=BOOK_TITLE, author="Ada Harrow")
    scan_page(HERE / "scan-page.pdf")


if __name__ == "__main__":
    main()
