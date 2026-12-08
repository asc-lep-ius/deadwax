"""A book's language from its stopwords, ``dc:language`` only to confirm (#86, slice 3 of #64)."""

from __future__ import annotations

import json
import re
from typing import TYPE_CHECKING

import pytest
from epub_builder import SENTENCES, Book, Chapter, Toc, written

from deadwax.cli import main
from deadwax.narrate import epub, language
from deadwax.narrate.epub import EpubExtractor
from deadwax.narrate.manifest import HeldOn
from deadwax.narrate.protocols import ExtractedSection
from deadwax.narrate.textcache import Paragraph

if TYPE_CHECKING:
    from pathlib import Path

    from deadwax.narrate.protocols import Extraction

UNSURE_HOLD = HeldOn(kind="language", value="und")


def text(language_: str, times: int = 4) -> str:
    return " ".join(SENTENCES[language_] * times)


def section(body: str, *, include: bool = True) -> ExtractedSection:
    return ExtractedSection(
        title="Letter",
        blocks=(Paragraph(body),),
        language="und",
        include=include,
        include_reason="default" if include else "contents (title)",
    )


def novel(language_: str, *, declared: str, letter: str | None = None) -> Book:
    """Eight chapters in ``language_``; the fourth in ``letter``'s language, if given."""
    chapters = [
        Chapter(
            f"ch{n}",
            f"<h2>Chapter {n}</h2>"
            + written(letter if letter and n == 4 else language_, f"Part {n}", 3),
        )
        for n in range(1, 9)
    ]
    toc = [Toc(f"Chapter {n}", f"ch{n}.xhtml") for n in range(1, 9)]
    return Book(chapters=chapters, toc=toc, language=declared)


def extracted(book: Book, tmp_path: Path) -> Extraction:
    return EpubExtractor().extract(book.write(tmp_path / "book.epub"))


# --- the stopwords -------------------------------------------------------------


@pytest.mark.parametrize(("written_in", "detected"), [("en", "en"), ("de", "de"), ("fr", "und")])
def test_stopwords_tell_english_from_german_and_neither(written_in: str, detected: str) -> None:
    assert language.measure(text(written_in)).language == detected


def test_no_word_is_both_an_english_and_a_german_stopword() -> None:
    assert not language.ENGLISH_STOPWORDS & language.GERMAN_STOPWORDS


def test_a_close_mix_is_unsure() -> None:
    assert language.measure(text("en", 2) + " " + text("de", 2)).language == "und"


@pytest.mark.parametrize(
    ("value", "expected"),
    [("en-US", "en"), ("EN", "en"), ("ger", "de"), ("de_AT", "de"), ("fr", "fr"), ("", None)],
)
def test_dc_language_is_read_as_its_primary_tag(value: str, expected: str | None) -> None:
    assert language.declared(value) == expected


def test_metadata_never_outvotes_plain_text() -> None:
    assert language.main_language([text("de")], "en") == ("de", None)


def test_a_narrow_lead_against_the_metadata_is_unsure() -> None:
    # English leads by about 3.5 to 1: clear on its own, not enough to overrule "de".
    mixed = text("en", 3) + " " + text("de", 1)

    assert language.main_language([mixed], None) == ("en", None)
    assert language.main_language([mixed], "en") == ("en", None)
    found, reason = language.main_language([mixed], "de")
    assert found == "und"
    assert reason is not None and "declares de" in reason


def test_a_french_book_is_unsure_whatever_it_declares() -> None:
    for declared in ("fr", "en", "de", None):
        found, reason = language.main_language([text("fr")], declared)
        assert found == "und"
        assert reason is not None and reason.startswith("language unsure")


# --- each section ----------------------------------------------------------------


def test_a_section_in_another_language_is_warned_and_stays_included() -> None:
    (labelled,) = language.label([section(text("de"))], "en")

    assert labelled.language == "de"
    assert labelled.include
    assert labelled.warnings == ("language: reads as de, not the book's en; read in the en voice",)


def test_a_section_too_short_to_tell_takes_the_books_language() -> None:
    (labelled,) = language.label([section("Dear Anna,")], "de")

    assert (labelled.language, labelled.warnings) == ("de", ())


def test_an_excluded_section_is_not_warned() -> None:
    (labelled,) = language.label([section(text("de"), include=False)], "en")

    assert (labelled.language, labelled.warnings) == ("de", ())


# --- the acceptance scenarios ------------------------------------------------------


def test_a_german_book_with_english_metadata_is_german(tmp_path: Path) -> None:
    found = extracted(novel("de", declared="en"), tmp_path)

    assert found.language == "de"
    assert found.held is None
    assert {s.language for s in found.sections} == {"de"}


def test_a_french_book_is_held_as_language_unsure(tmp_path: Path) -> None:
    found = extracted(novel("fr", declared="fr"), tmp_path)

    assert found.language == "und"
    assert found.held is not None
    assert found.held[0].startswith("language unsure")
    assert found.held[1] == UNSURE_HOLD


def test_an_english_novel_with_a_german_letter(tmp_path: Path) -> None:
    found = extracted(novel("en", declared="en", letter="de"), tmp_path)

    assert found.language == "en"
    assert found.held is None
    letter = found.sections[3]
    assert (letter.title, letter.language, letter.include) == ("Chapter 4", "de", True)
    assert any(w.startswith("language: reads as de") for w in letter.warnings)
    assert not any(
        w.startswith("language") for s in found.sections if s is not letter for w in s.warnings
    )


def prose(found: ExtractedSection) -> str:
    return " ".join(b.text for b in found.blocks if isinstance(b, Paragraph))


HEADER = (
    '<header class="pg-boilerplate pgheader" id="pg-header" lang="en">'
    "<h2>The Project Gutenberg eBook of Die Geschichte</h2>"
    + written("en", "This eBook is for the use of anyone anywhere", 2)
    + "<p>*** START OF THE PROJECT GUTENBERG EBOOK DIE GESCHICHTE ***</p></header>"
)
LICENSE_TITLE = "THE FULL PROJECT GUTENBERG™ LICENSE"
BOILERPLATE = "project gutenberg boilerplate (class pg-boilerplate)"


def footer(paragraphs: int) -> str:
    return (
        '<footer class="pg-boilerplate pgheader" id="pg-footer" lang="en">'
        "<p>*** END OF THE PROJECT GUTENBERG EBOOK DIE GESCHICHTE ***</p>"
        f'<h2 id="pg-footer-heading">{LICENSE_TITLE}</h2>'
        + written("en", "Section", paragraphs)
        + "</footer>"
    )


def gutenberg(*, fragments: bool) -> Book:
    """A short German Gutenberg book: the header shares a file with chapter 1, the licence
    with the last chapter, and only the chapters are in the table of contents.

    With ``fragments`` each entry points at its chapter's heading, below the header;
    without, at the top of the file, so the header and chapter 1 start as one section.
    """
    body = [f'<h2 id="k{n}">Kapitel {n}</h2>' + written("de", f"Teil {n}", 2) for n in range(1, 4)]
    body[0], body[-1] = HEADER + body[0], body[-1] + footer(12)
    anchor = "#k{}" if fragments else ""
    return Book(
        chapters=[Chapter(f"k{n}", markup) for n, markup in enumerate(body, 1)],
        toc=[Toc(f"Kapitel {n}", f"k{n}.xhtml" + anchor.format(n)) for n in range(1, 4)],
        language="de",
    )


@pytest.mark.parametrize("fragments", [True, False], ids=["cut-below-header", "cut-at-file-top"])
def test_a_short_german_gutenberg_book_is_german(tmp_path: Path, fragments: bool) -> None:
    """The English boilerplate outweighs its German, but is skipped and so not counted."""
    found = extracted(gutenberg(fragments=fragments), tmp_path)

    assert (found.language, found.held) == ("de", None)
    read = [s for s in found.sections if s.include]
    assert [s.title for s in read] == ["Kapitel 1", "Kapitel 2", "Kapitel 3"]
    assert {s.language for s in read} == {"de"}
    assert all("Gutenberg" not in prose(s) for s in read)
    assert prose(read[0]).startswith("Teil 1 1.")
    assert prose(read[-1]).startswith("Teil 3 1.")
    header, *_, end = found.sections
    assert (header.title, header.include, header.include_reason) == (None, False, BOILERPLATE)
    assert (end.include, end.include_reason) == (False, BOILERPLATE)
    assert prose(header).startswith("This eBook is for the use of anyone anywhere")
    assert language.measure(prose(header) + " " + prose(end)).language == "en"


def test_book_text_after_a_licence_entry_is_not_excluded_by_its_title(tmp_path: Path) -> None:
    """An entry pointing into the licence names the licence, never the text after it."""
    chapters = [
        Chapter(f"k{n}", f"<h2>Kapitel {n}</h2>" + written("de", f"Teil {n}", 2)) for n in (1, 2)
    ]
    chapters[-1] = Chapter("k2", chapters[-1].body + footer(4))
    chapters.append(Chapter("nachwort", "<p>" + " ".join(["Gregor schlief."] * 40) + "</p>"))
    toc = [Toc(f"Kapitel {n}", f"k{n}.xhtml") for n in (1, 2)]
    toc.append(Toc(LICENSE_TITLE, "k2.xhtml#pg-footer-heading"))
    found = extracted(Book(chapters=chapters, toc=toc, language="de"), tmp_path)

    *_, licence, after = found.sections
    assert (licence.title, licence.include) == (LICENSE_TITLE, False)
    assert prose(after).startswith("Gregor schlief.")
    assert (after.title, after.include) == (None, True)


def test_markup_after_the_header_still_says_what_a_section_is(tmp_path: Path) -> None:
    dedication = (
        '<section epub:type="dedication"><p>' + " ".join(["Für M."] * 100) + "</p></section>"
    )
    chapters = [Chapter("front", HEADER + dedication)]
    chapters += [
        Chapter(f"k{n}", f"<h2>Kapitel {n}</h2>" + written("de", f"Teil {n}", 9)) for n in (1, 2, 3)
    ]
    toc = [Toc("Widmung?", "front.xhtml")]
    toc += [Toc(f"Kapitel {n}", f"k{n}.xhtml") for n in (1, 2, 3)]
    found = extracted(Book(chapters=chapters, toc=toc, language="de"), tmp_path)

    header, widmung = found.sections[:2]
    assert header.include_reason == BOILERPLATE
    assert (widmung.title, widmung.include_reason) == (
        "Widmung?",
        "dedication (epub:type dedication)",
    )


def test_the_held_french_book_says_so_in_its_manifest(
    checkout: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(checkout)
    monkeypatch.setenv("DEADWAX_AUDIOBOOK_ROOT", str(tmp_path / "audiobooks"))
    monkeypatch.setenv("DEADWAX_AUDIOBOOK_INBOX", str(tmp_path / "inbox"))
    monkeypatch.setenv("DEADWAX_AUDIOBOOK_SOURCES", str(tmp_path / "audiobooks-sources"))
    (tmp_path / "audiobooks").mkdir()
    upload = novel("fr", declared="en").write(tmp_path / "roman.epub")

    assert main(["narrate", "--extract", str(upload)]) == 0

    manifest = checkout / "manifests" / "books" / "a-synthetic-book.json"
    document = json.loads(manifest.read_text(encoding="utf-8"))
    assert (document["language"], document["state"], document["held_on"]) == (
        "und",
        "held",
        {"language": "und"},
    )
    assert re.match(r"language unsure: ", document["held_reason"])


def test_the_extractor_version_moves_so_a_book_held_on_gutenberg_is_retried() -> None:
    """A German Gutenberg book held as language unsure before #107 clears on its own."""
    assert epub.EXTRACTOR_VERSION != "epub-4"
