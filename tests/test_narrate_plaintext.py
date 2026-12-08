"""A plain-text book, Project Gutenberg's included, read by the heading path (#100, from #70).

#70's Test Planning for this slice: Gutenberg stripping and chapter lines, and
hard-wrap joining. The fixture is ``tests/fixtures/books/pride-and-prejudice/``.
"""

from __future__ import annotations

import hashlib
import textwrap
from pathlib import Path
from typing import TYPE_CHECKING

from deadwax.narrate.commits import BookStore
from deadwax.narrate.extract import EXTRACTOR_VERSIONS, extract_file
from deadwax.narrate.paths import BookPaths
from deadwax.narrate.plaintext import EXTRACTOR_VERSION, NO_END_WARNING, PlainTextExtractor
from deadwax.narrate.textcache import Heading, Paragraph, SceneBreak, TextCache
from deadwax.sync.repository import Repository

if TYPE_CHECKING:
    from deadwax.narrate.protocols import ExtractedSection, Extraction

FIXTURES = Path(__file__).parent / "fixtures" / "books" / "pride-and-prejudice"
GUTENBERG = FIXTURES / "pride-and-prejudice.txt"
NO_END = FIXTURES / "no-end-marker.txt"
#: Words that stand only in Gutenberg's header or licence, never in the novel.
WRAPPER_WORDS = ("Project Gutenberg", "eBook", "License", "Release date", "Updated editions")


def _text(section: ExtractedSection) -> str:
    return " ".join(block.text for block in section.blocks if not isinstance(block, SceneBreak))


def _chapters(found: Extraction) -> list[ExtractedSection]:
    return [s for s in found.sections if s.title and s.title.startswith("CHAPTER")]


def _extracted(tmp_path: Path, text: str) -> Extraction:
    source = tmp_path / "book.txt"
    source.write_text(text, encoding="utf-8")
    return PlainTextExtractor().extract(source)


# --- the scenarios -----------------------------------------------------------


def test_a_gutenberg_text_is_cut_into_its_30_chapters_without_header_or_licence() -> None:
    found = PlainTextExtractor().extract(GUTENBERG)

    chapters = _chapters(found)
    assert len(chapters) == 30
    assert [s.title for s in chapters[:3]] == ["CHAPTER I.", "CHAPTER II.", "CHAPTER III."]
    assert all(s.include for s in chapters)
    every_word = " ".join(_text(section) for section in found.sections)
    for word in WRAPPER_WORDS:
        assert word not in every_word
    assert _text(chapters[0]).startswith("CHAPTER I. It is a truth universally acknowledged")
    assert _text(chapters[-1]).endswith("such a neighbour as were not often met with.")
    assert (found.title, found.author, found.language) == (
        "Pride and Prejudice",
        "Jane Austen",
        "en",
    )
    assert found.held is None


def test_hard_wrapped_paragraphs_are_each_one_block(tmp_path: Path) -> None:
    paragraphs = [
        "It was the best of times, it was the worst of times, it was the age of wisdom, "
        "it was the age of foolishness, it was the epoch of belief, it was the epoch of "
        "incredulity, it was the season of Light, it was the season of Darkness.",
        "There were a king with a large jaw and a queen with a plain face, on the throne "
        "of England; there were a king with a large jaw and a queen with a fair face, on "
        "the throne of France.",
        "It was the year of Our Lord one thousand seven hundred and seventy-five. Spiritual "
        "revelations were conceded to England at that favoured period, as at this.",
    ]
    wrapped = "\n\n".join(textwrap.fill(each, 72) for each in paragraphs)
    assert all(len(line) <= 72 for line in wrapped.splitlines())

    found = _extracted(tmp_path, wrapped + "\n")

    (section,) = found.sections
    assert section.blocks == tuple(Paragraph(each) for each in paragraphs)


# --- around the scenarios ----------------------------------------------------


def test_a_missing_end_marker_stops_at_the_licence_and_warns_the_last_section() -> None:
    found = PlainTextExtractor().extract(NO_END)

    chapters = _chapters(found)
    assert [s.title for s in chapters] == ["CHAPTER I.", "CHAPTER II.", "CHAPTER III."]
    last = found.sections[-1]
    assert NO_END_WARNING in last.warnings
    assert all(NO_END_WARNING not in s.warnings for s in found.sections[:-1])
    # What stood between the book and the licence is read; the licence is not.
    assert "Updated editions" in _text(last)
    assert "FULL PROJECT GUTENBERG LICENSE" not in _text(last)


def test_with_no_end_marker_and_no_licence_the_text_runs_to_its_last_line(
    tmp_path: Path,
) -> None:
    found = _extracted(
        tmp_path,
        "Title: Three Rooms\n\n*** START OF THE PROJECT GUTENBERG EBOOK THREE ROOMS ***\n\n"
        "The first room was empty.\n\nThe last line of the file.\n",
    )

    assert _text(found.sections[-1]).endswith("The last line of the file.")
    assert NO_END_WARNING in found.sections[-1].warnings
    assert found.title == "Three Rooms"


def test_a_text_that_is_not_gutenbergs_is_read_whole(tmp_path: Path) -> None:
    found = _extracted(tmp_path, "Title: not a header\n\nThe whole of a note to self.\n")

    assert [_text(s) for s in found.sections] == [
        "Title: not a header The whole of a note to self."
    ]
    assert found.title is None
    assert all(NO_END_WARNING not in s.warnings for s in found.sections)


def test_a_chapter_line_is_a_heading_even_inside_a_paragraph(tmp_path: Path) -> None:
    text = "\n\n".join(
        f"Kapitel {n}\nDer Tag begann mit Regen, und der Weg war nass und lang.\n"
        for n in ("I", "II", "III")
    )

    found = _extracted(tmp_path, text)

    assert [s.title for s in found.sections] == ["Kapitel I", "Kapitel II", "Kapitel III"]
    assert found.sections[0].blocks == (
        Heading("Kapitel I"),
        Paragraph("Der Tag begann mit Regen, und der Weg war nass und lang."),
    )


def test_a_wrapped_line_that_reads_as_a_chapter_title_stays_in_its_paragraph(
    tmp_path: Path,
) -> None:
    endings = ("she would not\npart with.", "and so it was Chapter\nI.")
    text = "\n\n".join(
        f"CHAPTER {n}\n\nThe letter came on a Tuesday, and {ending}\n"
        for n, ending in zip(("I", "II", "III"), (*endings, "that was all."), strict=True)
    )

    found = _extracted(tmp_path, text)

    assert [s.title for s in found.sections] == ["CHAPTER I", "CHAPTER II", "CHAPTER III"]
    assert found.sections[0].blocks[1:] == (
        Paragraph("The letter came on a Tuesday, and she would not part with."),
    )
    assert found.sections[1].blocks[1:] == (
        Paragraph("The letter came on a Tuesday, and and so it was Chapter I."),
    )


def test_fewer_than_three_chapter_lines_do_not_cut(tmp_path: Path) -> None:
    found = _extracted(
        tmp_path, "CHAPTER I\n\nThe one and only chapter.\n\nCHAPTER II\n\nAnd its sequel.\n"
    )

    assert len(found.sections) == 1


def test_markup_in_the_text_is_read_as_words(tmp_path: Path) -> None:
    found = _extracted(tmp_path, "She wrote <b>bold</b> & signed it.\n")

    assert _text(found.sections[0]) == "She wrote <b>bold</b> & signed it."


def test_windows_1252_text_is_decoded(tmp_path: Path) -> None:
    source = tmp_path / "old.txt"
    source.write_bytes("Café “noir”\n".encode("cp1252"))

    found = PlainTextExtractor().extract(source)

    assert _text(found.sections[0]) == "Café “noir”"


def test_a_shared_txt_is_kept_byte_identical_and_recorded(checkout: Path, tmp_path: Path) -> None:
    paths = BookPaths(
        root=tmp_path / "audiobooks",
        inbox=tmp_path / "audiobooks-inbox",
        sources=tmp_path / "audiobooks-sources",
    )
    store = BookStore(checkout / "manifests" / "books", paths, Repository(checkout))

    slug = extract_file(GUTENBERG, store, TextCache(checkout / "cache" / "books"), engine=None)

    book = store.read(slug)
    digest = hashlib.sha256(GUTENBERG.read_bytes()).hexdigest()
    assert (book.id, book.source.format) == (digest, "txt")
    assert (paths.sources / f"{digest}.txt").read_bytes() == GUTENBERG.read_bytes()
    assert book.versions.extractor == EXTRACTOR_VERSION == EXTRACTOR_VERSIONS["txt"]
    assert sum(1 for s in book.sections if s.include) == 30
