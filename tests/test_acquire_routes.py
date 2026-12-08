"""Which way a manifest row is fetched, decided from the row alone (#30)."""

from __future__ import annotations

import pytest

from deadwax.acquire import routes
from deadwax.library import tagging
from deadwax.snapshot.manifest import SOURCE_SPOTIFY, SOURCE_YOUTUBE, Track

KEY = "USMC15746289"
SPOTIFY_ID = "0eGsygTp906u18L0Oimnem"
VIDEO_ID = "StudioSmoke"


def row(
    *,
    spotify_id: str | None = None,
    youtube_id: str | None = None,
    title: str | None = "Smokestack Lightning",
    artists: tuple[str, ...] = ("Howlin' Wolf",),
    duration_ms: int | None = 191_000,
) -> Track:
    return Track(
        position=0,
        isrc=KEY,
        spotify_id=spotify_id,
        title=title,
        artists=artists,
        album=None,
        album_artist=None,
        duration_ms=duration_ms,
        added_at=None,
        youtube_id=youtube_id,
    )


def chosen(track: Track, *, pinned: bool = False) -> routes.Ready:
    ready = routes.ready(track, KEY, pinned=pinned)
    assert isinstance(ready, routes.Ready), ready
    return ready


# --- source selection --------------------------------------------------------


def test_a_spotify_id_goes_to_spotdl_even_beside_a_video_id() -> None:
    ready = chosen(row(spotify_id=SPOTIFY_ID, youtube_id=VIDEO_ID))

    assert ready.spotify_id == SPOTIFY_ID
    assert ready.video_id is None
    assert not ready.by_metadata


def test_a_video_id_is_fetched_directly() -> None:
    ready = chosen(row(youtube_id=f"https://www.youtube.com/watch?v={VIDEO_ID}"))

    assert ready.video_id == VIDEO_ID
    assert not ready.by_metadata


def test_a_row_naming_no_source_is_searched_for_on_its_metadata() -> None:
    ready = chosen(row())

    assert ready.by_metadata
    assert ready.duration_ms == 191_000


@pytest.mark.parametrize("spotify_id", ["", "not/a spotify id", "short"])
def test_a_spotify_id_that_is_not_one_falls_back_to_the_search(spotify_id: str) -> None:
    assert chosen(row(spotify_id=spotify_id)).by_metadata


# --- what a search needs -----------------------------------------------------


@pytest.mark.parametrize(
    ("track", "missing"),
    [
        (row(title=None), ("title",)),
        (row(title=" "), ("title",)),
        (row(artists=()), ("artists",)),
        (row(artists=("", "  ")), ("artists",)),
        # The query and the shelf are the first artist's, so a later one is no help.
        (row(artists=("", "Howlin' Wolf")), ("artists",)),
        (row(duration_ms=None), ("duration_ms",)),
        (row(duration_ms=0), ("duration_ms",)),
        (row(title=None, artists=(), duration_ms=None), ("title", "artists", "duration_ms")),
        (row(), ()),
    ],
)
def test_the_fields_a_search_would_lack(track: Track, missing: tuple[str, ...]) -> None:
    assert routes.missing_for_search(track) == missing


def test_a_row_too_thin_to_search_on_gets_a_reason_naming_what_it_lacks() -> None:
    reason = routes.ready(row(artists=(), duration_ms=None), KEY)

    assert isinstance(reason, str)
    assert "no artists and no duration_ms to search on" in reason


def test_a_hand_picked_video_makes_the_missing_fields_irrelevant() -> None:
    assert chosen(row(duration_ms=None), pinned=True).by_metadata


def test_a_row_with_a_source_is_never_held_to_the_search_fields() -> None:
    """A video the manifest names needs no title to be fetched."""
    assert chosen(row(youtube_id=VIDEO_ID, title=None, duration_ms=None)).video_id == VIDEO_ID


# --- provenance --------------------------------------------------------------


@pytest.mark.parametrize(
    ("ready", "searched", "source"),
    [
        (routes.Ready(KEY, 1, spotify_id=SPOTIFY_ID), True, SOURCE_SPOTIFY),
        (routes.Ready(KEY, 1, video_id=VIDEO_ID), False, SOURCE_YOUTUBE),
        (routes.Ready(KEY, 1), False, SOURCE_YOUTUBE),
        (routes.Ready(KEY, 1), True, tagging.SOURCE_FROM_SEARCH),
    ],
    ids=["spotdl", "manifest-video", "pinned-video", "search"],
)
def test_the_source_recorded_on_the_file(
    ready: routes.Ready, *, searched: bool, source: str
) -> None:
    assert routes.source_of(ready, searched=searched) == source
