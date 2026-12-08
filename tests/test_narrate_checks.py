"""The checks an extraction passes before narration (#85, slice 2 of #64)."""

from __future__ import annotations

import time

import pytest

from deadwax.narrate import checks
from deadwax.narrate.manifest import HeldOn
from deadwax.narrate.protocols import ExtractedSection
from deadwax.narrate.textcache import Heading, Paragraph, SceneBreak

PROSE = "the quiet harbour lay under a grey sky while gulls circled overhead"


def section(
    words: int, title: str | None = None, *, filler: str = PROSE, include: bool = True
) -> ExtractedSection:
    tokens = filler.split()
    text = " ".join(tokens[n % len(tokens)] for n in range(words))
    return ExtractedSection(
        title=title,
        blocks=(Paragraph(text),),
        language="und",
        include=include,
        include_reason="default" if include else "linear=no",
    )


# --- coverage and duplicates -------------------------------------------------


def test_coverage_is_by_characters() -> None:
    reference = "a " * 10 + "elephantine"
    assert checks.coverage(["a " * 10], reference) == pytest.approx(10 / 21)


def test_what_is_read_is_held_on_repeats_then_ocr_then_no_text() -> None:
    """#120: the holds an owner's edited text is measured again for, in the extractors' order."""
    prose = section(200, filler="the quiet harbour lay under a grey sky")
    garbled = section(200, filler="\ufffd\ufffd qx zz \ufffd")
    excluded = section(200, include=False)

    assert checks.read_hold([prose, prose], "en", ocrd=False) == (
        "50.0% of paragraphs are duplicates (allowed 2.0%)",
        checks.DUPLICATES_HOLD,
    )
    ocr = checks.read_hold([garbled], "en", ocrd=True)
    assert ocr is not None
    assert ocr[1] == checks.OCR_QUALITY_HOLD
    assert checks.read_hold([garbled], "en", ocrd=False) is None
    assert checks.read_hold([excluded], "en", ocrd=False) == (
        checks.NO_TEXT_REASON,
        checks.NO_TEXT_HOLD,
    )
    assert checks.read_hold([prose], "en", ocrd=True) is None


def test_text_read_twice_never_makes_up_for_text_lost() -> None:
    assert checks.coverage(["one one one one"], "one two") == pytest.approx(3 / 6)


def test_unspoken_tokens_do_not_count() -> None:
    assert checks.coverage(["The storm."], "The storm. * * * ⁂") == 1.0


def test_lost_text_holds_with_the_figure() -> None:
    held = checks.text_hold(["alpha beta"], "alpha beta gamma delta")

    assert held == (
        "coverage 47.4% of the text against the independent pass (needs 98.0%)",
        checks.COVERAGE_HOLD,
    )


def test_doubled_paragraphs_hold_with_the_figure() -> None:
    paragraphs = [f"Paragraph {n} is unique." for n in range(1, 48)]
    doubled = [*paragraphs, *paragraphs[:3]]

    held = checks.text_hold(doubled, " ".join(paragraphs))

    assert held == ("6.0% of paragraphs are duplicates (allowed 2.0%)", checks.DUPLICATES_HOLD)


def test_doubling_is_counted_only_in_what_is_read() -> None:
    paragraphs = [f"Paragraph {n} is unique." for n in range(1, 48)]
    titles_twice = [*paragraphs, *paragraphs[:3]]

    held = checks.text_hold(titles_twice, " ".join(titles_twice), paragraphs)

    assert held is None


def test_a_book_of_labelled_dialogue_is_not_held_on_duplicates() -> None:
    speeches = [f"Speech {n} says something of its own here." for n in range(1, 41)]
    labels = ["E:", "I:", "MAN:", "Beach bum:"]
    dialogue = [text for n, speech in enumerate(speeches) for text in (labels[n % 4], speech)]
    repeated_labels = len(speeches) - len(labels)
    assert repeated_labels / len(dialogue) > checks.MAX_DUPLICATE_SHARE

    held = checks.text_hold(dialogue, " ".join(dialogue))

    assert held is None


def test_labels_leave_both_the_repeats_and_the_total() -> None:
    paragraphs = [
        "E:",
        "the first speech is here",
        "E:",
        "the first speech is here",
        "MAN:",
        "a second speech is here",
    ]

    assert checks.duplicate_share(paragraphs) == pytest.approx(1 / 3)


@pytest.mark.parametrize(
    "label", ["HAMLET.", "No!", "Why not?", "And then…", "(Voice):", "H & B:", "“Yes.”", "(Exit.)"]
)
def test_a_short_paragraph_ending_in_a_mark_is_a_label(label: str) -> None:
    assert checks.duplicate_share([label, "a speech of its own", label, "another speech"]) == 0.0


def test_a_running_head_in_plain_spacing_is_still_held() -> None:
    paragraphs = [f"Paragraph {n} is unique." for n in range(1, 48)]
    with_heads = [*paragraphs, *["JORGE LUIS BORGES"] * 4]

    held = checks.text_hold(with_heads, " ".join(with_heads))

    assert held is not None
    assert held[1] == checks.DUPLICATES_HOLD


@pytest.mark.parametrize(
    "repeat", ["Four words then colon:", "The Third Dream"], ids=["four-words", "no-mark"]
)
def test_a_paragraph_past_the_label_rule_still_counts(repeat: str) -> None:
    paragraphs = [repeat, "a speech of its own", repeat, "another speech"]

    assert checks.duplicate_share(paragraphs) == pytest.approx(1 / 4)


def test_whole_text_holds_nothing() -> None:
    paragraphs = [f"Paragraph {n} is unique." for n in range(1, 10)]
    assert checks.text_hold(paragraphs, " ".join(paragraphs)) is None


# --- the book ----------------------------------------------------------------


def test_a_book_with_no_text_is_held() -> None:
    _, held = checks.review([section(0), section(300, include=False)])

    assert held == (checks.NO_TEXT_REASON, HeldOn(kind="check", value="no-text"))


def test_one_section_holding_most_of_a_long_book_is_held() -> None:
    _, held = checks.review([section(25_000), section(3_000), section(3_000)])

    assert held is not None
    assert held[1] == checks.ONE_SECTION_HOLD
    assert held[0].startswith("one section holds 80.6% of a 31000-word book")


def test_one_large_section_of_a_short_book_is_not_held() -> None:
    _, held = checks.review([section(20_000), section(3_000)])

    assert held is None


# --- sections ----------------------------------------------------------------


def test_a_numeric_heavy_section_is_excluded_with_a_reason() -> None:
    table = section(400, "Tables", filler="1914 32,000 losses 12.5 1918 rate 7 8 9 10")

    (reviewed,), _ = checks.review([table])

    assert not reviewed.include
    assert reviewed.include_reason == "numeric-heavy: 80.0% of its words are numbers"


def test_an_excluded_section_is_left_alone() -> None:
    notes = section(10, include=False)

    (reviewed,), _ = checks.review([notes])

    assert reviewed == notes


def test_short_and_long_sections_are_warned() -> None:
    reviewed, _ = checks.review([section(40), *(section(400) for _ in range(4)), section(3_000)])

    assert reviewed[0].warnings == ("short: 40 words",)
    assert reviewed[1].warnings == ()
    assert reviewed[-1].warnings == ("long: 3000 words, over 5x the median 400",)


def test_garbage_characters_are_warned() -> None:
    text = "the � quiet harbour ﬁ lay " * 60
    garbled = ExtractedSection(
        title=None,
        blocks=(Heading("One"), Paragraph(text.strip()), SceneBreak()),
        language="und",
        include=True,
        include_reason="default",
    )

    (reviewed,), _ = checks.review([garbled])

    assert any(warning.startswith("garbage characters: 120 in") for warning in reviewed.warnings)


def test_chapter_numbers_out_of_order_are_warned() -> None:
    titles = ["Chapter 1", "Chapter 2", "Chapter 4", "Chapter 3", "Chapter V", "Epilogue"]

    reviewed, _ = checks.review([section(400, title) for title in titles])

    late = [s.title for s in reviewed if "chapter number out of order in the titles" in s.warnings]
    assert late == ["Chapter 3"]


def test_chapter_numbers_restart_in_each_part() -> None:
    titles = ["Part 1", "Chapter 1", "Chapter 2", "Part II", "Chapter 1", "Chapter 2"]

    reviewed, _ = checks.review([section(400, title) for title in titles])

    assert all(s.warnings == () for s in reviewed)


def test_a_divider_section_is_not_numeric_heavy() -> None:
    divider = ExtractedSection(
        title="Part 1",
        blocks=(Heading("Part 1"),),
        language="und",
        include=True,
        include_reason="default",
    )

    (reviewed,), _ = checks.review([divider])

    assert reviewed.include


def test_a_crafted_numeric_token_is_classified_quickly() -> None:
    crafted = section(1, filler="1" + "." * 100_000 + "a")

    started = time.perf_counter()
    (reviewed,), _ = checks.review([crafted])

    assert time.perf_counter() - started < 1.0
    assert reviewed.include


@pytest.mark.parametrize("token", ["1914", "32,000", "12.5", "(1)", "5%", "1914–1918"])
def test_numbers_are_numeric(token: str) -> None:
    (reviewed,), _ = checks.review([section(10, filler=token)])

    assert not reviewed.include


def test_words_of_roman_numeral_letters_are_not_chapter_numbers() -> None:
    titles = ["Chapter 1", "Mild Weather", "Civil Matters", "I Remember", "Did It"]

    reviewed, _ = checks.review([section(400, title) for title in titles])

    assert all(s.warnings == () for s in reviewed)


def test_a_bare_numbered_title_out_of_order_is_warned() -> None:
    titles = ["I. Dawn", "II: Noon", "IV", "III. Night"]

    reviewed, _ = checks.review([section(400, title) for title in titles])

    late = [s.title for s in reviewed if s.warnings]
    assert late == ["III. Night"]
