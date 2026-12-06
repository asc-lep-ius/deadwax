"""The speech normaliser: section text made sayable before it is cached (#87, slice 1 of #65)."""

from __future__ import annotations

import random
import time
from pathlib import Path

import pytest
from epub_builder import Book, Chapter, Toc

from deadwax.narrate import lexicon as lexicons
from deadwax.narrate import numbers, speech
from deadwax.narrate.checks import ROMAN_NUMERAL
from deadwax.narrate.commits import BookStore
from deadwax.narrate.epub import EpubExtractor
from deadwax.narrate.extract import NORMALISER_VERSION, Normalised, extract_file
from deadwax.narrate.paths import BookPaths
from deadwax.narrate.speech import normalise
from deadwax.narrate.textcache import (
    Block,
    Heading,
    Paragraph,
    SceneBreak,
    TextCache,
    TextCacheError,
    parse,
    render,
)
from deadwax.sync.repository import Repository


def spoken(raw: str, language: str = "en") -> str:
    (block,) = normalise([Paragraph(raw)], language)
    assert isinstance(block, Paragraph)
    return block.text


def heading(raw: str, language: str = "en") -> str:
    (block,) = normalise([Heading(raw)], language)
    assert isinstance(block, Heading)
    return block.text


# --- Scenario Outline: Text that bites -----------------------------------------


@pytest.mark.parametrize(
    ("language", "raw", "expected"),
    [
        ("en", "literature⁹ shows", "literature shows"),
        ("en", "formula-\ntion of", "formulation of"),
        ("de", "der Ost-\nWest-Konflikt", "der Ost-West-Konflikt"),
        ("en", "I said", "I said"),
        ("en", "the lamp’s light", "the lamp's light"),
        ("de", "„Ja“, sagte er", '"Ja", sagte er'),
        ("en", "W hen the night", "When the night"),
        ("en", "as shown (Smith 2019, p. 4) here", "as shown here"),
        ("en", "in 1969 it cost $12", "in nineteen sixty-nine it cost twelve dollars"),
        ("de", "z. B. am 3. Mai", "zum Beispiel am dritten Mai"),
        ("en", "see https://example.org/x for more", "see for more"),
    ],
)
def test_text_that_bites(language: str, raw: str, expected: str) -> None:
    assert spoken(raw, language) == expected


# --- rule by rule ----------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("as Smith¹² and Jones³ argued", "as Smith and Jones argued"),
        ("the end.⁴ Then", "the end. Then"),
        ("as “shown”³ here", 'as "shown" here'),
    ],
)
def test_footnote_markers_go(raw: str, expected: str) -> None:
    assert spoken(raw) == expected


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("a long\nline", "a long line"),
        ("formu\u00ad\nlierung", "formulierung"),
        ("formu‐\nlation", "formulation"),
        ("East-  \n  West", "East-West"),
    ],
)
def test_line_breaks_are_joined(raw: str, expected: str) -> None:
    assert spoken(raw) == expected


@pytest.mark.parametrize(
    ("language", "raw", "expected"),
    [
        (
            "de",
            "Die Wohnung hat 80 m² und 3 Zimmer.",
            "Die Wohnung hat achtzig m² und drei Zimmer.",
        ),
        ("en", "E = mc²", "E = mc²"),
        ("en", "10⁻³ seconds", "10⁻³ seconds"),
    ],
)
def test_exponents_and_units_are_kept(language: str, raw: str, expected: str) -> None:
    assert spoken(raw, language) == expected


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("soft\u00adware", "software"),
        ("zero\u200bwidth\u200d and\ufeff joiners\u2060", "zerowidth and joiners"),
        ("a\u00a0no-break space", "a no-break space"),
        ("the ﬁrst ﬂoor", "the first floor"),
    ],
)
def test_invisible_characters_and_ligatures(raw: str, expected: str) -> None:
    assert spoken(raw) == expected


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("‘single’ and “double”", "'single' and \"double\""),
        ("»Nein«, ‹nie›", "\"Nein\", 'nie'"),
        ("‚so‘", "'so'"),
    ],
)
def test_quotes_become_plain(raw: str, expected: str) -> None:
    assert spoken(raw) == expected


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("He waited—and waited", "He waited, and waited"),
        ("He waited -- then left", "He waited, then left"),
        ("one – two", "one, two"),
        ("He stopped—Then ran", "He stopped, Then ran"),
        ("She met—John—at the door.", "She met, John, at the door."),
        ("Er kam – Peter auch.", "Er kam, Peter auch."),
        ("“But—” she said", '"But," she said'),
        ("“But—” Then", '"But," Then'),
        ("“Go—”", '"Go."'),
        ("(see below—)", "(see below.)"),
        ("“What—?” she said.", '"What?" she said.'),
        ("“Is it…?”", '"Is it?"'),
        ("Hmm—!", "Hmm!"),
        ("He paused… “Yes.”", 'He paused, "Yes."'),
        ("„Ich …“, sagte er.", '"Ich", sagte er.'),
        ("He said – – nothing", "He said, nothing"),
        ("Wait—", "Wait."),
        ("Yes!—he said", "Yes! he said"),
        ("and then… nothing", "and then, nothing"),
        ("and then. . . nothing", "and then, nothing"),
        ("He waited... Then", "He waited, Then"),
        ("the end…", "the end."),
        ("Mann–Whitney", "Mann-Whitney"),
        ("1914–1918", "1914–1918"),
    ],
)
def test_dashes_and_ellipses_become_pauses(raw: str, expected: str) -> None:
    assert spoken(raw) == expected


@pytest.mark.parametrize(
    ("language", "raw", "expected"),
    [
        ("en", "A man walked", "A man walked"),
        ("en", "O dear", "O dear"),
        ("de", "A ls er kam", "Als er kam"),
        ("en", "“W hy?” she asked", '"Why?" she asked'),
        ("und", "I think", "I think"),
    ],
)
def test_drop_caps(language: str, raw: str, expected: str) -> None:
    assert spoken(raw, language) == expected


def test_a_drop_cap_is_only_rejoined_at_the_start() -> None:
    assert spoken("then W hen") == "then W hen"


def test_a_drop_cap_is_only_rejoined_where_one_is_set() -> None:
    raw = [
        Paragraph("W hen it began"),
        Paragraph("X marks the spot"),
        Heading("Two"),
        Paragraph("T he next"),
        SceneBreak(),
        Paragraph("S o it went"),
        Paragraph("U boats came"),
    ]

    texts = [block.text for block in normalise(raw, "en") if not isinstance(block, SceneBreak)]

    assert texts == [
        "When it began",
        "X marks the spot",
        "Two.",
        "The next",
        "So it went",
        "U boats came",
    ]


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("Preface", "Preface."),
        ("Where now?", "Where now?"),
        ("Part One:", "Part One."),
        ("THE LONG WAY HOME", "The Long Way Home."),
        ("DON'T LOOK BACK", "Don't Look Back."),
        ("DER OST-WEST-KONFLIKT", "Der Ost-West-Konflikt."),
        ("CHAPTER IV", "Chapter four."),
        ("I", "I."),
    ],
)
def test_headings(raw: str, expected: str) -> None:
    assert heading(raw) == expected


# --- Scenario: An all-caps heading (rule 4's numerals) -----------------------------


def test_an_all_caps_heading() -> None:
    assert heading("CHAPTER IV") == "Chapter four."


@pytest.mark.parametrize(
    ("language", "raw", "expected"),
    [
        ("en", "PART I", "Part one."),
        ("en", "Chapter iv: Dawn", "Chapter four: Dawn."),
        ("en", "II", "Two."),
        ("en", "IV. THE RETURN", "Four. The Return."),
        ("en", "CHAPTER 4", "Chapter four."),
        ("de", "KAPITEL XII", "Kapitel zwölf."),
        ("en", "I REMEMBER", "I Remember."),
        ("en", "I.", "I."),
        ("en", "MIX TAPE", "MIX Tape."),
        ("und", "Chapter IV", "Chapter IV."),
        ("en", "Mr", "Mister."),
        ("en", "Part C", "Part C."),
        ("en", "Section D", "Section D."),
        ("en", "C. Results", "C. Results."),
        ("en", "D. Discussion", "D. Discussion."),
        ("en", "Part V", "Part five."),
    ],
)
def test_heading_numerals(language: str, raw: str, expected: str) -> None:
    assert heading(raw, language) == expected


def test_a_roman_numeral_in_a_paragraph_is_left_to_the_engine() -> None:
    assert spoken("as Chapter IV said") == "as Chapter IV said"


# --- rule 7: citations and links ------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("shown (Smith and Jones 2019; Brown et al. 2020a) here", "shown here"),
        ("shown (see Smith & Jones, 2019, pp. 4-5).", "shown."),
        ("shown [12] and [1, 3–5].", "shown and."),
        ("mail a.b@example.org today", "mail today"),
        ("see doi:10.1000/xyz.", "see."),
        ("see 10.1000/182 now", "see now"),
        ("visit (https://example.org/a_(b)) now", "visit now"),
        ("visit www.example.org, then", "visit, then"),
    ],
)
def test_citations_and_links_go(raw: str, expected: str) -> None:
    assert spoken(raw) == expected


@pytest.mark.parametrize(
    ("language", "raw", "expected"),
    [
        ("en", "the war (1969) ended", "the war (nineteen sixty-nine) ended"),
        ("en", "as drawn (see Fig. 2) here", "as drawn (see Fig. two) here"),
        ("en", "he wrote [sic] that", "he wrote [sic] that"),
        ("en", "it rained (April 1969) all", "it rained (April nineteen sixty-nine) all"),
        ("en", "a note (as Smith said) here", "a note (as Smith said) here"),
        ("de", "es begann (Mai 1969) dann", "es begann (Mai neunzehnhundertneunundsechzig) dann"),
        ("de", "die Zahlen (Stand 2019) zeigen", "die Zahlen (Stand zweitausendneunzehn) zeigen"),
        ("de", "es kam (Ende 1945) so", "es kam (Ende neunzehnhundertfünfundvierzig) so"),
        ("de", "wie gezeigt (Müller 2019, S. 4) hier", "wie gezeigt hier"),
    ],
)
def test_parentheses_that_are_prose_stay(language: str, raw: str, expected: str) -> None:
    assert spoken(raw, language) == expected


# --- rule 8: abbreviations --------------------------------------------------------


@pytest.mark.parametrize(
    ("language", "raw", "expected"),
    [
        ("en", "fruit, e.g. apples, i.e. food", "fruit, for example apples, that is food"),
        ("en", "apples, pears, etc. Then", "apples, pears, et cetera. Then"),
        ("en", "apples, etc., and", "apples, et cetera, and"),
        ("en", "Dr. Who met Mr. and Mrs. Smith", "Doctor Who met Mister and Missus Smith"),
        ("en", "in St. Louis on Baker St.", "in Saint Louis on Baker Street."),
        ("en", "the No. 5 bus", "the Number five bus"),
        ("en", "No. I won't.", "No. I won't."),
        ("de", "d. h. ca. 5 usw.", "das heißt zirka fünf und so weiter."),
        (
            "de",
            "Z. B. bzw. Nr. 3, u. a. vgl. S. 4",
            "Zum Beispiel beziehungsweise Nummer drei, unter anderem vergleiche Seite vier",
        ),
        ("de", "S. Freud", "S. Freud"),
        ("en", "z. B. here", "z. B. here"),
    ],
)
def test_abbreviations(language: str, raw: str, expected: str) -> None:
    assert spoken(raw, language) == expected


# --- rule 5: numbers in text --------------------------------------------------------


@pytest.mark.parametrize(
    "raw",
    ["1,234.56", "3:45", "1969-71", "1914–1918", "3.5.2019", "B12", "COVID-19", "3D", "007"],
)
def test_a_number_shape_it_does_not_know_stays_as_digits(raw: str) -> None:
    assert spoken(f"it was {raw} then") == f"it was {raw} then"
    assert spoken(f"es war {raw} dann", "de") == f"es war {raw} dann"


def test_a_long_paragraph_is_read_in_linear_time() -> None:
    # Quadratic, these took seconds: 18.7 s for the numbers, 7.7 s for the token.
    started = time.perf_counter()
    spoken("x 12 " * 20_000)
    spoken("a" * 40_000 + " here")

    assert time.perf_counter() - started < 3


def test_a_language_without_a_speller_keeps_its_digits() -> None:
    assert spoken("il y a 3 chats", "fr") == "il y a 3 chats"


def test_an_abbreviation_in_another_language_is_left() -> None:
    assert spoken("e.g. hier", "de") == "e.g. hier"


def test_an_all_caps_paragraph_stays_as_it_is() -> None:
    assert spoken("NASA AND THE ESA") == "NASA AND THE ESA"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (Paragraph("\uff0a"), SceneBreak()),
        (Paragraph("\u200b*\u200b"), SceneBreak()),
        (Paragraph("\uff03 1 in the charts"), Paragraph("#one in the charts")),
        (Paragraph("\uff03 \uff03 two"), Paragraph("## two")),
    ],
)
def test_the_output_always_reads_back_from_the_cache(raw: Paragraph, expected: Block) -> None:
    blocks = normalise([raw], "en")

    assert blocks == (expected,)
    assert parse(render(blocks)) == blocks


def test_a_block_left_with_nothing_to_say_is_dropped() -> None:
    blocks = normalise([Paragraph("¹²"), Heading("\u200b"), Paragraph("kept")], "en")

    assert blocks == (Paragraph("kept"),)


# --- Scenario: Deterministic and versioned -------------------------------------

RAW = (
    Heading("CHAPTER ONE"),
    Paragraph("“W hen,” she said⁹—formu-\ntion… ﬁne"),
    SceneBreak(),
    Paragraph("der Ost-\nWest-Konflikt – „Ja“"),
    Paragraph("He said – – nothing… “W—?” 80 m²¹"),
)


def test_the_same_raw_blocks_give_the_same_output() -> None:
    assert normalise(RAW, "en") == normalise(RAW, "en")


def test_normalising_twice_changes_nothing() -> None:
    once = normalise(RAW, "en")

    assert normalise(once, "en") == once


#: Characters each rule acts on, mixed so that one rule changes what the next one sees.
FUZZ_ALPHABET = (
    "abcAB *#-.,!?\"'()[] \u2014\u2013\u2026\u201c\u201d\u201e\u2010"
    "\u00b2\u00b9\u2079\u207b\u00ad\u200b\u00a0\uff0a\uff03\ufb01"
)


def fuzzed(count: int) -> list[str]:
    """Seeded, so a failure names the same text on every run."""
    chosen = random.Random(87)
    texts = (
        "".join(chosen.choice(FUZZ_ALPHABET) for _ in range(chosen.randint(1, 20)))
        for _ in range(count)
    )
    return [text for text in texts if _cacheable(text)]


def _cacheable(text: str) -> bool:
    try:
        render([Paragraph(text), Heading(text)])
    except TextCacheError:
        return False
    return True


def test_any_text_settles_in_one_pass_and_reads_back_from_the_cache() -> None:
    for raw in fuzzed(20_000):
        for kind in (Paragraph, Heading):
            once = normalise([kind(raw)], "en")

            assert normalise(once, "en") == once, raw
            assert parse(render(once)) == once, raw


#: The same, with what rules 5, 7 and 8 act on: digits, currency, citations, links.
SPOKEN_ALPHABET = "0123456789 $€%.,:-–/()[]abcAMayz B.Smith 2019 p.e.g.Dr.¹²⁻IVX@w"


@pytest.mark.parametrize("language", ["en", "de"])
def test_spoken_text_settles_in_one_pass(language: str) -> None:
    chosen = random.Random(88)
    for _ in range(5_000):
        raw = "".join(chosen.choice(SPOKEN_ALPHABET) for _ in range(chosen.randint(1, 25)))
        if not _cacheable(raw):
            continue
        for kind in (Paragraph, Heading):
            once = normalise([kind(raw)], language)

            assert normalise(once, language) == once, raw
            assert parse(render(once)) == once, raw


def test_the_output_is_cacheable_text() -> None:
    assert render(normalise(RAW, "en"))


def test_changing_a_rule_changes_the_normaliser_version() -> None:
    source = Path(speech.__file__).read_bytes()
    changed = source.replace(b"CODE_SHARE = 0.08", b"CODE_SHARE = 0.09")

    assert changed != source
    assert speech.version_of(source) == speech.NORMALISER_VERSION
    assert speech.version_of(changed) != speech.NORMALISER_VERSION


def test_a_borrowed_table_moves_the_version_too() -> None:
    source = Path(speech.__file__).read_bytes()
    speller = Path(numbers.__file__).read_bytes()

    assert speech.version_of(source, speller=speller) == speech.NORMALISER_VERSION
    assert speech.version_of(source, speller=speller + b"#") != speech.NORMALISER_VERSION
    assert speech.version_of(source, roman=ROMAN_NUMERAL + "?") != speech.NORMALISER_VERSION
    assert speech.version_of(source, unicode="99.0.0") != speech.NORMALISER_VERSION
    lexicon_rule = Path(lexicons.__file__).read_bytes()
    assert speech.version_of(source, lexicon_rule=lexicon_rule + b"#") != (
        speech.NORMALISER_VERSION
    )


def test_extraction_records_the_speech_normaliser() -> None:
    assert NORMALISER_VERSION == speech.NORMALISER_VERSION
    assert NORMALISER_VERSION.startswith("speech-")


# --- Scenario: Structure survives ----------------------------------------------


def test_structure_survives() -> None:
    raw = (
        Heading("A Heading"),
        Paragraph("The first paragraph."),
        Paragraph("The second—with a dash."),
        SceneBreak(),
    )

    blocks = normalise(raw, "en")

    assert [type(block) for block in blocks] == [Heading, Paragraph, Paragraph, SceneBreak]


# --- rule 11: code and maths ------------------------------------------------------


def test_prose_carries_no_warning() -> None:
    blocks = [
        Paragraph(
            "She said that 2 + 2 < 5 and → went on; item #1 was by A&B, as all of the room knew."
        ),
        SceneBreak(),
    ]

    assert speech.warnings(blocks) == ()


def test_a_section_holding_code_and_maths_is_warned_about() -> None:
    blocks = [
        Paragraph("for (int i = 0; i < n; i++) { total += a[i]; }"),
        Paragraph("so ∑ x ≤ ∞ holds"),
        Paragraph("Plain prose follows here."),
    ]

    assert speech.warnings(blocks) == ("code and maths: 2 block(s) read aloud as text",)


# --- wired into extraction ----------------------------------------------------------


def prose(label: str, count: int) -> str:
    return "".join(
        f"<p>{label} paragraph {n} says something about the weather and the sea at length.</p>"
        for n in range(1, count + 1)
    )


def a_book() -> Book:
    first = (
        "<h2>CHAPTER ONE</h2>"
        "<p>W hen the night came, the lamp’s light—dim—shone on the literature.</p>"
        "<pre>for (int i = 0; i &lt; n; i++) { total += a[i]; }</pre>" + prose("Chapter 1", 6)
    )
    chapters = [
        Chapter("ch1", first),
        *(Chapter(f"ch{n}", f"<h2>Chapter {n}</h2>" + prose(f"Chapter {n}", 6)) for n in (2, 3)),
    ]
    return Book(chapters=chapters, toc=[Toc(f"Chapter {n}", f"ch{n}.xhtml") for n in (1, 2, 3)])


def test_extraction_normalises_each_section(tmp_path: Path) -> None:
    source = a_book().write(tmp_path / "book.epub")

    found = Normalised(EpubExtractor()).extract(source)

    first = found.sections[0]
    assert first.blocks[:2] == (
        Heading("Chapter One."),
        Paragraph("When the night came, the lamp's light, dim, shone on the literature."),
    )
    assert "code: 1 block(s) read aloud as text" in first.warnings
    assert found.versions.normaliser == NORMALISER_VERSION


@pytest.fixture
def paths(tmp_path: Path) -> BookPaths:
    found = BookPaths(
        root=tmp_path / "audiobooks",
        inbox=tmp_path / "audiobooks-inbox",
        sources=tmp_path / "audiobooks-sources",
    )
    found.root.mkdir()
    return found


def test_the_cached_text_is_what_is_spoken(
    checkout: Path, paths: BookPaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(checkout)
    upload = a_book().write(tmp_path / "book.epub")
    store = BookStore(checkout / "manifests" / "books", paths, Repository(checkout))
    cache = TextCache(checkout / "cache" / "books")

    slug = extract_file(upload, store, cache, engine=None)

    book = store.read(slug)
    text = cache.extracted_path(book.id, book.sections[0].n).read_text(encoding="utf-8")
    assert text.startswith("# Chapter One.\nWhen the night came, the lamp's light, dim,")
    assert book.versions.normaliser == NORMALISER_VERSION
