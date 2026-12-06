"""Minimal JSON-over-HTTPS transport, and the errors a Spotify call can fail with.

The standard library rather than ``requests``, ``httpx`` or ``spotipy``: the
runtime dependency list in ``pyproject.toml`` is empty on purpose — an archive
tool is only as durable as the things it needs to still install — and the
Spotify Web API is plain HTTPS carrying plain JSON, which is small enough to own.
Owning it is also what lets the tests substitute a transport and never reach the
network.

What owning it costs, and what is paid here: urllib's exception surface is wider
than ``HTTPError``/``URLError``, and urllib copies every header onto a redirect.
Both are handled below, because both are things the library that was not adopted
would have handled.
"""

from __future__ import annotations

import http.client
import json
import logging
import math
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import TYPE_CHECKING, Any, Protocol

from deadwax import __version__
from deadwax.snapshot.jsonread import JsonObject, as_object, read_object, read_str

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence
    from typing import IO

USER_AGENT = f"deadwax/{__version__}"
DEFAULT_TIMEOUT_SECONDS = 30.0

#: Spotify answers a burst with 429 and a Retry-After header. Snapshotting a
#: whole account is exactly such a burst, so the honest response is to wait.
#:
#: MusicBrainz, which shares this transport, says busy with 503, lately with
#: ``Retry-After: 1`` -- its documented meaning is "back off and come back", not "give up". A
#: resolve run is thousands of requests against a free service that sheds load
#: in bursts, so treating the first 503 as fatal abandons the run over something
#: that clears in seconds.
RETRYABLE_STATUSES = frozenset({429, 503})
MAX_RATE_LIMIT_RETRIES = 5
FALLBACK_RETRY_AFTER_SECONDS = 5.0
MAX_RETRY_AFTER_SECONDS = 300.0

#: Backoff for a status that carries no Retry-After: 2s, 4s, 8s, 16s, 32s.
BUSY_BACKOFF_BASE_SECONDS = 2.0

#: Headers that carry a credential: the standard one, and the one Navidrome's
#: native API reads its token from.
CREDENTIAL_HEADERS = ("Authorization", "X-ND-Authorization")

logger = logging.getLogger(__name__)


class SpotifyError(Exception):
    """Any failure talking to Spotify: transport, protocol or status."""


class SpotifyHTTPError(SpotifyError):
    """Spotify answered, with a status that is not success."""

    def __init__(
        self,
        status: int,
        url: str,
        detail: str,
        retry_after: float | None = None,
        *,
        retry_after_named: float | None = None,
    ) -> None:
        super().__init__(f"HTTP {status} from {url}: {detail}")
        self.status = status
        self.url = url
        self.detail = detail
        #: Retry-After capped at :data:`MAX_RETRY_AFTER_SECONDS`: how long a retry here sleeps.
        self.retry_after = retry_after
        #: Retry-After as the server sent it, uncapped: for a caller that waits across runs.
        self.retry_after_named = retry_after if retry_after_named is None else retry_after_named


class Transport(Protocol):
    """The single seam between this package and the network."""

    def request(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        form: Mapping[str, str] | None = None,
    ) -> JsonObject: ...


class Opener(Protocol):
    """The one method of :class:`urllib.request.OpenerDirector` used here."""

    def open(
        self,
        fullurl: urllib.request.Request,
        data: None = ...,
        timeout: float | None = ...,
    ) -> Any: ...


class StripAuthOnCrossHostRedirect(urllib.request.HTTPRedirectHandler):
    """Drop credential headers when a redirect leaves the host they were minted for.

    urllib copies every header except the content ones onto the redirected
    request; ``requests`` strips credentials when the host changes and urllib
    does not. Without this, a 3xx from Spotify would hand the bearer token — or,
    on the token endpoint, the client id and secret — to whatever host it names.
    """

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: IO[bytes],
        code: int,
        msg: str,
        headers: http.client.HTTPMessage,
        newurl: str,
    ) -> urllib.request.Request | None:
        redirected = super().redirect_request(req, fp, code, msg, headers, newurl)
        if redirected is not None and _origin(newurl) != _origin(req.full_url):
            for name in CREDENTIAL_HEADERS:
                # urllib files a header under its capitalize()d name, and
                # remove_header does not normalise the one it is given.
                redirected.remove_header(name.capitalize())
        return redirected


def _origin(url: str) -> tuple[str, str]:
    """Scheme as well as host: an https-to-http downgrade must drop the token too."""
    split = urllib.parse.urlsplit(url)
    return split.scheme.lower(), split.netloc.lower()


class UrllibTransport:
    """A :class:`Transport` over :mod:`urllib.request`."""

    def __init__(
        self,
        *,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
        max_retries: int = MAX_RATE_LIMIT_RETRIES,
        sleep: Callable[[float], None] = time.sleep,
        opener: Opener | None = None,
    ) -> None:
        self._timeout = timeout
        self._max_retries = max_retries
        self._sleep = sleep
        self._opener = opener or urllib.request.build_opener(StripAuthOnCrossHostRedirect())

    def request(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        form: Mapping[str, str] | None = None,
    ) -> JsonObject:
        return expect_object(self.request_json(method, url, headers=headers, form=form), url)

    def request_json(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        form: Mapping[str, str] | Sequence[tuple[str, str]] | None = None,
        json_body: JsonObject | None = None,
    ) -> Any:
        """:meth:`request`, for an API that does not fit the Spotify shape.

        Three ways one does not: a list sent as a repeated form field, which a
        mapping cannot spell (Subsonic's ``songId``); a JSON request body; and
        a reply that is a JSON array rather than an object. The retries and the
        error handling are the same ones, which is the point of sharing them.
        """
        request = _build_request(method, url, headers, form, json_body)
        for attempt in range(self._max_retries + 1):
            try:
                return self._open(request)
            except SpotifyHTTPError as exc:
                if exc.status not in RETRYABLE_STATUSES or attempt == self._max_retries:
                    raise
                delay = _retry_delay(exc, attempt)
                logger.warning(
                    "%s answered %d; waiting %.0fs before retry %d of %d",
                    _host_of(url),
                    exc.status,
                    delay,
                    attempt + 1,
                    self._max_retries,
                )
                self._sleep(delay)
        raise AssertionError("unreachable: the loop above either returns or raises")

    def _open(self, request: urllib.request.Request) -> Any:
        try:
            with self._opener.open(request, timeout=self._timeout) as response:
                return parse_json(response.read(), request.full_url)
        except urllib.error.HTTPError as exc:
            raise _http_error(exc, request.full_url) from exc
        except urllib.error.URLError as exc:
            raise SpotifyError(f"could not reach {request.full_url}: {exc.reason}") from exc
        except (OSError, http.client.HTTPException) as exc:
            # urllib wraps only what fails while writing the request. A read
            # timeout, a dropped connection or a TLS error arrives raw, and one
            # escaping here would abandon every playlist left in the run.
            raise SpotifyError(f"{request.full_url} failed mid-request: {exc}") from exc


def decode_json(payload: bytes, url: str) -> JsonObject:
    """Decode a response body, insisting it is a JSON object."""
    return expect_object(parse_json(payload, url), url)


def parse_json(payload: bytes, url: str) -> Any:
    """Decode a response body as whatever JSON value it holds. Empty is ``{}``."""
    if not payload:
        return {}
    try:
        return json.loads(payload)
    except json.JSONDecodeError as exc:
        raise SpotifyError(f"{url} returned a body that is not JSON") from exc


def expect_object(decoded: Any, url: str) -> JsonObject:
    if not isinstance(decoded, dict):
        raise SpotifyError(f"{url} returned {type(decoded).__name__}, expected a JSON object")
    return as_object(decoded)


def _build_request(
    method: str,
    url: str,
    headers: Mapping[str, str] | None,
    form: Mapping[str, str] | Sequence[tuple[str, str]] | None,
    json_body: JsonObject | None = None,
) -> urllib.request.Request:
    body: bytes | None = None
    content_type: str | None = None
    if json_body is not None:
        body, content_type = json.dumps(json_body).encode(), "application/json"
    elif form is not None:
        body = urllib.parse.urlencode(form).encode()
        content_type = "application/x-www-form-urlencoded"
    request = urllib.request.Request(url, data=body, method=method)
    request.add_header("User-Agent", USER_AGENT)
    request.add_header("Accept", "application/json")
    if content_type is not None:
        request.add_header("Content-Type", content_type)
    for name, value in (headers or {}).items():
        request.add_header(name, value)
    return request


def _http_error(exc: urllib.error.HTTPError, url: str) -> SpotifyHTTPError:
    """Turn an HTTPError into one carrying whatever Spotify said went wrong."""
    try:
        body = decode_json(exc.read(), url)
    except SpotifyError:
        body = {}
    detail = _error_detail(body) or exc.reason or "no detail given"
    header = exc.headers.get("Retry-After")
    return SpotifyHTTPError(
        exc.code,
        url,
        str(detail),
        _retry_after(header),
        retry_after_named=_seconds(header),
    )


def _error_detail(body: JsonObject) -> str:
    """Read both Spotify error shapes: the Web API's and the token endpoint's."""
    message = read_str(read_object(body, "error"), "message")
    if message is not None:
        return message
    code = read_str(body, "error")
    description = read_str(body, "error_description")
    if code and description:
        return f"{code}: {description}"
    return code or ""


def _retry_delay(exc: SpotifyHTTPError, attempt: int) -> float:
    """How long to wait before retrying.

    A server that named a delay gets to choose it. One that only said it was
    busy gets exponential backoff, because retrying a shedding service on a
    fixed interval is how a caller becomes the reason it is still shedding.
    """
    if exc.retry_after:
        return exc.retry_after
    if exc.status == 429:
        return FALLBACK_RETRY_AFTER_SECONDS
    return min(BUSY_BACKOFF_BASE_SECONDS * 2**attempt, MAX_RETRY_AFTER_SECONDS)


def _host_of(url: str) -> str:
    return urllib.parse.urlsplit(url).hostname or url


def _retry_after(header: str | None) -> float | None:
    """Read Retry-After as seconds, capped so a hostile value cannot hang a run."""
    seconds = _seconds(header)
    return None if seconds is None else min(seconds, MAX_RETRY_AFTER_SECONDS)


def _seconds(header: str | None) -> float | None:
    """Read Retry-After as a non-negative number of seconds, or ``None``; never NaN."""
    if header is None:
        return None
    try:
        seconds = float(header)
    except ValueError:
        return None
    return None if math.isnan(seconds) else max(seconds, 0.0)
