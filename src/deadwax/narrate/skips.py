"""Which sections are not read by default: front and back matter (#86, from #64).

Narration starts with no review, so a contents page, an index or a copyright
notice has to be left out by default -- and a real chapter never is. Each
section the extractor found is tested in #64's order, and the first rule that
matches excludes it with a reason naming what it is and how it was told:

1. its markup says so -- every block of it inside Project Gutenberg's
   ``pg-boilerplate`` header or footer (#107), or an ``epub:type`` or DPUB-ARIA
   role (``kinds``);
2. a landmark, or the EPUB 2 ``<guide>``, points at it (``landmarks``);
3. its **whole** title is one of :data:`TITLES`, in English or German, so
   "Notes" is skipped and "Notes from Underground" is read;
4. its text looks like a contents page or an index;
5. it is under :data:`SHORT_FRONT_WORDS` words in the front-matter position.

A section only counts as front matter within the first :data:`FRONT_WINDOW` of
the book, and as back matter within the last :data:`BACK_WINDOW`: a chapter
called "Notes" in the middle of a novel is read. Where it starts is measured
through the spine's files and, where the extractor knows it, through the book's
words, and either puts it in the window: a novella of three long chapter files
behind five short front-matter files has its front matter in the first 15% of
its words but not of its files, and a book whose notes run to a quarter of its
words has them in the last files but not the last words. Prefaces, forewords,
introductions, prologues, epilogues and afterwords are always read, and an
appendix is read with a warning. Project Gutenberg's boilerplate -- its header
and its licence, about 3,300 English words -- is skipped wherever it stands, so
it is neither narrated after the book nor counted towards its language (owner,
2026-11-19, #107). A numeric-heavy section is
:mod:`deadwax.narrate.checks`' to exclude, wherever it stands.

Format-agnostic: an extractor says where each section starts and what its
markup and landmarks call it; a format with neither leaves them empty.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from enum import Enum
from typing import TYPE_CHECKING

from deadwax.narrate.checks import ROMAN_NUMERAL, words_in
from deadwax.narrate.textcache import Heading, Paragraph

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from deadwax.narrate.protocols import ExtractedSection

FRONT_WINDOW = 0.15
BACK_WINDOW = 0.25
SHORT_FRONT_WORDS = 150
#: A contents page or an index has at least this many lines, and more than half are entries.
MIN_SIGNATURE_LINES = 3
SIGNATURE_SHARE = 0.5
APPENDIX_WARNING = "appendix: read by default; exclude it if it is not worth hearing"


class Where(Enum):
    """Where in the book a kind of matter may be skipped."""

    FRONT = "front"
    BACK = "back"
    EITHER = "either"
    ANYWHERE = "anywhere"


@dataclass(frozen=True)
class Matter:
    name: str
    where: Where


COVER = Matter("cover", Where.FRONT)
TITLE_PAGE = Matter("title page", Where.FRONT)
DEDICATION = Matter("dedication", Where.FRONT)
COPYRIGHT = Matter("copyright", Where.EITHER)
CONTENTS = Matter("contents", Where.EITHER)
ACKNOWLEDGEMENTS = Matter("acknowledgements", Where.EITHER)
COLOPHON = Matter("colophon", Where.EITHER)
FIGURES = Matter("list of figures", Where.EITHER)
TABLES = Matter("list of tables", Where.EITHER)
ABOUT = Matter("about the author", Where.EITHER)
ALSO_BY = Matter("also by", Where.EITHER)
INDEX = Matter("index", Where.BACK)
BIBLIOGRAPHY = Matter("bibliography", Where.BACK)
NOTES = Matter("notes", Where.BACK)
GLOSSARY = Matter("glossary", Where.BACK)
EXCERPT = Matter("excerpt", Where.BACK)
SHORT_FRONT = Matter("short front matter", Where.FRONT)
#: A short book's licence starts well before its last quarter, so no window applies.
GUTENBERG = Matter("project gutenberg boilerplate", Where.ANYWHERE)
#: The class Project Gutenberg's own EPUBs put on their header and footer.
BOILERPLATE_CLASS = "pg-boilerplate"

#: ``epub:type`` values, DPUB-ARIA roles without ``doc-``, and ``<guide>`` types.
KINDS: dict[str, Matter] = {
    "cover": COVER,
    "titlepage": TITLE_PAGE,
    "title-page": TITLE_PAGE,
    "halftitlepage": TITLE_PAGE,
    "copyright-page": COPYRIGHT,
    "dedication": DEDICATION,
    "toc": CONTENTS,
    "index": INDEX,
    "bibliography": BIBLIOGRAPHY,
    "endnotes": NOTES,
    "footnotes": NOTES,
    "rearnotes": NOTES,
    "notes": NOTES,
    "glossary": GLOSSARY,
    "acknowledgments": ACKNOWLEDGEMENTS,
    "acknowledgements": ACKNOWLEDGEMENTS,
    "colophon": COLOPHON,
    "loi": FIGURES,
    "lot": TABLES,
}
#: Read whatever else a section looks like.
KEPT_KINDS = frozenset({"preface", "foreword", "introduction", "prologue", "epilogue", "afterword"})
APPENDIX_KINDS = frozenset({"appendix"})


def _whole(pattern: str) -> re.Pattern[str]:
    """A title pattern that must match the whole title, trailing punctuation aside."""
    return re.compile(rf"(?:{pattern})[\s.:]*", re.IGNORECASE)


#: Whole titles, English and German, and what each one is.
TITLES: tuple[tuple[re.Pattern[str], Matter], ...] = (
    (_whole(r"(?:table\s+of\s+)?contents|inhalt|inhaltsverzeichnis"), CONTENTS),
    (_whole(r"copyright|impressum"), COPYRIGHT),
    (_whole(r"dedication|widmung"), DEDICATION),
    (_whole(r"acknowledge?ments|dank|danksagung(?:en)?"), ACKNOWLEDGEMENTS),
    (
        _whole(
            r"bibliography|references|works\s+cited|literatur(?:verzeichnis)?"
            r"|bibliographie|quellen(?:verzeichnis)?"
        ),
        BIBLIOGRAPHY,
    ),
    (_whole(r"(?:end)?notes|anmerkungen|endnoten"), NOTES),
    (_whole(r"index|register|(?:personen|sach)-?register|stichwortverzeichnis"), INDEX),
    (_whole(r"glossary|glossar"), GLOSSARY),
    (_whole(r"list\s+of\s+(?:figures|illustrations)|abbildungsverzeichnis"), FIGURES),
    (_whole(r"list\s+of\s+tables|tabellenverzeichnis"), TABLES),
    (
        _whole(r"about\s+the\s+authors?|über\s+(?:den\s+autor|die\s+autorin|die\s+autoren)"),
        ABOUT,
    ),
    (_whole(r"(?:also\s+by|vom\s+selben\s+autor|von\s+derselben\s+autorin)\b.*"), ALSO_BY),
    (_whole(r"leseprobe"), EXCERPT),
    (_whole(r"(?:the\s+)?full\s+project\s+gutenberg(?:™|\(tm\))?\s+licen[cs]e"), GUTENBERG),
)
KEPT_TITLE = _whole(
    r"preface|vorwort|foreword|geleitwort|introduction|einleitung|prolog(?:ue)?|epilog(?:ue)?"
    r"|afterword|nachwort|abstract|kurzfassung"
)
APPENDIX_TITLE = re.compile(r"(?:appendix|anhang)\b.*", re.IGNORECASE)
#: Never short front matter: a part or chapter divider, however few its words.
_CHAPTER_TITLE = re.compile(
    rf"(?:chapter|kapitel|teil|part|book|buch)\b.*|(?:\d+|{ROMAN_NUMERAL})(?:[.:\s].*)?",
    re.IGNORECASE,
)
#: What stands between a contents entry and its page number.
_LEADERS = " .…·"
_ROMAN_PAGE = "ivxlcIVXLC"
#: An index line: a term, then page numbers or ranges -- "Bismarck, 12, 45-47".
_INDEX_LINE = re.compile(r"[^,]*\D,\s*\d+(?:\s*[-–]\s*\d+)?(?:\s*,\s*\d+(?:\s*[-–]\s*\d+)?)*\.?")


@dataclass(frozen=True)
class Placed:
    """A section, where in the book it starts, and what the format's own markup calls it."""

    section: ExtractedSection
    #: Where it starts in the spine's files, from 0 towards 1.
    start: float
    #: Where it starts in the book's words, from 0 towards 1, if the format can tell.
    word_start: float | None = None
    #: ``epub:type`` values and DPUB-ARIA roles on the markup it starts in.
    kinds: frozenset[str] = frozenset()
    #: Landmark or ``<guide>`` types pointing at its start.
    landmarks: frozenset[str] = frozenset()
    #: How many of its lines are wholly a link, as a contents page's are.
    linked_lines: int = 0
    #: Whether every block of it sits inside :data:`BOILERPLATE_CLASS` markup.
    boilerplate: bool = False


def apply(placed: Sequence[Placed]) -> tuple[ExtractedSection, ...]:
    """Every section, with the default skips excluded and a reason given."""
    return tuple(_apply(each) for each in placed)


def _apply(placed: Placed) -> ExtractedSection:
    section = placed.section
    if not section.include:
        return section
    kinds = {_kind(each) for each in placed.kinds | placed.landmarks}
    title = (section.title or "").strip()
    if kinds & KEPT_KINDS or KEPT_TITLE.fullmatch(title):
        return section
    if kinds & APPENDIX_KINDS or APPENDIX_TITLE.fullmatch(title):
        return replace(section, warnings=(*section.warnings, APPENDIX_WARNING))
    for matter, how in _matches(placed, title):
        if _within(matter.where, placed):
            return replace(section, include=False, include_reason=f"{matter.name} ({how})")
    return section


def _matches(placed: Placed, title: str) -> list[tuple[Matter, str]]:
    """Every rule the section matches, in #64's order."""
    found: list[tuple[Matter, str]] = []
    if placed.boilerplate:
        found.append((GUTENBERG, f"class {BOILERPLATE_CLASS}"))
    for source, values in (("epub:type", placed.kinds), ("landmark", placed.landmarks)):
        for value in sorted(values):
            if (matter := KINDS.get(_kind(value))) is not None:
                found.append((matter, f"{source} {value}"))
    found.extend((matter, "title") for pattern, matter in TITLES if pattern.fullmatch(title))
    lines = [b.text for b in placed.section.blocks if isinstance(b, Paragraph)]
    # An index line ends in a number too, so the narrower signature is tried first.
    if _signature(lines, 0, _index_line):
        found.append((INDEX, "looks like an index"))
    if _signature(lines, placed.linked_lines, _ends_in_page_number):
        found.append((CONTENTS, "looks like a contents page"))
    words = words_in(placed.section)
    if words < SHORT_FRONT_WORDS and not _divider(title, placed.section):
        found.append((SHORT_FRONT, f"{words} words"))
    return found


def _signature(lines: Sequence[str], linked: int, is_entry: Callable[[str], bool]) -> bool:
    if len(lines) < MIN_SIGNATURE_LINES:
        return False
    matching = sum(1 for line in lines if is_entry(line.strip()))
    return max(matching, linked) > SIGNATURE_SHARE * len(lines)


def _ends_in_page_number(line: str) -> bool:
    """A contents line: an entry, leaders or a space, then a page number.

    Stripped rather than matched, so a crafted line of endless leaders costs one
    pass and never backtracks.
    """
    lead = line.rstrip("0123456789")
    if lead == line:
        lead = line.rstrip(_ROMAN_PAGE)
    entry = lead.rstrip(_LEADERS)
    return lead != line and entry != lead and bool(entry)


def _index_line(line: str) -> bool:
    return _INDEX_LINE.fullmatch(line) is not None


def _divider(title: str, section: ExtractedSection) -> bool:
    """Whether the title, or a heading, names a part or a chapter."""
    headings = [b.text for b in section.blocks if isinstance(b, Heading)]
    return any(_CHAPTER_TITLE.fullmatch(text) for text in (title, *headings))


def _kind(value: str) -> str:
    return value.lower().removeprefix("doc-")


def _within(where: Where, placed: Placed) -> bool:
    starts = [placed.start] if placed.word_start is None else [placed.start, placed.word_start]
    front = any(start < FRONT_WINDOW for start in starts)
    back = any(start >= 1 - BACK_WINDOW for start in starts)
    if where is Where.ANYWHERE:
        return True
    if where is Where.FRONT:
        return front
    if where is Where.BACK:
        return back
    return front or back
