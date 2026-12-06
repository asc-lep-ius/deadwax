"""The two limits that keep an address answering, tested on a clock that lies.

Nothing here sleeps for real. :class:`conftest.FakeClock` moves only when
something sleeps on it, so a run that would have taken half an hour costs no
wall clock while still proving it would have taken half an hour.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from conftest import FakeClock

from deadwax.acquire.pacing import (
    OPERATIONS_BEFORE_REST,
    SECONDS_BETWEEN_TRACKS,
    SECONDS_BETWEEN_VIDEO_FETCHES,
    SECONDS_OF_REST,
    Pacer,
)

if TYPE_CHECKING:
    import pytest


def paced(**kwargs: object) -> tuple[Pacer, FakeClock]:
    clock = FakeClock()
    pacer = Pacer(sleep=clock.sleep, clock=clock, **kwargs)  # type: ignore[arg-type]
    return pacer, clock


# --- the gap -----------------------------------------------------------------


def test_the_first_request_does_not_wait() -> None:
    pacer, clock = paced()
    pacer.wait()
    assert clock.now == 0.0


def test_consecutive_requests_are_spaced_by_the_gap() -> None:
    pacer, clock = paced()
    for _ in range(4):
        pacer.wait()
    assert clock.now == 3 * SECONDS_BETWEEN_TRACKS


# --- the video ceiling (#23) -------------------------------------------------

#: What one spotDL run costs in wall-clock time, from the clean anonymous passes:
#: 2.3 to 2.6 fetches a minute with a search and a gap beside each.
SPOTDL_SECONDS = 20.0


def test_video_fetches_are_spaced_by_the_ceiling() -> None:
    pacer, clock = paced()
    for _ in range(3):
        pacer.wait_for_video()
    assert clock.now == 2 * SECONDS_BETWEEN_VIDEO_FETCHES


def test_other_requests_between_fetches_do_not_bring_the_next_one_forward() -> None:
    """A thumbnail or a search is a request, but it is not a video fetch."""
    pacer, clock = paced()
    pacer.wait_for_video()
    pacer.wait()  # the thumbnail
    pacer.wait_for_video()
    assert clock.now == SECONDS_BETWEEN_VIDEO_FETCHES


def test_the_request_after_a_held_fetch_still_waits_the_gap() -> None:
    """The fetch is stamped when it goes out, not when the ceiling was met, so
    the thumbnail that follows it cannot go out in the same instant."""
    pacer, clock = paced()
    pacer.wait_for_video()
    pacer.wait()
    pacer.wait_for_video()  # held until 24s
    pacer.wait()

    assert clock.now == SECONDS_BETWEEN_VIDEO_FETCHES + SECONDS_BETWEEN_TRACKS


def test_a_searched_track_is_already_slower_than_the_ceiling() -> None:
    """The acceptance criterion's second half: the ceiling exists for the direct
    path, and a track that pays for a search and a spotDL run never meets it."""
    with_ceiling, clock = paced()
    gap_only, reference = paced(video_interval=0.0)
    for pacer, elapsed in ((with_ceiling, clock), (gap_only, reference)):
        for _ in range(5):
            pacer.wait()  # the search
            pacer.wait_for_video()  # spotDL
            elapsed.sleep(SPOTDL_SECONDS)
    assert clock.now == reference.now


def test_a_direct_track_is_held_to_the_same_fetch_rate_as_a_searched_one() -> None:
    """The issue's own test: same number of fetches per unit of simulated time,
    whichever route the tracks take, with tools that cost no time at all."""
    searched, searched_clock = paced()
    direct, direct_clock = paced()
    for _ in range(5):
        searched.wait()
        searched.wait_for_video()
        direct.wait_for_video()
        direct.wait()  # the thumbnail
    assert (
        searched_clock.now
        == direct_clock.now
        == (4 * SECONDS_BETWEEN_VIDEO_FETCHES + SECONDS_BETWEEN_TRACKS)
    )


def test_a_video_fetch_counts_towards_the_session_and_takes_the_rest() -> None:
    """Otherwise a run of fetches would walk straight through the burst ceiling."""
    pacer, clock = paced(burst=2, rest=100.0)
    for _ in range(3):
        pacer.wait_for_video()
    # Two fetches, then the rest before the third -- which also more than
    # covers the ceiling, so nothing is added on top of it.
    assert clock.now == SECONDS_BETWEEN_VIDEO_FETCHES + 100.0


def test_the_video_ceiling_holds_across_a_rest() -> None:
    """A rest is a pause, not a reset that lets the next fetches bunch up."""
    pacer, clock = paced(burst=3, rest=100.0)
    fetched: list[float] = []
    for _ in range(4):
        pacer.wait_for_video()
        fetched.append(clock.now)
        pacer.wait()
    gaps = [later - earlier for earlier, later in zip(fetched, fetched[1:], strict=False)]
    assert min(gaps) >= SECONDS_BETWEEN_VIDEO_FETCHES


# --- the ceiling -------------------------------------------------------------


def test_a_run_rests_once_it_has_talked_for_a_full_session() -> None:
    """The measured lever: bound how long we talk without pausing."""
    pacer, clock = paced(burst=5, rest=300.0, interval=1.0)
    for _ in range(5):
        pacer.wait()
    assert clock.now == 4.0  # four gaps, no rest yet

    pacer.wait()

    # The rest is taken before the request that would have exceeded the
    # ceiling, so the ceiling is a number the run never goes over.
    assert clock.now == 304.0
    assert pacer.since_rest == 1


def test_the_ceiling_applies_again_after_a_rest() -> None:
    """A long run is many bounded sessions, not one rest and then licence."""
    pacer, clock = paced(burst=3, rest=100.0, interval=0.0)
    for _ in range(9):
        pacer.wait()
    assert clock.now == 200.0  # rests before request 4 and before request 7


def test_the_ceiling_counts_requests_not_callers() -> None:
    """The whole point of one pacer per run.

    A per-call-site limiter bounds each kind of request and the total not at
    all, which is how a search path, a download path and an artwork path can
    each look polite while the address sees three times the traffic.
    """
    pacer, clock = paced(burst=6, rest=50.0, interval=0.0)
    for _ in range(3):
        pacer.wait()  # the search path
        pacer.wait()  # the download path
    assert clock.now == 0.0

    pacer.wait()

    assert clock.now == 50.0


def test_a_disabled_ceiling_still_keeps_the_gap() -> None:
    """The seam that lets a test isolate one limit from the other."""
    pacer, clock = paced(burst=0, interval=2.0)
    for _ in range(50):
        pacer.wait()
    assert clock.now == 49 * 2.0


# --- the numbers themselves --------------------------------------------------


def test_the_defaults_are_the_configuration_that_ran_a_day_without_a_challenge() -> None:
    """250 tracks at two invocations each, and acquire-loop.sh's own REST.

    Pinned because they are measurements rather than preferences: the comment
    in acquire-loop.sh records that 500 tracks unbroken drew challenges partway
    through the first pass and 250 did not, and these are read off that.
    """
    assert OPERATIONS_BEFORE_REST == 500
    assert SECONDS_OF_REST == 300.0
    assert SECONDS_BETWEEN_TRACKS == 4.0


def test_the_video_ceiling_is_the_rate_the_clean_run_measured() -> None:
    """2.5 fetches a minute: passes 2 to 18 of the anonymous loop fetched 2.3 to
    2.6 a minute for thirty hours without a refusal. The direct path's 6 to 7.5
    a minute is what preceded the address being refused (#23)."""
    assert 60 / SECONDS_BETWEEN_VIDEO_FETCHES == 2.5


# --- what the shell loop reads this process's output for ---------------------


def test_the_rest_never_says_the_words_the_shell_loop_greps_for(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """``acquire-loop.sh`` decides a pass was refused with

        grep -qi 'bot challenge' "$transcript"

    over the whole transcript, and answers with an hour's backoff, then two,
    then it gives up and tells the operator their address is flagged. A healthy
    pause that mentions those two words in passing is a healthy pause the loop
    records as a block -- and since the ceiling cannot fire at the loop's
    default cap, it would fire for the first time exactly when somebody raised
    the cap this limiter exists to make safe.
    """
    pacer, _ = paced(burst=1, rest=1.0, interval=0.0)
    with caplog.at_level(logging.INFO):
        pacer.wait()
        pacer.wait()

    assert "resting" in caplog.text, "the rest should say it is resting"
    assert "bot challenge" not in caplog.text.lower()


def test_the_default_cap_cannot_reach_the_ceiling_in_one_pass() -> None:
    """The boundary the two numbers happen to land on, pinned so it stays.

    A budget slot buys at most three paced operations since #30: a row naming
    no source is searched for on its own metadata, then fetched directly, then
    given the video's thumbnail. Before that a track without a Spotify id
    always carried a video id and never searched, so two was the most.

    The default cap still cannot reach the ceiling. ``acquire-loop.sh``'s
    ``--limit 250`` now can, on a pass of nothing but such rows -- 750
    operations against 500 -- and the rest then fires mid-pass, which is the
    ceiling doing its job rather than a failure. A fourth paced call site, a
    retry, or a raised default cap changes this, and this test is what says so
    out loud when one of them does.
    """
    from deadwax.acquire.cli import DEFAULT_TRACK_LIMIT

    most_operations_one_track_can_cost = 3
    assert DEFAULT_TRACK_LIMIT * most_operations_one_track_can_cost <= OPERATIONS_BEFORE_REST
