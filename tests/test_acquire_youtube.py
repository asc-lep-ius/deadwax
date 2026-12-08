"""Acquiring a track that has no Spotify record, which spotDL cannot fetch at all.

spotDL is driven with its ``youtube|spotify`` pair syntax -- *download this
video, tag it as this track* -- and every tag it writes comes from the Spotify
half. A track imported from a YouTube playlist has no Spotify row, so the pair
cannot be formed and the whole of spotDL's contribution is unavailable. yt-dlp
fetches the audio directly and deadwax writes the tags itself.

Nothing here starts a process or reaches YouTube.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from conftest import DELETED_VIDEO, FAKE_DENO, LOWTIDE_VIDEO, UPLOADS_PLAYLIST_ID, AcquireRun

from deadwax.command import EXIT_OK
from deadwax.library import identity, layout, tagging
from deadwax.snapshot import manifest
from deadwax.snapshot.manifest import SOURCE_YOUTUBE, Manifest, Track

if TYPE_CHECKING:
    from pathlib import Path

    import pytest

LOWTIDE_MS = 238_000
#: Derived from the row rather than written into it, exactly as everything else
#: that asks "what is this recording" does.
LOWTIDE_KEY = identity.local_key("Lowtide", ["Quiet Fixture"], LOWTIDE_MS)


def youtube_track(
    position: int = 0,
    *,
    title: str | None = "Lowtide",
    artists: tuple[str, ...] = ("Quiet Fixture",),
    duration_ms: int | None = LOWTIDE_MS,
    youtube_id: str | None = LOWTIDE_VIDEO,
) -> Track:
    return Track(
        position=position,
        isrc=None,
        spotify_id=None,
        title=title,
        artists=artists,
        album=None,
        album_artist=None,
        duration_ms=duration_ms,
        added_at=None,
        youtube_id=youtube_id,
    )


def given_youtube_manifest(run: AcquireRun, stem: str, *tracks: Track) -> Path:
    path = run.manifests / f"{stem}.json"
    manifest.write(
        path,
        Manifest(
            name=stem,
            spotify_id=None,
            owner="Quiet Fixture",
            snapshot_id=None,
            tracks=tracks,
            source=SOURCE_YOUTUBE,
            youtube_id=UPLOADS_PLAYLIST_ID,
        ),
    )
    return path


# --- Scenario: fetched without a Spotify id ---------------------------------


def test_a_youtube_track_is_fetched_without_spotdl(acquire_run: AcquireRun) -> None:
    given_youtube_manifest(acquire_run, "quiet-fixture", youtube_track())

    assert acquire_run("--download") == EXIT_OK

    assert acquire_run.tools.attempted == []  # spotDL was never invoked
    assert len(acquire_run.tools.fetched_directly) == 1
    assert LOWTIDE_KEY is not None
    assert layout.find(acquire_run.library, LOWTIDE_KEY) is not None


def test_it_is_not_refused_for_having_no_spotify_id(
    acquire_run: AcquireRun, caplog: pytest.LogCaptureFixture
) -> None:
    """The refusal that made a YouTube import unacquirable before this."""
    given_youtube_manifest(acquire_run, "quiet-fixture", youtube_track())

    assert acquire_run("--download") == EXIT_OK

    assert "no usable Spotify id" not in caplog.text
    assert "1 acquired" in caplog.text


def test_the_video_the_manifest_names_is_fetched_without_searching(
    acquire_run: AcquireRun,
) -> None:
    """The manifest already knows where the audio is; searching for it again is a
    request that can only find the same video or a worse one."""
    given_youtube_manifest(acquire_run, "quiet-fixture", youtube_track())

    acquire_run("--download")

    assert acquire_run.tools.searches == []
    assert acquire_run.tools.fetched_directly[0][-1].endswith(LOWTIDE_VIDEO)


def test_the_direct_fetch_runs_with_the_javascript_runtime(acquire_run: AcquireRun) -> None:
    """Without one, yt-dlp asks through a single deprecated client carrying no
    proof-of-origin token -- measured as the request refused first."""
    given_youtube_manifest(acquire_run, "quiet-fixture", youtube_track())

    acquire_run("--download")

    fetch = acquire_run.tools.fetched_directly[0]
    assert fetch[fetch.index("--js-runtimes") + 1] == f"deno:{FAKE_DENO}"


def test_no_javascript_runtime_is_warned_about_and_the_run_carries_on(
    acquire_run: AcquireRun, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from deadwax.acquire import ytdlp

    monkeypatch.setattr(ytdlp, "find_js_runtime", lambda: None)
    given_youtube_manifest(acquire_run, "quiet-fixture", youtube_track())

    assert acquire_run("--download") == EXIT_OK

    assert "spotdl --download-deno" in caplog.text
    assert "--js-runtimes" not in acquire_run.tools.fetched_directly[0]
    assert "1 acquired" in caplog.text


# --- Scenario: the audio is not re-encoded ----------------------------------


def test_the_audio_is_copied_rather_than_transcoded(acquire_run: AcquireRun) -> None:
    """YouTube's ceiling is ~160k Opus and the loss from re-encoding it is permanent."""
    given_youtube_manifest(acquire_run, "quiet-fixture", youtube_track())

    acquire_run("--download")

    argv = acquire_run.tools.fetched_directly[0]
    assert "--remux-video" in argv
    assert argv[argv.index("--remux-video") + 1] == "webm>opus"
    assert argv[argv.index("--format") + 1] == "bestaudio"
    # --extract-audio hands the stream to an encoder. It must never appear.
    assert "--extract-audio" not in argv
    assert "-x" not in argv
    assert "--audio-format" not in argv


def test_a_users_config_file_cannot_turn_the_download_into_a_transcode(
    acquire_run: AcquireRun,
) -> None:
    given_youtube_manifest(acquire_run, "quiet-fixture", youtube_track())

    acquire_run("--download")

    assert "--ignore-config" in acquire_run.tools.fetched_directly[0]


def test_a_watch_url_carrying_a_list_does_not_fetch_the_whole_playlist(
    acquire_run: AcquireRun,
) -> None:
    given_youtube_manifest(acquire_run, "quiet-fixture", youtube_track())

    acquire_run("--download")

    assert "--no-playlist" in acquire_run.tools.fetched_directly[0]


# --- Scenario: deadwax writes the tags spotDL would have --------------------


def test_the_file_carries_its_title_artist_key_and_source(acquire_run: AcquireRun) -> None:
    given_youtube_manifest(acquire_run, "quiet-fixture", youtube_track())

    acquire_run("--download")

    assert LOWTIDE_KEY is not None
    landed = layout.find(acquire_run.library, LOWTIDE_KEY)
    assert landed is not None
    assert tagging.read_field(landed, "title") == "Lowtide"
    assert tagging.read_field(landed, "artist") == "Quiet Fixture"
    assert tagging.read_field(landed, tagging.KEY_FIELD) == LOWTIDE_KEY
    assert tagging.read_field(landed, tagging.SOURCE_FIELD) == "youtube"
    assert tagging.read_field(landed, tagging.VIDEO_ID_FIELD) == LOWTIDE_VIDEO


def test_the_key_is_the_derived_one_and_never_a_fabricated_isrc(
    acquire_run: AcquireRun,
) -> None:
    """An invented ISRC would collide with a namespace the industry owns."""
    given_youtube_manifest(acquire_run, "quiet-fixture", youtube_track())

    acquire_run("--download")

    assert LOWTIDE_KEY is not None
    landed = layout.find(acquire_run.library, LOWTIDE_KEY)
    assert landed is not None
    assert identity.is_local(LOWTIDE_KEY)
    assert tagging.read_isrc(landed) is None


def test_it_is_shelved_under_its_artist_with_the_key_in_the_name(
    acquire_run: AcquireRun,
) -> None:
    given_youtube_manifest(acquire_run, "quiet-fixture", youtube_track())

    acquire_run("--download")

    assert LOWTIDE_KEY is not None
    landed = layout.find(acquire_run.library, LOWTIDE_KEY)
    assert landed is not None
    assert landed.relative_to(acquire_run.library).parts == (
        "Quiet Fixture",
        layout.SINGLES_DIRNAME,
        f"Lowtide [{LOWTIDE_KEY}].opus",
    )
    assert layout.staged(acquire_run.library) == []


def test_a_title_with_a_slash_in_it_does_not_become_a_directory(
    acquire_run: AcquireRun,
) -> None:
    """A video title is somebody else's text on its way to becoming a path."""
    given_youtube_manifest(
        acquire_run, "quiet-fixture", youtube_track(title="AC/DC", artists=("../../etc",))
    )

    acquire_run("--download")

    key = identity.local_key("AC/DC", ["../../etc"], LOWTIDE_MS)
    assert key is not None
    landed = layout.find(acquire_run.library, key)
    assert landed is not None
    assert landed.relative_to(acquire_run.library).parts == (
        "_.._etc",
        layout.SINGLES_DIRNAME,
        f"AC_DC [{key}].opus",
    )


# --- Scenario: already present --------------------------------------------


def test_a_track_already_in_the_library_is_not_fetched_twice(acquire_run: AcquireRun) -> None:
    assert LOWTIDE_KEY is not None
    acquire_run.given_library_file(LOWTIDE_KEY)
    given_youtube_manifest(acquire_run, "quiet-fixture", youtube_track())

    assert acquire_run("--download") == EXIT_OK

    assert acquire_run.tools.calls == []


def test_audio_already_held_from_spotify_is_reported_and_still_filed(
    acquire_run: AcquireRun, caplog: pytest.LogCaptureFixture
) -> None:
    """The case metadata cannot answer: one recording, two completely different names.

    The YouTube import's derived key and the Spotify row's ISRC are two
    identities for one recording, and a manifest may name either. Both get a
    file; the run says they are the same audio.
    """
    existing = acquire_run.given_library_file("GBAYE0601498")
    tagging.write_fields(existing, {tagging.FINGERPRINT_FIELD: "AQADtGENERIC"})
    given_youtube_manifest(acquire_run, "quiet-fixture", youtube_track())
    acquire_run.tools.fingerprints = {}  # fpcalc installed; every file prints alike

    acquire_run("--download")

    assert LOWTIDE_KEY is not None
    assert layout.find(acquire_run.library, LOWTIDE_KEY) is not None
    assert layout.staged(acquire_run.library) == []
    assert "already holds under another key" in caplog.text


# --- Scenario: an entry that arrived dead ----------------------------------


def test_an_entry_with_no_video_id_is_reported_rather_than_guessed_at(
    acquire_run: AcquireRun, caplog: pytest.LogCaptureFixture
) -> None:
    """A deleted entry keeps its row in the manifest and costs no request here."""
    given_youtube_manifest(
        acquire_run,
        "quiet-fixture",
        youtube_track(title="[Deleted video]", artists=(), duration_ms=None, youtube_id=None),
    )

    acquire_run("--download")

    assert acquire_run.tools.calls == []
    assert "neither a usable Spotify id nor a YouTube video id" in caplog.text
    # It is not searched for by its title either: "[Deleted video]" with no
    # artist and no length is not something a search can be checked against.
    assert "no artists and no duration_ms to search on" in caplog.text


def test_a_dead_video_id_is_an_unmatched_track_not_a_block(
    acquire_run: AcquireRun, caplog: pytest.LogCaptureFixture
) -> None:
    given_youtube_manifest(acquire_run, "quiet-fixture", youtube_track(youtube_id=DELETED_VIDEO))
    acquire_run.tools.serves_video(DELETED_VIDEO, writes=False, returncode=1)

    acquire_run("--download")

    assert LOWTIDE_KEY is not None
    assert layout.find(acquire_run.library, LOWTIDE_KEY) is None
    assert "the run stopped early" not in caplog.text


# --- An override is the later decision, and outranks the manifest ----------


def test_a_hand_picked_video_id_outranks_the_one_the_manifest_came_from(
    acquire_run: AcquireRun,
) -> None:
    """What gets written when the video a manifest names has since been taken down."""
    assert LOWTIDE_KEY is not None
    given_youtube_manifest(acquire_run, "quiet-fixture", youtube_track())
    acquire_run.overrides.write_text(
        f"isrc,youtube_id,title\n{LOWTIDE_KEY},MusicVideo1,Lowtide\n", encoding="utf-8"
    )

    acquire_run("--download")

    assert acquire_run.tools.fetched_directly[0][-1].endswith("MusicVideo1")


# --- A dry run still asks nobody anything ---------------------------------


def test_a_dry_run_over_a_youtube_manifest_makes_no_request(acquire_run: AcquireRun) -> None:
    given_youtube_manifest(acquire_run, "quiet-fixture", youtube_track())

    assert acquire_run() == EXIT_OK

    assert acquire_run.tools.calls == []
