"""The book manifest (#62, sliced as #79): its fields, its version, its paths and its slug."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import pytest
from conftest import git

from deadwax.acquire import cli as acquire_cli
from deadwax.acquire import runner as acquire_runner
from deadwax.acquire.watch import Checkout
from deadwax.cli import main
from deadwax.home import MissingSettingError
from deadwax.library import cli as library_cli
from deadwax.narrate import manifest, textcache
from deadwax.narrate.manifest import (
    Book,
    BookManifestError,
    HeldOn,
    Part,
    Section,
    Source,
    Span,
    SpanEnd,
    Versions,
    Voice,
)
from deadwax.narrate.paths import BookPaths, OutsideRootError, inside
from deadwax.narrate.textcache import Heading, Paragraph, SceneBreak, TextCache, TextCacheError
from deadwax.request import playlists as request_playlists
from deadwax.resolve import runner as resolve_runner
from deadwax.resolve.musicbrainz import MusicBrainzError
from deadwax.snapshot import manifest as playlist_manifest
from deadwax.snapshot.manifest import Manifest, Track
from deadwax.sync import cli as sync_cli
from deadwax.sync import deletion
from deadwax.sync import state as sync_state

BOOK_ID = "3f" * 32
OTHER_ID = "a1" * 32
TEXT_SHA = "0c" * 32


@pytest.fixture
def roots(tmp_path: Path) -> BookPaths:
    paths = BookPaths(
        root=tmp_path / "audiobooks",
        inbox=tmp_path / "audiobooks-inbox",
        sources=tmp_path / "audiobooks-sources",
    )
    for directory in (paths.root, paths.inbox, paths.sources):
        directory.mkdir()
    return paths


@pytest.fixture
def books(tmp_path: Path) -> Path:
    directory = tmp_path / "manifests" / "books"
    directory.mkdir(parents=True)
    return directory


def full_book() -> Book:
    """A book with every field set, the optional ones included."""
    return Book(
        id=BOOK_ID,
        kind="text",
        received_at="2026-11-18T21:04:05+01:00",
        source=Source(
            name="Der Prozess.epub", format="epub", bytes=402113, kept_as=f"{BOOK_ID}.epub"
        ),
        title="Der Prozeß",
        author="Franz Kafka",
        language="de",
        state="held",
        held_reason="pandoc is not installed; install the pandoc package",
        held_on=HeldOn(kind="tool", value="pandoc"),
        versions=Versions(
            extractor="epub-1",
            normaliser="norm-3",
            engine="1.12.40",
            converter="ebook-convert",
            converter_version="7.6.0",
            ocr_version="16.5.0",
        ),
        voice=Voice(engine="supertonic-3", voice="0", speed=1.05, bitrate_kbps=64),
        sections=(
            Section(
                n=1,
                title="Inhalt",
                words=120,
                language="de",
                include=False,
                include_reason="epub:type=toc",
                text_sha256=TEXT_SHA,
                preview="Verhaftung · Gespräch mit Frau Grubach",
                unknown_word_rate=0.0,
            ),
            Section(
                n=2,
                title="Verhaftung",
                words=9012,
                language="de",
                include=True,
                include_reason="owner",
                text_sha256=TEXT_SHA,
                preview="Jemand mußte Josef K. verleumdet haben, denn ohne daß er etwas Böses",
                unknown_word_rate=0.012,
                warnings=("a paragraph in en, read in the book's voice",),
            ),
        ),
        parts=(
            Part(
                n=1,
                title="Verhaftung (1 of 2)",
                span=Span(SpanEnd(2), SpanEnd(2, paragraph=41)),
                hash="sha256:" + "9e" * 32,
                seconds=1804.5,
                file="Franz Kafka/Der Prozeß/01 Verhaftung.opus",
            ),
        ),
    )


def document_of(book: Book) -> dict[str, Any]:
    return json.loads(manifest.to_json(book))


def write_document(path: Path, document: dict[str, Any]) -> None:
    path.write_text(json.dumps(document), encoding="utf-8")


# --- Scenario: Round trip ----------------------------------------------------


def test_round_trip(books: Path, roots: BookPaths) -> None:
    book = full_book()
    path = books / "der-prozess.json"

    manifest.write(path, book, roots)

    assert manifest.read(path, roots) == book
    assert json.loads(path.read_text(encoding="utf-8"))["book_schema_version"] == 1


def test_a_held_book_with_no_voice_round_trips(books: Path, roots: BookPaths) -> None:
    """The language hold: ``und``, a null voice, and an engine not yet recorded."""
    book = replace(
        full_book(),
        language="und",
        voice=None,
        held_on=HeldOn(kind="language", value="und"),
        versions=Versions(extractor="epub-1", normaliser="norm-3", engine=None),
        parts=(),
    )
    path = books / "unsure.json"

    manifest.write(path, book, roots)

    assert manifest.read(path, roots) == book
    written = json.loads(path.read_text(encoding="utf-8"))
    assert written["voice"] is None
    assert written["held_on"] == {"language": "und"}
    # The tools used only sometimes are written only when they were used.
    assert set(written["versions"]) == {"extractor", "normaliser", "engine"}


def test_writing_is_byte_identical_for_the_same_book(books: Path, roots: BookPaths) -> None:
    first, second = books / "a.json", books / "b.json"

    manifest.write(first, full_book(), roots)
    manifest.write(second, full_book(), roots)

    assert first.read_bytes() == second.read_bytes()
    assert first.stat().st_mode & 0o777 == manifest.NEW_MANIFEST_MODE


def test_the_text_is_never_in_the_manifest() -> None:
    """Titles and previews may be committed; a section's text never is."""
    sections: list[dict[str, Any]] = document_of(full_book())["sections"]
    assert all("text" not in entry for entry in sections)


# --- Scenario: An older build meets a newer manifest -------------------------


def test_a_newer_version_is_refused_and_left_alone(books: Path, roots: BookPaths) -> None:
    path = books / "from-the-future.json"
    write_document(path, {**document_of(full_book()), "book_schema_version": 2})
    before = path.read_bytes()

    with pytest.raises(BookManifestError) as refused:
        manifest.read(path, roots)

    assert "book_schema_version 2" in str(refused.value)
    assert "version 1" in str(refused.value)
    assert path.read_bytes() == before


@pytest.mark.parametrize("version", [True, 1.0, "1"])
def test_a_version_that_only_equals_one_is_refused(
    books: Path, roots: BookPaths, version: object
) -> None:
    path = books / "loose.json"
    write_document(path, {**document_of(full_book()), "book_schema_version": version})

    with pytest.raises(BookManifestError, match="book_schema_version"):
        manifest.read(path, roots)


def test_a_playlist_manifest_is_not_read_as_a_book(books: Path, roots: BookPaths) -> None:
    path = books / "chill.json"
    write_document(path, {"schema_version": 4, "playlist": {}, "tracks": []})

    with pytest.raises(BookManifestError, match="book_schema_version None"):
        manifest.read(path, roots)


# --- what the owner might write by hand ---------------------------------------


@pytest.mark.parametrize(
    ("field", "value", "named"),
    [
        ("state", "narrating", "state"),
        ("kind", "video", "kind"),
        ("language", "fr", "language"),
        ("id", "../../etc", "id"),
        ("received_at", "yesterday", "received_at"),
        ("held_on", {"tool": "pandoc", "format": "pdf"}, "held_on"),
        ("held_on", {"mood": "bad"}, "held_on"),
        ("sections", "all of them", "sections"),
    ],
)
def test_a_field_this_build_does_not_know_is_refused_by_name(
    books: Path, roots: BookPaths, field: str, value: object, named: str
) -> None:
    path = books / "edited.json"
    write_document(path, {**document_of(full_book()), field: value})

    with pytest.raises(BookManifestError, match=named):
        manifest.read(path, roots)


def test_a_section_include_must_be_true_or_false(books: Path, roots: BookPaths) -> None:
    document = document_of(full_book())
    document["sections"][0]["include"] = "no"
    path = books / "edited.json"
    write_document(path, document)

    with pytest.raises(BookManifestError, match=r"sections\[0\]\.include"):
        manifest.read(path, roots)


def test_a_section_numbered_twice_is_refused(books: Path, roots: BookPaths) -> None:
    book = full_book()
    twice = replace(book, sections=(book.sections[0], replace(book.sections[1], n=1)))

    with pytest.raises(BookManifestError, match=r"sections numbers \[1\]"):
        manifest.write(books / "twice.json", twice, roots)


# --- Abuse: a hand-edited path outside its root ----------------------------------


@pytest.mark.parametrize("kept_as", ["../audiobooks/stolen.epub", "/etc/passwd", "", "."])
def test_a_kept_source_outside_the_sources_is_refused(
    books: Path, roots: BookPaths, kept_as: str
) -> None:
    document = document_of(full_book())
    document["source"] = {**document_of(full_book())["source"], "kept_as": kept_as}
    path = books / "edited.json"
    write_document(path, document)

    with pytest.raises(BookManifestError, match="kept_as"):
        manifest.read(path, roots)


def test_a_part_file_outside_the_library_is_refused(books: Path, roots: BookPaths) -> None:
    book = full_book()
    outside = replace(book, parts=(replace(book.parts[0], file="../MusicLibrary/a.opus"),))

    with pytest.raises(BookManifestError, match=r"parts\[1\]\.file"):
        manifest.write(books / "outside.json", outside, roots)
    assert not (books / "outside.json").exists()


def test_a_symlink_out_of_the_root_is_refused(roots: BookPaths, tmp_path: Path) -> None:
    (roots.sources / "escape").symlink_to(tmp_path)

    with pytest.raises(OutsideRootError):
        inside(roots.sources, "escape/secrets.env")


def test_a_path_inside_its_root_resolves_there(roots: BookPaths) -> None:
    assert manifest.kept_source(full_book(), roots) == (roots.sources.resolve() / f"{BOOK_ID}.epub")


# --- the slug -------------------------------------------------------------------------


def test_a_slug_is_the_title_made_safe(books: Path) -> None:
    assert manifest.choose_slug(books, "Der Prozeß: Roman!", BOOK_ID) == "der-proze-roman"


def test_a_title_with_nothing_slug_worthy_still_gets_a_name(books: Path) -> None:
    assert manifest.choose_slug(books, "《审判》", BOOK_ID) == "book"


def test_a_clash_appends_eight_characters_of_the_id(books: Path, roots: BookPaths) -> None:
    manifest.write(books / "der-prozess.json", replace(full_book(), id=OTHER_ID), roots)

    assert manifest.choose_slug(books, "Der Prozess", BOOK_ID) == f"der-prozess-{BOOK_ID[:8]}"


def test_the_same_book_keeps_its_slug(books: Path, roots: BookPaths) -> None:
    manifest.write(books / "der-prozess.json", full_book(), roots)

    assert manifest.choose_slug(books, "Der Prozess", BOOK_ID) == "der-prozess"


def test_an_unreadable_file_under_the_slug_is_a_clash(books: Path) -> None:
    (books / "der-prozess.json").write_text("not json", encoding="utf-8")

    assert manifest.choose_slug(books, "Der Prozess", BOOK_ID) == f"der-prozess-{BOOK_ID[:8]}"


def name_bytes(slug: str) -> int:
    return len(f"{slug}{manifest.MANIFEST_SUFFIX}".encode())


def test_a_long_title_is_cut_on_a_word_boundary(books: Path) -> None:
    title = " ".join(["word"] * 100)

    slug = manifest.choose_slug(books, title, BOOK_ID)

    assert slug.startswith("word-word-")
    assert set(slug.split("-")) == {"word"}
    assert name_bytes(f"{slug}-{BOOK_ID[:8]}") <= manifest.SLUG_NAME_BYTES


def test_a_long_word_is_cut_where_it_must_be(books: Path) -> None:
    slug = manifest.choose_slug(books, "a" * 300, BOOK_ID)

    assert slug == "a" * len(slug)
    assert name_bytes(f"{slug}-{BOOK_ID[:8]}") == manifest.SLUG_NAME_BYTES


def test_two_long_titles_sharing_their_start_get_two_slugs(books: Path, roots: BookPaths) -> None:
    first = manifest.choose_slug(books, "a" * 200 + " first", OTHER_ID)
    manifest.write(manifest.path_for(books, first), replace(full_book(), id=OTHER_ID), roots)

    second = manifest.choose_slug(books, "a" * 200 + " second", BOOK_ID)

    assert second == f"{first}-{BOOK_ID[:8]}"
    assert name_bytes(second) <= manifest.SLUG_NAME_BYTES


def test_a_book_under_a_slug_longer_than_the_cap_keeps_it(books: Path, roots: BookPaths) -> None:
    title = " ".join(["word"] * 40)
    uncapped = manifest.slugify(title)
    assert name_bytes(uncapped) > manifest.SLUG_NAME_BYTES
    manifest.write(books / f"{uncapped}.json", full_book(), roots)

    assert manifest.choose_slug(books, title, BOOK_ID) == uncapped


def test_a_book_under_an_uncapped_slug_with_its_id_keeps_it(books: Path, roots: BookPaths) -> None:
    title = " ".join(["word"] * 30)
    uncapped = manifest.slugify(title)
    manifest.write(books / f"{uncapped}.json", replace(full_book(), id=OTHER_ID), roots)
    manifest.write(books / f"{uncapped}-{BOOK_ID[:8]}.json", full_book(), roots)

    assert manifest.choose_slug(books, title, BOOK_ID) == f"{uncapped}-{BOOK_ID[:8]}"


def test_another_book_under_an_uncapped_slug_is_no_reason_to_take_it(
    books: Path, roots: BookPaths
) -> None:
    title = " ".join(["word"] * 40)
    manifest.write(
        books / f"{manifest.slugify(title)}.json", replace(full_book(), id=OTHER_ID), roots
    )

    slug = manifest.choose_slug(books, title, BOOK_ID)

    assert name_bytes(slug) <= manifest.SLUG_NAME_BYTES


@pytest.mark.parametrize("slug", ["../chill", "a/b", "Der-Prozess", "", "a..b", ".hidden"])
def test_a_slug_from_the_command_line_is_checked_before_it_is_a_path(
    books: Path, slug: str
) -> None:
    with pytest.raises(BookManifestError, match="slug"):
        manifest.path_for(books, slug)


# --- the roots ----------------------------------------------------------------------


def test_the_library_and_the_inbox_have_no_default() -> None:
    with pytest.raises(MissingSettingError) as raised:
        BookPaths.from_settings({}, Path("/srv/dw/secrets/.env"), environ={})

    assert raised.value.variables == ("DEADWAX_AUDIOBOOK_ROOT", "DEADWAX_AUDIOBOOK_INBOX")
    assert "/srv/dw/secrets/.env" in str(raised.value)
    assert "/mnt" not in str(raised.value)


def test_the_kept_sources_follow_a_moved_root() -> None:
    values = {"DEADWAX_AUDIOBOOK_ROOT": "/srv/books", "DEADWAX_AUDIOBOOK_INBOX": "/srv/inbox"}
    paths = BookPaths.from_settings(values, Path("env"), environ={})

    assert str(paths.sources) == "/srv/books-sources"


def test_a_relative_root_is_under_the_home() -> None:
    values = {"DEADWAX_AUDIOBOOK_ROOT": "books", "DEADWAX_AUDIOBOOK_INBOX": "inbox"}
    paths = BookPaths.from_settings(values, Path("env"), environ={"DEADWAX_HOME": "/srv/dw"})

    dw = Path("/srv/dw")
    assert paths == BookPaths(dw / "books", dw / "inbox", dw / "books-sources")


def test_every_root_is_read_from_the_example_env() -> None:
    example = (Path(__file__).parent.parent / "secrets" / ".env.example").read_text()
    for variable in (
        "DEADWAX_AUDIOBOOK_ROOT",
        "DEADWAX_AUDIOBOOK_INBOX",
        "DEADWAX_AUDIOBOOK_SOURCES",
    ):
        assert f"\n{variable}=" in example


# --- the text cache ----------------------------------------------------------------


SECTION = (
    Heading("Verhaftung"),
    Paragraph("Jemand mußte Josef K. verleumdet haben."),
    SceneBreak(),
    Paragraph("Die Köchin der Frau Grubach kam diesmal nicht."),
)


def test_a_section_is_one_block_per_line() -> None:
    assert textcache.render(SECTION) == (
        "# Verhaftung\n"
        "Jemand mußte Josef K. verleumdet haben.\n"
        "*\n"
        "Die Köchin der Frau Grubach kam diesmal nicht.\n"
    )


def test_a_section_reads_back_as_the_blocks_it_was_written_from(tmp_path: Path) -> None:
    cache = TextCache(tmp_path / "cache" / "books")

    path = cache.write(BOOK_ID, 3, SECTION)

    assert path == tmp_path / "cache" / "books" / BOOK_ID / "03.txt"
    assert cache.read(BOOK_ID, 3) == SECTION


def test_blank_lines_and_a_trailing_space_after_the_star_change_nothing() -> None:
    assert textcache.parse("# Verhaftung\n\nOne.\n* \n\nTwo.\n") == (
        Heading("Verhaftung"),
        Paragraph("One."),
        SceneBreak(),
        Paragraph("Two."),
    )


@pytest.mark.parametrize(
    "block",
    [
        Paragraph("# not a heading"),
        Paragraph("*"),
        Paragraph("two\nlines"),
        Paragraph("page\x0cbreak"),
        Paragraph("a\u2028b"),
        Paragraph("a\x85b"),
        Heading(""),
    ],
)
def test_a_block_that_would_not_read_back_as_itself_is_refused(block: textcache.Block) -> None:
    with pytest.raises(TextCacheError):
        textcache.render([block])


def test_a_bare_hash_is_a_paragraph_not_an_empty_heading() -> None:
    """What an owner types in edited/ must read as blocks the writer would accept."""
    blocks = textcache.parse("# \n#\n")

    assert blocks == (Paragraph("#"), Paragraph("#"))
    assert textcache.parse(textcache.render(blocks)) == blocks


def test_the_owners_edit_wins_and_survives_re_extraction(tmp_path: Path) -> None:
    cache = TextCache(tmp_path / "books")
    cache.write(BOOK_ID, 7, SECTION)
    edited = cache.edited_path(BOOK_ID, 7)
    edited.parent.mkdir()
    edited.write_text("# Verhaftung\nJemand musste Josef K. verleumdet haben.\n", encoding="utf-8")

    cache.write(BOOK_ID, 7, SECTION)

    assert cache.is_edited(BOOK_ID, 7)
    assert cache.read(BOOK_ID, 7) == (
        Heading("Verhaftung"),
        Paragraph("Jemand musste Josef K. verleumdet haben."),
    )
    assert edited == tmp_path / "books" / BOOK_ID / "edited" / "07.txt"


def test_the_digest_is_of_the_text_as_cached(tmp_path: Path) -> None:
    cache = TextCache(tmp_path)
    path = cache.write(BOOK_ID, 1, SECTION)

    assert textcache.digest(SECTION) == hashlib.sha256(path.read_bytes()).hexdigest()


@pytest.mark.parametrize("book_id", ["../../etc", "", BOOK_ID.upper()])
def test_a_book_id_is_checked_before_it_is_a_directory(tmp_path: Path, book_id: str) -> None:
    with pytest.raises(TextCacheError, match="id"):
        TextCache(tmp_path).read(book_id, 1)


def test_a_missing_section_is_an_error_not_an_empty_one(tmp_path: Path) -> None:
    with pytest.raises(TextCacheError, match="section 4"):
        TextCache(tmp_path).read(BOOK_ID, 4)


def test_the_caches_are_ignored_by_git() -> None:
    ignored = (Path(__file__).parent.parent / ".gitignore").read_text().splitlines()
    assert "cache/books/" in ignored
    assert "cache/tts/" in ignored


# --- Scenario: Playlist readers never see books -------------------------------------


BOOK_STEM = "a-book"


@dataclass(frozen=True)
class Shelf:
    """A manifests directory holding one playlist and, below it, one book."""

    manifests: Path
    book: Path
    opened: set[Path]


@pytest.fixture
def shelf(tmp_path: Path, roots: BookPaths, monkeypatch: pytest.MonkeyPatch) -> Shelf:
    """Every path a reader opens is recorded, however it opens it."""
    manifests = tmp_path / "manifests"
    playlist = Manifest(
        name="Chill",
        spotify_id=None,
        owner=None,
        snapshot_id=None,
        tracks=(
            Track(
                position=0,
                isrc="GBAYE6900522",
                spotify_id=None,
                title="Here Comes the Sun",
                artists=("The Beatles",),
                album=None,
                album_artist=None,
                duration_ms=185000,
                added_at=None,
            ),
        ),
    )
    playlist_manifest.write(manifests / "chill.json", playlist)
    book = manifests / "books" / f"{BOOK_STEM}.json"
    manifest.write(book, full_book(), roots)

    opened: set[Path] = set()
    for name in ("open", "read_text", "read_bytes"):
        original = getattr(Path, name)

        def spy(self: Path, *args: Any, _original: Any = original, **kwargs: Any) -> Any:
            opened.add(self.resolve())
            return _original(self, *args, **kwargs)

        monkeypatch.setattr(Path, name, spy)
    return Shelf(manifests, book.resolve(), opened)


def assert_only_the_playlist_was_read(shelf: Shelf) -> None:
    assert shelf.book not in shelf.opened
    assert (shelf.manifests / "chill.json").resolve() in shelf.opened


def test_render_never_reads_a_book(shelf: Shelf, tmp_path: Path) -> None:
    library = tmp_path / "library"
    library.mkdir()

    main(
        [
            "render",
            "--manifest-dir",
            str(shelf.manifests),
            "--library",
            str(library),
            "--banned",
            str(tmp_path / "banned.csv"),
        ]
    )

    assert_only_the_playlist_was_read(shelf)
    assert not (library / "Playlists" / f"{BOOK_STEM}.m3u8").exists()


def test_resolve_never_lists_a_book(
    shelf: Shelf, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Listing is resolve's whole say in which files it reads; MusicBrainz is never asked."""
    listed: list[Path] = []

    def resolve(paths: list[Path], **_: object) -> object:
        listed.extend(paths)
        raise MusicBrainzError("the test stops here")

    monkeypatch.setattr(resolve_runner, "resolve", resolve)

    # Listing is the question here, not where the commit would land.
    def no_repository(paths: list[Path]) -> None:
        return None

    monkeypatch.setattr(resolve_runner, "repository_for", no_repository)
    monkeypatch.setenv("MUSICBRAINZ_CONTACT", "deadwax-tests@example.com")

    main(
        [
            "resolve",
            "--manifest-dir",
            str(shelf.manifests),
            "--cache",
            str(tmp_path / "mb.sqlite"),
            "--env-file",
            str(tmp_path / "absent.env"),
        ]
    )

    assert [path.name for path in listed] == ["chill.json"]


def test_acquire_never_reads_a_book(shelf: Shelf) -> None:
    acquire_runner.requested_rows(shelf.manifests)

    assert_only_the_playlist_was_read(shelf)


def test_acquire_watch_is_not_started_by_a_book_commit(checkout: Path, roots: BookPaths) -> None:
    """The :(glob) pathspec: a bare manifests/*.json would match manifests/books/ too."""
    watched = Checkout(checkout / "manifests")
    before = git(checkout, "rev-parse", "HEAD")
    manifest.write(checkout / "manifests" / "books" / f"{BOOK_STEM}.json", full_book(), roots)
    git(checkout, "add", "manifests")
    git(checkout, "commit", "--quiet", "--message", f"narrate: {BOOK_STEM} extracted")

    assert not watched.touched(before, git(checkout, "rev-parse", "HEAD"))


def test_sync_never_reads_a_book(shelf: Shelf, tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    for stem in ("chill", BOOK_STEM):
        sync_state.path_for(state_dir, stem).write_text("{}", encoding="utf-8")

    synced = sync_cli._synced(shelf.manifests, state_dir)  # pyright: ignore[reportPrivateUsage]
    deletion._removals(shelf.manifests, frozenset({"isrc:GBAYE6900522"}))  # pyright: ignore[reportPrivateUsage]

    assert [path.name for path in synced] == ["chill.json"]
    assert_only_the_playlist_was_read(shelf)


def test_request_never_reads_a_book(shelf: Shelf) -> None:
    offered = request_playlists.listing(shelf.manifests)
    request_playlists.imported_from(shelf.manifests, "PLnothing")
    with pytest.raises(request_playlists.PlaylistGone):
        request_playlists.find(shelf.manifests, BOOK_STEM)

    assert [playlist.slug for playlist in offered] == ["chill"]
    assert_only_the_playlist_was_read(shelf)


def test_library_never_reads_a_book(shelf: Shelf) -> None:
    library_cli.read_recordings(shelf.manifests)

    assert_only_the_playlist_was_read(shelf)


def test_the_acquire_cli_never_lists_a_book(shelf: Shelf) -> None:
    args = argparse.Namespace(
        manifests=[],
        manifest_dir=shelf.manifests,
        selection=shelf.manifests / "none.txt",
        take_everything=True,
    )

    listed = acquire_cli.manifest_paths(args)

    assert listed is not None
    assert [path.name for path in listed] == ["chill.json"]


def test_request_never_copies_a_row_from_a_book(shelf: Shelf) -> None:
    chill = shelf.manifests / "chill.json"
    row = playlist_manifest.read(chill).tracks[0]

    request_playlists.held_elsewhere(chill, row, {"GBAYE6900522"})

    assert shelf.book not in shelf.opened


#: The modules that list playlist manifests. narrate is the one that may look below.
PLAYLIST_MODULES = ("acquire", "library", "render", "request", "resolve", "snapshot", "sync")
RECURSIVE_LISTING = re.compile(r"\.rglob\(|\.walk\(|os\.walk\(|glob\([^)]*\*\*")


def test_no_playlist_module_lists_manifests_recursively() -> None:
    """Every other listing site, pinned at once: render, the sync round, the sync's row
    copies, its play order, the acquire watch's render and the rest all glob one level.

    The library's own walks over the audio tree, and the walk over the kept Spotify
    exports for their genres (#223), are the recursive listings allowed: they open only
    audio, or only CSVs and zips, and never a manifest.
    """
    source = Path(__file__).parent.parent / "src" / "deadwax"
    found = [
        f"{path.relative_to(source)}:{number}: {line.strip()}"
        for module in PLAYLIST_MODULES
        for path in sorted((source / module).rglob("*.py"))
        for number, line in enumerate(path.read_text().splitlines(), start=1)
        if RECURSIVE_LISTING.search(line)
    ]

    allowed = ("library/layout.py:", "snapshot/exportify.py:")
    assert all(entry.startswith(allowed) for entry in found), found
