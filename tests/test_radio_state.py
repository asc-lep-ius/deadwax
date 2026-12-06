"""``cache/radio/state.json``: each slot's playlist ID and the last radio days (#254, #259).

Every key here is invented.
"""

from __future__ import annotations

import json
from datetime import date, datetime
from typing import TYPE_CHECKING

import pytest

from deadwax.radio import state
from deadwax.radio.cli import radio_day
from deadwax.radio.picks import REPEAT_DAYS, Build

if TYPE_CHECKING:
    from pathlib import Path

DAY = date(2026, 12, 12)


def on(day: int, **given: tuple[str, ...]) -> state.State:
    """A state whose newest entry is the 12th month's ``day``, with ``given``, finished."""
    kept = state.State().began(date(2026, 12, day))
    for slot, keys in given.items():
        kept = kept.gave(slot, keys)
    return kept.finished()


# --- The file -----------------------------------------------------------------


def test_the_state_is_written_by_rename_and_read_back(tmp_path: Path) -> None:
    path = tmp_path / "radio" / "state.json"
    kept = state.State().seen("now", "pl1").seen("vibe-1", "pl2").began(DAY).gave("now", ("k1",))

    state.save(path, kept)

    assert state.load(path) == kept
    assert [p.name for p in path.parent.iterdir()] == ["state.json"]


def test_no_state_file_is_an_empty_state(tmp_path: Path) -> None:
    assert state.load(tmp_path / "state.json") == state.State()


def test_a_version_1_state_reads_as_one_with_no_days(tmp_path: Path) -> None:
    path = tmp_path / "state.json"
    path.write_text('{"version": 1, "playlists": {"now": "pl1"}}')

    assert state.load(path) == state.State({"now": "pl1"})


@pytest.mark.parametrize(
    "text",
    [
        "not json",
        "[]",
        json.dumps({"version": state.VERSION + 1, "playlists": {}}),
        json.dumps({"version": state.VERSION, "playlists": {}, "days": {}}),
        json.dumps({"version": state.VERSION, "playlists": {}, "days": ["2026-12-12"]}),
        json.dumps(
            {
                "version": state.VERSION,
                "playlists": {},
                "days": [{"day": "the 12th", "finished": True, "given": {}}],
            }
        ),
        json.dumps(
            {
                "version": state.VERSION,
                "playlists": {},
                "days": [{"day": "2026-12-12", "finished": True, "given": {"now": [1, 2]}}],
            }
        ),
        json.dumps(
            {
                "version": state.VERSION,
                "playlists": {},
                "days": [{"day": "2026-12-12", "given": {}}],
            }
        ),
    ],
    ids=["not-json", "not-object", "newer", "days-not-list", "day-not-object", "bad-date",
         "keys-not-strings", "no-flag"],
)  # fmt: skip
def test_a_state_that_cannot_be_read_is_refused_and_left(tmp_path: Path, text: str) -> None:
    path = tmp_path / "state.json"
    path.write_text(text)

    with pytest.raises(state.StateError):
        state.load(path)

    assert path.read_text() == text


# --- The radio day ------------------------------------------------------------


@pytest.mark.parametrize(
    ("moment", "hour", "day"),
    [
        (datetime(2026, 12, 12, 2, 0), 5, date(2026, 12, 11)),
        (datetime(2026, 12, 12, 4, 59), 5, date(2026, 12, 11)),
        (datetime(2026, 12, 12, 5, 0), 5, date(2026, 12, 12)),
        (datetime(2026, 12, 12, 23, 59), 5, date(2026, 12, 12)),
        (datetime(2026, 12, 12, 0, 0), 0, date(2026, 12, 12)),
        (datetime(2027, 1, 1, 3, 0), 5, date(2026, 12, 31)),
    ],
)
def test_a_build_before_the_hour_belongs_to_the_day_before(
    moment: datetime, hour: int, day: date
) -> None:
    assert radio_day(moment, hour) == day


# --- Building again in a radio day, and the days kept ------------------------


def test_beginning_a_day_already_built_replaces_its_entry() -> None:
    kept = on(11, now=("a",)).began(DAY).gave("now", ("b",)).finished()

    again = kept.began(DAY)

    assert [day.day for day in again.days] == [date(2026, 12, 11), DAY]
    assert again.days[-1] == state.Day(DAY)


def test_a_day_is_never_counted_against_itself() -> None:
    kept = on(11, now=("a",)).began(DAY).gave("now", ("b",))

    assert kept.builds(DAY) == (Build(date(2026, 12, 11), {"now": ("a",)}),)


def test_only_the_last_repeat_days_before_today_are_kept_and_counted() -> None:
    kept = state.State()
    for day in range(1, 8):
        kept = kept.began(date(2026, 12, day)).gave("now", (f"k{day}",)).finished()

    today = kept.began(date(2026, 12, 8))

    assert [day.day.day for day in today.days] == [*range(8 - REPEAT_DAYS, 8), 8]
    assert [build.day.day for build in today.builds(date(2026, 12, 8))] == [
        *range(8 - REPEAT_DAYS, 8)
    ]


def test_a_day_dated_after_today_is_dropped() -> None:
    """A clock set back must not leave an entry that is never counted and never pruned."""
    assert on(13, now=("a",)).began(DAY).days == (state.Day(DAY),)


def test_a_slot_given_again_replaces_its_keys_and_the_day_finishes() -> None:
    kept = state.State().began(DAY).gave("now", ("a",)).gave("vibe-1", ("b",)).gave("now", ("c",))

    assert kept.days[-1] == state.Day(DAY, {"now": ("c",), "vibe-1": ("b",)})
    assert kept.finished().days[-1].finished


def test_the_written_state_holds_dates_and_keys_only(tmp_path: Path) -> None:
    path = tmp_path / "state.json"

    state.save(path, state.State().seen("now", "pl1").began(DAY).gave("now", ("k1", "k2")))

    assert json.loads(path.read_text()) == {
        "version": state.VERSION,
        "playlists": {"now": "pl1"},
        "days": [{"day": "2026-12-12", "finished": False, "given": {"now": ["k1", "k2"]}}],
    }
