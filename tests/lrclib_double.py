"""A stand-in for LRCLIB, answering from ``tests/fixtures/lrclib`` and recording every ask.

Nothing here reaches the network: every fixture is invented, in the shape #190
recorded by hand. Like the real exact lookup, a record is answered only when
the duration asked is within :data:`DURATION_MATCH_SECONDS` of its own; any
other ask is a 404, so a test that sends the wrong length sees what LRCLIB
would answer. A search is answered by ``track_name`` alone, with the list
given for it in ``searches`` or an empty one, as LRCLIB answers a miss. An
exact lookup whose duration is outside 1 to 3600 s is a 400 with LRCLIB's
``ValidationError`` body, as measured on 2026-12-01 (#221), so a request that
slips past the client's bound fails a test as it fails on the real server.

For the pacing measurements (#219) each request's arrival and departure are
recorded in ``arrivals`` on ``clock``, the monotonic clock every process on the
box shares, and a request can be made to take ``holding`` seconds, so two
askers sharing one list show whether their requests overlap.
"""

from __future__ import annotations

import itertools
import json
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs, urlsplit

from deadwax.snapshot.transport import MAX_RETRY_AFTER_SECONDS, SpotifyError, SpotifyHTTPError

if TYPE_CHECKING:
    from collections.abc import Callable

FIXTURES = Path(__file__).parent / "fixtures" / "lrclib"

#: How far the duration asked may sit from a record's, as #190 records LRCLIB's
#: exact lookup matching it.
DURATION_MATCH_SECONDS = 2.0
NOT_FOUND = 404

#: LRCLIB's bound on the duration an exact lookup may carry, both ends taken.
SHORTEST_DURATION, LONGEST_DURATION = 1, 3600
BAD_REQUEST = 400
VALIDATION_ERROR = json.dumps(
    {
        "message": "duration: must be between 1 and 3600",
        "name": "ValidationError",
        "statusCode": BAD_REQUEST,
    }
)


def fixture(name: str) -> dict[str, Any]:
    return json.loads((FIXTURES / f"{name}.json").read_text())


def candidate(lrclib_id: int) -> dict[str, Any]:
    """One record of ``search.json``, the search with several candidates, by its id."""
    records: list[dict[str, Any]] = json.loads((FIXTURES / "search.json").read_text())
    return next(record for record in records if record["id"] == lrclib_id)


@dataclass
class FakeLrclib:
    """Answers by ``track_name`` and duration: a fixture's record, or an HTTP status to raise.

    ``failing`` overrides that by request number, counted from 1: a status to
    raise, or an exception, such as a timeout, to raise as the transport would.
    ``meanwhile`` runs a callable, by request number, while that request is in
    flight: what another asker does at that moment, such as recording a refusal.
    """

    answers: dict[str, dict[str, Any] | int] = field(
        default_factory=dict[str, "dict[str, Any] | int"]
    )
    asked: list[str] = field(default_factory=list[str])
    failing: dict[int, int | SpotifyError] = field(default_factory=dict[int, "int | SpotifyError"])
    retry_after: float | None = None
    searches: dict[str, list[dict[str, Any]] | int] = field(
        default_factory=dict[str, "list[dict[str, Any]] | int"]
    )
    meanwhile: dict[int, Callable[[], None]] = field(
        default_factory=dict[int, "Callable[[], None]"]
    )
    arrivals: list[tuple[float, float]] = field(default_factory=list[tuple[float, float]])
    holding: float = 0.0
    clock: Callable[[], float] = time.monotonic

    def request_json(self, method: str, url: str) -> Any:
        arrived = self.clock()
        try:
            return self._answer(method, url)
        finally:
            if self.holding:
                time.sleep(self.holding)
            self.arrivals.append((arrived, self.clock()))

    def _answer(self, method: str, url: str) -> Any:
        assert method == "GET"
        self.asked.append(url)
        if (elsewhere := self.meanwhile.get(len(self.asked))) is not None:
            elsewhere()
        asked = self.query(len(self.asked) - 1)
        answer: dict[str, Any] | list[dict[str, Any]] | int
        if self.is_search(len(self.asked) - 1):
            answer = self.searches.get(asked["track_name"], [])
        else:
            answer = self.answers.get(asked["track_name"], NOT_FOUND)
            if not SHORTEST_DURATION <= float(asked["duration"]) <= LONGEST_DURATION:
                raise SpotifyHTTPError(BAD_REQUEST, url, VALIDATION_ERROR)
        scripted = self.failing.get(len(self.asked))
        if isinstance(scripted, SpotifyError):
            raise scripted
        if scripted is not None:
            answer = scripted
        if isinstance(answer, dict) and "duration" in asked:
            gap = abs(float(asked["duration"]) - float(answer["duration"]))
            if gap > DURATION_MATCH_SECONDS:
                answer = NOT_FOUND
        if isinstance(answer, int):
            # As UrllibTransport: the retry delay capped, the header as sent kept apart.
            capped = (
                None if self.retry_after is None else min(self.retry_after, MAX_RETRY_AFTER_SECONDS)
            )
            raise SpotifyHTTPError(answer, url, "fake", capped, retry_after_named=self.retry_after)
        return answer

    def query(self, index: int) -> dict[str, str]:
        parsed = parse_qs(urlsplit(self.asked[index]).query, keep_blank_values=True)
        return {name: values[0] for name, values in parsed.items()}

    def is_search(self, index: int) -> bool:
        return urlsplit(self.asked[index]).path.endswith("/search")

    def titles(self) -> list[str]:
        return [self.query(i)["track_name"] for i in range(len(self.asked))]


def spaced(arrivals: list[tuple[float, float]], interval: float) -> list[str]:
    """What breaks one-at-a-time, ``interval`` apart, in arrivals from every asker: none, or why."""
    broken: list[str] = []
    ordered = sorted(arrivals)
    for (start, end), (after, _) in itertools.pairwise(ordered):
        if after < end:
            broken.append(f"a request at {after:.3f} arrived before the one at {start:.3f} ended")
        # A hair under, for a stamp written a moment after the clock read here.
        if after - start < interval - 0.005:
            broken.append(
                f"{after - start:.3f}s between the requests at {start:.3f} and {after:.3f}"
            )
    return broken
