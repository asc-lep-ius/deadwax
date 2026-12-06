"""The client's two obligations: one request a second, and a contactable name."""

from __future__ import annotations

import logging
import threading
import time
from typing import TYPE_CHECKING
from urllib.parse import parse_qs, urlsplit

import pytest
from conftest import (
    LAYLA_ISRC,
    LAYLA_MBID,
    SMOKESTACK_ISRC,
    SMOKESTACK_MBID,
    TEARDROP_1998_ISRC,
    TEARDROP_1998_LENGTH_MS,
    TEARDROP_1998_MBID,
    TEARDROP_MBID,
    TEST_CONTACT,
    UNMATCHED_ISRC,
    FakeClock,
    RecordedMusicBrainz,
    mb_error,
    mb_recorded,
    service_unavailable,
)

from deadwax import __version__
from deadwax.resolve.musicbrainz import (
    MAX_BUSY_WAIT_SECONDS,
    MIN_REQUEST_INTERVAL_SECONDS,
    ContactError,
    MusicBrainzClient,
    MusicBrainzError,
    RateLimiter,
    escape,
    is_busy,
    user_agent,
)
from deadwax.snapshot.transport import SpotifyHTTPError

if TYPE_CHECKING:
    from collections.abc import Mapping

    from deadwax.snapshot.jsonread import JsonObject


def client(api: RecordedMusicBrainz, clock: FakeClock) -> MusicBrainzClient:
    return MusicBrainzClient(TEST_CONTACT, api, limiter=RateLimiter(sleep=clock.sleep, clock=clock))


def test_a_known_isrc_resolves_to_its_recording(
    musicbrainz_api: RecordedMusicBrainz, mb_clock: FakeClock
) -> None:
    assert client(musicbrainz_api, mb_clock).recording_mbid(SMOKESTACK_ISRC) == SMOKESTACK_MBID


def test_an_isrc_with_several_recordings_resolves_the_same_way_every_time(
    musicbrainz_api: RecordedMusicBrainz, mb_clock: FakeClock
) -> None:
    """An identifier that depends on server ordering is not an identifier."""
    resolver = client(musicbrainz_api, mb_clock)

    assert resolver.recording_mbid(LAYLA_ISRC) == LAYLA_MBID
    assert resolver.recording_mbid(LAYLA_ISRC) == LAYLA_MBID


def test_an_isrc_with_several_recordings_says_so(
    musicbrainz_api: RecordedMusicBrainz, mb_clock: FakeClock, caplog: pytest.LogCaptureFixture
) -> None:
    """The pick is arbitrary and permanent, so the one signal about it must fire."""
    caplog.set_level(logging.WARNING)

    client(musicbrainz_api, mb_clock).recording_mbid(LAYLA_ISRC)

    assert LAYLA_ISRC in caplog.text
    assert LAYLA_MBID in caplog.text


def test_an_isrc_musicbrainz_has_no_recording_for_is_a_miss_not_an_error(
    musicbrainz_api: RecordedMusicBrainz, mb_clock: FakeClock
) -> None:
    assert client(musicbrainz_api, mb_clock).recording_mbid(UNMATCHED_ISRC) is None


def test_an_isrc_musicbrainz_has_never_heard_of_is_a_miss_not_an_error(
    musicbrainz_api: RecordedMusicBrainz, mb_clock: FakeClock
) -> None:
    """A 404 is an answer: this ISRC is not in the database yet."""
    assert client(musicbrainz_api, mb_clock).recording_mbid("GBAYE9900001") is None


def test_a_lookup_carries_a_user_agent_naming_somebody_reachable(
    musicbrainz_api: RecordedMusicBrainz, mb_clock: FakeClock
) -> None:
    client(musicbrainz_api, mb_clock).recording_mbid(SMOKESTACK_ISRC)

    sent = musicbrainz_api.sent[0].headers["User-Agent"]
    assert sent == f"deadwax/{__version__} ( {TEST_CONTACT} )"


@pytest.mark.parametrize("contact", ["https://gitlab.example/deadwax", "you@example.com"])
def test_an_email_or_a_url_are_both_contact_information(contact: str) -> None:
    assert contact in user_agent(contact)


@pytest.mark.parametrize(
    "contact",
    [
        None,
        "",
        "   ",
        "deadwax",
        "nobody at example.com",
        # A header is a line-oriented format, and a contact is operator input.
        "you@example.com\r\nX-Evil: 1",
        "you@example.com\x00",
        "you@example.com(notreally)",
    ],
)
def test_a_run_without_reachable_contact_information_never_starts(contact: str | None) -> None:
    """Anonymous traffic is how a whole tool's User-Agent gets throttled."""
    with pytest.raises(ContactError, match="MUSICBRAINZ_CONTACT"):
        user_agent(contact)


def test_ten_lookups_are_spaced_at_no_more_than_one_a_second(
    musicbrainz_api: RecordedMusicBrainz, mb_clock: FakeClock
) -> None:
    resolver = client(musicbrainz_api, mb_clock)

    for _ in range(10):
        resolver.recording_mbid(SMOKESTACK_ISRC)

    gaps = [
        later - earlier
        for earlier, later in zip(musicbrainz_api.at, musicbrainz_api.at[1:], strict=False)
    ]
    assert len(musicbrainz_api.at) == 10
    assert all(gap >= MIN_REQUEST_INTERVAL_SECONDS for gap in gaps)


def test_time_already_spent_waiting_for_a_response_counts_towards_the_interval(
    musicbrainz_api: RecordedMusicBrainz, mb_clock: FakeClock
) -> None:
    """A slow server has already paid the gap; sleeping a full second again would
    make a limit of one per second cost two."""
    resolver = client(musicbrainz_api, mb_clock)
    resolver.recording_mbid(SMOKESTACK_ISRC)
    mb_clock.sleep(4.0)

    resolver.recording_mbid(SMOKESTACK_ISRC)

    assert musicbrainz_api.at == [0.0, 4.0]


def test_the_first_lookup_of_a_run_does_not_wait(
    musicbrainz_api: RecordedMusicBrainz, mb_clock: FakeClock
) -> None:
    client(musicbrainz_api, mb_clock).recording_mbid(SMOKESTACK_ISRC)

    assert mb_clock.now == 0.0


def test_a_503_says_what_it_means_and_what_to_do(
    musicbrainz_api: RecordedMusicBrainz, mb_clock: FakeClock
) -> None:
    musicbrainz_api.fail_after(0, service_unavailable())

    with pytest.raises(MusicBrainzError, match="503"):
        client(musicbrainz_api, mb_clock).recording_mbid(SMOKESTACK_ISRC)


def test_an_unexpected_status_is_an_error_rather_than_a_silent_miss(
    musicbrainz_api: RecordedMusicBrainz, mb_clock: FakeClock
) -> None:
    """Treating a 500 as "no such recording" would write that guess into a manifest."""
    musicbrainz_api.fail_after(0, mb_error(500, "error_503"))

    with pytest.raises(MusicBrainzError, match="500"):
        client(musicbrainz_api, mb_clock).recording_mbid(SMOKESTACK_ISRC)


@pytest.mark.parametrize(
    "stored",
    [
        "not-a-uuid",
        # "$" would accept this one; an identifier does not end in a newline.
        "4c1d6a6e-7f1d-4a0e-9a3d-1f8b2c5d9e11\n",
        "4c1d6a6e-7f1d-4a0e-9a3d-1f8b2c5d9e11 extra",
    ],
)
def test_an_id_that_is_not_a_uuid_is_refused(mb_clock: FakeClock, stored: str) -> None:
    """Whatever reaches the manifest has to still be an identifier in ten years."""
    api = RecordedMusicBrainz({SMOKESTACK_ISRC: {"recordings": [{"id": stored}]}}, mb_clock)

    assert client(api, mb_clock).recording_mbid(SMOKESTACK_ISRC) is None


def test_an_isrc_is_escaped_before_it_reaches_a_url(
    musicbrainz_api: RecordedMusicBrainz, mb_clock: FakeClock
) -> None:
    """A manifest is hand-editable, so its ISRC field is untrusted input.

    The runner only ever passes Track.lookup_isrc, which is already validated;
    this is the second lock on the same door.
    """
    assert client(musicbrainz_api, mb_clock).recording_mbid("../../artist/all?fmt=json") is None

    assert "/isrc/..%2F..%2Fartist%2Fall%3Ffmt%3Djson?fmt=json" in musicbrainz_api.sent[0].url


def test_a_search_sends_the_query_and_the_limit(
    musicbrainz_api: RecordedMusicBrainz, mb_clock: FakeClock
) -> None:
    client(musicbrainz_api, mb_clock).search_recordings("recording:teardrop", limit=10)

    url = urlsplit(musicbrainz_api.sent[0].url)
    assert url.path == "/ws/2/recording"
    assert parse_qs(url.query) == {
        "query": ["recording:teardrop"],
        "limit": ["10"],
        "fmt": ["json"],
    }


def test_a_search_answers_with_each_recording_and_where_it_first_came_out(
    musicbrainz_api: RecordedMusicBrainz, mb_clock: FakeClock
) -> None:
    found = [
        hit.recording
        for hit in client(musicbrainz_api, mb_clock).search_recordings("teardrop", limit=10)
    ]

    assert len(found) == 10
    assert found[0].mbid == TEARDROP_MBID
    album = next(recording for recording in found if recording.mbid == TEARDROP_1998_MBID)
    assert album.title == "Teardrop"
    assert album.artists == ("Massive Attack",)
    assert album.length_ms == TEARDROP_1998_LENGTH_MS
    assert album.first_release_date == "1998-04-17"
    # A hundred releases are listed, the earliest-looking of them dated just
    # "1998"; the first release is the one dated as the recording first was.
    assert album.first_release == "Mezzanine"


def test_a_first_release_the_listed_releases_do_not_hold_is_left_unnamed(
    mb_clock: FakeClock,
) -> None:
    """A search lists only some releases; a later one named as the first is a wrong answer."""
    hit = {
        "id": TEARDROP_1998_MBID,
        "title": "Teardrop",
        "first-release-date": "2022-03-30",
        "releases": [{"title": "Nouvel an - Années 90", "date": "2026-04-17"}],
    }
    api = RecordedMusicBrainz({"recording": {"recordings": [hit]}}, mb_clock)

    (found,) = client(api, mb_clock).search_recordings("teardrop", limit=1)

    assert found.recording.first_release is None
    assert found.recording.first_release_date == "2022-03-30"


def test_a_search_hit_says_how_relevant_it_is_and_what_it_was_released_as(
    mb_clock: FakeClock,
) -> None:
    """What the re-rank reads (#42), from the answer itself: search takes no ``inc``."""
    compilation_release: JsonObject = {
        "release-group": {"primary-type": "Album", "secondary-types": ["Compilation"]}
    }
    album_release: JsonObject = {"release-group": {"primary-type": "Album", "secondary-types": []}}
    hit: JsonObject = {
        "id": TEARDROP_1998_MBID,
        "score": 92,
        "title": "Teardrop",
        "disambiguation": "album version",
        "releases": [compilation_release, album_release],
    }
    compiled: JsonObject = {**hit, "releases": [compilation_release]}
    api = RecordedMusicBrainz({"recording": {"recordings": [hit, compiled, {"id": "x"}]}}, mb_clock)

    album, compilation = client(api, mb_clock).search_recordings("teardrop", limit=3)

    assert (album.score, album.disambiguation, album.releases) == (92, "album version", 2)
    assert album.plain_release
    assert not compilation.plain_release


def test_a_recording_looked_up_for_a_row_brings_its_isrcs_and_artists(
    musicbrainz_api: RecordedMusicBrainz, mb_clock: FakeClock
) -> None:
    found = client(musicbrainz_api, mb_clock).recording(TEARDROP_1998_MBID)

    assert found is not None
    assert TEARDROP_1998_ISRC in found.isrcs
    assert found.artists == ("Massive Attack",)
    assert "inc=isrcs+artist-credits" in musicbrainz_api.sent[0].url


def test_a_recording_musicbrainz_does_not_have_is_none(
    musicbrainz_api: RecordedMusicBrainz, mb_clock: FakeClock
) -> None:
    assert client(musicbrainz_api, mb_clock).recording(SMOKESTACK_MBID) is None


class _Stamped:
    """Answers every search with the recorded one, noting when each request arrived."""

    def __init__(self) -> None:
        self.at: list[float] = []

    def request(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        form: Mapping[str, str] | None = None,
    ) -> JsonObject:
        self.at.append(time.monotonic())
        return mb_recorded("search_teardrop")


def test_five_threads_searching_at_once_are_still_spaced_one_interval_apart() -> None:
    """``request --serve`` calls one client from a thread per request.

    On the real clock, because the race is real: threads that all read the
    limiter's last stamp before any of them writes it would all sleep the same
    gap and arrive together. The interval is shortened to keep the suite fast;
    the spacing it proves does not depend on its length.
    """
    interval = 0.1
    transport = _Stamped()
    shared = MusicBrainzClient(TEST_CONTACT, transport, limiter=RateLimiter(interval))
    start = threading.Barrier(5)

    def search() -> None:
        start.wait()
        shared.search_recordings("teardrop", limit=1)

    threads = [threading.Thread(target=search) for _ in range(5)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    arrivals = sorted(transport.at)
    gaps = [later - earlier for earlier, later in zip(arrivals, arrivals[1:], strict=False)]
    assert len(arrivals) == 5
    # A scheduler's microseconds between the limiter's stamp and the request.
    assert min(gaps) >= interval - 0.01


# --- Busy retries, for request --serve, whose transport retries nothing ---------


class _Shedding:
    """Turn away the next ``sheds`` requests with ``error``, then pass them through."""

    def __init__(self, api: RecordedMusicBrainz, clock: FakeClock, error: SpotifyHTTPError) -> None:
        self._api = api
        self._clock = clock
        self._error = error
        self.sheds = 0
        self.at: list[float] = []

    def request(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        form: Mapping[str, str] | None = None,
    ) -> JsonObject:
        self.at.append(self._clock())
        if self.sheds:
            self.sheds -= 1
            raise self._error
        return self._api.request(method, url, headers=headers, form=form)


def _global_shed(retry_after: float | None = 1.0) -> SpotifyHTTPError:
    """What MusicBrainz's global limiter answers when the whole service is over capacity."""
    return SpotifyHTTPError(
        503, "https://musicbrainz.org/ws/2/isrc/", "currently busy", retry_after
    )


def _retrying(transport: _Shedding, clock: FakeClock, retries: int = 2) -> MusicBrainzClient:
    limiter = RateLimiter(sleep=clock.sleep, clock=clock)
    return MusicBrainzClient(TEST_CONTACT, transport, limiter=limiter, busy_retries=retries)


def test_a_short_shed_is_waited_out_and_the_answer_returned(
    musicbrainz_api: RecordedMusicBrainz, mb_clock: FakeClock
) -> None:
    transport = _Shedding(musicbrainz_api, mb_clock, _global_shed())
    transport.sheds = 2

    assert _retrying(transport, mb_clock).recording_mbid(SMOKESTACK_ISRC) == SMOKESTACK_MBID
    assert transport.at == [0.0, 1.0, 2.0]


def test_a_shed_outlasting_the_retries_is_busy(
    musicbrainz_api: RecordedMusicBrainz, mb_clock: FakeClock
) -> None:
    transport = _Shedding(musicbrainz_api, mb_clock, _global_shed())
    transport.sheds = 3

    with pytest.raises(MusicBrainzError, match="503") as raised:
        _retrying(transport, mb_clock).recording_mbid(SMOKESTACK_ISRC)

    assert is_busy(raised.value)
    assert len(transport.at) == 3


def test_a_shed_naming_a_long_wait_is_not_waited_out(
    musicbrainz_api: RecordedMusicBrainz, mb_clock: FakeClock
) -> None:
    """A wait past a second or two is a backoff, and a phone gives up during one."""
    transport = _Shedding(musicbrainz_api, mb_clock, _global_shed(MAX_BUSY_WAIT_SECONDS + 1))
    transport.sheds = 1

    with pytest.raises(MusicBrainzError, match="503"):
        _retrying(transport, mb_clock).recording_mbid(SMOKESTACK_ISRC)

    assert transport.at == [0.0]


def test_a_shed_naming_no_wait_is_retried_a_second_later(
    musicbrainz_api: RecordedMusicBrainz, mb_clock: FakeClock
) -> None:
    transport = _Shedding(musicbrainz_api, mb_clock, _global_shed(None))
    transport.sheds = 1

    assert _retrying(transport, mb_clock).recording_mbid(SMOKESTACK_ISRC) == SMOKESTACK_MBID
    assert transport.at == [0.0, MIN_REQUEST_INTERVAL_SECONDS]


def test_a_broken_answer_is_never_retried(
    musicbrainz_api: RecordedMusicBrainz, mb_clock: FakeClock
) -> None:
    transport = _Shedding(musicbrainz_api, mb_clock, mb_error(500, "error_503"))
    transport.sheds = 1

    with pytest.raises(MusicBrainzError, match="500"):
        _retrying(transport, mb_clock).recording_mbid(SMOKESTACK_ISRC)

    assert transport.at == [0.0]


def test_the_request_after_a_retry_is_spaced_from_the_retry(
    musicbrainz_api: RecordedMusicBrainz, mb_clock: FakeClock
) -> None:
    """The retry goes through the limiter, so it cannot let the next request burst."""
    transport = _Shedding(musicbrainz_api, mb_clock, _global_shed(2.0))
    transport.sheds = 1
    shared = _retrying(transport, mb_clock)

    shared.recording_mbid(SMOKESTACK_ISRC)
    shared.recording_mbid(LAYLA_ISRC)

    assert transport.at == [0.0, 2.0, 3.0]


def test_without_busy_retries_a_shed_is_busy_at_once(
    musicbrainz_api: RecordedMusicBrainz, mb_clock: FakeClock
) -> None:
    """resolve and acquire keep their transport's own retries; the client adds none."""
    transport = _Shedding(musicbrainz_api, mb_clock, _global_shed())
    transport.sheds = 1

    with pytest.raises(MusicBrainzError, match="503"):
        _retrying(transport, mb_clock, retries=0).recording_mbid(SMOKESTACK_ISRC)

    assert transport.at == [0.0]


def test_every_lucene_operator_is_escaped() -> None:
    """One escape for typed text and artist names alike (#230)."""
    special = '+-&|!(){}[]^"~*?:\\/'

    assert escape(f"a{special}b") == "a" + "".join(f"\\{c}" for c in special) + "b"


def test_a_title_search_escapes_the_name_and_every_title(
    musicbrainz_api: RecordedMusicBrainz, mb_clock: FakeClock
) -> None:
    """Names and titles arrive from pasted YouTube links, so neither can change the search."""
    client(musicbrainz_api, mb_clock).search_titles('Ack/Bar: "Deep"', ("One + Two", "Why?"))

    url = urlsplit(musicbrainz_api.sent[0].url)
    assert url.path == "/ws/2/recording"
    assert parse_qs(url.query)["query"] == [
        r'artist:"Ack\/Bar\: \"Deep\"" AND (recording:"One \+ Two" OR recording:"Why\?")'
    ]


def test_a_title_search_with_no_title_asks_nothing(
    musicbrainz_api: RecordedMusicBrainz, mb_clock: FakeClock
) -> None:
    assert client(musicbrainz_api, mb_clock).search_titles("Northlight", ()) == ()
    assert musicbrainz_api.sent == []


def test_a_title_search_hit_names_the_artists_it_credits_by_mbid() -> None:
    """Read from a recorded answer (#231): each credit carries its artist's id."""
    hits = MusicBrainzClient(
        TEST_CONTACT, _Answering(mb_recorded("title_search_northlight"))
    ).search_titles("Northlight", ("Salt Lanterns",))

    assert [(hit.recording.title, hit.recording.artist_mbids) for hit in hits] == [
        ("Salt Lanterns", ("b2b2b2b2-0000-4000-8000-000000000001",)),
        ("Salt Lanterns Reprise", ("b2b2b2b2-0000-4000-8000-000000000012",)),
        ("Salt Lanterns", ("b2b2b2b2-0000-4000-8000-000000000099",)),
    ]


class _Answering:
    """A transport giving one answer to everything."""

    def __init__(self, answer: JsonObject) -> None:
        self._answer = answer

    def request(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        form: Mapping[str, str] | None = None,
    ) -> JsonObject:
        return self._answer
