"""The scenarios #77 ships of #60: a YouTube playlist link pasted at the playlist prompt.

yt-dlp is :class:`~request_phone.RecordedVideos`, answering the flat read by
playlist id from the dumps ``snapshot``'s own tests use; its :attr:`calls` is
how "YouTube is not asked" is counted. Nothing reaches YouTube.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING
from urllib.parse import quote

import pytest
from conftest import (
    TEST_CONTACT,
    UPLOADS_PLAYLIST_ID,
    UPLOADS_PLAYLIST_NAME,
    UPLOADS_PLAYLIST_STEM,
    YTDLP_FIXTURES,
    tool_output,
)
from request_phone import BEARER, OWNER_LOGIN, TOKEN, RecordedVideos
from test_sync_watch import start_watching

from deadwax.acquire import pause
from deadwax.command import EXIT_OK
from deadwax.request import youtube
from deadwax.request.deezer import Deezer
from deadwax.request.search import COOLDOWN_SECONDS
from deadwax.request.server import DEFAULT_PLAYLIST_MAX, App, Asked
from deadwax.request.youtube import CACHE_SECONDS
from deadwax.resolve.musicbrainz import MusicBrainzClient
from deadwax.snapshot import manifest
from deadwax.snapshot.manifest import Manifest
from deadwax.sync import imports, state
from deadwax.sync.repository import Repository

if TYPE_CHECKING:
    from conftest import FakeClock, SyncRun, YouTubeImport
    from recorded_search import RecordedDeezer
    from request_phone import Answer, Phone

PASTED = f"https://www.youtube.com/playlist?list={UPLOADS_PLAYLIST_ID}"
IMPORT = {"youtube_playlist": UPLOADS_PLAYLIST_ID}


@pytest.fixture
def uploads(phone: Phone) -> Phone:
    """The phone, with YouTube ready to list the invented Quiet Fixture playlist."""
    phone.youtube.answer(
        UPLOADS_PLAYLIST_ID, stdout=tool_output(YTDLP_FIXTURES, "playlist_public.jsonl")
    )
    return phone


def offered(phone: Phone, typed: str = PASTED) -> Answer:
    return phone.get(f"/playlists?q={quote(typed, safe='')}")


# --- Recognising the link -----------------------------------------------------------


@pytest.mark.parametrize(
    "link",
    [
        PASTED,
        f"https://youtube.com/playlist?list={UPLOADS_PLAYLIST_ID}&si=abc",
        f"https://m.youtube.com/playlist?list={UPLOADS_PLAYLIST_ID}",
        f"https://music.youtube.com/playlist?list={UPLOADS_PLAYLIST_ID}",
        f"youtube.com/playlist?list={UPLOADS_PLAYLIST_ID}",
        f"  {PASTED}  ",
    ],
)
def test_every_form_of_playlist_link_names_the_playlist(link: str) -> None:
    assert youtube.playlist_id_in(link) == UPLOADS_PLAYLIST_ID


@pytest.mark.parametrize(
    "typed",
    [
        "chill",
        "uploads from quiet fixture",
        UPLOADS_PLAYLIST_ID,
        # One video, as #54 decided, whatever list it is playing from.
        f"https://www.youtube.com/watch?v=PlaylistVd2&list={UPLOADS_PLAYLIST_ID}",
        f"https://notyoutube.com/playlist?list={UPLOADS_PLAYLIST_ID}",
        "https://www.youtube.com/playlist?list=../../etc/passwd",
        f"https://open.spotify.com/playlist/{UPLOADS_PLAYLIST_ID}",
    ],
)
def test_nothing_but_a_playlist_link_names_a_playlist(typed: str) -> None:
    assert youtube.playlist_id_in(typed) is None


# --- Scenario: a playlist link at the playlist prompt becomes a playlist -------------


def test_a_pasted_playlist_link_is_offered_for_import(uploads: Phone) -> None:
    answer = offered(uploads)

    assert answer.status == 200
    assert answer.body["import"] == {
        "youtube_playlist": UPLOADS_PLAYLIST_ID,
        "title": UPLOADS_PLAYLIST_NAME,
        "uploader": "Quiet Fixture",
        "videos": 5,
        "unavailable": 0,
    }
    assert answer.body["message"] == f"Import {UPLOADS_PLAYLIST_NAME} by Quiet Fixture (5 videos)?"
    # Not matched against the names: there is no list to pick from.
    assert "playlists" not in answer.body
    assert "only" not in answer.body
    (call,) = uploads.youtube.calls
    assert "--flat-playlist" in call
    assert "--cookies" not in call


def test_the_confirmed_import_is_the_manifest_snapshot_writes(
    uploads: Phone, youtube_import: YouTubeImport
) -> None:
    offered(uploads)

    imported = uploads.post("/import", IMPORT)

    assert imported.status == 200
    assert imported.body["imported"] is True
    assert imported.body["slug"] == UPLOADS_PLAYLIST_STEM
    assert imported.body["name"] == UPLOADS_PLAYLIST_NAME
    assert youtube_import.importing("playlist_public", PASTED) == EXIT_OK
    written = manifest.path_for(uploads.manifests, UPLOADS_PLAYLIST_STEM)
    assert written.read_bytes() == youtube_import.path().read_bytes()
    # The offer's read stood in for the import's.
    assert len(uploads.youtube.calls) == 1


def test_request_commits_the_import_alone(uploads: Phone) -> None:
    before = uploads.commits()

    imported = uploads.post("/import", IMPORT)

    assert uploads.commits() == [
        f"chore(manifests): import {UPLOADS_PLAYLIST_NAME} from YouTube",
        *before,
    ]
    assert imported.body["commit"] == uploads.git("rev-parse", "--short", "HEAD")
    changed = uploads.git("show", "--name-only", "--format=", "HEAD").splitlines()
    assert changed == [f"manifests/{UPLOADS_PLAYLIST_STEM}.json"]
    body = uploads.git("show", "--no-patch", "--format=%b", "HEAD")
    assert f"Imported by {OWNER_LOGIN} from YouTube playlist {PASTED}" in body
    assert "5 rows" in body
    assert uploads.git("status", "--porcelain", "manifests") == ""


def test_the_next_watch_round_creates_the_imported_playlist_on_navidrome(
    uploads: Phone, sync_run: SyncRun
) -> None:
    """Scenario 1 past the commit: no shell between the phone and the server playlist.

    None of the Quiet Fixture videos is in the fake library yet, so the playlist is
    created holding none of them and its rows wait for ``acquire``; a row that
    lands later reaches it the way any waiting row does (test_sync_watch's
    test_a_song_downloaded_later_reaches_its_playlist_in_the_full_round).
    """
    watching = start_watching(sync_run)
    watching.round(after=0)
    assert sync_run.server.playlists == {}

    uploads.post("/import", IMPORT)
    watching.round()

    created = sync_run.server.find(f"deadwax:{UPLOADS_PLAYLIST_STEM}")
    assert created.name == UPLOADS_PLAYLIST_NAME
    assert sync_run.server.entries(created.id) == []
    assert state.path_for(sync_run.state_dir, UPLOADS_PLAYLIST_STEM).exists()
    assert list(imports.noted(imports.directory_in(sync_run.state_dir))) == []
    # The import is the one commit: creating the server playlist changes no manifest.
    assert uploads.commits()[0] == f"chore(manifests): import {UPLOADS_PLAYLIST_NAME} from YouTube"


def test_a_playlist_taken_as_imported_before_asks_for_no_second_playlist(uploads: Phone) -> None:
    noted = imports.directory_in(uploads.root.parent / "cache" / "sync")
    uploads.post("/import", IMPORT)
    assert imports.asked(noted, UPLOADS_PLAYLIST_STEM) == f"youtube:{UPLOADS_PLAYLIST_ID}"
    imports.done(noted, UPLOADS_PLAYLIST_STEM)

    uploads.post("/import", IMPORT)
    offered(uploads)

    assert list(imports.noted(noted)) == []


def test_the_imported_playlist_is_then_the_one_songs_go_to(uploads: Phone) -> None:
    """The answer is a pick, so the shortcut's song prompt adds to it as to any other."""
    imported = uploads.post("/import", IMPORT)

    listed = uploads.get("/playlists?q=uploads")

    assert listed.body["only"] == {"slug": imported.body["slug"], "name": UPLOADS_PLAYLIST_NAME}


def test_the_offer_counts_what_youtube_will_not_serve_apart(phone: Phone) -> None:
    """The headline count is never presented as what will play."""
    phone.youtube.answer(
        UPLOADS_PLAYLIST_ID,
        stdout=tool_output(YTDLP_FIXTURES, "playlist_with_unavailable.jsonl"),
    )

    answer = offered(phone)

    assert answer.body["import"]["videos"] == 6
    assert answer.body["import"]["unavailable"] == 1
    assert answer.body["message"] == (
        f"Import {UPLOADS_PLAYLIST_NAME} by Quiet Fixture "
        "(6 videos, 1 of them unavailable on YouTube, so 5 to download)?"
    )


# --- Scenario: the same playlist twice ------------------------------------------------


def test_a_playlist_imported_before_is_taken_without_asking_youtube(uploads: Phone) -> None:
    uploads.post("/import", IMPORT)
    commits = uploads.commits()
    written = manifest.path_for(uploads.manifests, UPLOADS_PLAYLIST_STEM).read_bytes()
    calls = len(uploads.youtube.calls)

    again = offered(uploads)

    picked = {"slug": UPLOADS_PLAYLIST_STEM, "name": UPLOADS_PLAYLIST_NAME}
    assert again.status == 200
    assert again.body["only"] == picked
    assert again.body["playlists"] == [picked]
    assert "imported from this YouTube playlist before" in again.body["message"]
    assert "import" not in again.body
    assert len(uploads.youtube.calls) == calls
    assert uploads.commits() == commits
    assert manifest.path_for(uploads.manifests, UPLOADS_PLAYLIST_STEM).read_bytes() == written


def test_a_double_tap_answers_the_first_manifest(uploads: Phone) -> None:
    first = uploads.post("/import", IMPORT)
    commits = uploads.commits()

    second = uploads.post("/import", IMPORT)

    assert second.status == 200
    assert second.body["imported"] is False
    assert second.body["slug"] == first.body["slug"]
    assert second.body["commit"] is None
    assert uploads.commits() == commits
    assert len(uploads.youtube.calls) == 1


def test_an_import_waiting_on_the_lock_finds_the_one_made_meanwhile(
    uploads: Phone, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The look before the lock missed it; the one under the lock must not."""
    from deadwax.request import playlists

    looked = playlists.imported_from
    missed: list[bool] = []

    def first_look_misses(manifest_dir: object, playlist_id: str) -> object:
        if not missed:
            missed.append(True)
            return None
        return looked(manifest_dir, playlist_id)  # type: ignore[arg-type]

    uploads.post("/import", IMPORT)
    commits = uploads.commits()
    monkeypatch.setattr(playlists, "imported_from", first_look_misses)

    second = uploads.post("/import", IMPORT)

    assert missed == [True]
    assert second.body["imported"] is False
    assert uploads.commits() == commits


def test_a_name_another_manifest_holds_is_never_overwritten(uploads: Phone) -> None:
    taken = uploads.commit_manifest(UPLOADS_PLAYLIST_STEM)
    held = taken.read_bytes()
    commits = uploads.commits()

    refused = uploads.post("/import", IMPORT)

    assert refused.status == 409
    assert "Nothing was imported" in refused.body["error"]
    assert str(taken) in refused.body["error"]
    assert taken.read_bytes() == held
    assert uploads.commits() == commits


# --- Scenario: a playlist too large ---------------------------------------------------


def test_a_playlist_over_the_limit_is_refused_with_the_count_and_the_limit(phone: Phone) -> None:
    lines = [
        json.dumps(
            {
                "id": f"v{index:010d}",
                "title": f"Artist - Song {index}",
                "duration": 200,
                "uploader": "Somebody",
                "playlist_title": "Everything",
                "playlist_uploader": "Somebody",
            }
        )
        for index in range(1200)
    ]
    phone.youtube.answer(UPLOADS_PLAYLIST_ID, stdout="\n".join(lines))
    commits = phone.commits()

    refused = offered(phone)

    assert refused.status == 422
    assert "1200 videos" in refused.body["error"]
    assert str(DEFAULT_PLAYLIST_MAX) in refused.body["error"]
    assert phone.post("/import", IMPORT).status == 422
    assert phone.commits() == commits
    assert not manifest.path_for(phone.manifests, "everything").exists()


# --- Scenario: YouTube refuses the read -----------------------------------------------


def test_a_bot_challenge_refuses_and_cools_down_with_the_video_read(
    phone: Phone, mb_clock: FakeClock
) -> None:
    phone.youtube.answer(
        UPLOADS_PLAYLIST_ID,
        stderr=tool_output(YTDLP_FIXTURES, "search_bot_detection.txt"),
        code=1,
    )
    commits = phone.commits()
    listed = sorted(phone.manifests.glob("*.json"))

    refused = offered(phone)

    assert refused.status == 503
    assert "YouTube is refusing right now" in refused.body["error"]
    assert offered(phone).status == 503
    assert phone.post("/import", IMPORT).status == 503
    # One cooldown for the address: a video pasted now is not read either.
    assert phone.get("/search?q=https%3A%2F%2Fyoutu.be%2FMusicVideo1").status == 503
    assert len(phone.youtube.calls) == 1, "asked again inside the cooldown"
    assert phone.commits() == commits
    assert sorted(phone.manifests.glob("*.json")) == listed
    mb_clock.sleep(COOLDOWN_SECONDS)
    offered(phone)
    assert len(phone.youtube.calls) == 2


def test_a_pasted_playlist_link_while_downloads_are_paused_reads_nothing(phone: Phone) -> None:
    reason = "YouTube refused the run: Sign in to confirm you're not a bot"
    pause.write(phone.root / pause.MARKER, pause.Pause.now(reason, "abc1234"))
    commits = phone.commits()
    listed = {path.name: path.read_bytes() for path in phone.manifests.glob("*.json")}

    refused = offered(phone)
    imported = phone.post("/import", IMPORT)

    for answer in (refused, imported):
        assert answer.status == 503
        said = str(answer.body["error"])
        assert "Downloads are paused" in said
        assert reason in said
        assert "acquire --resume" in said
        assert "Nothing was imported." in said
    assert phone.youtube.calls == []
    assert phone.commits() == commits
    assert {path.name: path.read_bytes() for path in phone.manifests.glob("*.json")} == listed
    assert not manifest.path_for(phone.manifests, UPLOADS_PLAYLIST_STEM).exists()


def test_a_playlist_offered_before_the_pause_is_still_offered(uploads: Phone) -> None:
    offered(uploads)
    pause.write(uploads.root / pause.MARKER, pause.Pause.now("YouTube refused the run", None))

    assert offered(uploads).status == 200
    assert len(uploads.youtube.calls) == 1


def test_a_video_read_challenged_keeps_the_playlist_read_off_too(
    phone: Phone, mb_clock: FakeClock
) -> None:
    phone.youtube.answer(
        "MusicVideo1",
        stderr=tool_output(YTDLP_FIXTURES, "search_bot_detection.txt"),
        code=1,
    )
    assert phone.get("/search?q=https%3A%2F%2Fyoutu.be%2FMusicVideo1").status == 503

    assert offered(phone).status == 503
    assert len(phone.youtube.calls) == 1


def test_the_same_link_twice_is_read_once_until_the_cache_expires(
    uploads: Phone, mb_clock: FakeClock
) -> None:
    offered(uploads)
    offered(uploads)
    assert len(uploads.youtube.calls) == 1

    mb_clock.sleep(CACHE_SECONDS)
    offered(uploads)
    assert len(uploads.youtube.calls) == 2


def test_a_playlist_that_cannot_be_read_writes_nothing(phone: Phone) -> None:
    phone.youtube.answer(
        UPLOADS_PLAYLIST_ID, stderr=tool_output(YTDLP_FIXTURES, "playlist_not_public.txt"), code=1
    )
    commits = phone.commits()

    refused = offered(phone)

    assert refused.status == 502
    assert "no manifest was written" in refused.body["error"]
    assert phone.commits() == commits


# --- The playlist prompt otherwise unchanged ------------------------------------------


def test_a_listened_playlist_keeps_its_place_after_an_import(
    phone: Phone, deezer_api: RecordedDeezer
) -> None:
    for stem in ("jazz", "rock"):
        manifest.write(
            manifest.path_for(phone.manifests, stem),
            Manifest(name=stem, spotify_id=None, owner=None, snapshot_id=None, tracks=()),
        )
    # One commit for both, so neither counts as edited and listening orders them.
    phone.git("add", "manifests")
    phone.git("commit", "--quiet", "--message", "add jazz and rock")
    videos = RecordedVideos()
    videos.answer(UPLOADS_PLAYLIST_ID, stdout=tool_output(YTDLP_FIXTURES, "playlist_public.jsonl"))
    app = App(
        owner=OWNER_LOGIN,
        token=TOKEN,
        client=MusicBrainzClient(TEST_CONTACT, phone.api),
        deezer=Deezer(deezer_api),
        manifest_dir=phone.manifests,
        repository=Repository(phone.root),
        listened=lambda: {"rock": 2.0, "jazz": 1.0},
        youtube_tool=videos,
    )

    def blank_list() -> list[str]:
        reply = app.handle(
            Asked("GET", "/playlists?q=", logins=(OWNER_LOGIN,), authorizations=(BEARER,))
        )
        return [str(entry["slug"]) for entry in reply.body["playlists"]]  # type: ignore[union-attr]

    before = blank_list()
    reply = app.handle(
        Asked(
            "POST",
            "/import",
            logins=(OWNER_LOGIN,),
            authorizations=(BEARER,),
            content_type="application/json",
        ),
        json.dumps(IMPORT).encode(),
    )
    assert reply.body["imported"] is True
    after = blank_list()

    assert before == ["chill", "rock", "jazz"]
    assert [slug for slug in after if slug != UPLOADS_PLAYLIST_STEM] == before
