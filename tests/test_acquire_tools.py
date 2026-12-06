"""The two external tools: what deadwax asks them, and what it reads back.

The fixtures under ``tests/fixtures/ytdlp/`` and ``tests/fixtures/spotdl/`` are
trimmed recordings of real output. Nothing here starts a process.

``download_ok.txt`` and ``download_failed.txt`` are recordings of spotDL at
``--log-level DEBUG``, which is how deadwax runs it, with the settings dump cut
out -- it is several hundred lines and it carries spotDL's bundled
``genius_token``, which has no business in a committed file. Both therefore begin
mid-transcript, and both name an invented song and video in place of the real
ones, wrapped where the real ones wrapped. ``download_bot_detection.txt`` is
deliberately *not* re-recorded at DEBUG: obtaining one would mean provoking a
real challenge, which is the one thing this project must not do, and an honest
older recording beats a constructed transcript presented as a recording. The
wrapped DEBUG shape of a challenge is covered by a test built inline instead.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from deadwax.acquire import matching, spotdl, ytdlp
from deadwax.acquire.processes import Result, Subprocess, ToolUnavailableError
from deadwax.acquire.ytdlp import Failure
from deadwax.snapshot.manifest import Track

YTDLP_FIXTURES = Path(__file__).parent / "fixtures" / "ytdlp"
SPOTDL_FIXTURES = Path(__file__).parent / "fixtures" / "spotdl"

VIDEO_ID = "StudioSmoke"
SPOTIFY_ID = "0eGsygTp906u18L0Oimnem"
TEMPLATE = "/mnt/storage/MusicLibrary/{album-artist}/{album}/{title} [{isrc}].{output-ext}"


def recorded(directory: Path, name: str) -> str:
    return (directory / name).read_text(encoding="utf-8")


def result(stdout: str = "", stderr: str = "", returncode: int = 0) -> Result:
    return Result(("spotdl",), returncode, stdout, stderr)


def track(title: str = "Smokestack Lightning", artist: str = "Howlin' Wolf") -> Track:
    return Track(
        position=0,
        isrc="USMC15746289",
        spotify_id=SPOTIFY_ID,
        title=title,
        artists=(artist, "Willie Dixon"),
        album="Moanin' in the Moonlight",
        album_artist="Howlin' Wolf",
        duration_ms=191_000,
        added_at="2024-03-01T18:22:41Z",
    )


# --- yt-dlp: asking -------------------------------------------------------


def test_the_search_asks_youtube_and_downloads_nothing() -> None:
    argv = ytdlp.search_argv("Howlin' Wolf Smokestack Lightning", limit=5)

    assert argv[0] == ytdlp.EXECUTABLE
    assert "--flat-playlist" in argv
    assert argv[-1] == "ytsearch5:Howlin' Wolf Smokestack Lightning"
    assert not any(flag.startswith("--extract-audio") for flag in argv)


def test_the_search_is_not_youtube_music() -> None:
    """A flat read of music.youtube.com carries no duration, which leaves the one
    filter worth having with nothing to filter on."""
    argv = ytdlp.search_argv("anything")

    assert not any("music.youtube.com" in part for part in argv)


def test_a_candidate_with_no_duration_is_read_as_having_none() -> None:
    """The shape music.youtube.com actually returns, which #11 was blind to.

    Every fixture in this suite carried durations, so the suite agreed with the
    code rather than with the service and the command could not acquire a single
    track while the tests were green.
    """
    duration_less = (
        '{"id": "BXKBdSFEgT4", "title": "potsu - bossa uh // guitar tutorial"}\n'
        '{"id": "d8x_A8vs1a8", "title": "potsu - bossa uh"}\n'
    )

    candidates = ytdlp.parse_candidates(duration_less)

    assert [c.duration_seconds for c in candidates] == [None, None]


def test_nothing_can_be_chosen_when_no_candidate_has_a_duration() -> None:
    """And the reason says so, rather than blaming the track for not matching."""
    candidates = ytdlp.parse_candidates('{"id": "d8x_A8vs1a8", "title": "potsu - bossa uh"}\n')

    choice = matching.choose(candidates, 211_000)

    assert choice.candidate is None
    assert "no duration to check" in matching.no_match_reason(choice, len(candidates))


def test_the_search_ignores_a_user_config_that_could_re_encode() -> None:
    """A stray --audio-format mp3 in ~/.config/yt-dlp would break the one invariant."""
    assert "--ignore-config" in ytdlp.search_argv("anything")


def test_a_query_carries_the_artist_and_the_title_but_not_the_album() -> None:
    query = ytdlp.query_for(track())

    assert query == "Howlin' Wolf Smokestack Lightning"


def test_a_query_survives_a_track_with_nothing_to_search_for() -> None:
    bare = Track(0, None, None, None, (), None, None, None, None)

    assert ytdlp.query_for(bare) == ""


def test_a_query_full_of_punctuation_travels_as_one_argument() -> None:
    """A track title is arbitrary text and routinely contains & and #.

    It needs no escaping because it is one element of argv rather than part of a
    URL, and nothing between here and yt-dlp re-parses it.
    """
    argv = ytdlp.search_argv("Sam & Dave #1 / Hold On", limit=3)

    assert argv[-1] == "ytsearch3:Sam & Dave #1 / Hold On"
    assert argv.count("ytsearch3:Sam & Dave #1 / Hold On") == 1


def test_the_cookie_file_is_passed_only_when_there_is_one() -> None:
    assert "--cookies" not in ytdlp.search_argv("q")
    assert ytdlp.search_argv("q", cookie_file="cookies/youtube.txt")[-3:-1] == [
        "--cookies",
        "cookies/youtube.txt",
    ]


# --- yt-dlp: the JavaScript runtime ------------------------------------------


def direct_argv(js_runtime: str | None = None) -> list[str]:
    return ytdlp.download_argv(
        video_id="PSZxmZmBfnU", output_template="/lib/%(ext)s", js_runtime=js_runtime
    )


def test_a_direct_download_names_the_runtime_it_was_given() -> None:
    """Named explicitly, because yt-dlp only looks for deno on PATH and the copy
    spotDL downloads is on nobody's PATH."""
    argv = direct_argv("/home/me/.config/spotdl/deno")
    flag = argv.index("--js-runtimes")
    assert argv[flag + 1] == "deno:/home/me/.config/spotdl/deno"


def test_a_direct_download_without_a_runtime_passes_no_flag() -> None:
    assert "--js-runtimes" not in direct_argv()


def test_a_search_never_asks_for_a_runtime() -> None:
    """A flat search reads a results page and never runs the player's code."""
    assert "--js-runtimes" not in ytdlp.search_argv("q")


def an_executable(path: Path) -> Path:
    path.write_bytes(b"\x7fELF")
    path.chmod(0o755)
    return path


def test_deno_on_path_is_preferred(tmp_path: Path) -> None:
    """spotDL's own order, so both tools run the same binary."""
    downloaded = an_executable(tmp_path / "deno")
    found = ytdlp.find_js_runtime(which=lambda _: "/usr/bin/deno", candidates=(downloaded,))
    assert found == "/usr/bin/deno"


def test_spotdls_copy_is_used_when_none_is_on_path(tmp_path: Path) -> None:
    downloaded = an_executable(tmp_path / "deno")
    found = ytdlp.find_js_runtime(which=lambda _: None, candidates=(downloaded,))
    assert found == str(downloaded)


def test_a_copy_that_cannot_be_executed_is_not_a_runtime(tmp_path: Path) -> None:
    downloaded = tmp_path / "deno"
    downloaded.write_bytes(b"half a download")
    downloaded.chmod(0o644)
    assert ytdlp.find_js_runtime(which=lambda _: None, candidates=(downloaded,)) is None


def test_no_runtime_anywhere_is_none(tmp_path: Path) -> None:
    missing = tmp_path / "never-downloaded" / "deno"
    assert ytdlp.find_js_runtime(which=lambda _: None, candidates=(missing,)) is None


# --- yt-dlp: reading back -------------------------------------------------


def test_search_results_are_read_in_the_order_youtube_music_returned_them() -> None:
    candidates = ytdlp.parse_candidates(recorded(YTDLP_FIXTURES, "search_smokestack.jsonl"))

    assert [candidate.video_id for candidate in candidates] == [VIDEO_ID, "LiveNewport"]
    assert candidates[0].duration_seconds == 191
    assert candidates[0].title == "Smokestack Lightning"


def test_an_empty_result_page_is_no_candidates_rather_than_an_error() -> None:
    assert ytdlp.parse_candidates(recorded(YTDLP_FIXTURES, "search_empty.jsonl")) == []


def test_conversational_output_around_the_json_is_ignored() -> None:
    """yt-dlp prints deprecation banners and progress between its JSON lines."""
    noisy = (
        "WARNING: [youtube] Falling back to generic extractor\n"
        '{"id": "StudioSmoke", "title": "Smokestack Lightning", "duration": 191}\n'
        "[download] Finished\n"
        "{not json at all}\n"
    )

    candidates = ytdlp.parse_candidates(noisy)

    assert [candidate.video_id for candidate in candidates] == [VIDEO_ID]


def test_an_entry_with_only_a_watch_url_still_yields_its_id() -> None:
    line = '{"_type": "url", "url": "https://www.youtube.com/watch?v=StudioSmoke", "duration": 191}'

    assert ytdlp.parse_candidates(line)[0].video_id == VIDEO_ID


def test_a_duration_given_as_a_string_is_read_as_seconds() -> None:
    line = '{"id": "StudioSmoke", "duration_string": "3:11"}'

    assert ytdlp.parse_candidates(line)[0].duration_seconds == 191


@pytest.mark.parametrize(
    "raw",
    [
        VIDEO_ID,
        f"  {VIDEO_ID}  ",
        f"https://www.youtube.com/watch?v={VIDEO_ID}",
        f"https://music.youtube.com/watch?v={VIDEO_ID}&list=RDAMVM",
        f"https://youtu.be/{VIDEO_ID}?t=42",
    ],
)
def test_a_human_may_paste_an_id_or_any_watch_link(raw: str) -> None:
    assert ytdlp.parse_video_id(raw) == VIDEO_ID


def test_surrounding_whitespace_is_not_a_typo() -> None:
    """A copy out of a browser brings the newline with it. That is not an error."""
    assert ytdlp.parse_video_id(f"{VIDEO_ID}\n") == VIDEO_ID


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "not-an-id",
        "https://notyoutube.com/watch?v=StudioSmoke",
        "file:///etc/passwd",
        "--rm -rf",
        f"https://youtu.be/{VIDEO_ID}extra",
        # A percent-encoded newline inside the query. Stripping the raw value
        # cannot reach it — parse_qs decodes it afterwards — so only fullmatch
        # rejects it, and an id with one on the end would go into overrides.csv
        # and break that track for good.
        f"https://www.youtube.com/watch?v={VIDEO_ID}%0A",
        f"https://youtu.be/{VIDEO_ID}%0A",
    ],
)
def test_anything_that_is_not_a_video_id_is_refused(raw: str) -> None:
    """Whatever comes out of a hand-edited CSV ends up in an argv. Validate it there."""
    assert ytdlp.parse_video_id(raw) is None


# --- spotDL: asking -------------------------------------------------------


def download_argv(cookie_file: str | None = None) -> list[str]:
    return spotdl.download_argv(
        video_id=VIDEO_ID,
        spotify_id=SPOTIFY_ID,
        output_template=TEMPLATE,
        cookie_file=cookie_file,
    )


def test_the_download_never_puts_an_encoder_in_the_path() -> None:
    """The invariant: YouTube's ~160k Opus ceiling is not recoverable once spent."""
    argv = download_argv()

    assert argv[argv.index("--bitrate") + 1] == "disable"
    assert argv[argv.index("--format") + 1] == "opus"


def test_the_download_names_the_chosen_video_and_the_track_it_is() -> None:
    """spotDL's youtube|spotify syntax: these bytes, that metadata."""
    query = download_argv()[2]

    assert query == (
        f"https://music.youtube.com/watch?v={VIDEO_ID}|https://open.spotify.com/track/{SPOTIFY_ID}"
    )


def test_the_download_asks_youtube_music_and_stays_sequential() -> None:
    argv = download_argv()

    assert argv[argv.index("--audio") + 1] == "youtube-music"
    assert argv[argv.index("--threads") + 1] == "1"


def test_the_output_template_is_handed_straight_to_spotdl() -> None:
    argv = download_argv()

    assert argv[argv.index("--output") + 1] == TEMPLATE


def test_the_cookie_file_reaches_spotdl_only_when_configured() -> None:
    assert "--cookie-file" not in download_argv()
    assert download_argv("cookies/youtube.txt")[-2:] == ["--cookie-file", "cookies/youtube.txt"]


def test_the_download_asks_spotdl_loudly_enough_to_hear_yt_dlp() -> None:
    """spotDL's own words for a failure are "YT-DLP download error" and no more.

    Everything classification does runs on the reason underneath that, and the
    reason is logged at one level only. Measured against an age-restricted
    video: WARNING produced 163 bytes and INFO 406, neither naming the age gate.
    """
    argv = download_argv()

    assert argv[argv.index("--log-level") + 1] == "DEBUG"


def test_spotdl_fetches_no_lyrics_of_its_own() -> None:
    """A lyric spotDL embedded would be another tool's under #191, shutting out LRCLIB.

    ``--lyrics`` is ``nargs="*"`` in spotDL 4.5.2: bare, it is an empty provider
    list. It sits after the query, and the next word is a flag, so it can
    swallow neither the query nor another option's value.
    """
    argv = download_argv()
    query = argv[2]
    flag = argv.index("--lyrics")

    assert flag > argv.index(query)
    assert argv[flag + 1].startswith("--")
    assert argv.count("--lyrics") == 1


# --- spotDL: classifying --------------------------------------------------


def test_a_completed_download_is_a_clean_verdict() -> None:
    verdict = ytdlp.classify(result(recorded(SPOTDL_FIXTURES, "download_ok.txt")))

    assert verdict.ok
    assert not verdict.blocked


def test_a_bot_challenge_is_never_read_as_a_missing_song() -> None:
    """Scenario: Bot detection degrades safely — distinctly from a no-match."""
    verdict = ytdlp.classify(
        result(recorded(SPOTDL_FIXTURES, "download_bot_detection.txt"), returncode=1)
    )

    assert verdict.failure is Failure.BOT_DETECTION
    assert verdict.blocked


def test_a_bot_challenge_is_caught_even_when_spotdl_exits_zero() -> None:
    """spotDL reports a track it could not fetch and then finishes successfully."""
    verdict = ytdlp.classify(
        result(recorded(SPOTDL_FIXTURES, "download_bot_detection.txt"), returncode=0)
    )

    assert verdict.blocked


def test_a_typographic_apostrophe_is_still_a_bot_challenge() -> None:
    """YouTube's wording drifts. Matching on the whole sentence would be brittle."""
    assert ytdlp.classify(result("Sign in to confirm you’re not a bot", returncode=1)).blocked


def test_a_throttling_response_stops_the_run_too() -> None:
    assert ytdlp.classify(result(stderr="ERROR: HTTP Error 429: Too Many Requests")).blocked


def test_an_ordinary_download_failure_is_not_a_block() -> None:
    verdict = ytdlp.classify(result(recorded(SPOTDL_FIXTURES, "download_failed.txt"), returncode=1))

    assert verdict.failure is Failure.DOWNLOAD_FAILED
    assert not verdict.blocked


def test_an_unclassified_failure_names_the_problem_rather_than_the_query() -> None:
    """The detail is the ``reason`` column somebody acts on, so it has to say something.

    Recorded at ``--log-level DEBUG``, which production now always uses: the
    last line is a timing note and the most recent URL is the query that was
    *asked*, not the thing that went wrong. Taking either leaves every
    unclassified failure in ``unmatched.csv`` reading as a link.
    """
    detail = ytdlp.classify(
        result(recorded(SPOTDL_FIXTURES, "download_failed.txt"), returncode=1)
    ).detail

    assert "Error occurred while" in detail
    assert "http" not in detail.split(" ")[0]
    assert "Took 2 seconds" not in detail.split("reinitializing")[0]


def test_a_real_challenge_outranks_an_age_gate_in_the_same_output() -> None:
    """Scenario: a refusal is a refusal, whatever else the transcript mentions.

    The age gate is excused from the block list because its own wording quotes
    one -- not so that any age wording elsewhere can excuse a genuine refusal.
    Failing towards carrying on is the expensive direction: it means asking
    again an address that has said no.
    """
    verdict = ytdlp.classify(
        result(
            stdout="DEBUG Downloading Foo - Age Restricted using https://music.youtube.com/...",
            stderr="ERROR: [youtube] abc: Sign in to confirm you're not a bot",
            returncode=1,
        )
    )

    assert verdict.failure is Failure.BOT_DETECTION
    assert verdict.blocked


def test_a_throttling_response_outranks_an_unavailable_phrase() -> None:
    """A 429 with a takedown mentioned elsewhere must not be read as a takedown.

    This one costs more than a wasted pass if it is wrong: an unavailable
    verdict is written to the ``gone`` column, so output produced while the
    client was being refused would suppress that video id on every later run.
    """
    verdict = ytdlp.classify(
        result(
            stdout="DEBUG one candidate said Video unavailable",
            stderr="ERROR: HTTP Error 429: Too Many Requests",
            returncode=1,
        )
    )

    assert verdict.failure is Failure.BOT_DETECTION
    assert verdict.blocked


def test_an_age_gate_is_still_excused_when_it_quotes_the_block_wording() -> None:
    """The one exemption, kept: the whole sentence is what earns it."""
    verdict = ytdlp.classify(
        result(stderr="ERROR: [youtube] abc: Sign in to confirm your age", returncode=1)
    )

    assert verdict.failure is Failure.AGE_RESTRICTED
    assert not verdict.blocked


def test_the_block_wording_on_its_own_is_still_a_block() -> None:
    """The exemption is the whole age sentence, not the fragment it contains.

    ``sign in to confirm`` is in :data:`BLOCK_SIGNATURES` on its own precisely
    because the wording gets truncated, so excusing it whenever it appears --
    rather than only under the full age sentence -- would hand every truncated
    challenge a free pass.
    """
    verdict = ytdlp.classify(
        result(stderr="ERROR: [youtube] abc: Sign in to confirm", returncode=1)
    )

    assert verdict.failure is Failure.BOT_DETECTION
    assert verdict.blocked


def test_the_reason_names_the_extractor_failure_rather_than_the_query() -> None:
    """spotDL's re-report is a link and a shrug; the cause it wrapped is in the same output.

    This is the shape the spotDL path produces most often, and taking the last
    thing said leaves the report reading as a URL with a prefix in front of it.
    """
    wrapped = (
        "[02:00:00 AM] DEBUG asyncio_0 - Traceback (most      base.py:408\n"
        "                       recent call last):\n"
        "                       yt_dlp.utils.ExtractorError:\n"
        "                       WrappedVid1: Unable to extract\n"
        "                       player response; please report\n"
        "                       this issue\n"
        "AudioProviderError: YT-DLP download error -\n"
        "https://music.youtube.com/watch?v=WrappedVid1\n"
    )

    verdict = ytdlp.classify(result(stdout=wrapped, returncode=1))

    assert verdict.failure is Failure.DOWNLOAD_FAILED
    assert "Unable to extract player response" in verdict.detail


def test_a_credential_in_verbose_output_never_reaches_the_report() -> None:
    """DEBUG makes spotDL log its whole settings object, secrets included.

    The report is a file people paste into issues. spotDL's bundled default
    token is not the operator's, but an operator who sets their own is not owed
    a surprise.
    """
    noisy = (
        "[01:00:00 AM] ERROR MainThread - Error occurred while loading "
        "{'genius_token': 'alXXDbPZtK1m2RrZ8I4k', 'cookie_file': '/home/me/youtube.txt'}"
    )

    detail = ytdlp.classify(result(stdout=noisy, returncode=1)).detail

    assert "alXXDbPZtK1m2RrZ8I4k" not in detail
    assert "/home/me/youtube.txt" not in detail
    assert "[redacted]" in detail


def test_an_age_restricted_video_is_not_read_as_a_bot_challenge() -> None:
    """Scenario: the age gate is worded with a block phrase and must outrank it.

    yt-dlp says "Sign in to confirm your age", which contains "sign in to
    confirm" verbatim. Reading the block list first ended the run on one
    video's rating, every run it was reached in.
    """
    verdict = ytdlp.classify(
        result(stderr="ERROR: [youtube] dzX_OKRlqzI: Sign in to confirm your age", returncode=1)
    )

    assert verdict.failure is Failure.AGE_RESTRICTED
    assert not verdict.blocked


def test_the_other_age_restriction_wording_is_caught_too() -> None:
    """The same refusal reaches a different client as a flat statement."""
    verdict = ytdlp.classify(
        result(
            stderr="ERROR: [youtube] dzX_OKRlqzI: Sorry, this content is age-restricted",
            returncode=1,
        )
    )

    assert verdict.failure is Failure.AGE_RESTRICTED
    assert not verdict.blocked


def test_an_age_gate_wrapped_across_lines_is_still_an_age_gate() -> None:
    """Scenario: a wrapped phrase is still one phrase.

    spotDL relays yt-dlp's sentence through a renderer that hard-wraps at eighty
    columns, and the wrap falls inside it: "Sign in to confirm" survives whole
    and "confirm your age" does not. Read as raw text this is a bot challenge,
    so the run would stop on a video whose only problem is a rating -- and where
    the wrap falls depends on the length of a video id, so it is not even
    reliably wrong.
    """
    output = recorded(SPOTDL_FIXTURES, "download_age_restricted_wrapped.txt")
    # The fixture only proves anything while it keeps this shape. Reflow it and
    # the test passes for the wrong reason.
    assert "sign in to confirm" in output.lower()
    assert "confirm your age" not in output.lower()

    verdict = ytdlp.classify(result(output))

    assert verdict.failure is Failure.AGE_RESTRICTED
    assert not verdict.blocked


def test_a_bot_challenge_wrapped_across_lines_still_stops_the_run() -> None:
    """Flattening must not cost the case that shares its wording."""
    verdict = ytdlp.classify(
        result(stderr="ERROR: [youtube] Sign in to\n      confirm you're not a bot", returncode=1)
    )

    assert verdict.failure is Failure.BOT_DETECTION
    assert verdict.blocked


def test_a_download_that_landed_is_not_reclassified_by_verbose_output() -> None:
    """DEBUG output names the query, and a query may quote anything.

    The guarantee is the caller's -- a file on disk outranks the output -- but a
    clean verdict on ordinary verbose output is what keeps it from being tested.
    """
    verdict = ytdlp.classify(result(recorded(SPOTDL_FIXTURES, "download_ok.txt")))

    assert verdict.ok


def test_an_age_restricted_verdict_says_how_to_take_the_recording_elsewhere() -> None:
    detail = ytdlp.classify(result(stderr="this content is age-restricted", returncode=1)).detail

    assert "youtube_id" in detail
    assert "unmatched.csv" in detail


def test_a_deleted_video_is_not_an_ordinary_download_failure() -> None:
    """Scenario: a takedown does not heal, so it must not read as retryable."""
    verdict = ytdlp.classify(
        result(stderr="ERROR: [youtube] XK_RkH7aHb8: Video unavailable", returncode=1)
    )

    assert verdict.failure is Failure.UNAVAILABLE
    assert verdict.failure.answered_about_the_video
    assert not verdict.blocked


def test_a_members_only_video_is_gone_for_this_client_too() -> None:
    verdict = ytdlp.classify(
        result(
            stderr="ERROR: [youtube] 0VTI0uf4YNU: Join this channel to get access to "
            "members-only content like this video",
            returncode=1,
        )
    )

    assert verdict.failure is Failure.UNAVAILABLE


def test_an_ordinary_download_failure_is_not_permanent() -> None:
    """The distinction is what the next pass should do, so it has to hold."""
    verdict = ytdlp.classify(result(recorded(SPOTDL_FIXTURES, "download_failed.txt"), returncode=1))

    assert verdict.failure is Failure.DOWNLOAD_FAILED
    assert not verdict.failure.answered_about_the_video


def test_a_real_bot_challenge_still_outranks_an_ordinary_failure() -> None:
    """The age check runs first, so guard that it did not shadow the block list."""
    assert ytdlp.classify(result("Sign in to confirm you're not a bot", returncode=1)).blocked


def test_the_block_advice_names_the_two_things_worth_checking() -> None:
    """Cookies, if the user chose to use them, and traffic that is not on a VPN."""
    detail = ytdlp.classify(result("Sign in to confirm you're not a bot", returncode=1)).detail

    assert "cookies" in detail.lower()
    assert "vpn" in detail.lower()


def test_the_block_advice_gives_no_account_advice_and_no_detection_talk() -> None:
    """Rules 15 and 16: the loops still stop on its first words."""
    detail = ytdlp.classify(result("Sign in to confirm you're not a bot", returncode=1)).detail

    assert detail.startswith("YouTube answered with a bot challenge")
    assert "account" not in detail.lower()
    assert "flagged" not in detail.lower()


# --- the process boundary -------------------------------------------------


def test_a_missing_tool_says_how_to_install_it_rather_than_raising_oserror() -> None:
    with pytest.raises(ToolUnavailableError) as failure:
        Subprocess().run(["deadwax-no-such-tool"], timeout=5)

    assert "not on PATH" in str(failure.value)


def test_a_non_zero_exit_is_data_rather_than_an_exception() -> None:
    outcome = Subprocess().run([sys.executable, "-c", "raise SystemExit(3)"], timeout=30)

    assert outcome.returncode == 3
    assert not outcome.ok


def test_both_streams_are_captured_for_classification() -> None:
    script = "import sys; print('out'); print('err', file=sys.stderr)"

    outcome = Subprocess().run([sys.executable, "-c", script], timeout=30)

    assert "out" in outcome.output
    assert "err" in outcome.output


def test_a_tool_that_reads_stdin_gets_no_terminal_to_wait_on() -> None:
    """Nobody is at the keyboard during an unattended run."""
    outcome = Subprocess().run([sys.executable, "-c", "print(len(input()))"], timeout=30)

    assert not outcome.ok
