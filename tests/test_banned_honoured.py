"""A song deleted from the phone stays deleted everywhere (#55).

``banned.csv`` is what the sync writes when a song goes into the Delete
playlist; these are the other three readers. ``acquire`` never fetches a banned
recording, even from a manifest an older checkout still has it in; ``render``
never writes one; and ``request`` refuses one, by MusicBrainz recording or by
pasted link, saying how to undo the ban and writing nothing.
"""

from __future__ import annotations

from pathlib import PurePosixPath
from typing import TYPE_CHECKING

from conftest import (
    LAYLA_ISRC,
    SMOKESTACK_ISRC,
    TEARDROP_1998_ISRC,
    TEARDROP_1998_MBID,
    TOMORROW_ISRC,
    YTDLP_FIXTURES,
    tool_output,
)
from test_acquire_acceptance import forecast_line, given_manifest, video_track
from test_render_acceptance import given_three_tracks, isrcs_of

from deadwax.command import EXIT_FAILURE, EXIT_OK
from deadwax.library import banned, identity
from deadwax.library.banned import Ban

if TYPE_CHECKING:
    from pathlib import Path

    import pytest
    from conftest import AcquireRun, RenderRun
    from request_phone import Phone


def ban(path: Path, key: str, *, mbid: str | None = None, title: str = "Banned") -> Ban:
    """``key`` banned, as the sync would have banned it, in ``path``."""
    made = Ban(
        key=key,
        isrc=None if identity.is_local(key) else key,
        mbid=mbid,
        title=title,
        artists=("Someone",),
        banned_at="2026-10-30T09:00:00Z",
        archived=(PurePosixPath(f"Someone/Singles/{title} [{key}].opus"),),
    )
    banned.write(path, banned.with_ban(path, made))
    return made


def malformed(path: Path) -> None:
    path.write_text(",".join(banned.FIELDS) + "\nnot-a-key,,,t,a,2026-10-30T00:00:00Z,x\n")


# --- Scenario: a banned song is never downloaded again ------------------------------


def test_a_banned_song_is_never_fetched_and_the_forecast_says_so(
    acquire_run: AcquireRun, caplog: pytest.LogCaptureFixture
) -> None:
    ani_kuni = video_track(0, "Ani Kuni", "AniKuniVid1")
    given_manifest(acquire_run, "a", ani_kuni, video_track(1, "Plastic", "PlasticVid2"))
    ban(acquire_run.banned, identity.key_for(ani_kuni) or "")

    assert acquire_run("--download") == EXIT_OK

    fetched = [argv[-1].rpartition("=")[2] for argv in acquire_run.tools.fetched_directly]
    assert fetched == ["PlasticVid2"]
    assert "may fetch 1 track(s)" in forecast_line(caplog).getMessage()
    assert "1 recording(s) the manifests name are banned in banned.csv" in caplog.text
    assert "1 banned recording(s) were not fetched" in caplog.text


def test_a_banned_request_is_not_fetched_first_or_at_all(acquire_run: AcquireRun) -> None:
    from dataclasses import replace

    asked = replace(video_track(0, "SkeeYee", "SkeeYeeVid4"), requested=True)
    given_manifest(acquire_run, "a", asked)
    ban(acquire_run.banned, identity.key_for(asked) or "")

    acquire_run("--download")

    assert acquire_run.tools.fetched_directly == []


def test_a_malformed_ban_list_stops_acquire_before_it_asks_anybody(
    acquire_run: AcquireRun, caplog: pytest.LogCaptureFixture
) -> None:
    given_manifest(acquire_run, "a", video_track(0, "Ani Kuni", "AniKuniVid1"))
    malformed(acquire_run.banned)

    assert acquire_run("--download") == EXIT_FAILURE

    assert acquire_run.tools.calls == []
    assert "is not a deadwax identity. Nothing was fetched" in caplog.text


# --- render never writes one ------------------------------------------------------


def test_a_banned_song_is_never_rendered(
    render_run: RenderRun, caplog: pytest.LogCaptureFixture
) -> None:
    given_three_tracks(render_run)
    ban(render_run.banned, TOMORROW_ISRC)

    assert render_run() == EXIT_OK

    assert isrcs_of(render_run.entries("late-night")) == [SMOKESTACK_ISRC, LAYLA_ISRC]
    assert "banned in banned.csv: deleted from the phone" in caplog.text


def test_a_malformed_ban_list_renders_nothing(render_run: RenderRun) -> None:
    given_three_tracks(render_run)
    malformed(render_run.banned)

    assert render_run() == EXIT_FAILURE

    assert not render_run.path("late-night").exists()


# --- Scenario: a banned song cannot be requested -----------------------------------

ADD_TEARDROP = {"mbid": TEARDROP_1998_MBID, "playlist": "chill"}
MUSIC_VIDEO = "MusicVideo1"


def test_a_banned_recording_cannot_be_requested(phone: Phone) -> None:
    ban(phone.root / banned.BANNED_NAME, TEARDROP_1998_ISRC, title="Teardrop")
    path = phone.manifests / "chill.json"
    before, commits = path.read_bytes(), phone.commits()

    added = phone.post("/add", ADD_TEARDROP)

    assert added.status == 409
    said = str(added.body)
    assert "Teardrop — Someone is banned" in said
    assert f"delete the {TEARDROP_1998_ISRC} row from banned.csv" in said
    assert path.read_bytes() == before
    assert phone.commits() == commits


def test_a_recording_banned_by_its_mbid_alone_cannot_be_requested(phone: Phone) -> None:
    """Banned under another ISRC, but the same recording: MusicBrainz says so."""
    ban(phone.root / banned.BANNED_NAME, "GBAAA9800399", mbid=TEARDROP_1998_MBID)
    commits = phone.commits()

    assert phone.post("/add", ADD_TEARDROP).status == 409

    assert phone.commits() == commits


def test_a_banned_video_cannot_be_requested_by_its_link(phone: Phone) -> None:
    phone.youtube.answer(MUSIC_VIDEO, stdout=tool_output(YTDLP_FIXTURES, "video_music_video.jsonl"))
    key = identity.local_key("Paper Lanterns", ("Invented Band",), 213_000) or ""
    ban(phone.root / banned.BANNED_NAME, key, title="Paper Lanterns")
    commits = phone.commits()

    added = phone.post("/add", {"mbid": f"youtube:{MUSIC_VIDEO}", "playlist": "chill"})

    assert added.status == 409
    assert "Paper Lanterns — Someone is banned" in str(added.body)
    assert phone.commits() == commits


def test_a_malformed_ban_list_adds_nothing(phone: Phone) -> None:
    malformed(phone.root / banned.BANNED_NAME)
    commits = phone.commits()

    added = phone.post("/add", ADD_TEARDROP)

    assert added.status == 503
    assert "is not a deadwax identity" in str(added.body)
    assert phone.commits() == commits
