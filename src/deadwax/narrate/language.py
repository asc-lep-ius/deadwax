"""A book's main language, and each section's, from the share of stopwords (#86, from #64).

The main language picks the one voice that reads the whole book (owner,
2026-11-13), so a wrong guess is a whole book read in the wrong voice. It is
decided from the text alone: the share of tokens that are English stopwords
against the share that are German ones. ``en`` or ``de`` only where that share
is at least :data:`MIN_SHARE` and at least :data:`CLEAR_RATIO` times the other;
anything else -- a French book, a Spanish one, too little text -- is ``und``,
which holds the book as "language unsure" rather than narrating it.

``dc:language`` only confirms. A book whose stopwords disagree with it is
overruled only by a wide margin, :data:`OVERRULE_RATIO`; by a narrower one it is
``und`` and held. A German book whose metadata says ``en`` is still German.

Each section records the language its own text reads as. One that differs from
the book's keeps the book's voice and is warned about. A section with too few
words to tell takes the book's language and no warning.

Format-agnostic: every extractor's sections pass through here. Every threshold
is the research's judgement, recorded in #64, to be tuned on real books.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

from deadwax.narrate.manifest import HeldOn
from deadwax.narrate.textcache import SceneBreak

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence

    from deadwax.narrate.protocols import ExtractedSection

UNSURE = "und"
MIN_SHARE = 0.15
CLEAR_RATIO = 2.0
#: How far the stopwords must beat the other language to overrule ``dc:language``.
OVERRULE_RATIO = 4.0
#: A section with fewer words than this is too short to tell.
SECTION_MIN_TOKENS = 30
UNSURE_HOLD = HeldOn(kind="language", value=UNSURE)


def _words(text: str) -> frozenset[str]:
    return frozenset(text.split())


# Words common in French and Spanish ("a", "on", "des", "es", "no") are in
# neither list, and words both languages spell alike are taken out of both.
_ENGLISH = _words(
    """
    the of and to is that it for with as his he be at by this had not are but from or
    have they which you were her she there would their we him been has when who more
    if out said what up its about into than them can only other some could these may
    then do any my now such like our over even most made after did many before must
    through where much your way well down should because each just those how too very
    here between both being under never same another while might us off since against
    i am yet upon shall ours whom why
    """
)
_GERMAN = _words(
    """
    der die und den von zu das mit sich auf für ist im dem nicht ein eine als auch er
    dass daß sie nach wird bei einer um sind noch wie einem über einen zum haben nur
    oder aber vor zur bis mehr durch sein wurde sei ich wir ihr ihm ihn mich mir dich
    dir kann schon wenn doch nun hier wieder ja nein sehr dann diese dieser dieses
    gegen weil wo unter ohne immer mein meine seine seiner hatte waren wäre würde habe
    ihre ihren seinen sondern denn keine kein nichts etwas selbst
    """
)
_SHARED = _words("in an am so was will also man war hat bin")
ENGLISH_STOPWORDS = _ENGLISH - _GERMAN - _SHARED
GERMAN_STOPWORDS = _GERMAN - _ENGLISH - _SHARED
_WORD = re.compile(r"[^\W\d_]+(?:['’][^\W\d_]+)?")
_DECLARED = {"en": "en", "eng": "en", "de": "de", "deu": "de", "ger": "de", "gsw": "de"}


@dataclass(frozen=True)
class Measure:
    """What the stopwords say about a text."""

    language: str
    english: float
    german: float
    tokens: int

    def describe(self) -> str:
        return (
            f"English stopwords {self.english * 100:.1f}%, German {self.german * 100:.1f}% "
            f"of {self.tokens} words"
        )


def measure(text: str) -> Measure:
    """The language ``text`` reads as, by a clear margin, or ``und``."""
    tokens = [token.lower() for token in _WORD.findall(text)]
    if not tokens:
        return Measure(UNSURE, 0.0, 0.0, 0)
    english = sum(1 for token in tokens if token in ENGLISH_STOPWORDS) / len(tokens)
    german = sum(1 for token in tokens if token in GERMAN_STOPWORDS) / len(tokens)
    return Measure(_winner(english, german, CLEAR_RATIO), english, german, len(tokens))


def declared(value: str | None) -> str | None:
    """``dc:language`` as ``en``, ``de``, another primary tag, or ``None`` when absent."""
    if not value:
        return None
    primary = value.strip().lower().replace("_", "-").split("-")[0]
    return _DECLARED.get(primary, primary) or None


def main_language(texts: Iterable[str], declared_as: str | None) -> tuple[str, str | None]:
    """The book's language, and why it is unsure when it is ``und``."""
    found = measure(" ".join(texts))
    if found.language == UNSURE:
        return UNSURE, f"language unsure: {found.describe()}, neither clearly ahead"
    if declared_as is None or declared_as == found.language:
        return found.language, None
    if _winner(found.english, found.german, OVERRULE_RATIO) == found.language:
        return found.language, None
    return UNSURE, (
        f"language unsure: the text leans {found.language} ({found.describe()}) "
        f"but the book declares {declared_as}"
    )


def hold(reason: str | None) -> tuple[str, HeldOn] | None:
    return None if reason is None else (reason, UNSURE_HOLD)


def label(sections: Sequence[ExtractedSection], book_language: str) -> tuple[ExtractedSection, ...]:
    """Each section's own language; an included one differing from the book's is warned."""
    return tuple(_label(section, book_language) for section in sections)


def _label(section: ExtractedSection, book_language: str) -> ExtractedSection:
    text = " ".join(b.text for b in section.blocks if not isinstance(b, SceneBreak))
    found = measure(text)
    if found.tokens < SECTION_MIN_TOKENS:
        return replace(section, language=book_language)
    section = replace(section, language=found.language)
    if not section.include or book_language == UNSURE or found.language == book_language:
        return section
    warning = (
        f"language: reads as {found.language}, not the book's {book_language}; "
        f"read in the {book_language} voice"
    )
    return replace(section, warnings=(*section.warnings, warning))


def _winner(english: float, german: float, ratio: float) -> str:
    if english >= MIN_SHARE and english >= ratio * german:
        return "en"
    if german >= MIN_SHARE and german >= ratio * english:
        return "de"
    return UNSURE
