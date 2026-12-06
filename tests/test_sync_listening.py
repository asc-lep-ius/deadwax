"""The plays the sync hears in the songs it reads, and the record it keeps of them.

Watch rounds run against :class:`~fake_navidrome.FakeNavidrome`, whose
``played`` and ``playCount`` the parity cases in ``tests/parity/`` hold to a
real Navidrome 0.64.2 (#45). The record's own clock is fixed on the evening the
songs are played.
"""

from __future__ import annotations

import json
import logging
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import pytest
from fake_navidrome import (
    BLUE_IN_GREEN,
    BLUE_IN_GREEN_KEY,
    BOSSA,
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
from test_sync_acceptance import bossa, keys, playlist, row
from test_sync_watch import Clock, Watching

from deadwax.command import EXIT_OK
from deadwax.sync import cli as sync_cli
from deadwax.sync import listening, state
from deadwax.sync.listening import RECORD, Listening, Play, Record, path_in
from deadwax.sync.repository import Repository
from deadwax.sync.sessions import ListenedOrder
from deadwax.sync.subsonic import Credentials, NativePaths, Song, Subsonic
from deadwax.sync.watch import FULL_CHECK_SECONDS, Watch

if TYPE_CHECKING:
    from pathlib import Path

    from conftest import SyncRun

    from deadwax.snapshot.manifest import Track

EVENING = datetime(2026, 10, 7, 20, 0, tzinfo=UTC)
NOW = EVENING + timedelta(hours=2)


def record_path(run: SyncRun) -> Path:
    return path_in(run.state_dir)


def recorded(run: SyncRun) -> list[tuple[str, datetime]]:
    return [
        (play.key, datetime.fromtimestamp(play.at, UTC))
        for play in listening.read(record_path(run)).plays
    ]


def hearing(run: SyncRun) -> tuple[Watching, Listening]:
    """A watch that records plays, wired as ``sync --watch`` wires it."""
    credentials = Credentials(URL, OWNER, PASSWORD)
    ears = Listening(record_path(run), clock=NOW.timestamp)
    clock = Clock()
    watch = Watch(
        run.manifests,
        server=Subsonic(credentials, run.server, heard=ears.heard),
        native=lambda: NativePaths(credentials, run.server),
        repository=Repository.for_home(run.root, run.manifests),
        state_dir=run.state_dir,
        library_root=run.library,
        report=sync_cli.report,
        clock=clock,
        listening=ears,
    )
    return Watching(run, watch, clock), ears


@pytest.fixture
def watching(sync_run: SyncRun) -> Watching:
    return hearing(sync_run)[0]


def not_downloaded(n: int) -> Track:
    """A row waiting on acquire: in the manifest, and so in the playlist's membership."""
    return replace(row(SMOKESTACK_KEY), isrc=f"QZDWX26{n:05d}", title=f"Liked, not here {n}")


def full_round(watching: Watching) -> list[str]:
    """A round that reads every playlist, as one does every ten minutes. Returns its calls."""
    watching.run.server.calls.clear()
    watching.round(after=FULL_CHECK_SECONDS)
    return list(watching.run.server.calls)


# --- Scenario: a session is credited to the playlist played from -----------------------


def test_an_evening_in_chill_puts_chill_first_and_not_the_superset(watching: Watching) -> None:
    """Liked Songs is twenty times chill's size, as a catch-all is (#43)."""
    run = watching.run
    watching.pushed("chill", row(SMOKESTACK_KEY), row(TOMORROW_KEY), row(LAYLA_KEY))
    every_song = (SMOKESTACK_KEY, TOMORROW_KEY, LAYLA_KEY, SO_WHAT_KEY)
    watching.pushed("liked-songs", *map(row, every_song), bossa(), *map(not_downloaded, range(55)))
    watching.round(after=0)

    for minutes, song in enumerate((SMOKESTACK, TOMORROW, LAYLA)):
        run.server.play(song, EVENING + timedelta(minutes=5 * minutes))
    full_round(watching)

    order = ListenedOrder(record_path(run), run.manifests, clock=NOW.timestamp)()
    assert set(order) == {"chill"}


# --- Recording ---------------------------------------------------------------------------


def test_a_round_records_a_play_when_played_moves(watching: Watching) -> None:
    run = watching.run
    watching.pushed("chill", row(SMOKESTACK_KEY), row(TOMORROW_KEY))
    watching.round(after=0)

    run.server.play(SMOKESTACK, EVENING)
    full_round(watching)

    assert recorded(run) == [(SMOKESTACK_KEY, EVENING)]


def test_played_read_again_unchanged_is_not_a_second_play(watching: Watching) -> None:
    run = watching.run
    watching.pushed("chill", row(SMOKESTACK_KEY), row(TOMORROW_KEY))
    watching.round(after=0)
    run.server.play(SMOKESTACK, EVENING)
    full_round(watching)

    full_round(watching)
    assert recorded(run) == [(SMOKESTACK_KEY, EVENING)]

    run.server.play(SMOKESTACK, EVENING + timedelta(minutes=4))
    full_round(watching)
    assert recorded(run) == [
        (SMOKESTACK_KEY, EVENING),
        (SMOKESTACK_KEY, EVENING + timedelta(minutes=4)),
    ]


def test_a_restart_reading_every_song_again_counts_nothing_twice(sync_run: SyncRun) -> None:
    first, _ = hearing(sync_run)
    first.pushed("chill", row(SMOKESTACK_KEY), row(TOMORROW_KEY))
    sync_run.server.play(TOMORROW, EVENING)
    first.round(after=0)

    hearing(sync_run)[0].round(after=0)

    assert recorded(sync_run) == [(TOMORROW_KEY, EVENING)]


# --- Scenario: no extra requests ---------------------------------------------------------


def test_recording_plays_costs_no_request_the_round_would_not_make(watching: Watching) -> None:
    run = watching.run
    watching.pushed("chill", row(SMOKESTACK_KEY), row(TOMORROW_KEY))
    watching.pushed("jazz", row(SO_WHAT_KEY))
    watching.round(after=0)
    quiet = full_round(watching)

    run.server.play(SMOKESTACK, EVENING)
    run.server.play(SO_WHAT, EVENING + timedelta(minutes=6))
    hearing_plays = full_round(watching)

    assert hearing_plays == quiet == ["getPlaylists", "getPlaylist", "getPlaylist"]
    assert recorded(run) == [
        (SMOKESTACK_KEY, EVENING),
        (SO_WHAT_KEY, EVENING + timedelta(minutes=6)),
    ]


def test_a_song_in_no_synced_playlist_is_heard_when_the_library_is_listed(
    watching: Watching,
) -> None:
    """The listing a round trip makes anyway; a song nothing identifies is not recorded."""
    run = watching.run
    watching.pushed("chill", row(SMOKESTACK_KEY))
    run.server.play(BLUE_IN_GREEN, EVENING)
    run.server.play(VOICE_MEMO, EVENING + timedelta(minutes=3))

    watching.round(after=0)

    assert recorded(run) == [(BLUE_IN_GREEN_KEY, EVENING)]
    assert not any(call.startswith("api/song") for call in run.server.calls)


# --- Scenario: nothing from Navidrome but times --------------------------------------------


def test_the_record_holds_identity_keys_and_times_and_no_navidrome_id(watching: Watching) -> None:
    run = watching.run
    playlist_id = watching.pushed("chill", row(SMOKESTACK_KEY), bossa())
    watching.round(after=0)
    run.server.play(SMOKESTACK, EVENING)
    run.server.play(BOSSA, EVENING + timedelta(minutes=3))
    full_round(watching)

    text = record_path(run).read_text(encoding="utf-8")
    document = json.loads(text)

    assert set(document) == {"version", "since", "plays"}
    assert [set(play) for play in document["plays"]] == [{"key", "at"}, {"key", "at"}]
    assert [play["key"] for play in document["plays"]] == [SMOKESTACK_KEY, "DW1C5CAA97850EB2"]
    for navidrome_id in (*run.server.songs, playlist_id):
        assert navidrome_id not in text


# --- A record that cannot be read is a record of nothing ----------------------------------


@pytest.mark.parametrize(
    "broken",
    ['{"version": 1, "since": "2026-10-0', "\x00\xff garbage", '["not", "a", "record"]'],
)
def test_a_broken_record_is_begun_again_with_one_warning_and_the_sync_runs(
    sync_run: SyncRun, broken: str, caplog: pytest.LogCaptureFixture
) -> None:
    sync_run.commit_manifest("chill", playlist(row(SMOKESTACK_KEY), row(TOMORROW_KEY)))
    record_path(sync_run).parent.mkdir(parents=True)
    record_path(sync_run).write_text(broken, encoding="utf-8")
    sync_run.server.play(SMOKESTACK, datetime.now(UTC) - timedelta(minutes=5))

    assert sync_run() == EXIT_OK

    assert len(warnings_about(caplog, str(RECORD))) == 1
    assert [key for key, _ in recorded(sync_run)] == [SMOKESTACK_KEY]


def test_a_time_no_date_can_hold_is_no_time_and_stops_nothing(
    sync_run: SyncRun, caplog: pytest.LogCaptureFixture
) -> None:
    """Year 0 once in UTC, and year 10000: both parse, and neither is a date Python can hold."""
    sync_run.commit_manifest("chill", playlist(row(SMOKESTACK_KEY), row(TOMORROW_KEY)))
    record_path(sync_run).parent.mkdir(parents=True)
    record_path(sync_run).write_text(
        '{"version": 1, "since": "0001-01-01T00:00:00+01:00", '
        '"plays": [{"key": "USSM15900123", "at": "9999-12-31T23:59:59-01:00"}]}',
        encoding="utf-8",
    )
    sync_run.server.play(SMOKESTACK, datetime.now(UTC) - timedelta(minutes=5))

    assert sync_run() == EXIT_OK

    (warning,) = warnings_about(caplog, str(RECORD))
    assert "does not say when it was begun" in warning
    assert [key for key, _ in recorded(sync_run)] == [SMOKESTACK_KEY]


def test_a_newer_record_is_neither_read_nor_written_over(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    path = path_in(tmp_path)
    path.parent.mkdir()
    newer = '{"version": 2, "since": "2026-10-01T00:00:00Z", "plays": [], "sessions": []}\n'
    path.write_text(newer, encoding="utf-8")
    ears = Listening(path, clock=NOW.timestamp)

    ears.heard(played(SMOKESTACK, EVENING))
    ears.learn([played(SMOKESTACK, EVENING)], [SMOKESTACK_KEY])
    ears.record(None)
    ears.record(None)

    assert path.read_text(encoding="utf-8") == newer
    (warning,) = warnings_about(caplog, "newer deadwax")
    assert warning.startswith("plays were not recorded")


def test_a_playlist_named_listening_is_adopted_beside_the_record(watching: Watching) -> None:
    """Its sync state is ``listening.json`` among the others; the record is not among them."""
    run = watching.run
    watching.pushed("chill", row(SMOKESTACK_KEY))
    watching.round(after=0)
    run.server.play(SMOKESTACK, EVENING)
    full_round(watching)

    run.server.create("Listening", [TOMORROW])
    watching.round()
    run.server.play(TOMORROW, EVENING + timedelta(minutes=5))
    full_round(watching)

    assert keys(run, "listening") == [TOMORROW_KEY]
    adopted = state.load(state.path_for(run.state_dir, "listening"))
    assert adopted is not None and adopted.pushed == (TOMORROW_KEY,)
    assert recorded(run) == [
        (SMOKESTACK_KEY, EVENING),
        (TOMORROW_KEY, EVENING + timedelta(minutes=5)),
    ]
    assert run("listening") == EXIT_OK


def test_a_record_written_meanwhile_by_another_run_is_kept(tmp_path: Path) -> None:
    path = path_in(tmp_path)
    ears = Listening(path, clock=NOW.timestamp)
    other = Play(int(EVENING.timestamp()), SO_WHAT_KEY)
    listening.write(path, Record(int(EVENING.timestamp()) - 60, (other,)))

    ears.heard(played(TOMORROW, EVENING + timedelta(minutes=2)))
    ears.learn([played(TOMORROW, EVENING)], [TOMORROW_KEY])
    ears.record(None)

    assert [play.key for play in listening.read(path).plays] == [SO_WHAT_KEY, TOMORROW_KEY]


# --- Keeping, and the account that plays -------------------------------------------------


def test_plays_older_than_ninety_days_are_neither_recorded_nor_kept(tmp_path: Path) -> None:
    path = path_in(tmp_path)
    old = EVENING - timedelta(days=91)
    listening.write(path, Record(int(old.timestamp()), (Play(int(old.timestamp()), SO_WHAT_KEY),)))
    ears = Listening(path, clock=NOW.timestamp)

    ears.heard(played(SMOKESTACK, old))
    ears.heard(played(TOMORROW, EVENING))
    ears.learn([played(SMOKESTACK, old), played(TOMORROW, old)], [SMOKESTACK_KEY, TOMORROW_KEY])
    ears.record(None)

    assert [play.key for play in listening.read(path).plays] == [TOMORROW_KEY]


def test_a_count_of_zero_is_no_play_whatever_played_says(tmp_path: Path) -> None:
    ears = Listening(path_in(tmp_path), clock=NOW.timestamp)
    never = played(SMOKESTACK, EVENING, count=0)

    ears.heard(never)
    ears.learn([never], [SMOKESTACK_KEY])
    ears.record(None)

    assert listening.read(path_in(tmp_path)).plays == ()


def test_a_day_of_recording_nothing_says_so_once_at_startup(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    path = path_in(tmp_path)
    listening.write(path, Record(int((NOW - timedelta(days=2)).timestamp())))

    Listening(path, clock=NOW.timestamp)

    (warning,) = warnings_about(caplog, "no play has been heard")
    assert "the account Tempus plays as" in warning


@pytest.mark.parametrize(
    "record",
    [
        Record(int((NOW - timedelta(hours=20)).timestamp())),
        Record(int((NOW - timedelta(days=2)).timestamp()), (Play(int(EVENING.timestamp()), "k"),)),
    ],
)
def test_a_record_begun_today_or_holding_plays_says_nothing(
    tmp_path: Path, record: Record, caplog: pytest.LogCaptureFixture
) -> None:
    listening.write(path_in(tmp_path), record)

    Listening(path_in(tmp_path), clock=NOW.timestamp)

    assert warnings_about(caplog, "no play") == []


# --- Helpers ---------------------------------------------------------------------------


def played(song_id: str, at: datetime, *, count: int = 1) -> Song:
    return Song(song_id, None, (), None, None, None, (), None, None, at.timestamp(), count)


def warnings_about(caplog: pytest.LogCaptureFixture, text: str) -> list[str]:
    return [
        record.getMessage()
        for record in caplog.records
        if record.levelno == logging.WARNING and text in record.getMessage()
    ]
