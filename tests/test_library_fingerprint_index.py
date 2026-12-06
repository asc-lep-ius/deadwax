"""The fingerprint index acquire dedupes against, kept between runs (#58).

Reading every file's tags was 270 s over the 12,735-file library on a cold
cache. These tests count tag reads, since that is the cost being removed: a
file whose size and modification time are what the index last saw is not
opened again.
"""

from __future__ import annotations

import logging
import os
import shutil
import sqlite3
from contextlib import closing
from typing import TYPE_CHECKING

import pytest
from conftest import SILENT_OPUS

from deadwax.library import fingerprint_index, tagging

if TYPE_CHECKING:
    from collections.abc import Sequence
    from pathlib import Path


class Reads:
    """Every file whose tags were read, in order; ``read_field`` goes through here too.

    ``interrupt_at`` raises KeyboardInterrupt on that read, numbered from 1, as
    the download loop's watchdog interrupts a pass with SIGINT.
    """

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.paths: list[Path] = []
        self.interrupt_at: int | None = None
        original = tagging.read_fields

        def read_fields(path: Path, fields: Sequence[str]) -> dict[str, str] | None:
            self.paths.append(path)
            if len(self.paths) == self.interrupt_at:
                raise KeyboardInterrupt
            return original(path, fields)

        monkeypatch.setattr(tagging, "read_fields", read_fields)


@pytest.fixture
def reads(monkeypatch: pytest.MonkeyPatch) -> Reads:
    return Reads(monkeypatch)


def given_file(library: Path, name: str, printed: str | None) -> Path:
    path = library / f"{name}.opus"
    path.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(SILENT_OPUS, path)
    if printed is not None:
        tagging.write_fields(path, {tagging.FINGERPRINT_FIELD: printed})
    return path


def test_the_first_build_reads_every_file_and_the_next_reads_none(
    tmp_path: Path, reads: Reads
) -> None:
    cache = tmp_path / "cache" / "fingerprints.sqlite"
    files = [
        given_file(tmp_path / "library", "one", "AQADone"),
        given_file(tmp_path / "library", "two", "AQADtwo"),
    ]

    first = fingerprint_index.known(files, cache)
    reads.paths.clear()
    again = fingerprint_index.known(files, cache)

    assert first == again == {"AQADone": files[0], "AQADtwo": files[1]}
    assert reads.paths == []


def test_a_retagged_file_is_read_again(tmp_path: Path, reads: Reads) -> None:
    cache = tmp_path / "fingerprints.sqlite"
    one = given_file(tmp_path / "library", "one", "AQADone")
    two = given_file(tmp_path / "library", "two", "AQADtwo")
    fingerprint_index.known([one, two], cache)
    tagging.write_fields(two, {tagging.FINGERPRINT_FIELD: "AQADtwo-swapped-for-another-cut"})
    reads.paths.clear()

    found = fingerprint_index.known([one, two], cache)

    assert reads.paths == [two]
    assert found == {"AQADone": one, "AQADtwo-swapped-for-another-cut": two}


def test_a_file_touched_without_a_size_change_is_read_again(tmp_path: Path, reads: Reads) -> None:
    cache = tmp_path / "fingerprints.sqlite"
    one = given_file(tmp_path / "library", "one", "AQADone")
    fingerprint_index.known([one], cache)
    seen = one.stat()
    os.utime(one, ns=(seen.st_atime_ns, seen.st_mtime_ns + 1_000_000_000))
    reads.paths.clear()

    fingerprint_index.known([one], cache)

    assert reads.paths == [one]


def test_a_file_gone_from_the_library_is_forgotten(tmp_path: Path) -> None:
    cache = tmp_path / "fingerprints.sqlite"
    one = given_file(tmp_path / "library", "one", "AQADone")
    two = given_file(tmp_path / "library", "two", "AQADtwo")
    fingerprint_index.known([one, two], cache)
    two.unlink()

    assert fingerprint_index.known([one], cache) == {"AQADone": one}
    with closing(sqlite3.connect(cache)) as db:
        kept = [row[0] for row in db.execute("SELECT path FROM fingerprints")]
    assert kept == [str(one)]


def test_a_file_another_run_did_not_name_is_kept_while_it_exists(
    tmp_path: Path, reads: Reads
) -> None:
    """A run against another --library shares the default cache; it must not wipe it."""
    cache = tmp_path / "fingerprints.sqlite"
    one = given_file(tmp_path / "library", "one", "AQADone")
    elsewhere = given_file(tmp_path / "another-library", "two", "AQADtwo")
    fingerprint_index.known([one, elsewhere], cache)
    fingerprint_index.known([one], cache)
    reads.paths.clear()

    assert fingerprint_index.known([one, elsewhere], cache) == {
        "AQADone": one,
        "AQADtwo": elsewhere,
    }
    assert reads.paths == []


def test_a_file_with_no_fingerprint_is_not_read_again(tmp_path: Path, reads: Reads) -> None:
    cache = tmp_path / "fingerprints.sqlite"
    bare = given_file(tmp_path / "library", "bare", None)
    fingerprint_index.known([bare], cache)
    reads.paths.clear()

    assert fingerprint_index.known([bare], cache) == {}
    assert reads.paths == []


def test_the_first_file_holding_a_fingerprint_keeps_it(tmp_path: Path) -> None:
    """Two files of one audio resolve the same way on every run, cached or not."""
    cache = tmp_path / "fingerprints.sqlite"
    first = given_file(tmp_path / "library", "a", "AQADsame")
    second = given_file(tmp_path / "library", "b", "AQADsame")

    assert fingerprint_index.known([first, second], cache) == {"AQADsame": first}
    assert fingerprint_index.known([first, second], cache) == {"AQADsame": first}


def test_without_a_cache_every_file_is_read_every_time(tmp_path: Path, reads: Reads) -> None:
    one = given_file(tmp_path / "library", "one", "AQADone")

    fingerprint_index.known([one], None)
    fingerprint_index.known([one], None)

    assert reads.paths == [one, one]


def test_a_file_that_cannot_be_read_is_read_again_next_time(tmp_path: Path, reads: Reads) -> None:
    """Unreadable is not untagged: before #58 it lasted one run, and still does."""
    cache = tmp_path / "fingerprints.sqlite"
    broken = tmp_path / "library" / "broken.opus"
    broken.parent.mkdir(parents=True)
    broken.write_bytes(b"not an ogg stream")

    assert fingerprint_index.known([broken], cache) == {}
    assert fingerprint_index.known([broken], cache) == {}
    assert reads.paths == [broken, broken]


# --- a cache that fails is a cache, not a stop -------------------------------


@pytest.mark.parametrize("damage", ["garbage", "a directory where its folder goes"])
def test_a_cache_that_cannot_be_used_still_answers(
    tmp_path: Path, damage: str, caplog: pytest.LogCaptureFixture
) -> None:
    one = given_file(tmp_path / "library", "one", "AQADone")
    if damage == "garbage":
        cache = tmp_path / "fingerprints.sqlite"
        cache.write_bytes(b"this is not a database, just some bytes " * 100)
    else:
        (tmp_path / "taken").write_text("a file, so no directory can be made here")
        cache = tmp_path / "taken" / "fingerprints.sqlite"

    assert fingerprint_index.known([one], cache) == {"AQADone": one}
    assert str(cache) in caplog.text


@pytest.mark.skipif(os.geteuid() == 0, reason="root searches any directory")
def test_a_remembered_file_that_cannot_be_reached_is_forgotten_not_raised(
    tmp_path: Path,
) -> None:
    """A directory the user lost access to is skipped by the walk, and must not stop the run."""
    cache = tmp_path / "fingerprints.sqlite"
    one = given_file(tmp_path / "library", "one", "AQADone")
    hidden = given_file(tmp_path / "library" / "locked", "two", "AQADtwo")
    fingerprint_index.known([one, hidden], cache)
    hidden.parent.chmod(0)
    try:
        assert fingerprint_index.known([one], cache) == {"AQADone": one}
    finally:
        hidden.parent.chmod(0o755)


def test_a_cache_that_opens_but_cannot_be_written_still_answers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Another process holding the write lock: what was read is still the answer."""
    monkeypatch.setattr(fingerprint_index, "SECONDS_TO_WAIT_FOR_THE_CACHE", 0.05)
    cache = tmp_path / "fingerprints.sqlite"
    one = given_file(tmp_path / "library", "one", "AQADone")
    fingerprint_index.known([one], cache)
    two = given_file(tmp_path / "library", "two", "AQADtwo")
    with closing(sqlite3.connect(cache)) as holder:
        holder.execute("BEGIN IMMEDIATE")

        assert fingerprint_index.known([one, two], cache) == {"AQADone": one, "AQADtwo": two}
    assert f"the fingerprint cache {cache} cannot be written" in caplog.text


def test_a_locked_cache_is_waited_for_briefly_then_passed_over(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(fingerprint_index, "SECONDS_TO_WAIT_FOR_THE_CACHE", 0.05)
    cache = tmp_path / "fingerprints.sqlite"
    one = given_file(tmp_path / "library", "one", "AQADone")
    fingerprint_index.known([one], cache)
    two = given_file(tmp_path / "library", "two", "AQADtwo")
    with closing(sqlite3.connect(cache)) as holder:
        holder.execute("BEGIN EXCLUSIVE")

        assert fingerprint_index.known([one, two], cache) == {"AQADone": one, "AQADtwo": two}


def test_an_interrupted_fill_keeps_what_it_had_read(
    tmp_path: Path, reads: Reads, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The download loop's watchdog interrupts a pass; the next fill resumes."""
    monkeypatch.setattr(fingerprint_index, "ROWS_PER_COMMIT", 2)
    cache = tmp_path / "fingerprints.sqlite"
    files = [given_file(tmp_path / "library", f"{n:02}", f"AQAD{n}") for n in range(10)]
    reads.interrupt_at = 7

    with pytest.raises(KeyboardInterrupt):
        fingerprint_index.known(files, cache)
    reads.paths.clear()
    reads.interrupt_at = None
    found = fingerprint_index.known(files, cache)

    assert reads.paths == files[6:]
    assert found == {f"AQAD{n}": files[n] for n in range(10)}


def test_a_large_fill_says_so_before_it_starts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """So a transcript does not read a fill's silence as YouTube's."""
    monkeypatch.setattr(fingerprint_index, "ANNOUNCE_A_FILL_OF", 2)
    files = [given_file(tmp_path / "library", f"{n}", f"AQAD{n}") for n in range(3)]
    caplog.set_level(logging.INFO)

    fingerprint_index.known(files, tmp_path / "fingerprints.sqlite")

    assert "reading the fingerprint tags of 3 library file(s)" in caplog.text


def test_a_rewrite_that_leaves_the_fingerprint_carries_a_current_row(
    tmp_path: Path, reads: Reads
) -> None:
    cache = tmp_path / "cache" / "fingerprints.sqlite"
    path = given_file(tmp_path / "library", "one", "AQADone")
    fingerprint_index.known([path], cache)
    before = path.stat()
    tagging.write_lyrics(path, "A line nobody sang")

    fingerprint_index.carry([(path, before, path.stat())], cache)
    reads.paths.clear()

    assert fingerprint_index.known([path], cache) == {"AQADone": path}
    assert reads.paths == []


def test_a_row_stale_before_the_rewrite_is_left_to_be_read_again(
    tmp_path: Path, reads: Reads
) -> None:
    cache = tmp_path / "cache" / "fingerprints.sqlite"
    path = given_file(tmp_path / "library", "one", "AQADold")
    fingerprint_index.known([path], cache)
    tagging.write_fields(path, {tagging.FINGERPRINT_FIELD: "AQADnew"})
    before = path.stat()
    tagging.write_lyrics(path, "A line nobody sang")

    fingerprint_index.carry([(path, before, path.stat())], cache)
    reads.paths.clear()

    assert fingerprint_index.known([path], cache) == {"AQADnew": path}
    assert reads.paths == [path]


def test_carrying_into_no_cache_makes_none(tmp_path: Path) -> None:
    cache = tmp_path / "cache" / "fingerprints.sqlite"
    path = given_file(tmp_path / "library", "one", "AQADone")
    stat = path.stat()

    fingerprint_index.carry([(path, stat, stat)], cache)

    assert not cache.parent.exists()


def test_a_cache_in_a_directory_that_cannot_be_entered_is_passed_over(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    folder = tmp_path / "cache"
    cache = folder / "fingerprints.sqlite"
    path = given_file(tmp_path / "library", "one", "AQADone")
    fingerprint_index.known([path], cache)
    stat = path.stat()
    folder.chmod(0)
    try:
        if os.access(folder, os.X_OK):
            pytest.skip("this user enters any directory")
        fingerprint_index.carry([(path, stat, stat)], cache)
    finally:
        folder.chmod(0o755)

    assert "the fingerprint cache" in caplog.text
    assert "cannot be used" in caplog.text
