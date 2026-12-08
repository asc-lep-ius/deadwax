"""Read a plain-text book, Project Gutenberg's included, by the heading path (#100, from #70).

Standard library only. The text is laid out as one HTML document and handed to
:func:`deadwax.narrate.epub.extract_html`, so its sections, skips, checks and
language are what the heading path gives any other document:

- **Gutenberg's wrapper.** Everything up to and including the ``*** START OF``
  line is the header, and everything from the ``*** END OF`` line on is the
  licence; neither is read. The header's ``Title:``, ``Author:`` and
  ``Language:`` lines name the book. A text with no ``END`` marker is cut at
  the licence's own ``START: FULL LICENSE`` line, and with neither it is read to
  its last line; either way the last section is warned, since what stood
  between the book and the licence -- Gutenberg's notes on its editions -- is
  read with it. A text with no ``START`` marker is not Gutenberg's and is read
  whole.
- **Sections.** A whole line matching the chapter regex -- "CHAPTER IV",
  "Kapitel 3", a lone Roman numeral -- is a heading where it opens a block: the
  text's first line, after a blank line, or after another heading. Inside a
  paragraph it is a wrapped line like any other, since the regex matches "part
  with." and "I." too. The heading path cuts at headings only where there are
  at least three, so a text with fewer is one section.
- **Paragraphs.** Paragraphs are separated by blank lines, and the lines of
  one hard-wrapped paragraph are joined with a space.

The text is decoded as UTF-8, a byte-order mark dropped, and as Windows-1252
where it is not UTF-8, which older Gutenberg texts are not.
"""

from __future__ import annotations

import html
import re
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

from deadwax.narrate import epub

if TYPE_CHECKING:
    from collections.abc import Iterator, Sequence
    from pathlib import Path

    from deadwax.narrate.protocols import Extraction

#: Recorded as ``versions.extractor``: bumped with the layout the text is given.
EXTRACTOR_VERSION = f"txt-1+heading-{epub.EXTRACTOR_VERSION}"
START_MARKER = re.compile(r"^\s*\*\*\*\s*START OF\b", re.IGNORECASE)
END_MARKER = re.compile(r"^\s*\*\*\*\s*END OF\b", re.IGNORECASE)
LICENCE_START = re.compile(r"^\W*START: FULL LICEN[SC]E\b", re.IGNORECASE)
NO_END_WARNING = "no Project Gutenberg END marker: read to the licence or the end of the file"
#: The header's facts, as ``Title: Pride and Prejudice``.
_FACT = re.compile(r"^(title|author|language):\s*(\S.*?)\s*$", re.IGNORECASE)
#: ``Language:`` names the language in English; the heading path wants its tag.
LANGUAGE_TAGS = {"english": "en", "german": "de", "deutsch": "de"}


@dataclass(frozen=True)
class Stripped:
    """The book's own lines, with what the Gutenberg header said of it."""

    lines: tuple[str, ...]
    title: str | None = None
    author: str | None = None
    language: str | None = None
    #: Whether a Gutenberg text had no ``*** END OF`` line marking where its book ends.
    unended: bool = False


class PlainTextExtractor:
    """An :class:`~deadwax.narrate.protocols.Extractor` for ``.txt``."""

    def extract(self, source: Path) -> Extraction:
        stripped = strip(decode(source.read_bytes()))
        found = epub.extract_html(to_html(stripped).encode("utf-8"))
        versions = replace(found.versions, extractor=EXTRACTOR_VERSION)
        found = replace(found, versions=versions)
        if not stripped.unended or not found.sections:
            return found
        *before, last = found.sections
        last = replace(last, warnings=(*last.warnings, NO_END_WARNING))
        return replace(found, sections=(*before, last))


def decode(data: bytes) -> str:
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return data.decode("cp1252", errors="replace")


def strip(text: str) -> Stripped:
    """The text without Gutenberg's header and licence, and the facts the header holds."""
    lines = text.splitlines()
    start = _first(lines, START_MARKER, 0)
    if start is None:
        return Stripped(tuple(lines))
    facts = _facts(lines[:start])
    end = _first(lines, END_MARKER, start + 1)
    licence = end if end is not None else _first(lines, LICENCE_START, start + 1)
    body = tuple(lines[start + 1 : licence])
    return Stripped(body, **facts, unended=end is None)


def _first(lines: Sequence[str], pattern: re.Pattern[str], after: int) -> int | None:
    return next((n for n in range(after, len(lines)) if pattern.match(lines[n])), None)


def _facts(header: Sequence[str]) -> dict[str, str | None]:
    found: dict[str, str | None] = {}
    for line in header:
        matched = _FACT.match(line)
        if matched is not None:
            found.setdefault(matched.group(1).lower(), matched.group(2))
    named = found.get("language")
    if named is not None:
        found["language"] = LANGUAGE_TAGS.get(named.lower(), named)
    return found


def to_html(stripped: Stripped) -> str:
    """One standalone document as pandoc would write it, for the heading path."""
    head = ""
    if stripped.title or stripped.author:
        title = f'<h1 class="title">{html.escape(stripped.title or "")}</h1>'
        author = f'<p class="author">{html.escape(stripped.author or "")}</p>'
        head = f'<header id="{epub.TITLE_BLOCK}">{title}{author}</header>'
    lang = f' lang="{html.escape(stripped.language)}"' if stripped.language else ""
    body = "\n".join(_blocks(stripped.lines))
    return f"<!DOCTYPE html><html{lang}><body>{head}\n{body}\n</body></html>"


def _blocks(lines: Sequence[str]) -> Iterator[str]:
    """A chapter line opening a block as a heading; each run of other lines as a paragraph."""
    paragraph: list[str] = []
    for line in [*lines, ""]:
        text = line.strip()
        if text and (paragraph or not epub.CHAPTER_TITLE.fullmatch(text)):
            paragraph.append(text)
            continue
        if paragraph:
            yield f"<p>{html.escape(' '.join(paragraph))}</p>"
            paragraph = []
        if text:
            yield f"<h2>{html.escape(text)}</h2>"
