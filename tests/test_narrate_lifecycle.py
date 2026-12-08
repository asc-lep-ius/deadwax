"""A book's commits and the owner's ``--apply`` (#62, sliced as #80), against fakes.

Every test runs in a temporary git checkout on its default branch, as the
deployment checkout is, with a fake extractor and a fake narrator: nothing here
reads a real book or speaks a word.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from conftest import git

from deadwax.cli import main
from deadwax.narrate import checks, lifecycle, manifest
from deadwax.narrate.commits import BookStore, OwnerEditError
from deadwax.narrate.lifecycle import LifecycleError, part_hash, stale_parts
from deadwax.narrate.manifest import Book, HeldOn, Part, Source, Span, SpanEnd, Versions, Voice
from deadwax.narrate.paths import BookPaths
from deadwax.narrate.protocols import ExtractedSection, Extraction, Narration
from deadwax.narrate.textcache import Block, Heading, Paragraph, TextCache, render
from deadwax.sync.repository import RefusedError, Repository

if TYPE_CHECKING:
    from collections.abc import Mapping

BOOK_ID = "5e" * 32
ENGINE = "1.12.40"
RECEIVED = "2026-11-18T21:04:05+01:00"
VERSIONS = Versions(extractor="fake-1", normaliser="fake-1", engine=None)


RUNNING_HEAD = "The Quiet Book by A. Writer page furniture"


def words_of(n: int) -> str:
    """Text no other section shares, so a part holding it can be told apart."""
    return f"Section {n} speaks the marker phrase quokka{n}x and nothing else."


@dataclass
class FakeExtractor:
    count: int
    language: str = "en"
    seen: list[Path] = field(default_factory=list[Path])
    held: tuple[str, HeldOn] | None = None
    title: str = "The Quiet Book"
    #: A new first section, as a later extractor might find, moving every other one down.
    foreword: bool = False
    #: Paragraphs of a hundred words after each section's marker sentence.
    filler: int = 0
    #: The first this many sections end on the same running head, as a converted PDF's do.
    headed: int = 0

    def extract(self, source: Path) -> Extraction:
        self.seen.append(source)
        sections = tuple(
            ExtractedSection(
                title=f"Chapter {n}",
                blocks=(
                    Heading(f"Chapter {n}"),
                    Paragraph(words_of(n)),
                    *[Paragraph(" ".join(["word"] * 100))] * self.filler,
                    *[Paragraph(RUNNING_HEAD)] * (n <= self.headed),
                ),
                language=self.language,
                include=True,
                include_reason="default",
            )
            for n in range(1, self.count + 1)
        )
        if self.foreword:
            opening = (Heading("Foreword"), Paragraph("A word before the book begins."))
            sections = (
                ExtractedSection("Foreword", opening, self.language, True, "default"),
                *sections,
            )
        return Extraction(
            title=self.title,
            author="A. Writer",
            language=self.language,
            versions=VERSIONS,
            sections=sections,
            held=self.held,
        )


@dataclass
class FakeNarrator:
    """One part per included section, its file holding the text it was given."""

    root: Path
    hash_of: Any = None

    def narrate(self, book: Book, texts: Mapping[int, tuple[Block, ...]]) -> Narration:
        parts: list[Part] = []
        for number, (n, blocks) in enumerate(sorted(texts.items()), 1):
            span = Span(first=SpanEnd(section=n), last=SpanEnd(section=n))
            relative = f"{book.id}/{number:02d}.opus"
            target = self.root / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(render(blocks), encoding="utf-8")
            digest = self.hash_of or part_hash(book, span)
            parts.append(
                Part(n=number, title=None, span=span, hash=digest, seconds=1.0, file=relative)
            )
        return Narration(tuple(parts))


@dataclass
class Shelf:
    """One checkout's books, and the fakes that make and read them."""

    checkout: Path
    paths: BookPaths
    store: BookStore
    cache: TextCache

    def extract(
        self,
        count: int,
        *,
        language: str = "en",
        extractor: FakeExtractor | None = None,
        book_id: str = BOOK_ID,
    ) -> str:
        kept = self.paths.sources / f"{book_id}.epub"
        kept.write_bytes(b"the uploaded bytes")
        source = Source(name="quiet.epub", format="epub", bytes=18, kept_as=kept.name)
        return lifecycle.extract(
            self.store,
            self.cache,
            extractor or FakeExtractor(count, language),
            book_id=book_id,
            received_at=RECEIVED,
            source=source,
            engine=None,
            environ={},
        )

    def narrate(self, slug: str) -> str | None:
        narrator = FakeNarrator(self.paths.root)
        return lifecycle.narrate(self.store, self.cache, narrator, slug, engine=ENGINE)

    def apply(self, slug: str) -> str | None:
        return lifecycle.apply(self.store, self.cache, slug, engine=ENGINE, environ={})

    def edit(self, slug: str, change: Any) -> None:
        """The owner's hand edit of the manifest, as an editor would save it."""
        path = self.store.path(slug)
        document = json.loads(path.read_text(encoding="utf-8"))
        change(document)
        path.write_text(json.dumps(document, indent=2, ensure_ascii=False) + "\n")

    def subjects(self) -> list[str]:
        return git(self.checkout, "log", "--format=%s").splitlines()

    def narrate_commits(self, slug: str) -> list[str]:
        return [subject for subject in self.subjects() if subject.startswith(f"narrate: {slug} ")]

    def clean(self) -> bool:
        return git(self.checkout, "status", "--porcelain", "--", "manifests") == ""


@pytest.fixture
def shelf(checkout: Path, tmp_path: Path) -> Shelf:
    paths = BookPaths(
        root=tmp_path / "audiobooks",
        inbox=tmp_path / "audiobooks-inbox",
        sources=tmp_path / "audiobooks-sources",
    )
    for directory in (paths.root, paths.inbox, paths.sources):
        directory.mkdir()
    store = BookStore(checkout / "manifests" / "books", paths, Repository(checkout))
    return Shelf(checkout, paths, store, TextCache(checkout / "cache" / "books"))


def exclude(n: int) -> Any:
    def change(document: dict[str, Any]) -> None:
        document["sections"][n - 1]["include"] = False

    return change


# --- the scenarios -----------------------------------------------------------


def test_the_owner_excludes_a_section(shelf: Shelf) -> None:
    slug = shelf.extract(8)
    shelf.narrate(slug)
    before = len(shelf.subjects())

    shelf.edit(slug, exclude(4))
    assert shelf.apply(slug) is not None

    assert len(shelf.subjects()) == before + 1
    assert shelf.subjects()[0] == f"narrate: {slug} applied"
    assert shelf.clean()
    book = shelf.store.read(slug)
    section = book.sections[3]
    assert (section.include, section.include_reason) == (False, "owner")
    stale = stale_parts(book)
    assert [part.span.first.section for part in stale] == [4, 5, 6, 7, 8]
    assert book.state == "extracted"


def test_an_excluded_section_is_in_no_part_once_narrated_again(shelf: Shelf) -> None:
    """The listener's pre-mortem: what the owner excluded is never read aloud."""
    slug = shelf.extract(8)
    shelf.narrate(slug)
    shelf.edit(slug, exclude(4))
    shelf.apply(slug)

    shelf.narrate(slug)

    book = shelf.store.read(slug)
    spoken = [(shelf.paths.root / part.file).read_text(encoding="utf-8") for part in book.parts]
    assert not any("quokka4x" in text for text in spoken)
    assert len(book.parts) == 7
    assert stale_parts(book) == ()
    assert book.state == "narrated"


def test_the_owner_releases_a_language_hold(shelf: Shelf) -> None:
    slug = shelf.extract(3, language="und")
    held = shelf.store.read(slug)
    assert held.state == "held"
    assert held.held_on == HeldOn(kind="language", value="und")
    assert held.voice is None
    before = len(shelf.subjects())

    def release(document: dict[str, Any]) -> None:
        document["language"] = "de"
        document["state"] = "extracted"

    shelf.edit(slug, release)
    shelf.apply(slug)

    assert len(shelf.subjects()) == before + 1
    book = shelf.store.read(slug)
    assert book.state == "extracted"
    assert (book.held_on, book.held_reason) == (None, None)
    assert book.voice == Voice(engine="supertonic", voice="0", speed=1.0)
    assert book.versions.engine == ENGINE


def test_an_applied_edit_goes_back_to_the_watch(shelf: Shelf) -> None:
    slug = shelf.extract(9)
    shelf.narrate(slug)
    edited = shelf.cache.edited_path(BOOK_ID, 7)
    edited.parent.mkdir(parents=True)
    edited.write_text("# Chapter 7\nThe owner's better seventh chapter.\n", encoding="utf-8")

    shelf.apply(slug)

    commit = git(shelf.checkout, "show", "--format=", "HEAD", "--", "manifests")
    assert '-  "state": "narrated"' in commit
    assert '+  "state": "extracted"' in commit
    book = shelf.store.read(slug)
    assert book.sections[6].preview.startswith("Chapter 7 The owner's better")
    assert [part.n for part in stale_parts(book)] == [7, 8, 9]


def test_commits_stay_few(shelf: Shelf) -> None:
    slug = shelf.extract(40)
    shelf.narrate(slug)

    assert len(shelf.store.read(slug).parts) == 40
    assert shelf.narrate_commits(slug) == [
        f"narrate: {slug} narrated",
        f"narrate: {slug} extracted",
    ]
    assert shelf.clean()


def include(n: int) -> Any:
    def change(document: dict[str, Any]) -> None:
        document["sections"][n - 1]["include"] = True

    return change


@pytest.mark.parametrize(("n", "stale_from"), [(1, [2, 3, 4, 5]), (5, [])])
def test_a_section_included_again_outside_every_part_goes_back_to_the_watch(
    shelf: Shelf, n: int, stale_from: list[int]
) -> None:
    """A contents page or back matter no part reaches is still read once the owner wants it."""
    slug = shelf.extract(5)
    shelf.edit(slug, exclude(n))
    shelf.apply(slug)
    shelf.narrate(slug)
    assert shelf.store.read(slug).state == "narrated"

    shelf.edit(slug, include(n))
    shelf.apply(slug)

    book = shelf.store.read(slug)
    assert book.state == "extracted"
    assert [part.span.first.section for part in stale_parts(book)] == stale_from
    assert f"section {n}: not in any part" in git(shelf.checkout, "log", "-1", "--format=%b")
    shelf.narrate(slug)
    spoken = [(shelf.paths.root / part.file).read_text() for part in shelf.store.read(slug).parts]
    assert any(f"quokka{n}x" in text for text in spoken)


# --- the commit path ---------------------------------------------------------


def test_narration_refuses_an_owner_edit_nobody_applied(shelf: Shelf) -> None:
    slug = shelf.extract(3)
    shelf.edit(slug, exclude(2))
    edited = shelf.store.path(slug).read_bytes()

    with pytest.raises(OwnerEditError, match=f"narrate --apply {slug}"):
        shelf.narrate(slug)

    assert shelf.store.path(slug).read_bytes() == edited
    assert shelf.narrate_commits(slug) == [f"narrate: {slug} extracted"]


def test_nothing_is_written_off_the_default_branch(shelf: Shelf) -> None:
    git(shelf.checkout, "switch", "--quiet", "--create", "feature")

    with pytest.raises(RefusedError, match="not the default branch"):
        shelf.extract(2)

    assert not list(shelf.store.directory.glob("*.json"))


def test_a_part_whose_hash_is_not_its_spans_is_refused(shelf: Shelf) -> None:
    slug = shelf.extract(2)
    narrator = FakeNarrator(shelf.paths.root, hash_of="0" * 64)

    with pytest.raises(LifecycleError, match="hash"):
        lifecycle.narrate(shelf.store, shelf.cache, narrator, slug, engine=ENGINE)

    assert shelf.store.read(slug).parts == ()


def test_the_first_narration_records_the_installed_engine(shelf: Shelf) -> None:
    slug = shelf.extract(2)
    assert shelf.store.read(slug).versions.engine is None

    shelf.narrate(slug)

    assert shelf.store.read(slug).versions.engine == ENGINE


def test_extraction_never_writes_over_a_book_already_at_its_slug(shelf: Shelf) -> None:
    slug = shelf.extract(3)
    shelf.narrate(slug)
    committed = shelf.store.path(slug).read_bytes()

    with pytest.raises(LifecycleError, match="narrate --retry or --redo"):
        shelf.extract(3)

    assert shelf.store.path(slug).read_bytes() == committed
    assert len(shelf.narrate_commits(slug)) == 2


def test_a_book_with_a_300_character_title_is_extracted(shelf: Shelf) -> None:
    title = "a" * 300

    slug = shelf.extract(2, extractor=FakeExtractor(2, title=title))

    assert shelf.store.path(slug).parent == shelf.checkout / "manifests" / "books"
    assert len(shelf.store.path(slug).name.encode()) <= manifest.SLUG_NAME_BYTES
    assert shelf.store.read(slug).title == title


def test_two_long_titles_agreeing_on_their_start_get_two_manifests(shelf: Shelf) -> None:
    shared = "a" * 200
    first = shelf.extract(2, extractor=FakeExtractor(2, title=f"{shared} one"))
    second = shelf.extract(2, extractor=FakeExtractor(2, title=f"{shared} two"), book_id="b" * 64)

    assert first != second
    for slug in (first, second):
        assert len(shelf.store.path(slug).name.encode()) <= manifest.SLUG_NAME_BYTES
    assert shelf.store.read(first).title == f"{shared} one"
    assert shelf.store.read(second).title == f"{shared} two"


def test_an_interrupted_commit_leaves_the_manifest_as_committed(
    shelf: Shelf, monkeypatch: pytest.MonkeyPatch
) -> None:
    slug = shelf.extract(3)
    committed = shelf.store.path(slug).read_bytes()

    def interrupted(*_arguments: object) -> str:
        raise KeyboardInterrupt

    monkeypatch.setattr(shelf.store.repository, "commit", interrupted)
    with pytest.raises(KeyboardInterrupt):
        shelf.narrate(slug)

    assert shelf.store.path(slug).read_bytes() == committed
    assert shelf.clean()


# --- what --apply refuses ----------------------------------------------------


def test_an_edit_to_what_narrate_owns_is_refused_and_left_for_the_owner(shelf: Shelf) -> None:
    slug = shelf.extract(3)
    shelf.narrate(slug)

    def revoice(document: dict[str, Any]) -> None:
        document["voice"]["voice"] = "af_heart"

    shelf.edit(slug, revoice)
    edited = shelf.store.path(slug).read_bytes()
    before = shelf.subjects()

    with pytest.raises(LifecycleError, match="voice is narrate's"):
        shelf.apply(slug)

    assert shelf.subjects() == before
    assert shelf.store.path(slug).read_bytes() == edited


def test_a_book_held_on_something_else_is_not_released_by_hand(shelf: Shelf) -> None:
    slug = shelf.extract(2, language="und")

    def tool_hold(document: dict[str, Any]) -> None:
        document["held_on"] = {"tool": "pandoc"}

    shelf.edit(slug, tool_hold)
    git(shelf.checkout, "commit", "--quiet", "--all", "--message", "a hold on a tool")

    def release(document: dict[str, Any]) -> None:
        document["language"] = "en"
        document["state"] = "extracted"

    shelf.edit(slug, release)
    with pytest.raises(LifecycleError, match="narrate --retry"):
        shelf.apply(slug)


def test_an_unsure_language_is_never_released(shelf: Shelf) -> None:
    slug = shelf.extract(2, language="und")

    def release_unsure(document: dict[str, Any]) -> None:
        document["state"] = "extracted"

    shelf.edit(slug, release_unsure)
    with pytest.raises(LifecycleError, match="und stays held"):
        shelf.apply(slug)


def test_applying_no_edit_commits_nothing(shelf: Shelf) -> None:
    slug = shelf.extract(2)
    before = shelf.subjects()

    assert shelf.apply(slug) is None

    assert shelf.subjects() == before
    assert shelf.clean()


# --- the command -------------------------------------------------------------


def test_narrate_apply_commits_from_the_command_line(
    shelf: Shelf, monkeypatch: pytest.MonkeyPatch
) -> None:
    slug = shelf.extract(5)
    shelf.narrate(slug)
    shelf.edit(slug, exclude(2))
    monkeypatch.chdir(shelf.checkout)
    monkeypatch.setenv("DEADWAX_AUDIOBOOK_ROOT", str(shelf.paths.root))
    monkeypatch.setenv("DEADWAX_AUDIOBOOK_INBOX", str(shelf.paths.inbox))
    monkeypatch.setenv("DEADWAX_AUDIOBOOK_SOURCES", str(shelf.paths.sources))

    assert main(["narrate", "--apply", slug]) == 0

    assert shelf.subjects()[0] == f"narrate: {slug} applied"
    assert shelf.store.read(slug).sections[1].include_reason == "owner"


def test_narrate_apply_reports_a_refusal_as_a_failure(
    shelf: Shelf, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(shelf.checkout)
    shelf.store.directory.mkdir(parents=True)

    assert main(["narrate", "--apply", "no-such-book"]) == 1


# --- extracting again: --retry and --redo (#84) -------------------------------

COVERAGE = ("the sections cover too little of the book", HeldOn(kind="check", value="coverage"))


def held_book(shelf: Shelf, count: int = 5) -> str:
    return shelf.extract(count, extractor=FakeExtractor(count, held=COVERAGE))


def retry(shelf: Shelf, slug: str, extractor: FakeExtractor) -> str | None:
    return lifecycle.retry(shelf.store, shelf.cache, extractor, slug, engine=ENGINE, environ={})


def last_body(shelf: Shelf) -> str:
    return git(shelf.checkout, "log", "-1", "--format=%b")


def test_retry_keeps_the_owners_choices(shelf: Shelf) -> None:
    slug = held_book(shelf)
    shelf.edit(slug, exclude(3))
    shelf.apply(slug)
    again = FakeExtractor(5)

    assert retry(shelf, slug, again) is not None

    assert again.seen == [shelf.paths.sources / f"{BOOK_ID}.epub"]
    assert shelf.subjects()[0] == f"narrate: {slug} retried"
    assert shelf.clean()
    book = shelf.store.read(slug)
    section = book.sections[2]
    assert (section.include, section.include_reason) == (False, "owner")
    assert [s.include for s in book.sections] == [True, True, False, True, True]
    assert (book.state, book.held_on, book.held_reason) == ("extracted", None, None)


def test_an_override_follows_its_text_rather_than_its_position(shelf: Shelf) -> None:
    """The listener's pre-mortem: a section shifted by a new extractor keeps its exclusion."""
    slug = held_book(shelf)
    shelf.edit(slug, exclude(3))
    shelf.apply(slug)

    retry(shelf, slug, FakeExtractor(5, foreword=True))

    book = shelf.store.read(slug)
    assert [s.title for s in book.sections][:4] == [
        "Foreword",
        "Chapter 1",
        "Chapter 2",
        "Chapter 3",
    ]
    assert [(s.include, s.include_reason) for s in book.sections[2:4]] == [
        (True, "default"),
        (False, "owner"),
    ]
    assert "override moved: section 3 is now section 4" in last_body(shelf)


def test_an_override_whose_text_moved_follows_its_title(shelf: Shelf) -> None:
    slug = held_book(shelf)
    shelf.edit(slug, exclude(3))
    shelf.apply(slug)

    retry(shelf, slug, FakeExtractor(5, foreword=True, filler=1))

    excluded = [s.title for s in shelf.store.read(slug).sections if not s.include]
    assert excluded == ["Chapter 3"]


def test_an_override_whose_section_is_gone_is_said_not_guessed(shelf: Shelf) -> None:
    slug = held_book(shelf)
    shelf.edit(slug, exclude(5))
    shelf.apply(slug)

    retry(shelf, slug, FakeExtractor(3))

    assert all(s.include for s in shelf.store.read(slug).sections)
    assert "override lost: section 5 ('Chapter 5', include false)" in last_body(shelf)


def test_retry_refuses_a_book_that_is_not_held(shelf: Shelf) -> None:
    slug = shelf.extract(3)

    with pytest.raises(LifecycleError, match=f"narrate --redo {slug}"):
        retry(shelf, slug, FakeExtractor(3))

    assert shelf.narrate_commits(slug) == [f"narrate: {slug} extracted"]


def test_a_retry_still_held_says_so(shelf: Shelf) -> None:
    slug = held_book(shelf)

    retry(shelf, slug, FakeExtractor(5, held=COVERAGE, filler=1))

    book = shelf.store.read(slug)
    assert (book.state, book.held_on) == ("held", COVERAGE[1])
    assert f"held: {COVERAGE[0]}" in last_body(shelf)


def test_retry_keeps_a_language_the_owner_named(shelf: Shelf) -> None:
    slug = shelf.extract(3, extractor=FakeExtractor(3, language="und", held=COVERAGE))

    def name_it(document: dict[str, Any]) -> None:
        document["language"] = "en"

    shelf.edit(slug, name_it)
    shelf.apply(slug)

    retry(shelf, slug, FakeExtractor(3, language="und"))

    book = shelf.store.read(slug)
    assert (book.language, book.state, book.held_on) == ("en", "extracted", None)
    assert book.voice == Voice(engine="kokoro", voice="af_bella", speed=1.0)


def test_retry_refuses_a_manifest_the_owner_has_not_applied(shelf: Shelf) -> None:
    slug = held_book(shelf)
    shelf.edit(slug, exclude(2))

    with pytest.raises(OwnerEditError):
        retry(shelf, slug, FakeExtractor(5))


def test_redo_refreshes_the_voice(shelf: Shelf) -> None:
    slug = shelf.extract(4)
    shelf.narrate(slug)
    narrated = shelf.store.read(slug)
    assert narrated.voice is not None
    assert narrated.voice.voice == "af_bella"

    lifecycle.redo(
        shelf.store,
        shelf.cache,
        FakeExtractor(4),
        slug,
        engine="1.12.41",
        environ={"NARRATE_VOICE_EN": "af_heart"},
    )

    book = shelf.store.read(slug)
    assert book.voice == Voice(engine="kokoro", voice="af_heart", speed=1.0)
    assert book.versions.engine == "1.12.41"
    assert stale_parts(book) == book.parts
    assert len(book.parts) == 4
    assert book.state == "extracted"
    assert shelf.subjects()[0] == f"narrate: {slug} redone"
    assert "4 of 4 parts stale from part 1" in last_body(shelf)


def test_a_redone_book_is_narrated_again_in_the_new_voice(shelf: Shelf) -> None:
    slug = shelf.extract(4)
    shelf.edit(slug, exclude(2))
    shelf.apply(slug)
    shelf.narrate(slug)
    lifecycle.redo(
        shelf.store,
        shelf.cache,
        FakeExtractor(4),
        slug,
        engine=ENGINE,
        environ={"NARRATE_VOICE_EN": "af_heart"},
    )

    shelf.narrate(slug)

    book = shelf.store.read(slug)
    assert (book.state, stale_parts(book), len(book.parts)) == ("narrated", (), 3)
    assert book.sections[1].include_reason == "owner"


def test_an_edited_text_survives_a_redo(shelf: Shelf) -> None:
    slug = shelf.extract(3)
    edited = shelf.cache.edited_path(BOOK_ID, 2)
    edited.parent.mkdir(parents=True)
    edited.write_text("# Chapter 2\nThe owner's own words.\n", encoding="utf-8")
    shelf.apply(slug)

    lifecycle.redo(shelf.store, shelf.cache, FakeExtractor(3), slug, engine=ENGINE, environ={})

    assert shelf.store.read(slug).sections[1].preview.startswith("Chapter 2 The owner's own")
    shelf.narrate(slug)
    assert shelf.store.read(slug).state == "narrated"


def test_an_edited_text_never_stands_in_for_another_section(shelf: Shelf) -> None:
    """The listener's pre-mortem: an edit named by number does not follow a shifted number."""
    slug = held_book(shelf)
    edited = shelf.cache.edited_path(BOOK_ID, 3)
    edited.parent.mkdir(parents=True)
    edited.write_text("# Chapter 3\nThe owner's cut of chapter three.\n", encoding="utf-8")
    shelf.edit(slug, exclude(3))
    shelf.apply(slug)
    committed = shelf.store.path(slug).read_bytes()
    commits = shelf.narrate_commits(slug)
    renamed = FakeExtractor(5, foreword=True)

    with pytest.raises(
        LifecycleError, match=r"edited/03\.txt was made for section 3 \('Chapter 3'\)"
    ):
        retry(shelf, slug, renamed)

    assert shelf.store.path(slug).read_bytes() == committed
    assert shelf.narrate_commits(slug) == commits
    assert shelf.clean()


def test_an_edit_past_the_last_section_is_refused(shelf: Shelf) -> None:
    slug = held_book(shelf)
    edited = shelf.cache.edited_path(BOOK_ID, 5)
    edited.parent.mkdir(parents=True)
    edited.write_text("# Chapter 5\nThe owner's ending.\n", encoding="utf-8")
    shelf.apply(slug)

    with pytest.raises(LifecycleError, match="section 5 is now no section"):
        retry(shelf, slug, FakeExtractor(3))


# --- the owner's edited text and the checks on what is read (#120) ----------

DUPLICATES = ("40.0% of paragraphs are duplicates (allowed 2.0%)", checks.DUPLICATES_HOLD)


def edit_out_the_head(shelf: Shelf, *sections: int) -> None:
    """``edited/NN.txt`` for each section, as the owner copies it and deletes the running head."""
    for n in sections:
        path = shelf.cache.edited_path(BOOK_ID, n)
        path.parent.mkdir(parents=True, exist_ok=True)
        blocks = [b for b in shelf.cache.read(BOOK_ID, n) if b != Paragraph(RUNNING_HEAD)]
        path.write_text(render(blocks), encoding="utf-8")


def headed(held: tuple[str, HeldOn] = DUPLICATES) -> FakeExtractor:
    return FakeExtractor(5, held=held, headed=5)


@pytest.mark.parametrize("step", [lifecycle.retry, lifecycle.redo])
def test_deleting_the_repeats_clears_a_duplicates_hold(shelf: Shelf, step: Any) -> None:
    slug = shelf.extract(5, extractor=headed())
    edit_out_the_head(shelf, 2, 3, 4, 5)

    step(shelf.store, shelf.cache, headed(), slug, engine=ENGINE, environ={})

    book = shelf.store.read(slug)
    assert (book.state, book.held_on, book.held_reason) == ("extracted", None, None)
    body = last_body(shelf)
    for n in (2, 3, 4, 5):
        assert f"section {n}: the owner's edited text is read in place of the extraction" in body
    assert "section 1: the owner's edited text" not in body
    assert f"over the edited text of sections 2, 3, 4, 5: {DUPLICATES[0]} -> no hold" in body
    shelf.narrate(slug)
    spoken = (shelf.paths.root / BOOK_ID / "02.opus").read_text(encoding="utf-8")
    assert "quokka2x" in spoken
    assert RUNNING_HEAD not in spoken


def test_an_edit_that_leaves_repeats_keeps_the_duplicates_hold(shelf: Shelf) -> None:
    slug = shelf.extract(5, extractor=headed())
    edit_out_the_head(shelf, 4, 5)

    retry(shelf, slug, headed())

    book = shelf.store.read(slug)
    assert (book.state, book.held_on) == ("held", checks.DUPLICATES_HOLD)
    # Three running heads in eight paragraphs: two read twice, measured over the edited text.
    assert book.held_reason == "25.0% of paragraphs are duplicates (allowed 2.0%)"


def test_an_edit_never_hides_lost_text(shelf: Shelf) -> None:
    slug = shelf.extract(5, extractor=headed(COVERAGE))
    edit_out_the_head(shelf, 1, 2, 3, 4, 5)

    retry(shelf, slug, headed(COVERAGE))

    book = shelf.store.read(slug)
    assert (book.state, book.held_on, book.held_reason) == ("held", COVERAGE[1], COVERAGE[0])


def test_an_edit_that_empties_the_book_is_held_on_no_text(shelf: Shelf) -> None:
    slug = shelf.extract(2)
    for n in (1, 2):
        path = shelf.cache.edited_path(BOOK_ID, n)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("", encoding="utf-8")

    lifecycle.redo(shelf.store, shelf.cache, FakeExtractor(2), slug, engine=ENGINE, environ={})

    book = shelf.store.read(slug)
    assert (book.state, book.held_on) == ("held", checks.NO_TEXT_HOLD)


def test_an_unknown_word_hold_is_not_measured_again() -> None:
    reason = "OCR quality: 4 of 5 included sections (80.0%) excluded for unknown words"
    garbage = "OCR quality: garbage characters 2.00 in 1,000 (allowed 0.50)"

    assert not checks.measures_read((reason, checks.OCR_QUALITY_HOLD))
    assert checks.measures_read((garbage, checks.OCR_QUALITY_HOLD))
    assert not checks.measures_read(COVERAGE)


def test_what_the_extractor_reads_again_is_said(
    shelf: Shelf, caplog: pytest.LogCaptureFixture
) -> None:
    """Only include choices survive an extraction (#62); a reverted title is never silent."""
    slug = shelf.extract(3)

    def retitle(document: dict[str, Any]) -> None:
        document["title"] = "Owner Title"
        document["sections"][1]["title"] = "Owner Section"

    shelf.edit(slug, retitle)
    shelf.apply(slug)

    lifecycle.redo(shelf.store, shelf.cache, FakeExtractor(3), slug, engine=ENGINE, environ={})

    body = last_body(shelf)
    assert "title 'Owner Title' -> 'The Quiet Book'" in body
    assert "section 2 title 'Owner Section' -> section 2 'Chapter 2'" in body
    assert "title 'Owner Title' -> 'The Quiet Book'" in caplog.text


# --- what clears a hold ------------------------------------------------------


def held_on(shelf: Shelf, hold: HeldOn) -> Book:
    slug = shelf.extract(2, extractor=FakeExtractor(2, held=("held", hold)))
    return shelf.store.read(slug)


def nothing_installed(tool: str) -> bool:
    del tool
    return False


@pytest.mark.parametrize(
    ("hold", "extractors", "installed", "due"),
    [
        (HeldOn("tool", "pandoc"), {"epub": "fake-1"}, {"pandoc"}, "pandoc is now installed"),
        (HeldOn("tool", "pandoc"), {"epub": "fake-1"}, set[str](), None),
        (HeldOn("tool", "pandoc"), {}, {"pandoc"}, None),
        (HeldOn("format", "epub"), {"epub": "fake-1"}, set[str](), "an extractor for epub"),
        (HeldOn("format", "drm"), {"epub": "fake-1"}, set[str](), None),
        (HeldOn("format", "drm"), {"epub": "fake-2"}, set[str](), "moved from fake-1 to fake-2"),
        (HeldOn("check", "coverage"), {"epub": "fake-2"}, set[str](), "moved from fake-1"),
        (HeldOn("check", "coverage"), {}, set[str](), None),
        (HeldOn("language", "und"), {"epub": "fake-1"}, set[str](), None),
    ],
)
def test_retry_due_matches_what_would_clear_the_hold(
    shelf: Shelf, hold: HeldOn, extractors: dict[str, str], installed: set[str], due: str | None
) -> None:
    book = held_on(shelf, hold)

    reason = lifecycle.retry_due(book, extractors, installed.__contains__)

    assert reason == due or (due is not None and reason is not None and due in reason)


def test_a_book_that_is_not_held_is_never_due(shelf: Shelf) -> None:
    book = shelf.store.read(shelf.extract(2))

    assert lifecycle.retry_due(book, {"epub": "fake-2"}, nothing_installed) is None


# --- narrate --list ----------------------------------------------------------


def test_one_line_per_book(shelf: Shelf) -> None:
    from deadwax.narrate import layout, listing, parts

    narrated = shelf.extract(2, extractor=FakeExtractor(2, title="Done Book"), book_id="a" * 64)
    shelf.narrate(narrated)
    going = shelf.extract(11, extractor=FakeExtractor(11, title="Going Book", filler=46))
    held = shelf.extract(
        2, extractor=FakeExtractor(2, title="Held Book", held=COVERAGE), book_id="b" * 64
    )
    book = shelf.store.read(going)
    texts = {s.n: shelf.cache.read(book.id, s.n) for s in book.sections}
    planned = parts.plan(book, texts)
    assert len(planned) == 12
    folder = layout.book_folder(book, shelf.paths.root)
    folder.mkdir(parents=True)
    for each in planned[:3]:
        target = layout.part_path(folder, shelf.paths.root, each.n, each.title)
        target.write_text(part_hash(book, each.span))
    stale = layout.part_path(folder, shelf.paths.root, planned[3].n, planned[3].title)
    stale.write_text("a hash from another voice")

    found = listing.lines(shelf.store, shelf.cache, lambda path: path.read_text())

    assert [line.render() for line in found] == [
        f"{narrated}  narrated  2 of 2 parts",
        f"{going}  extracted  3 of 12 parts",
        f"{held}  held  0 parts  held: {COVERAGE[0]}",
    ]


def test_narrate_list_prints_from_the_command_line(
    shelf: Shelf, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    held = held_book(shelf)
    monkeypatch.chdir(shelf.checkout)
    monkeypatch.setenv("DEADWAX_AUDIOBOOK_ROOT", str(shelf.paths.root))
    monkeypatch.setenv("DEADWAX_AUDIOBOOK_INBOX", str(shelf.paths.inbox))
    monkeypatch.setenv("DEADWAX_AUDIOBOOK_SOURCES", str(shelf.paths.sources))

    assert main(["narrate", "--list"]) == 0

    assert capsys.readouterr().out == f"{held}  held  0 parts  held: {COVERAGE[0]}\n"


@pytest.mark.parametrize("mode", ["--retry", "--redo"])
def test_retry_and_redo_commit_from_the_command_line(
    shelf: Shelf, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    from deadwax.narrate import extract

    slug = held_book(shelf)
    monkeypatch.setitem(extract.EXTRACTORS, "epub", lambda: FakeExtractor(5))
    monkeypatch.chdir(shelf.checkout)
    monkeypatch.setenv("DEADWAX_AUDIOBOOK_ROOT", str(shelf.paths.root))
    monkeypatch.setenv("DEADWAX_AUDIOBOOK_INBOX", str(shelf.paths.inbox))
    monkeypatch.setenv("DEADWAX_AUDIOBOOK_SOURCES", str(shelf.paths.sources))

    assert main(["narrate", mode, slug]) == 0

    verb = "retried" if mode == "--retry" else "redone"
    assert shelf.subjects()[0] == f"narrate: {slug} {verb}"
    assert shelf.store.read(slug).state == "extracted"


def test_narrate_retry_reports_a_format_with_no_extractor(
    shelf: Shelf, monkeypatch: pytest.MonkeyPatch
) -> None:
    from deadwax.narrate import extract

    slug = held_book(shelf)
    monkeypatch.delitem(extract.EXTRACTORS, "epub")
    monkeypatch.chdir(shelf.checkout)
    monkeypatch.setenv("DEADWAX_AUDIOBOOK_SOURCES", str(shelf.paths.sources))

    assert main(["narrate", "--retry", slug]) == 1
    assert shelf.narrate_commits(slug) == [f"narrate: {slug} extracted"]
