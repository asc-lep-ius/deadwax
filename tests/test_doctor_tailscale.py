"""``deadwax doctor`` on the Tailscale node ``request --serve`` is reached through (#145).

Each read answers with a recording from ``tests/fixtures/tailscale/`` through the
fake runner in ``tests/doctor_world.py``; nothing here asks a real ``tailscale``.
"""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING

import pytest
from doctor_world import free_port

from deadwax.cli import main
from deadwax.doctor import tailscale
from deadwax.doctor.checks import Level

if TYPE_CHECKING:
    from doctor_world import World


def test_funnel_on_the_request_port_fails(
    world: World, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    world.tools.tailscale["serve"] = "funnel"
    world.install(monkeypatch)

    code = main(["doctor"])

    failed = [line for line in capsys.readouterr().out.splitlines() if line.startswith("fail")]
    assert code == 1
    assert len(failed) == 1
    assert "the request server must never be behind Funnel" in failed[0]
    assert "tailscale funnel --https=8443 off" in failed[0]
    assert world.finding("tailscale serve").level == Level.OK


def test_funnel_on_another_port_is_not_the_request_servers(world: World) -> None:
    world.tools.tailscale["serve"] = "funnel"
    # Funnel is on for 8443; the recorded 8444 forwards to 8445, made the request port here.
    probe = replace(world.probe(), request_port=8445)

    served, funnel = tailscale.serve(probe)

    assert (served.level, funnel.level) == (Level.OK, Level.OK)
    assert "port 8444" in served.detail


def test_a_tcp_forward_and_a_foreground_funnel_are_read(world: World) -> None:
    world.tools.tailscale["serve"] = "foreground"

    served = world.finding("tailscale serve")
    funnel = world.finding("tailscale funnel")

    assert (served.level, served.detail.split(" forwards")[0]) == (Level.OK, "port 443, 8443")
    assert funnel.level == Level.FAIL
    assert "port 8443:" in funnel.detail


def test_nothing_served_where_no_request_server_runs_is_skipped(world: World) -> None:
    world.port = world.tools.port = free_port()
    world.tools.tailscale["serve"] = "none"

    found = world.finding("tailscale serve")

    assert found.level == Level.SKIPPED
    assert "docker compose exec request deadwax doctor" in found.fix
    assert all(f.level != Level.FAIL for f in world.findings())


def test_a_reply_doctor_cannot_read_warns_without_blaming_the_socket(world: World) -> None:
    world.tools.tailscale["prefs"] = "text"

    found = world.finding("tailscale exit node")

    assert found.level == Level.WARN
    assert "did not print JSON" in found.detail
    assert "tailscale version" in found.fix
    assert "socket" not in found.fix


def test_nothing_served_to_the_request_port_fails(world: World) -> None:
    world.tools.tailscale["serve"] = "none"

    found = world.finding("tailscale serve")

    assert found.level == Level.FAIL
    assert f"tailscale serve --bg --https=8443 http://127.0.0.1:{world.port}" in found.fix
    assert not [f for f in world.findings() if f.check == "tailscale funnel"]


@pytest.mark.parametrize(
    ("enabled", "feature"),
    [
        ("[features]\nbooks = false\nspotify-api = false\nversions = false\n", "phone"),
        ("[features]\nphone = false\nbooks = false\nspotify-api = false\n", "download"),
    ],
)
def test_an_exit_node_in_use_fails(world: World, enabled: str, feature: str) -> None:
    world.switch_off(enabled)
    world.tools.tailscale["status"] = "exit-node"

    found = world.finding("tailscale exit node")

    assert (found.feature, found.level) == (feature, Level.FAIL)
    assert "YouTube traffic must not leave through a VPN exit" in found.detail
    assert "mullvad" in found.detail
    assert "--exit-node=" in found.fix


def test_an_exit_node_chosen_but_not_connected_fails(world: World) -> None:
    world.tools.tailscale["prefs"] = "exit-node"

    found = world.finding("tailscale exit node")

    assert found.level == Level.FAIL
    assert "not connected yet" in found.detail
    assert "YouTube traffic must not leave through a VPN exit" in found.detail


def test_the_exit_node_is_not_checked_without_phone_or_download(world: World) -> None:
    world.switch_off("[features]\nphone = false\ndownload = false\n")
    world.tools.tailscale["status"] = "exit-node"

    checked = {f.check for f in world.findings()}

    assert not {c for c in checked if c.startswith("tailscale")}


def test_no_tailscale_cli_is_skipped_naming_the_request_container(world: World) -> None:
    world.missing_tools = {"tailscale"}

    findings = [f for f in world.findings() if f.check.startswith("tailscale")]

    assert {f.check for f in findings} == {
        "tailscale serve",
        "tailscale funnel",
        "tailscale exit node",
    }
    assert all(f.level == Level.SKIPPED for f in findings)
    assert all("docker compose exec request deadwax doctor" in f.fix for f in findings)
    assert not [call for call in world.tools.calls if call[0] == "tailscale"]


def test_no_tailscaled_behind_the_socket_warns_naming_the_mount(world: World) -> None:
    world.tools.tailscaled_down = True

    findings = [f for f in world.findings() if f.check.startswith("tailscale")]

    assert len(findings) == 3
    assert all(f.level == Level.WARN for f in findings)
    assert all("mounts the tailscale sidecar's socket" in f.fix for f in findings)
