"""The checks an extraction passes before a minute of audio is made (#85, from #64).

Format-agnostic: an extractor hands in its sections, and for the coverage check
the text of an independent pass over the same source, and gets back the
sections with exclusions and warnings applied and, if the book cannot be
narrated as it stands, why it is held. Every threshold here is the research's
judgement, recorded in #64, and expected to be tuned on real books.

Coverage is measured by characters, over the words the extraction kept against
the words the independent pass found, each word counted at most as often as the
pass found it -- so text read twice never makes up for text lost. A token with
no letter or digit in it is not spoken and not counted, so a scene break's
asterisks or a heading's mark never move the figure.
"""

from __future__ import annotations

import re
import statistics
from collections import Counter
from dataclasses import replace
from typing import TYPE_CHECKING

from deadwax.narrate import language
from deadwax.narrate.manifest import HeldOn
from deadwax.narrate.textcache import Heading, Paragraph, SceneBreak

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Sequence

    from deadwax.narrate.protocols import ExtractedSection

MIN_COVERAGE = 0.98
MAX_DUPLICATE_SHARE = 0.02
#: A paragraph of this many spoken words or fewer ending in a mark is a label, not prose (#122).
LABEL_WORDS = 3
#: A book over this many words is held if one section holds more than its share.
LONG_BOOK_WORDS = 30_000
MAX_SECTION_SHARE = 0.60
#: More than this share of a section's tokens are numbers: a table or an index, not prose.
NUMERIC_SHARE = 0.20
SHORT_SECTION_WORDS = 150
LONG_SECTION_FACTOR = 5
#: Above one garbage character in a thousand, the section's text is suspect.
GARBAGE_RATE = 0.001

#: An OCR'd book is held past these, book-wide (#98, from #69): garbled OCR
#: loses its stopwords first, and leaves glyphs no reader would.
OCR_GARBAGE_RATE = GARBAGE_RATE / 2
OCR_MIN_STOPWORD_SHARE = 0.20
#: For English, more than this share of included sections excluded for unknown words.
OCR_MAX_UNKNOWN_EXCLUDED = 0.30

COVERAGE_HOLD = HeldOn(kind="check", value="coverage")
DUPLICATES_HOLD = HeldOn(kind="check", value="duplicates")
NO_TEXT_HOLD = HeldOn(kind="check", value="no-text")
ONE_SECTION_HOLD = HeldOn(kind="check", value="one-section")
OCR_QUALITY_HOLD = HeldOn(kind="check", value="ocr-quality")
NO_TEXT_REASON = "no text: nothing in the book would be read"
#: In the unknown-word hold's reason, the one ``ocr-quality`` hold an edit is not measured for.
_UNKNOWN_WORDS = "excluded for unknown words"

#: The replacement character, ligature presentation forms a converter left
#: behind, and the private use area a font's glyph names fall into.
_GARBAGE = re.compile("[�ﬀ-ﬆ-]")
_SPOKEN = re.compile(r"\w")
#: A speaker's "E:", a play's "HAMLET." or a reply's "No!" ends in one of these, a
#: closing quote or bracket allowed after it. A running head or a title ends in none.
_END_MARKS = tuple(":.?!…")
_CLOSERS = ")]}\"'”’“»«›‹"
#: Possessive, so a crafted token of one digit and endless punctuation never backtracks.
_NUMBER = re.compile(r"^[\W_]*+\d[\d.,:/\-–]*+[\W_]*+$")
#: A well-formed Roman numeral, so "Mild" or "Did" is never read as one.
ROMAN_NUMERAL = r"(?=[mdclxvi])m{0,3}(?:cm|cd|d?c{0,3})(?:xc|xl|l?x{0,3})(?:ix|iv|v?i{0,3})"
#: "Chapter 4", "Teil II", or a number standing alone or before "." or ":" -- never
#: "I Remember" or "12 Angry Men".
_NUMBERED_TITLE = re.compile(
    rf"^(?:(chapter|kapitel|part|teil|book|buch)\s+(\d+|{ROMAN_NUMERAL})\b"
    rf"|(\d+|{ROMAN_NUMERAL})(?:[.:]|$))",
    re.IGNORECASE,
)
#: A title naming one of these starts a new run of chapter numbers.
_DIVISIONS = frozenset({"part", "teil", "book", "buch"})

Hold = tuple[str, HeldOn]


def coverage(extracted: Iterable[str], reference: str) -> float:
    """The share of the reference's spoken characters the extracted text holds, 0 to 1."""
    found = Counter(_spoken(" ".join(extracted)))
    wanted = Counter(_spoken(reference))
    total = sum(len(word) * count for word, count in wanted.items())
    if total == 0:
        return 1.0
    kept = sum(len(word) * min(count, found[word]) for word, count in wanted.items())
    return kept / total


def duplicate_share(paragraphs: Sequence[str]) -> float:
    """The share of paragraphs that repeat one before them, word for word.

    A label is left out of both the repeats and the total: a dialogue's speaker
    or a one-word reply repeats as the book's own structure, not as text read twice.
    """
    spoken = [
        " ".join(text.split())
        for text in paragraphs
        if _SPOKEN.search(text) and not _is_label(text)
    ]
    if not spoken:
        return 0.0
    return (len(spoken) - len(set(spoken))) / len(spoken)


def text_hold(
    extracted: Sequence[str], reference: str, read: Sequence[str] | None = None
) -> Hold | None:
    """Hold on lost text, then on doubled text, naming the measured figure.

    Coverage is over everything extracted; doubling only over what is ``read``,
    where given: a skipped contents page repeating every chapter title is not
    text read twice.
    """
    measured = coverage(extracted, reference)
    if measured < MIN_COVERAGE:
        return (
            f"coverage {_percent(measured)} of the text against the independent pass "
            f"(needs {_percent(MIN_COVERAGE)})",
            COVERAGE_HOLD,
        )
    return duplicates_hold(extracted if read is None else read)


def duplicates_hold(paragraphs: Sequence[str]) -> Hold | None:
    doubled = duplicate_share(paragraphs)
    if doubled > MAX_DUPLICATE_SHARE:
        return (
            f"{_percent(doubled)} of paragraphs are duplicates "
            f"(allowed {_percent(MAX_DUPLICATE_SHARE)})",
            DUPLICATES_HOLD,
        )
    return None


def measures_read(held: Hold) -> bool:
    """Whether a hold is one measured over the text that will be read (#120).

    Those are duplicates, no text, and an OCR'd book's garbage and stopword
    shares; :func:`read_hold` measures them again over the owner's edited text.
    Coverage measures the extraction against the source, and the unknown-word
    share needs the sections as they were before the lexicon, so neither is.
    """
    reason, held_on = held
    if held_on == OCR_QUALITY_HOLD:
        return _UNKNOWN_WORDS not in reason
    return held_on in (DUPLICATES_HOLD, NO_TEXT_HOLD)


def read_hold(
    sections: Sequence[ExtractedSection], book_language: str, *, ocrd: bool
) -> Hold | None:
    """The extractors' holds on what is read, measured over ``sections`` as they will be read.

    In the extractors' order: doubled paragraphs, an OCR'd book's quality, then
    no text or one section holding the book.
    """
    included = [section for section in sections if section.include]
    paragraphs = [
        block.text
        for section in included
        for block in section.blocks
        if isinstance(block, Paragraph)
    ]
    quality = ocr_hold(sections, book_language) if ocrd else None
    words = {n: words_in(section) for n, section in enumerate(included)}
    return duplicates_hold(paragraphs) or quality or _book_hold(words)


def ocr_hold(sections: Sequence[ExtractedSection], book_language: str) -> Hold | None:
    """Hold an OCR'd book on garbage characters, then on too few main-language stopwords.

    Both are measured over the included sections' spoken text, the garbage as
    :func:`review` measures a section's. A book whose language is ``und`` is
    held unless one language's stopwords reach the floor, naming both shares,
    so a garbled scan is held for its OCR, not only as unsure.
    """
    blocks = [
        block.text for section in sections if section.include for block in _spoken_blocks(section)
    ]
    text = "".join(blocks)
    if not text:
        return None
    garbage = len(_GARBAGE.findall(text)) / len(text)
    if garbage > OCR_GARBAGE_RATE:
        return (
            f"OCR quality: garbage characters {garbage * 1000:.2f} in 1,000 "
            f"(allowed {OCR_GARBAGE_RATE * 1000:.2f})",
            OCR_QUALITY_HOLD,
        )
    # Joined by spaces, as the language check joins them, so block edges never fuse words.
    found = language.measure(" ".join(blocks))
    if found.tokens == 0:
        return None
    named = {"en": ("English", found.english), "de": ("German", found.german)}
    if book_language in named:
        name, share = named[book_language]
        measured = f"{name} stopwords {_percent(share)} of {found.tokens} words"
    else:
        share = max(found.english, found.german)
        measured = found.describe()
    if share >= OCR_MIN_STOPWORD_SHARE:
        return None
    return (
        f"OCR quality: {measured} (needs {_percent(OCR_MIN_STOPWORD_SHARE)})",
        OCR_QUALITY_HOLD,
    )


def unknown_words_hold(
    before: Sequence[ExtractedSection],
    after: Sequence[ExtractedSection],
    unmeasured: Callable[[ExtractedSection], bool],
) -> Hold | None:
    """Hold an OCR'd English book when too many of its included sections are unreadable.

    ``before`` and ``after`` are the same sections either side of the unknown-word
    measure (:func:`deadwax.narrate.lexicon.measured`), the one step between them
    that excludes a section. A section still included after it counts too where
    ``unmeasured`` says so: one OCR garbled until it no longer read as English,
    which the measure therefore skipped, but whose words the lexicon would have
    excluded it for. It is counted, not excluded, so the per-section rule stays.
    """
    included = sum(1 for section in before if section.include)
    if not included:
        return None
    excluded = sum(
        1
        for was, now in zip(before, after, strict=True)
        if was.include and (not now.include or unmeasured(now))
    )
    share = excluded / included
    if share <= OCR_MAX_UNKNOWN_EXCLUDED:
        return None
    return (
        f"OCR quality: {excluded} of {included} included sections ({_percent(share)}) "
        f"{_UNKNOWN_WORDS} (allowed {_percent(OCR_MAX_UNKNOWN_EXCLUDED)})",
        OCR_QUALITY_HOLD,
    )


def review(
    sections: Sequence[ExtractedSection],
) -> tuple[tuple[ExtractedSection, ...], Hold | None]:
    """Exclude numeric-heavy sections, warn, and hold a book with no text or one huge section."""
    reviewed = [_exclude_numeric(section) for section in sections]
    included = [n for n, section in enumerate(reviewed) if section.include]
    words = {n: words_in(reviewed[n]) for n in included}
    median = statistics.median(words.values()) if words else 0
    for n in included:
        reviewed[n] = _warn(reviewed[n], words[n], median)
    for n in _out_of_order([(n, reviewed[n].title) for n in included]):
        reviewed[n] = _with_warning(reviewed[n], "chapter number out of order in the titles")
    return tuple(reviewed), _book_hold(words)


def words_in(section: ExtractedSection) -> int:
    return sum(len(_spoken(block.text)) for block in _spoken_blocks(section))


def _book_hold(words: dict[int, int]) -> Hold | None:
    total = sum(words.values())
    if total == 0:
        return (NO_TEXT_REASON, NO_TEXT_HOLD)
    largest = max(words.values())
    if total > LONG_BOOK_WORDS and largest > MAX_SECTION_SHARE * total:
        return (
            f"one section holds {_percent(largest / total)} of a {total}-word book "
            f"(allowed {_percent(MAX_SECTION_SHARE)}): the chapters were not found",
            ONE_SECTION_HOLD,
        )
    return None


def _exclude_numeric(section: ExtractedSection) -> ExtractedSection:
    if not section.include:
        return section
    # A heading is left out, so a divider section reading only "Part 1" is not a table.
    paragraphs = [block for block in section.blocks if isinstance(block, Paragraph)]
    tokens = [token for block in paragraphs for token in _spoken(block.text)]
    if not tokens:
        return section
    share = sum(1 for token in tokens if _NUMBER.match(token)) / len(tokens)
    if share <= NUMERIC_SHARE:
        return section
    reason = f"numeric-heavy: {_percent(share)} of its words are numbers"
    return replace(section, include=False, include_reason=reason)


def _warn(section: ExtractedSection, words: int, median: float) -> ExtractedSection:
    if words < SHORT_SECTION_WORDS:
        section = _with_warning(section, f"short: {words} words")
    elif median and words > LONG_SECTION_FACTOR * median:
        section = _with_warning(section, f"long: {words} words, over 5x the median {median:g}")
    text = "".join(block.text for block in _spoken_blocks(section))
    garbage = len(_GARBAGE.findall(text))
    if text and garbage / len(text) > GARBAGE_RATE:
        section = _with_warning(section, f"garbage characters: {garbage} in {len(text)}")
    return section


def _out_of_order(titles: Sequence[tuple[int, str | None]]) -> list[int]:
    """The sections whose title's number is not past the one before it of the same kind."""
    last: dict[str, int] = {}
    late: list[int] = []
    for n, title in titles:
        found = None if title is None else _NUMBERED_TITLE.match(title.strip())
        if found is None:
            continue
        kind = (found.group(1) or "").lower()
        number = _number(found.group(2) or found.group(3))
        if number is None:
            continue
        if kind in _DIVISIONS:
            last = {key: value for key, value in last.items() if key in _DIVISIONS}
        if kind in last and number <= last[kind]:
            late.append(n)
        last[kind] = number
    return late


def _number(text: str) -> int | None:
    if text.isdigit():
        return int(text)
    values = {"i": 1, "v": 5, "x": 10, "l": 50, "c": 100, "d": 500, "m": 1000}
    digits = [values[ch] for ch in text.lower()]
    total = sum(-d if d < after else d for d, after in zip(digits, [*digits[1:], 0], strict=True))
    return total if total > 0 else None


def _with_warning(section: ExtractedSection, warning: str) -> ExtractedSection:
    return replace(section, warnings=(*section.warnings, warning))


def _spoken_blocks(section: ExtractedSection) -> list[Heading | Paragraph]:
    return [block for block in section.blocks if not isinstance(block, SceneBreak)]


def _is_label(text: str) -> bool:
    return len(_spoken(text)) <= LABEL_WORDS and text.rstrip().rstrip(_CLOSERS).endswith(_END_MARKS)


def _spoken(text: str) -> list[str]:
    return [token for token in text.split() if _SPOKEN.search(token)]


def _percent(share: float) -> str:
    return f"{share * 100:.1f}%"
