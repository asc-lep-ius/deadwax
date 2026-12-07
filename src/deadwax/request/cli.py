"""CLI wiring for the ``request`` module.

Module imports stay inside :func:`run`: the shell imports every ``cli.py``
eagerly to build ``--help``, so anything imported at module scope here is
imported even when the user asked about a different subcommand entirely.
"""

from __future__ import annotations

import argparse
import logging
import re
import secrets
import signal
import sys
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING

from deadwax import home, links
from deadwax.command import EXIT_FAILURE, EXIT_OK, Command

if TYPE_CHECKING:
    from collections.abc import Generator
    from types import FrameType

    from deadwax.features import Features
    from deadwax.request.server import Server

#: Where ``tailscale serve`` is pointed. Any free port; this one is unremarkable.
DEFAULT_PORT = 8790

#: The Tailscale login allowed to add songs. Configuration, not a secret.
OWNER_VARIABLE = "REQUEST_OWNER_LOGIN"
#: The tailnet app capability the owner's tagged phone holds: what recognises a
#: device serve sends no login for. Configuration, not a secret.
CAPABILITY_VARIABLE = "REQUEST_OWNER_CAPABILITY"
#: Tailscale takes only domain-shaped capability names: ``example.com/cap/name``.
CAPABILITY_PATTERN = re.compile(r"[a-z0-9-]+(\.[a-z0-9-]+)+/\S+")
CONTACT_VARIABLE = "MUSICBRAINZ_CONTACT"
#: The most videos a YouTube playlist pasted on the phone may hold to be imported.
PLAYLIST_MAX_VARIABLE = "REQUEST_PLAYLIST_MAX"
#: The largest book shared from the phone the server takes, as a size: ``2GB``.
UPLOAD_MAX_VARIABLE = "REQUEST_UPLOAD_MAX_BYTES"
#: The install's own secret, which every request must also carry (#128).
TOKEN_VARIABLE = "REQUEST_TOKEN"
#: What ``--new-token`` writes: 32 random bytes, URL-safe base64, 43 characters.
TOKEN_BYTES = 32
#: A token at least as strong as ``--new-token`` makes, and nothing a header mangles.
TOKEN_PATTERN = re.compile(r"[A-Za-z0-9_-]{43,}")

#: The address the phone reaches the server at, where tailscale cannot say (#146).
PUBLIC_URL_VARIABLE = "REQUEST_PUBLIC_URL"

#: Ctrl-C, a kill, and tmux closing the pane: each stops the server once the
#: requests in flight have answered, so an add is never cut off mid-commit.
STOP_SIGNALS = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)

logger = logging.getLogger(__name__)


def configure(parser: argparse.ArgumentParser) -> None:
    """Declare this subcommand's arguments."""
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument(
        "--serve",
        action="store_true",
        help="serve the search, the playlists and the add on 127.0.0.1, for 'tailscale serve' "
        f"to put on the tailnet. Loopback only, by design: see {links.PHONE}",
    )
    action.add_argument(
        "--new-token",
        action="store_true",
        help=f"write a new {TOKEN_VARIABLE} into the env file, replacing any there; the server "
        "uses it from its next start",
    )
    action.add_argument(
        "--pair",
        action="store_true",
        help="make a one-time pairing code and show the link that hands the phone its "
        "shortcut, as a QR code when qrencode is installed",
    )
    parser.add_argument(
        "--port",
        type=_port,
        default=DEFAULT_PORT,
        metavar="PORT",
        help=f"the loopback port to listen on (default: {DEFAULT_PORT})",
    )
    parser.add_argument(
        "--manifest-dir",
        type=Path,
        default=home.path(home.MANIFESTS),
        metavar="DIR",
        help="the manifests songs are added to (default: %(default)s)",
    )
    parser.add_argument(
        "--env-file",
        type=Path,
        default=home.env_file(),
        metavar="FILE",
        help=f"where {OWNER_VARIABLE}, {CAPABILITY_VARIABLE}, {TOKEN_VARIABLE}, "
        f"{CONTACT_VARIABLE}, {PLAYLIST_MAX_VARIABLE}, {UPLOAD_MAX_VARIABLE} and "
        f"{PUBLIC_URL_VARIABLE} are read from "
        "(default: %(default)s)",
    )
    parser.add_argument(
        "--state-dir",
        type=Path,
        default=home.path(home.SYNC_STATE),
        metavar="DIR",
        help="the sync's state directory, whose record of plays orders the playlists, and "
        "where an imported playlist is noted for sync --watch to create "
        "(default: %(default)s)",
    )


def run(args: argparse.Namespace) -> int:
    """Execute the subcommand, returning a process exit code."""
    if args.new_token:
        return _new_token(args.env_file)
    if args.pair:
        return _pair(args)
    server = _server(args)
    if server is None:
        return EXIT_FAILURE
    logger.info("%s", _serving(args.manifest_dir, server))
    with _stopped_by_signals():
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            logger.info("stopping once the requests in flight have answered")
        finally:
            server.server_close()
    logger.info("stopped")
    return EXIT_OK


def _serving(manifest_dir: Path, server: Server) -> str:
    """The start line: where it listens, and how it reaches the tailnet but never Funnel."""
    from deadwax import container

    host, port = server.server_address[:2]
    address = f"http://{host}:{port}"
    capability = server.app.capability
    if container.detected():
        # In the compose stack the phone profile's sidecar forwards to it: a second,
        # hand-made serve config would conflict with docker/serve.json's (#288).
        held = f", accepting the app capability {capability}" if capability else ""
        return (
            f"serving {manifest_dir} on {address} for the phone profile's tailscale sidecar, "
            f"which docker/serve.json sets to forward :8443 here{held}, and never with Funnel."
        )
    accept = f" --accept-app-caps={capability}" if capability else ""
    return (
        f"serving {manifest_dir} on {address}. Put it on the tailnet with "
        f"'tailscale serve --bg --https=8443{accept} {address}', and never with Funnel."
    )


def _server(args: argparse.Namespace) -> Server | None:
    """The server, bound and ready, or ``None`` having logged why it cannot be."""
    from deadwax.request import deezer
    from deadwax.request.search import MUSICBRAINZ_BUSY_RETRIES
    from deadwax.request.server import DEFAULT_PLAYLIST_MAX, App, Server
    from deadwax.resolve.musicbrainz import MusicBrainzClient, MusicBrainzError
    from deadwax.snapshot.transport import UrllibTransport
    from deadwax.sync import imports, listening
    from deadwax.sync.repository import RefusedError, Repository
    from deadwax.sync.sessions import ListenedOrder

    values = home.settings(args.env_file)
    owner = values.get(OWNER_VARIABLE, "").strip()
    capability = values.get(CAPABILITY_VARIABLE, "").strip()
    if not owner and not capability:
        logger.error(
            "neither %s nor %s is set, so nobody could add songs. Set %s in %s to the "
            "tailnet app capability the policy grants the owner's phone, or %s to the "
            "Tailscale login allowed to add songs (see secrets/.env.example).",
            OWNER_VARIABLE,
            CAPABILITY_VARIABLE,
            CAPABILITY_VARIABLE,
            args.env_file,
            OWNER_VARIABLE,
        )
        return None
    if capability and not CAPABILITY_PATTERN.fullmatch(capability):
        logger.error(
            "%s=%s is not a capability Tailscale would grant: it takes a domain-shaped "
            "name, such as example.com/cap/deadwax-request",
            CAPABILITY_VARIABLE,
            capability,
        )
        return None
    token = _token(values, args.env_file)
    if token is None:
        return None
    raw_max = values.get(PLAYLIST_MAX_VARIABLE, "").strip() or str(DEFAULT_PLAYLIST_MAX)
    if _videos(raw_max) is None:
        logger.error(
            "%s=%s is not a number of videos; leave it empty for %d",
            PLAYLIST_MAX_VARIABLE,
            raw_max,
            DEFAULT_PLAYLIST_MAX,
        )
        return None
    upload_max = _upload_max(values)
    if upload_max is None:
        return None
    switches = _switches()
    if switches is None:
        return None
    deezer_on = _deezer_on(switches)
    inbox, no_inbox = _inbox(switches, values, args.env_file)
    if inbox is not None:
        _sweep(inbox)
    try:
        # First, so an empty home is a repo with manifests/ before it is looked for.
        repository = Repository.for_home(home.home(), args.manifest_dir)
        repository.check_branch()
    except RefusedError as exc:
        logger.error("%s", exc)
        return None
    if not args.manifest_dir.is_dir():
        logger.error("%s is not a directory of manifests", args.manifest_dir)
        return None
    try:
        # Neither transport retries: a phone told to try again beats one left
        # waiting through a backoff. MusicBrainz's client waits out only a
        # shed of a second or two, through its own limiter.
        client = MusicBrainzClient(
            values.get(CONTACT_VARIABLE),
            UrllibTransport(max_retries=0),
            busy_retries=MUSICBRAINZ_BUSY_RETRIES,
        )
        found_by = (
            deezer.Deezer(UrllibTransport(timeout=deezer.TIMEOUT_SECONDS, max_retries=0))
            if deezer_on
            else None
        )
        app = App(
            owner=owner or None,
            capability=capability or None,
            token=token,
            client=client,
            deezer=found_by,
            manifest_dir=args.manifest_dir,
            repository=repository,
            listened=ListenedOrder(listening.path_in(args.state_dir), args.manifest_dir),
            playlist_max=int(raw_max),
            imports=imports.directory_in(args.state_dir),
            pairing=home.path(home.PAIRING),
            js_runtime=_video_runtime(),
            inbox=inbox,
            no_inbox=no_inbox,
            upload_max=upload_max,
        )
        server = Server(app, args.port)
    except (MusicBrainzError, RefusedError, OSError) as exc:
        logger.error("%s", exc)
        return None
    allowed = [owner] if owner else []
    if capability:
        allowed.append(f"the device holding {capability}")
    logger.info("only %s may add songs", " or ".join(allowed))
    return server


def _switches() -> Features | None:
    """The ``deadwax.toml`` switches, or ``None`` having logged why they cannot be read."""
    from deadwax import features

    try:
        return features.load(features.config_path())
    except features.FeatureError as exc:
        logger.error("%s", exc)
        return None


def _inbox(switches: Features, values: dict[str, str], env_file: Path) -> tuple[Path | None, str]:
    """Narrate's inbox for ``/upload``, or ``None`` and what to set for one.

    Never a reason not to start: without books, the song routes still serve.
    """
    from deadwax.narrate.paths import INBOX_VARIABLE
    from deadwax.request.server import NO_INBOX

    if not switches.enabled("books"):
        why = f"books are off: set books = true in {switches.path} to share books from the phone"
    else:
        inbox = home.setting_path(INBOX_VARIABLE, values)
        if inbox is not None:
            logger.info("a book shared from the phone goes into %s", inbox)
            return inbox, NO_INBOX
        why = (
            f"{INBOX_VARIABLE} is not set in {env_file}: set it to narrate's inbox to share "
            "books from the phone"
        )
    logger.info("%s; the song routes serve as ever", why)
    return None, f"{why}, then restart request --serve"


def _upload_max(values: dict[str, str]) -> int | None:
    """The largest upload, from the env file, or ``None`` having logged why it is not a size."""
    from deadwax.request import upload

    raw = values.get(UPLOAD_MAX_VARIABLE, "").strip()
    if not raw:
        return upload.DEFAULT_MAX_BYTES
    size = upload.parse_size(raw)
    if size is None:
        logger.error(
            "%s=%s is not a size: write %s, or leave it empty for %s",
            UPLOAD_MAX_VARIABLE,
            raw,
            upload.SIZE_FORMS,
            upload.shown(upload.DEFAULT_MAX_BYTES),
        )
        return None
    return size


def _sweep(inbox: Path) -> None:
    """Remove the staged uploads a crash left in the inbox, saying which.

    Never a reason not to start: an inbox that cannot be listed is the upload's to say.
    """
    from datetime import UTC, datetime

    from deadwax.request import upload

    try:
        removed = upload.sweep(inbox, datetime.now(UTC))
    except OSError as exc:
        logger.warning("could not look for stale uploads in %s: %s", inbox, exc)
        return
    for name in removed:
        logger.info("removed %s from %s, an upload a crash left a day or more ago", name, inbox)


def _deezer_on(switches: Features) -> bool:
    """Whether search asks Deezer first."""
    if switches.enabled("deezer"):
        logger.info("search asks Deezer for ISRCs first: deezer = true in %s", switches.path)
        return True
    logger.info(
        "search asks MusicBrainz alone; Deezer is off unless deezer = true in %s",
        switches.path,
    )
    return False


def _video_runtime() -> str | None:
    """The deno a pasted video's read hands yt-dlp, found as acquire finds it, and said (#274).

    Not acquire's own ``js_runtime()``: its warning is about downloads, and a
    read with no deno still answers, through the client YouTube refuses first.
    """
    from deadwax.acquire import ytdlp

    found = ytdlp.find_js_runtime()
    if found is None:
        logger.warning(
            "a pasted video is read with no %s, so yt-dlp asks through the deprecated "
            "client YouTube refuses first. Run 'spotdl --download-deno', or put %s on PATH.",
            ytdlp.JS_RUNTIME,
            ytdlp.JS_RUNTIME,
        )
    else:
        logger.info("a pasted video is read with %s at %s", ytdlp.JS_RUNTIME, found)
    return found


def _token(values: dict[str, str], env_file: Path) -> str | None:
    """The install's token, or ``None`` having logged why it will not do. Never logs it."""
    token = values.get(TOKEN_VARIABLE, "").strip()
    if not token:
        logger.error(
            "%s is not set in %s, so no phone could be told apart from whoever reaches the "
            "port. Run 'deadwax request --new-token' to write one, then give it to the phone.",
            TOKEN_VARIABLE,
            env_file,
        )
        return None
    if not TOKEN_PATTERN.fullmatch(token):
        logger.error(
            "%s in %s is not a token 'deadwax request --new-token' would make: at least "
            "%d random bytes, URL-safe base64. Run it to write one.",
            TOKEN_VARIABLE,
            env_file,
            TOKEN_BYTES,
        )
        return None
    return token


def _new_token(env_file: Path) -> int:
    """Write a fresh token into ``env_file`` in place, saying where and nothing else."""
    from deadwax.request.token import write_token

    try:
        write_token(env_file, TOKEN_VARIABLE, secrets.token_urlsafe(TOKEN_BYTES))
    except OSError as exc:
        logger.error("could not write %s into %s: %s", TOKEN_VARIABLE, env_file, exc)
        return EXIT_FAILURE
    logger.info(
        "wrote a new %s into %s. A running 'request --serve' keeps the old one until it "
        "restarts; the phone needs the new one.",
        TOKEN_VARIABLE,
        env_file,
    )
    return EXIT_OK


def _pair(args: argparse.Namespace) -> int:
    """Make a pairing code and show its link, having worked out the address first."""
    import shutil
    from datetime import UTC, datetime

    from deadwax.acquire.processes import Subprocess
    from deadwax.request import pairing, tailnet

    runner = Subprocess()
    configured = home.settings(args.env_file).get(PUBLIC_URL_VARIABLE, "").strip()
    try:
        base = tailnet.public_url(configured, port=args.port, runner=runner, which=shutil.which)
    except tailnet.UnknownAddressError as exc:
        logger.error("%s; no pairing code was made", exc)
        return EXIT_FAILURE
    try:
        code = pairing.create(home.path(home.PAIRING), now=datetime.now(UTC))
    except OSError as exc:
        logger.error("could not make a pairing code: %s", exc)
        return EXIT_FAILURE
    bare = f"{base}/pair/{code}"
    # The QR code carries the app's import link rather than the bare one: the app
    # fetches the file itself, and a scanner's link preview reaches rmy.ch, never
    # the server, so it cannot spend the code (#152).
    link = pairing.import_link(bare)
    picture = tailnet.qr_code(link, runner=runner, which=shutil.which)
    if picture is not None:
        sys.stdout.write(picture if picture.endswith("\n") else f"{picture}\n")
    sys.stdout.write(f"{link}\n")
    if picture is None:
        sys.stdout.write(f"Install {tailnet.QRENCODE} to see this link as a QR code.\n")
    lifetime = int(pairing.LIFETIME.total_seconds() // 60)
    sys.stdout.write(
        f"Open it on the phone within {lifetime} minutes, with 'request --serve' running: "
        "HTTP Shortcuts imports the shortcut in one step and leaves no file behind.\n"
        "For a phone set up by hand, the bare link below saves deadwax-shortcut.json "
        "from the browser: import it from HTTP Shortcuts' Import/Export menu, then "
        "delete the file, because it holds the token. Both links share one code, and "
        "it works once.\n"
        f"{bare}\n"
    )
    return EXIT_OK


@contextmanager
def _stopped_by_signals() -> Generator[None]:
    """Turn the stop signals into a KeyboardInterrupt in the serving loop."""

    def handle(number: int, frame: FrameType | None) -> None:
        raise KeyboardInterrupt

    previous = {number: signal.signal(number, handle) for number in STOP_SIGNALS}
    try:
        yield
    finally:
        for number, handler in previous.items():
            signal.signal(number, handler)


def _videos(value: str) -> int | None:
    """A positive count of videos, or ``None``."""
    try:
        count = int(value)
    except ValueError:
        return None
    return count if count >= 1 else None


def _port(value: str) -> int:
    try:
        port = int(value)
    except ValueError:
        port = -1
    if not 1 <= port <= 65535:
        raise argparse.ArgumentTypeError(f"{value!r} is not a port number")
    return port


COMMAND = Command(
    name="request",
    help="add a song you do not have to a playlist, from your phone",
    configure=configure,
    run=run,
    features=lambda _: frozenset({"phone"}),
)
