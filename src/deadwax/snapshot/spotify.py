"""The slice of the Spotify Web API a snapshot needs, and nothing else.

Four reads: who I am, which playlists I have, what is in one, and what I have
saved. Everything is paginated by following the ``next`` link Spotify returns,
rather than by counting offsets, so a playlist that changes size between pages
cannot silently truncate the snapshot.
"""

from __future__ import annotations

import logging
import re
import urllib.parse
from dataclasses import dataclass
from typing import TYPE_CHECKING

from deadwax.snapshot.jsonread import read_object, read_objects, read_str
from deadwax.snapshot.transport import SpotifyError

if TYPE_CHECKING:
    from collections.abc import Iterator

    from deadwax.snapshot.jsonread import JsonObject
    from deadwax.snapshot.transport import Transport

API_BASE = "https://api.spotify.com/v1"

#: Valid for every paginated endpoint used here; the playlist-items endpoint
#: would take more, but one limit is easier to reason about than three.
PAGE_LIMIT = 50

#: A loop bound, not a product limit: ``next`` comes from the server, and a
#: cycle in it would otherwise page forever.
MAX_PAGES = 500

#: Spotify's own account. The playlists it owns — Discover Weekly, Release
#: Radar, every editorial mix — became unreachable to ordinary apps in the
#: Web API change of 2024-11-27.
EDITORIAL_OWNER_ID = "spotify"

#: Spotify ids are base62. str.isalnum() is not: it accepts 'café' and fullwidth
#: digits, which survive as far as http.client and raise UnicodeEncodeError there.
_PLAYLIST_ID = re.compile(r"[A-Za-z0-9]+")

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class PlaylistRef:
    """Enough of a playlist to decide whether and where to snapshot it."""

    spotify_id: str
    name: str
    owner_id: str | None
    owner_name: str | None
    snapshot_id: str | None

    @property
    def is_editorial(self) -> bool:
        return self.owner_id == EDITORIAL_OWNER_ID

    @property
    def owner(self) -> str | None:
        return self.owner_name or self.owner_id


class SpotifyClient:
    """A reader for one authorised Spotify account."""

    def __init__(self, access_token: str, transport: Transport) -> None:
        self._transport = transport
        self._headers = {"Authorization": f"Bearer {access_token}"}

    def current_user_id(self) -> str | None:
        return read_str(self._get(f"{API_BASE}/me"), "id")

    def my_playlists(self) -> list[PlaylistRef]:
        """Every playlist on the account, owned or merely followed."""
        url = f"{API_BASE}/me/playlists?{urllib.parse.urlencode({'limit': PAGE_LIMIT})}"
        return [_playlist_ref(item) for item in self._items(url) if read_str(item, "id")]

    def playlist(self, playlist_id: str) -> PlaylistRef:
        return _playlist_ref(self._get(f"{API_BASE}/playlists/{playlist_id}"))

    def playlist_items(self, playlist_id: str) -> list[JsonObject]:
        # additional_types, or Spotify nulls out every item that is not a track
        # and the manifest loses the position as well as the identity.
        query = urllib.parse.urlencode({"limit": PAGE_LIMIT, "additional_types": "track,episode"})
        return self._items(f"{API_BASE}/playlists/{playlist_id}/tracks?{query}")

    def saved_tracks(self) -> list[JsonObject]:
        url = f"{API_BASE}/me/tracks?{urllib.parse.urlencode({'limit': PAGE_LIMIT})}"
        return self._items(url)

    def _get(self, url: str) -> JsonObject:
        return self._transport.request("GET", url, headers=self._headers)

    def _items(self, url: str) -> list[JsonObject]:
        return [item for page in self._pages(url) for item in read_objects(page, "items")]

    def _pages(self, url: str) -> Iterator[JsonObject]:
        seen = 0
        next_url: str | None = url
        while next_url is not None:
            seen += 1
            if seen > MAX_PAGES:
                raise SpotifyError(f"{url} paginated past {MAX_PAGES} pages; refusing to follow")
            page = self._get(next_url)
            yield page
            next_url = read_str(page, "next")
            if next_url is not None and not next_url.startswith(f"{API_BASE}/"):
                # `next` is server-supplied and every request carries the bearer
                # token; following it off the API host would hand the token over.
                raise SpotifyError(f"refusing to follow pagination off {API_BASE}: {next_url}")


def _playlist_ref(payload: JsonObject) -> PlaylistRef:
    owner = read_object(payload, "owner")
    return PlaylistRef(
        spotify_id=read_str(payload, "id") or "",
        name=read_str(payload, "name") or "Untitled playlist",
        owner_id=read_str(owner, "id"),
        owner_name=read_str(owner, "display_name"),
        snapshot_id=read_str(payload, "snapshot_id"),
    )


def parse_playlist_id(target: str) -> str:
    """Accept a playlist id, an ``open.spotify.com`` URL or a ``spotify:`` URI."""
    candidate = target.strip()
    if candidate.startswith("spotify:playlist:"):
        candidate = candidate.rpartition(":")[2]
    elif "//" in candidate:
        path = urllib.parse.urlparse(candidate).path.strip("/").split("/")
        if len(path) < 2 or path[-2] != "playlist":
            raise ValueError(f"{target!r} is not a Spotify playlist URL")
        candidate = path[-1]
    candidate = candidate.partition("?")[0]
    if not _PLAYLIST_ID.fullmatch(candidate):
        raise ValueError(f"{target!r} is not a Spotify playlist id, URL or URI")
    return candidate


#: Said twice, in slightly different circumstances: once when Spotify's
#: ownership is visible in a listing, once when a 404 is all we get.
COPY_IT_ADVICE = "Copy its tracks into a playlist you own and snapshot that instead."


def editorial_advice(name: str) -> str:
    """The one thing worth saying about a playlist no app can read any more."""
    return (
        f"{name!r} is owned by Spotify. Editorial and algorithmic playlists are "
        f"unavailable to this app since the Web API change of 2024-11-27. {COPY_IT_ADVICE}"
    )


def not_found_advice(target: str) -> str:
    """A 404 for a playlist you cannot read is indistinguishable from one that is gone."""
    return (
        f"Spotify returned 404 for {target!r}. Editorial and algorithmic playlists — "
        "Discover Weekly, Release Radar, any Spotify-owned mix — are unavailable to this "
        f"app since the Web API change of 2024-11-27, and look exactly like this. "
        f"{COPY_IT_ADVICE} If it is not a Spotify playlist, check the id."
    )
