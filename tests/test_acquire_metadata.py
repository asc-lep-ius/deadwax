"""Acquiring a track known only by its MusicBrainz metadata (#30).

A song added by name has an MBID, perhaps an ISRC, a title, artists and a
duration -- and neither a Spotify id for spotDL nor a video id for the direct
path. It is searched for on what it says it is, with the matcher every Spotify
row's video is already chosen by, and fetched and tagged as a YouTube-sourced
row is.

Every search below is answered from a recorded yt-dlp search, and every
download writes real Opus audio. Nothing here starts a process or reaches
YouTube.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from conftest import (
    SILENT_OPUS,
    SMOKESTACK_SPOTIFY_ID,
    SMOKESTACK_VIDEO,
    SPOTDL_FIXTURES,
    YTDLP_FIXTURES,
    AcquireRun,
    Download,
    a_jpeg,
    audio_packets,
    tool_output,
)

from deadwax.acquire.pacing import SECONDS_BETWEEN_TRACKS, SECONDS_BETWEEN_VIDEO_FETCHES
from deadwax.command import EXIT_FAILURE, EXIT_OK
from deadwax.library import identity, layout, tagging
from deadwax.snapshot import manifest
from deadwax.snapshot.manifest import Manifest, Track

if TYPE_CHECKING:
    import logging
    from pathlib import Path

SMOKESTACK_ISRC = "USMC15746289"
SMOKESTACK_MBID = "4c1d6a6e-7f1d-4a0e-9a3d-1f8b2c5d9e11"
#: What the recorded searches are checked against: the third result is 193s.
SMOKESTACK_MS = 191_000
TOMORROW_ISRC = "GBAYE0601498"

#: An invented search in the shape of the one for the track in the library
#: known to have been fetched from a censored upload: the clean edit first,
#: then two of the right length, one of them a lyrics video of the uncensored
#: audio.
HIGH_ISRC = "QZFZA0100857"
HIGH_MS = 197_760
CLEAN_VIDEO = "CleanUpload"
UNCENSORED_VIDEO = "LyricsUpld1"

PICKED_VIDEO = "MusicVideo1"


def by_name(
    position: int = 0,
    *,
    isrc: str | None = SMOKESTACK_ISRC,
    title: str | None = "Smokestack Lightning",
    artists: tuple[str, ...] = ("Howlin' Wolf",),
    duration_ms: int | None = SMOKESTACK_MS,
    spotify_id: str | None = None,
    explicit: bool | None = None,
) -> Track:
    """A row known only from MusicBrainz: an MBID, an ISRC, a title, artists, a duration."""
    return Track(
        position=position,
        isrc=isrc,
        spotify_id=spotify_id,
        title=title,
        artists=artists,
        album=None,
        album_artist=None,
        duration_ms=duration_ms,
        added_at=None,
        musicbrainz_recording_id=SMOKESTACK_MBID,
        explicit=explicit,
    )


def from_spotify(position: int = 0, isrc: str = TOMORROW_ISRC) -> Track:
    """A row snapshotted from Spotify, which spotDL fetches and tags."""
    return Track(
        position=position,
        isrc=isrc,
        spotify_id=SMOKESTACK_SPOTIFY_ID,
        title="Smokestack Lightning",
        artists=("Howlin' Wolf",),
        album="Moanin' in the Moonlight",
        album_artist="Howlin' Wolf",
        duration_ms=SMOKESTACK_MS,
        added_at="2024-03-01T18:22:41Z",
    )


def given_manifest(run: AcquireRun, stem: str, *tracks: Track) -> Path:
    path = run.manifests / f"{stem}.json"
    manifest.write(path, Manifest(stem, None, "listener", None, tracks))
    return path


def given_the_recorded_search(run: AcquireRun, name: str = "search_after_two_rejections") -> None:
    run.tools.answers_search_with(tool_output(YTDLP_FIXTURES, f"{name}.jsonl"))


def landed(run: AcquireRun, key: str | None = SMOKESTACK_ISRC) -> Path:
    assert key is not None
    path = layout.find(run.library, key)
    assert path is not None, f"nothing in the library under {key}"
    return path


def given_overrides(run: AcquireRun, key: str, video_id: str) -> None:
    run.overrides.write_text(
        f"isrc,youtube_id,title\n{key},{video_id},Smokestack Lightning\n", encoding="utf-8"
    )


# --- Scenario: a metadata-only row is searched and fetched -------------------


def test_a_metadata_only_row_is_searched_for_and_fetched_with_yt_dlp(
    acquire_run: AcquireRun,
) -> None:
    """The matcher passes over a live cut and an hour-long loop to reach the recording."""
    given_manifest(acquire_run, "requests", by_name())
    given_the_recorded_search(acquire_run)

    assert acquire_run("--download") == EXIT_OK

    assert acquire_run.tools.attempted == []  # spotDL was never invoked
    [search] = acquire_run.tools.searches
    assert search[-1] == "ytsearch5:Howlin' Wolf Smokestack Lightning"
    [fetch] = acquire_run.tools.fetched_directly
    assert fetch[-1] == f"https://www.youtube.com/watch?v={SMOKESTACK_VIDEO}"


def test_it_is_fetched_without_re_encoding(acquire_run: AcquireRun) -> None:
    given_manifest(acquire_run, "requests", by_name())
    given_the_recorded_search(acquire_run)

    acquire_run("--download")

    [argv] = acquire_run.tools.fetched_directly
    assert argv[argv.index("--format") + 1] == "bestaudio"
    assert argv[argv.index("--remux-video") + 1] == "webm>opus"
    assert "--ignore-config" in argv
    for encoding in ("--extract-audio", "-x", "--audio-format", "--recode-video"):
        assert encoding not in argv
    assert audio_packets(landed(acquire_run)) == audio_packets(SILENT_OPUS)


def test_the_output_path_comes_from_the_manifest_not_the_video(acquire_run: AcquireRun) -> None:
    given_manifest(acquire_run, "requests", by_name())
    given_the_recorded_search(acquire_run)

    acquire_run("--download")

    [argv] = acquire_run.tools.fetched_directly
    assert argv[argv.index("--output") + 1] == layout.youtube_output_template(
        acquire_run.library, artist="Howlin' Wolf", title="Smokestack Lightning"
    )
    assert landed(acquire_run).relative_to(acquire_run.library).parts == (
        "Howlin' Wolf",
        layout.SINGLES_DIRNAME,
        f"Smokestack Lightning [{SMOKESTACK_ISRC}].opus",
    )


def test_the_file_carries_the_rows_isrc_and_mbid(acquire_run: AcquireRun) -> None:
    given_manifest(acquire_run, "requests", by_name())
    given_the_recorded_search(acquire_run)

    acquire_run("--download")

    path = landed(acquire_run)
    assert tagging.read_isrc(path) == SMOKESTACK_ISRC
    assert tagging.read_field(path, tagging.MBID_FIELD) == SMOKESTACK_MBID
    assert tagging.read_field(path, tagging.KEY_FIELD) == SMOKESTACK_ISRC
    assert tagging.read_field(path, "title") == "Smokestack Lightning"
    assert tagging.read_field(path, "artist") == "Howlin' Wolf"


def test_a_file_a_search_chose_is_recorded_as_a_search(acquire_run: AcquireRun) -> None:
    """A guess, however good, and findable as one: not the playlist's or a person's pick."""
    given_manifest(acquire_run, "requests", by_name())
    given_the_recorded_search(acquire_run)

    acquire_run("--download")

    source = tagging.read_field(landed(acquire_run), tagging.SOURCE_FIELD)
    assert source == tagging.SOURCE_FROM_SEARCH
    assert source != manifest.SOURCE_YOUTUBE


def test_the_file_records_which_video_the_search_chose(acquire_run: AcquireRun) -> None:
    """The only record of it, and what a later artwork run fetches the thumbnail of."""
    given_manifest(acquire_run, "requests", by_name())
    given_the_recorded_search(acquire_run)

    acquire_run("--download")

    assert tagging.read_field(landed(acquire_run), tagging.VIDEO_ID_FIELD) == SMOKESTACK_VIDEO


def test_it_is_given_the_chosen_videos_thumbnail(acquire_run: AcquireRun) -> None:
    given_manifest(acquire_run, "requests", by_name())
    given_the_recorded_search(acquire_run)
    acquire_run.images.serves(SMOKESTACK_VIDEO, "maxresdefault", a_jpeg(7000))

    acquire_run("--download")

    path = landed(acquire_run)
    assert tagging.has_artwork(path)
    assert tagging.read_field(path, tagging.ARTWORK_SOURCE_FIELD) == tagging.ARTWORK_FROM_VIDEO


def test_without_an_isrc_it_is_filed_under_the_derived_key(acquire_run: AcquireRun) -> None:
    given_manifest(acquire_run, "requests", by_name(isrc=None))
    given_the_recorded_search(acquire_run)

    acquire_run("--download")

    key = identity.local_key("Smokestack Lightning", ["Howlin' Wolf"], SMOKESTACK_MS)
    path = landed(acquire_run, key)
    assert tagging.read_isrc(path) is None
    assert tagging.read_field(path, tagging.MBID_FIELD) == SMOKESTACK_MBID


def test_a_hand_picked_video_outranks_the_search(acquire_run: AcquireRun) -> None:
    """A person's pick is not a guess, and is recorded like any other chosen video."""
    given_manifest(acquire_run, "requests", by_name())
    given_overrides(acquire_run, SMOKESTACK_ISRC, PICKED_VIDEO)

    acquire_run("--download")

    assert acquire_run.tools.searches == []
    assert acquire_run.tools.fetched_directly[0][-1].endswith(PICKED_VIDEO)
    assert tagging.read_field(landed(acquire_run), tagging.SOURCE_FIELD) == "youtube"


def test_a_video_found_gone_is_searched_past_and_not_fetched_again(
    acquire_run: AcquireRun,
) -> None:
    """The gone-video memory applies unchanged: re-searched, and the dead id not asked for."""
    given_manifest(acquire_run, "requests", by_name())
    given_the_recorded_search(acquire_run)
    acquire_run.tools.direct[SMOKESTACK_VIDEO] = Download(
        stdout=f"ERROR: [youtube] {SMOKESTACK_VIDEO}: Video unavailable. This video has been "
        "removed by the uploader",
        returncode=1,
    )
    acquire_run("--download")
    assert acquire_run.rows(acquire_run.unmatched)[0]["gone"] == SMOKESTACK_VIDEO

    acquire_run("--download")

    assert len(acquire_run.tools.searches) == 2
    assert len(acquire_run.tools.fetched_directly) == 1


def test_a_search_that_found_nothing_is_not_asked_again(acquire_run: AcquireRun) -> None:
    given_manifest(acquire_run, "requests", by_name())
    given_the_recorded_search(acquire_run, "search_live_only")
    acquire_run("--download")

    acquire_run("--download")

    assert len(acquire_run.tools.searches) == 1
    assert acquire_run.rows(acquire_run.unmatched)[0]["no_match"] == "1"


# --- The explicit rule, for a row with no Spotify record to have said -------


def because_i_stayed_up(*, explicit: bool | None) -> Track:
    return by_name(
        isrc=HIGH_ISRC,
        title="Because I Stayed Up",
        artists=("Mellowman",),
        duration_ms=HIGH_MS,
        explicit=explicit,
    )


def test_a_censored_upload_is_refused_when_nothing_says_the_recording_is_clean(
    acquire_run: AcquireRun,
) -> None:
    """A censored cut tagged with the row's ISRC and MBID would be a confidently wrong file."""
    given_manifest(acquire_run, "requests", because_i_stayed_up(explicit=None))
    given_the_recorded_search(acquire_run, "search_clean_version_first")

    acquire_run("--download")

    [fetch] = acquire_run.tools.fetched_directly
    assert fetch[-1].endswith(UNCENSORED_VIDEO)


def test_only_censored_candidates_leave_it_unmatched_without_inventing_a_label_answer(
    acquire_run: AcquireRun,
) -> None:
    given_manifest(acquire_run, "requests", because_i_stayed_up(explicit=None))
    acquire_run.tools.answers_search_with(
        f'{{"id": "{CLEAN_VIDEO}", "title": "Mellowman - Because I Stayed Up (Clean Version)", '
        '"duration": 198}\n'
    )

    acquire_run("--download")

    assert acquire_run.tools.fetched_directly == []
    reason = acquire_run.rows(acquire_run.unmatched)[0]["reason"]
    assert "censored" in reason
    assert "released explicit" not in reason


def test_a_row_saying_it_is_clean_is_believed(acquire_run: AcquireRun) -> None:
    """A recording with no explicit content has no censored variant to confuse it with."""
    given_manifest(acquire_run, "requests", because_i_stayed_up(explicit=False))
    given_the_recorded_search(acquire_run, "search_clean_version_first")

    acquire_run("--download")

    assert acquire_run.tools.fetched_directly[0][-1].endswith(CLEAN_VIDEO)


# --- Scenario: a row with too little to search on is reported, not guessed --


@pytest.mark.parametrize(
    ("row", "missing"),
    [
        (by_name(title=None), "title"),
        (by_name(title="   "), "title"),
        (by_name(artists=()), "artists"),
        (by_name(duration_ms=None), "duration_ms"),
    ],
    ids=["no-title", "blank-title", "no-artists", "no-duration"],
)
def test_a_row_with_too_little_to_search_on_is_reported_not_guessed(
    acquire_run: AcquireRun, row: Track, missing: str
) -> None:
    given_manifest(acquire_run, "requests", row)
    given_the_recorded_search(acquire_run)

    assert acquire_run("--download") == EXIT_OK

    assert acquire_run.tools.calls == []
    [reported] = acquire_run.rows(acquire_run.unmatched)
    assert reported["isrc"] == SMOKESTACK_ISRC
    assert f"no {missing}" in reported["reason"]


def test_every_missing_field_is_named(
    acquire_run: AcquireRun, caplog: pytest.LogCaptureFixture
) -> None:
    given_manifest(acquire_run, "requests", by_name(title=None, artists=(), duration_ms=None))

    acquire_run("--download")

    assert "no title and no artists and no duration_ms to search on" in caplog.text


def test_a_hand_picked_video_needs_nothing_to_search_on(acquire_run: AcquireRun) -> None:
    """The advice the report gives a thin row has to work: nothing is left to guess."""
    given_manifest(acquire_run, "requests", by_name(duration_ms=None))
    given_overrides(acquire_run, SMOKESTACK_ISRC, PICKED_VIDEO)

    assert acquire_run("--download") == EXIT_OK

    assert acquire_run.tools.searches == []
    assert acquire_run.tools.fetched_directly[0][-1].endswith(PICKED_VIDEO)


# --- Scenario: Spotify rows are unchanged ------------------------------------


def test_a_row_with_a_spotify_id_still_goes_through_spotdl(acquire_run: AcquireRun) -> None:
    given_manifest(acquire_run, "requests", by_name(spotify_id=SMOKESTACK_SPOTIFY_ID))
    given_the_recorded_search(acquire_run)
    acquire_run.tools.serves(
        SMOKESTACK_VIDEO, SMOKESTACK_ISRC, stdout=tool_output(SPOTDL_FIXTURES, "download_ok.txt")
    )

    assert acquire_run("--download") == EXIT_OK

    assert acquire_run.tools.attempted == [SMOKESTACK_VIDEO]
    assert acquire_run.tools.fetched_directly == []
    assert tagging.read_field(landed(acquire_run), tagging.SOURCE_FIELD) == "spotify"
    # spotDL's file is tagged by spotDL; deadwax adds the identity and nothing else.
    assert tagging.read_field(landed(acquire_run), tagging.VIDEO_ID_FIELD) is None


def test_a_malformed_spotify_id_is_searched_for_on_the_rows_metadata(
    acquire_run: AcquireRun,
) -> None:
    """A row that used to stop with nothing to fetch it from is now a search."""
    given_manifest(acquire_run, "requests", by_name(spotify_id="not/a spotify id"))
    given_the_recorded_search(acquire_run)

    acquire_run("--download")

    assert acquire_run.tools.attempted == []
    assert len(acquire_run.tools.fetched_directly) == 1
    path = landed(acquire_run)
    assert tagging.read_field(path, tagging.SOURCE_FIELD) == tagging.SOURCE_FROM_SEARCH


# --- Scenario: the request budget is shared ----------------------------------


def given_both_routes(run: AcquireRun, first: Track, second: Track) -> None:
    given_manifest(run, "mixed", first, second)
    given_the_recorded_search(run)
    run.tools.serves(
        SMOKESTACK_VIDEO, TOMORROW_ISRC, stdout=tool_output(SPOTDL_FIXTURES, "download_ok.txt")
    )


def test_every_search_and_fetch_on_both_routes_is_paced_by_one_pacer(
    acquire_run: AcquireRun,
) -> None:
    given_both_routes(acquire_run, from_spotify(0), by_name(1))

    assert acquire_run("--download") == EXIT_OK

    assert len(acquire_run.tools.attempted) == 1
    assert len(acquire_run.tools.fetched_directly) == 1
    calls = acquire_run.tools.at
    assert len(calls) == 4  # a search and a fetch on each route
    assert all(later - earlier >= SECONDS_BETWEEN_TRACKS for earlier, later in pairs(calls))
    fetches = acquire_run.tools.video_fetches_at
    assert [later - earlier for earlier, later in pairs(fetches)] == [SECONDS_BETWEEN_VIDEO_FETCHES]


def pairs(times: list[float]) -> list[tuple[float, float]]:
    return list(zip(times, times[1:], strict=False))


def a_bot_challenge() -> str:
    """yt-dlp's own words for the challenge. A fetch is refused in the same sentence."""
    return tool_output(YTDLP_FIXTURES, "search_bot_detection.txt")


def test_a_block_on_the_spotify_route_stops_the_metadata_route(
    acquire_run: AcquireRun,
) -> None:
    given_both_routes(acquire_run, from_spotify(0), by_name(1))
    acquire_run.tools.serves(
        SMOKESTACK_VIDEO, stdout=tool_output(SPOTDL_FIXTURES, "download_bot_detection.txt")
    )

    assert acquire_run("--download") == EXIT_FAILURE

    assert len(acquire_run.tools.searches) == 1
    assert acquire_run.tools.fetched_directly == []


def test_a_block_at_the_metadata_search_stops_the_spotify_route(
    acquire_run: AcquireRun, caplog: pytest.LogCaptureFixture
) -> None:
    given_both_routes(acquire_run, by_name(0), from_spotify(1))
    acquire_run.tools.answers_search_with(stderr=a_bot_challenge())

    assert acquire_run("--download") == EXIT_FAILURE

    assert len(acquire_run.tools.searches) == 1
    assert acquire_run.tools.attempted == []
    assert "the run stopped early" in caplog.text


def test_a_block_at_the_metadata_fetch_stops_the_whole_run(
    acquire_run: AcquireRun, caplog: pytest.LogCaptureFixture
) -> None:
    """The search-then-fetch route stops a run exactly as the other two do."""
    given_both_routes(acquire_run, by_name(0), from_spotify(1))
    acquire_run.tools.direct[SMOKESTACK_VIDEO] = Download(stdout=a_bot_challenge(), returncode=1)

    assert acquire_run("--download") == EXIT_FAILURE

    assert len(acquire_run.tools.searches) == 1
    assert len(acquire_run.tools.fetched_directly) == 1
    assert acquire_run.tools.attempted == []
    assert "bot challenge" in caplog.text
    # A block is not a verdict about the track, so nothing is filed against it.
    assert acquire_run.rows(acquire_run.unmatched) == []


# --- The forecast counts them before anything is asked -----------------------


def forecast_line(caplog: pytest.LogCaptureFixture) -> logging.LogRecord:
    return next(record for record in caplog.records if "run may fetch" in record.getMessage())


def test_a_dry_run_forecasts_rows_searched_on_their_metadata_separately(
    acquire_run: AcquireRun, caplog: pytest.LogCaptureFixture
) -> None:
    """Every row that used to stop for having no source is one of these from now on."""
    given_manifest(acquire_run, "late-night", from_spotify())
    given_manifest(acquire_run, "requests", by_name(0), by_name(1, isrc=HIGH_ISRC))

    assert acquire_run() == EXIT_OK

    assert acquire_run.tools.calls == []
    said = forecast_line(caplog).getMessage()
    assert said.startswith("a --download run may fetch 3 track(s)")
    assert "1 found by a search first (late-night 1)" in said
    assert "2 naming no source and searched for on their own metadata (requests 2)" in said
    assert "0 by a video id already on file (none)" in said
    # A search and a thumbnail beside each of those fetches, not one or the other.
    assert "up to about 7.5 requests a minute" in said


def test_a_dry_run_counts_a_recording_two_playlists_share_once(
    acquire_run: AcquireRun, caplog: pytest.LogCaptureFixture
) -> None:
    """As the forecast does, and as a real run spends the cap: the second copy is present."""
    given_manifest(acquire_run, "requests", by_name(0))
    given_manifest(acquire_run, "summer", by_name(0), by_name(1, isrc=HIGH_ISRC))

    assert acquire_run("--limit", "2") == EXIT_OK

    assert "may fetch 2 track(s)" in forecast_line(caplog).getMessage()
    assert "dry run: 2 track(s) would be fetched" in caplog.text
    assert "0 left for the next run" in caplog.text


def test_a_row_too_thin_to_search_on_is_not_forecast(
    acquire_run: AcquireRun, caplog: pytest.LogCaptureFixture
) -> None:
    given_manifest(acquire_run, "requests", by_name(0), by_name(1, isrc=HIGH_ISRC, artists=()))

    acquire_run()

    assert "may fetch 1 track(s)" in forecast_line(caplog).getMessage()


def test_a_download_run_says_this_run(
    acquire_run: AcquireRun, caplog: pytest.LogCaptureFixture
) -> None:
    given_manifest(acquire_run, "requests", by_name())
    given_the_recorded_search(acquire_run)

    acquire_run("--download")

    said = forecast_line(caplog).getMessage()
    assert said.startswith("this run may fetch 1 track(s)")
    assert "1 naming no source and searched for on their own metadata (requests 1)" in said
