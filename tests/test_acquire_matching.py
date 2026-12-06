"""The duration filter: the only thing standing between a library and a live album."""

from __future__ import annotations

import pytest

from deadwax.acquire import matching
from deadwax.acquire.matching import DURATION_TOLERANCE_SECONDS, choose, rejection
from deadwax.acquire.ytdlp import Candidate

#: The manifest's duration for the recording every test below is looking for.
SMOKESTACK_MS = 191_000

STUDIO = Candidate("StudioSmoke", "Smokestack Lightning", 191)
LIVE = Candidate("LiveNewport", "Smokestack Lightning (Live at Newport 1966)", 372)
HOUR_LOOP = Candidate("HourLoopVid", "Smokestack Lightning [1 HOUR LOOP]", 3600)
RADIO_EDIT = Candidate("RadioEditV1", "Smokestack Lightning (Radio Edit)", 154)
UNTIMED = Candidate("zzzzzzzzzzz", "Smokestack Lightning", None)


def test_an_exact_match_is_accepted() -> None:
    assert rejection(STUDIO, SMOKESTACK_MS) is None


@pytest.mark.parametrize("candidate", [LIVE, HOUR_LOOP, RADIO_EDIT], ids=lambda c: c.title)
def test_a_different_arrangement_is_rejected(candidate: Candidate) -> None:
    """Scenario: Duration mismatch is rejected."""
    reason = rejection(candidate, SMOKESTACK_MS)

    assert reason is not None
    assert candidate.video_id in reason


@pytest.mark.parametrize("drift", [-DURATION_TOLERANCE_SECONDS, 0, DURATION_TOLERANCE_SECONDS])
def test_the_tolerance_is_inclusive(drift: int) -> None:
    """Two services routinely differ by a second of leading silence. That is not a mismatch."""
    candidate = Candidate("StudioSmoke", "Smokestack Lightning", 191 + drift)

    assert rejection(candidate, SMOKESTACK_MS) is None


@pytest.mark.parametrize("drift", [-DURATION_TOLERANCE_SECONDS - 1, DURATION_TOLERANCE_SECONDS + 1])
def test_one_second_past_the_tolerance_is_rejected(drift: int) -> None:
    candidate = Candidate("StudioSmoke", "Smokestack Lightning", 191 + drift)

    assert rejection(candidate, SMOKESTACK_MS) is not None


def test_a_candidate_with_no_duration_cannot_be_accepted() -> None:
    """The filter is the whole check. A candidate it cannot run on is not a match."""
    reason = rejection(UNTIMED, SMOKESTACK_MS)

    assert reason is not None
    assert "no duration" in reason


def test_the_next_candidate_is_tried_after_a_rejection() -> None:
    """Scenario: Duration mismatch is rejected — "and the next candidate is tried"."""
    choice = choose([LIVE, HOUR_LOOP, STUDIO], SMOKESTACK_MS)

    assert choice.candidate == STUDIO
    assert len(choice.rejected) == 2


def test_relevance_order_breaks_a_tie_between_two_acceptable_candidates() -> None:
    """Both pass; the search engine's own ordering is better information than arithmetic."""
    closer = Candidate("aaaaaaaaaaa", "Smokestack Lightning (remaster)", 191)
    first = Candidate("bbbbbbbbbbb", "Smokestack Lightning", 194)

    assert choose([first, closer], SMOKESTACK_MS).candidate == first


def test_nothing_acceptable_is_reported_with_every_rejection() -> None:
    choice = choose([LIVE, HOUR_LOOP, RADIO_EDIT], SMOKESTACK_MS)

    assert not choice.found
    reason = matching.no_match_reason(choice, considered=3)
    for candidate in (LIVE, HOUR_LOOP, RADIO_EDIT):
        assert candidate.video_id in reason


def test_an_empty_result_page_says_so_rather_than_blaming_the_filter() -> None:
    choice = choose([], SMOKESTACK_MS)

    assert not choice.found
    assert "no results" in matching.no_match_reason(choice, considered=0)


def test_the_rejection_reason_names_the_direction_of_the_drift() -> None:
    """A human reading unmatched.csv needs "too long" or "too short", not "wrong"."""
    assert "+181s" in (rejection(LIVE, SMOKESTACK_MS) or "")
    assert "-37s" in (rejection(RADIO_EDIT, SMOKESTACK_MS) or "")


# --- Censored uploads -------------------------------------------------------
#
# Invented search results, in the shape of the real ones for the one track in
# this library confirmed to have been fetched from a censored upload. The
# manifest's duration is 197,760ms, and the only two candidates of that length
# are the clean edit and a lyrics video -- censoring does not change a track's
# length, which is the whole problem.

CLEAN = Candidate("CleanUpload", "Mellowman - Because I Stayed Up (Clean Version)", 198)
LYRICS = Candidate("LyricsUpld1", "Mellowman - Because I Stayed Up (Lyrics)", 198)
UNCENSORED_LONGER = Candidate("UncensoredX", "MellowMan - Because I Stayed Up (Uncensored) HD", 314)

HIGH_MS = 197_760


def test_a_censored_upload_is_refused_for_a_track_released_explicit() -> None:
    reason = rejection(CLEAN, HIGH_MS, explicit=True)

    assert reason is not None
    assert "censored" in reason


def test_the_same_upload_is_fine_when_the_manifest_does_not_say_explicit() -> None:
    """Nothing is guessed at: only a positive answer is acted on."""
    assert rejection(CLEAN, HIGH_MS, explicit=False) is None
    assert rejection(CLEAN, HIGH_MS, explicit=None) is None
    assert rejection(CLEAN, HIGH_MS) is None


def test_an_uncensored_candidate_further_down_is_taken_instead() -> None:
    """The censored upload is passed over, not preferred against."""
    choice = choose([CLEAN, UNCENSORED_LONGER, LYRICS], HIGH_MS, explicit=True)

    assert choice.candidate is LYRICS


def test_without_the_flag_the_censored_upload_wins_as_it_always_did() -> None:
    """What actually happened to this track, and the regression this must not undo."""
    choice = choose([CLEAN, UNCENSORED_LONGER, LYRICS], HIGH_MS)

    assert choice.candidate is CLEAN


def test_duration_still_rejects_an_uncensored_upload_of_a_different_cut() -> None:
    """(Uncensored) does not make a 314s upload the 198s recording the manifest names."""
    assert rejection(UNCENSORED_LONGER, HIGH_MS, explicit=True) is not None


def test_only_censored_candidates_is_reported_as_its_own_problem() -> None:
    """Not "YouTube does not have it" — it has it, and will only offer it censored."""
    choice = choose([CLEAN], HIGH_MS, explicit=True)

    reason = matching.no_match_reason(choice, 1)
    assert "censored" in reason
    assert "youtube_id column" in reason


@pytest.mark.parametrize(
    "title",
    [
        "Artist - Song (Clean)",
        "Artist - Song [Clean]",
        "Artist - Song (Clean Version)",
        "Artist - Song (clean edit)",
        "Artist - Song (Censored)",
        "Artist - Song (Bleeped)",
        "Artist - Song (No Swearing)",
        "Artist - Song (Family Friendly)",
    ],
)
def test_the_shapes_an_upload_labels_itself_with(title: str) -> None:
    assert matching.is_censored(Candidate("zzzzzzzzzzz", title, 198))


@pytest.mark.parametrize(
    "title",
    [
        # The song is called Clean. A bare word anywhere would reject it.
        "Taylor Swift - Clean",
        "Clean Bandit - Rather Be",
        # A legitimately different recording a manifest may itself be naming,
        # and explicit radio edits exist.
        "Artist - Song (Radio Edit)",
        "Artist - Song (Official Video)",
        "Artist - Song (Cleaning Out My Closet)",
    ],
)
def test_what_a_title_check_must_never_reject(title: str) -> None:
    assert not matching.is_censored(Candidate("zzzzzzzzzzz", title, 198))


# --- a row with no Spotify record to say whether it is explicit (#30) -------


def test_an_unknown_flag_refuses_a_censored_upload_when_asked_to() -> None:
    reason = rejection(CLEAN, HIGH_MS, explicit=None, unknown_is_explicit=True)

    assert reason is not None
    assert "censored" in reason
    assert "released explicit" not in reason


def test_a_known_clean_answer_is_still_believed() -> None:
    assert rejection(CLEAN, HIGH_MS, explicit=False, unknown_is_explicit=True) is None


def test_an_uncensored_candidate_is_taken_on_an_unknown_flag() -> None:
    choice = choose([CLEAN, UNCENSORED_LONGER, LYRICS], HIGH_MS, unknown_is_explicit=True)

    assert choice.candidate is LYRICS


def test_only_censored_candidates_on_an_unknown_flag_claim_no_label_answer() -> None:
    choice = choose([CLEAN], HIGH_MS, unknown_is_explicit=True)

    reason = matching.no_match_reason(choice, 1)
    assert "censored" in reason
    assert "nothing in the manifest says this recording was released clean" in reason
    assert "youtube_id column" in reason


# --- performance cuts (#50) --------------------------------------------------
#
# The library's Wannabe was the first of these: a TV show's full-performance
# upload, invented here in its shape, whose search length sat inside the window
# and whose title never says "live".

WANNABE_MS = 173_026

WANNABE_PERFORMANCE = Candidate(
    "PerfWannabe",
    "The Spice Girls & NOVELLA — Wannabe (Full Performance from LATE SET) | Lumen TV",
    168,
    "Lumen TV",
)
WANNABE_TOPIC = Candidate("TopicWannab", "Wannabe", 173, "Spice Girls - Topic")
WANNABE_VIDEO = Candidate("aaaaaaaaaaa", "Spice Girls - Wannabe (Official Music Video)", 174, "")
WEMBLEY = Candidate("bbbbbbbbbbb", "Spice Girls - Wannabe (Live at Wembley Stadium)", 170, "")


def test_the_wannabe_performance_is_refused_for_the_studio_row() -> None:
    """Scenario: The Wannabe performance is refused."""
    choice = choose([WANNABE_PERFORMANCE, WANNABE_TOPIC], WANNABE_MS, artists=["Spice Girls"])

    assert choice.candidate is WANNABE_TOPIC
    assert choice.rejected == (
        f"{WANNABE_PERFORMANCE.describe()}: a live or performance cut, and the manifest names none",
    )


def test_a_row_that_names_a_live_version_still_gets_one() -> None:
    """Scenario: A row that names a live version still gets one."""
    named = matching.names_performance("Wannabe - Live at Wembley", "Spice")

    assert named
    assert choose([WEMBLEY], WANNABE_MS, performance_named=named).candidate is WEMBLEY


def test_an_album_that_is_a_live_album_names_the_version() -> None:
    assert matching.names_performance("Wannabe", "Live at Wembley")
    assert matching.names_performance("All Apologies", "MTV Unplugged in New York")
    assert not matching.names_performance("Wannabe", "Spice")
    assert not matching.names_performance("Live Forever", "Definitely Maybe")
    assert not matching.names_performance(None, None)


@pytest.mark.parametrize(
    "album",
    ["No Need To Argue (The Complete Sessions 1994-1995)", "The Sun Sessions", "Rehearsal Tapes"],
)
def test_an_album_of_recording_sessions_is_not_a_performance(album: str) -> None:
    """The Cranberries' Zombie, on a deluxe reissue, was exempted from the check by this."""
    assert not matching.names_performance("Zombie", album)


def test_a_song_with_live_in_its_name_is_not_a_performance() -> None:
    """Scenario: A song with "live" in its name is not mistaken for a performance."""
    song = Candidate("ccccccccccc", "Oasis - Live Forever (Official Video)", 277)

    assert choose([song], 277_000).candidate is song


@pytest.mark.parametrize(
    "title",
    [
        "Artist - Song (Live)",
        "Artist - Song [Live at the Apollo 1962]",
        "Artist - Song (Live From The Royal Albert Hall)",
        "Artist - Song (Full Performance from LATE SET) | Lumen TV",
        "Artist - Song (Acoustic Version)",
        "Artist - Song (MTV Unplugged)",
        "Artist - Song (Studio Session)",
        "Artist - Song (Official Live Video)",
        "Artist - Song (In Concert)",
        "Artist - Song - Live",
        "Artist - Song - Live 1997",
        "Artist - Song – Live at Glastonbury",
        "Artist - Song — Live @ Wembley",
        "Artist - Song | Live Version",
        "Artist - Song | Acoustic",
        "Artist: Tiny Desk Concert",
        "Artist - Song | A COLORS SHOW",
        "Artist performs Song on KEXP",
        "Artist - Song (BBC Radio 1 Live Lounge)",
        "Artist - Song | Later... with Jools Holland",
    ],
)
def test_the_shapes_a_performance_labels_itself_with(title: str) -> None:
    assert matching.is_performance(Candidate("zzzzzzzzzzz", title, 198))


@pytest.mark.parametrize(
    "title",
    [
        "Oasis - Live Forever",
        "Wings - Live and Let Die (Official Audio)",
        "Bon Jovi - Livin' On A Prayer",
        "Live - Lightning Crashes (Official Video)",
        "Staying Alive (Remastered 2011)",
        "Artist - Song (Official Video)",
        "Artist - Song (Radio Edit)",
        "Artist - Song (Lyrics)",
        "Artist - Delivery",
        "Olivia Rodrigo - deja vu",
    ],
)
def test_what_a_performance_check_must_never_reject(title: str) -> None:
    assert not matching.is_performance(Candidate("zzzzzzzzzzz", title, 198))


def test_a_release_called_a_session_is_not_a_performance() -> None:
    """Bizarrap's sessions are the releases, and are titled without brackets."""
    official = Candidate("ddddddddddd", "SHAKIRA || BZRP Music Sessions #53", 218, "Bizarrap")
    topic = Candidate(
        "iiiiiiiiiii", "Shakira: Bzrp Music Sessions, Vol. 53", 218, "Bizarrap - Topic"
    )

    assert not matching.is_performance(official)
    assert not matching.is_performance(topic)


def test_a_bracketed_session_is_exempt_when_the_row_names_one() -> None:
    session = Candidate("jjjjjjjjjjj", "Artist - Song (Spotify Sessions)", 218)
    named = matching.names_performance("Song (Spotify Sessions)", None)

    assert named
    assert choose([session], 218_000, performance_named=named).candidate is session


def test_the_labels_audio_wins_among_results_that_all_pass() -> None:
    """Scenario: The label's audio wins among results that all pass."""
    lyrics = Candidate("eeeeeeeeeee", "Spice Girls - Wannabe (Lyrics)", 173, "Lyrics Hub")

    choice = choose([WANNABE_VIDEO, lyrics, WANNABE_TOPIC], WANNABE_MS, artists=["Spice Girls"])

    assert choice.candidate is WANNABE_TOPIC


def test_another_artists_topic_channel_is_not_preferred() -> None:
    """A cover sits on its own artist's Topic channel, inside the window just as well."""
    cover = Candidate("fffffffffff", "Wannabe", 173, "Kidz Bop Kids - Topic")

    choice = choose([WANNABE_VIDEO, cover], WANNABE_MS, artists=["Spice Girls"])

    assert choice.candidate is WANNABE_VIDEO


def test_a_topic_channel_is_matched_however_the_artist_is_spelled() -> None:
    topic = Candidate("ggggggggggg", "Sóley", 200, "BEYONCÉ - Topic")

    assert matching.is_release_audio(topic, ["Beyoncé"])
    assert not matching.is_release_audio(topic, [])


def test_a_topic_channel_does_not_rescue_a_performance() -> None:
    """Topic channels carry live albums too. The marker still applies."""
    live_topic = Candidate("hhhhhhhhhhh", "Wannabe - Live", 172, "Spice Girls - Topic")

    choice = choose([live_topic, WANNABE_VIDEO], WANNABE_MS, artists=["Spice Girls"])

    assert choice.candidate is WANNABE_VIDEO


def test_every_result_a_performance_is_reported_as_its_own_problem() -> None:
    """Scenario: Every result is a performance."""
    choice = choose([WANNABE_PERFORMANCE, WEMBLEY], WANNABE_MS)

    assert not choice.found
    assert choice.performances == 2
    reason = matching.no_match_reason(choice, 2)
    assert "all 2 candidate(s) are live or performance cuts" in reason
    assert "youtube_id column" in reason


def test_a_live_cut_refused_for_its_length_is_counted_as_a_length_rejection() -> None:
    """Mixed reasons get the full list, not a claim that every one was a performance."""
    choice = choose([LIVE, WANNABE_PERFORMANCE], WANNABE_MS)

    assert choice.performances == 1
    assert "no candidate within" in matching.no_match_reason(choice, 2)


@pytest.mark.parametrize(
    ("title", "song"),
    [
        ("Portugal. The Man - Live In The Moment (Official Video)", "Live In The Moment"),
        ("Kasabian - Live On (Official Audio)", "Live On"),
        ("Kasabian - Live On", "Live On - Remastered 2019"),
    ],
)
def test_a_song_called_live_something_is_not_a_performance_of_itself(title: str, song: str) -> None:
    """Without the row's title these read exactly like "Artist - Live in Paris"."""
    upload = Candidate("zzzzzzzzzzz", title, 198)

    assert matching.is_performance(upload)
    assert not matching.is_performance(upload, song)


def test_the_song_is_taken_out_once_and_a_label_after_it_still_counts() -> None:
    upload = Candidate("zzzzzzzzzzz", "Kasabian - Live On - Live at Wembley", 198)

    assert matching.is_performance(upload, "Live On")


def test_a_bracketed_label_counts_whatever_the_song_is_called() -> None:
    assert matching.is_performance(Candidate("zzzzzzzzzzz", "Live On (Live)", 198), "Live On")


def test_a_show_is_read_off_the_channel_too() -> None:
    upload = Candidate("zzzzzzzzzzz", "Artist - Song", 198, uploader="KEXP")

    assert matching.is_performance(upload)


def test_choose_hands_the_row_title_to_the_performance_check() -> None:
    song = Candidate("kkkkkkkkkkk", "Kasabian - Live On (Official Audio)", 198)

    assert choose([song], 198_000, song="Live On").candidate is song
    assert choose([song], 198_000).candidate is None
