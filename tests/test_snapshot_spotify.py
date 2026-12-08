"""Reading the Spotify endpoints: pagination, identification, and target parsing."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from conftest import (
    LATE_NIGHT_ID,
    RecordedTransport,
    recorded,
    tracks_path,
)

from deadwax.snapshot import spotify
from deadwax.snapshot.spotify import SpotifyClient
from deadwax.snapshot.transport import SpotifyError

if TYPE_CHECKING:
    from deadwax.snapshot.jsonread import JsonObject


def client(api: RecordedTransport) -> SpotifyClient:
    return SpotifyClient("test-access-token", api)


def test_paging_follows_next_rather_than_counting_offsets(
    spotify_api: RecordedTransport,
) -> None:
    items = client(spotify_api).playlist_items(LATE_NIGHT_ID)

    assert len(items) == 3
    assert spotify_api.calls[-1].endswith("offset=2&limit=2")


def test_a_page_cycle_is_refused_rather_than_followed_forever(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`next` comes from the server; a loop in it must not become an infinite run."""
    looping: JsonObject = {"items": [], "next": "https://api.spotify.com/v1/me/tracks?offset=0"}
    api = RecordedTransport({"/v1/me/tracks": [looping]})
    monkeypatch.setattr(spotify, "MAX_PAGES", 3)

    with pytest.raises(SpotifyError, match="paginated past"):
        client(api).saved_tracks()


def test_playlists_report_who_owns_them(spotify_api: RecordedTransport) -> None:
    playlists = {found.name: found for found in client(spotify_api).my_playlists()}

    assert playlists["Late Night"].owner_id == "listener"
    assert playlists["Late Night"].owner == "Listener"
    assert not playlists["Late Night"].is_editorial
    assert playlists["Discover Weekly"].is_editorial


def test_a_playlist_without_an_id_is_not_offered_as_a_target() -> None:
    """Spotify occasionally lists a null entry; there is nothing to fetch for it."""
    listing = recorded("me_playlists")
    listing["items"] = [{"name": "Ghost", "owner": {"id": "listener"}}]
    api = RecordedTransport({"/v1/me/playlists": [listing]})

    assert client(api).my_playlists() == []


@pytest.mark.parametrize(
    "target",
    [
        LATE_NIGHT_ID,
        f"spotify:playlist:{LATE_NIGHT_ID}",
        f"https://open.spotify.com/playlist/{LATE_NIGHT_ID}",
        f"https://open.spotify.com/playlist/{LATE_NIGHT_ID}?si=6e0f1a2b",
        f"  {LATE_NIGHT_ID}  ",
    ],
)
def test_every_way_of_naming_a_playlist_resolves_to_its_id(target: str) -> None:
    assert spotify.parse_playlist_id(target) == LATE_NIGHT_ID


@pytest.mark.parametrize(
    "target",
    [
        "https://open.spotify.com/album/3cEYpjA9oz9GiPac4AsH4n",
        "https://open.spotify.com/",
        "not a playlist",
        "",
        # str.isalnum() accepts both of these; http.client does not, and the
        # UnicodeEncodeError it raises escapes every handler in the stack.
        "caf\u00e9",
        "\uff13cEYpjA9oz9GiPac4AsH4",
    ],
)
def test_something_that_is_not_a_playlist_is_rejected(target: str) -> None:
    with pytest.raises(ValueError, match="not a Spotify playlist"):
        spotify.parse_playlist_id(target)


def test_the_editorial_advice_says_what_to_do_about_it() -> None:
    advice = spotify.editorial_advice("Discover Weekly")

    assert "unavailable to this app" in advice
    assert "2024-11-27" in advice
    assert "Copy its tracks into a playlist you own" in advice


def test_the_tracks_endpoint_is_asked_for_episodes_too(spotify_api: RecordedTransport) -> None:
    """Without additional_types, Spotify nulls out every non-track item."""
    client(spotify_api).playlist_items(LATE_NIGHT_ID)

    assert "additional_types" in spotify_api.calls[0]
    assert tracks_path(LATE_NIGHT_ID) in spotify_api.calls[0]


def test_pagination_is_not_followed_off_the_api_host() -> None:
    """`next` is server-supplied and every request carries the bearer token."""
    page: JsonObject = {"items": [], "next": "https://evil.example/v1/me/tracks?offset=1"}
    api = RecordedTransport({"/v1/me/tracks": [page]})

    with pytest.raises(SpotifyError, match="refusing to follow pagination"):
        client(api).saved_tracks()
