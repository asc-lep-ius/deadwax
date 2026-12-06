"""The row a request adds, what counts as already there, and how a match is labelled."""

from __future__ import annotations

from dataclasses import replace

import pytest
from conftest import (
    TEARDROP_1998_ISRC,
    TEARDROP_1998_LENGTH_MS,
    TEARDROP_1998_MBID,
    TEST_CONTACT,
    FakeClock,
    RecordedMusicBrainz,
)

from deadwax.library import identity
from deadwax.request.playlists import holding, isrcs_of, row_for
from deadwax.request.search import Match, Source
from deadwax.resolve.musicbrainz import MusicBrainzClient, RateLimiter, Recording
from deadwax.snapshot.manifest import Track

ADDED_AT = "2026-10-07T12:00:00Z"


@pytest.fixture
def teardrop(musicbrainz_api: RecordedMusicBrainz, mb_clock: FakeClock) -> Recording:
    """The 1998 recording on Mezzanine, as the recorded lookup describes it."""
    limiter = RateLimiter(sleep=mb_clock.sleep, clock=mb_clock)
    found = MusicBrainzClient(TEST_CONTACT, musicbrainz_api, limiter=limiter).recording(
        TEARDROP_1998_MBID
    )
    assert found is not None
    return found


def test_a_row_is_built_from_the_recording_musicbrainz_looked_up(teardrop: Recording) -> None:
    built = row_for(teardrop, position=4, added_at=ADDED_AT)

    assert built == Track(
        position=4,
        isrc=TEARDROP_1998_ISRC,
        spotify_id=None,
        title="Teardrop",
        artists=("Massive Attack",),
        album=None,
        album_artist=None,
        duration_ms=TEARDROP_1998_LENGTH_MS,
        added_at=ADDED_AT,
        musicbrainz_recording_id=TEARDROP_1998_MBID,
        requested=True,
    )


def test_the_isrc_is_the_first_in_sorted_order_whatever_the_order_given(
    teardrop: Recording,
) -> None:
    """The identity a request mints must not depend on how the server listed them."""
    shuffled = replace(teardrop, isrcs=("GBUM71805233", "gb-aaa-98-00322", "GBAAA0600010"))

    assert row_for(shuffled, position=0, added_at=ADDED_AT).isrc == "GBAAA0600010"


def test_a_recording_with_no_well_formed_isrc_is_known_by_its_derived_key(
    teardrop: Recording,
) -> None:
    bare = replace(teardrop, isrcs=("not an isrc",))

    built = row_for(bare, position=0, added_at=ADDED_AT)

    assert built.isrc is None
    assert identity.key_for(built) == identity.local_key(
        "Teardrop", ("Massive Attack",), TEARDROP_1998_LENGTH_MS
    )
    assert built.musicbrainz_recording_id == TEARDROP_1998_MBID


def test_a_row_with_the_same_identity_is_already_there(teardrop: Recording) -> None:
    built = row_for(teardrop, position=1, added_at=ADDED_AT)
    standing = replace(built, position=0, musicbrainz_recording_id=None, spotify_id="sp1")

    assert holding([standing], built, ()) == standing


def test_a_row_with_the_same_mbid_in_another_case_is_already_there(teardrop: Recording) -> None:
    built = row_for(teardrop, position=1, added_at=ADDED_AT)
    standing = replace(
        built, isrc="GBAAA9800399", musicbrainz_recording_id=TEARDROP_1998_MBID.upper()
    )

    assert holding([standing], built, ()) == standing


def test_a_row_under_any_of_the_recordings_isrcs_is_already_there(teardrop: Recording) -> None:
    built = row_for(teardrop, position=1, added_at=ADDED_AT)
    standing = replace(built, isrc="gb-aaa-98-00322", musicbrainz_recording_id=None)

    assert holding([standing], built, isrcs_of(teardrop)) == standing


def test_another_recording_is_not_already_there(teardrop: Recording) -> None:
    built = row_for(teardrop, position=1, added_at=ADDED_AT)
    other = replace(built, isrc="GBAAA9800321", musicbrainz_recording_id=None, title="Angel")

    assert holding([other], built, isrcs_of(teardrop)) is None


def test_a_match_with_no_length_or_release_is_still_labelled() -> None:
    bare = Match(TEARDROP_1998_MBID, "Teardrop", (), None, None, None, Source.DEEZER)

    assert bare.label == "Teardrop — unknown artist"
