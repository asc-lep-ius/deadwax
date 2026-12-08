"""Reading a manifest back: what ``resolve`` amends, it must first not lose.

``snapshot`` only ever wrote manifests. Every later command reads one, so the
round trip through disk is now a guarantee in its own right.
"""

from __future__ import annotations

import json
from dataclasses import replace
from typing import TYPE_CHECKING

import pytest

from deadwax.snapshot import manifest
from deadwax.snapshot.manifest import Manifest, ManifestError, Track

if TYPE_CHECKING:
    from pathlib import Path


def track(position: int = 0, **overrides: object) -> Track:
    fields: dict[str, object] = {
        "position": position,
        "isrc": "GBAYE0601498",
        "spotify_id": "0eGsygTp906u18L0Oimnem",
        "title": "Tomorrow Never Knows",
        "artists": ("The Beatles",),
        "album": "Revolver",
        "album_artist": "The Beatles",
        "duration_ms": 178000,
        "added_at": "2024-03-01T18:22:41Z",
    }
    return Track(**{**fields, **overrides})  # pyright: ignore[reportArgumentType]


def document(*tracks: Track) -> Manifest:
    return Manifest(
        name="Late Night",
        spotify_id="3cEYpjA9oz9GiPac4AsH4n",
        owner="listener",
        snapshot_id="AAAABBBB",
        tracks=tracks,
    )


def test_a_written_manifest_reads_back_identical(tmp_path: Path) -> None:
    original = document(track(0), track(1, isrc=None, title="Layla"))
    path = tmp_path / "late-night.json"

    manifest.write(path, original)

    assert manifest.read(path) == original


def test_a_resolved_manifest_keeps_its_mbids_across_the_round_trip(tmp_path: Path) -> None:
    mbid = "b9ad642e-b012-41c7-b72a-42cf4911f9ff"
    path = tmp_path / "late-night.json"
    manifest.write(path, document(track(0, musicbrainz_recording_id=mbid)))

    reloaded = manifest.read(path)

    assert reloaded.tracks[0].musicbrainz_recording_id == mbid
    assert json.loads(path.read_text())["tracks"][0]["musicbrainz_recording_id"] == mbid


def test_an_unresolved_track_carries_a_null_rather_than_no_field(tmp_path: Path) -> None:
    """``null`` and "absent" both mean "retry me", but only one of them says so."""
    path = tmp_path / "late-night.json"
    manifest.write(path, document(track(0)))

    stored = json.loads(path.read_text())["tracks"][0]

    assert "musicbrainz_recording_id" in stored
    assert stored["musicbrainz_recording_id"] is None


def test_rewriting_an_unchanged_manifest_is_byte_identical(tmp_path: Path) -> None:
    """What lets ``resolve`` leave a fully-cached manifest alone and prove it."""
    path = tmp_path / "late-night.json"
    manifest.write(path, document(track(0), track(1)))
    before = path.read_bytes()

    manifest.write(path, manifest.read(path))

    assert path.read_bytes() == before


def test_amending_one_track_leaves_every_other_field_alone(tmp_path: Path) -> None:
    path = tmp_path / "late-night.json"
    original = document(track(0), track(1, title="Layla"))
    manifest.write(path, original)

    loaded = manifest.read(path)
    amended = replace(
        loaded,
        tracks=(
            replace(
                loaded.tracks[0], musicbrainz_recording_id="b9ad642e-b012-41c7-b72a-42cf4911f9ff"
            ),
            loaded.tracks[1],
        ),
    )
    manifest.write(path, amended)

    reread = manifest.read(path)
    assert reread.tracks[1] == original.tracks[1]
    assert replace(reread.tracks[0], musicbrainz_recording_id=None) == original.tracks[0]


def test_a_stored_position_survives_a_gap_in_the_numbering(tmp_path: Path) -> None:
    path = tmp_path / "late-night.json"
    manifest.write(path, document(track(0), track(7)))

    assert [t.position for t in manifest.read(path).tracks] == [0, 7]


def test_a_future_schema_version_is_refused_rather_than_rewritten(tmp_path: Path) -> None:
    """Reading it as this version and writing it back would drop whatever the next adds."""
    path = tmp_path / "late-night.json"
    manifest.write(path, document(track(0)))
    stored = json.loads(path.read_text())
    stored["schema_version"] = manifest.SCHEMA_VERSION + 1
    path.write_text(json.dumps(stored))

    with pytest.raises(ManifestError, match="schema_version"):
        manifest.read(path)


@pytest.mark.parametrize(
    ("content", "expected"),
    [("{ not json", "not valid JSON"), ("[]", "not a manifest")],
)
def test_a_file_that_is_not_a_manifest_is_reported_not_crashed(
    tmp_path: Path, content: str, expected: str
) -> None:
    path = tmp_path / "late-night.json"
    path.write_text(content)

    with pytest.raises(ManifestError, match=expected):
        manifest.read(path)


def test_a_missing_manifest_is_reported_as_such(tmp_path: Path) -> None:
    with pytest.raises(ManifestError, match="could not read"):
        manifest.read(tmp_path / "absent.json")


def test_a_row_with_nothing_in_it_still_yields_a_track(tmp_path: Path) -> None:
    """A hand-edited manifest is external input; no field of it may raise."""
    path = tmp_path / "late-night.json"
    path.write_text(json.dumps({"schema_version": manifest.SCHEMA_VERSION, "tracks": [{}, 7]}))

    loaded = manifest.read(path)

    assert loaded.name == "late-night"
    assert [t.position for t in loaded.tracks] == [0, 1]
    assert loaded.tracks[0].artists == ()


@pytest.mark.parametrize(
    ("stored", "expected"),
    [
        ("GBAYE0601498", "GBAYE0601498"),
        ("gb-aye-06-01498", "GBAYE0601498"),
        ("not an isrc", None),
        (None, None),
    ],
)
def test_only_a_well_formed_isrc_is_offered_for_lookup(
    stored: str | None, expected: str | None
) -> None:
    """Whatever is on disk stays on disk; only this is ever pasted into a URL."""
    row = track(0, isrc=stored)

    assert row.lookup_isrc == expected
    assert row.isrc == stored


@pytest.mark.parametrize("tracks", ['{"a": 1}', "null", '"three"'])
def test_a_manifest_whose_tracks_are_not_an_array_is_refused(tmp_path: Path, tracks: str) -> None:
    """Reading it as empty would report a corrupt file as a clean, trackless run."""
    path = tmp_path / "late-night.json"
    path.write_text(f'{{"schema_version": {manifest.SCHEMA_VERSION}, "tracks": {tracks}}}')

    with pytest.raises(ManifestError, match="no tracks array"):
        manifest.read(path)


# --- Schema 1, which is what the manifests already on disk are --------------


def as_version_one(path: Path) -> None:
    """Rewrite a manifest as the schema the committed manifests were written in."""
    stored = json.loads(path.read_text())
    stored["schema_version"] = 1
    for row in stored["tracks"]:
        row.pop("youtube_id", None)
    stored["playlist"].pop("youtube_id", None)
    path.write_text(json.dumps(stored, indent=2) + "\n", encoding="utf-8")


def test_a_manifest_written_before_the_youtube_import_still_reads(tmp_path: Path) -> None:
    """The 71 committed manifests are version 1 and must not need migrating."""
    path = tmp_path / "late-night.json"
    manifest.write(path, document(track(0), track(1)))
    as_version_one(path)

    loaded = manifest.read(path)

    assert [t.isrc for t in loaded.tracks] == ["GBAYE0601498"] * 2
    assert loaded.source == manifest.SOURCE_SPOTIFY
    assert all(t.youtube_id is None for t in loaded.tracks)


def test_reading_an_old_manifest_and_writing_it_back_loses_nothing(tmp_path: Path) -> None:
    path = tmp_path / "late-night.json"
    original = document(track(0), track(1))
    manifest.write(path, original)
    as_version_one(path)

    manifest.write(path, manifest.read(path))

    assert manifest.read(path) == original
    assert json.loads(path.read_text())["schema_version"] == manifest.SCHEMA_VERSION


def test_a_spotify_manifest_gains_no_youtube_field(tmp_path: Path) -> None:
    """A null on every row of all 71 would be thousands of lines of diff saying nothing."""
    path = tmp_path / "late-night.json"
    manifest.write(path, document(track(0)))

    stored = json.loads(path.read_text())

    assert "youtube_id" not in stored["tracks"][0]
    assert "youtube_id" not in stored["playlist"]
    assert stored["source"] == "spotify"


def test_provenance_survives_the_round_trip(tmp_path: Path) -> None:
    path = tmp_path / "imported.json"
    original = replace(
        document(track(0, isrc=None, spotify_id=None, youtube_id="PlaylistVd2")),
        source=manifest.SOURCE_YOUTUBE,
        youtube_id="PLInventedPlaylist000001",
    )

    manifest.write(path, original)

    assert manifest.read(path) == original


# --- Schema 4: a row somebody asked for from the phone (#53) ----------------


def as_version_three(path: Path) -> None:
    """Rewrite a manifest as the schema every manifest was before #53."""
    stored = json.loads(path.read_text())
    stored["schema_version"] = 3
    for row in stored["tracks"]:
        row.pop("requested", None)
    path.write_text(json.dumps(stored, indent=2) + "\n", encoding="utf-8")


def test_a_requested_row_keeps_its_flag_across_the_round_trip(tmp_path: Path) -> None:
    path = tmp_path / "late-night.json"
    original = document(track(0), track(1, requested=True))

    manifest.write(path, original)

    assert [t.requested for t in manifest.read(path).tracks] == [False, True]


def test_a_version_three_manifest_reads_as_nobody_having_requested_anything(
    tmp_path: Path,
) -> None:
    path = tmp_path / "late-night.json"
    original = document(track(0, explicit=True), track(1, youtube_id="MusicVideo1"))
    manifest.write(path, original)
    as_version_three(path)

    manifest.write(path, manifest.read(path))

    assert manifest.read(path) == original
    assert json.loads(path.read_text())["schema_version"] == 4


def test_a_row_nobody_requested_gains_no_field(tmp_path: Path) -> None:
    """A false on every row would be a diff the size of the library saying nothing."""
    path = tmp_path / "late-night.json"
    manifest.write(path, document(track(0)))

    assert "requested" not in json.loads(path.read_text())["tracks"][0]
