"""Front and back matter left out by default, real chapters never (#86, slice 3 of #64).

The golden books under ``tests/fixtures/books/`` are public domain; see the README there.
"""

from __future__ import annotations

import json
import time
import zipfile
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from epub_builder import Book, Chapter, Toc, written

from deadwax.cli import main
from deadwax.narrate import skips
from deadwax.narrate.epub import EpubExtractor
from deadwax.narrate.protocols import ExtractedSection
from deadwax.narrate.textcache import Block, Heading, Paragraph

if TYPE_CHECKING:
    from deadwax.narrate.protocols import Extraction

FRONT, MIDDLE, BACK = 0.0, 0.5, 0.9
FIXTURES = Path(__file__).parent / "fixtures" / "books"


def section(title: str | None, *lines: str, words: int = 200) -> ExtractedSection:
    """A section titled ``title`` holding ``lines``, or ``words`` words of prose."""
    blocks: list[Block] = [Paragraph(line) for line in lines]
    blocks = blocks or [Paragraph(" ".join(["word"] * words))]
    if title is not None:
        blocks.insert(0, Heading(title))
    return ExtractedSection(
        title=title, blocks=tuple(blocks), language="und", include=True, include_reason="default"
    )


def skipped(placed: skips.Placed) -> str | None:
    """The reason ``placed`` is left out, or ``None`` if it is read."""
    (found,) = skips.apply([placed])
    return None if found.include else found.include_reason


def at(start: float, title: str | None, *lines: str, **extra: object) -> skips.Placed:
    return skips.Placed(section=section(title, *lines), start=start, **extra)  # type: ignore[arg-type]


# --- the title table ------------------------------------------------------------


@pytest.mark.parametrize(
    ("title", "matter"),
    [
        ("Contents", "contents"),
        ("Table of Contents", "contents"),
        ("Inhalt", "contents"),
        ("Inhaltsverzeichnis", "contents"),
        ("Copyright", "copyright"),
        ("Impressum", "copyright"),
        ("Dedication", "dedication"),
        ("Widmung", "dedication"),
        ("Acknowledgements", "acknowledgements"),
        ("Acknowledgments", "acknowledgements"),
        ("Danksagung", "acknowledgements"),
        ("Dank", "acknowledgements"),
        ("List of Figures", "list of figures"),
        ("Abbildungsverzeichnis", "list of figures"),
        ("List of Tables", "list of tables"),
        ("Tabellenverzeichnis", "list of tables"),
        ("About the Author", "about the author"),
        ("Über die Autorin", "about the author"),
        ("Also by Jane Doe", "also by"),
        ("Vom selben Autor", "also by"),
    ],
)
def test_front_matter_titles_are_skipped_in_english_and_german(title: str, matter: str) -> None:
    assert skipped(at(FRONT, title)) == f"{matter} (title)"


@pytest.mark.parametrize(
    ("title", "matter"),
    [
        ("Index", "index"),
        ("Register", "index"),
        ("Personenregister", "index"),
        ("Sachregister", "index"),
        ("Stichwortverzeichnis", "index"),
        ("Bibliography", "bibliography"),
        ("References", "bibliography"),
        ("Works Cited", "bibliography"),
        ("Literaturverzeichnis", "bibliography"),
        ("Literatur", "bibliography"),
        ("Bibliographie", "bibliography"),
        ("Quellen", "bibliography"),
        ("Notes", "notes"),
        ("Endnotes", "notes"),
        ("Anmerkungen", "notes"),
        ("Endnoten", "notes"),
        ("Glossary", "glossary"),
        ("Glossar", "glossary"),
        ("Leseprobe", "excerpt"),
    ],
)
def test_back_matter_titles_are_skipped_in_english_and_german(title: str, matter: str) -> None:
    assert skipped(at(BACK, title)) == f"{matter} (title)"


@pytest.mark.parametrize(
    "title",
    ["Notes from Underground", "Index of Forbidden Things", "Contents of a Dead Man's Pocket"],
)
def test_a_title_is_matched_whole(title: str) -> None:
    assert skipped(at(BACK, title)) is None


def test_back_matter_is_read_outside_the_last_quarter() -> None:
    assert skipped(at(MIDDLE, "Notes")) is None
    assert skipped(at(FRONT, "Index")) is None


def test_front_matter_is_read_outside_the_first_fifteen_percent() -> None:
    assert skipped(at(MIDDLE, "Dedication")) is None
    assert skipped(at(BACK, "Dedication")) is None


def test_either_the_files_or_the_words_put_a_section_in_the_window() -> None:
    by_words = skips.Placed(section=section("Dedication"), start=MIDDLE, word_start=FRONT)
    by_files = skips.Placed(section=section("Notes"), start=BACK, word_start=MIDDLE)
    neither = skips.Placed(section=section("Notes"), start=MIDDLE, word_start=MIDDLE)

    assert skipped(by_words) == "dedication (title)"
    assert skipped(by_files) == "notes (title)"
    assert skipped(neither) is None


@pytest.mark.parametrize(
    "title",
    ["Preface", "Vorwort", "Foreword", "Geleitwort", "Introduction", "Einleitung"]
    + ["Prologue", "Prolog", "Epilogue", "Epilog", "Afterword", "Nachwort"],
)
def test_the_always_kept_are_kept_however_short(title: str) -> None:
    placed = skips.Placed(section=section(title, "Brief."), start=FRONT, kinds=frozenset({"toc"}))

    assert skipped(placed) is None


def test_an_appendix_is_kept_with_a_warning() -> None:
    (found,) = skips.apply([at(BACK, "Appendix B: Tables of Tides")])

    assert found.include
    assert found.warnings == (skips.APPENDIX_WARNING,)


# --- markup and landmarks ---------------------------------------------------------


def test_markup_says_what_a_section_is() -> None:
    placed = at(FRONT, "A Note", kinds=frozenset({"doc-dedication"}))

    assert skipped(placed) == "dedication (epub:type doc-dedication)"


def test_a_landmark_says_what_a_section_is() -> None:
    placed = at(BACK, "Further Reading", landmarks=frozenset({"bibliography"}))

    assert skipped(placed) == "bibliography (landmark bibliography)"


def test_markup_is_read_before_the_title() -> None:
    placed = at(FRONT, "Contents", kinds=frozenset({"copyright-page"}))

    assert skipped(placed) == "copyright (epub:type copyright-page)"


# --- Project Gutenberg's boilerplate (#107) -----------------------------------------


@pytest.mark.parametrize("start", [FRONT, MIDDLE, BACK])
def test_gutenberg_boilerplate_markup_is_skipped_wherever_it_stands(start: float) -> None:
    placed = at(start, None, "This eBook is for the use of anyone anywhere.", boilerplate=True)

    assert skipped(placed) == "project gutenberg boilerplate (class pg-boilerplate)"


@pytest.mark.parametrize(
    "title",
    ["The Full Project Gutenberg License", "THE FULL PROJECT GUTENBERG™ LICENSE"]
    + ["Full Project Gutenberg(tm) Licence"],
)
def test_the_gutenberg_license_is_skipped_by_its_whole_title(title: str) -> None:
    assert skipped(at(MIDDLE, title)) == "project gutenberg boilerplate (title)"


def test_a_title_naming_gutenberg_in_passing_is_read() -> None:
    assert skipped(at(BACK, "On the Full Project Gutenberg License and Its Readers")) is None


# --- content signatures and short front matter --------------------------------------


def test_a_page_of_entries_ending_in_page_numbers_is_a_contents_page() -> None:
    lines = ("The Storm . . . 1", "The Pier 14", "The Old Man ... 33", "A Last Word 61")

    assert skipped(at(BACK, "What Lies Within", *lines)) == "contents (looks like a contents page)"


def test_a_page_of_links_is_a_contents_page() -> None:
    lines = ("The Storm", "The Pier", "The Old Man", "A Last Word")

    placed = at(FRONT, "What Lies Within", *lines, linked_lines=4)

    assert skipped(placed) == "contents (looks like a contents page)"


def test_runs_of_terms_and_page_numbers_are_an_index() -> None:
    lines = ("Bismarck, 12, 45-47", "Bremen, 3", "Danzig, 88, 90", "harbour, the, 7")

    assert skipped(at(BACK, "Persons and Places", *lines)) == "index (looks like an index)"


@pytest.mark.parametrize(
    "line",
    [". " * 50_000 + "z", " " * 100_000 + "z", "a" + "." * 100_000 + "z", "x, " * 30_000 + "z"],
)
def test_a_crafted_line_is_classified_quickly(line: str) -> None:
    started = time.perf_counter()

    skips.apply([at(BACK, "Within", line, line, line)])

    assert time.perf_counter() - started < 1.0


def test_prose_is_neither_contents_nor_index() -> None:
    lines = (
        "He counted the boats, all 12 of them.",
        "It was 1888.",
        "Nothing more.",
    )

    assert skipped(at(BACK, "The Count", *lines)) is None


def test_a_short_untitled_section_at_the_front_is_skipped() -> None:
    placed = skips.Placed(section=section(None, "For A., who waited."), start=FRONT)

    assert skipped(placed) == "short front matter (4 words)"


def test_a_short_chapter_or_divider_at_the_front_is_kept() -> None:
    assert skipped(at(FRONT, "Chapter 1", "It began.")) is None
    assert skipped(at(FRONT, "Part One")) is None
    assert skipped(at(MIDDLE, None, "A short interlude.")) is None


def test_an_excluded_section_keeps_its_reason() -> None:
    placed = skips.Placed(
        section=ExtractedSection(
            title="Contents", blocks=(), language="und", include=False, include_reason="linear=no"
        ),
        start=FRONT,
    )

    assert skipped(placed) == "linear=no"


# --- scenario 1: front and back matter are excluded ---------------------------------


def matter_book() -> Book:
    """A cover, contents, dedication, prologue, 14 chapters, epilogue, notes and an index."""
    chapters = [
        Chapter("cover", '<section epub:type="cover"><p>The Tide</p><p>N. Body</p></section>'),
        Chapter(
            "contents",
            "<h1>Contents</h1>"
            + "".join(f'<p><a href="ch{n}.xhtml">Chapter {n}</a></p>' for n in range(1, 15)),
        ),
        Chapter("dedication", "<h1>Dedication</h1><p>For my mother, who knew the sea.</p>"),
        Chapter("prologue", "<h1>Prologue</h1><p>The water rose before anyone woke.</p>"),
        *(
            Chapter(f"ch{n}", f"<h1>Chapter {n}</h1>" + written("en", f"Chapter {n}", 2))
            for n in range(1, 14)
        ),
        Chapter("underground", "<h1>Notes from Underground</h1>" + written("en", "Under", 2)),
        Chapter("epilogue", "<h1>Epilogue</h1><p>The river went back to its bed.</p>"),
        Chapter("notes", "<h1>Notes</h1><p>1. The flood of that year is real.</p>"),
        Chapter(
            "index",
            "<h1>Index</h1><p>boats, 3, 14</p><p>pier, 7</p><p>river, 1, 12-15</p><p>tide, 9</p>",
        ),
    ]
    toc = [
        Toc(title, f"{name}.xhtml")
        for name, title in [
            ("cover", "Cover"),
            ("contents", "Contents"),
            ("dedication", "Dedication"),
            ("prologue", "Prologue"),
            *((f"ch{n}", f"Chapter {n}") for n in range(1, 14)),
            ("underground", "Notes from Underground"),
            ("epilogue", "Epilogue"),
            ("notes", "Notes"),
            ("index", "Index"),
        ]
    ]
    return Book(chapters=chapters, toc=toc)


def flags(extraction: Extraction) -> dict[str | None, tuple[bool, str]]:
    return {s.title: (s.include, s.include_reason) for s in extraction.sections}


def test_front_and_back_matter_are_excluded(
    checkout: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(checkout)
    monkeypatch.setenv("DEADWAX_AUDIOBOOK_ROOT", str(tmp_path / "audiobooks"))
    monkeypatch.setenv("DEADWAX_AUDIOBOOK_INBOX", str(tmp_path / "inbox"))
    monkeypatch.setenv("DEADWAX_AUDIOBOOK_SOURCES", str(tmp_path / "audiobooks-sources"))
    (tmp_path / "audiobooks").mkdir()
    upload = matter_book().write(tmp_path / "the-tide.epub")

    assert main(["narrate", "--extract", str(upload)]) == 0

    manifest = checkout / "manifests" / "books" / "a-synthetic-book.json"
    document = json.loads(manifest.read_text(encoding="utf-8"))
    by_title = {s["title"]: (s["include"], s["include_reason"]) for s in document["sections"]}
    assert by_title["Cover"] == (False, "cover (epub:type cover)")
    assert by_title["Contents"] == (False, "contents (title)")
    assert by_title["Dedication"] == (False, "dedication (title)")
    assert by_title["Notes"] == (False, "notes (title)")
    assert by_title["Index"] == (False, "index (title)")
    for title in ("Prologue", "Epilogue", "Notes from Underground", "Chapter 1", "Chapter 13"):
        assert by_title[title] == (True, "default"), title
    assert (document["language"], document["state"]) == ("en", "extracted")


def test_the_same_matter_is_found_without_its_titles(tmp_path: Path) -> None:
    """Retitled, the contents page is known by its links and the index by its entries."""
    book = matter_book()
    renamed = {"Contents": "Within", "Index": "Persons and Places"}
    book.toc = [Toc(renamed.get(t.title, t.title), t.href) for t in book.toc]
    book.chapters = [
        Chapter(c.id, c.body.replace("<h1>Contents</h1>", "").replace("<h1>Index</h1>", ""))
        for c in book.chapters
    ]

    found = EpubExtractor().extract(book.write(tmp_path / "book.epub"))

    assert flags(found)["Within"] == (False, "contents (looks like a contents page)")
    assert flags(found)["Persons and Places"] == (False, "index (looks like an index)")


def test_landmarks_and_the_guide_both_name_matter(tmp_path: Path) -> None:
    for kind in ("nav", "ncx"):
        book = matter_book()
        book.toc_kind = kind
        book.chapters[2] = Chapter("dedication", "<h1>For Her</h1><p>For my mother.</p>")
        book.landmarks = [("dedication", "dedication.xhtml"), ("bodymatter", "ch1.xhtml")]
        book.toc = [t if t.title != "Dedication" else Toc("For Her", t.href) for t in book.toc]

        found = EpubExtractor().extract(book.write(tmp_path / f"{kind}.epub"))

        assert flags(found)["For Her"] == (False, "dedication (landmark dedication)"), kind
        assert flags(found)["Chapter 1"] == (True, "default"), kind


def test_skips_come_before_the_checks(tmp_path: Path) -> None:
    """A skipped section is not warned as short: the checks count only what is read."""
    found = EpubExtractor().extract(matter_book().write(tmp_path / "book.epub"))

    dedication = next(s for s in found.sections if s.title == "Dedication")
    assert dedication.warnings == ()


# --- the golden books --------------------------------------------------------------


def golden(name: str, tmp_path: Path) -> Extraction:
    """A book under ``tests/fixtures/books/``, zipped as an EPUB with its mimetype first."""
    tree = FIXTURES / name
    upload = tmp_path / f"{name}.epub"
    with zipfile.ZipFile(upload, "w") as archive:
        archive.write(tree / "mimetype", "mimetype", zipfile.ZIP_STORED)
        for path in sorted(tree.rglob("*")):
            if path.is_file() and path.name != "mimetype":
                archive.write(path, path.relative_to(tree).as_posix(), zipfile.ZIP_DEFLATED)
    return EpubExtractor().extract(upload)


def outline(extraction: Extraction) -> list[tuple[str | None, bool, str]]:
    """Each section's title, include flag and the opening words of its first paragraph."""
    return [(s.title, s.include, opening(s)) for s in extraction.sections]


def opening(found: ExtractedSection, words: int = 6) -> str:
    text = next((b.text for b in found.blocks if isinstance(b, Paragraph)), "")
    return " ".join(text.split()[:words])


def prose(found: ExtractedSection) -> str:
    return " ".join(" ".join(b.text.split()) for b in found.blocks if isinstance(b, Paragraph))


LICENSE = ("THE FULL PROJECT GUTENBERG™ LICENSE", False, "PLEASE READ THIS BEFORE YOU DISTRIBUTE")
#: Gutenberg's footer before its licence, cut from the last chapter that shares its file.
END = (None, False, "*** END OF THE PROJECT GUTENBERG")
BOILERPLATE = "project gutenberg boilerplate (class pg-boilerplate)"


def assert_boilerplate_alone(found: Extraction, last_words: str) -> None:
    """The header and footer excluded as boilerplate, and the last chapter whole without them."""
    header, *_, last, end, license_ = found.sections
    for each in (header, end, license_):
        assert each.include_reason == BOILERPLATE
    assert prose(header).startswith("This eBook is for the use of anyone")
    assert prose(end).endswith("START: FULL LICENSE")
    assert last.include
    assert last_words in prose(last)
    assert "PROJECT GUTENBERG" not in prose(last).upper()


def test_the_english_golden_book(tmp_path: Path) -> None:
    found = golden("notes-from-underground", tmp_path)

    assert (found.title, found.language, found.held) == ("Notes from the Underground", "en", None)
    assert outline(found) == [
        (None, False, "This eBook is for the use"),
        ("Notes from the Underground", False, ""),
        ("Contents", False, "NOTES FROM THE UNDERGROUND"),
        ("NOTES FROM THE UNDERGROUND[*] A NOVEL", True, "* The author of the diary"),
        ("PART I Underground", True, ""),
        ("I", True, "I am a sick man.... I"),
        ("II", True, "I want now to tell you,"),
        ("III", True, "With people who know how to"),
        ("IV", True, "“Ha, ha, ha! You will be"),
        ("V", True, "Come, can a man who attempts"),
        ("VI", True, "Oh, if I had done nothing"),
        ("VII", True, "But these are all golden dreams."),
        ("VIII", True, "“Ha! ha! ha! But you know"),
        ("IX", True, "Gentlemen, I am joking, and I"),
        ("X", True, "You believe in a palace of"),
        ("XI", True, "The long and the short of"),
        ("PART II À Propos of the Wet Snow", True, "When from dark error’s subjugation My"),
        ("I", True, "At that time I was only"),
        ("II", True, "But the period of my dissipation"),
        ("III", True, "I found two of my old"),
        ("IV", True, "I had been certain the day"),
        ("V", True, "“So this is it, this is"),
        ("VI", True, "... Somewhere behind a screen a"),
        ("VII", True, "“Oh, hush, Liza! How can you"),
        ("VIII", True, "It was some time, however, before"),
        ("IX", True, "“Into my house come bold and"),
        ("X", True, "A quarter of an hour later"),
        END,
        LICENSE,
    ]
    assert_boilerplate_alone(found, "ended it with moral subjugation")
    title, contents = found.sections[1:3]
    assert title.include_reason == "short front matter (7 words)"
    assert contents.include_reason == "contents (title)"


def test_the_german_golden_book(tmp_path: Path) -> None:
    found = golden("die-verwandlung", tmp_path)

    assert (found.title, found.language, found.held) == ("Die Verwandlung", "de", None)
    assert outline(found) == [
        (None, False, "This eBook is for the use"),
        ("DIE VERWANDLUNG", False, "VON FRANZ KAFKA"),
        ("I.", True, "Als Gregor Samsa eines Morgens aus"),
        ("II.", True, "Erst in der Abenddämmerung erwachte Gregor"),
        ("III.", True, "Die schwere Verwundung Gregors, an der"),
        END,
        LICENSE,
    ]
    assert_boilerplate_alone(found, "abseits in einem Winkel.")
    assert {s.language for s in found.sections[2:5]} == {"de"}
    # Gutenberg's page anchor (Page_6) sits mid-sentence: nothing is spoken for it, nothing lost.
    assert "ein wenig weiterschliefe und alle Narrheiten vergäße" in prose(found.sections[2])
    # Excluded, the English licence is neither counted towards the book's language nor warned.
    assert found.sections[6].warnings == ()
