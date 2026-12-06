"""The scenarios #5 was specified in, exercised end to end through the CLI.

Every lookup below is answered from ``tests/fixtures/musicbrainz/`` and every
second of rate-limiting is spent on a fake clock, so the suite behaves
identically whether or not musicbrainz.org is reachable — and costs nothing to
run despite proving that a real run would take ten seconds for ten tracks.
"""

from __future__ import annotations

import dataclasses
import logging
import sqlite3
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import pytest
from conftest import (
    LAYLA_ISRC,
    LAYLA_MBID,
    SMOKESTACK_ISRC,
    SMOKESTACK_MBID,
    TEST_CONTACT,
    TOMORROW_ISRC,
    TOMORROW_MBID,
    UNMATCHED_ISRC,
    FakeClock,
    RecordedMusicBrainz,
    ResolveRun,
    SyncRun,
    artist_query,
    built,
    git,
    mb_recorded,
    service_unavailable,
)
from test_exportify_parsing import export, genre_row, row, write_current, zip_of_exports
from test_sync_lifecycle import watch_once

from deadwax import __version__
from deadwax.cli import main
from deadwax.command import EXIT_FAILURE, EXIT_OK
from deadwax.init import cli as init_cli
from deadwax.resolve import musicbrainz as musicbrainz_module
from deadwax.resolve.cache import SCHEMA as CACHE_SCHEMA
from deadwax.resolve.cache import Cache
from deadwax.resolve.musicbrainz import MIN_REQUEST_INTERVAL_SECONDS, RateLimiter
from deadwax.snapshot import manifest
from deadwax.snapshot import transport as transport_module
from deadwax.snapshot.manifest import Manifest, Track
from deadwax.sync.repository import RefusedError, Repository

if TYPE_CHECKING:
    from pathlib import Path


def track(position: int, isrc: str | None, title: str = "A Song") -> Track:
    return Track(
        position=position,
        isrc=isrc,
        spotify_id="0eGsygTp906u18L0Oimnem",
        title=title,
        artists=("Someone",),
        album="An Album",
        album_artist="Someone",
        duration_ms=191000,
        added_at="2024-03-01T18:22:41Z",
    )


def given_manifest(run: ResolveRun, stem: str, *tracks: Track) -> Path:
    path = run.path(stem)
    manifest.write(path, Manifest(stem, "spotify-id", "listener", "snap", tracks))
    run.commit(path)
    return path


def cached_mbid(cache: Path, isrc: str) -> str | None:
    with sqlite3.connect(cache) as connection:
        row = connection.execute(
            "SELECT recording_mbid FROM isrc_recording WHERE isrc = ?", (isrc,)
        ).fetchone()
    return None if row is None else row[0]


def test_a_known_isrc_resolves_and_is_cached(resolve_run: ResolveRun) -> None:
    """Scenario: Known ISRC resolves and is cached."""
    given_manifest(resolve_run, "late-night", track(0, SMOKESTACK_ISRC))

    assert resolve_run() == EXIT_OK

    assert resolve_run.mbids("late-night") == [SMOKESTACK_MBID]
    assert cached_mbid(resolve_run.cache, SMOKESTACK_ISRC) == SMOKESTACK_MBID


def test_a_resolved_manifest_keeps_everything_else_it_had(resolve_run: ResolveRun) -> None:
    """The MBID is added to a manifest, not substituted for what was in it."""
    original = track(0, SMOKESTACK_ISRC, title="Smokestack Lightning")
    path = given_manifest(resolve_run, "late-night", original)

    assert resolve_run() == EXIT_OK

    resolved = manifest.read(path).tracks[0]
    assert replace(resolved, musicbrainz_recording_id=None) == original


def test_a_cached_rerun_makes_no_request_and_changes_nothing(resolve_run: ResolveRun) -> None:
    """Scenario: Cache is used on re-run.

    A manifest that already carries its MBIDs is skipped before the cache is
    even consulted; the cache's own half of this scenario is the test below it.
    """
    path = given_manifest(
        resolve_run, "late-night", track(0, SMOKESTACK_ISRC), track(1, TOMORROW_ISRC)
    )
    assert resolve_run() == EXIT_OK
    first_pass = path.read_bytes()
    requests_made = len(resolve_run.api.sent)

    assert resolve_run() == EXIT_OK

    assert len(resolve_run.api.sent) == requests_made
    assert path.read_bytes() == first_pass


def test_a_manifest_whose_mbids_were_lost_is_refilled_from_the_cache(
    resolve_run: ResolveRun,
) -> None:
    """A re-snapshot clears the MBIDs. Putting them back must not cost requests."""
    path = given_manifest(resolve_run, "late-night", track(0, SMOKESTACK_ISRC))
    assert resolve_run() == EXIT_OK
    manifest.write(path, Manifest("late-night", None, None, None, (track(0, SMOKESTACK_ISRC),)))
    resolve_run.commit(path)

    assert resolve_run() == EXIT_OK

    assert len(resolve_run.api.sent) == 1
    assert resolve_run.mbids("late-night") == [SMOKESTACK_MBID]


def test_a_track_that_already_has_an_mbid_is_never_looked_up_again(
    resolve_run: ResolveRun,
) -> None:
    """A hand-corrected MBID is the operator's decision, and outranks a lookup."""
    corrected = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
    path = given_manifest(resolve_run, "late-night", track(0, SMOKESTACK_ISRC))
    manifest.write(
        path,
        Manifest(
            "late-night",
            None,
            None,
            None,
            (replace(track(0, SMOKESTACK_ISRC), musicbrainz_recording_id=corrected),),
        ),
    )

    assert resolve_run() == EXIT_OK

    assert resolve_run.api.sent == []
    assert resolve_run.mbids("late-night") == [corrected]


def test_a_poisoned_cache_row_is_looked_up_again_rather_than_written_out(
    resolve_run: ResolveRun,
) -> None:
    """The cache is local, rebuildable and unvalidated by anything else."""
    given_manifest(resolve_run, "late-night", track(0, SMOKESTACK_ISRC))
    resolve_run.cache.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(resolve_run.cache) as connection:
        for statement in CACHE_SCHEMA:
            connection.execute(statement)
        connection.execute(
            "INSERT INTO isrc_recording VALUES (?, ?, ?)",
            (SMOKESTACK_ISRC, "not-an-mbid-at-all", "2026-09-13T00:00:00"),
        )

    assert resolve_run() == EXIT_OK

    assert resolve_run.mbids("late-night") == [SMOKESTACK_MBID]
    assert cached_mbid(resolve_run.cache, SMOKESTACK_ISRC) == SMOKESTACK_MBID


def test_ten_uncached_isrcs_are_spaced_and_identified(resolve_run: ResolveRun) -> None:
    """Scenario: Rate limit is respected."""
    isrcs = [f"GBAYE{600000 + index:07d}" for index in range(10)]
    for index, isrc in enumerate(isrcs):
        resolve_run.api.answer(isrc, f"{index:08d}-0000-4000-8000-000000000000")
    given_manifest(resolve_run, "ten", *(track(i, isrc) for i, isrc in enumerate(isrcs)))

    assert resolve_run() == EXIT_OK

    stamps = resolve_run.api.at
    assert len(stamps) == 10
    gaps = [later - earlier for earlier, later in zip(stamps, stamps[1:], strict=False)]
    assert all(gap >= MIN_REQUEST_INTERVAL_SECONDS for gap in gaps)
    for request in resolve_run.api.sent:
        assert request.headers["User-Agent"] == f"deadwax/{__version__} ( {TEST_CONTACT} )"


def test_an_unknown_isrc_is_flagged_rather_than_dropped(
    resolve_run: ResolveRun, caplog: pytest.LogCaptureFixture
) -> None:
    """Scenario: Unknown ISRC is flagged, not dropped."""
    given_manifest(
        resolve_run, "odds", track(0, SMOKESTACK_ISRC), track(1, UNMATCHED_ISRC, "Rehearsal Tape")
    )

    assert resolve_run() == EXIT_OK

    assert resolve_run.mbids("odds") == [SMOKESTACK_MBID, None]
    assert [t["isrc"] for t in resolve_run.manifest("odds")["tracks"]] == [
        SMOKESTACK_ISRC,
        UNMATCHED_ISRC,
    ]
    assert UNMATCHED_ISRC in caplog.text


def test_an_unmatched_isrc_is_not_re_asked_on_a_restart(resolve_run: ResolveRun) -> None:
    """#10: re-asking a known miss on every restart is what deadlocked the first run."""
    given_manifest(resolve_run, "odds", track(0, UNMATCHED_ISRC))
    assert resolve_run() == EXIT_OK

    assert resolve_run() == EXIT_OK

    assert resolve_run.api.isrcs == [UNMATCHED_ISRC]
    assert cached_mbid(resolve_run.cache, UNMATCHED_ISRC) is None


def test_an_unmatched_isrc_is_still_reported_every_run(
    resolve_run: ResolveRun, caplog: pytest.LogCaptureFixture
) -> None:
    """Not re-asking must not mean going quiet: the track still needs a human."""
    given_manifest(resolve_run, "odds", track(0, UNMATCHED_ISRC))
    assert resolve_run() == EXIT_OK
    caplog.clear()

    assert resolve_run() == EXIT_OK

    assert UNMATCHED_ISRC in caplog.text
    assert "no MusicBrainz recording yet" in caplog.text


def test_a_miss_is_asked_again_once_it_goes_stale(resolve_run: ResolveRun) -> None:
    """MusicBrainz gains coverage, so a miss is believed for a window, not forever."""
    given_manifest(resolve_run, "odds", track(0, UNMATCHED_ISRC))
    assert resolve_run() == EXIT_OK

    _age_the_miss(resolve_run.cache, UNMATCHED_ISRC, days=40)

    assert resolve_run() == EXIT_OK
    assert resolve_run.api.isrcs == [UNMATCHED_ISRC, UNMATCHED_ISRC]


def _age_the_miss(cache_path: Path, isrc: str, *, days: int) -> None:
    stale = (datetime.now(UTC) - timedelta(days=days)).isoformat(timespec="seconds")
    connection = sqlite3.connect(cache_path)
    try:
        connection.execute("UPDATE isrc_absent SET checked_at = ? WHERE isrc = ?", (stale, isrc))
        connection.commit()
    finally:
        connection.close()


def test_a_track_with_no_isrc_is_never_looked_up(resolve_run: ResolveRun) -> None:
    given_manifest(resolve_run, "odds", track(0, None), track(1, SMOKESTACK_ISRC))

    assert resolve_run() == EXIT_OK

    assert resolve_run.api.isrcs == [SMOKESTACK_ISRC]
    assert resolve_run.mbids("odds") == [None, SMOKESTACK_MBID]


def test_a_503_partway_through_keeps_what_was_already_resolved(
    resolve_run: ResolveRun,
) -> None:
    """Scenario: Upstream 503 does not corrupt the manifest."""
    given_manifest(
        resolve_run,
        "late-night",
        track(0, SMOKESTACK_ISRC),
        track(1, TOMORROW_ISRC),
        track(2, LAYLA_ISRC),
    )
    resolve_run.api.fail_after(1, service_unavailable())

    assert resolve_run() == EXIT_FAILURE

    assert resolve_run.mbids("late-night") == [SMOKESTACK_MBID, None, None]
    assert cached_mbid(resolve_run.cache, SMOKESTACK_ISRC) == SMOKESTACK_MBID


def test_a_503_leaves_no_track_half_written(resolve_run: ResolveRun) -> None:
    """Every other field of every track survives an aborted run intact."""
    tracks = (track(0, SMOKESTACK_ISRC, "Smokestack"), track(1, TOMORROW_ISRC, "Tomorrow"))
    path = given_manifest(resolve_run, "late-night", *tracks)
    resolve_run.api.fail_after(1, service_unavailable())

    assert resolve_run() == EXIT_FAILURE

    stored = manifest.read(path).tracks
    assert replace(stored[0], musicbrainz_recording_id=None) == tracks[0]
    assert stored[1] == tracks[1]


def test_a_run_that_aborts_resumes_from_the_cache(resolve_run: ResolveRun) -> None:
    """The point of saving on the way down: the second run does not pay twice."""
    given_manifest(resolve_run, "late-night", track(0, SMOKESTACK_ISRC), track(1, TOMORROW_ISRC))
    resolve_run.api.fail_after(1, service_unavailable())
    assert resolve_run() == EXIT_FAILURE

    resolve_run.api.recover()

    assert resolve_run() == EXIT_OK
    assert resolve_run.api.isrcs == [SMOKESTACK_ISRC, TOMORROW_ISRC, TOMORROW_ISRC]
    assert resolve_run.mbids("late-night") == [SMOKESTACK_MBID, TOMORROW_MBID]


def test_an_outage_stops_the_run_rather_than_burning_through_every_manifest(
    resolve_run: ResolveRun,
) -> None:
    given_manifest(resolve_run, "a-first", track(0, SMOKESTACK_ISRC))
    second = given_manifest(resolve_run, "b-second", track(0, TOMORROW_ISRC))
    before = second.read_bytes()
    resolve_run.api.fail_after(0, service_unavailable())

    assert resolve_run() == EXIT_FAILURE

    assert len(resolve_run.api.sent) == 1
    assert second.read_bytes() == before


def test_every_manifest_in_the_directory_is_resolved(resolve_run: ResolveRun) -> None:
    given_manifest(resolve_run, "late-night", track(0, SMOKESTACK_ISRC))
    given_manifest(resolve_run, "liked-songs", track(0, TOMORROW_ISRC))

    assert resolve_run() == EXIT_OK

    assert resolve_run.mbids("late-night") == [SMOKESTACK_MBID]
    assert resolve_run.mbids("liked-songs") == [TOMORROW_MBID]


def test_naming_one_manifest_resolves_only_that_one(resolve_run: ResolveRun) -> None:
    given_manifest(resolve_run, "late-night", track(0, SMOKESTACK_ISRC))
    other = given_manifest(resolve_run, "liked-songs", track(0, TOMORROW_ISRC))
    before = other.read_bytes()

    assert resolve_run(str(resolve_run.path("late-night"))) == EXIT_OK

    assert other.read_bytes() == before


def test_an_unreadable_manifest_is_reported_and_the_others_still_resolve(
    resolve_run: ResolveRun, caplog: pytest.LogCaptureFixture
) -> None:
    """One bad file is that file's problem; an outage is everybody's."""
    resolve_run.manifests.mkdir(parents=True, exist_ok=True)
    resolve_run.path("a-broken").write_text("{ not json")
    given_manifest(resolve_run, "b-fine", track(0, SMOKESTACK_ISRC))

    assert resolve_run() == EXIT_FAILURE

    assert resolve_run.mbids("b-fine") == [SMOKESTACK_MBID]
    assert "not valid JSON" in caplog.text


def test_a_run_without_a_contact_address_never_reaches_musicbrainz(
    resolve_run: ResolveRun, caplog: pytest.LogCaptureFixture
) -> None:
    given_manifest(resolve_run, "late-night", track(0, SMOKESTACK_ISRC))
    resolve_run.env_file.write_text("MUSICBRAINZ_CONTACT=\n", encoding="utf-8")

    assert resolve_run("--env-file", str(resolve_run.env_file)) == EXIT_FAILURE

    assert resolve_run.api.sent == []
    assert "MUSICBRAINZ_CONTACT" in caplog.text


def test_an_empty_manifest_directory_is_an_error_with_advice(
    resolve_run: ResolveRun, caplog: pytest.LogCaptureFixture
) -> None:
    assert resolve_run() == EXIT_FAILURE
    assert "deadwax snapshot" in caplog.text


def test_the_run_reports_what_it_resolved(
    resolve_run: ResolveRun, caplog: pytest.LogCaptureFixture
) -> None:
    given_manifest(resolve_run, "late-night", track(0, SMOKESTACK_ISRC), track(1, LAYLA_ISRC))

    assert resolve_run() == EXIT_OK

    assert "2 resolved" in caplog.text
    assert resolve_run.mbids("late-night") == [SMOKESTACK_MBID, LAYLA_MBID]


def test_a_newcomer_resolves_as_init_says_and_the_playlist_still_syncs(
    monkeypatch: pytest.MonkeyPatch,
    musicbrainz_api: RecordedMusicBrainz,
    mb_clock: FakeClock,
    env_file: Path,
    sync_run: SyncRun,
    tmp_path: Path,
) -> None:
    """Scenario: a newcomer follows init's next steps (#158).

    An import in, recording identities out, and the sync carries on: the
    uncommitted MBIDs resolve used to leave stopped the playlist syncing.
    """
    root = tmp_path / "newcomer"
    (root / "exports").mkdir(parents=True)
    monkeypatch.setenv("DEADWAX_HOME", str(root))
    run = dataclasses.replace(sync_run, root=root, state_dir=root / "cache" / "sync")
    rows = [
        row(ISRC=isrc, **{"Track URI": f"spotify:track:{position:022d}"})
        for position, isrc in enumerate((SMOKESTACK_ISRC, TOMORROW_ISRC, LAYLA_ISRC))
    ]
    csv = root / "exports" / "late_night.csv"
    csv.write_text(export(*rows, name="Late Night").text, encoding="utf-8")
    monkeypatch.setattr(transport_module, "UrllibTransport", built(musicbrainz_api))
    monkeypatch.setattr(
        musicbrainz_module, "RateLimiter", lambda: RateLimiter(sleep=mb_clock.sleep, clock=mb_clock)
    )
    common = ["--env-file", str(env_file), "--manifest-dir", str(run.manifests)]
    imported = [*common, "--library", str(run.library), "--state-dir", str(run.state_dir)]
    assert main(["snapshot", "--from-csv", str(csv), "--commit", *imported]) == EXIT_OK
    assert "deadwax resolve" in " ".join(step for _, step in init_cli.NEXT_STEPS)
    head = git(root, "rev-parse", "HEAD")

    assert main(["resolve", *common, "--cache", str(tmp_path / "mb.sqlite")]) == EXIT_OK

    path = run.manifests / "late-night.json"
    assert [t.musicbrainz_recording_id for t in manifest.read(path).tracks] == [
        SMOKESTACK_MBID,
        TOMORROW_MBID,
        LAYLA_MBID,
    ]
    assert git(root, "rev-list", "--count", f"{head}..HEAD") == "1"
    assert git(root, "show", "--name-only", "--format=", "HEAD") == "manifests/late-night.json"
    assert git(root, "status", "--porcelain") == ""

    monkeypatch.setattr(transport_module, "UrllibTransport", built(run.server))
    assert watch_once(run) == EXIT_OK
    assert run.server.find("deadwax:late-night")


def test_a_manifest_that_cannot_be_written_does_not_stop_the_others(
    resolve_run: ResolveRun, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The lookups are banked in the cache, so the rest of the run still pays off."""
    unwritable = given_manifest(
        resolve_run, "a-first", track(0, SMOKESTACK_ISRC), track(1, UNMATCHED_ISRC)
    )
    given_manifest(resolve_run, "b-second", track(0, TOMORROW_ISRC))
    real_write = manifest.write

    def refuse(path: Path, document: Manifest) -> None:
        if path == unwritable:
            raise OSError("No space left on device")
        real_write(path, document)

    monkeypatch.setattr(manifest, "write", refuse)

    assert resolve_run() == EXIT_FAILURE

    assert resolve_run.mbids("b-second") == [TOMORROW_MBID]
    assert cached_mbid(resolve_run.cache, SMOKESTACK_ISRC) == SMOKESTACK_MBID
    assert "No space left on device" in caplog.text
    # The work it did still reaches the summary: a failed write is not a reason
    # to forget which ISRCs MusicBrainz could not match.
    assert UNMATCHED_ISRC in caplog.text


# --- #158: resolve commits what it fills in -----------------------------------


def test_what_resolve_fills_in_is_one_commit_naming_each_manifest(
    resolve_run: ResolveRun,
) -> None:
    given_manifest(resolve_run, "late-night", track(0, SMOKESTACK_ISRC), track(1, LAYLA_ISRC))
    given_manifest(resolve_run, "liked-songs", track(0, TOMORROW_ISRC))
    before = len(resolve_run.log())

    assert resolve_run() == EXIT_OK

    assert len(resolve_run.log()) == before + 1
    assert resolve_run.log()[0] == "chore(manifests): resolve 3 recordings in 2 playlists"
    assert git(resolve_run.root, "show", "--name-only", "--format=", "HEAD").splitlines() == [
        "manifests/late-night.json",
        "manifests/liked-songs.json",
    ]
    assert resolve_run.status() == ""


def test_nothing_to_resolve_makes_no_commit(resolve_run: ResolveRun) -> None:
    """Scenario: nothing to resolve."""
    done = replace(track(0, SMOKESTACK_ISRC), musicbrainz_recording_id=SMOKESTACK_MBID)
    given_manifest(resolve_run, "late-night", done)
    before = resolve_run.log()

    assert resolve_run() == EXIT_OK

    assert resolve_run.log() == before
    assert resolve_run.api.sent == []


def test_an_unmatched_isrc_alone_makes_no_commit(resolve_run: ResolveRun) -> None:
    given_manifest(resolve_run, "odds", track(0, UNMATCHED_ISRC))
    before = resolve_run.log()

    assert resolve_run() == EXIT_OK

    assert resolve_run.log() == before


def test_a_manifest_with_someone_elses_edit_is_left_and_the_others_commit(
    resolve_run: ResolveRun, caplog: pytest.LogCaptureFixture
) -> None:
    """Scenario: a manifest with someone else's uncommitted edit."""
    edited = given_manifest(resolve_run, "a-edited", track(0, SMOKESTACK_ISRC))
    given_manifest(resolve_run, "b-clean", track(0, TOMORROW_ISRC))
    half_done = Manifest("a-edited", "spotify-id", "listener", "snap", (track(0, LAYLA_ISRC),))
    manifest.write(edited, half_done)
    by_hand = edited.read_bytes()

    assert resolve_run() == EXIT_FAILURE

    assert edited.read_bytes() == by_hand
    assert resolve_run.status() == "M manifests/a-edited.json"
    assert git(resolve_run.root, "show", "--name-only", "--format=", "HEAD") == (
        "manifests/b-clean.json"
    )
    assert resolve_run.mbids("b-clean") == [TOMORROW_MBID]
    assert f"{edited}: left unwritten" in caplog.text
    assert "1 line(s) added and 1 removed" in caplog.text


def test_a_failed_commit_puts_every_manifest_back(
    resolve_run: ResolveRun, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No MBID is left uncommitted, where it would stop the playlist syncing."""
    path = given_manifest(resolve_run, "late-night", track(0, SMOKESTACK_ISRC))
    before = path.read_bytes()

    def refuse(*_: object) -> str:
        raise RefusedError("git commit failed: the disk is full")

    monkeypatch.setattr(Repository, "commit_files", refuse)

    assert resolve_run() == EXIT_FAILURE

    assert path.read_bytes() == before
    assert resolve_run.status() == ""
    assert cached_mbid(resolve_run.cache, SMOKESTACK_ISRC) == SMOKESTACK_MBID


@pytest.mark.parametrize("refused", ["non-empty", "nested"])
def test_a_home_with_no_repo_of_its_own_is_refused_before_anything_is_written(
    resolve_run: ResolveRun,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    tmp_path: Path,
    refused: str,
) -> None:
    """Scenario: no repository to commit into, as #141 defines it."""
    home = tmp_path / "elsewhere" if refused == "non-empty" else resolve_run.root / "nested"
    path = home / "manifests" / "late-night.json"
    manifest.write(path, Manifest("late-night", None, None, None, (track(0, SMOKESTACK_ISRC),)))
    (home / "notes.txt").write_text("mine\n")
    before = path.read_bytes()
    monkeypatch.setenv("DEADWAX_HOME", str(home))

    assert resolve_run("--manifest-dir", str(home / "manifests")) == EXIT_FAILURE

    assert path.read_bytes() == before
    assert not (home / ".git").exists()
    assert resolve_run.api.sent == []
    assert "deadwax init" in caplog.text


def test_the_exports_are_read_before_the_missing_contact_stops_the_run(
    resolve_run: ResolveRun, caplog: pytest.LogCaptureFixture
) -> None:
    exports = resolve_run.root / "exports"
    exports.mkdir()
    (exports / "late_night.csv").write_text(
        "Track URI,ISRC,Track Name,Artist Name(s),Duration (ms),Genres\n"
        "spotify:track:0000000000000000000001,ZZX0Q2600001,Lantern Hour,The Quiet Ferns,330000,"
        '"ashgaze"\n',
        encoding="utf-8",
    )
    given_manifest(resolve_run, "late-night", track(0, SMOKESTACK_ISRC))
    resolve_run.env_file.write_text("MUSICBRAINZ_CONTACT=\n", encoding="utf-8")

    assert resolve_run("--genres") == EXIT_FAILURE

    assert resolve_run.api.sent == []
    assert "MUSICBRAINZ_CONTACT" in caplog.text
    with Cache.open(resolve_run.cache) as cache:
        assert cache.export_genres("ZZX0Q2600001") == ("ashgaze",)


# --- the exports read at any depth and in zips, skipped whole when broken (#223)


def given_no_contact(run: ResolveRun) -> None:
    """A run that reads the exports and then stops before MusicBrainz is built."""
    given_manifest(run, "late-night", track(0, SMOKESTACK_ISRC))
    run.env_file.write_text("MUSICBRAINZ_CONTACT=\n", encoding="utf-8")


def export_genres(run: ResolveRun, *isrcs: str) -> list[tuple[str, ...]]:
    with Cache.open(run.cache) as cache:
        return [cache.export_genres(isrc) for isrc in isrcs]


def test_exports_at_any_depth_and_in_zips_are_read(resolve_run: ResolveRun) -> None:
    exports = resolve_run.root / "exports"
    exports.mkdir()
    write_current(exports, "top.csv", genre_row("ZZX0Q2600001", "ashgaze"))
    deep = exports / "2025" / "october"
    deep.mkdir(parents=True)
    write_current(deep, "deep.csv", genre_row("ZZX0Q2600002", "moss pop"))
    zip_of_exports(exports / "all.zip", inner=[genre_row("ZZX0Q2600003", "velvet drift")])
    given_no_contact(resolve_run)

    resolve_run("--genres")

    assert export_genres(resolve_run, "ZZX0Q2600001", "ZZX0Q2600002", "ZZX0Q2600003") == [
        ("ashgaze",),
        ("moss pop",),
        ("velvet drift",),
    ]
    assert resolve_run.api.sent == []


def test_names_from_an_export_since_deleted_stay_in_the_cache(resolve_run: ResolveRun) -> None:
    exports = resolve_run.root / "exports"
    exports.mkdir()
    write_current(exports, "gone.csv", genre_row("ZZX0Q2600001", "ashgaze"))
    write_current(exports, "kept.csv", genre_row("ZZX0Q2600002", "moss pop"))
    given_no_contact(resolve_run)
    resolve_run("--genres")
    (exports / "gone.csv").unlink()
    write_current(exports, "kept.csv", genre_row("ZZX0Q2600002", "quillcore"))

    resolve_run("--genres")

    assert export_genres(resolve_run, "ZZX0Q2600001", "ZZX0Q2600002") == [
        ("ashgaze",),
        ("quillcore",),
    ]


def test_a_file_that_is_not_an_export_or_is_broken_is_skipped_whole(
    resolve_run: ResolveRun, caplog: pytest.LogCaptureFixture
) -> None:
    exports = resolve_run.root / "exports"
    exports.mkdir()
    (exports / "notes.csv").write_text(
        "Track URI,Track Name,Artist Name(s),Genres\nx,Lantern Hour,The Quiet Ferns,ashgaze\n",
        encoding="utf-8",
    )
    write_current(
        exports,
        "broken.csv",
        genre_row("ZZX0Q2600001", "moss pop"),
        genre_row("ZZX0Q2600002", "moss pop")[:-1],
    )
    write_current(exports, "whole.csv", genre_row("ZZX0Q2600003", "velvet drift"))
    given_no_contact(resolve_run)

    resolve_run("--genres")

    assert export_genres(resolve_run, "ZZX0Q2600001", "ZZX0Q2600002", "ZZX0Q2600003") == [
        (),
        (),
        ("velvet drift",),
    ]
    assert "notes.csv" in caplog.text
    assert "broken.csv" in caplog.text
    assert "whole.csv" not in caplog.text


# --- the export step writes the cache and nothing else (#224)


def test_the_export_step_changes_no_manifest_and_makes_no_commit(
    resolve_run: ResolveRun,
) -> None:
    """Scenario: no manifest changes."""
    exports = resolve_run.root / "exports"
    deep = exports / "2025"
    deep.mkdir(parents=True)
    write_current(exports, "top.csv", genre_row(SMOKESTACK_ISRC, "ashgaze"))
    write_current(deep, "deep.csv", genre_row("ZZX0Q2600002", "moss pop,quillcore"))
    zip_of_exports(exports / "all.zip", inner=[genre_row("ZZX0Q2600003", "velvet drift")])
    given_manifest(resolve_run, "late-night", track(0, SMOKESTACK_ISRC), track(1, None))
    given_manifest(resolve_run, "liked-songs", track(0, TOMORROW_ISRC))
    resolve_run.env_file.write_text("MUSICBRAINZ_CONTACT=\n", encoding="utf-8")
    before = {path: path.read_bytes() for path in resolve_run.manifests.glob("*.json")}
    log = resolve_run.log()

    resolve_run("--genres")

    assert export_genres(resolve_run, SMOKESTACK_ISRC) == [("ashgaze",)]
    assert {path: path.read_bytes() for path in resolve_run.manifests.glob("*.json")} == before
    assert resolve_run.log() == log
    assert resolve_run.status() == ""


# --- the search by artist name: its cost, its limiter, its manifests (#232)


def nameless(position: int, artist: str) -> Track:
    """A pasted link's row: no ISRC, no MBID, one invented artist."""
    return replace(
        track(position, None, title=f"Pasted Song {position}"),
        spotify_id=None,
        artists=(artist,),
        album_artist=None,
        duration_ms=180_000 + position * 1000,
    )


def unheard(count: int) -> list[str]:
    return [f"Unheard Artist {number:02d}" for number in range(count)]


def test_the_pass_says_its_cost_first_and_a_second_run_asks_only_the_rest(
    resolve_run: ResolveRun, caplog: pytest.LogCaptureFixture
) -> None:
    """Scenario: the pass says its cost and can be resumed."""
    names = unheard(40)
    given_manifest(resolve_run, "pasted", *(nameless(n, name) for n, name in enumerate(names)))
    sent_at_cost: list[int] = []

    class Counting(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            if "name(s) to search for" in record.getMessage():
                sent_at_cost.append(len(resolve_run.api.sent))

    handler = Counting()
    logging.getLogger("deadwax.resolve.by_name").addHandler(handler)
    resolve_run.api.fail_after(10, service_unavailable())
    try:
        assert resolve_run("--genres") == EXIT_FAILURE
        first = list(resolve_run.api.artist_searches)
        resolve_run.api.recover()
        assert resolve_run("--genres") == EXIT_OK
    finally:
        logging.getLogger("deadwax.resolve.by_name").removeHandler(handler)

    assert sent_at_cost == [0, len(first)]
    assert "40 name(s) to search for, 0 already answered. That is at most 120" in caplog.text
    assert "30 name(s) to search for, 10 already answered. That is at most 90" in caplog.text
    answered = set(first[:10])
    asked_again = resolve_run.api.artist_searches[len(first) :]
    assert len(asked_again) == 30
    assert set(asked_again) == {artist_query(name) for name in names} - answered


def test_every_request_of_the_genres_run_waits_its_turn_at_one_limiter(
    resolve_run: ResolveRun,
) -> None:
    """Scenario: every request waits its turn -- the MBID lookups, the
    recording genres and the searches by name, spaced as one stream."""
    resolve_run.api.answer_with(SMOKESTACK_MBID, mb_recorded("recording_teardrop"))
    given_manifest(
        resolve_run,
        "mixed",
        track(0, SMOKESTACK_ISRC),
        *(nameless(n, name) for n, name in enumerate(unheard(3), start=1)),
    )

    assert resolve_run("--genres") == EXIT_OK

    stamps = resolve_run.api.at
    assert len(resolve_run.api.artist_searches) == 3
    assert len(stamps) == 5
    gaps = [later - earlier for earlier, later in zip(stamps, stamps[1:], strict=False)]
    assert all(gap >= MIN_REQUEST_INTERVAL_SECONDS for gap in gaps)


@pytest.mark.parametrize("outage", [False, True])
def test_the_search_by_name_changes_no_manifest_and_commits_nothing(
    resolve_run: ResolveRun, *, outage: bool
) -> None:
    """Scenario: no manifest changes -- whether the pass finishes or is stopped."""
    resolve_run.api.answer_artist_search(
        "Unheard Artist 00", mb_recorded("artist_search_velvet_harbour")
    )
    names = unheard(4)
    given_manifest(resolve_run, "pasted", *(nameless(n, name) for n, name in enumerate(names)))
    if outage:
        resolve_run.api.fail_after(2, service_unavailable())
    before = {path: path.read_bytes() for path in resolve_run.manifests.glob("*.json")}
    log = resolve_run.log()

    resolve_run("--genres")

    assert resolve_run.api.artist_searches
    assert {path: path.read_bytes() for path in resolve_run.manifests.glob("*.json")} == before
    assert resolve_run.log() == log
    assert resolve_run.status() == ""


# --- the names with no family, and the owner's genres.csv (#235)


def given_two_songs_with_export_genres(run: ResolveRun) -> None:
    """Two songs whose genres come from the exports, under invented names but one."""
    exports = run.root / "exports"
    exports.mkdir()
    write_current(
        exports,
        "late.csv",
        genre_row(SMOKESTACK_ISRC, "ashgaze,quillcore"),
        genre_row(TOMORROW_ISRC, "quillcore,electronic"),
    )
    run.api.answer_with(SMOKESTACK_MBID, mb_recorded("recording_teardrop"))
    run.api.answer_with(TOMORROW_MBID, mb_recorded("recording_teardrop"))
    given_manifest(run, "late-night", track(0, SMOKESTACK_ISRC), track(1, TOMORROW_ISRC))


def test_the_names_with_no_family_are_listed_most_songs_first(
    resolve_run: ResolveRun, caplog: pytest.LogCaptureFixture
) -> None:
    """Scenario: a name the tree does not know."""
    given_two_songs_with_export_genres(resolve_run)

    assert resolve_run("--genres") == EXIT_OK

    assert (
        "genres: 2 chosen name(s) have no family; a row in genres.csv gives one a parent:\n"
        "  quillcore — 2 song(s)\n"
        "  ashgaze — 1 song(s)"
    ) in caplog.text
    assert "electronic —" not in caplog.text


def test_a_name_the_owner_gives_a_family_leaves_the_list(
    resolve_run: ResolveRun, caplog: pytest.LogCaptureFixture
) -> None:
    """Scenario: the owner gives a name a family, as resolve --genres sees it."""
    given_two_songs_with_export_genres(resolve_run)
    (resolve_run.root / "genres.csv").write_text(
        "genre,parent\nAshgaze,hip hop\n", encoding="utf-8"
    )

    assert resolve_run("--genres") == EXIT_OK

    assert "genres: 1 chosen name(s) have no family" in caplog.text
    assert "ashgaze —" not in caplog.text


def test_a_genres_csv_without_its_header_stops_the_run_before_its_first_request(
    resolve_run: ResolveRun, caplog: pytest.LogCaptureFixture
) -> None:
    given_two_songs_with_export_genres(resolve_run)
    (resolve_run.root / "genres.csv").write_text("ashgaze,hip hop\n", encoding="utf-8")

    assert resolve_run("--genres") == EXIT_FAILURE

    assert resolve_run.api.sent == []
    assert "genres.csv line 1" in caplog.text


# --- a genres.csv that cannot be read is refused, naming the line (#237)


def test_a_malformed_row_stops_the_step_before_its_first_request(
    resolve_run: ResolveRun, caplog: pytest.LogCaptureFixture
) -> None:
    """Scenario: a malformed row stops the step."""
    given_two_songs_with_export_genres(resolve_run)
    before = {path: path.read_bytes() for path in resolve_run.manifests.glob("*.json")}
    (resolve_run.root / "genres.csv").write_text(
        "genre,parent\nashgaze,hip hop\n# quillcore below\nquillcore,rock,pop\n", encoding="utf-8"
    )

    assert resolve_run("--genres") == EXIT_FAILURE

    assert resolve_run.api.sent == []
    assert "genres.csv line 4" in caplog.text
    assert "have no family" not in caplog.text
    assert {path: path.read_bytes() for path in resolve_run.manifests.glob("*.json")} == before


@pytest.mark.parametrize(
    ("text", "named"),
    [
        ("genre,parent\nashgaze,rock\nquillcore,pop\nAshgaze,metal\n", "lines 2 and 4"),
        ("genre,parent\nashgaze,glimmerstep\n", "line 2: the parent 'glimmerstep'"),
    ],
)
def test_a_genres_csv_the_owner_must_fix_stops_the_run(
    resolve_run: ResolveRun, caplog: pytest.LogCaptureFixture, text: str, named: str
) -> None:
    given_two_songs_with_export_genres(resolve_run)
    (resolve_run.root / "genres.csv").write_text(text, encoding="utf-8")

    assert resolve_run("--genres") == EXIT_FAILURE

    assert resolve_run.api.sent == []
    assert f"genres.csv {named}" in caplog.text
