"""The scenarios #4 was specified in, exercised end to end through the CLI.

Everything below runs against recorded Spotify responses (see ``conftest.py``),
so the suite behaves identically whether or not the live API is reachable.
"""

from __future__ import annotations

import stat
from typing import TYPE_CHECKING

from conftest import (
    DISCOVER_WEEKLY_ID,
    LATE_NIGHT_ID,
    ODDS_AND_ENDS_ID,
    RecordedTransport,
    not_found,
    tracks_path,
)

from deadwax.cli import main
from deadwax.command import EXIT_FAILURE, EXIT_OK
from deadwax.snapshot import manifest
from deadwax.snapshot import transport as transport_module
from deadwax.snapshot.jsonread import read_object, read_objects, read_str
from deadwax.snapshot.transport import SpotifyError

if TYPE_CHECKING:
    from pathlib import Path

    import pytest
    from conftest import SnapshotRun

    from deadwax.snapshot.jsonread import JsonObject


def titles(manifest: JsonObject) -> list[str | None]:
    return [read_str(track, "title") for track in read_objects(manifest, "tracks")]


def test_owned_playlist_is_captured_with_identities_and_order(snapshot_run: SnapshotRun) -> None:
    """Given a playlist I own with three tracks, all three are in it, in order."""
    assert snapshot_run() == EXIT_OK

    manifest = snapshot_run.manifest("late-night")
    tracks = read_objects(manifest, "tracks")

    assert read_str(read_object(manifest, "playlist"), "name") == "Late Night"
    assert titles(manifest) == ["Smokestack Lightning", "Tomorrow Never Knows", "Layla"]
    for position, track in enumerate(tracks):
        assert track["position"] == position
        assert read_str(track, "isrc")
        assert track["duration_ms"] > 0
        assert read_str(track, "added_at")


def test_a_captured_track_carries_every_identity_field(snapshot_run: SnapshotRun) -> None:
    assert snapshot_run() == EXIT_OK

    first = read_objects(snapshot_run.manifest("late-night"), "tracks")[0]

    assert first == {
        "position": 0,
        "isrc": "USMC15746289",
        # snapshot does not talk to MusicBrainz; it leaves resolve the field.
        "musicbrainz_recording_id": None,
        "spotify_id": "6rqhFgbbKwnb9MLmUQDhG6",
        "title": "Smokestack Lightning",
        "artists": ["Howlin' Wolf"],
        "album": "Moanin' in the Moonlight",
        "album_artist": "Howlin' Wolf",
        "duration_ms": 191000,
        "added_at": "2024-03-01T18:22:41Z",
        # False, not absent: "the label released this clean" and "nobody said"
        # are different answers, and acquire acts on only one of them.
        "explicit": False,
    }


def test_track_without_an_isrc_is_recorded_and_reported(
    snapshot_run: SnapshotRun, caplog: pytest.LogCaptureFixture
) -> None:
    """A local file has no ISRC. It keeps its position, and it reaches the summary."""
    assert snapshot_run() == EXIT_OK

    tracks = read_objects(snapshot_run.manifest("odds-and-ends"), "tracks")

    assert len(tracks) == 2
    assert tracks[0]["isrc"] is None
    assert tracks[0]["title"] == "Rehearsal Tape, Side B"
    assert tracks[0]["position"] == 0
    assert "need manual identification" in caplog.text
    assert "Odds and Ends: 0. Rehearsal Tape, Side B" in caplog.text


def test_editorial_playlist_fails_loudly_and_writes_nothing(
    snapshot_run: SnapshotRun, caplog: pytest.LogCaptureFixture
) -> None:
    """Discover Weekly is unreachable. Say so, advise the copy, write no manifest."""
    snapshot_run.manifests.mkdir(parents=True)
    stale = snapshot_run.path("discover-weekly")
    stale.write_bytes(b"{}\n")

    assert snapshot_run(DISCOVER_WEEKLY_ID) == EXIT_FAILURE

    assert "unavailable to this" in caplog.text
    assert "Copy its tracks into a playlist you own" in caplog.text
    assert list(snapshot_run.manifests.iterdir()) == [stale]
    assert stale.read_bytes() == b"{}\n"


def test_editorial_playlist_in_the_account_is_skipped_not_fatal(
    snapshot_run: SnapshotRun, caplog: pytest.LogCaptureFixture
) -> None:
    """A sweep must not fail because the account happens to follow an editorial mix."""
    assert snapshot_run() == EXIT_OK

    assert "skipped Discover Weekly" in caplog.text
    assert not snapshot_run.path("discover-weekly").exists()


def test_rerunning_an_unchanged_playlist_is_byte_identical(snapshot_run: SnapshotRun) -> None:
    assert snapshot_run() == EXIT_OK
    first = snapshot_run.path("late-night").read_bytes()

    assert snapshot_run() == EXIT_OK

    assert snapshot_run.path("late-night").read_bytes() == first


def test_a_failed_run_leaves_the_previous_manifest_intact(
    snapshot_run: SnapshotRun, caplog: pytest.LogCaptureFixture
) -> None:
    """The misuse case: an API error part-way through must not cost history."""
    assert snapshot_run() == EXIT_OK
    good = snapshot_run.path("late-night").read_bytes()

    snapshot_run.api.fail(tracks_path(LATE_NIGHT_ID), not_found(tracks_path(LATE_NIGHT_ID)))

    assert snapshot_run(LATE_NIGHT_ID) == EXIT_FAILURE
    assert snapshot_run.path("late-night").read_bytes() == good
    assert "failed Late Night" in caplog.text


def test_liked_songs_are_captured_and_their_isrcs_normalised(snapshot_run: SnapshotRun) -> None:
    assert snapshot_run() == EXIT_OK

    manifest = snapshot_run.manifest("liked-songs")
    tracks = read_objects(manifest, "tracks")

    assert read_object(manifest, "playlist")["spotify_id"] is None
    assert tracks[0]["isrc"] == "GBAYE0601499"
    # 'not-an-isrc' belongs in the manual queue, not in a field that claims to
    # hold an identifier the rest of the world recognises.
    assert tracks[1]["isrc"] is None


def test_naming_a_playlist_captures_only_that_playlist(snapshot_run: SnapshotRun) -> None:
    assert snapshot_run(LATE_NIGHT_ID) == EXIT_OK

    assert snapshot_run.path("late-night").exists()
    assert not snapshot_run.path("liked-songs").exists()
    assert not snapshot_run.path("odds-and-ends").exists()


def test_a_followed_playlist_is_left_alone(
    snapshot_run: SnapshotRun, caplog: pytest.LogCaptureFixture
) -> None:
    """Playlists I do not own are out of scope; skipping them is reported, not silent."""
    assert snapshot_run() == EXIT_OK

    assert "skipped Kitchen Radio" in caplog.text
    assert not snapshot_run.path("kitchen-radio").exists()


def test_missing_credentials_fail_before_any_network_call(
    monkeypatch: pytest.MonkeyPatch,
    spotify_api: RecordedTransport,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(transport_module, "UrllibTransport", lambda: spotify_api)
    for name in ("SPOTIFY_CLIENT_ID", "SPOTIFY_CLIENT_SECRET"):
        monkeypatch.delenv(name, raising=False)

    exit_code = main(
        [
            "snapshot",
            "--env-file",
            str(tmp_path / "absent"),
            "--manifest-dir",
            str(tmp_path / "manifests"),
        ]
    )

    assert exit_code == EXIT_FAILURE
    assert "SPOTIFY_CLIENT_ID" in caplog.text
    assert spotify_api.calls == []


def test_a_manifest_that_cannot_be_written_does_not_abandon_the_others(
    snapshot_run: SnapshotRun, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A full disk is not a reason to lose the playlists that would have fitted."""
    write = manifest.write

    def refuse_one(path: Path, document: manifest.Manifest) -> None:
        if path.stem == "late-night":
            raise OSError("no space left on device")
        write(path, document)

    monkeypatch.setattr(manifest, "write", refuse_one)

    assert snapshot_run() == EXIT_FAILURE

    assert "could not write" in caplog.text
    assert snapshot_run.path("odds-and-ends").exists()
    assert snapshot_run.path("liked-songs").exists()


def test_every_api_call_carries_the_token_the_grant_returned(snapshot_run: SnapshotRun) -> None:
    """Nothing else in the suite would notice if the bearer header went missing."""
    assert snapshot_run() == EXIT_OK

    grant, *rest = snapshot_run.api.sent
    api_calls = [sent for sent in rest if sent.url.startswith("https://api.spotify.com")]

    assert grant.url == "https://accounts.spotify.com/api/token"
    assert len(api_calls) == len(rest)
    assert {sent.headers.get("Authorization") for sent in api_calls} == {
        "Bearer BQC-recorded-access-token"
    }


def test_a_connection_dying_mid_sweep_still_captures_and_reports_the_rest(
    snapshot_run: SnapshotRun, caplog: pytest.LogCaptureFixture
) -> None:
    """A read timeout is the common case, and it must not abandon the whole account."""
    snapshot_run.api.fail(
        tracks_path(ODDS_AND_ENDS_ID),
        SpotifyError("https://api.spotify.com/... failed mid-request: timed out"),
    )

    assert snapshot_run() == EXIT_FAILURE

    assert snapshot_run.path("late-night").exists()
    assert snapshot_run.path("liked-songs").exists()
    assert "failed Odds and Ends" in caplog.text
    assert "timed out" in caplog.text


def test_a_failure_on_a_later_page_does_not_truncate_the_previous_manifest(
    snapshot_run: SnapshotRun,
) -> None:
    """Late Night paginates. Losing page two must not rewrite the manifest with page one."""
    assert snapshot_run() == EXIT_OK
    good = snapshot_run.path("late-night").read_bytes()

    snapshot_run.api.fail_from_offset(tracks_path(LATE_NIGHT_ID), 2)

    assert snapshot_run(LATE_NIGHT_ID) == EXIT_FAILURE
    assert snapshot_run.path("late-night").read_bytes() == good


def test_a_fresh_manifest_is_readable_by_more_than_its_owner(snapshot_run: SnapshotRun) -> None:
    """mkstemp creates at 0600; these files are meant to be committed and read."""
    assert snapshot_run() == EXIT_OK

    assert stat.S_IMODE(snapshot_run.path("late-night").stat().st_mode) == 0o644


def test_the_explicit_flag_reaches_the_manifest(snapshot_run: SnapshotRun) -> None:
    """Censoring does not change a track's length, so this is the only thing that
    can keep a clean edit out of the library."""
    assert snapshot_run() == EXIT_OK

    captured = read_objects(snapshot_run.manifest("late-night"), "tracks")

    assert [track["explicit"] for track in captured] == [False, False, False]


def test_an_explicit_release_is_recorded_as_one() -> None:
    """The fixtures hold no explicit release, so this drives the reader directly."""
    document = manifest.build(
        "Late Night",
        [
            {
                "added_at": "2024-03-01T12:00:00Z",
                "track": {
                    "id": "1AhDOtG9vPSOmsWgNW0BEY",
                    "name": "Yonkers",
                    "duration_ms": 245000,
                    "explicit": True,
                    "external_ids": {"isrc": "USQX91100024"},
                    "artists": [{"name": "Tyler, The Creator"}],
                    "album": {"name": "Goblin", "artists": [{"name": "Tyler, The Creator"}]},
                },
            }
        ],
    )

    assert document.tracks[0].explicit is True


def test_a_track_whose_payload_omits_the_flag_records_nobody_said() -> None:
    """None is a third state: it is what every manifest written before this has."""
    document = manifest.build(
        "Late Night",
        [{"added_at": None, "track": {"id": "x", "name": "Untitled", "duration_ms": 1000}}],
    )

    assert document.tracks[0].explicit is None
