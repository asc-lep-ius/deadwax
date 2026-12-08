"""The recording MBID, written where every MBID reader looks for it (#25).

Real audio in every container, because the failure this guards against is a
tag that lands somewhere a reader never looks -- a TXXX frame where Navidrome
reads a UFID -- and a byte string cannot tell those apart.
"""

# mutagen ships incomplete annotations; see the same relaxation in tagging.py.
# pyright: reportUnknownMemberType=false, reportUnknownVariableType=false
# pyright: reportUnknownArgumentType=false
from __future__ import annotations

import shutil
from pathlib import Path

import mutagen
import pytest
from conftest import SILENT_OPUS, audio_packets

from deadwax.library import tagging

AUDIO_FIXTURES = SILENT_OPUS.parent

ISRC = "USMC15746289"
MBID = "4c1d6a6e-7f1d-4a0e-9a3d-1f8b2c5d9e11"

#: Navidrome derives its track and album IDs from these. Writing either would
#: cost every play count and star the library has.
NEVER_WRITTEN = ("musicbrainz_albumid", "musicbrainz_releasetrackid")


def given(tmp_path: Path, fixture: str) -> Path:
    return Path(shutil.copy(AUDIO_FIXTURES / fixture, tmp_path / fixture))


def keys(path: Path) -> set[str]:
    audio = mutagen.File(path)
    assert audio is not None
    return {str(key) for key in audio.keys()}  # noqa: SIM118 -- a FileType is not a dict


@pytest.mark.parametrize(
    ("fixture", "standard_key"),
    [
        ("silence.opus", "musicbrainz_trackid"),
        ("silence.mp3", f"UFID:{tagging.MBID_ID3_OWNER}"),
        ("silence.m4a", "----:com.apple.iTunes:MusicBrainz Track Id"),
    ],
)
def test_the_mbid_lands_in_each_containers_standard_place(
    tmp_path: Path, fixture: str, standard_key: str
) -> None:
    path = given(tmp_path, fixture)

    tagging.write_fields(path, {tagging.MBID_FIELD: MBID})

    assert standard_key in keys(path)
    assert tagging.read_field(path, tagging.MBID_FIELD) == MBID
    # What Picard's mapping reads back, through mutagen's easy interface: the
    # same reading Navidrome's tag aliases make.
    recording = tagging.read_recording(path)
    assert recording is not None
    assert recording.musicbrainz_recording_id == MBID


def test_id3_takes_the_mbid_as_a_ufid_and_not_a_txxx(tmp_path: Path) -> None:
    """The generic fallback would write TXXX:musicbrainz_trackid, which nothing reads."""
    path = given(tmp_path, "silence.mp3")

    tagging.write_fields(path, {tagging.MBID_FIELD: MBID})

    assert not any(key.startswith("TXXX") for key in keys(path))


def test_identity_adds_exactly_the_fields_it_names(tmp_path: Path) -> None:
    """The set written, asserted whole, so an album MBID cannot slip in beside it."""
    path = given(tmp_path, "silence.opus")
    before = keys(path)

    tagging.write_identity(path, ISRC, source="spotify", recording=MBID)

    assert keys(path) - before == {
        tagging.KEY_FIELD,
        tagging.SOURCE_FIELD,
        tagging.VORBIS_FIELD,
        tagging.MBID_FIELD,
    }
    assert not set(NEVER_WRITTEN) & keys(path)


def test_identity_without_an_mbid_writes_no_musicbrainz_tag(tmp_path: Path) -> None:
    path = given(tmp_path, "silence.opus")

    tagging.write_identity(path, ISRC, source="spotify")

    assert not any(key.startswith("musicbrainz") for key in keys(path))


def test_the_audio_is_byte_identical_after_the_mbid_is_written(tmp_path: Path) -> None:
    path = given(tmp_path, "silence.opus")
    before = audio_packets(path)
    assert before, "the fixture must carry audio for this to prove anything"

    tagging.write_identity(path, ISRC, source="spotify", recording=MBID)

    assert audio_packets(path) == before


def test_writing_the_same_mbid_twice_leaves_one_value(tmp_path: Path) -> None:
    path = given(tmp_path, "silence.opus")

    tagging.write_fields(path, {tagging.MBID_FIELD: MBID})
    tagging.write_fields(path, {tagging.MBID_FIELD: MBID})

    audio = mutagen.File(path)
    assert audio is not None
    assert audio[tagging.MBID_FIELD] == [MBID]
