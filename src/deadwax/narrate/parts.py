"""Where a book's parts begin and end, planned from word counts before a word is spoken.

#66's step 2. **Part 1** runs from the first included section for about five
minutes, ending on a paragraph, so a book just shared is playing within
minutes. **Every later part** is at least ten minutes, because Tempus resumes
only tracks over ten minutes: short sections merge forward, and a section over
about 45 minutes is split at paragraphs into pieces of 10 to 45. The last part
may be short.

A part's :class:`~deadwax.narrate.manifest.Span` names its ends by section and,
where it cuts one, by **block offset** into that section's text: ``first`` is
the first block it reads, ``last`` the block it stops before -- ``None`` at
either end meaning the section's own start or end. The end is exclusive so that
part 2 starts exactly where part 1 ended: ``part2.span.first == part1.span.last``
whenever part 1 cuts a section.

Every cut falls after a paragraph, never inside one, so no part splits a
sentence. #66 lets part 1 end on a sentence when a paragraph runs past seven
minutes, but a span holds no sentence offset in schema 1, so part 1 runs to the
end of that paragraph instead.

Lengths are estimates, from words at the engine's measured rate; the real
seconds are recorded once a part is spoken.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import TYPE_CHECKING

from deadwax.narrate.manifest import Span, SpanEnd
from deadwax.narrate.textcache import Heading, Paragraph

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from deadwax.narrate.manifest import Book
    from deadwax.narrate.textcache import Block

#: Spoken words per minute at speed 1.0, over :mod:`deadwax.narrate.check`'s
#: paragraphs on the reference box (GTX 1070), 2026-11-18 (#63) -- what part lengths are planned
#: and a section's duration checked against. The spike of 2026-11-13 heard 216
#: and 128 on other prose.
WORDS_PER_MINUTE = {"kokoro": 227.0, "supertonic": 147.0}

FIRST_PART_SECONDS = 5 * 60
#: Tempus resumes only a track longer than this.
RESUMABLE_SECONDS = 10 * 60
LONG_SECTION_SECONDS = 45 * 60


class PlanError(Exception):
    """A book whose parts cannot be planned, naming why."""


@dataclass(frozen=True)
class Piece:
    """Blocks ``start`` up to, not including, ``end`` of one section, its ``ordinal``-th piece."""

    section: int
    start: int
    end: int
    seconds: float
    ordinal: int = 1


@dataclass(frozen=True)
class PlannedPart:
    """A part before it is spoken: what it reads, and its estimated length."""

    n: int
    title: str | None
    span: Span
    pieces: tuple[Piece, ...]

    @property
    def seconds(self) -> float:
        return sum(piece.seconds for piece in self.pieces)


def block_words(block: Block) -> int:
    """Words spoken for one block: a scene break says nothing."""
    if isinstance(block, Heading | Paragraph):
        return len(block.text.split())
    return 0


def seconds_per_word(book: Book) -> float:
    """The estimate's rate for this book's recorded voice."""
    if book.voice is None:
        raise PlanError(f"book {book.id} has no voice, so its parts cannot be planned")
    rate = WORDS_PER_MINUTE.get(book.voice.engine)
    if rate is None:
        raise PlanError(f"no measured speaking rate for engine {book.voice.engine!r}")
    return 60.0 / (rate * book.voice.speed)


def plan(book: Book, texts: Mapping[int, Sequence[Block]]) -> tuple[PlannedPart, ...]:
    """The book's parts, in order, from its included sections' text."""
    per_word = seconds_per_word(book)
    included = [s for s in book.sections if s.include and texts.get(s.n)]
    if not included:
        raise PlanError(f"book {book.id} has no included section with text to read")
    planner = _Planner(
        {s.n: tuple(texts[s.n]) for s in included},
        {s.n: [block_words(block) * per_word for block in texts[s.n]] for s in included},
    )
    first, rest = planner.first_part([s.n for s in included])
    groups = [first, *_merge_forward(rest)]
    counts: dict[int, int] = {}
    for piece in (piece for group in groups for piece in group):
        counts[piece.section] = max(counts.get(piece.section, 0), piece.ordinal)
    titles = {s.n: s.title for s in included}
    return tuple(
        _planned(n, group, titles[group[0].section], counts, planner)
        for n, group in enumerate(groups, 1)
    )


@dataclass(frozen=True)
class _Planner:
    blocks: Mapping[int, tuple[Block, ...]]
    times: Mapping[int, list[float]]

    def piece(self, section: int, start: int, end: int, ordinal: int = 1) -> Piece:
        return Piece(section, start, end, sum(self.times[section][start:end]), ordinal)

    def length(self, section: int) -> int:
        return len(self.blocks[section])

    def cut_after(self, section: int, start: int, budget: float) -> int:
        """The offset past the paragraph that uses up ``budget`` from ``start``, else the end."""
        elapsed = 0.0
        for index in range(start, self.length(section)):
            elapsed += self.times[section][index]
            if elapsed >= budget and isinstance(self.blocks[section][index], Paragraph):
                return index + 1
        return self.length(section)

    def first_part(self, sections: Sequence[int]) -> tuple[list[Piece], list[Piece]]:
        """Part 1's pieces, and every piece after it, the long sections already split."""
        first: list[Piece] = []
        elapsed = 0.0
        for index, section in enumerate(sections):
            end = self.cut_after(section, 0, FIRST_PART_SECONDS - elapsed)
            first.append(self.piece(section, 0, end))
            elapsed += first[-1].seconds
            if end < self.length(section):
                return first, [*self.split(section, end, 2), *self.rest(sections[index + 1 :])]
            if elapsed >= FIRST_PART_SECONDS:
                return first, self.rest(sections[index + 1 :])
        return first, []

    def rest(self, sections: Sequence[int]) -> list[Piece]:
        return [piece for section in sections for piece in self.split(section, 0, 1)]

    def split(self, section: int, start: int, ordinal: int) -> list[Piece]:
        """The rest of a section from ``start``, cut at paragraphs if it runs past 45 minutes."""
        whole = self.piece(section, start, self.length(section), ordinal)
        if whole.seconds <= LONG_SECTION_SECONDS:
            return [whole]
        count = math.ceil(whole.seconds / LONG_SECTION_SECONDS)
        pieces: list[Piece] = []
        while len(pieces) < count - 1 and start < self.length(section):
            end = self.cut_after(section, start, whole.seconds / count)
            pieces.append(self.piece(section, start, end, ordinal + len(pieces)))
            start = end
        if start < self.length(section):
            pieces.append(self.piece(section, start, self.length(section), ordinal + len(pieces)))
        return pieces


def _merge_forward(pieces: Sequence[Piece]) -> list[list[Piece]]:
    """Pieces gathered in order until each group reaches ten minutes; the last may be short."""
    groups: list[list[Piece]] = []
    current: list[Piece] = []
    for piece in pieces:
        current.append(piece)
        if sum(each.seconds for each in current) >= RESUMABLE_SECONDS:
            groups.append(current)
            current = []
    if current:
        groups.append(current)
    return groups


def _planned(
    n: int,
    pieces: Sequence[Piece],
    title: str | None,
    counts: Mapping[int, int],
    planner: _Planner,
) -> PlannedPart:
    head, tail = pieces[0], pieces[-1]
    first = SpanEnd(head.section, head.start or None)
    last = SpanEnd(tail.section, None if tail.end == planner.length(tail.section) else tail.end)
    if title is not None and counts[head.section] > 1:
        title = f"{title} (part {head.ordinal})"
    return PlannedPart(n=n, title=title, span=Span(first, last), pieces=tuple(pieces))
