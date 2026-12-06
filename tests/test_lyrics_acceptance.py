"""``deadwax lyrics`` over a small library, with LRCLIB answered by a double.

Every title, artist, album and lyric line here is invented; nothing asks LRCLIB.
"""

from __future__ import annotations

import hashlib
import logging
import shutil
import sqlite3
import subprocess
import sys
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from conftest import SILENT_OPUS
from lrclib_double import FakeLrclib, candidate, fixture
from test_lyrics_lrclib import OneAnswerOpener

from deadwax.cli import main
from deadwax.command import EXIT_FAILURE, EXIT_OK
from deadwax.features import NAVIDROME
from deadwax.library import layout, tagging
from deadwax.lyrics import lrclib, pace, runner
from deadwax.lyrics.cache import CacheError, Kept, LyricsCache
from deadwax.lyrics.lrclib import Kind, LrclibClient
from deadwax.resolve.musicbrainz import RateLimiter
from deadwax.snapshot import manifest
from deadwax.snapshot.manifest import Manifest, Track
from deadwax.snapshot.transport import SpotifyError

if TYPE_CHECKING:
    from collections.abc import Iterator

T0 = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)

#: What the shell reads from every file here: one second of silence.
SILENT_LENGTH = runner.file_length(SILENT_OPUS) or 0.0

#: Invented songs: ISRC, title, artists, album, and the file's length, which is
#: its fixture's. Every row says 170 s, far from each, so a lookup sent with the
#: row's duration is a 404 from the double as it would be from LRCLIB.
SONGS = {
    "QZAAA2600001": (
        "Paper Lanterns",
        ("The Quiet Engines", "Mira Vantablue"),
        "Harbour Lights",
        201.0,
    ),
    "QZAAA2600002": ("Glass Orchard", ("Mira Vantablue",), "Seasons Under Glass", 187.0),
    "QZAAA2600003": ("Interlude for Ferries", ("The Quiet Engines",), "Harbour Lights", 94.0),
}
ROW_DURATION_MS = 170_000

type Songs = dict[str, tuple[str, tuple[str, ...], str, float]]


class Library:
    """A home with one manifest naming every song in :data:`SONGS`, and their files."""

    def __init__(self, root: Path, songs: Songs = SONGS) -> None:
        self.home = root / "home"
        self.library = root / "library"
        self.manifests = self.home / "manifests"
        self.cache_path = self.home / "cache" / "lyrics.sqlite"
        self.lengths: dict[str, float] = {}
        self.paths: dict[str, Path] = {}
        tracks: list[Track] = []
        for position, (isrc, (title, artists, album, length)) in enumerate(songs.items()):
            self.file(isrc, title, artists[0], length)
            tracks.append(self.track(position, isrc, title, artists, album))
        manifest.write(
            self.manifests / "harbour.json", Manifest("Harbour", None, None, None, tuple(tracks))
        )

    @staticmethod
    def track(position: int, isrc: str, title: str, artists: tuple[str, ...], album: str) -> Track:
        return Track(position, isrc, None, title, artists, album, artists[0], ROW_DURATION_MS, None)

    def file(self, key: str, title: str, artist: str, length: float) -> Path:
        path = self.library / artist / f"{title} [{key}].opus"
        path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(SILENT_OPUS, path)
        self.lengths[key] = length
        self.paths[key] = path
        return path

    def length_of(self, path: Path) -> float | None:
        return next(length for key, length in self.lengths.items() if self.paths[key] == path)

    def run(
        self,
        fake: FakeLrclib,
        *,
        at: datetime = T0,
        limit: int | None = None,
        write: bool = False,
    ) -> runner.Summary:
        asker = LrclibClient(fake, limiter=RateLimiter(0.0))
        with LyricsCache.open(self.cache_path) as cache:
            return runner.run(
                library_root=self.library,
                manifests=sorted(self.manifests.glob("*.json")),
                cache=cache,
                client=asker,
                limit=limit,
                write=write,
                length_of=self.length_of,
                now=lambda: at,
            )

    def kept(self, key: str) -> Kept | None:
        with LyricsCache.open(self.cache_path) as cache:
            return cache.get(key)

    def snapshot(self) -> dict[Path, str]:
        files = [*self.library.rglob("*"), *self.manifests.rglob("*")]
        return {p: hashlib.sha256(p.read_bytes()).hexdigest() for p in files if p.is_file()}


@pytest.fixture
def world(tmp_path: Path) -> Library:
    return Library(tmp_path)


ANSWERS = {
    "Paper Lanterns": fixture("timed"),
    "Glass Orchard": fixture("plain"),
    "Interlude for Ferries": fixture("instrumental"),
}


def test_an_exact_match_with_timed_lyrics_is_kept_and_not_asked_again(world: Library) -> None:
    fake = FakeLrclib(dict(ANSWERS))

    world.run(fake)

    kept = world.kept("QZAAA2600001")
    assert kept is not None
    assert kept.answer.kind is Kind.TIMED
    assert kept.answer.text == fixture("timed")["syncedLyrics"]
    assert kept.answer.lrclib_id == 4242001
    asked = fake.query(fake.titles().index("Paper Lanterns"))
    # The first credited artist, the row's album, and the file's length, not the row's 170.
    assert asked == {
        "track_name": "Paper Lanterns",
        "artist_name": "The Quiet Engines",
        "album_name": "Harbour Lights",
        "duration": "201",
    }

    again = FakeLrclib(dict(ANSWERS))
    world.run(again, at=T0 + timedelta(days=400))
    assert "Paper Lanterns" not in again.titles()


def test_untimed_lyrics_are_kept_as_plain(world: Library) -> None:
    world.run(FakeLrclib(dict(ANSWERS)))

    kept = world.kept("QZAAA2600002")
    assert kept is not None
    assert kept.answer.kind is Kind.PLAIN
    assert kept.answer.text == fixture("plain")["plainLyrics"]


def test_an_instrumental_is_kept_as_one_and_not_asked_within_30_days(world: Library) -> None:
    world.run(FakeLrclib(dict(ANSWERS)))

    kept = world.kept("QZAAA2600003")
    assert kept is not None
    assert kept.answer.kind is Kind.INSTRUMENTAL
    assert kept.answer.text is None

    within = FakeLrclib(dict(ANSWERS))
    world.run(within, at=T0 + timedelta(days=29))
    assert within.asked == []


def test_a_stamp_with_no_time_zone_is_read_as_utc(world: Library) -> None:
    world.run(FakeLrclib(dict(ANSWERS)))
    naive = (T0 - timedelta(days=1)).replace(tzinfo=None).isoformat()
    with sqlite3.connect(world.cache_path) as connection:
        connection.execute("UPDATE answers SET asked_at = ?", (naive,))
    connection.close()

    within = FakeLrclib(dict(ANSWERS))
    world.run(within)

    assert within.asked == []


def test_the_duration_asked_is_the_file_s_not_the_row_s(world: Library) -> None:
    path = world.manifests / "harbour.json"
    document = manifest.read(path)
    rows = tuple(
        replace(track, duration_ms=187_000) if track.title == "Paper Lanterns" else track
        for track in document.tracks
    )
    manifest.write(path, replace(document, tracks=rows))
    fake = FakeLrclib(dict(ANSWERS))

    world.run(fake)

    assert fake.query(fake.titles().index("Paper Lanterns"))["duration"] == "201"


def test_a_nothing_answer_is_asked_again_only_after_30_days(world: Library) -> None:
    world.run(FakeLrclib())
    kept = [world.kept(key) for key in SONGS]
    assert [k.answer.kind if k else None for k in kept] == [Kind.NOTHING] * len(SONGS)

    within = FakeLrclib()
    world.run(within, at=T0 + timedelta(days=29))
    assert within.asked == []

    after = FakeLrclib()
    world.run(after, at=T0 + timedelta(days=31))
    # Each is looked up and, missing again, searched: two requests a song.
    assert sorted(set(after.titles())) == sorted(title for title, *_ in SONGS.values())
    assert len(after.asked) == 2 * len(SONGS)


def test_a_plain_answer_becomes_a_timed_one(world: Library) -> None:
    world.run(FakeLrclib(dict(ANSWERS)))
    timed_now = {**fixture("timed"), "trackName": "Glass Orchard", "duration": 187.0, "id": 4242099}

    later = FakeLrclib({**ANSWERS, "Glass Orchard": timed_now})
    world.run(later, at=T0 + timedelta(days=31))

    assert "Glass Orchard" in later.titles()
    kept = world.kept("QZAAA2600002")
    assert kept is not None
    assert kept.answer.kind is Kind.TIMED
    assert kept.answer.lrclib_id == 4242099
    assert kept.asked_at == T0 + timedelta(days=31)


def test_a_replaced_file_is_asked_afresh_at_its_new_length(world: Library) -> None:
    world.run(FakeLrclib(dict(ANSWERS)))
    world.lengths["QZAAA2600001"] = 230.0
    recut = {**fixture("timed"), "duration": 230.0, "id": 4242098}

    fake = FakeLrclib({**ANSWERS, "Paper Lanterns": recut})
    world.run(fake, at=T0 + timedelta(days=1))

    assert fake.titles() == ["Paper Lanterns"]
    assert fake.query(0)["duration"] == "230"
    kept = world.kept("QZAAA2600001")
    assert kept is not None
    assert (kept.answer.lrclib_id, kept.duration) == (4242098, 230)


# --- A length LRCLIB is not asked about (#221) ---------------------------------

#: An invented hour-long mix, as long as the one on the deployment LRCLIB refused.
#: Its artist sorts first, so it is the first song due.
HOUR_KEY = "QZAAA2600020"
HOUR_LENGTH = 4369.0


def hour_long(length: float = HOUR_LENGTH) -> Songs:
    return {HOUR_KEY: ("Part 2", ("1 Hour of Quiet Engines",), "Long Mixes", length)}


@pytest.fixture
def hour(tmp_path: Path) -> Library:
    return Library(tmp_path, {**hour_long(), "QZAAA2600002": SONGS["QZAAA2600002"]})


def kept_at(world: Library, key: str) -> tuple[Kind, int] | None:
    kept = world.kept(key)
    return None if kept is None else (kept.answer.kind, kept.duration)


def test_a_song_longer_than_an_hour_is_kept_as_nothing_without_a_request(
    hour: Library, caplog: pytest.LogCaptureFixture
) -> None:
    fake = FakeLrclib(dict(ANSWERS))

    with caplog.at_level(logging.INFO, logger="deadwax.lyrics"):
        summary = hour.run(fake)

    assert fake.titles() == ["Glass Orchard"]
    assert kept_at(hour, HOUR_KEY) == (Kind.NOTHING, 4369)
    assert summary.stopped is None
    assert summary.asked == 1
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert "1 nothing (50%)" in runner.coverage_line(summary)


def test_a_song_longer_than_an_hour_takes_no_limit_slot(hour: Library) -> None:
    assert next(iter(layout.index(hour.library))) == HOUR_KEY
    first, second = FakeLrclib(dict(ANSWERS)), FakeLrclib(dict(ANSWERS))

    hour.run(first, limit=1)
    hour.run(second, limit=1, at=T0 + timedelta(minutes=5))

    assert first.titles() == ["Glass Orchard"]
    assert second.asked == []


@pytest.mark.parametrize("length", [3600.0, 3600.4, 0.6])
def test_a_song_within_lrclib_s_bound_at_its_rounded_length_is_asked(
    tmp_path: Path, length: float
) -> None:
    world = Library(tmp_path, hour_long(length))
    asked = round(length)
    fake = FakeLrclib({"Part 2": {**fixture("timed"), "duration": float(asked)}})

    world.run(fake)

    assert [fake.query(i)["duration"] for i in range(len(fake.asked))] == [str(asked)]
    assert kept_at(world, HOUR_KEY) == (Kind.TIMED, asked)


@pytest.mark.parametrize("length", [3600.6, 3601.0, 0.4])
def test_a_song_outside_lrclib_s_bound_at_its_rounded_length_is_not_asked(
    tmp_path: Path, length: float
) -> None:
    world = Library(tmp_path, hour_long(length))
    fake = FakeLrclib()

    world.run(fake)

    assert fake.asked == []
    assert kept_at(world, HOUR_KEY) == (Kind.NOTHING, round(length))


# 3602 s and 3600 s sit within the cache's two seconds, but that nothing was never asked.
@pytest.mark.parametrize(("before", "cut"), [(HOUR_LENGTH, 200.0), (3602.0, 3600.0)])
def test_a_shorter_cut_replacing_an_over_long_file_is_asked(
    tmp_path: Path, before: float, cut: float
) -> None:
    world = Library(tmp_path, hour_long(before))
    world.run(FakeLrclib())
    world.lengths[HOUR_KEY] = cut
    fake = FakeLrclib()

    world.run(fake, at=T0 + timedelta(days=1))

    assert fake.titles() == ["Part 2", "Part 2"]
    assert fake.query(0)["duration"] == str(round(cut))
    assert kept_at(world, HOUR_KEY) == (Kind.NOTHING, round(cut))


def test_a_landed_song_longer_than_an_hour_is_kept_as_nothing_without_a_request(
    hour: Library,
) -> None:
    fake = FakeLrclib()
    title, artists, album, _ = hour_long()[HOUR_KEY]
    with LyricsCache.open(hour.cache_path) as cache:
        said = runner.land(
            hour.paths[HOUR_KEY],
            HOUR_KEY,
            Library.track(0, HOUR_KEY, title, artists, album),
            cache=cache,
            client=LrclibClient(fake, limiter=RateLimiter(0.0)),
            length_of=hour.length_of,
            now=lambda: T0,
        )

    assert fake.asked == []
    assert said == "no lyrics written; LRCLIB's answer: nothing"
    assert kept_at(hour, HOUR_KEY) == (Kind.NOTHING, 4369)


#: A song the exact lookup misses, its file 240 s long; ``search.json`` holds its candidates.
LIGHTHOUSE_KEY = "QZAAA2600010"
LIGHTHOUSE: Songs = {
    LIGHTHOUSE_KEY: ("Lighthouse Static", ("Orla Fenwick", "Dune Aerials"), "Static Coast", 240.0)
}


@pytest.fixture
def lighthouse(tmp_path: Path) -> Library:
    return Library(tmp_path, LIGHTHOUSE)


def searching(*ids: int) -> FakeLrclib:
    return FakeLrclib(searches={"Lighthouse Static": [candidate(i) for i in ids]})


def test_a_miss_is_searched_once_and_a_match_at_the_file_s_length_is_accepted(
    lighthouse: Library,
) -> None:
    # One second longer than the file, its names in another case.
    fake = searching(4242104)

    lighthouse.run(fake)

    kept = lighthouse.kept(LIGHTHOUSE_KEY)
    assert kept is not None
    assert kept.answer.kind is Kind.TIMED
    assert kept.answer.text == candidate(4242104)["syncedLyrics"]
    assert kept.answer.lrclib_id == 4242104
    assert fake.titles() == ["Lighthouse Static", "Lighthouse Static"]
    assert [fake.is_search(i) for i in range(2)] == [False, True]


def test_plain_words_are_kept_over_a_lower_id_instrumental_flag(lighthouse: Library) -> None:
    lighthouse.run(searching(4242100, 4242103))

    kept = lighthouse.kept(LIGHTHOUSE_KEY)
    assert kept is not None
    assert kept.answer.kind is Kind.PLAIN
    assert kept.answer.lrclib_id == 4242103


@pytest.mark.parametrize(
    "refused",
    [
        pytest.param(4242102, id="five-seconds-shorter"),
        pytest.param(4242101, id="another-artist"),
    ],
)
def test_a_search_candidate_at_another_length_or_by_another_artist_is_refused(
    lighthouse: Library, refused: int
) -> None:
    lighthouse.run(searching(refused))

    kept = lighthouse.kept(LIGHTHOUSE_KEY)
    assert kept is not None
    assert kept.answer == lrclib.NOTHING


def test_a_timed_candidate_is_taken_before_a_plain_one(lighthouse: Library) -> None:
    # The plain one has the lower id; the timed one is taken all the same.
    lighthouse.run(searching(4242103, 4242104))

    kept = lighthouse.kept(LIGHTHOUSE_KEY)
    assert kept is not None
    assert kept.answer.kind is Kind.TIMED
    assert kept.answer.lrclib_id == 4242104


def test_a_refused_search_ends_the_pass_and_is_never_an_answer(lighthouse: Library) -> None:
    summary = lighthouse.run(FakeLrclib(failing={2: 429}))

    assert summary.stopped is not None and "429" in summary.stopped
    assert lighthouse.kept(LIGHTHOUSE_KEY) is None


def test_a_file_no_manifest_names_is_skipped_and_counted(world: Library) -> None:
    world.file("QZAAA2600099", "Unlisted Tide", "Nobody Named", 150.0)
    fake = FakeLrclib(dict(ANSWERS))

    summary = world.run(fake)

    assert "Unlisted Tide" not in fake.titles()
    assert summary.skipped == 1
    assert "1 file(s) no manifest names" in runner.coverage_line(summary)


def test_the_coverage_line_counts_every_song(world: Library) -> None:
    summary = world.run(FakeLrclib(dict(ANSWERS)), limit=2)

    assert runner.coverage_line(summary) == (
        "3 song(s): 0 timed (0%), 1 plain (33%), 1 instrumental (33%), 0 nothing (0%), "
        "1 not asked yet (33%); 0 file(s) no manifest names"
    )


#: Five songs, one for each bucket of the coverage line.
FIVE: Songs = {
    **SONGS,
    "QZAAA2600004": ("Unknown Shoreline", ("Mira Vantablue",), "Seasons Under Glass", 175.0),
    "QZAAA2600005": ("Breakwater Hum", ("The Quiet Engines",), "Harbour Lights", 160.0),
}


def test_the_coverage_line_gives_each_of_the_five_its_count_and_share(tmp_path: Path) -> None:
    five = Library(tmp_path, FIVE)
    # Unknown Shoreline is a 404 searched to nothing; Breakwater Hum's request
    # fails, so nothing is kept for it and it counts as not asked yet.
    fake = FakeLrclib({**ANSWERS, "Breakwater Hum": 500})

    summary = five.run(fake)

    assert summary.stopped is None
    assert runner.coverage_line(summary) == (
        "5 song(s): 1 timed (20%), 1 plain (20%), 1 instrumental (20%), 1 nothing (20%), "
        "1 not asked yet (20%); 0 file(s) no manifest names"
    )


#: Three hundred invented songs, none asked yet.
THREE_HUNDRED: Songs = {
    f"QZAAA2602{n:03d}": (f"Shoal Song {n:03d}", ("Harbour Choir",), "Three Hundred Shoals", 201.0)
    for n in range(1, 301)
}


class LogAtFirstRequest(FakeLrclib):
    """A double noting what the runner had logged when the first request reached it."""

    def __init__(self) -> None:
        super().__init__({title: fixture("timed") for title, *_ in THREE_HUNDRED.values()})
        self.logged: list[str] = []
        self.log_then: list[str] | None = None

    def request_json(self, method: str, url: str) -> object:
        if self.log_then is None:
            self.log_then = list(self.logged)
        return super().request_json(method, url)


class _Notes(logging.Handler):
    def __init__(self, into: list[str]) -> None:
        super().__init__(logging.INFO)
        self.into = into

    def emit(self, record: logging.LogRecord) -> None:
        self.into.append(record.getMessage())


def test_the_pass_says_its_cost_before_the_first_request_and_can_be_limited(
    tmp_path: Path,
) -> None:
    library = Library(tmp_path, THREE_HUNDRED)
    fake = LogAtFirstRequest()
    # A handler of its own: what the shell's logging setup or caplog does with
    # propagation elsewhere in the session must not decide this test.
    log = logging.getLogger(runner.__name__)
    notes = _Notes(fake.logged)
    level = log.level
    log.addHandler(notes)
    log.setLevel(logging.INFO)
    try:
        summary = library.run(fake, limit=50)
    finally:
        log.removeHandler(notes)
        log.setLevel(level)

    assert fake.log_then is not None
    cost = [line for line in fake.log_then if "to ask LRCLIB" in line]
    assert cost == [
        "50 song(s) to ask LRCLIB, between 50s and 1m 40s of requests, a miss costing a search"
        " (reading the files is not counted)"
    ]
    assert summary.asked == 50
    assert len({fake.query(i)["track_name"] for i in range(len(fake.asked))}) == 50
    assert summary.coverage[runner.NOT_ASKED] == 250


def test_a_refusal_ends_the_pass_and_is_never_an_answer(world: Library) -> None:
    fake = FakeLrclib({**ANSWERS, "Interlude for Ferries": 429})

    summary = world.run(fake)

    # The library is walked in path order: Mira Vantablue's song, then the Engines'.
    assert fake.titles() == ["Glass Orchard", "Interlude for Ferries"]
    assert summary.stopped is not None
    assert world.kept("QZAAA2600003") is None


#: Forty invented songs, each with timed lyrics at its file's length, in path order.
FORTY: Songs = {
    f"QZAAA26001{n:02d}": (f"Tide Song {n:02d}", ("Harbour Choir",), "Forty Tides", 201.0)
    for n in range(1, 41)
}
FORTY_ANSWERS = {title: {**fixture("timed"), "trackName": title} for title, *_ in FORTY.values()}


@pytest.fixture
def forty(tmp_path: Path) -> Library:
    return Library(tmp_path, FORTY)


def answered(world: Library) -> list[str]:
    return [key for key in FORTY if world.kept(key) is not None]


@pytest.mark.parametrize("status", [429, 403])
def test_a_refusal_on_the_eleventh_request_ends_the_pass_and_waits_an_hour(
    forty: Library, status: int
) -> None:
    fake = FakeLrclib(dict(FORTY_ANSWERS), failing={11: status})

    summary = forty.run(fake)

    assert len(fake.asked) == 11
    assert summary.stopped is not None and str(status) in summary.stopped
    assert "2026-11-29 13:00:00 UTC" in summary.stopped
    first_ten = fake.titles()[:10]
    # The eleventh song has no answer: the refusal is not one.
    assert {FORTY[key][0] for key in answered(forty)} == set(first_ten)

    within = FakeLrclib(dict(FORTY_ANSWERS))
    waiting = forty.run(within, at=T0 + timedelta(minutes=59))
    assert within.asked == []
    assert waiting.wait_until == T0 + timedelta(hours=1)

    after = FakeLrclib(dict(FORTY_ANSWERS))
    forty.run(after, at=T0 + timedelta(minutes=61))
    assert sorted(after.titles()) == sorted(t for t, *_ in FORTY.values() if t not in first_ten)
    assert len(answered(forty)) == 40
    with LyricsCache.open(forty.cache_path) as cache:
        assert cache.refusal() is None


def test_a_refusal_s_retry_after_is_logged_and_honoured_when_longer(forty: Library) -> None:
    fake = FakeLrclib(dict(FORTY_ANSWERS), failing={1: 429}, retry_after=7200.0)

    summary = forty.run(fake)

    assert summary.stopped is not None and "Retry-After 7200s" in summary.stopped
    later = FakeLrclib(dict(FORTY_ANSWERS))
    assert forty.run(later, at=T0 + timedelta(minutes=119)).wait_until == T0 + timedelta(hours=2)
    assert later.asked == []


def test_a_two_hour_retry_after_through_the_real_transport_is_honoured(forty: Library) -> None:
    with LyricsCache.open(forty.cache_path) as cache:
        summary = runner.run(
            library_root=forty.library,
            manifests=sorted(forty.manifests.glob("*.json")),
            cache=cache,
            client=LrclibClient(
                lrclib.transport(OneAnswerOpener(429, retry_after="7200")),
                limiter=RateLimiter(0.0),
            ),
            length_of=forty.length_of,
            now=lambda: T0,
        )

    assert summary.stopped is not None and "Retry-After 7200s" in summary.stopped
    later = FakeLrclib(dict(FORTY_ANSWERS))
    assert forty.run(later, at=T0 + timedelta(minutes=119)).wait_until == T0 + timedelta(hours=2)
    assert later.asked == []


def test_failures_after_the_wait_keep_the_refusal_so_the_next_one_doubles(forty: Library) -> None:
    forty.run(FakeLrclib(dict(FORTY_ANSWERS), failing={1: 429}))
    after = T0 + timedelta(minutes=61)

    failing = FakeLrclib(dict(FORTY_ANSWERS), failing=dict.fromkeys(range(1, 6), 500))
    assert forty.run(failing, at=after).stopped is not None
    with LyricsCache.open(forty.cache_path) as cache:
        assert cache.refusal() is not None

    forty.run(FakeLrclib(dict(FORTY_ANSWERS), failing={1: 429}), at=after)
    with LyricsCache.open(forty.cache_path) as cache:
        refusal = cache.refusal()
    assert refusal is not None and refusal.wait == timedelta(hours=2)


def test_a_second_refusal_with_no_answer_between_doubles_the_wait(forty: Library) -> None:
    forty.run(FakeLrclib(dict(FORTY_ANSWERS), failing={1: 429}))
    again = T0 + timedelta(hours=1, minutes=1)

    forty.run(FakeLrclib(dict(FORTY_ANSWERS), failing={1: 429}), at=again)

    within = FakeLrclib(dict(FORTY_ANSWERS))
    assert forty.run(within, at=again + timedelta(hours=1, minutes=59)).wait_until == (
        again + timedelta(hours=2)
    )
    assert within.asked == []


TIMEOUT = SpotifyError("https://lrclib.net/api/get failed mid-request: timed out")


def test_five_failures_in_a_row_end_the_pass_and_none_is_kept(forty: Library) -> None:
    fake = FakeLrclib(dict(FORTY_ANSWERS), failing={3: 500, 4: TIMEOUT, 5: 418, 6: 503, 7: 302})

    summary = forty.run(fake)

    assert len(fake.asked) == 7
    assert summary.stopped is not None and "5 requests in a row failed" in summary.stopped
    failed = set(fake.titles()[2:7])
    assert not [k for k in answered(forty) if FORTY[k][0] in failed]
    assert len(answered(forty)) == 2
    with LyricsCache.open(forty.cache_path) as cache:
        assert cache.refusal() is None


def test_an_answer_between_failures_starts_the_count_again(forty: Library) -> None:
    fake = FakeLrclib(dict(FORTY_ANSWERS), failing={n: 500 for n in (1, 2, 3, 4, 6, 7, 8, 9)})

    summary = forty.run(fake)

    assert summary.stopped is None
    assert len(fake.asked) == 40


def lyric_written(path: Path) -> bool:
    fields = tagging.read_fields(path, ("lyrics",))
    return fields is not None and bool(fields.get("lyrics"))


def test_what_was_kept_is_written_even_when_the_asking_stopped(forty: Library) -> None:
    forty.run(FakeLrclib(dict(FORTY_ANSWERS)), limit=5)
    fake = FakeLrclib(dict(FORTY_ANSWERS), failing={4: 429})

    summary = forty.run(fake, at=T0 + timedelta(minutes=1), write=True)

    assert summary.stopped is not None and "429" in summary.stopped
    # Five kept before this run, three during it, the fourth request refused.
    written = [key for key, path in forty.paths.items() if lyric_written(path)]
    assert written == list(FORTY)[:8]
    assert summary.written[Kind.TIMED] == 8


def test_a_pass_that_waits_out_a_refusal_still_writes_what_was_kept(forty: Library) -> None:
    forty.run(FakeLrclib(dict(FORTY_ANSWERS)), limit=5)
    with LyricsCache.open(forty.cache_path) as cache:
        refusal = cache.refuse(T0, retry_after=None)
    fake = FakeLrclib(dict(FORTY_ANSWERS))

    summary = forty.run(fake, at=T0 + timedelta(minutes=1), write=True)

    assert fake.asked == []
    assert summary.wait_until == refusal.until
    assert [key for key, path in forty.paths.items() if lyric_written(path)] == list(FORTY)[:5]


# --- A refusal another asker records mid-pass (#220) ----------------------------


def refused_elsewhere(world: Library, at: datetime) -> None:
    """Record a refusal at ``at`` through a connection of its own, as acquire --watch does."""
    with LyricsCache.open(world.cache_path) as cache:
        cache.refuse(at, retry_after=None)


def test_a_refusal_recorded_mid_pass_stops_the_pass_before_its_next_song(
    forty: Library,
) -> None:
    fake = FakeLrclib(dict(FORTY_ANSWERS), meanwhile={3: lambda: refused_elsewhere(forty, T0)})

    summary = forty.run(fake)

    assert len(fake.asked) == 3
    assert summary.asked == 3
    assert summary.stopped is not None and "2026-11-29 13:00:00 UTC" in summary.stopped
    # The request in flight when the refusal was recorded was answered and kept.
    assert {FORTY[key][0] for key in answered(forty)} == set(fake.titles())
    with LyricsCache.open(forty.cache_path) as cache:
        refusal = cache.refusal()
    # Nor did that answer clear a refusal the pass had not seen before asking.
    assert refusal is not None and refusal.until == T0 + timedelta(hours=1)


def test_an_answer_does_not_clear_a_refusal_recorded_over_an_expired_one(
    forty: Library,
) -> None:
    with LyricsCache.open(forty.cache_path) as cache:
        cache.refuse(T0 - timedelta(hours=3), retry_after=None)
    fake = FakeLrclib(dict(FORTY_ANSWERS), meanwhile={1: lambda: refused_elsewhere(forty, T0)})

    summary = forty.run(fake)

    assert len(fake.asked) == 1
    assert summary.stopped is not None
    with LyricsCache.open(forty.cache_path) as cache:
        refusal = cache.refusal()
    assert refusal is not None and refusal.refused_at == T0 and refusal.until > T0
    assert summary.stopped.endswith(f"before {runner.when(refusal.until)}")


def test_a_pass_with_write_still_writes_after_a_refusal_recorded_mid_pass(
    forty: Library,
) -> None:
    fake = FakeLrclib(dict(FORTY_ANSWERS), meanwhile={3: lambda: refused_elsewhere(forty, T0)})

    summary = forty.run(fake, write=True)

    assert len(fake.asked) == 3
    assert summary.stopped is not None
    assert [key for key, path in forty.paths.items() if lyric_written(path)] == list(FORTY)[:3]
    assert summary.written[Kind.TIMED] == 3


def test_a_refusal_recorded_mid_pass_whose_time_has_passed_does_not_stop_it(
    forty: Library,
) -> None:
    long_ago = T0 - timedelta(hours=2)
    fake = FakeLrclib(
        dict(FORTY_ANSWERS), meanwhile={3: lambda: refused_elsewhere(forty, long_ago)}
    )

    summary = forty.run(fake)

    assert summary.stopped is None
    assert len(fake.asked) == 40
    assert len(answered(forty)) == 40
    with LyricsCache.open(forty.cache_path) as cache:
        assert cache.refusal() is None


def test_an_unreadable_refusal_recorded_mid_pass_stops_every_request(forty: Library) -> None:
    def garbled() -> None:
        with sqlite3.connect(forty.cache_path) as connection:
            connection.execute(
                "INSERT INTO refusal (one, refused_at, until, wait_seconds) "
                "VALUES (1, 'not a time', 'not a time', 3600)"
            )
        connection.close()

    fake = FakeLrclib(dict(FORTY_ANSWERS), meanwhile={3: garbled})

    with pytest.raises(CacheError, match="refusal"):
        forty.run(fake)

    assert len(fake.asked) == 3
    assert len(answered(forty)) == 3


# --- One landed song, as acquire --watch asks (#209) ----------------------------


def land(world: Library, key: str, fake: FakeLrclib, at: datetime = T0) -> str:
    title, artists, album, _ = SONGS[key]
    with LyricsCache.open(world.cache_path) as cache:
        return runner.land(
            world.paths[key],
            key,
            Library.track(0, key, title, artists, album),
            cache=cache,
            client=LrclibClient(fake, limiter=RateLimiter(0.0)),
            length_of=world.length_of,
            now=lambda: at,
        )


def test_a_landed_song_is_asked_with_its_row_at_its_length_and_written(world: Library) -> None:
    fake = FakeLrclib(dict(ANSWERS))

    said = land(world, "QZAAA2600001", fake)

    assert fake.titles() == ["Paper Lanterns"]
    assert fake.query(0)["duration"] == "201"
    assert lyric_written(world.paths["QZAAA2600001"])
    assert said.startswith("lyrics written")
    # Only the landed file: the pass's other songs are not asked about.
    assert not lyric_written(world.paths["QZAAA2600002"])


def test_a_landed_song_before_a_refusal_s_time_is_not_asked(world: Library) -> None:
    with LyricsCache.open(world.cache_path) as cache:
        cache.refuse(T0, retry_after=None)
    fake = FakeLrclib(dict(ANSWERS))

    said = land(world, "QZAAA2600001", fake, at=T0 + timedelta(minutes=1))

    assert fake.asked == []
    assert "not asked" in said
    assert not lyric_written(world.paths["QZAAA2600001"])


def test_a_landed_song_s_kept_answer_is_written_during_a_refusal(world: Library) -> None:
    land(world, "QZAAA2600001", FakeLrclib(dict(ANSWERS)))
    with LyricsCache.open(world.cache_path) as cache:
        cache.refuse(T0, retry_after=None)
    # A re-download: the same length, no lyric in the file.
    shutil.copy(SILENT_OPUS, world.paths["QZAAA2600001"])
    fake = FakeLrclib(dict(ANSWERS))

    said = land(world, "QZAAA2600001", fake, at=T0 + timedelta(minutes=1))

    assert fake.asked == []
    assert lyric_written(world.paths["QZAAA2600001"])
    assert said.startswith("lyrics written")


# --- Through the shell --------------------------------------------------------


@pytest.fixture
def shell(world: Library, monkeypatch: pytest.MonkeyPatch) -> FakeLrclib:
    """``deadwax lyrics`` in ``world``'s home, its transport the double.

    The shell reads each file's real length, and every file here is the same
    silence, so the double's records are given that length.
    """
    return wire_shell(world, monkeypatch)


def wire_shell(world: Library, monkeypatch: pytest.MonkeyPatch) -> FakeLrclib:
    fake = FakeLrclib(
        {title: {**record, "duration": SILENT_LENGTH} for title, record in ANSWERS.items()}
    )
    monkeypatch.setenv("DEADWAX_HOME", str(world.home))
    monkeypatch.setenv("DEADWAX_LIBRARY_ROOT", str(world.library))
    # A write asks Navidrome to scan; an ambient server must never be the one asked.
    for variable in NAVIDROME:
        monkeypatch.delenv(variable, raising=False)

    def transport(opener: object = None) -> FakeLrclib:
        return fake

    monkeypatch.setattr(lrclib, "transport", transport)
    monkeypatch.setattr(lrclib, "MIN_REQUEST_INTERVAL_SECONDS", 0.0)
    return fake


#: No paths named: the defaults are read from DEADWAX_HOME each time main()
#: builds its parser, so the cache lands at home.LYRICS_CACHE under the home.
ARGV = ["lyrics"]


def test_the_command_asks_with_the_file_s_own_length_and_keeps_the_answers(
    world: Library, shell: FakeLrclib, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("INFO")

    assert main(ARGV) == EXIT_OK

    assert sorted(shell.titles()) == sorted(t for t, *_ in SONGS.values())
    # The fixture's silence is the length asked, not the rows' 170 s.
    assert {shell.query(i)["duration"] for i in range(3)} == {str(round(SILENT_LENGTH))}
    kept = world.kept("QZAAA2600001")
    assert kept is not None and kept.answer.kind is Kind.TIMED
    assert "3 song(s) to ask LRCLIB, between 3s and 6s of requests" in caplog.text
    assert "3 song(s): 1 timed" in caplog.text


def test_a_run_before_a_refusal_s_time_asks_nothing_and_says_when_it_may(
    world: Library, shell: FakeLrclib, caplog: pytest.LogCaptureFixture
) -> None:
    with LyricsCache.open(world.cache_path) as cache:
        refusal = cache.refuse(datetime.now(UTC), retry_after=None)

    assert main(ARGV) == EXIT_FAILURE

    assert shell.asked == []
    assert f"may be asked again from {runner.when(refusal.until)}" in caplog.text


def test_the_switch_turns_it_off_before_any_request(
    world: Library, shell: FakeLrclib, caplog: pytest.LogCaptureFixture
) -> None:
    config = world.home / "deadwax.toml"
    config.write_text("[features]\nlyrics = false\n")

    assert main(ARGV) == EXIT_FAILURE

    assert shell.asked == []
    assert f"lyrics = false in {config.absolute()}" in caplog.text
    assert not world.cache_path.exists()


def git(home: Path, *args: str) -> str:
    identity = ("-c", "user.name=Test", "-c", "user.email=test@example.invalid")
    return subprocess.run(
        ["git", "-C", str(home), *identity, *args], check=True, capture_output=True, text=True
    ).stdout


def everything_but_the_cache(world: Library) -> dict[Path, str]:
    """Every file of the library and the home, git's own, the lyrics cache and its pace apart."""
    files = [*world.library.rglob("*"), *world.home.rglob("*")]
    return {
        path: hashlib.sha256(path.read_bytes()).hexdigest()
        for path in files
        if path.is_file()
        and ".git" not in path.relative_to(path.anchor).parts
        and path not in {world.cache_path, pace.beside(world.cache_path)}
    }


#: Every way a pass can end: argv after ``lyrics``, the double's failing requests,
#: whether a refusal still holds, and the exit code.
OUTCOMES = [
    pytest.param([], {}, False, EXIT_OK, id="every-song-answered"),
    pytest.param(["--limit", "2"], {}, False, EXIT_OK, id="limited"),
    pytest.param([], {1: 500}, False, EXIT_OK, id="one-failure"),
    pytest.param([], {2: 429}, False, EXIT_FAILURE, id="refused"),
    pytest.param([], dict.fromkeys(range(1, 6), 500), False, EXIT_FAILURE, id="five-failures"),
    pytest.param([], {}, True, EXIT_FAILURE, id="still-waiting"),
]


def committed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failing: dict[int, int | SpotifyError],
    *,
    refused_before: bool,
) -> tuple[Library, FakeLrclib]:
    """:data:`FIVE` in a home whose manifests are committed, the double failing as told."""
    five = Library(tmp_path, FIVE)
    fake = wire_shell(five, monkeypatch)
    fake.failing = failing
    (five.home / ".gitignore").write_text("cache/\n")
    git(five.home, "init", "-b", "main")
    git(five.home, "config", "deadwax.branch", "main")
    git(five.home, "add", ".gitignore", "manifests")
    git(five.home, "commit", "-m", "the manifests")
    if refused_before:
        with LyricsCache.open(five.cache_path) as cache:
            cache.refuse(datetime.now(UTC), retry_after=None)
    return five, fake


@pytest.mark.parametrize(("argv", "failing", "refused_before", "code"), OUTCOMES)
def test_nothing_but_the_cache_changes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    argv: list[str],
    failing: dict[int, int | SpotifyError],
    refused_before: bool,
    code: int,
) -> None:
    five, fake = committed(tmp_path, monkeypatch, failing, refused_before=refused_before)
    commits = git(five.home, "rev-list", "--all")
    before = everything_but_the_cache(five)

    assert main([*ARGV, *argv]) == code

    assert everything_but_the_cache(five) == before
    assert git(five.home, "rev-list", "--all") == commits
    assert git(five.home, "status", "--porcelain") == ""
    assert five.cache_path.is_file()
    assert bool(fake.asked) is not refused_before


#: The paths a pass opened or listed while :data:`_WATCHING` is set, from
#: Python's audit events. A hook cannot be removed, so it is added once.
_OPENED: list[str] = []
_WATCHING: list[bool] = []
_HOOKED: list[bool] = []
_OPENING_EVENTS = frozenset({"open", "os.scandir", "os.listdir", "sqlite3.connect"})


def _audit(event: str, args: tuple[object, ...]) -> None:
    if _WATCHING and event in _OPENING_EVENTS and args and isinstance(args[0], str | Path):
        _OPENED.append(str(args[0]))


@pytest.fixture
def opened() -> Iterator[list[str]]:
    if not _HOOKED:
        sys.addaudithook(_audit)
        _HOOKED.append(True)
    _OPENED.clear()
    _WATCHING.append(True)
    try:
        yield _OPENED
    finally:
        _WATCHING.clear()


@pytest.mark.parametrize(("argv", "failing", "refused_before", "code"), OUTCOMES)
def test_a_write_changes_no_manifest_commits_nothing_and_opens_no_archive(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    opened: list[str],
    argv: list[str],
    failing: dict[int, int | SpotifyError],
    refused_before: bool,
    code: int,
) -> None:
    five, _ = committed(tmp_path, monkeypatch, failing, refused_before=refused_before)
    archive = tmp_path / "library-archive"
    (archive / "Mira Vantablue").mkdir(parents=True)
    shutil.copy(SILENT_OPUS, archive / "Mira Vantablue" / "Glass Orchard [QZAAA2600002].opus")
    monkeypatch.setenv("DEADWAX_ARCHIVE_ROOT", str(archive))
    commits = git(five.home, "rev-list", "--all")
    manifests = {p: p.read_bytes() for p in five.manifests.rglob("*") if p.is_file()}
    opened.clear()

    assert main([*ARGV, "--write", *argv]) == code

    assert opened, "the audit hook saw nothing, so it proves nothing"
    assert {p: p.read_bytes() for p in five.manifests.rglob("*") if p.is_file()} == manifests
    assert git(five.home, "rev-list", "--all") == commits
    assert git(five.home, "status", "--porcelain") == ""
    assert [path for path in opened if Path(path).is_relative_to(archive)] == []
