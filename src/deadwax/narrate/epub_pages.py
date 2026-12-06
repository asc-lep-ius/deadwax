"""A Calibre PDF conversion's page furniture, found among an EPUB's blocks (#119).

Calibre's PDF input leaves the start of every printed page as an empty anchor,
``<a id="p523"></a>``, and reads the page's running head and page number as
paragraphs beside it. These are :mod:`deadwax.narrate.pdf_layout`'s rules 3 and
6, from what the EPUB still carries. A page is the run of blocks from one such
anchor to the next, and its edge is its :data:`EDGE_BLOCKS` first and last.

1. **Page numbers.** A paragraph at a page's edge that is only a number, Arabic
   or Roman, is the page's number when it runs with the pages: its value less
   the anchor's is the same on :data:`FURNITURE_PAGES` or more pages, or it is
   one more than the page number of the page before.
2. **Running heads.** A paragraph at a page's edge, next to its page number,
   ending no sentence, whose text with case, digits and spaces taken out stands
   at the edge of :data:`FURNITURE_PAGES` or more pages: "J O RG E" and "J O R G E", one
   name kerned two ways, are one head. On a page whose number was lost -- not
   there, or read as "6o" -- a paragraph at its edge spaced exactly as one of
   those heads is one too, unless the table of contents opens a section on that
   page, where it is the title. A heading the book repeats that stands next to
   no page number, "Foreword" opening each preface, is read, and so is a
   chapter title -- "Chapter 3", whose digits the comparison takes out --
   wherever it stands.
3. **Page-break splits.** Two paragraphs a page anchor stands between, the
   first ending no sentence and the second opening lowercase, are one paragraph,
   as rule 6 runs a paragraph on across a page.

A book with no such anchors is left as it was, and a heading is never furniture.
The anchors themselves stay, so a table of contents pointing at one still cuts.
"""

from __future__ import annotations

import bisect
import re
from collections.abc import Sequence
from dataclasses import dataclass

from deadwax.narrate.pdf_layout import FURNITURE_PAGES, furniture_key, page_number
from deadwax.narrate.textcache import Block, Paragraph

#: The id Calibre gives the empty anchor opening each printed page.
PAGE_ANCHOR = re.compile(r"p(\d+)")
#: How many blocks at each end of a page may be its running head or page number.
EDGE_BLOCKS = 2
#: A paragraph ending in one of these, a closing quote or bracket allowed after it, ends a sentence.
_SENTENCE_ENDS = tuple(".!?…:;")
_CLOSERS = ")]}\"'”’“»«›‹"
_DIGITS_AND_SPACES = re.compile(r"[\d\s]+")

Pieces = Sequence[tuple[int, Block]]
Place = tuple[int, int]


@dataclass(frozen=True)
class SpineFile:
    """What one spine file's walk found: its blocks at their positions, and its pages."""

    pieces: Pieces
    #: Calibre's page anchors, as (position, the number in the id).
    anchors: Sequence[tuple[int, int]]
    #: The positions a table of contents entry cuts the file at.
    openings: frozenset[int] = frozenset()
    #: The positions of chapter titles, "Chapter 3" and the like: never a running head.
    titles: frozenset[int] = frozenset()


@dataclass(frozen=True)
class Found:
    """For one spine file: the positions of its furniture, and of each paragraph run on."""

    dropped: frozenset[int] = frozenset()
    joins: frozenset[int] = frozenset()
    #: The text of the paragraphs dropped, which the independent pass still reads.
    texts: tuple[str, ...] = ()


@dataclass(frozen=True)
class _Page:
    document: int
    #: The number its anchor carries.
    number: int
    blocks: tuple[tuple[int, Block], ...]
    #: Whether a table of contents entry opens a section on it.
    opens: bool
    #: The positions of its chapter titles.
    titles: frozenset[int] = frozenset()

    def edges(self) -> list[int]:
        count = len(self.blocks)
        return sorted(
            set(range(min(EDGE_BLOCKS, count))) | set(range(max(0, count - EDGE_BLOCKS), count))
        )

    def paragraph(self, n: int) -> str | None:
        block = self.blocks[n][1]
        return block.text if isinstance(block, Paragraph) else None

    def head(self, n: int) -> str | None:
        """Its ``n``-th block's text where that could be a running head: a paragraph, no title.

        A lone Roman numeral is a title to the ladder and a page number here, so
        only the heads leave the titles out.
        """
        return None if self.blocks[n][0] in self.titles else self.paragraph(n)


def find(files: Sequence[SpineFile]) -> list[Found]:
    """The furniture and page-break splits of each spine file, in spine order."""
    pages = [page for d, each in enumerate(files) for page in _pages(d, each)]
    numbers = _page_numbers(pages)
    furniture = numbers | _running_heads(pages, numbers)
    dropped: list[set[int]] = [set() for _ in files]
    for p, n in furniture:
        dropped[pages[p].document].add(pages[p].blocks[n][0])
    return [_found(each, gone) for each, gone in zip(files, dropped, strict=True)]


def run_on(blocks: list[Block], block: Block) -> bool:
    """Carry ``block`` on as the end of the paragraph before it, where there is one.

    Joined at a line break, so the normaliser's hyphen rule mends a word the page cut.
    """
    if not blocks or not isinstance(blocks[-1], Paragraph) or not isinstance(block, Paragraph):
        return False
    blocks[-1] = Paragraph(f"{blocks[-1].text}\n{block.text}")
    return True


def ends_sentence(text: str) -> bool:
    return text.rstrip().rstrip(_CLOSERS).endswith(_SENTENCE_ENDS)


def _pages(document: int, spine_file: SpineFile) -> list[_Page]:
    starts = sorted(spine_file.anchors)
    found: list[_Page] = []
    for k, (begin, number) in enumerate(starts):
        end = starts[k + 1][0] if k + 1 < len(starts) else None
        blocks = tuple(
            piece
            for piece in spine_file.pieces
            if begin <= piece[0] and (end is None or piece[0] < end)
        )
        if not blocks:
            continue
        # The section a cut opens starts at the first block after it.
        before = max((at for at, _ in spine_file.pieces if at < blocks[0][0]), default=-1)
        opens = any(before < at <= blocks[0][0] for at in spine_file.openings)
        found.append(_Page(document, number, blocks, opens, spine_file.titles))
    return found


def _page_numbers(pages: Sequence[_Page]) -> set[Place]:
    """Each page number, as (page, block) indices: by its offset from the anchors, or rising."""
    candidates: list[tuple[int, int, bool, int]] = []
    for p, page in enumerate(pages):
        for n in page.edges():
            text = page.paragraph(n)
            found = None if text is None else page_number(text)
            if found is not None:
                candidates.append((p, n, *found))
    runs: dict[tuple[bool, int], set[int]] = {}
    for p, _, arabic, value in candidates:
        runs.setdefault((arabic, value - pages[p].number), set()).add(p)
    numbered: dict[int, tuple[bool, int]] = {}
    found_at: set[Place] = set()
    for p, n, arabic, value in candidates:
        by_anchor = len(runs[(arabic, value - pages[p].number)]) >= FURNITURE_PAGES
        rising = numbered.get(p - 1) == (arabic, value - 1)
        if by_anchor or rising:
            numbered[p] = (arabic, value)
            found_at.add((p, n))
    return found_at


def _running_heads(pages: Sequence[_Page], numbers: set[Place]) -> set[Place]:
    """Each paragraph next to a page number, or first at a page's anchor, that recurs as a head.

    Recurrence is counted over every page's edge, so a short story's head on two
    pages counts its title on the page it opens: the title is read, the heads are not.
    """
    on: dict[str, set[int]] = {}
    for p, page in enumerate(pages):
        for n in page.edges():
            text = page.head(n)
            key = None if text is None or (p, n) in numbers else _head_key(text)
            if key is not None:
                on.setdefault(key, set()).add(p)
    beside = {(p, m) for p, n in numbers for m in (n - 1, n + 1) if m in pages[p].edges()}
    beside |= {(p, 0) for p, page in enumerate(pages) if not page.opens}
    heads: dict[Place, str] = {}
    for p, n in beside - numbers:
        text = pages[p].head(n)
        key = None if text is None else _head_key(text)
        if text is not None and key is not None and len(on[key]) >= FURNITURE_PAGES:
            heads[(p, n)] = text
    # A page whose number was read as "6o" or "so": its head stands second, spaced as the others.
    spaced = {furniture_key(text) for text in heads.values()}
    numbered = {p for p, _ in numbers}
    for p, page in enumerate(pages):
        if p in numbered or page.opens:
            continue
        for n in page.edges():
            text = page.head(n)
            if text is not None and furniture_key(text) in spaced:
                heads[(p, n)] = text
    return set(heads)


def _head_key(text: str) -> str | None:
    """What a running head is compared by: case, digits and spaces taken out; None for a sentence.

    A key with no letter left -- "12.1", a page number misread -- is no head.
    """
    key = _DIGITS_AND_SPACES.sub("", text.lower())
    if ends_sentence(text) or not any(ch.isalpha() for ch in key):
        return None
    return key


def _found(spine_file: SpineFile, dropped: set[int]) -> Found:
    """The file's furniture, and the paragraphs that carry on the one before across a page."""
    breaks = sorted(position for position, _ in spine_file.anchors)
    kept = [piece for piece in spine_file.pieces if piece[0] not in dropped]
    joins: set[int] = set()
    for (before_at, before), (at, block) in zip(kept, kept[1:], strict=False):
        across = bisect.bisect_right(breaks, at) > bisect.bisect_right(breaks, before_at)
        if (
            across
            and isinstance(before, Paragraph)
            and isinstance(block, Paragraph)
            and not ends_sentence(before.text)
            and block.text[:1].islower()
        ):
            joins.add(at)
    texts = tuple(
        block.text
        for position, block in spine_file.pieces
        if position in dropped and isinstance(block, Paragraph)
    )
    return Found(frozenset(dropped), frozenset(joins), texts)
