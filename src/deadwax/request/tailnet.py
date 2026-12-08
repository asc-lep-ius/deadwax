"""Where the phone reaches ``request --serve``, and showing it a pairing link (#146).

``REQUEST_PUBLIC_URL`` wins when it is set. Otherwise the address is read off
the node: ``tailscale status --json`` names the machine (``Self.DNSName``), and
``tailscale serve status --json`` names the port it forwards to the request
server — read, never guessed, so a pairing link never points at the wrong
port. Both are local reads of the node's own state; nothing here changes it.
Under compose the CLI reaches the sidecar's daemon through the socket mounted
into the request container (#129, #145).

The phone pairs over HTTPS only: ``tailscale serve --https`` is what sets the
identity headers the server trusts, and a plain-HTTP or raw TCP forward is
refused here rather than handed to the phone.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import urlsplit

from deadwax.acquire.processes import ToolUnavailableError
from deadwax.request.cli import PUBLIC_URL_VARIABLE

if TYPE_CHECKING:
    from collections.abc import Callable

    from deadwax.acquire.processes import Runner

#: What a public URL looks like, shown wherever one is asked for.
EXPECTED_FORM = "https://<machine>.<tailnet>.ts.net:<port>"
TAILSCALE = "tailscale"
QRENCODE = "qrencode"
STATUS = (TAILSCALE, "status", "--json")
SERVE_STATUS = (TAILSCALE, "serve", "status", "--json")
TIMEOUT_SECONDS = 30.0
LOOPBACK = frozenset({"127.0.0.1", "localhost", "::1"})
HTTPS_PORT = 443
#: Turning HTTPS on is a tailnet-wide switch only the admin console flips.
HTTPS_FIX = (
    "turn on HTTPS certificates in the Tailscale admin console (DNS, HTTPS Certificates), "
    "then run 'tailscale serve --bg --https=8443 http://127.0.0.1:{port}'"
)


class UnknownAddressError(Exception):
    """The server's tailnet URL could not be worked out; the message says what to do."""


def public_url(configured: str, *, port: int, runner: Runner, which: Callable[[str], Any]) -> str:
    """``https://<host>[:<port>]`` the phone reaches the request server at, with no slash.

    ``configured`` is ``REQUEST_PUBLIC_URL``'s value, empty when unset; ``port``
    is the loopback port ``request --serve`` listens on.
    """
    if configured:
        return _configured(configured)
    if which(TAILSCALE) is None:
        raise UnknownAddressError(
            f"{PUBLIC_URL_VARIABLE} is not set and the tailscale CLI is not on PATH here, so "
            f"the address the phone reaches the server at is unknown. Set {PUBLIC_URL_VARIABLE} "
            f"to {EXPECTED_FORM}, or under compose run "
            "'docker compose exec request deadwax request --pair'"
        )
    host = _dns_name(_read(runner, STATUS))
    return f"https://{host}{_served_port(_read(runner, SERVE_STATUS), port)}"


def qr_code(text: str, *, runner: Runner, which: Callable[[str], Any]) -> str | None:
    """``text`` as a terminal QR code from ``qrencode``, or ``None`` where there is none."""
    if which(QRENCODE) is None:
        return None
    try:
        result = runner.run([QRENCODE, "-t", "ansiutf8", text], timeout=TIMEOUT_SECONDS)
    except ToolUnavailableError:
        return None
    return result.stdout if result.ok and result.stdout.strip() else None


def _configured(value: str) -> str:
    refusal = UnknownAddressError(
        f"{PUBLIC_URL_VARIABLE}={value} is not the address the phone reaches the server at: "
        f"it takes the form {EXPECTED_FORM}, HTTPS and no path"
    )
    try:
        parts = urlsplit(value.strip())
        parts.port  # noqa: B018 - raises on a port that is not a number
    except ValueError as exc:
        raise refusal from exc
    if parts.scheme != "https" or not parts.hostname or parts.query or parts.fragment:
        raise refusal
    if parts.path not in ("", "/") or "@" in parts.netloc:
        raise refusal
    return f"https://{parts.netloc}"


def _read(runner: Runner, argv: tuple[str, ...]) -> dict[str, Any]:
    command = " ".join(argv)
    fallback = f"or set {PUBLIC_URL_VARIABLE} to {EXPECTED_FORM}"
    try:
        result = runner.run(list(argv), timeout=TIMEOUT_SECONDS)
    except ToolUnavailableError as exc:
        raise UnknownAddressError(f"{exc}; {fallback}") from exc
    if not result.ok:
        raise UnknownAddressError(
            f"'{command}' said {result.last_line or 'nothing'!r}: start tailscaled here, or under "
            f"compose mount the tailscale sidecar's socket into the request container; {fallback}"
        )
    try:
        answer: Any = json.loads(result.stdout or "{}")
    except ValueError as exc:
        raise UnknownAddressError(f"'{command}' did not print JSON: {exc}; {fallback}") from exc
    if not isinstance(answer, dict):
        raise UnknownAddressError(f"'{command}' did not print a JSON object; {fallback}")
    return cast("dict[str, Any]", answer)


def _dns_name(status: dict[str, Any]) -> str:
    name = _mapping(status.get("Self")).get("DNSName")
    host = name.rstrip(".") if isinstance(name, str) else ""
    if not host:
        raise UnknownAddressError(
            f"tailscale reports no DNS name for this machine (is MagicDNS on?); set "
            f"{PUBLIC_URL_VARIABLE} to {EXPECTED_FORM}"
        )
    return host


def _served_port(config: dict[str, Any], port: int) -> str:
    """``:<port>`` serve forwards over HTTPS to the request server, ``""`` for 443."""
    secure, plain = _forwards(config, port)
    if secure:
        chosen = min(secure)
        return "" if chosen == HTTPS_PORT else f":{chosen}"
    if plain:
        shown = ", ".join(str(each) for each in sorted(plain))
        raise UnknownAddressError(
            f"tailscale serve forwards port {shown} to the request server without HTTPS, which "
            f"the phone cannot pair over: {HTTPS_FIX.format(port=port)}"
        )
    raise UnknownAddressError(
        f"tailscale serve forwards nothing to 127.0.0.1:{port}, so the phone cannot reach the "
        f"request server: run 'tailscale serve --bg --https=8443 http://127.0.0.1:{port}' "
        f"(HTTPS certificates must be on in the Tailscale admin console), or set "
        f"{PUBLIC_URL_VARIABLE} to {EXPECTED_FORM}"
    )


def _forwards(config: dict[str, Any], port: int) -> tuple[set[int], set[int]]:
    """The tailnet ports forwarding to the request server, over HTTPS and otherwise."""
    secure: set[int] = set()
    plain: set[int] = set()
    foreground = [_mapping(value) for value in _mapping(config.get("Foreground")).values()]
    for each in (config, *foreground):
        tcp = _mapping(each.get("TCP"))
        for host_port, web in _mapping(each.get("Web")).items():
            handlers = _mapping(_mapping(web).get("Handlers")).values()
            listen = str(host_port).rsplit(":", 1)[-1]
            if not listen.isdigit() or not any(
                _targets(_mapping(handler).get("Proxy"), port) for handler in handlers
            ):
                continue
            https = _mapping(tcp.get(listen)).get("HTTPS") is True
            (secure if https else plain).add(int(listen))
        for listen, forward in tcp.items():
            if str(listen).isdigit() and _targets(_mapping(forward).get("TCPForward"), port):
                plain.add(int(listen))
    return secure, plain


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


def _mapping(value: object) -> dict[str, Any]:
    return cast("dict[str, Any]", value) if isinstance(value, dict) else {}
