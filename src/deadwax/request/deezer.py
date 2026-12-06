"""Deezer's search, asked first for what was typed, and only for the ISRCs it finds.

Deezer forgives typing better than anything else measured for #42: it was the
only search that found ``smels lik teen spirt nirvsna``. And every hit it
answers with carries the recording's ISRC, which MusicBrainz can be asked for
in one request. So it is the front door, and nothing more: what Deezer says is
read for those ISRCs, in Deezer's order, and dropped once the search has
answered. Identity stays MusicBrainz's — ``POST /add`` looks the chosen
recording up again by its MBID — and nothing from Deezer reaches a manifest, a
tag or a log line.

No key is needed. Deezer allows 50 requests every 5 seconds, so one person on
a phone never comes close; what its terms allow is set out on the docs'
phone page (:data:`deadwax.links.PHONE`). Losing it costs only how forgiving a search is: every
failure here is a :class:`DeezerError`, and the search asks MusicBrainz alone.
"""

from __future__ import annotations

from typing import TYPE_CHECKING
from urllib.parse import urlencode

from deadwax.snapshot.jsonread import read_int, read_object, read_objects, read_str
from deadwax.snapshot.manifest import normalise_isrc
from deadwax.snapshot.transport import SpotifyError as TransportError
from deadwax.snapshot.transport import SpotifyHTTPError as TransportHTTPError

if TYPE_CHECKING:
    from deadwax.snapshot.transport import Transport

API_ROOT = "https://api.deezer.com"

#: Deezer answers in a fifth of a second. Waiting longer than this for it would
#: only delay the MusicBrainz search that answers instead.
TIMEOUT_SECONDS = 3.0

#: How many of Deezer's hits are looked up on MusicBrainz, in one request.
HITS = 10

#: The statuses that mean busy, not broken.
BUSY_STATUSES = frozenset({429, 503})

#: Deezer says busy in the body of a 200: 4 is its quota, 700 "service busy".
BUSY_ERROR_CODES = frozenset({4, 700})


class DeezerError(Exception):
    """Deezer could not be asked, or answered with something that is not a search."""


class DeezerBusy(DeezerError):
    """Deezer said it is busy or that this client asked too often."""


class Deezer:
    """The ISRCs of the recordings Deezer's search finds for what was typed."""

    def __init__(self, transport: Transport, *, api_root: str = API_ROOT) -> None:
        self._transport = transport
        self._api_root = api_root.rstrip("/")

    def isrcs(self, typed: str) -> list[str]:
        """The ISRCs of Deezer's first :data:`HITS` hits, best first, each once."""
        url = f"{self._api_root}/search?{urlencode({'q': typed, 'limit': HITS})}"
        try:
            payload = self._transport.request("GET", url)
        except TransportHTTPError as exc:
            if exc.status in BUSY_STATUSES:
                raise DeezerBusy(f"Deezer answered {exc.status}") from exc
            raise DeezerError(f"Deezer answered HTTP {exc.status}") from exc
        except TransportError as exc:
            raise DeezerError("Deezer could not be reached") from exc
        error = read_object(payload, "error")
        if error:
            code = read_int(error, "code")
            if code in BUSY_ERROR_CODES:
                raise DeezerBusy(f"Deezer answered error {code}")
            raise DeezerError(f"Deezer answered error {code}")
        found: list[str] = []
        for hit in read_objects(payload, "data")[:HITS]:
            isrc = normalise_isrc(read_str(hit, "isrc") or "")
            if isrc is not None and isrc not in found:
                found.append(isrc)
        return found
