"""narrate --book (#66, sliced as #82): a book's text into parts in the audiobook library.

Every test narrates with :mod:`fake_engines`: silence proportional to the
words, and an encoder that writes what it was given instead of running ffmpeg.
One test runs the real ffmpeg, and skips where there is none.
"""

from __future__ import annotations

import shutil
import sys
import types
from dataclasses import replace
from typing import TYPE_CHECKING, Any

import pytest
from conftest import git
from epub_builder import Book as Epub
from epub_builder import Chapter
from fake_engines import FAKE_RATE, FakeEncoder, FakeEngine, encoded, tag_reader

from deadwax.cli import main
from deadwax.narrate import chunking, cover, lifecycle
from deadwax.narrate.audio import FfmpegEncoder
from deadwax.narrate.commits import BookStore
from deadwax.narrate.layout import WRITING_PREFIX
from deadwax.narrate.lifecycle import LifecycleError
from deadwax.narrate.locks import LOCK_DIR
from deadwax.narrate.manifest import Source, Versions
from deadwax.narrate.narrator import (
    BOOK_TAG,
    DURATION_WARNING,
    PART_HASH_TAG,
    BookNarrator,
    NarrationError,
)
from deadwax.narrate.parts import WORDS_PER_MINUTE, Piece
from deadwax.narrate.paths import BookPaths
from deadwax.narrate.protocols import EngineError, ExtractedSection, Extraction
from deadwax.narrate.textcache import Heading, Paragraph, SceneBreak, TextCache
from deadwax.sync.repository import Repository

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence
    from pathlib import Path

    from deadwax.narrate.manifest import Book
    from deadwax.narrate.protocols import Engine
    from deadwax.narrate.textcache import Block

BOOK_ID = "7a" * 32
ENGINE = "1.12.40"
#: A paragraph Kokoro speaks in about a minute: 227 words in 23 sentences.
MINUTE = " ".join(f"Word{n} said quietly here and there today, again." for n in range(23))


def section(
    n: int, minutes: int, language: str, blocks: tuple[Block, ...] | None = None
) -> ExtractedSection:
    blocks = blocks or (
        Heading(f"Chapter {n}"),
        *(Paragraph(f"Marker{n}x. {MINUTE}") for _ in range(minutes)),
    )
    return ExtractedSection(
        title=f"Chapter {n}",
        blocks=blocks,
        language=language,
        include=True,
        include_reason="default",
    )


class Extractor:
    def __init__(
        self,
        minutes: list[int],
        language: str,
        languages: dict[int, str],
        title: str | None,
        blocks: Mapping[int, tuple[Block, ...]],
    ) -> None:
        self.minutes = minutes
        self.language = language
        self.languages = languages
        self.title = title
        self.blocks = blocks

    def extract(self, source: Path) -> Extraction:
        del source
        return Extraction(
            title=self.title,
            author="A. Writer",
            language=self.language,
            versions=Versions(extractor="fake-1", normaliser="fake-1", engine=None),
            sections=tuple(
                section(n, length, self.languages.get(n, self.language), self.blocks.get(n))
                for n, length in enumerate(self.minutes, 1)
            ),
        )


class Library:
    """One checkout's books, an audiobook library, and the fakes that narrate into it."""

    def __init__(self, checkout: Path, tmp_path: Path) -> None:
        self.checkout = checkout
        self.paths = BookPaths(
            root=tmp_path / "audiobooks",
            inbox=tmp_path / "inbox",
            sources=tmp_path / "sources",
        )
        for directory in (self.paths.root, self.paths.inbox, self.paths.sources):
            directory.mkdir()
        self.store = BookStore(checkout / "manifests" / "books", self.paths, Repository(checkout))
        self.cache = TextCache(checkout / "cache" / "books")
        self.encoder = FakeEncoder()
        self.engines: list[FakeEngine] = []
        self.cleared: Callable[[Path], object] | None = None

    def extract(
        self,
        minutes: list[int],
        *,
        language: str = "en",
        languages: dict[int, str] | None = None,
        title: str | None = "The Quiet Book",
        blocks: Mapping[int, tuple[Block, ...]] | None = None,
        book_id: str = BOOK_ID,
        upload: bytes = b"the uploaded bytes",
        name: str = "quiet.epub",
    ) -> str:
        kept = self.paths.sources / f"{book_id}.epub"
        kept.write_bytes(upload)
        source = Source(name=name, format="epub", bytes=len(upload), kept_as=kept.name)
        return lifecycle.extract(
            self.store,
            self.cache,
            Extractor(minutes, language, languages or {}, title, blocks or {}),
            book_id=book_id,
            received_at="2026-11-18T21:00:00+01:00",
            source=source,
            engine=None,
            environ={},
        )

    def engine_for(self, **overrides: Any) -> Callable[[Book], Engine]:
        def load(book: Book) -> Engine:
            assert book.voice is not None
            fields: dict[str, Any] = {
                "name": book.voice.engine,
                "language": book.language,
                "voice": book.voice.voice,
            }
            engine = FakeEngine(**{**fields, **overrides})
            self.engines.append(engine)
            return engine

        return load

    def narrate(self, slug: str, **overrides: Any) -> str | None:
        narrator = BookNarrator(
            self.paths.root,
            self.engine_for(**overrides),
            self.encoder,
            cleared=self.cleared,
            book_of=tag_reader(BOOK_TAG),
            cover_of=lambda book: cover.of_book(book, self.paths),
        )
        return lifecycle.narrate(self.store, self.cache, narrator, slug, engine=ENGINE)

    def files(self) -> list[Path]:
        """Every file in the library but the per-book locks (#92), which hold no audio."""
        locks = self.paths.root / LOCK_DIR
        found = self.paths.root.rglob("*")
        return sorted(path for path in found if path.is_file() and locks not in path.parents)


@pytest.fixture
def library(checkout: Path, tmp_path: Path) -> Library:
    return Library(checkout, tmp_path)


# --- the scenarios -----------------------------------------------------------


def test_a_book_is_narrated_into_parts_and_committed_once(library: Library) -> None:
    slug = library.extract([2, 2, 30])

    commit = library.narrate(slug)

    assert commit is not None
    book = library.store.read(slug)
    assert book.state == "narrated"
    assert [part.n for part in book.parts] == [1, 2]
    assert book.parts[1].span.first == book.parts[0].span.last
    folder = library.paths.root / "A. Writer" / f"The Quiet Book [{BOOK_ID[:8]}]"
    assert [path.name for path in library.files()] == [
        "001 - Chapter 1.opus",
        "002 - Chapter 3 (part 2).opus",
    ]
    for part in book.parts:
        path = library.paths.root / part.file
        assert path.parent == folder.resolve()
        written = encoded(path)
        assert written["bitrate_kbps"] == 64
        assert written["tags"][BOOK_TAG] == BOOK_ID
        assert written["tags"][PART_HASH_TAG] == part.hash
        assert written["tags"]["genre"] == "Audiobook"
        assert part.seconds == pytest.approx(written["samples"] / written["rate"])
    assert 4 * 60 < book.parts[0].seconds < 7 * 60
    subjects = git(library.checkout, "log", "--format=%s").splitlines()
    assert subjects[:2] == [f"narrate: {slug} narrated", f"narrate: {slug} extracted"]
    assert git(library.checkout, "status", "--porcelain", "--", "manifests") == ""


def test_one_voice_per_book(library: Library) -> None:
    slug = library.extract([2, 3, 4], language="de", languages={2: "en"})

    library.narrate(slug)

    assert len(library.engines) == 1
    engine = library.engines[0]
    assert (engine.name, engine.voice) == ("supertonic", "0")
    assert any("Marker2x." in text for text in engine.spoken)
    assert any("Marker1x." in text for text in engine.spoken)


def test_the_recorded_voice_wins_over_the_loaded_one(library: Library) -> None:
    slug = library.extract([2])

    with pytest.raises(NarrationError, match="recorded voice"):
        library.narrate(slug, voice="af_heart")
    assert library.files() == []


def test_a_half_written_file_is_never_served(library: Library) -> None:
    slug = library.extract([2, 2, 30])
    seen: list[list[str]] = []

    def look(_text: str) -> None:
        seen.append([path.name for path in library.files()])

    library.narrate(slug, on_speak=look)

    finals = {"001 - Chapter 1.opus", "002 - Chapter 3 (part 2).opus"}
    during = [name for names in seen for name in names]
    assert f"{WRITING_PREFIX}001 - Chapter 1.opus" in during
    in_progress = [names for names in seen if any(n.startswith(WRITING_PREFIX) for n in names)]
    for names in in_progress:
        unfinished = [n for n in names if n not in finals]
        assert all(n.startswith(WRITING_PREFIX) for n in unfinished)
    assert {path.name for path in library.files()} == finals


def test_a_chunk_with_no_audio_fails_the_part_and_writes_no_manifest(library: Library) -> None:
    slug = library.extract([2, 2, 30])
    before = library.store.path(slug).read_bytes()

    with pytest.raises(NarrationError, match="said nothing"):
        library.narrate(slug, silent_on="Marker3x.")

    names = [path.name for path in library.files()]
    assert names == [f"{WRITING_PREFIX}001 - Chapter 1.opus"]
    assert library.store.path(slug).read_bytes() == before
    assert git(library.checkout, "status", "--porcelain", "--", "manifests") == ""


def test_a_title_that_tries_to_escape_stays_inside_the_library(
    library: Library, tmp_path: Path
) -> None:
    slug = library.extract([2], title="../../musiclibrary/x")

    library.narrate(slug)

    root = library.paths.root.resolve()
    assert all(path.resolve().is_relative_to(root) for path in library.files())
    assert not (tmp_path / "musiclibrary").exists()


def test_an_unsure_book_is_refused(library: Library) -> None:
    slug = library.extract([2], language="und")

    with pytest.raises(LifecycleError, match="held"):
        library.narrate(slug)
    assert library.files() == []


def test_narrate_book_reports_a_missing_engine_as_a_failure(
    library: Library, monkeypatch: pytest.MonkeyPatch
) -> None:
    slug = library.extract([2])
    monkeypatch.chdir(library.checkout)
    monkeypatch.setenv("DEADWAX_AUDIOBOOK_ROOT", str(library.paths.root))
    monkeypatch.setenv("DEADWAX_AUDIOBOOK_INBOX", str(library.paths.inbox))
    monkeypatch.setenv("DEADWAX_AUDIOBOOK_SOURCES", str(library.paths.sources))
    monkeypatch.setitem(sys.modules, "deadwax.narrate.engines", None)

    assert main(["narrate", "--book", slug]) == 1
    assert library.files() == []


def test_the_engine_is_loaded_in_the_manifests_voice_not_the_configured_one(
    library: Library, monkeypatch: pytest.MonkeyPatch
) -> None:
    slug = library.extract([2])
    monkeypatch.chdir(library.checkout)
    monkeypatch.setenv("DEADWAX_AUDIOBOOK_ROOT", str(library.paths.root))
    monkeypatch.setenv("DEADWAX_AUDIOBOOK_INBOX", str(library.paths.inbox))
    monkeypatch.setenv("DEADWAX_AUDIOBOOK_SOURCES", str(library.paths.sources))
    monkeypatch.setenv("NARRATE_VOICE_EN", "af_heart")
    asked: list[dict[str, str]] = []

    def load(language: str, cache_dir: Path, *, environ: dict[str, str]) -> FakeEngine:
        del cache_dir
        asked.append(environ)
        return FakeEngine(language=language, voice=environ["NARRATE_VOICE_EN"])

    engines = types.ModuleType("deadwax.narrate.engines")
    engines.load = load  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "deadwax.narrate.engines", engines)
    monkeypatch.setattr("deadwax.narrate.audio.FfmpegEncoder", FakeEncoder)

    assert main(["narrate", "--book", slug]) == 0
    assert asked[0]["NARRATE_VOICE_EN"] == "af_bella"
    assert library.store.read(slug).state == "narrated"


# --- sentences, pauses and length (#90) ---------------------------------------

#: 900 characters, one sentence, no full stop until the end.
LONG_SENTENCE = ", ".join(f"and then the {n}th walker crossed the bridge" for n in range(21)) + "."


def silent_runs(audio: Sequence[float]) -> list[int]:
    """The length of each run of silence between two stretches of sound, in order."""
    runs: list[int] = []
    current = 0
    heard = False
    for value in audio:
        if value == 0.0:
            current += 1
            continue
        if heard and current:
            runs.append(current)
        heard, current = True, 0
    return runs


def test_a_long_sentence_is_never_cut(library: Library) -> None:
    assert len(LONG_SENTENCE) >= 900
    blocks = (Heading("Chapter 1"), Paragraph(LONG_SENTENCE))
    slug = library.extract([1], blocks={1: blocks})

    library.narrate(slug)

    spoken = library.engines[0].spoken
    assert " ".join(spoken[1:]).split() == LONG_SENTENCE.split()
    assert all(text.endswith((",", ".")) for text in spoken[1:])
    assert len(spoken) > 2
    audio = library.encoder.streams[0].audio
    speech = sum(1 for value in audio if value) / FAKE_RATE
    words = 2 + len(LONG_SENTENCE.split())
    assert 0.7 <= speech / (words / WORDS_PER_MINUTE["kokoro"] * 60) <= 1.3
    assert library.store.read(slug).sections[0].warnings == ()


def test_pauses_follow_structure_in_the_audio(library: Library) -> None:
    blocks = (
        Heading("Chapter 1"),
        Paragraph("The first paragraph is spoken here."),
        Paragraph("The second paragraph follows it closely."),
        SceneBreak(),
        Paragraph("After the break the story goes on."),
    )
    slug = library.extract([1], blocks={1: blocks})

    library.narrate(slug)

    after_heading, between, at_break = silent_runs(library.encoder.streams[0].audio)
    assert after_heading >= chunking.HEADING_PAUSE * FAKE_RATE
    assert between >= chunking.PARAGRAPH_PAUSE * FAKE_RATE
    assert at_break >= chunking.SCENE_BREAK_PAUSE * FAKE_RATE


def test_an_empty_chunk_is_asked_for_once_more(library: Library) -> None:
    slug = library.extract([1])
    asked: list[str] = []

    def once(text: str) -> None:
        asked.append(text)
        if "Marker1x." in text and asked.count(text) == 2:
            library.engines[0].silent_on = None

    library.narrate(slug, silent_on="Marker1x.", on_speak=once)

    assert library.store.read(slug).state == "narrated"
    assert sum("Marker1x." in text for text in asked) == 2


#: Section 2 of a two-section book, in words no other section speaks.
ODD_SECTION = {2: (Heading("Chapter 2"), Paragraph(MINUTE.replace("Word", "Odd")))}


def test_a_section_too_long_for_its_words_is_narrated_once_more(library: Library) -> None:
    slug = library.extract([1, 1], blocks=ODD_SECTION)
    readings: list[str] = []

    def recover(text: str) -> None:
        if text.startswith("Odd0 "):
            readings.append(text)
            if len(readings) == 2:
                library.engines[0].stretch.clear()

    library.narrate(slug, stretch={"Odd": 2.0}, on_speak=recover)

    assert len(readings) == 2
    assert all(section.warnings == () for section in library.store.read(slug).sections)


def test_a_section_still_off_after_a_second_reading_is_kept_with_a_warning(
    library: Library,
) -> None:
    slug = library.extract([1, 1], blocks=ODD_SECTION)

    library.narrate(slug, stretch={"Odd": 0.4})

    book = library.store.read(slug)
    assert book.state == "narrated"
    assert book.sections[0].warnings == ()
    assert book.sections[1].warnings == (DURATION_WARNING,)
    assert sum(text.startswith("Odd0 ") for text in library.engines[0].spoken) == 2
    assert [path.name for path in library.files()] == ["001 - Chapter 1.opus"]


def test_narration_failing_in_part_4_keeps_parts_1_to_3(library: Library, tmp_path: Path) -> None:
    music = tmp_path / "MusicLibrary" / "Artist" / "song.opus"
    music.parent.mkdir(parents=True)
    music.write_bytes(b"a song")
    playlist = library.checkout / "manifests" / "road trip.json"
    playlist.write_text('{"schema_version": 4}\n', encoding="utf-8")
    slug = library.extract([1, 12, 12, 12, 12, 12])
    before = {path: path.read_bytes() for path in (music, playlist, library.store.path(slug))}
    streams = library.encoder.streams

    def fail(_text: str) -> None:
        # Part 3 finished, so this is part 4: a section is spoken before its part's file opens.
        if len(streams) == 3 and streams[2].closed:
            raise EngineError("the card fell over")

    with pytest.raises(EngineError):
        library.narrate(slug, on_speak=fail)

    names = [path.name for path in library.files()]
    finals = [name[:3] for name in names if not name.startswith(WRITING_PREFIX)]
    assert finals == ["001", "002", "003"]
    assert not any(name.startswith("004") for name in names)
    assert {path: path.read_bytes() for path in before} == before
    assert git(library.checkout, "status", "--porcelain", "--", "manifests/books") == ""


# --- chunks and pauses -------------------------------------------------------


def test_whole_sentences_are_packed_up_to_the_engines_limit() -> None:
    sentence = "This sentence has exactly forty characters."
    text = " ".join([sentence] * 20)

    packed = chunking.pack(chunking.sentences(text), chunking.CHUNK_CHARACTERS["kokoro"])

    assert " ".join(packed) == text
    assert all(len(chunk) <= chunking.CHUNK_CHARACTERS["kokoro"] for chunk in packed)
    assert all(chunk.endswith(".") for chunk in packed)


def test_packing_never_splits_a_sentence() -> None:
    long = ", ".join(["a clause without an end"] * 40) + "."

    assert chunking.pack(chunking.sentences(long), 250) == [long]


def test_pauses_follow_structure() -> None:
    texts = {
        1: (Heading("One"), Paragraph("First. Second."), SceneBreak(), Paragraph("Third.")),
        2: (Paragraph("Fourth."),),
    }
    pieces = [Piece(1, 0, 4, 0.0), Piece(2, 0, 1, 0.0)]

    spoken = [(chunk.text, chunk.pause) for chunk in chunking.chunks(pieces, texts, "kokoro")]

    assert spoken == [
        ("One", 0.0),
        ("First. Second.", chunking.HEADING_PAUSE),
        ("Third.", chunking.SCENE_BREAK_PAUSE),
        ("Fourth.", chunking.SECTION_PAUSE),
    ]


# --- the real encoder ---------------------------------------------------------


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="needs ffmpeg")
def test_a_part_is_tagged_opus_at_64_kbps_mono(library: Library) -> None:
    from mutagen.oggopus import OggOpus

    slug = library.extract([1])
    library.encoder = FfmpegEncoder()  # type: ignore[assignment]

    library.narrate(slug, rate=24000)

    book = library.store.read(slug)
    audio = OggOpus(library.paths.root / book.parts[0].file)
    assert audio.info.channels == 1  # pyright: ignore[reportUnknownMemberType, reportAttributeAccessIssue]
    assert audio["deadwax_book"] == [BOOK_ID]
    assert audio["deadwax_part_hash"] == [book.parts[0].hash]
    assert audio["albumartist"] == ["A. Writer"]
    assert audio["tracknumber"] == ["1/1"]
    assert not [p for p in library.files() if p.name.startswith(WRITING_PREFIX)]


#: Not a real image: mutagen carries the bytes without decoding them.
PNG = b"\x89PNG\r\n\x1a\n a front cover"


def epub_with(tmp_path: Path, *, items: list[str], meta: Sequence[str] = ()) -> bytes:
    path = Epub(
        [Chapter("ch1", "<p>Words.</p>")],
        extra_items=items,
        extra_meta=list(meta),
        extra_members={"OEBPS/images/front.png": PNG, "OEBPS/images/front.svg": b"<svg/>"},
    ).write(tmp_path / "upload.epub")
    return path.read_bytes()


def recorder(embedded: list[Path]) -> Callable[[Path, cover.Cover], None]:
    """An ``embed`` that only records the file it was asked to write into."""

    def record(path: Path, art: cover.Cover) -> None:
        del art
        embedded.append(path)

    return record


EPUB3_COVER = (
    '<item id="art" href="images/front.png" media-type="image/png" properties="cover-image"/>'
)


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="needs ffmpeg")
def test_an_epubs_cover_is_embedded_in_every_part_as_its_front_cover(
    library: Library, tmp_path: Path
) -> None:
    import base64

    from mutagen.flac import Picture
    from mutagen.oggopus import OggOpus

    slug = library.extract([2, 2, 30], upload=epub_with(tmp_path, items=[EPUB3_COVER]))
    library.encoder = FfmpegEncoder()  # type: ignore[assignment]

    library.narrate(slug, rate=24000)

    book = library.store.read(slug)
    assert len(book.parts) == 2
    for part in book.parts:
        audio = OggOpus(library.paths.root / part.file)
        blocks: list[str] = audio[cover.PICTURE_FIELD]  # pyright: ignore[reportAssignmentType]
        assert len(blocks) == 1
        picture: Any = Picture(base64.b64decode(blocks[0]))
        assert (picture.type, picture.mime, picture.data) == (3, "image/png", PNG)
        assert audio["deadwax_part_hash"] == [part.hash]


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="needs ffmpeg")
def test_a_book_without_a_cover_narrates_as_before(
    library: Library, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mutagen.oggopus import OggOpus

    slug = library.extract([1], upload=epub_with(tmp_path, items=[]))
    library.encoder = FfmpegEncoder()  # type: ignore[assignment]
    embedded: list[Path] = []
    narrator = BookNarrator(
        library.paths.root,
        library.engine_for(rate=24000),
        library.encoder,
        cover_of=lambda book: cover.of_book(book, library.paths),
    )
    monkeypatch.setattr("deadwax.narrate.narrator.embed", recorder(embedded))

    lifecycle.narrate(library.store, library.cache, narrator, slug, engine=ENGINE)

    book = library.store.read(slug)
    assert embedded == []
    assert cover.PICTURE_FIELD not in OggOpus(library.paths.root / book.parts[0].file)


def test_a_part_kept_as_it_stands_is_not_opened_for_its_cover(
    library: Library, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    slug = library.extract([1], upload=epub_with(tmp_path, items=[EPUB3_COVER]))
    embedded: list[Path] = []
    narrator = BookNarrator(
        library.paths.root,
        library.engine_for(),
        library.encoder,
        book_of=tag_reader(BOOK_TAG),
        hash_of=tag_reader(PART_HASH_TAG),
        cover_of=lambda book: cover.of_book(book, library.paths),
    )
    monkeypatch.setattr("deadwax.narrate.narrator.embed", recorder(embedded))

    lifecycle.narrate(library.store, library.cache, narrator, slug, engine=ENGINE)
    lifecycle.narrate(library.store, library.cache, narrator, slug, engine=ENGINE)

    assert len(embedded) == 1
    assert embedded[0].name.startswith(WRITING_PREFIX)


def test_a_cover_that_cannot_be_embedded_leaves_the_part_without_one(library: Library) -> None:
    slug = library.extract([1])
    narrator = BookNarrator(
        library.paths.root,
        library.engine_for(),
        library.encoder,
        cover_of=lambda book: cover.Cover(PNG, "image/png"),
    )

    lifecycle.narrate(library.store, library.cache, narrator, slug, engine=ENGINE)

    assert library.store.read(slug).state == "narrated"


def test_an_epub2_cover_is_found_through_its_meta(tmp_path: Path) -> None:
    item = '<item id="front" href="images/front.png" media-type="image/png"/>'
    upload = tmp_path / "book.epub"
    upload.write_bytes(
        epub_with(tmp_path, items=[item], meta=['<meta name="cover" content="front"/>'])
    )

    assert cover.epub_cover(upload) == cover.Cover(PNG, "image/png")


@pytest.mark.parametrize(
    "item",
    [
        '<item id="art" href="images/front.svg" media-type="image/svg+xml" '
        'properties="cover-image"/>',
        '<item id="art" href="images/missing.png" media-type="image/png" '
        'properties="cover-image"/>',
    ],
)
def test_a_cover_that_is_no_png_or_jpeg_on_hand_is_no_cover(tmp_path: Path, item: str) -> None:
    upload = tmp_path / "book.epub"
    upload.write_bytes(epub_with(tmp_path, items=[item]))

    assert cover.epub_cover(upload) is None


def test_a_kept_epub_that_is_no_zip_gives_no_cover(library: Library) -> None:
    slug = library.extract([1])

    assert cover.of_book(library.store.read(slug), library.paths) is None


def test_a_source_that_is_no_epub_is_never_opened_for_a_cover(library: Library) -> None:
    book = library.store.read(library.extract([1]))
    pdf = replace(book, source=replace(book.source, format="pdf", kept_as="../../outside"))

    assert cover.of_book(pdf, library.paths) is None


def corrupt_cover(tmp_path: Path) -> bytes:
    """An EPUB whose cover member is deflated and its compressed bytes garbled."""
    import zipfile

    built = tmp_path / "corrupt.epub"
    built.write_bytes(epub_with(tmp_path, items=[EPUB3_COVER]))
    fixed = tmp_path / "corrupt-fixed.epub"
    image = bytes(range(256)) * 64
    with zipfile.ZipFile(built) as source, zipfile.ZipFile(fixed, "w") as target:
        for info in source.infolist():
            if info.filename == "OEBPS/images/front.png":
                target.writestr(info.filename, image, zipfile.ZIP_DEFLATED)
            else:
                target.writestr(info, source.read(info))
    data = bytearray(fixed.read_bytes())
    start = data.index(b"OEBPS/images/front.png") + len("OEBPS/images/front.png")
    data[start : start + 40] = b"\xff" * 40
    return bytes(data)


def test_a_corrupt_cover_still_narrates_the_book_without_one(
    library: Library, tmp_path: Path
) -> None:
    slug = library.extract([1], upload=corrupt_cover(tmp_path))

    assert cover.of_book(library.store.read(slug), library.paths) is None
    library.narrate(slug)

    assert library.store.read(slug).state == "narrated"
    assert not [p for p in library.files() if p.name.startswith(WRITING_PREFIX)]


def test_narrate_book_embeds_the_epubs_cover(
    library: Library, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    slug = library.extract([1], upload=epub_with(tmp_path, items=[EPUB3_COVER]))
    monkeypatch.chdir(library.checkout)
    monkeypatch.setenv("DEADWAX_AUDIOBOOK_ROOT", str(library.paths.root))
    monkeypatch.setenv("DEADWAX_AUDIOBOOK_INBOX", str(library.paths.inbox))
    monkeypatch.setenv("DEADWAX_AUDIOBOOK_SOURCES", str(library.paths.sources))
    engines = types.ModuleType("deadwax.narrate.engines")
    engines.load = lambda language, cache_dir, *, environ: FakeEngine(language=language)  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "deadwax.narrate.engines", engines)
    monkeypatch.setattr("deadwax.narrate.audio.FfmpegEncoder", FakeEncoder)
    embedded: list[tuple[Path, cover.Cover]] = []
    monkeypatch.setattr("deadwax.narrate.narrator.embed", lambda *call: embedded.append(call))  # pyright: ignore[reportUnknownLambdaType, reportUnknownArgumentType]

    assert main(["narrate", "--book", slug]) == 0
    assert [art for _, art in embedded] == [cover.Cover(PNG, "image/png")]


def test_versions_are_unchanged_by_narration(library: Library) -> None:
    slug = library.extract([2])
    before = library.store.read(slug)

    library.narrate(slug)

    after = library.store.read(slug)
    assert replace(after, parts=(), state=before.state) == replace(
        before, versions=replace(before.versions, engine=ENGINE)
    )
