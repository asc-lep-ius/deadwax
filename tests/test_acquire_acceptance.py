"""The scenarios #6 was specified in, exercised end to end through the CLI.

Every search and every download below is answered from a recording. Nothing
here starts a process or reaches YouTube — which is the point as much as a
convenience, because the one thing this module must never do in anger is ask a
service that has told it to stop.
"""

from __future__ import annotations

import csv
from dataclasses import replace
from typing import TYPE_CHECKING

from conftest import (
    LOWTIDE_VIDEO,
    SILENT_OPUS,
    SMOKESTACK_SPOTIFY_ID,
    SMOKESTACK_VIDEO,
    SPOTDL_FIXTURES,
    YTDLP_FIXTURES,
    AcquireRun,
    Download,
    audio_packets,
    tool_output,
)

from deadwax.acquire import overrides
from deadwax.acquire.pacing import SECONDS_BETWEEN_VIDEO_FETCHES
from deadwax.acquire.runner import (
    CONSECUTIVE_FAILURE_LIMIT,
    SECONDS_BETWEEN_TRACKS,
    TOOL_FAILURE_LIMIT,
)
from deadwax.command import EXIT_FAILURE, EXIT_OK
from deadwax.library import fingerprint_index, identity, layout, tagging
from deadwax.snapshot import manifest
from deadwax.snapshot.manifest import Manifest, Track

if TYPE_CHECKING:
    import logging
    from collections.abc import Sequence
    from pathlib import Path

    import pytest

SMOKESTACK_ISRC = "USMC15746289"
TOMORROW_ISRC = "GBAYE0601498"
SMOKESTACK_MBID = "4c1d6a6e-7f1d-4a0e-9a3d-1f8b2c5d9e11"

#: The manifest duration the recorded search results are checked against.
SMOKESTACK_MS = 191_000


def track(
    position: int = 0,
    isrc: str | None = SMOKESTACK_ISRC,
    *,
    duration_ms: int | None = SMOKESTACK_MS,
    spotify_id: str | None = SMOKESTACK_SPOTIFY_ID,
) -> Track:
    return Track(
        position=position,
        isrc=isrc,
        spotify_id=spotify_id,
        title="Smokestack Lightning",
        artists=("Howlin' Wolf",),
        album="Moanin' in the Moonlight",
        album_artist="Howlin' Wolf",
        duration_ms=duration_ms,
        added_at="2024-03-01T18:22:41Z",
    )


def given_manifest(run: AcquireRun, stem: str, *tracks: Track) -> Path:
    path = run.manifests / f"{stem}.json"
    manifest.write(path, Manifest(stem, "spotify-id", "listener", "snap", tracks))
    return path


def given_one_good_candidate(run: AcquireRun) -> None:
    """A search that finds the recording, and a download that lands it."""
    run.tools.answers_search_with(tool_output(YTDLP_FIXTURES, "search_smokestack.jsonl"))
    run.tools.serves(
        SMOKESTACK_VIDEO,
        SMOKESTACK_ISRC,
        stdout=tool_output(SPOTDL_FIXTURES, "download_ok.txt"),
    )


# --- Scenario: Track is fetched without re-encoding ------------------------


def test_a_track_is_fetched_into_the_library(acquire_run: AcquireRun) -> None:
    """Scenario: Track is fetched without re-encoding."""
    given_manifest(acquire_run, "late-night", track())
    given_one_good_candidate(acquire_run)

    assert acquire_run("--download") == EXIT_OK

    assert list(acquire_run.library.rglob(f"*[[]{SMOKESTACK_ISRC}[]]*"))


def test_the_download_is_a_copy_rather_than_an_encode(acquire_run: AcquireRun) -> None:
    """ "And it was not passed through an encoder" — the flag that guarantees it."""
    given_manifest(acquire_run, "late-night", track())
    given_one_good_candidate(acquire_run)

    acquire_run("--download")

    argv = acquire_run.tools.calls[-1]
    assert argv[argv.index("--bitrate") + 1] == "disable"


def test_a_selection_limits_the_run_to_the_playlists_named(acquire_run: AcquireRun) -> None:
    given_manifest(acquire_run, "late-night", track())
    given_manifest(acquire_run, "unwanted", track(isrc="GBAYE6600504"))
    given_one_good_candidate(acquire_run)
    acquire_run.given_selection("late-night")

    acquire_run("--download")

    assert layout.find(acquire_run.library, SMOKESTACK_ISRC) is not None
    # One search and one download, not two of each: the other playlist holds
    # the same track and was not considered at all.
    assert len(acquire_run.tools.searches) == 1


def test_every_track_in_a_selected_playlist_is_taken(acquire_run: AcquireRun) -> None:
    """A playlist is wanted or it is not. Half a playlist is the bad outcome."""
    given_manifest(
        acquire_run,
        "late-night",
        track(),
        track(position=1, isrc="GBAYE6600504"),
        track(position=2, isrc="USPR37300012"),
    )
    given_one_good_candidate(acquire_run)
    acquire_run.given_selection("late-night")

    acquire_run("--download")

    # Searched, not necessarily downloaded: the point is that none was skipped
    # for being far down the list.
    assert len(acquire_run.tools.searches) == 3


def test_no_selection_file_still_means_everything(acquire_run: AcquireRun) -> None:
    given_manifest(acquire_run, "late-night", track())
    given_manifest(acquire_run, "also-wanted", track(isrc="GBAYE6600504"))
    given_one_good_candidate(acquire_run)

    acquire_run("--download")

    assert len(acquire_run.tools.searches) == 2


def test_all_overrides_a_selection(acquire_run: AcquireRun) -> None:
    given_manifest(acquire_run, "late-night", track())
    given_manifest(acquire_run, "unwanted", track(isrc="GBAYE6600504"))
    given_one_good_candidate(acquire_run)
    acquire_run.given_selection("late-night")

    acquire_run("--download", "--all")

    assert len(acquire_run.tools.searches) == 2


def test_naming_a_manifest_beats_the_selection(acquire_run: AcquireRun) -> None:
    given_manifest(acquire_run, "late-night", track())
    given_manifest(acquire_run, "named-explicitly", track(isrc="GBAYE6600504"))
    given_one_good_candidate(acquire_run)
    acquire_run.given_selection("late-night")

    acquire_run("--download", str(acquire_run.manifests / "named-explicitly.json"))

    assert len(acquire_run.tools.searches) == 1


def test_a_selected_name_matching_nothing_is_reported(
    acquire_run: AcquireRun, caplog: pytest.LogCaptureFixture
) -> None:
    """A run that quietly covered less than intended looks exactly like success."""
    given_manifest(acquire_run, "late-night", track())
    given_one_good_candidate(acquire_run)
    acquire_run.given_selection("late-night", "a playlist I deleted")

    acquire_run("--download")

    assert "a playlist I deleted" in caplog.text


def test_a_selection_matching_nothing_at_all_stops_the_run(
    acquire_run: AcquireRun, caplog: pytest.LogCaptureFixture
) -> None:
    given_manifest(acquire_run, "late-night", track())
    given_one_good_candidate(acquire_run)
    acquire_run.given_selection("nothing that exists")

    assert acquire_run("--download") == EXIT_FAILURE
    assert acquire_run.tools.searches == []


def test_deselecting_a_playlist_loses_nothing(acquire_run: AcquireRun) -> None:
    """The manifest stays whole; the tracks are simply not downloaded yet."""
    given_manifest(acquire_run, "later", track())
    given_manifest(acquire_run, "now", track(isrc="GBAYE6600504"))
    given_one_good_candidate(acquire_run)
    acquire_run.given_selection("now")
    acquire_run("--download")
    searched_when_deselected = len(acquire_run.tools.searches)

    before = (acquire_run.manifests / "later.json").read_bytes()
    acquire_run.given_selection("now", "later")
    acquire_run("--download")

    assert (acquire_run.manifests / "later.json").read_bytes() == before
    assert searched_when_deselected == 1
    assert len(acquire_run.tools.searches) > searched_when_deselected


def given_a_duplicate_of_the_library(run: AcquireRun) -> None:
    """A track whose audio the library already holds under a different key."""
    existing = run.given_library_file(SMOKESTACK_ISRC)
    tagging.write_fields(existing, {tagging.FINGERPRINT_FIELD: "AQADtGENERIC"})
    # A different recording as far as the metadata is concerned.
    given_manifest(run, "late-night", track(isrc="GBAYE6600504"))
    given_one_good_candidate(run)
    run.tools.serves(
        SMOKESTACK_VIDEO, "GBAYE6600504", stdout=tool_output(SPOTDL_FIXTURES, "download_ok.txt")
    )
    run.tools.fingerprints = {}  # fpcalc installed; every file prints the same


def test_the_same_audio_under_a_different_key_is_reported_and_still_filed(
    acquire_run: AcquireRun, caplog: pytest.LogCaptureFixture
) -> None:
    """What metadata cannot answer: "potsu - bossa uh" and "Bossa Uh" hash apart.

    Both identities get a file. Two ISRCs for one recording is routine -- the
    industry issues them per release -- and both are identities a manifest may
    name, so deleting the second download would leave a key that resolves to
    nothing: fetched again on every run, and omitted from every playlist that
    names it.
    """
    given_a_duplicate_of_the_library(acquire_run)

    assert acquire_run("--download") == EXIT_OK

    assert layout.find(acquire_run.library, "GBAYE6600504") is not None
    assert layout.staged(acquire_run.library) == []
    assert "already holds under another key" in caplog.text


def test_both_identities_resolve_so_neither_playlist_comes_out_short(
    acquire_run: AcquireRun,
) -> None:
    """render indexes the library by key, and a missing key is a missing entry."""
    given_a_duplicate_of_the_library(acquire_run)

    acquire_run("--download")

    indexed = layout.index(acquire_run.library)
    assert SMOKESTACK_ISRC in indexed
    assert "GBAYE6600504" in indexed


def test_a_duplicate_is_not_fetched_again_on_the_next_run(acquire_run: AcquireRun) -> None:
    """The half that cannot be seen in a single run, and the whole of the bug.

    A discarded duplicate left no file carrying its key, so the next run
    believed it was missing and spent a paced request fetching it again --
    every run, without end.
    """
    given_a_duplicate_of_the_library(acquire_run)
    acquire_run("--download")
    searched, downloaded = len(acquire_run.tools.searches), len(acquire_run.tools.attempted)

    assert acquire_run("--download") == EXIT_OK

    assert len(acquire_run.tools.searches) == searched
    assert len(acquire_run.tools.attempted) == downloaded


def test_the_downloaded_audio_is_never_deleted_on_a_fingerprints_say_so(
    acquire_run: AcquireRun,
) -> None:
    """Chromaprint trades precision for search speed, by its own description."""
    given_a_duplicate_of_the_library(acquire_run)

    acquire_run("--download")

    landed = layout.find(acquire_run.library, "GBAYE6600504")
    assert landed is not None
    assert landed.stat().st_size > 0


# --- #58: the first adoption does not read the whole library ---------------


def given_an_indexed_library(run: AcquireRun, printed: str) -> list[Path]:
    """A library an earlier run already indexed, and a track to fetch beside it."""
    files = [run.given_library_file(SMOKESTACK_ISRC)]
    for name, isrc in (("Spoonful", "USMC16046290"), ("Evil", "USMC15446291")):
        other = run.library / f"Howlin' Wolf/Moanin'/{name} [{isrc}].opus"
        other.write_bytes(SILENT_OPUS.read_bytes())
        files.append(other)
    for index, path in enumerate(files):
        tagging.write_fields(path, {tagging.FINGERPRINT_FIELD: f"{printed}{'-' * index}"})
    assert set(layout.index(run.library).values()) == set(files)
    fingerprint_index.known(layout.index(run.library).values(), run.fingerprint_cache)
    given_manifest(run, "late-night", track(isrc="GBAYE6600504"))
    given_one_good_candidate(run)
    run.tools.serves(
        SMOKESTACK_VIDEO, "GBAYE6600504", stdout=tool_output(SPOTDL_FIXTURES, "download_ok.txt")
    )
    run.tools.fingerprints = {}  # fpcalc installed; every download prints AQADtGENERIC
    return files


def tag_reads(monkeypatch: pytest.MonkeyPatch) -> list[Path]:
    """Every file whose tags were read; ``read_field`` goes through ``read_fields``."""
    read: list[Path] = []
    original = tagging.read_fields

    def read_fields(path: Path, fields: Sequence[str]) -> dict[str, str] | None:
        read.append(path)
        return original(path, fields)

    monkeypatch.setattr(tagging, "read_fields", read_fields)
    return read


def test_a_run_adopts_its_first_track_without_reading_the_indexed_library(
    acquire_run: AcquireRun, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Scenario: A run on a cold cache adopts its first track promptly."""
    indexed = given_an_indexed_library(acquire_run, "AQADalreadyhere")
    read = tag_reads(monkeypatch)

    assert acquire_run("--download") == EXIT_OK

    assert layout.find(acquire_run.library, "GBAYE6600504") is not None
    assert not set(indexed) & set(read)


def test_a_duplicate_is_still_caught_from_the_kept_index(
    acquire_run: AcquireRun, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Scenario: Fingerprint dedupe still catches a duplicate."""
    indexed = given_an_indexed_library(acquire_run, "AQADtGENERIC")
    before = (acquire_run.manifests / "late-night.json").read_bytes()
    read = tag_reads(monkeypatch)

    assert acquire_run("--download") == EXIT_OK

    assert "already holds under another key" in caplog.text
    assert str(indexed[0]) in caplog.text
    assert not set(indexed) & set(read)
    assert (acquire_run.manifests / "late-night.json").read_bytes() == before


def test_a_broken_fingerprint_cache_never_strands_a_download(acquire_run: AcquireRun) -> None:
    """It is asked after the download, so failing there would leave the file in staging."""
    given_an_indexed_library(acquire_run, "AQADalreadyhere")
    acquire_run.fingerprint_cache.write_bytes(b"not a database at all " * 200)

    assert acquire_run("--download") == EXIT_OK

    assert layout.find(acquire_run.library, "GBAYE6600504") is not None
    assert layout.staged(acquire_run.library) == []


def test_without_fpcalc_the_run_is_degraded_not_wrong(
    acquire_run: AcquireRun, caplog: pytest.LogCaptureFixture
) -> None:
    """Identity does not depend on fingerprinting, so a missing tool is not a stop."""
    given_manifest(acquire_run, "late-night", track())
    given_one_good_candidate(acquire_run)
    assert acquire_run.tools.fingerprints is None  # not installed

    assert acquire_run("--download") == EXIT_OK

    assert layout.find(acquire_run.library, SMOKESTACK_ISRC) is not None
    assert "not installed" in caplog.text


def test_provenance_is_written_on_the_file_not_expressed_by_a_folder(
    acquire_run: AcquireRun,
) -> None:
    """A playlist mixing a Spotify track and a YouTube rip is the point."""
    given_manifest(acquire_run, "late-night", track())
    given_one_good_candidate(acquire_run)

    acquire_run("--download")

    landed = layout.find(acquire_run.library, SMOKESTACK_ISRC)
    assert landed is not None
    assert tagging.read_field(landed, tagging.SOURCE_FIELD) == "spotify"
    assert tagging.read_field(landed, tagging.KEY_FIELD) == SMOKESTACK_ISRC


def test_debris_in_staging_is_never_adopted_as_this_download(
    acquire_run: AcquireRun, caplog: pytest.LogCaptureFixture
) -> None:
    """The one corruption this project exists to prevent, arrived at by being helpful.

    A file left in staging by a run that died between downloading and tagging
    looks exactly like a fresh download. Taking it writes one recording's ISRC
    onto another's audio.
    """
    given_manifest(acquire_run, "late-night", track())
    given_one_good_candidate(acquire_run)
    # The download reports success and writes nothing, which is what spotDL does
    # when it decides the file is already there.
    acquire_run.tools.downloads[SMOKESTACK_VIDEO] = Download(
        stdout=tool_output(SPOTDL_FIXTURES, "download_ok.txt"), writes=None
    )
    debris = layout.staging_root(acquire_run.library) / "Someone Else" / "Album" / "Other.opus"
    debris.parent.mkdir(parents=True)
    debris.write_bytes(SILENT_OPUS.read_bytes())

    acquire_run("--download")

    assert layout.find(acquire_run.library, SMOKESTACK_ISRC) is None
    assert debris.exists()
    assert tagging.read_isrc(debris) is None


def test_a_download_alongside_debris_still_takes_the_right_file(
    acquire_run: AcquireRun,
) -> None:
    """What appeared is the answer; what is newest is a guess."""
    given_manifest(acquire_run, "late-night", track())
    given_one_good_candidate(acquire_run)
    debris = layout.staging_root(acquire_run.library) / "Someone Else" / "Album" / "Other.opus"
    debris.parent.mkdir(parents=True)
    debris.write_bytes(SILENT_OPUS.read_bytes())

    acquire_run("--download")

    landed = layout.find(acquire_run.library, SMOKESTACK_ISRC)
    assert landed is not None
    assert landed.name.startswith("Track ")
    assert debris.exists()
    assert tagging.read_isrc(debris) is None


def test_the_library_path_carries_the_recording_identity(acquire_run: AcquireRun) -> None:
    """What makes the skip-if-present check possible at all — written by deadwax.

    The downloader is pointed at staging and never told the ISRC, because it
    renders the field empty. The file only reaches the library once deadwax has
    put the identity in it (#12).
    """
    given_manifest(acquire_run, "late-night", track())
    given_one_good_candidate(acquire_run)

    acquire_run("--download")

    argv = acquire_run.tools.calls[-1]
    template = argv[argv.index("--output") + 1]
    assert template.startswith(str(layout.staging_root(acquire_run.library)))
    assert "{isrc}" not in template

    landed = layout.find(acquire_run.library, SMOKESTACK_ISRC)
    assert landed is not None
    assert f"[{SMOKESTACK_ISRC}]" in landed.name
    assert tagging.read_isrc(landed) == SMOKESTACK_ISRC
    assert layout.staged(acquire_run.library) == []


def test_a_new_track_is_tagged_with_the_mbid_its_manifest_resolved(
    acquire_run: AcquireRun,
) -> None:
    """#25 scenario 1: the MBID resolve found travels into the file, audio untouched."""
    given_manifest(
        acquire_run, "late-night", replace(track(), musicbrainz_recording_id=SMOKESTACK_MBID)
    )
    given_one_good_candidate(acquire_run)

    acquire_run("--download")

    landed = layout.find(acquire_run.library, SMOKESTACK_ISRC)
    assert landed is not None
    assert tagging.read_field(landed, tagging.MBID_FIELD) == SMOKESTACK_MBID
    assert audio_packets(landed) == audio_packets(SILENT_OPUS)


def test_a_track_without_an_mbid_lands_without_one(acquire_run: AcquireRun) -> None:
    given_manifest(acquire_run, "late-night", track())
    given_one_good_candidate(acquire_run)

    acquire_run("--download")

    landed = layout.find(acquire_run.library, SMOKESTACK_ISRC)
    assert landed is not None
    assert tagging.read_field(landed, tagging.MBID_FIELD) is None


def test_the_cookie_jar_reaches_both_tools(acquire_run: AcquireRun) -> None:
    """The jar secrets/.env names, when the user has chosen to configure one."""
    given_manifest(acquire_run, "late-night", track())
    given_one_good_candidate(acquire_run)

    acquire_run("--download")

    search, download = acquire_run.tools.calls
    assert "--cookies" in search
    assert "--cookie-file" in download


def test_tracks_are_paced_apart_rather_than_fetched_at_once(acquire_run: AcquireRun) -> None:
    """Sequential, spaced, and with no flag anywhere to make it otherwise."""
    given_manifest(acquire_run, "late-night", track(0), track(1, TOMORROW_ISRC))
    acquire_run.tools.answers_search_with(tool_output(YTDLP_FIXTURES, "search_smokestack.jsonl"))
    acquire_run.tools.serves(SMOKESTACK_VIDEO, SMOKESTACK_ISRC)

    acquire_run("--download")

    # Two tracks, a search and a download each, three gaps between the four.
    assert acquire_run.clock.now >= 3 * SECONDS_BETWEEN_TRACKS


# --- Scenario: the rate does not depend on where a playlist came from (#23) ---


def video_track(position: int, title: str, video_id: str) -> Track:
    """A row imported from a YouTube playlist: its own video id, no Spotify record."""
    return replace(track(position, None, spotify_id=None), title=title, youtube_id=video_id)


def given_a_mixed_library(run: AcquireRun) -> None:
    """One playlist that has to search, and one that already knows its videos."""
    given_manifest(run, "late-night", track(0))
    given_manifest(
        run,
        "synth-finds",
        video_track(0, "Ani Kuni", "AniKuniVid1"),
        video_track(1, "Plastic Desires", "PlasticVid2"),
    )
    given_one_good_candidate(run)


def forecast_line(caplog: pytest.LogCaptureFixture) -> logging.LogRecord:
    return next(record for record in caplog.records if "run may fetch" in record.getMessage())


def test_a_download_run_says_what_rate_it_will_work_at_before_it_asks_anything(
    acquire_run: AcquireRun, caplog: pytest.LogCaptureFixture
) -> None:
    given_a_mixed_library(acquire_run)

    acquire_run("--download")

    forecast = forecast_line(caplog)
    said = forecast.getMessage()
    assert "may fetch 3 track(s)" in said
    assert "1 found by a search first (late-night 1)" in said
    assert "2 by a video id already on file (synth-finds 2)" in said
    assert "2.5 a minute" in said
    assert "about 5 requests a minute" in said
    first_track = next(
        index
        for index, record in enumerate(caplog.records)
        if record.name == "deadwax.acquire.runner"
    )
    assert caplog.records.index(forecast) < first_track


def test_the_forecast_stops_where_the_cap_does(
    acquire_run: AcquireRun, caplog: pytest.LogCaptureFixture
) -> None:
    given_a_mixed_library(acquire_run)

    acquire_run("--download", "--limit", "1")

    assert "may fetch 1 track(s)" in forecast_line(caplog).getMessage()


def test_a_recording_two_playlists_share_is_forecast_once(
    acquire_run: AcquireRun, caplog: pytest.LogCaptureFixture
) -> None:
    """The walk finds it present the second time, so it is one fetch, not two."""
    shared = video_track(0, "Ani Kuni", "AniKuniVid1")
    given_manifest(acquire_run, "synth-finds", shared)
    given_manifest(acquire_run, "summer", shared)

    acquire_run("--download")

    assert "may fetch 1 track(s)" in forecast_line(caplog).getMessage()


def test_video_fetches_leave_at_the_same_rate_by_either_route(acquire_run: AcquireRun) -> None:
    """The issue's own test plan, end to end: tools that cost no time, so only
    the pacer spaces anything, and the searched track meets the same ceiling
    the two direct ones do."""
    given_a_mixed_library(acquire_run)

    acquire_run("--download")

    fetched = acquire_run.tools.video_fetches_at
    assert len(fetched) == 3
    gaps = [later - earlier for earlier, later in zip(fetched, fetched[1:], strict=False)]
    assert gaps == [SECONDS_BETWEEN_VIDEO_FETCHES, SECONDS_BETWEEN_VIDEO_FETCHES]


# --- Scenario: Duration mismatch is rejected -------------------------------


def test_a_live_version_is_rejected_and_the_next_candidate_tried(
    acquire_run: AcquireRun,
) -> None:
    """Scenario: Duration mismatch is rejected."""
    given_manifest(acquire_run, "late-night", track())
    acquire_run.tools.answers_search_with(
        tool_output(YTDLP_FIXTURES, "search_after_two_rejections.jsonl")
    )
    acquire_run.tools.serves(SMOKESTACK_VIDEO, SMOKESTACK_ISRC)

    assert acquire_run("--download") == EXIT_OK

    assert acquire_run.tools.attempted == [SMOKESTACK_VIDEO]


def test_a_page_of_wrong_lengths_downloads_nothing(acquire_run: AcquireRun) -> None:
    """A live cut, an hour-long loop and a radio edit are three ways of being wrong."""
    given_manifest(acquire_run, "late-night", track())
    acquire_run.tools.answers_search_with(tool_output(YTDLP_FIXTURES, "search_live_only.jsonl"))

    assert acquire_run("--download") == EXIT_OK

    assert acquire_run.tools.attempted == []
    assert acquire_run.rows(acquire_run.unmatched)[0]["isrc"] == SMOKESTACK_ISRC


# --- Scenario: Unmatched track is reported, never silently skipped ---------


def test_an_unmatched_track_is_written_to_the_report_with_its_reason(
    acquire_run: AcquireRun,
) -> None:
    """Scenario: Unmatched track is reported, never silently skipped."""
    given_manifest(acquire_run, "late-night", track())
    acquire_run.tools.answers_search_with(tool_output(YTDLP_FIXTURES, "search_empty.jsonl"))

    acquire_run("--download")

    row = acquire_run.rows(acquire_run.unmatched)[0]
    assert row["isrc"] == SMOKESTACK_ISRC
    assert row["title"] == "Smokestack Lightning"
    assert row["reason"]
    assert row["youtube_id"] == ""


def test_the_run_summary_counts_the_unmatched(
    acquire_run: AcquireRun, caplog: pytest.LogCaptureFixture
) -> None:
    """ "And the run summary states how many tracks are unmatched"."""
    given_manifest(acquire_run, "late-night", track())
    acquire_run.tools.answers_search_with(tool_output(YTDLP_FIXTURES, "search_empty.jsonl"))

    acquire_run("--download")

    assert "1 track(s) could not be acquired" in caplog.text


def test_a_track_with_no_isrc_is_fetched_under_a_derived_key(
    acquire_run: AcquireRun,
) -> None:
    """#14: no ISRC is not the same as no identity, and used to be treated as one.

    A remix by a producer with three hundred followers will never have an ISRC.
    It has a title, an artist and a duration, which is enough to say which
    recording it is.
    """
    given_manifest(acquire_run, "late-night", track(isrc=None))
    given_one_good_candidate(acquire_run)

    acquire_run("--download")

    key = identity.key_for(track(isrc=None))
    assert key is not None
    assert identity.is_local(key)
    landed = layout.find(acquire_run.library, key)
    assert landed is not None
    assert f"[{key}]" in landed.name


def test_a_track_with_nothing_to_identify_it_is_reported_rather_than_passed_over(
    acquire_run: AcquireRun, caplog: pytest.LogCaptureFixture
) -> None:
    """No ISRC, no title and no artist: there is nothing to derive a key from."""
    bare = Track(0, None, None, None, (), None, None, 187_000, None)
    given_manifest(acquire_run, "late-night", bare)

    acquire_run("--download")

    assert "nothing to identify it by" in caplog.text
    assert acquire_run.tools.calls == []


def test_a_report_keeps_rows_this_run_never_looked_at(acquire_run: AcquireRun) -> None:
    """A capped run rewriting the report from what it saw would retract the rest."""
    given_manifest(acquire_run, "late-night", track())
    acquire_run.unmatched.write_text(
        "isrc,youtube_id,reason,title,artists,album,manifest\n"
        f"{TOMORROW_ISRC},,nothing on YouTube Music,Tomorrow Never Knows,Beatles,Revolver,old\n",
        encoding="utf-8",
    )
    acquire_run.tools.answers_search_with(tool_output(YTDLP_FIXTURES, "search_empty.jsonl"))

    acquire_run("--download")

    assert {row["isrc"] for row in acquire_run.rows(acquire_run.unmatched)} == {
        SMOKESTACK_ISRC,
        TOMORROW_ISRC,
    }


# --- Scenario: Manual override wins ----------------------------------------


def given_annotation(run: AcquireRun, isrc: str, video_id: str) -> None:
    """The report, after somebody has looked the track up and filled the column in.

    Writes the one cell a person writes, and leaves every other column of an
    existing report alone. An earlier version replaced the whole file with a
    seven-column row, which silently deleted the ``gone`` and ``no_match``
    records that the tests about overriding them exist to override -- so those
    tests passed against a report that no longer said anything, and went on
    passing with the production guards deleted.

    The column list comes from :data:`overrides.UNMATCHED_FIELDS` rather than
    being spelled out here, so a column added to the report cannot go on being
    dropped by the helper that is meant to preserve it.
    """
    fields = list(overrides.UNMATCHED_FIELDS)
    if run.unmatched.exists():
        with run.unmatched.open(encoding="utf-8", newline="") as handle:
            rows = list(csv.DictReader(handle))
        for row in rows:
            if row.get("isrc") == isrc:
                row["youtube_id"] = video_id
    else:
        rows = [
            {
                **dict.fromkeys(fields, ""),
                "isrc": isrc,
                "youtube_id": video_id,
                "reason": "no candidate within 5s",
                "title": "Smokestack Lightning",
                "artists": "Howlin' Wolf",
                "album": "Moanin'",
                "manifest": "x",
            }
        ]
    with run.unmatched.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields)
        writer.writeheader()
        writer.writerows({field: row.get(field, "") for field in fields} for row in rows)


def test_an_annotated_id_is_used_without_searching(acquire_run: AcquireRun) -> None:
    """Scenario: Manual override wins."""
    given_manifest(acquire_run, "late-night", track())
    given_annotation(acquire_run, SMOKESTACK_ISRC, SMOKESTACK_VIDEO)
    acquire_run.tools.serves(SMOKESTACK_VIDEO, SMOKESTACK_ISRC)

    assert acquire_run("--download") == EXIT_OK

    assert acquire_run.tools.searches == []
    assert acquire_run.tools.attempted == [SMOKESTACK_VIDEO]


def test_an_annotation_survives_the_report_being_rewritten(acquire_run: AcquireRun) -> None:
    """ "And the override is persisted so it survives future runs"."""
    given_manifest(acquire_run, "late-night", track())
    given_annotation(acquire_run, SMOKESTACK_ISRC, SMOKESTACK_VIDEO)
    acquire_run.tools.serves(SMOKESTACK_VIDEO, SMOKESTACK_ISRC)

    acquire_run("--download")

    assert acquire_run.rows(acquire_run.overrides) == [
        {"isrc": SMOKESTACK_ISRC, "youtube_id": SMOKESTACK_VIDEO, "title": "Smokestack Lightning"}
    ]
    assert acquire_run.rows(acquire_run.unmatched) == []


def test_a_filed_override_is_still_used_after_the_report_forgets_it(
    acquire_run: AcquireRun,
) -> None:
    """The run after the one that worked is where a lost decision would show up."""
    given_manifest(acquire_run, "late-night", track())
    given_annotation(acquire_run, SMOKESTACK_ISRC, SMOKESTACK_VIDEO)
    acquire_run.tools.serves(SMOKESTACK_VIDEO, SMOKESTACK_ISRC)
    acquire_run("--download")
    next(acquire_run.library.rglob("*.opus")).unlink()

    acquire_run("--download")

    assert acquire_run.tools.searches == []
    assert acquire_run.tools.attempted == [SMOKESTACK_VIDEO, SMOKESTACK_VIDEO]


def test_a_dry_run_files_the_annotation_too(acquire_run: AcquireRun) -> None:
    """A dry run is the likeliest thing to follow an edit. It must not eat it."""
    given_manifest(acquire_run, "late-night", track())
    given_annotation(acquire_run, SMOKESTACK_ISRC, SMOKESTACK_VIDEO)

    acquire_run()

    assert acquire_run.rows(acquire_run.overrides)[0]["youtube_id"] == SMOKESTACK_VIDEO


def test_a_watch_link_is_accepted_where_an_id_was_asked_for(acquire_run: AcquireRun) -> None:
    """Humans paste URLs, and the only manual step should not need instructions."""
    given_manifest(acquire_run, "late-night", track())
    given_annotation(acquire_run, SMOKESTACK_ISRC, f"https://youtu.be/{SMOKESTACK_VIDEO}")
    acquire_run.tools.serves(SMOKESTACK_VIDEO, SMOKESTACK_ISRC)

    acquire_run("--download")

    assert acquire_run.tools.attempted == [SMOKESTACK_VIDEO]


def test_a_typo_in_the_column_is_refused_rather_than_run(
    acquire_run: AcquireRun, caplog: pytest.LogCaptureFixture
) -> None:
    """Whatever is in that column ends up in an argv."""
    given_manifest(acquire_run, "late-night", track())
    given_annotation(acquire_run, SMOKESTACK_ISRC, "$(rm -rf ~)")
    acquire_run.tools.answers_search_with(tool_output(YTDLP_FIXTURES, "search_empty.jsonl"))

    acquire_run("--download")

    assert acquire_run.rows(acquire_run.overrides) == []
    assert "not a YouTube video id" in caplog.text


# --- Scenario: Already-acquired tracks are not refetched -------------------


def test_a_track_already_in_the_library_asks_nobody_anything(acquire_run: AcquireRun) -> None:
    """Scenario: Already-acquired tracks are not refetched."""
    given_manifest(acquire_run, "late-night", track())
    acquire_run.given_library_file(SMOKESTACK_ISRC)

    assert acquire_run("--download") == EXIT_OK

    assert acquire_run.tools.calls == []


def test_a_second_run_of_a_fetched_playlist_is_free(acquire_run: AcquireRun) -> None:
    """The check is against the file that landed, not against a note of the run."""
    given_manifest(acquire_run, "late-night", track())
    given_one_good_candidate(acquire_run)
    acquire_run("--download")
    made = len(acquire_run.tools.calls)

    assert acquire_run("--download") == EXIT_OK

    assert len(acquire_run.tools.calls) == made


def test_a_dry_run_makes_no_request_at_all(
    acquire_run: AcquireRun, caplog: pytest.LogCaptureFixture
) -> None:
    """The default. It answers from the manifest and the library, and asks nobody."""
    given_manifest(acquire_run, "late-night", track())
    given_one_good_candidate(acquire_run)

    assert acquire_run() == EXIT_OK

    assert acquire_run.tools.calls == []
    assert "1 track(s) would be fetched" in caplog.text


def test_a_dry_run_leaves_the_report_alone(acquire_run: AcquireRun) -> None:
    """It evaluated no candidate, so it has no verdict to overwrite one with."""
    given_manifest(acquire_run, "late-night", track())
    acquire_run.unmatched.write_text(
        "isrc,youtube_id,reason,title,artists,album,manifest\n"
        f"{TOMORROW_ISRC},,nothing on YouTube Music,Tomorrow,Beatles,Revolver,old\n",
        encoding="utf-8",
    )
    before = acquire_run.unmatched.read_bytes()

    acquire_run()

    assert acquire_run.unmatched.read_bytes() == before


def test_the_cap_stops_a_run_and_says_what_is_left(
    acquire_run: AcquireRun, caplog: pytest.LogCaptureFixture
) -> None:
    """A full re-sync is the expensive mistake; the cap is what makes it impossible."""
    given_manifest(acquire_run, "late-night", track(0), track(1, TOMORROW_ISRC))
    given_one_good_candidate(acquire_run)

    assert acquire_run("--download", "--limit", "1") == EXIT_OK

    assert len(acquire_run.tools.attempted) == 1
    assert "1 left for the next run" in caplog.text


# --- Scenario: Bot detection degrades safely -------------------------------


def test_a_bot_challenge_stops_the_run_rather_than_hammering(acquire_run: AcquireRun) -> None:
    """Scenario: Bot detection degrades safely."""
    given_manifest(acquire_run, "late-night", track(0), track(1, TOMORROW_ISRC))
    acquire_run.tools.answers_search_with(
        stderr=tool_output(YTDLP_FIXTURES, "search_bot_detection.txt")
    )

    assert acquire_run("--download") == EXIT_FAILURE

    assert len(acquire_run.tools.searches) == 1


def test_a_block_is_reported_as_a_block_and_not_as_a_missing_song(
    acquire_run: AcquireRun, caplog: pytest.LogCaptureFixture
) -> None:
    """ "And the failure is reported as bot detection, distinctly from a no-match"."""
    given_manifest(acquire_run, "late-night", track())
    acquire_run.tools.answers_search_with(
        stderr=tool_output(YTDLP_FIXTURES, "search_bot_detection.txt")
    )

    acquire_run("--download")

    assert "bot challenge" in caplog.text
    assert acquire_run.rows(acquire_run.unmatched) == []


def test_everything_fetched_before_a_block_is_kept(acquire_run: AcquireRun) -> None:
    """ "And every track acquired before the block is retained"."""
    given_manifest(acquire_run, "late-night", track())
    given_one_good_candidate(acquire_run)
    acquire_run("--download")

    given_manifest(acquire_run, "later", track(0, TOMORROW_ISRC))
    acquire_run.tools.answers_search_with(
        stderr=tool_output(YTDLP_FIXTURES, "search_bot_detection.txt")
    )

    assert acquire_run("--download") == EXIT_FAILURE

    assert list(acquire_run.library.rglob(f"*[[]{SMOKESTACK_ISRC}[]]*"))


def test_a_block_during_the_download_stops_the_run_too(acquire_run: AcquireRun) -> None:
    """The challenge can arrive at either request; both mean stop."""
    given_manifest(acquire_run, "late-night", track(0), track(1, TOMORROW_ISRC))
    acquire_run.tools.answers_search_with(tool_output(YTDLP_FIXTURES, "search_smokestack.jsonl"))
    acquire_run.tools.serves(
        SMOKESTACK_VIDEO,
        stdout=tool_output(SPOTDL_FIXTURES, "download_bot_detection.txt"),
        returncode=1,
    )

    assert acquire_run("--download") == EXIT_FAILURE

    assert acquire_run.tools.attempted == [SMOKESTACK_VIDEO]


def test_an_age_restricted_video_does_not_stop_the_run(acquire_run: AcquireRun) -> None:
    """Scenario: one video's rating must not cost the rest of the walk.

    The gate is worded "Sign in to confirm your age", which contains a block
    phrase verbatim. An age-restricted upload sits at a fixed place in the
    manifest, so a run that read it as a challenge stopped in the same place
    every time it was reached, and never got to the tracks behind it.

    More of them than the breaker's limit, because an age-restricted upload is
    not evidence the service has gone quiet: it answered, and answered about
    that video. Counting them would stall a run that is working.
    """
    wanted = CONSECUTIVE_FAILURE_LIMIT + 3
    given_manifest(acquire_run, "late-night", *many_tracks(wanted))
    acquire_run.tools.answers_search_with(tool_output(YTDLP_FIXTURES, "search_smokestack.jsonl"))
    acquire_run.tools.default_download = Download(
        returncode=1, stdout="ERROR: [youtube] dzX_OKRlqzI: Sign in to confirm your age"
    )

    assert acquire_run("--download") == EXIT_OK

    assert len(acquire_run.tools.attempted) == wanted


def test_an_age_gate_relayed_by_spotdl_is_not_a_tool_failure(acquire_run: AcquireRun) -> None:
    """Scenario: spotDL relays an age gate. The production shape of #22.

    spotDL catches yt-dlp's exception, exits **zero**, writes nothing, and says
    only "YT-DLP download error". The reason is reachable, at DEBUG, hard-wrapped
    at eighty columns so that "Sign in to confirm" survives the break and
    "confirm your age" does not.

    Unclassified it lands on ``nothing-written``, which is a tool failure: it
    spends the breaker, and it is retried on every pass because nothing records
    it. Classified as a block instead -- which is what the wrapped text says if
    whitespace is taken literally -- it stops the run outright. Neither is what
    a rating on one upload means.
    """
    wanted = CONSECUTIVE_FAILURE_LIMIT + 3
    given_manifest(acquire_run, "late-night", *many_tracks(wanted))
    acquire_run.tools.answers_search_with(tool_output(YTDLP_FIXTURES, "search_smokestack.jsonl"))
    acquire_run.tools.default_download = Download(
        stdout=tool_output(SPOTDL_FIXTURES, "download_age_restricted_wrapped.txt"),
        returncode=0,
        writes=None,
    )

    assert acquire_run("--download") == EXIT_OK

    assert len(acquire_run.tools.attempted) == wanted
    reasons = {row["reason"] for row in acquire_run.rows(acquire_run.unmatched)}
    assert all("age-restricted" in reason for reason in reasons)
    assert not any("nothing-written" in reason for reason in reasons)


def test_a_run_of_deleted_videos_does_not_stop_the_run(acquire_run: AcquireRun) -> None:
    """A playlist of old YouTube sources rots; that is not the service refusing us."""
    wanted = CONSECUTIVE_FAILURE_LIMIT + 3
    given_manifest(acquire_run, "late-night", *many_tracks(wanted))
    acquire_run.tools.answers_search_with(tool_output(YTDLP_FIXTURES, "search_smokestack.jsonl"))
    acquire_run.tools.default_download = Download(
        returncode=1, stdout="ERROR: [youtube] XK_RkH7aHb8: Video unavailable"
    )

    assert acquire_run("--download") == EXIT_OK

    assert len(acquire_run.tools.attempted) == wanted


def test_a_track_that_did_not_match_is_not_searched_for_again(
    acquire_run: AcquireRun,
) -> None:
    """Scenario: the answer is deterministic, so paying for it twice buys nothing.

    196 tracks doing this every pass is what starved the run's cap down to
    twenty-odd acquisitions a pass.
    """
    given_manifest(acquire_run, "late-night", track())
    acquire_run.tools.answers_search_with(tool_output(YTDLP_FIXTURES, "search_empty.jsonl"))

    acquire_run("--download")
    first = len(acquire_run.tools.searches)
    acquire_run("--download")

    assert len(acquire_run.tools.searches) == first


def test_the_retry_flag_searches_for_them_again(acquire_run: AcquireRun) -> None:
    """Somebody may have uploaded a better copy since; the way back in."""
    given_manifest(acquire_run, "late-night", track())
    acquire_run.tools.answers_search_with(tool_output(YTDLP_FIXTURES, "search_empty.jsonl"))
    acquire_run("--download")
    first = len(acquire_run.tools.searches)

    acquire_run("--download", "--retry-unmatched")

    assert len(acquire_run.tools.searches) > first


def test_a_skipped_search_keeps_the_reason_that_explained_it(
    acquire_run: AcquireRun,
) -> None:
    """Rebuilding the row from a run that never searched would erase the diagnosis."""
    given_manifest(acquire_run, "late-night", track())
    acquire_run.tools.answers_search_with(tool_output(YTDLP_FIXTURES, "search_empty.jsonl"))
    acquire_run("--download")
    original = acquire_run.rows(acquire_run.unmatched)[0]["reason"]

    acquire_run("--download")

    assert acquire_run.rows(acquire_run.unmatched)[0]["reason"] == original


def test_a_hand_picked_id_beats_a_recorded_no_match(acquire_run: AcquireRun) -> None:
    """Filling in youtube_id has to work without clearing the mark first."""
    given_manifest(acquire_run, "late-night", track())
    acquire_run.tools.answers_search_with(tool_output(YTDLP_FIXTURES, "search_empty.jsonl"))
    acquire_run("--download")

    given_annotation(acquire_run, SMOKESTACK_ISRC, SMOKESTACK_VIDEO)
    acquire_run.tools.serves(SMOKESTACK_VIDEO, SMOKESTACK_ISRC)
    acquire_run("--download")

    assert SMOKESTACK_VIDEO in acquire_run.tools.attempted


def test_a_skipped_search_frees_the_cap_for_a_track_never_tried(
    acquire_run: AcquireRun,
) -> None:
    """The point of skipping before the budget rather than after."""
    given_manifest(acquire_run, "late-night", track())
    acquire_run.tools.answers_search_with(tool_output(YTDLP_FIXTURES, "search_empty.jsonl"))
    acquire_run("--download")

    given_manifest(acquire_run, "late-night", track(), track(1, TOMORROW_ISRC))
    acquire_run("--download", "--limit", "1")

    # The cap was one. It went to the track that had never been searched, not
    # to re-asking about the one whose answer was already on file.
    assert len(acquire_run.tools.searches) == 2


def test_a_dead_video_is_not_asked_for_twice(acquire_run: AcquireRun) -> None:
    """Scenario: the whole point. A takedown cost one request per pass, forever."""
    given_manifest(acquire_run, "late-night", track())
    acquire_run.tools.answers_search_with(tool_output(YTDLP_FIXTURES, "search_smokestack.jsonl"))
    acquire_run.tools.default_download = Download(
        returncode=1, stdout=f"ERROR: [youtube] {SMOKESTACK_VIDEO}: Video unavailable"
    )

    acquire_run("--download")
    first = len(acquire_run.tools.attempted)
    acquire_run("--download")

    assert len(acquire_run.tools.attempted) == first


def test_the_dead_id_survives_the_rewrite_of_the_report(acquire_run: AcquireRun) -> None:
    """The run that skips it never learns it again, so the record has to persist."""
    given_manifest(acquire_run, "late-night", track())
    acquire_run.tools.answers_search_with(tool_output(YTDLP_FIXTURES, "search_smokestack.jsonl"))
    acquire_run.tools.default_download = Download(
        returncode=1, stdout=f"ERROR: [youtube] {SMOKESTACK_VIDEO}: Video unavailable"
    )

    acquire_run("--download")
    acquire_run("--download")

    assert acquire_run.rows(acquire_run.unmatched)[0]["gone"] == SMOKESTACK_VIDEO


def test_a_dead_id_is_still_remembered_when_the_next_search_answers_differently(
    acquire_run: AcquireRun,
) -> None:
    """What the carry-over helpers are actually for.

    Every other path re-records ``gone`` because it rediscovers it, so removing
    the carry-over entirely left the whole suite green. The case that needs it
    is this one: the next pass's search answers with a *different* id, which is
    attempted and fails for an ordinary reason, so nothing this run learned has
    anything to say about the id recorded before -- and without the carry-over
    the row is rebuilt with the column blank and the dead id goes back into
    rotation for good.
    """
    given_manifest(acquire_run, "late-night", track())
    acquire_run.tools.answers_search_with(tool_output(YTDLP_FIXTURES, "search_smokestack.jsonl"))
    acquire_run.tools.default_download = Download(
        returncode=1, stdout=f"ERROR: [youtube] {SMOKESTACK_VIDEO}: Video unavailable"
    )
    acquire_run("--download")
    assert acquire_run.rows(acquire_run.unmatched)[0]["gone"] == SMOKESTACK_VIDEO

    # A different upload -- the dead id is not even in these results -- failing
    # for a reason that teaches nothing about the first one. Without the
    # carry-over the row is rebuilt from this run alone, with the column blank.
    acquire_run.tools.answers_search_with(tool_output(YTDLP_FIXTURES, "search_reupload.jsonl"))
    acquire_run.tools.default_download = Download(
        returncode=1, stdout="ERROR: the connection was reset", writes=None
    )
    acquire_run("--download")

    assert acquire_run.rows(acquire_run.unmatched)[0]["gone"] == SMOKESTACK_VIDEO


def without_cookies(run: AcquireRun) -> str:
    """Arguments for a run with no cookie jar.

    The fixture puts ``YOUTUBE_COOKIES_FILE`` in the env file and creates the
    jar, so every acceptance run has one by default. Pointing ``--cookie-file``
    at a path that is not there is how a run says it has none -- and is the
    documented behaviour: a jar that does not exist counts as no jar.
    """
    return str(run.library / "no-such-cookies.txt")


def test_an_age_gate_is_recorded_when_this_run_has_no_session_to_offer(
    acquire_run: AcquireRun,
) -> None:
    """Scenario: a rating nothing about this run can satisfy is written down.

    Without a cookie jar the answer cannot change, so asking again next pass
    buys a guaranteed failure and a pacer wait. Recorded against the id rather
    than the recording, so a different upload is still worth searching up.
    """
    given_manifest(acquire_run, "late-night", track())
    acquire_run.tools.answers_search_with(tool_output(YTDLP_FIXTURES, "search_smokestack.jsonl"))
    acquire_run.tools.default_download = Download(
        returncode=1,
        stdout=f"ERROR: [youtube] {SMOKESTACK_VIDEO}: Sign in to confirm your age",
        writes=None,
    )

    assert acquire_run("--download", "--cookie-file", without_cookies(acquire_run)) == EXIT_OK

    row = acquire_run.rows(acquire_run.unmatched)[0]
    assert row["age_gated"] == SMOKESTACK_VIDEO
    # Not filed as a takedown: a rating heals the moment there is a session.
    assert row["gone"] == ""


def test_a_recorded_age_gate_is_not_downloaded_again_without_a_session(
    acquire_run: AcquireRun,
) -> None:
    """The point of recording it: the second pass does not spend a download on it."""
    given_manifest(acquire_run, "late-night", track())
    acquire_run.tools.answers_search_with(tool_output(YTDLP_FIXTURES, "search_smokestack.jsonl"))
    acquire_run.tools.default_download = Download(
        returncode=1,
        stdout=f"ERROR: [youtube] {SMOKESTACK_VIDEO}: Sign in to confirm your age",
        writes=None,
    )
    acquire_run("--download", "--cookie-file", without_cookies(acquire_run))
    assert acquire_run.tools.attempted == [SMOKESTACK_VIDEO]

    acquire_run("--download", "--cookie-file", without_cookies(acquire_run))

    assert acquire_run.tools.attempted == [SMOKESTACK_VIDEO]


def test_a_recorded_age_gate_is_tried_again_once_there_is_a_cookie_jar(
    acquire_run: AcquireRun,
) -> None:
    """The way back in, and why this is a column of its own rather than ``gone``.

    Configuring a jar is the whole of it -- nothing to clear and no flag to
    remember, because the record says "needs a signed-in client" and a run with
    one has already answered that.
    """
    given_manifest(acquire_run, "late-night", track())
    acquire_run.tools.answers_search_with(tool_output(YTDLP_FIXTURES, "search_smokestack.jsonl"))
    acquire_run.tools.default_download = Download(
        returncode=1,
        stdout=f"ERROR: [youtube] {SMOKESTACK_VIDEO}: Sign in to confirm your age",
        writes=None,
    )
    acquire_run("--download", "--cookie-file", without_cookies(acquire_run))

    # The fixture's own jar, which every other run here uses by default.
    acquire_run.tools.serves(SMOKESTACK_VIDEO, SMOKESTACK_ISRC)
    acquire_run("--download")

    assert acquire_run.tools.attempted == [SMOKESTACK_VIDEO, SMOKESTACK_VIDEO]


def test_an_age_gate_survives_a_rewrite_that_searched_up_a_different_id(
    acquire_run: AcquireRun,
) -> None:
    """The age-gated record needs carrying for the same reason the dead id does."""
    given_manifest(acquire_run, "late-night", track())
    acquire_run.tools.answers_search_with(tool_output(YTDLP_FIXTURES, "search_smokestack.jsonl"))
    acquire_run.tools.default_download = Download(
        returncode=1,
        stdout=f"ERROR: [youtube] {SMOKESTACK_VIDEO}: Sign in to confirm your age",
        writes=None,
    )
    acquire_run("--download", "--cookie-file", without_cookies(acquire_run))
    assert acquire_run.rows(acquire_run.unmatched)[0]["age_gated"] == SMOKESTACK_VIDEO

    acquire_run.tools.answers_search_with(tool_output(YTDLP_FIXTURES, "search_reupload.jsonl"))
    acquire_run.tools.default_download = Download(
        returncode=1, stdout="ERROR: the connection was reset", writes=None
    )
    acquire_run("--download", "--cookie-file", without_cookies(acquire_run))

    assert acquire_run.rows(acquire_run.unmatched)[0]["age_gated"] == SMOKESTACK_VIDEO


def test_an_age_gate_met_with_a_session_is_not_written_off(acquire_run: AcquireRun) -> None:
    """The record means "needs a session this run lacks", so a run with one records nothing.

    Writing it anyway would file a jar problem -- an expired cookie, a
    half-signed-in account -- as a property of the video, and the column would
    then start meaning two different things.
    """
    given_manifest(acquire_run, "late-night", track())
    acquire_run.tools.answers_search_with(tool_output(YTDLP_FIXTURES, "search_smokestack.jsonl"))
    acquire_run.tools.default_download = Download(
        returncode=1,
        stdout=f"ERROR: [youtube] {SMOKESTACK_VIDEO}: Sign in to confirm your age",
        writes=None,
    )

    # No --cookie-file, so the fixture's own jar applies.
    assert acquire_run("--download") == EXIT_OK

    assert acquire_run.rows(acquire_run.unmatched)[0]["age_gated"] == ""


def test_a_rated_video_the_manifest_names_is_not_even_searched_for_again(
    acquire_run: AcquireRun,
) -> None:
    """The budget half of the record, for a track whose source needs no search.

    A YouTube-sourced track carries its own video id, so the second pass knows
    before it asks anybody that the one source it has needs a session it does
    not have. That is the case where the slot is reclaimed rather than merely
    the download: it is skipped ahead of the budget entirely.
    """
    rated = replace(track(), isrc=None, spotify_id=None, youtube_id=SMOKESTACK_VIDEO)
    given_manifest(acquire_run, "late-night", rated)
    acquire_run.tools.default_direct = Download(
        returncode=1,
        stdout=f"ERROR: [youtube] {SMOKESTACK_VIDEO}: Sign in to confirm your age",
        writes=None,
    )
    acquire_run("--download", "--cookie-file", without_cookies(acquire_run))
    assert len(acquire_run.tools.fetched_directly) == 1

    acquire_run("--download", "--cookie-file", without_cookies(acquire_run))

    # No second fetch, and no search either: the skip is ahead of the budget.
    assert len(acquire_run.tools.fetched_directly) == 1
    assert acquire_run.tools.searches == []


def test_a_rated_video_does_not_spend_a_slot_another_track_could_use(
    acquire_run: AcquireRun,
) -> None:
    """What the pre-budget skip buys that skipping the download alone does not.

    Skipping the fetch saves the request; skipping it *before the budget* saves
    the slot, and the slot is what request 1 was about -- a cap spent on tracks
    whose answer is already known is a cap not spent on tracks never tried.
    """
    rated = replace(track(), isrc=None, spotify_id=None, youtube_id=SMOKESTACK_VIDEO)
    given_manifest(acquire_run, "late-night", rated)
    acquire_run.tools.default_direct = Download(
        returncode=1,
        stdout=f"ERROR: [youtube] {SMOKESTACK_VIDEO}: Sign in to confirm your age",
        writes=None,
    )
    acquire_run("--download", "--cookie-file", without_cookies(acquire_run))

    untried = replace(
        track(), isrc=None, spotify_id=None, youtube_id=LOWTIDE_VIDEO, title="Something Else"
    )
    given_manifest(acquire_run, "late-night", rated, untried)
    acquire_run.tools.serves_video(LOWTIDE_VIDEO)

    acquire_run("--download", "--limit", "1", "--cookie-file", without_cookies(acquire_run))

    assert any(LOWTIDE_VIDEO in " ".join(argv) for argv in acquire_run.tools.fetched_directly)


def given_report_row(run: AcquireRun, isrc: str, **columns: str) -> None:
    """A report written by hand, in the report's own shape.

    Built from :data:`overrides.UNMATCHED_FIELDS` so a test cannot quietly
    describe a report that the production writer would never produce.
    """
    fields = list(overrides.UNMATCHED_FIELDS)
    row = {**dict.fromkeys(fields, ""), "isrc": isrc, **columns}
    with run.unmatched.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields)
        writer.writeheader()
        writer.writerow({field: row.get(field, "") for field in fields})


def test_a_no_match_mark_with_nothing_behind_it_is_searched_again(
    acquire_run: AcquireRun,
) -> None:
    """A mark with no reason would skip the track and explain nothing.

    The report would show a track that was not fetched with a blank beside it,
    which is worse than spending the search: the point of recording a no-match
    is to carry the candidate list and the durations that justify it.
    """
    given_manifest(acquire_run, "late-night", track())
    given_report_row(acquire_run, SMOKESTACK_ISRC, no_match="1", reason="")
    given_one_good_candidate(acquire_run)

    assert acquire_run("--download") == EXIT_OK

    assert acquire_run.tools.searches != []


def test_a_no_match_mark_with_a_reason_is_honoured(acquire_run: AcquireRun) -> None:
    """The other half, so the test above cannot pass by the mark being ignored."""
    given_manifest(acquire_run, "late-night", track())
    given_report_row(
        acquire_run, SMOKESTACK_ISRC, no_match="1", reason="no candidate within 5s of 191s"
    )
    given_one_good_candidate(acquire_run)

    assert acquire_run("--download") == EXIT_OK

    assert acquire_run.tools.searches == []


def test_a_failed_search_writes_no_credential_into_the_report(
    acquire_run: AcquireRun,
) -> None:
    """The download path is not the only way captured output reaches the report.

    A search that fails puts what the tool said into the ``reason`` column too,
    and the README's promise is about the file, not about one code path.
    """
    given_manifest(acquire_run, "late-night", track())
    acquire_run.tools.search_returncode = 1
    acquire_run.tools.answers_search_with(
        stderr="ERROR: could not read {'cookie_file': '/home/me/youtube.txt'}"
    )

    acquire_run("--download")

    report = acquire_run.unmatched.read_text(encoding="utf-8")
    assert "/home/me/youtube.txt" not in report
    assert "[redacted]" in report


def test_a_hand_picked_id_overrides_a_dead_one_without_clearing_anything(
    acquire_run: AcquireRun,
) -> None:
    """The way out has to stay open, or the record becomes a trap."""
    given_manifest(acquire_run, "late-night", track())
    acquire_run.tools.answers_search_with(tool_output(YTDLP_FIXTURES, "search_smokestack.jsonl"))
    acquire_run.tools.default_download = Download(
        returncode=1, stdout=f"ERROR: [youtube] {SMOKESTACK_VIDEO}: Video unavailable"
    )
    acquire_run("--download")

    given_annotation(acquire_run, SMOKESTACK_ISRC, LOWTIDE_VIDEO)
    acquire_run.tools.serves(LOWTIDE_VIDEO, SMOKESTACK_ISRC)
    acquire_run("--download")

    assert LOWTIDE_VIDEO in acquire_run.tools.attempted


def test_a_deleted_video_says_so_rather_than_blaming_the_download(
    acquire_run: AcquireRun,
) -> None:
    """The reason is what a person acts on, so it has to name the real problem."""
    given_manifest(acquire_run, "late-night", track())
    acquire_run.tools.answers_search_with(tool_output(YTDLP_FIXTURES, "search_smokestack.jsonl"))
    acquire_run.tools.default_download = Download(
        returncode=1, stdout="ERROR: [youtube] XK_RkH7aHb8: Video unavailable"
    )

    acquire_run("--download")

    assert "unavailable" in acquire_run.rows(acquire_run.unmatched)[0]["reason"]


def test_an_age_restricted_video_is_recorded_rather_than_forgotten(
    acquire_run: AcquireRun,
) -> None:
    """It cannot be had without cookies, so it has to be findable afterwards."""
    given_manifest(acquire_run, "late-night", track())
    acquire_run.tools.answers_search_with(tool_output(YTDLP_FIXTURES, "search_smokestack.jsonl"))
    acquire_run.tools.default_download = Download(
        returncode=1, stdout="ERROR: [youtube] dzX_OKRlqzI: Sign in to confirm your age"
    )

    acquire_run("--download")

    assert "age-restricted" in acquire_run.rows(acquire_run.unmatched)[0]["reason"]


def test_a_blocked_track_is_not_written_off_as_unmatched(acquire_run: AcquireRun) -> None:
    """Nothing was learned about it, so nothing may be recorded against it."""
    given_manifest(acquire_run, "late-night", track())
    acquire_run.unmatched.write_text(
        "isrc,youtube_id,reason,title,artists,album,manifest\n"
        f"{SMOKESTACK_ISRC},,an older verdict,Smokestack Lightning,Howlin' Wolf,Moanin',old\n",
        encoding="utf-8",
    )
    acquire_run.tools.answers_search_with(
        stderr=tool_output(YTDLP_FIXTURES, "search_bot_detection.txt")
    )

    acquire_run("--download")

    assert acquire_run.rows(acquire_run.unmatched)[0]["reason"] == "an older verdict"


# --- The manifest is never the cost ----------------------------------------


def test_a_blocked_run_leaves_every_manifest_byte_identical(acquire_run: AcquireRun) -> None:
    """The module boundary, asserted: a YouTube block costs audio and nothing else."""
    path = given_manifest(acquire_run, "late-night", track())
    before = path.read_bytes()
    acquire_run.tools.answers_search_with(
        stderr=tool_output(YTDLP_FIXTURES, "search_bot_detection.txt")
    )

    acquire_run("--download")

    assert path.read_bytes() == before


def test_a_successful_run_leaves_every_manifest_byte_identical(acquire_run: AcquireRun) -> None:
    """Acquiring audio is not a fact about the playlist. The manifest never learns it."""
    path = given_manifest(acquire_run, "late-night", track())
    before = path.read_bytes()
    given_one_good_candidate(acquire_run)

    acquire_run("--download")

    assert path.read_bytes() == before


def test_an_unreadable_manifest_does_not_end_the_run(acquire_run: AcquireRun) -> None:
    """One bad file is that file's problem; the next is a different file."""
    acquire_run.manifests.mkdir(parents=True, exist_ok=True)
    (acquire_run.manifests / "broken.json").write_text("{ not json", encoding="utf-8")
    given_manifest(acquire_run, "late-night", track())
    given_one_good_candidate(acquire_run)

    assert acquire_run("--download") == EXIT_FAILURE

    assert acquire_run.tools.attempted == [SMOKESTACK_VIDEO]


def test_a_download_that_writes_nothing_is_not_called_a_success(
    acquire_run: AcquireRun,
) -> None:
    """spotDL can finish cleanly having produced no file. A clean exit is not a track."""
    given_manifest(acquire_run, "late-night", track())
    acquire_run.tools.answers_search_with(tool_output(YTDLP_FIXTURES, "search_smokestack.jsonl"))
    acquire_run.tools.serves(SMOKESTACK_VIDEO, None)

    acquire_run("--download")

    assert "nothing-written" in acquire_run.rows(acquire_run.unmatched)[0]["reason"]


def test_no_manifests_is_reported_rather_than_a_silent_success(
    acquire_run: AcquireRun, caplog: pytest.LogCaptureFixture
) -> None:
    acquire_run.manifests.mkdir(parents=True, exist_ok=True)

    assert acquire_run() == EXIT_FAILURE

    assert "no manifests" in caplog.text


def test_a_negative_cap_is_refused_rather_than_read_as_no_cap(
    acquire_run: AcquireRun, caplog: pytest.LogCaptureFixture
) -> None:
    """The one typo that would fail in the expensive direction."""
    given_manifest(acquire_run, "late-night", track())

    assert acquire_run("--download", "--limit", "-1") == EXIT_FAILURE

    assert acquire_run.tools.calls == []
    assert "--limit cannot be negative" in caplog.text


def test_lifting_the_cap_is_possible_but_has_to_be_asked_for(acquire_run: AcquireRun) -> None:
    """A three-thousand-track library should not need sixty invocations."""
    given_manifest(acquire_run, "late-night", track(0), track(1, TOMORROW_ISRC))
    given_one_good_candidate(acquire_run)

    assert acquire_run("--download", "--limit", "0") == EXIT_OK

    assert len(acquire_run.tools.attempted) == 2


def test_a_search_that_fails_is_not_reported_as_a_song_nobody_has(
    acquire_run: AcquireRun,
) -> None:
    """A tool that rejects its own command line prints nothing and exits non-zero."""
    given_manifest(acquire_run, "late-night", track())
    acquire_run.tools.fail_searches("yt-dlp: error: unrecognized arguments: --playlist-end")

    acquire_run("--download")

    reason = acquire_run.rows(acquire_run.unmatched)[0]["reason"]
    assert "the search itself failed" in reason
    assert "unrecognized arguments" in reason


# --- A block is a verdict about the service, never about a song's name -----


def test_a_song_titled_like_a_challenge_does_not_fake_a_block(acquire_run: AcquireRun) -> None:
    """--dump-json carries third-party titles; scanning them lets anyone halt the run.

    A blocked track records no verdict, so a false block wedges this manifest on
    the same track on every future run, and every track after it never arrives.
    """
    given_manifest(acquire_run, "late-night", track())
    acquire_run.tools.answers_search_with(
        tool_output(YTDLP_FIXTURES, "search_title_looks_like_a_block.jsonl")
    )
    acquire_run.tools.serves(SMOKESTACK_VIDEO, SMOKESTACK_ISRC)

    assert acquire_run("--download") == EXIT_OK

    assert acquire_run.tools.attempted == [SMOKESTACK_VIDEO]


def test_a_real_block_on_stderr_still_stops_the_run(acquire_run: AcquireRun) -> None:
    """The narrowing must not cost the detection it exists to make trustworthy."""
    given_manifest(acquire_run, "late-night", track())
    acquire_run.tools.answers_search_with(
        stdout=tool_output(YTDLP_FIXTURES, "search_smokestack.jsonl"),
        stderr=tool_output(YTDLP_FIXTURES, "search_bot_detection.txt"),
    )

    assert acquire_run("--download") == EXIT_FAILURE

    assert acquire_run.tools.attempted == []


def test_a_file_on_disk_outranks_output_that_reads_like_a_block(
    acquire_run: AcquireRun,
) -> None:
    """spotDL echoes titles too, and it has no JSON to separate them out of."""
    given_manifest(acquire_run, "late-night", track())
    acquire_run.tools.answers_search_with(tool_output(YTDLP_FIXTURES, "search_smokestack.jsonl"))
    acquire_run.tools.serves(
        SMOKESTACK_VIDEO,
        SMOKESTACK_ISRC,
        stdout=tool_output(SPOTDL_FIXTURES, "download_bot_detection.txt"),
        returncode=1,
    )

    assert acquire_run("--download") == EXIT_OK

    assert list(acquire_run.library.rglob(f"*[[]{SMOKESTACK_ISRC}[]]*"))


def test_the_stop_reason_names_the_track_it_stopped_on(
    acquire_run: AcquireRun, caplog: pytest.LogCaptureFixture
) -> None:
    """Otherwise a wedged manifest is close to undiagnosable."""
    given_manifest(acquire_run, "late-night", track())
    acquire_run.tools.answers_search_with(
        stderr=tool_output(YTDLP_FIXTURES, "search_bot_detection.txt")
    )

    acquire_run("--download")

    assert "Smokestack Lightning" in caplog.text
    assert "stopped at" in caplog.text


# --- The backstop for a refusal worded in a way nobody has seen -------------


def many_tracks(count: int) -> list[Track]:
    """Distinct ISRCs, so each one is a separate attempt."""
    return [track(position, f"USMC157462{position:02d}") for position in range(count)]


def test_a_run_of_tool_failures_stops_the_run_before_the_cap_is_spent(
    acquire_run: AcquireRun, caplog: pytest.LogCaptureFixture
) -> None:
    """The enumerated block phrases drift. This is what catches the next wording.

    The searches themselves fail here, which is the case that still means the
    service has stopped answering -- and so still stops the run, however much
    headroom the consecutive limit is given.
    """
    given_manifest(acquire_run, "late-night", *many_tracks(CONSECUTIVE_FAILURE_LIMIT + 3))
    acquire_run.tools.fail_searches("ERROR: unable to download webpage: HTTP Error 403")

    assert acquire_run("--download") == EXIT_FAILURE

    assert len(acquire_run.tools.searches) == CONSECUTIVE_FAILURE_LIMIT
    assert "failed at the tool rather than at the match" in caplog.text


def test_a_run_of_tracks_that_simply_do_not_match_is_not_a_block(
    acquire_run: AcquireRun,
) -> None:
    """A manifest can hold eight obscure tracks. That is a verdict, not evidence."""
    given_manifest(acquire_run, "late-night", *many_tracks(8))
    acquire_run.tools.answers_search_with(tool_output(YTDLP_FIXTURES, "search_empty.jsonl"))

    assert acquire_run("--download") == EXIT_OK

    assert len(acquire_run.tools.searches) == 8


def test_a_success_resets_the_run_of_failures(acquire_run: AcquireRun) -> None:
    """Occasional tool failures over a long run are normal; a streak is not."""
    given_manifest(acquire_run, "late-night", *many_tracks(8))
    acquire_run.tools.answers_search_with(tool_output(YTDLP_FIXTURES, "search_smokestack.jsonl"))
    acquire_run.tools.default_download = Download(returncode=1, stdout="AudioProviderError")
    acquire_run.tools.serves(SMOKESTACK_VIDEO, "USMC15746204")

    assert acquire_run("--download") == EXIT_OK

    assert len(acquire_run.tools.attempted) == 8


# --- A refused annotation is still somebody's typing ------------------------


def test_a_refused_annotation_survives_the_rewrite_that_follows(
    acquire_run: AcquireRun,
) -> None:
    """A watch link one character short must not send them back to find it again."""
    typo = f"htps://youtu.be/{SMOKESTACK_VIDEO}"
    given_manifest(acquire_run, "late-night", track())
    given_annotation(acquire_run, SMOKESTACK_ISRC, typo)
    acquire_run.tools.answers_search_with(tool_output(YTDLP_FIXTURES, "search_empty.jsonl"))

    acquire_run("--download")

    assert acquire_run.rows(acquire_run.unmatched)[0]["youtube_id"] == typo


def test_tracks_already_in_the_library_do_not_reset_the_failure_streak(
    acquire_run: AcquireRun,
) -> None:
    """The steady state is a library that is mostly full, missing tracks scattered.

    A present track costs no request and is no evidence the service is
    answering. Counting it as one would mean the breaker never fires in the
    only library shape this project is actually built to end up with.
    """
    tracks = many_tracks(CONSECUTIVE_FAILURE_LIMIT * 2 + 4)
    given_manifest(acquire_run, "late-night", *tracks)
    for position, one in enumerate(tracks):
        if position % 2 == 0:
            acquire_run.given_library_file(one.isrc or "")
    acquire_run.tools.fail_searches("ERROR: unable to download webpage: HTTP Error 403")

    assert acquire_run("--download") == EXIT_FAILURE

    assert len(acquire_run.tools.searches) == CONSECUTIVE_FAILURE_LIMIT


# --- Scenario: a performance cut is refused for a studio row (#50) ---------
#
# The first result is invented in the shape of the TV show's full-performance
# upload the library's Wannabe really came from, with the length its file has.
# The other two are constructed: an official video a couple of seconds long,
# and the label's Topic upload.

WANNABE_ISRC = "GBAAA9600008"
PERFORMANCE_VIDEO = "PerfWannabe"
TOPIC_VIDEO = "TopicWannab"


def wannabe(*, title: str = "Wannabe", album: str = "Spice") -> Track:
    return replace(
        track(isrc=WANNABE_ISRC, duration_ms=173_026),
        title=title,
        artists=("Spice Girls",),
        album=album,
        album_artist="Spice Girls",
    )


def given_the_performance_first(run: AcquireRun) -> None:
    run.tools.answers_search_with(tool_output(YTDLP_FIXTURES, "search_wannabe.jsonl"))
    downloaded = tool_output(SPOTDL_FIXTURES, "download_ok.txt")
    for video in (PERFORMANCE_VIDEO, "VideoWannab", TOPIC_VIDEO):
        run.tools.serves(video, WANNABE_ISRC, stdout=downloaded)


def test_a_performance_is_refused_and_the_labels_audio_taken(acquire_run: AcquireRun) -> None:
    given_manifest(acquire_run, "bangers", wannabe())
    given_the_performance_first(acquire_run)

    assert acquire_run("--download") == EXIT_OK

    assert acquire_run.tools.attempted == [TOPIC_VIDEO]


def given_only_the_performance(run: AcquireRun) -> None:
    performance = tool_output(YTDLP_FIXTURES, "search_wannabe.jsonl").splitlines()[0]
    run.tools.answers_search_with(performance + "\n")
    downloaded = tool_output(SPOTDL_FIXTURES, "download_ok.txt")
    run.tools.serves(PERFORMANCE_VIDEO, WANNABE_ISRC, stdout=downloaded)


def test_a_row_on_a_live_album_is_not_refused_a_performance(acquire_run: AcquireRun) -> None:
    """The album is read too: a row from "Live at Wembley" is a live recording."""
    given_manifest(acquire_run, "bangers", wannabe(album="Live at Wembley"))
    given_only_the_performance(acquire_run)

    assert acquire_run("--download") == EXIT_OK

    assert acquire_run.tools.attempted == [PERFORMANCE_VIDEO]


def test_a_studio_row_offered_only_a_performance_is_reported(acquire_run: AcquireRun) -> None:
    given_manifest(acquire_run, "bangers", wannabe())
    given_only_the_performance(acquire_run)

    assert acquire_run("--download") == EXIT_OK

    assert acquire_run.tools.attempted == []
    [row] = acquire_run.rows(acquire_run.unmatched)
    assert "live or performance cuts" in row["reason"]


# --- Scenario: a censored upload does not satisfy an explicit track ---------
#
# Driven by an invented search, in the shape of the real one for the one track
# in this library confirmed to have been fetched from a censored upload. The
# manifest wants 197,760ms and the only two candidates of that length are the
# clean edit and a lyrics video: censoring does not change a track's length, so
# duration cannot separate them.

HIGH_ISRC = "QZFZA0100857"
HIGH_MS = 197_760
CLEAN_VIDEO = "CleanUpload"
UNCENSORED_VIDEO = "LyricsUpld1"


def a_track_released_explicit(*, explicit: bool | None) -> Track:
    return replace(
        track(isrc=HIGH_ISRC, duration_ms=HIGH_MS),
        title="Because I Stayed Up",
        artists=("Mellowman",),
        album="The Late Hours",
        album_artist="Mellowman",
        explicit=explicit,
    )


def given_the_clean_version_first(run: AcquireRun) -> None:
    run.tools.answers_search_with(tool_output(YTDLP_FIXTURES, "search_clean_version_first.jsonl"))
    for video in (CLEAN_VIDEO, UNCENSORED_VIDEO):
        run.tools.serves(video, HIGH_ISRC, stdout=tool_output(SPOTDL_FIXTURES, "download_ok.txt"))


def test_a_censored_upload_does_not_satisfy_an_explicit_track(
    acquire_run: AcquireRun,
) -> None:
    given_manifest(acquire_run, "bangers", a_track_released_explicit(explicit=True))
    given_the_clean_version_first(acquire_run)

    assert acquire_run("--download") == EXIT_OK

    assert acquire_run.tools.attempted == [UNCENSORED_VIDEO]


def test_without_the_flag_the_censored_upload_is_taken_as_it_always_was(
    acquire_run: AcquireRun,
) -> None:
    """What really happened to this track. The flag is the whole of the fix."""
    given_manifest(acquire_run, "bangers", a_track_released_explicit(explicit=None))
    given_the_clean_version_first(acquire_run)

    assert acquire_run("--download") == EXIT_OK

    assert acquire_run.tools.attempted == [CLEAN_VIDEO]


def test_an_explicit_track_with_only_censored_candidates_is_reported(
    acquire_run: AcquireRun, caplog: pytest.LogCaptureFixture
) -> None:
    """Not "YouTube does not have it" — it has it, and offers only a censored cut."""
    given_manifest(acquire_run, "bangers", a_track_released_explicit(explicit=True))
    acquire_run.tools.answers_search_with(
        '{"id": "CleanUpload", "title": "Mellowman - Because I Stayed Up (Clean Version)", '
        '"duration": 198}\n'
    )

    assert acquire_run("--download") == EXIT_OK

    assert acquire_run.tools.attempted == []
    assert "censored" in caplog.text
    assert "youtube_id column" in caplog.text


# --- Scenario: a failure is never promoted into a decision ------------------
#
# The report says what a run tried; overrides.csv says what a person chose.
# When both lived in one column, deadwax filed its own failures as decisions:
# the track was pinned to the id that had just failed, never searched again,
# and five of those in a row stopped the run at the circuit breaker. Every test
# below needs *two* runs, because the fault is invisible in one.


def given_a_download_that_produces_nothing(run: AcquireRun) -> None:
    """A video is chosen and fetched, and no file appears -- an age-gated upload."""
    given_manifest(run, "late-night", track())
    run.tools.answers_search_with(tool_output(YTDLP_FIXTURES, "search_smokestack.jsonl"))
    run.tools.serves(SMOKESTACK_VIDEO, None)


def test_the_id_a_run_tried_is_recorded_but_not_as_a_choice(acquire_run: AcquireRun) -> None:
    given_a_download_that_produces_nothing(acquire_run)

    acquire_run("--download")

    row = acquire_run.rows(acquire_run.unmatched)[0]
    assert row["tried"] == SMOKESTACK_VIDEO
    assert row["youtube_id"] == ""


def test_a_failed_track_is_not_pinned_by_the_next_run(
    acquire_run: AcquireRun, caplog: pytest.LogCaptureFixture
) -> None:
    """The regression guard. A second run used to file the failure as hand-picked."""
    given_a_download_that_produces_nothing(acquire_run)
    acquire_run("--download")

    acquire_run("--download")

    assert acquire_run.rows(acquire_run.overrides) == []
    assert "hand-picked" not in caplog.text


def test_a_failed_track_is_searched_again_rather_than_retried_blind(
    acquire_run: AcquireRun,
) -> None:
    """Pinned tracks skip the search, so a bad pin can never recover on its own."""
    given_a_download_that_produces_nothing(acquire_run)
    acquire_run("--download")
    searched_once = len(acquire_run.tools.searches)

    acquire_run("--download")

    assert len(acquire_run.tools.searches) > searched_once


def test_a_person_s_choice_is_still_filed_and_used(acquire_run: AcquireRun) -> None:
    """The path that is supposed to work must keep working."""
    given_a_download_that_produces_nothing(acquire_run)
    acquire_run("--download")
    rows = acquire_run.rows(acquire_run.unmatched)
    rows[0]["youtube_id"] = SMOKESTACK_VIDEO
    _rewrite(acquire_run.unmatched, rows)
    acquire_run.tools.serves(
        SMOKESTACK_VIDEO, SMOKESTACK_ISRC, stdout=tool_output(SPOTDL_FIXTURES, "download_ok.txt")
    )

    acquire_run("--download")

    filed = acquire_run.rows(acquire_run.overrides)
    assert [r["isrc"] for r in filed] == [SMOKESTACK_ISRC]
    assert filed[0]["youtube_id"] == SMOKESTACK_VIDEO


def test_a_person_s_invalid_entry_survives_the_rewrite(acquire_run: AcquireRun) -> None:
    """A watch link a character short must not be blanked out from under them."""
    given_a_download_that_produces_nothing(acquire_run)
    acquire_run("--download")
    rows = acquire_run.rows(acquire_run.unmatched)
    rows[0]["youtube_id"] = "not-a-video-id"
    _rewrite(acquire_run.unmatched, rows)

    acquire_run("--download")

    assert acquire_run.rows(acquire_run.unmatched)[0]["youtube_id"] == "not-a-video-id"


def _rewrite(path: Path, rows: list[dict[str, str]]) -> None:
    import csv

    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(rows[0].keys()))
        writer.writeheader()
        writer.writerows(rows)


# --- Scenario: the breaker fires on a silent service, not on bad tracks -----
#
# At five consecutive failures this fired constantly on things that were not
# blocks: age-restricted uploads, which can never be fetched without cookies and
# sit at a fixed place in the walk, stalled every run that reached them. Two
# passes in four were lost to it. A search coming back is direct evidence the
# service is answering, and that is what the count was missing.


def given_searches_that_work_and_downloads_that_do_not(run: AcquireRun, count: int) -> None:
    """Every search answers; every download writes nothing. Not a block."""
    given_manifest(run, "late-night", *many_tracks(count))
    run.tools.answers_search_with(tool_output(YTDLP_FIXTURES, "search_smokestack.jsonl"))
    run.tools.serves(SMOKESTACK_VIDEO, None)


def test_downloads_failing_while_searches_answer_does_not_stop_the_run(
    acquire_run: AcquireRun, caplog: pytest.LogCaptureFixture
) -> None:
    """The whole point. A run of undownloadable tracks is not a service outage."""
    wanted = CONSECUTIVE_FAILURE_LIMIT + 5
    given_searches_that_work_and_downloads_that_do_not(acquire_run, wanted)

    acquire_run("--download")

    assert len(acquire_run.tools.searches) == wanted
    assert "the run stopped early" not in caplog.text


def test_a_futile_run_still_stops_before_spending_its_whole_cap(
    acquire_run: AcquireRun, caplog: pytest.LogCaptureFixture
) -> None:
    """Headroom is not permission to fail forever.

    Uncapped, because the ceiling sits above the default per-run cap of 50 and
    only bites on the long passes the unattended loop actually runs.
    """
    given_searches_that_work_and_downloads_that_do_not(acquire_run, TOOL_FAILURE_LIMIT + 5)

    assert acquire_run("--download", "--limit", "0") == EXIT_FAILURE

    assert len(acquire_run.tools.searches) == TOOL_FAILURE_LIMIT
    assert "not making progress" in caplog.text


def test_the_two_ceilings_are_reported_as_different_things(
    acquire_run: AcquireRun, caplog: pytest.LogCaptureFixture
) -> None:
    """A silent service and a futile run need different answers from a reader."""
    given_manifest(acquire_run, "late-night", *many_tracks(CONSECUTIVE_FAILURE_LIMIT + 3))
    acquire_run.tools.fail_searches("ERROR: unable to download webpage: HTTP Error 403")

    acquire_run("--download")

    assert "no search answering in between" in caplog.text
    assert "not making progress" not in caplog.text
