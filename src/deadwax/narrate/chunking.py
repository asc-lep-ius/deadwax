"""A part's text as the engine is handed it: whole sentences, packed to the engine's limit.

#66's step 3. Each paragraph or heading is split into sentences by a stdlib
splitter that knows the EN and DE abbreviations, and whole sentences are packed
into chunks of at most :data:`CHUNK_CHARACTERS` for the book's engine. Kokoro's
limit is in phonemes (about 250 of a hard 510); characters stand in for them
here, which errs short, since English spells most phonemes with at least one
letter.

A sentence longer than the limit is split at clause punctuation, then at
words, and never truncated: every word goes to the engine. A sentence of one
or two words ("Huh!") is merged into a neighbour in its block, because models
swallow a lone short line (ebook2audiobook#2058); a block that is nothing but
one such sentence, a heading such as "Chapter 1.", is spoken alone.

The normaliser has already spelled most abbreviations out by the time text
reaches here; the lists below are for the ones it leaves, and for text it
never saw. The EN and DE lists are one list, so a book never splits after an
abbreviation of its other language either.

Each chunk carries the silence that goes before it, from #66's step 4 table.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING

from deadwax.narrate.textcache import Heading, SceneBreak

if TYPE_CHECKING:
    from collections.abc import Iterator, Mapping, Sequence

    from deadwax.narrate.parts import Piece
    from deadwax.narrate.textcache import Block

CHUNK_CHARACTERS = {"kokoro": 250, "supertonic": 300}

#: Seconds of silence before a chunk, by what lies between it and the one before.
SENTENCE_PAUSE = 0.3
PARAGRAPH_PAUSE = 0.7
HEADING_PAUSE = 1.0
SCENE_BREAK_PAUSE = 1.2
SECTION_PAUSE = 2.0

#: A run of sentence-ending marks and the closing quotes or brackets after it.
_SENTENCE_MARK = re.compile(r"[.!?…]+[\"'”’»«)\]]*(?=\s)")
#: Clause punctuation an oversized sentence is split after.
_CLAUSE_END = re.compile(r"(?<=[,;:—–])\s+")
#: Opening quotes or brackets before the first letter of what follows a mark.
_LEADING_PUNCTUATION = "\"'“‘„«»([¡¿"

#: Abbreviations that never end a sentence, without their final full stop.
_ABBREVIATIONS = (
    # English
    "Mr",
    "Mrs",
    "Ms",
    "Dr",
    "Prof",
    "St",
    "Jr",
    "Sr",
    "Mt",
    "Capt",
    "Col",
    "Gen",
    "Lt",
    "Sgt",
    "Rev",
    "Hon",
    "vs",
    r"e\.\s?g",
    r"i\.\s?e",
    "cf",
    "No",
    "Fig",
    "Vol",
    "Ch",
    "approx",
    # German
    r"[Zz]\.\s?B",
    r"[Dd]\.\s?h",
    r"[Zz]\.\s?T",
    "bzw",
    "[Cc]a",
    "Nr",
    "S",
    "vgl",
    "Vgl",
    "Hr",
    "Fr",
    "Hrsg",
    "evtl",
    "ggf",
    "inkl",
    "sog",
    "bzgl",
    "Str",
    "Jh",
    "Mio",
    "Mrd",
    "Abb",
    "Bd",
    "Kap",
    "Tel",
)
#: Abbreviations that may end a sentence: one ends it when a capital follows.
_FINAL_ABBREVIATIONS = ("etc", "usw", r"[Uu]\.\s?a", r"[Uu]\.\s?ä", r"[Oo]\.\s?ä")
_NEVER_FINAL = re.compile(rf"(?<![\w.'’])(?:{'|'.join(_ABBREVIATIONS)}|[A-ZÄÖÜa-zäöü])\.$")
_MAYBE_FINAL = re.compile(rf"(?<![\w.])(?:{'|'.join(_FINAL_ABBREVIATIONS)})\.$")

#: A sentence of at most this many words is merged into a neighbour.
SHORT_SENTENCE_WORDS = 2


@dataclass(frozen=True)
class Chunk:
    """One call to the engine, and the silence to put before what it says."""

    text: str
    pause: float
    section: int


def sentences(text: str) -> list[str]:
    """``text`` split after each full stop, question or exclamation mark that ends a sentence.

    A mark followed by a lower-case letter ends nothing (``"Wait!" she said``),
    and neither does a full stop after a known abbreviation or an initial.
    """
    text = text.strip()
    found: list[str] = []
    start = 0
    for mark in _SENTENCE_MARK.finditer(text):
        if _ends_sentence(text, start, mark):
            found.append(text[start : mark.end()])
            start = mark.end()
    found.append(text[start:])
    return [sentence.strip() for sentence in found if sentence.strip()]


def _ends_sentence(text: str, start: int, mark: re.Match[str]) -> bool:
    following = text[mark.end() :].lstrip().lstrip(_LEADING_PUNCTUATION)
    if not following or following[0].islower():
        return not following
    if not mark.group().startswith("."):
        return True
    before = text[start : mark.start() + 1]
    return not _NEVER_FINAL.search(before) or bool(_MAYBE_FINAL.search(before))


def merge_short(sentences_: Sequence[str]) -> list[str]:
    """Each sentence of one or two words joined to the one before it, or else after it."""
    merged: list[str] = []
    waiting = ""
    for sentence in sentences_:
        if waiting:
            sentence = f"{waiting} {sentence}"
            waiting = ""
        if len(sentence.split()) > SHORT_SENTENCE_WORDS:
            merged.append(sentence)
        elif merged:
            merged[-1] = f"{merged[-1]} {sentence}"
        else:
            waiting = sentence
    if waiting:
        merged.append(waiting)
    return merged


def split_long(sentence: str, limit: int) -> list[str]:
    """A sentence over ``limit`` cut at clause punctuation, then at words; never shortened.

    The pieces, joined with single spaces, are the sentence's own words in
    order. A word longer than ``limit`` is sent whole.
    """
    if len(sentence) <= limit:
        return [sentence]
    clauses: list[str] = []
    for clause in _CLAUSE_END.split(sentence):
        clauses.extend(pack(clause.split(), limit) if len(clause) > limit else [clause])
    return merge_short(pack(clauses, limit))


def pack(sentences_: Sequence[str], limit: int) -> list[str]:
    """Whole sentences joined into chunks of at most ``limit`` characters where they fit."""
    chunks: list[str] = []
    for sentence in sentences_:
        if chunks and len(chunks[-1]) + 1 + len(sentence) <= limit:
            chunks[-1] = f"{chunks[-1]} {sentence}"
        else:
            chunks.append(sentence)
    return chunks


def chunks(
    pieces: Sequence[Piece], texts: Mapping[int, Sequence[Block]], engine: str
) -> Iterator[Chunk]:
    """Every chunk a part speaks, in order, each with the pause before it."""
    limit = CHUNK_CHARACTERS.get(engine)
    if limit is None:
        raise ValueError(f"no chunk limit for engine {engine!r}")
    pause = 0.0
    spoken = False
    previous_section: int | None = None
    for piece in pieces:
        if previous_section is not None and piece.section != previous_section:
            pause = max(pause, SECTION_PAUSE)
        previous_section = piece.section
        for block in texts[piece.section][piece.start : piece.end]:
            if isinstance(block, SceneBreak):
                pause = max(pause, SCENE_BREAK_PAUSE)
                continue
            for index, text in enumerate(_block_chunks(block.text, limit)):
                gap = SENTENCE_PAUSE if index else max(pause, PARAGRAPH_PAUSE)
                # Nothing goes before the first words of a part.
                yield Chunk(text, gap if spoken else 0.0, piece.section)
                spoken = True
            pause = HEADING_PAUSE if isinstance(block, Heading) else 0.0


def _block_chunks(text: str, limit: int) -> list[str]:
    whole = merge_short(sentences(text))
    return pack([piece for sentence in whole for piece in split_long(sentence, limit)], limit)
