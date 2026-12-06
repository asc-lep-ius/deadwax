"""Credentials for the Spotify Web API, and the token grant that uses them.

Reading liked songs and private playlists is user-scoped, so client credentials
alone are not enough: a snapshot runs on an OAuth refresh token, obtained once
by :mod:`deadwax.snapshot.authorize` and stored alongside the client pair.

Nothing here has a default that is a secret. Values come from ``secrets/.env``,
which is gitignored and mode 600, falling back to the process environment for
anything the file leaves unset.
"""

from __future__ import annotations

import base64
import logging
import os
from dataclasses import dataclass
from typing import TYPE_CHECKING

from deadwax.home import read_env_file
from deadwax.snapshot.jsonread import read_str

if TYPE_CHECKING:
    from pathlib import Path

    from deadwax.snapshot.transport import Transport

TOKEN_URL = "https://accounts.spotify.com/api/token"

#: Matches secrets/.env.example. A loopback redirect is not a secret, and a
#: default that works out of the box is worth carrying; a key never is.
DEFAULT_REDIRECT_URI = "http://127.0.0.1:8888/callback"

#: Exactly what a snapshot reads, and nothing that could write.
SCOPES = ("playlist-read-private", "playlist-read-collaborative", "user-library-read")

logger = logging.getLogger(__name__)


class CredentialsError(Exception):
    """The credentials needed for a snapshot are missing or unusable."""


@dataclass(frozen=True)
class Credentials:
    """The Spotify application, plus the user grant that makes it useful."""

    client_id: str
    client_secret: str
    redirect_uri: str
    refresh_token: str | None

    @property
    def basic_auth(self) -> str:
        pair = f"{self.client_id}:{self.client_secret}".encode()
        return f"Basic {base64.b64encode(pair).decode()}"


def load_credentials(path: Path, environment: dict[str, str] | None = None) -> Credentials:
    """Read credentials, preferring the file and falling back to the environment.

    The file wins: an exported variable left over from another shell silently
    shadowing the documented home of these values is a bad afternoon.
    """
    ambient = environment if environment is not None else dict(os.environ)
    values = {**ambient, **read_env_file(path)}
    missing = [key for key in ("SPOTIFY_CLIENT_ID", "SPOTIFY_CLIENT_SECRET") if not values.get(key)]
    if missing:
        raise CredentialsError(
            f"{', '.join(missing)} {'is' if len(missing) == 1 else 'are'} unset. "
            f"Copy secrets/.env.example to {path} "
            "(chmod 600) and fill in the pair from developer.spotify.com/dashboard."
        )
    return Credentials(
        client_id=values["SPOTIFY_CLIENT_ID"],
        client_secret=values["SPOTIFY_CLIENT_SECRET"],
        redirect_uri=values.get("SPOTIFY_REDIRECT_URI") or DEFAULT_REDIRECT_URI,
        refresh_token=values.get("SPOTIFY_REFRESH_TOKEN") or None,
    )


def access_token(credentials: Credentials, transport: Transport) -> str:
    """Exchange the stored refresh token for a short-lived access token."""
    if credentials.refresh_token is None:
        raise CredentialsError(
            "SPOTIFY_REFRESH_TOKEN is unset. Run 'deadwax snapshot --authorize' once "
            "to grant this app read access to your library, then store the token it prints."
        )
    payload = transport.request(
        "POST",
        TOKEN_URL,
        headers={"Authorization": credentials.basic_auth},
        form={"grant_type": "refresh_token", "refresh_token": credentials.refresh_token},
    )
    token = read_str(payload, "access_token")
    if token is None:
        raise CredentialsError("Spotify returned no access token for the stored refresh token")
    return token
