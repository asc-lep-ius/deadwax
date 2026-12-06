"""Make a section's text sayable: the one place text becomes what the engine speaks (#65).

:func:`normalise` takes the text cache's blocks and returns them, kind for kind,
as a person would read them aloud. Pure and deterministic: the same blocks and
language always give the same blocks back, and normalising twice changes
nothing. Extraction applies it before caching, so the cached text is exactly
what is spoken and what an owner's edit starts from.

The rules, numbered as #65 numbers them (#87 shipped 1-4, 6 and 9-11; #88 5, 7,
8 and rule 4's numerals):

1. Superscript digits after a word -- footnote markers -- are removed. After a
   number, a unit or a variable ("80 m²", "mc²", "10⁻³") they are content, and
   are kept, and the number before one stays digits for the engine.
2. A paragraph's source line breaks are joined. A line-end hyphen is joined
   when the next line starts lowercase, so "Ost-\\nWest" keeps it, or, in an
   English section, when Kokoro's lexicon knows the joined word (#89). Without
   the lexicon the lowercase test alone decides.
3. Soft hyphens and zero-width characters go, and NFKC undoes ligatures and
   turns a no-break space into a space.
4. A heading ends in terminal punctuation, and an all-caps one becomes title
   case. A Roman numeral after "Chapter", "Teil" and the like, or one standing
   at the heading's start before a full stop or a colon, is spoken: "Chapter
   IV" reads "Chapter four". A lone "I" is a numeral only after such a word.
5. Numbers, years, currency, ordinals and dates are spoken by
   :mod:`deadwax.narrate.numbers` (#88); a shape it does not know stays digits.
6. Curly, low and angle quotes become plain ones.
9. Dashes and ellipses become a pause: a comma, or a full stop at the end of a
   block. Punctuation already standing beside one is the pause.
10. A drop cap split from its word is rejoined, in the paragraph that opens a
    section or follows a heading or a scene break, where drop caps are set.
7. Author-year citations in parentheses, bracketed numeric citations, URLs,
   DOIs and e-mail addresses are removed. Only those shapes: "(1969)", "(see
   Fig. 2)" and "[sic]" are prose and stay.
8. The EN and DE abbreviation lists are expanded: "z. B." reads "zum Beispiel".
11. A section holding code or maths is warned about by :func:`warnings`:
    extraction reads it as text.

Whatever comes back still reads back from the text cache as the same blocks: a
paragraph that normalises to the scene-break mark is a scene break, and one that
would start with the heading mark loses the space after it.

:data:`NORMALISER_VERSION` digests this module's source, the number speller's,
the lexicon module's (its stem rule and floor decide what is read, #113), the
Roman numeral pattern it borrows and the Unicode tables Python carries, so changing any rule,
or any table a rule reads, changes the version recorded in a book's
``versions.normaliser``. A new version reaches a book already extracted only
through ``narrate --redo``. :func:`version_with` adds the digest of the
lexicon rule 2 read, when it read one.
"""

from __future__ import annotations

import hashlib
import re
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from deadwax.narrate import lexicon as lexicons
from deadwax.narrate import numbers
from deadwax.narrate.checks import ROMAN_NUMERAL
from deadwax.narrate.textcache import HEADING_MARK, SCENE_BREAK_MARK, Heading, Paragraph, SceneBreak

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from deadwax.narrate.lexicon import Lexicon
    from deadwax.narrate.textcache import Block


_SPELLER_SOURCE = Path(numbers.__file__).read_bytes()
_LEXICON_SOURCE = Path(lexicons.__file__).read_bytes()


def version_of(
    source: bytes,
    roman: str = ROMAN_NUMERAL,
    unicode: str = unicodedata.unidata_version,
    speller: bytes = _SPELLER_SOURCE,
    lexicon_rule: bytes = _LEXICON_SOURCE,
) -> str:
    """The normaliser version these inputs make: a change to any of them moves it."""
    digest = hashlib.sha256(source)
    for module in (speller, lexicon_rule):
        digest.update(b"\0" + module)
    for borrowed in (roman, unicode):
        digest.update(b"\0" + borrowed.encode())
    return "speech-" + digest.hexdigest()[:12]


NORMALISER_VERSION = version_of(Path(__file__).read_bytes())


def version_with(lexicon: Lexicon | None) -> str:
    """The version normalising with ``lexicon`` records: rule 2 reads it, so its digest counts."""
    return NORMALISER_VERSION if lexicon is None else f"{NORMALISER_VERSION}+{lexicon.digest}"


# --- rule 1: footnote markers --------------------------------------------------

_SUPERSCRIPT = "\u2070\u00b9\u00b2\u00b3\u2074-\u2079\u207a\u207b"
_SUPERSCRIPTS = re.compile(rf"\s*[{_SUPERSCRIPT}]+")
_SUPERSCRIPT_RUN = re.compile(rf"([{_SUPERSCRIPT}]+)")
#: What a footnote marker follows: nothing, a word of three letters or more, or punctuation.
_MARKED = re.compile(r"(?:^|[^\W\d_]{3,}|[.,;:!?\"')\]\u2019\u201d])$")

# --- rule 2: line breaks ---------------------------------------------------------

#: A word broken at a line end, by a hyphen, a Unicode hyphen or a soft hyphen.
_BROKEN = re.compile(r"(?<=\w)[-\u2010\u00ad][ \t]*\r?\n\s*(?=\w)")
#: Whole runs of letters either side of the break, so "mid-\\n1960s" names no word.
_WORD_BEFORE = re.compile(r"(?<!\w)[^\W\d_]+$")
_WORD_AFTER = re.compile(r"[^\W\d_]+(?!\w)")

# --- rule 3: invisible characters ------------------------------------------------

_INVISIBLE = dict.fromkeys(map(ord, "\u00ad\u200b\u200c\u200d\u2060\ufeff"))

# --- rule 6: quotes --------------------------------------------------------------

_QUOTES = str.maketrans(
    {
        **dict.fromkeys("\u2018\u2019\u201a\u201b\u2039\u203a", "'"),
        **dict.fromkeys("\u201c\u201d\u201e\u201f\u00ab\u00bb", '"'),
    }
)

# --- rule 9: dashes and ellipses -------------------------------------------------

#: An em dash, a horizontal bar, a double hyphen, or a spaced en dash: a pause.
_DASH = re.compile(r"\s*(?:\u2014|\u2015|--+)\s*|\s+\u2013\s+|\s+\u2013(?=\s*$)")
#: An unspaced en dash between letters joins them as a hyphen would.
_JOINING_EN_DASH = re.compile(r"(?<=[^\W\d_])\u2013(?=[^\W\d_])")
_ELLIPSIS = re.compile(r"\s*(?:\.\s*){3,}|\s*\u2026")
_BRACKETS = ")]"
_STRAIGHT_QUOTES = "\"'"
_PUNCTUATION = ",.;:!?"

# --- rule 10: drop caps ----------------------------------------------------------

_DROP_CAP = re.compile(r"^([\"'(]?)([^\W\d_])\s+([^\W\d_]+)")
#: Letters that are words alone, so "I said" and "A man" are never joined.
_ONE_LETTER_WORDS = {"en": frozenset("AIO"), "de": frozenset("O")}
_ANY_ONE_LETTER_WORD = frozenset("AIO")

# --- rule 4: headings ------------------------------------------------------------

_ROMAN = re.compile(ROMAN_NUMERAL, re.IGNORECASE)
_WORD_PART = re.compile(r"[^\W\d_]+(?:'[^\W\d_]+)?")
_TERMINAL = ".!?"
_NUMBERED_BY = "chapter|part|book|section|volume|act|kapitel|teil|buch|band|abschnitt|akt"
_HEADING_NUMERAL = re.compile(
    rf"(?P<lead>\b(?i:{_NUMBERED_BY})\s+)?(?<![\w'])(?P<numeral>[MDCLXVI]+|[mdclxvi]+)\b(?!')"
)
#: Single letters that number lettered parts ("Part C", "D. Discussion") more often than
#: they number anything as a Roman numeral; I, V and X are read as numerals.
_LETTERED = "CDLM"
_ROMAN_VALUES = {"i": 1, "v": 5, "x": 10, "l": 50, "c": 100, "d": 500, "m": 1000}

# --- rule 7: citations and links -------------------------------------------------

_UPPER = "A-Z\u00c0-\u00d6\u00d8-\u00de"
#: Capitalised words that open a dated parenthesis in prose rather than a citation.
_NOT_AUTHORS = (
    "January|February|March|April|May|June|July|August|September|October|November|December"
    "|Januar|Februar|März|Juni|Juli|Oktober|Dezember|Spring|Summer|Autumn|Fall|Winter"
    "|Frühling|Sommer|Herbst|AD|BC|BCE|CE|Circa|Ca|Born|Died|Geboren|Gestorben"
    # German capitalises every noun, so a dated noun in German prose has an author's shape.
    "|Mai|Jänner|Frühjahr|Anfang|Mitte|Ende|Stand|Jahr|Jahre|Weihnachten|Ostern"
)
_NAME = (
    rf"(?:(?:van|von|de|der|den|du|da|di|le|la)\s+)*"
    rf"(?!(?:{_NOT_AUTHORS})\b)[{_UPPER}](?:[^\W\d_]|['\-])*"
)
_AUTHORS = rf"{_NAME}(?:\s*(?:,|&|\band\b|\bund\b)\s*{_NAME})*(?:\s+et\s+al\.?)?"
_YEAR = r"(?:1[5-9]\d\d|20\d\d)[a-z]?|n\.\s?d\.|o\.\s?J\."
_PAGES = r"\d+(?:\s*[-\u2013]\s*\d+)?(?:\s*ff?\.)?"
_LOCATOR = rf",?\s*(?:pp?\.|S\.|ch\.|chap\.|Kap\.)\s*{_PAGES}"
_PREFIX = r"(?:see(?:\s+also)?|cf\.|e\.\s?g\.,?|vgl\.|siehe)\s+"
_ENTRY = rf"(?:{_PREFIX})?{_AUTHORS},?\s+(?:{_YEAR})(?:\s*,\s*(?:{_YEAR}))*(?:{_LOCATOR})?"
_AUTHOR_YEAR = re.compile(rf"\s*\(\s*{_ENTRY}(?:\s*;\s*{_ENTRY})*\s*\)")
_NUMBERED_CITATION = re.compile(r"\s*\[\d+(?:\s*[,\u2013-]\s*\d+)*\]")
_LINK = re.compile(
    r"(?P<space>\s*)(?P<open>\(\s*)?(?P<link>"
    r"(?i:(?:https?|ftp)://|www\.)[^\s<>\"]+"
    r"|(?i:doi:\s*)?10\.\d{4,9}/[^\s<>\"]+"
    # Bounded, as an address's local part is, so a long token is not rescanned from each start.
    r"|[\w.+-]{1,64}@[\w-]+(?:\.[\w-]+)+)"
)
#: Punctuation a link ends beside rather than holds.
_LINK_TAIL = ".,;:!?)]'\""

# --- rule 8: abbreviations -------------------------------------------------------


@dataclass(frozen=True)
class _Abbreviation:
    pattern: re.Pattern[str]
    spoken: str
    #: Whether it can end a sentence, and so keep a full stop there.
    final: bool = False


def _abbreviation(pattern: str, spoken: str, *, final: bool = False) -> _Abbreviation:
    return _Abbreviation(re.compile(rf"(?<![\w.]){pattern}"), spoken, final)


_ABBREVIATIONS = {
    "en": (
        _abbreviation(r"[Ee]\.\s?g\.", "for example"),
        _abbreviation(r"[Ii]\.\s?e\.", "that is"),
        _abbreviation(r"etc\.", "et cetera", final=True),
        _abbreviation(r"Dr\.", "Doctor"),
        _abbreviation(r"Mrs\.", "Missus"),
        _abbreviation(r"Mr\.", "Mister"),
        _abbreviation(r"St\.(?=\s+[A-Z])", "Saint"),
        _abbreviation(r"St\.", "Street", final=True),
        _abbreviation(r"No\.(?=\s*\d)", "number"),
    ),
    "de": (
        _abbreviation(r"[Zz]\.\s?B\.", "zum Beispiel"),
        _abbreviation(r"[Dd]\.\s?h\.", "das heißt"),
        _abbreviation(r"usw\.", "und so weiter", final=True),
        _abbreviation(r"bzw\.", "beziehungsweise"),
        _abbreviation(r"[Cc]a\.", "zirka"),
        _abbreviation(r"Nr\.", "Nummer"),
        _abbreviation(r"S\.(?=\s*\d)", "Seite"),
        _abbreviation(r"[Uu]\.\s?a\.", "unter anderem", final=True),
        _abbreviation(r"[Vv]gl\.", "vergleiche"),
    ),
}
#: What follows an abbreviation that ended its sentence.
_SENTENCE_START = re.compile(r"\s*(?:$|[\"']?[A-Z\u00c0-\u00de])")

# --- rule 11: code and maths -----------------------------------------------------

_CODE_SYMBOLS = frozenset("{}[]<>=;_\\|#$&^~`")
#: The share of a paragraph's visible characters that are code symbols, past which it is code.
CODE_SHARE = 0.08
_CODE_MIN_CHARACTERS = 12
#: Common in prose (a plus, a less-than) and so not by themselves a sign of maths.
_PROSE_MATH = frozenset("+<=>|~\u00ac\u00b1\u00d7\u00f7\u2212\u2044\u2215")
#: Arrows are maths symbols to Unicode, and in prose only arrows.
_ARROWS = range(0x2190, 0x2200)


#: Enough for any text the fuzzing found; each pass only ever removes or merges.
MAX_PASSES = 8


def normalise(
    blocks: Sequence[Block], language: str, lexicon: Lexicon | None = None
) -> tuple[Block, ...]:
    """``blocks`` as speech wants them, kind for kind; a block left with no text is dropped.

    ``lexicon`` is Kokoro's, read by rule 2 in an English section only.
    """
    known = lexicon if language == lexicons.LANGUAGE else None
    spoken: list[Block] = []
    opening = True
    for block in blocks:
        if isinstance(block, SceneBreak):
            spoken.append(block)
        elif isinstance(block, Heading):
            # Cased before it is spoken, so "CHAPTER 4" is still all capitals.
            if text := _heading(_text(block.text, None, known), language):
                spoken.append(Heading(text))
        else:
            text = _text(block.text, language, known)
            if opening and (joined := _drop_cap(text, language)) != text:
                # A word rejoined is a new word for the rules to see: "B fi²" is "Bfi".
                text = _text(joined, language)
            spoken.extend(_paragraph(text))
        opening = not isinstance(block, Paragraph)
    return tuple(spoken)


def warnings(blocks: Sequence[Block]) -> tuple[str, ...]:
    """Rule 11: what a section holds that extraction read as text but a person would not."""
    kinds = [_kind_of(block.text) for block in blocks if not isinstance(block, SceneBreak)]
    found = [kind for kind in kinds if kind is not None]
    if not found:
        return ()
    kinds = " and ".join(sorted(set(found)))
    return (f"{kinds}: {len(found)} block(s) read aloud as text",)


def _paragraph(text: str) -> tuple[Block, ...]:
    """``text`` as the cache can hold it: never read back as a heading or a scene break."""
    if text == SCENE_BREAK_MARK:
        return (SceneBreak(),)
    while text.startswith(HEADING_MARK):
        text = HEADING_MARK.strip() + text[len(HEADING_MARK) :].lstrip()
    return (Paragraph(text),) if text else ()


def _text(raw: str, language: str | None, lexicon: Lexicon | None = None) -> str:
    # A rule can change what another one sees -- a dash turned into a comma makes
    # the superscript after it a footnote marker -- so the rules run until they
    # change nothing, which is what lets normalising twice change nothing.
    text = _once(raw, language, lexicon)
    for _ in range(MAX_PASSES):
        if (again := _once(text, language, lexicon)) == text:
            break
        text = again
    return text


def _once(raw: str, language: str | None, lexicon: Lexicon | None) -> str:
    text = _BROKEN.sub(lambda match: _join_broken(match, lexicon), raw)
    text = text.translate(_INVISIBLE).translate(_QUOTES)
    text = _until_stable(_SUPERSCRIPTS, _footnote, text)
    text = " ".join(_nfkc(text).split())
    text = _until_stable(_ELLIPSIS, _pause, text)
    text = _JOINING_EN_DASH.sub("-", text)
    text = _until_stable(_DASH, _pause, text)
    text = _unreferenced(text)
    if language is not None:
        text = _spoken(text, language)
    return _tidy(text)


def _unreferenced(text: str) -> str:
    """Rule 7, before rules 8 and 5, so a citation's year and page are never spoken."""
    text = _until_stable(_AUTHOR_YEAR, lambda _: "", text)
    text = _NUMBERED_CITATION.sub("", text)
    return _LINK.sub(_unlink, text)


def _spoken(text: str, language: str) -> str:
    """Rules 8 and 5."""
    for abbreviation in _ABBREVIATIONS.get(language, ()):
        text = abbreviation.pattern.sub(lambda match, a=abbreviation: _expand(match, a), text)
    return numbers.speak(text, language)


def _unlink(match: re.Match[str]) -> str:
    link = match.group("link")
    kept = link.rstrip(_LINK_TAIL)
    tail = link[len(kept) :]
    # A link that holds its own brackets keeps them: ".../X_(y)" ends in ")".
    while tail.startswith(")") and kept.count("(") > kept.count(")"):
        kept, tail = kept + ")", tail[1:]
    opened = match.group("open")
    if opened and tail.startswith(")"):
        return tail[1:]
    if opened:
        return match.group("space") + opened + tail
    return tail


def _expand(match: re.Match[str], abbreviation: _Abbreviation) -> str:
    spoken = abbreviation.spoken
    if match.group(0)[0].isupper() and spoken[0].islower():
        spoken = spoken[0].upper() + spoken[1:]
    following = match.string[match.end() :]
    if abbreviation.final and _SENTENCE_START.match(following):
        return spoken + "."
    return spoken


def _footnote(match: re.Match[str]) -> str:
    return "" if _MARKED.search(match.string[: match.start()]) else match.group(0)


def _nfkc(text: str) -> str:
    """NFKC, except that a superscript rule 1 kept stays raised: it is content."""
    pieces = _SUPERSCRIPT_RUN.split(text)
    return "".join(
        piece if odd else unicodedata.normalize("NFKC", piece)
        for odd, piece in zip([n % 2 == 1 for n in range(len(pieces))], pieces, strict=True)
    )


def _join_broken(match: re.Match[str], lexicon: Lexicon | None) -> str:
    following = match.string[match.end()]
    if following.islower():
        return ""
    if lexicon is not None and (word := _joined(match)) is not None and lexicon.knows(word):
        return ""
    return "-" if match.group(0)[0] != "\u00ad" else ""


def _joined(match: re.Match[str]) -> str | None:
    """The word a line-end hyphen broke, as it would read joined; None beside a digit."""
    before = _WORD_BEFORE.search(match.string, 0, match.start())
    after = _WORD_AFTER.match(match.string, match.end())
    if before is None or after is None:
        return None
    return before.group(0) + after.group(0)


def _until_stable(
    pattern: re.Pattern[str], replace: Callable[[re.Match[str]], str], text: str
) -> str:
    # Each pass that changes anything removes a dash, an ellipsis or a superscript,
    # so this ends. One pass is not enough: every match in a pass is judged against
    # the text as it stood before the pass.
    while (changed := pattern.sub(replace, text)) != text:
        text = changed
    return text


def _pause(match: re.Match[str]) -> str:
    before = match.string[: match.start()].rstrip()
    after = match.string[match.end() :].lstrip()
    if not before or before[-1] in _PUNCTUATION:
        return " " if before and after else ""
    closing = _closing(after)
    beyond = after[len(closing) :].lstrip()
    if beyond and beyond[0] in _PUNCTUATION:
        # "What--?" or "Ich ...", sagte er: the mark already there is the pause.
        return ""
    mark = "," if beyond else "."
    return mark if closing or not after else f"{mark} "


def _closing(after: str) -> str:
    """The closing quotes and brackets ``after`` starts with. A straight quote before a
    letter or a digit opens the next quotation rather than closing this one."""
    for n, character in enumerate(after):
        following = after[n + 1 : n + 2]
        closes = character in _BRACKETS or (
            character in _STRAIGHT_QUOTES and not following.isalnum()
        )
        if not closes:
            return after[:n]
    return after


def _tidy(text: str) -> str:
    text = re.sub(r"\s+([,.])", r"\1", text)
    text = re.sub(r"[,.]{2,}", lambda run: "." if "." in run.group(0) else ",", text)
    return " ".join(text.split())


def _drop_cap(text: str, language: str) -> str:
    match = _DROP_CAP.match(text)
    if match is None:
        return text
    quote, letter, rest = match.groups()
    words = _ONE_LETTER_WORDS.get(language, _ANY_ONE_LETTER_WORD)
    if not letter.isupper() or not rest.islower() or letter in words:
        return text
    return f"{quote}{letter}{rest}{text[match.end() :]}"


def _heading(text: str, language: str) -> str:
    letters = [character for character in text if character.isalpha()]
    if letters and all(character.isupper() for character in letters):
        text = _WORD_PART.sub(_title_word, text)
    if not (text := _text(text, language)):
        return text
    # Numerals are read once the ending is known, "D," being "D." and so five hundred;
    # and the full stop added can finish an abbreviation: "Mr" becomes "Mr.", "Mister".
    text = _HEADING_NUMERAL.sub(lambda match: _numeral(match, language), _ended(text))
    return _ended(_text(text, language))


def _ended(text: str) -> str:
    ended = text.rstrip(",;: ")
    return ended if ended[-1:] in tuple(_TERMINAL) else ended + "."


def _title_word(match: re.Match[str]) -> str:
    word = match.group(0)
    if _ROMAN.fullmatch(word):
        return word
    return word[0] + word[1:].lower()


def _numeral(match: re.Match[str], language: str) -> str:
    lead, numeral = match.group("lead"), match.group("numeral")
    after = match.string[match.end() : match.end() + 1]
    alone = match.start() == 0 and after in ("", ".", ":") and numeral.isupper()
    if not _ROMAN.fullmatch(numeral) or not (lead or (alone and numeral != "I")):
        return match.group(0)
    if len(numeral) == 1 and numeral.upper() in _LETTERED:
        return match.group(0)
    spoken = numbers.cardinal(_roman_value(numeral), language)
    if spoken is None:
        return match.group(0)
    return f"{lead}{spoken}" if lead else spoken[0].upper() + spoken[1:]


def _roman_value(numeral: str) -> int:
    values = [_ROMAN_VALUES[letter] for letter in numeral.lower()]
    return sum(
        -value if value < following else value
        for value, following in zip(values, [*values[1:], 0], strict=True)
    )


def _kind_of(text: str) -> str | None:
    if any(_is_maths(character) for character in text):
        return "maths"
    visible = [character for character in text if not character.isspace()]
    if len(visible) < _CODE_MIN_CHARACTERS:
        return None
    symbols = sum(character in _CODE_SYMBOLS for character in visible)
    return "code" if symbols / len(visible) > CODE_SHARE else None


def _is_maths(character: str) -> bool:
    return (
        unicodedata.category(character) == "Sm"
        and character not in _PROSE_MATH
        and ord(character) not in _ARROWS
    )
