"""Where narrate writes (#66's steps 7 and 8, sliced as #91): safe segments, own folders.

The segment and folder rules are tested directly; the scenarios narrate
through :mod:`fake_engines`, in the narrator tests' library, and a renamed book
(#116) once more through the real ffmpeg and tag reader where there is one.
"""

from __future__ import annotations

import json
import shutil
from dataclasses import replace
from typing import TYPE_CHECKING

import pytest
from fake_engines import encoded, tag_reader
from test_narrate_narrator import BOOK_ID, ENGINE, Library

from deadwax.narrate import layout, lifecycle
from deadwax.narrate.audio import FfmpegEncoder
from deadwax.narrate.layout import SEGMENT_BYTES, WRITING_PREFIX, LayoutError
from deadwax.narrate.manifest import CLASH_ID_LENGTH
from deadwax.narrate.narrator import BOOK_TAG

if TYPE_CHECKING:
    from pathlib import Path

OTHER_ID = "3c" * 32


@pytest.fixture
def library(checkout: Path, tmp_path: Path) -> Library:
    return Library(checkout, tmp_path)


def everything(under: Path) -> set[Path]:
    return {path for path in under.rglob("*") if path.is_file()}


def bytes_of(text: str) -> int:
    return len(text.encode("utf-8"))


# --- segments ----------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("../../musiclibrary/x", "musiclibraryx"),
        ("a/b\\c", "abc"),
        ("nul\x00here", "nulhere"),
        ("tab\tand\x1fbell\x7fc1\x85end", "tabandbellc1end"),
        (".hidden", "hidden"),
        ("...dots", "dots"),
        (". .hidden", "hidden"),
        (". . .", ""),
        (".\u00a0.x", "x"),
        (".", ""),
        ("..", ""),
        ("  /  ", ""),
        (None, ""),
    ],
)
def test_a_segment_carries_no_separator_control_character_or_leading_dot(
    raw: str | None, expected: str
) -> None:
    assert layout.segment(raw) == expected


def test_a_segment_is_nfc() -> None:
    decomposed = "Café Müller"

    assert layout.segment(decomposed) == "Café Müller"
    assert bytes_of(layout.segment(decomposed)) < bytes_of(decomposed)


def test_a_segment_is_cut_to_120_bytes_never_inside_a_character() -> None:
    cut = layout.segment("ü" * 200)

    assert bytes_of(cut) <= SEGMENT_BYTES
    assert cut == "ü" * (SEGMENT_BYTES // 2)
    assert layout.segment("x" + "€" * 100) == "x" + "€" * ((SEGMENT_BYTES - 1) // 3)


# --- folders and files -------------------------------------------------------


def test_an_author_that_sanitises_to_nothing_is_unknown(library: Library) -> None:
    book = library.store.read(library.extract([2], title="Book"))

    folder = layout.book_folder(replace(book, author="/.."), library.paths.root)

    assert folder.parent.name == layout.UNKNOWN_AUTHOR


def test_a_title_that_sanitises_to_nothing_is_the_source_file_name(library: Library) -> None:
    book = library.store.read(library.extract([2], title="../"))

    folder = layout.book_folder(book, library.paths.root)

    assert folder.name == f"quiet [{BOOK_ID[:CLASH_ID_LENGTH]}]"


def test_an_untitled_book_shared_from_the_phone_is_named_without_its_upload_stamp(
    library: Library,
) -> None:
    """#295: request stamps every shared file; the stamp is when, never what, it is."""
    shared = "20261206T101500Z-Some Paper.epub"
    slug = library.extract([2], title=None, name=shared)

    library.narrate(slug)

    book = library.store.read(slug)
    assert book.source.name == shared
    assert slug == "some-paper-epub"
    folder = layout.book_folder(book, library.paths.root)
    assert folder.name == f"Some Paper [{BOOK_ID[:CLASH_ID_LENGTH]}]"
    assert {encoded(path)["tags"]["album"] for path in everything(folder)} == {"Some Paper.epub"}


def test_two_long_titles_that_agree_on_their_first_120_bytes_get_two_folders(
    library: Library,
) -> None:
    title = "Book " + "€" * 100
    one = library.store.read(library.extract([2], title=title, book_id=BOOK_ID))
    two = library.store.read(library.extract([2], title=title, book_id=OTHER_ID))

    folders = {layout.book_folder(book, library.paths.root) for book in (one, two)}

    assert len(folders) == 2
    for folder in folders:
        assert bytes_of(folder.name) <= SEGMENT_BYTES
        assert folder.name.endswith("]")


def test_a_part_name_stays_within_120_bytes_while_it_is_written() -> None:
    name = layout.part_name(7, "Kapitel " + "ß" * 200)

    assert name.startswith("007 - Kapitel ")
    assert name.endswith(layout.PART_SUFFIX)
    assert bytes_of(WRITING_PREFIX + name) <= SEGMENT_BYTES


def test_a_part_path_outside_the_root_is_refused(tmp_path: Path) -> None:
    root = tmp_path / "audiobooks"
    root.mkdir()

    with pytest.raises(LayoutError):
        layout.part_path(tmp_path / "elsewhere", root, 1, "x")


# --- the scenarios -----------------------------------------------------------


def test_a_title_that_tries_to_escape_writes_nothing_outside_the_root(
    library: Library, tmp_path: Path
) -> None:
    slug = library.extract([2, 2, 30], title="../../musiclibrary/x")
    outside = everything(tmp_path) - everything(library.paths.root)

    library.narrate(slug)

    root = library.paths.root.resolve()
    written = everything(library.paths.root)
    assert written
    assert all(path.resolve().is_relative_to(root) for path in written)
    assert not (tmp_path / "musiclibrary").exists()
    after = everything(tmp_path) - written
    new = {path for path in after - outside if not path.is_relative_to(library.checkout)}
    assert new == set()


def test_two_books_with_one_author_and_title_get_two_folders(library: Library) -> None:
    one = library.extract([2, 2, 30], book_id=BOOK_ID)
    two = library.extract([2, 2, 30], book_id=OTHER_ID)
    library.narrate(one)
    library.narrate(two)
    theirs = {path: path.read_bytes() for path in library.files() if OTHER_ID[:8] in str(path)}

    library.narrate(one)

    folders = {path.parent for path in library.files()}
    assert len(folders) == 2
    assert len(theirs) == 2
    assert {path: path.read_bytes() for path in theirs} == theirs


def test_a_rerun_removes_only_this_books_stale_files(library: Library) -> None:
    slug = library.extract([2, 2, 30])
    library.narrate(slug)
    folder = next(iter(library.files())).parent
    ours = folder / "009 - An Old Boundary.opus"
    ours.write_text(json.dumps({"tags": {BOOK_TAG: BOOK_ID}}))
    abandoned = folder / f"{WRITING_PREFIX}004 - Half.opus"
    abandoned.write_text(json.dumps({"tags": {BOOK_TAG: BOOK_ID}}))
    untagged = folder / "cover.jpg"
    untagged.write_bytes(b"\xff\xd8 not a part")
    theirs = folder / "010 - Someone Else.opus"
    theirs.write_text(json.dumps({"tags": {BOOK_TAG: OTHER_ID}}))
    nested = folder / "extras" / "011 - Ours Too.opus"
    nested.parent.mkdir()
    nested.write_text(json.dumps({"tags": {BOOK_TAG: BOOK_ID}}))

    library.narrate(slug)

    assert not ours.exists()
    assert not abandoned.exists()
    assert untagged.read_bytes() == b"\xff\xd8 not a part"
    assert encoded(theirs)["tags"][BOOK_TAG] == OTHER_ID
    assert nested.exists()
    book = library.store.read(slug)
    assert all((library.paths.root / part.file).is_file() for part in book.parts)


def test_a_symlink_to_this_books_part_is_not_followed_into_a_removal(
    library: Library, tmp_path: Path
) -> None:
    slug = library.extract([2, 2, 30])
    library.narrate(slug)
    folder = next(iter(library.files())).parent
    elsewhere = tmp_path / "keep.opus"
    elsewhere.write_text(json.dumps({"tags": {BOOK_TAG: BOOK_ID}}))
    (folder / "link.opus").symlink_to(elsewhere)

    library.narrate(slug)

    assert (folder / "link.opus").is_symlink()
    assert elsewhere.exists()


# --- a renamed book (#116) ------------------------------------------------------


def retitled(library: Library, slug: str, **fields: str) -> None:
    """The owner's edit of the book's title or author, applied as ``narrate --apply`` does."""
    path = library.store.path(slug)
    document = json.loads(path.read_text(encoding="utf-8"))
    document.update(fields)
    path.write_text(json.dumps(document, indent=2, ensure_ascii=False) + "\n")
    assert lifecycle.apply(library.store, library.cache, slug, engine=ENGINE, environ={})


def ours_in(folder: Path) -> list[Path]:
    """Every file under ``folder`` tagged with this book's id."""
    if not folder.exists():
        return []
    return sorted(path for path in everything(folder) if tag_reader(BOOK_TAG)(path) == BOOK_ID)


def test_a_renamed_book_leaves_no_copy_behind(library: Library) -> None:
    slug = library.extract([2, 2, 30])
    library.narrate(slug)
    old = (library.paths.root / library.store.read(slug).parts[0].file).parent
    abandoned = old / f"{WRITING_PREFIX}002 - Half.opus"
    abandoned.write_text(json.dumps({"tags": {BOOK_TAG: BOOK_ID}}))

    retitled(library, slug, title="The Loud Book")
    library.narrate(slug)

    assert ours_in(old) == []
    assert not old.exists()
    assert old.parent.is_dir()
    new = library.paths.root / "A. Writer" / f"The Loud Book [{BOOK_ID[:8]}]"
    book = library.store.read(slug)
    assert {(library.paths.root / part.file).parent for part in book.parts} == {new.resolve()}
    assert {path.parent for path in library.files()} == {new}


def test_another_books_file_in_the_old_folder_is_untouched(library: Library) -> None:
    slug = library.extract([2, 2, 30])
    library.narrate(slug)
    old = (library.paths.root / library.store.read(slug).parts[0].file).parent
    theirs = old / "010 - Someone Else.opus"
    theirs.write_text(json.dumps({"tags": {BOOK_TAG: OTHER_ID}}))
    cover = old / "cover.jpg"
    cover.write_bytes(b"\xff\xd8 not a part")
    before = {path: path.read_bytes() for path in (theirs, cover)}

    retitled(library, slug, title="The Loud Book")
    library.narrate(slug)

    assert ours_in(old) == []
    assert {path: path.read_bytes() for path in before} == before
    assert sorted(old.iterdir()) == sorted(before)


def test_a_new_author_takes_the_emptied_author_folder_with_it(library: Library) -> None:
    slug = library.extract([2, 2, 30])
    library.narrate(slug)
    old_author = library.paths.root / "A. Writer"
    cleared: list[Path] = []
    library.cleared = cleared.append

    retitled(library, slug, author="B. Writer")
    library.narrate(slug)

    assert not old_author.exists()
    assert cleared == [library.paths.root.resolve()]
    assert {path.parent.parent.name for path in library.files()} == {"B. Writer"}


def test_an_old_author_folder_holding_another_book_stays(library: Library) -> None:
    slug = library.extract([2, 2, 30])
    two = library.extract([2, 2, 30], book_id=OTHER_ID, title="Another Book")
    library.narrate(slug)
    library.narrate(two)
    old = (library.paths.root / library.store.read(slug).parts[0].file).parent
    theirs = {path: path.read_bytes() for path in library.files() if OTHER_ID[:8] in str(path)}
    cleared: list[Path] = []
    library.cleared = cleared.append

    retitled(library, slug, author="B. Writer")
    library.narrate(slug)

    assert not old.exists()
    assert cleared == [old.parent.resolve()]
    assert {path: path.read_bytes() for path in theirs} == theirs


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="needs ffmpeg")
def test_a_renamed_book_read_by_its_real_tags_leaves_no_copy_behind(library: Library) -> None:
    from deadwax.narrate.narrator import BookNarrator

    slug = library.extract([1])

    def narrate() -> None:
        narrator = BookNarrator(library.paths.root, library.engine_for(rate=24000), FfmpegEncoder())
        lifecycle.narrate(library.store, library.cache, narrator, slug, engine=ENGINE)

    narrate()
    old = (library.paths.root / library.store.read(slug).parts[0].file).parent
    theirs = old / "cover.jpg"
    theirs.write_bytes(b"\xff\xd8 not a part")

    retitled(library, slug, title="The Loud Book")
    narrate()

    assert sorted(old.iterdir()) == [theirs]
    assert theirs.read_bytes() == b"\xff\xd8 not a part"
    book = library.store.read(slug)
    assert (library.paths.root / book.parts[0].file).parent.name == f"The Loud Book [{BOOK_ID[:8]}]"
