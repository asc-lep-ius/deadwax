"""The manifest's own guarantees: order, completeness, naming and atomic writes."""

from __future__ import annotations

import os
from typing import TYPE_CHECKING

import pytest

from deadwax.snapshot import manifest

if TYPE_CHECKING:
    from pathlib import Path

    from deadwax.snapshot.jsonread import JsonObject


def item(name: str, isrc: str | None = "GBAYE0601498") -> JsonObject:
    return {
        "added_at": "2024-03-01T18:22:41Z",
        "track": {
            "id": "0eGsygTp906u18L0Oimnem",
            "name": name,
            "duration_ms": 178000,
            "artists": [{"name": "The Beatles"}],
            "album": {"name": "Revolver", "artists": [{"name": "The Beatles"}]},
            "external_ids": {} if isrc is None else {"isrc": isrc},
        },
    }


def test_positions_follow_the_order_the_api_returned() -> None:
    document = manifest.build("Late Night", [item("A"), item("B"), item("C")])

    assert [track.title for track in document.tracks] == ["A", "B", "C"]
    assert [track.position for track in document.tracks] == [0, 1, 2]


def test_an_item_with_no_track_object_still_occupies_its_position() -> None:
    """A delisted track is reported as unresolvable, not quietly renumbered away."""
    document = manifest.build("Late Night", [item("A"), {"added_at": "2024-01-01T00:00:00Z"}])

    assert len(document.tracks) == 2
    assert document.tracks[1].position == 1
    assert document.tracks[1].spotify_id is None
    assert document.unidentified == (document.tracks[1],)


def test_multiple_album_artists_are_kept_rather_than_reduced_to_the_first() -> None:
    payload = item("Layla")
    payload["track"]["album"]["artists"] = [
        {"name": "Derek & The Dominos"},
        {"name": "Duane Allman"},
    ]

    document = manifest.build("Late Night", [payload])

    assert document.tracks[0].album_artist == "Derek & The Dominos, Duane Allman"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("GBAYE0601498", "GBAYE0601498"),
        ("gb-aye-06-01498", "GBAYE0601498"),
        ("GB AYE 06 01498", "GBAYE0601498"),
        ("not-an-isrc", None),
        ("GBAYE060149", None),
    ],
)
def test_isrcs_are_normalised_and_malformed_ones_refused(raw: str, expected: str | None) -> None:
    document = manifest.build("Late Night", [item("A", isrc=raw)])

    assert document.tracks[0].isrc == expected


def test_serialisation_carries_no_run_metadata() -> None:
    """Byte-identity on re-run depends on nothing in the file varying with the run."""
    document = manifest.build("Late Night", [item("A")], spotify_id="abc", owner="me")

    assert manifest.to_json(document) == manifest.to_json(document)
    assert manifest.to_json(document).endswith("}\n")


def test_a_write_that_fails_leaves_the_previous_manifest_and_no_litter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "late-night.json"
    manifest.write(path, manifest.build("Late Night", [item("A")]))
    original = path.read_bytes()

    def refuse(source: object, destination: object) -> None:
        del source, destination
        raise OSError("no space left on device")

    monkeypatch.setattr(os, "replace", refuse)

    with pytest.raises(OSError, match="no space"):
        manifest.write(path, manifest.build("Late Night", [item("A"), item("B")]))

    assert path.read_bytes() == original
    assert list(tmp_path.iterdir()) == [path]


@pytest.mark.parametrize(
    ("name", "stem"),
    [
        ("Late Night", "late-night"),
        ("  Songs / Of 1972!  ", "songs-of-1972"),
        ("Café Müller", "cafe-muller"),
        ("日本", ""),
    ],
)
def test_slugify(name: str, stem: str) -> None:
    assert manifest.slugify(name) == stem


def test_playlists_sharing_a_name_are_all_disambiguated_by_id() -> None:
    """Suffixing only the later ones would make filenames depend on API ordering."""
    stems = manifest.unique_stems([("Mixtape", "aaa"), ("Late Night", "bbb"), ("Mixtape", "ccc")])

    assert stems == ["mixtape-aaa", "late-night", "mixtape-ccc"]


def test_a_name_that_slugifies_to_nothing_still_gets_a_filename() -> None:
    assert manifest.unique_stems([("日本", "zzz")]) == ["playlist"]


def test_a_name_that_cannot_be_encoded_leaves_no_temporary_file(tmp_path: Path) -> None:
    """A lone surrogate raises UnicodeEncodeError — a ValueError, not an OSError.

    The narrow ``except OSError`` this replaced would have leaked the temp file
    into a directory whose whole contents are meant to be reviewable in a diff.
    """
    path = tmp_path / "late-night.json"

    with pytest.raises(UnicodeEncodeError):
        manifest.write(path, manifest.build("Late \ud800 Night", [item("A")]))

    assert list(tmp_path.iterdir()) == []


def test_a_filesystem_that_cannot_set_a_mode_still_gets_its_manifest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """vfat and exFAT answer chmod with EPERM. The mode is cosmetic; the write is not."""

    def refuse(path: object, mode: int) -> None:
        del path, mode
        raise PermissionError("Operation not permitted")

    monkeypatch.setattr(os, "chmod", refuse)

    manifest.write(tmp_path / "late-night.json", manifest.build("Late Night", [item("A")]))

    assert (tmp_path / "late-night.json").exists()
    assert list(tmp_path.iterdir()) == [tmp_path / "late-night.json"]
