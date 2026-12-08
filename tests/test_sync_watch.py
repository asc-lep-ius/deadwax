"""``deadwax sync --watch``: every marked playlist kept in step, round after round.

Rounds are driven one at a time against :class:`~fake_navidrome.FakeNavidrome`
with a clock the test moves, so "within a minute" is a round thirty seconds
after the edit rather than a test that sleeps. The loop itself, and the signal
that ends it, are driven through the real command.
"""

from __future__ import annotations

import logging
import os
import signal
import threading
import time
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

import pytest
from conftest import git
from fake_navidrome import (
    BLUE_IN_GREEN,
    BLUE_IN_GREEN_KEY,
    LAYLA,
    LAYLA_KEY,
    OWNER,
    PASSWORD,
    SMOKESTACK,
    SMOKESTACK_KEY,
    SO_WHAT,
    SO_WHAT_KEY,
    TOMORROW,
    TOMORROW_KEY,
    URL,
    VOICE_MEMO,
)
from test_sync_acceptance import keys, playlist, row

from deadwax.cli import build_parser, main
from deadwax.command import EXIT_FAILURE, EXIT_OK
from deadwax.library import archive
from deadwax.snapshot.transport import SpotifyError
from deadwax.sync import audiobooks, deletion, imports
from deadwax.sync import cli as sync_cli
from deadwax.sync.audiobooks import AudiobookLibrary
from deadwax.sync.repository import Repository
from deadwax.sync.subsonic import Credentials, NativePaths, NavidromeError, Subsonic
from deadwax.sync.watch import FULL_CHECK_SECONDS, SCAN_CHECK_SECONDS, Watch

if TYPE_CHECKING:
    from conftest import SyncRun

    from deadwax.snapshot.jsonread import JsonObject
    from deadwax.snapshot.manifest import Track

INTERVAL = sync_cli.DEFAULT_INTERVAL_SECONDS


class Clock:
    def __init__(self) -> None:
        self.now = 1_000.0

    def __call__(self) -> float:
        return self.now


@dataclass(frozen=True)
class Watching:
    """A watch in progress: the checkout and server it syncs, and the clock it reads."""

    run: SyncRun
    watch: Watch
    clock: Clock

    def round(self, after: float = INTERVAL) -> None:
        self.clock.now += after
        self.watch.round()

    def pushed(self, stem: str, *tracks: Track) -> str:
        """A manifest the sync has made a playlist for. Returns the playlist's ID."""
        self.run.commit_manifest(stem, playlist(*tracks, name=stem))
        assert self.run(stem) == EXIT_OK
        return self.run.server.find(f"deadwax:{stem}").id


def start_watching(
    sync_run: SyncRun,
    delete_playlist: str = deletion.DEFAULT_DELETE_PLAYLIST,
    audiobooks: AudiobookLibrary | None = None,
) -> Watching:
    """A watch over ``sync_run``'s checkout and server, configured as the command does."""
    credentials = Credentials(URL, OWNER, PASSWORD)
    clock = Clock()
    watch = Watch(
        sync_run.manifests,
        server=Subsonic(credentials, sync_run.server),
        native=lambda: NativePaths(credentials, sync_run.server),
        repository=Repository.for_home(sync_run.root, sync_run.manifests),
        state_dir=sync_run.state_dir,
        library_root=sync_run.library,
        report=sync_cli.report,
        never_adopt=sync_cli.DEFAULT_NEVER_ADOPT,
        clock=clock,
        delete_queue=deletion.Queue(delete_playlist, archive.default_root(sync_run.library)),
        audiobooks=audiobooks,
    )
    return Watching(sync_run, watch, clock)


@pytest.fixture
def watching(sync_run: SyncRun) -> Watching:
    return start_watching(sync_run)


# --- Scenario: a phone edit reaches the manifest without anyone running a command


def test_a_phone_edit_reaches_its_manifest_within_a_minute(watching: Watching) -> None:
    run = watching.run
    watching.pushed("chill", row(SMOKESTACK_KEY))
    jazz = watching.pushed("jazz", row(SO_WHAT_KEY))
    watching.round(after=0)
    edited_at = watching.clock.now

    # Signed in to Tempus as the owner, add the playing song to a playlist.
    run.server.edit(jazz, [SO_WHAT, BLUE_IN_GREEN])
    watching.round()

    assert watching.clock.now - edited_at <= 60
    assert keys(run, "jazz") == [SO_WHAT_KEY, BLUE_IN_GREEN_KEY]
    assert run.commits()[0] == "chore(manifests): jazz +1 -0 from navidrome"
    assert keys(run, "chill") == [SMOKESTACK_KEY]


# --- An audiobook part in a watched music playlist (#298) ---------------------


def test_the_watch_names_audiobook_parts_listing_the_library_once_a_pass(
    sync_run: SyncRun, caplog: pytest.LogCaptureFixture
) -> None:
    watching = start_watching(sync_run, audiobooks=AudiobookLibrary())
    road = watching.pushed("road-trip", row(SMOKESTACK_KEY))
    jazz = watching.pushed("jazz", row(SO_WHAT_KEY))
    watching.round(after=0)
    first = sync_run.server.add_part("A. Writer/Made Up Book [0001]", "001 - Opening")
    second = sync_run.server.add_part("A. Writer/Made Up Book [0001]", "002 - Middle")
    sync_run.server.edit(road, [SMOKESTACK, first])
    sync_run.server.edit(jazz, [second, SO_WHAT])
    sync_run.server.calls.clear()
    before = sync_run.commits()

    watching.round()

    assert sync_run.server.calls.count("getMusicFolders") == 1
    assert "1. A. Writer - 001 - Opening — an audiobook part, not a song" in caplog.text
    assert "0. A. Writer - 002 - Middle — an audiobook part, not a song" in caplog.text
    assert sync_run.commits() == before
    assert keys(sync_run, "road-trip") == [SMOKESTACK_KEY]


def test_a_missing_audiobook_library_is_said_once_while_the_refusal_stands(
    sync_run: SyncRun, caplog: pytest.LogCaptureFixture
) -> None:
    watching = start_watching(sync_run, audiobooks=AudiobookLibrary("Spoken Word"))
    road = watching.pushed("road-trip", row(SMOKESTACK_KEY))
    watching.round(after=0)
    part = sync_run.server.add_part("A. Writer/Made Up Book [0001]", "001 - Opening")
    sync_run.server.edit(road, [SMOKESTACK, part])

    watching.round()
    watching.round(after=FULL_CHECK_SECONDS)

    assert caplog.text.count("no library named 'Spoken Word'") == 1
    assert "1. A. Writer - 001 - Opening — no MusicBrainz ID" in caplog.text


def test_a_row_added_to_a_manifest_reaches_its_playlist_on_the_next_round(
    watching: Watching,
) -> None:
    """What the request endpoint will do (#31): append a row, and commit it."""
    playlist_id = watching.pushed("chill", row(SMOKESTACK_KEY))
    watching.round(after=0)

    watching.run.commit_manifest("chill", playlist(row(SMOKESTACK_KEY), row(TOMORROW_KEY)))
    watching.round()

    assert watching.run.server.entries(playlist_id) == [SMOKESTACK, TOMORROW]


def test_a_large_removal_is_applied_by_the_next_round_that_agrees(watching: Watching) -> None:
    playlist_id = watching.pushed("chill", row(SMOKESTACK_KEY), row(TOMORROW_KEY), row(LAYLA_KEY))
    watching.round(after=0)

    watching.run.server.edit(playlist_id, [LAYLA])
    watching.round()
    assert keys(watching.run) == [SMOKESTACK_KEY, TOMORROW_KEY, LAYLA_KEY]

    watching.round()
    assert keys(watching.run) == [LAYLA_KEY]


# --- Misuse: polling hammers Navidrome -----------------------------------------


def test_a_round_where_nothing_changed_asks_navidrome_one_thing(watching: Watching) -> None:
    watching.pushed("chill", row(SMOKESTACK_KEY))
    watching.pushed("jazz", row(SO_WHAT_KEY))
    watching.round(after=0)
    watching.run.server.calls.clear()

    watching.round()

    assert watching.run.server.calls == ["getPlaylists"]


def test_a_moved_stamp_over_the_same_songs_costs_one_getplaylist(watching: Watching) -> None:
    """Which is also what the sync's own push looks like on the round after it."""
    playlist_id = watching.pushed("chill", row(SMOKESTACK_KEY))
    watching.round(after=0)
    watching.run.commit_manifest("chill", playlist(row(SMOKESTACK_KEY), row(TOMORROW_KEY)))
    watching.round()
    assert watching.run.server.entries(playlist_id) == [SMOKESTACK, TOMORROW]
    watching.run.server.calls.clear()

    watching.round()
    assert watching.run.server.calls == ["getPlaylists", "getPlaylist"]

    watching.round()
    assert watching.run.server.calls == ["getPlaylists", "getPlaylist", "getPlaylists"]


def test_a_reorder_that_leaves_changed_alone_is_found_by_the_full_check(
    watching: Watching,
) -> None:
    """Navidrome's own UI reorders without moving ``changed``; only the full list tells."""
    playlist_id = watching.pushed("chill", row(SMOKESTACK_KEY), row(TOMORROW_KEY))
    watching.round(after=0)

    watching.run.server.reorder_natively(playlist_id, [TOMORROW, SMOKESTACK])
    watching.round()
    assert keys(watching.run) == [SMOKESTACK_KEY, TOMORROW_KEY]

    watching.round(after=FULL_CHECK_SECONDS)
    assert keys(watching.run) == [TOMORROW_KEY, SMOKESTACK_KEY]


# --- A row that becomes pushable with neither side changing ------------------


def waiting_on(watching: Watching, song: str) -> tuple[str, JsonObject]:
    """A pushed playlist waiting on ``song``, past the watch's first check. Returns
    its ID and the song, for the test to land when it likes."""
    run = watching.run
    landing = run.server.songs.pop(song)
    playlist_id = watching.pushed("chill", row(SMOKESTACK_KEY), row(TOMORROW_KEY))
    watching.round(after=0)
    # The first check after a start counts as moved: a round trip, and nothing yet to push.
    watching.round()
    assert run.server.entries(playlist_id) == [SMOKESTACK]
    return playlist_id, landing


def test_the_check_after_a_scan_puts_the_song_in_its_playlist(
    watching: Watching, caplog: pytest.LogCaptureFixture
) -> None:
    """Scenario 2: the first ordinary round 120 s after the last check, not the full round."""
    run = watching.run
    playlist_id, tomorrow = waiting_on(watching, TOMORROW)
    caplog.clear()

    # acquire fetches it and Navidrome scans it in: neither the playlist nor
    # the manifest changes, but the scan answer does.
    run.server.songs[TOMORROW] = tomorrow
    run.server.scans_started += 1
    watching.round()
    watching.round()
    watching.round()
    assert run.server.entries(playlist_id) == [SMOKESTACK]

    watching.round()

    assert run.server.entries(playlist_id) == [SMOKESTACK, TOMORROW]
    assert (
        "waiting-playlist check: Navidrome's scan answer moved (count 7 -> 8, "
        "lastScan 2026-11-29T03:44:31Z -> 2026-11-29T03:44:39Z); 1 playlist(s) waiting "
        "on the library get a round trip: chill"
    ) in caplog.text
    assert caplog.text.index("waiting-playlist check") < caplog.text.index("pushed 2 song(s)")


def test_the_first_check_after_a_start_is_a_round_trip(
    watching: Watching, caplog: pytest.LogCaptureFixture
) -> None:
    run = watching.run
    tomorrow = run.server.songs.pop(TOMORROW)
    playlist_id = watching.pushed("chill", row(SMOKESTACK_KEY), row(TOMORROW_KEY))
    watching.round(after=0)

    run.server.songs[TOMORROW] = tomorrow
    watching.round()

    assert run.server.entries(playlist_id) == [SMOKESTACK, TOMORROW]
    assert "scan answer is the first this watch has read (count 8, lastScan" in caplog.text


def test_checks_are_at_least_120_s_apart_and_cheap_when_nothing_moved(
    watching: Watching,
) -> None:
    """Scenario 4."""
    run = watching.run
    waiting_on(watching, TOMORROW)
    run.server.calls.clear()

    watching.round()
    assert run.server.calls == ["getPlaylists"]
    run.server.calls.clear()

    watching.round(after=SCAN_CHECK_SECONDS - INTERVAL)

    assert run.server.calls == ["getPlaylists", "getScanStatus"]


def test_a_quiet_round_with_nothing_waiting_stays_one_request(watching: Watching) -> None:
    """Scenario 3: no playlist waits, so no check, however long since the last round."""
    watching.pushed("chill", row(SMOKESTACK_KEY))
    watching.round(after=0)
    watching.run.server.calls.clear()

    watching.round(after=SCAN_CHECK_SECONDS)

    assert watching.run.server.calls == ["getPlaylists"]


def test_a_scan_still_running_puts_the_round_trip_off_until_a_check_finds_it_ended(
    watching: Watching,
) -> None:
    run = watching.run
    playlist_id, tomorrow = waiting_on(watching, TOMORROW)

    # The song lands while the scan is still under way, and moves the answer then.
    run.server.scanning = True
    run.server.songs[TOMORROW] = tomorrow
    watching.round(after=SCAN_CHECK_SECONDS)
    assert run.server.entries(playlist_id) == [SMOKESTACK]

    run.server.scanning = False
    watching.round()
    assert run.server.entries(playlist_id) == [SMOKESTACK]

    watching.round(after=SCAN_CHECK_SECONDS - INTERVAL)
    assert run.server.entries(playlist_id) == [SMOKESTACK, TOMORROW]


def test_a_scan_status_that_fails_leaves_the_round_going_and_the_full_round_to_catch_it(
    watching: Watching, caplog: pytest.LogCaptureFixture
) -> None:
    run = watching.run
    playlist_id, tomorrow = waiting_on(watching, TOMORROW)
    jazz = watching.pushed("jazz", row(SO_WHAT_KEY))
    watching.round()

    def refuse() -> None:
        run.server.before["getScanStatus"] = refuse
        raise NavidromeError("Navidrome is restarting")

    run.server.before["getScanStatus"] = refuse
    run.server.songs[TOMORROW] = tomorrow
    run.server.edit(jazz, [SO_WHAT, BLUE_IN_GREEN])
    watching.round(after=SCAN_CHECK_SECONDS)
    watching.round(after=SCAN_CHECK_SECONDS)

    assert keys(run, "jazz") == [SO_WHAT_KEY, BLUE_IN_GREEN_KEY]
    assert run.server.entries(playlist_id) == [SMOKESTACK]
    assert caplog.text.count("could not read Navidrome's scan status") == 1

    watching.round(after=FULL_CHECK_SECONDS)
    assert run.server.entries(playlist_id) == [SMOKESTACK, TOMORROW]


def test_a_server_whose_scan_answer_never_moves_leaves_the_song_to_the_full_round(
    watching: Watching, caplog: pytest.LogCaptureFixture
) -> None:
    """The fallback: with no scan signal, waiting playlists cost what they did before #102."""
    run = watching.run
    run.server.scan_answer = {"count": 0}
    playlist_id, tomorrow = waiting_on(watching, TOMORROW)
    caplog.clear()
    caplog.set_level(logging.DEBUG, logger="deadwax.sync.watch")

    run.server.songs[TOMORROW] = tomorrow
    run.server.calls.clear()
    for _ in range(4):
        watching.round(after=SCAN_CHECK_SECONDS)
    assert run.server.entries(playlist_id) == [SMOKESTACK]
    assert "search3" not in run.server.calls
    assert "waiting-playlist check" not in caplog.text

    watching.round(after=FULL_CHECK_SECONDS)
    assert run.server.entries(playlist_id) == [SMOKESTACK, TOMORROW]
    assert "full round: comparing every playlist" in caplog.text


def test_the_full_round_lists_the_library_once_however_many_playlists_wait(
    watching: Watching,
) -> None:
    run = watching.run
    run.server.songs.pop(TOMORROW)
    run.server.songs.pop(BLUE_IN_GREEN)
    watching.pushed("chill", row(SMOKESTACK_KEY), row(TOMORROW_KEY))
    watching.pushed("jazz", row(SO_WHAT_KEY), row(BLUE_IN_GREEN_KEY))
    watching.round(after=0)
    run.server.calls.clear()

    watching.round(after=FULL_CHECK_SECONDS)

    assert run.server.calls.count("search3") == 1
    assert run.server.calls.count("getPlaylist") == 2


def test_a_withheld_song_whose_file_is_back_returns_in_the_full_round(
    watching: Watching,
) -> None:
    run = watching.run
    playlist_id = watching.pushed("chill", row(SMOKESTACK_KEY), row(TOMORROW_KEY))
    tomorrow = run.library_file(TOMORROW_KEY)
    tomorrow.unlink()
    watching.round(after=0)
    run.server.edit(playlist_id, [SMOKESTACK])
    watching.round()
    assert keys(run) == [SMOKESTACK_KEY, TOMORROW_KEY]
    assert run.server.entries(playlist_id) == [SMOKESTACK]

    tomorrow.touch()
    watching.round(after=FULL_CHECK_SECONDS)

    assert run.server.entries(playlist_id) == [SMOKESTACK, TOMORROW]


def test_rows_still_waiting_are_reported_once_not_every_full_round(
    watching: Watching, caplog: pytest.LogCaptureFixture
) -> None:
    """Hundreds of rows wait on the YouTube block; repeating them buries what matters."""
    run = watching.run
    run.server.songs.pop(TOMORROW)
    watching.pushed("chill", row(SMOKESTACK_KEY), row(TOMORROW_KEY))
    caplog.clear()

    watching.round(after=0)
    watching.round(after=FULL_CHECK_SECONDS)
    watching.round(after=FULL_CHECK_SECONDS)

    assert caplog.text.count("are in the manifest but not in the playlist") == 1
    assert caplog.text.count("already in sync") == 1


def test_a_change_to_what_is_waiting_is_reported_again(
    watching: Watching, caplog: pytest.LogCaptureFixture
) -> None:
    run = watching.run
    run.server.songs.pop(TOMORROW)
    layla = run.server.songs.pop(LAYLA)
    watching.pushed("chill", row(SMOKESTACK_KEY), row(TOMORROW_KEY), row(LAYLA_KEY))
    watching.round(after=0)
    caplog.clear()

    run.server.songs[LAYLA] = layla
    watching.round(after=FULL_CHECK_SECONDS)

    assert "pushed 2 song(s)" in caplog.text
    assert "1 track(s) are in the manifest but not in the playlist" in caplog.text


def test_a_song_nobody_can_identify_is_reported_once_while_it_stays(
    watching: Watching, caplog: pytest.LogCaptureFixture
) -> None:
    playlist_id = watching.pushed("chill", row(SMOKESTACK_KEY))
    watching.round(after=0)
    watching.run.server.edit(playlist_id, [SMOKESTACK, VOICE_MEMO])

    watching.round()
    watching.round(after=FULL_CHECK_SECONDS)

    assert caplog.text.count("could not be mapped to a deadwax identity") == 1


# --- What is watched, and what is left alone ----------------------------------


def test_only_manifests_with_a_marked_playlist_are_synced(
    watching: Watching, caplog: pytest.LogCaptureFixture
) -> None:
    """Making 76 playlists at once is #29's. Navidrome's import of a rendered file is no
    playlist the owner made, so it is not adopted either."""
    server = watching.run.server
    watching.run.commit_manifest("chill", playlist(row(SMOKESTACK_KEY)))
    doom = server.add_playlist(
        "doom", [LAYLA], comment="Auto-imported from 'Playlists/doom.m3u8'", synced=True
    )

    watching.round(after=0)

    assert server.writes == []
    assert server.entries(doom) == [LAYLA]
    assert "getPlaylist" not in server.calls
    assert "watching 0 playlist(s). 1 manifest(s)" in caplog.text


# --- A playlist imported from the phone is created without a shell (#77) ---------

IMPORTED_FROM = "PLimportedFromThePhone"


def imported(
    watching: Watching, stem: str, *tracks: Track, youtube_id: str = IMPORTED_FROM
) -> None:
    """What ``request`` leaves: a committed manifest from a playlist, and its note."""
    watching.run.commit_manifest(
        stem, replace(playlist(*tracks, name=stem), source="youtube", youtube_id=youtube_id)
    )
    imports.ask(imports.directory_in(watching.run.state_dir), stem, youtube_id)


def test_a_playlist_imported_from_the_phone_is_created_on_the_next_round(
    watching: Watching,
) -> None:
    server = watching.run.server
    watching.run.commit_manifest("by-hand", playlist(row(SMOKESTACK_KEY), name="by-hand"))
    imported(watching, "phonk", row(SMOKESTACK_KEY), row(TOMORROW_KEY))

    watching.round(after=0)

    created = server.find("deadwax:phonk")
    assert created.name == "phonk"
    assert server.entries(created.id) == [SMOKESTACK, TOMORROW]
    assert [stored.name for stored in server.playlists.values()] == ["phonk"], (
        "by-hand is still left alone"
    )
    assert list(imports.noted(imports.directory_in(watching.run.state_dir))) == []

    watching.round()
    assert server.writes.count("createPlaylist") == 1, "created once, then synced as any other"


def test_an_import_committed_while_a_round_runs_is_created_by_the_next(
    watching: Watching, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The round listed the manifests before the import landed: its note must survive."""
    watching.run.commit_manifest("chill", playlist(row(SMOKESTACK_KEY)))
    visit = Watch._visit  # pyright: ignore[reportPrivateUsage]
    landed: list[bool] = []

    def importing_meanwhile(self: Watch, *args: object, **kwargs: object) -> bool:
        if not landed:
            landed.append(True)
            imported(watching, "phonk", row(SMOKESTACK_KEY))
        return visit(self, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(Watch, "_visit", importing_meanwhile)
    watching.round(after=0)
    noted = imports.asked(imports.directory_in(watching.run.state_dir), "phonk")
    assert noted == f"youtube:{IMPORTED_FROM}", "a note from before #139 reads as YouTube"

    watching.round()
    assert watching.run.server.find("deadwax:phonk").name == "phonk"


def test_a_note_that_cannot_be_read_is_reported_and_the_watch_goes_on(
    watching: Watching, caplog: pytest.LogCaptureFixture
) -> None:
    imported(watching, "phonk", row(SMOKESTACK_KEY))
    note = imports.directory_in(watching.run.state_dir) / "phonk"
    note.unlink()
    note.mkdir()

    watching.round(after=0)

    assert "could not read the note that phonk was imported" in caplog.text
    assert watching.run.server.playlists == {}


def test_a_note_for_another_playlist_or_a_synced_one_creates_nothing(
    watching: Watching,
) -> None:
    """A slug reused by a different manifest, a playlist synced since and deleted in the
    app, and a manifest gone before its push: each note is dropped, nothing created."""
    run = watching.run
    noted = imports.directory_in(run.state_dir)
    imported(watching, "phonk", row(SMOKESTACK_KEY), youtube_id="PLsomeOtherPlaylist")
    imports.ask(noted, "phonk", IMPORTED_FROM)
    imported(watching, "chill", row(SMOKESTACK_KEY))
    assert run("chill") == EXIT_OK
    run.server.delete(run.server.find("deadwax:chill").id)
    imports.ask(noted, "chill", IMPORTED_FROM)
    imports.ask(noted, "archived", IMPORTED_FROM)
    writes = list(run.server.writes)

    watching.round(after=0)

    assert run.server.writes == writes
    assert list(imports.noted(noted)) == []


# --- One playlist's trouble is not the others' ---------------------------------


def test_a_manifest_that_cannot_sync_does_not_hold_up_the_others(
    watching: Watching, caplog: pytest.LogCaptureFixture
) -> None:
    chill = watching.pushed("chill", row(SMOKESTACK_KEY))
    jazz = watching.pushed("jazz", row(SO_WHAT_KEY))
    watching.round(after=0)

    watching.run.server.edit(chill, [SMOKESTACK, VOICE_MEMO])
    watching.run.server.edit(jazz, [SO_WHAT, BLUE_IN_GREEN])
    watching.round()

    assert "could not be mapped to a deadwax identity" in caplog.text
    assert keys(watching.run, "jazz") == [SO_WHAT_KEY, BLUE_IN_GREEN_KEY]


def test_a_round_trip_that_failed_waits_for_a_change_rather_than_every_round(
    watching: Watching,
) -> None:
    playlist_id = watching.pushed("chill", row(SMOKESTACK_KEY))
    watching.round(after=0)
    watching.run.server.edit(playlist_id, [SMOKESTACK, VOICE_MEMO])
    watching.round()
    watching.run.server.calls.clear()

    watching.round()
    assert watching.run.server.calls == ["getPlaylists"]

    watching.run.server.edit(playlist_id, [SMOKESTACK, TOMORROW])
    watching.round()
    assert keys(watching.run) == [SMOKESTACK_KEY, TOMORROW_KEY]


def test_a_round_navidrome_does_not_answer_is_skipped(
    watching: Watching, caplog: pytest.LogCaptureFixture
) -> None:
    playlist_id = watching.pushed("chill", row(SMOKESTACK_KEY))
    watching.round(after=0)

    def unreachable() -> None:
        raise SpotifyError("connection refused")

    watching.run.server.before["getPlaylists"] = unreachable
    watching.round()
    watching.run.server.before["getPlaylists"] = unreachable
    watching.round()
    assert caplog.text.count("could not list Navidrome's playlists") == 1

    watching.run.server.edit(playlist_id, [SMOKESTACK, TOMORROW])
    watching.round()
    assert keys(watching.run) == [SMOKESTACK_KEY, TOMORROW_KEY]
    assert "Navidrome answers again" in caplog.text


def test_two_playlists_claiming_one_manifest_are_reported_once(
    watching: Watching, caplog: pytest.LogCaptureFixture
) -> None:
    watching.pushed("chill", row(SMOKESTACK_KEY))
    watching.run.server.add_playlist("chill copy", [SMOKESTACK], comment="deadwax:chill")

    watching.round(after=0)
    watching.round()

    assert caplog.text.count("2 playlists owned by listener carry deadwax:chill") == 1


# --- The command ---------------------------------------------------------------


def watch_command(run: SyncRun, *arguments: str) -> list[str]:
    return [
        "sync",
        "--watch",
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


def test_a_stop_lets_the_manifest_in_hand_finish_and_starts_no_other(sync_run: SyncRun) -> None:
    """Never between a manifest's write and its commit: the next run would refuse it."""
    for stem, song in (("chill", SMOKESTACK_KEY), ("jazz", SO_WHAT_KEY)):
        sync_run.commit_manifest(stem, playlist(row(song), name=stem))
        assert sync_run(stem) == EXIT_OK
    chill = sync_run.server.find("deadwax:chill").id
    jazz = sync_run.server.find("deadwax:jazz").id
    sync_run.server.edit(chill, [SMOKESTACK, TOMORROW])
    sync_run.server.edit(jazz, [SO_WHAT, BLUE_IN_GREEN])
    sync_run.server.calls.clear()
    before = signal.getsignal(signal.SIGTERM)

    # The stop arrives as chill's playlist is pulled, in the middle of its round trip:
    # the third pull, after the audiobook library's check at start has read both (#299).
    pulls = iter(range(3))

    def third_pull() -> None:
        if next(pulls) == 2:
            os.kill(os.getpid(), signal.SIGTERM)
        else:
            sync_run.server.before["getPlaylist"] = third_pull

    sync_run.server.before["getPlaylist"] = third_pull
    assert main(watch_command(sync_run)) == EXIT_OK

    assert keys(sync_run, "chill") == [SMOKESTACK_KEY, TOMORROW_KEY]
    assert sync_run.commits()[0] == "chore(manifests): chill +1 -0 from navidrome"
    assert keys(sync_run, "jazz") == [SO_WHAT_KEY]
    assert sync_run.server.calls.count("getPlaylists") == 1
    assert signal.getsignal(signal.SIGTERM) is before


def test_a_stop_during_the_pause_ends_it_at_once(sync_run: SyncRun) -> None:
    # Armed from inside the first round, so the handlers are already installed:
    # a SIGTERM before them would end the test run rather than the watch.
    stopper = threading.Timer(0.2, os.kill, (os.getpid(), signal.SIGTERM))
    sync_run.server.before["getPlaylists"] = stopper.start
    started = time.monotonic()

    assert main(watch_command(sync_run, "--interval", "3600")) == EXIT_OK

    assert time.monotonic() - started < 30


def test_watch_refuses_a_checkout_off_the_default_branch_before_it_starts(
    sync_run: SyncRun, caplog: pytest.LogCaptureFixture
) -> None:
    git(sync_run.root, "switch", "--quiet", "--create", "28-some-feature")

    assert main(watch_command(sync_run)) == EXIT_FAILURE

    assert "not the default branch master" in caplog.text
    assert sync_run.server.calls == []


def test_watch_takes_no_manifest_and_once_needs_one(
    sync_run: SyncRun, caplog: pytest.LogCaptureFixture
) -> None:
    assert main([*watch_command(sync_run), "chill"]) == EXIT_FAILURE
    assert "takes no MANIFEST" in caplog.text

    assert main(["sync", "--once", "--env-file", str(sync_run.env_file)]) == EXIT_FAILURE
    assert "needs the MANIFEST" in caplog.text
    assert sync_run.server.calls == []


@pytest.mark.parametrize(
    "arguments",
    [
        pytest.param(("chill",), id="neither --once nor --watch"),
        pytest.param(("--once", "--watch", "chill"), id="both"),
        pytest.param(("--watch", "--interval", "0"), id="no pause"),
        pytest.param(("--watch", "--interval", "soon"), id="not a number"),
        pytest.param(("--watch", "--interval", "inf"), id="forever"),
        pytest.param(("--watch", "--interval", "1e300"), id="longer than a wait can be"),
    ],
)
def test_the_command_line_is_refused_as_a_usage_error(arguments: tuple[str, ...]) -> None:
    with pytest.raises(SystemExit) as raised:
        build_parser().parse_args(["sync", *arguments])

    assert raised.value.code == 2


# --- Playlists of audiobook parts, and the library named for them (#299) ------

BOOK = "A. Writer/Made Up Book [0001]"


def test_a_playlist_of_audiobook_parts_is_fetched_once_until_its_stamp_moves(
    sync_run: SyncRun, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    watching = start_watching(sync_run, audiobooks=AudiobookLibrary())
    first = sync_run.server.add_part(BOOK, "001 - Opening")
    second = sync_run.server.add_part(BOOK, "002 - Middle")
    # As Tempus makes one: the owner's, private, with no comment.
    to_listen = sync_run.server.create("To listen", [first, second])
    sync_run.server.calls.clear()

    watching.round(after=0)
    watching.round(after=FULL_CHECK_SECONDS)
    watching.round(after=FULL_CHECK_SECONDS)

    assert sync_run.server.calls.count("getPlaylist") == 1
    assert sync_run.server.playlists[to_listen].comment == ""
    assert list(sync_run.manifests.glob("*.json")) == []
    assert caplog.text.count("To listen: a playlist of audiobook parts, not synced") == 1
    assert "could not be mapped" not in caplog.text

    third = sync_run.server.add_part(BOOK, "003 - End")
    sync_run.server.edit(to_listen, [first, second, third])
    sync_run.server.calls.clear()
    watching.round()
    watching.round(after=FULL_CHECK_SECONDS)

    assert sync_run.server.calls.count("getPlaylist") == 1
    assert caplog.text.count("a playlist of audiobook parts") == 1


def test_a_new_playlist_of_isrc_tagged_parts_is_not_adopted(
    sync_run: SyncRun, caplog: pytest.LogCaptureFixture
) -> None:
    """#300: parts whose files carry an ISRC are still parts, never songs."""
    caplog.set_level(logging.INFO)
    watching = start_watching(sync_run, audiobooks=AudiobookLibrary())
    watching.pushed("road-trip", row(SMOKESTACK_KEY))
    before = sync_run.commits()
    first = sync_run.server.add_part(BOOK, "001 - Opening", isrc="DEZ652400001")
    # The second answers to a music row's ISRC, and is a part all the same.
    second = sync_run.server.add_part(BOOK, "002 - Middle", isrc=SMOKESTACK_KEY)
    to_listen = sync_run.server.create("To listen", [first, second])

    watching.round(after=0)
    watching.round(after=FULL_CHECK_SECONDS)

    assert sorted(path.name for path in sync_run.manifests.glob("*.json")) == ["road-trip.json"]
    assert sync_run.commits() == before
    assert sync_run.server.playlists[to_listen].comment == ""
    assert caplog.text.count("To listen: a playlist of audiobook parts, not synced") == 1


def test_a_book_narrated_after_the_watch_started_is_recognised(
    sync_run: SyncRun, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    watching = start_watching(sync_run, audiobooks=AudiobookLibrary())
    watching.pushed("road-trip", row(SMOKESTACK_KEY))
    watching.round(after=0)

    part = sync_run.server.add_part(BOOK, "001 - Opening")
    sync_run.server.create("Later", [part])
    queue = sync_run.server.create("Delete", [part])
    watching.round()

    assert "Later: a playlist of audiobook parts, not synced" in caplog.text
    assert deletion.AUDIOBOOK_PART in caplog.text
    assert sync_run.server.entries(queue) == [part]


def test_an_empty_playlist_is_adopted_as_without_an_audiobook_library(
    sync_run: SyncRun, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    watching = start_watching(sync_run, audiobooks=AudiobookLibrary())
    sync_run.server.create("Blank", [])

    watching.round(after=0)

    assert (sync_run.manifests / "blank.json").exists()
    assert "audiobook parts" not in caplog.text


def test_a_mixed_playlist_is_still_refused_and_tried_in_the_full_round(
    sync_run: SyncRun, caplog: pytest.LogCaptureFixture
) -> None:
    watching = start_watching(sync_run, audiobooks=AudiobookLibrary())
    part = sync_run.server.add_part(BOOK, "001 - Opening")
    sync_run.server.create("Mixed", [SO_WHAT, part])
    sync_run.server.calls.clear()

    watching.round(after=0)
    watching.round(after=FULL_CHECK_SECONDS)

    assert sync_run.server.calls.count("getPlaylist") == 2
    assert not (sync_run.manifests / "mixed.json").exists()
    assert "a playlist of audiobook parts" not in caplog.text
    assert "001 - Opening — an audiobook part, not a song" in caplog.text


def _guarded(sync_run: SyncRun, songs: int, parts: int) -> Watching:
    """A watch over one synced playlist of ``songs`` songs, ``parts`` of them parts."""
    music = [SMOKESTACK, SO_WHAT, TOMORROW, BLUE_IN_GREEN, LAYLA][: songs - parts]
    book = [sync_run.server.add_part(BOOK, f"{n:03} - Part") for n in range(parts)]
    watching = start_watching(sync_run, audiobooks=AudiobookLibrary())
    road = watching.pushed("road-trip", row(SMOKESTACK_KEY))
    sync_run.server.edit(road, [*music, *book])
    return watching


def test_a_library_holding_half_the_synced_songs_is_let_through(sync_run: SyncRun) -> None:
    watching = _guarded(sync_run, songs=4, parts=2)

    watching.round(after=0)

    assert "getPlaylists" in sync_run.server.calls


def test_a_library_holding_more_than_half_the_synced_songs_stops_the_watch(
    sync_run: SyncRun,
) -> None:
    watching = _guarded(sync_run, songs=3, parts=2)
    before = sync_run.commits()
    manifest = (sync_run.manifests / "road-trip.json").read_bytes()

    with pytest.raises(audiobooks.WrongLibrary, match="DEADWAX_AUDIOBOOK_LIBRARY"):
        watching.round(after=0)

    assert sync_run.commits() == before
    assert (sync_run.manifests / "road-trip.json").read_bytes() == manifest


def test_the_music_library_named_with_nothing_synced_stops_the_watch(sync_run: SyncRun) -> None:
    watching = start_watching(sync_run, audiobooks=AudiobookLibrary("Music Library"))
    sync_run.server.create("Late bus", [SO_WHAT])

    with pytest.raises(audiobooks.WrongLibrary, match="almost certainly the music library"):
        watching.round(after=0)

    assert list(sync_run.manifests.glob("*.json")) == []


def test_a_start_listing_that_fails_syncs_nothing_until_the_check_passes(
    sync_run: SyncRun, caplog: pytest.LogCaptureFixture
) -> None:
    watching = start_watching(sync_run, audiobooks=AudiobookLibrary("Music Library"))
    sync_run.server.create("Late bus", [SO_WHAT])

    def unreachable() -> None:
        raise SpotifyError("connection refused")

    sync_run.server.before["getMusicFolders"] = unreachable
    watching.round(after=0)

    assert list(sync_run.manifests.glob("*.json")) == []
    assert "could not check that the audiobook library" in caplog.text
    with pytest.raises(audiobooks.WrongLibrary):
        watching.round()


def test_watch_refuses_to_start_on_the_music_library(
    sync_run: SyncRun, caplog: pytest.LogCaptureFixture
) -> None:
    sync_run.env_file.write_text(
        sync_run.env_file.read_text() + "DEADWAX_AUDIOBOOK_LIBRARY=Music Library\n"
    )
    sync_run.server.create("Late bus", [SO_WHAT])

    assert main(watch_command(sync_run)) == EXIT_FAILURE
    assert "almost certainly the music library" in caplog.text
