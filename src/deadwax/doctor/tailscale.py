"""The Tailscale node ``request --serve`` is reached through, read and never changed (#145).

``request --serve`` trusts its identity headers only because ``tailscale serve``
is the one way in, and ``request`` reads YouTube through the node's network. Two
toggles break those without an error: Funnel on the request port puts the server
on the public internet with no identity, and an exit node sends YouTube traffic
out through a VPN exit. These checks read ``tailscale serve status --json``,
``tailscale status --json`` and ``tailscale debug prefs``, all of them local
reads of the node's own state.

In the compose stack only sync and request mount the sidecar's socket; elsewhere
each check is skipped, naming one of those (#294).
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import urlsplit

from deadwax import container
from deadwax.acquire.processes import ToolUnavailableError
from deadwax.doctor.checks import (
    REQUEST_CONTAINER,
    SYNC_CONTAINER,
    TAILSCALE,
    TOOL_TIMEOUT_SECONDS,
    Finding,
    Level,
    Probe,
)

if TYPE_CHECKING:
    from deadwax.doctor.checks import Check

SERVE = "tailscale serve"
FUNNEL = "tailscale funnel"
EXIT_NODE = "tailscale exit node"
SERVE_STATUS = (TAILSCALE, "serve", "status", "--json")
STATUS = (TAILSCALE, "status", "--json")
#: Where an exit node chosen but not yet connected shows: the status has none yet.
PREFS = (TAILSCALE, "debug", "prefs")
LOOPBACK = frozenset({"127.0.0.1", "localhost", "::1"})
#: The preferences that name an exit node, connected or not.
EXIT_NODE_PREFS = ("ExitNodeID", "ExitNodeIP", "AutoExitNode")


class _Unread(Exception):
    """The node could not be asked: no CLI here, or no daemon behind its socket."""

    def __init__(self, level: Level, detail: str, fix: str) -> None:
        super().__init__(detail)
        self.level = level
        self.detail = detail
        self.fix = fix


def serve(probe: Probe) -> list[Finding]:
    """``tailscale serve`` forwards a port to the request server, and Funnel is off for it."""
    if _no_socket(probe):
        return [
            Finding(
                "phone",
                name,
                Level.SKIPPED,
                f"this container does not mount the tailscale sidecar's socket at "
                f"{container.TAILSCALE_SOCKET}",
                f"run where the socket is mounted: {REQUEST_CONTAINER}",
            )
            for name in (SERVE, FUNNEL)
        ]
    try:
        config = _read(probe, SERVE_STATUS)
    except _Unread as unread:
        return [
            Finding("phone", name, unread.level, unread.detail, unread.fix)
            for name in (SERVE, FUNNEL)
        ]
    target = f"127.0.0.1:{probe.request_port}"
    ports = _forwarded_ports(config, probe.request_port)
    if not ports:
        if _nothing_listens(probe, target):
            # As request_server says: this node is not the request server's.
            return [
                Finding(
                    "phone",
                    SERVE,
                    Level.SKIPPED,
                    f"nothing answers on {target} here, so this is not the request server's node",
                    f"run in the request container: {REQUEST_CONTAINER}",
                )
            ]
        return [
            Finding(
                "phone",
                SERVE,
                Level.FAIL,
                f"tailscale serve forwards nothing to {target}, so the phone cannot reach "
                "the request server",
                f"run 'tailscale serve --bg --https=8443 http://{target}' "
                "(with --accept-app-caps=<capability> if the phone is recognised by one)",
            )
        ]
    shown = ", ".join(sorted(ports))
    funnelled = sorted(ports & _funnel_ports(config))
    findings = [Finding("phone", SERVE, Level.OK, f"port {shown} forwards to {target}")]
    if funnelled:
        findings.append(
            Finding(
                "phone",
                FUNNEL,
                Level.FAIL,
                f"Funnel is on for port {', '.join(funnelled)}: the request server must never "
                "be behind Funnel, which puts it on the public internet and sends no identity",
                f"run 'tailscale funnel --https={funnelled[0]} off', and reach the server "
                "from the phone over the tailnet instead",
            )
        )
    else:
        findings.append(Finding("phone", FUNNEL, Level.OK, f"Funnel is off for port {shown}"))
    return findings


def exit_node_for(feature: str) -> Check:
    """The check that the node uses no exit node, reported under ``feature``."""

    def check(probe: Probe) -> list[Finding]:
        return [_exit_node(probe, feature)]

    return check


def _exit_node(probe: Probe, feature: str) -> Finding:
    if _no_socket(probe):
        return Finding(
            feature,
            EXIT_NODE,
            Level.SKIPPED,
            f"this container does not mount the tailscale sidecar's socket at "
            f"{container.TAILSCALE_SOCKET}, so the guard that YouTube traffic never leaves "
            "through a VPN exit is not verified here",
            f"run where the socket is mounted: {SYNC_CONTAINER}",
        )
    try:
        status = _read(probe, STATUS)
    except _Unread as unread:
        return Finding(feature, EXIT_NODE, unread.level, unread.detail, unread.fix)
    fix = (
        "run 'tailscale set --exit-node=' on this node: YouTube must not leave through a "
        "VPN exit, whose addresses it flags"
    )
    used = _exit_node_in_use(status)
    if used:
        return Finding(
            feature,
            EXIT_NODE,
            Level.FAIL,
            f"this node sends its traffic through the exit node {used}: YouTube traffic must "
            "not leave through a VPN exit",
            fix,
        )
    try:
        prefs = _read(probe, PREFS)
    except _Unread as unread:
        return Finding(
            feature,
            EXIT_NODE,
            Level.WARN,
            f"no exit node is in use, but whether one is chosen could not be read: {unread.detail}",
            unread.fix,
        )
    chosen = [f"{name} {prefs[name]}" for name in EXIT_NODE_PREFS if prefs.get(name)]
    if chosen:
        return Finding(
            feature,
            EXIT_NODE,
            Level.FAIL,
            f"an exit node is chosen ({', '.join(chosen)}), though not connected yet: "
            "YouTube traffic must not leave through a VPN exit",
            fix,
        )
    return Finding(feature, EXIT_NODE, Level.OK, "no exit node is in use or chosen")


def _no_socket(probe: Probe) -> bool:
    """Whether this is a container with no sidecar socket mounted, never the CLI's answer.

    A mounted socket folder whose socket is gone is a sidecar that is down, which
    still warns: sync and request must never skip the exit node quietly.
    """
    socket = container.TAILSCALE_SOCKET
    return probe.in_container and not probe.exists(socket) and not probe.mounted(socket.parent)


def _nothing_listens(probe: Probe, target: str) -> bool:
    """Whether the request port is closed here. Any answer, a refusal included, is a server."""
    try:
        probe.loopback(f"http://{target}/playlists", {})
    except ConnectionRefusedError:
        return True
    except OSError:
        return False
    return False


def _read(probe: Probe, argv: tuple[str, ...]) -> dict[str, Any]:
    if probe.which(TAILSCALE) is None:
        raise _Unread(
            Level.SKIPPED,
            "the tailscale CLI is not on PATH here",
            f"run in the request container: {REQUEST_CONTAINER}, which has the tailscale "
            "CLI and the sidecar's socket mounted; or install tailscale on this machine",
        )
    command = " ".join(argv)
    try:
        result = probe.runner.run(list(argv), timeout=TOOL_TIMEOUT_SECONDS)
    except ToolUnavailableError as exc:
        raise _Unread(
            Level.SKIPPED, str(exc), f"run in the request container: {REQUEST_CONTAINER}"
        ) from exc
    socket_fix = (
        "start tailscaled on this machine; under compose, run in the request container "
        f"({REQUEST_CONTAINER}) and check the compose file mounts the tailscale sidecar's "
        "socket into it"
    )
    if not result.ok:
        said = result.last_line or "nothing"
        raise _Unread(Level.WARN, f"'{command}' said {said!r}", socket_fix)
    # tailscaled answered, so the socket is fine: this tailscale prints it differently.
    shape_fix = (
        f"this tailscale answers '{command}' in a shape doctor does not read; "
        "report it with 'tailscale version'"
    )
    try:
        answer = json.loads(result.stdout or "{}")
    except ValueError as exc:
        raise _Unread(Level.WARN, f"'{command}' did not print JSON: {exc}", shape_fix) from exc
    if not isinstance(answer, dict):
        raise _Unread(Level.WARN, f"'{command}' did not print a JSON object", shape_fix)
    return cast("dict[str, Any]", answer)


def _configs(config: dict[str, Any]) -> list[dict[str, Any]]:
    """The serve config, and those a foreground ``tailscale serve`` session holds beside it."""
    nested = [
        _mapping(value)
        for key in ("Foreground", "Services")
        for value in _mapping(config.get(key)).values()
    ]
    return [config, *nested]


def _forwarded_ports(config: dict[str, Any], port: int) -> set[str]:
    """Each tailnet port that ``tailscale serve`` forwards to the request server."""
    ports: set[str] = set()
    for each in _configs(config):
        for host_port, web in _mapping(each.get("Web")).items():
            handlers = _mapping(_mapping(web).get("Handlers")).values()
            if any(_targets(_mapping(handler).get("Proxy"), port) for handler in handlers):
                ports.add(str(host_port).rsplit(":", 1)[-1])
        for listen, tcp in _mapping(each.get("TCP")).items():
            if _targets(_mapping(tcp).get("TCPForward"), port):
                ports.add(str(listen))
    return ports


def _funnel_ports(config: dict[str, Any]) -> set[str]:
    return {
        str(host_port).rsplit(":", 1)[-1]
        for each in _configs(config)
        for host_port, on in _mapping(each.get("AllowFunnel")).items()
        if on is True
    }


def _targets(proxy: object, port: int) -> bool:
    """Whether a serve target (``http://127.0.0.1:8790``, ``localhost:8790``, ``8790``) is ours."""
    if not isinstance(proxy, str) or not proxy:
        return False
    if proxy.isdigit():
        return int(proxy) == port
    try:
        parts = urlsplit(proxy if "://" in proxy else f"tcp://{proxy}")
        return parts.hostname in LOOPBACK and parts.port == port
    except ValueError:
        return False


def _exit_node_in_use(status: dict[str, Any]) -> str:
    """The exit node the status says is in use, by name where a peer gives one; else ``""``."""
    for peer in _mapping(status.get("Peer")).values():
        if _mapping(peer).get("ExitNode") is True:
            return str(peer.get("HostName") or peer.get("DNSName") or "a peer")
    exit_status = _mapping(status.get("ExitNodeStatus"))
    if exit_status:
        return str(exit_status.get("ID") or "a peer")
    return ""


def _mapping(value: object) -> dict[str, Any]:
    return cast("dict[str, Any]", value) if isinstance(value, dict) else {}
