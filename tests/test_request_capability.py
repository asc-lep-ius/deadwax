"""#46: the owner's tagged phone is recognised by a tailnet app capability.

``tailscale serve`` sends no ``Tailscale-User-Login`` for a tagged device, and
every device the owner has is tagged. With ``--accept-app-caps`` it forwards the
capabilities the tailnet policy grants the device instead, as JSON in
``Tailscale-App-Capabilities``, and strips a copy a client sent. Every phone in
this module's fixture is served with both the owner's login and the
capability configured.
"""

from __future__ import annotations

import json
import logging
from typing import TYPE_CHECKING

import pytest
from conftest import TEST_CONTACT
from request_phone import FRIEND_LOGIN, OWNER_CAPABILITY, OWNER_LOGIN, TOKEN_LINE
from test_request_acceptance import ADD_TEARDROP
from test_request_server import request_command

from deadwax import container
from deadwax.command import EXIT_FAILURE, EXIT_OK
from deadwax.request import server as server_module
from deadwax.request.server import CAPABILITIES_HEADER, App, Server, holds

if TYPE_CHECKING:
    from pathlib import Path

    from request_phone import Answer, Phone

#: What serve forwards for the owner's phone: the capability, with what the policy gave it.
GRANTED = json.dumps({OWNER_CAPABILITY: [{"role": "owner"}]})


@pytest.fixture
def owner_capability() -> str:
    return OWNER_CAPABILITY


def from_device(phone: Phone, method: str, target: str, capabilities: str | None) -> Answer:
    """A request as serve passes on a tagged device's: no login, maybe capabilities."""
    headers = {"Content-Type": "application/json"}
    if capabilities is not None:
        headers[CAPABILITIES_HEADER] = capabilities
    body = json.dumps(ADD_TEARDROP).encode() if method == "POST" else b""
    return phone.call(method, target, login=None, body=body, headers=headers)


# --- Scenario: the owner's tagged phone adds a song ------------------------------


def test_the_owners_tagged_phone_searches_and_adds_a_song(phone: Phone) -> None:
    before = phone.commits()

    assert from_device(phone, "GET", "/search?q=teardrop+massive+attack", GRANTED).status == 200
    added = from_device(phone, "POST", "/add", GRANTED)

    assert added.status == 200
    assert added.body["added"] is True
    assert phone.commits() == ["chore(manifests): chill +1 requested", *before]
    body = phone.git("show", "--no-patch", "--format=%b", "HEAD")
    assert f"Requested by the device holding {OWNER_CAPABILITY}:" in body


# --- Scenario: another device is refused -----------------------------------------


@pytest.mark.parametrize(
    "capabilities",
    [None, json.dumps({"example.com/cap/something-else": [{}]}), "{}"],
    ids=["no header", "other capabilities only", "no capabilities"],
)
@pytest.mark.parametrize(
    ("method", "target"), [("GET", "/search?q=teardrop"), ("POST", "/add")], ids=["search", "add"]
)
def test_another_device_is_refused_and_nothing_is_asked_or_written(
    phone: Phone, method: str, target: str, capabilities: str | None
) -> None:
    before = phone.commits()

    refused = from_device(phone, method, target, capabilities)

    assert refused.status == 403
    assert OWNER_CAPABILITY in refused.body["error"]
    assert "--accept-app-caps" in refused.body["error"]
    assert phone.api.sent == []
    assert phone.commits() == before


def test_two_copies_of_the_header_are_not_the_owner(phone: Phone) -> None:
    connection = phone.connect()
    try:
        connection.putrequest("GET", "/playlists")
        connection.putheader(CAPABILITIES_HEADER, GRANTED)
        connection.putheader(CAPABILITIES_HEADER, "{}")
        connection.endheaders()
        assert connection.getresponse().status == 403
    finally:
        connection.close()


# --- Scenario: a malformed header is not the owner -------------------------------


@pytest.mark.parametrize(
    "capabilities",
    [
        "not json",
        json.dumps([OWNER_CAPABILITY]),
        json.dumps({OWNER_CAPABILITY: {"role": "owner"}}),
        json.dumps({OWNER_CAPABILITY: True}),
        json.dumps({OWNER_CAPABILITY: None}),
    ],
    ids=["not json", "a list", "an object value", "true", "null"],
)
def test_a_malformed_header_is_refused(phone: Phone, capabilities: str) -> None:
    assert from_device(phone, "GET", "/playlists", capabilities).status == 403


def test_holds_reads_the_capability_named_with_a_list_and_nothing_else() -> None:
    assert holds(GRANTED, OWNER_CAPABILITY)
    assert holds(json.dumps({OWNER_CAPABILITY: []}), OWNER_CAPABILITY)
    assert not holds(GRANTED, "example.com/cap/another")
    assert not holds(json.dumps({OWNER_CAPABILITY.upper(): [{}]}), OWNER_CAPABILITY)
    assert not holds("", OWNER_CAPABILITY)
    # Deeper than the parser recurses: refused, never raised out of the gate.
    assert not holds("[" * 100_000, OWNER_CAPABILITY)


# --- Scenario: the login path still works ----------------------------------------


def test_the_owners_login_still_adds_and_is_named_in_the_commit(phone: Phone) -> None:
    added = phone.post("/add", ADD_TEARDROP)

    assert added.status == 200
    body = phone.git("show", "--no-patch", "--format=%b", "HEAD")
    assert f"Requested by {OWNER_LOGIN}:" in body


def test_another_login_holding_no_capability_is_refused_by_name(phone: Phone) -> None:
    refused = phone.get("/playlists", login=FRIEND_LOGIN)

    assert refused.status == 403
    assert FRIEND_LOGIN in refused.body["error"]


# --- Scenario: what the command starts with --------------------------------------


@pytest.mark.parametrize("in_container", [False, True])
def test_the_command_starts_with_the_capability_alone_and_says_how_to_serve_it(
    checkout: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    in_container: bool,
) -> None:
    # CI's tests run in a container, so both answers are given rather than found.
    monkeypatch.setattr(container, "detected", lambda: in_container)
    env_file = tmp_path / "capability.env"
    env_file.write_text(
        f"REQUEST_OWNER_CAPABILITY={OWNER_CAPABILITY}\nMUSICBRAINZ_CONTACT={TEST_CONTACT}\n"
        + TOKEN_LINE
    )
    env_file.chmod(0o600)

    class Stopped(Server):
        def __init__(self, app: App, port: int) -> None:
            super().__init__(app, 0)

        def serve_forever(self, poll_interval: float = 0.5) -> None:
            raise KeyboardInterrupt

    monkeypatch.setattr(server_module, "Server", Stopped)
    caplog.set_level(logging.INFO)

    assert request_command(checkout, env_file) == EXIT_OK

    if in_container:
        # The sidecar's docker/serve.json names the capability; the log still shows it.
        assert f"accepting the app capability {OWNER_CAPABILITY}" in caplog.text
        assert "tailscale serve" not in caplog.text
    else:
        assert f"--accept-app-caps={OWNER_CAPABILITY}" in caplog.text
    assert f"only the device holding {OWNER_CAPABILITY} may add songs" in caplog.text


def test_the_command_refuses_a_capability_tailscale_would_not_grant(
    checkout: Path, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    env_file = tmp_path / "bad-capability.env"
    env_file.write_text(
        f"REQUEST_OWNER_CAPABILITY=deadwax-request\nMUSICBRAINZ_CONTACT={TEST_CONTACT}\n"
    )
    env_file.chmod(0o600)

    assert request_command(checkout, env_file) == EXIT_FAILURE

    assert "domain-shaped" in caplog.text
