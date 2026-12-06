"""The scenarios #25 specified for files already on disk, driven through the CLI.

``deadwax library --write`` copies the recording MBID every manifest agrees on
into each file that lacks one. Real Opus throughout, and every tag read back
through mutagen, as for #16.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from conftest import audio_packets
from test_library_mbid import NEVER_WRITTEN, keys

from deadwax.command import EXIT_FAILURE, EXIT_OK
from deadwax.library import tagging
from deadwax.snapshot import manifest
from deadwax.snapshot.manifest import Manifest, Track

if TYPE_CHECKING:
    from pathlib import Path

    import pytest
    from conftest import LibraryRun

ISRC = "USMC15746289"
OTHER_ISRC = "GBAYE0601498"
MBID = "4c1d6a6e-7f1d-4a0e-9a3d-1f8b2c5d9e11"
OTHER_MBID = "b9ad642e-b012-41c7-b72a-42cf4911f9ff"


def row(isrc: str = ISRC, mbid: str | None = MBID, position: int = 0) -> Track:
    return Track(
        position=position,
        isrc=isrc,
        spotify_id=None,
        title="Smokestack Lightning",
        artists=("Howlin' Wolf",),
        album="Moanin' in the Moonlight",
        album_artist="Howlin' Wolf",
        duration_ms=191_000,
        added_at=None,
        musicbrainz_recording_id=mbid,
    )


def given_manifest(run: LibraryRun, stem: str, *tracks: Track) -> Path:
    path = run.manifests / f"{stem}.json"
    manifest.write(path, Manifest(stem, None, "listener", None, tracks))
    return path


def given_tagged_file(run: LibraryRun, isrc: str = ISRC) -> Path:
    """A file acquire wrote before #25: identity and fingerprint, no MBID."""
    path = run.given_file(f"Howlin' Wolf/Moanin'/Smokestack [{isrc}].opus")
    tagging.write_identity(path, isrc, source="spotify")
    tagging.write_fields(
        path,
        {
            tagging.FINGERPRINT_FIELD: "AQADalready",
            # Measured already (#47), so the gain is not what these tests see written.
            tagging.GAIN_FIELD: "+23.10 dB",
            tagging.PEAK_FIELD: "0.012882",
        },
    )
    return path


# --- Scenario: backfill tags files already on disk ---------------------------


def test_a_file_gains_the_mbid_its_manifest_resolved(library_run: LibraryRun) -> None:
    given_manifest(library_run, "late-night", row())
    path = given_tagged_file(library_run)

    assert library_run("--write") == EXIT_OK

    assert tagging.read_field(path, tagging.MBID_FIELD) == MBID


def test_a_second_run_changes_nothing(library_run: LibraryRun) -> None:
    given_manifest(library_run, "late-night", row())
    path = given_tagged_file(library_run)
    library_run("--write")
    after_first = path.read_bytes()

    assert library_run("--write") == EXIT_OK

    assert path.read_bytes() == after_first


def test_the_backfill_adds_the_mbid_and_nothing_else(library_run: LibraryRun) -> None:
    """The exact key set, so an album MBID written "while it's at it" fails here."""
    given_manifest(library_run, "late-night", row())
    path = given_tagged_file(library_run)
    before = keys(path)

    library_run("--write")

    assert keys(path) - before == {tagging.MBID_FIELD}
    assert not set(NEVER_WRITTEN) & keys(path)


def test_the_audio_is_untouched_by_the_backfill(library_run: LibraryRun) -> None:
    given_manifest(library_run, "late-night", row())
    path = given_tagged_file(library_run)
    before = audio_packets(path)

    library_run("--write")

    assert audio_packets(path) == before


def test_a_dry_run_counts_the_mbids_and_writes_none(
    library_run: LibraryRun, caplog: pytest.LogCaptureFixture
) -> None:
    given_manifest(library_run, "late-night", row())
    path = given_tagged_file(library_run)
    before = path.read_bytes()

    assert library_run() == EXIT_OK

    assert path.read_bytes() == before
    assert "recording MBID: 1 file(s) would gain it" in caplog.text


def test_manifests_that_agree_are_not_a_dispute(library_run: LibraryRun) -> None:
    given_manifest(library_run, "late-night", row())
    given_manifest(library_run, "bangers", row(OTHER_ISRC, OTHER_MBID), row(position=1))
    path = given_tagged_file(library_run)

    library_run("--write")

    assert tagging.read_field(path, tagging.MBID_FIELD) == MBID


# --- Scenario: a track with no MBID is left alone ----------------------------


def test_a_file_with_no_resolved_mbid_gets_no_musicbrainz_tag(
    library_run: LibraryRun, caplog: pytest.LogCaptureFixture
) -> None:
    given_manifest(library_run, "late-night", row(mbid=None))
    path = given_tagged_file(library_run)

    assert library_run("--write") == EXIT_OK

    assert not any(key.startswith("musicbrainz") for key in keys(path))
    assert "1 have none resolved in any manifest and nothing to write" in caplog.text


def test_a_file_no_manifest_names_is_counted_as_nothing_to_write(
    library_run: LibraryRun, caplog: pytest.LogCaptureFixture
) -> None:
    given_manifest(library_run, "late-night", row(OTHER_ISRC, OTHER_MBID))
    path = given_tagged_file(library_run)

    library_run("--write")

    assert tagging.read_field(path, tagging.MBID_FIELD) is None
    assert "1 have none resolved in any manifest" in caplog.text


# --- Misuse: two manifests disagree -----------------------------------------


def test_disagreeing_manifests_write_nothing_and_say_why(
    library_run: LibraryRun, caplog: pytest.LogCaptureFixture
) -> None:
    given_manifest(library_run, "late-night", row())
    given_manifest(library_run, "bangers", row(mbid=OTHER_MBID))
    path = given_tagged_file(library_run)

    assert library_run("--write") == EXIT_OK

    assert tagging.read_field(path, tagging.MBID_FIELD) is None
    assert "the manifests disagree" in caplog.text
    assert f"{MBID} in late-night.json" in caplog.text
    assert f"{OTHER_MBID} in bangers.json" in caplog.text


def test_an_mbid_already_on_a_file_is_never_rewritten(library_run: LibraryRun) -> None:
    """Copied only into a file that has none; one already there is somebody's answer."""
    given_manifest(library_run, "late-night", row())
    path = given_tagged_file(library_run)
    tagging.write_fields(path, {tagging.MBID_FIELD: OTHER_MBID})
    before = path.read_bytes()

    library_run("--write")

    assert path.read_bytes() == before


def test_an_unreadable_manifest_stops_the_run_before_any_file(
    library_run: LibraryRun, caplog: pytest.LogCaptureFixture
) -> None:
    """Skipping it could hide the one manifest that disagrees."""
    given_manifest(library_run, "late-night", row())
    (library_run.manifests / "broken.json").write_text("{not json")
    path = given_tagged_file(library_run)
    before = path.read_bytes()

    assert library_run("--write") == EXIT_FAILURE

    assert path.read_bytes() == before
    assert "broken.json" in caplog.text
