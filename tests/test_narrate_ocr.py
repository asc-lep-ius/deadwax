"""A scanned PDF OCR'd on the intake lane and read like a born-digital one (#97, from #69).

#69's Test Planning: a fake ``ocrmypdf`` stands in for the real one, built by
the watch's and the CLI's own code: every :class:`~deadwax.narrate.ocr.Ocr`
made while a test holds :class:`FakeOcr` runs the fakes. The fake honours
``--skip-text`` as ocrmypdf does -- a page that already has text is copied as
it is, and only a page without any takes the matching page of a fixture text
layer -- and records its arguments, so the tests see what the watch asked for.

The fake is pinned to the real tool by one opt-in test, skipped where ocrmypdf
or Tesseract is not installed: real OCR of ``scan-page.pdf``, read back.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import random
import re
import shutil
import sys
import threading
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pdf_fixtures as made
import pytest
from conftest import git
from fake_navidrome import OWNER, PASSWORD, URL, FakeNavidrome
from pypdf import PdfReader, PdfWriter

from deadwax.cli import main
from deadwax.narrate import checks, language, ocr
from deadwax.narrate.commits import BookStore
from deadwax.narrate.extract import Normalised
from deadwax.narrate.intake import Intake
from deadwax.narrate.lexicon import Lexicon
from deadwax.narrate.manifest import HeldOn
from deadwax.narrate.paths import BookPaths
from deadwax.narrate.pdf import PdfExtractor
from deadwax.narrate.protocols import ExtractedSection
from deadwax.narrate.textcache import Paragraph, TextCache
from deadwax.narrate.watch import (
    _assemble,  # pyright: ignore[reportPrivateUsage]
    _extractors,  # pyright: ignore[reportPrivateUsage]
)
from deadwax.sync.repository import Repository

if TYPE_CHECKING:
    from deadwax.narrate.manifest import Book
    from deadwax.narrate.protocols import Engine, Extraction
    from deadwax.narrate.watch import Watch

FIXTURES = Path(__file__).parent / "fixtures" / "pdf"
FAKE_VERSION = "ocrmypdf-16.0.4+tesseract-5.3.4"

FAKE_OCRMYPDF = """\
import json, os, sys, time
from pypdf import PdfReader, PdfWriter

if sys.argv[1:] == ["--version"]:
    print("16.0.4")
    sys.exit(0)
with open(os.environ["FAKE_OCR_ARGS"], "a") as log:
    log.write(json.dumps(sys.argv[1:]) + "\\n")
for n in range(1, 121):
    print(f"{n:4d} [tesseract] page {n}", file=sys.stderr, flush=True)
source, output = sys.argv[-2:]
if os.environ.get("FAKE_OCR_SLEEP"):
    with open(output, "wb") as half:
        half.write(b"%PDF-1.4 half written")
    with open(os.environ["FAKE_OCR_PID"], "w") as pid:
        pid.write(str(os.getpid()))
    time.sleep(float(os.environ["FAKE_OCR_SLEEP"]))
if os.environ.get("FAKE_OCR_EXIT"):
    print("tesseract: the deu language data is missing", file=sys.stderr)
    sys.exit(int(os.environ["FAKE_OCR_EXIT"]))
scan, layer = PdfReader(source), PdfReader(os.environ["FAKE_OCR_LAYER"])
writer = PdfWriter()
for n, page in enumerate(scan.pages):
    has_text = bool(page.extract_text().strip())
    keep = has_text and "--skip-text" in sys.argv
    writer.add_page(page if keep or n >= len(layer.pages) else layer.pages[n])
writer.add_metadata({k: v for k, v in (scan.metadata or {}).items()})
with open(output, "wb") as out:
    writer.write(out)
"""

FAKE_TESSERACT = 'print("tesseract 5.3.4")\n'


class FakeOcr:
    """A fake ocrmypdf and tesseract, run by the interpreter, and what was asked of them.

    Through the interpreter rather than from ``PATH``: the temp directory may
    be mounted noexec.
    """

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self._monkeypatch = monkeypatch
        self.args = tmp_path / "ocr-args.jsonl"
        self.pid = tmp_path / "ocr.pid"
        self.tools: dict[str, tuple[str, ...]] = {}
        for name, body in (("ocrmypdf", FAKE_OCRMYPDF), ("tesseract", FAKE_TESSERACT)):
            script = tmp_path / f"fake-{name}.py"
            script.write_text(body)
            self.tools[name] = (sys.executable, str(script))
        self.installed = True
        monkeypatch.setenv("FAKE_OCR_ARGS", str(self.args))
        monkeypatch.setenv("FAKE_OCR_PID", str(self.pid))
        self.layer(FIXTURES / "german.pdf")
        self._real = ocr.Ocr
        # Whatever the watch or the CLI builds runs the fakes from here on.
        monkeypatch.setattr(ocr, "Ocr", self.ocr)

    def layer(self, path: Path) -> None:
        self._monkeypatch.setenv("FAKE_OCR_LAYER", str(path))

    def ocr(self, cache: Path, **kwargs: Any) -> ocr.Ocr:
        """An :class:`~deadwax.narrate.ocr.Ocr` running the fakes, installed or not."""
        return self._real(
            cache,
            which=lambda tool: tool if self.installed else None,
            ocrmypdf=self.tools["ocrmypdf"],
            tesseract=self.tools["tesseract"],
            **kwargs,
        )

    def calls(self) -> list[list[str]]:
        if not self.args.exists():
            return []
        return [json.loads(line) for line in self.args.read_text().splitlines()]


@pytest.fixture
def fake_ocr(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FakeOcr:
    return FakeOcr(tmp_path, monkeypatch)


class Lane:
    """The watch's intake lane over a temporary checkout, its PDF extractor OCR'ing scans."""

    def __init__(self, checkout: Path, tmp_path: Path, fake: FakeOcr) -> None:
        self.fake = fake
        self.checkout = checkout
        self.paths = BookPaths(
            root=tmp_path / "audiobooks", inbox=tmp_path / "inbox", sources=tmp_path / "sources"
        )
        self.paths.inbox.mkdir(exist_ok=True)
        self.store = BookStore(checkout / "manifests" / "books", self.paths, Repository(checkout))
        self.cache_dir = checkout / "cache" / "books"
        self.stop = threading.Event()

    def intake(self) -> Intake:
        """A fresh intake, as the watch makes at each start, OCR'ing with the fakes."""
        self.stop = threading.Event()
        return Intake(
            self.store,
            TextCache(self.cache_dir),
            engine=None,
            extractors=_extractors(self.cache_dir, self.stop, {}),
            installed=lambda tool: tool == ocr.OCRMYPDF and self.fake.installed,
        )

    def upload(self, fixture: Path, name: str = "scan.pdf") -> Path:
        upload = self.paths.inbox / name
        shutil.copyfile(fixture, upload)
        return upload

    def ocr_pdf(self, book_id: str) -> Path:
        return self.cache_dir / book_id / ocr.OCR_FILE

    def subjects(self) -> list[str]:
        return git(self.checkout, "log", "--format=%s").splitlines()


@pytest.fixture
def lane(checkout: Path, tmp_path: Path, fake_ocr: FakeOcr) -> Lane:
    return Lane(checkout, tmp_path, fake_ocr)


def book_id_of(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


# --- the scenarios ------------------------------------------------------------------


def test_a_scanned_german_book_is_ocrd_into_the_cache_and_read_as_german(
    lane: Lane, fake_ocr: FakeOcr, monkeypatch: pytest.MonkeyPatch
) -> None:
    upload = lane.upload(FIXTURES / "scanned.pdf")
    scan = upload.read_bytes()
    book_id = book_id_of(upload)
    watch = assembled(lane, monkeypatch)

    watch.take_in(lane.stop)
    watch.take_in(lane.stop)

    assert not upload.exists()
    [slug] = [path.stem for path in lane.store.directory.glob("*.json")]
    book = lane.store.read(slug)
    assert (book.state, book.language) == ("extracted", "de")
    assert book.sections
    assert book.versions.ocr_version == FAKE_VERSION
    assert lane.ocr_pdf(book_id).is_file()
    assert (lane.paths.sources / f"{book_id}.pdf").read_bytes() == scan
    [asked] = fake_ocr.calls()
    assert asked[:-2] == [
        "-l",
        "deu+eng",
        "--skip-text",
        "--output-type",
        "pdf",
        "--jobs",
        "2",
        "-v",
        "1",
        "--",
    ]
    assert asked[-2] == str(lane.paths.sources / f"{book_id}.pdf")
    assert not list(lane.ocr_pdf(book_id).parent.glob(".ocr-*"))


def test_redo_of_an_ocrd_book_runs_ocr_again_and_keeps_it_read(
    lane: Lane, fake_ocr: FakeOcr, monkeypatch: pytest.MonkeyPatch
) -> None:
    slug = lane.intake().take(lane.upload(FIXTURES / "scanned.pdf"))
    assert slug is not None
    sections = lane.store.read(slug).sections
    monkeypatch.chdir(lane.checkout)
    monkeypatch.setenv("DEADWAX_AUDIOBOOK_ROOT", str(lane.paths.root))
    monkeypatch.setenv("DEADWAX_AUDIOBOOK_INBOX", str(lane.paths.inbox))
    monkeypatch.setenv("DEADWAX_AUDIOBOOK_SOURCES", str(lane.paths.sources))

    assert main(["narrate", "--redo", slug, "--env-file", str(lane.checkout / "no.env")]) == 0

    book = lane.store.read(slug)
    assert (book.state, book.language) == ("extracted", "de")
    assert [s.text_sha256 for s in book.sections] == [s.text_sha256 for s in sections]
    assert book.versions.ocr_version == FAKE_VERSION
    assert len(fake_ocr.calls()) == 2


def test_mixed_pages_keep_their_real_text(tmp_path: Path, fake_ocr: FakeOcr) -> None:
    fake_ocr.layer(FIXTURES / "mixed-layer.pdf")
    source = tmp_path / f"{book_id_of(FIXTURES / 'mixed.pdf')}.pdf"
    shutil.copyfile(FIXTURES / "mixed.pdf", source)
    first_ten = tmp_path / "first-ten.pdf"
    writer = PdfWriter()
    for page in PdfReader(source).pages[:10]:
        writer.add_page(page)
    with first_ten.open("wb") as out:
        writer.write(out)
    reader = PdfExtractor(ocr=fake_ocr.ocr(tmp_path / "cache"))

    reader.extract(source)

    ocrd = reader._read(tmp_path / "cache" / source.stem / ocr.OCR_FILE)  # pyright: ignore[reportPrivateUsage]
    born_digital = reader._read(first_ten)  # pyright: ignore[reportPrivateUsage]
    assert ocrd["scanned"] == 0
    assert [b for b in ocrd["blocks"] if b[2] < 10] == born_digital["blocks"]
    assert any(b[2] >= 10 for b in ocrd["blocks"])


def test_a_scan_without_ocrmypdf_is_held_naming_the_packages_and_retried_once_installed(
    lane: Lane, fake_ocr: FakeOcr
) -> None:
    fake_ocr.installed = False
    upload = lane.upload(FIXTURES / "scanned.pdf")

    slug = lane.intake().take(upload)

    assert slug is not None
    held = lane.store.read(slug)
    assert held.state == "held"
    assert held.held_reason == (
        "scanned PDF: install ocrmypdf (and tesseract-ocr-eng, tesseract-ocr-deu)"
    )
    assert held.held_on == HeldOn(kind="tool", value="ocrmypdf")
    assert lane.intake().retry_held() == []

    fake_ocr.installed = True
    assert lane.intake().retry_held() == [slug]

    book = lane.store.read(slug)
    assert (book.state, book.language) == ("extracted", "de")
    assert book.versions.ocr_version == FAKE_VERSION


def test_a_stop_mid_ocr_leaves_no_ocr_pdf_and_the_next_start_runs_it_again(
    lane: Lane, fake_ocr: FakeOcr, monkeypatch: pytest.MonkeyPatch
) -> None:
    upload = lane.upload(FIXTURES / "scanned.pdf")
    book_id = book_id_of(upload)
    subjects = lane.subjects()
    monkeypatch.setenv("FAKE_OCR_SLEEP", "60")
    intake = lane.intake()
    stopper = threading.Thread(target=_stop_once_started, args=(fake_ocr.pid, lane.stop))
    stopper.start()

    assert intake.take(upload) is None

    stopper.join()
    assert not lane.ocr_pdf(book_id).exists()
    assert not list(lane.ocr_pdf(book_id).parent.glob(".ocr-*"))
    assert upload.is_file()
    assert not (lane.paths.sources / f"{book_id}.pdf").exists()
    assert lane.subjects() == subjects
    assert not _alive(int(fake_ocr.pid.read_text()))

    monkeypatch.delenv("FAKE_OCR_SLEEP")
    slug = lane.intake().take(upload)

    assert slug is not None
    assert lane.store.read(slug).state == "extracted"
    assert lane.ocr_pdf(book_id).is_file()
    assert len(fake_ocr.calls()) == 2


# --- the real tool -------------------------------------------------------------------


@pytest.mark.skipif(
    shutil.which(ocr.OCRMYPDF) is None or shutil.which(ocr.TESSERACT) is None,
    reason="opt-in: needs ocrmypdf and tesseract with eng and deu installed",
)
def test_real_ocr_reads_a_scanned_page_as_the_fake_assumes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Pins the fake: the real command line, its output, its version and its page log."""
    lines: list[str] = []

    class Recorded(ocr._Progress):  # pyright: ignore[reportPrivateUsage]
        def read(self, line: str) -> None:
            lines.append(line)
            super().read(line)

    monkeypatch.setattr(ocr, "_Progress", Recorded)
    source = tmp_path / f"{book_id_of(FIXTURES / 'scan-page.pdf')}.pdf"
    shutil.copyfile(FIXTURES / "scan-page.pdf", source)
    reader = ocr.Ocr(tmp_path / "cache")

    made_pdf = reader.run(source, source.stem, 1)

    assert "lamp must burn" in PdfReader(made_pdf).pages[0].extract_text().lower()
    assert re.fullmatch(r"ocrmypdf-\d+(\.\d+)+\S*\+tesseract-\d+(\.\d+)+\S*", reader.version())
    assert any(ocr._PAGE_LINE.match(line) for line in lines)  # pyright: ignore[reportPrivateUsage]
    assert source.read_bytes() == (FIXTURES / "scan-page.pdf").read_bytes()


# --- the runner -----------------------------------------------------------------------


def test_ocr_past_its_time_limit_is_killed_and_holds_the_book(
    tmp_path: Path, fake_ocr: FakeOcr, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FAKE_OCR_SLEEP", "60")
    source = tmp_path / f"{'a' * 64}.pdf"
    shutil.copyfile(FIXTURES / "scanned.pdf", source)
    reader = PdfExtractor(ocr=fake_ocr.ocr(tmp_path / "cache", time_limit=1.0))

    extraction = reader.extract(source)

    assert extraction.held == ("OCR took over 0.000277778 h", HeldOn(kind="check", value="time"))
    assert not (tmp_path / "cache" / source.stem / ocr.OCR_FILE).exists()


def test_a_missing_tesseract_language_holds_the_book_on_ocrmypdf(
    tmp_path: Path, fake_ocr: FakeOcr, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FAKE_OCR_EXIT", str(ocr.MISSING_DEPENDENCY_EXIT))
    source = tmp_path / f"{'b' * 64}.pdf"
    shutil.copyfile(FIXTURES / "scanned.pdf", source)

    extraction = PdfExtractor(ocr=fake_ocr.ocr(tmp_path / "cache")).extract(source)

    assert extraction.held == (
        f"{ocr.MISSING_REASON}: tesseract: the deu language data is missing",
        HeldOn(kind="tool", value="ocrmypdf"),
    )


def test_progress_is_logged_every_fifty_pages(caplog: pytest.LogCaptureFixture) -> None:
    progress = ocr._Progress("c" * 64, 120)  # pyright: ignore[reportPrivateUsage]
    caplog.set_level(logging.INFO, logger=ocr.__name__)

    for n in (*range(1, 121), 7, 60):
        progress.read(f"{n:4d} [tesseract] working\n")

    assert [r.getMessage() for r in caplog.records] == [
        "cccccccc: OCR reached 50 of 120 pages",
        "cccccccc: OCR reached 100 of 120 pages",
    ]


@pytest.mark.parametrize(("raw", "seconds"), [("", 14_400.0), ("0.5", 1_800.0)])
def test_the_time_limit_is_four_hours_unless_configured(raw: str, seconds: float) -> None:
    assert ocr.time_limit({ocr.TIME_LIMIT_VARIABLE: raw}) == seconds


@pytest.mark.parametrize("raw", ["soon", "0", "-1", "inf"])
def test_a_time_limit_that_is_not_hours_is_refused(raw: str) -> None:
    with pytest.raises(ValueError, match=ocr.TIME_LIMIT_VARIABLE):
        ocr.time_limit({ocr.TIME_LIMIT_VARIABLE: raw})


def test_the_watch_gives_its_pdf_extractor_ocr_on_its_stop_and_time_limit(
    tmp_path: Path,
) -> None:
    stop = threading.Event()

    made_by_watch = _extractors(tmp_path, stop, {ocr.TIME_LIMIT_VARIABLE: "2"})["pdf"]()

    assert isinstance(made_by_watch, PdfExtractor)
    assert made_by_watch.ocr is not None
    assert made_by_watch.ocr.stop is stop
    assert made_by_watch.ocr.time_limit == 7_200.0
    assert made_by_watch.ocr.cache == tmp_path


def test_tesseract_missing_beside_ocrmypdf_holds_the_book_on_tesseract(tmp_path: Path) -> None:
    reader = ocr.Ocr(tmp_path, which=lambda tool: None if tool == ocr.TESSERACT else tool)

    extraction = PdfExtractor(ocr=reader).extract(FIXTURES / "scanned.pdf")

    assert extraction.held == (ocr.MISSING_REASON, HeldOn(kind="tool", value="tesseract"))


def test_without_ocr_a_scan_is_still_held_for_the_watch() -> None:
    extraction = PdfExtractor().extract(FIXTURES / "scanned.pdf")

    assert extraction.held == ("scanned PDF: needs OCR", HeldOn(kind="tool", value="ocrmypdf"))
    assert extraction.title == made.BOOK_TITLE


# --- garbled OCR is held, not read (#98) --------------------------------------------

#: Words a bad German OCR makes of a page: none of them a stopword in either language.
_GARBLED_DE = ("Hcus", "Flnss", "Kirclie", "Gartcn", "Briet", "Lelirer", "Abeud", "Wintcr")
#: Two German stopwords in every 25 words: an 8% share, shuffled so no paragraph repeats.
_GERMAN_8_PERCENT = ["der", "und", *(f"{w}{n}" for n, w in enumerate((_GARBLED_DE * 3)[:23]))]


def test_bad_german_ocr_is_held_with_the_measured_share(
    lane: Lane, fake_ocr: FakeOcr, tmp_path: Path
) -> None:
    layer = tmp_path / "garbled-german.pdf"
    # A seed whose pages, cut off mid-paragraph, still measure exactly 8.0%.
    rng = random.Random(101)
    pages = [made._prose_page(lambda: rng.sample(_GERMAN_8_PERCENT, 25)) for _ in range(5)]  # pyright: ignore[reportPrivateUsage]
    made.write(layer, pages, title=made.GERMAN_TITLE, author="Anna Weber", lang="de")
    fake_ocr.layer(layer)

    slug = lane.intake().take(lane.upload(FIXTURES / "scanned.pdf"))

    assert slug is not None
    book = lane.store.read(slug)
    assert book.state == "held"
    assert book.held_on == checks.OCR_QUALITY_HOLD
    assert book.held_reason is not None
    assert "German 8.0%" in book.held_reason


def test_bad_english_ocr_is_held_with_the_measured_figure(
    tmp_path: Path, fake_ocr: FakeOcr
) -> None:
    fake_ocr.layer(_english_layer(tmp_path, garbled={1, 3}))

    extraction = _read_english_scan(tmp_path, fake_ocr)

    assert extraction.language == "en"
    excluded = [s for s in extraction.sections if s.include_reason.startswith("unknown words")]
    assert len(excluded) == 2
    assert extraction.held is not None
    reason, held_on = extraction.held
    assert held_on == checks.OCR_QUALITY_HOLD
    assert "2 of 5 included sections (40.0%) excluded for unknown words" in reason


def test_english_ocr_with_fewer_sections_excluded_is_read(
    tmp_path: Path, fake_ocr: FakeOcr
) -> None:
    fake_ocr.layer(_english_layer(tmp_path, garbled={1}))

    extraction = _read_english_scan(tmp_path, fake_ocr)

    assert extraction.held is None
    assert sum(1 for s in extraction.sections if not s.include) == 1


def test_a_born_digital_english_book_is_not_held_for_unknown_words(tmp_path: Path) -> None:
    layer = _english_layer(tmp_path, garbled={1, 3})

    extraction = Normalised(PdfExtractor(), _ENGLISH_LEXICON).extract(layer)

    assert extraction.held is None


@pytest.mark.parametrize(
    ("garbage", "held"), [(0, False), (3, False), (7, True)], ids=["clean", "under", "over"]
)
def test_ocr_garbage_characters_hold_at_half_the_born_digital_rate(
    garbage: int, held: bool
) -> None:
    """In 10,000 characters: 7 is under the born-digital 10 but over OCR's 5."""
    prose = " ".join(made.paragraph(random.Random(98), 200))[: 10_000 - garbage]
    section = _section(prose + "\ufffd" * garbage)

    found = checks.ocr_hold([section], "en")

    assert (found is not None) == held
    if found is not None:
        assert found[1] == checks.OCR_QUALITY_HOLD
        assert "garbage characters 0.70 in 1,000" in found[0]


def test_the_ocr_stopword_floor_is_twenty_percent_against_fifteen() -> None:
    """A share born-digital text reads as German is still too thin for OCR'd text."""
    text = " ".join(["der", "und", "die", *(_GARBLED_DE * 2)[:14]] * 10)
    assert language.measure(text).language == "de"

    found = checks.ocr_hold([_section(text)], "de")

    assert found is not None
    assert "German stopwords 17.6%" in found[0]


def test_english_ocr_garbled_past_reading_as_english_is_held(
    tmp_path: Path, fake_ocr: FakeOcr
) -> None:
    """Sections whose stopwords were misread too read as ``und``, which the lexicon skips."""
    fake_ocr.layer(_english_layer(tmp_path, garbled={1, 3}, stopwords=True))

    extraction = _read_english_scan(tmp_path, fake_ocr)

    assert extraction.language == "en"
    assert [s.language for s in extraction.sections].count(language.UNSURE) == 2
    assert all(s.include for s in extraction.sections)
    assert extraction.held is not None
    reason, held_on = extraction.held
    assert held_on == checks.OCR_QUALITY_HOLD
    assert "2 of 5 included sections (40.0%) excluded for unknown words" in reason


def test_a_born_digital_book_is_not_held_on_the_ocr_stopword_floor(tmp_path: Path) -> None:
    """17.6% German stopwords: enough for born-digital text, which never meets OCR's 20%."""
    rng = random.Random(986)
    words = ["der", "und", "die", *(f"{w}{n}" for n, w in enumerate((_GARBLED_DE * 2)[:14]))]
    pages = [made._prose_page(lambda: rng.sample(words, len(words))) for _ in range(5)]  # pyright: ignore[reportPrivateUsage]
    source = tmp_path / "thin-german.pdf"
    made.write(source, pages, title=made.GERMAN_TITLE, author="Anna Weber", lang="de")

    extraction = PdfExtractor().extract(source)

    assert (extraction.language, extraction.held) == ("de", None)


def test_an_unsure_ocrd_book_is_held_naming_both_shares() -> None:
    text = " ".join(["le", "chat", "noir", "dort", "sur", "la", "table", "verte"] * 10)

    found = checks.ocr_hold([_section(text)], language.UNSURE)

    assert found is not None
    assert "English stopwords 0.0%, German 0.0% of 80 words" in found[0]


#: The English the fake OCR reads cleanly, and the lexicon that knows every word of it.
_ENGLISH_RNG_SEED = 981
_ENGLISH_LEXICON = Lexicon(
    words=frozenset(
        word.casefold()
        for phrase in (*made._SUBJECTS, *made._VERBS, *made._OBJECTS, *made._TAILS, "Chapter")  # pyright: ignore[reportPrivateUsage]
        for word in phrase.split()
    ),
    digest="test",
)


def _english_layer(tmp_path: Path, garbled: set[int], *, stopwords: bool = False) -> Path:
    """Five three-page chapters of English; those in ``garbled`` with their content words misread.

    With ``stopwords``, the garbled chapters lose their stopwords too, so they no
    longer read as English at all.
    """
    rng = random.Random(_ENGLISH_RNG_SEED)

    def lines(misread: bool) -> list[str]:
        words = made.paragraph(rng, rng.randint(2, 5))
        if not misread:
            return words
        if stopwords:
            return [_misread(w, stopword=True) for w in words]
        return [w if w.lower() in language.ENGLISH_STOPWORDS else _misread(w) for w in words]

    # Three pages a chapter, so each is past the lexicon's floor for excluding (#113).
    pages = [
        made._prose_page(lambda n=n: lines(n in garbled), None if page else f"Chapter {n + 1}")  # pyright: ignore[reportPrivateUsage]
        for n in range(5)
        for page in range(3)
    ]
    name = "-".join(map(str, sorted(garbled))) + ("-stopwords" if stopwords else "")
    layer = tmp_path / f"english-{name}.pdf"
    made.write(layer, pages, title=made.BOOK_TITLE, author="Ada Harrow")
    return layer


def _misread(word: str, *, stopword: bool = False) -> str:
    """As OCR misreads print: an m for rn, an e for c; and for ``stopword``, h, n and f too."""
    word = word.replace("m", "rn").replace("e", "c")
    if stopword:
        word = word.replace("h", "li").replace("n", "u").replace("f", "t")
    return word


def _read_english_scan(tmp_path: Path, fake_ocr: FakeOcr) -> Extraction:
    """The English layer read from a scan with a page under each of its fifteen."""
    scan = tmp_path / "scan.pdf"
    made.write(
        scan, [made.Page(scan=True) for _ in range(15)], title=made.BOOK_TITLE, author="Ada Harrow"
    )
    source = tmp_path / f"{book_id_of(scan)}.pdf"
    shutil.move(scan, source)
    reader = PdfExtractor(ocr=fake_ocr.ocr(tmp_path / "cache"))
    return Normalised(reader, _ENGLISH_LEXICON).extract(source)


def _section(text: str) -> ExtractedSection:
    return ExtractedSection(
        title=None,
        blocks=(Paragraph(text),),
        language=language.UNSURE,
        include=True,
        include_reason="default",
    )


def assembled(lane: Lane, monkeypatch: pytest.MonkeyPatch) -> Watch:
    """The watch exactly as ``narrate --watch`` assembles it, over a fake Navidrome."""
    monkeypatch.setattr("deadwax.snapshot.transport.UrllibTransport", FakeNavidrome)
    env = lane.checkout / "test.env"
    env.write_text(f"NAVIDROME_URL={URL}\nNAVIDROME_USER={OWNER}\nNAVIDROME_PASSWORD={PASSWORD}\n")
    env.chmod(0o600)
    lane.store.directory.mkdir(parents=True, exist_ok=True)
    args = argparse.Namespace(book_dir=lane.store.directory, env_file=env, min_free=0.0)
    watch, _ = _assemble(args, lane.paths, {}, lane.stop, lambda _cache: _no_engine)
    return watch


def _no_engine(book: Book) -> Engine:
    raise AssertionError(f"{book.id[:8]} was narrated, but only intake runs here")


def _stop_once_started(pid_file: Path, stop: threading.Event) -> None:
    """Set ``stop`` once the fake has written its half of the output."""
    for _ in range(200):
        if pid_file.exists() and pid_file.read_text():
            break
        threading.Event().wait(0.05)
    stop.set()


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True
