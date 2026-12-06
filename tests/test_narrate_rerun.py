"""narrate --book run again (#66, sliced as #92): only what changed, and resume after a crash.

Narrated with :mod:`fake_engines`, as the rest of narrate's tests are: a tone as
long as the words and an encoder that writes JSON in place of ffmpeg's Opus,
with readers for the tags and the length it wrote.
"""

from __future__ import annotations

import json
import os
import shutil
from typing import TYPE_CHECKING, Any

import pytest
from conftest import git
from fake_engines import FakeEncoder, encoded, seconds_reader, tag_reader
from test_narrate_narrator import BOOK_ID, ENGINE, PNG, Library

from deadwax.cli import main
from deadwax.narrate import lifecycle, listing, textcache
from deadwax.narrate.audio import FfmpegEncoder
from deadwax.narrate.cover import PICTURE_FIELD, Cover
from deadwax.narrate.layout import LayoutError, writing_path
from deadwax.narrate.locks import LOCK_DIR, BookBusyError, book_lock
from deadwax.narrate.narrator import BOOK_TAG, PART_HASH_TAG, BookNarrator
from deadwax.narrate.protocols import EngineError

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from deadwax.narrate.manifest import Book, Part

#: Two short sections then one per part: the section-7 edit lands in a part of its own.
SECTIONS = [2, 2, 12, 12, 12, 12, 12, 12, 12]
#: From section 4 on, each section is a part of its own, so leaving one out drops a part.
ALONE = [2, 2, *[25] * 6]
#: As :data:`ALONE`, but no two of its parts run the same length.
DISTINCT = [2, 2, 25, 26, 27, 28, 29, 30]


class Rerun(Library):
    """A library whose narrator reads its fake parts' tags and lengths back."""

    def narrate(self, slug: str, **overrides: Any) -> str | None:
        narrator = BookNarrator(
            self.paths.root,
            self.engine_for(**overrides),
            self.encoder,
            book_of=tag_reader(BOOK_TAG),
            hash_of=tag_reader(PART_HASH_TAG),
            seconds_of=seconds_reader(),
        )
        return lifecycle.narrate(self.store, self.cache, narrator, slug, engine=ENGINE)

    def snapshot(self) -> dict[Path, tuple[bytes, int]]:
        return {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in self.files()}

    def edit(self, slug: str, n: int, change: str, *, environ: dict[str, str]) -> None:
        """The owner's edit of section ``n``'s first paragraph, applied as ``--apply`` does."""
        blocks = list(self.cache.read(BOOK_ID, n))
        first = next(i for i, b in enumerate(blocks) if isinstance(b, textcache.Paragraph))
        blocks[first] = textcache.Paragraph(change)
        edited = self.cache.edited_path(BOOK_ID, n)
        edited.parent.mkdir(parents=True, exist_ok=True)
        edited.write_text(textcache.render(blocks), encoding="utf-8")
        assert lifecycle.apply(self.store, self.cache, slug, engine=ENGINE, environ=environ)


@pytest.fixture
def library(checkout: Path, tmp_path: Path) -> Rerun:
    return Rerun(checkout, tmp_path)


def holding(book: Book, n: int) -> Part:
    return next(p for p in book.parts if p.span.first.section <= n <= p.span.last.section)


def reworded(library: Rerun, n: int) -> str:
    """Section ``n``'s first paragraph with one word changed, so it runs as long as before."""
    paragraph = next(
        b for b in library.cache.read(BOOK_ID, n) if isinstance(b, textcache.Paragraph)
    )
    return paragraph.text.replace("quietly", "softly", 1)


def test_nothing_changed_generates_no_audio_and_touches_no_file(library: Rerun) -> None:
    slug = library.extract(SECTIONS)
    library.narrate(slug)
    before = library.snapshot()
    manifest = library.store.path(slug)
    recorded = (manifest.read_bytes(), manifest.stat().st_mtime_ns)
    head = git(library.checkout, "rev-parse", "HEAD")
    library.engines.clear()
    library.encoder.streams.clear()

    commit = library.narrate(slug)

    assert commit is None
    assert library.engines == []
    assert library.encoder.streams == []
    assert library.snapshot() == before
    assert (manifest.read_bytes(), manifest.stat().st_mtime_ns) == recorded
    assert git(library.checkout, "rev-parse", "HEAD") == head


def test_a_voice_change_does_not_reach_an_old_book(library: Rerun) -> None:
    slug = library.extract(SECTIONS)
    library.narrate(slug)
    old = library.store.read(slug)
    seventh = holding(old, 7)
    before = library.snapshot()
    library.engines.clear()
    library.encoder.streams.clear()

    library.edit(slug, 7, reworded(library, 7), environ={"NARRATE_VOICE_EN": "af_heart"})
    library.narrate(slug)

    book = library.store.read(slug)
    assert book.voice == old.voice
    assert [engine.voice for engine in library.engines] == ["af_bella"]
    assert len(library.encoder.streams) == 1
    redone = library.paths.root / holding(book, 7).file
    assert library.encoder.streams[0].target.name.endswith(redone.name)
    assert holding(book, 7).hash != seventh.hash
    after = library.snapshot()
    assert set(after) == set(before)
    assert [path for path in before if after[path] != before[path]] == [redone]
    assert [p.hash for p in book.parts if p.n != seventh.n] == [
        p.hash for p in old.parts if p.n != seventh.n
    ]
    assert book.state == "narrated"


def test_the_owner_edits_section_7(library: Rerun) -> None:
    slug = library.extract(SECTIONS)
    library.narrate(slug)
    old = library.store.read(slug)
    seventh = holding(old, 7)
    earlier = {library.paths.root / p.file for p in old.parts if p.n < seventh.n}
    before = library.snapshot()
    library.encoder.streams.clear()

    library.edit(slug, 7, "The owner's much shorter paragraph.", environ={})
    library.narrate(slug)

    book = library.store.read(slug)
    assert holding(book, 7).hash != seventh.hash
    redone = {stream.target.name.removeprefix(".") for stream in library.encoder.streams}
    assert (library.paths.root / holding(book, 7).file).name in redone
    after = library.snapshot()
    assert earlier
    assert {path: after[path] for path in earlier} == {path: before[path] for path in earlier}
    assert all(int(name[:3]) >= seventh.n for name in redone)


def test_crash_and_resume(library: Rerun) -> None:
    slug = library.extract([2, 2, *[25] * 11])
    manifest = library.store.path(slug)
    unnarrated = manifest.read_bytes()
    streams = library.encoder.streams

    def crash(_text: str) -> None:
        if len(streams) == 5 and streams[4].closed:
            raise EngineError("the card fell over during part 6")

    with pytest.raises(EngineError):
        library.narrate(slug, on_speak=crash)

    assert manifest.read_bytes() == unnarrated
    assert git(library.checkout, "status", "--porcelain", "--", "manifests") == ""
    finished = {path: path.read_bytes() for path in library.files() if path.name[0] != "."}
    assert sorted(path.name[:3] for path in finished) == ["001", "002", "003", "004", "005"]
    streams.clear()
    library.engines.clear()

    library.narrate(slug)

    book = library.store.read(slug)
    assert len(book.parts) == 12
    assert [stream.target.name[1:4] for stream in streams] == [f"{n:03d}" for n in range(6, 13)]
    assert {path: path.read_bytes() for path in finished} == finished
    for part in book.parts[:5]:
        written = encoded(library.paths.root / part.file)
        assert part.seconds == pytest.approx(written["samples"] / written["rate"])
        assert written["tags"][PART_HASH_TAG] == part.hash
    assert not any(path.name.startswith(".") for path in library.files())


def test_a_part_whose_file_is_missing_is_narrated_again(library: Rerun) -> None:
    slug = library.extract(SECTIONS)
    library.narrate(slug)
    third = library.paths.root / library.store.read(slug).parts[2].file
    third.unlink()
    library.encoder.streams.clear()

    assert library.narrate(slug) is None

    assert [stream.target.name[1:] for stream in library.encoder.streams] == [third.name]
    assert third.is_file()


def test_a_part_tagged_with_another_hash_is_narrated_again(library: Rerun) -> None:
    slug = library.extract(SECTIONS)
    library.narrate(slug)
    second = library.paths.root / library.store.read(slug).parts[1].file
    written = encoded(second)
    written["tags"][PART_HASH_TAG] = "0" * 64
    FakeEncoder().open(second, rate=1, bitrate_kbps=64, tags=written["tags"]).close()
    library.encoder.streams.clear()

    library.narrate(slug)

    assert [stream.target.name[1:] for stream in library.encoder.streams] == [second.name]


def test_two_narrations_of_one_book_never_run_at_once(library: Rerun) -> None:
    slug = library.extract([2])

    with book_lock(library.paths.root, BOOK_ID), pytest.raises(BookBusyError):
        library.narrate(slug)

    assert library.files() == []
    assert library.engines == []
    library.narrate(slug)
    assert library.store.read(slug).state == "narrated"


def test_one_books_lock_does_not_hold_another(library: Rerun) -> None:
    slug = library.extract([2])

    with book_lock(library.paths.root, "ab" * 32):
        library.narrate(slug)

    assert library.store.read(slug).state == "narrated"
    locks = sorted(os.listdir(library.paths.root / ".locks"))
    assert locks == sorted([f"{'ab' * 32}.lock", f"{BOOK_ID}.lock"])


def test_narrate_book_reports_a_busy_book_as_a_failure(
    library: Rerun, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    slug = library.extract([2])
    monkeypatch.chdir(library.checkout)
    monkeypatch.setenv("DEADWAX_AUDIOBOOK_ROOT", str(library.paths.root))
    monkeypatch.setenv("DEADWAX_AUDIOBOOK_INBOX", str(library.paths.inbox))
    monkeypatch.setenv("DEADWAX_AUDIOBOOK_SOURCES", str(library.paths.sources))

    with book_lock(library.paths.root, BOOK_ID):
        assert main(["narrate", "--book", slug]) == 1

    assert "already being narrated" in caplog.text
    assert library.files() == []


def test_a_lock_directory_that_leads_out_of_the_library_is_refused(
    library: Rerun, tmp_path: Path
) -> None:
    slug = library.extract([2])
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (library.paths.root / LOCK_DIR).symlink_to(elsewhere)

    with pytest.raises(LayoutError, match="refused to lock"):
        library.narrate(slug)

    assert list(elsewhere.iterdir()) == []


def test_a_renamed_book_keeps_its_old_copy_until_every_part_has_landed(library: Rerun) -> None:
    """#116: a narration stopped part-way leaves the book listable in its old folder."""
    slug = library.extract([2, 2, *[25] * 4])
    library.narrate(slug)
    old = {path: path.read_bytes() for path in library.files()}
    revise(library, slug, lambda document: document.update(title="The Loud Book"))
    library.edit(slug, 5, reworded(library, 5), environ={})
    library.edit(slug, 6, reworded(library, 6), environ={})
    streams = library.encoder.streams
    streams.clear()

    def crash(_text: str) -> None:
        if len(streams) == 1 and streams[0].closed:
            raise EngineError("the card fell over during the second part it narrates")

    with pytest.raises(EngineError):
        library.narrate(slug, on_speak=crash)

    assert {path: path.read_bytes() for path in old} == old

    library.narrate(slug)

    book = library.store.read(slug)
    assert not any(path.exists() for path in old)
    assert {path.parent.name for path in library.files()} == {f"The Loud Book [{BOOK_ID[:8]}]"}
    assert len(library.files()) == len(book.parts)


# --- #115: a part is found by its hash, never its file name ------------------


def revise(library: Rerun, slug: str, change: Callable[[dict[str, Any]], object]) -> None:
    """The owner's hand edit of the book manifest, applied as ``--apply`` does."""
    path = library.store.path(slug)
    document = json.loads(path.read_text(encoding="utf-8"))
    change(document)
    path.write_text(json.dumps(document, indent=2) + "\n", encoding="utf-8")
    assert lifecycle.apply(library.store, library.cache, slug, engine=ENGINE, environ={})


def retitle(n: int, title: str) -> Callable[[dict[str, Any]], object]:
    return lambda document: document["sections"][n - 1].update(title=title)


def shelved(library: Rerun, book: Book) -> None:
    """The book's folder holds the manifest's parts, one file each, tagged in order, and no more."""
    files = library.files()
    assert files == sorted(library.paths.root / part.file for part in book.parts)
    total = len(book.parts)
    for part in book.parts:
        written = encoded(library.paths.root / part.file)
        assert written["tags"][PART_HASH_TAG] == part.hash
        assert written["tags"]["track"] == f"{part.n}/{total}"
        assert written["tags"]["title"] == (part.title or f"Part {part.n}")
        assert written["tags"]["album"] == book.title
        assert part.seconds == pytest.approx(written["samples"] / written["rate"])
        assert (library.paths.root / part.file).name.startswith(f"{part.n:03d} - ")


def test_a_section_title_edit_renames_a_part_rather_than_narrating_it(library: Rerun) -> None:
    slug = library.extract(SECTIONS)
    library.narrate(slug)
    old = library.store.read(slug)
    seventh = holding(old, 7)
    others = {
        library.paths.root / p.file: (library.paths.root / p.file).read_bytes()
        for p in old.parts
        if p.n != seventh.n
    }
    library.engines.clear()
    library.encoder.streams.clear()

    revise(library, slug, retitle(7, "The Lighthouse"))
    library.narrate(slug)

    book = library.store.read(slug)
    assert library.encoder.streams == []
    assert library.engines == []
    renamed = holding(book, 7)
    assert renamed.hash == seventh.hash
    assert (library.paths.root / renamed.file).name == f"{renamed.n:03d} - The Lighthouse.opus"
    assert not (library.paths.root / seventh.file).exists()
    assert encoded(library.paths.root / renamed.file)["tags"]["title"] == "The Lighthouse"
    assert library.encoder.retagged == [writing_path(library.paths.root / renamed.file)]
    assert {path: path.read_bytes() for path in others} == others
    shelved(library, book)


def test_a_book_title_edit_moves_the_parts_rather_than_narrating_them(library: Rerun) -> None:
    slug = library.extract(SECTIONS)
    library.narrate(slug)
    old = library.store.read(slug)
    old_folder = (library.paths.root / old.parts[0].file).parent
    library.engines.clear()
    library.encoder.streams.clear()

    revise(library, slug, lambda document: document.update(title="The Loud Book"))
    library.narrate(slug)

    book = library.store.read(slug)
    assert library.encoder.streams == []
    assert library.engines == []
    assert [p.hash for p in book.parts] == [p.hash for p in old.parts]
    folder = library.paths.root / "A. Writer" / f"The Loud Book [{BOOK_ID[:8]}]"
    assert {path.parent for path in library.files()} == {folder}
    assert not old_folder.exists()
    assert [p.seconds for p in book.parts] == [p.seconds for p in old.parts]
    shelved(library, book)


def test_an_author_edit_moves_the_book_to_the_new_authors_folder(library: Rerun) -> None:
    slug = library.extract(SECTIONS)
    library.narrate(slug)
    library.encoder.streams.clear()

    revise(library, slug, lambda document: document.update(author="B. Reader"))
    library.narrate(slug)

    assert library.encoder.streams == []
    assert {path.parent.parent.name for path in library.files()} == {"B. Reader"}
    assert not (library.paths.root / "A. Writer").exists()
    book = library.store.read(slug)
    for part in book.parts:
        tags = encoded(library.paths.root / part.file)["tags"]
        assert (tags["artist"], tags["album_artist"]) == ("B. Reader", "B. Reader")
    shelved(library, book)


def test_an_excluded_section_renumbers_the_parts_after_it_without_narrating(
    library: Rerun,
) -> None:
    slug = library.extract(ALONE)
    library.narrate(slug)
    old = library.store.read(slug)
    library.encoder.streams.clear()

    revise(library, slug, lambda document: document["sections"][4].update(include=False))
    library.narrate(slug)

    book = library.store.read(slug)
    assert library.encoder.streams == []
    assert len(book.parts) == len(old.parts) - 1
    assert {p.hash for p in book.parts} < {p.hash for p in old.parts}
    shelved(library, book)


def test_an_included_section_pushes_the_parts_after_it_along_by_one(library: Rerun) -> None:
    """Every part is titled alike, so each later part's new name is where the next one stands."""
    slug = library.extract(ALONE)
    revise(library, slug, lambda document: document["sections"][4].update(include=False))
    for n in range(1, len(ALONE) + 1):
        revise(library, slug, retitle(n, "Chapter"))
    library.narrate(slug)
    old = library.store.read(slug)
    library.encoder.streams.clear()

    revise(library, slug, lambda document: document["sections"][4].update(include=True))
    library.narrate(slug)

    book = library.store.read(slug)
    assert len(book.parts) == len(old.parts) + 1
    assert [stream.target.name for stream in library.encoder.streams] == [
        f".{holding(book, 5).n:03d} - Chapter.opus"
    ]
    assert {p.hash for p in old.parts} < {p.hash for p in book.parts}
    shelved(library, book)


#: Longer than any path segment, so an edit to its tail moves no file name.
LONG = "A Very Long Title " * 8


def test_a_section_title_edited_past_the_name_cut_retags_the_part_in_place(
    library: Rerun,
) -> None:
    slug = library.extract(SECTIONS)
    revise(library, slug, retitle(7, f"{LONG}Before"))
    library.narrate(slug)
    seventh = library.paths.root / holding(library.store.read(slug), 7).file
    library.encoder.streams.clear()

    revise(library, slug, retitle(7, f"{LONG}After"))
    library.narrate(slug)

    book = library.store.read(slug)
    assert library.encoder.streams == []
    assert library.paths.root / holding(book, 7).file == seventh
    assert encoded(seventh)["tags"]["title"] == f"{LONG}After"
    assert library.encoder.retagged == [writing_path(seventh)]
    shelved(library, book)


def test_a_book_title_edited_past_the_folder_cut_retags_every_part_in_place(
    library: Rerun,
) -> None:
    slug = library.extract(SECTIONS)
    revise(library, slug, lambda document: document.update(title=f"{LONG}Before"))
    library.narrate(slug)
    files = library.files()
    library.encoder.streams.clear()

    revise(library, slug, lambda document: document.update(title=f"{LONG}After"))
    library.narrate(slug)

    book = library.store.read(slug)
    assert library.encoder.streams == []
    assert library.files() == files
    assert {encoded(path)["tags"]["album"] for path in files} == {f"{LONG}After"}
    shelved(library, book)


def test_a_second_copy_of_a_part_at_a_later_slots_name_never_lands_there(
    library: Rerun,
) -> None:
    """A stale copy of part 4 stands where part 6 will go once a section is put back.

    Each section runs its own length, so a part's samples say whose audio it holds.
    """
    slug = library.extract(DISTINCT)
    revise(library, slug, lambda document: document["sections"][4].update(include=False))
    for n in range(1, len(DISTINCT) + 1):
        revise(library, slug, retitle(n, "Chapter"))
    library.narrate(slug)
    old = library.store.read(slug)
    spoken = {p.hash: encoded(library.paths.root / p.file)["samples"] for p in old.parts}
    folder = (library.paths.root / old.parts[0].file).parent
    fourth = library.paths.root / old.parts[3].file
    shutil.copyfile(fourth, folder / f"{len(old.parts) + 1:03d} - Chapter.opus")
    library.encoder.streams.clear()

    revise(library, slug, lambda document: document["sections"][4].update(include=True))
    library.narrate(slug)

    book = library.store.read(slug)
    assert len(library.encoder.streams) == 1
    shelved(library, book)
    for part in book.parts:
        if part.hash in spoken:
            assert encoded(library.paths.root / part.file)["samples"] == spoken[part.hash]


def test_a_part_another_book_tagged_with_the_same_hash_is_never_taken(library: Rerun) -> None:
    slug = library.extract(ALONE)
    library.narrate(slug)
    old = library.store.read(slug)
    seventh = library.paths.root / holding(old, 7).file
    written = encoded(seventh)
    written["tags"][BOOK_TAG] = "ab" * 32
    seventh.write_text(json.dumps(written), encoding="utf-8")
    library.encoder.streams.clear()

    revise(library, slug, retitle(7, "The Lighthouse"))
    library.narrate(slug)

    book = library.store.read(slug)
    assert [s.target.name[1:] for s in library.encoder.streams] == [
        (library.paths.root / holding(book, 7).file).name
    ]
    assert seventh.read_text(encoding="utf-8") == json.dumps(written)


def test_narrate_list_counts_a_part_a_title_edit_left_in_the_old_folder(library: Rerun) -> None:
    slug = library.extract(ALONE)
    library.narrate(slug)
    revise(library, slug, lambda document: document.update(title="The Loud Book"))
    library.edit(slug, 5, "The owner's much shorter paragraph.", environ={})
    book = library.store.read(slug)

    line = listing.line(slug, book, library.store, library.cache, tag_reader(PART_HASH_TAG))

    assert book.state == "extracted"
    assert (line.done, line.total) == (len(book.parts) - 1, len(book.parts))


def audio_packets(path: Path) -> list[bytes]:
    """Every Opus packet after the two headers: the audio, and nothing a tag edit may touch."""
    from mutagen.ogg import OggPage

    pages: list[OggPage] = []
    with path.open("rb") as file:
        while True:
            try:
                pages.append(OggPage(file))
            except EOFError:
                break
    packets: list[bytes] = OggPage.to_packets(pages)  # pyright: ignore[reportUnknownMemberType]
    return packets[2:]


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="needs ffmpeg")
def test_a_real_part_is_retagged_by_mutagen_with_its_audio_and_cover_kept(
    library: Rerun,
) -> None:
    from mutagen.oggopus import OggOpus

    slug = library.extract([1, 1])
    narrator = BookNarrator(
        library.paths.root,
        library.engine_for(rate=24000),
        FfmpegEncoder(),
        cover_of=lambda book: Cover(PNG, "image/png"),
    )
    lifecycle.narrate(library.store, library.cache, narrator, slug, engine=ENGINE)
    old = library.store.read(slug)
    before = {part.hash: audio_packets(library.paths.root / part.file) for part in old.parts}
    library.engines.clear()

    revise(library, slug, lambda document: document.update(title="The Loud Book"))
    lifecycle.narrate(library.store, library.cache, narrator, slug, engine=ENGINE)

    book = library.store.read(slug)
    assert library.engines == []
    assert library.files() == sorted(library.paths.root / part.file for part in book.parts)
    for part in book.parts:
        path = library.paths.root / part.file
        assert path.parent.name == f"The Loud Book [{BOOK_ID[:8]}]"
        assert audio_packets(path) == before[part.hash]
        audio = OggOpus(path)
        assert audio["album"] == ["The Loud Book"]
        assert audio["albumartist"] == ["A. Writer"]
        assert audio["tracknumber"] == [f"{part.n}/{len(book.parts)}"]
        assert audio["deadwax_part_hash"] == [part.hash]
        assert audio["deadwax_book"] == [BOOK_ID]
        assert len(audio[PICTURE_FIELD]) == 1  # pyright: ignore[reportArgumentType]
    settled = library.snapshot()

    lifecycle.narrate(library.store, library.cache, narrator, slug, engine=ENGINE)

    assert library.snapshot() == settled
