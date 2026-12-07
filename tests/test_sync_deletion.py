"""The scenarios #55 was specified in: deleting a song by adding it to a Delete playlist.

Rounds of ``deadwax sync --watch`` are driven one at a time, as in
``test_sync_watch.py``. "Tempus" is :class:`~fake_navidrome.FakeNavidrome`: the
owner adding a song to "Delete" is its ``create`` or ``edit`` of that playlist.
The library and the archive are temp directories beside each other, as
``<library>`` and ``<library>-archive`` are in a deployment.
"""

from __future__ import annotations

import csv
import io
from copy import deepcopy
from dataclasses import replace
from typing import TYPE_CHECKING

import pytest
from conftest import git
from fake_navidrome import (
    LAYLA,
    LAYLA_KEY,
    SMOKESTACK,
    SMOKESTACK_KEY,
    SO_WHAT,
    SO_WHAT_KEY,
    TOMORROW,
    TOMORROW_KEY,
    VOICE_MEMO,
)
from test_sync_acceptance import keys, row
from test_sync_watch import Watching, start_watching, watch_command

from deadwax.cli import build_parser, main
from deadwax.command import EXIT_FAILURE
from deadwax.library import archive, banned
from deadwax.sync import cli as sync_cli
from deadwax.sync import deletion
from deadwax.sync.audiobooks import AudiobookLibrary

if TYPE_CHECKING:
    from pathlib import Path

    from conftest import SyncRun

SMOKESTACK_BYTES = b"OggS, the very bytes acquire wrote"
DELETED_SUBJECT = "chore(manifests): delete Smokestack Lightning \N{EM DASH} Howlin' Wolf"


@pytest.fixture
def watching(sync_run: SyncRun) -> Watching:
    return start_watching(sync_run)


def archive_root(run: SyncRun) -> Path:
    return archive.default_root(run.library)


def ban_rows(run: SyncRun) -> list[dict[str, str]]:
    path = run.root / banned.BANNED_NAME
    if not path.exists():
        return []
    return list(csv.DictReader(io.StringIO(path.read_text(encoding="utf-8"))))


def changed_in(run: SyncRun, commit: str = "HEAD") -> list[str]:
    return git(run.root, "show", "--name-only", "--format=", commit).splitlines()


def smokestack_in_a_and_b(watching: Watching) -> tuple[str, str, Path]:
    """Given "Smokestack Lightning" on disk and in the playlists "a" and "b"."""
    run = watching.run
    file = run.library_file(SMOKESTACK_KEY)
    file.write_bytes(SMOKESTACK_BYTES)
    a = watching.pushed("a", row(SMOKESTACK_KEY), row(TOMORROW_KEY))
    b = watching.pushed("b", row(LAYLA_KEY), row(SMOKESTACK_KEY))
    watching.round(after=0)
    return a, b, file


# --- Scenario: a song added to Delete is removed, banned and archived ----------


def test_a_song_added_to_delete_is_removed_banned_and_archived(watching: Watching) -> None:
    run = watching.run
    a, b, file = smokestack_in_a_and_b(watching)
    relative = file.relative_to(run.library)
    before = run.commits()

    queue = run.server.create("Delete", [SMOKESTACK])
    watching.round()

    assert keys(run, "a") == [TOMORROW_KEY]
    assert keys(run, "b") == [LAYLA_KEY]
    assert run.commits() == [DELETED_SUBJECT, *before]
    assert sorted(changed_in(run)) == ["banned.csv", "manifests/a.json", "manifests/b.json"]
    (ban,) = ban_rows(run)
    assert (ban["key"], ban["isrc"]) == (SMOKESTACK_KEY, SMOKESTACK_KEY)
    assert (ban["title"], ban["artists"]) == ("Smokestack Lightning", "Howlin' Wolf")
    assert ban["archived"] == relative.as_posix()
    assert ban["banned_at"]
    assert not file.exists()
    assert (archive_root(run) / relative).read_bytes() == SMOKESTACK_BYTES
    assert run.server.entries(queue) == []
    assert "startScan" in run.server.calls
    # The same round's round trips took it out of both playlists.
    assert run.server.entries(a) == [TOMORROW]
    assert run.server.entries(b) == [LAYLA]
    assert git(run.root, "status", "--porcelain") == ""


#: Layla under another ISRC: the release manifest "a" holds, carrying the MBID
#: Navidrome reads the song back as, while the file is named for LAYLA_KEY.
LAYLA_REISSUE = "GBUM70000001"


def layla_under_two_identities(watching: Watching) -> Path:
    """Given Layla in "a" as the reissue's ISRC with its MBID, and in "b" as the file names it."""
    run = watching.run
    file = run.library_file(LAYLA_KEY)
    reissue = replace(row(LAYLA_KEY), isrc=LAYLA_REISSUE, spotify_id=f"sp{LAYLA_REISSUE}")
    bare = replace(row(LAYLA_KEY), musicbrainz_recording_id=None)
    watching.pushed("a", reissue, replace(row(TOMORROW_KEY), position=1))
    watching.pushed("b", bare)
    watching.round(after=0)
    return file


def test_a_song_under_two_identities_is_banned_and_removed_under_both(
    watching: Watching,
) -> None:
    run = watching.run
    file = layla_under_two_identities(watching)
    before = run.commits()

    run.server.create("Delete", [LAYLA])
    watching.round()

    assert keys(run, "a") == [TOMORROW_KEY]
    assert keys(run, "b") == []
    assert len(run.commits()) == len(before) + 1
    assert {ban["key"] for ban in ban_rows(run)} == {LAYLA_REISSUE, LAYLA_KEY}
    assert not file.exists()


def test_a_crash_after_a_two_identity_ban_is_finished_without_a_second_commit(
    sync_run: SyncRun, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The removal took out the row that mapped the MBID, so the resumed round sees fewer keys."""
    watching = start_watching(sync_run)
    file = layla_under_two_identities(watching)
    relative = file.relative_to(sync_run.library)
    queue = sync_run.server.create("Delete", [LAYLA])

    def dying(*arguments: object) -> Path:
        raise Crash

    with monkeypatch.context() as patched:
        patched.setattr(archive, "move", dying)
        with pytest.raises(Crash):
            watching.round()
    after_crash = sync_run.commits()

    start_watching(sync_run).round()

    assert sync_run.commits() == after_crash
    assert {ban["key"] for ban in ban_rows(sync_run)} == {LAYLA_REISSUE, LAYLA_KEY}
    assert (archive_root(sync_run) / relative).exists()
    assert sync_run.server.entries(queue) == []


def test_the_commit_says_what_was_removed_and_how_to_undo_it(watching: Watching) -> None:
    run = watching.run
    smokestack_in_a_and_b(watching)

    run.server.create("Delete", [SMOKESTACK])
    watching.round()

    body = git(run.root, "show", "--no-patch", "--format=%b", "HEAD")
    assert f"a:\n  Howlin' Wolf - Smokestack Lightning [{SMOKESTACK_KEY}]" in body
    assert f"b:\n  Howlin' Wolf - Smokestack Lightning [{SMOKESTACK_KEY}]" in body
    assert f"delete the {SMOKESTACK_KEY} row from banned.csv" in body


def test_the_ban_and_the_removal_are_committed_under_the_manifest_lock(
    watching: Watching, monkeypatch: pytest.MonkeyPatch
) -> None:
    """So a request (#31) cannot land a row between the read and the commit."""
    import fcntl

    from deadwax.sync.repository import LOCK_NAME, Repository

    run = watching.run
    smokestack_in_a_and_b(watching)
    committing = Repository.commit_files
    held: list[bool] = []

    def probing(self: Repository, paths: list[Path], subject: str, body: str) -> str:
        with (run.root / ".git" / LOCK_NAME).open("a") as other:
            try:
                fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                held.append(True)
            else:
                held.append(False)
        return committing(self, paths, subject, body)

    monkeypatch.setattr(Repository, "commit_files", probing)
    run.server.create("Delete", [SMOKESTACK])
    watching.round()

    assert held == [True]


def test_a_song_added_to_delete_since_the_round_read_it_stays_for_the_next(
    watching: Watching,
) -> None:
    run = watching.run
    smokestack_in_a_and_b(watching)
    queue = run.server.create("Delete", [SMOKESTACK])

    def adding_meanwhile() -> None:
        run.server.playlists[queue].entries.append(SO_WHAT)

    # The phone adds another between the round's reading of the queue, which
    # the library listing follows, and the reading just before it is cleared.
    run.server.before["search3"] = lambda: run.server.before.update(getPlaylist=adding_meanwhile)
    watching.round()

    assert run.server.entries(queue) == [SO_WHAT]
    assert keys(run, "a") == [TOMORROW_KEY]


def test_a_failed_commit_leaves_every_file_as_it_was(
    watching: Watching, caplog: pytest.LogCaptureFixture
) -> None:
    run = watching.run
    _, _, file = smokestack_in_a_and_b(watching)
    a_before = (run.manifests / "a.json").read_bytes()
    before = run.commits()
    git(run.root, "config", "commit.gpgsign", "true")
    git(run.root, "config", "gpg.program", str(run.root / "no-such-gpg"))

    queue = run.server.create("Delete", [SMOKESTACK])
    watching.round()

    assert (run.manifests / "a.json").read_bytes() == a_before
    assert not (run.root / banned.BANNED_NAME).exists()
    assert run.commits() == before
    assert git(run.root, "status", "--porcelain") == ""
    assert file.read_bytes() == SMOKESTACK_BYTES
    assert run.server.entries(queue) == [SMOKESTACK]
    assert "the 'Delete' playlist:" in caplog.text


# --- Scenario: the Delete playlist is never a playlist -------------------------


@pytest.mark.parametrize("name", ["Delete", "delete", " DELETE "])
def test_the_delete_playlist_is_never_adopted_or_pushed_to(watching: Watching, name: str) -> None:
    run = watching.run

    queue = run.server.create(name, [])
    watching.round(after=0)
    watching.round(after=600)

    assert sorted(path.name for path in run.manifests.iterdir()) == []
    assert run.server.writes == []
    assert run.server.playlists[queue].comment == ""
    assert "startScan" not in run.server.calls


def test_another_accounts_delete_playlist_is_not_read(watching: Watching) -> None:
    run = watching.run
    _, _, file = smokestack_in_a_and_b(watching)
    before = run.commits()

    run.server.add_playlist("Delete", [SMOKESTACK], owner="guest", public=True)
    watching.round()

    assert run.commits() == before
    assert file.exists()
    assert keys(run, "a") == [SMOKESTACK_KEY, TOMORROW_KEY]


def test_the_queue_is_named_by_the_setting(sync_run: SyncRun) -> None:
    # The command reads it from DEADWAX_DELETE_PLAYLIST: see the tests below.
    watching = start_watching(sync_run, delete_playlist="Bin")
    _, _, file = smokestack_in_a_and_b(watching)

    delete = sync_run.server.create("Delete", [])
    sync_run.server.create("Bin", [SMOKESTACK])
    watching.round()

    assert not file.exists()
    assert (sync_run.manifests / "delete.json").exists()
    assert sync_run.server.entries(delete) == []


def test_a_marked_playlist_called_delete_is_its_manifests_not_the_queue(
    watching: Watching, caplog: pytest.LogCaptureFixture
) -> None:
    """Adopted before #55 was deployed: it stays a playlist, and the owner is told."""
    run = watching.run
    run.library_file(SMOKESTACK_KEY).write_bytes(SMOKESTACK_BYTES)
    marked = watching.pushed("delete", row(SMOKESTACK_KEY))
    before = run.commits()

    watching.round(after=0)
    watching.round()

    assert run.commits() == before
    assert run.server.entries(marked) == [SMOKESTACK]
    assert run.library_file(SMOKESTACK_KEY).exists()
    assert caplog.text.count("carries a deadwax marker, so it is a manifest's playlist") == 1


# --- Scenario: a song that cannot be identified is left alone -----------------


def test_a_song_that_cannot_be_identified_is_left_in_delete(
    watching: Watching, caplog: pytest.LogCaptureFixture
) -> None:
    run = watching.run
    watching.pushed("a", row(TOMORROW_KEY))
    watching.round(after=0)
    before = run.commits()
    on_disk = sorted(path for path in run.library.rglob("*") if path.is_file())

    queue = run.server.create("Delete", [VOICE_MEMO])
    watching.round()
    watching.round(after=600)

    assert run.commits() == before
    assert not (run.root / banned.BANNED_NAME).exists()
    assert sorted(path for path in run.library.rglob("*") if path.is_file()) == on_disk
    assert not archive_root(run).exists()
    assert run.server.entries(queue) == [VOICE_MEMO]
    assert caplog.text.count("voice memo — no MusicBrainz ID a manifest carries") == 1


@pytest.mark.parametrize(
    "isrc",
    [None, TOMORROW_KEY],
    ids=["untagged", "tagged with a manifest row's ISRC (#300)"],
)
def test_an_audiobook_part_in_delete_stays_and_is_named_as_one(
    sync_run: SyncRun, caplog: pytest.LogCaptureFixture, isrc: str | None
) -> None:
    """#299: books cannot be deleted this way, and the report says so, once."""
    watching = start_watching(sync_run, audiobooks=AudiobookLibrary())
    run = watching.run
    watching.pushed("a", row(TOMORROW_KEY))
    watching.round(after=0)
    before = run.commits()
    on_disk = sorted(path for path in run.library.rglob("*") if path.is_file())

    part = run.server.add_part("A. Writer/Made Up Book [0001]", "001 - Opening", isrc=isrc)
    queue = run.server.create("Delete", [part])
    watching.round()
    watching.round(after=600)

    assert run.commits() == before
    assert not (run.root / banned.BANNED_NAME).exists()
    assert sorted(path for path in run.library.rglob("*") if path.is_file()) == on_disk
    assert not archive_root(run).exists()
    assert run.server.entries(queue) == [part]
    assert caplog.text.count(f"001 - Opening — {deletion.AUDIOBOOK_PART}") == 1
    assert "audiobooks cannot be deleted through this playlist" in deletion.AUDIOBOOK_PART
    assert deletion.UNIDENTIFIED not in caplog.text


def test_one_unidentifiable_song_does_not_hold_up_the_others(watching: Watching) -> None:
    run = watching.run
    _, _, file = smokestack_in_a_and_b(watching)

    queue = run.server.create("Delete", [VOICE_MEMO, SMOKESTACK])
    watching.round()

    assert not file.exists()
    assert run.server.entries(queue) == [VOICE_MEMO]


def test_a_song_whose_file_is_not_in_the_library_is_left_in_delete(
    watching: Watching, caplog: pytest.LogCaptureFixture
) -> None:
    """A ban with nothing archived could not be undone by moving the file back."""
    run = watching.run
    watching.pushed("a", row(SO_WHAT_KEY))
    run.library_file(SO_WHAT_KEY).unlink()
    before = run.commits()

    queue = run.server.create("Delete", [SO_WHAT])
    watching.round()

    assert run.commits() == before
    assert run.server.entries(queue) == [SO_WHAT]
    assert f"it is {SO_WHAT_KEY}, and no file under {run.library} holds it" in caplog.text


# --- Scenario: a mass delete waits for a second reading -------------------------


def many_songs(run: SyncRun, count: int) -> list[str]:
    """``count`` songs in the library and in Navidrome, each with an ISRC of its own."""
    ids: list[str] = []
    for number in range(count):
        song = deepcopy(run.server.songs[SMOKESTACK])
        isrc = f"QZTST26{number:05d}"
        song_id = f"many{number:018d}"
        song.update(id=song_id, title=f"Song {number}", isrc=[isrc])
        run.server.songs[song_id] = song
        path = run.library / "Various" / "Many" / f"Song {number} [{isrc}].opus"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(isrc.encode())
        ids.append(song_id)
    return ids


def test_more_than_twenty_at_once_wait_for_a_second_reading(
    watching: Watching, caplog: pytest.LogCaptureFixture
) -> None:
    run = watching.run
    ids = many_songs(run, deletion.MASS_DELETE + 1)
    before = run.commits()

    queue = run.server.create("Delete", ids)
    watching.round()

    assert run.commits() == before
    assert run.server.entries(queue) == ids
    assert not archive_root(run).exists()
    assert "21 songs are in the 'Delete' playlist at once, more than 20" in caplog.text

    watching.round()

    assert len(run.commits()) == len(before) + len(ids)
    assert len(ban_rows(run)) == len(ids)
    assert run.server.entries(queue) == []
    assert not (run.library / "Various").exists()


def test_a_mass_delete_that_changes_between_readings_waits_again(watching: Watching) -> None:
    run = watching.run
    ids = many_songs(run, deletion.MASS_DELETE + 2)
    before = run.commits()

    queue = run.server.create("Delete", ids[:-1])
    watching.round()
    run.server.edit(queue, ids)
    watching.round()

    assert run.commits() == before
    watching.round()
    assert len(ban_rows(run)) == len(ids)


def test_twenty_at_once_are_deleted_on_the_first_reading(watching: Watching) -> None:
    run = watching.run
    ids = many_songs(run, deletion.MASS_DELETE)

    run.server.create("Delete", ids)
    watching.round()

    assert len(ban_rows(run)) == deletion.MASS_DELETE


# --- Scenario: a crash midway is finished by the next round --------------------


class Crash(Exception):
    """The process dying at one exact step."""


def test_a_crash_before_the_file_moved_is_finished_without_a_second_commit(
    sync_run: SyncRun, monkeypatch: pytest.MonkeyPatch
) -> None:
    watching = start_watching(sync_run)
    _, _, file = smokestack_in_a_and_b(watching)
    relative = file.relative_to(sync_run.library)
    queue = sync_run.server.create("Delete", [SMOKESTACK])

    def dying(*arguments: object) -> Path:
        raise Crash

    with monkeypatch.context() as patched:
        patched.setattr(archive, "move", dying)
        with pytest.raises(Crash):
            watching.round()
    assert sync_run.commits()[0] == DELETED_SUBJECT
    assert file.exists()
    after_crash = sync_run.commits()

    restarted = start_watching(sync_run)
    restarted.round()

    assert sync_run.commits() == after_crash
    assert not file.exists()
    assert (archive_root(sync_run) / relative).read_bytes() == SMOKESTACK_BYTES
    assert sync_run.server.entries(queue) == []
    assert "startScan" in sync_run.server.calls


def test_a_crash_before_the_queue_was_cleared_is_finished_without_a_second_commit(
    sync_run: SyncRun, monkeypatch: pytest.MonkeyPatch
) -> None:
    watching = start_watching(sync_run)
    _, _, file = smokestack_in_a_and_b(watching)
    relative = file.relative_to(sync_run.library)
    queue = sync_run.server.create("Delete", [SMOKESTACK])

    def dying(*arguments: object) -> None:
        raise Crash

    with monkeypatch.context() as patched:
        patched.setattr(deletion, "_clear", dying)
        with pytest.raises(Crash):
            watching.round()
    after_crash = sync_run.commits()
    assert (archive_root(sync_run) / relative).exists()

    start_watching(sync_run).round()

    assert sync_run.commits() == after_crash
    assert (archive_root(sync_run) / relative).read_bytes() == SMOKESTACK_BYTES
    assert sync_run.server.entries(queue) == []


def test_a_file_in_both_places_is_left_for_a_person(
    watching: Watching, caplog: pytest.LogCaptureFixture
) -> None:
    run = watching.run
    _, _, file = smokestack_in_a_and_b(watching)
    copy = archive_root(run) / file.relative_to(run.library)
    copy.parent.mkdir(parents=True)
    copy.write_bytes(b"something else entirely")

    queue = run.server.create("Delete", [SMOKESTACK])
    watching.round()

    assert file.read_bytes() == SMOKESTACK_BYTES
    assert copy.read_bytes() == b"something else entirely"
    assert run.server.entries(queue) == [SMOKESTACK]
    assert "is already in the archive" in caplog.text


# --- Banned stays banned --------------------------------------------------------


def test_a_banned_song_added_back_to_a_playlist_is_not_carried_in(
    watching: Watching, caplog: pytest.LogCaptureFixture
) -> None:
    run = watching.run
    a, _, _ = smokestack_in_a_and_b(watching)
    run.server.create("Delete", [SMOKESTACK])
    watching.round()
    before = run.commits()

    # A copy some other checkout downloaded, added again in Tempus.
    run.server.edit(a, [TOMORROW, SMOKESTACK])
    watching.round()

    assert keys(run, "a") == [TOMORROW_KEY]
    assert run.commits() == before
    assert run.server.entries(a) == [TOMORROW]
    assert "are banned in banned.csv, deleted from the phone" in caplog.text
    assert SMOKESTACK_KEY in caplog.text


def test_a_banned_song_in_a_new_playlist_is_left_out_of_its_manifest(watching: Watching) -> None:
    run = watching.run
    smokestack_in_a_and_b(watching)
    run.server.create("Delete", [SMOKESTACK])
    watching.round()

    late_bus = run.server.create("Late bus", [SMOKESTACK, SO_WHAT])
    watching.round()
    watching.round()

    assert keys(run, "late-bus") == [SO_WHAT_KEY]
    assert run.server.entries(late_bus) == [SO_WHAT]


def test_a_malformed_ban_list_is_refused_loudly(
    watching: Watching, caplog: pytest.LogCaptureFixture
) -> None:
    run = watching.run
    a = watching.pushed("a", row(SMOKESTACK_KEY))
    path = run.root / banned.BANNED_NAME
    path.write_text(",".join(banned.FIELDS) + "\nnot-a-key,,,x,y,2026-10-30T00:00:00Z,\n")
    git(run.root, "add", str(path))
    git(run.root, "commit", "--quiet", "--message", "a broken ban")
    before = (run.manifests / "a.json").read_bytes()

    run.server.edit(a, [SMOKESTACK, SO_WHAT])
    watching.round()

    assert (run.manifests / "a.json").read_bytes() == before
    assert "banned.csv line 2: 'not-a-key' is not a deadwax identity" in caplog.text


# --- The command ----------------------------------------------------------------


def test_watch_refuses_an_archive_inside_the_library(sync_run: SyncRun) -> None:
    inside = sync_run.library / "Archive"
    with sync_run.env_file.open("a") as env:
        env.write(f"{deletion.ARCHIVE_ROOT_VARIABLE}={inside}\n")

    assert main(watch_command(sync_run)) == EXIT_FAILURE

    assert not inside.exists()


def test_the_queue_name_and_archive_root_are_read_from_the_env_file(
    sync_run: SyncRun, tmp_path: Path
) -> None:
    with sync_run.env_file.open("a") as env:
        env.write(f"{deletion.DELETE_PLAYLIST_VARIABLE}=Bin\n")
        env.write(f"{deletion.ARCHIVE_ROOT_VARIABLE}={tmp_path / 'elsewhere'}\n")

    queue = sync_cli.delete_queue(build_parser().parse_args(watch_command(sync_run)))

    assert queue is not None
    assert (queue.name, queue.archive_root) == ("Bin", tmp_path / "elsewhere")


def test_the_archive_defaults_to_beside_the_library(sync_run: SyncRun) -> None:
    queue = sync_cli.delete_queue(build_parser().parse_args(watch_command(sync_run)))

    assert queue is not None
    assert queue.name == deletion.DEFAULT_DELETE_PLAYLIST
    assert queue.archive_root == sync_run.library.parent / f"{sync_run.library.name}-archive"
