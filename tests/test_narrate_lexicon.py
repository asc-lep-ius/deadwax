"""The unknown-word rate against Kokoro's lexicon, and rule 2's lexicon test (#65, sliced as #89).

``fixtures/kokoro-lexicon-trimmed.txt`` is a few lines in the shape of the
pinned model's ``lexicon-us-en.txt``: a word, then its phonemes.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, replace
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, cast

import pytest
from test_narrate_manifest import full_book
from test_narrate_skips import golden

from deadwax.narrate import checks, lexicon, manifest, speech
from deadwax.narrate.extract import ExtractError, Normalised, lexicon_for
from deadwax.narrate.lexicon import Lexicon
from deadwax.narrate.manifest import Versions
from deadwax.narrate.paths import TTS_CACHE_DIR, BookPaths
from deadwax.narrate.protocols import ExtractedSection, Extraction
from deadwax.narrate.textcache import Heading, Paragraph, SceneBreak

if TYPE_CHECKING:
    from deadwax.narrate.commits import BookStore

FIXTURE = Path(__file__).parent / "fixtures" / "kokoro-lexicon-trimmed.txt"
KNOWN = [
    "the",
    "night",
    "came",
    "and",
    "the",
    "lamp",
    "light",
    "shone",
    "on",
    "the",
    "quiet",
    "room",
]
UNKNOWN = "Zarathrax"


@pytest.fixture
def kokoro() -> Lexicon:
    return Lexicon.parse(FIXTURE.read_bytes())


def prose(words: int, unknown: int) -> str:
    """``words`` words, ``unknown`` of them a name the lexicon lacks."""
    known = [KNOWN[n % len(KNOWN)] for n in range(words - unknown)]
    return " ".join([*known, *[UNKNOWN] * unknown]) + "."


def section(text: str, language: str = "en", *, include: bool = True) -> ExtractedSection:
    return ExtractedSection(
        title="Chapter One",
        blocks=(Heading("Chapter One"), Paragraph(text)),
        language=language,
        include=include,
        include_reason="included" if include else "epub:type=toc",
    )


@dataclass
class OneBook:
    """An extractor that finds the sections it was given."""

    sections: tuple[ExtractedSection, ...]

    def extract(self, source: Path) -> Extraction:
        return Extraction(
            title="The Quiet Book",
            author=None,
            language=self.sections[0].language,
            versions=Versions(extractor="fake-1", normaliser="raw", engine=None),
            sections=self.sections,
        )


def normalised(lexicon_: Lexicon | None, *sections: ExtractedSection) -> Extraction:
    return Normalised(OneBook(sections), lexicon_).extract(Path("book.epub"))


# --- Scenario: No lexicon fetched -------------------------------------------


def test_without_the_lexicon_an_english_section_has_no_rate_and_a_warning() -> None:
    found = normalised(None, section(prose(200, 14))).sections[0]

    assert found.unknown_word_rate is None
    assert lexicon.NOT_MEASURED in found.warnings
    assert found.include
    # Normalisation still ran.
    assert found.blocks[0] == Heading("Chapter One.")


def test_without_the_lexicon_a_line_end_hyphen_needs_a_lowercase_next_line() -> None:
    blocks = (Paragraph("formula-\ntion of the BIRTH-\nDAY"),)

    assert speech.normalise(blocks, "en") == (Paragraph("formulation of the BIRTH-DAY"),)


def test_a_missing_model_is_no_lexicon(tmp_path: Path) -> None:
    assert lexicon.find(tmp_path / TTS_CACHE_DIR) is None


def test_the_checkout_lexicon_is_read_from_the_fetched_model(tmp_path: Path) -> None:
    store = cast("BookStore", SimpleNamespace(repository=SimpleNamespace(root=tmp_path)))
    assert lexicon_for(store) is None

    path = lexicon.lexicon_path(tmp_path / TTS_CACHE_DIR)
    path.parent.mkdir(parents=True)
    path.write_bytes(FIXTURE.read_bytes())

    found = lexicon_for(store)
    assert found is not None
    assert found.knows("formulation")


def test_a_lexicon_that_is_not_text_is_refused_rather_than_guessed(tmp_path: Path) -> None:
    store = cast("BookStore", SimpleNamespace(repository=SimpleNamespace(root=tmp_path)))
    path = lexicon.lexicon_path(tmp_path / TTS_CACHE_DIR)
    path.parent.mkdir(parents=True)
    path.write_bytes(b"\xff\xfe\x00broken")

    with pytest.raises(ExtractError, match="not UTF-8"):
        lexicon_for(store)


# --- Scenario: A section full of unknown words ------------------------------


def test_a_section_full_of_unknown_words_is_excluded_naming_the_rate(kokoro: Lexicon) -> None:
    # 400 words with 28 unknown, and "Chapter One" in the heading: 28 of 402.
    found = normalised(kokoro, section(prose(400, 28)), section(prose(400, 0))).sections[0]

    assert found.unknown_word_rate == pytest.approx(28 / 402, abs=1e-4)
    assert not found.include
    assert found.include_reason == "unknown words 7.0%"


def test_a_book_left_with_nothing_to_read_is_held_for_no_text(kokoro: Lexicon) -> None:
    found = normalised(kokoro, section(prose(400, 200)))

    assert found.held == (checks.NO_TEXT_REASON, checks.NO_TEXT_HOLD)


def test_a_section_already_left_out_keeps_its_reason(kokoro: Lexicon) -> None:
    left_out = section(prose(100, 50), include=False)

    found = normalised(kokoro, left_out, section(prose(100, 0))).sections[0]

    assert found.include_reason == "epub:type=toc"
    assert found.unknown_word_rate == pytest.approx(50 / 102, abs=1e-4)


# --- Scenario: A section with a few names -----------------------------------


def test_a_section_with_a_few_names_is_included_with_a_warning(kokoro: Lexicon) -> None:
    # 3 of 202 words: 1.5%.
    found = normalised(kokoro, section(prose(200, 3))).sections[0]

    assert found.include
    assert found.unknown_word_rate == pytest.approx(3 / 202, abs=1e-4)
    assert "unknown words 1.5%: spoken through espeak-ng's guess" in found.warnings


def test_a_section_the_lexicon_knows_is_neither_warned_nor_excluded(kokoro: Lexicon) -> None:
    found = normalised(kokoro, section(prose(200, 2))).sections[0]

    assert found.include
    assert found.unknown_word_rate == pytest.approx(2 / 202, abs=1e-4)
    assert not [warning for warning in found.warnings if "unknown words" in warning]


def test_a_german_section_is_not_measured_against_an_english_lexicon(kokoro: Lexicon) -> None:
    found = normalised(kokoro, section("Der Hund bellte laut.", "de")).sections[0]

    assert found.unknown_word_rate is None
    assert found.include
    assert lexicon.NOT_MEASURED not in found.warnings


def test_the_rate_is_measured_on_the_spoken_text(kokoro: Lexicon) -> None:
    # "formula-\ntion" is one known word once joined, "lamp’s" a possessive of one,
    # and a scene break says nothing.
    blocks = (Paragraph("the lamp’s light on the formula-\ntion"), SceneBreak())

    found = normalised(kokoro, replace(section(""), blocks=blocks)).sections[0]

    assert found.unknown_word_rate == 0.0


# --- Scenario: An inflection whose stem the lexicon knows (#113) ------------


@pytest.mark.parametrize(
    "word",
    ["lamps", "houses", "chapters", "lighted", "reading", "lamp's", "Rooms"],
)
def test_an_inflection_is_known_when_its_stem_is(kokoro: Lexicon, word: str) -> None:
    assert kokoro.knows(word)


@pytest.mark.parametrize(
    ("word", "stem"),
    [
        ("cities", "city"),
        ("carried", "carry"),
        ("realized", "realize"),
        ("makes", "make"),
        ("boxes", "box"),
        ("stopped", "stop"),
        ("running", "run"),
        ("making", "make"),
    ],
)
def test_each_inflection_finds_its_stem(word: str, stem: str) -> None:
    only_the_stem = Lexicon(words=frozenset({stem}), digest="0" * 12)

    assert only_the_stem.knows(word)
    assert stem in lexicon.stems(word)


@pytest.mark.parametrize("word", ["as", "is", "bed", "Zarathraxes", "Zarathraxed"])
def test_a_word_with_no_known_stem_stays_unknown(word: str) -> None:
    # "as" is never "a" said with an s, nor "bed" "b" with -ed: stems are three letters or more.
    short_stems = Lexicon(words=frozenset({"a", "i", "b", "be", "zara"}), digest="0" * 12)

    assert not short_stems.knows(word)


def test_a_chapter_of_plurals_and_past_tenses_is_read(kokoro: Lexicon) -> None:
    # Every word an inflection of one the lexicon lists: none of it is unknown.
    text = " ".join(["the", "lamps", "lighted", "the", "rooms", "of", "houses"] * 60) + "."

    found = normalised(kokoro, section(text)).sections[0]

    assert found.unknown_word_rate == 0.0
    assert found.include


# --- Scenario: A short section holding a name (#113) ------------------------


def test_a_short_section_over_the_rate_is_warned_about_not_excluded(kokoro: Lexicon) -> None:
    # Part II's opener in Notes from Underground: 41 words, three of them French.
    found = normalised(kokoro, section(prose(39, 3))).sections[0]

    assert found.unknown_word_rate == pytest.approx(3 / 41, abs=1e-4)
    assert found.include
    assert "unknown words 7.3%: spoken through espeak-ng's guess" in found.warnings


def test_the_floor_is_counted_in_spoken_words_heading_included(kokoro: Lexicon) -> None:
    # 298 words and "Chapter One": 300 spoken, so the section is long enough to exclude.
    at_the_floor = normalised(kokoro, section(prose(298, 30)), section(prose(400, 0)))
    under_it = normalised(kokoro, section(prose(297, 30)))

    assert not at_the_floor.sections[0].include
    assert under_it.sections[0].include


REAL_LEXICON = Path(__file__).resolve().parents[1] / TTS_CACHE_DIR


@dataclass
class Found:
    """An extractor that hands back an extraction already made."""

    extraction: Extraction

    def extract(self, source: Path) -> Extraction:
        return self.extraction


def test_the_golden_book_reads_every_chapter_against_kokoros_own_lexicon(
    tmp_path: Path,
) -> None:
    """#113's measure: the pinned lexicon excluded Part II's opener and chapter Two."""
    kokoros = lexicon.find(REAL_LEXICON)
    if kokoros is None:
        pytest.skip("the Kokoro model has not been fetched into cache/tts")

    found = Normalised(Found(golden("notes-from-underground", tmp_path)), kokoros).extract(
        Path("book.epub")
    )

    # After Gutenberg's header, the title page and the contents: the novel's note, then Part I.
    part_one = found.sections[3:16]
    assert part_one[-1].title == "XI"
    assert all(s.include for s in part_one), [(s.title, s.include_reason) for s in found.sections]
    opener = found.sections[16]
    assert opener.title == "PART II À Propos of the Wet Snow"
    assert opener.unknown_word_rate is not None and opener.unknown_word_rate > lexicon.EXCLUDE_ABOVE


# --- Rule 2's lexicon test ----------------------------------------------------


def test_a_word_the_lexicon_knows_is_joined_across_a_capitalised_line(kokoro: Lexicon) -> None:
    blocks = (Paragraph("the BIRTH-\nDAY of the house"),)

    assert speech.normalise(blocks, "en", kokoro) == (Paragraph("the BIRTHDAY of the house"),)


@pytest.mark.parametrize(
    ("raw", "spoken"),
    [
        ("in the mid-\n1960s", "in the mid-1960s"),
        ("after COVID-\n19 came", "after COVID-19 came"),
        ("in 1914-\nThen the war", "in nineteen fourteen-Then the war"),
        ("the B2-\nDay plan", "the B2-Day plan"),
    ],
)
def test_a_break_beside_a_digit_is_never_joined_on_a_fragment(raw: str, spoken: str) -> None:
    knows_fragments = Lexicon(
        words=frozenset({"mid", "covid", "then", "day", "bday"}), digest="0" * 12
    )

    assert speech.normalise((Paragraph(raw),), "en", knows_fragments) == (Paragraph(spoken),)


def test_a_german_compound_keeps_its_hyphen_whatever_the_lexicon_knows() -> None:
    knows_it = Lexicon(words=frozenset({"ostwest"}), digest="0" * 12)
    blocks = (Paragraph("der Ost-\nWest-Konflikt"),)

    assert speech.normalise(blocks, "de", knows_it) == (Paragraph("der Ost-West-Konflikt"),)


def test_the_lexicon_read_is_part_of_the_normaliser_version(kokoro: Lexicon) -> None:
    other = Lexicon(words=kokoro.words, digest="f" * 12)

    assert speech.version_with(None) == speech.NORMALISER_VERSION
    assert speech.version_with(kokoro) != speech.NORMALISER_VERSION
    assert speech.version_with(kokoro) != speech.version_with(other)
    assert normalised(kokoro, section(prose(10, 0))).versions.normaliser == (
        speech.version_with(kokoro)
    )


# --- The lexicon itself, and where the rate is kept --------------------------


def test_the_lexicon_folds_case_and_reads_only_the_word(kokoro: Lexicon) -> None:
    assert kokoro.knows("Literature")
    assert kokoro.knows("lamp's")
    assert not kokoro.knows("ɐ")
    assert not kokoro.knows(UNKNOWN)


def test_a_section_with_no_words_has_a_rate_of_nothing(kokoro: Lexicon) -> None:
    assert lexicon.unknown_word_rate((SceneBreak(),), kokoro) == 0.0


def test_an_unmeasured_rate_is_kept_as_null(tmp_path: Path) -> None:
    paths = BookPaths(root=tmp_path, inbox=tmp_path, sources=tmp_path)
    book = full_book()
    book = replace(book, sections=(replace(book.sections[0], unknown_word_rate=None),))

    text = manifest.to_json(book)

    assert json.loads(text)["sections"][0]["unknown_word_rate"] is None
    assert manifest.parse_text(text, tmp_path / "book.json", paths) == book
