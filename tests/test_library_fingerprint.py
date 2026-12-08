"""Reading what fpcalc says, and refusing to guess when it says something else."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

import pytest

from deadwax.acquire.processes import Result, ToolUnavailableError
from deadwax.library import fingerprint
from deadwax.library.fingerprint import FingerprintError

if TYPE_CHECKING:
    from collections.abc import Sequence
    from pathlib import Path

FAKE = "AQADtEmUaIkYhSmiLR..."


class FakeRunner:
    """A :class:`~deadwax.acquire.processes.Runner` that replays one answer."""

    def __init__(self, stdout: str = "", returncode: int = 0, *, missing: bool = False) -> None:
        self.stdout = stdout
        self.returncode = returncode
        self.missing = missing
        self.calls: list[tuple[str, ...]] = []

    def run(self, argv: Sequence[str], *, timeout: float) -> Result:
        self.calls.append(tuple(argv))
        if self.missing:
            raise ToolUnavailableError("fpcalc is not on PATH")
        return Result(tuple(argv), self.returncode, self.stdout, "")


def fpcalc_said(**fields: object) -> str:
    return json.dumps({"fingerprint": FAKE, "duration": 210.09, **fields})


def test_a_fingerprint_is_read_from_the_json(tmp_path: Path) -> None:
    got = fingerprint.of(tmp_path / "a.opus", FakeRunner(fpcalc_said()))

    assert got.value == FAKE
    assert got.duration == 210


def test_the_duration_is_truncated_not_rounded(tmp_path: Path) -> None:
    """A fingerprint built from 210.9 seconds has not seen 211 of them."""
    got = fingerprint.of(tmp_path / "a.opus", FakeRunner(fpcalc_said(duration=210.9)))

    assert got.duration == 210


def test_the_invocation_reads_a_bounded_sample_and_asks_for_json(tmp_path: Path) -> None:
    runner = FakeRunner(fpcalc_said())

    fingerprint.of(tmp_path / "a.opus", runner, sample_seconds=30)

    argv = runner.calls[0]
    assert argv[0] == fingerprint.EXECUTABLE
    assert "-json" in argv
    assert argv[argv.index("-length") + 1] == "30"


def test_a_nonzero_exit_is_a_failure_not_an_empty_fingerprint(tmp_path: Path) -> None:
    with pytest.raises(FingerprintError, match="could not fingerprint"):
        fingerprint.of(tmp_path / "a.opus", FakeRunner("", returncode=1))


@pytest.mark.parametrize(
    "stdout",
    ["not json at all", "[]", '{"duration": 210}', '{"fingerprint": ""}', '{"fingerprint": "x"}'],
)
def test_anything_unreadable_is_refused_rather_than_half_read(stdout: str, tmp_path: Path) -> None:
    with pytest.raises(FingerprintError):
        fingerprint.of(tmp_path / "a.opus", FakeRunner(stdout))


def test_a_missing_fpcalc_stops_the_run_rather_than_failing_one_track(tmp_path: Path) -> None:
    """Every later file would fail identically, so it is not this track's problem."""
    with pytest.raises(ToolUnavailableError):
        fingerprint.of(tmp_path / "a.opus", FakeRunner(missing=True))


def test_availability_can_be_checked_without_raising() -> None:
    assert fingerprint.available(FakeRunner("fpcalc version 1.5.1")) is True
    assert fingerprint.available(FakeRunner(missing=True)) is False
