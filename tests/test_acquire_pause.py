"""The pause marker ``acquire --watch`` keeps under the home (#127)."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import pytest

from deadwax.acquire import pause

if TYPE_CHECKING:
    from pathlib import Path


def test_a_written_pause_reads_back(tmp_path: Path) -> None:
    marker = tmp_path / pause.MARKER
    held = pause.Pause.now("YouTube answered with a bot challenge", "a" * 40)

    pause.write(marker, held)

    assert pause.read(marker) == held
    assert json.loads(marker.read_text(encoding="utf-8")) == {
        "reason": "YouTube answered with a bot challenge",
        "at": held.at,
        "head": "a" * 40,
    }
    # Written beside itself and renamed into place: nothing half-written left over.
    assert [path.name for path in marker.parent.iterdir()] == ["paused.json"]


def test_no_marker_is_no_pause(tmp_path: Path) -> None:
    assert pause.read(tmp_path / pause.MARKER) is None


@pytest.mark.parametrize("text", ["", "{not json", "[]", '{"at": "now"}'])
def test_a_marker_that_does_not_read_still_pauses(tmp_path: Path, text: str) -> None:
    marker = tmp_path / "paused.json"
    marker.write_text(text, encoding="utf-8")

    held = pause.read(marker)

    assert held is not None and "does not read" in held.reason


def test_clear_removes_the_marker_once(tmp_path: Path) -> None:
    marker = tmp_path / pause.MARKER
    pause.write(marker, pause.Pause.now("refused", None))

    assert pause.clear(marker) is True
    assert pause.read(marker) is None
    assert pause.clear(marker) is False


def test_the_marker_lives_under_the_home_wherever_the_process_started(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DEADWAX_HOME", str(tmp_path / "home"))
    monkeypatch.chdir(tmp_path)

    assert pause.path() == tmp_path / "home" / "cache" / "acquire" / "paused.json"


def test_a_directory_that_cannot_hold_a_marker_is_refused(tmp_path: Path) -> None:
    marker = tmp_path / pause.MARKER
    marker.parent.parent.mkdir(parents=True)
    marker.parent.write_text("a file where the directory goes", encoding="utf-8")

    with pytest.raises(pause.PauseError, match="cannot hold the pause marker"):
        pause.check_writable(marker)
    with pytest.raises(pause.PauseError, match="could not be written"):
        pause.write(marker, pause.Pause.now("refused", None))


def test_a_writable_directory_is_left_as_it_was_found(tmp_path: Path) -> None:
    marker = tmp_path / pause.MARKER

    pause.check_writable(marker)

    assert list(marker.parent.iterdir()) == []


# --- --resume lifts the pause, and leaves a record (#143) --------------------

PAUSED_AT = datetime(2026, 11, 21, 3, 0, tzinfo=UTC)


def paused(tmp_path: Path, at: str = PAUSED_AT.isoformat()) -> Path:
    marker = tmp_path / pause.MARKER
    pause.write(marker, pause.Pause("YouTube asked to sign in", at, "a" * 40))
    return marker


def test_resume_lifts_a_pause_older_than_six_hours_and_records_it(tmp_path: Path) -> None:
    marker = paused(tmp_path)
    log = tmp_path / pause.RESUMES

    held = pause.resume(marker, log, force=False, now=PAUSED_AT + timedelta(hours=7))

    assert held is not None and held.reason == "YouTube asked to sign in"
    assert pause.read(marker) is None
    lines = log.read_text(encoding="utf-8").splitlines()
    assert [json.loads(line) for line in lines] == [
        {
            "at": "2026-11-21T10:00:00+00:00",
            "reason": "YouTube asked to sign in",
            "paused_at": PAUSED_AT.isoformat(),
            "forced": False,
        }
    ]


def test_resume_without_a_pause_lifts_nothing_and_records_nothing(tmp_path: Path) -> None:
    log = tmp_path / pause.RESUMES

    assert pause.resume(tmp_path / pause.MARKER, log, force=False) is None
    assert not log.exists()


@pytest.mark.parametrize("at", [PAUSED_AT.isoformat(), "unknown", "2026-11-21T03:00:00"])
def test_resume_refuses_a_young_or_undated_pause_without_force(tmp_path: Path, at: str) -> None:
    marker = paused(tmp_path, at)
    log = tmp_path / pause.RESUMES
    now = PAUSED_AT + timedelta(hours=2)

    with pytest.raises(pause.TooSoon, match="--force"):
        pause.resume(marker, log, force=False, now=now)

    assert pause.read(marker) is not None
    assert not log.exists()

    assert pause.resume(marker, log, force=True, now=now) is not None
    assert pause.read(marker) is None
    assert json.loads(log.read_text(encoding="utf-8"))["forced"] is True


def test_a_resume_that_cannot_be_recorded_leaves_the_pause(tmp_path: Path) -> None:
    marker = paused(tmp_path)
    log = tmp_path / "not-a-directory" / "resumes.jsonl"
    log.parent.write_text("a file where the directory goes", encoding="utf-8")

    with pytest.raises(pause.PauseError, match="could not be recorded"):
        pause.resume(marker, log, force=True)

    assert pause.read(marker) is not None
