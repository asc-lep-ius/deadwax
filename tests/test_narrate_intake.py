"""A dropped audiobook taken in by the intake lane (#94, a slice of #67).

#67's Test Planning: a temporary git checkout, inbox and library. The intake is
driven an upload at a time, with no watch and no server: placing a book is
told to a ``landed`` list where the watch would want a scan.
"""

from __future__ import annotations

import errno
import hashlib
import logging
import os
from pathlib import Path

import pytest
from conftest import audiobook, git

from deadwax.narrate import dropped, lifecycle
from deadwax.narrate.commits import BookStore
from deadwax.narrate.dropped import TAG_CHARACTERS, describe
from deadwax.narrate.intake import DONE, REJECTED, Intake, IntakeError
from deadwax.narrate.paths import BookPaths
from deadwax.narrate.textcache import TextCache
from deadwax.sync.repository import Repository


class Inbox:
    """An intake over a temporary checkout, inbox, sources and library."""

    def __init__(self, checkout: Path, tmp_path: Path) -> None:
        self.checkout = checkout
        self.paths = BookPaths(
            root=tmp_path / "audiobooks", inbox=tmp_path / "inbox", sources=tmp_path / "sources"
        )
        self.paths.inbox.mkdir()
        self.store = BookStore(checkout / "manifests" / "books", self.paths, Repository(checkout))
        self.landed: list[Path] = []
        self.intake = Intake(
            self.store,
            TextCache(checkout / "cache" / "books"),
            engine=None,
            landed=self.landed.append,
        )

    def subjects(self) -> list[str]:
        return git(self.checkout, "log", "--format=%s").splitlines()

    def library(self) -> list[Path]:
        return sorted(path for path in self.paths.root.rglob("*") if path.is_file())


@pytest.fixture
def inbox(checkout: Path, tmp_path: Path) -> Inbox:
    return Inbox(checkout, tmp_path)


def test_tags_name_the_author_and_title(tmp_path: Path) -> None:
    upload = audiobook(tmp_path / "x.m4b", title="The Quiet Shore", author="B. Reader")
    assert describe(upload) == dropped.Described("The Quiet Shore", "B. Reader")


def test_a_file_with_no_tags_is_named_by_its_file_name_and_said(
    inbox: Inbox, caplog: pytest.LogCaptureFixture
) -> None:
    upload = audiobook(inbox.paths.inbox / "C. Teller - Far Hills.m4b")

    slug = inbox.intake.take(upload)

    assert slug is None
    book = inbox.store.read("far-hills")
    assert (book.kind, book.title, book.author) == ("audio", "Far Hills", "C. Teller")
    said = [r.getMessage() for r in caplog.records if "file name gave it" in r.getMessage()]
    assert said == [
        "C. Teller - Far Hills.m4b: no author and title in its tags, so its file name gave it"
    ]


def test_a_file_name_with_no_author_leaves_the_author_unknown(inbox: Inbox) -> None:
    upload = audiobook(inbox.paths.inbox / "far hills.m4b")

    inbox.intake.take(upload)

    book = inbox.store.read("far-hills")
    assert (book.title, book.author) == ("far hills", None)
    [placed] = inbox.library()
    assert placed.relative_to(inbox.paths.root).parts[0] == "Unknown author"


def test_hostile_tags_stay_inside_the_library(inbox: Inbox) -> None:
    upload = audiobook(
        inbox.paths.inbox / "book.m4b", title="../../" + "x" * 500, author="/etc/../.."
    )
    shared = upload.read_bytes()

    inbox.intake.take(upload)

    [placed] = inbox.library()
    assert placed.read_bytes() == shared
    assert placed.resolve().is_relative_to(inbox.paths.root.resolve())
    assert len(placed.relative_to(inbox.paths.root).parts) == 3
    [manifest] = inbox.store.directory.glob("*.json")
    assert len(inbox.store.read(manifest.stem).title or "") <= TAG_CHARACTERS


def test_the_same_audiobook_twice_is_set_aside(inbox: Inbox, tmp_path: Path) -> None:
    shared = audiobook(tmp_path / "x.m4b", title="Far Hills", author="C. Teller").read_bytes()
    (inbox.paths.inbox / "far-hills.m4b").write_bytes(shared)
    inbox.intake.take(inbox.paths.inbox / "far-hills.m4b")
    subjects = inbox.subjects()

    again = inbox.paths.inbox / "again.m4b"
    again.write_bytes(shared)
    inbox.intake.take(again)

    assert inbox.subjects() == subjects
    assert (inbox.paths.inbox / DONE / "again.m4b").read_bytes() == shared
    assert len(inbox.library()) == 1
    assert len(inbox.landed) == 1


def test_an_audiobook_recorded_but_never_placed_is_placed_when_uploaded_again(
    inbox: Inbox, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    shared = audiobook(tmp_path / "x.m4b", title="Far Hills", author="C. Teller").read_bytes()
    upload = inbox.paths.inbox / "far-hills.m4b"
    upload.write_bytes(shared)

    def crash(*args: object, **kwargs: object) -> Path:
        raise KeyboardInterrupt

    with monkeypatch.context() as patched:
        patched.setattr(dropped, "place", crash)
        with pytest.raises(KeyboardInterrupt):
            inbox.intake.take(upload)
    assert inbox.subjects()[0] == "narrate: far-hills kept"
    assert inbox.library() == []

    inbox.intake.take(upload)

    [placed] = inbox.library()
    assert placed.read_bytes() == shared
    assert not upload.exists()
    assert not (inbox.paths.inbox / DONE).exists()
    assert inbox.subjects()[0] == "narrate: far-hills kept"


def test_a_file_already_in_its_place_with_other_bytes_is_never_overwritten(
    inbox: Inbox, tmp_path: Path
) -> None:
    shared = audiobook(tmp_path / "x.m4b", title="Far Hills", author="C. Teller").read_bytes()
    book_id = hashlib.sha256(shared).hexdigest()
    folder = inbox.paths.root / "C. Teller" / f"Far Hills [{book_id[:8]}]"
    folder.mkdir(parents=True)
    (folder / "far-hills.m4b").write_bytes(b"someone else's")
    upload = inbox.paths.inbox / "far-hills.m4b"
    upload.write_bytes(shared)

    with pytest.raises(IntakeError, match="not overwritten"):
        inbox.intake.take(upload)

    assert (folder / "far-hills.m4b").read_bytes() == b"someone else's"
    assert upload.read_bytes() == shared


def test_across_disks_the_audiobook_is_copied_byte_identical(
    inbox: Inbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    upload = audiobook(inbox.paths.inbox / "far-hills.m4b", title="Far Hills", author="C. Teller")
    shared = upload.read_bytes()
    book_id = hashlib.sha256(shared).hexdigest()
    link = os.link

    def across_disks(source: str | Path, target: str | Path) -> None:
        """Every root on a disk of its own: only a link within one folder works."""
        if Path(source).parent != Path(target).parent:
            raise OSError(errno.EXDEV, "Invalid cross-device link")
        link(source, target)

    monkeypatch.setattr(os, "link", across_disks)
    inbox.intake.take(upload)

    [placed] = inbox.library()
    assert placed.read_bytes() == shared
    assert (inbox.paths.sources / f"{book_id}.m4b").read_bytes() == shared
    assert [p.name for p in placed.parent.iterdir()] == ["far-hills.m4b"]
    assert not upload.exists()


def test_a_dropped_audiobook_that_cannot_be_recorded_is_rejected(
    inbox: Inbox, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING)
    upload = audiobook(inbox.paths.inbox / "far-hills.m4b", title="Far Hills", author="C. Teller")
    shared = upload.read_bytes()

    def refuse(*args: object, **kwargs: object) -> str:
        raise dropped.PlacementError("refused for the test")

    monkeypatch.setattr(dropped, "keep_linked", refuse)
    inbox.intake.take(upload)

    assert (inbox.paths.inbox / REJECTED / "far-hills.m4b").read_bytes() == shared
    assert inbox.subjects() == ["initial"]
    assert inbox.library() == []


def test_a_long_upload_name_keeps_its_extension(inbox: Inbox) -> None:
    name = (
        "Brandon Sanderson - The Stormlight Archive, Book 4 - Rhythm of War (Unabridged), "
        "narrated by Michael Kramer and Kate Reading.m4b"
    )
    assert len(name.encode()) > 120
    upload = audiobook(inbox.paths.inbox / name, title="Rhythm of War", author="B. Sanderson")
    shared = upload.read_bytes()

    inbox.intake.take(upload)

    [placed] = inbox.library()
    assert placed.suffix == ".m4b"
    assert len(placed.name.encode()) <= 120
    assert placed.read_bytes() == shared


def test_the_owner_corrects_a_dropped_audiobooks_author(inbox: Inbox) -> None:
    upload = audiobook(inbox.paths.inbox / "Teller - Far Hills.m4b")
    inbox.intake.take(upload)
    path = inbox.store.path("far-hills")
    path.write_text(path.read_text().replace('"author": "Teller"', '"author": "C. Teller"'))

    commit = lifecycle.apply(
        inbox.store, TextCache(inbox.checkout / "cache" / "books"), "far-hills", engine=None
    )

    assert commit is not None
    book = inbox.store.read("far-hills")
    assert (book.author, book.state, book.kind) == ("C. Teller", "narrated", "audio")
    assert not inbox.store.repository.changed(path)
