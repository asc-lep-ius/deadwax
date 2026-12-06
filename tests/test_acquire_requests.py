"""The scenarios #53 was specified in: a song requested from the phone goes first.

Every row here names its own video, so each fetch is one direct yt-dlp call
whose argv ends in the video id, and the order of those calls is the order the
run walked the rows in. Nothing starts a process or reaches YouTube.
"""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING

from test_acquire_acceptance import forecast_line, given_manifest, video_track

from deadwax.command import EXIT_OK
from deadwax.library import identity, layout

if TYPE_CHECKING:
    from pathlib import Path

    import pytest
    from conftest import AcquireRun

    from deadwax.snapshot.manifest import Track


def requested(position: int, title: str, video_id: str, added_at: str) -> Track:
    return replace(video_track(position, title, video_id), requested=True, added_at=added_at)


def fetched(run: AcquireRun) -> list[str]:
    """The video id of every direct fetch, in the order the run made them."""
    return [argv[-1].rpartition("=")[2] for argv in run.tools.fetched_directly]


def given_a_and_b(run: AcquireRun) -> tuple[Path, Path]:
    """Two playlists missing everything, and a request sitting at the end of the second."""
    a = given_manifest(
        run,
        "a",
        video_track(0, "Ani Kuni", "AniKuniVid1"),
        video_track(1, "Plastic", "PlasticVid2"),
    )
    b = given_manifest(
        run,
        "b",
        video_track(0, "Bossa", "BossaVidId3"),
        requested(1, "SkeeYee", "SkeeYeeVid4", "2026-10-30T09:00:00Z"),
    )
    return a, b


# --- Scenario: a requested row goes first ------------------------------------


def test_a_requested_row_goes_first(acquire_run: AcquireRun) -> None:
    a, b = given_a_and_b(acquire_run)

    assert acquire_run("--download", str(a), str(b)) == EXIT_OK

    # First, then the manifests in the order named, and never a second time.
    assert fetched(acquire_run) == ["SkeeYeeVid4", "AniKuniVid1", "PlasticVid2", "BossaVidId3"]


def test_requests_go_oldest_first_whichever_manifest_holds_them(acquire_run: AcquireRun) -> None:
    given_manifest(acquire_run, "a", requested(0, "Newer", "NewerVideo1", "2026-10-30T10:00:00Z"))
    given_manifest(acquire_run, "b", requested(0, "Older", "OlderVideo2", "2026-10-29T10:00:00Z"))

    acquire_run("--download")

    assert fetched(acquire_run) == ["OlderVideo2", "NewerVideo1"]


def test_a_request_that_failed_is_not_tried_again_when_its_manifest_comes_round(
    acquire_run: AcquireRun,
) -> None:
    a, b = given_a_and_b(acquire_run)
    acquire_run.tools.serves_video("SkeeYeeVid4", writes=False, returncode=1)

    acquire_run("--download", str(a), str(b))

    assert fetched(acquire_run).count("SkeeYeeVid4") == 1


def test_a_request_already_in_the_library_costs_nothing(acquire_run: AcquireRun) -> None:
    a, b = given_a_and_b(acquire_run)
    acquire_run("--download", str(b))
    assert "SkeeYeeVid4" in fetched(acquire_run)
    acquire_run.tools.calls.clear()

    acquire_run("--download", str(a))

    assert fetched(acquire_run) == ["AniKuniVid1", "PlasticVid2"]


# --- Scenario: a request outside the selection still goes first -------------


def test_a_request_outside_the_selection_still_goes_first(acquire_run: AcquireRun) -> None:
    given_manifest(
        acquire_run,
        "a",
        video_track(0, "Ani Kuni", "AniKuniVid1"),
        video_track(1, "Plastic", "PlasticVid2"),
    )
    given_manifest(
        acquire_run,
        "c",
        video_track(0, "Bossa", "BossaVidId3"),
        requested(1, "SkeeYee", "SkeeYeeVid4", "2026-10-30T09:00:00Z"),
    )
    acquire_run.given_selection("a")

    acquire_run("--download")

    assert fetched(acquire_run) == ["SkeeYeeVid4", "AniKuniVid1", "PlasticVid2"]


def test_an_archived_manifests_request_is_not_fetched(acquire_run: AcquireRun) -> None:
    given_manifest(acquire_run, "a", video_track(0, "Ani Kuni", "AniKuniVid1"))
    archive = acquire_run.manifests / "archive"
    archive.mkdir()
    gone = given_manifest(
        acquire_run, "gone", requested(0, "SkeeYee", "SkeeYeeVid4", "2026-10-30T09:00:00Z")
    )
    gone.rename(archive / gone.name)

    acquire_run("--download")

    assert fetched(acquire_run) == ["AniKuniVid1"]


# --- The cap and the forecast -------------------------------------------------


def test_requests_count_against_the_limit(acquire_run: AcquireRun) -> None:
    a, b = given_a_and_b(acquire_run)

    acquire_run("--download", "--limit", "1", str(a), str(b))

    assert fetched(acquire_run) == ["SkeeYeeVid4"]


def test_the_forecast_names_how_many_requests_go_first(
    acquire_run: AcquireRun, caplog: pytest.LogCaptureFixture
) -> None:
    a, b = given_a_and_b(acquire_run)

    acquire_run("--download", str(a), str(b))

    said = forecast_line(caplog).getMessage()
    assert "may fetch 4 track(s), 1 of them requested from the phone and fetched first" in said


def test_a_dry_run_plans_a_request_once_and_fetches_nothing(
    acquire_run: AcquireRun, caplog: pytest.LogCaptureFixture
) -> None:
    a, b = given_a_and_b(acquire_run)

    assert acquire_run(str(a), str(b)) == EXIT_OK

    assert acquire_run.tools.calls == []
    assert "1 of them requested from the phone" in forecast_line(caplog).getMessage()
    assert "dry run: 4 track(s) would be fetched" in caplog.text


# --- Scenario: an acquire failure costs no state ------------------------------


def test_a_failed_request_leaves_every_manifest_byte_identical(acquire_run: AcquireRun) -> None:
    a, b = given_a_and_b(acquire_run)
    before = {path: path.read_bytes() for path in (a, b)}
    acquire_run.tools.serves_video("SkeeYeeVid4", writes=False, returncode=1)

    acquire_run("--download", "--limit", "1")

    assert {path: path.read_bytes() for path in (a, b)} == before
    skee = requested(1, "SkeeYee", "SkeeYeeVid4", "2026-10-30T09:00:00Z")
    key = identity.key_for(skee)
    assert key is not None
    assert layout.find(acquire_run.library, key) is None
