"""MOBI/AZW3 through Calibre and DOCX/ODT/HTML/Markdown through pandoc (#99, from #70).

#70's Test Planning: the converter invocations against fake ``ebook-convert``
and ``pandoc`` scripts, and the held reasons for a missing tool and for DRM.
The fakes run through the interpreter rather than from ``PATH``, since the
temp directory may be mounted noexec; every converter
:mod:`deadwax.narrate.convert` makes while a test holds :class:`FakeTools` runs
them. One opt-in test runs the real pandoc over a DOCX built here, skipped where
pandoc is not installed.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sys
import zipfile
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from epub_builder import Book, Chapter, Toc, written

from deadwax.narrate import convert, lifecycle
from deadwax.narrate.commits import BookStore
from deadwax.narrate.epub import EpubExtractor
from deadwax.narrate.extract import EXTRACTOR_VERSIONS, EXTRACTORS, extract_file
from deadwax.narrate.manifest import HeldOn
from deadwax.narrate.paths import BookPaths
from deadwax.narrate.plaintext import PlainTextExtractor
from deadwax.narrate.textcache import Heading, Paragraph, TextCache
from deadwax.sync.repository import Repository

if TYPE_CHECKING:
    from deadwax.narrate.protocols import Extraction

CALIBRE_VERSION = "7.6.0"
PANDOC_VERSION = "3.1.3"

FAKE_CALIBRE = """\
import json, os, shutil, sys, time
if sys.argv[1:] == ["--version"]:
    print("ebook-convert.py (calibre 7.6.0)")
    print("Created by: Kovid Goyal <kovid@kovidgoyal.net>")
    sys.exit(0)
with open(os.environ["FAKE_CONVERT_ARGS"], "a") as log:
    seen = {"args": sys.argv[1:], "qt": os.environ.get("QT_QPA_PLATFORM"), "cwd": os.getcwd()}
    log.write(json.dumps(seen) + "\\n")
if os.environ.get("FAKE_CALIBRE_DRM"):
    print("Traceback (most recent call last):")
    print("calibre.ebooks.DRMError: This file is locked with DRM. It cannot be converted.")
    sys.exit(1)
if os.environ.get("FAKE_CONVERT_SLEEP"):
    time.sleep(float(os.environ["FAKE_CONVERT_SLEEP"]))
shutil.copyfile(os.environ["FAKE_CALIBRE_EPUB"], sys.argv[2])
"""

FAKE_PANDOC = """\
import json, os, shutil, sys
if sys.argv[1:] == ["--version"]:
    print("pandoc 3.1.3")
    print("Features: +server +lua")
    sys.exit(0)
with open(os.environ["FAKE_CONVERT_ARGS"], "a") as log:
    log.write(json.dumps({"args": sys.argv[1:], "cwd": os.getcwd()}) + "\\n")
if os.environ.get("FAKE_PANDOC_EXIT"):
    print("UnknownReaderError: the file is not a zip archive", file=sys.stderr)
    sys.exit(int(os.environ["FAKE_PANDOC_EXIT"]))
args = sys.argv[1:]
shutil.copyfile(os.environ["FAKE_PANDOC_HTML"], args[args.index("--output") + 1])
"""


class FakeTools:
    """Fake ``ebook-convert`` and ``pandoc``, installed or not, and what was asked of them."""

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self._tmp_path = tmp_path
        self._monkeypatch = monkeypatch
        self.args = tmp_path / "convert-args.jsonl"
        self.installed = {convert.EBOOK_CONVERT, convert.PANDOC}
        self.time_limit = convert.TIME_LIMIT_SECONDS
        monkeypatch.setenv("FAKE_CONVERT_ARGS", str(self.args))
        self._commands: dict[str, tuple[str, ...]] = {}
        for tool, body in ((convert.EBOOK_CONVERT, FAKE_CALIBRE), (convert.PANDOC, FAKE_PANDOC)):
            script = tmp_path / f"fake-{tool}.py"
            script.write_text(body)
            self._commands[tool] = (sys.executable, str(script))
        real_calibre, real_pandoc = convert.calibre, convert.pandoc
        monkeypatch.setattr(convert, "calibre", lambda: self._faked(real_calibre()))
        monkeypatch.setattr(convert, "pandoc", lambda: self._faked(real_pandoc()))

    def _faked(self, real: convert.Converter) -> convert.Converter:
        def which(tool: str) -> str | None:
            return tool if real.tool in self.installed else None

        return replace(
            real,
            command=self._commands[real.tool],
            which=which,
            time_limit=self.time_limit,
        )

    def epub(self, book: Book) -> Path:
        """The EPUB Calibre makes of whatever it is given."""
        path = book.write(self._tmp_path / "converted.epub")
        self._monkeypatch.setenv("FAKE_CALIBRE_EPUB", str(path))
        return path

    def html(self, markup: str) -> None:
        """The HTML5 pandoc writes of whatever it is given."""
        path = self._tmp_path / "pandoc-output.html"
        path.write_text(markup)
        self._monkeypatch.setenv("FAKE_PANDOC_HTML", str(path))

    def calls(self) -> list[dict[str, Any]]:
        if not self.args.exists():
            return []
        return [json.loads(line) for line in self.args.read_text().splitlines()]


@pytest.fixture
def tools(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FakeTools:
    return FakeTools(tmp_path, monkeypatch)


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
def store(checkout: Path, paths: BookPaths) -> BookStore:
    return BookStore(checkout / "manifests" / "books", paths, Repository(checkout))


def extracted(store: BookStore, upload: Path) -> str:
    cache = TextCache(store.repository.root / "cache" / "books")
    return extract_file(upload, store, cache, engine=None)


def kindle_book() -> Book:
    """Three English chapters behind a copyright page, as a Kindle book converts."""
    chapters = [
        Chapter("copyright", "<h2>Copyright</h2><p>All rights reserved. First edition.</p>"),
        *(
            Chapter(f"ch{n}", f"<h2>Chapter {n}</h2>" + written("en", f"Chapter {n}", 8))
            for n in (1, 2, 3)
        ),
    ]
    toc = [Toc("Copyright", "copyright.xhtml")] + [
        Toc(f"Chapter {n}", f"ch{n}.xhtml") for n in (1, 2, 3)
    ]
    return Book(chapters=chapters, toc=toc, title="The Long Rain", author="A. Writer")


def pandoc_html(body: str, *, title: str | None = None, author: str | None = None) -> str:
    """A standalone HTML5 document as pandoc writes one, its title block only given a title."""
    block = ""
    if title is not None:
        by = "" if author is None else f'<p class="author">{author}</p>'
        block = f'<header id="title-block-header"><h1 class="title">{title}</h1>{by}</header>'
    return f"""<!DOCTYPE html>
<html xmlns="http://www.w3.org/1999/xhtml" lang="en" xml:lang="en">
<head><meta charset="utf-8" /><meta name="generator" content="pandoc" />
<title>3f2a</title><style>body {{ margin: 0 auto; }}</style></head>
<body>
{block}
{body}
</body>
</html>
"""


def comparable(found: Extraction) -> list[tuple[Any, ...]]:
    return [
        (s.title, s.blocks, s.language, s.include, s.include_reason, s.warnings)
        for s in found.sections
    ]


# --- the scenarios -----------------------------------------------------------


def test_a_drm_free_azw3_reads_as_the_epub_calibre_made_of_it(
    tools: FakeTools, store: BookStore, tmp_path: Path
) -> None:
    converted = tools.epub(kindle_book())
    upload = tmp_path / "the-long-rain.azw3"
    upload.write_bytes(b"TPZ0 a kindle book, as uploaded")

    found = convert.CalibreExtractor().extract(upload)
    expected = EpubExtractor().extract(converted)

    assert comparable(found) == comparable(expected)
    assert [s.include for s in found.sections] == [False, True, True, True]
    assert (found.language, found.title, found.author) == ("en", "The Long Rain", "A. Writer")
    assert found.held is None
    versions = found.versions
    assert (versions.converter, versions.converter_version) == ("calibre", CALIBRE_VERSION)
    assert versions.extractor == convert.CALIBRE_EXTRACTOR_VERSION
    [call] = tools.calls()
    assert call["args"][0] == str(upload)
    assert call["args"][1].endswith(".epub")
    assert call["qt"] == "offscreen"
    assert not Path(call["cwd"]).exists(), "the temporary directory is removed"


def test_the_manifest_of_an_azw3_names_the_upload_as_its_source(
    tools: FakeTools, store: BookStore, tmp_path: Path
) -> None:
    tools.epub(kindle_book())
    upload = tmp_path / "the-long-rain.azw3"
    upload.write_bytes(b"TPZ0 a kindle book, as uploaded")
    book_id = hashlib.sha256(upload.read_bytes()).hexdigest()

    book = store.read(extracted(store, upload))

    assert book.id == book_id
    assert (book.source.name, book.source.format) == ("the-long-rain.azw3", "azw3")
    assert book.source.kept_as == f"{book_id}.azw3"
    assert (store.paths.sources / book.source.kept_as).read_bytes() == upload.read_bytes()
    assert list(store.paths.sources.iterdir()) == [store.paths.sources / book.source.kept_as]
    assert (book.versions.converter, book.versions.converter_version) == (
        "calibre",
        CALIBRE_VERSION,
    )
    assert book.state != "held"


def test_a_docx_with_heading_1_chapters_has_a_section_per_chapter(
    tools: FakeTools, tmp_path: Path
) -> None:
    chapters = "".join(
        f'<h1 id="chapter-{n}">The {name} Chapter</h1>' + written("en", name, 6)
        for n, name in enumerate(("First", "Second", "Third"), 1)
    )
    tools.html(pandoc_html(chapters, title="Three Rivers", author="B. Writer"))
    upload = tmp_path / "three-rivers.docx"
    upload.write_bytes(b"PK a word document")

    found = convert.PandocExtractor().extract(upload)

    assert [s.title for s in found.sections] == [
        "The First Chapter",
        "The Second Chapter",
        "The Third Chapter",
    ]
    assert all(s.include for s in found.sections)
    assert found.sections[0].blocks[0] == Heading("The First Chapter")
    assert (found.title, found.author, found.language) == ("Three Rivers", "B. Writer", "en")
    assert found.held is None
    assert (found.versions.converter, found.versions.converter_version) == (
        "pandoc",
        PANDOC_VERSION,
    )
    [call] = tools.calls()
    args = call["args"]
    assert args[: args.index("--output")] == [
        "--sandbox",
        "--from",
        "docx",
        "--to",
        "html5",
        "--standalone",
    ]
    assert args[-1] == str(upload)


def test_a_docx_with_pandoc_missing_is_held_until_it_is_installed(
    tools: FakeTools, store: BookStore, tmp_path: Path
) -> None:
    tools.installed.discard(convert.PANDOC)
    upload = tmp_path / "three-rivers.docx"
    upload.write_bytes(b"PK a word document")

    book = store.read(extracted(store, upload))

    assert (book.state, book.held_reason) == ("held", "install pandoc")
    assert book.held_on == HeldOn(kind="tool", value="pandoc")
    assert book.source.format == "docx"
    assert tools.calls() == []
    assert lifecycle.retry_due(book, EXTRACTOR_VERSIONS, lambda tool: False) is None
    assert lifecycle.retry_due(book, EXTRACTOR_VERSIONS, {"pandoc"}.__contains__) == (
        "pandoc is now installed"
    )


def test_a_kindle_book_with_drm_is_held(
    tools: FakeTools, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tools.epub(kindle_book())
    monkeypatch.setenv("FAKE_CALIBRE_DRM", "1")
    upload = tmp_path / "locked.azw3"
    upload.write_bytes(b"TPZ0 locked")

    found = convert.CalibreExtractor().extract(upload)

    assert found.held == ("DRM: cannot be narrated", HeldOn(kind="format", value="drm"))
    assert found.sections == ()
    assert found.versions.converter == "calibre"


# --- around the scenarios ----------------------------------------------------


def test_calibre_missing_holds_a_mobi_on_ebook_convert(tools: FakeTools, tmp_path: Path) -> None:
    tools.installed.discard(convert.EBOOK_CONVERT)
    upload = tmp_path / "old.mobi"
    upload.write_bytes(b"BOOKMOBI")

    found = convert.CalibreExtractor().extract(upload)

    assert found.held == ("install calibre", HeldOn(kind="tool", value="ebook-convert"))
    assert found.versions.converter_version is None


def test_a_saved_web_page_is_read_without_its_furniture(tools: FakeTools, tmp_path: Path) -> None:
    page = (
        "<nav><ul><li>Home</li><li>Archive</li></ul></nav>"
        '<div class="header">Site banner and login</div>'
        "<h1>The Essay</h1>"
        + written("en", "Essay", 5)
        + '<aside><p>Related posts you may enjoy.</p></aside><div class="footer">© the site</div>'
    )
    tools.html(pandoc_html(page))
    upload = tmp_path / "essay.html"
    upload.write_bytes(b"<html>saved</html>")

    found = convert.PandocExtractor().extract(upload)

    words = " ".join(b.text for s in found.sections for b in s.blocks if isinstance(b, Paragraph))
    for furniture in ("Archive", "banner", "Related posts", "the site"):
        assert furniture not in words
    assert "Essay 5." in words
    assert found.held is None
    assert tools.calls()[0]["args"][2] == "html"


@pytest.mark.parametrize(
    ("suffix", "reader"), [("odt", "odt"), ("htm", "html"), ("md", "markdown")]
)
def test_each_pandoc_format_is_read_by_its_own_reader(
    tools: FakeTools, tmp_path: Path, suffix: str, reader: str
) -> None:
    tools.html(pandoc_html("<h1>One</h1>" + written("en", "One", 4)))
    upload = tmp_path / f"book.{suffix}"
    upload.write_bytes(b"text")

    convert.PandocExtractor().extract(upload)

    assert tools.calls()[0]["args"][2] == reader


def test_every_converted_format_is_registered_with_its_version() -> None:
    for format_ in ("mobi", "azw3"):
        assert EXTRACTORS[format_] is convert.CalibreExtractor
        assert EXTRACTOR_VERSIONS[format_] == convert.CALIBRE_EXTRACTOR_VERSION
    for format_ in ("docx", "odt", "html", "htm", "md"):
        assert EXTRACTORS[format_] is convert.PandocExtractor
        assert EXTRACTOR_VERSIONS[format_] == convert.PANDOC_EXTRACTOR_VERSION
    assert EXTRACTORS["txt"] is PlainTextExtractor


def test_a_failed_conversion_holds_the_book_with_what_the_tool_said(
    tools: FakeTools, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FAKE_PANDOC_EXIT", "64")
    upload = tmp_path / "broken.docx"
    upload.write_bytes(b"not a zip")

    found = convert.PandocExtractor().extract(upload)

    assert found.held is not None
    reason, held_on = found.held
    assert held_on == HeldOn(kind="check", value="convert")
    assert reason.startswith("pandoc failed with exit 64: ")
    assert "not a zip archive" in reason


def test_a_conversion_past_its_time_limit_is_killed_and_held(
    tools: FakeTools, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tools.epub(kindle_book())
    tools.time_limit = 0.5
    monkeypatch.setenv("FAKE_CONVERT_SLEEP", "30")
    upload = tmp_path / "slow.azw3"
    upload.write_bytes(b"TPZ0 slow")

    found = convert.CalibreExtractor().extract(upload)

    assert found.held is not None
    assert found.held[1] == HeldOn(kind="check", value="time")
    assert "took over" in found.held[0]


# --- the real tool, where it is installed --------------------------------------


def heading_1_docx(path: Path, chapters: list[tuple[str, str]]) -> Path:
    """A minimal DOCX: each chapter a Heading 1 paragraph and its body paragraphs."""
    w = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
    paragraphs: list[str] = []
    for title, body in chapters:
        paragraphs.append(
            f'<w:p><w:pPr><w:pStyle w:val="Heading1"/></w:pPr><w:r><w:t>{title}</w:t></w:r></w:p>'
        )
        paragraphs.append(f"<w:p><w:r><w:t>{body}</w:t></w:r></w:p>")
    document = (
        f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?><w:document xmlns:w="{w}">'
        f"<w:body>{''.join(paragraphs)}</w:body></w:document>"
    )
    styles = (
        f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?><w:styles xmlns:w="{w}">'
        '<w:style w:type="paragraph" w:styleId="Heading1"><w:name w:val="heading 1"/>'
        '<w:pPr><w:outlineLvl w:val="0"/></w:pPr></w:style></w:styles>'
    )
    package = "http://schemas.openxmlformats.org/package/2006"
    officedocument = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    types = (
        f'<?xml version="1.0" encoding="UTF-8"?><Types xmlns="{package}/content-types">'
        '<Default Extension="rels" ContentType="application/'
        'vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/word/document.xml" ContentType="application/'
        'vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
        '<Override PartName="/word/styles.xml" ContentType="application/'
        'vnd.openxmlformats-officedocument.wordprocessingml.styles+xml"/></Types>'
    )
    rels = (
        f'<?xml version="1.0" encoding="UTF-8"?><Relationships xmlns="{package}/relationships">'
        f'<Relationship Id="rId1" Type="{officedocument}/officeDocument" '
        'Target="word/document.xml"/></Relationships>'
    )
    document_rels = (
        f'<?xml version="1.0" encoding="UTF-8"?><Relationships xmlns="{package}/relationships">'
        f'<Relationship Id="rId1" Type="{officedocument}/styles" Target="styles.xml"/>'
        "</Relationships>"
    )
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("[Content_Types].xml", types)
        archive.writestr("_rels/.rels", rels)
        archive.writestr("word/document.xml", document)
        archive.writestr("word/_rels/document.xml.rels", document_rels)
        archive.writestr("word/styles.xml", styles)
    return path


@pytest.mark.skipif(shutil.which("pandoc") is None, reason="pandoc is not installed")
def test_the_real_pandoc_cuts_a_docx_at_its_heading_1_chapters(tmp_path: Path) -> None:
    sentences = " ".join(
        "The rain had not stopped for three days, and the river was higher than anyone "
        "in the village could remember."
        for _ in range(3)
    )
    names = ("First", "Second", "Third")
    upload = heading_1_docx(
        tmp_path / "rivers.docx", [(f"The {n} Chapter", sentences) for n in names]
    )

    found = convert.PandocExtractor().extract(upload)

    assert [s.title for s in found.sections] == [f"The {n} Chapter" for n in names]
    assert found.versions.converter == "pandoc"


@pytest.mark.skipif(shutil.which("pandoc") is None, reason="pandoc is not installed")
def test_the_real_pandoc_leaves_a_saved_pages_furniture_where_the_heading_path_drops_it(
    tmp_path: Path,
) -> None:
    """Pins the fake's HTML: what pandoc makes of nav, header, footer and aside is pruned."""
    prose = written("en", "Essay", 4)
    page = tmp_path / "essay.html"
    page.write_text(
        "<!DOCTYPE html><html lang='en'><head><title>Essay</title></head><body>"
        "<nav><ul><li>Navword</li></ul></nav><header><p>Headerword</p></header>"
        f"<main><h1>The Essay</h1>{prose}<aside><p>Asideword</p></aside></main>"
        "<footer><p>Footerword</p></footer></body></html>"
    )

    found = convert.PandocExtractor().extract(page)

    words = " ".join(b.text for s in found.sections for b in s.blocks if isinstance(b, Paragraph))
    for furniture in ("Navword", "Headerword", "Asideword", "Footerword"):
        assert furniture not in words
    assert "Essay 4." in words
    assert found.held is None


@pytest.mark.skipif(shutil.which("ebook-convert") is None, reason="Calibre is not installed")
def test_the_real_calibre_reads_an_azw3_as_the_epub_it_was_made_from(tmp_path: Path) -> None:
    """Pins the fake ebook-convert: an AZW3 Calibre made comes back through the EPUB path."""
    import subprocess

    original = kindle_book().write(tmp_path / "book.epub")
    upload = tmp_path / "book.azw3"
    subprocess.run(  # noqa: S603 -- a fixed command over files this test wrote
        ["ebook-convert", str(original), str(upload)],  # noqa: S607
        check=True,
        capture_output=True,
        env={**os.environ, "QT_QPA_PLATFORM": "offscreen"},
        timeout=300,
    )

    found = convert.CalibreExtractor().extract(upload)

    included = [s.title for s in found.sections if s.include]
    assert included == ["Chapter 1", "Chapter 2", "Chapter 3"]
    assert (found.language, found.held) == ("en", None)
    assert found.versions.converter == "calibre"


def test_a_converter_that_cannot_start_holds_the_book(tools: FakeTools, tmp_path: Path) -> None:
    broken = replace(convert.pandoc(), command=(str(tmp_path / "no-such-pandoc"),))
    upload = tmp_path / "book.docx"
    upload.write_bytes(b"PK")

    found = convert.PandocExtractor(broken).extract(upload)

    assert found.held is not None
    assert found.held[1] == HeldOn(kind="check", value="convert")
    assert "could not be started" in found.held[0]


def test_a_pandoc_failure_mentioning_drm_is_a_failed_conversion_not_drm(
    tools: FakeTools, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = tmp_path / "drm-pandoc.py"
    script.write_text(
        "import sys\n"
        "if sys.argv[1:] == ['--version']:\n    print('pandoc 3.1.3'); sys.exit(0)\n"
        "print('Error at \"DRM\" in the text'); sys.exit(1)\n"
    )
    quoting = replace(convert.pandoc(), command=(sys.executable, str(script)))
    upload = tmp_path / "book.docx"
    upload.write_bytes(b"PK")

    found = convert.PandocExtractor(quoting).extract(upload)

    assert found.held is not None
    assert found.held[1] == HeldOn(kind="check", value="convert")
