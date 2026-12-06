"""Read an EPUB into sections: the spine's order, cut where its table of contents points.

Standard library only -- ``zipfile``, ``xml.etree`` and ``html.parser``.
ebooklib is AGPL-3.0 and is not used.

**The container** (:mod:`deadwax.narrate.epub_container`). Members are read by
name into memory and never extracted, each and all under a cap, and the package
documents refused if they declare an entity. The content documents are read with
``html.parser``, which knows the HTML entities XHTML books use and fetches
nothing. A book whose ``META-INF/encryption.xml`` names its content is DRM-locked
and held: obfuscated fonts are named there too, and are not DRM.

**The structure.** Reading order is the spine, never the manifest; a
``linear="no"`` item is its own section, excluded. Sections start where the
EPUB 3 nav, else the NCX, points: at the top of a file, or at the element a
``#fragment`` names, so one file can hold several chapters. Level-1 entries cut
the book, and an entry's children cut it too only where that entry is over
three times the median section and has children. A spine file no entry points
into joins the section before it. Slicing is by position in the document, so a
paragraph belongs to exactly one section.

**The text.** Block elements are taken whole and nothing under a taken element
is taken again, so nested markup is never read twice. Text standing directly in
a container -- a ``div``, a ``section``, the body -- is a paragraph of its own
between the blocks around it, so neither bare text nor the tail after a nested
block is lost. ``<script>``, ``<style>`` and ``nav`` are dropped. A heading is a
``# `` line and a scene break a ``*`` line, as :mod:`deadwax.narrate.textcache`
writes them.

Footnote markers are not read: ``<sup>``, a ``noteref`` or ``pagebreak``, and a
footnote or endnote ``aside`` are dropped, though an anchor on one still cuts.

**The fallback ladder.** A table of contents with fewer than three entries
pointing into the spine, or more than twenty for every spine file, is not used.
The book is cut instead at its h1 and h2 headings and at any block whose whole
text is a chapter title -- "Chapter 12", "Kapitel IV", "Part Two", a lone Roman
numeral -- a run of these with nothing between them cutting once. Fewer than
three such cuts is no match, and then each spine file is a section.

**A converted PDF** (:mod:`deadwax.narrate.epub_pages`): its running heads and page
numbers are not read, and a paragraph a page break cut is read as one.

**The checks** (:mod:`deadwax.narrate.checks`). Every linear spine file is also
read by an independent pass that collects all its text with the same drops and
none of the slicing; the sections must hold 98% of it, by characters, with no
more than 2% of paragraphs repeated, or the book is held with the figure.

**The skips and the language** (:mod:`deadwax.narrate.skips`,
:mod:`deadwax.narrate.language`). Each section carries where in the spine it
starts, the ``epub:type`` and DPUB-ARIA roles of the markup it starts in, the
landmarks or ``<guide>`` references pointing at it, and how many of its lines
are wholly links, and whether it is all Project Gutenberg's boilerplate -- a
section is cut wherever the book's text meets Gutenberg's ``pg-boilerplate``
header or footer, so the boilerplate is its own section and the chapter beside
it keeps every word; front and back matter are excluded before the checks run, so
the checks count only what will be read. The book's language comes from the
stopwords of what is read, with ``dc:language`` only to confirm.
"""

from __future__ import annotations

import re
import statistics
import zipfile
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING

from deadwax.narrate import checks, epub_pages, language, skips
from deadwax.narrate.epub_container import (
    Container,
    EpubError,
    Landmark,
    Package,
    SpineItem,
    children,
    collapse,
    locked,
    named,
    read_package,
    resolve,
)
from deadwax.narrate.html_tree import MAX_DEPTH, Element, parse_html
from deadwax.narrate.manifest import HeldOn, Versions
from deadwax.narrate.protocols import ExtractedSection, Extraction
from deadwax.narrate.textcache import HEADING_MARK, Block, Heading, Paragraph, SceneBreak

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator, Sequence
    from pathlib import Path
    from xml.etree import ElementTree

#: Recorded in the manifest; bumped when the same EPUB would come out differently.
EXTRACTOR_VERSION = "epub-5"
#: Replaced by whatever normalises the blocks (:mod:`deadwax.narrate.extract`).
UNNORMALISED = "none"

#: A level-1 entry this many times the median section is cut at its children too.
DESCEND_FACTOR = 3

DRM_REASON = "DRM: cannot be narrated"
DRM_HOLD = HeldOn(kind="format", value="drm")
INCLUDED = "default"
NON_LINEAR = "linear=no"
UNSURE = language.UNSURE


#: Taken whole: their text, and everything under them, is one block.
BLOCKS = frozenset(
    {"p", "h1", "h2", "h3", "h4", "h5", "h6", "li", "blockquote", "pre", "dt", "dd"}
    | {"figcaption", "caption", "td", "th"}
)
HEADINGS = frozenset({"h1", "h2", "h3", "h4", "h5", "h6"})
#: Walked into; text standing directly in one is a paragraph between its blocks.
STRUCTURAL = frozenset(
    {"html", "body", "div", "section", "article", "main", "header", "footer", "aside"}
    | {"figure", "ul", "ol", "dl", "table", "thead", "tbody", "tfoot", "tr", "hgroup"}
    | {"details", "summary", "center", "address", "fieldset", "form"}
)
DROPPED = frozenset({"head", "script", "style", "nav", "template", "noscript"})
#: Dropped wherever they stand: footnote markers, page numbers, the notes themselves.
NOTE_TAGS = frozenset({"sup"})
NOTE_TYPES = frozenset({"noteref", "pagebreak"})
NOTE_ROLES = frozenset({"doc-noteref", "doc-pagebreak", "doc-footnote", "doc-endnote"})
ASIDE_TYPES = frozenset({"footnote", "endnote", "rearnote", "note"})
#: The ladder's first rung: these headings cut, as does a block that is only a chapter title.
CUTTING_HEADINGS = frozenset({"h1", "h2"})
CHAPTER_TITLE = re.compile(
    rf"(?:chapter|kapitel|teil|part|book|buch)\s+(?:\d+|\w+)\.?|{checks.ROMAN_NUMERAL}\.?",
    re.IGNORECASE,
)
#: Read as a run of words of its own: a space stands on each side in the independent pass.
SEPARATED = BLOCKS | STRUCTURAL | {"br"}
#: A heuristic -- a table of contents, a rung of the ladder -- matching fewer times than this
#: does not match.
MIN_CUTS = 3
#: A table of contents with more entries than this per spine file is implausible.
MAX_ENTRIES_PER_FILE = 20
#: A paragraph holding only one of these, spaces aside, is a scene break.
SCENE_BREAK_TEXTS = frozenset({"*", "***", "#", "⁂", "~"})
#: The heading path's one document, named as a spine file would be.
HTML_DOCUMENT = "document.html"
#: A web page's furniture, not read on the heading path, as an element or as a div's class.
PAGE_FURNITURE = frozenset({"nav", "header", "footer", "aside"})
#: The ``<header>`` pandoc writes a document's title, author and date into.
TITLE_BLOCK = "title-block-header"


class EpubExtractor:
    """An :class:`~deadwax.narrate.protocols.Extractor` for EPUB 2 and 3."""

    def extract(self, source: Path) -> Extraction:
        try:
            with zipfile.ZipFile(source) as archive:
                return _extract(Container(archive))
        except (zipfile.BadZipFile, OSError) as exc:
            raise EpubError(f"{source.name} cannot be read as an EPUB: {exc}") from exc


def _extract(container: Container) -> Extraction:
    package = read_package(container)
    versions = Versions(extractor=EXTRACTOR_VERSION, normaliser=UNNORMALISED, engine=None)
    found = Extraction(
        title=package.title,
        author=package.author,
        language=UNSURE,
        versions=versions,
        sections=(),
    )
    if locked(container, package):
        return replace(found, held=(DRM_REASON, DRM_HOLD))
    toc = _toc(container, package)
    documents = _unfurnished([_Document.read(container, item) for item in package.spine], toc)
    drafts = _slice(documents, toc)
    _place(drafts, documents, _landmarks(container, package))
    return _read(found, drafts, documents, package.language)


def extract_html(data: bytes) -> Extraction:
    """The heading path: one HTML document, as pandoc writes it, cut by the ladder's first rung.

    There is no table of contents to trust, so the document is cut at its h1
    and h2 headings and its chapter-title blocks, or left whole where fewer
    than three of those are found. A page's ``nav``, ``header``, ``footer`` and
    ``aside`` are not read, and neither is a ``div`` pandoc made of one; the
    title and author come from pandoc's own title block, which is one of them,
    and the language from ``<html lang>``. The skips, checks and language rules
    are the EPUB's, unchanged.
    """
    root = parse_html(data)
    title, author, declared = _html_facts(root)
    _prune(root)
    body = next(iter(root.find_all("body")), root)
    document = _Document.of(body, SpineItem(HTML_DOCUMENT, linear=True))
    versions = Versions(extractor=EXTRACTOR_VERSION, normaliser=UNNORMALISED, engine=None)
    found = Extraction(title=title, author=author, language=UNSURE, versions=versions, sections=())
    drafts = _assemble([document], _ladder([document]))
    _place(drafts, [document], ())
    return _read(found, drafts, [document], declared)


def _read(
    found: Extraction,
    drafts: Sequence[_Draft],
    documents: Sequence[_Document],
    declared: str | None,
) -> Extraction:
    """The placed drafts skipped, checked and labelled with their language."""
    skipped = skips.apply([_placed(draft) for draft in drafts])
    sections, held = checks.review(skipped)
    spoken = [_spoken(section.blocks) for section in sections if section.include]
    book_language, unsure = language.main_language([" ".join(lines) for lines in spoken], declared)
    sections = language.label(sections, book_language)
    read = [line for draft in drafts if draft.linear for line in _spoken(draft.blocks)]
    read += [text for doc in documents if doc.linear for text in doc.furniture]  # dropped, not lost
    reference = " ".join(document.plain for document in documents if document.linear)
    # A heading repeats by design -- "I" opens each part's first chapter -- so only
    # paragraphs count as text read twice.
    doubled_in = [
        block.text
        for section in sections
        if section.include
        for block in section.blocks
        if isinstance(block, Paragraph)
    ]
    held = checks.text_hold(read, reference, doubled_in) or held or language.hold(unsure)
    return replace(found, language=book_language, sections=sections, held=held)


def _spoken(blocks: Iterable[Block]) -> list[str]:
    return [block.text for block in blocks if not isinstance(block, SceneBreak)]


# --- the table of contents and the landmarks ---------------------------------


def _landmarks(container: Container, package: Package) -> tuple[Landmark, ...]:
    """The nav's landmarks, else the ``<guide>``: what the book itself says each place is."""
    if package.nav is not None and package.nav in container.names:
        found: list[Landmark] = []
        for nav in parse_html(container.read(package.nav)).find_all("nav"):
            if "landmarks" not in nav.attrs.get("epub:type", "").split():
                continue
            for link in nav.find_all("a"):
                target = resolve(package.nav, link.attrs.get("href", ""))
                for kind in link.attrs.get("epub:type", "").split():
                    if target is not None:
                        found.append(Landmark(kind, *target))
        if found:
            return tuple(found)
    return package.guide


@dataclass(frozen=True)
class _Entry:
    title: str | None
    name: str
    fragment: str | None
    children: tuple[_Entry, ...] = ()
    #: A cut the ladder found, at a position in the file rather than at a fragment.
    at: int | None = None


def _toc(container: Container, package: Package) -> tuple[_Entry, ...]:
    if package.nav is not None and package.nav in container.names:
        entries = _nav(parse_html(container.read(package.nav)), package.nav)
        if entries:
            return entries
    if package.ncx is not None and package.ncx in container.names:
        navmap = next(iter(named(container.xml(package.ncx), "navMap")), None)
        if navmap is not None:
            return _ncx_points(navmap, package.ncx)
    return ()


def _nav(document: Element, base: str) -> tuple[_Entry, ...]:
    for nav in document.find_all("nav"):
        kinds = nav.attrs.get("epub:type", "").split()
        if "toc" in kinds or nav.attrs.get("role") == "doc-toc":
            ordered = next(iter(nav.find_all("ol")), None)
            return () if ordered is None else _nav_list(ordered, base)
    return ()


def _nav_list(ordered: Element, base: str) -> tuple[_Entry, ...]:
    entries: list[_Entry] = []
    for item in ordered.elements("li"):
        sublist = next(iter(item.elements("ol")), None)
        children = () if sublist is None else _nav_list(sublist, base)
        label = next(iter(item.elements("a") + item.elements("span")), None)
        title = None if label is None else (collapse(label.text()) or None)
        href = None if label is None else label.attrs.get("href")
        entry = _entry(title, None if href is None else resolve(base, href), children)
        if entry is not None:
            entries.append(entry)
    return tuple(entries)


def _ncx_points(parent: ElementTree.Element, base: str, depth: int = 0) -> tuple[_Entry, ...]:
    if depth > MAX_DEPTH:
        raise EpubError(f"the NCX nests deeper than {MAX_DEPTH} entries")
    entries: list[_Entry] = []
    for point in children(parent, "navPoint"):
        label = next(iter(named(point, "text")), None)
        title = None if label is None else (collapse("".join(label.itertext())) or None)
        content = next(iter(children(point, "content")), None)
        target = None if content is None else resolve(base, content.get("src", ""))
        entry = _entry(title, target, _ncx_points(point, base, depth + 1))
        if entry is not None:
            entries.append(entry)
    return tuple(entries)


def _entry(
    title: str | None, target: tuple[str, str | None] | None, children: tuple[_Entry, ...]
) -> _Entry | None:
    """An entry; one with no target of its own starts where its first child does."""
    if target is None:
        if not children:
            return None
        target = (children[0].name, children[0].fragment)
    return _Entry(title=title, name=target[0], fragment=target[1], children=children)


# --- the content documents ---------------------------------------------------


def _html_facts(root: Element) -> tuple[str | None, str | None, str | None]:
    """The title, authors and declared language a standalone pandoc document carries."""
    html = next(iter(root.find_all("html")), root)
    declared = language.declared(html.attrs.get("lang"))
    block = next((each for each in root.find_all("header") if _is_title_block(each)), None)
    if block is None:
        return None, None, declared
    titles = [_classed(each, "title") for each in block.find_all("h1")]
    title = next((each for each in titles if each), None)
    authors = [_classed(each, "author") for each in block.find_all("p")]
    author = ", ".join(each for each in authors if each) or None
    return title, author, declared


def _is_title_block(element: Element) -> bool:
    return element.attrs.get("id") == TITLE_BLOCK


def _classed(element: Element, name: str) -> str | None:
    if name not in element.attrs.get("class", "").split():
        return None
    return collapse(element.text()) or None


def _prune(root: Element) -> None:
    """Remove a page's furniture from the tree: the walk and the coverage pass both skip it."""
    pending = [root]
    while pending:
        element = pending.pop()
        element.children = [
            child for child in element.children if isinstance(child, str) or not _furniture(child)
        ]
        pending.extend(child for child in element.children if isinstance(child, Element))


def _furniture(element: Element) -> bool:
    if element.tag in PAGE_FURNITURE:
        return True
    return element.tag == "div" and bool(
        PAGE_FURNITURE & set(element.attrs.get("class", "").split())
    )


@dataclass(frozen=True)
class _Document:
    """One spine file as positioned blocks, and where each of its anchors falls among them."""

    linear: bool
    name: str
    pieces: tuple[tuple[int, Block], ...]
    anchors: dict[str, int]
    #: Where the ladder's first rung would cut, and the title it would give.
    marks: tuple[tuple[int, str], ...]
    #: The independent pass: every word of the body, for the coverage check.
    plain: str
    #: ``epub:type`` and role values, at the position of the element carrying them.
    kinds: tuple[tuple[int, frozenset[str]], ...] = ()
    #: The positions of blocks whose whole text is a link.
    linked: frozenset[int] = frozenset()
    #: Calibre's page anchors as (position, number), the furniture left out, and the
    #: positions of paragraphs carrying on the one before across a page break.
    pages: tuple[tuple[int, int], ...] = ()
    furniture: tuple[str, ...] = ()
    joins: frozenset[int] = frozenset()
    #: The positions inside Project Gutenberg's ``pg-boilerplate`` header and footer.
    boilerplate: frozenset[int] = frozenset()

    @classmethod
    def read(cls, container: Container, item: SpineItem) -> _Document:
        root = parse_html(container.read(item.name))
        return cls.of(next(iter(root.find_all("body")), root), item)

    @classmethod
    def of(cls, body: Element, item: SpineItem) -> _Document:
        walk = _Walk()
        walk.note_kinds(body, 0)
        walk.container(body)
        walk.flush()
        return cls(
            item.linear,
            item.name,
            tuple(walk.pieces),
            walk.anchors,
            tuple(walk.marks),
            collapse(_plain(body)),
            tuple(walk.kinds),
            frozenset(walk.linked),
            tuple(walk.pages),
            boilerplate=frozenset(walk.boilerplate),
        )

    @property
    def end(self) -> int:
        return self.pieces[-1][0] + 1 if self.pieces else 1


def _plain(element: Element) -> str:
    """All the text under ``element``, with the drops and none of the walk or the slicing."""
    parts: list[str] = []
    for child in element.children:
        if isinstance(child, str):
            parts.append(child)
        elif not _dropped(child):
            inner = _plain(child)
            parts.append(f" {inner} " if child.tag in SEPARATED else inner)
    return "".join(parts)


def _dropped(element: Element) -> bool:
    """Whether ``element`` is never read: scripts, navigation, footnote markers and notes."""
    if element.tag in DROPPED or element.tag in NOTE_TAGS:
        return True
    kinds = set(element.attrs.get("epub:type", "").split())
    roles = set(element.attrs.get("role", "").split())
    if kinds & NOTE_TYPES or roles & NOTE_ROLES:
        return True
    return element.tag == "aside" and bool(kinds & ASIDE_TYPES)


class _Walk:
    """The blocks of one body in document order, each at the position it starts.

    Every element takes the next position as it is reached. An anchor names the
    position of the block it sits in, so a fragment pointing inside a heading
    cuts before the heading rather than after it.
    """

    def __init__(self) -> None:
        self.position = 0
        self.pieces: list[tuple[int, Block]] = []
        self.anchors: dict[str, int] = {}
        self.run: list[str] = []
        self.run_start: int | None = None
        self.marks: list[tuple[int, str]] = []
        self.kinds: list[tuple[int, frozenset[str]]] = []
        self.linked: set[int] = set()
        self.pages: list[tuple[int, int]] = []
        self.boilerplate: set[int] = set()
        self.in_boilerplate = False

    def note_kinds(self, element: Element, position: int) -> None:
        kinds = element.attrs.get("epub:type", "").split() + element.attrs.get("role", "").split()
        if kinds:
            self.kinds.append((position, frozenset(kinds)))

    def container(self, element: Element) -> None:
        for child in element.children:
            if isinstance(child, str):
                self._text(child)
            else:
                self._child(child)

    def flush(self) -> None:
        if self.run_start is not None:
            block = _block("p", "".join(self.run))
            if block is not None:
                self.pieces.append((self.run_start, block))
                self._mark("p", block, self.run_start)
        self.run, self.run_start = [], None

    def _child(self, element: Element) -> None:
        if _dropped(element):
            # A page break's id can be where a table of contents points: it cuts
            # before whatever comes next.
            next_up = self.position + 1 if self.run_start is None else self.run_start
            self._anchor_all(element, next_up)
            return
        self.position += 1
        here = self.position
        entering = not self.in_boilerplate and skips.BOILERPLATE_CLASS in _classes(element)
        if entering:
            self.flush()
            self.in_boilerplate = True
        if self.in_boilerplate:
            self.boilerplate.add(here)
        self._visit(element, here)
        if entering:
            self.flush()
            self.in_boilerplate = False

    def _visit(self, element: Element, here: int) -> None:
        if element.tag == "hr" or element.tag in BLOCKS or element.tag in STRUCTURAL:
            self.flush()
            self._anchor(element, here)
            self.note_kinds(element, here)
        if element.tag == "hr":
            self.pieces.append((here, SceneBreak()))
        elif element.tag in BLOCKS:
            block = _block(element.tag, self._take(element, here))
            if block is not None:
                self.pieces.append((here, block))
                if isinstance(block, Paragraph) and collapse(_linked_text(element)) == block.text:
                    self.linked.add(here)
                self._mark(element.tag, block, here)
        elif element.tag in STRUCTURAL:
            self.container(element)
            self.flush()
        else:
            self._anchor(element, here if self.run_start is None else self.run_start)
            if element.tag == "br":
                self._text(" ")
            self.container(element)

    def _text(self, text: str) -> None:
        if self.run_start is None:
            if not text.strip():
                return
            self.position += 1
            self.run_start = self.position
            if self.in_boilerplate:
                self.boilerplate.add(self.position)
        self.run.append(text)

    def _mark(self, tag: str, block: Block, here: int) -> None:
        if isinstance(block, SceneBreak):
            return
        if tag in CUTTING_HEADINGS or CHAPTER_TITLE.fullmatch(block.text):
            self.marks.append((here, block.text))

    def _take(self, element: Element, here: int) -> str:
        parts: list[str] = []
        for child in element.children:
            if isinstance(child, str):
                parts.append(child)
            elif _dropped(child):
                self._anchor_all(child, here)
            else:
                self._anchor(child, here)
                # A block inside a block is still its own run of words.
                separated = child.tag in BLOCKS or child.tag in STRUCTURAL or child.tag == "br"
                inner = self._take(child, here)
                parts.append(f" {inner} " if separated else inner)
        return "".join(parts)

    def _anchor_all(self, element: Element, position: int) -> None:
        self._anchor(element, position)
        for child in element.children:
            if isinstance(child, Element):
                self._anchor_all(child, position)

    def _anchor(self, element: Element, position: int) -> None:
        for name in ("id", "name"):
            value = element.attrs.get(name)
            if value and value not in self.anchors:
                self.anchors[value] = position
        if element.tag == "a" and "href" not in element.attrs:
            page = epub_pages.PAGE_ANCHOR.fullmatch(element.attrs.get("id", ""))
            if page is not None and not element.text().strip():
                self.pages.append((position, int(page.group(1))))


def _classes(element: Element) -> list[str]:
    return element.attrs.get("class", "").split()


def _linked_text(element: Element) -> str:
    """The text under ``element`` that sits inside a link, with the same drops as the walk."""
    parts: list[str] = []
    for child in element.children:
        if isinstance(child, Element) and not _dropped(child):
            inner = child.text() if child.tag == "a" and "href" in child.attrs else ""
            parts.append(f" {inner or _linked_text(child)} ")
    return "".join(parts)


def _block(tag: str, raw: str) -> Block | None:
    text = collapse(raw)
    if not text:
        return None
    if tag in HEADINGS:
        return Heading(text)
    if "".join(text.split()) in SCENE_BREAK_TEXTS:
        return SceneBreak()
    # The cache would read "# ..." back as a heading; the mark is not spoken anyway.
    while text.startswith(HEADING_MARK):
        text = text[len(HEADING_MARK) :].lstrip()
    return Paragraph(text) if text else None


def _unfurnished(documents: Sequence[_Document], toc: Sequence[_Entry]) -> list[_Document]:
    """The spine files with a converted PDF's page furniture taken out of their blocks."""
    files = [
        epub_pages.SpineFile(d.pieces, d.pages, _openings(d, toc), frozenset(m[0] for m in d.marks))
        for d in documents
    ]
    found = epub_pages.find(files)
    return [
        replace(
            document,
            pieces=tuple(piece for piece in document.pieces if piece[0] not in each.dropped),
            marks=tuple(mark for mark in document.marks if mark[0] not in each.dropped),
            furniture=each.texts,
            joins=each.joins,
        )
        for document, each in zip(documents, found, strict=True)
    ]


def _openings(document: _Document, toc: Sequence[_Entry]) -> frozenset[int]:
    """The positions the table of contents points at in this file, as :func:`_cuts` finds them."""
    return frozenset(
        0 if entry.fragment is None else document.anchors.get(entry.fragment, 0)
        for entry in _flatten(toc)
        if entry.name == document.name
    )


# --- slicing -----------------------------------------------------------------


@dataclass
class _Draft:
    title: str | None
    linear: bool
    entry: _Entry | None
    blocks: list[Block] = field(default_factory=list[Block])
    #: Where it is cut: the document and the position in it, until it is placed.
    document: str = ""
    begin: int = 0
    #: Where its first block stands, in which document.
    first: tuple[str, int] | None = None
    #: Filled in by :func:`_place`.
    start: float = 0.0
    word_start: float = 0.0
    kinds: frozenset[str] = frozenset()
    landmarks: frozenset[str] = frozenset()
    linked_lines: int = 0
    #: Whether its blocks are Project Gutenberg's boilerplate, once it has one.
    boilerplate: bool = False

    @property
    def words(self) -> int:
        return sum(len(b.text.split()) for b in self.blocks if not isinstance(b, SceneBreak))


def _slice(documents: Sequence[_Document], toc: Sequence[_Entry]) -> list[_Draft]:
    """Sections cut at level-1 entries, and at the children of any that is far too long.

    A table of contents too short or too long to trust gives way to the ladder.
    """
    names = {document.name for document in documents}
    usable = sum(1 for entry in _flatten(toc) if entry.name in names)
    if usable < MIN_CUTS or usable > MAX_ENTRIES_PER_FILE * len(documents):
        return _assemble(documents, _ladder(documents))
    top = [entry for entry in toc if entry.name in names]
    # One root entry -- "The Book" -- wrapping every chapter is no level 1 at all.
    while len(top) < MIN_CUTS:
        lifted = [each for entry in top for each in (entry, *entry.children) if each.name in names]
        if len(lifted) == len(top):
            break
        top = lifted
    first = _assemble(documents, top)
    lengths = [draft.words for draft in first if draft.entry is not None]
    median = statistics.median(lengths) if lengths else 0
    long = {id(d.entry) for d in first if d.entry is not None and d.words > DESCEND_FACTOR * median}
    cuts: list[_Entry] = []
    for entry in top:
        cuts.append(entry)
        if id(entry) in long:
            cuts.extend(child for child in entry.children if child.name in names)
    return _assemble(documents, cuts)


def _flatten(entries: Iterable[_Entry]) -> Iterator[_Entry]:
    for entry in entries:
        yield entry
        yield from _flatten(entry.children)


def _ladder(documents: Sequence[_Document]) -> list[_Entry]:
    """Cuts at chapter headings if there are enough of them, else one per spine file."""
    cuts: list[_Entry] = []
    for document in documents:
        last_block: int | None = None
        for position, title in document.marks:
            # A heading directly after another ("Chapter 1", then its name) is the same cut.
            if last_block is None or _blocks_between(document, last_block, position):
                cuts.append(_Entry(title=title, name=document.name, fragment=None, at=position))
            last_block = position
    if len(cuts) >= MIN_CUTS:
        return cuts
    return [_Entry(title=None, name=document.name, fragment=None) for document in documents]


def _blocks_between(document: _Document, after: int, before: int) -> bool:
    return any(after < position < before for position, _ in document.pieces)


def _assemble(documents: Sequence[_Document], entries: Iterable[_Entry]) -> list[_Draft]:
    by_file: dict[str, list[_Entry]] = {}
    for entry in entries:
        by_file.setdefault(entry.name, []).append(entry)
    drafts: list[_Draft] = []
    after_non_linear = False
    for document in documents:
        cuts = _cuts(document, by_file.get(document.name, []))
        starts_alone = not document.linear or after_non_linear or not drafts
        linear, name = document.linear, document.name
        if starts_alone and (not cuts or cuts[0][0] > _first_position(document)):
            drafts.append(_Draft(title=None, linear=linear, entry=None, document=name))
        for position, block in document.pieces:
            while cuts and cuts[0][0] <= position:
                at, entry = cuts.pop(0)
                drafts.append(_draft(entry, document, at))
            boilerplate = position in document.boilerplate
            if drafts[-1].blocks and drafts[-1].boilerplate != boilerplate:
                drafts.append(_split(drafts[-1], document, position))
            if drafts[-1].first is None:
                drafts[-1].first = (name, position)
                drafts[-1].boilerplate = boilerplate
            if position in document.joins and epub_pages.run_on(drafts[-1].blocks, block):
                continue
            drafts[-1].blocks.append(block)
            if position in document.linked and isinstance(block, Paragraph):
                drafts[-1].linked_lines += 1
        drafts.extend(_draft(entry, document, at) for at, entry in cuts)
        after_non_linear = not document.linear
    return [draft for draft in drafts if draft.blocks]


def _draft(entry: _Entry, document: _Document, at: int) -> _Draft:
    return _Draft(
        title=entry.title, linear=document.linear, entry=entry, document=document.name, begin=at
    )


def _split(draft: _Draft, document: _Document, at: int) -> _Draft:
    """A cut where the book's text meets Gutenberg's boilerplate, in either direction.

    Leaving the boilerplate, the book's side starts just past it, so the markup
    opened between the two still says what the book's side is, and it takes the
    entry's title where the entry cut this file outside the boilerplate: an entry
    pointing into the boilerplate names the boilerplate.
    """
    split = _Draft(title=None, linear=document.linear, entry=None, document=document.name, begin=at)
    if not draft.boilerplate:
        return split
    split.begin = max((p for p in document.boilerplate if p < at), default=-1) + 1
    if draft.document == document.name and draft.begin not in document.boilerplate:
        split.title, split.entry = draft.title, draft.entry
        draft.title, draft.entry = None, None
    return split


def _place(
    drafts: Sequence[_Draft], documents: Sequence[_Document], landmarks: Sequence[Landmark]
) -> None:
    """Fill in where each draft starts in the spine, and what its markup and landmarks call it.

    A draft takes the kinds of the elements opened between where it is cut and
    its first block, and the landmarks pointing into that same stretch.
    """
    index = {document.name: n for n, document in enumerate(documents)}
    by_name = {document.name: document for document in documents}
    total = sum(draft.words for draft in drafts if draft.linear) or 1
    before = 0
    for draft in drafts:
        draft.word_start = before / total
        before += draft.words if draft.linear else 0
        if draft.first is None:
            continue
        name, first = draft.first
        document = by_name[name]
        begin = draft.begin if name == draft.document else 0
        draft.start = (index[name] + begin / document.end) / len(documents)
        draft.kinds = frozenset(
            kind for at, kinds in document.kinds if begin <= at <= first for kind in kinds
        )
        draft.landmarks = frozenset(
            landmark.kind
            for landmark in landmarks
            if landmark.name == name
            and begin <= _landmark_position(landmark, document, first) <= first
        )


def _landmark_position(landmark: Landmark, document: _Document, first: int) -> int:
    """Where a landmark points; past ``first`` (so pointing nowhere) for a missing fragment."""
    if landmark.fragment is None:
        return 0
    return document.anchors.get(landmark.fragment, first + 1)


def _placed(draft: _Draft) -> skips.Placed:
    return skips.Placed(
        section=_finish(draft),
        start=draft.start,
        word_start=draft.word_start,
        kinds=draft.kinds,
        landmarks=draft.landmarks,
        linked_lines=draft.linked_lines,
        boilerplate=draft.boilerplate,
    )


def _first_position(document: _Document) -> int:
    return document.pieces[0][0] if document.pieces else 0


def _cuts(document: _Document, entries: Sequence[_Entry]) -> list[tuple[int, _Entry]]:
    """Where each entry cuts this file, in document order; at one position, the last named.

    A fragment the file does not hold cuts at its top, but never in place of an
    entry that really points there.
    """
    at: dict[int, _Entry] = {}
    for entry in entries:
        if entry.at is not None:
            at[entry.at] = entry
            continue
        if entry.fragment is not None and entry.fragment not in document.anchors:
            at.setdefault(0, entry)
            continue
        at[0 if entry.fragment is None else document.anchors[entry.fragment]] = entry
    return sorted(at.items(), key=lambda pair: pair[0])


def _finish(draft: _Draft) -> ExtractedSection:
    return ExtractedSection(
        title=draft.title,
        blocks=tuple(draft.blocks),
        language=UNSURE,
        include=draft.linear,
        include_reason=INCLUDED if draft.linear else NON_LINEAR,
    )
