"""The scenarios #27 and #28 were specified in, end to end through ``deadwax sync --once``.

Navidrome is :class:`~fake_navidrome.FakeNavidrome`, answering the real client
over its transport seam; the checkout is a real git repository in a temp
directory. "Tempus" is :meth:`FakeNavidrome.edit`, which saves an edit the way
Tempus 4.26.1 does: by replacing the whole list. Signing in to Tempus and the
second account's refusal are the server's own behaviour, and are walked by hand
against a real server — see OWNER.md's Syncing with Navidrome section.
"""

from __future__ import annotations

import json
import re
from contextlib import contextmanager
from dataclasses import replace
from typing import TYPE_CHECKING

from conftest import git
from fake_navidrome import (
    BLUE_IN_GREEN,
    BLUE_IN_GREEN_KEY,
    BOSSA,
    BOSSA_KEY,
    LAYLA,
    LAYLA_KEY,
    LAYLA_MBID,
    OWNER,
    SMOKESTACK,
    SMOKESTACK_KEY,
    SO_WHAT,
    SO_WHAT_KEY,
    SPOONFUL_KEY,
    TOMORROW,
    TOMORROW_KEY,
    VOICE_MEMO,
)

from deadwax.command import EXIT_FAILURE, EXIT_OK
from deadwax.library import identity
from deadwax.snapshot import manifest
from deadwax.snapshot.manifest import Manifest, Track
from deadwax.snapshot.transport import SpotifyError
from deadwax.sync import state
from deadwax.sync.repository import Repository

if TYPE_CHECKING:
    from collections.abc import Generator

    import pytest
    from conftest import SyncRun

ROWS = {
    SMOKESTACK_KEY: ("Smokestack Lightning", ("Howlin' Wolf",), 191_000),
    TOMORROW_KEY: ("Tomorrow Never Knows", ("The Beatles",), 177_000),
    LAYLA_KEY: ("Layla", ("Derek and the Dominos",), 423_000),
    SO_WHAT_KEY: ("So What", ("Miles Davis",), 562_000),
    BLUE_IN_GREEN_KEY: ("Blue in Green", ("Miles Davis", "Bill Evans"), 337_000),
    SPOONFUL_KEY: ("Spoonful", ("Howlin' Wolf",), 170_000),
}
SPOTIFY_ADDED_AT = "2023-05-01T10:00:00Z"
STAMP = re.compile(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")


def row(key: str, position: int = 0) -> Track:
    title, artists, duration_ms = ROWS[key]
    return Track(
        position=position,
        isrc=key,
        spotify_id=f"sp{key}",
        title=title,
        artists=artists,
        album=None,
        album_artist=artists[0],
        duration_ms=duration_ms,
        added_at=SPOTIFY_ADDED_AT,
        musicbrainz_recording_id=LAYLA_MBID if key == LAYLA_KEY else None,
    )


def bossa(position: int = 0) -> Track:
    """A YouTube import: no ISRC, so its identity is the key derived from these fields."""
    return Track(
        position=position,
        isrc=None,
        spotify_id=None,
        title="bossa uh",
        artists=("potsu",),
        album=None,
        album_artist=None,
        duration_ms=132_000,
        added_at=SPOTIFY_ADDED_AT,
        youtube_id="MusicVideo1",
    )


def playlist(*tracks: Track, name: str = "chill") -> Manifest:
    renumbered = tuple(replace(track, position=position) for position, track in enumerate(tracks))
    return Manifest(name=name, spotify_id=None, owner=None, snapshot_id=None, tracks=renumbered)


def keys(run: SyncRun, stem: str = "chill") -> list[str | None]:
    document = manifest.read(manifest.path_for(run.manifests, stem))
    return [identity.key_for(track) for track in document.tracks]


def pushed_chill(run: SyncRun, *tracks: Track) -> str:
    """Given a manifest the sync has already pushed once. Returns the playlist's ID."""
    run.commit_manifest("chill", playlist(*tracks))
    assert run() == EXIT_OK
    return run.server.find("deadwax:chill").id


# --- Scenario: adding the playing song in Tempus lands in the manifest --------


def test_adding_the_playing_song_in_tempus_lands_in_the_manifest(sync_run: SyncRun) -> None:
    sync_run.commit_manifest("jazz", playlist(row(SO_WHAT_KEY), name="jazz"))
    playlist_id = pushed_chill(sync_run, row(SMOKESTACK_KEY), row(TOMORROW_KEY))
    before = sync_run.commits()

    sync_run.server.edit(playlist_id, [SMOKESTACK, TOMORROW, SO_WHAT])
    assert sync_run() == EXIT_OK

    assert keys(sync_run) == [SMOKESTACK_KEY, TOMORROW_KEY, SO_WHAT_KEY]
    assert sync_run.commits() == ["chore(manifests): chill +1 -0 from navidrome", *before]
    added = manifest.read(sync_run.manifests / "chill.json").tracks[-1]
    # Copied from the manifest that already held it, Spotify metadata and all,
    # and dated now rather than whenever it joined that other playlist.
    assert added.spotify_id == f"sp{SO_WHAT_KEY}"
    assert added.position == 2
    assert added.added_at is not None and STAMP.match(added.added_at)
    assert added.added_at != SPOTIFY_ADDED_AT


def test_the_commit_records_what_changed_and_nothing_else(sync_run: SyncRun) -> None:
    sync_run.commit_manifest("jazz", playlist(row(SO_WHAT_KEY), name="jazz"))
    playlist_id = pushed_chill(sync_run, row(SMOKESTACK_KEY))
    (sync_run.root / "notes.txt").write_text("an unrelated, unstaged edit\n")

    sync_run.server.edit(playlist_id, [SMOKESTACK, SO_WHAT])
    assert sync_run() == EXIT_OK

    body = git(sync_run.root, "log", "-1", "--format=%b")
    assert f"Miles Davis - So What [{SO_WHAT_KEY}]" in body
    assert git(sync_run.root, "show", "--name-only", "--format=", "HEAD") == "manifests/chill.json"
    assert "?? notes.txt" in git(sync_run.root, "status", "--porcelain")


def test_an_added_song_no_manifest_holds_is_built_from_its_tags(sync_run: SyncRun) -> None:
    playlist_id = pushed_chill(sync_run, row(SMOKESTACK_KEY))

    sync_run.server.edit(playlist_id, [SMOKESTACK, BLUE_IN_GREEN])
    assert sync_run() == EXIT_OK

    added = manifest.read(sync_run.manifests / "chill.json").tracks[-1]
    assert added.isrc == BLUE_IN_GREEN_KEY
    assert added.title == "Blue in Green"
    assert added.artists == ("Miles Davis", "Bill Evans")


# --- Scenario: removing and reordering are carried over -----------------------


def test_removing_and_reordering_are_carried_over(sync_run: SyncRun) -> None:
    playlist_id = pushed_chill(sync_run, row(SMOKESTACK_KEY), row(TOMORROW_KEY), row(LAYLA_KEY))

    sync_run.server.edit(playlist_id, [LAYLA, SMOKESTACK])
    assert sync_run() == EXIT_OK

    assert keys(sync_run) == [LAYLA_KEY, SMOKESTACK_KEY]
    assert sync_run.commits()[0] == "chore(manifests): chill +0 -1 from navidrome"
    assert "Order taken from the playlist." in git(sync_run.root, "log", "-1", "--format=%b")
    assert sync_run.server.entries(playlist_id) == [LAYLA, SMOKESTACK]


def test_a_reorder_alone_is_committed(sync_run: SyncRun) -> None:
    playlist_id = pushed_chill(sync_run, row(SMOKESTACK_KEY), row(TOMORROW_KEY))

    sync_run.server.edit(playlist_id, [TOMORROW, SMOKESTACK])
    assert sync_run() == EXIT_OK

    assert keys(sync_run) == [TOMORROW_KEY, SMOKESTACK_KEY]
    positions = [
        track.position for track in manifest.read(sync_run.manifests / "chill.json").tracks
    ]
    assert positions == [0, 1]


# --- The requested flag rides through the sync untouched (#53) ---------------


def test_a_version_three_manifest_is_written_back_as_four_and_nothing_else_moves(
    sync_run: SyncRun,
) -> None:
    """Scenario: older manifests still read and nothing else changes."""
    path = sync_run.commit_manifest("chill", playlist(row(SMOKESTACK_KEY), row(LAYLA_KEY)))
    stored = json.loads(path.read_text())
    stored["schema_version"] = 3
    path.write_text(json.dumps(stored, indent=2) + "\n", encoding="utf-8")
    git(sync_run.root, "commit", "--quiet", "--all", "--message", "as version 3")
    before = {row["isrc"]: row for row in stored["tracks"]}
    assert sync_run() == EXIT_OK
    playlist_id = sync_run.server.find("deadwax:chill").id

    sync_run.server.edit(playlist_id, [LAYLA, SMOKESTACK])
    assert sync_run() == EXIT_OK

    written = json.loads(path.read_text())
    assert written["schema_version"] == 4
    assert [t.requested for t in manifest.read(path).tracks] == [False, False]
    for after in written["tracks"]:
        assert {**after, "position": 0} == {**before[after["isrc"]], "position": 0}


def test_a_requested_row_stays_requested_through_a_reorder(sync_run: SyncRun) -> None:
    asked = replace(row(TOMORROW_KEY), requested=True)
    playlist_id = pushed_chill(sync_run, row(SMOKESTACK_KEY), asked)

    sync_run.server.edit(playlist_id, [TOMORROW, SMOKESTACK])
    assert sync_run() == EXIT_OK

    tracks = manifest.read(sync_run.manifests / "chill.json").tracks
    assert [(identity.key_for(t), t.requested) for t in tracks] == [
        (TOMORROW_KEY, True),
        (SMOKESTACK_KEY, False),
    ]


def test_a_song_added_in_tempus_is_not_a_request_whatever_it_was_copied_from(
    sync_run: SyncRun,
) -> None:
    """Only the phone's request marks a row: Tempus can only add what is already here."""
    asked = replace(row(SO_WHAT_KEY), requested=True)
    sync_run.commit_manifest("jazz", playlist(asked, name="jazz"))
    playlist_id = pushed_chill(sync_run, row(SMOKESTACK_KEY))

    sync_run.server.edit(playlist_id, [SMOKESTACK, SO_WHAT])
    assert sync_run() == EXIT_OK

    added = manifest.read(sync_run.manifests / "chill.json").tracks[-1]
    assert identity.key_for(added) == SO_WHAT_KEY
    assert added.requested is False


# --- Scenario: concurrent changes merge ---------------------------------------


def test_concurrent_changes_merge(sync_run: SyncRun) -> None:
    """The base is A B C. The phone removes B and adds D; the manifest gains E."""
    a, b, c = row(SMOKESTACK_KEY), row(TOMORROW_KEY), row(LAYLA_KEY)
    playlist_id = pushed_chill(sync_run, a, b, c)
    sync_run.server.edit(playlist_id, [SMOKESTACK, LAYLA, SO_WHAT])
    sync_run.commit_manifest("chill", playlist(a, b, c, row(BLUE_IN_GREEN_KEY)))

    assert sync_run() == EXIT_OK

    assert keys(sync_run) == [SMOKESTACK_KEY, LAYLA_KEY, SO_WHAT_KEY, BLUE_IN_GREEN_KEY]
    assert sync_run.server.entries(playlist_id) == [SMOKESTACK, LAYLA, SO_WHAT, BLUE_IN_GREEN]
    assert sync_run.commits()[0] == "chore(manifests): chill +1 -1 from navidrome"


def test_a_reorder_made_only_in_the_manifest_is_pushed(sync_run: SyncRun) -> None:
    playlist_id = pushed_chill(sync_run, row(SMOKESTACK_KEY), row(TOMORROW_KEY), row(LAYLA_KEY))
    sync_run.commit_manifest(
        "chill", playlist(row(LAYLA_KEY), row(SMOKESTACK_KEY), row(TOMORROW_KEY))
    )
    commits = sync_run.commits()

    assert sync_run() == EXIT_OK

    assert sync_run.server.entries(playlist_id) == [LAYLA, SMOKESTACK, TOMORROW]
    assert keys(sync_run) == [LAYLA_KEY, SMOKESTACK_KEY, TOMORROW_KEY]
    assert sync_run.commits() == commits


def test_when_both_sides_reorder_the_phones_order_wins(sync_run: SyncRun) -> None:
    playlist_id = pushed_chill(sync_run, row(SMOKESTACK_KEY), row(TOMORROW_KEY), row(LAYLA_KEY))
    sync_run.commit_manifest(
        "chill", playlist(row(LAYLA_KEY), row(SMOKESTACK_KEY), row(TOMORROW_KEY))
    )
    sync_run.server.edit(playlist_id, [TOMORROW, LAYLA, SMOKESTACK])

    assert sync_run() == EXIT_OK

    assert keys(sync_run) == [TOMORROW_KEY, LAYLA_KEY, SMOKESTACK_KEY]
    assert sync_run.server.entries(playlist_id) == [TOMORROW, LAYLA, SMOKESTACK]


# --- Losses are not edits ------------------------------------------------------


def test_a_song_whose_file_left_the_library_stays_in_the_manifest(
    sync_run: SyncRun, caplog: pytest.LogCaptureFixture
) -> None:
    """Navidrome drops a song whose file is gone from every playlist; nobody removed it."""
    playlist_id = pushed_chill(sync_run, row(SMOKESTACK_KEY), row(TOMORROW_KEY), row(LAYLA_KEY))
    commits = sync_run.commits()
    sync_run.library_file(TOMORROW_KEY).unlink()
    del sync_run.server.songs[TOMORROW]
    sync_run.server.edit(playlist_id, [SMOKESTACK, LAYLA])

    assert sync_run() == EXIT_OK

    assert keys(sync_run) == [SMOKESTACK_KEY, TOMORROW_KEY, LAYLA_KEY]
    assert sync_run.commits() == commits
    assert "while their file is missing from the library" in caplog.text
    assert "until the file is back:\n  1. Tomorrow Never Knows — The Beatles\n" in caplog.text
    assert sync_run.server.entries(playlist_id) == [SMOKESTACK, LAYLA]


def test_a_song_navidrome_no_longer_lists_is_not_removed_either(sync_run: SyncRun) -> None:
    """The file is on disk, but Navidrome lost it: a rescan, a mount, not the owner."""
    playlist_id = pushed_chill(sync_run, row(SMOKESTACK_KEY), row(TOMORROW_KEY), row(LAYLA_KEY))
    del sync_run.server.songs[TOMORROW]
    sync_run.server.edit(playlist_id, [SMOKESTACK, LAYLA])

    assert sync_run() == EXIT_OK

    assert keys(sync_run) == [SMOKESTACK_KEY, TOMORROW_KEY, LAYLA_KEY]


def test_a_removal_is_not_pushed_back_while_the_songs_file_is_missing(
    sync_run: SyncRun,
) -> None:
    """Navidrome still lists the song, the library index does not have its file.

    The manifest keeps the row, since only a file in the index makes a removal
    one. The playlist keeps the owner's removal: putting the song back would
    undo an edit somebody made on the phone, every round.
    """
    playlist_id = pushed_chill(sync_run, row(SMOKESTACK_KEY), row(TOMORROW_KEY), row(LAYLA_KEY))
    tomorrow = sync_run.library_file(TOMORROW_KEY)
    kept = tomorrow.read_bytes()
    tomorrow.unlink()
    sync_run.server.edit(playlist_id, [SMOKESTACK, LAYLA])

    assert sync_run() == EXIT_OK
    assert keys(sync_run) == [SMOKESTACK_KEY, TOMORROW_KEY, LAYLA_KEY]
    assert sync_run.server.entries(playlist_id) == [SMOKESTACK, LAYLA]

    assert sync_run() == EXIT_OK
    assert sync_run.server.entries(playlist_id) == [SMOKESTACK, LAYLA]

    # Downloaded again: the row the manifest kept is a row it can push.
    tomorrow.write_bytes(kept)
    assert sync_run() == EXIT_OK
    assert sync_run.server.entries(playlist_id) == [SMOKESTACK, TOMORROW, LAYLA]


def test_a_withheld_song_added_again_on_the_phone_stays_and_is_not_doubled(
    sync_run: SyncRun,
) -> None:
    playlist_id = pushed_chill(sync_run, row(SMOKESTACK_KEY), row(TOMORROW_KEY), row(LAYLA_KEY))
    sync_run.library_file(TOMORROW_KEY).unlink()
    sync_run.server.edit(playlist_id, [SMOKESTACK, LAYLA])
    assert sync_run() == EXIT_OK

    sync_run.server.edit(playlist_id, [SMOKESTACK, LAYLA, TOMORROW])
    assert sync_run() == EXIT_OK

    assert keys(sync_run) == [SMOKESTACK_KEY, LAYLA_KEY, TOMORROW_KEY]
    assert sync_run.server.entries(playlist_id) == [SMOKESTACK, LAYLA, TOMORROW]
    saved = state.load(state.path_for(sync_run.state_dir, "chill"))
    assert saved is not None and saved.withheld == ()


def test_a_library_with_no_files_is_refused_rather_than_read_as_every_file_gone(
    sync_run: SyncRun, caplog: pytest.LogCaptureFixture
) -> None:
    playlist_id = pushed_chill(sync_run, row(SMOKESTACK_KEY), row(TOMORROW_KEY), row(LAYLA_KEY))
    for path in sorted(sync_run.library.rglob("*"), reverse=True):
        path.unlink() if path.is_file() else path.rmdir()
    sync_run.server.edit(playlist_id, [SMOKESTACK, LAYLA])

    assert sync_run() == EXIT_FAILURE

    assert "no audio files under" in caplog.text
    assert keys(sync_run) == [SMOKESTACK_KEY, TOMORROW_KEY, LAYLA_KEY]
    assert sync_run.server.entries(playlist_id) == [SMOKESTACK, LAYLA]


def test_a_missing_manifest_is_reported_by_name(
    sync_run: SyncRun, caplog: pytest.LogCaptureFixture
) -> None:
    assert sync_run("nowhere") == EXIT_FAILURE

    assert "could not read" in caplog.text
    assert sync_run.server.calls == []


def test_a_playlist_that_answers_with_no_songs_is_refilled_not_emptied(
    sync_run: SyncRun, caplog: pytest.LogCaptureFixture
) -> None:
    playlist_id = pushed_chill(sync_run, row(SMOKESTACK_KEY), row(TOMORROW_KEY))
    path = sync_run.manifests / "chill.json"
    before, commits = path.read_bytes(), sync_run.commits()
    sync_run.server.edit(playlist_id, [])

    assert sync_run() == EXIT_OK

    assert path.read_bytes() == before
    assert sync_run.commits() == commits
    assert sync_run.server.entries(playlist_id) == [SMOKESTACK, TOMORROW]
    assert "answered with no songs" in caplog.text


def test_removing_more_than_half_waits_for_a_second_run_to_agree(
    sync_run: SyncRun, caplog: pytest.LogCaptureFixture
) -> None:
    playlist_id = pushed_chill(sync_run, row(SMOKESTACK_KEY), row(TOMORROW_KEY), row(LAYLA_KEY))
    path = sync_run.manifests / "chill.json"
    before, commits = path.read_bytes(), sync_run.commits()
    sync_run.server.edit(playlist_id, [LAYLA])

    assert sync_run() == EXIT_OK

    assert "more than half" in caplog.text
    assert path.read_bytes() == before
    assert sync_run.commits() == commits
    # Not pushed back over either: that would undo the removal it is waiting on.
    assert sync_run.server.entries(playlist_id) == [LAYLA]

    assert sync_run() == EXIT_OK

    assert keys(sync_run) == [LAYLA_KEY]
    assert sync_run.commits()[0] == "chore(manifests): chill +0 -2 from navidrome"
    saved = state.load(state.path_for(sync_run.state_dir, "chill"))
    assert saved is not None and saved.held is None


def test_a_large_removal_the_next_run_does_not_see_again_is_forgotten(sync_run: SyncRun) -> None:
    """One bad reading, then the playlist is back: nothing was lost, and no hold lingers."""
    playlist_id = pushed_chill(sync_run, row(SMOKESTACK_KEY), row(TOMORROW_KEY), row(LAYLA_KEY))
    sync_run.server.edit(playlist_id, [LAYLA])
    assert sync_run() == EXIT_OK

    sync_run.server.edit(playlist_id, [SMOKESTACK, TOMORROW, LAYLA])
    assert sync_run() == EXIT_OK
    sync_run.server.edit(playlist_id, [LAYLA])
    assert sync_run() == EXIT_OK

    assert keys(sync_run) == [SMOKESTACK_KEY, TOMORROW_KEY, LAYLA_KEY]


def test_removing_half_or_less_is_applied_at_once(sync_run: SyncRun) -> None:
    playlist_id = pushed_chill(sync_run, row(SMOKESTACK_KEY), row(TOMORROW_KEY))
    sync_run.server.edit(playlist_id, [TOMORROW])

    assert sync_run() == EXIT_OK

    assert keys(sync_run) == [TOMORROW_KEY]


def test_a_manifest_written_during_the_run_is_not_written_over(
    sync_run: SyncRun, caplog: pytest.LogCaptureFixture
) -> None:
    """A snapshot lands between the pull and the write. Its version wins this round."""
    playlist_id = pushed_chill(sync_run, row(SMOKESTACK_KEY), row(TOMORROW_KEY))
    sync_run.server.edit(playlist_id, [SMOKESTACK, TOMORROW, LAYLA])
    snapshot = playlist(row(SMOKESTACK_KEY), row(TOMORROW_KEY), row(SO_WHAT_KEY))

    def snapshot_lands() -> None:
        sync_run.commit_manifest("chill", snapshot)

    sync_run.server.before["getPlaylist"] = snapshot_lands

    assert sync_run() == EXIT_OK

    assert "changed on disk while this run was syncing it" in caplog.text
    assert keys(sync_run) == [SMOKESTACK_KEY, TOMORROW_KEY, SO_WHAT_KEY]
    assert sync_run.commits()[0] == "add chill"
    assert sync_run.server.entries(playlist_id) == [SMOKESTACK, TOMORROW, LAYLA]

    assert sync_run() == EXIT_OK

    assert keys(sync_run) == [SMOKESTACK_KEY, TOMORROW_KEY, LAYLA_KEY, SO_WHAT_KEY]
    assert sync_run.server.entries(playlist_id) == [SMOKESTACK, TOMORROW, LAYLA, SO_WHAT]


def test_a_song_requested_while_the_sync_waits_on_the_lock_is_not_written_over(
    sync_run: SyncRun, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The comparison is made once the manifest lock is held, never before it.

    So a request (#31) that held the lock first, and wrote and committed a row,
    is what the sync compares against: its row wins this round, and the next
    merges the playlist's edit on top of it.
    """
    playlist_id = pushed_chill(sync_run, row(SMOKESTACK_KEY), row(TOMORROW_KEY))
    sync_run.server.edit(playlist_id, [SMOKESTACK, TOMORROW, LAYLA])
    requested = playlist(row(SMOKESTACK_KEY), row(TOMORROW_KEY), row(SO_WHAT_KEY))
    held = Repository.lock

    @contextmanager
    def requested_first(self: Repository) -> Generator[None]:
        sync_run.commit_manifest("chill", requested)
        with held(self):
            yield

    monkeypatch.setattr(Repository, "lock", requested_first)

    assert sync_run() == EXIT_OK

    assert "changed on disk while this run was syncing it" in caplog.text
    assert keys(sync_run) == [SMOKESTACK_KEY, TOMORROW_KEY, SO_WHAT_KEY]
    assert sync_run.commits()[0] == "add chill"


# --- Scenario: a song not yet downloaded is never mistaken for a removal ------


def test_a_song_not_yet_downloaded_is_never_mistaken_for_a_removal(sync_run: SyncRun) -> None:
    playlist_id = pushed_chill(sync_run, row(SMOKESTACK_KEY), row(SPOONFUL_KEY), row(TOMORROW_KEY))
    before = sync_run.commits()

    assert sync_run.server.entries(playlist_id) == [SMOKESTACK, TOMORROW]
    assert sync_run() == EXIT_OK

    assert keys(sync_run) == [SMOKESTACK_KEY, SPOONFUL_KEY, TOMORROW_KEY]
    assert sync_run.commits() == before
    assert sync_run.server.entries(playlist_id) == [SMOKESTACK, TOMORROW]


def test_a_pending_row_keeps_its_neighbour_when_the_playlist_is_reordered(
    sync_run: SyncRun,
) -> None:
    playlist_id = pushed_chill(sync_run, row(SMOKESTACK_KEY), row(SPOONFUL_KEY), row(TOMORROW_KEY))

    sync_run.server.edit(playlist_id, [TOMORROW, SMOKESTACK])
    assert sync_run() == EXIT_OK

    assert keys(sync_run) == [TOMORROW_KEY, SMOKESTACK_KEY, SPOONFUL_KEY]


def test_pending_rows_are_named_in_the_report(
    sync_run: SyncRun, caplog: pytest.LogCaptureFixture
) -> None:
    pushed_chill(sync_run, row(SMOKESTACK_KEY), row(SPOONFUL_KEY))

    assert "1. Spoonful — Howlin' Wolf — not in Navidrome's library yet" in caplog.text


# --- Scenario: another account sees the playlist but cannot change it ---------


def test_the_pushed_playlist_is_public_ordinary_and_the_owners(sync_run: SyncRun) -> None:
    """Public, so another account sees it; the owner's, so only the owner may edit it.

    That the second account's edit is then refused is Navidrome's rule, not
    deadwax's — the fake keeps it, and the walk on a real server checks the real one.
    """
    pushed_chill(sync_run, row(SMOKESTACK_KEY))

    stored = sync_run.server.find("deadwax:chill")
    assert stored.public
    assert stored.owner == OWNER
    assert "createPlaylist" in sync_run.server.calls


def test_another_accounts_playlist_carrying_the_marker_is_not_the_manifests(
    sync_run: SyncRun,
) -> None:
    theirs = sync_run.server.add_playlist(
        "chill (mine)", [TOMORROW], owner="friend", comment="deadwax:chill", public=True
    )

    pushed_chill(sync_run, row(SMOKESTACK_KEY))

    assert sync_run.server.entries(theirs) == [TOMORROW]
    ours = [p for p in sync_run.server.playlists.values() if p.owner == OWNER]
    assert [p.entries for p in ours] == [[SMOKESTACK]]


# --- Scenario: Navidrome IDs never reach the manifest -------------------------


def test_navidrome_ids_never_reach_the_manifest(sync_run: SyncRun) -> None:
    sync_run.commit_manifest("jazz", playlist(row(SO_WHAT_KEY), name="jazz"))
    playlist_id = pushed_chill(sync_run, row(SMOKESTACK_KEY), row(TOMORROW_KEY))
    sync_run.server.edit(playlist_id, [TOMORROW, SO_WHAT])
    assert sync_run() == EXIT_OK

    written = (sync_run.manifests / "chill.json").read_text()
    for navidrome_id in [playlist_id, *sync_run.server.songs]:
        assert navidrome_id not in written


# --- Scenario: a wiped server is rebuilt from the manifest --------------------


def test_a_wiped_server_is_rebuilt_from_the_manifest(sync_run: SyncRun) -> None:
    pushed_chill(sync_run, row(TOMORROW_KEY), row(SMOKESTACK_KEY), row(SPOONFUL_KEY))
    path = sync_run.manifests / "chill.json"
    before, commits = path.read_bytes(), sync_run.commits()

    sync_run.server.playlists.clear()
    assert sync_run() == EXIT_OK

    assert sync_run.server.find("deadwax:chill").entries == [TOMORROW, SMOKESTACK]
    assert path.read_bytes() == before
    assert sync_run.commits() == commits


def test_a_reencoded_playlist_id_is_found_again_by_its_marker(sync_run: SyncRun) -> None:
    """0.64.0 re-encoded every ID. The state's copy goes stale; the marker does not."""
    old_id = pushed_chill(sync_run, row(SMOKESTACK_KEY), row(TOMORROW_KEY))
    stored = sync_run.server.playlists.pop(old_id)
    stored.id = "0NewEncodedId000000000"
    sync_run.server.playlists[stored.id] = stored

    sync_run.server.edit(stored.id, [TOMORROW])
    assert sync_run() == EXIT_OK

    assert keys(sync_run) == [TOMORROW_KEY]
    assert len(sync_run.server.playlists) == 1
    saved = state.load(state.path_for(sync_run.state_dir, "chill"))
    assert saved is not None and saved.playlist_id == stored.id


# --- Identity: derived keys, and songs nothing can place ----------------------


def test_a_derived_key_row_is_pushed_through_the_native_path(sync_run: SyncRun) -> None:
    playlist_id = pushed_chill(sync_run, row(SMOKESTACK_KEY), bossa())

    assert sync_run.server.entries(playlist_id) == [SMOKESTACK, BOSSA]
    sync_run.server.edit(playlist_id, [BOSSA, SMOKESTACK])
    assert sync_run() == EXIT_OK
    assert keys(sync_run) == [BOSSA_KEY, SMOKESTACK_KEY]


def test_a_song_nothing_can_identify_is_reported_and_nothing_is_written(
    sync_run: SyncRun, caplog: pytest.LogCaptureFixture
) -> None:
    """A mapping failure is never a removal, and never a reason to push over the phone."""
    playlist_id = pushed_chill(sync_run, row(SMOKESTACK_KEY), row(TOMORROW_KEY))
    path = sync_run.manifests / "chill.json"
    before, commits = path.read_bytes(), sync_run.commits()

    sync_run.server.edit(playlist_id, [SMOKESTACK, VOICE_MEMO])
    assert sync_run() == EXIT_FAILURE

    assert "1. unknown artist - voice memo — no MusicBrainz ID" in caplog.text
    assert "neither written nor committed" in caplog.text
    assert path.read_bytes() == before
    assert sync_run.commits() == commits
    assert sync_run.server.entries(playlist_id) == [SMOKESTACK, VOICE_MEMO]


# --- Scenario: an audiobook part in a synced music playlist (#298) ------------

BOOK = "A. Writer/Made Up Book [0001]"


def road_trip(run: SyncRun) -> str:
    """A synced "Road Trip". Returns the playlist's ID."""
    run.commit_manifest(
        "road-trip", playlist(row(SMOKESTACK_KEY), row(TOMORROW_KEY), name="Road Trip")
    )
    assert run("road-trip") == EXIT_OK
    return run.server.find("deadwax:road-trip").id


def test_an_audiobook_part_in_a_music_playlist_is_named_as_one_and_nothing_moves(
    sync_run: SyncRun, caplog: pytest.LogCaptureFixture
) -> None:
    playlist_id = road_trip(sync_run)
    path = sync_run.manifests / "road-trip.json"
    before, commits = path.read_bytes(), sync_run.commits()
    part = sync_run.server.add_part(BOOK, "003 - The Third Chapter")
    writes = len(sync_run.server.writes)

    # Signed in to Tempus as the owner, add a chapter of a book to the playlist.
    sync_run.server.edit(playlist_id, [SMOKESTACK, part, TOMORROW])
    assert sync_run("road-trip") == EXIT_FAILURE

    assert path.read_bytes() == before
    assert sync_run.commits() == commits
    assert sync_run.server.entries(playlist_id) == [SMOKESTACK, part, TOMORROW]
    assert len(sync_run.server.writes) == writes  # nothing pushed
    assert "1. A. Writer - 003 - The Third Chapter — an audiobook part, not a song" in caplog.text
    assert "take each one out of the playlist in the app and the sync continues" in caplog.text
    assert "no MusicBrainz ID" not in caplog.text


def test_a_part_beside_a_song_nothing_identifies_keeps_the_songs_own_words(
    sync_run: SyncRun, caplog: pytest.LogCaptureFixture
) -> None:
    playlist_id = road_trip(sync_run)
    part = sync_run.server.add_part(BOOK, "001 - Opening")

    sync_run.server.edit(playlist_id, [SMOKESTACK, VOICE_MEMO, part])
    assert sync_run("road-trip") == EXIT_FAILURE

    assert "1. unknown artist - voice memo — no MusicBrainz ID" in caplog.text
    assert "2. A. Writer - 001 - Opening — an audiobook part, not a song" in caplog.text


def test_taking_the_part_out_again_lets_the_next_round_commit_a_reorder(
    sync_run: SyncRun,
) -> None:
    playlist_id = road_trip(sync_run)
    part = sync_run.server.add_part(BOOK, "003 - The Third Chapter")
    sync_run.server.edit(playlist_id, [SMOKESTACK, part, TOMORROW])
    assert sync_run("road-trip") == EXIT_FAILURE
    commits = sync_run.commits()

    sync_run.server.edit(playlist_id, [TOMORROW, SMOKESTACK])
    assert sync_run("road-trip") == EXIT_OK

    assert keys(sync_run, "road-trip") == [TOMORROW_KEY, SMOKESTACK_KEY]
    assert sync_run.commits() == ["chore(manifests): road-trip +0 -0 from navidrome", *commits]


def test_the_audiobook_library_is_listed_once_and_music_songs_sync_beside_it(
    sync_run: SyncRun,
) -> None:
    """Listed before anything is identified (#300), and an ISRC in the music library syncs."""
    playlist_id = road_trip(sync_run)
    sync_run.server.add_part(BOOK, "003 - The Third Chapter", isrc=BOOK_ISRC)
    sync_run.server.edit(playlist_id, [TOMORROW, SMOKESTACK])
    sync_run.server.calls.clear()

    assert sync_run("road-trip") == EXIT_OK

    assert sync_run.server.calls.count("getMusicFolders") == 1
    assert keys(sync_run, "road-trip") == [TOMORROW_KEY, SMOKESTACK_KEY]


# --- Scenario: an ISRC-tagged part in a synced music playlist (#300) ----------

#: A ``TSRC`` frame a publisher left in an audiobook file.
BOOK_ISRC = "DEZ652400017"


def test_an_isrc_tagged_part_in_a_music_playlist_is_refused_and_nothing_moves(
    sync_run: SyncRun, caplog: pytest.LogCaptureFixture
) -> None:
    playlist_id = road_trip(sync_run)
    path = sync_run.manifests / "road-trip.json"
    before, commits = path.read_bytes(), sync_run.commits()
    part = sync_run.server.add_part(BOOK, "003 - The Third Chapter", isrc=BOOK_ISRC)
    writes = len(sync_run.server.writes)

    # Signed in to Tempus as the owner, add a tagged chapter of a book to the playlist.
    sync_run.server.edit(playlist_id, [SMOKESTACK, part, TOMORROW])
    assert sync_run("road-trip") == EXIT_FAILURE

    assert path.read_bytes() == before
    assert sync_run.commits() == commits
    assert sync_run.server.entries(playlist_id) == [SMOKESTACK, part, TOMORROW]
    assert len(sync_run.server.writes) == writes
    assert "1. A. Writer - 003 - The Third Chapter — an audiobook part, not a song" in caplog.text
    assert "take each one out of the playlist in the app and the sync continues" in caplog.text


def test_every_tagged_part_in_a_refused_playlist_is_named(
    sync_run: SyncRun, caplog: pytest.LogCaptureFixture
) -> None:
    playlist_id = road_trip(sync_run)
    parts = [
        sync_run.server.add_part(BOOK, f"{n:03} - Chapter", isrc=f"DEZ65240{n:04}")
        for n in range(1, 4)
    ]

    sync_run.server.edit(playlist_id, [SMOKESTACK, *parts])
    assert sync_run("road-trip") == EXIT_FAILURE

    for position, n in enumerate(range(1, 4), start=1):
        assert f"{position}. A. Writer - {n:03} - Chapter — an audiobook part" in caplog.text


def test_a_part_sharing_a_rows_isrc_is_not_taken_for_that_row(
    sync_run: SyncRun, caplog: pytest.LogCaptureFixture
) -> None:
    """The part answers to "Tomorrow"'s ISRC; it is not "Tomorrow" all the same."""
    playlist_id = road_trip(sync_run)
    path = sync_run.manifests / "road-trip.json"
    before, commits = path.read_bytes(), sync_run.commits()
    part = sync_run.server.add_part(BOOK, "003 - The Third Chapter", isrc=TOMORROW_KEY)

    sync_run.server.edit(playlist_id, [SMOKESTACK, part])
    assert sync_run("road-trip") == EXIT_FAILURE

    assert "1. A. Writer - 003 - The Third Chapter — an audiobook part" in caplog.text
    assert path.read_bytes() == before
    assert sync_run.commits() == commits
    assert sync_run.server.entries(playlist_id) == [SMOKESTACK, part]


def test_a_part_whose_file_name_holds_a_key_is_refused_too(
    sync_run: SyncRun, caplog: pytest.LogCaptureFixture
) -> None:
    """No ISRC, but a bracketed key in its name: the derived tier is guarded as well."""
    playlist_id = road_trip(sync_run)
    path = sync_run.manifests / "road-trip.json"
    before = path.read_bytes()
    part = sync_run.server.add_part(BOOK, f"Opening [{BOSSA_KEY}]")
    for n in range(2, 4):  # the rest of the book, named as narrate names a part
        sync_run.server.add_part(BOOK, f"{n:03} - Chapter")

    sync_run.server.edit(playlist_id, [SMOKESTACK, part])
    assert sync_run("road-trip") == EXIT_FAILURE

    assert f"Opening [{BOSSA_KEY}] — an audiobook part" in caplog.text
    assert path.read_bytes() == before


def test_an_audiobook_library_that_cannot_be_listed_fails_the_round_loudly(
    sync_run: SyncRun, caplog: pytest.LogCaptureFixture
) -> None:
    """Which songs are parts cannot be told, so none is mapped: nothing moves."""
    playlist_id = road_trip(sync_run)
    path = sync_run.manifests / "road-trip.json"
    before, commits = path.read_bytes(), sync_run.commits()
    part = sync_run.server.add_part(BOOK, "003 - The Third Chapter", isrc=BOOK_ISRC)
    sync_run.server.edit(playlist_id, [SMOKESTACK, part, TOMORROW])

    def unreachable() -> None:
        raise SpotifyError("connection refused")

    sync_run.server.before["getMusicFolders"] = unreachable
    assert sync_run("road-trip") == EXIT_FAILURE

    assert "the audiobook library 'Audiobooks' could not be listed" in caplog.text
    assert path.read_bytes() == before
    assert sync_run.commits() == commits
    assert sync_run.server.entries(playlist_id) == [SMOKESTACK, part, TOMORROW]


def test_a_missing_audiobook_library_is_said_in_the_report_and_the_music_words_stay(
    sync_run: SyncRun, caplog: pytest.LogCaptureFixture
) -> None:
    with sync_run.env_file.open("a", encoding="utf-8") as env:
        env.write("DEADWAX_AUDIOBOOK_LIBRARY=Spoken Word\n")
    playlist_id = road_trip(sync_run)
    part = sync_run.server.add_part(BOOK, "003 - The Third Chapter")

    sync_run.server.edit(playlist_id, [SMOKESTACK, part])
    assert sync_run("road-trip") == EXIT_FAILURE

    assert "1. A. Writer - 003 - The Third Chapter — no MusicBrainz ID" in caplog.text
    assert "road-trip: Navidrome lists no library named 'Spoken Word'" in caplog.text
    assert "set DEADWAX_AUDIOBOOK_LIBRARY" in caplog.text
    assert caplog.text.count("no library named") == 1


def name_the_music_library_for_the_books(run: SyncRun) -> None:
    with run.env_file.open("a", encoding="utf-8") as env:
        env.write("DEADWAX_AUDIOBOOK_LIBRARY=Music Library\n")


def test_the_music_library_named_for_the_books_refuses_once_before_making_a_playlist(
    sync_run: SyncRun, caplog: pytest.LogCaptureFixture
) -> None:
    """A part is never mapped (#300), so this name would make every song one: refused."""
    name_the_music_library_for_the_books(sync_run)
    path = sync_run.commit_manifest(
        "road-trip", playlist(row(SMOKESTACK_KEY), row(TOMORROW_KEY), name="Road Trip")
    )
    before, commits = path.read_bytes(), sync_run.commits()

    assert sync_run("road-trip") == EXIT_FAILURE

    assert "'Music Library' is almost certainly the music library" in caplog.text
    assert "Set DEADWAX_AUDIOBOOK_LIBRARY" in caplog.text
    assert "audiobook part" not in caplog.text
    assert sync_run.server.writes == []
    assert path.read_bytes() == before
    assert sync_run.commits() == commits


def test_the_music_library_named_for_the_books_refuses_a_synced_round(
    sync_run: SyncRun, caplog: pytest.LogCaptureFixture
) -> None:
    playlist_id = road_trip(sync_run)
    sync_run.server.edit(playlist_id, [TOMORROW, SMOKESTACK])
    commits = sync_run.commits()
    name_the_music_library_for_the_books(sync_run)

    assert sync_run("road-trip") == EXIT_FAILURE

    assert "almost certainly the music library: 7 of its 8 song(s) have a key" in caplog.text
    assert "audiobook part" not in caplog.text
    assert sync_run.commits() == commits


def test_an_mbid_names_a_song_through_the_manifest_that_carries_it(sync_run: SyncRun) -> None:
    playlist_id = pushed_chill(sync_run, row(LAYLA_KEY), row(SMOKESTACK_KEY))

    assert sync_run.server.entries(playlist_id) == [LAYLA, SMOKESTACK]


# --- Misuse: the wrong checkout, and a run racing the phone -------------------


def test_the_sync_refuses_to_commit_on_a_feature_branch(
    sync_run: SyncRun, caplog: pytest.LogCaptureFixture
) -> None:
    sync_run.commit_manifest("chill", playlist(row(SMOKESTACK_KEY)))
    git(sync_run.root, "switch", "--quiet", "--create", "27-some-feature")

    assert sync_run() == EXIT_FAILURE

    assert "not the default branch master" in caplog.text
    assert sync_run.server.calls == []


def test_the_sync_refuses_with_something_staged(
    sync_run: SyncRun, caplog: pytest.LogCaptureFixture
) -> None:
    sync_run.commit_manifest("chill", playlist(row(SMOKESTACK_KEY)))
    (sync_run.root / "notes.txt").write_text("half-finished\n")
    git(sync_run.root, "add", "notes.txt")

    assert sync_run() == EXIT_FAILURE

    assert "staged changes (notes.txt)" in caplog.text
    assert sync_run.server.calls == []


def test_the_sync_refuses_a_manifest_with_uncommitted_edits(
    sync_run: SyncRun, caplog: pytest.LogCaptureFixture
) -> None:
    path = sync_run.commit_manifest("chill", playlist(row(SMOKESTACK_KEY)))
    manifest.write(path, playlist(row(SMOKESTACK_KEY), row(TOMORROW_KEY)))

    assert sync_run() == EXIT_FAILURE

    assert "has uncommitted changes" in caplog.text
    assert sync_run.server.calls == []


def test_a_playlist_edited_mid_run_is_not_pushed_over(
    sync_run: SyncRun, caplog: pytest.LogCaptureFixture
) -> None:
    playlist_id = pushed_chill(sync_run, row(SMOKESTACK_KEY))
    # The manifest gains a row by hand, so this run has something to push...
    sync_run.commit_manifest("chill", playlist(row(SMOKESTACK_KEY), row(TOMORROW_KEY)))
    saved = sync_run.state_dir / "chill.json"
    remembered = saved.read_bytes()

    # ...and the phone saves an edit between the pull and the push.
    def phone_edits_on_the_second_read() -> None:
        sync_run.server.before["getPlaylist"] = lambda: sync_run.server.edit(
            playlist_id, [SMOKESTACK, LAYLA]
        )

    sync_run.server.before["getPlaylist"] = phone_edits_on_the_second_read
    assert sync_run() == EXIT_OK

    assert "changed while this run was syncing it" in caplog.text
    assert sync_run.server.entries(playlist_id) == [SMOKESTACK, LAYLA]
    # The base is what this run pulled, which here is what was pushed before.
    assert saved.read_bytes() == remembered

    # Both sides appended a song since the base. The phone's comes first.
    assert sync_run() == EXIT_OK
    assert keys(sync_run) == [SMOKESTACK_KEY, LAYLA_KEY, TOMORROW_KEY]
    assert sync_run.server.entries(playlist_id) == [SMOKESTACK, LAYLA, TOMORROW]


def test_an_edit_after_a_failed_push_is_not_undone_by_the_next_run(sync_run: SyncRun) -> None:
    """The commit landed and the push did not. The base must still move to what was pulled.

    Otherwise the next run diffs the playlist against the push before last, finds
    nothing changed, and pushes back the song the user has since taken out.
    """
    playlist_id = pushed_chill(sync_run, row(SMOKESTACK_KEY))
    # A manifest-side change, so the push after the merge differs from the pull...
    sync_run.commit_manifest("chill", playlist(row(SMOKESTACK_KEY), row(TOMORROW_KEY)))
    sync_run.server.edit(playlist_id, [SMOKESTACK, LAYLA])

    def connection_drops() -> None:
        raise SpotifyError("connection reset by peer")

    # ...and that push is the request that fails.
    sync_run.server.before["createPlaylist"] = connection_drops
    assert sync_run() == EXIT_FAILURE
    assert keys(sync_run) == [SMOKESTACK_KEY, LAYLA_KEY, TOMORROW_KEY]

    sync_run.server.edit(playlist_id, [SMOKESTACK])
    assert sync_run() == EXIT_OK

    assert keys(sync_run) == [SMOKESTACK_KEY, TOMORROW_KEY]
    assert sync_run.server.entries(playlist_id) == [SMOKESTACK, TOMORROW]


def test_a_kept_copy_is_not_removed_a_second_time_after_a_race(sync_run: SyncRun) -> None:
    playlist_id = pushed_chill(
        sync_run, row(SMOKESTACK_KEY), row(TOMORROW_KEY), row(SMOKESTACK_KEY)
    )
    sync_run.commit_manifest(
        "chill",
        playlist(row(SMOKESTACK_KEY), row(TOMORROW_KEY), row(SMOKESTACK_KEY), row(LAYLA_KEY)),
    )
    # One of the two copies is taken out in the app...
    sync_run.server.edit(playlist_id, [SMOKESTACK, TOMORROW])

    # ...and, while the run that commits that is about to push, the list is reordered.
    def phone_edits_on_the_second_read() -> None:
        sync_run.server.before["getPlaylist"] = lambda: sync_run.server.edit(
            playlist_id, [TOMORROW, SMOKESTACK]
        )

    sync_run.server.before["getPlaylist"] = phone_edits_on_the_second_read
    assert sync_run() == EXIT_OK
    assert keys(sync_run) == [SMOKESTACK_KEY, TOMORROW_KEY, LAYLA_KEY]

    assert sync_run() == EXIT_OK

    # One copy of Smokestack, still. Layla was never in the playlist, so it
    # stays behind Tomorrow, the row it followed in the manifest.
    assert keys(sync_run) == [TOMORROW_KEY, LAYLA_KEY, SMOKESTACK_KEY]
    assert sync_run.server.entries(playlist_id) == [TOMORROW, LAYLA, SMOKESTACK]


def test_a_manifest_side_change_is_pushed(sync_run: SyncRun) -> None:
    """A re-run snapshot is a change to the manifest, and the playlist made none."""
    playlist_id = pushed_chill(sync_run, row(SMOKESTACK_KEY), row(TOMORROW_KEY))
    sync_run.commit_manifest("chill", playlist(row(TOMORROW_KEY), row(LAYLA_KEY)))
    commits = sync_run.commits()

    assert sync_run() == EXIT_OK

    assert sync_run.server.entries(playlist_id) == [TOMORROW, LAYLA]
    assert keys(sync_run) == [TOMORROW_KEY, LAYLA_KEY]
    assert sync_run.commits() == commits


def test_a_playlist_this_checkout_never_pushed_is_not_guessed_at(
    sync_run: SyncRun, caplog: pytest.LogCaptureFixture
) -> None:
    sync_run.commit_manifest("chill", playlist(row(SMOKESTACK_KEY), row(TOMORROW_KEY)))
    playlist_id = sync_run.server.add_playlist(
        "chill", [SMOKESTACK], comment="deadwax:chill", public=True
    )

    assert sync_run() == EXIT_FAILURE

    assert "no record of pushing it" in caplog.text
    assert sync_run.server.entries(playlist_id) == [SMOKESTACK]


def test_a_playlist_matching_the_manifest_is_adopted_without_a_record(sync_run: SyncRun) -> None:
    """A run that died between creating the playlist and saving its state."""
    sync_run.commit_manifest("chill", playlist(row(SMOKESTACK_KEY), row(TOMORROW_KEY)))
    sync_run.server.add_playlist("chill", [SMOKESTACK, TOMORROW], comment="deadwax:chill")

    assert sync_run() == EXIT_OK

    saved = state.load(state.path_for(sync_run.state_dir, "chill"))
    assert saved is not None and saved.pushed == (SMOKESTACK_KEY, TOMORROW_KEY)


def test_a_short_song_listing_stops_the_run_before_it_pushes(
    sync_run: SyncRun, caplog: pytest.LogCaptureFixture
) -> None:
    playlist_id = pushed_chill(sync_run, row(SMOKESTACK_KEY), row(TOMORROW_KEY))
    sync_run.server.unlisted.add(TOMORROW)

    assert sync_run() == EXIT_FAILURE

    assert "listing is incomplete" in caplog.text
    assert sync_run.server.entries(playlist_id) == [SMOKESTACK, TOMORROW]


def test_the_state_file_records_what_was_pushed(sync_run: SyncRun) -> None:
    playlist_id = pushed_chill(sync_run, row(SMOKESTACK_KEY), row(SPOONFUL_KEY))

    document = json.loads((sync_run.state_dir / "chill.json").read_text())

    assert document == {
        "version": 2,
        "playlist_id": playlist_id,
        "pushed": [SMOKESTACK_KEY],
        "held": None,
        "withheld": [],
        "name": "chill",
    }


def test_a_version_1_state_file_still_reads(sync_run: SyncRun) -> None:
    """Written by #27's build. Nothing in it needs migrating; it just has no hold."""
    playlist_id = pushed_chill(sync_run, row(SMOKESTACK_KEY), row(TOMORROW_KEY))
    saved = sync_run.state_dir / "chill.json"
    saved.write_text(
        json.dumps(
            {"version": 1, "playlist_id": playlist_id, "pushed": [SMOKESTACK_KEY, TOMORROW_KEY]}
        )
    )

    sync_run.server.edit(playlist_id, [TOMORROW, SMOKESTACK])
    assert sync_run() == EXIT_OK

    assert keys(sync_run) == [TOMORROW_KEY, SMOKESTACK_KEY]
