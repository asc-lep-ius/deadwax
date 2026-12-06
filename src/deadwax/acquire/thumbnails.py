"""Fetching the picture YouTube shows for a video.

**A thumbnail is not a cover.** The art on a Spotify-sourced file comes from the
release itself, by way of spotDL and the Spotify record; what comes back from
here is whatever an uploader chose to put in front of a video -- a lyric-video
frame, a channel banner, a music-video still. Sometimes that is the release
cover, on a YouTube Music "Art Track"; usually it is not. The distinction is
not this module's to resolve, so it does not try: it returns a picture and says
where the picture came from, and
:data:`deadwax.library.tagging.ARTWORK_SOURCE_FIELD` carries that onto the file.

The images come from ``i.ytimg.com``, which is a static image CDN rather than
the search and watch endpoints the rest of :mod:`deadwax.acquire` talks to.
That is a deliberately lighter path -- no cookies, no session, no player
response -- but it is still YouTube's infrastructure, so a refusal is still a
refusal and :class:`Blocked` still stops a run.

Not through yt-dlp, though yt-dlp would do it: ``--embed-thumbnail`` fetches the
picture and writes it with mutagen, which is exactly this, but only on the way
past a download. The 1717 files already in the library have no download left to
come, so the fetch has to exist on its own anyway -- and one implementation used
by both paths is worth more than a flag that covers half of them.
"""

from __future__ import annotations

import http.client
import logging
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol

from deadwax.snapshot.transport import USER_AGENT

if TYPE_CHECKING:
    from collections.abc import Sequence

THUMBNAIL_URL = "https://i.ytimg.com/vi/{video_id}/{name}.jpg"

#: Tried in this order, best first. ``maxresdefault`` exists only for videos
#: uploaded above 720p and 404s for everything else, which is why the ladder
#: does not stop at the first absence. ``hqdefault`` is the floor: YouTube
#: generates it for every video that has ever existed.
SIZES: tuple[str, ...] = ("maxresdefault", "sddefault", "hqdefault")

MIME = "image/jpeg"

#: Every size on the ladder is a JPEG. Checked rather than assumed, because a
#: CDN that answers 200 with an HTML error page would otherwise have that page
#: embedded into an audio file as cover art.
JPEG_MAGIC = b"\xff\xd8\xff"

#: The other end of the same question. A real ``maxresdefault`` runs to a
#: couple of hundred kilobytes; this is an order of magnitude above the largest
#: one worth having, so nothing over it is a thumbnail. It bounds two things at
#: once: what is read into memory, and what is base64-encoded (+33%) into the
#: comment header of a real library file.
MAX_BYTES = 2 * 1024 * 1024

#: A video with no thumbnail of its own gets YouTube's grey placeholder, served
#: with a 200 rather than a 404. It is a flat single-colour image and comes back
#: around a kilobyte; a real 480x360 photograph does not. The threshold is a
#: heuristic and is deliberately low -- embedding a real thumbnail that happens
#: to be very plain costs nothing, and embedding the grey placeholder on 1717
#: files would look exactly like success.
MIN_BYTES = 2048

#: What YouTube says when it has decided this address should stop asking. The
#: CDN does not serve the "not a bot" interstitial that the watch endpoints do,
#: so the status is the whole of the signal here.
BLOCKED_STATUSES = frozenset({403, 429})

DEFAULT_TIMEOUT_SECONDS = 15.0

logger = logging.getLogger(__name__)


class ThumbnailError(Exception):
    """A thumbnail could not be fetched, for a reason worth reporting."""


class Blocked(ThumbnailError):
    """YouTube refused this address. The run stops rather than asking again."""


class Missing(ThumbnailError):
    """This size does not exist for this video. The next one down might."""


@dataclass(frozen=True)
class Thumbnail:
    """One fetched image, and which rung of the ladder produced it."""

    data: bytes
    mime: str
    name: str

    def describe(self) -> str:
        return f"{self.name}, {len(self.data)} bytes"


class Fetch(Protocol):
    """The seam tests substitute so they never reach the network."""

    def __call__(self, url: str, *, timeout: float) -> bytes: ...


def fetch_bytes(url: str, *, timeout: float) -> bytes:
    """One GET, with urllib's exception surface narrowed to this module's.

    urllib raises more than ``HTTPError``: a dropped connection arrives as an
    ``http.client`` exception and a DNS failure as ``URLError``, and neither is
    a reason to abandon a backfill of seventeen hundred files.
    """
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            # One byte over the ceiling, so an over-length body is detectable
            # rather than silently truncated into something that still looks
            # like a JPEG.
            body = response.read(MAX_BYTES + 1)
    except urllib.error.HTTPError as exc:
        if exc.code in BLOCKED_STATUSES:
            raise Blocked(
                f"YouTube answered {exc.code} for {url}. That is this address being told to "
                "stop, not this video being unavailable"
            ) from exc
        if exc.code == 404:
            raise Missing(f"{url} does not exist") from exc
        raise ThumbnailError(f"{url} answered {exc.code}") from exc
    except (urllib.error.URLError, http.client.HTTPException, OSError) as exc:
        raise ThumbnailError(f"{url} could not be fetched: {exc}") from exc
    if not isinstance(body, bytes):  # pragma: no cover - urllib always returns bytes
        raise ThumbnailError(f"{url} returned {type(body).__name__} rather than bytes")
    return body


def usable(body: bytes) -> str | None:
    """Why this response is not a picture, or ``None`` when it is one."""
    if not body.startswith(JPEG_MAGIC):
        return "the response is not a JPEG"
    if len(body) < MIN_BYTES:
        return f"only {len(body)} bytes, which is YouTube's grey placeholder rather than art"
    if len(body) > MAX_BYTES:
        return f"over {MAX_BYTES} bytes, which is larger than any thumbnail worth embedding"
    return None


class Fetcher:
    """Fetches the best available thumbnail for a video id."""

    def __init__(
        self,
        *,
        fetch: Fetch | None = None,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
        sizes: Sequence[str] = SIZES,
    ) -> None:
        self._fetch = fetch or fetch_bytes
        self._timeout = timeout
        self._sizes = tuple(sizes)

    def fetch(self, video_id: str) -> Thumbnail | None:
        """The best picture this video has, or ``None`` if it has none.

        ``None`` is a real answer rather than a failure: a video whose every
        size is absent or placeholder has nothing to embed, and reporting that
        as an error would make a clean run look broken.

        :raises Blocked: YouTube refused this address. Nothing below this call
            should carry on asking, so it is raised rather than returned.
        """
        problems: list[str] = []
        for name in self._sizes:
            url = THUMBNAIL_URL.format(video_id=video_id, name=name)
            try:
                body = self._fetch(url, timeout=self._timeout)
            except Missing:
                problems.append(f"{name}: absent")
                continue
            except Blocked:
                # Before the catch-all below, which it would otherwise match:
                # a refusal is the one answer that must not fall through to the
                # next rung, because walking the ladder would ask an address
                # that has just said stop twice more per video.
                raise
            except ThumbnailError as exc:
                # One size failing at the transport is not evidence about the
                # next one, which is a different object on a different path.
                problems.append(f"{name}: {exc}")
                continue
            unusable = usable(body)
            if unusable is None:
                return Thumbnail(body, MIME, name)
            problems.append(f"{name}: {unusable}")
        logger.debug("%s has no usable thumbnail (%s)", video_id, "; ".join(problems))
        return None
