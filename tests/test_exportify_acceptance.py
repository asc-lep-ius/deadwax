"""The scenarios #9 was specified in, exercised end to end through the CLI.

Nothing here touches the network or reads credentials: that is the point of the
import, not an accident of the tests.
"""

from __future__ import annotations

import json
import logging
import zipfile
from dataclasses import dataclass
from typing import TYPE_CHECKING

import pytest
from test_exportify_parsing import HEADER, current_export, current_row, export, row

from deadwax.cli import main
from deadwax.command import EXIT_FAILURE, EXIT_OK
from deadwax.snapshot import manifest
from deadwax.snapshot.jsonread import as_object, read_object, read_objects, read_str

if TYPE_CHECKING:
    from pathlib import Path

    from deadwax.snapshot.jsonread import JsonObject


@dataclass
class CsvRun:
    """``deadwax snapshot --from-csv`` pointed at a temp directory."""

    manifests: Path
    exports: Path

    def __call__(self, *arguments: str) -> int:
        target = arguments[0] if arguments else str(self.exports)
        return main(
            [
                "snapshot",
                "--manifest-dir",
                str(self.manifests),
                "--from-csv",
                target,
                *arguments[1:],
            ]
        )

    def write(self, name: str, *rows: list[str], text: str | None = None) -> Path:
        self.exports.mkdir(parents=True, exist_ok=True)
        path = self.exports / f"{name}.csv"
        path.write_text(export(*rows, name=name).text if text is None else text, encoding="utf-8")
        return path

    def manifest(self, stem: str) -> JsonObject:
        return as_object(json.loads(self.path(stem).read_text(encoding="utf-8")))

    def path(self, stem: str) -> Path:
        return self.manifests / f"{stem}.json"


@pytest.fixture
def csv_run(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> CsvRun:
    caplog.set_level(logging.INFO)
    return CsvRun(tmp_path / "manifests", tmp_path / "exports")


def titles(document: JsonObject) -> list[str | None]:
    return [read_str(track, "title") for track in read_objects(document, "tracks")]


def test_a_playlist_csv_becomes_a_manifest(csv_run: CsvRun) -> None:
    csv_run.write(
        "Late Night",
        row(**{"Track Name": "Smokestack Lightning", "ISRC": "USQX91100024"}),
        row(**{"Track Name": "Tomorrow Never Knows", "ISRC": "GBAYE6600504"}),
        row(**{"Track Name": "Layla", "ISRC": "USPR37300012"}),
    )

    assert csv_run() == EXIT_OK

    document = csv_run.manifest("late-night")
    assert read_str(read_object(document, "playlist"), "name") == "Late Night"
    assert titles(document) == ["Smokestack Lightning", "Tomorrow Never Knows", "Layla"]
    for position, track in enumerate(read_objects(document, "tracks")):
        assert track["position"] == position
        assert read_str(track, "isrc")
        assert track["duration_ms"] > 0


def test_the_result_is_indistinguishable_from_an_api_snapshot(csv_run: CsvRun) -> None:
    """The whole contract: downstream must not be able to tell which path ran."""
    csv_run.write("Late Night", row())
    assert csv_run() == EXIT_OK

    from_csv = manifest.read(csv_run.path("late-night"))
    from_api = manifest.build(
        "Late Night",
        [
            {
                "added_at": "2024-03-01T12:00:00Z",
                "track": {
                    "id": "1AhDOtG9vPSOmsWgNW0BEY",
                    "name": "Yonkers",
                    "duration_ms": 245000,
                    "external_ids": {"isrc": "USQX91100024"},
                    # The export's Explicit column is this field. Both paths are
                    # given the same answer, because the contract is that they
                    # produce the same manifest from the same input.
                    "explicit": True,
                    "artists": [{"name": "Tyler, The Creator"}],
                    "album": {"name": "Goblin", "artists": [{"name": "Tyler, The Creator"}]},
                },
            }
        ],
    )

    assert from_csv.tracks == from_api.tracks


def test_a_track_with_no_isrc_is_kept_and_reported(
    csv_run: CsvRun, caplog: pytest.LogCaptureFixture
) -> None:
    csv_run.write("Late Night", row(ISRC=""), row())

    assert csv_run() == EXIT_OK
    assert len(read_objects(csv_run.manifest("late-night"), "tracks")) == 2
    assert "need manual identification" in caplog.text


def test_a_directory_imports_every_playlist_in_it(csv_run: CsvRun) -> None:
    csv_run.write("Late Night", row())
    csv_run.write("Commute", row(), row())
    csv_run.write("Gym", row())

    assert csv_run() == EXIT_OK
    assert {p.name for p in csv_run.manifests.iterdir()} == {
        "late-night.json",
        "commute.json",
        "gym.json",
    }


def test_the_export_all_zip_is_accepted_directly(csv_run: CsvRun, tmp_path: Path) -> None:
    archive = tmp_path / "spotify_playlists.zip"
    with zipfile.ZipFile(archive, "w") as handle:
        handle.writestr("Late Night.csv", export(row(), name="Late Night").text)
        handle.writestr("Commute.csv", export(row(), row(), name="Commute").text)

    assert csv_run(str(archive)) == EXIT_OK
    assert len(read_objects(csv_run.manifest("commute"), "tracks")) == 2
    assert len(read_objects(csv_run.manifest("late-night"), "tracks")) == 1


def test_liked_songs_import_under_the_name_the_api_path_uses(csv_run: CsvRun) -> None:
    csv_run.write("liked_songs", row())

    assert csv_run() == EXIT_OK
    assert read_str(read_object(csv_run.manifest("liked-songs"), "playlist"), "name") == (
        "Liked Songs"
    )


def test_a_file_that_is_not_an_exportify_export_is_refused(
    csv_run: CsvRun, caplog: pytest.LogCaptureFixture
) -> None:
    csv_run.write("Late Night", text="Song,Artist\nYonkers,Tyler\n")

    assert csv_run() == EXIT_FAILURE
    assert not csv_run.path("late-night").exists()
    assert "Track URI" in caplog.text


def test_a_malformed_row_refuses_its_file_without_taking_the_run_down(
    csv_run: CsvRun, caplog: pytest.LogCaptureFixture
) -> None:
    """The core of a terminal import: no partial manifest, no abandoned siblings."""
    lines = export(row(), row(), name="Late Night").text.splitlines()
    lines[2] = "spotify:track:abc,Truncated"
    csv_run.write("Late Night", text="\n".join(lines) + "\n")
    csv_run.write("Commute", row())

    assert csv_run() == EXIT_FAILURE
    assert not csv_run.path("late-night").exists()
    assert csv_run.path("commute").exists()
    assert "row 3" in caplog.text


def test_two_exports_whose_names_collide_are_both_refused(
    csv_run: CsvRun, caplog: pytest.LogCaptureFixture
) -> None:
    """No Spotify id to disambiguate with, so writing both would lose one silently."""
    csv_run.write("Late Night", row())
    csv_run.write("late night", row())
    csv_run.write("Commute", row())

    assert csv_run() == EXIT_FAILURE
    assert not csv_run.path("late-night").exists()
    assert csv_run.path("commute").exists()
    assert "collides" in caplog.text


def test_importing_an_unchanged_export_again_is_byte_identical(csv_run: CsvRun) -> None:
    csv_run.write("Late Night", row(), row())
    assert csv_run() == EXIT_OK
    first = csv_run.path("late-night").read_bytes()

    assert csv_run() == EXIT_OK
    assert csv_run.path("late-night").read_bytes() == first


def test_a_missing_path_is_reported_rather_than_raised(
    csv_run: CsvRun, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    assert csv_run(str(tmp_path / "nowhere.csv")) == EXIT_FAILURE
    assert "does not exist" in caplog.text


def test_from_csv_refuses_to_combine_with_authorize(
    csv_run: CsvRun, caplog: pytest.LogCaptureFixture
) -> None:
    csv_run.write("Late Night", row())

    assert csv_run(str(csv_run.exports), "--authorize") == EXIT_FAILURE
    assert "--authorize" in caplog.text


def test_from_csv_refuses_a_named_playlist(
    csv_run: CsvRun, caplog: pytest.LogCaptureFixture
) -> None:
    csv_run.write("Late Night", row())

    assert csv_run(str(csv_run.exports), "37i9dQZF1DXcBWIGoYBM5M") == EXIT_FAILURE
    assert "no playlist arguments" in caplog.text


def test_the_import_reads_no_credentials(csv_run: CsvRun, tmp_path: Path) -> None:
    """No env file exists here at all; the API path would have failed first."""
    csv_run.write("Late Night", row())

    assert not (tmp_path / "secrets").exists()
    assert csv_run() == EXIT_OK


def test_the_header_alone_yields_an_empty_manifest_rather_than_a_refusal(
    csv_run: CsvRun,
) -> None:
    """An empty playlist is a real thing to have exported, unlike an empty file."""
    csv_run.write("Late Night")

    assert csv_run() == EXIT_OK
    assert read_objects(csv_run.manifest("late-night"), "tracks") == []


def test_every_column_exportify_writes_is_tolerated(csv_run: CsvRun) -> None:
    """Extended exports carry audio features and genres; they are read past, not tripped on."""
    extended = [*HEADER, "Artist Genres", "Danceability", "Label"]
    values = [*row(), "hip hop", "0.82", "XL Recordings"]
    csv_run.write("Late Night", values, text=export(values, header=extended).text)

    assert csv_run() == EXIT_OK
    assert titles(csv_run.manifest("late-night")) == ["Yonkers"]


def test_a_current_format_export_imports(csv_run: CsvRun) -> None:
    csv_run.write("Late Night", text=current_export(current_row()).text)

    assert csv_run() == EXIT_OK

    track = manifest.read(csv_run.path("late-night")).tracks[0]
    assert track.artists == ("Kali Uchis", "Tyler, The Creator", "Bootsy Collins")
    assert track.duration_ms == 207454


def test_current_format_liked_songs_import_beside_spotifys_own_playlists(
    csv_run: CsvRun,
) -> None:
    """Spotify's playlists name no adder; they must not be taken for the saved tracks."""
    csv_run.write("Liked_Songs", text=current_export(current_row(**{"Added By": "listener"})).text)
    csv_run.write("Your_Top_Songs_2020", text=current_export(current_row(**{"Added By": ""})).text)

    assert csv_run() == EXIT_OK
    assert csv_run.path("liked-songs").exists()
    assert csv_run.path("your-top-songs-2020").exists()


def test_the_explicit_column_reaches_the_manifest(csv_run: CsvRun) -> None:
    csv_run.write(
        "Late Night",
        row(**{"Track Name": "Explicit One", "ISRC": "USQX91100024", "Explicit": "true"}),
        row(**{"Track Name": "Clean One", "ISRC": "GBAYE6600504", "Explicit": "false"}),
        row(**{"Track Name": "Unsaid", "ISRC": "USPR37300012", "Explicit": ""}),
    )

    assert csv_run() == EXIT_OK

    tracks = manifest.read(csv_run.path("late-night")).tracks
    assert [t.explicit for t in tracks] == [True, False, None]


def test_nested_csvs_and_zips_are_left_to_resolve_genres(csv_run: CsvRun) -> None:
    """#223 reads exports at any depth for their genres; the import stays one level deep."""
    csv_run.write("Late Night", row())
    deep = csv_run.exports / "2025" / "october"
    deep.mkdir(parents=True)
    (deep / "Commute.csv").write_text(export(row(), name="Commute").text, encoding="utf-8")
    with zipfile.ZipFile(csv_run.exports / "spotify_playlists.zip", "w") as handle:
        handle.writestr("Gym.csv", export(row(), name="Gym").text)

    assert csv_run() == EXIT_OK
    assert {path.name for path in csv_run.manifests.iterdir()} == {"late-night.json"}
