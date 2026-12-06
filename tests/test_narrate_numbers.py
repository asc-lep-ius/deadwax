"""The stdlib number speller: rule 5 of #65, shipped by #88 (slice 2 of 3)."""

from __future__ import annotations

import pytest

from deadwax.narrate.numbers import cardinal, speak


@pytest.mark.parametrize(
    ("n", "expected"),
    [
        (0, "zero"),
        (7, "seven"),
        (13, "thirteen"),
        (21, "twenty-one"),
        (100, "one hundred"),
        (105, "one hundred five"),
        (999, "nine hundred ninety-nine"),
        (1000, "one thousand"),
        (21_042, "twenty-one thousand forty-two"),
        (3_000_000, "three million"),
        (
            1_234_567_890,
            "one billion two hundred thirty-four million "
            "five hundred sixty-seven thousand eight hundred ninety",
        ),
    ],
)
def test_english_cardinals(n: int, expected: str) -> None:
    assert cardinal(n, "en") == expected


@pytest.mark.parametrize(
    ("n", "expected"),
    [
        (0, "null"),
        (1, "eins"),
        (16, "sechzehn"),
        (17, "siebzehn"),
        (21, "einundzwanzig"),
        (30, "dreißig"),
        (101, "hunderteins"),
        (1001, "tausendeins"),
        (21_000, "einundzwanzigtausend"),
        (101_000, "hunderteintausend"),
        (1_000_000, "eine Million"),
        (2_345_678, "zwei Millionen dreihundertfünfundvierzigtausendsechshundertachtundsiebzig"),
    ],
)
def test_german_cardinals(n: int, expected: str) -> None:
    assert cardinal(n, "de") == expected


def test_an_unknown_language_has_no_cardinal() -> None:
    assert cardinal(3, "fr") is None


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("in 1969", "in nineteen sixty-nine"),
        ("in 1905", "in nineteen oh five"),
        ("in 1900", "in nineteen hundred"),
        ("in 2000", "in two thousand"),
        ("in 2005", "in two thousand five"),
        ("in 2019", "in twenty nineteen"),
        ("in 1066", "in one thousand sixty-six"),
        ("the 1960s", "the nineteen sixties"),
        ("the 90s", "the nineties"),
        (
            "the 1st, 2nd, 3rd, 11th, 21st and 112th",
            "the first, second, third, eleventh, twenty-first and one hundred twelfth",
        ),
        ("the 2st", "the 2st"),
        ("$12", "twelve dollars"),
        ("$1", "one dollar"),
        ("$12.50", "twelve dollars and fifty cents"),
        ("$0.99", "ninety-nine cents"),
        ("£5", "five pounds"),
        ("€3 million", "three million euros"),
        ("$12.5", "$12.5"),
        ("50%", "fifty percent"),
        ("3.14", "three point one four"),
        ("on 3 May 1969", "on the third of May nineteen sixty-nine"),
        ("May 4, 2019", "May fourth, twenty nineteen"),
        ("in May 2019", "in May twenty nineteen"),
        ("cost $12.", "cost twelve dollars."),
        ("10⁻³", "10⁻³"),
        ("1,234.56", "1,234.56"),
        ("1234567890123", "1234567890123"),
    ],
)
def test_english(raw: str, expected: str) -> None:
    assert speak(raw, "en") == expected


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("am 3. Mai", "am dritten Mai"),
        ("Der 1. Mai", "Der erste Mai"),
        ("zum 3. Mal", "zum dritten Mal"),
        ("die 7. Auflage", "die siebte Auflage"),
        ("am 21. Juni", "am einundzwanzigsten Juni"),
        ("am 20. April", "am zwanzigsten April"),
        ("Er hatte 3. Dann", "Er hatte drei. Dann"),
        ("im Jahr 1969", "im Jahr neunzehnhundertneunundsechzig"),
        ("im Jahr 2019", "im Jahr zweitausendneunzehn"),
        ("1 Zimmer", "ein Zimmer"),
        ("Zimmer 1", "Zimmer eins"),
        ("1 Million", "eine Million"),
        ("die 60er Jahre", "die sechziger Jahre"),
        ("12,50 €", "zwölf Euro fünfzig"),
        ("1 €", "ein Euro"),
        ("€0,50", "fünfzig Cent"),
        ("3 Millionen €", "drei Millionen Euro"),
        ("3,5 %", "drei Komma fünf Prozent"),
        ("1.000", "1.000"),
        ("3.5.2019", "3.5.2019"),
    ],
)
def test_german(raw: str, expected: str) -> None:
    assert speak(raw, "de") == expected


def test_nothing_spoken_holds_a_digit_so_speaking_twice_changes_nothing() -> None:
    for language in ("en", "de"):
        for n in range(0, 2200):
            once = speak(f"x {n} y", language)

            assert not any(character.isdigit() for character in once), once
            assert speak(once, language) == once
