"""#29: ``deadwax sync --migrate`` hands the file-synced playlists over to the sync.

Navidrome is :class:`~fake_navidrome.FakeNavidrome`; a rendered playlist is
:meth:`FakeNavidrome.import_file`, the copy a scan makes of a ``.m3u8``, owned
and public as the owner's 76 were on 2026-10-29. The native calls are
shaped after 0.64.2's source and that day's live listing; the dry run against
the real server is the check that they still match it (see OWNER.md's
Handing over the file-synced playlists).
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from fake_navidrome import (
    SMOKESTACK,
    SMOKESTACK_KEY,
    SO_WHAT,
    TOMORROW,
    TOMORROW_KEY,
    VOICE_MEMO,
)
from test_sync_acceptance import playlist, pushed_chill, row

from deadwax.cli import main
from deadwax.command import EXIT_FAILURE, EXIT_OK
from deadwax.sync import state, subsonic
from deadwax.sync.subsonic import NativePlaylists, NavidromeError

if TYPE_CHECKING:
    import pytest
    from conftest import SyncRun


def migrate(run: SyncRun, *arguments: str) -> int:
    return main(
        [
            "sync",
            "--migrate",
            "--manifest-dir",
            str(run.manifests),
            "--library",
            str(run.library),
            "--env-file",
            str(run.env_file),
            "--state-dir",
            str(run.state_dir),
            *arguments,
        ]
    )


def rendered_chill(run: SyncRun, *entries: str) -> str:
    """Given chill.json, and the playlist Navidrome imported from its render."""
    run.commit_manifest("chill", playlist(row(SMOKESTACK_KEY), row(TOMORROW_KEY)))
    return run.server.import_file("chill.m3u8", entries or [SMOKESTACK, TOMORROW])


# --- The dry run -----------------------------------------------------------------


def test_the_dry_run_lists_each_change_and_makes_none(
    sync_run: SyncRun, caplog: pytest.LogCaptureFixture
) -> None:
    playlist_id = rendered_chill(sync_run)

    assert migrate(sync_run, "--dry-run") == EXIT_OK

    assert "hand over 'chill' to manifests/chill.json: 2 song(s) as its base" in caplog.text
    assert "1 to hand over, 0 duplicate(s) to delete, 0 refused" in caplog.text
    stored = sync_run.server.playlists[playlist_id]
    assert stored.synced
    assert stored.comment == "Auto-imported from 'chill.m3u8'"
    assert not any(call.startswith("PUT") for call in sync_run.server.calls)
    assert not state.path_for(sync_run.state_dir, "chill").exists()


def test_dry_run_belongs_to_the_migration_alone(sync_run: SyncRun) -> None:
    rendered_chill(sync_run)

    assert sync_run("chill", "--dry-run") == EXIT_FAILURE


# --- The handover ----------------------------------------------------------------


def test_a_handed_over_playlist_keeps_its_id_and_visibility_and_becomes_the_syncs(
    sync_run: SyncRun,
) -> None:
    playlist_id = rendered_chill(sync_run)
    before = sync_run.commits()

    assert migrate(sync_run) == EXIT_OK

    stored = sync_run.server.playlists[playlist_id]
    assert not stored.synced
    assert stored.public
    assert "deadwax:chill" in stored.comment.split()
    assert sync_run.server.find("deadwax:chill").id == playlist_id
    seeded = state.load(state.path_for(sync_run.state_dir, "chill"))
    assert seeded is not None
    assert seeded.pushed == (SMOKESTACK_KEY, TOMORROW_KEY)
    assert seeded.playlist_id == playlist_id
    assert sync_run.commits() == before


def test_the_first_round_trip_after_it_changes_nothing(sync_run: SyncRun) -> None:
    playlist_id = rendered_chill(sync_run)
    assert migrate(sync_run) == EXIT_OK
    before = sync_run.commits()

    assert sync_run() == EXIT_OK

    assert sync_run.commits() == before
    assert sync_run.server.entries(playlist_id) == [SMOKESTACK, TOMORROW]


def test_a_song_the_render_lacked_is_pushed_and_nothing_is_read_as_removed(
    sync_run: SyncRun,
) -> None:
    """A stale render, one song short: the base is the playlist, so the manifest is the edit."""
    playlist_id = rendered_chill(sync_run, SMOKESTACK)
    assert migrate(sync_run) == EXIT_OK
    before = sync_run.commits()

    assert sync_run() == EXIT_OK

    assert sync_run.server.entries(playlist_id) == [SMOKESTACK, TOMORROW]
    assert sync_run.commits() == before


def test_an_edit_made_in_tempus_after_it_lands_in_the_manifest(sync_run: SyncRun) -> None:
    playlist_id = rendered_chill(sync_run)
    assert migrate(sync_run) == EXIT_OK

    sync_run.server.edit(playlist_id, [TOMORROW])
    assert sync_run() == EXIT_OK

    assert sync_run.commits()[0] == "chore(manifests): chill +0 -1 from navidrome"


def test_a_failed_handover_takes_the_seeded_state_back(
    sync_run: SyncRun, monkeypatch: pytest.MonkeyPatch
) -> None:
    playlist_id = rendered_chill(sync_run)

    def refuse(self: NativePlaylists, playlist_id: str, comment: str) -> None:
        raise NavidromeError("HTTP 500")

    monkeypatch.setattr(NativePlaylists, "hand_over", refuse)

    assert migrate(sync_run) == EXIT_FAILURE

    assert sync_run.server.playlists[playlist_id].synced
    assert not state.path_for(sync_run.state_dir, "chill").exists()


def test_a_second_run_finds_nothing_left_to_do(
    sync_run: SyncRun, caplog: pytest.LogCaptureFixture
) -> None:
    rendered_chill(sync_run)
    assert migrate(sync_run) == EXIT_OK
    caplog.clear()

    assert migrate(sync_run) == EXIT_OK

    assert "0 to hand over, 0 duplicate(s) to delete, 0 refused" in caplog.text


# --- A manifest that already has its synced playlist -----------------------------


def test_the_file_synced_copy_of_a_synced_manifest_is_deleted(
    sync_run: SyncRun, caplog: pytest.LogCaptureFixture
) -> None:
    kept = pushed_chill(sync_run, row(SMOKESTACK_KEY))
    copy = sync_run.server.import_file("chill.m3u8", [SMOKESTACK])

    assert migrate(sync_run, "--dry-run") == EXIT_OK
    assert "delete 'chill': manifests/chill.json already has its synced playlist" in caplog.text
    assert copy in sync_run.server.playlists

    assert migrate(sync_run) == EXIT_OK

    assert copy not in sync_run.server.playlists
    assert sync_run.server.find("deadwax:chill").id == kept
    assert sync_run.server.entries(kept) == [SMOKESTACK]


# --- What is refused, and left as it is ------------------------------------------


def test_a_playlist_no_manifest_is_rendered_as_is_left_alone(
    sync_run: SyncRun, caplog: pytest.LogCaptureFixture
) -> None:
    rendered_chill(sync_run)
    stray = sync_run.server.import_file("mixtape.m3u8", [SO_WHAT])

    assert migrate(sync_run) == EXIT_FAILURE

    assert "leave 'mixtape' as it is: no manifest" in caplog.text
    assert sync_run.server.playlists[stray].synced
    assert not sync_run.server.find("deadwax:chill").synced


def test_another_accounts_playlist_is_left_alone(
    sync_run: SyncRun, caplog: pytest.LogCaptureFixture
) -> None:
    sync_run.commit_manifest("chill", playlist(row(SMOKESTACK_KEY)))
    theirs = sync_run.server.add_playlist(
        "chill",
        [SMOKESTACK],
        owner="friend",
        public=True,
        synced=True,
        path="/music/Playlists/chill.m3u8",
    )

    assert migrate(sync_run) == EXIT_FAILURE

    assert "it belongs to friend" in caplog.text
    assert sync_run.server.playlists[theirs].synced


def test_a_song_nothing_identifies_refuses_that_playlist(
    sync_run: SyncRun, caplog: pytest.LogCaptureFixture
) -> None:
    playlist_id = rendered_chill(sync_run, SMOKESTACK, VOICE_MEMO)

    assert migrate(sync_run) == EXIT_FAILURE

    assert "1 of its songs cannot be identified" in caplog.text
    assert sync_run.server.playlists[playlist_id].synced
    assert not state.path_for(sync_run.state_dir, "chill").exists()


def test_a_listing_that_misses_a_playlists_song_stops_the_migration(
    sync_run: SyncRun,
) -> None:
    playlist_id = rendered_chill(sync_run)
    sync_run.server.unlisted.add(TOMORROW)

    assert migrate(sync_run) == EXIT_FAILURE

    assert sync_run.server.playlists[playlist_id].synced


def test_the_migration_takes_no_manifest(sync_run: SyncRun) -> None:
    rendered_chill(sync_run)

    assert migrate(sync_run, "chill") == EXIT_FAILURE


# --- What the guards catch (review of #29) ----------------------------------------


def test_an_answer_that_did_not_end_the_file_sync_stops_and_a_rerun_finishes(
    sync_run: SyncRun, caplog: pytest.LogCaptureFixture
) -> None:
    playlist_id = rendered_chill(sync_run)
    sync_run.server.ignores_sync = True

    assert migrate(sync_run) == EXIT_FAILURE

    assert "answered with sync=True" in caplog.text
    assert sync_run.server.playlists[playlist_id].synced
    sync_run.server.ignores_sync = False
    assert migrate(sync_run) == EXIT_OK
    assert not sync_run.server.playlists[playlist_id].synced


def test_a_handover_the_server_applied_but_whose_answer_was_lost_keeps_its_state(
    sync_run: SyncRun, monkeypatch: pytest.MonkeyPatch
) -> None:
    playlist_id = rendered_chill(sync_run)
    applied = NativePlaylists.hand_over

    def lost(self: NativePlaylists, playlist_id: str, comment: str) -> None:
        applied(self, playlist_id, comment)
        raise NavidromeError("Navidrome: timed out")

    monkeypatch.setattr(NativePlaylists, "hand_over", lost)

    assert migrate(sync_run) == EXIT_FAILURE

    assert not sync_run.server.playlists[playlist_id].synced
    assert state.path_for(sync_run.state_dir, "chill").exists()
    before = sync_run.commits()
    assert sync_run() == EXIT_OK
    assert sync_run.commits() == before


def test_two_file_synced_playlists_rendered_from_one_manifest_are_both_refused(
    sync_run: SyncRun, caplog: pytest.LogCaptureFixture
) -> None:
    first = rendered_chill(sync_run)
    second = sync_run.server.import_file("chill.m3u8", [SMOKESTACK])

    assert migrate(sync_run) == EXIT_FAILURE

    assert "2 file-synced playlists are rendered from" in caplog.text
    assert sync_run.server.playlists[first].synced
    assert sync_run.server.playlists[second].synced


def test_another_accounts_file_of_the_same_name_does_not_block_the_owners(
    sync_run: SyncRun, caplog: pytest.LogCaptureFixture
) -> None:
    ours = rendered_chill(sync_run)
    sync_run.server.add_playlist(
        "chill",
        [SMOKESTACK],
        owner="friend",
        public=True,
        synced=True,
        path="/music/Playlists/chill.m3u8",
    )

    assert migrate(sync_run) == EXIT_FAILURE

    assert not sync_run.server.playlists[ours].synced
    assert "it belongs to friend" in caplog.text
    assert "rendered from" not in caplog.text


def test_a_sync_state_with_no_marked_playlist_is_refused(
    sync_run: SyncRun, caplog: pytest.LogCaptureFixture
) -> None:
    playlist_id = rendered_chill(sync_run)
    state.save(state.path_for(sync_run.state_dir, "chill"), state.State(pushed=(SMOKESTACK_KEY,)))

    assert migrate(sync_run) == EXIT_FAILURE

    assert "has a sync state but no playlist carrying its marker" in caplog.text
    assert sync_run.server.playlists[playlist_id].synced


def test_a_listing_as_long_as_was_asked_for_is_not_read_as_complete(
    sync_run: SyncRun, monkeypatch: pytest.MonkeyPatch
) -> None:
    playlist_id = rendered_chill(sync_run)
    monkeypatch.setattr(subsonic, "NATIVE_PLAYLIST_LIMIT", 1)

    assert migrate(sync_run) == EXIT_FAILURE

    assert sync_run.server.playlists[playlist_id].synced
