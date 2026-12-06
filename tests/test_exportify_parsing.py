"""Unit coverage for reading one Exportify export.

The comma hazard gets the most attention here because it is the one defect in
this import that corrupts data rather than stopping it: a naive split turns
"Tyler, The Creator" into two artists, and in a one-shot migration there is no
second export to notice it against.
"""

from __future__ import annotations

import csv
import io
import zipfile
from typing import TYPE_CHECKING

import pytest

from deadwax.snapshot import exportify
from deadwax.snapshot.exportify import Export, ExportError
from deadwax.snapshot.manifest import LIKED_SONGS_NAME

if TYPE_CHECKING:
    from pathlib import Path

HEADER = [
    "Track URI",
    "Track Name",
    "Artist URI(s)",
    "Artist Name(s)",
    "Album URI",
    "Album Name",
    "Album Artist URI(s)",
    "Album Artist Name(s)",
    "Album Release Date",
    "Disc Number",
    "Track Number",
    "Track Duration (ms)",
    "Explicit",
    "Popularity",
    "ISRC",
    "Added By",
    "Added At",
]

ARTIST_URI = "spotify:artist:4V8LLVI7PbaPR0K2TGSxFF"
OTHER_ARTIST_URI = "spotify:artist:3TVXtAsR1Inumwj472S9r4"


def row(**overrides: str) -> list[str]:
    values = {
        "Track URI": "spotify:track:1AhDOtG9vPSOmsWgNW0BEY",
        "Track Name": "Yonkers",
        "Artist URI(s)": ARTIST_URI,
        "Artist Name(s)": r"Tyler\, The Creator",
        "Album URI": "spotify:album:2QuXmLL0Lqwc0O9dSyPsHS",
        "Album Name": "Goblin",
        "Album Artist URI(s)": ARTIST_URI,
        "Album Artist Name(s)": r"Tyler\, The Creator",
        "Album Release Date": "2011-05-10",
        "Disc Number": "1",
        "Track Number": "3",
        "Track Duration (ms)": "245000",
        "Explicit": "true",
        "Popularity": "70",
        "ISRC": "USQX91100024",
        "Added By": "spotify:user:listener",
        "Added At": "2024-03-01T12:00:00Z",
    }
    values.update(overrides)
    return [values[column] for column in HEADER]


def export(*rows: list[str], name: str = "Late Night", header: list[str] | None = None) -> Export:
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow(HEADER if header is None else header)
    writer.writerows(rows)
    return Export(name=name, origin=f"{name}.csv", text=buffer.getvalue())


# --- the comma hazard -------------------------------------------------------


def test_an_escaped_comma_does_not_split_a_single_artists_name() -> None:
    """The headline defect: Exportify escapes the comma, so the boundary is real."""
    track = exportify.parse(export(row())).tracks[0]

    assert track.artists == ("Tyler, The Creator",)
    assert track.album_artist == "Tyler, The Creator"


def test_a_genuine_multi_artist_row_still_splits() -> None:
    track = exportify.parse(
        export(
            row(
                **{
                    "Artist URI(s)": f"{ARTIST_URI}, {OTHER_ARTIST_URI}",
                    "Artist Name(s)": "Madvillain, Madlib",
                }
            )
        )
    ).tracks[0]

    assert track.artists == ("Madvillain", "Madlib")


def test_an_escaped_comma_splits_correctly_alongside_other_artists() -> None:
    """The real case from the export: two artists, one of whom has a comma."""
    track = exportify.parse(
        export(
            row(
                **{
                    "Artist URI(s)": f"{ARTIST_URI}, {OTHER_ARTIST_URI}",
                    "Artist Name(s)": r"Grover Washington\, Jr., Bill Withers",
                }
            )
        )
    ).tracks[0]

    assert track.artists == ("Grover Washington, Jr.", "Bill Withers")


def test_a_backslash_that_is_not_an_escape_survives() -> None:
    """ "Axwell /\\ Ingrosso" is the artist's actual name; only "\\," is an escape."""
    track = exportify.parse(
        export(
            row(
                **{
                    "Artist URI(s)": f"{ARTIST_URI}, {OTHER_ARTIST_URI}",
                    "Artist Name(s)": "Axwell /\\ Ingrosso, Axwell",
                }
            )
        )
    ).tracks[0]

    assert track.artists == ("Axwell /\\ Ingrosso", "Axwell")


def test_a_count_that_disagrees_with_the_split_keeps_the_names_joined(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Defensive: an export not escaped the way this reads it is not guessed at."""
    track = exportify.parse(
        export(
            row(
                **{
                    "Artist URI(s)": f"{ARTIST_URI}, {OTHER_ARTIST_URI}",
                    "Artist Name(s)": "Tyler, The Creator, Drake",
                }
            )
        )
    ).tracks[0]

    assert track.artists == ("Tyler, The Creator, Drake",)
    assert "cannot be trusted" in caplog.text


def test_three_uris_yield_three_artists() -> None:
    track = exportify.parse(
        export(
            row(
                **{
                    "Artist URI(s)": ", ".join([ARTIST_URI, OTHER_ARTIST_URI, ARTIST_URI]),
                    "Artist Name(s)": "Run The Jewels, Killer Mike, El-P",
                }
            )
        )
    ).tracks[0]

    assert track.artists == ("Run The Jewels", "Killer Mike", "El-P")


@pytest.mark.parametrize("uris", ["", None])
def test_no_uri_column_value_leaves_the_name_whole(uris: str | None) -> None:
    """Without a count to check against, the value is kept whole -- but unescaped."""
    assert exportify.split_artists(r"Tyler\, The Creator", uris) == ("Tyler, The Creator",)


def test_no_artist_name_yields_no_artists() -> None:
    assert exportify.split_artists(None, ARTIST_URI) == ()


# --- the current format -----------------------------------------------------

#: The header of every file in a 2026-10-29 Export All: no URI columns, and
#: artists joined with ";" rather than an escaped ", ".
CURRENT_HEADER = [
    "Track URI",
    "ISRC",
    "Track Name",
    "Album Name",
    "Artist Name(s)",
    "Release Date",
    "Duration (ms)",
    "Popularity",
    "Explicit",
    "Added By",
    "Added At",
    "Genres",
    "Record Label",
]


def current_row(**overrides: str) -> list[str]:
    """A row as that export wrote it, the values copied from it."""
    values = {
        "Track URI": "spotify:track:1otG6j1WHNvl9WgXLWkHTo",
        "ISRC": "GBUM71706492",
        "Track Name": "After The Storm (feat. Tyler, The Creator & Bootsy Collins)",
        "Album Name": "Isolation",
        "Artist Name(s)": "Kali Uchis;Tyler, The Creator;Bootsy Collins",
        "Release Date": "2018-04-06",
        "Duration (ms)": "207454",
        "Popularity": "70",
        "Explicit": "false",
        "Added By": "31omd6jobwv7iuq24hs6ntgqyiqq",
        "Added At": "2025-01-30T03:46:59Z",
        "Genres": "",
        "Record Label": "Universal Music Group",
    }
    values.update(overrides)
    return [values[column] for column in CURRENT_HEADER]


def current_export(*rows: list[str]) -> Export:
    return export(*rows, header=CURRENT_HEADER)


def test_a_current_format_row_splits_on_semicolons_and_keeps_its_commas() -> None:
    track = exportify.parse(current_export(current_row())).tracks[0]

    assert track.artists == ("Kali Uchis", "Tyler, The Creator", "Bootsy Collins")


def test_a_comma_alone_never_splits_a_current_format_name() -> None:
    track = exportify.parse(
        current_export(current_row(**{"Artist Name(s)": "Earth, Wind & Fire"}))
    ).tracks[0]

    assert track.artists == ("Earth, Wind & Fire",)


def test_a_backslash_in_a_current_format_name_is_a_character() -> None:
    track = exportify.parse(
        current_export(
            current_row(**{"Artist Name(s)": "Axwell /\\ Ingrosso;Axwell;Sebastian Ingrosso"})
        )
    ).tracks[0]

    assert track.artists == ("Axwell /\\ Ingrosso", "Axwell", "Sebastian Ingrosso")


def test_an_escaped_comma_in_the_current_format_is_not_unescaped() -> None:
    """Only the first format escapes, so "\\," here is what the name says."""
    assert exportify.split_current_artists("A\\, B") == ("A\\, B",)


def test_an_empty_part_keeps_the_names_joined(caplog: pytest.LogCaptureFixture) -> None:
    assert exportify.split_current_artists("Madvillain;;Madlib") == ("Madvillain;;Madlib",)
    assert "keeping the names joined" in caplog.text


def test_the_current_format_carries_every_identity_field() -> None:
    track = exportify.parse(current_export(current_row())).tracks[0]

    assert track.isrc == "GBUM71706492"
    assert track.spotify_id == "1otG6j1WHNvl9WgXLWkHTo"
    assert track.title == "After The Storm (feat. Tyler, The Creator & Bootsy Collins)"
    assert track.album == "Isolation"
    assert track.album_artist is None
    assert track.duration_ms == 207454
    assert track.added_at == "2025-01-30T03:46:59Z"
    assert track.explicit is False


# --- identity ---------------------------------------------------------------


def test_every_identity_field_survives_the_row() -> None:
    track = exportify.parse(export(row())).tracks[0]

    assert track.position == 0
    assert track.isrc == "USQX91100024"
    assert track.spotify_id == "1AhDOtG9vPSOmsWgNW0BEY"
    assert track.title == "Yonkers"
    assert track.album == "Goblin"
    assert track.album_artist == "Tyler, The Creator"
    assert track.duration_ms == 245000
    assert track.added_at == "2024-03-01T12:00:00Z"
    assert track.musicbrainz_recording_id is None


def test_a_track_with_no_isrc_keeps_its_position() -> None:
    document = exportify.parse(export(row(ISRC=""), row()))

    assert [track.isrc for track in document.tracks] == [None, "USQX91100024"]
    assert document.tracks[0].position == 0
    assert document.unidentified == (document.tracks[0],)


def test_a_malformed_isrc_is_discarded_rather_than_passed_off(
    caplog: pytest.LogCaptureFixture,
) -> None:
    track = exportify.parse(export(row(ISRC="not-an-isrc"))).tracks[0]

    assert track.isrc is None
    assert "not-an-isrc" in caplog.text


def test_an_isrc_with_separators_is_normalised() -> None:
    assert exportify.parse(export(row(ISRC="US-QX9-11-00024"))).tracks[0].isrc == "USQX91100024"


def test_a_track_uri_that_is_not_one_yields_no_id() -> None:
    track = exportify.parse(export(row(**{"Track URI": "https://example.invalid/x"}))).tracks[0]

    assert track.spotify_id is None


def test_a_nonnumeric_duration_warns_but_keeps_the_track(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A field-level value problem costs one filter, not a playlist."""
    track = exportify.parse(export(row(**{"Track Duration (ms)": "three minutes"}))).tracks[0]

    assert track.duration_ms is None
    assert track.title == "Yonkers"
    assert "three minutes" in caplog.text


def test_manifest_level_spotify_fields_are_null() -> None:
    """A CSV carries no playlist id, owner or snapshot id, and all three are nullable."""
    document = exportify.parse(export(row()))

    assert (document.spotify_id, document.owner, document.snapshot_id) == (None, None, None)
    assert document.name == "Late Night"


# --- refusing a file --------------------------------------------------------


def test_a_csv_that_is_not_an_exportify_export_is_refused() -> None:
    with pytest.raises(ExportError, match="Track URI"):
        exportify.parse(export(row(), header=["Song", "Artist"]))


def test_the_refusal_names_every_missing_column() -> None:
    header = [column for column in HEADER if column not in ("ISRC", "Track URI")]
    with pytest.raises(ExportError) as caught:
        exportify.parse(export(header=header))

    assert "Track URI" in str(caught.value)
    assert "ISRC" in str(caught.value)


def test_a_first_format_file_without_its_uri_column_is_refused() -> None:
    """Read as the current format, its escaped commas would stay in the names."""
    header = [column for column in HEADER if column != "Artist URI(s)"]
    with pytest.raises(ExportError, match=r"Artist URI\(s\)"):
        exportify.parse(export(header=header))


def test_a_short_row_refuses_the_file_and_names_the_row() -> None:
    text = export(row(), row()).text.splitlines()
    text[2] = "spotify:track:abc,Truncated"
    broken = Export(name="Late Night", origin="Late Night.csv", text="\n".join(text) + "\n")

    with pytest.raises(ExportError, match="row 3"):
        exportify.parse(broken)


def test_an_empty_file_is_refused() -> None:
    with pytest.raises(ExportError, match="empty"):
        exportify.parse(Export(name="Late Night", origin="Late Night.csv", text=""))


# --- collecting -------------------------------------------------------------


def test_a_directory_is_collected_in_a_stable_order(tmp_path: Path) -> None:
    for name in ("Zeta", "Alpha", "Mid"):
        (tmp_path / f"{name}.csv").write_text(export(row(), name=name).text, encoding="utf-8")

    assert [found.name for found in exportify.collect(tmp_path)] == ["Alpha", "Mid", "Zeta"]


def test_a_zip_is_collected_without_unpacking_it(tmp_path: Path) -> None:
    archive = tmp_path / "spotify_playlists.zip"
    with zipfile.ZipFile(archive, "w") as handle:
        handle.writestr("Late Night.csv", export(row()).text)
        handle.writestr("Commute.csv", export(row(), name="Commute").text)

    found = exportify.collect(archive)

    assert [export.name for export in found] == ["Commute", "Late Night"]
    assert "spotify_playlists.zip:" in found[0].origin


def test_a_byte_order_mark_does_not_ride_along_in_the_first_header(tmp_path: Path) -> None:
    path = tmp_path / "Late Night.csv"
    path.write_text(export(row()).text, encoding="utf-8-sig")

    assert exportify.parse(exportify.collect(path)[0]).tracks[0].title == "Yonkers"


def test_exportify_filename_munging_is_undone() -> None:
    """Underscores are spaces; punctuation and non-ASCII came through untouched."""
    assert exportify.playlist_name("a_waltz_for_a_rainy_night.csv") == "a waltz for a rainy night"
    assert exportify.playlist_name("(mostly)_jazz_and_chill.csv") == "(mostly) jazz and chill"
    assert exportify.playlist_name("this_is_$uicideboy$.csv") == "this is $uicideboy$"
    assert exportify.playlist_name("düne.csv") == "düne"


def test_a_name_of_nothing_but_separators_keeps_what_exportify_wrote() -> None:
    """Unmunging "_" yields whitespace, which reads as nameless."""
    assert exportify.playlist_name("_.csv") == "_"


def test_saved_tracks_are_recognised_by_having_no_adder() -> None:
    """A playlist item records who added it; a saved track has nobody to record."""
    saved = "Track URI,Artist URI(s),Added By\nspotify:track:a,,\nspotify:track:b,,\n"
    assert exportify.playlist_name("liked.csv", saved) == LIKED_SONGS_NAME


def test_a_playlist_that_happens_to_be_called_liked_is_left_alone() -> None:
    playlist = "Track URI,Artist URI(s),Added By\nspotify:track:a,,spotify:user:listener\n"
    assert exportify.playlist_name("liked.csv", playlist) == "liked"


def test_a_current_format_playlist_with_no_adder_keeps_its_name() -> None:
    """Spotify's own playlists name no adder in the current format; saved tracks do."""
    generated = current_export(current_row(**{"Added By": ""}), current_row(**{"Added By": ""}))
    assert exportify.playlist_name("Your_Top_Songs_2020.csv", generated.text) == (
        "Your Top Songs 2020"
    )


def test_current_format_saved_tracks_are_named_by_their_file() -> None:
    saved = current_export(current_row(**{"Added By": "listener"}))
    assert exportify.playlist_name("Liked_Songs.csv", saved.text) == LIKED_SONGS_NAME


def test_a_file_named_for_liked_songs_still_maps_without_the_column() -> None:
    assert exportify.playlist_name("Liked Songs.csv") == LIKED_SONGS_NAME
    assert exportify.playlist_name("liked_songs.csv") == LIKED_SONGS_NAME
    assert exportify.playlist_name("Late Night.csv") == "Late Night"


def test_a_missing_path_is_refused(tmp_path: Path) -> None:
    with pytest.raises(ExportError, match="does not exist"):
        exportify.collect(tmp_path / "nope.csv")


def test_a_directory_with_no_csvs_is_refused(tmp_path: Path) -> None:
    (tmp_path / "notes.txt").write_text("nothing here", encoding="utf-8")
    with pytest.raises(ExportError, match="no .csv"):
        exportify.collect(tmp_path)


def test_a_file_of_the_wrong_kind_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "playlist.json"
    path.write_text("{}", encoding="utf-8")
    with pytest.raises(ExportError, match="neither"):
        exportify.collect(path)


def test_a_zip_that_is_not_one_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "broken.zip"
    path.write_bytes(b"not a zip at all")
    with pytest.raises(ExportError, match="not a readable zip"):
        exportify.collect(path)


# --- the Genres column, for resolve --genres (#222) ---------------------------


@pytest.mark.parametrize(
    ("cell", "names"),
    [
        ("velvet drift,ashgaze", ("velvet drift", "ashgaze")),
        ("Velvet Drift, Ashgaze", ("velvet drift", "ashgaze")),
        ("velvet drift,,  ,ashgaze", ("velvet drift", "ashgaze")),
        ("", ()),
    ],
)
def test_a_genres_cell_splits_on_commas_trimmed_and_lowercased(
    cell: str, names: tuple[str, ...]
) -> None:
    assert exportify.split_genres(cell) == names


def write_current(directory: Path, name: str, *rows: list[str]) -> None:
    buffer = io.StringIO()
    csv.writer(buffer).writerows([CURRENT_HEADER, *rows])
    (directory / name).write_text(buffer.getvalue(), encoding="utf-8")


def test_the_genres_of_each_isrc_are_read_from_the_top_level_exports(tmp_path: Path) -> None:
    write_current(
        tmp_path,
        "late_night.csv",
        current_row(ISRC="zz-x0q-26-00001", Genres="velvet drift,ashgaze"),
        current_row(ISRC="ZZX0Q2600002", Genres=""),
        current_row(ISRC="not an isrc", Genres="moss pop"),
    )

    assert list(exportify.read_genres(tmp_path)) == [("ZZX0Q2600001", ("velvet drift", "ashgaze"))]


def test_a_file_that_is_not_an_export_is_skipped_with_a_warning(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    (tmp_path / "notes.csv").write_text("Title,Genres\nx,moss pop\n", encoding="utf-8")
    write_current(tmp_path, "late_night.csv", current_row(ISRC="ZZX0Q2600001", Genres="ashgaze"))

    assert list(exportify.read_genres(tmp_path)) == [("ZZX0Q2600001", ("ashgaze",))]
    assert "notes.csv" in caplog.text


def test_a_directory_that_is_not_there_reads_nothing(tmp_path: Path) -> None:
    assert list(exportify.read_genres(tmp_path / "exports")) == []


# --- exports at any depth and in zips, for resolve --genres (#223) -------------


def genre_row(isrc: str, genres: str) -> list[str]:
    """A current-format row holding only invented names."""
    return current_row(
        ISRC=isrc,
        Genres=genres,
        **{
            "Track Name": "Lantern Hour",
            "Album Name": "Paper Tides",
            "Artist Name(s)": "The Quiet Ferns",
            "Record Label": "Fernhouse",
        },
    )


def zip_of_exports(path: Path, **members: list[list[str]]) -> None:
    with zipfile.ZipFile(path, "w") as archive:
        for name, rows in members.items():
            buffer = io.StringIO()
            csv.writer(buffer).writerows([CURRENT_HEADER, *rows])
            archive.writestr(f"{name}.csv", buffer.getvalue())


def test_exports_at_any_depth_and_inside_zips_are_read(tmp_path: Path) -> None:
    write_current(tmp_path, "top.csv", genre_row("ZZX0Q2600001", "ashgaze"))
    deep = tmp_path / "2025" / "october"
    deep.mkdir(parents=True)
    write_current(deep, "deep.csv", genre_row("ZZX0Q2600002", "moss pop"))
    zip_of_exports(
        tmp_path / "2025" / "spotify_playlists.zip",
        first=[genre_row("ZZX0Q2600003", "velvet drift")],
        second=[genre_row("ZZX0Q2600004", "quillcore")],
    )

    assert sorted(exportify.read_genres(tmp_path)) == [
        ("ZZX0Q2600001", ("ashgaze",)),
        ("ZZX0Q2600002", ("moss pop",)),
        ("ZZX0Q2600003", ("velvet drift",)),
        ("ZZX0Q2600004", ("quillcore",)),
    ]


@pytest.mark.parametrize("name", ["single.csv", "single.zip"])
def test_a_path_naming_one_csv_or_zip_reads_it(tmp_path: Path, name: str) -> None:
    path = tmp_path / name
    if name.endswith(".zip"):
        zip_of_exports(path, inner=[genre_row("ZZX0Q2600001", "ashgaze")])
    else:
        write_current(tmp_path, name, genre_row("ZZX0Q2600001", "ashgaze"))

    assert list(exportify.read_genres(path)) == [("ZZX0Q2600001", ("ashgaze",))]


def test_a_row_of_the_wrong_width_skips_its_file_whole_with_a_warning(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    write_current(
        tmp_path,
        "broken.csv",
        genre_row("ZZX0Q2600001", "ashgaze"),
        genre_row("ZZX0Q2600002", "moss pop")[:-1],
    )
    write_current(tmp_path, "whole.csv", genre_row("ZZX0Q2600003", "quillcore"))

    assert list(exportify.read_genres(tmp_path)) == [("ZZX0Q2600003", ("quillcore",))]
    assert "broken.csv" in caplog.text
    assert "whole.csv" not in caplog.text


def test_a_broken_member_of_a_zip_is_skipped_and_its_siblings_read(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    zip_of_exports(
        tmp_path / "all.zip",
        broken=[genre_row("ZZX0Q2600001", "ashgaze")[:-1]],
        whole=[genre_row("ZZX0Q2600002", "moss pop")],
    )

    assert list(exportify.read_genres(tmp_path)) == [("ZZX0Q2600002", ("moss pop",))]
    assert "all.zip:broken.csv" in caplog.text


def test_a_zip_that_is_not_one_is_skipped_with_a_warning(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    (tmp_path / "damaged.zip").write_bytes(b"not a zip at all")
    write_current(tmp_path, "whole.csv", genre_row("ZZX0Q2600001", "ashgaze"))

    assert list(exportify.read_genres(tmp_path)) == [("ZZX0Q2600001", ("ashgaze",))]
    assert "damaged.zip" in caplog.text


def test_a_symlinked_directory_is_not_followed(tmp_path: Path) -> None:
    write_current(tmp_path, "top.csv", genre_row("ZZX0Q2600001", "ashgaze"))
    (tmp_path / "loop").symlink_to(tmp_path, target_is_directory=True)

    assert list(exportify.read_genres(tmp_path)) == [("ZZX0Q2600001", ("ashgaze",))]
