"""Credentials, the refresh grant, and the one-time browser authorisation."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

import pytest
from conftest import TOKEN_PATH, RecordedTransport, recorded

from deadwax.cli import main
from deadwax.command import EXIT_OK
from deadwax.snapshot import authorize as authorize_module
from deadwax.snapshot import transport as transport_module
from deadwax.snapshot.auth import Credentials, CredentialsError, access_token, load_credentials
from deadwax.snapshot.auth import read_env_file as read_env

if TYPE_CHECKING:
    from pathlib import Path

CREDENTIALS = Credentials(
    client_id="test-client-id",
    client_secret="test-client-secret",
    redirect_uri="http://127.0.0.1:8888/callback",
    refresh_token="test-refresh-token",
)


def token_transport() -> RecordedTransport:
    return RecordedTransport({TOKEN_PATH: [recorded("token")]})


def test_env_file_parsing_tolerates_comments_exports_and_quotes(tmp_path: Path) -> None:
    path = tmp_path / "env"
    path.write_text(
        "# a comment\n"
        "\n"
        "SPOTIFY_CLIENT_ID=plain\n"
        "export SPOTIFY_CLIENT_SECRET='quoted'\n"
        'SPOTIFY_REDIRECT_URI="http://127.0.0.1:9999/callback"\n'
        "MALFORMED\n",
        encoding="utf-8",
    )

    assert read_env(path) == {
        "SPOTIFY_CLIENT_ID": "plain",
        "SPOTIFY_CLIENT_SECRET": "quoted",
        "SPOTIFY_REDIRECT_URI": "http://127.0.0.1:9999/callback",
    }


def test_an_absent_env_file_is_not_an_error_by_itself(tmp_path: Path) -> None:
    assert read_env(tmp_path / "absent") == {}


def test_a_world_readable_credentials_file_is_called_out(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    path = tmp_path / "env"
    path.write_text("SPOTIFY_CLIENT_ID=x\n", encoding="utf-8")
    path.chmod(0o644)

    read_env(path)

    assert "credentials belong at 600" in caplog.text


def test_the_file_wins_over_a_stale_exported_variable(env_file: Path) -> None:
    """A leftover export silently shadowing secrets/.env is a bad afternoon."""
    credentials = load_credentials(env_file, {"SPOTIFY_CLIENT_ID": "from-the-environment"})

    assert credentials.client_id == "test-client-id"


def test_the_environment_still_fills_gaps_the_file_leaves(env_file: Path) -> None:
    credentials = load_credentials(env_file, {"SPOTIFY_REDIRECT_URI": "http://127.0.0.1:9/cb"})

    assert credentials.redirect_uri == "http://127.0.0.1:9/cb"


def test_missing_client_credentials_name_the_variable_and_the_file(tmp_path: Path) -> None:
    with pytest.raises(CredentialsError, match="SPOTIFY_CLIENT_ID, SPOTIFY_CLIENT_SECRET"):
        load_credentials(tmp_path / "absent", {})


def test_a_missing_refresh_token_points_at_the_authorisation_command() -> None:
    without_grant = Credentials("id", "secret", "http://127.0.0.1:8888/callback", None)

    with pytest.raises(CredentialsError, match="--authorize"):
        access_token(without_grant, token_transport())


def test_the_refresh_grant_is_posted_with_basic_auth() -> None:
    api = token_transport()

    token = access_token(CREDENTIALS, api)

    assert token == "BQC-recorded-access-token"
    assert api.sent[0].form == {
        "grant_type": "refresh_token",
        "refresh_token": "test-refresh-token",
    }
    # base64 of "test-client-id:test-client-secret"
    assert (
        api.sent[0].headers["Authorization"] == "Basic dGVzdC1jbGllbnQtaWQ6dGVzdC1jbGllbnQtc2VjcmV0"
    )


def test_a_grant_that_returns_no_token_is_an_error_not_an_empty_string() -> None:
    api = RecordedTransport({TOKEN_PATH: [{"token_type": "Bearer"}]})

    with pytest.raises(CredentialsError, match="no access token"):
        access_token(CREDENTIALS, api)


def test_the_authorisation_url_asks_for_exactly_the_read_scopes() -> None:
    url = authorize_module.authorization_url(CREDENTIALS, state="opaque-state")

    assert url.startswith("https://accounts.spotify.com/authorize?")
    assert "scope=playlist-read-private+playlist-read-collaborative+user-library-read" in url
    assert "state=opaque-state" in url
    assert "response_type=code" in url


def test_a_callback_that_never_arrives_is_a_timeout_not_a_wrong_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Closing the tab must not be reported as something that reads like an attack."""

    def timed_out(redirect_uri: str, timeout: float) -> dict[str, str]:
        del redirect_uri, timeout
        return {}

    monkeypatch.setattr(authorize_module, "await_callback", timed_out)

    with pytest.raises(CredentialsError, match="never completed"):
        authorize_module.authorize(CREDENTIALS, token_transport(), open_browser=lambda url: True)


def test_a_callback_with_the_wrong_state_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    """Without this check, anything that can reach the loopback port can plant a code."""

    def callback(redirect_uri: str, timeout: float) -> dict[str, str]:
        del redirect_uri, timeout
        return {"code": "planted", "state": "not-the-one-we-sent"}

    monkeypatch.setattr(authorize_module, "await_callback", callback)

    with pytest.raises(CredentialsError, match="wrong state"):
        authorize_module.authorize(CREDENTIALS, token_transport(), open_browser=lambda url: True)


def test_a_refused_consent_is_reported_as_such(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, str] = {}

    def callback(redirect_uri: str, timeout: float) -> dict[str, str]:
        del redirect_uri, timeout
        return {"error": "access_denied", "state": captured["state"]}

    monkeypatch.setattr(authorize_module, "await_callback", callback)

    def remember(url: str) -> bool:
        captured["state"] = url.rpartition("state=")[2]
        return True

    with pytest.raises(CredentialsError, match="access_denied"):
        authorize_module.authorize(CREDENTIALS, token_transport(), open_browser=remember)


def test_exchanging_a_code_yields_the_refresh_token_to_store() -> None:
    api = RecordedTransport({TOKEN_PATH: [{"refresh_token": "AQD-new-refresh-token"}]})

    assert authorize_module.exchange_code(CREDENTIALS, "the-code", api) == "AQD-new-refresh-token"
    assert api.sent[0].form["grant_type"] == "authorization_code"
    assert api.sent[0].form["redirect_uri"] == CREDENTIALS.redirect_uri


def test_authorize_prints_the_token_rather_than_rewriting_secrets_env(
    monkeypatch: pytest.MonkeyPatch, env_file: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Clobbering the one mode-600 file in the repo is not a thing a tool should do."""
    caplog.set_level(logging.INFO)
    before = env_file.read_text(encoding="utf-8")
    monkeypatch.setattr(transport_module, "UrllibTransport", token_transport)

    def granted(*args: object, **kwargs: object) -> str:
        del args, kwargs
        return "AQD-new-refresh-token"

    monkeypatch.setattr(authorize_module, "authorize", granted)

    assert main(["snapshot", "--authorize", "--env-file", str(env_file)]) == EXIT_OK

    assert "AQD-new-refresh-token" in caplog.text
    assert env_file.read_text(encoding="utf-8") == before
