"""AcoustID: which recording a file's audio is, without trusting what it was called (#51).

The responses under fixtures/acoustid are AcoustID's own, recorded on
2026-10-29 from this library's files: Billy Boy (a confirmed match), a TV
show's full-performance upload of Wannabe (no match at all), the Lyceum "No
Woman, No Cry" (a live recording also on compilations and a single), Slaid
Cleaves' "Breakfast in Hell" (recorded on 2026-10-31, a recording only on the
live album the manifest names), and the refusal a bad key gets.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from deadwax.library import acoustid
from deadwax.library.acoustid import Kind, Match, ReleaseGroup, classify
from deadwax.resolve.musicbrainz import RateLimiter
from deadwax.snapshot.jsonread import as_object
from deadwax.snapshot.transport import SpotifyError, SpotifyHTTPError

if TYPE_CHECKING:
    from collections.abc import Mapping

    from deadwax.snapshot.jsonread import JsonObject

FIXTURES = Path(__file__).parent / "fixtures" / "acoustid"

BILLY_BOY_MBID = "96265f22-98a5-4742-86e9-0436d8aac4ef"
LYCEUM_MBID = "75ece8f3-eada-4804-b651-5e4d1fc3f823"
BREAKFAST_IN_HELL_MBID = "4dc42fb1-0836-4d53-ad01-06c6dc5cf952"

PLAIN = ReleaseGroup("An Album")
LIVE_ALBUM = ReleaseGroup("Live at Somewhere", ("Live",))
COMPILATION = ReleaseGroup("Best Of", ("Compilation",))


def recorded(name: str) -> JsonObject:
    return as_object(json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8")))


class OneAnswer:
    """A transport that answers every request the same way, and remembers it."""

    def __init__(self, answer: JsonObject | SpotifyError) -> None:
        self._answer = answer
        self.forms: list[dict[str, str]] = []
        self.urls: list[str] = []

    def request(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        form: Mapping[str, str] | None = None,
    ) -> JsonObject:
        assert method == "POST"
        self.urls.append(url)
        self.forms.append(dict(form or {}))
        if isinstance(self._answer, SpotifyError):
            raise self._answer
        return self._answer


def client(answer: JsonObject | SpotifyError) -> tuple[acoustid.Client, OneAnswer, list[float]]:
    """A client on a clock that never moves, so every gap it keeps is a recorded sleep."""
    transport = OneAnswer(answer)
    slept: list[float] = []
    limiter = RateLimiter(acoustid.SECONDS_BETWEEN_REQUESTS, sleep=slept.append, clock=lambda: 0.0)
    return acoustid.Client("the-key", transport, limiter=limiter), transport, slept


# --- the client ---------------------------------------------------------------


def test_a_lookup_sends_the_fingerprint_in_the_body() -> None:
    lookup, transport, _ = client(recorded("lookup_billy_boy"))

    lookup.lookup("AQAAfingerprint", 136)

    assert transport.urls == [acoustid.API_URL]
    [form] = transport.forms
    assert form["fingerprint"] == "AQAAfingerprint"
    assert form["duration"] == "136"
    assert form["meta"] == "recordings releasegroups"
    assert form["client"] == "the-key"


def test_lookups_are_held_to_three_a_second() -> None:
    lookup, _, slept = client(recorded("lookup_billy_boy"))

    for _ in range(3):
        lookup.lookup("AQAA", 136)

    assert slept == [pytest.approx(1 / 3), pytest.approx(1 / 3)]


def test_the_real_response_parses_into_its_recordings() -> None:
    matches = acoustid.parse(recorded("lookup_billy_boy"))

    assert {match.recording_id for match in matches} == {BILLY_BOY_MBID}
    assert all(match.score > 0.9 for match in matches)
    # A plain single carries no secondary types at all.
    assert [group.types for group in matches[0].release_groups] == [()]


def test_a_release_group_is_read_with_its_title() -> None:
    matches = acoustid.parse(recorded("lookup_breakfast_in_hell"))

    assert [match.release_groups for match in matches] == [
        (ReleaseGroup("Sorrow and Smoke", ("Live",)),)
    ]


def test_no_match_is_an_empty_answer_rather_than_an_error() -> None:
    lookup, _, _ = client(recorded("lookup_wannabe_performance"))

    assert lookup.lookup("AQAA", 167) == ()


def test_a_bad_key_is_an_error_that_does_not_repeat_the_key() -> None:
    body = recorded("lookup_invalid_key")
    refusal = SpotifyHTTPError(400, acoustid.API_URL, str(as_object(body["error"])["message"]))
    lookup, _, _ = client(refusal)

    with pytest.raises(acoustid.AcoustIDError) as raised:
        lookup.lookup("AQAA", 100)

    assert "invalid API key" in str(raised.value)
    assert "the-key" not in str(raised.value)


def test_an_error_status_in_a_200_is_still_an_error() -> None:
    lookup, _, _ = client(recorded("lookup_invalid_key"))

    with pytest.raises(acoustid.AcoustIDError, match="invalid API key"):
        lookup.lookup("AQAA", 100)


def test_an_unreachable_service_is_an_acoustid_error() -> None:
    lookup, _, _ = client(SpotifyError("could not reach api.acoustid.org"))

    with pytest.raises(acoustid.AcoustIDError, match="could not be reached"):
        lookup.lookup("AQAA", 100)


# --- what the matches say -----------------------------------------------------


def test_the_manifests_own_recording_confirms_the_file() -> None:
    verdict = classify(acoustid.parse(recorded("lookup_billy_boy")), mbid=BILLY_BOY_MBID, title="x")

    assert verdict.kind is Kind.CONFIRMED
    assert BILLY_BOY_MBID in verdict.evidence


def test_the_same_song_on_a_plain_release_confirms_a_file_with_no_mbid() -> None:
    matches = acoustid.parse(recorded("lookup_billy_boy"))

    assert classify(matches, mbid=None, title="Billy Boy").kind is Kind.CONFIRMED


def test_no_match_says_nothing_about_the_file() -> None:
    """Scenario: the Wannabe performance is in no AcoustID cluster at all."""
    verdict = classify((), mbid="5ea9b1c8-f786-474a-897b-544573e87a7c", title="Wannabe")

    assert verdict.kind is Kind.UNKNOWN


def test_a_live_recording_on_compilations_is_not_confirmed_as_studio() -> None:
    """The Lyceum take is on Legend and a plain single, and is still a live recording."""
    matches = acoustid.parse(recorded("lookup_no_woman_no_cry_lyceum"))

    verdict = classify(matches, mbid=None, title="No Woman, No Cry")

    assert verdict.kind is Kind.UNKNOWN
    assert "live" in verdict.evidence


def test_the_manifests_live_recording_is_confirmed_when_it_names_it() -> None:
    matches = acoustid.parse(recorded("lookup_no_woman_no_cry_lyceum"))

    assert classify(matches, mbid=LYCEUM_MBID, title="whatever").kind is Kind.CONFIRMED


def test_matches_only_on_live_albums_are_live() -> None:
    """Scenario: The check finds a live cut from its audio without asking YouTube."""
    matches = (
        Match("aaaaaaaa-0000-0000-0000-000000000001", "Wannabe", 0.97, (LIVE_ALBUM,)),
        Match("aaaaaaaa-0000-0000-0000-000000000002", "Wannabe (live)", 0.95, (COMPILATION,)),
    )

    verdict = classify(matches, mbid="5ea9b1c8-f786-474a-897b-544573e87a7c", title="Wannabe")

    assert verdict.kind is Kind.LIVE
    assert "aaaaaaaa-0000-0000-0000-000000000001" in verdict.evidence


def test_a_compilation_alone_is_no_evidence_of_a_studio_release() -> None:
    matches = (Match("aaaaaaaa-0000-0000-0000-000000000003", "Wannabe", 0.97, (COMPILATION,)),)

    assert classify(matches, mbid=None, title="Wannabe").kind is Kind.UNKNOWN


def test_a_weak_match_is_ignored() -> None:
    matches = (Match("aaaaaaaa-0000-0000-0000-000000000004", "Wannabe", 0.3, (PLAIN,)),)

    assert classify(matches, mbid=None, title="Wannabe").kind is Kind.UNKNOWN


def test_a_different_song_settles_nothing() -> None:
    other = "aaaaaaaa-0000-0000-0000-000000000005"
    matches = (Match(other, "Say You'll Be There", 0.97, (PLAIN,)),)

    verdict = classify(matches, mbid=None, title="Wannabe")

    assert verdict.kind is Kind.UNKNOWN
    assert "Say You'll Be There" in verdict.evidence


# --- a live album the manifest names (#57) -------------------------------------


@pytest.mark.parametrize("album", ["Sorrow & Smoke", "Sorrow and Smoke", "SORROW & SMOKE"])
def test_the_live_album_the_manifest_names_confirms_the_file(album: str) -> None:
    """Scenario: The manifest's album is the live release AcoustID found."""
    matches = acoustid.parse(recorded("lookup_breakfast_in_hell"))

    verdict = classify(matches, mbid=None, title="Breakfast in Hell", album=album)

    assert verdict.kind is Kind.CONFIRMED
    assert "Sorrow and Smoke" in verdict.evidence
    assert BREAKFAST_IN_HELL_MBID in verdict.evidence


def test_a_studio_albums_file_that_matches_only_a_live_album_is_still_live() -> None:
    """Scenario: A studio album's file that matches only a live album is still flagged."""
    matches = acoustid.parse(recorded("lookup_breakfast_in_hell"))

    verdict = classify(matches, mbid=None, title="Breakfast in Hell", album="Wishbones")

    assert verdict.kind is Kind.LIVE


@pytest.mark.parametrize(
    ("album", "live_album"),
    [
        ("Dystopia", "Dystopia (Live)"),
        ("Dystopia", "Dystopia - Live in Wacken"),
        ("Houdini", "Houdini (London sessions)"),
    ],
)
def test_a_live_album_named_after_the_studio_one_is_not_the_one_the_row_names(
    album: str, live_album: str
) -> None:
    """The bracket or dash is where an album says it is live, so it is compared too."""
    matches = (
        Match(
            "aaaaaaaa-0000-0000-0000-000000000007",
            "Dystopia",
            0.97,
            (ReleaseGroup(live_album, ("Live",)),),
        ),
    )

    verdict = classify(matches, mbid=None, title="Dystopia", album=album)

    assert verdict.kind is Kind.LIVE


def test_a_live_album_titled_like_the_studio_one_settles_nothing_by_name() -> None:
    """MusicBrainz has a live British Steel as well as the studio one.

    The row's album names both, so the name cannot say which take it wanted,
    and the audio decides as it did before #57.
    """
    matches = (
        Match(
            "c791c0db-0000-0000-0000-000000000000",
            "Breaking the Law",
            0.97,
            (ReleaseGroup("British Steel", ("Live",)),),
        ),
        Match(
            "da6969f9-0000-0000-0000-000000000000",
            "Breaking the Law",
            0.97,
            (ReleaseGroup("British Steel"),),
        ),
    )

    verdict = classify(matches, mbid=None, title="Breaking the Law", album="British Steel")

    assert "the live album the manifest's row names" not in verdict.evidence
    assert verdict.kind is Kind.UNKNOWN


def test_a_live_take_on_the_studio_albums_own_release_group_is_still_live() -> None:
    """A deluxe edition's bonus live take shares the studio album's release group.

    Only a release group MusicBrainz types Live is one the manifest can be
    asking for by naming it; the studio album's name says nothing about a
    recording titled live.
    """
    matches = (
        Match(
            "aaaaaaaa-0000-0000-0000-000000000006", "Wannabe (live)", 0.97, (ReleaseGroup("Spice"),)
        ),
    )

    verdict = classify(matches, mbid=None, title="Wannabe", album="Spice")

    assert verdict.kind is Kind.LIVE


@pytest.mark.parametrize(
    ("ours", "theirs"),
    [
        ("Wannabe - Radio Edit", "Wannabe"),
        ("Wannabe (Remastered 2019)", "wannabe"),
        ("Déjà Vu", "Deja Vu"),
        ("No Woman, No Cry", "No Woman No Cry"),
    ],
)
def test_titles_are_compared_as_the_song_they_name(ours: str, theirs: str) -> None:
    assert acoustid.song_of(ours) == acoustid.song_of(theirs)
