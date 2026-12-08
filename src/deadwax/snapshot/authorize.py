"""One-time interactive authorisation: a browser consent, exchanged for a token.

Run once per machine. Spotify redirects the consent back to a loopback URI, so
this listens on that URI exactly long enough to catch the code, trades it for a
refresh token and hands the token back for the operator to store in
``secrets/.env``. It is deliberately not written to that file automatically —
clobbering the one mode-600 file in the repo is not a thing a tool should do
unasked.
"""

from __future__ import annotations

import http.server
import logging
import secrets
import time
import urllib.parse
import webbrowser
from http import HTTPStatus
from typing import TYPE_CHECKING, Any

from deadwax.snapshot.auth import SCOPES, TOKEN_URL, CredentialsError
from deadwax.snapshot.jsonread import read_str

if TYPE_CHECKING:
    from collections.abc import Callable

    from deadwax.snapshot.auth import Credentials
    from deadwax.snapshot.transport import Transport

AUTHORIZE_URL = "https://accounts.spotify.com/authorize"
CALLBACK_TIMEOUT_SECONDS = 300.0
POLL_INTERVAL_SECONDS = 1.0

_LANDING_PAGE = """<!doctype html>
<title>deadwax</title>
<p>deadwax has the authorisation code. You can close this tab.</p>
"""

logger = logging.getLogger(__name__)


def authorization_url(credentials: Credentials, state: str) -> str:
    query = urllib.parse.urlencode(
        {
            "client_id": credentials.client_id,
            "response_type": "code",
            "redirect_uri": credentials.redirect_uri,
            "scope": " ".join(SCOPES),
            "state": state,
        }
    )
    return f"{AUTHORIZE_URL}?{query}"


def authorize(
    credentials: Credentials,
    transport: Transport,
    *,
    open_browser: Callable[[str], bool] = webbrowser.open,
    timeout: float = CALLBACK_TIMEOUT_SECONDS,
) -> str:
    """Walk the Authorization Code flow once. Returns the refresh token."""
    state = secrets.token_urlsafe(16)
    url = authorization_url(credentials, state)
    logger.info("Open this URL to authorise deadwax, if a browser does not appear:\n%s", url)
    open_browser(url)

    received = await_callback(credentials.redirect_uri, timeout)
    if not received:
        raise CredentialsError(
            f"no callback reached {credentials.redirect_uri} within {timeout:.0f}s; "
            "the authorisation was never completed"
        )
    if received.get("state") != state:
        raise CredentialsError("the authorisation callback carried the wrong state; aborting")
    if "error" in received:
        raise CredentialsError(f"Spotify refused the authorisation: {received['error']}")
    code = received.get("code")
    if not code:
        raise CredentialsError(f"no authorisation code arrived at {credentials.redirect_uri}")
    return exchange_code(credentials, code, transport)


def exchange_code(credentials: Credentials, code: str, transport: Transport) -> str:
    payload = transport.request(
        "POST",
        TOKEN_URL,
        headers={"Authorization": credentials.basic_auth},
        form={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": credentials.redirect_uri,
        },
    )
    refresh_token = read_str(payload, "refresh_token")
    if refresh_token is None:
        raise CredentialsError("Spotify granted no refresh token; re-run the authorisation")
    return refresh_token


def await_callback(redirect_uri: str, timeout: float) -> dict[str, str]:
    """Serve the redirect URI until it is hit with a query, or the wait runs out."""
    parsed = urllib.parse.urlparse(redirect_uri)
    address = (parsed.hostname or "127.0.0.1", parsed.port or 80)
    received: dict[str, str] = {}
    deadline = time.monotonic() + timeout
    with http.server.HTTPServer(address, _callback_handler(received)) as server:
        server.timeout = POLL_INTERVAL_SECONDS
        logger.info("waiting for the Spotify callback on %s", redirect_uri)
        while not received and time.monotonic() < deadline:
            # A browser may ask for /favicon.ico first, which carries no query
            # and leaves `received` empty; keep serving until the real one lands.
            server.handle_request()
    return received


def _callback_handler(received: dict[str, str]) -> type[http.server.BaseHTTPRequestHandler]:
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802 — the name http.server dispatches on
            query = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            received.update({key: values[0] for key, values in query.items() if values})
            body = _LANDING_PAGE.encode()
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            logger.debug(format, *args)

    return Handler
