"""The scenarios #54 was specified in: a YouTube link pasted where the phone asks for a song.

yt-dlp is :class:`~request_phone.RecordedVideos`, answering by video id from the
dumps under ``tests/fixtures/ytdlp/``; Deezer and MusicBrainz are the recorded
ones every request test uses, so "nobody else was asked" is a count of what
they were sent.
"""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING
from urllib.parse import quote

import pytest
from conftest import YTDLP_FIXTURES, tool_output
from fake_navidrome import SMOKESTACK_KEY

from deadwax.acquire import pacing, pause
from deadwax.acquire.processes import ToolUnavailableError
from deadwax.library import identity
from deadwax.request import youtube
from deadwax.request.search import COOLDOWN_SECONDS
from deadwax.request.youtube import CACHE_SECONDS

if TYPE_CHECKING:
    from pathlib import Path

    from conftest import FakeClock
    from recorded_search import RecordedDeezer
    from request_phone import Answer, Phone

MUSIC_VIDEO = "MusicVideo1"
RICK_MS = 213_000
LIVE = "jfKfPfyJRdk"
PASTED = f"https://youtu.be/{MUSIC_VIDEO}?si=abc"
ADD_MUSIC_VIDEO = {"mbid": f"youtube:{MUSIC_VIDEO}", "playlist": "chill"}
MIX = f"RD{MUSIC_VIDEO}"
#: A YouTube Music curated playlist: ``RD`` like a mix, but a fixed list.
CURATED = "RDCLAK5uy_kmPRjHDECIcuVwnKsx2Ng7fyNgFKWNJFs"


@pytest.fixture
def music_video(phone: Phone) -> Phone:
    """The phone, with YouTube ready to describe one music video."""
    phone.youtube.answer(MUSIC_VIDEO, stdout=tool_output(YTDLP_FIXTURES, "video_music_video.jsonl"))
    return phone


def search(phone: Phone, typed: str) -> Answer:
    return phone.get(f"/search?q={quote(typed, safe='')}")


# --- Recognising the link ---------------------------------------------------------


@pytest.mark.parametrize(
    "link",
    [
        f"https://www.youtube.com/watch?v={MUSIC_VIDEO}",
        f"https://youtube.com/watch?v={MUSIC_VIDEO}&t=42s",
        f"https://m.youtube.com/watch?v={MUSIC_VIDEO}&si=xyz",
        f"https://music.youtube.com/watch?v={MUSIC_VIDEO}&feature=share",
        f"https://www.youtube.com/watch?v={MUSIC_VIDEO}&list=PLZZZZZZZZZZZZZZZZ",
        f"https://youtu.be/{MUSIC_VIDEO}",
        f"https://youtu.be/{MUSIC_VIDEO}?si=abc&t=10",
        f"https://www.youtube.com/shorts/{MUSIC_VIDEO}",
        f"https://youtube.com/shorts/{MUSIC_VIDEO}?feature=share",
        f"https://www.youtube.com/live/{MUSIC_VIDEO}?si=xyz",
        f"youtu.be/{MUSIC_VIDEO}",
        f"  https://youtu.be/{MUSIC_VIDEO}  ",
    ],
)
def test_every_form_of_video_link_names_the_video(link: str) -> None:
    assert youtube.is_link(link)
    assert youtube.video_id_in(link) == MUSIC_VIDEO


@pytest.mark.parametrize(
    "link",
    [
        "https://www.youtube.com/playlist?list=PLZZZZZZZZZZZZZZZZ",
        "https://www.youtube.com/@InventedBandYT",
        "https://www.youtube.com/@abcdefghijk",
        "https://www.youtube.com/channel/UCinventedBandChannel000",
        "https://www.youtube.com/watch?v=tooshort",
        "https://www.youtube.com/watch?v=MusicVideo1;rm",
        "https://www.youtube.com/",
    ],
)
def test_a_youtube_link_that_is_not_one_video_names_none(link: str) -> None:
    assert youtube.is_link(link)
    assert youtube.video_id_in(link) is None


@pytest.mark.parametrize(
    "typed",
    [
        "teardrop massive attack",
        "teardrop",
        f"https://notyoutube.com/watch?v={MUSIC_VIDEO}",
        f"https://open.spotify.com/track/{MUSIC_VIDEO}",
    ],
)
def test_a_typed_name_is_not_a_link(typed: str) -> None:
    assert not youtube.is_link(typed)


def test_only_a_well_formed_key_names_a_video() -> None:
    assert youtube.video_id_of_key(f"youtube:{MUSIC_VIDEO}") == MUSIC_VIDEO
    assert youtube.video_id_of_key(f"youtube:{MUSIC_VIDEO}x") is None
    assert youtube.video_id_of_key(MUSIC_VIDEO) is None


# --- Scenario: a pasted link offers that video ------------------------------------


def test_a_pasted_link_offers_that_video(music_video: Phone, deezer_api: RecordedDeezer) -> None:
    found = search(music_video, PASTED)

    assert found.status == 200
    (match,) = found.body["matches"]
    assert match["mbid"] == f"youtube:{MUSIC_VIDEO}"
    assert match["title"] == "Paper Lanterns"
    assert match["artists"] == ["Invented Band"]
    assert match["duration_ms"] == RICK_MS
    assert match["label"] == "Paper Lanterns — Invented Band · 3:33"
    assert match["source"] == "youtube"
    assert deezer_api.sent == []
    assert music_video.api.sent == []


def test_only_a_url_the_server_built_reaches_yt_dlp(music_video: Phone) -> None:
    """The pasted text never reaches an argv; nor does a cookie jar."""
    search(music_video, PASTED)

    (argv,) = music_video.youtube.calls
    assert argv[-1] == f"https://www.youtube.com/watch?v={MUSIC_VIDEO}"
    assert "--no-cookies" in argv
    assert "--ignore-config" in argv
    assert "--ignore-no-formats-error" in argv
    assert not any("cookies" in part and part != "--no-cookies" for part in argv)
    assert not any("si=abc" in part for part in argv)


# --- Scenario: adding it pins the video -------------------------------------------


def test_adding_it_pins_the_video(music_video: Phone) -> None:
    before = music_video.commits()
    search(music_video, PASTED)

    added = music_video.post("/add", ADD_MUSIC_VIDEO)

    assert added.status == 200
    assert added.body["added"] is True
    assert "waiting to download" in added.body["message"]
    *_, row = music_video.tracks()
    assert row.youtube_id == MUSIC_VIDEO
    assert row.duration_ms == RICK_MS
    assert row.requested is True
    assert (row.title, row.artists) == ("Paper Lanterns", ("Invented Band",))
    assert (row.isrc, row.musicbrainz_recording_id, row.spotify_id) == (None, None, None)
    assert identity.key_for(row) is not None
    assert identity.is_local(identity.key_for(row) or "")
    assert music_video.commits() == ["chore(manifests): chill +1 requested", *before]
    body = music_video.git("show", "--no-patch", "--format=%b", "HEAD")
    assert f"YouTube video https://www.youtube.com/watch?v={MUSIC_VIDEO}." in body
    assert len(music_video.youtube.calls) == 1


def test_an_add_long_after_the_search_reads_the_video_again(
    music_video: Phone, mb_clock: FakeClock
) -> None:
    search(music_video, PASTED)
    mb_clock.sleep(CACHE_SECONDS)

    assert music_video.post("/add", ADD_MUSIC_VIDEO).status == 200

    assert len(music_video.youtube.calls) == 2


def test_an_add_whose_read_fails_is_refused_and_writes_nothing(phone: Phone) -> None:
    before = phone.commits()

    added = phone.post("/add", ADD_MUSIC_VIDEO)

    assert added.status == 502
    assert "nothing was added" in added.body["error"]
    assert phone.commits() == before
    assert len(phone.tracks()) == 1


# --- Scenario: a link that is not a video is refused ------------------------------


def test_a_link_that_is_not_a_video_is_refused(phone: Phone) -> None:
    before = phone.commits()

    found = search(phone, "https://www.youtube.com/@InventedBandYT")

    assert found.status == 400
    assert "Only a link to one YouTube video" in found.body["error"]
    assert phone.youtube.calls == []
    assert phone.commits() == before


# --- Scenario: a playlist link at the song prompt (#78) ---------------------------


@pytest.mark.parametrize(
    "link",
    [
        "https://www.youtube.com/playlist?list=PLZZZZZZZZZZZZZZZZ",
        "https://music.youtube.com/playlist?list=PLZZZZZZZZZZZZZZZZ&si=abc",
        f"https://music.youtube.com/playlist?list={CURATED}",
    ],
)
def test_a_playlist_link_at_the_song_prompt_says_where_it_goes(phone: Phone, link: str) -> None:
    before = phone.commits()

    found = search(phone, link)

    assert found.status == 400
    assert found.body["error"] == youtube.PLAYLIST_AT_SONG
    assert "paste it at the playlist prompt" in found.body["error"]
    assert phone.youtube.calls == []
    assert phone.commits() == before


@pytest.mark.parametrize(
    "link",
    ["youtube.com/playlist?list=WL", f"https://www.youtube.com/playlist?list=RD{MUSIC_VIDEO}"],
)
def test_a_list_made_for_its_viewer_is_not_sent_on_to_the_playlist_prompt(
    phone: Phone, link: str
) -> None:
    """The playlist prompt refuses it too, so the song prompt says so rather than send it there."""
    found = search(phone, link)

    assert found.status == 400
    assert found.body["error"] == youtube.ONE_VIEWER_AT_SONG
    assert "playlist prompt" not in found.body["error"]
    assert phone.youtube.calls == []


def test_a_video_link_playing_from_a_list_is_still_that_one_video(music_video: Phone) -> None:
    """The link the playlist prompt refuses is, at the song prompt, the video as before."""
    found = search(
        music_video, f"https://www.youtube.com/watch?v={MUSIC_VIDEO}&list=PLZZZZZZZZZZZZZZZZ"
    )

    assert found.status == 200
    assert [match["mbid"] for match in found.body["matches"]] == [f"youtube:{MUSIC_VIDEO}"]


# --- Which links the playlist prompt refuses (#78) --------------------------------


@pytest.mark.parametrize(
    ("typed", "why"),
    [
        (
            f"https://www.youtube.com/watch?v={MUSIC_VIDEO}&list=PLZZZZZZZZZZZZZZZZ",
            "VIDEO_AT_PLAYLIST",
        ),
        (f"https://youtu.be/{MUSIC_VIDEO}", "VIDEO_AT_PLAYLIST"),
        (
            f"https://www.youtube.com/watch?v={MUSIC_VIDEO}&list={MIX}&start_radio=1",
            "NOT_IMPORTABLE",
        ),
        (f"https://www.youtube.com/playlist?list={MIX}", "NOT_IMPORTABLE"),
        ("https://www.youtube.com/playlist?list=WL", "NOT_IMPORTABLE"),
        ("https://m.youtube.com/playlist?list=LL", "NOT_IMPORTABLE"),
        ("youtube.com/playlist?list=WL", "NOT_IMPORTABLE"),
        ("https://open.spotify.com/playlist/37i9dQZF1DXcBWIGoYBM5M", "SPOTIFY_AT_PLAYLIST"),
        ("https://open.spotify.com/playlist/37i9dQZF1DXcBWIGoYBM5M?si=x", "SPOTIFY_AT_PLAYLIST"),
        ("open.spotify.com/playlist/37i9dQZF1DXcBWIGoYBM5M", "SPOTIFY_AT_PLAYLIST"),
    ],
)
def test_the_playlist_prompt_refuses_what_it_cannot_import(typed: str, why: str) -> None:
    assert youtube.refusal_at_playlist_prompt(typed) == getattr(youtube, why)


@pytest.mark.parametrize(
    "typed",
    [
        # Names, however much they look like the hosts or the lists.
        "Spotify chill",
        "youtube bangers",
        "spotify",
        "LL",
        "WL",
        "RD",
        "spotify.com",
        "Spotify.com",
        "youtube.com",
        "",
        # Not YouTube's or Spotify's, by suffix rather than substring.
        "https://notspotify.com/playlist/37i9dQZF1DXcBWIGoYBM5M",
        f"https://notyoutube.com/watch?v={MUSIC_VIDEO}&list=WL",
        "ftp://open.spotify.com/playlist/37i9dQZF1DXcBWIGoYBM5M",
        # The links it imports, a YouTube Music curated list among them.
        "https://www.youtube.com/playlist?list=PLZZZZZZZZZZZZZZZZ",
        f"https://music.youtube.com/playlist?list={CURATED}",
    ],
)
def test_the_playlist_prompt_refuses_nothing_else(typed: str) -> None:
    assert youtube.refusal_at_playlist_prompt(typed) is None


def test_a_server_without_ytdlp_answers_rather_than_dropping_the_phone(
    phone: Phone, monkeypatch: pytest.MonkeyPatch
) -> None:
    def missing(argv: object, *, timeout: float) -> None:
        raise ToolUnavailableError("yt-dlp is not installed")

    monkeypatch.setattr(phone.youtube, "run", missing)
    before = phone.commits()

    found = search(phone, f"https://youtu.be/{MUSIC_VIDEO}")

    assert found.status == 503
    assert "YouTube cannot be read here" in found.body["error"]
    assert phone.commits() == before


def test_an_add_naming_a_malformed_video_key_is_refused(phone: Phone) -> None:
    added = phone.post("/add", {"mbid": "youtube:not-a-video-id", "playlist": "chill"})

    assert added.status == 400
    assert phone.youtube.calls == []


# --- Scenario: a paste while downloads are paused (#56) ----------------------------

#: Worded as acquire's watch words a refused run's pause.
PAUSE_REASON = "YouTube refused the run: Sign in to confirm you're not a bot"


def pause_downloads(phone: Phone) -> None:
    """The marker as a refused ``acquire --watch`` run leaves it under the home."""
    pause.write(phone.root / pause.MARKER, pause.Pause.now(PAUSE_REASON, "abc1234"))


def manifest_bytes(phone: Phone) -> dict[str, bytes]:
    return {path.name: path.read_bytes() for path in sorted(phone.manifests.glob("*.json"))}


def test_a_paste_while_downloads_are_paused_asks_youtube_nothing(music_video: Phone) -> None:
    pause_downloads(music_video)
    before = manifest_bytes(music_video)
    commits = music_video.commits()

    refused = search(music_video, PASTED)

    assert refused.status == 503
    said = str(refused.body["error"])
    assert "Downloads are paused" in said
    assert PAUSE_REASON in said
    assert "acquire --resume" in said
    assert music_video.post("/add", ADD_MUSIC_VIDEO).status == 503
    assert music_video.youtube.calls == []
    assert manifest_bytes(music_video) == before
    assert music_video.commits() == commits


def test_a_video_read_before_the_pause_is_still_answered(music_video: Phone) -> None:
    search(music_video, PASTED)
    pause_downloads(music_video)

    found = search(music_video, PASTED)

    assert found.status == 200
    (match,) = found.body["matches"]
    assert match["mbid"] == f"youtube:{MUSIC_VIDEO}"
    assert music_video.post("/add", ADD_MUSIC_VIDEO).status == 200
    assert len(music_video.youtube.calls) == 1


def test_a_lifted_pause_lets_the_next_paste_read(music_video: Phone) -> None:
    pause_downloads(music_video)
    assert search(music_video, PASTED).status == 503

    pause.clear(music_video.root / pause.MARKER)

    assert search(music_video, PASTED).status == 200
    assert len(music_video.youtube.calls) == 1


def test_a_marker_that_does_not_read_is_a_pause(music_video: Phone) -> None:
    marker = music_video.root / pause.MARKER
    marker.parent.mkdir(parents=True)
    marker.write_text("{not json", encoding="utf-8")

    refused = search(music_video, PASTED)

    assert refused.status == 503
    said = str(refused.body["error"])
    assert "Downloads are paused" in said
    assert f"the pause marker {marker} does not read" in said
    assert music_video.youtube.calls == []


def test_a_paste_while_acquire_downloads_goes_ahead(music_video: Phone, tmp_path: Path) -> None:
    """The lock is acquire's: a drain holding it does not keep a paste from being read."""
    library = tmp_path / "library"
    library.mkdir()
    with pacing.one_client(library):
        found = search(music_video, PASTED)

    assert found.status == 200
    (match,) = found.body["matches"]
    assert match["mbid"] == f"youtube:{MUSIC_VIDEO}"
    assert len(music_video.youtube.calls) == 1


# --- Scenario: YouTube refuses the read --------------------------------------------


def test_a_bot_challenge_is_told_and_cools_down(phone: Phone, mb_clock: FakeClock) -> None:
    phone.youtube.answer(
        MUSIC_VIDEO, stderr=tool_output(YTDLP_FIXTURES, "search_bot_detection.txt"), code=1
    )
    before = phone.commits()

    refused = search(phone, PASTED)

    assert refused.status == 503
    assert "YouTube is refusing right now, try later" in refused.body["error"]
    assert search(phone, PASTED).status == 503
    assert len(phone.youtube.calls) == 1, "asked again inside the cooldown"
    mb_clock.sleep(COOLDOWN_SECONDS)
    search(phone, PASTED)
    assert len(phone.youtube.calls) == 2
    assert phone.commits() == before


@pytest.mark.parametrize(
    ("video_id", "recording", "said"),
    [
        ("PrivateVid1", "video_private.txt", "private or removed"),
        ("RemovedVid2", "video_removed.txt", "private or removed"),
        ("AgeGatedVd3", "video_age_gated.txt", "age-restricted"),
    ],
)
def test_a_video_youtube_will_not_show_is_refused(
    phone: Phone, video_id: str, recording: str, said: str
) -> None:
    phone.youtube.answer(video_id, stderr=tool_output(YTDLP_FIXTURES, recording), code=1)
    before = phone.commits()

    refused = search(phone, f"https://youtu.be/{video_id}")

    assert refused.status == 422
    assert said in refused.body["error"]
    assert phone.commits() == before
    # Answered about the video, not about this address: no cooldown.
    search(phone, f"https://youtu.be/{video_id}")
    assert len(phone.youtube.calls) == 2


def test_a_live_stream_is_refused(phone: Phone) -> None:
    phone.youtube.answer(LIVE, stdout=tool_output(YTDLP_FIXTURES, "video_live_stream.jsonl"))

    refused = search(phone, f"https://www.youtube.com/watch?v={LIVE}")

    assert refused.status == 422
    assert "live stream" in refused.body["error"]


def test_a_video_with_no_length_is_refused(phone: Phone) -> None:
    dump = tool_output(YTDLP_FIXTURES, "video_music_video.jsonl")
    phone.youtube.answer(
        MUSIC_VIDEO, stdout=dump.replace('"duration": 213, "duration_string": "3:33", ', "")
    )

    refused = search(phone, PASTED)

    assert refused.status == 422
    assert "no length" in refused.body["error"]


def test_a_video_titled_like_a_block_is_not_one(phone: Phone) -> None:
    """Somebody else's title must not be able to report itself as a refusal."""
    dump = tool_output(YTDLP_FIXTURES, "video_music_video.jsonl")
    titled = dump.replace(
        "Invented Band - Paper Lanterns (Official Music Video)",
        "Invented Band - Sign In To Confirm You're Not A Bot",
    )
    phone.youtube.answer(MUSIC_VIDEO, stdout=titled)

    found = search(phone, PASTED)

    assert found.status == 200
    assert found.body["matches"][0]["title"] == "Sign In To Confirm You're Not A Bot"


# --- Scenario: the same video twice ------------------------------------------------


def test_the_same_video_twice_is_already_there(music_video: Phone) -> None:
    music_video.post("/add", ADD_MUSIC_VIDEO)
    commits = music_video.commits()

    again = music_video.post("/add", ADD_MUSIC_VIDEO)

    assert again.status == 200
    assert again.body["added"] is False
    assert "already in chill" in again.body["message"]
    assert music_video.commits() == commits
    assert len(music_video.tracks()) == 2


def test_a_row_pinned_to_the_video_under_another_name_is_already_there(music_video: Phone) -> None:
    """A hand-renamed row still names the same video, and so the same audio."""
    music_video.post("/add", ADD_MUSIC_VIDEO)
    *rows, pinned = music_video.tracks()
    music_video.commit_manifest("chill", *rows, replace(pinned, title="Retitled"))
    commits = music_video.commits()

    again = music_video.post("/add", ADD_MUSIC_VIDEO)

    assert again.body["added"] is False
    assert music_video.commits() == commits


def test_the_video_another_playlist_holds_is_copied(music_video: Phone) -> None:
    music_video.post("/add", ADD_MUSIC_VIDEO)
    (held,) = [row for row in music_video.tracks() if row.youtube_id == MUSIC_VIDEO]
    music_video.commit_manifest("empty")

    copied = music_video.post("/add", {**ADD_MUSIC_VIDEO, "playlist": "empty"})

    assert copied.body["added"] is True
    assert "It is the song chill already has" in copied.body["message"]
    (row,) = music_video.tracks("empty")
    assert identity.key_for(row) == identity.key_for(held)
    assert row.youtube_id == MUSIC_VIDEO
    assert row.requested is True
    body = music_video.git("show", "--no-patch", "--format=%b", "HEAD")
    assert "Copied from the row 'chill' has for it" in body


# --- Scenario: typed names still search as before -----------------------------------


def test_typed_names_still_search_as_before(phone: Phone, deezer_api: RecordedDeezer) -> None:
    found = search(phone, "teardrop massive attack")

    assert found.status == 200
    assert found.body["matches"]
    assert all(match["source"] != "youtube" for match in found.body["matches"])
    assert deezer_api.sent
    assert phone.api.sent
    assert phone.youtube.calls == []
    assert identity.key_for(phone.tracks()[0]) == SMOKESTACK_KEY


# --- #274: the read hands yt-dlp the deno acquire finds --------------------------------

SPOTDL_DENO = "/home/owner/.config/spotdl/deno"


@pytest.mark.parametrize("video_runtime", [SPOTDL_DENO])
def test_the_spotdl_deno_is_handed_to_the_read(
    music_video: Phone, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("INFO", logger="deadwax.request.youtube")
    search(music_video, PASTED)

    (argv,) = music_video.youtube.calls
    assert argv[argv.index("--js-runtimes") + 1] == f"deno:{SPOTDL_DENO}"
    assert argv[-1] == f"https://www.youtube.com/watch?v={MUSIC_VIDEO}"
    assert f"read video {MUSIC_VIDEO} from YouTube with deno at {SPOTDL_DENO}" in caplog.text
    before = music_video.commits()
    assert music_video.post("/add", ADD_MUSIC_VIDEO).body["added"] is True
    assert len(music_video.commits()) == len(before) + 1
    *_, row = music_video.tracks()
    assert row.youtube_id == MUSIC_VIDEO


def test_with_no_deno_the_read_runs_as_before(
    music_video: Phone, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("INFO", logger="deadwax.request.youtube")
    found = search(music_video, PASTED)

    (argv,) = music_video.youtube.calls
    assert not any(part.startswith("--js-runtimes") for part in argv)
    assert found.status == 200
    assert f"read video {MUSIC_VIDEO} from YouTube with no deno" in caplog.text


def test_the_runtime_goes_before_the_url_as_downloads_pass_it() -> None:
    argv = youtube.read_argv(MUSIC_VIDEO, js_runtime=SPOTDL_DENO)

    assert argv[-3:] == [
        "--js-runtimes",
        f"deno:{SPOTDL_DENO}",
        f"https://www.youtube.com/watch?v={MUSIC_VIDEO}",
    ]
    assert youtube.read_argv(MUSIC_VIDEO)[-1] == argv[-1]


@pytest.mark.parametrize(
    ("found", "said"),
    [
        (SPOTDL_DENO, f"a pasted video is read with deno at {SPOTDL_DENO}"),
        (None, "a pasted video is read with no deno, so yt-dlp asks through the deprecated"),
    ],
)
def test_request_serve_says_at_start_which_deno_its_reads_use(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    found: str | None,
    said: str,
) -> None:
    from deadwax.acquire import ytdlp
    from deadwax.request import cli

    monkeypatch.setattr(ytdlp, "find_js_runtime", lambda: found)
    caplog.set_level("INFO", logger="deadwax.request.cli")

    assert cli._video_runtime() == found  # pyright: ignore[reportPrivateUsage]
    assert said in caplog.text
