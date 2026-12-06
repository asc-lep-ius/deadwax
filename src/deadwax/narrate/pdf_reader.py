"""The subprocess that parses a PDF: ``python -m deadwax.narrate.pdf_reader <file> ...``.

A PDF is untrusted input to a pure-Python parser, so it cannot corrupt memory
but it can spend all of it, or all of the CPU: a decompression bomb, deep
object recursion, millions of tiny glyphs. This process is where that happens,
so it is what dies. Before importing the parser it caps its own address space
(``RLIMIT_AS``); it refuses a file over the page cap before reading a page;
and it gives opening the file and reading each page an alarm of its own. What
it found, or why the book is held, it prints to stdout as one JSON object --
the protocol :mod:`deadwax.narrate.pdf` reads -- and anything the parser
raises it prints as ``{"error": ...}``.

pdfplumber reads the glyphs and pypdf the encryption and the metadata; both
are imported only here, so nothing else in deadwax needs the ``narrate`` extra.
"""

from __future__ import annotations

import argparse
import json
import resource
import signal
import sys
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any

from deadwax.narrate import pdf_layout
from deadwax.narrate.textcache import Heading, Paragraph

if TYPE_CHECKING:
    from collections.abc import Generator
    from types import FrameType

    from pdfplumber.page import Page as PdfPage
    from pypdf import PdfReader

    from deadwax.narrate.textcache import Block

#: The kinds of hold this process can report, as :mod:`deadwax.narrate.pdf` names them.
ENCRYPTED, PAGES, TIME, MEMORY = "encrypted", "pages", "time", "memory"
#: Seconds allowed for opening the file and reading its metadata.
OPEN_SECONDS = 60.0
#: A page with fewer characters than this, over an image covering this share of it, is a scan.
SCANNED_CHARS = 100
SCANNED_IMAGE_SHARE = 0.75
#: Deeper than any real outline nests, and shallow enough that the walk never recurses out.
MAX_OUTLINE_DEPTH = 50


class _OverBudget(BaseException):
    """An alarm fired: what was being read took longer than its budget.

    A ``BaseException``, so the ``except Exception`` with which pdfplumber wraps
    whatever pdfminer raises, and every other such clause in the parsers, lets
    it through rather than turning a slow page into an unreadable file.
    """


def _alarm(signum: int, frame: FrameType | None) -> None:
    raise _OverBudget


@contextmanager
def _budget(seconds: float) -> Generator[None]:
    signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)


def _held(kind: str, reason: str) -> dict[str, Any]:
    return {"held": {"kind": kind, "reason": reason}}


def read(path: str, *, max_pages: int, page_seconds: float) -> dict[str, Any]:
    """What the file holds, or why it is held; raises whatever the parsers raise."""
    import pdfplumber
    from pypdf import PdfReader
    from pypdf.generic import DictionaryObject

    try:
        with _budget(OPEN_SECONDS):
            reader = PdfReader(path)
            if reader.is_encrypted:
                return _held(ENCRYPTED, "encrypted PDF: cannot be narrated")
            count = len(reader.pages)
            if count > max_pages:
                return _held(PAGES, f"{count} pages: over the cap of {max_pages}")
            metadata = reader.metadata
            title = None if metadata is None else metadata.title
            author = None if metadata is None else metadata.author
            root = reader.trailer["/Root"].get_object()
            lang = root.get("/Lang") if isinstance(root, DictionaryObject) else None
            outline = _outline(reader)
        with _budget(OPEN_SECONDS):
            pdf = pdfplumber.open(path)
            listed = pdf.pages
    except _OverBudget:
        return _held(TIME, f"opening the PDF took over {OPEN_SECONDS:g} s")
    pages: list[pdf_layout.Page] = []
    scanned = 0
    with pdf:
        for number, page in enumerate(listed, start=1):
            try:
                with _budget(page_seconds):
                    pages.append(_page(page))
                    scanned += _scanned(page)
            except _OverBudget:
                return _held(TIME, f"page {number} took over {page_seconds:g} s to read")
    cuts = [pdf_layout.Cut(page=at, top=top, left=left) for _, at, top, left in outline]
    layout = pdf_layout.blocks(pages, cuts)
    return {
        "title": _text(title),
        "author": _text(author),
        "language": _text(lang),
        "pages": len(pages),
        "scanned": scanned,
        "blocks": [
            [*_block(block), page, size]
            for block, page, size in zip(layout.blocks, layout.pages, layout.sizes, strict=True)
        ],
        "lines": list(layout.lines),
        "outline": [[name, start] for (name, *_), start in zip(outline, layout.cuts, strict=True)],
        "repeated": list(layout.repeated),
    }


def _scanned(page: PdfPage) -> bool:
    """Whether the page is a scan: almost no text, over an image covering most of it."""
    if len(page.chars) >= SCANNED_CHARS:
        return False
    area = float(page.width) * float(page.height)
    for image in page.images:
        wide = min(float(image["x1"]), float(page.width)) - max(float(image["x0"]), 0.0)
        tall = min(float(image["bottom"]), float(page.height)) - max(float(image["top"]), 0.0)
        if area and wide > 0 and tall > 0 and wide * tall >= SCANNED_IMAGE_SHARE * area:
            return True
    return False


#: An outline entry: its title, its page index, and where on the page it points from the top.
Entry = tuple[str, int, float | None, float | None]


def _outline(reader: PdfReader) -> list[Entry]:
    """The outline's sections: its first level, or the next where the first has under three.

    One root entry wrapping every chapter -- "The Book" -- is no first level at
    all. An entry pointing at no page is left out. A broken outline is no
    outline: the book is cut at its headings instead.
    """
    try:
        level = _entries(reader, reader.outline)
        while len(level) < pdf_layout.MIN_OUTLINE_ENTRIES:
            lifted = [each for node in level for each in (node, *node[1])]
            if len(lifted) == len(level):
                break
            level = lifted
        return [entry for entry, _ in level]
    except Exception:  # pypdf raises many kinds on a malformed outline; each means "no outline"
        return []


_Node = tuple[Entry, list[Any]]


def _entries(reader: PdfReader, items: list[Any], depth: int = 0) -> list[_Node]:
    """pypdf's outline -- a destination, then a list of its children -- as entries with children."""
    nodes: list[_Node] = []
    if depth > MAX_OUTLINE_DEPTH:
        return nodes
    for item in items:
        if isinstance(item, list):
            if nodes:
                nodes[-1][1].extend(_entries(reader, item, depth + 1))  # pyright: ignore[reportUnknownArgumentType]
            continue
        at = reader.get_destination_page_number(item)
        if at is None or at < 0:
            continue
        page_top = float(reader.pages[at].mediabox.top)
        top = _number(item.top)
        left = _number(item.left)
        entry: Entry = (_text(item.title) or "", at, None if top is None else page_top - top, left)
        nodes.append((entry, []))
    return nodes


def _number(value: object) -> float | None:
    try:
        return None if value is None else float(value)  # pyright: ignore[reportArgumentType]
    except (TypeError, ValueError):
        return None


def _page(page: PdfPage) -> pdf_layout.Page:
    # pdfplumber sets ``trimbox`` only on a page that has one.
    box = getattr(page, "trimbox", None) or page.cropbox
    glyphs = [
        pdf_layout.Glyph(
            text=str(char["text"]),
            x0=float(char["x0"]),
            x1=float(char["x1"]),
            top=float(char["top"]),
            bottom=float(char["bottom"]),
            size=float(char["size"]),
        )
        for char in page.chars
    ]
    left, top, right, bottom = (float(v) for v in box)
    visible = pdf_layout.visible(glyphs, (left, top, right, bottom))
    return pdf_layout.Page(lines=pdf_layout.lines(visible), height=float(page.height))


def _text(value: object) -> str | None:
    text = " ".join(str(value).split()) if value is not None else ""
    return text or None


def _block(block: Block) -> list[str]:
    if isinstance(block, Heading):
        return ["heading", block.text]
    if isinstance(block, Paragraph):
        return ["paragraph", block.text]
    return ["scene-break", ""]


def _out_of_memory(exc: BaseException | None) -> bool:
    """Whether the cap was hit: pdfminer wraps a MemoryError in an exception of its own."""
    seen: set[int] = set()
    while exc is not None and id(exc) not in seen:
        if isinstance(exc, MemoryError):
            return True
        seen.add(id(exc))
        exc = exc.__cause__ or exc.__context__
    return False


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="deadwax.narrate.pdf_reader")
    parser.add_argument("path")
    parser.add_argument("--max-pages", type=int, required=True)
    parser.add_argument("--page-seconds", type=float, required=True)
    parser.add_argument("--memory-bytes", type=int, required=True)
    args = parser.parse_args(argv)
    resource.setrlimit(resource.RLIMIT_AS, (args.memory_bytes, args.memory_bytes))
    signal.signal(signal.SIGALRM, _alarm)
    try:
        found = read(args.path, max_pages=args.max_pages, page_seconds=args.page_seconds)
    except Exception as exc:  # the parsers raise many kinds; each is one unreadable file
        if _out_of_memory(exc):
            found = _held(MEMORY, f"reading the PDF needed over {args.memory_bytes >> 20} MiB")
        else:
            found = {"error": f"{type(exc).__name__}: {exc}"}
    json.dump(found, sys.stdout)
    return 0


if __name__ == "__main__":
    sys.exit(main())
