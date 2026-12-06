"""Kokoro's own English lexicon, and the share of a section's words it does not know (#65).

On sherpa-onnx 1.13.8 Kokoro speaks a word missing from ``lexicon-us-en.txt``
through espeak-ng, so its pronunciation is a guess. A section dense with such
words -- a glossary that got through, OCR noise -- is a sign extraction went
wrong, so each English section's unknown-word rate is measured after
normalisation and stored on the section: over :data:`EXCLUDE_ABOVE` the section
is excluded, naming the rate, and over :data:`WARN_ABOVE` it is warned about.

Two things keep the rate a measure of failed extraction rather than of ordinary
prose (#113). The lexicon lists stems and few of their inflections -- it has
"open" and "city" but not "opened" or "cities" -- so an inflection whose stem it
knows counts as known (:func:`stems`). And a section under :data:`EXCLUDE_MIN_WORDS`
is warned about, never excluded, however high its rate: one name in a short
opener is not a glossary.

The lexicon is the pinned Kokoro model's, fetched into ``cache/tts/`` by the
engines issue (#63), so the measure is the engine's own. Without it the rate is
``None`` with a warning, never guessed, and rule 2 of
:mod:`deadwax.narrate.speech` falls back to "the next line starts lowercase".
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

from deadwax.narrate.textcache import SceneBreak

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence
    from pathlib import Path

    from deadwax.narrate.protocols import ExtractedSection
    from deadwax.narrate.textcache import Block

#: The directory ``kokoro-multi-lang-v1_0.tar.bz2`` unpacks to, inside ``cache/tts/`` (#63).
KOKORO_MODEL_DIR = "kokoro-multi-lang-v1_0"
LEXICON_FILE = "lexicon-us-en.txt"
#: The section language the lexicon measures; any other is not measured.
LANGUAGE = "en"
EXCLUDE_ABOVE = 0.03
WARN_ABOVE = 0.01
#: Below this many words a section over :data:`EXCLUDE_ABOVE` is warned about, not excluded.
EXCLUDE_MIN_WORDS = 300
NOT_MEASURED = f"unknown words not measured: no Kokoro lexicon in cache/tts/{KOKORO_MODEL_DIR}"

#: A word as the lexicon spells one: letters, joined by apostrophes. A hyphen splits.
_WORD = re.compile(r"[^\W\d_]+(?:'[^\W\d_]+)*")
_POSSESSIVE = "'s"
#: An inflection's ending, and what its stem may end in instead: "cities" is
#: "city", "realized" is "realize", "opened" is "open".
_INFLECTIONS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("ies", ("y",)),
    ("ied", ("y",)),
    ("es", ("", "e")),
    ("s", ("",)),
    ("ed", ("", "e")),
    ("ing", ("", "e")),
)
#: A stem shorter than this is never tried, so "as" is never "a" said with an s.
_MIN_STEM = 3


class LexiconError(Exception):
    """The lexicon file is there but cannot be read as one."""


@dataclass(frozen=True)
class Lexicon:
    """The words Kokoro has a pronunciation for, case-folded, and a digest of the file."""

    words: frozenset[str]
    digest: str

    @classmethod
    def parse(cls, data: bytes) -> Lexicon:
        """One entry per line: the word, then its phonemes, separated by whitespace."""
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise LexiconError(f"{LEXICON_FILE} is not UTF-8: {exc}") from exc
        words = frozenset(
            line.split(maxsplit=1)[0].casefold() for line in text.splitlines() if line.strip()
        )
        return cls(words=words, digest=hashlib.sha256(data).hexdigest()[:12])

    def knows(self, word: str) -> bool:
        folded = word.casefold()
        # "lamp's" is "lamp" said with an s; the lexicon lists few possessives.
        bare = folded.removesuffix(_POSSESSIVE)
        return any(form in self.words for form in (folded, bare, *stems(bare)))


def stems(word: str) -> tuple[str, ...]:
    """The stems ``word`` may be an inflection of, most likely first; none for a bare stem.

    A doubled consonant before the ending is undoubled too: "stopped" is "stop".
    """
    found: list[str] = []
    for ending, replacements in _INFLECTIONS:
        if not word.endswith(ending):
            continue
        root = word.removesuffix(ending)
        if len(root) < _MIN_STEM:
            continue
        found.extend(root + each for each in replacements)
        if len(root) > _MIN_STEM and root[-1] == root[-2] and root[-1] not in "aeiou":
            found.append(root[:-1])
    return tuple(found)


def lexicon_path(tts: Path) -> Path:
    return tts / KOKORO_MODEL_DIR / LEXICON_FILE


def find(tts: Path) -> Lexicon | None:
    """The lexicon in ``tts``, or None when the Kokoro model has not been fetched."""
    try:
        data = lexicon_path(tts).read_bytes()
    except FileNotFoundError:
        return None
    return Lexicon.parse(data)


def words(blocks: Iterable[Block]) -> list[str]:
    """The words a section speaks, headings included: a scene break says none."""
    return [
        word
        for block in blocks
        if not isinstance(block, SceneBreak)
        for word in _WORD.findall(block.text)
    ]


def unknown_word_rate(blocks: Sequence[Block], lexicon: Lexicon) -> float:
    """The share of the words in ``blocks`` that ``lexicon`` does not know; 0 with no words."""
    spoken = words(blocks)
    if not spoken:
        return 0.0
    unknown = sum(1 for word in spoken if not lexicon.knows(word))
    return round(unknown / len(spoken), 4)


def measured(section: ExtractedSection, lexicon: Lexicon | None) -> ExtractedSection:
    """``section`` with its rate, excluded or warned about as the rate says.

    Only an English section is measured, and only an included one is excluded
    or warned about: a section already left out keeps the reason it has.
    """
    if section.language != LANGUAGE:
        return replace(section, unknown_word_rate=None)
    if lexicon is None:
        return replace(section, unknown_word_rate=None, warnings=(*section.warnings, NOT_MEASURED))
    rate = unknown_word_rate(section.blocks, lexicon)
    section = replace(section, unknown_word_rate=rate)
    if not section.include:
        return section
    reason = f"unknown words {rate * 100:.1f}%"
    if excludes(rate, len(words(section.blocks))):
        return replace(section, include=False, include_reason=reason)
    if rate > WARN_ABOVE:
        warning = f"{reason}: spoken through espeak-ng's guess"
        return replace(section, warnings=(*section.warnings, warning))
    return section


def excludes(rate: float, spoken: int) -> bool:
    """Whether ``spoken`` words at ``rate`` unknown are excluded rather than warned of."""
    return rate > EXCLUDE_ABOVE and spoken >= EXCLUDE_MIN_WORDS
