"""Cut a PDF's blocks into sections (#96, from #68's step 5).

Pure and standard library only: it takes the blocks
:func:`deadwax.narrate.pdf_layout.blocks` made, each with its page and its
size, and says where each section starts.

1. **The outline.** Each bookmark of the outline's first level -- or the
   level below, where the first has fewer than three -- starts a section at
   the block its destination lands on, so a chapter that opens halfway down a
   page takes that page's lower half and leaves the upper half to the chapter
   before. The text before the first bookmark is a section of its own.
2. **Headings, where there is no outline** or it lands fewer than
   :data:`MIN_CUTS` times. A heading is a short block set well above the body
   (``pdf_layout.HEADING_FACTOR``), or a block whose whole text is a chapter
   title, by EPUB's regex. The largest size that cuts at least
   :data:`MIN_CUTS` times is the chapter level, so a book's subheads never cut
   it into pages; a run of headings with nothing between them -- "Chapter 1",
   then its name -- cuts once, titled by the first.
3. **Else one section**, with :data:`ONE_SECTION_WARNING`.

Sections are slices of one list of blocks, so they tile the text: nothing
is read twice and nothing falls between two sections.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from deadwax.narrate.epub import CHAPTER_TITLE, MIN_CUTS
from deadwax.narrate.textcache import Heading, Paragraph, SceneBreak

if TYPE_CHECKING:
    from collections.abc import Sequence

    from deadwax.narrate.textcache import Block

ONE_SECTION_WARNING = "one section: no chapters were found"


@dataclass(frozen=True)
class Placed:
    """A block as the layout made it: on which page it starts, in what size."""

    block: Block
    page: int
    size: float


@dataclass(frozen=True)
class Draft:
    """A section before the skips: its title, its blocks, and where it starts."""

    title: str | None
    blocks: tuple[Block, ...]
    #: The page index its first block stands on.
    page: int
    warnings: tuple[str, ...] = ()


def sections(placed: Sequence[Placed], outline: Sequence[tuple[str, int | None]]) -> list[Draft]:
    """The document's sections, from its outline, else its headings, else one."""
    if not placed:
        return []
    cuts = _from_outline(outline) or _from_headings(placed)
    if not cuts:
        blocks = tuple(each.block for each in placed)
        return [Draft(None, blocks, placed[0].page, (ONE_SECTION_WARNING,))]
    if cuts[0][0] > 0:
        cuts.insert(0, (0, None))
    ends = [at for at, _ in cuts[1:]] + [len(placed)]
    return [
        Draft(title, tuple(each.block for each in placed[at:end]), placed[at].page)
        for (at, title), end in zip(cuts, ends, strict=True)
    ]


def _from_outline(outline: Sequence[tuple[str, int | None]]) -> list[tuple[int, str | None]]:
    """Where the outline's entries start; at one block, the last named, as EPUB has it."""
    starts: dict[int, str | None] = {}
    for title, at in outline:
        if at is not None:
            starts[at] = title or None
    if len(starts) < MIN_CUTS:
        return []
    return sorted(starts.items())


def _from_headings(placed: Sequence[Placed]) -> list[tuple[int, str | None]]:
    """Cuts at the largest heading size that makes at least :data:`MIN_CUTS` of them."""
    sizes = sorted({each.size for each in placed if isinstance(each.block, Heading)}, reverse=True)
    for size in [*sizes, None]:
        cuts = _cuts_at(placed, size)
        if len(cuts) >= MIN_CUTS:
            return cuts
    return []


def _cuts_at(placed: Sequence[Placed], size: float | None) -> list[tuple[int, str | None]]:
    cuts: list[tuple[int, str | None]] = []
    previous: int | None = None
    for n, each in enumerate(placed):
        title = _heading(each, size)
        if title is None:
            continue
        if previous is None or previous != n - 1:
            cuts.append((n, title))
        previous = n
    return cuts


def _heading(each: Placed, size: float | None) -> str | None:
    """The block's text if it cuts the book at this size, else None."""
    block = each.block
    if isinstance(block, SceneBreak):
        return None
    if isinstance(block, Paragraph) and "\n" in block.text:
        return None
    if CHAPTER_TITLE.fullmatch(block.text.strip()):
        return block.text
    if isinstance(block, Heading) and size is not None and each.size >= size:
        return block.text
    return None
