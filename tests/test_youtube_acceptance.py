"""The scenarios #15 was specified in, exercised end to end through the CLI.

Everything below runs against a recording of what ``yt-dlp --flat-playlist
--dump-json`` really printed for a real public playlist (see
``tests/fixtures/ytdlp/``), so the suite behaves identically whether or not
YouTube is reachable, and whether or not that playlist still exists.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from conftest import (
    DELETED_VIDEO,
    LOWTIDE_VIDEO,
    UNSPLITTABLE_TITLE,
    UPLOADS_PLAYLIST_ID,
    UPLOADS_PLAYLIST_NAME,
    YTDLP_FIXTURES,
    tool_output,
)

from deadwax.command import EXIT_FAILURE, EXIT_OK
from deadwax.library import identity
from deadwax.snapshot import manifest
from deadwax.snapshot.jsonread import read_object, read_str, read_strs

if TYPE_CHECKING:
    from pathlib import Path

    import pytest
    from conftest import YouTubeImport


def titles(tracks: list[dict[str, object]]) -> list[str | None]:
    return [read_str(track, "title") for track in tracks]


# --- Scenario: A playlist becomes a manifest --------------------------------


def test_a_playlist_becomes_a_manifest_in_order(youtube_import: YouTubeImport) -> None:
    """Five videos, five tracks, in the order the playlist listed them."""
    assert youtube_import.importing() == EXIT_OK

    document = youtube_import.manifest()
    tracks = youtube_import.tracks()

    assert read_str(read_object(document, "playlist"), "name") == UPLOADS_PLAYLIST_NAME
    assert read_str(document, "source") == "youtube"
    assert len(tracks) == 5
    assert [track["position"] for track in tracks] == [0, 1, 2, 3, 4]
    assert titles(tracks) == [
        UNSPLITTABLE_TITLE,
        "Lowtide",
        "Daybreak",
        "Solstice (feat. Ada Example)",
        "Won’t You Stay (feat. Bea Sample)",
    ]


def test_every_track_carries_a_duration_and_a_provisional_key(
    youtube_import: YouTubeImport,
) -> None:
    """The key is derived rather than stored, so it is asked of the row, not read off it."""
    assert youtube_import.importing() == EXIT_OK

    document = manifest.read(youtube_import.path())

    assert [track.duration_ms for track in document.tracks] == [
        13000,
        238000,
        75000,
        180000,
        228000,
    ]
    keys = [identity.key_for(track) for track in document.tracks]
    assert all(key is not None and identity.is_local(key) for key in keys)
    # Five recordings, five identities -- not one bucket everything fell into.
    assert len(set(keys)) == 5


def test_no_track_carries_a_fabricated_isrc(youtube_import: YouTubeImport) -> None:
    """A local key in the ISRC field would collide with a namespace the industry owns."""
    assert youtube_import.importing() == EXIT_OK

    assert [track["isrc"] for track in youtube_import.tracks()] == [None] * 5


# --- Scenario: The video id is a source, not an identity --------------------


def test_the_video_id_is_recorded_as_provenance(youtube_import: YouTubeImport) -> None:
    assert youtube_import.importing() == EXIT_OK

    assert read_str(youtube_import.tracks()[1], "youtube_id") == LOWTIDE_VIDEO
    assert read_str(read_object(youtube_import.manifest(), "playlist"), "youtube_id") == (
        UPLOADS_PLAYLIST_ID
    )


def test_the_key_survives_the_video_being_reuploaded(youtube_import: YouTubeImport) -> None:
    """The identity is derived from the recording, so a new video id is not a new track.

    This is the property the whole two-tier scheme exists for: YouTube ids are
    the most volatile identifier in the chain, and a key that moved with one
    would mint a second identity for a track deadwax already had.
    """
    assert youtube_import.importing() == EXIT_OK

    document = manifest.read(youtube_import.path())
    original = document.tracks[1]
    reuploaded = manifest.Track(
        position=original.position,
        isrc=None,
        spotify_id=None,
        title=original.title,
        artists=original.artists,
        album=None,
        album_artist=None,
        duration_ms=original.duration_ms,
        added_at=None,
        youtube_id="ZZZZZZZZZZZ",
    )

    assert identity.key_for(reuploaded) == identity.key_for(original)


# --- Scenario: titles, split and unsplit ------------------------------------


def test_a_splittable_title_yields_an_artist_and_a_title(youtube_import: YouTubeImport) -> None:
    assert youtube_import.importing() == EXIT_OK

    track = youtube_import.tracks()[1]

    assert read_str(track, "title") == "Lowtide"
    assert read_strs(track, "artists") == ("Quiet Fixture",)


def test_an_unsplittable_title_is_not_guessed_at(
    youtube_import: YouTubeImport, caplog: pytest.LogCaptureFixture
) -> None:
    """The whole string stays the title and the uploader stands in as the artist."""
    assert youtube_import.importing() == EXIT_OK

    track = youtube_import.tracks()[0]

    assert read_str(track, "title") == UNSPLITTABLE_TITLE
    assert read_strs(track, "artists") == ("Quiet Fixture",)
    assert "would not split into an artist and a title" in caplog.text
    assert UNSPLITTABLE_TITLE in caplog.text


# --- Scenario: an unavailable entry is recorded, not dropped ----------------


def test_a_deleted_entry_keeps_its_position_and_is_reported(
    youtube_import: YouTubeImport, caplog: pytest.LogCaptureFixture
) -> None:
    assert youtube_import.importing("playlist_with_unavailable") == EXIT_OK

    tracks = youtube_import.tracks()

    assert len(tracks) == 6
    gone = tracks[2]
    assert gone["position"] == 2
    assert read_str(gone, "title") == "[Deleted video]"
    assert gone["duration_ms"] is None
    # What survived is kept, including where it was: the manifest is the only
    # record that the playlist ever had something in that slot.
    assert read_str(gone, "youtube_id") == DELETED_VIDEO
    assert titles(tracks)[3] == "Daybreak"
    assert "deleted, private or otherwise unavailable" in caplog.text


# --- Scenario: re-importing an unchanged playlist ---------------------------


def test_re_importing_an_unchanged_playlist_is_byte_identical(
    youtube_import: YouTubeImport,
) -> None:
    assert youtube_import.importing() == EXIT_OK
    first = youtube_import.path().read_bytes()

    assert youtube_import.importing() == EXIT_OK

    assert youtube_import.path().read_bytes() == first


def test_an_import_will_not_overwrite_a_manifest_it_did_not_write(
    youtube_import: YouTubeImport,
) -> None:
    """A Spotify playlist whose name slugifies the same way is somebody's state."""
    path = youtube_import.path()
    path.parent.mkdir(parents=True, exist_ok=True)
    manifest.write(
        path,
        manifest.Manifest(
            name=UPLOADS_PLAYLIST_NAME, spotify_id="abc", owner=None, snapshot_id=None, tracks=()
        ),
    )
    before = path.read_bytes()

    assert youtube_import.importing() == EXIT_FAILURE

    assert path.read_bytes() == before


# --- Scenario: a private playlist fails loudly ------------------------------


def test_a_playlist_that_is_not_public_fails_and_writes_nothing(
    youtube_import: YouTubeImport, caplog: pytest.LogCaptureFixture
) -> None:
    youtube_import.tools.answers_with(
        stderr=tool_output(YTDLP_FIXTURES, "playlist_not_public.txt"), returncode=1
    )

    assert (
        youtube_import(
            "--from-youtube", f"https://www.youtube.com/playlist?list={UPLOADS_PLAYLIST_ID}"
        )
        == EXIT_FAILURE
    )

    assert not youtube_import.path().exists()
    assert not youtube_import.manifests.exists() or list(youtube_import.manifests.iterdir()) == []
    assert "could not be read as a public or unlisted playlist" in caplog.text


def test_a_bot_challenge_is_not_reported_as_a_private_playlist(
    youtube_import: YouTubeImport, caplog: pytest.LogCaptureFixture
) -> None:
    """Two completely different problems that look identical unless the output is read."""
    youtube_import.tools.answers_with(
        stderr=tool_output(YTDLP_FIXTURES, "search_bot_detection.txt"), returncode=1
    )

    assert (
        youtube_import(
            "--from-youtube", f"https://www.youtube.com/playlist?list={UPLOADS_PLAYLIST_ID}"
        )
        == EXIT_FAILURE
    )

    assert "bot challenge" in caplog.text
    assert "could not be read as a public or unlisted playlist" not in caplog.text
    assert not youtube_import.path().exists()


def test_a_url_that_names_no_playlist_is_refused_without_asking_youtube(
    youtube_import: YouTubeImport, caplog: pytest.LogCaptureFixture
) -> None:
    assert youtube_import("--from-youtube", "https://example.com/nope") == EXIT_FAILURE

    assert youtube_import.tools.calls == []
    assert "not a YouTube playlist id or URL" in caplog.text


# --- The import is one request, and needs no credentials --------------------


def test_an_import_makes_exactly_one_request_and_reads_no_cookies(
    youtube_import: YouTubeImport,
) -> None:
    assert youtube_import.importing() == EXIT_OK

    assert len(youtube_import.tools.calls) == 1
    argv = youtube_import.tools.calls[0]
    assert "--flat-playlist" in argv
    assert "--dump-json" in argv
    # Public and unlisted playlists need no credentials, and the surest way not
    # to put an account at risk is to have no way to use one.
    assert "--cookies" not in argv
    assert not any("cookie" in part.lower() for part in argv)


def test_importing_refuses_to_be_mixed_with_the_other_paths(
    youtube_import: YouTubeImport, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    assert (
        youtube_import("--from-youtube", UPLOADS_PLAYLIST_ID, "--from-csv", str(tmp_path))
        == EXIT_FAILURE
    )
    assert youtube_import("--from-youtube", UPLOADS_PLAYLIST_ID, "--authorize") == EXIT_FAILURE
    assert youtube_import.tools.calls == []
