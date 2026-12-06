"""narrate --watch (#67, sliced as #83): a book shared from the phone, narrated with no shell.

#67's Test Planning: fake engines, a temporary git checkout, inbox and
library, and the sync tests' fake Navidrome with a second library. The watch
is driven a look at a time, so nothing sleeps and nothing waits for a poll.
"""

from __future__ import annotations

import hashlib
import logging
import os
import signal
import threading
import time
from dataclasses import replace
from datetime import datetime
from types import SimpleNamespace
from typing import TYPE_CHECKING

import pytest
from conftest import audiobook, git
from epub_builder import Book as EpubBook
from epub_builder import Chapter, Toc, written
from fake_engines import FakeEncoder, FakeEngine, seconds_reader, tag_reader
from fake_navidrome import OWNER, PASSWORD, URL, FakeNavidrome

from deadwax.cli import main
from deadwax.narrate import extract as extract_module
from deadwax.narrate import intake as intake_module
from deadwax.narrate import speech
from deadwax.narrate import watch as watch_module
from deadwax.narrate.commits import BookStore
from deadwax.narrate.intake import DONE, EXTRACTORS, REJECTED, Arrivals, Intake
from deadwax.narrate.layout import WRITING_PREFIX
from deadwax.narrate.locks import book_lock
from deadwax.narrate.manifest import OWNER as OWNER_CHOICE
from deadwax.narrate.manifest import HeldOn
from deadwax.narrate.narrator import BOOK_TAG, PART_HASH_TAG
from deadwax.narrate.paths import BookPaths
from deadwax.narrate.queue import Turn, Waiting, next_turn
from deadwax.narrate.textcache import TextCache, TextCacheError
from deadwax.narrate.watch import (
    GIGABYTE,
    SCAN_LEDGER,
    FreeSpace,
    LowDiskError,
    Narration,
    ScanLedger,
    Watch,
    WatchError,
    audiobook_library,
    serve,
    stopped_by_signals,
)
from deadwax.sync.repository import Repository
from deadwax.sync.subsonic import Credentials, Scans, Subsonic

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from deadwax.narrate.manifest import Book
    from deadwax.narrate.protocols import Engine, Extraction

ENGINE = "1.12.40"
#: The audiobook library's id in the fake Navidrome.
LIBRARY_ID = "2"


def english_epub(path: Path) -> Path:
    """Three chapters of English prose, about twenty-five minutes: three parts or so."""
    chapters = [
        Chapter(f"ch{n}", f"<h2>Chapter {n}</h2>" + written("en", f"Chapter {n}", 30))
        for n in (1, 2, 3)
    ]
    toc = [Toc(f"Chapter {n}", f"ch{n}.xhtml") for n in (1, 2, 3)]
    book = EpubBook(chapters=chapters, toc=toc, title="The Long Rain", author="A. Writer")
    return book.write(path)


class Watched:
    """A watch over a temporary inbox, narrating with fakes into a temporary library."""

    def __init__(self, checkout: Path, tmp_path: Path) -> None:
        self.checkout = checkout
        self.paths = BookPaths(
            root=tmp_path / "audiobooks", inbox=tmp_path / "inbox", sources=tmp_path / "sources"
        )
        for directory in (self.paths.root, self.paths.inbox):
            directory.mkdir()
        self.store = BookStore(checkout / "manifests" / "books", self.paths, Repository(checkout))
        self.cache = TextCache(checkout / "cache" / "books")
        self.server = FakeNavidrome()
        self.stop = threading.Event()
        self.engines: list[FakeEngine] = []
        #: At each chunk spoken: (parts under their final names, scans started).
        self.spoken: list[tuple[int, int]] = []
        #: Called at each chunk spoken, with its text: what happens meanwhile.
        self.meanwhile: Callable[[str], None] | None = None
        #: The tools the intake lane finds installed.
        self.tools: set[str] = set()
        #: The narration's free-space guard, if a test gives it one before restarting.
        self.free_space: FreeSpace | None = None
        self.intake = Intake(
            self.store,
            self.cache,
            engine=ENGINE,
            installed=self.tools.__contains__,
            landed=lambda path: self.narration.landed(path),
        )
        self.restart()

    def restart(self) -> None:
        """A new watch over the same checkout, inbox, library and server, as after a restart."""
        self.stop.clear()
        self.ledger = ScanLedger(self.checkout / SCAN_LEDGER)
        self.encoder = FakeEncoder()
        self.scans = Scans(
            Subsonic(Credentials(URL, OWNER, PASSWORD), self.server), asked=self.ledger.record
        )
        self.narration = Narration(
            self.store,
            self.cache,
            engine_for=self.engine_for,
            encoder=self.encoder,
            engine=ENGINE,
            scans=self.scans,
            library_id=LIBRARY_ID,
            stop=self.stop,
            ledger=self.ledger,
            hash_of=tag_reader(PART_HASH_TAG),
            readers={"book_of": tag_reader(BOOK_TAG), "seconds_of": seconds_reader()},
            free_space=self.free_space,
        )
        self.watch = Watch(Arrivals(self.paths.inbox), self.intake, self.narration, self.scans)

    def engine_for(self, book: Book) -> Engine:
        assert book.voice is not None
        engine = FakeEngine(
            name=book.voice.engine,
            language=book.language,
            voice=book.voice.voice,
            on_speak=self._speaking,
        )
        self.engines.append(engine)
        return engine

    def _speaking(self, text: str) -> None:
        self.spoken.append((len(self.parts()), self.server.scans_started))
        if self.meanwhile is not None:
            self.meanwhile(text)

    def look(self, times: int = 1) -> None:
        for _ in range(times):
            self.watch.look(self.stop)

    def parts(self) -> list[Path]:
        return sorted(
            path
            for path in self.paths.root.rglob("*.opus")
            if not path.name.startswith(WRITING_PREFIX)
        )

    def subjects(self) -> list[str]:
        return git(self.checkout, "log", "--format=%s").splitlines()


@pytest.fixture
def watched(checkout: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Watched:
    monkeypatch.delenv("NARRATE_VOICE_EN", raising=False)
    return Watched(checkout, tmp_path)


# --- the scenarios -----------------------------------------------------------


def test_a_shared_epub_becomes_a_narrated_book_without_a_shell(watched: Watched) -> None:
    upload = english_epub(watched.paths.inbox / "the-long-rain.epub")
    shared = upload.read_bytes()
    book_id = hashlib.sha256(shared).hexdigest()

    watched.look()  # seen once: not yet arrived
    assert upload.exists()
    assert watched.engines == []
    watched.look()  # the same at the second poll: taken in and narrated

    kept = watched.paths.sources / f"{book_id}.epub"
    assert kept.read_bytes() == shared
    assert list(watched.paths.inbox.iterdir()) == []
    slug = "the-long-rain"
    assert watched.subjects()[:2] == [f"narrate: {slug} narrated", f"narrate: {slug} extracted"]
    book = watched.store.read(slug)
    assert (book.id, book.language, book.state) == (book_id, "en", "narrated")
    assert len(book.parts) >= 2
    assert [path.name for path in watched.parts()] == [
        (watched.paths.root / part.file).name for part in book.parts
    ]
    # Part 2's first word is spoken only once part 1's folder scan was asked for.
    assert any(parts == 1 for parts, _ in watched.spoken)
    assert all(scans >= parts for parts, scans in watched.spoken)
    folder = f"{LIBRARY_ID}:A. Writer/The Long Rain [{book_id[:8]}]"
    assert watched.server.scan_targets == [[folder]] * len(book.parts)
    assert len(watched.engines) == 1


def test_the_watch_embeds_a_shared_epubs_cover_in_every_part(
    watched: Watched, monkeypatch: pytest.MonkeyPatch
) -> None:
    from deadwax.narrate.cover import Cover

    image = b"\x89PNG\r\n\x1a\n a front cover"
    chapters = [
        Chapter(f"ch{n}", f"<h2>Chapter {n}</h2>" + written("en", f"Chapter {n}", 30))
        for n in (1, 2, 3)
    ]
    EpubBook(
        chapters=chapters,
        toc=[Toc(f"Chapter {n}", f"ch{n}.xhtml") for n in (1, 2, 3)],
        title="The Long Rain",
        author="A. Writer",
        extra_items=[
            '<item id="art" href="front.png" media-type="image/png" properties="cover-image"/>'
        ],
        extra_members={"OEBPS/front.png": image},
    ).write(watched.paths.inbox / "the-long-rain.epub")
    embedded: list[Cover] = []

    def record(path: Path, art: Cover) -> None:
        del path
        embedded.append(art)

    monkeypatch.setattr("deadwax.narrate.narrator.embed", record)

    watched.look(2)

    parts = watched.store.read("the-long-rain").parts
    assert len(parts) >= 2
    assert embedded == [Cover(image, "image/png")] * len(parts)


def test_an_upload_still_growing_is_not_read(watched: Watched) -> None:
    arrivals = Arrivals(watched.paths.inbox)
    upload = watched.paths.inbox / "growing.epub"
    upload.write_bytes(b"first half")
    (watched.paths.inbox / ".partial.epub").write_bytes(b"in progress")

    assert arrivals.poll() == []
    with upload.open("ab") as more:
        more.write(b" and the second")
    assert arrivals.poll() == []
    assert arrivals.poll() == [upload]


def test_the_same_book_twice_is_set_aside(watched: Watched, tmp_path: Path) -> None:
    shared = english_epub(tmp_path / "the-long-rain.epub").read_bytes()
    (watched.paths.inbox / "the-long-rain.epub").write_bytes(shared)
    watched.look(2)
    subjects = watched.subjects()
    engines = len(watched.engines)
    sources = sorted(watched.paths.sources.iterdir())

    again = watched.paths.inbox / "shared again.epub"
    again.write_bytes(shared)
    watched.look(2)

    assert watched.subjects() == subjects
    assert len(watched.engines) == engines
    assert sorted(watched.paths.sources.iterdir()) == sources
    assert (watched.paths.inbox / DONE / "shared again.epub").read_bytes() == shared
    assert not again.exists()


def test_an_unsupported_file_is_rejected_with_a_note(watched: Watched) -> None:
    upload = watched.paths.inbox / "photos.zip"
    upload.write_bytes(b"PK\x03\x04 not a book")
    clash = watched.paths.inbox / REJECTED
    clash.mkdir()
    (clash / "photos.zip").write_bytes(b"an earlier one")

    watched.look(2)

    moved = watched.paths.inbox / REJECTED / "photos (2).zip"
    assert moved.read_bytes() == b"PK\x03\x04 not a book"
    assert (clash / "photos.zip").read_bytes() == b"an earlier one"
    note = moved.with_name("photos (2).zip.txt").read_text()
    assert ".zip is not a book format" in note
    assert not upload.exists()
    assert watched.subjects() == ["initial"]
    assert watched.server.scans_started == 0


def titled_epub(path: Path, title: str) -> Path:
    """Three chapters, as :func:`english_epub`, under another title."""
    chapters = [
        Chapter(f"ch{n}", f"<h2>Chapter {n}</h2>" + written("en", f"{title} {n}", 30))
        for n in (1, 2, 3)
    ]
    toc = [Toc(f"Chapter {n}", f"ch{n}.xhtml") for n in (1, 2, 3)]
    return EpubBook(chapters=chapters, toc=toc, title=title, author="A. Writer").write(path)


def taken_in(watched: Watched, upload: Path, when: str) -> str:
    """``upload`` extracted as if it had arrived at ``when``; returns its slug."""
    intake = Intake(
        watched.store, watched.cache, engine=ENGINE, now=lambda: datetime.fromisoformat(when)
    )
    slug = intake.take(upload)
    assert slug is not None
    return slug


def folder_of(book: Book) -> str:
    return f"{LIBRARY_ID}:A. Writer/{book.title} [{book.id[:8]}]"


class SlowOcr:
    """A scanned PDF's OCR: blocks until released, then reads the bytes as the EPUB they are."""

    started = threading.Event()
    released = threading.Event()

    def extract(self, source: Path) -> Extraction:
        self.started.set()
        assert self.released.wait(30), "the OCR was never released"
        return EXTRACTORS["epub"]().extract(source)


def test_a_long_ocr_does_not_stall_narration(watched: Watched, tmp_path: Path) -> None:
    being_read = taken_in(
        watched, english_epub(tmp_path / "the-long-rain.epub"), "2026-11-18T08:00:00+01:00"
    )
    SlowOcr.started.clear()
    SlowOcr.released.clear()
    intake = Intake(
        watched.store, watched.cache, engine=ENGINE, extractors={**EXTRACTORS, "pdf": SlowOcr}
    )
    watch = Watch(Arrivals(watched.paths.inbox), intake, watched.narration, watched.scans)
    shared = titled_epub(tmp_path / "scan.epub", "A Scanned Book").read_bytes()
    #: Whether the OCR began while the book's first chunk was being spoken.
    meanwhile: list[bool] = []

    def a_scan_lands_mid_part(text: str) -> None:
        del text
        if not meanwhile:
            (watched.paths.inbox / "scan.pdf").write_bytes(shared)
            meanwhile.append(SlowOcr.started.wait(5))

    watched.meanwhile = a_scan_lands_mid_part
    lanes = threading.Thread(target=watch.run, args=(watched.stop, 0.01))
    lanes.start()
    try:
        assert wait_for(lambda: watched.store.read(being_read).state == "narrated")
        # The OCR began mid-part and still runs: the lanes never waited on each other.
        assert meanwhile == [True]
        assert not SlowOcr.released.is_set()
        SlowOcr.released.set()
        assert wait_for(
            lambda: any(
                p.suffix == ".json" and "scanned" in p.name
                for p in watched.store.directory.iterdir()
            )
        )
    finally:
        SlowOcr.released.set()
        watched.stop.set()
        lanes.join(30)
    assert not lanes.is_alive()
    assert watched.store.read("a-scanned-book").source.format == "pdf"


def wait_for(condition: Callable[[], bool], seconds: float = 20.0) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.01)
    return False


def test_a_new_book_does_not_wait_behind_a_long_one(watched: Watched, tmp_path: Path) -> None:
    long_slug = taken_in(
        watched, english_epub(tmp_path / "the-long-rain.epub"), "2026-11-18T08:00:00+01:00"
    )
    second = titled_epub(tmp_path / "second.epub", "Second Book")
    extracted: list[str] = []

    def a_second_book_lands(text: str) -> None:
        del text
        if not extracted:
            # The intake lane, meanwhile: the second book is extracted during part 1.
            extracted.append(taken_in(watched, second, "2026-11-18T09:00:00+01:00"))
            watched.narration.arrived()

    watched.meanwhile = a_second_book_lands
    watched.look(4)

    new_book = watched.store.read(extracted[0])
    long_book = watched.store.read(long_slug)
    assert (long_book.state, new_book.state) == ("narrated", "narrated")
    landed = [targets[0] for targets in watched.server.scan_targets]
    long_parts = len(long_book.parts)
    assert long_parts >= 3
    # The part in flight, then the new book's part 1, then the long book carries on.
    assert landed[:2] == [folder_of(long_book), folder_of(new_book)]
    assert landed[2 : 1 + long_parts] == [folder_of(long_book)] * (long_parts - 1)
    assert set(landed[1 + long_parts :]) == {folder_of(new_book)}
    assert len(landed) == long_parts + len(new_book.parts)


def test_restarted_mid_book_resumes_at_the_part_it_stopped_in(watched: Watched) -> None:
    english_epub(watched.paths.inbox / "the-long-rain.epub")
    watched.look()  # seen once

    def stop_in_part_2(text: str) -> None:
        del text
        if len(watched.parts()) == 1:
            watched.stop.set()

    watched.meanwhile = stop_in_part_2
    watched.look()
    assert watched.store.read("the-long-rain").state == "extracted"
    [first] = watched.parts()
    first_written = first.stat().st_mtime_ns
    said_before = list(watched.engines[0].spoken)

    watched.meanwhile = None
    watched.restart()
    watched.look()

    book = watched.store.read("the-long-rain")
    assert book.state == "narrated"
    assert first.stat().st_mtime_ns == first_written
    resumed = watched.engines[-1].spoken
    # The chunk in flight when it stopped is spoken again; no part before it is encoded.
    assert resumed[0] == said_before[-1]
    encoded_again = [stream.target.name for stream in watched.encoder.streams]
    assert encoded_again == [
        f"{WRITING_PREFIX}{(watched.paths.root / part.file).name}" for part in book.parts[1:]
    ]
    assert len(watched.parts()) == len(book.parts)


def test_scans_coalesce(watched: Watched) -> None:
    english_epub(watched.paths.inbox / "the-long-rain.epub")
    watched.server.holds_scans = True
    watched.server.scanning = True

    watched.look(2)

    book = watched.store.read("the-long-rain")
    assert (book.state, len(book.parts)) == ("narrated", 3)
    assert watched.server.scan_targets == []
    watched.server.scanning = False
    watched.look()
    watched.server.scanning = False
    watched.look()
    assert watched.server.scan_targets == [[folder_of(book)]]


def refusals(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [
        record.getMessage()
        for record in caplog.records
        if record.levelno == logging.ERROR and "refused" in record.getMessage()
    ]


def test_a_scan_refused_to_an_account_that_is_no_admin_is_said_once_and_paid_later(
    watched: Watched, caplog: pytest.LogCaptureFixture
) -> None:
    """#111: the part is written, the owner learns why it is not in Navidrome, and what to do."""
    english_epub(watched.paths.inbox / "the-long-rain.epub")
    watched.server.accounts[OWNER].admin = False

    watched.look(3)

    book = watched.store.read("the-long-rain")
    assert (book.state, len(book.parts)) == ("narrated", 3)
    assert watched.server.scan_targets == []
    assert refusals(caplog) == [
        f"Navidrome refused {OWNER}'s scan of {folder_of(book)}: User is not authorized for "
        f"the given operation (code 50). Navidrome lets only an admin account ask for a scan: "
        f"make {OWNER} an admin, or set NAVIDROME_USER to one. The scan stays owed and is "
        "asked for again at each look."
    ]

    watched.server.accounts[OWNER].admin = True
    watched.look()
    assert watched.server.scan_targets == [[folder_of(book)]]


def test_a_scan_of_a_library_deleted_since_the_start_names_the_target_and_the_restart(
    watched: Watched, caplog: pytest.LogCaptureFixture
) -> None:
    english_epub(watched.paths.inbox / "the-long-rain.epub")
    del watched.server.libraries[int(LIBRARY_ID)]

    watched.look(2)

    target = folder_of(watched.store.read("the-long-rain"))
    (said,) = refusals(caplog)
    assert said.startswith(
        f"Navidrome refused {OWNER}'s scan of {target}: Library with ID {LIBRARY_ID} not found "
        "(code 70). The library that target names is gone from Navidrome: restart the command"
    )
    assert watched.server.scan_targets == []


def test_a_folder_a_renamed_book_left_is_scanned(watched: Watched) -> None:
    """#116: Navidrome drops the old copy only once what stands above it is scanned."""
    author = watched.paths.root / "A. Writer"
    author.mkdir()

    watched.narration.cleared(author)
    watched.narration.cleared(watched.paths.root)

    assert watched.server.scan_targets == [[f"{LIBRARY_ID}:A. Writer"], []]


# --- dropped audio and held books (#94) --------------------------------------


def test_a_dropped_audiobook_is_kept_as_it_is(watched: Watched) -> None:
    upload = audiobook(
        watched.paths.inbox / "quiet-shore.m4b", title="The Quiet Shore", author="B. Reader"
    )
    shared = upload.read_bytes()
    book_id = hashlib.sha256(shared).hexdigest()

    watched.look(2)

    assert watched.subjects()[0] == "narrate: the-quiet-shore kept"
    book = watched.store.read("the-quiet-shore")
    assert (book.kind, book.id, book.state) == ("audio", book_id, "narrated")
    assert (book.title, book.author) == ("The Quiet Shore", "B. Reader")
    assert book.parts == ()
    folder = watched.paths.root / "B. Reader" / f"The Quiet Shore [{book_id[:8]}]"
    assert (folder / "quiet-shore.m4b").read_bytes() == shared
    assert (watched.paths.sources / f"{book_id}.m4b").read_bytes() == shared
    assert list(watched.paths.inbox.iterdir()) == []
    assert watched.server.scan_targets == [
        [f"{LIBRARY_ID}:B. Reader/The Quiet Shore [{book_id[:8]}]"]
    ]
    assert watched.engines == []


def held_on_pandoc(watched: Watched, upload: Path, *, override: bool = False) -> str:
    """``upload`` taken in, then committed as held with "install pandoc", as a tool hold reads.

    With ``override``, the owner has also left section 2 out, which a retry keeps.
    """
    slug = taken_in(watched, upload, "2026-11-18T08:00:00+01:00")

    def held(book: Book | None) -> Book:
        assert book is not None
        sections = book.sections
        if override:
            sections = tuple(
                replace(each, include=False, include_reason=OWNER_CHOICE) if each.n == 2 else each
                for each in sections
            )
        return replace(
            book,
            state="held",
            held_reason="install pandoc",
            held_on=HeldOn(kind="tool", value="pandoc"),
            sections=sections,
        )

    watched.store.save(slug, held, "held", "held for the test")
    return slug


def test_a_held_book_uploaded_again_is_extracted_again(watched: Watched, tmp_path: Path) -> None:
    shared = english_epub(tmp_path / "the-long-rain.epub").read_bytes()
    slug = held_on_pandoc(watched, tmp_path / "the-long-rain.epub")
    watched.tools.add("pandoc")

    again = watched.paths.inbox / "the-long-rain.epub"
    again.write_bytes(shared)
    watched.look(2)

    assert f"narrate: {slug} retried" in watched.subjects()
    assert watched.store.read(slug).state == "narrated"
    assert (watched.paths.inbox / DONE / "the-long-rain.epub").read_bytes() == shared
    assert len(watched.engines) == 1


def test_a_held_book_is_retried_once_its_tool_appears(watched: Watched, tmp_path: Path) -> None:
    slug = held_on_pandoc(watched, english_epub(tmp_path / "the-long-rain.epub"), override=True)

    watched.watch.retry_held()
    assert watched.store.read(slug).state == "held"  # pandoc is not installed yet

    watched.tools.add("pandoc")
    watched.restart()
    watched.watch.retry_held()

    assert watched.subjects()[0] == f"narrate: {slug} retried"
    book = watched.store.read(slug)
    assert (book.state, book.held_on) == ("extracted", None)
    left_out = [(each.n, each.include, each.include_reason) for each in book.sections]
    assert (2, False, OWNER_CHOICE) in left_out
    watched.look()
    assert watched.store.read(slug).state == "narrated"


def test_the_watch_retries_held_books_when_it_starts(watched: Watched, tmp_path: Path) -> None:
    slug = held_on_pandoc(watched, english_epub(tmp_path / "the-long-rain.epub"))
    watched.tools.add("pandoc")

    def stop_once_retried(text: str) -> None:
        del text
        watched.stop.set()

    watched.meanwhile = stop_once_retried
    lanes = threading.Thread(target=watched.watch.run, args=(watched.stop, 0.01))
    # A watch that never retries never speaks either; this ends it all the same.
    deadline = threading.Timer(10, watched.stop.set)
    deadline.start()
    lanes.start()
    lanes.join(30)
    deadline.cancel()

    assert not lanes.is_alive()
    assert f"narrate: {slug} retried" in watched.subjects()


def test_a_held_book_with_the_owners_changes_is_not_retried(
    watched: Watched, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    slug = held_on_pandoc(watched, english_epub(tmp_path / "the-long-rain.epub"))
    path = watched.store.path(slug)
    path.write_text(
        path.read_text().replace('"held_reason": "install pandoc"', '"held_reason": "mine"')
    )
    edited = path.read_bytes()
    watched.tools.add("pandoc")

    watched.watch.retry_held()
    watched.watch.retry_held()

    assert path.read_bytes() == edited
    hints = [r for r in caplog.records if f"run narrate --apply {slug}" in r.getMessage()]
    assert len(hints) == 1


def test_a_rule_bump_leaves_narrated_books_alone(
    watched: Watched, monkeypatch: pytest.MonkeyPatch
) -> None:
    english_epub(watched.paths.inbox / "the-long-rain.epub")
    watched.look(2)
    path = watched.store.path("the-long-rain")
    assert watched.store.read("the-long-rain").state == "narrated"
    recorded = path.read_bytes()
    subjects = watched.subjects()
    parts = {part: (part.read_bytes(), part.stat().st_mtime_ns) for part in watched.parts()}

    monkeypatch.setattr(speech, "NORMALISER_VERSION", "a-new-normaliser")
    monkeypatch.setattr(speech, "version_with", lambda lexicon: "a-new-normaliser")  # pyright: ignore[reportUnknownLambdaType, reportUnknownArgumentType]
    monkeypatch.setitem(extract_module.EXTRACTOR_VERSIONS, "epub", "a-new-extractor")
    watched.tools.add("pandoc")
    watched.restart()
    watched.watch.retry_held()
    watched.look(3)

    assert path.read_bytes() == recorded
    assert watched.subjects() == subjects
    assert {part: (part.read_bytes(), part.stat().st_mtime_ns) for part in watched.parts()} == parts


def test_the_watch_stops_before_taking_in_on_a_full_disk(watched: Watched) -> None:
    free = {"bytes": 1 * GIGABYTE}
    watched.free_space = FreeSpace(
        (watched.paths.root,), 5 * GIGABYTE, usage=lambda path: SimpleNamespace(free=free["bytes"])
    )
    watched.restart()
    upload = english_epub(watched.paths.inbox / "the-long-rain.epub")
    watched.look()

    with pytest.raises(LowDiskError, match="1.0 GB free, below --min-free 5 GB"):
        watched.look()

    assert upload.exists()
    assert watched.subjects() == ["initial"]


def test_the_disk_filling_mid_book_stops_at_the_next_chunk(watched: Watched) -> None:
    free = {"bytes": 50 * GIGABYTE}
    watched.free_space = FreeSpace(
        (watched.paths.root,), 5 * GIGABYTE, usage=lambda path: SimpleNamespace(free=free["bytes"])
    )
    watched.restart()
    english_epub(watched.paths.inbox / "the-long-rain.epub")
    watched.look()

    def fill(text: str) -> None:
        del text
        free["bytes"] = 0

    watched.meanwhile = fill
    with pytest.raises(LowDiskError, match="below --min-free"):
        watched.look()

    assert watched.parts() == []
    assert len(watched.engines[0].spoken) == 1
    assert watched.store.read("the-long-rain").state == "extracted"


# --- part 1 first, and scans after a restart ---------------------------------


@pytest.mark.parametrize(
    ("waiting", "turn"),
    [
        ([], None),
        ([Waiting("a", "08", begun=False)], Turn("a", first_part_only=False)),
        ([Waiting("a", "08", begun=True)], Turn("a", first_part_only=False)),
        (
            [Waiting("a", "08", begun=True), Waiting("b", "09", begun=False)],
            Turn("b", first_part_only=True),
        ),
        (
            [Waiting("b", "09", begun=False), Waiting("a", "08", begun=False)],
            Turn("a", first_part_only=True),
        ),
        (
            [Waiting("b", "09", begun=True), Waiting("a", "08", begun=True)],
            Turn("a", first_part_only=False),
        ),
    ],
)
def test_the_queue_puts_every_new_books_part_1_first(
    waiting: list[Waiting], turn: Turn | None
) -> None:
    assert next_turn(waiting) == turn


def test_a_restart_scans_again_only_the_folders_with_newer_parts(watched: Watched) -> None:
    english_epub(watched.paths.inbox / "the-long-rain.epub")
    watched.look(2)
    book = watched.store.read("the-long-rain")
    scans = len(watched.server.scan_targets)

    watched.restart()
    watched.narration.catch_up()
    assert len(watched.server.scan_targets) == scans

    last = watched.paths.root / book.parts[-1].file
    later = last.stat().st_mtime + 60
    os.utime(last, (later, later))
    watched.restart()
    watched.narration.catch_up()
    assert watched.server.scan_targets[scans:] == [[folder_of(book)]]


def test_a_scan_owed_when_the_watch_died_is_asked_for_at_restart(watched: Watched) -> None:
    english_epub(watched.paths.inbox / "the-long-rain.epub")
    watched.server.holds_scans = True
    watched.server.scanning = True
    watched.look(2)  # narrated while Navidrome scanned; then the watch dies, never flushing
    assert watched.server.scan_targets == []

    watched.server.scanning = False
    watched.restart()
    lanes = threading.Thread(target=watched.watch.run, args=(watched.stop, 0.01))
    lanes.start()
    try:
        assert wait_for(lambda: bool(watched.server.scan_targets))
    finally:
        watched.stop.set()
        lanes.join(30)

    assert watched.server.scan_targets == [[folder_of(watched.store.read("the-long-rain"))]]


def test_an_unreadable_scan_ledger_scans_every_folder_again(tmp_path: Path) -> None:
    folder = tmp_path / "book"
    folder.mkdir()
    (folder / "001 - One.opus").write_bytes(b"")
    (folder / ".001 - Two.opus").write_bytes(b"")
    path = tmp_path / "scans.json"
    path.write_text("not json")

    assert ScanLedger(path).owed("2:book", folder)
    ScanLedger(path, clock=lambda: 4e9).record(("2:book",))
    assert not ScanLedger(path).owed("2:book", folder)
    assert ScanLedger(path).owed("2:other", folder)


# --- around the scenarios ----------------------------------------------------


def test_a_text_format_with_no_extractor_is_kept_and_held_once(
    watched: Watched, caplog: pytest.LogCaptureFixture
) -> None:
    # Every format the intake accepts has an extractor since #100; one is taken away here.
    unread = {name: make for name, make in EXTRACTORS.items() if name != "md"}
    intake = Intake(watched.store, watched.cache, engine=ENGINE, extractors=unread)
    watch = Watch(Arrivals(watched.paths.inbox), intake, watched.narration, watched.scans)
    upload = watched.paths.inbox / "notes.md"
    upload.write_bytes(b"# A novel")

    for _ in range(4):
        watch.look(watched.stop)

    book = watched.store.read("notes-md")
    assert (book.state, book.held_reason) == ("held", "format not supported yet")
    assert book.held_on == HeldOn(kind="format", value="md")
    assert (watched.paths.sources / book.source.kept_as).read_bytes() == b"# A novel"
    assert not upload.exists()
    assert watched.subjects()[0] == "narrate: notes-md extracted"
    held = [record for record in caplog.records if "held" in record.getMessage()]
    assert len(held) == 1
    assert watched.engines == []


def test_a_stop_finishes_the_chunk_and_leaves_no_part_under_its_final_name(
    watched: Watched,
) -> None:
    english_epub(watched.paths.inbox / "the-long-rain.epub")
    watched.look()

    def stop_after_one(text: str) -> None:
        del text
        watched.stop.set()

    real = watched.engine_for

    def stopping_engine(book: Book) -> Engine:
        engine = real(book)
        assert isinstance(engine, FakeEngine)
        engine.on_speak = stop_after_one
        return engine

    watched.narration._engine_for = stopping_engine  # pyright: ignore[reportPrivateUsage]
    watched.look()

    assert watched.parts() == []
    assert len(watched.engines[0].spoken) == 1
    assert watched.store.read("the-long-rain").state == "extracted"
    assert watched.subjects()[0] == "narrate: the-long-rain extracted"


def test_the_oldest_upload_is_narrated_first(watched: Watched) -> None:
    cache = watched.cache
    zebra = EpubBook(
        chapters=[Chapter("ch1", "<h2>One</h2>" + written("en", "Zebra", 30))],
        toc=[Toc("One", "ch1.xhtml")],
        title="Zebra Crossing",
    ).write(watched.paths.inbox / "zebra.epub")
    later = english_epub(watched.paths.inbox / "the-long-rain.epub")
    for upload, when in (
        (zebra, "2026-11-18T08:00:00+01:00"),
        (later, "2026-11-18T09:00:00+01:00"),
    ):
        intake = Intake(
            watched.store, cache, engine=ENGINE, now=lambda w=when: datetime.fromisoformat(w)
        )
        intake.take(upload)

    assert watched.narration.next() == Turn("zebra-crossing", first_part_only=True)


def test_a_book_another_narration_holds_gives_way_to_a_younger_one(watched: Watched) -> None:
    """#92: a busy book neither spins the watch nor holds back the books behind it."""
    cache = watched.cache
    zebra = EpubBook(
        chapters=[Chapter("ch1", "<h2>One</h2>" + written("en", "Zebra", 30))],
        toc=[Toc("One", "ch1.xhtml")],
        title="Zebra Crossing",
    ).write(watched.paths.inbox / "zebra.epub")
    later = english_epub(watched.paths.inbox / "the-long-rain.epub")
    for upload, when in (
        (zebra, "2026-11-18T08:00:00+01:00"),
        (later, "2026-11-18T09:00:00+01:00"),
    ):
        intake = Intake(
            watched.store, cache, engine=ENGINE, now=lambda w=when: datetime.fromisoformat(w)
        )
        intake.take(upload)
    oldest = watched.store.read("zebra-crossing").id

    with book_lock(watched.paths.root, oldest):
        assert watched.watch.look(watched.stop) is False
        assert watched.narration.next() == Turn("the-long-rain", first_part_only=False)
        assert watched.watch.look(watched.stop) is True
        assert watched.store.read("the-long-rain").state == "narrated"
        assert watched.narration.next() is None

    assert watched.narration.next() == Turn("zebra-crossing", first_part_only=False)
    assert watched.watch.look(watched.stop) is True
    assert watched.store.read("zebra-crossing").state == "narrated"


def test_a_library_navidrome_does_not_list_stops_the_watch_at_start() -> None:
    server = FakeNavidrome(libraries={1: "Music"})
    subsonic = Subsonic(Credentials(URL, OWNER, PASSWORD), server)

    assert audiobook_library(subsonic, {"DEADWAX_AUDIOBOOK_LIBRARY": "Music"}) == "1"
    with pytest.raises(WatchError, match="no library named 'Audiobooks'"):
        audiobook_library(subsonic, {})


def test_an_account_not_given_the_audiobook_library_is_named_at_start() -> None:
    server = FakeNavidrome()
    server.accounts[OWNER].libraries = {1}
    subsonic = Subsonic(Credentials(URL, OWNER, PASSWORD), server)

    with pytest.raises(WatchError, match=f"to {OWNER} .*give {OWNER} access to it"):
        audiobook_library(subsonic, {})


def test_the_cli_refuses_to_start_without_the_audiobook_library(
    checkout: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    server = FakeNavidrome(libraries={1: "Music"})
    monkeypatch.setattr("deadwax.snapshot.transport.UrllibTransport", lambda: server)
    env = tmp_path / "env"
    env.write_text(f"NAVIDROME_URL={URL}\nNAVIDROME_USER={OWNER}\nNAVIDROME_PASSWORD={PASSWORD}\n")
    env.chmod(0o600)
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    (inbox / "book.epub").write_bytes(b"left alone")
    monkeypatch.chdir(checkout)
    monkeypatch.setenv("DEADWAX_AUDIOBOOK_INBOX", str(inbox))
    monkeypatch.setenv("DEADWAX_AUDIOBOOK_ROOT", str(tmp_path / "audiobooks"))

    assert main(["narrate", "--watch", "--env-file", str(env)]) == 1

    assert any("no library named 'Audiobooks'" in r.getMessage() for r in caplog.records)
    assert (inbox / "book.epub").read_bytes() == b"left alone"
    assert server.calls == ["getMusicFolders"]


# --- one bad upload never stops the watch (review of #83) ----------------------


def test_a_name_that_is_not_utf8_is_rejected_and_nothing_is_kept(watched: Watched) -> None:
    for raw in (b"bad\xff.epub", b"x\xff.zip"):
        (watched.paths.inbox / os.fsdecode(raw)).write_bytes(b"bytes of " + raw)

    watched.look(2)

    rejected = watched.paths.inbox / REJECTED
    names = sorted(os.fsencode(path.name) for path in rejected.iterdir())
    assert names == [b"bad\xff.epub", b"bad\xff.epub.txt", b"x\xff.zip", b"x\xff.zip.txt"]
    note = (rejected / os.fsdecode(b"bad\xff.epub.txt")).read_text(encoding="utf-8")
    assert note.startswith("bad\\xff.epub: its name is not UTF-8")
    assert not watched.paths.sources.exists() or list(watched.paths.sources.iterdir()) == []
    assert watched.subjects() == ["initial"]


def test_an_epub_that_cannot_be_read_keeps_no_orphaned_source(watched: Watched) -> None:
    (watched.paths.inbox / "broken.epub").write_bytes(b"not a zip at all")

    watched.look(2)

    assert (watched.paths.inbox / REJECTED / "broken.epub").read_bytes() == b"not a zip at all"
    assert (
        "could not be taken in as .epub"
        in (watched.paths.inbox / REJECTED / "broken.epub.txt").read_text()
    )
    assert list(watched.paths.sources.iterdir()) == []


def test_a_rejected_upload_never_takes_an_existing_books_source(
    watched: Watched, tmp_path: Path
) -> None:
    shared = english_epub(tmp_path / "the-long-rain.epub").read_bytes()
    (watched.paths.inbox / "the-long-rain.epub").write_bytes(shared)
    watched.intake.take(watched.paths.inbox / "the-long-rain.epub")
    manifest = watched.store.path("the-long-rain")
    # A newer build's manifest, which this one refuses to read rather than rewrite.
    manifest.write_text(
        manifest.read_text().replace('"book_schema_version": 1', '"book_schema_version": 99')
    )
    git(watched.checkout, "commit", "-qam", "a newer build")
    kept = sorted(watched.paths.sources.iterdir())
    (watched.paths.inbox / "again.epub").write_bytes(shared)

    watched.look(2)

    assert (watched.paths.inbox / REJECTED / "again.epub").read_bytes() == shared
    assert sorted(watched.paths.sources.iterdir()) == kept
    assert kept[0].read_bytes() == shared


class FailingExtractor:
    def extract(self, source: Path) -> Extraction:
        raise TextCacheError(f"{source.name}: the cache is unwritable")


def test_a_failure_recording_the_book_rejects_the_upload(watched: Watched) -> None:
    upload = english_epub(watched.paths.inbox / "the-long-rain.epub")
    cache = TextCache(watched.checkout / "cache" / "books")
    intake = Intake(watched.store, cache, engine=ENGINE, extractors={"epub": FailingExtractor})

    assert intake.take(upload) is None

    assert (watched.paths.inbox / REJECTED / "the-long-rain.epub").exists()
    assert list(watched.paths.sources.iterdir()) == []
    assert watched.subjects() == ["initial"]


def test_a_file_squatting_on_done_is_moved_into_it(watched: Watched, tmp_path: Path) -> None:
    shared = english_epub(tmp_path / "the-long-rain.epub").read_bytes()
    (watched.paths.inbox / "the-long-rain.epub").write_bytes(shared)
    watched.look(2)
    (watched.paths.inbox / DONE).write_bytes(b"a file, not a folder")
    (watched.paths.inbox / "again.epub").write_bytes(shared)

    watched.look(2)

    done = watched.paths.inbox / DONE
    assert done.is_dir()
    assert (done / "again.epub").read_bytes() == shared
    assert (done / "done").read_bytes() == b"a file, not a folder"
    assert "moved in" in (done / "done.txt").read_text()


def test_an_upload_that_cannot_be_set_aside_is_left_and_said_once(
    watched: Watched, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(intake_module, "MAX_CLASHES", 1)
    rejected = watched.paths.inbox / REJECTED
    rejected.mkdir()
    (rejected / "photos.zip").write_bytes(b"an earlier one")
    upload = watched.paths.inbox / "photos.zip"
    upload.write_bytes(b"another")

    watched.look(4)

    assert upload.read_bytes() == b"another"
    said = [r for r in caplog.records if "left in the inbox" in r.getMessage()]
    assert len(said) == 1


# --- stopping ----------------------------------------------------------------


def test_a_stop_signal_sets_the_stop_and_a_second_stops_at_once() -> None:
    stop = threading.Event()
    before = signal.getsignal(signal.SIGTERM)

    with stopped_by_signals(stop):
        os.kill(os.getpid(), signal.SIGTERM)
        assert stop.is_set()
        with pytest.raises(KeyboardInterrupt):
            os.kill(os.getpid(), signal.SIGTERM)

    assert signal.getsignal(signal.SIGTERM) == before


class Stopped:
    def run(self, stop: threading.Event, interval: float) -> None:
        del interval
        stop.set()


def test_a_scan_owed_when_the_watch_stops_is_still_asked_for() -> None:
    server = FakeNavidrome(holds_scans=True, scanning=True)
    scans = Scans(Subsonic(Credentials(URL, OWNER, PASSWORD), server))
    folder = f"{LIBRARY_ID}:A. Writer/The Long Rain [12345678]"
    scans.want(folder)
    server.scanning = False

    serve(Stopped(), scans, threading.Event(), 1.0)  # type: ignore[arg-type]

    assert server.scan_targets == [[folder]]


def test_the_watch_reads_its_roots_from_the_env_file(
    checkout: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server = FakeNavidrome()
    monkeypatch.setattr("deadwax.snapshot.transport.UrllibTransport", lambda: server)
    inbox = tmp_path / "shared-inbox"
    env = tmp_path / "env"
    env.write_text(
        f"NAVIDROME_URL={URL}\nNAVIDROME_USER={OWNER}\nNAVIDROME_PASSWORD={PASSWORD}\n"
        f"DEADWAX_AUDIOBOOK_INBOX={inbox}\nDEADWAX_AUDIOBOOK_LIBRARY=Music Library\n"
        f"DEADWAX_AUDIOBOOK_ROOT={tmp_path / 'audiobooks'}\n"
    )
    env.chmod(0o600)
    monkeypatch.chdir(checkout)
    monkeypatch.delenv("DEADWAX_AUDIOBOOK_INBOX", raising=False)
    served: list[Watch] = []

    def captured(watch: Watch, *_: object) -> None:
        served.append(watch)

    monkeypatch.setattr(watch_module, "serve", captured)

    assert main(["narrate", "--watch", "--env-file", str(env), "--min-free", "7"]) == 0

    watch = served[0]
    assert watch._intake.inbox == inbox  # pyright: ignore[reportPrivateUsage]
    narration = watch._narration  # pyright: ignore[reportPrivateUsage]
    assert watch._intake._landed == narration.landed  # pyright: ignore[reportPrivateUsage]
    free_space = narration._free_space  # pyright: ignore[reportPrivateUsage]
    assert free_space is not None
    assert free_space._minimum == 7 * GIGABYTE  # pyright: ignore[reportPrivateUsage]
    assert inbox not in free_space._paths  # pyright: ignore[reportPrivateUsage]
    assert len(free_space._paths) == 2  # pyright: ignore[reportPrivateUsage]


@pytest.mark.parametrize("given", ["-1", "nan", "inf"])
def test_a_min_free_that_is_not_a_size_is_refused(
    given: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("DEADWAX_AUDIOBOOK_ROOT", str(tmp_path / "audiobooks"))
    monkeypatch.setenv("DEADWAX_AUDIOBOOK_INBOX", str(tmp_path / "inbox"))

    assert main(["narrate", "--watch", "--min-free", given]) == 1
    assert "--min-free must be" in caplog.text
