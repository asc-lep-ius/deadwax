"""Part planning (#66 step 2, sliced as #82): where each part of a book begins and ends."""

from __future__ import annotations

import pytest

from deadwax.narrate.manifest import Book, Section, Source, SpanEnd, Versions, Voice
from deadwax.narrate.parts import (
    LONG_SECTION_SECONDS,
    RESUMABLE_SECONDS,
    WORDS_PER_MINUTE,
    PlanError,
    PlannedPart,
    plan,
)
from deadwax.narrate.textcache import Block, Heading, Paragraph, SceneBreak

BOOK_ID = "ab" * 32
#: A paragraph Kokoro speaks in one minute.
MINUTE_WORDS = int(WORDS_PER_MINUTE["kokoro"])


def minute_paragraph(section: int, index: int) -> Paragraph:
    words = [f"s{section}p{index}w{n}" for n in range(MINUTE_WORDS)]
    return Paragraph(" ".join(words) + ".")


def section_text(n: int, minutes: int) -> tuple[Block, ...]:
    return (Heading(f"Chapter {n}"), *(minute_paragraph(n, i) for i in range(minutes)))


Texts = dict[int, tuple[Block, ...]]


def book_of(minutes: list[int], *, excluded: tuple[int, ...] = ()) -> tuple[Book, Texts]:
    texts = {n: section_text(n, length) for n, length in enumerate(minutes, 1)}
    sections = tuple(
        Section(
            n=n,
            title=f"Chapter {n}",
            words=0,
            language="en",
            include=n not in excluded,
            include_reason="default",
            text_sha256="0" * 64,
            preview="",
            unknown_word_rate=0.0,
        )
        for n in texts
    )
    book = Book(
        id=BOOK_ID,
        kind="text",
        received_at="2026-11-18T21:00:00+01:00",
        source=Source(name="book.epub", format="epub", bytes=1, kept_as=f"{BOOK_ID}.epub"),
        title="A Book",
        author="An Author",
        language="en",
        state="extracted",
        held_reason=None,
        held_on=None,
        versions=Versions(extractor="epub-3", normaliser="passthrough-0", engine="1.12.40"),
        voice=Voice(engine="kokoro", voice="af_bella", speed=1.0),
        sections=sections,
    )
    return book, {n: blocks for n, blocks in texts.items() if n not in excluded}


def covered(parts: tuple[PlannedPart, ...]) -> list[tuple[int, int]]:
    return [
        (piece.section, index)
        for part in parts
        for piece in part.pieces
        for index in range(piece.start, piece.end)
    ]


def test_part_1_spans_short_sections() -> None:
    book, texts = book_of([2, 2, 30])

    parts = plan(book, texts)

    first, second = parts[0], parts[1]
    assert [piece.section for piece in first.pieces] == [1, 2, 3]
    assert 4.5 * 60 <= first.seconds <= 6 * 60
    assert first.span.first == SpanEnd(1)
    assert first.span.last.section == 3 and first.span.last.paragraph is not None
    assert second.span.first == first.span.last


def test_later_parts_are_long_enough_to_resume() -> None:
    book, texts = book_of([2, 3, 25, 70])

    parts = plan(book, texts)

    assert len(parts) >= 3
    for part in parts[1:-1]:
        assert part.seconds >= RESUMABLE_SECONDS
    # No part splits a sentence: every block is read once, in order, and each
    # cut falls after a whole paragraph.
    assert covered(parts) == [(n, i) for n, blocks in texts.items() for i in range(len(blocks))]
    for part in parts:
        last = part.pieces[-1]
        assert isinstance(texts[last.section][last.end - 1], Paragraph)


def test_a_long_section_is_split_into_pieces_of_ten_to_forty_five_minutes() -> None:
    book, texts = book_of([5, 100])

    parts = plan(book, texts)

    split = parts[1:]
    assert [part.title for part in split] == [
        "Chapter 2 (part 1)",
        "Chapter 2 (part 2)",
        "Chapter 2 (part 3)",
    ]
    for part in split:
        assert RESUMABLE_SECONDS <= part.seconds <= LONG_SECTION_SECONDS + 60


def test_short_sections_merge_forward_and_the_last_part_may_be_short() -> None:
    book, texts = book_of([5, 4, 4, 4, 3])

    parts = plan(book, texts)

    assert [[piece.section for piece in part.pieces] for part in parts] == [[1], [2, 3, 4], [5]]
    assert parts[1].title == "Chapter 2"
    assert parts[-1].seconds < RESUMABLE_SECONDS


def test_a_part_cut_inside_a_section_is_titled_with_its_piece() -> None:
    book, texts = book_of([2, 2, 30])

    parts = plan(book, texts)

    assert parts[0].title == "Chapter 1"
    assert parts[1].title == "Chapter 3 (part 2)"


def test_excluded_sections_are_in_no_part() -> None:
    book, texts = book_of([2, 2, 30], excluded=(2,))

    parts = plan(book, texts)

    assert 2 not in {piece.section for part in parts for piece in part.pieces}


def test_a_scene_break_is_never_where_part_1_ends() -> None:
    book, texts = book_of([4, 20])
    texts[2] = (texts[2][0], SceneBreak(), *texts[2][1:])

    parts = plan(book, texts)

    end = parts[0].pieces[-1]
    assert isinstance(texts[end.section][end.end - 1], Paragraph)


def test_a_book_with_nothing_to_read_is_refused() -> None:
    book, _ = book_of([2])

    with pytest.raises(PlanError, match="no included section"):
        plan(book, {})
