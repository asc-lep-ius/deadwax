"""Rule 5 of #65: numbers, years, currency, ordinals and dates read as words, in EN and DE.

Standard library only. espeak-ng on sherpa-onnx 1.13.8 does say digits, but an
expansion deadwax controls reads a year as a year ("nineteen sixty-nine") and a
German ordinal with its ending ("am dritten Mai"), and survives an engine change.

:func:`speak` is conservative: a shape it does not recognise stays as digits for
the engine to read -- "1,234.56", "3:45", "1969-71", "3.5.2019", "B12", "10⁻³".
A number with a superscript after it is an exponent and stays too, since a word
followed by a superscript is a footnote marker to rule 1. Nothing it writes holds
a digit, so speaking a text twice changes nothing.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable

#: How many characters either side of a number are read for its context.
_CONTEXT = 40
#: The largest number spelled; anything longer is read by the engine as digits.
MAX_DIGITS = 12
_SUPERSCRIPTS = "⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻"

_NUMBER = re.compile(
    r"(?P<currency>[$£€¥]\s?)?"
    r"(?<![\w.,:/\-–])"
    r"(?P<digits>\d+(?:[.,:/\-–]\d+)*)"
    r"(?P<suffix>[^\W\d_]*)"
    r"(?P<scale>\s(?:million|billion|trillion|Million(?:en)?|Milliarde(?:n)?)\b)?"
    r"(?P<after>\s?[%$£€¥]|\.)?"
)


# --- English ---------------------------------------------------------------------

_EN_ONES = [
    "zero",
    "one",
    "two",
    "three",
    "four",
    "five",
    "six",
    "seven",
    "eight",
    "nine",
    "ten",
    "eleven",
    "twelve",
    "thirteen",
    "fourteen",
    "fifteen",
    "sixteen",
    "seventeen",
    "eighteen",
    "nineteen",
]
_EN_TENS = ["_", "_", "twenty", "thirty", "forty", "fifty", "sixty", "seventy", "eighty", "ninety"]
_EN_SCALES = ((10**9, "billion"), (10**6, "million"), (1000, "thousand"))
_EN_ORDINALS = {
    "one": "first",
    "two": "second",
    "three": "third",
    "five": "fifth",
    "eight": "eighth",
    "nine": "ninth",
    "twelve": "twelfth",
}
_EN_MONTHS = "January|February|March|April|May|June|July|August|September|October|November|December"
_EN_MONTH_BEFORE = re.compile(rf"\b(?:{_EN_MONTHS})\s$")
_EN_MONTH_AFTER = re.compile(rf"\s(?:{_EN_MONTHS})\b")
_EN_THE_BEFORE = re.compile(r"\bthe\s$", re.IGNORECASE)


def _en_below_thousand(n: int) -> str:
    hundreds, rest = divmod(n, 100)
    words = [f"{_EN_ONES[hundreds]} hundred"] if hundreds else []
    if rest >= 20:
        tens, ones = divmod(rest, 10)
        words.append(_EN_TENS[tens] + (f"-{_EN_ONES[ones]}" if ones else ""))
    elif rest:
        words.append(_EN_ONES[rest])
    return " ".join(words)


def _en_cardinal(n: int) -> str:
    if n == 0:
        return "zero"
    words: list[str] = []
    for size, name in _EN_SCALES:
        count, n = divmod(n, size)
        if count:
            words.append(f"{_en_below_thousand(count)} {name}")
    if n:
        words.append(_en_below_thousand(n))
    return " ".join(words)


def _en_ordinal(n: int) -> str:
    cardinal = _en_cardinal(n)
    head, last = _split_last(cardinal)
    if last in _EN_ORDINALS:
        return head + _EN_ORDINALS[last]
    if last.endswith("y"):
        return head + last[:-1] + "ieth"
    return head + last + "th"


def _split_last(words: str) -> tuple[str, str]:
    cut = max(words.rfind(" "), words.rfind("-")) + 1
    return words[:cut], words[cut:]


def _en_year(n: int) -> str:
    century, rest = divmod(n, 100)
    if n % 1000 == 0 or 2000 <= n < 2010:
        return _en_cardinal(n)
    if rest == 0:
        return f"{_en_cardinal(century)} hundred"
    if rest < 10:
        return f"{_en_cardinal(century)} oh {_EN_ONES[rest]}"
    return f"{_en_cardinal(century)} {_en_cardinal(rest)}"


def _en_plural(words: str) -> str:
    head, last = _split_last(words)
    return head + (last[:-1] + "ies" if last.endswith("y") else last + "s")


def _en_ordinal_suffix(n: int) -> str:
    if n % 100 in (11, 12, 13):
        return "th"
    return {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")


# --- German ----------------------------------------------------------------------

_DE_ONES = [
    "null",
    "eins",
    "zwei",
    "drei",
    "vier",
    "fünf",
    "sechs",
    "sieben",
    "acht",
    "neun",
    "zehn",
    "elf",
    "zwölf",
    "dreizehn",
    "vierzehn",
    "fünfzehn",
    "sechzehn",
    "siebzehn",
    "achtzehn",
    "neunzehn",
]
_DE_TENS = [
    "_",
    "_",
    "zwanzig",
    "dreißig",
    "vierzig",
    "fünfzig",
    "sechzig",
    "siebzig",
    "achtzig",
    "neunzig",
]
_DE_BIG = ((10**9, "Milliarde", "Milliarden"), (10**6, "Million", "Millionen"))
_DE_ORDINAL_STEMS = {1: "erst", 3: "dritt", 7: "siebt", 8: "acht"}
_DE_MONTHS = (
    "Januar|Jänner|Februar|März|April|Mai|Juni|Juli|August|September|Oktober|November|Dezember"
)
#: What makes "3." an ordinal rather than a number ending a sentence.
_DE_ORDINAL_AFTER = re.compile(rf"\s+(?:(?:{_DE_MONTHS})\b|[a-zäöüß])")
_DE_ORDINAL_BEFORE = re.compile(
    r"\b(?:am|vom|zum|im|beim|bis|ab|den|dem|der|die|das|des)\s+$", re.IGNORECASE
)
#: After these the ordinal is nominative and ends in -e; elsewhere in -en.
_DE_NOMINATIVE_BEFORE = re.compile(r"\b(?:der|die|das)\s+$", re.IGNORECASE)


def _de_below_thousand(n: int) -> str:
    hundreds, rest = divmod(n, 100)
    word = (("" if hundreds == 1 else _DE_ONES[hundreds]) + "hundert") if hundreds else ""
    if rest >= 20:
        tens, ones = divmod(rest, 10)
        unit = ("ein" if ones == 1 else _DE_ONES[ones]) + "und" if ones else ""
        word += unit + _DE_TENS[tens]
    elif rest:
        word += _DE_ONES[rest]
    return word


def _de_compound(n: int) -> str:
    """``n`` below a million as one word, "eins" at its end becoming "ein" before a noun."""
    word = _de_below_thousand(n)
    return word[:-1] if word.endswith("eins") else word


def _de_cardinal(n: int) -> str:
    if n == 0:
        return "null"
    words: list[str] = []
    for size, one, many in _DE_BIG:
        count, n = divmod(n, size)
        if count == 1:
            words.append(f"eine {one}")
        elif count:
            words.append(f"{_de_compound(count)} {many}")
    thousands, rest = divmod(n, 1000)
    word = ("" if thousands == 1 else _de_compound(thousands)) + "tausend" if thousands else ""
    word += _de_below_thousand(rest)
    if word:
        words.append(word)
    return " ".join(words)


def _de_ordinal(n: int) -> str:
    """The ordinal's stem, "dritt" or "zwanzigst", for an ending to be added to."""
    small = n % 100
    if 0 < small < 20:
        head = _de_cardinal(n - small) if n > small else ""
        return head + _DE_ORDINAL_STEMS.get(small, _DE_ONES[small] + "t")
    return _de_cardinal(n) + "st"


def _de_year(n: int) -> str:
    if 1100 <= n < 2000:
        century, rest = divmod(n, 100)
        return _DE_ONES[century] + "hundert" + (_de_below_thousand(rest) if rest else "")
    return _de_cardinal(n)


# --- the two languages -------------------------------------------------------------


@dataclass(frozen=True)
class _Language:
    cardinal: Callable[[int], str]
    year: Callable[[int], str]
    years: range
    decimal_mark: str
    point: str
    digits: tuple[str, ...]
    percent: str
    #: Symbol to (one, many, one hundredth, many hundredths).
    currencies: dict[str, tuple[str, str, str | None, str | None]]
    cents_joined: Callable[[str, str], str]


_LANGUAGES = {
    "en": _Language(
        cardinal=_en_cardinal,
        year=_en_year,
        years=range(1100, 2100),
        decimal_mark=".",
        point="point",
        digits=tuple(_EN_ONES[:10]),
        percent="percent",
        currencies={
            "$": ("dollar", "dollars", "cent", "cents"),
            "£": ("pound", "pounds", "penny", "pence"),
            "€": ("euro", "euros", "cent", "cents"),
            "¥": ("yen", "yen", None, None),
        },
        cents_joined=lambda whole, cents: f"{whole} and {cents}",
    ),
    "de": _Language(
        cardinal=_de_cardinal,
        year=_de_year,
        years=range(1100, 2000),
        decimal_mark=",",
        point="Komma",
        digits=tuple(_DE_ONES[:10]),
        percent="Prozent",
        currencies={
            "$": ("Dollar", "Dollar", "Cent", "Cent"),
            "£": ("Pfund", "Pfund", "Penny", "Pence"),
            "€": ("Euro", "Euro", "Cent", "Cent"),
            "¥": ("Yen", "Yen", None, None),
        },
        cents_joined=lambda whole, cents: f"{whole} {cents.rsplit(' ', 1)[0]}",
    ),
}


def cardinal(n: int, language: str) -> str | None:
    """``n`` in words, or None for a language the speller does not know."""
    known = _LANGUAGES.get(language)
    return known.cardinal(n) if known else None


def speak(text: str, language: str) -> str:
    """``text`` with every number shape it recognises read as words; the rest left as digits."""
    known = _LANGUAGES.get(language)
    if known is None:
        return text
    return _NUMBER.sub(lambda match: _Reading(match, language, known).words(), text)


@dataclass(frozen=True)
class _Value:
    whole: int
    fraction: str | None


class _Reading:
    """One number in its context: the words it is read as, or itself if unrecognised."""

    def __init__(self, match: re.Match[str], language: str, known: _Language) -> None:
        self.match = match
        self.language = language
        self.known = known
        # Only the words beside a number decide how it is read, and a whole-paragraph
        # copy per number would make a long paragraph quadratic.
        self.before = match.string[max(0, match.start() - _CONTEXT) : match.start()]
        self.beyond = match.string[match.end() : match.end() + _CONTEXT]
        self.currency = (match.group("currency") or "").strip()
        self.suffix = match.group("suffix")
        self.scale = (match.group("scale") or "").strip()
        self.after = match.group("after") or ""

    def words(self) -> str:
        value = self._value()
        exponent = self.beyond[:1] != "" and self.beyond[:1] in _SUPERSCRIPTS
        if value is None or exponent:
            return self.match.group(0)
        spoken = self._read(value)
        return self.match.group(0) if spoken is None else spoken

    def _value(self) -> _Value | None:
        digits = self.match.group("digits")
        whole, mark, fraction = digits.partition(self.known.decimal_mark)
        if not whole.isdigit() or (mark and not fraction.isdigit()):
            return None
        if len(whole) > MAX_DIGITS or (len(whole) > 1 and whole[0] == "0"):
            return None
        return _Value(int(whole), fraction if mark else None)

    def _read(self, value: _Value) -> str | None:
        after = self.after.strip()
        if self.currency:
            return self._money(value, self.currency, self.after)
        if after in self.known.currencies:
            return self._money(value, after, "")
        if self.suffix:
            return self._suffixed(value)
        number = self._number(value)
        scale = f" {self.scale}" if self.scale else ""
        if after == "%":
            return f"{number}{scale} {self.known.percent}"
        if value.fraction is not None or scale:
            return f"{number}{scale}{self.after}"
        return self._integer(value.whole) + self.after

    def _number(self, value: _Value) -> str:
        whole = self.known.cardinal(value.whole)
        if value.whole == 1 and self.language == "de":
            whole = "eine" if self.scale else "eins"
        if value.fraction is None:
            return whole
        digits = " ".join(self.known.digits[int(digit)] for digit in value.fraction)
        return f"{whole} {self.known.point} {digits}"

    def _money(self, value: _Value, symbol: str, trailing: str) -> str | None:
        one, many, hundredth, hundredths = self.known.currencies[symbol]
        if self.suffix:
            return None
        if self.scale:
            return f"{self._number(value)} {self.scale} {many}{trailing}"
        if value.fraction is not None and (len(value.fraction) != 2 or hundredth is None):
            return None
        cents = int(value.fraction or 0)
        whole = self._counted(value.whole, one, many)
        if not cents:
            return whole + trailing
        assert hundredth is not None and hundredths is not None
        cents_words = self._counted(cents, hundredth, hundredths)
        if not value.whole:
            return cents_words + trailing
        return self.known.cents_joined(whole, cents_words) + trailing

    def _counted(self, n: int, one: str, many: str) -> str:
        if n == 1:
            return f"{'ein' if self.language == 'de' else 'one'} {one}"
        return f"{self.known.cardinal(n)} {many}"

    def _suffixed(self, value: _Value) -> str | None:
        n, suffix = value.whole, self.suffix
        if value.fraction is not None or self.scale or self.after.strip() not in ("", "."):
            return None
        if self.language == "en":
            if n and suffix == _en_ordinal_suffix(n):
                return _en_ordinal(n) + self.after
            if suffix == "s" and n >= 10 and n % 10 == 0:
                spoken = _en_year(n) if n in self.known.years else _en_cardinal(n)
                return _en_plural(spoken) + self.after
        if self.language == "de" and suffix == "er" and n >= 10 and n % 10 == 0:
            return self.known.year(n) + "er" + self.after
        return None

    def _integer(self, n: int) -> str:
        if self.language == "de":
            return self._german_integer(n)
        if 1 <= n <= 31 and _EN_MONTH_BEFORE.search(self.before):
            return _en_ordinal(n)
        if 1 <= n <= 31 and not self.after and _EN_MONTH_AFTER.match(self.beyond):
            the = "" if _EN_THE_BEFORE.search(self.before) else "the "
            return f"{the}{_en_ordinal(n)} of"
        if n in self.known.years:
            return _en_year(n)
        return _en_cardinal(n)

    def _german_integer(self, n: int) -> str:
        if self.after == "." and 0 < n < 10**6 and self._german_ordinal_here():
            ending = "e" if _DE_NOMINATIVE_BEFORE.search(self.before) else "en"
            # The full stop is the ordinal's, not a sentence's end.
            self.after = ""
            return _de_ordinal(n) + ending
        if n == 1 and not self.after and re.match(r"\s[^\W\d_]", self.beyond):
            return "ein"
        return _de_year(n) if n in self.known.years else _de_cardinal(n)

    def _german_ordinal_here(self) -> bool:
        return bool(
            _DE_ORDINAL_AFTER.match(self.beyond)
            or (_DE_ORDINAL_BEFORE.search(self.before) and re.match(r"\s+\w", self.beyond))
        )
