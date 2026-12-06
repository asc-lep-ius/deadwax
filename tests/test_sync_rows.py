"""A row for a song added in the app: copied where one exists, built from tags if not."""

from __future__ import annotations

from pathlib import Path

from conftest import SILENT_OPUS
from fake_navidrome import BLUE_IN_GREEN_KEY, BOSSA_KEY, SO_WHAT_KEY

from deadwax.library import identity, tagging
from deadwax.snapshot.manifest import Manifest, Track
from deadwax.sync.rows import Library, Unbuildable, template_for
from deadwax.sync.subsonic import Song


def song(*, title: str, artists: tuple[str, ...], seconds: int, isrcs: tuple[str, ...]) -> Song:
    return Song(
        id="song",
        title=title,
        artists=artists,
        album="Kind of Blue",
        album_artist="Miles Davis",
        duration_seconds=seconds,
        isrcs=isrcs,
        musicbrainz_id=None,
        path=None,
    )


BLUE_IN_GREEN = song(
    title="Blue in Green",
    artists=("Miles Davis", "Bill Evans"),
    seconds=337,
    isrcs=(BLUE_IN_GREEN_KEY,),
)


def given_manifest(*tracks: Track) -> Manifest:
    return Manifest(name="jazz", spotify_id=None, owner=None, snapshot_id=None, tracks=tracks)


def test_a_row_another_manifest_holds_is_copied_whole() -> None:
    held = Track(
        position=7,
        isrc=SO_WHAT_KEY,
        spotify_id="4vLYewWIvqHfKtJDk8c8tq",
        title="So What",
        artists=("Miles Davis",),
        album="Kind of Blue",
        album_artist="Miles Davis",
        duration_ms=562_000,
        added_at="2021-01-01T00:00:00Z",
        musicbrainz_recording_id="8a6e1b6c-8f0a-4c4f-9d3e-0e6b8a2f1c11",
        explicit=False,
    )
    nowhere = Library(Path("/nonexistent"))  # never walked: a copy needs no file

    made = template_for(
        SO_WHAT_KEY, BLUE_IN_GREEN, manifests=[given_manifest(held)], library=nowhere
    )

    assert made == held


def test_a_row_is_built_from_the_files_tags_through_the_library_index(tmp_path: Path) -> None:
    audio = tmp_path / "Miles Davis" / "Kind of Blue" / f"Blue in Green [{BLUE_IN_GREEN_KEY}].opus"
    audio.parent.mkdir(parents=True)
    audio.write_bytes(SILENT_OPUS.read_bytes())
    tagging.write_fields(audio, {"title": "Blue in Green", "album": "Kind of Blue"})
    tagging.write_fields(audio, {"albumartist": "Miles Davis"})

    made = template_for(BLUE_IN_GREEN_KEY, BLUE_IN_GREEN, manifests=[], library=Library(tmp_path))

    assert isinstance(made, Track)
    assert made.isrc == BLUE_IN_GREEN_KEY
    assert made.title == "Blue in Green"
    assert made.album_artist == "Miles Davis"
    assert made.spotify_id is None
    assert made.duration_ms is not None  # read from the audio, to the millisecond


def test_without_a_local_file_the_row_is_built_from_navidromes_reading(tmp_path: Path) -> None:
    made = template_for(BLUE_IN_GREEN_KEY, BLUE_IN_GREEN, manifests=[], library=Library(tmp_path))

    assert isinstance(made, Track)
    assert identity.key_for(made) == BLUE_IN_GREEN_KEY
    assert made.artists == ("Miles Davis", "Bill Evans")
    assert made.duration_ms == 337_000


def test_a_derived_key_the_tags_do_not_reproduce_is_refused(tmp_path: Path) -> None:
    """Written, it would name a recording the library does not hold."""
    bossa = song(title="bossa uh (Official Video)", artists=("potsu",), seconds=132, isrcs=())

    made = template_for(BOSSA_KEY, bossa, manifests=[], library=Library(tmp_path))

    assert isinstance(made, Unbuildable)
    assert "Add the row to the manifest by hand" in made.reason


def test_a_derived_key_the_tags_do_reproduce_is_built(tmp_path: Path) -> None:
    bossa = song(title="bossa uh", artists=("potsu",), seconds=132, isrcs=())

    made = template_for(BOSSA_KEY, bossa, manifests=[], library=Library(tmp_path))

    assert isinstance(made, Track)
    assert made.isrc is None
    assert identity.key_for(made) == BOSSA_KEY
