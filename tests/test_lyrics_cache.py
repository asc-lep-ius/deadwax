"""``cache/lyrics.sqlite``: how long an answer and a refusal are believed, and its busy timeout."""

from __future__ import annotations

import sqlite3
import threading
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import pytest

from deadwax.lyrics.cache import (
    LONGEST_RETRY_AFTER,
    CacheError,
    Kept,
    LyricsCache,
    Refusal,
    next_wait,
)
from deadwax.lyrics.lrclib import NOTHING, Answer, Kind

if TYPE_CHECKING:
    from pathlib import Path

T0 = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)
HOUR = timedelta(hours=1)
DAY = timedelta(days=1)


def kept(wait: timedelta) -> Refusal:
    return Refusal(T0, T0 + wait, wait)


@pytest.mark.parametrize(
    ("previous", "retry_after", "wait"),
    [
        (None, None, HOUR),
        (None, 600.0, HOUR),
        (None, 7200.0, 2 * HOUR),
        (kept(HOUR), None, 2 * HOUR),
        (kept(16 * HOUR), None, DAY),
        (kept(DAY), None, DAY),
        (kept(DAY), 2 * DAY.total_seconds(), 2 * DAY),
        (None, float("inf"), LONGEST_RETRY_AFTER),
        (None, 1e300, LONGEST_RETRY_AFTER),
    ],
)
def test_the_wait_is_an_hour_doubled_up_to_a_day_or_a_longer_retry_after(
    previous: Refusal | None, retry_after: float | None, wait: timedelta
) -> None:
    assert next_wait(previous, retry_after) == wait


def test_a_refusal_survives_a_reopen_and_is_cleared_by_an_answer(tmp_path: Path) -> None:
    path = tmp_path / "lyrics.sqlite"
    with LyricsCache.open(path) as cache:
        assert cache.refusal() is None
        cache.refuse(T0, None)
        second = cache.refuse(T0 + 2 * HOUR, None)

    assert second == Refusal(T0 + 2 * HOUR, T0 + 4 * HOUR, 2 * HOUR)
    with LyricsCache.open(path) as cache:
        assert cache.refusal() == second
        cache.clear_refusal(second)
        assert cache.refusal() is None
        assert cache.refuse(T0, None).wait == HOUR


def test_clearing_a_refusal_leaves_one_recorded_since(tmp_path: Path) -> None:
    with LyricsCache.open(tmp_path / "lyrics.sqlite") as cache:
        seen = cache.refuse(T0, None)
        newer = cache.refuse(T0 + 2 * HOUR, None)

        cache.clear_refusal(seen)

        assert cache.refusal() == newer


def test_an_unreadable_refusal_is_an_error_not_permission_to_ask(tmp_path: Path) -> None:
    path = tmp_path / "lyrics.sqlite"
    with LyricsCache.open(path) as cache:
        cache.refuse(T0, None)

    with sqlite3.connect(path) as connection:
        connection.execute("UPDATE refusal SET until = 'soon'")
    connection.close()

    with LyricsCache.open(path) as cache, pytest.raises(CacheError):
        cache.refusal()


@pytest.mark.parametrize(
    ("kind", "age", "length", "fresh"),
    [
        (Kind.TIMED, 400 * DAY, 201, True),
        (Kind.TIMED, 400 * DAY, 203, True),
        (Kind.TIMED, HOUR, 204, False),
        (Kind.TIMED, HOUR, 198, False),
        (Kind.PLAIN, 29 * DAY, 201, True),
        (Kind.PLAIN, 31 * DAY, 201, False),
        (Kind.INSTRUMENTAL, 29 * DAY, 201, True),
        (Kind.INSTRUMENTAL, 30 * DAY, 201, False),
        (Kind.NOTHING, 29 * DAY, 201, True),
        (Kind.NOTHING, 31 * DAY, 201, False),
        (Kind.NOTHING, HOUR, 230, False),
    ],
)
def test_how_long_an_answer_asked_at_201_seconds_is_believed(
    kind: Kind, age: timedelta, length: int, fresh: bool
) -> None:
    answer = NOTHING if kind is Kind.NOTHING else Answer(kind, None, None)
    assert Kept(answer, 201, T0).fresh(length, T0 + age) is fresh


def test_a_write_waits_out_another_writer_rather_than_failing(tmp_path: Path) -> None:
    path = tmp_path / "lyrics.sqlite"
    LyricsCache.open(path).close()
    other = sqlite3.connect(path, check_same_thread=False)
    other.execute("BEGIN IMMEDIATE")
    release = threading.Timer(0.5, other.commit)
    release.start()
    try:
        with LyricsCache.open(path) as cache:
            cache.put("QZAAA2600001", NOTHING, 201, T0)
            assert cache.get("QZAAA2600001") == Kept(NOTHING, 201, T0)
    finally:
        release.join()
        other.close()


def test_a_refusal_stamped_with_no_zone_is_cleared_once_seen(tmp_path: Path) -> None:
    path = tmp_path / "lyrics.sqlite"
    with LyricsCache.open(path) as cache:
        cache.refuse(T0, None)
    with sqlite3.connect(path) as connection:
        connection.execute(
            "UPDATE refusal SET refused_at = '2026-11-29 12:00:00', until = '2026-11-29 13:00:00'"
        )
    connection.close()

    with LyricsCache.open(path) as cache:
        seen = cache.refusal()
        assert seen is not None
        cache.clear_refusal(seen)
        assert cache.refusal() is None
