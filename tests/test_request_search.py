"""The scenarios #42 was specified in: a song found however sloppily it was typed.

The phone searches over loopback, as the shortcut does. Deezer and MusicBrainz
are their answers to the Examples table, recorded on 2026-10-07 (see
``tests/recorded_search.py``); a search nobody recorded is refused by either
double, so a query that drifts from the one recorded fails here rather than
passing on an old answer.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING
from urllib.parse import quote

import pytest
from conftest import TEARDROP_1998_MBID, mb_error, service_unavailable
from recorded_search import (
    BOHEMIAN_RHAPSODY,
    EXAMPLES,
    TEARDROP,
    deezer_recorded,
    fuzzy_recorded,
    isrcs_recorded,
)
from test_request_acceptance import ADD_TEARDROP

from deadwax.request import query
from deadwax.request.search import COOLDOWN_SECONDS
from deadwax.snapshot.jsonread import read_objects, read_str, read_strs
from deadwax.snapshot.transport import SpotifyError, SpotifyHTTPError

if TYPE_CHECKING:
    from conftest import FakeClock
    from recorded_search import Example, RecordedDeezer
    from request_phone import Answer, Phone

    from deadwax.snapshot.jsonread import JsonObject

#: The rows of the Examples table MusicBrainz alone does not put in the first
#: three. None: the four-typo row was expected to miss, and is found on the
#: answer recorded on 2026-10-07, because a word of four letters or fewer is no
#: longer required — ``lik`` and ``teen`` only lift the matches that have them.
FALLBACK_MISSES: frozenset[str] = frozenset()

#: What a timeout looks like once the transport has wrapped it.
TIMED_OUT = SpotifyError("could not reach https://api.deezer.com/search: timed out")
#: Deezer's quota, said in the body of a 200 rather than with a status.
QUOTA = {"error": {"type": "Exception", "message": "Quota limit exceeded", "code": 4}}
NOTHING: JsonObject = {"count": 0, "offset": 0, "recordings": []}
LOSING = next(example for example in EXAMPLES if example.typed == "losing my relegion")
TEARDROP_TYPED = "teardorp masive atack"
TEARDROP_EXAMPLE = next(example for example in EXAMPLES if example.typed == TEARDROP_TYPED)
#: "Bohemian Rhapsody (Live Aid)", which Deezer ranks above the studio take.
LIVE_AID_MBID = "eb88ef4d-5718-4363-a7fb-7c4d95cc07ef"


def search(phone: Phone, typed: str) -> Answer:
    return phone.get("/search?q=" + quote(typed, safe=""))


def mbids(answer: Answer) -> list[str]:
    assert answer.status == 200, answer.body
    return [str(match["mbid"]) for match in read_objects(answer.body, "matches")]


def sources(answer: Answer) -> set[str]:
    return {str(match["source"]) for match in read_objects(answer.body, "matches")}


def unknown_to_musicbrainz(typed: str) -> JsonObject:
    """Deezer's answer to ``typed``, keeping only the hits whose ISRC MusicBrainz lacks.

    Derived from the recordings: those three are on Deezer and not on MusicBrainz.
    """
    known = {
        isrc
        for recording in read_objects(isrcs_recorded(), "recordings")
        for isrc in read_strs(recording, "isrcs")
    }
    answer = deezer_recorded(typed)
    answer["data"] = [
        hit for hit in read_objects(answer, "data") if read_str(hit, "isrc") not in known
    ]
    assert len(answer["data"]) == 3
    return answer


# --- Scenario Outline: a sloppily typed song is found ------------------------------


@pytest.mark.parametrize("example", EXAMPLES, ids=lambda example: example.typed)
def test_a_sloppily_typed_song_is_found(
    phone: Phone, deezer_api: RecordedDeezer, example: Example
) -> None:
    found = search(phone, example.typed)

    assert example.studio & set(mbids(found)[:3])
    assert sources(found) == {"deezer"}
    assert deezer_api.typed == [example.typed]
    assert len(phone.api.sent) == 1


def test_musicbrainz_alone_misses_only_the_rows_named(
    phone: Phone, deezer_api: RecordedDeezer
) -> None:
    """The Examples again, Deezer down for every one of them."""
    deezer_api.fail(TIMED_OUT)
    missed: set[str] = set()

    for example in EXAMPLES:
        found = search(phone, example.typed)
        assert sources(found) == {"musicbrainz"}
        if not example.studio & set(mbids(found)[:3]):
            missed.add(example.typed)

    assert missed == FALLBACK_MISSES
    assert phone.api.searches == [fuzzy_recorded(example)[0] for example in EXAMPLES]


# --- #160: Deezer's search is a switch, off by default ---------------------------


@pytest.mark.parametrize("deezer_switch", [False])
def test_a_new_install_searches_musicbrainz_alone(
    phone: Phone, deezer_api: RecordedDeezer, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="deadwax.request.search")

    found = search(phone, TEARDROP_TYPED)

    assert mbids(found)
    assert sources(found) == {"musicbrainz"}
    assert deezer_api.sent == []
    assert phone.api.searches[0] == fuzzy_recorded(TEARDROP_EXAMPLE)[0]
    assert len(phone.api.sent) <= 2
    assert (
        f"search answered from musicbrainz after 0 Deezer and {len(phone.api.sent)} "
        "MusicBrainz request(s)" in caplog.text
    )


def test_deezer_switched_on_is_asked_once_first_and_keeps_nothing(
    phone: Phone, deezer_api: RecordedDeezer, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)

    found = search(phone, TEARDROP_TYPED)

    assert TEARDROP_EXAMPLE.studio & set(mbids(found)[:1])
    assert deezer_api.typed == [TEARDROP_TYPED]
    assert phone.api.searches[0].startswith("isrc:(")
    deezer_said = {
        read_str(hit, "isrc") for hit in read_objects(deezer_recorded(TEARDROP_TYPED), "data")
    }
    assert not any(isrc and isrc in caplog.text for isrc in deezer_said)


# --- Scenario: Deezer down -------------------------------------------------------


@pytest.mark.parametrize(
    "failure",
    [
        TIMED_OUT,
        SpotifyHTTPError(500, "https://api.deezer.com/search", "Internal Server Error"),
        SpotifyError("https://api.deezer.com/search returned a body that is not JSON"),
    ],
    ids=["timeout", "500", "not json"],
)
def test_with_deezer_down_musicbrainz_answers_in_the_same_reply(
    phone: Phone, deezer_api: RecordedDeezer, failure: SpotifyError
) -> None:
    deezer_api.fail(failure)

    found = search(phone, LOSING.typed)

    assert LOSING.studio & set(mbids(found)[:3])
    assert sources(found) == {"musicbrainz"}
    assert phone.api.searches == [fuzzy_recorded(LOSING)[0]]


def test_deezer_answering_an_error_in_its_body_is_deezer_down(
    phone: Phone, deezer_api: RecordedDeezer
) -> None:
    deezer_api.answer(LOSING.typed, {"error": {"type": "DataException", "code": 800}})

    found = search(phone, LOSING.typed)

    assert sources(found) == {"musicbrainz"}
    assert LOSING.studio & set(mbids(found)[:3])


# --- Scenario: a song Deezer does not have ---------------------------------------


def test_when_no_hit_of_deezers_is_on_musicbrainz_its_own_search_runs(
    phone: Phone, deezer_api: RecordedDeezer
) -> None:
    deezer_api.answer(LOSING.typed, unknown_to_musicbrainz(LOSING.typed))

    found = search(phone, LOSING.typed)

    asked_isrcs, asked_fuzzy = phone.api.searches
    assert asked_isrcs.startswith("isrc:(")
    assert asked_fuzzy == fuzzy_recorded(LOSING)[0]
    assert sources(found) == {"musicbrainz"}
    assert LOSING.studio & set(mbids(found)[:3])


# --- Scenario: the cost of one search --------------------------------------------


def test_a_search_costs_at_most_two_musicbrainz_requests_a_second_apart(
    phone: Phone, deezer_api: RecordedDeezer
) -> None:
    """The worst case: Deezer's hits are not on MusicBrainz, nor is anything like it.

    The words with none required would be a third request, so they are not asked.
    """
    deezer_api.answer(LOSING.typed, unknown_to_musicbrainz(LOSING.typed))
    phone.api.answer_search(fuzzy_recorded(LOSING)[0], NOTHING)

    found = search(phone, LOSING.typed)

    assert found.body == {
        "matches": [],
        "message": "Nothing on MusicBrainz matches 'losing my relegion'.",
    }
    assert len(deezer_api.sent) == 1
    assert len(phone.api.sent) == 2
    assert phone.api.at[1] - phone.api.at[0] >= 1.0


def test_with_deezer_down_the_words_none_required_are_the_second_request(
    phone: Phone, deezer_api: RecordedDeezer
) -> None:
    deezer_api.fail(TIMED_OUT)
    fuzzy, _ = fuzzy_recorded(LOSING)
    loose = query.any_word(query.words(LOSING.typed))
    phone.api.answer_search(fuzzy, NOTHING)
    phone.api.answer_search(loose, NOTHING)

    found = search(phone, LOSING.typed)

    assert found.body["matches"] == []
    assert phone.api.searches == [fuzzy, loose]
    assert phone.api.at[1] - phone.api.at[0] >= 1.0


def test_musicbrainz_busy_is_not_asked_again(phone: Phone) -> None:
    phone.api.fail_after(0, service_unavailable())

    assert search(phone, LOSING.typed).status == 502
    assert len(phone.api.sent) == 1


# --- What a match says, and in what order ----------------------------------------


def test_one_isrc_on_several_recordings_offers_every_one_of_them_ranked(phone: Phone) -> None:
    """Deezer's first hit is GBAAA9800322, which MusicBrainz lists on two recordings.

    The album take is on a hundred releases, its duplicate on two; both are
    offered, the album take first, and nothing picks one for the owner.
    """
    found = mbids(search(phone, "teardorp masive atack"))

    assert found[:2] == [TEARDROP_1998_MBID, "ea5a4255-5bbf-4836-ad96-8c10aadaab7a"]
    assert set(found[:2]) == TEARDROP


def test_deezers_order_is_kept_across_its_hits(phone: Phone) -> None:
    """Deezer ranks the Live Aid take first for this one, and so the list does."""
    found = mbids(search(phone, "bohemian rapsody queen"))

    assert found[0] == LIVE_AID_MBID
    assert {found[1]} == BOHEMIAN_RHAPSODY


def test_each_match_says_which_search_surfaced_it(phone: Phone, deezer_api: RecordedDeezer) -> None:
    surfaced = search(phone, LOSING.typed)
    deezer_api.fail(TIMED_OUT)
    fallen_back = search(phone, LOSING.typed)

    assert sources(surfaced) == {"deezer"}
    assert sources(fallen_back) == {"musicbrainz"}


def test_each_search_logs_where_it_was_answered_from_and_what_it_cost(
    phone: Phone, deezer_api: RecordedDeezer, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    search(phone, LOSING.typed)
    deezer_api.fail(SpotifyHTTPError(500, "https://api.deezer.com/search", "down"))
    search(phone, LOSING.typed)

    assert "search answered from deezer after 1 Deezer and 1 MusicBrainz request(s)" in caplog.text
    assert "search answered from musicbrainz after 1 Deezer and 1 MusicBrainz request(s)" in (
        caplog.text
    )


def test_nothing_deezer_said_reaches_a_log_line(
    phone: Phone, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)

    search(phone, LOSING.typed)

    for hit in read_objects(deezer_recorded(LOSING.typed), "data"):
        assert str(hit["isrc"]) not in caplog.text
        assert str(hit["id"]) not in caplog.text


# --- Busy is "try again", not "no match" -----------------------------------------


@pytest.mark.parametrize("status", [503, 429])
def test_after_musicbrainz_says_busy_searches_wait_a_minute(
    phone: Phone, mb_clock: FakeClock, deezer_api: RecordedDeezer, status: int
) -> None:
    phone.api.fail_after(0, mb_error(status, "error_503", "https://musicbrainz.org/ws/2/recording"))
    search(phone, LOSING.typed)
    phone.api.recover()
    asked = len(phone.api.sent), len(deezer_api.sent)

    refused = search(phone, LOSING.typed)

    assert refused.status == 503
    assert "MusicBrainz is busy" in refused.body["error"]
    assert "try again in a minute" in refused.body["error"]
    assert (len(phone.api.sent), len(deezer_api.sent)) == asked
    mb_clock.now += COOLDOWN_SECONDS
    assert LOSING.studio & set(mbids(search(phone, LOSING.typed))[:3])


def test_musicbrainz_busy_on_an_add_keeps_searches_off_it_too(phone: Phone) -> None:
    phone.api.fail_after(0, service_unavailable())

    assert phone.post("/add", ADD_TEARDROP).status == 502
    phone.api.recover()

    assert search(phone, LOSING.typed).status == 503


@pytest.mark.parametrize(
    "busy",
    [SpotifyHTTPError(429, "https://api.deezer.com/search", "Too Many Requests"), None],
    ids=["429", "quota in the body"],
)
def test_after_deezer_says_busy_searches_go_straight_to_musicbrainz_for_a_minute(
    phone: Phone, mb_clock: FakeClock, deezer_api: RecordedDeezer, busy: SpotifyError | None
) -> None:
    if busy is None:
        deezer_api.answer(LOSING.typed, QUOTA)
    else:
        deezer_api.fail(busy)
    assert sources(search(phone, LOSING.typed)) == {"musicbrainz"}
    deezer_api.fail(None)
    deezer_api.answer(LOSING.typed, deezer_recorded(LOSING.typed))

    cooling = search(phone, LOSING.typed)

    assert sources(cooling) == {"musicbrainz"}
    assert len(deezer_api.sent) == 1
    mb_clock.now += COOLDOWN_SECONDS
    assert sources(search(phone, LOSING.typed)) == {"deezer"}
    assert len(deezer_api.sent) == 2
