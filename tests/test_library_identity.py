"""Two tiers of identity in one namespace.

The property that matters is that a key is derived from *the recording*, never
from where it came from: a YouTube video id changes when a video is reuploaded,
and a key that changed with it would defeat the manifest entirely.
"""

from __future__ import annotations

import pytest

from deadwax.library import identity
from deadwax.snapshot.manifest import Track

SMOKESTACK = "USMC15746289"


def track(
    title: str | None = "Smokestack Lightning",
    artists: tuple[str, ...] = ("Howlin' Wolf",),
    duration_ms: int | None = 187_000,
    isrc: str | None = None,
) -> Track:
    return Track(0, isrc, None, title, artists, None, None, duration_ms, None)


def test_an_isrc_is_the_identity_when_there_is_one() -> None:
    assert identity.key_for(track(isrc=SMOKESTACK)) == SMOKESTACK


def test_a_malformed_isrc_does_not_masquerade_as_one() -> None:
    """It falls through to a derived key rather than becoming a bad tier-1 id."""
    key = identity.key_for(track(isrc="not-an-isrc"))

    assert key is not None
    assert identity.is_local(key)


def test_a_track_without_an_isrc_still_gets_a_key() -> None:
    key = identity.key_for(track())

    assert key is not None
    assert identity.is_local(key)


def test_a_local_key_cannot_be_mistaken_for_an_isrc() -> None:
    """ISRC is exactly twelve characters in a fixed shape; this is sixteen."""
    key = identity.key_for(track())
    assert key is not None

    from deadwax.snapshot.manifest import normalise_isrc

    assert normalise_isrc(key) is None
    assert len(key) == len(identity.LOCAL_PREFIX) + identity.LOCAL_DIGEST_LENGTH


def test_the_same_recording_yields_the_same_key_however_it_is_written() -> None:
    """Case, accents and punctuation differ between sources and change nothing."""
    spotify = identity.key_for(track("Smokestack Lightning", ("Howlin' Wolf",), 187_000))
    shouted = identity.key_for(track("SMOKESTACK  LIGHTNING!", ("howlin wolf",), 187_000))

    assert spotify == shouted


def test_a_few_hundred_milliseconds_do_not_mint_a_new_identity() -> None:
    """Two sources for one recording routinely differ by a trimmed silence."""
    a = identity.key_for(track(duration_ms=187_000))
    b = identity.key_for(track(duration_ms=187_400))

    assert a == b


def test_a_different_recording_is_a_different_key() -> None:
    original = identity.key_for(track("Smokestack Lightning"))
    remix = identity.key_for(track("Smokestack Lightning (Remix)"))

    assert original != remix


def test_artist_order_does_not_change_the_identity() -> None:
    a = identity.key_for(track(artists=("Grover Washington, Jr.", "Bill Withers")))
    b = identity.key_for(track(artists=("Bill Withers", "Grover Washington, Jr.")))

    assert a == b


def test_a_row_with_nothing_to_derive_from_has_no_key() -> None:
    """Not a crash and not a fabrication: a row that needs a human first."""
    assert identity.key_for(track(title=None, artists=(), duration_ms=None)) is None


def test_a_duration_alone_is_not_an_identity() -> None:
    assert identity.key_for(track(title=None, artists=(), duration_ms=187_000)) is None


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("USMC15746289", "USMC15746289"),
        ("us-mc1-57-46289", "USMC15746289"),
        ("DW0123456789ABCD", "DW0123456789ABCD"),
        ("dw0123456789abcd", "DW0123456789ABCD"),
        ("DWNOTHEX00000000", None),
        ("", None),
    ],
)
def test_normalise_accepts_both_tiers_and_refuses_anything_else(
    value: str, expected: str | None
) -> None:
    assert identity.normalise(value) == expected
