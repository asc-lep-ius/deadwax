"""The forgiving search's parts, alone: the query it sends, the order it offers, Deezer's ISRCs."""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING
from urllib.parse import parse_qs, urlsplit

import pytest
from conftest import TEST_CONTACT, FakeClock, RecordedMusicBrainz
from recorded_search import EXAMPLES, RecordedDeezer, deezer_recorded, fuzzy_recorded

from deadwax.request import query, rerank
from deadwax.request.deezer import Deezer, DeezerBusy, DeezerError
from deadwax.request.query import QueryError
from deadwax.resolve.musicbrainz import Hit, MusicBrainzClient, RateLimiter, Recording
from deadwax.snapshot.jsonread import read_objects
from deadwax.snapshot.transport import SpotifyError, SpotifyHTTPError

if TYPE_CHECKING:
    from recorded_search import Example


def groups(lucene: str) -> list[str]:
    """The top-level clauses of a query, each with its ``+`` if it has one."""
    found: list[str] = []
    depth, start = 0, 0
    for index, character in enumerate(lucene):
        if character == "(":
            depth += 1
        elif character == ")":
            depth -= 1
        elif character == " " and depth == 0:
            found.append(lucene[start:index])
            start = index + 1
    found.append(lucene[start:])
    return found


# --- The query -----------------------------------------------------------------------


def test_a_word_is_fuzzed_by_its_length_and_required_once_it_is_fuzzed() -> None:
    word, short, longer, boost = groups(query.fuzzy(query.words("Losing MY relegion")))

    assert word.startswith("+(recording:losing~1 OR artist:losing~1 ")
    assert short.startswith("(recording:my OR artist:my ")
    assert longer.startswith("+(recording:relegion~2 OR artist:relegion~2 ")
    assert boost == "isrc:*^4"


def test_the_last_word_is_also_a_prefix() -> None:
    *_, last, _ = groups(query.fuzzy(query.words("bohemian rhaps")))

    assert "recording:rhaps* OR artist:rhaps*" in last
    assert "bohemian*" not in query.fuzzy(query.words("bohemian rhaps"))


def test_neighbouring_words_are_also_tried_run_together() -> None:
    tear, drop, massive, _ = groups(query.fuzzy(query.words("tear drop massive")))

    assert "recording:teardrop~2" in tear
    assert "recording:teardrop~2" in drop
    assert "recording:dropmassive~2" in drop
    assert "recording:dropmassive~2" in massive
    assert "teardropmassive" not in massive


def test_a_long_word_is_also_tried_as_two() -> None:
    lucene = query.fuzzy(query.words("massiveattack teardrop"))

    assert 'artist:"massive attack"' in lucene
    assert 'recording:"tear drop"' in lucene
    assert 'artist:"ma ssiveattack"' not in lucene


def test_short_words_alone_require_any_one_of_them_rather_than_none() -> None:
    """With nothing required, the ISRC boost alone would match every recording."""
    typed = query.words("abba sos")

    assert query.fuzzy(typed) == query.any_word(typed)
    assert query.any_word(typed).startswith("+((recording:abba ")


def test_the_words_none_required_still_need_one_of_them() -> None:
    loose = query.any_word(query.words("losing my relegion"))

    clauses = groups(loose)
    assert len(clauses) == 2
    assert clauses[0].startswith("+((recording:losing~1 ")
    assert "+(recording" not in clauses[0]


def test_punctuation_is_searched_for_unfuzzed_and_operators_typed_as_words_stay_words() -> None:
    """A fuzzy term skips the analyser, so ``ac\\/dc~1`` would find nothing."""
    lucene = query.fuzzy(query.words("AC/DC: AND thunderstruck"))

    assert lucene.startswith(r"(recording:ac\/dc\: OR artist:ac\/dc\:) (recording:and OR")
    assert r"ac\/dc\:~" not in lucene
    assert "+(recording:thunderstruck~2 " in lucene


@pytest.mark.parametrize("typed", ["", " ", "- – /", "x" * 201])
def test_nothing_searchable_is_refused(typed: str) -> None:
    with pytest.raises(QueryError):
        query.words(typed)


def test_the_isrcs_are_asked_for_in_one_search() -> None:
    assert query.by_isrc(["GBAAA9800322", "USC4R1605373"]) == (
        "isrc:(GBAAA9800322 OR USC4R1605373)"
    )


@pytest.mark.parametrize("example", EXAMPLES, ids=lambda example: example.typed)
def test_the_query_is_the_one_recorded(example: Example) -> None:
    """What MusicBrainz answered was this query; the fixtures are only true while it is."""
    assert query.fuzzy(query.words(example.typed)) == fuzzy_recorded(example)[0]


# --- The order -----------------------------------------------------------------------


def recorded_hits(example: Example) -> list[Hit]:
    """MusicBrainz's answer to ``example``'s query, in MusicBrainz's order."""
    sent, answer = fuzzy_recorded(example)
    clock = FakeClock()
    api = RecordedMusicBrainz({}, clock)
    api.answer_search(sent, answer)
    client = MusicBrainzClient(
        TEST_CONTACT, api, limiter=RateLimiter(sleep=clock.sleep, clock=clock)
    )
    return list(client.search_recordings(sent, limit=100))


def position(hits: list[Hit], studio: frozenset[str]) -> int:
    return next(index for index, hit in enumerate(hits) if hit.recording.mbid in studio)


@pytest.mark.parametrize("example", EXAMPLES, ids=lambda example: example.typed)
def test_the_studio_recording_is_ranked_first(example: Example) -> None:
    assert position(rerank.ranked(recorded_hits(example), example.typed), example.studio) == 0


def test_musicbrainz_alone_ranks_the_studio_recording_far_down() -> None:
    """Why the re-rank exists: covers and live takes score as well as the song."""
    (losing,) = (example for example in EXAMPLES if example.typed == "losing my relegion")

    assert position(recorded_hits(losing), losing.studio) > 50


def hit(title: str, *, score: int = 90, releases: int = 1, disambiguation: str = "") -> Hit:
    recording = Recording(f"mbid-{title}", title, ("Massive Attack",), 330_000, ("GBAAA9800322",))
    return Hit(recording, score, disambiguation, releases, plain_release=True)


def test_a_version_counts_against_a_recording_unless_it_was_typed() -> None:
    studio, live = hit("Teardrop"), hit("Teardrop", disambiguation="live, 2003-06-28")

    assert rerank.ranked([live, studio], "teardrop") == [studio, live]
    assert rerank.ranked([studio, live], "teardrop live") == [studio, live]
    assert rerank.worth(live, frozenset({"live"})) == rerank.worth(studio, frozenset())


def test_releases_count_on_a_log_scale() -> None:
    once, hundred = hit("Teardrop"), hit("Teardrop", releases=100)

    assert rerank.worth(hundred, frozenset()) - rerank.worth(once, frozenset()) == pytest.approx(
        15 * (2.0043 - 0.3010), abs=0.01
    )


def test_a_tie_goes_to_the_closer_title_and_artist() -> None:
    other = replace(
        hit("Teardrop"), recording=replace(hit("Teardrop").recording, artists=("Elbow",))
    )
    massive = hit("Teardrop")

    assert rerank.ranked([other, massive], "teardorp masive atack") == [massive, other]


def test_the_isrc_order_is_kept_and_ranked_within_one_isrc() -> None:
    album = hit("Teardrop", releases=100)
    duplicate = hit("Teardrop", releases=2)
    remix = replace(
        hit("Teardrop (remix)"), recording=replace(album.recording, isrcs=("GBAAA9800325",))
    )

    ordered = rerank.by_isrc_order([remix, duplicate, album], ["GBAAA9800322", "GBAAA9800325"], "")

    assert ordered == [album, duplicate, remix]


# --- Deezer ----------------------------------------------------------------------------


def test_deezer_is_asked_for_ten_hits_of_what_was_typed() -> None:
    api = RecordedDeezer({"teardorp masive atack": deezer_recorded("teardorp masive atack")})

    Deezer(api).isrcs("teardorp masive atack")

    (sent,) = api.sent
    assert sent.startswith("https://api.deezer.com/search?")
    assert parse_qs(urlsplit(sent).query) == {"q": ["teardorp masive atack"], "limit": ["10"]}


def test_deezers_isrcs_are_its_hits_in_order_each_once_and_only_real_ones() -> None:
    answer = deezer_recorded("massiveattack teardrop")
    data = read_objects(answer, "data")
    data[1]["isrc"] = ""
    data[2]["isrc"] = "gb-aaa-98-00324"
    answer["data"] = data
    api = RecordedDeezer({"massiveattack teardrop": answer})

    found = Deezer(api).isrcs("massiveattack teardrop")

    assert found[:3] == ["GBAAA9800322", "GBAAA9800324", "GB2DY2500019"]
    assert len(found) == len(set(found)) == 7


@pytest.mark.parametrize(
    ("failure", "busy"),
    [
        (SpotifyHTTPError(429, "u", "Too Many Requests"), True),
        (SpotifyHTTPError(503, "u", "Service Unavailable"), True),
        (SpotifyHTTPError(500, "u", "Internal Server Error"), False),
        (SpotifyError("could not reach u: timed out"), False),
    ],
)
def test_deezer_failing_says_whether_it_was_busy(failure: SpotifyError, busy: bool) -> None:
    api = RecordedDeezer()
    api.fail(failure)

    with pytest.raises(DeezerError) as raised:
        Deezer(api).isrcs("teardrop")

    assert isinstance(raised.value, DeezerBusy) is busy


@pytest.mark.parametrize(("code", "busy"), [(4, True), (700, True), (800, False)])
def test_deezer_saying_error_in_a_200_says_whether_it_was_busy(code: int, busy: bool) -> None:
    api = RecordedDeezer({"teardrop": {"error": {"type": "Exception", "code": code}}})

    with pytest.raises(DeezerError) as raised:
        Deezer(api).isrcs("teardrop")

    assert isinstance(raised.value, DeezerBusy) is busy
