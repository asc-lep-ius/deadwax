"""A Calibre PDF-to-EPUB conversion read without its page furniture (#119).

Every book here is synthetic, in the shape Calibre gives a converted PDF: each
printed page opens on an empty ``<a id="pNNN">`` anchor, with the page number
and a letter-spaced running head as paragraphs beside it. No real book enters
the repository.
"""

from __future__ import annotations

import hashlib
import re
from typing import TYPE_CHECKING

import pytest
from epub_builder import Book, Chapter, Toc

from deadwax.cli import main
from deadwax.narrate import epub, epub_pages
from deadwax.narrate.epub import EpubExtractor
from deadwax.narrate.textcache import Heading, Paragraph

if TYPE_CHECKING:
    from collections.abc import Sequence
    from pathlib import Path

    from deadwax.narrate.protocols import Extraction

STORIES = ("The Harbour", "The Lighthouse", "The Tide")
#: The author's name as the running head of every left-hand page, kerned two ways.
AUTHOR_HEADS = ("A N N A   B E L L", "A N NA   B E L L")
#: How far Calibre's anchor numbers run ahead of the printed page numbers.
OFFSET = 10
PAGES_PER_STORY = 5
SPLIT_BEFORE = "Down at the quay I have mentioned the poverty of"
SPLIT_AFTER = "regret. I sensed that the sea had turned against the town that winter."


def spaced(title: str) -> str:
    return "   ".join(" ".join(word.upper()) for word in title.split())


def prose(story: int, page: int, count: int) -> list[str]:
    return [
        f"In story {story} on page {page} the paragraph {k} tells of the weather and the sea."
        for k in range(1, count + 1)
    ]


def calibre_page(story: int, page: int, number: int, body: list[str]) -> str:
    """One printed page: an opening page carries the title, the others a folio and a head."""
    anchor = f'<a id="p{number + OFFSET}"></a>'
    if page == 1:
        top = [f"{anchor}{STORIES[story]}"]
    elif page % 2 == 0:
        top = [f"{anchor}{number} ", AUTHOR_HEADS[number % 2]]
    else:
        top = [f"{anchor}{spaced(STORIES[story])} ", f"{number} "]
    return "".join(f'<p class="calibre1">{text} </p>' for text in [*top, *body])


def calibre_book() -> Book:
    """Three stories, a spine file and five printed pages each, and a paragraph a page cuts."""
    chapters: list[Chapter] = []
    toc: list[Toc] = []
    number = 1
    for story in range(len(STORIES)):
        pages: list[str] = []
        for page in range(1, PAGES_PER_STORY + 1):
            body = prose(story, page, 3)
            if (story, page) == (1, 3):
                body[-1] = SPLIT_BEFORE
            if (story, page) == (1, 4):
                body[0] = SPLIT_AFTER
            pages.append(calibre_page(story, page, number, body))
            number += 1
        name = f"index_split_{story:03d}"
        chapters.append(Chapter(name, "".join(pages)))
        first = number - PAGES_PER_STORY + OFFSET
        toc.append(Toc(STORIES[story], f"{name}.xhtml#p{first}"))
    return Book(chapters=chapters, toc=toc)


@pytest.fixture
def run_in(checkout: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.chdir(checkout)
    for variable, name in (
        ("DEADWAX_AUDIOBOOK_ROOT", "audiobooks"),
        ("DEADWAX_AUDIOBOOK_INBOX", "audiobooks-inbox"),
        ("DEADWAX_AUDIOBOOK_SOURCES", "audiobooks-sources"),
    ):
        (tmp_path / name).mkdir(exist_ok=True)
        monkeypatch.setenv(variable, str(tmp_path / name))
    return checkout


def extracted(book: Book, tmp_path: Path) -> Extraction:
    return EpubExtractor().extract(book.write(tmp_path / "book.epub"))


def all_text(found: Extraction) -> list[str]:
    return [
        block.text
        for section in found.sections
        for block in section.blocks
        if isinstance(block, Paragraph | Heading)
    ]


# --- the scenarios ----------------------------------------------------------------------


def test_running_heads_and_page_numbers_are_not_read(tmp_path: Path) -> None:
    found = extracted(calibre_book(), tmp_path)

    assert found.held is None
    heads = {*AUTHOR_HEADS, *(spaced(title) for title in STORIES)}
    squeezed = {"".join(head.split()) for head in heads}
    for text in all_text(found):
        assert not re.fullmatch(r"\s*\d+\s*", text), text
        assert "".join(text.split()) not in squeezed, text
    # Every entry still lands on its section, which opens on the story's own title.
    assert [section.title for section in found.sections] == list(STORIES)
    assert [section.blocks[0] for section in found.sections] == [Paragraph(t) for t in STORIES]
    assert (
        sum(len(section.blocks) for section in found.sections)
        == len(STORIES) * (1 + PAGES_PER_STORY * 3) - 1
    )


def test_a_paragraph_cut_by_a_page_break_is_read_as_one(run_in: Path, tmp_path: Path) -> None:
    found = extracted(calibre_book(), tmp_path)

    joined = [text for text in all_text(found) if text.startswith(SPLIT_BEFORE)]
    assert joined == [f"{SPLIT_BEFORE}\n{SPLIT_AFTER}"]
    assert SPLIT_AFTER not in all_text(found)

    upload = calibre_book().write(tmp_path / "harbour.epub")
    assert main(["narrate", "--extract", str(upload)]) == 0
    book_id = hashlib.sha256(upload.read_bytes()).hexdigest()
    lines = (run_in / "cache" / "books" / book_id / "02.txt").read_text().splitlines()
    assert "the poverty of regret. I sensed" in next(line for line in lines if "poverty" in line)


def test_a_heading_the_book_repeats_is_not_furniture(tmp_path: Path) -> None:
    chapters: list[Chapter] = []
    for story in range(len(STORIES)):
        pages: list[str] = []
        for page in range(1, 4):
            number = story * 3 + page
            body = prose(story, page, 6)
            if page == 2:
                body.insert(3, "Foreword")
            pages.append(calibre_page(story, page + 1, number, body))
        opening = f'<h2>Foreword</h2><p class="calibre1">{prose(story, 0, 1)[0]}</p>'
        chapters.append(Chapter(f"index_split_{story:03d}", opening + "".join(pages)))
    toc = [Toc(title, f"{chapter.href}") for title, chapter in zip(STORIES, chapters, strict=True)]

    found = extracted(Book(chapters=chapters, toc=toc), tmp_path)

    for section in found.sections:
        assert section.blocks[0] == Heading("Foreword")
        assert Paragraph("Foreword") in section.blocks
    assert not any(re.fullmatch(r"\s*\d+\s*", text) for text in all_text(found))


def test_a_born_digital_epub_is_unchanged(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Ids that look like Calibre's page anchors but are not empty anchors, numbers standing
    # alone, a repeated label, and a paragraph followed by one opening lowercase.
    bodies = [
        f'<h2 id="p{n}">Chapter {n}</h2>'
        f'<p id="p{n}0">{n}</p>'
        f"<p>It was the {n} of them who went down to the water</p>"
        f'<p><a id="p{n}1" href="#p{n}">and</a> nobody followed, for the tide was turning.</p>'
        "<p>Interlude</p>" + "".join(f"<p>{text}</p>" for text in prose(n, n, 4))
        for n in range(1, 5)
    ]
    book = Book(
        chapters=[Chapter(f"ch{n}", body) for n, body in enumerate(bodies, start=1)],
        toc=[Toc(f"Chapter {n}", f"ch{n}.xhtml") for n in range(1, 5)],
    )
    found = extracted(book, tmp_path)

    def finds_nothing(files: Sequence[epub_pages.SpineFile]) -> list[epub_pages.Found]:
        return [epub_pages.Found() for _ in files]

    monkeypatch.setattr(epub_pages, "find", finds_nothing)
    as_before = extracted(book, tmp_path)

    assert [section.blocks for section in found.sections] == [
        section.blocks for section in as_before.sections
    ]
    assert found.sections[0].blocks[1:3] == (
        Paragraph("1"),
        Paragraph("It was the 1 of them who went down to the water"),
    )


def test_a_page_number_rising_by_one_is_found_where_the_anchors_jump() -> None:
    pieces = [
        (10 * page + n, Paragraph(text))
        for page, number in enumerate((7, 8, 9, 10), start=1)
        for n, text in enumerate([str(number), f"Body text {page} runs here."])
    ]
    # The last page's anchor skips ahead, so its number no longer keeps the others' offset.
    anchors = [(10, 107), (20, 108), (30, 109), (40, 140)]

    (found,) = epub_pages.find([epub_pages.SpineFile(pieces, anchors)])

    assert found.dropped == {10, 20, 30, 40}


def test_the_extractor_version_moves_so_a_held_book_is_extracted_again() -> None:
    assert epub.EXTRACTOR_VERSION != "epub-3"


def test_a_chapter_title_beside_a_page_number_is_read_and_cuts(tmp_path: Path) -> None:
    # One table of contents entry, so the ladder cuts at the chapter titles: each
    # chapter's page opens on its number, then "Chapter N", whose key loses its digit.
    chapters: list[Chapter] = []
    number = 1
    for spine in range(2):
        pages: list[str] = []
        for chapter in range(1, 4):
            title = f"Chapter {spine * 3 + chapter}"
            for page in range(2):
                top = [f'<a id="p{number + OFFSET}"></a>{number}']
                top += [title] if page == 0 else [AUTHOR_HEADS[0]]
                body = prose(spine, number, 3)
                pages.append("".join(f'<p class="calibre1">{t} </p>' for t in [*top, *body]))
                number += 1
        chapters.append(Chapter(f"index_split_{spine:03d}", "".join(pages)))
    book = Book(chapters=chapters, toc=[Toc("Start", "index_split_000.xhtml")])

    found = extracted(book, tmp_path)

    titles = [f"Chapter {n}" for n in range(1, 7)]
    assert [section.title for section in found.sections] == titles
    assert [section.blocks[0] for section in found.sections] == [Paragraph(t) for t in titles]
    assert AUTHOR_HEADS[0] not in all_text(found)
    assert not any(re.fullmatch(r"\s*\d+\s*", text) for text in all_text(found))


def test_a_roman_page_number_is_found_though_the_ladder_reads_it_as_a_title() -> None:
    numerals = ("vii", "viii", "ix", "x")
    pieces = [
        (10 * page + n, Paragraph(text))
        for page, numeral in enumerate(numerals, start=1)
        for n, text in enumerate([numeral, f"Front matter {page} runs on here."])
    ]
    anchors = [(10 * page, page) for page in range(1, 5)]
    titles = frozenset(10 * page for page in range(1, 5))

    (found,) = epub_pages.find([epub_pages.SpineFile(pieces, anchors, titles=titles)])

    assert found.dropped == titles
