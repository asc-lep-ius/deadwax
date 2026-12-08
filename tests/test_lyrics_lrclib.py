"""The LRCLIB client: the exact lookup, the four answers, and one send per request."""

from __future__ import annotations

import dataclasses
import io
import itertools
import json
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from contextlib import contextmanager
from email.message import Message
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from lrclib_double import FakeLrclib, candidate, fixture, spaced

from deadwax.lyrics import lrclib, pace
from deadwax.lyrics.lrclib import Answer, Kind, LrclibClient, LrclibError, Refused, Song
from deadwax.resolve.musicbrainz import RateLimiter
from deadwax.snapshot.transport import USER_AGENT, SpotifyHTTPError

if TYPE_CHECKING:
    from collections.abc import Generator

SONG = Song("Paper Lanterns", "The Quiet Engines", "Harbour Lights", 201)


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0
        self.slept: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += seconds


def at(seconds: int) -> Song:
    """:data:`SONG`, asked at another file length."""
    return dataclasses.replace(SONG, duration=seconds)


def client(fake: FakeLrclib, clock: Clock | None = None) -> LrclibClient:
    clock = clock or Clock()
    return LrclibClient(fake, limiter=RateLimiter(1.0, sleep=clock.sleep, clock=clock))


def test_timed_lyrics_are_a_timed_answer_with_the_text_and_id() -> None:
    fake = FakeLrclib({"Paper Lanterns": fixture("timed")})

    answer = client(fake).get(SONG)

    assert answer.kind is Kind.TIMED
    assert answer.lrclib_id == 4242001
    assert answer.text is not None and answer.text.startswith("[00:12.40] We hung")


def test_lyrics_with_no_timed_lines_are_plain() -> None:
    fake = FakeLrclib({"Paper Lanterns": fixture("plain")})

    answer = client(fake).get(at(187))

    assert answer == Answer(Kind.PLAIN, fixture("plain")["plainLyrics"], 4242002)


def test_synced_text_with_no_time_stamp_is_plain() -> None:
    untimed = {**fixture("timed"), "syncedLyrics": "[ar:Nobody]\nJust words\nNo stamps"}
    fake = FakeLrclib({"Paper Lanterns": untimed})

    assert client(fake).get(SONG) == Answer(Kind.PLAIN, untimed["plainLyrics"], 4242001)


def test_synced_text_with_no_time_stamp_and_no_plain_text_is_kept_as_plain() -> None:
    words = "Just words\nNo stamps"
    untimed = {**fixture("timed"), "syncedLyrics": words, "plainLyrics": None}
    fake = FakeLrclib({"Paper Lanterns": untimed})

    assert client(fake).get(SONG) == Answer(Kind.PLAIN, words, 4242001)


def test_an_instrumental_is_kept_as_one_with_no_text() -> None:
    fake = FakeLrclib({"Paper Lanterns": fixture("instrumental")})

    assert client(fake).get(at(94)) == Answer(Kind.INSTRUMENTAL, None, 4242003)


def test_a_404_is_a_nothing_answer() -> None:
    assert client(FakeLrclib()).get(SONG) == lrclib.NOTHING


def test_a_lyric_over_100_kb_is_nothing() -> None:
    huge = {**fixture("plain"), "plainLyrics": "la " * 40_000}
    fake = FakeLrclib({"Paper Lanterns": huge})

    assert client(fake).get(at(187)).kind is Kind.NOTHING


@pytest.mark.parametrize(
    ("asked", "kind"), [(199, Kind.TIMED), (203, Kind.TIMED), (204, Kind.NOTHING)]
)
def test_the_double_answers_only_within_two_seconds_of_the_record(asked: int, kind: Kind) -> None:
    fake = FakeLrclib({"Paper Lanterns": fixture("timed")})

    assert client(fake).get(at(asked)).kind is kind


@pytest.mark.parametrize("asked", [0, 3601, 4369])
def test_a_length_lrclib_refuses_to_be_asked_is_nothing_with_no_request(asked: int) -> None:
    fake = FakeLrclib({"Paper Lanterns": {**fixture("timed"), "duration": float(asked)}})

    assert client(fake).get(at(asked)) == lrclib.NOTHING
    assert fake.asked == []


@pytest.mark.parametrize("asked", [1, 3600])
def test_a_length_at_either_end_of_lrclib_s_bound_is_asked(asked: int) -> None:
    fake = FakeLrclib({"Paper Lanterns": {**fixture("timed"), "duration": float(asked)}})

    assert client(fake).get(at(asked)).kind is Kind.TIMED
    assert [fake.query(0)["duration"]] == [str(asked)]


@pytest.mark.parametrize("duration", ["0", "3601", "4369"])
def test_the_double_refuses_a_duration_outside_the_bound_as_lrclib_does(duration: str) -> None:
    fake = FakeLrclib()
    url = f"{lrclib.API_ROOT}/get?track_name=Part+2&artist_name=Doomer&duration={duration}"

    with pytest.raises(SpotifyHTTPError) as caught:
        fake.request_json("GET", url)

    assert caught.value.status == 400
    assert json.loads(caught.value.detail)["name"] == "ValidationError"


def test_a_record_without_an_id_is_an_error_not_an_answer() -> None:
    fake = FakeLrclib({"Paper Lanterns": {**fixture("timed"), "id": "x"}})

    with pytest.raises(LrclibError):
        client(fake).get(SONG)


def test_the_exact_lookup_sends_title_first_artist_album_and_duration_encoded() -> None:
    fake = FakeLrclib()
    crafted = Song("Lanterns & Wire?duration=1#", "The Quiet Engines", "Harbour/Lights", 201)

    client(fake).get(crafted)

    assert fake.asked[0].startswith("https://lrclib.net/api/get?")
    assert fake.query(0) == {
        "track_name": "Lanterns & Wire?duration=1#",
        "artist_name": "The Quiet Engines",
        "album_name": "Harbour/Lights",
        "duration": "201",
    }


def test_a_row_with_no_album_leaves_the_album_out() -> None:
    fake = FakeLrclib()

    client(fake).get(Song("Paper Lanterns", "The Quiet Engines", None, 201))

    assert "album_name" not in fake.query(0)


def test_requests_are_a_second_apart() -> None:
    clock = Clock()
    fake = FakeLrclib({"Paper Lanterns": fixture("timed")})
    asker = client(fake, clock)

    asker.get(SONG)
    clock.now += 0.25
    asker.get(SONG)

    assert clock.slept == [0.75]


@pytest.mark.parametrize("status", [429, 401, 403])
def test_a_refusal_is_raised_as_one(status: int) -> None:
    with pytest.raises(Refused) as caught:
        client(FakeLrclib({"Paper Lanterns": status})).get(SONG)

    assert caught.value.status == status


@pytest.mark.parametrize("status", [500, 502, 503])
def test_a_server_error_is_an_error_not_an_answer(status: int) -> None:
    with pytest.raises(LrclibError) as caught:
        client(FakeLrclib({"Paper Lanterns": status})).get(SONG)

    assert not isinstance(caught.value, Refused)


class OneAnswerOpener:
    """An opener whose server answers ``status`` to everything, and counts what was sent."""

    def __init__(self, status: int, retry_after: str | None = None) -> None:
        self.status = status
        self.retry_after = retry_after
        self.sent: list[urllib.request.Request] = []

    def open(self, fullurl: urllib.request.Request, data: None = None, timeout: Any = None) -> Any:
        self.sent.append(fullurl)
        headers = Message()
        if self.retry_after is not None:
            headers["Retry-After"] = self.retry_after
        raise urllib.error.HTTPError(
            fullurl.full_url, self.status, "refused", headers, io.BytesIO(b"{}")
        )


@pytest.mark.parametrize("status", [429, 403, 503])
def test_the_client_as_the_command_builds_it_sends_a_refused_request_once(
    status: int, tmp_path: Path
) -> None:
    opener = OneAnswerOpener(status, retry_after="120")

    with pytest.raises(LrclibError) as caught:
        lrclib.client(tmp_path / "lyrics.sqlite", opener).get(SONG)

    assert len(opener.sent) == 1
    assert isinstance(caught.value, Refused) is (status != 503)


@pytest.mark.parametrize("header", ["120", "7200", "86400"])
def test_a_refusal_carries_its_retry_after_uncapped(header: str, tmp_path: Path) -> None:
    with pytest.raises(Refused) as caught:
        lrclib.client(tmp_path / "lyrics.sqlite", OneAnswerOpener(429, retry_after=header)).get(
            SONG
        )

    # Not the transport's 300 s retry cap: this wait is kept across runs.
    assert caught.value.retry_after == float(header)
    assert f"Retry-After {header}s" in str(caught.value)


class Overlapping:
    """A transport that takes a while to answer and notes when each request started."""

    def __init__(self, clock: Clock) -> None:
        self.clock = clock
        self.started: list[float] = []
        self.in_flight = 0
        self.overlapped = False
        self.guard = threading.Lock()

    def request_json(self, method: str, url: str) -> Any:
        with self.guard:
            self.in_flight += 1
            self.overlapped |= self.in_flight > 1
            self.started.append(self.clock.now)
        time.sleep(0.01)
        with self.guard:
            self.clock.now += 0.3
            self.in_flight -= 1
        return fixture("timed")


def test_requests_from_many_threads_never_overlap_and_start_a_second_apart() -> None:
    clock = Clock()
    transport = Overlapping(clock)
    asker = LrclibClient(transport, limiter=RateLimiter(1.0, sleep=clock.sleep, clock=clock))

    threads = [threading.Thread(target=asker.get, args=(SONG,)) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert not transport.overlapped
    assert len(transport.started) == 8
    gaps = [b - a for a, b in itertools.pairwise(transport.started)]
    assert all(gap >= 1.0 for gap in gaps), gaps


def test_a_request_carries_only_the_user_agent_and_nothing_about_the_owner() -> None:
    opener = OneAnswerOpener(404)
    asker = LrclibClient(lrclib.transport(opener), limiter=RateLimiter(0.0))

    assert asker.get(SONG) == lrclib.NOTHING

    # The exact lookup's 404, then the search: each says only that much.
    assert len(opener.sent) == 2
    fields = [
        set(urllib.parse.parse_qs(urllib.parse.urlsplit(sent.full_url).query))
        for sent in opener.sent
    ]
    assert fields == [
        {"track_name", "artist_name", "album_name", "duration"},
        {"track_name", "artist_name"},
    ]
    for sent in opener.sent:
        assert dict(sent.header_items()) == {
            "User-agent": USER_AGENT,
            "Accept": "application/json",
        }
        assert sent.data is None
    assert USER_AGENT.startswith("deadwax/")


# --- The search, on a miss ----------------------------------------------------

LIGHTHOUSE = Song("Lighthouse Static", "Orla Fenwick", "Static Coast", 240)


def searched(*ids: int) -> FakeLrclib:
    """A double whose exact lookup misses and whose search answers these candidates."""
    return FakeLrclib(searches={"Lighthouse Static": [candidate(i) for i in ids]})


def test_a_miss_is_searched_once_by_title_and_artist_alone() -> None:
    fake = searched(4242103)

    answer = client(fake).get(LIGHTHOUSE)

    assert answer == Answer(Kind.PLAIN, candidate(4242103)["plainLyrics"], 4242103)
    assert len(fake.asked) == 2
    assert fake.asked[1].startswith("https://lrclib.net/api/search?")
    assert fake.query(1) == {"track_name": "Lighthouse Static", "artist_name": "Orla Fenwick"}


def test_an_exact_answer_is_final_and_not_searched() -> None:
    fake = FakeLrclib({"Paper Lanterns": fixture("plain")}, searches={"Paper Lanterns": 500})

    client(fake).get(dataclasses.replace(SONG, duration=187))

    assert len(fake.asked) == 1


def test_a_candidate_one_second_longer_is_taken_under_the_fold() -> None:
    # Its title is lower case with a trailing space, its artist upper case.
    answer = client(searched(4242104)).get(LIGHTHOUSE)

    assert answer.kind is Kind.TIMED
    assert answer.lrclib_id == 4242104


@pytest.mark.parametrize(
    ("ids", "why"),
    [((4242102,), "five seconds shorter"), ((4242101,), "another artist")],
)
def test_a_candidate_at_another_length_or_by_another_artist_is_refused(
    ids: tuple[int, ...], why: str
) -> None:
    assert client(searched(*ids)).get(LIGHTHOUSE) == lrclib.NOTHING, why


def test_an_empty_search_is_nothing() -> None:
    assert client(searched()).get(LIGHTHOUSE) == lrclib.NOTHING


def test_a_timed_candidate_is_taken_before_a_plain_one_with_a_lower_id() -> None:
    answer = client(searched(4242101, 4242102, 4242103, 4242104)).get(LIGHTHOUSE)

    assert answer.kind is Kind.TIMED
    assert answer.lrclib_id == 4242104


def test_among_equals_the_lowest_id_is_taken() -> None:
    later = {**candidate(4242104), "id": 4242199, "syncedLyrics": "[00:01.00] Other words"}
    fake = FakeLrclib(searches={"Lighthouse Static": [later, candidate(4242104)]})

    assert client(fake).get(LIGHTHOUSE).lrclib_id == 4242104


@pytest.mark.parametrize(
    "empty",
    [
        pytest.param({"plainLyrics": "x" * (lrclib.MAX_TEXT_BYTES + 1)}, id="over-the-cap"),
        pytest.param({"plainLyrics": None, "syncedLyrics": None}, id="no-words"),
    ],
)
def test_a_lower_id_candidate_with_no_words_never_beats_one_with_words(
    empty: dict[str, Any],
) -> None:
    nothing = {**candidate(4242103), "id": 4242100, "syncedLyrics": None, **empty}
    fake = FakeLrclib(searches={"Lighthouse Static": [nothing, candidate(4242103)]})

    answer = client(fake).get(LIGHTHOUSE)

    assert answer.kind is Kind.PLAIN
    assert answer.lrclib_id == 4242103


def test_plain_words_are_taken_before_a_lower_id_instrumental_flag() -> None:
    answer = client(searched(4242100, 4242103)).get(LIGHTHOUSE)

    assert answer == Answer(Kind.PLAIN, candidate(4242103)["plainLyrics"], 4242103)


def test_a_timed_candidate_is_taken_before_a_lower_id_instrumental_flag() -> None:
    answer = client(searched(4242100, 4242104)).get(LIGHTHOUSE)

    assert answer.kind is Kind.TIMED
    assert answer.lrclib_id == 4242104


def test_an_instrumental_flag_alone_is_taken() -> None:
    answer = client(searched(4242100)).get(LIGHTHOUSE)

    assert answer == Answer(Kind.INSTRUMENTAL, lrclib_id=4242100)


@pytest.mark.parametrize(
    "empty",
    [
        pytest.param({"plainLyrics": "x" * (lrclib.MAX_TEXT_BYTES + 1)}, id="over-the-cap"),
        pytest.param({"plainLyrics": "   "}, id="blank"),
    ],
)
def test_plain_words_read_as_nothing_never_beat_an_instrumental_flag(
    empty: dict[str, Any],
) -> None:
    hollow = {**candidate(4242103), "id": 4242150, **empty}
    fake = FakeLrclib(searches={"Lighthouse Static": [hollow, candidate(4242100)]})

    assert client(fake).get(LIGHTHOUSE) == Answer(Kind.INSTRUMENTAL, lrclib_id=4242100)


def test_only_candidates_with_no_words_are_nothing() -> None:
    nothing = {**candidate(4242103), "plainLyrics": None}
    fake = FakeLrclib(searches={"Lighthouse Static": [nothing]})

    assert client(fake).get(LIGHTHOUSE) == lrclib.NOTHING


def test_names_are_compared_after_nfkc_case_folding_and_trimming() -> None:
    assert lrclib.fold_name("  ＯＲＬＡ Fenwick\t") == lrclib.fold_name("orla fenwick")
    assert lrclib.fold_name("Straße") == lrclib.fold_name("STRASSE")


def test_a_name_empty_after_folding_matches_nothing() -> None:
    blank = {**candidate(4242103), "trackName": "  "}
    fake = FakeLrclib(searches={"  ": [blank]})

    assert client(fake).get(dataclasses.replace(LIGHTHOUSE, title="  ")) == lrclib.NOTHING


def test_a_malformed_candidate_is_passed_over() -> None:
    no_id = {**candidate(4242104), "id": None}
    no_length = {**candidate(4242104), "duration": None}
    fake = FakeLrclib(
        searches={"Lighthouse Static": ["junk", no_id, no_length, candidate(4242103)]}  # type: ignore[list-item]
    )

    assert client(fake).get(LIGHTHOUSE).lrclib_id == 4242103


def test_a_search_answering_no_list_is_an_error_not_an_answer() -> None:
    fake = FakeLrclib()
    fake.searches["Lighthouse Static"] = 500

    with pytest.raises(LrclibError):
        client(fake).get(LIGHTHOUSE)


@pytest.mark.parametrize("status", [429, 403])
def test_a_refused_search_is_raised_as_a_refusal(status: int) -> None:
    fake = FakeLrclib(failing={2: status})

    with pytest.raises(Refused):
        client(fake).get(LIGHTHOUSE)

    assert len(fake.asked) == 2


def test_the_search_waits_its_turn_on_the_one_limiter() -> None:
    clock = Clock()
    fake = searched(4242104)
    asker = client(fake, clock)

    asker.get(LIGHTHOUSE)
    clock.now += 0.25
    asker.get(LIGHTHOUSE)

    # Each search a second after its lookup; the next lookup a second after that search.
    assert clock.slept == [1.0, 0.75, 1.0]


def test_the_client_as_the_command_builds_it_sends_a_refused_search_once() -> None:
    opener = SearchRefusedOpener()

    with pytest.raises(Refused):
        LrclibClient(lrclib.transport(opener), limiter=RateLimiter(0.0)).get(LIGHTHOUSE)

    assert [urlsplit_path(r.full_url) for r in opener.sent] == ["/api/get", "/api/search"]


class SearchRefusedOpener(OneAnswerOpener):
    """A server that has no such song and refuses the search with a 429."""

    def __init__(self) -> None:
        super().__init__(404)

    def open(self, fullurl: urllib.request.Request, data: None = None, timeout: Any = None) -> Any:
        self.status = 429 if "/search" in fullurl.full_url else 404
        return super().open(fullurl, data, timeout)


def urlsplit_path(url: str) -> str:
    return urllib.parse.urlsplit(url).path


# --- One request at a time from the whole deployment (#219) -------------------

#: An asker in a process of its own: the client as ``deadwax lyrics`` and the
#: watch build it, on LRCLIB's double, sending ``argv[3]`` requests and printing
#: their arrivals once ``argv[4]`` exists, so both start together.
ASKER_PROCESS = """
import json, sys, time
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from lrclib_double import FakeLrclib, fixture
from deadwax.lyrics import lrclib, pace
fake = FakeLrclib({"Paper Lanterns": fixture("timed")}, holding=0.1)
lrclib.transport = lambda opener=None: fake
asker = lrclib.client(Path(sys.argv[2]))
go = Path(sys.argv[4])
while not go.exists():
    time.sleep(0.01)
for _ in range(int(sys.argv[3])):
    asker.get(lrclib.Song("Paper Lanterns", "The Quiet Engines", "Harbour Lights", 201))
print(json.dumps(fake.arrivals))
"""

#: A holder killed mid-turn: it takes the turn, stamps a request, says so, and hangs.
HOLDER_PROCESS = """
import sys, time
from pathlib import Path
from deadwax.lyrics import pace
pacer = pace.SharedPacer(Path(sys.argv[1]), 1.0)
with pacer.turn():
    pacer.wait()
    print("held", flush=True)
    time.sleep(60)
"""

TESTS = Path(__file__).parent


def shared(tmp_path: Path, interval: float, fake: FakeLrclib) -> LrclibClient:
    """A client paced on the file beside ``tmp_path``'s lyrics cache, as another holder."""
    pacer = pace.SharedPacer(pace.beside(tmp_path / "lyrics.sqlite"), interval)
    return LrclibClient(fake, pacer=pacer)


def test_two_processes_asking_send_one_request_a_second_between_them(tmp_path: Path) -> None:
    go = tmp_path / "go"
    argv = [str(TESTS), str(tmp_path / "lyrics.sqlite"), "2", str(go)]
    askers = [
        subprocess.Popen(
            [sys.executable, "-c", ASKER_PROCESS, *argv], stdout=subprocess.PIPE, text=True
        )
        for _ in range(2)
    ]
    go.touch()
    printed = [json.loads(asker.communicate()[0]) for asker in askers]
    arrivals = [(start, end) for each in printed for start, end in each]

    assert all(asker.returncode == 0 for asker in askers)
    assert len(arrivals) == 4
    assert spaced(arrivals, lrclib.MIN_REQUEST_INTERVAL_SECONDS) == []


def test_two_holders_never_overlap_when_a_request_outlasts_the_spacing(tmp_path: Path) -> None:
    fakes = [FakeLrclib({"Paper Lanterns": fixture("timed")}, holding=0.15) for _ in range(2)]
    askers = [shared(tmp_path, 0.05, fake) for fake in fakes]

    def ask(asker: LrclibClient) -> None:
        for _ in range(3):
            asker.get(SONG)

    threads = [threading.Thread(target=ask, args=(asker,)) for asker in askers]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    arrivals = fakes[0].arrivals + fakes[1].arrivals
    assert len(arrivals) == 6
    assert spaced(arrivals, 0.05) == []


def test_a_turn_held_across_a_song_keeps_the_other_holder_out(tmp_path: Path) -> None:
    held, other = FakeLrclib(), FakeLrclib({"Paper Lanterns": fixture("timed")})
    holder, waiting = shared(tmp_path, 0.05, held), shared(tmp_path, 0.05, other)
    thread = threading.Thread(target=waiting.get, args=(SONG,))

    with holder.turn():
        # The miss and its search, the turn taken again for each; the other waits.
        assert holder.get(SONG) == lrclib.NOTHING
        thread.start()
        time.sleep(0.2)
        assert other.asked == []
    thread.join()

    assert len(held.asked) == 2
    assert len(other.asked) == 1
    assert spaced(held.arrivals + other.arrivals, 0.05) == []


def test_a_holder_killed_mid_turn_stalls_the_next_asker_no_longer_than_a_second(
    tmp_path: Path,
) -> None:
    path = pace.beside(tmp_path / "lyrics.sqlite")
    holder = subprocess.Popen(
        [sys.executable, "-c", HOLDER_PROCESS, str(path)], stdout=subprocess.PIPE, text=True
    )
    assert holder.stdout is not None
    assert holder.stdout.readline() == "held\n"
    fake = FakeLrclib({"Paper Lanterns": fixture("timed")})
    asker = threading.Thread(target=shared(tmp_path, 1.0, fake).get, args=(SONG,))
    asker.start()
    time.sleep(0.3)
    assert fake.asked == []

    holder.kill()
    holder.wait()
    killed = time.monotonic()
    asker.join(timeout=5)

    assert not asker.is_alive()
    [(arrived, _)] = fake.arrivals
    # What was left of the dead holder's second, and no more.
    assert arrived - killed < 1.0


# --- A bounded turn: a stopped holder never holds a landing (#279) -------------


@contextmanager
def held_elsewhere(path: Path) -> Generator[subprocess.Popen[str]]:
    """Another process holding the turn on ``path``, as a pass stopped with Ctrl-Z does."""
    holder = subprocess.Popen(
        [sys.executable, "-c", HOLDER_PROCESS, str(path)], stdout=subprocess.PIPE, text=True
    )
    try:
        assert holder.stdout is not None
        assert holder.stdout.readline() == "held\n"
        yield holder
    finally:
        holder.kill()
        holder.wait()


def refused_turn(pacer: pace.SharedPacer, within: float) -> tuple[str, float]:
    """Why a bounded turn was refused, and how long asking for it took."""
    started = time.monotonic()
    with pytest.raises(pace.TurnTimeout) as refused, pacer.turn(within=within):
        pytest.fail("the turn was granted while another process held it")
    return str(refused.value), time.monotonic() - started


def test_a_bounded_turn_a_stopped_holder_keeps_is_refused_once_its_bound_is_spent(
    tmp_path: Path,
) -> None:
    path = pace.beside(tmp_path / "lyrics.sqlite")

    with held_elsewhere(path):
        said, waited = refused_turn(pace.SharedPacer(path, 1.0), 0.3)

    assert said == "another lyrics run held LRCLIB's turn past 0.3 s"
    assert 0.3 <= waited < 1.5


def test_the_next_bounded_turn_gives_up_at_once_while_the_same_holder_holds(
    tmp_path: Path,
) -> None:
    path = pace.beside(tmp_path / "lyrics.sqlite")
    pacer = pace.SharedPacer(path, 1.0)

    with held_elsewhere(path):
        refused_turn(pacer, 0.3)
        said, waited = refused_turn(pacer, 30.0)

    assert "since this asker last gave up" in said
    # The bound is not spent again on a holder that has not let go since.
    assert waited < 0.5


def test_a_wait_given_up_lets_the_turn_go_as_soon_as_it_has_it(tmp_path: Path) -> None:
    path = pace.beside(tmp_path / "lyrics.sqlite")
    given_up = pace.SharedPacer(path, 1.0)

    with held_elsewhere(path), pytest.raises(pace.TurnTimeout), given_up.turn(within=0.2):
        pass
    # The holder is gone; the waiter left behind took the lock and let it go.
    other = threading.Thread(target=pace.SharedPacer(path, 0.0).wait)
    other.start()
    other.join(timeout=2)

    assert not other.is_alive()
    # And the asker that gave up has its turn again, at once.
    with given_up.turn(within=2.0):
        pass


def test_a_bounded_turn_waits_out_a_holder_that_lets_go_within_it(tmp_path: Path) -> None:
    path = pace.beside(tmp_path / "lyrics.sqlite")
    holder, asker = pace.SharedPacer(path, 0.0), pace.SharedPacer(path, 0.0)
    holding, granted = threading.Event(), list[float]()

    def hold() -> None:
        with holder.turn():
            holding.set()
            time.sleep(0.3)

    thread = threading.Thread(target=hold)
    thread.start()
    holding.wait()
    started = time.monotonic()
    with asker.turn(within=5.0):
        granted.append(time.monotonic() - started)
    thread.join()

    [waited] = granted
    assert 0.1 < waited < 5.0


def test_a_bounded_turn_of_a_client_paced_alone_is_refused_while_another_thread_holds_it() -> None:
    asker = client(FakeLrclib())
    holding, done = threading.Event(), threading.Event()

    def hold() -> None:
        with asker.turn():
            holding.set()
            done.wait()

    thread = threading.Thread(target=hold)
    thread.start()
    holding.wait()
    try:
        with pytest.raises(pace.TurnTimeout), asker.turn(within=0.05):
            pass
    finally:
        done.set()
        thread.join()
    with asker.turn(within=0.05):
        pass


@pytest.mark.parametrize("stamp", ["1e12\n", "not a time\n", "nan\n", "inf\n"])
def test_a_stamp_from_the_future_or_unreadable_waits_one_interval(
    tmp_path: Path, stamp: str
) -> None:
    clock = Clock()
    path = pace.beside(tmp_path / "lyrics.sqlite")
    path.write_text(stamp)
    pacer = pace.SharedPacer(path, 1.0, sleep=clock.sleep, clock=clock)

    pacer.wait()

    assert clock.slept == [1.0]
    assert float(path.read_text()) == clock.now


def test_the_first_request_beside_no_pace_file_waits_nothing_and_stamps_it(
    tmp_path: Path,
) -> None:
    clock = Clock()
    path = pace.beside(tmp_path / "cache" / "lyrics.sqlite")
    pacer = pace.SharedPacer(path, 1.0, sleep=clock.sleep, clock=clock)

    pacer.wait()
    clock.now += 0.4
    pacer.wait()

    assert clock.slept == [pytest.approx(0.6)]
    assert path == tmp_path / "cache" / "lyrics.pace"
