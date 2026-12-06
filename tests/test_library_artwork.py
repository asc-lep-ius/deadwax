"""Embedding cover art without spending any of the audio to do it.

The whole reason this goes through mutagen rather than ffmpeg is #12: ffmpeg
cannot add artwork to an ``.opus`` without rewriting every byte of it. These
tests pin the properties that claim rests on — the audio survives, the tags
already on the file survive, and what the picture actually is gets recorded.
"""

# mutagen ships incomplete annotations, so strict mode cannot see through it.
# The same relaxation deadwax.library.tagging carries, for the same boundary:
# these tests read the file back through mutagen directly, which is the point
# of them -- asserting through deadwax's own readers would prove only that it
# agrees with itself.
# pyright: reportUnknownMemberType=false, reportUnknownVariableType=false
# pyright: reportUnknownArgumentType=false
from __future__ import annotations

from typing import TYPE_CHECKING

import mutagen
import pytest
from conftest import SILENT_OPUS, a_jpeg

from deadwax.library import tagging

if TYPE_CHECKING:
    from pathlib import Path

ISRC = "USMC15746289"
LOCAL_KEY = "DW4A8D62A2D69F60"


def given_audio(tmp_path: Path, name: str = "track.opus") -> Path:
    path = tmp_path / name
    path.write_bytes(SILENT_OPUS.read_bytes())
    return path


def audio_packets(path: Path) -> list[bytes]:
    """The encoded Opus packets, with the two header packets dropped.

    The actual audio, rather than a proxy for it. Writing a tag rewrites the
    comment header and renumbers every page after it, so the file's bytes are
    expected to change; these packets are what must not.
    """
    from mutagen.ogg import OggPage

    pages = []
    with path.open("rb") as handle:
        while True:
            try:
                pages.append(OggPage(handle))
            except EOFError:
                break
    # Packet 0 is OpusHead, packet 1 is OpusTags. Everything after is audio.
    return OggPage.to_packets(pages)[2:]


# --- what gets written ------------------------------------------------------


def test_a_picture_is_readable_once_it_is_written(tmp_path: Path) -> None:
    path = given_audio(tmp_path)
    assert not tagging.has_artwork(path)

    tagging.write_artwork(path, a_jpeg(), mime="image/jpeg", source=tagging.ARTWORK_FROM_VIDEO)

    assert tagging.has_artwork(path)


def test_the_picture_says_what_it_is_in_the_same_save(tmp_path: Path) -> None:
    """A file carrying art of unrecorded origin is the thing this avoids: a
    video thumbnail and a release cover are not the same claim."""
    path = given_audio(tmp_path)

    tagging.write_artwork(path, a_jpeg(), mime="image/jpeg", source=tagging.ARTWORK_FROM_VIDEO)

    assert tagging.read_field(path, tagging.ARTWORK_SOURCE_FIELD) == "youtube-thumbnail"


def test_the_picture_is_filed_as_the_front_cover(tmp_path: Path) -> None:
    """Type 3. Any other and players look straight past it."""
    import base64

    from mutagen.flac import Picture

    path = given_audio(tmp_path)
    tagging.write_artwork(path, a_jpeg(), mime="image/jpeg", source="youtube-thumbnail")

    audio = mutagen.File(path)
    assert audio is not None
    encoded = audio[tagging.PICTURE_FIELD][0]
    picture = Picture(base64.b64decode(encoded))
    assert picture.type == tagging.FRONT_COVER
    assert picture.mime == "image/jpeg"
    assert picture.data == a_jpeg()


# --- what must survive it ---------------------------------------------------


def test_embedding_art_does_not_re_encode_the_audio(tmp_path: Path) -> None:
    """The invariant the whole approach exists to keep."""
    path = given_audio(tmp_path)
    before = audio_packets(path)
    assert before, "the fixture has no audio to protect"

    tagging.write_artwork(path, a_jpeg(60_000), mime="image/jpeg", source="youtube-thumbnail")

    assert audio_packets(path) == before
    # And the picture really did land, so the comparison above means something.
    assert tagging.has_artwork(path)


def test_embedding_art_leaves_the_identity_alone(tmp_path: Path) -> None:
    """Artwork arrives after the key is written, and must not take it with it."""
    path = given_audio(tmp_path)
    tagging.write_identity(path, LOCAL_KEY, source="youtube")
    tagging.write_fields(path, {"title": "Ani Kuni", "artist": "POLO & PAN"})

    tagging.write_artwork(path, a_jpeg(), mime="image/jpeg", source="youtube-thumbnail")

    found = tagging.read_fields(path, (tagging.KEY_FIELD, tagging.SOURCE_FIELD, "title", "artist"))
    assert found == {
        tagging.KEY_FIELD: LOCAL_KEY,
        tagging.SOURCE_FIELD: "youtube",
        "title": "Ani Kuni",
        "artist": "POLO & PAN",
    }


def test_writing_art_twice_replaces_rather_than_accumulates(tmp_path: Path) -> None:
    """A re-run must not leave a file carrying two front covers."""
    path = given_audio(tmp_path)
    tagging.write_artwork(path, a_jpeg(3000), mime="image/jpeg", source="youtube-thumbnail")
    tagging.write_artwork(path, a_jpeg(5000), mime="image/jpeg", source="youtube-thumbnail")

    audio = mutagen.File(path)
    assert audio is not None
    assert len(audio[tagging.PICTURE_FIELD]) == 1


# --- what is refused --------------------------------------------------------


def test_a_file_that_is_not_audio_is_refused_rather_than_guessed_at(tmp_path: Path) -> None:
    path = tmp_path / "cover.jpg"
    path.write_bytes(a_jpeg())

    with pytest.raises(tagging.TaggingError):
        tagging.write_artwork(path, a_jpeg(), mime="image/jpeg", source="youtube-thumbnail")


def test_an_unreadable_file_has_no_artwork_rather_than_raising(tmp_path: Path) -> None:
    """A backfill that cannot open a file has nothing to add to it either."""
    path = tmp_path / "not-audio.opus"
    path.write_text("this is not an opus file")

    assert tagging.has_artwork(path) is False
