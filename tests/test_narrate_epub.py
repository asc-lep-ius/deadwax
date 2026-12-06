"""``narrate --extract`` on EPUBs built in each test (#81 and #85, slices 1 and 2 of #64).

Every book here is synthetic, written by :mod:`epub_builder` from a few strings:
nothing copyrighted enters the repository, and nothing reaches the network.
"""

from __future__ import annotations

import hashlib
import json
import re
import zipfile
from typing import TYPE_CHECKING, Any

import pytest
from conftest import git
from epub_builder import Book, Chapter, Toc, paragraphs

from deadwax.cli import main
from deadwax.narrate import checks, epub, epub_container
from deadwax.narrate.commits import BookStore
from deadwax.narrate.epub import EpubError, EpubExtractor
from deadwax.narrate.extract import NORMALISER_VERSION, ExtractError, extract_file
from deadwax.narrate.manifest import HeldOn
from deadwax.narrate.paths import BookPaths
from deadwax.narrate.textcache import Heading, Paragraph, SceneBreak, TextCache
from deadwax.sync.repository import Repository

if TYPE_CHECKING:
    from pathlib import Path

    from deadwax.narrate.protocols import Extraction


def extracted(book: Book, tmp_path: Path) -> Extraction:
    return EpubExtractor().extract(book.write(tmp_path / "book.epub"))


def texts(extraction: Extraction) -> list[list[str]]:
    """Each section's blocks as the cache would show them, scene breaks as ``*``."""
    return [
        [
            "*" if isinstance(block, SceneBreak) else f"{type(block).__name__}:{block.text}"
            for block in section.blocks
        ]
        for section in extraction.sections
    ]


def all_paragraphs(extraction: Extraction) -> list[str]:
    return [
        block.text
        for section in extraction.sections
        for block in section.blocks
        if isinstance(block, Paragraph)
    ]


# --- the checkout -------------------------------------------------------------


@pytest.fixture
def paths(tmp_path: Path) -> BookPaths:
    found = BookPaths(
        root=tmp_path / "audiobooks",
        inbox=tmp_path / "audiobooks-inbox",
        sources=tmp_path / "audiobooks-sources",
    )
    found.root.mkdir()
    return found


@pytest.fixture
def run_in(checkout: Path, paths: BookPaths, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.chdir(checkout)
    monkeypatch.setenv("DEADWAX_AUDIOBOOK_ROOT", str(paths.root))
    monkeypatch.setenv("DEADWAX_AUDIOBOOK_INBOX", str(paths.inbox))
    monkeypatch.setenv("DEADWAX_AUDIOBOOK_SOURCES", str(paths.sources))
    return checkout


def spine_first_introduction() -> Book:
    chapters = [
        Chapter("intro", "<h2>Introduction</h2>" + paragraphs("Introduction", 3)),
        *(
            Chapter(f"ch{n}", f"<h2>Chapter {n}</h2>" + paragraphs(f"Chapter {n}", 3))
            for n in (1, 2)
        ),
    ]
    return Book(
        chapters=chapters,
        toc=[
            Toc("Introduction", "intro.xhtml"),
            Toc("Chapter 1", "ch1.xhtml"),
            Toc("Chapter 2", "ch2.xhtml"),
        ],
        manifest_order=["ch1", "ch2", "intro"],
    )


# --- the scenarios ------------------------------------------------------------


def test_spine_order_wins(run_in: Path, paths: BookPaths, tmp_path: Path) -> None:
    upload = spine_first_introduction().write(tmp_path / "frankenstein.epub")

    assert main(["narrate", "--extract", str(upload)]) == 0

    store = BookStore(run_in / "manifests" / "books", paths, Repository(run_in))
    book = store.read("a-synthetic-book")
    assert [section.title for section in book.sections] == [
        "Introduction",
        "Chapter 1",
        "Chapter 2",
    ]
    assert book.sections[0].preview.startswith("Introduction. Introduction paragraph 1")
    assert git(run_in, "log", "-1", "--format=%s") == "narrate: a-synthetic-book extracted"
    assert git(run_in, "status", "--porcelain", "--", "manifests") == ""
    book_id = hashlib.sha256(upload.read_bytes()).hexdigest()
    assert book.id == book_id
    assert (paths.sources / f"{book_id}.epub").read_bytes() == upload.read_bytes()
    cached = TextCache(run_in / "cache" / "books").read(book_id, 1)
    assert cached[0] == Heading("Introduction.")


def test_several_chapters_in_one_file(tmp_path: Path) -> None:
    body = "".join(
        f'<h2 id="c{n}">Chapter {n}</h2>' + paragraphs(f"Chapter {n}", 4) for n in (3, 4, 5)
    )
    book = Book(
        chapters=[Chapter("ch12", paragraphs("Chapter 1", 2)), Chapter("ch345", body)],
        toc=[Toc("Chapter 1", "ch12.xhtml")]
        + [Toc(f"Chapter {n}", f"ch345.xhtml#c{n}") for n in (3, 4, 5)],
    )

    found = extracted(book, tmp_path)

    assert [section.title for section in found.sections] == [
        "Chapter 1",
        "Chapter 3",
        "Chapter 4",
        "Chapter 5",
    ]
    for n, section in zip((3, 4, 5), found.sections[1:], strict=True):
        assert section.blocks[0] == Heading(f"Chapter {n}")
        assert {b.text for b in section.blocks[1:] if isinstance(b, Paragraph)} == {
            f"Chapter {n} paragraph {p} says something." for p in range(1, 5)
        }
    every = all_paragraphs(found)
    assert len(every) == len(set(every)) == 2 + 12


def test_headings_and_scene_breaks_are_marked(run_in: Path, tmp_path: Path) -> None:
    body = "<h2>The Storm</h2><p>The first scene ends.</p><p>* * *</p><p>The second begins.</p>"
    upload = Book(chapters=[Chapter("ch1", body)], toc=[Toc("The Storm", "ch1.xhtml")]).write(
        tmp_path / "storm.epub"
    )

    assert main(["narrate", "--extract", str(upload)]) == 0

    book_id = hashlib.sha256(upload.read_bytes()).hexdigest()
    lines = (run_in / "cache" / "books" / book_id / "01.txt").read_text().splitlines()
    assert lines == ["# The Storm.", "The first scene ends.", "*", "The second begins."]


def test_drm_holds_the_book(run_in: Path, paths: BookPaths, tmp_path: Path) -> None:
    book = spine_first_introduction()
    book.encrypted = ["OEBPS/ch1.xhtml", "OEBPS/ch2.xhtml"]
    upload = book.write(tmp_path / "locked.epub")

    assert main(["narrate", "--extract", str(upload)]) == 0

    store = BookStore(run_in / "manifests" / "books", paths, Repository(run_in))
    held = store.read("a-synthetic-book")
    assert held.state == "held"
    assert held.held_reason == "DRM: cannot be narrated"
    assert held.sections == ()


# --- what the scenarios rest on ----------------------------------------------


def test_bare_text_in_a_div_and_a_tail_after_a_nested_block_are_kept(tmp_path: Path) -> None:
    """The listener's pre-mortem: text outside any paragraph is still read."""
    body = (
        "<div>Bare words open the chapter."
        "<p>A proper paragraph.</p>"
        "Words trailing the paragraph, still in the div."
        "<div><p>Nested once.</p>And its own tail.</div>"
        "</div>"
    )
    found = extracted(
        Book(chapters=[Chapter("ch1", body)], toc=[Toc("One", "ch1.xhtml")]), tmp_path
    )

    assert all_paragraphs(found) == [
        "Bare words open the chapter.",
        "A proper paragraph.",
        "Words trailing the paragraph, still in the div.",
        "Nested once.",
        "And its own tail.",
    ]


def test_nested_blocks_are_read_once(tmp_path: Path) -> None:
    body = (
        "<blockquote><p>Quoted <em>once</em>.</p><p>Quoted twice.</p></blockquote>"
        "<ul><li><p>An item.</p></li></ul>"
        "<p>Before an image.</p><img src='x.png' alt='a picture'/><p>After it.</p>"
    )
    found = extracted(
        Book(chapters=[Chapter("ch1", body)], toc=[Toc("One", "ch1.xhtml")]), tmp_path
    )

    assert all_paragraphs(found) == [
        "Quoted once. Quoted twice.",
        "An item.",
        "Before an image.",
        "After it.",
    ]


def test_script_style_and_nav_are_not_read(tmp_path: Path) -> None:
    body = (
        "<script>var spoken = 'never';</script><nav><p>Skip to chapter</p></nav>"
        "<style>p { color: red }</style><p>Only this.</p>"
    )
    found = extracted(
        Book(chapters=[Chapter("ch1", body)], toc=[Toc("One", "ch1.xhtml")]), tmp_path
    )

    assert all_paragraphs(found) == ["Only this."]


def test_an_anchor_inside_a_heading_cuts_before_the_heading(tmp_path: Path) -> None:
    body = paragraphs("Opening", 2) + '<h2><a id="two"/>Chapter Two</h2>' + paragraphs("Second", 2)
    book = Book(
        chapters=[Chapter("ch", body), Chapter("end", paragraphs("End", 2))],
        toc=[
            Toc("Chapter One", "ch.xhtml"),
            Toc("Chapter Two", "ch.xhtml#two"),
            Toc("End", "end.xhtml"),
        ],
    )

    found = extracted(book, tmp_path)

    assert texts(found)[1][0] == "Heading:Chapter Two"
    assert "Heading:Chapter Two" not in texts(found)[0]


def test_a_spine_file_without_an_entry_joins_the_section_before(tmp_path: Path) -> None:
    book = Book(
        chapters=[
            Chapter("ch1", paragraphs("One", 2)),
            Chapter("ch1b", paragraphs("One continued", 2)),
            Chapter("ch2", paragraphs("Two", 2)),
            Chapter("ch3", paragraphs("Three", 2)),
        ],
        toc=[Toc("One", "ch1.xhtml"), Toc("Two", "ch2.xhtml"), Toc("Three", "ch3.xhtml")],
    )

    found = extracted(book, tmp_path)

    assert [section.title for section in found.sections] == ["One", "Two", "Three"]
    assert len(found.sections[0].blocks) == 4


def test_a_non_linear_item_is_excluded_and_joins_nothing(tmp_path: Path) -> None:
    book = Book(
        chapters=[
            # Long enough not to be skipped as short front matter.
            Chapter("ch1", prose("One", 12)),
            Chapter("notes", paragraphs("Note", 2), linear=False),
            Chapter("after", paragraphs("After the notes", 2)),
            Chapter("ch2", paragraphs("Two", 2)),
            Chapter("ch3", paragraphs("Three", 2)),
        ],
        toc=[Toc("One", "ch1.xhtml"), Toc("Two", "ch2.xhtml"), Toc("Three", "ch3.xhtml")],
    )

    found = extracted(book, tmp_path)

    flags = [(s.title, s.include, s.include_reason, len(s.blocks)) for s in found.sections]
    assert flags[:3] == [
        ("One", True, "default", 12),
        (None, False, "linear=no", 2),
        (None, True, "default", 2),
    ]


def test_the_ncx_is_read_when_there_is_no_nav(tmp_path: Path) -> None:
    book = spine_first_introduction()
    book.toc_kind = "ncx"

    found = extracted(book, tmp_path)

    assert [section.title for section in found.sections] == [
        "Introduction",
        "Chapter 1",
        "Chapter 2",
    ]


def test_a_long_part_is_cut_at_its_chapters(tmp_path: Path) -> None:
    short = [Chapter(f"s{n}", paragraphs(f"Short {n}", 2)) for n in (1, 2, 3)]
    long_body = "".join(
        f'<h2 id="p{n}">Part chapter {n}</h2>' + paragraphs(f"Long {n}", 20) for n in (1, 2)
    )
    toc = [Toc(f"Short {n}", f"s{n}.xhtml") for n in (1, 2, 3)]
    toc.append(
        Toc(
            "Part Two",
            "long.xhtml",
            tuple(Toc(f"Part chapter {n}", f"long.xhtml#p{n}") for n in (1, 2)),
        )
    )
    book = Book(chapters=[*short, Chapter("long", long_body)], toc=toc)

    found = extracted(book, tmp_path)

    assert [section.title for section in found.sections][-2:] == [
        "Part chapter 1",
        "Part chapter 2",
    ]


def test_short_parts_are_not_cut_at_their_children(tmp_path: Path) -> None:
    chapters = [
        Chapter(
            f"c{n}",
            f'<h2 id="a{n}">A</h2>{paragraphs(f"{n}a", 2)}'
            f'<h2 id="b{n}">B</h2>{paragraphs(f"{n}b", 2)}',
        )
        for n in (1, 2, 3)
    ]
    toc = [
        Toc(
            f"Part {n}", f"c{n}.xhtml", (Toc("A", f"c{n}.xhtml#a{n}"), Toc("B", f"c{n}.xhtml#b{n}"))
        )
        for n in (1, 2, 3)
    ]

    found = extracted(Book(chapters=chapters, toc=toc), tmp_path)

    assert [section.title for section in found.sections] == ["Part 1", "Part 2", "Part 3"]


def test_without_a_toc_each_spine_file_is_a_section(tmp_path: Path) -> None:
    book = spine_first_introduction()
    book.toc_kind = "none"

    found = extracted(book, tmp_path)

    assert len(found.sections) == 3
    assert found.sections[0].blocks[0] == Heading("Introduction")


def test_a_book_with_no_english_or_german_words_waits_for_its_language(tmp_path: Path) -> None:
    """Text with no stopwords at all is ``und``, held for the owner to name a language."""
    found = extracted(spine_first_introduction(), tmp_path)

    assert found.language == "und"
    assert found.held is not None and found.held[1] == HeldOn(kind="language", value="und")
    assert (found.title, found.author) == ("A Synthetic Book", "N. Body")


def test_obfuscated_fonts_are_not_drm(tmp_path: Path) -> None:
    book = spine_first_introduction()
    book.encrypted = ["OEBPS/fonts/serif.otf"]
    book.extra_members = {"OEBPS/fonts/serif.otf": b"obfuscated"}

    found = extracted(book, tmp_path)

    assert found.held is None or found.held[0] != epub.DRM_REASON
    assert len(found.sections) == 3


# --- the container ------------------------------------------------------------


def test_a_member_over_the_cap_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(epub_container, "MEMBER_CAP", 2_000)
    book = Book(chapters=[Chapter("ch1", paragraphs("Big", 200))], toc=[Toc("Big", "ch1.xhtml")])

    with pytest.raises(EpubError, match="cap"):
        extracted(book, tmp_path)


def test_the_total_read_is_capped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(epub_container, "TOTAL_CAP", 3_000)
    chapters = [Chapter(f"c{n}", paragraphs(f"C{n}", 10)) for n in range(5)]

    with pytest.raises(EpubError, match="more than"):
        extracted(Book(chapters=chapters), tmp_path)


def test_a_package_declaring_an_entity_is_refused(tmp_path: Path) -> None:
    path = spine_first_introduction().write(tmp_path / "book.epub")
    bomb = (
        '<?xml version="1.0"?><!DOCTYPE c [<!ENTITY a "aaaaaaaaaa">'
        '<!ENTITY b "&a;&a;&a;&a;&a;&a;&a;&a;">]><c>&b;</c>'
    )
    rewritten = tmp_path / "bomb.epub"
    with zipfile.ZipFile(path) as source, zipfile.ZipFile(rewritten, "w") as target:
        for info in source.infolist():
            data = bomb.encode() if info.filename == "META-INF/container.xml" else source.read(info)
            target.writestr(info.filename, data)

    with pytest.raises(EpubError, match="entity"):
        EpubExtractor().extract(rewritten)


def test_a_dotdot_href_reads_nothing_outside_the_book(tmp_path: Path) -> None:
    book = spine_first_introduction()
    book.toc = [Toc("Escape", "../../etc/passwd"), *book.toc]

    found = extracted(book, tmp_path)

    assert [section.title for section in found.sections] == [
        "Introduction",
        "Chapter 1",
        "Chapter 2",
    ]


def test_a_file_that_is_not_a_zip_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "book.epub"
    path.write_text("not a zip")

    with pytest.raises(EpubError):
        EpubExtractor().extract(path)


# --- the write ----------------------------------------------------------------


def test_the_normalise_seam_is_recorded(run_in: Path, paths: BookPaths, tmp_path: Path) -> None:
    upload = spine_first_introduction().write(tmp_path / "book.epub")
    store = BookStore(run_in / "manifests" / "books", paths, Repository(run_in))

    slug = extract_file(upload, store, TextCache(run_in / "cache" / "books"), engine=None)

    versions = store.read(slug).versions
    assert (versions.extractor, versions.normaliser) == (epub.EXTRACTOR_VERSION, NORMALISER_VERSION)


def test_a_format_without_an_extractor_keeps_nothing(
    run_in: Path, paths: BookPaths, tmp_path: Path
) -> None:
    upload = tmp_path / "book.rtf"
    upload.write_bytes(b"text")
    store = BookStore(run_in / "manifests" / "books", paths, Repository(run_in))

    with pytest.raises(ExtractError, match="no extractor"):
        extract_file(upload, store, TextCache(run_in / "cache" / "books"), engine=None)
    assert not paths.sources.exists()


def test_a_broken_epub_fails_the_command_and_commits_nothing(run_in: Path, tmp_path: Path) -> None:
    upload = tmp_path / "broken.epub"
    upload.write_text("not a zip")
    before = git(run_in, "rev-parse", "HEAD")

    assert main(["narrate", "--extract", str(upload)]) == 1

    assert git(run_in, "rev-parse", "HEAD") == before


# --- what the review found ----------------------------------------------------


def test_a_deeply_nested_ncx_is_refused_rather_than_crashing(tmp_path: Path) -> None:
    depth = epub.MAX_DEPTH + 50
    points = (
        '<navPoint><navLabel><text>x</text></navLabel><content src="intro.xhtml"/>' * depth
        + "</navPoint>" * depth
    )
    ncx = (
        '<?xml version="1.0"?><ncx xmlns="http://www.daisy.org/z3986/2005/ncx/">'
        f"<navMap>{points}</navMap></ncx>"
    )
    book = spine_first_introduction()
    book.toc_kind = "ncx"
    path = book.write(tmp_path / "book.epub")
    deep = tmp_path / "deep.epub"
    with zipfile.ZipFile(path) as source, zipfile.ZipFile(deep, "w") as target:
        for info in source.infolist():
            data = ncx.encode() if info.filename == "OEBPS/toc.ncx" else source.read(info)
            target.writestr(info.filename, data)

    with pytest.raises(EpubError, match="nests deeper"):
        EpubExtractor().extract(deep)


def test_a_fragment_the_file_lacks_never_replaces_a_real_entry(tmp_path: Path) -> None:
    body = paragraphs("Three", 2) + '<h2 id="c5">Five</h2>' + paragraphs("Five", 2)
    book = Book(
        chapters=[Chapter("ch", body)],
        toc=[Toc("C3", "ch.xhtml"), Toc("C4", "ch.xhtml#typo"), Toc("C5", "ch.xhtml#c5")],
    )

    found = extracted(book, tmp_path)

    assert [section.title for section in found.sections] == ["C3", "C5"]


def test_a_paragraph_of_heading_marks_is_not_read_as_a_heading(tmp_path: Path) -> None:
    book = Book(chapters=[Chapter("ch1", "<p># # x</p><p># </p><p>Plain.</p>")])

    found = extracted(book, tmp_path)

    assert all_paragraphs(found) == ["x", "Plain."]


def test_the_readme_release_of_a_held_book_releases_it(
    run_in: Path, paths: BookPaths, tmp_path: Path
) -> None:
    upload = spine_first_introduction().write(tmp_path / "book.epub")
    assert main(["narrate", "--extract", str(upload)]) == 0
    manifest = run_in / "manifests" / "books" / "a-synthetic-book.json"
    document = json.loads(manifest.read_text(encoding="utf-8"))
    document["language"], document["state"] = "en", "extracted"
    manifest.write_text(json.dumps(document, indent=2, ensure_ascii=False) + "\n")

    assert main(["narrate", "--apply", "a-synthetic-book"]) == 0

    store = BookStore(run_in / "manifests" / "books", paths, Repository(run_in))
    book = store.read("a-synthetic-book")
    assert (book.state, book.held_reason, book.language) == ("extracted", None, "en")


# --- the checks (#85, slice 2 of #64) ------------------------------------------


def prose(label: str, count: int) -> str:
    """Like :func:`paragraphs`, but with few enough numbers that no section is numeric-heavy."""
    return "".join(
        f"<p>{label} paragraph {n} says something about the weather and the sea at length.</p>"
        for n in range(1, count + 1)
    )


def three_chapters(first_body: str) -> Book:
    chapters = [
        Chapter("ch1", first_body),
        *(Chapter(f"ch{n}", f"<h2>Chapter {n}</h2>" + prose(f"Chapter {n}", 6)) for n in (2, 3)),
    ]
    toc = [Toc(f"Chapter {n}", f"ch{n}.xhtml") for n in (1, 2, 3)]
    return Book(chapters=chapters, toc=toc)


def test_nothing_is_lost_after_an_illustration(
    run_in: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    body = (
        "<h2>Chapter 1</h2><p>Before the picture the sea was calm.</p>"
        '<div class="figure"><img src="storm.jpg" alt="A storm"/></div>'
        "<p>After the picture the storm broke.</p>"
    )
    upload = three_chapters(body).write(tmp_path / "illustrated.epub")
    # Coverage must be whole, not merely over the 98% floor.
    monkeypatch.setattr(checks, "MIN_COVERAGE", 1.0)

    assert EpubExtractor().extract(upload).held is None
    assert main(["narrate", "--extract", str(upload)]) == 0

    book_id = hashlib.sha256(upload.read_bytes()).hexdigest()
    lines = (run_in / "cache" / "books" / book_id / "01.txt").read_text().splitlines()
    assert lines == [
        "# Chapter one.",
        "Before the picture the sea was calm.",
        "After the picture the storm broke.",
    ]


def test_a_slicer_that_drops_text_is_caught(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = vars(epub)["_assemble"]

    def loses_the_last_third(*args: Any) -> list[Any]:
        drafts = real(*args)
        last = drafts[-1]
        del last.blocks[len(last.blocks) * 2 // 3 :]
        return drafts

    monkeypatch.setattr(epub, "_assemble", loses_the_last_third)

    found = extracted(three_chapters("<h2>Chapter 1</h2>" + prose("Chapter 1", 6)), tmp_path)

    assert found.held is not None
    reason, held_on = found.held
    assert held_on == HeldOn(kind="check", value="coverage")
    measured = re.fullmatch(r"coverage (\d+\.\d)% .*\(needs 98\.0%\)", reason)
    assert measured is not None
    assert 50 < float(measured.group(1)) < 98


def test_footnote_markers_are_gone(run_in: Path, tmp_path: Path) -> None:
    body = (
        "<h2>Chapter 1</h2>"
        '<p>It began with a formulation<a epub:type="noteref" href="#n12">12</a>.</p>'
        "<p>And a second formulation<sup>13</sup> followed.</p>"
        '<aside epub:type="footnote" id="n12"><p>12. The note itself.</p></aside>'
    )
    upload = three_chapters(body).write(tmp_path / "noted.epub")

    assert main(["narrate", "--extract", str(upload)]) == 0

    book_id = hashlib.sha256(upload.read_bytes()).hexdigest()
    lines = (run_in / "cache" / "books" / book_id / "01.txt").read_text().splitlines()
    assert lines == [
        "# Chapter one.",
        "It began with a formulation.",
        "And a second formulation followed.",
    ]


def test_a_useless_toc_gives_way_to_chapter_headings(tmp_path: Path) -> None:
    chapters = [
        Chapter(f"c{n:02}", f"<h1>Chapter {n}</h1>" + prose(f"Chapter {n}", 2))
        for n in range(1, 31)
    ]
    book = Book(chapters=chapters, toc=[Toc("Start", "c01.xhtml")])

    found = extracted(book, tmp_path)

    assert [section.title for section in found.sections] == [f"Chapter {n}" for n in range(1, 31)]
    assert found.held is None


def test_a_page_break_is_not_read_but_still_cuts(tmp_path: Path) -> None:
    body = (
        paragraphs("Opening", 2)
        + '<span epub:type="pagebreak" id="page5" title="5">5</span>'
        + paragraphs("Second", 2)
    )
    book = Book(
        chapters=[Chapter("ch", body), Chapter("end", paragraphs("End", 2))],
        toc=[Toc("One", "ch.xhtml"), Toc("Two", "ch.xhtml#page5"), Toc("End", "end.xhtml")],
    )

    found = extracted(book, tmp_path)

    assert [section.title for section in found.sections] == ["One", "Two", "End"]
    assert texts(found)[1][0] == "Paragraph:Second paragraph 1 says something."
    assert not any(text == "5" for text in all_paragraphs(found))


def test_a_chapter_heading_and_its_name_cut_once(tmp_path: Path) -> None:
    chapters = [
        Chapter(f"c{n}", f"<h1>Chapter {n}</h1><h2>Name {n}</h2>" + paragraphs(str(n), 2))
        for n in (1, 2, 3)
    ]
    book = Book(chapters=chapters, toc_kind="none")

    found = extracted(book, tmp_path)

    assert [section.title for section in found.sections] == [f"Chapter {n}" for n in (1, 2, 3)]


def test_a_chapter_title_in_a_paragraph_cuts_too(tmp_path: Path) -> None:
    """A converter's ``<p class="chapter">``: the whole-title pattern, not the tag, finds it."""
    body = "".join(
        f'<p class="chapter">Kapitel {n}</p>' + paragraphs(f"Kapitel {n}", 2) for n in (1, 2, 3)
    )
    book = Book(chapters=[Chapter("all", body)], toc_kind="none")

    found = extracted(book, tmp_path)

    assert [section.title for section in found.sections] == ["Kapitel 1", "Kapitel 2", "Kapitel 3"]


def test_a_heuristic_matching_twice_does_not_match(tmp_path: Path) -> None:
    chapters = [
        Chapter("c1", "<h1>Chapter 1</h1>" + paragraphs("One", 2)),
        Chapter("c1b", paragraphs("One more", 2)),
        Chapter("c2", "<h1>Chapter 2</h1>" + paragraphs("Two", 2)),
    ]
    book = Book(chapters=chapters, toc=[Toc("Chapter 1", "c1.xhtml")])

    found = extracted(book, tmp_path)

    assert [len(section.blocks) for section in found.sections] == [3, 2, 3]


def test_an_implausibly_long_toc_gives_way_to_the_ladder(tmp_path: Path) -> None:
    """Calibre's generated "Part 1 ... Part 900": more entries than 20 per spine file."""
    chapters = [
        Chapter(f"c{n}", f"<h1>Chapter {n}</h1>" + paragraphs(f"Chapter {n}", 2)) for n in (1, 2, 3)
    ]
    toc = [Toc(f"Part {n}", f"c{1 + n % 3}.xhtml") for n in range(1, 62)]
    book = Book(chapters=chapters, toc=toc)

    found = extracted(book, tmp_path)

    assert [section.title for section in found.sections] == [f"Chapter {n}" for n in (1, 2, 3)]


def test_a_superscript_that_is_part_of_a_word_is_dropped_too(tmp_path: Path) -> None:
    """#64 drops every ``<sup>``, so "m²" is read "m" and "10th" "10".

    Pinned as #64 specifies it and reported as a finding against #64, not
    changed here: an exponent or an ordinal is not a footnote marker.
    """
    body = "<h2>Chapter 1</h2><p>Ten m<sup>2</sup> on the 10<sup>th</sup> floor.</p>"

    found = extracted(three_chapters(body), tmp_path)

    assert texts(found)[0][1] == "Paragraph:Ten m on the 10 floor."


def test_a_line_break_without_spaces_is_not_lost_text(tmp_path: Path) -> None:
    verse = "".join(
        f"<p>The tide came {n} in<br/>the gulls went out<br class='calibre1'/>and night fell</p>"
        for n in range(1, 4)
    )
    book = three_chapters("<h2>Chapter 1</h2>" + verse)

    found = extracted(book, tmp_path)

    assert found.held is None
    assert texts(found)[0][1] == "Paragraph:The tide came 1 in the gulls went out and night fell"


def test_one_root_entry_wrapping_every_chapter_is_cut_at_its_children(tmp_path: Path) -> None:
    chapters = [
        Chapter(f"c{n}", f"<h2>Chapter {n}</h2>" + prose(f"Chapter {n}", 2)) for n in range(1, 6)
    ]
    root = Toc(
        "The Book",
        "c1.xhtml",
        tuple(Toc(f"Chapter {n}", f"c{n}.xhtml") for n in range(1, 6)),
    )

    found = extracted(Book(chapters=chapters, toc=[root]), tmp_path)

    assert [section.title for section in found.sections] == [f"Chapter {n}" for n in range(1, 6)]


def test_a_chapter_title_standing_bare_in_a_div_cuts(tmp_path: Path) -> None:
    body = "".join(
        f'<div class="chapter">Chapter {n}</div>' + prose(f"Chapter {n}", 2) for n in (1, 2, 3)
    )

    found = extracted(Book(chapters=[Chapter("all", body)], toc_kind="none"), tmp_path)

    assert [section.title for section in found.sections] == [f"Chapter {n}" for n in (1, 2, 3)]


def test_a_word_of_roman_numeral_letters_does_not_cut(tmp_path: Path) -> None:
    body = "".join(f"<p>Did.</p>{prose(f'Scene {n}', 2)}" for n in (1, 2, 3))

    found = extracted(Book(chapters=[Chapter("all", body)], toc_kind="none"), tmp_path)

    assert len(found.sections) == 1
