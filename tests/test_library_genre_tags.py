"""The genre tag, multi-valued, in every container the library holds (#26).

:func:`~deadwax.library.tagging.write_fields` writes one value per field, so
the genre write is new code on every container and is tested on each: the
values read back as a list, under the container's standard name, and the cover
art and the audio come through the save unchanged.
"""

# mutagen ships incomplete annotations; see the same relaxation in tagging.py.
# pyright: reportUnknownMemberType=false, reportUnknownVariableType=false
# pyright: reportUnknownArgumentType=false
from __future__ import annotations

import shutil
from pathlib import Path
from typing import TYPE_CHECKING

import mutagen
import pytest
from conftest import SILENT_OPUS, a_jpeg, audio_packets
from mutagen.id3 import APIC, ID3
from mutagen.mp3 import MP3
from mutagen.mp4 import MP4, MP4Cover
from mutagen.oggopus import OggOpus

from deadwax.command import EXIT_FAILURE, EXIT_OK
from deadwax.library import tagging
from deadwax.resolve import families
from deadwax.resolve.cache import Cache
from deadwax.resolve.families import Tree

if TYPE_CHECKING:
    from conftest import LibraryRun

AUDIO_FIXTURES = SILENT_OPUS.parent
CONTAINERS = ("silence.opus", "silence.mp3", "silence.m4a")
GENRES = ("tidal hum", "emberlit", "dovetone")
COVER = a_jpeg()


def given(tmp_path: Path, fixture: str) -> Path:
    return Path(shutil.copy(AUDIO_FIXTURES / fixture, tmp_path / fixture))


def given_cover(path: Path) -> None:
    """Front-cover art, embedded the way each container keeps it."""
    if path.suffix == ".opus":
        tagging.write_artwork(path, COVER, mime="image/jpeg", source="spotify")
        return
    if path.suffix == ".mp3":
        audio = MP3(path)
        audio.add_tags()
        assert audio.tags is not None
        audio.tags.add(APIC(encoding=3, mime="image/jpeg", type=3, desc="", data=COVER))
        audio.save()
        return
    audio = MP4(path)
    audio["covr"] = [MP4Cover(COVER, imageformat=MP4Cover.FORMAT_JPEG)]
    audio.save()


def cover(path: Path) -> bytes | None:
    audio = mutagen.File(path)
    assert audio is not None
    if isinstance(audio, MP3):
        pictures = audio.tags.getall("APIC") if audio.tags is not None else []
        return pictures[0].data if pictures else None
    if isinstance(audio, MP4):
        art = audio.get("covr")
        return bytes(art[0]) if art else None
    return audio[tagging.PICTURE_FIELD][0].encode() if tagging.has_artwork(path) else None


def sound(path: Path) -> bytes | list[bytes]:
    """The audio alone, whatever the tags around it did when they grew."""
    if path.suffix == ".opus":
        return audio_packets(path)
    data = path.read_bytes()
    if path.suffix == ".mp3":
        if data[:3] != b"ID3":
            return data
        size = 0
        for byte in data[6:10]:
            size = (size << 7) | byte
        return data[10 + size :]
    return _mdat(data)


def _mdat(data: bytes) -> bytes:
    """An MP4's media data box: the audio, wherever the save moved it to."""
    offset = 0
    while offset < len(data):
        size = int.from_bytes(data[offset : offset + 4], "big")
        if data[offset + 4 : offset + 8] == b"mdat":
            return data[offset + 8 : offset + size]
        offset += size
    raise AssertionError("no mdat box")


@pytest.mark.parametrize(
    ("fixture", "standard_key"),
    [("silence.opus", "genre"), ("silence.mp3", "TCON"), ("silence.m4a", "\xa9gen")],
)
def test_each_genre_is_its_own_value_under_the_standard_name(
    tmp_path: Path, fixture: str, standard_key: str
) -> None:
    path = given(tmp_path, fixture)

    tagging.write_genres(path, GENRES)

    audio = mutagen.File(path)
    assert audio is not None
    assert standard_key in audio
    assert tagging.read_genres(path) == GENRES
    # mutagen's easy interface reads every container under one name, which is
    # the reading Navidrome's tag mapping makes.
    easy = mutagen.File(path, easy=True)
    assert easy is not None
    assert list(easy["genre"]) == list(GENRES)


def test_vorbis_carries_one_genre_comment_per_value(tmp_path: Path) -> None:
    path = given(tmp_path, "silence.opus")

    tagging.write_genres(path, GENRES)

    pairs: list[tuple[str, str]] = list(OggOpus(path).tags or [])
    comments = [value for key, value in pairs if key.lower() == tagging.GENRE_FIELD]
    assert comments == list(GENRES)


def test_id3_keeps_the_genres_as_separate_values_rather_than_one_joined_string(
    tmp_path: Path,
) -> None:
    """ID3v2.4 separates the values; v2.3 would join them with a slash."""
    path = given(tmp_path, "silence.mp3")

    tagging.write_genres(path, GENRES)

    tags = ID3(path)
    assert tags.version == (2, 4, 0)
    assert tags["TCON"].text == list(GENRES)


@pytest.mark.parametrize("fixture", CONTAINERS)
def test_the_cover_art_survives_the_genre_write(tmp_path: Path, fixture: str) -> None:
    path = given(tmp_path, fixture)
    given_cover(path)
    before = cover(path)
    assert before

    tagging.write_genres(path, GENRES)

    assert cover(path) == before


@pytest.mark.parametrize("fixture", CONTAINERS)
def test_the_audio_is_untouched_by_the_genre_write(tmp_path: Path, fixture: str) -> None:
    path = given(tmp_path, fixture)
    before = sound(path)
    assert before, "the fixture must carry audio for this to prove anything"

    tagging.write_genres(path, GENRES)

    assert sound(path) == before


@pytest.mark.parametrize("fixture", CONTAINERS)
def test_writing_genres_again_replaces_them(tmp_path: Path, fixture: str) -> None:
    path = given(tmp_path, fixture)
    tagging.write_genres(path, GENRES)

    tagging.write_genres(path, ("dunewave",))

    assert tagging.read_genres(path) == ("dunewave",)


@pytest.mark.parametrize("fixture", CONTAINERS)
def test_the_audit_sees_a_genre_on_every_container(tmp_path: Path, fixture: str) -> None:
    path = given(tmp_path, fixture)
    assert tagging.read_field(path, tagging.GENRE_FIELD) is None

    tagging.write_genres(path, GENRES)

    assert tagging.read_field(path, tagging.GENRE_FIELD) == "tidal hum"


def test_an_m4a_carrying_only_the_numeric_genre_atom_already_has_a_genre(
    tmp_path: Path,
) -> None:
    """iTunes' older ``gnre`` atom holds an ID3v1 genre number; mutagen reads it as
    ``©gen``, so the backfill counts the file as tagged rather than adding one."""
    path = given(tmp_path, "silence.m4a")
    audio = MP4(path)
    audio[tagging.GENRE_MP4_ATOM] = ["ab"]
    audio.save()
    data = path.read_bytes()
    at = data.index(b"\xa9gen")
    box = data[at + 4 : at + 12]  # the data box's size and name, kept as they are
    text = b"\xa9gen" + box + b"\x00\x00\x00\x01\x00\x00\x00\x00ab"
    numeric = b"gnre" + box + b"\x00\x00\x00\x00\x00\x00\x00\x00\x00\x12"
    assert data[at : at + len(text)] == text
    path.write_bytes(data[:at] + numeric + data[at + len(numeric) :])
    assert b"\xa9gen" not in path.read_bytes()

    assert tagging.read_field(path, tagging.GENRE_FIELD) == "Rock"


def test_an_unreadable_file_carries_no_genre(tmp_path: Path) -> None:
    path = tmp_path / "broken.opus"
    path.write_bytes(b"not audio")

    assert tagging.read_genres(path) == ()
    with pytest.raises(tagging.TaggingError):
        tagging.write_genres(path, GENRES)


# --- The record of what deadwax wrote (#226) ---------------------------------


@pytest.mark.parametrize("fixture", CONTAINERS)
def test_every_genre_write_records_the_same_values_in_the_same_save(
    tmp_path: Path, fixture: str
) -> None:
    path = given(tmp_path, fixture)

    tagging.write_genres(path, GENRES)

    assert tagging.read_genres_written(path) == GENRES
    assert tagging.read_genres(path) == GENRES


@pytest.mark.parametrize(
    ("fixture", "record_key"),
    [
        ("silence.opus", "deadwax_genres"),
        ("silence.mp3", "TXXX:deadwax_genres"),
        ("silence.m4a", "----:com.apple.iTunes:deadwax_genres"),
    ],
)
def test_the_record_is_multi_valued_as_the_genre_tag_is(
    tmp_path: Path, fixture: str, record_key: str
) -> None:
    path = given(tmp_path, fixture)

    tagging.write_genres(path, GENRES)

    audio = mutagen.File(path)
    assert audio is not None
    values = audio[record_key]
    if fixture.endswith(".mp3"):
        values = values.text
    assert len(values) == len(GENRES)


@pytest.mark.parametrize("fixture", CONTAINERS)
def test_a_file_deadwax_never_wrote_a_genre_to_has_no_record(tmp_path: Path, fixture: str) -> None:
    path = given(tmp_path, fixture)

    assert tagging.read_genres_written(path) == ()


@pytest.mark.parametrize("fixture", CONTAINERS)
def test_a_genre_tag_is_blank_only_when_every_value_is(tmp_path: Path, fixture: str) -> None:
    path = given(tmp_path, fixture)
    tagging.write_genres(path, ("", " "))
    assert tagging.read_field(path, tagging.GENRE_FIELD) is None

    tagging.write_genres(path, ("", "shoegaze"))

    assert tagging.read_field(path, tagging.GENRE_FIELD) == "shoegaze"


# --- #238: the family first in the genre tag of a file deadwax tags ----------

ISRC = "ZZX0Q2380001"


def given_untagged(run: LibraryRun) -> Path:
    """A file acquire wrote: identity, fingerprint and gain, no genre."""
    path = run.given_file(f"Quiet Engines/Lanterns/Lanterns [{ISRC}].opus")
    tagging.write_identity(path, ISRC, source="youtube")
    tagging.write_fields(
        path,
        {
            tagging.FINGERPRINT_FIELD: "AQADalready",
            tagging.GAIN_FIELD: "+23.10 dB",
            tagging.PEAK_FIELD: "0.012882",
        },
    )
    return path


def given_chosen(run: LibraryRun, *names: str) -> None:
    """The song's chosen genres, as the kept export gives them."""
    with Cache.open(run.cache) as cache:
        cache.put_export_genres({ISRC: names})


def given_corrections(monkeypatch: pytest.MonkeyPatch, home: Path, *rows: str) -> None:
    home.mkdir(exist_ok=True)
    (home / "genres.csv").write_text("\n".join(("genre,parent", *rows)) + "\n")
    monkeypatch.setenv("DEADWAX_HOME", str(home))


def test_an_untagged_file_gains_the_family_and_then_the_names(
    library_run: LibraryRun, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    given_corrections(monkeypatch, tmp_path / "home", "tidal hum,electronic", "emberlit,electronic")
    path = given_untagged(library_run)
    given_chosen(library_run, "tidal hum", "emberlit")

    assert library_run("--write") == EXIT_OK

    assert tagging.read_genres(path) == ("electronic", "tidal hum", "emberlit")
    assert tagging.read_genres_written(path) == ("electronic", "tidal hum", "emberlit")


def test_a_name_that_is_the_family_is_written_once_in_the_familys_spelling(
    library_run: LibraryRun, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    given_corrections(monkeypatch, tmp_path / "home", "ironglass,metal")
    path = given_untagged(library_run)
    given_chosen(library_run, "Heavy Metal", "ironglass")

    assert library_run("--write") == EXIT_OK

    assert tagging.read_genres(path) == ("metal", "ironglass")
    assert tagging.read_genres_written(path) == ("metal", "ironglass")


def test_a_song_with_names_and_no_family_is_tagged_with_the_names_alone(
    library_run: LibraryRun, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    given_corrections(monkeypatch, tmp_path / "home")
    path = given_untagged(library_run)
    given_chosen(library_run, "dovetone")

    assert library_run("--write") == EXIT_OK

    assert tagging.read_genres(path) == ("dovetone",)
    assert tagging.read_genres_written(path) == ("dovetone",)


def test_a_file_already_carrying_a_genre_is_left_as_it_is(
    library_run: LibraryRun, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Without --refresh-genres a tag deadwax wrote is left (#239)."""
    given_corrections(monkeypatch, tmp_path / "home", "tidal hum,electronic")
    path = given_untagged(library_run)
    tagging.write_genres(path, ("tidal hum",))
    given_chosen(library_run, "tidal hum")
    before = path.read_bytes()

    assert library_run("--write") == EXIT_OK

    assert path.read_bytes() == before


def test_a_refused_genres_csv_stops_the_library_run_before_any_file(
    library_run: LibraryRun,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    given_corrections(monkeypatch, tmp_path / "home", "tidal hum,electronic,extra")
    path = given_untagged(library_run)
    given_chosen(library_run, "tidal hum")
    before = path.read_bytes()

    assert library_run("--write") == EXIT_FAILURE

    assert path.read_bytes() == before
    assert "genres.csv line 2" in caplog.text


@pytest.mark.parametrize(
    ("names", "expected"),
    [
        (("tidal hum", "emberlit"), ("electronic", "tidal hum", "emberlit")),
        (("Electronic Music", "tidal hum"), ("electronic", "tidal hum")),
        (("dovetone", "tidal hum"), ("electronic", "dovetone", "tidal hum")),
        (("dovetone",), ("dovetone",)),
        (
            ("tidal hum", "emberlit", "brindle", "pebblewave"),
            ("electronic", "tidal hum", "emberlit", "brindle"),
        ),
        ((), ()),
    ],
)
def test_the_tag_values_are_the_family_then_the_names_at_most_four(
    names: tuple[str, ...], expected: tuple[str, ...]
) -> None:
    tree = Tree.from_edges([("tidal hum", "electronic"), ("emberlit", "tidal hum")])

    assert families.tag_values(names, tree) == expected
