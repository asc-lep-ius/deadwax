"""A born-digital PDF's glyphs made into blocks: the reading half of :mod:`deadwax.narrate.pdf`.

Pure and standard library only: it takes glyphs with their size and position,
as pdfplumber reports them in points from the page's top left, and returns
blocks. :mod:`deadwax.narrate.pdf_reader` feeds it, in the subprocess that
parses the file, and the tests can feed it glyphs of their own.

1. **The visible page.** A glyph whose centre lies outside the TrimBox, or the
   CropBox where there is no TrimBox, is dropped: a printer's slug is placed
   there, and no reader ever sees it.
2. **Lines.** Glyphs whose boxes overlap vertically by half the smaller one's
   height are one row, read left to right; a row is cut where the gap between
   two glyphs is wider than :data:`SEGMENT_GAP` of their size, so two columns
   side by side are two lines. A small digit raised above its line is a
   superscript, written as the Unicode superscript so the normaliser's rule 1
   tells a footnote marker ("log³") from content ("80 m²").
3. **Page furniture, by repetition.** One of a page's :data:`EDGE_LINES` first
   or last lines whose text, digits aside, recurs within :data:`SAME_Y` points
   of the same height on :data:`FURNITURE_PAGES` or more pages is a running
   head or foot. A page's first or last line that is only a number is its page
   number when the number runs with the pages -- the same value less the
   page's index on that many pages -- wherever it stands. A line set larger
   than the body is a heading, never furniture, however often "Chapter 4"
   stands at the same height; and a line repeated mid-page is text.
4. **Footnotes.** Small type in the page's lower half that opens with a marker
   the body cites -- "³" after a word, a "*" -- is a footnote, with the small
   type below it in its column. Small type with no cited marker is read.
5. **Columns.** A page whose middle has a strip of x that few lines cross,
   with lines on both sides of it, is two columns: lines crossing it divide the
   page into bands, and each band is read left column first.
6. **Blocks.** A paragraph ends at a gap wider than :data:`PARAGRAPH_GAP` of
   the type size, at a change of size, or at an indented first line, and it
   runs on across a column or a page when the next line is not indented. Its
   source line breaks are kept, for the normaliser's hyphen rule. A short
   block set at least :data:`HEADING_FACTOR` times the body size is a heading.
   A block also starts wherever an outline entry points (a :class:`Cut`), so
   :mod:`deadwax.narrate.pdf_sections` can cut a chapter mid-page.
"""

from __future__ import annotations

import bisect
import re
from collections import Counter
from dataclasses import dataclass
from typing import TYPE_CHECKING

from deadwax.narrate.checks import ROMAN_NUMERAL
from deadwax.narrate.textcache import HEADING_MARK, Block, Heading, Paragraph, SceneBreak

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence

#: Points: left, top, right, bottom, from the page's top left.
Box = tuple[float, float, float, float]

#: A gap between glyphs wider than this many times their size cuts a row in two.
SEGMENT_GAP = 1.5
#: A gap wider than this many times the size between two glyphs is a word space.
WORD_GAP = 0.2
#: A digit at most this share of its line's size, raised by this share of it, is a superscript.
SUPERSCRIPT_SIZE = 0.8
SUPERSCRIPT_RAISE = 0.2
#: How many lines at each end of a page may be a running head or foot.
EDGE_LINES = 2
FURNITURE_PAGES = 3
SAME_Y = 10.0
#: Below this share of the body size, a line is small type.
SMALL_TYPE = 0.9
#: At this share of the body size or above, a short block is a heading.
HEADING_FACTOR = 1.2
HEADING_MAX_LINES = 3
HEADING_MAX_WORDS = 20
#: A vertical gap between lines wider than this many times the size ends a paragraph.
PARAGRAPH_GAP = 0.6
#: A line starting this many times its size right of its column's edge is indented.
INDENT = 0.5
#: Sizes differing by more than this share are different type.
SIZE_CHANGE = 0.1
#: The share of a page's content width, from each side, where a gutter is looked for.
GUTTER_FROM, GUTTER_TO = 0.3, 0.7
#: A gutter is crossed by at most this share of a page's lines, and has this many on each side.
GUTTER_CROSSINGS = 0.15
GUTTER_MIN_LINES = 3
#: Points a line's middle may stand above where a cut points and still be the line it points at.
CUT_SLACK = 2.0
#: An outline level with fewer entries than this gives way to the level below it.
MIN_OUTLINE_ENTRIES = 3

SUPERSCRIPT_DIGITS = str.maketrans("0123456789", "⁰¹²³⁴⁵⁶⁷⁸⁹")
#: A page number standing alone: "12", "- 12 -", "[xii]".
_PAGE_NUMBER = re.compile(rf"[\W_]*(?:(\d{{1,5}})|((?i:{ROMAN_NUMERAL})))[\W_]*")
_ROMAN_VALUES = {"i": 1, "v": 5, "x": 10, "l": 50, "c": 100, "d": 500, "m": 1000}
_SUPERSCRIPT_RUN = re.compile("[⁰¹²³⁴⁵⁶⁷⁸⁹]+")
_FROM_SUPERSCRIPT = str.maketrans("⁰¹²³⁴⁵⁶⁷⁸⁹", "0123456789")
_NOTE_SYMBOLS = "*†‡"
#: How a footnote opens: its number, raised or not, or a symbol.
_NOTE_START = re.compile(r"\s*(?:([⁰¹²³⁴⁵⁶⁷⁸⁹]+|\d{1,3})[.)]?(?=\s|[^\W\d_])|([*†‡]+))")
_DIGITS = re.compile(r"\d+")
_SENTENCE_ENDS = tuple(".!?:;,\"'”’»«)")
#: A paragraph holding only one of these, spaces aside, is a scene break.
SCENE_BREAK_TEXTS = frozenset({"*", "***", "#", "⁂", "~"})


@dataclass(frozen=True)
class Glyph:
    text: str
    x0: float
    x1: float
    top: float
    bottom: float
    size: float

    @property
    def height(self) -> float:
        return self.bottom - self.top


@dataclass(frozen=True)
class Line:
    text: str
    x0: float
    x1: float
    top: float
    bottom: float
    #: The size most of its glyphs are set in.
    size: float


@dataclass(frozen=True)
class Page:
    lines: tuple[Line, ...]
    height: float


@dataclass(frozen=True)
class Cut:
    """Where a section starts: a page index and a height on it, as an outline points."""

    page: int
    #: Points from the page's top; None for the top of the page.
    top: float | None = None
    #: Points from the page's left, which tells two columns apart; None for anywhere.
    left: float | None = None


@dataclass(frozen=True)
class Layout:
    """What reading made of a document: its blocks, and every line read, in order."""

    blocks: tuple[Block, ...]
    lines: tuple[str, ...]
    #: Each block's page index and the size of its first line.
    pages: tuple[int, ...] = ()
    sizes: tuple[float, ...] = ()
    #: For each cut asked for, the block it starts, or None where no text follows it.
    cuts: tuple[int | None, ...] = ()
    #: Lines at a page's edge, read on :data:`FURNITURE_PAGES` or more pages: furniture leaking.
    repeated: tuple[str, ...] = ()


# --- 1 and 2: the visible page and its lines ---------------------------------------


def visible(glyphs: Iterable[Glyph], box: Box) -> list[Glyph]:
    """The glyphs whose centre lies inside ``box``."""
    left, top, right, bottom = box
    return [
        glyph
        for glyph in glyphs
        if left <= (glyph.x0 + glyph.x1) / 2 <= right
        and top <= (glyph.top + glyph.bottom) / 2 <= bottom
    ]


def lines(glyphs: Iterable[Glyph]) -> tuple[Line, ...]:
    """The page's lines, top to bottom and left to right."""
    rows: list[list[Glyph]] = []
    extents: list[tuple[float, float]] = []
    for glyph in sorted(glyphs, key=lambda g: ((g.top + g.bottom) / 2, g.x0)):
        if not glyph.text.strip() and not rows:
            continue
        if rows and _overlaps(glyph, *extents[-1]):
            rows[-1].append(glyph)
            top, bottom = extents[-1]
            extents[-1] = (min(top, glyph.top), max(bottom, glyph.bottom))
        else:
            rows.append([glyph])
            extents.append((glyph.top, glyph.bottom))
    found = [line for row in rows for line in _segments(row)]
    return tuple(sorted(found, key=lambda line: (line.top, line.x0)))


def _overlaps(glyph: Glyph, top: float, bottom: float) -> bool:
    shared = min(bottom, glyph.bottom) - max(top, glyph.top)
    smaller = min(bottom - top, glyph.height) or 1.0
    return shared >= smaller / 2


def _segments(row: Sequence[Glyph]) -> list[Line]:
    """A row cut where a gap is too wide to be a word space: one line per column."""
    ordered = sorted(row, key=lambda g: g.x0)
    pieces: list[list[Glyph]] = [[]]
    for glyph in ordered:
        inked = [g for g in pieces[-1] if g.text.strip()]
        if inked and glyph.x0 - inked[-1].x1 > SEGMENT_GAP * max(glyph.size, inked[-1].size):
            pieces.append([])
        pieces[-1].append(glyph)
    return [line for piece in pieces if (line := _line(piece)) is not None]


def _line(glyphs: Sequence[Glyph]) -> Line | None:
    inked = [g for g in glyphs if g.text.strip()]
    if not inked:
        return None
    size = Counter(round(g.size, 1) for g in inked).most_common(1)[0][0]
    body = [g for g in inked if abs(g.size - size) <= SIZE_CHANGE * size]
    baseline = sorted(g.bottom for g in body)[len(body) // 2]
    parts: list[str] = []
    before: Glyph | None = None
    for glyph in glyphs:
        if not glyph.text.strip():
            if parts and parts[-1] != " ":
                parts.append(" ")
            before = None
            continue
        gap = WORD_GAP * max(glyph.size, size)
        if before is not None and glyph.x0 - before.x1 > gap and parts[-1] != " ":
            parts.append(" ")
        parts.append(_marked(glyph, size, baseline))
        before = glyph
    return Line(
        text="".join(parts).strip(),
        x0=min(g.x0 for g in inked),
        x1=max(g.x1 for g in inked),
        top=min(g.top for g in inked),
        bottom=max(g.bottom for g in inked),
        size=size,
    )


def _marked(glyph: Glyph, size: float, baseline: float) -> str:
    """A digit set small and raised as its superscript; any other glyph as it is."""
    small = glyph.size <= SUPERSCRIPT_SIZE * size
    raised = glyph.bottom < baseline - SUPERSCRIPT_RAISE * size
    if small and raised and glyph.text.isdigit():
        return glyph.text.translate(SUPERSCRIPT_DIGITS)
    return glyph.text


# --- 3 and 4: furniture and footnotes ---------------------------------------------


def body_size(pages: Sequence[Page]) -> float:
    """The size most of the document's text is set in, counted by characters."""
    counts: Counter[float] = Counter()
    for page in pages:
        for line in page.lines:
            counts[line.size] += len(line.text)
    return counts.most_common(1)[0][0] if counts else 0.0


def furniture(pages: Sequence[Page], body: float) -> set[tuple[int, int]]:
    """Each running head, running foot and lone page number, as (page, line) indices."""
    found = page_numbers(pages, body)
    by_text: dict[str, list[tuple[float, int, int]]] = {}
    for p, page in enumerate(pages):
        for n in _edges(page):
            line = page.lines[n]
            if line.size > (1 + SIZE_CHANGE) * body:
                continue
            key = furniture_key(line.text)
            by_text.setdefault(key, []).append((line.top, p, n))
    for places in by_text.values():
        if len({p for _, p, _ in places}) < FURNITURE_PAGES:
            continue
        places.sort()
        tops = [top for top, _, _ in places]
        for top, p, n in places:
            near = places[
                bisect.bisect_left(tops, top - SAME_Y) : bisect.bisect_right(tops, top + SAME_Y)
            ]
            if len({page for _, page, _ in near}) >= FURNITURE_PAGES:
                found.add((p, n))
    return found


def page_numbers(pages: Sequence[Page], body: float) -> set[tuple[int, int]]:
    """Each page's first or last line that is only its page number, as (page, line) indices.

    A number is a page number when it runs with the pages: its value less the
    page's index is the same on :data:`FURNITURE_PAGES` pages or more, for
    Arabic and Roman numbering each. So a folio is found wherever it stands,
    and a widow reading "1969." or an "IV" set alone is read.
    """
    runs: dict[tuple[bool, int], list[tuple[int, int]]] = {}
    for p, page in enumerate(pages):
        for n in {0, len(page.lines) - 1} if page.lines else ():
            line = page.lines[n]
            found = page_number(line.text)
            if found is None or line.size > (1 + SIZE_CHANGE) * body:
                continue
            arabic, value = found
            runs.setdefault((arabic, value - p), []).append((p, n))
    return {
        place
        for places in runs.values()
        if len({p for p, _ in places}) >= FURNITURE_PAGES
        for place in places
    }


def page_number(text: str) -> tuple[bool, int] | None:
    """Whether ``text`` is only a page number, Arabic or Roman, and its value; else None."""
    found = _PAGE_NUMBER.fullmatch(text)
    if found is None:
        return None
    arabic, roman = found.group(1), found.group(2)
    return (True, int(arabic)) if arabic else (False, _roman_value(roman))


def _roman_value(numeral: str) -> int:
    digits = [_ROMAN_VALUES[ch] for ch in numeral.lower()]
    return sum(-d if d < after else d for d, after in zip(digits, [*digits[1:], 0], strict=True))


def _edges(page: Page) -> list[int]:
    count = len(page.lines)
    return sorted(
        set(range(min(EDGE_LINES, count))) | set(range(max(0, count - EDGE_LINES), count))
    )


def footnotes(page: Page, keep: Sequence[int], body: float) -> set[int]:
    """The indices among ``keep`` that are footnotes.

    A footnote opens on a line in small type, in the page's lower half, that
    starts with a marker the page's body text cites -- a raised number, or a
    symbol -- and runs on through the small type below it in its column until
    body text intervenes. Small type opening with no cited marker is a
    quotation, a letter or a poem, and is read; so is a note carried over from
    the page before, which has no marker of its own.
    """
    small = {n for n in keep if page.lines[n].size < SMALL_TYPE * body}
    cited = _cited(page.lines[n].text for n in keep if n not in small)
    found: set[int] = set()
    for n in sorted(small, key=lambda n: page.lines[n].top):
        line = page.lines[n]
        if n in found or line.top < page.height / 2 or _marker(line.text) not in cited:
            continue
        found.add(n)
        for m in sorted(small, key=lambda m: page.lines[m].top):
            other = page.lines[m]
            if other.top > line.top and _same_column(line, other):
                if any(
                    line.top < page.lines[k].top < other.top and _same_column(line, page.lines[k])
                    for k in keep
                    if k not in small
                ):
                    break
                found.add(m)
    return found


def _cited(texts: Iterable[str]) -> set[str]:
    cited: set[str] = set()
    for text in texts:
        cited.update(run.translate(_FROM_SUPERSCRIPT) for run in _SUPERSCRIPT_RUN.findall(text))
        cited.update(symbol for symbol in _NOTE_SYMBOLS if symbol in text)
    return cited


def _marker(text: str) -> str | None:
    found = _NOTE_START.match(text)
    if found is None:
        return None
    if found.group(1):
        return found.group(1).translate(_FROM_SUPERSCRIPT)
    return found.group(2)[0]


def _same_column(line: Line, other: Line) -> bool:
    return other.x0 < line.x1 and line.x0 < other.x1


# --- 5 and 6: reading order and blocks ----------------------------------------------


@dataclass(frozen=True)
class _Placed:
    line: Line
    #: The left edge of the column the line is read in.
    column_left: float
    #: Where reading moved to a new column or page before this line.
    jumped: bool
    #: Whether it crosses the gutter of a two-column page, as a title or a figure's caption does.
    spanning: bool = False


def reading_order(lines_: Sequence[Line]) -> list[_Placed]:
    """The page's lines in reading order, each with its column's left edge."""
    if not lines_:
        return []
    gutter = _gutter(lines_)
    if gutter is None:
        left = min(line.x0 for line in lines_)
        ordered = sorted(lines_, key=lambda line: (line.top, line.x0))
        return [_Placed(line, left, n == 0) for n, line in enumerate(ordered)]
    placed: list[_Placed] = []
    band: list[Line] = []
    for line in sorted(lines_, key=lambda line: (line.top, line.x0)):
        if line.x0 < gutter < line.x1:
            placed.extend(_band(band, gutter))
            band = []
            placed.append(_Placed(line, line.x0, not placed, spanning=True))
        else:
            band.append(line)
    placed.extend(_band(band, gutter))
    return placed


def _band(band: Sequence[Line], gutter: float) -> list[_Placed]:
    placed: list[_Placed] = []
    for side in ([ln for ln in band if ln.x1 <= gutter], [ln for ln in band if ln.x0 >= gutter]):
        if not side:
            continue
        left = min(line.x0 for line in side)
        placed.extend(_Placed(line, left, n == 0) for n, line in enumerate(side))
    return placed


def _gutter(lines_: Sequence[Line]) -> float | None:
    """The x of the strip between two columns, if the page has two."""
    left = min(line.x0 for line in lines_)
    right = max(line.x1 for line in lines_)
    width = right - left
    best: tuple[int, float] | None = None
    for step in range(int(width * GUTTER_FROM), int(width * GUTTER_TO) + 1):
        x = left + step
        crossing = sum(1 for line in lines_ if line.x0 < x < line.x1)
        if best is None or crossing < best[0]:
            best = (crossing, x)
    if best is None or best[0] > GUTTER_CROSSINGS * len(lines_):
        return None
    x = best[1]
    before = sum(1 for line in lines_ if line.x1 <= x)
    after = sum(1 for line in lines_ if line.x0 >= x)
    return x if min(before, after) >= GUTTER_MIN_LINES else None


def blocks(pages: Sequence[Page], cuts: Sequence[Cut] = ()) -> Layout:
    """The document's blocks, furniture and footnotes left out, read across its pages.

    A block always starts where a cut lands: at the first line read on its page
    that is not wholly above it, in its column, or else at the next page's
    first line. So a cut halfway down a page splits that page's text between
    two sections, and every line is in exactly one block.
    """
    body = body_size(pages)
    dropped = furniture(pages, body)
    pending = sorted(range(len(cuts)), key=lambda c: (cuts[c].page, cuts[c].top or 0.0))
    landed: list[int | None] = [None] * len(cuts)
    groups: list[list[Line]] = []
    group_pages: list[int] = []
    read: list[str] = []
    edges: dict[str, tuple[str, set[int]]] = {}
    previous: _Placed | None = None
    for p, page in enumerate(pages):
        keep = [n for n in range(len(page.lines)) if (p, n) not in dropped]
        notes = footnotes(page, keep, body)
        kept = [n for n in keep if n not in notes]
        _note_edges(edges, p, [page.lines[n] for n in kept], body)
        for here in reading_order([page.lines[n] for n in kept]):
            read.append(here.line.text)
            # Every pending cut is asked, not only the first: on two columns a cut
            # higher in the right one must not hold back one lower in the left.
            hit = [c for c in pending if _lands(cuts[c], p, here.line)]
            for c in hit:
                landed[c] = len(groups)
                pending.remove(c)
            if previous is None or hit or _starts_block(previous, here):
                groups.append([])
                group_pages.append(p)
            groups[-1].append(here.line)
            previous = here
    made: list[Block] = []
    made_pages: list[int] = []
    made_sizes: list[float] = []
    #: The block each group starts, or would start had it made one.
    first_block: list[int] = []
    for group, p in zip(groups, group_pages, strict=True):
        first_block.append(len(made))
        if (block := _block(group, body)) is not None:
            made.append(block)
            made_pages.append(p)
            made_sizes.append(group[0].size)
    starts = tuple(
        None if g is None or first_block[g] >= len(made) else first_block[g] for g in landed
    )
    repeated = tuple(text for text, on in edges.values() if len(on) >= FURNITURE_PAGES)
    return Layout(tuple(made), tuple(read), tuple(made_pages), tuple(made_sizes), starts, repeated)


def _lands(cut: Cut, page: int, line: Line) -> bool:
    if cut.page < page:
        return True
    if cut.page > page:
        return False
    below = cut.top is None or (line.top + line.bottom) / 2 >= cut.top - CUT_SLACK
    in_column = cut.left is None or line.x1 > cut.left
    return below and in_column


def furniture_key(text: str) -> str:
    """A line's text with its case, spacing and digits made alike, as repetition compares it."""
    return _DIGITS.sub("#", " ".join(text.lower().split()))


def _note_edges(
    edges: dict[str, tuple[str, set[int]]], p: int, kept: Sequence[Line], body: float
) -> None:
    """Record the page's first and last kept lines that could be a running head or foot.

    A heading, a page number, and a line ending as a sentence does -- the tail
    of a paragraph -- could not.
    """
    for line in {kept[0], kept[-1]} if kept else ():
        if (
            line.size > (1 + SIZE_CHANGE) * body
            or _PAGE_NUMBER.fullmatch(line.text)
            or line.text.rstrip().endswith(_SENTENCE_ENDS)
        ):
            continue
        key = furniture_key(line.text)
        edges.setdefault(key, (line.text, set()))[1].add(p)


def _starts_block(previous: _Placed, here: _Placed) -> bool:
    line, before = here.line, previous.line
    if here.spanning != previous.spanning:
        return True
    if abs(line.size - before.size) > SIZE_CHANGE * max(line.size, before.size):
        return True
    indented = line.x0 - here.column_left > INDENT * line.size
    if here.jumped:
        return indented
    return indented or line.top - before.bottom > PARAGRAPH_GAP * line.size


def _block(group: Sequence[Line], body: float) -> Block | None:
    size = group[0].size
    words = sum(len(line.text.split()) for line in group)
    if (
        body
        and size >= HEADING_FACTOR * body
        and len(group) <= HEADING_MAX_LINES
        and words <= HEADING_MAX_WORDS
    ):
        return Heading(" ".join(line.text for line in group))
    text = "\n".join(line.text for line in group)
    if "".join(text.split()) in SCENE_BREAK_TEXTS:
        return SceneBreak()
    # The cache would read "# ..." back as a heading; the mark is not spoken anyway.
    while text.startswith(HEADING_MARK):
        text = text[len(HEADING_MARK) :].lstrip()
    return Paragraph(text) if text else None
