"""The transport's failure behaviour: rate limits, error bodies, dropped connections.

Every test drives the injected opener, so nothing here can reach the network even
if the code under test regresses — which is how the seam earns its keep.
"""

from __future__ import annotations

import email.message
import http.client
import io
import urllib.error
import urllib.request
from typing import TYPE_CHECKING

import pytest

from deadwax.snapshot.transport import (
    MAX_RETRY_AFTER_SECONDS,
    SpotifyError,
    SpotifyHTTPError,
    StripAuthOnCrossHostRedirect,
    UrllibTransport,
)

if TYPE_CHECKING:
    from collections.abc import Mapping

URL = "https://api.spotify.com/v1/me"


class Recorded:
    """The minimum of the urlopen contract the transport actually uses."""

    def __init__(self, payload: bytes) -> None:
        self._payload = payload

    def read(self) -> bytes:
        return self._payload

    def __enter__(self) -> Recorded:
        return self

    def __exit__(self, *details: object) -> None:
        return None


class FakeOpener:
    """Hands back queued replies in order, raising the ones that are exceptions."""

    def __init__(self, *replies: Recorded | BaseException) -> None:
        self._replies = list(replies)
        self.opened: list[urllib.request.Request] = []

    def open(
        self,
        fullurl: urllib.request.Request,
        data: None = None,
        timeout: float | None = None,
    ) -> Recorded:
        del data, timeout
        self.opened.append(fullurl)
        reply = self._replies.pop(0)
        if isinstance(reply, BaseException):
            raise reply
        return reply


def http_error(
    status: int, body: bytes, headers: Mapping[str, str] | None = None
) -> urllib.error.HTTPError:
    message = email.message.Message()
    for name, value in (headers or {}).items():
        message[name] = value
    return urllib.error.HTTPError(URL, status, "Bad", message, io.BytesIO(body))


def test_a_rate_limited_request_waits_the_advertised_delay_and_retries() -> None:
    slept: list[float] = []
    opener = FakeOpener(
        http_error(429, b'{"error": {"status": 429}}', {"Retry-After": "7"}),
        Recorded(b'{"id": "listener"}'),
    )

    result = UrllibTransport(sleep=slept.append, opener=opener).request("GET", URL)

    assert result == {"id": "listener"}
    assert slept == [7.0]


def test_a_rate_limit_that_never_lifts_is_eventually_raised() -> None:
    slept: list[float] = []
    opener = FakeOpener(*[http_error(429, b"{}", {"Retry-After": "1"}) for _ in range(3)])

    with pytest.raises(SpotifyHTTPError) as failure:
        UrllibTransport(max_retries=2, sleep=slept.append, opener=opener).request("GET", URL)

    assert failure.value.status == 429
    assert slept == [1.0, 1.0]


def test_a_busy_service_is_retried_rather_than_abandoned() -> None:
    """MusicBrainz sheds load with 503 and no header; it means come back, not give up."""
    slept: list[float] = []
    opener = FakeOpener(http_error(503, b"{}", {}), Recorded(b'{"ok": true}'))

    result = UrllibTransport(sleep=slept.append, opener=opener).request("GET", URL)

    assert result == {"ok": True}
    assert slept == [2.0]


def test_a_busy_service_backs_off_exponentially() -> None:
    """A fixed interval against a shedding service is how a caller stays the cause."""
    slept: list[float] = []
    opener = FakeOpener(*[http_error(503, b"{}", {}) for _ in range(4)], Recorded(b"{}"))

    UrllibTransport(sleep=slept.append, opener=opener).request("GET", URL)

    assert slept == [2.0, 4.0, 8.0, 16.0]


def test_a_service_that_stays_busy_is_eventually_raised() -> None:
    slept: list[float] = []
    opener = FakeOpener(*[http_error(503, b"{}", {}) for _ in range(4)])

    with pytest.raises(SpotifyHTTPError) as failure:
        UrllibTransport(max_retries=3, sleep=slept.append, opener=opener).request("GET", URL)

    assert failure.value.status == 503
    assert len(slept) == 3


def test_a_busy_service_that_does_name_a_delay_is_obeyed() -> None:
    slept: list[float] = []
    opener = FakeOpener(http_error(503, b"{}", {"Retry-After": "11"}), Recorded(b"{}"))

    UrllibTransport(sleep=slept.append, opener=opener).request("GET", URL)

    assert slept == [11.0]


def test_a_status_that_is_not_transient_is_not_retried() -> None:
    """Retrying a 400 just asks the same wrong question again, more slowly."""
    slept: list[float] = []
    opener = FakeOpener(http_error(400, b"{}", {}), Recorded(b"{}"))

    with pytest.raises(SpotifyHTTPError) as failure:
        UrllibTransport(sleep=slept.append, opener=opener).request("GET", URL)

    assert failure.value.status == 400
    assert slept == []


def test_an_absurd_retry_after_is_capped() -> None:
    """A hostile or broken Retry-After must not park a snapshot for a week."""
    slept: list[float] = []
    opener = FakeOpener(http_error(429, b"{}", {"Retry-After": "604800"}), Recorded(b"{}"))

    UrllibTransport(sleep=slept.append, opener=opener).request("GET", URL)

    assert slept == [MAX_RETRY_AFTER_SECONDS]


def test_the_api_error_message_survives_into_the_exception() -> None:
    opener = FakeOpener(http_error(404, b'{"error": {"status": 404, "message": "Not found."}}'))

    with pytest.raises(SpotifyHTTPError) as failure:
        UrllibTransport(opener=opener).request("GET", URL)

    assert failure.value.status == 404
    assert failure.value.detail == "Not found."


def test_the_token_endpoint_error_shape_is_read_too() -> None:
    """accounts.spotify.com answers with error/error_description, not error.message."""
    body = b'{"error": "invalid_grant", "error_description": "Refresh token revoked"}'
    opener = FakeOpener(http_error(400, body))

    with pytest.raises(SpotifyHTTPError) as failure:
        UrllibTransport(opener=opener).request("POST", URL, form={"grant_type": "refresh_token"})

    assert failure.value.detail == "invalid_grant: Refresh token revoked"


def test_a_body_that_is_not_json_is_a_reported_failure() -> None:
    """A captive portal or a proxy error page must not read as an empty playlist."""
    opener = FakeOpener(Recorded(b"<html>502 Bad Gateway</html>"))

    with pytest.raises(SpotifyError, match="not JSON"):
        UrllibTransport(opener=opener).request("GET", URL)


def test_an_unreachable_host_is_reported_without_a_traceback() -> None:
    opener = FakeOpener(urllib.error.URLError("Name or service not known"))

    with pytest.raises(SpotifyError, match="could not reach"):
        UrllibTransport(opener=opener).request("GET", URL)


@pytest.mark.parametrize(
    "failure",
    [
        TimeoutError("timed out"),
        http.client.RemoteDisconnected("Remote end closed connection"),
        http.client.IncompleteRead(b"half"),
        ConnectionResetError("Connection reset by peer"),
    ],
    ids=["read-timeout", "remote-disconnected", "incomplete-read", "connection-reset"],
)
def test_a_connection_that_dies_mid_response_is_a_reported_failure(
    failure: BaseException,
) -> None:
    """urllib only wraps what fails while writing the request; these arrive raw.

    One escaping the transport would escape runner.capture and cli.run too, and
    abandon every playlist left in the run with a traceback.
    """
    opener = FakeOpener(failure)

    with pytest.raises(SpotifyError, match="failed mid-request"):
        UrllibTransport(opener=opener).request("GET", URL)


def redirect(target: str) -> urllib.request.Request | None:
    request = urllib.request.Request(URL, method="GET")
    request.add_header("Authorization", "Bearer secret-access-token")
    return StripAuthOnCrossHostRedirect().redirect_request(
        request, io.BytesIO(b""), 302, "Found", http.client.HTTPMessage(), target
    )


def test_a_redirect_to_another_host_does_not_carry_the_bearer_token() -> None:
    """urllib copies every header onto a redirect; requests strips this one."""
    redirected = redirect("https://evil.example/collect")

    assert redirected is not None
    assert redirected.get_header("Authorization") is None


def test_a_redirect_to_another_host_does_not_carry_navidromes_bearer_either() -> None:
    """The sync sends Navidrome's native token in its own header, not Authorization."""
    request = urllib.request.Request("http://navidrome.test:4533/api/song", method="GET")
    request.add_header("X-ND-Authorization", "Bearer navidrome-jwt")

    redirected = StripAuthOnCrossHostRedirect().redirect_request(
        request, io.BytesIO(b""), 302, "Found", http.client.HTTPMessage(), "http://evil.example/"
    )

    assert redirected is not None
    assert redirected.get_header("X-nd-authorization") is None
    assert "navidrome-jwt" not in str(redirected.header_items())


def test_a_redirect_within_the_api_host_keeps_the_token() -> None:
    redirected = redirect("https://api.spotify.com/v1/me/other")

    assert redirected is not None
    assert redirected.get_header("Authorization") == "Bearer secret-access-token"


def test_a_scheme_downgrade_on_the_same_host_also_drops_the_token() -> None:
    """urllib will follow https -> http; the bearer token would go out in cleartext."""
    redirected = redirect("http://api.spotify.com/v1/me")

    assert redirected is not None
    assert redirected.get_header("Authorization") is None


def test_a_list_can_be_sent_as_a_repeated_form_field() -> None:
    """Subsonic takes a playlist's songs as one ``songId`` per song; a dict holds one."""
    opener = FakeOpener(Recorded(b"{}"))

    UrllibTransport(opener=opener).request_json(
        "POST", URL, form=[("songId", "a"), ("songId", "b"), ("name", "chill")]
    )

    sent = opener.opened[0]
    assert sent.data == b"songId=a&songId=b&name=chill"
    assert sent.get_header("Content-type") == "application/x-www-form-urlencoded"


def test_a_json_body_is_sent_as_json() -> None:
    opener = FakeOpener(Recorded(b'{"token": "t"}'))

    reply = UrllibTransport(opener=opener).request_json(
        "POST", URL, json_body={"username": "u", "password": "p"}
    )

    sent = opener.opened[0]
    assert sent.data == b'{"username": "u", "password": "p"}'
    assert sent.get_header("Content-type") == "application/json"
    assert reply == {"token": "t"}


def test_an_array_reply_reaches_a_caller_that_asked_for_any_json() -> None:
    opener = FakeOpener(Recorded(b'[{"id": "1"}]'))

    assert UrllibTransport(opener=opener).request_json("GET", URL) == [{"id": "1"}]


def test_an_array_reply_is_still_refused_where_an_object_is_promised() -> None:
    opener = FakeOpener(Recorded(b'[{"id": "1"}]'))

    with pytest.raises(SpotifyError, match="expected a JSON object"):
        UrllibTransport(opener=opener).request("GET", URL)
