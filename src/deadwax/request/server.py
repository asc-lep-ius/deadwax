"""``deadwax request --serve``: six routes, on loopback, for the owner and the token alone.

``GET /search?q=`` searches MusicBrainz for a song, Deezer first where its switch is on (see
:mod:`~deadwax.request.search`), or reads the one video a pasted YouTube link
names (see :mod:`~deadwax.request.youtube`), ``GET /playlists?q=`` lists the
manifests a few typed letters could mean, the likeliest first (see
:mod:`~deadwax.request.ranking`), and ``POST /add`` with ``{"mbid": ...,
"playlist": ...}`` appends the recording to that playlist's manifest -- or,
for an ``mbid`` of ``youtube:<video id>``, that video. A YouTube playlist link
typed where the playlist's name goes is not matched against names: the
playlist is read and offered as an ``import``, and ``POST /import`` with
``{"youtube_playlist": ...}`` makes it a manifest of its own (#77). ``POST
/upload`` puts a book shared from the phone into narrate's inbox (#295; see
:mod:`~deadwax.request.upload`). Every answer is JSON; a refusal carries an
``error`` saying why.

*Who is asking* is one of two headers, and either is believed for one reason
only: the socket is bound to 127.0.0.1, so the one thing that can reach it from
off the machine is ``tailscale serve``, which sets both and strips any copy a
client sent. ``Tailscale-User-Login`` names the signed-in user, but serve
leaves it off for a *tagged* device — and every device the owner has is tagged.
``Tailscale-App-Capabilities`` carries the app capabilities the tailnet policy
grants the device, as JSON, when serve runs with ``--accept-app-caps``; the
owner's phone holds one the policy grants it alone. Bound to the tailnet address
instead, any peer could connect directly and claim to be anyone. So the address
is not an option. Through Tailscale Funnel no identity header arrives at all,
and every request is refused — never Funnel this.

Only the configured owner gets past the gate, on every route: a search spends
the owner's share of MusicBrainz, and the playlists are the owner's.

*Nor does anyone without the install's token* (#128). Every route also wants
``Authorization: Bearer <REQUEST_TOKEN>``, checked after the identity and
compared in constant time. It is a second wall, for the day the first one is
reached some other way — a published container port, a shared box, a proxy
that forwards the identity headers unstripped — never a reason to move it. The
refusal does not say whether a token was sent or wrong, and the log names the
check that refused, never the token.

*Pairing is the one route the token does not open* (#132): ``GET
/pair/<code>`` hands the owner's phone the shortcut, with the token in it,
for a one-time code made in the last ten minutes (see
:mod:`~deadwax.request.pairing`). The phone has no token yet, so the code
stands in for it; the owner's identity is still required, and the code is
spent by the first request naming it, whoever sent it.

*Nor does a web page.* ``tailscale serve`` vouches for whatever comes from the
owner's phone, and that includes a request a page open in its browser sends on
its own. So a request carrying what only a browser sends — an ``Origin``, or a
``Sec-Fetch-Site`` other than ``none`` — is refused, and an add must say it is
JSON, which a page cannot send to another site without a preflight this server
never answers. An upload must name its file in ``X-Filename``, a header a page
cannot send cross-site without that same preflight. The shortcut sends neither
browser header, says an add is JSON, and names the file it uploads.

*MusicBrainz is asked one request at a time.* A thread serves each request, and
the client they share lets one through per second however many phones ask. It
retries nothing: a phone is told MusicBrainz is busy rather than kept waiting.
"""

from __future__ import annotations

import contextlib
import hmac
import json
import logging
import re
import socket
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import TYPE_CHECKING, Any, BinaryIO, cast
from urllib.parse import parse_qs, urlsplit

from deadwax.acquire import pause
from deadwax.acquire.processes import Subprocess
from deadwax.library.banned import BannedError
from deadwax.request import pairing, playlists, ranking, search, upload, youtube
from deadwax.request.edits import EditTimes
from deadwax.resolve.musicbrainz import MBID_PATTERN, MusicBrainzError, is_busy
from deadwax.snapshot.manifest import ManifestError
from deadwax.snapshot.youtube import PLAYLIST_ID_PATTERN
from deadwax.sync.repository import RefusedError

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping
    from pathlib import Path

    from deadwax.acquire.processes import Runner
    from deadwax.request.deezer import Deezer
    from deadwax.resolve.musicbrainz import MusicBrainzClient, Recording
    from deadwax.snapshot.youtube import Playlist as YouTubePlaylist
    from deadwax.sync.repository import Repository

#: Loopback only, and not configurable: see the module docstring.
HOST = "127.0.0.1"

LOGIN_HEADER = "Tailscale-User-Login"
CAPABILITIES_HEADER = "Tailscale-App-Capabilities"
AUTHORIZATION_HEADER = "Authorization"
BEARER = "bearer"

#: What a phone without the install's token is told: never whether one was sent.
WRONG_TOKEN = (
    "missing or wrong token — run `deadwax request --pair` on the server to pair this phone again"
)

#: What an add's body must say it is. Anything else a page can send cross-site.
JSON_MEDIA_TYPE = "application/json"

#: An add is two short strings. Anything larger is not one.
MAX_BODY_BYTES = 4096

#: How long a connection may sit idle before its thread gives up on it.
CONNECTION_TIMEOUT_SECONDS = 30

#: How long a refused upload's connection drops what the phone still sends,
#: after the answer, before it is closed.
LINGER_SECONDS = 2

#: The one route the token does not open: ``GET /pair/<code>`` (#132).
PAIR_PREFIX = "/pair/"

#: A pairing code wherever it appears in a logged line.
PAIRED_CODE = re.compile(re.escape(PAIR_PREFIX) + r"[^\s\"?#]*")

#: What a used, expired or unknown pairing code is told, so a failed import can be retried.
PAIRING_SPENT = (
    "this pairing code was used or has expired — run `deadwax request --pair` for a new one"
)

#: The import file holds the token: never cached, and saved as a file by a browser.
PAIRING_HEADERS = (
    ("Cache-Control", "no-store"),
    ("Content-Disposition", 'attachment; filename="deadwax-shortcut.json"'),
)

#: A host name, or a bracket-free address, and a port: all a base URL may be built from.
HOST_PATTERN = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?(?::[0-9]{1,5})?")

#: What a phone with no playlist to add to is told: the two ways to get one (#150).
NO_PLAYLISTS = (
    "There are no playlists to add to yet. Create one in Tempus: "
    "'deadwax sync --watch' adopts it on its next round. Or paste a YouTube "
    "playlist link when the shortcut asks which playlist, to import that one."
)

UPLOAD_PATH = "/upload"

ROUTES = {
    "/search": "GET",
    "/playlists": "GET",
    "/add": "POST",
    "/import": "POST",
    UPLOAD_PATH: "POST",
}

#: What ``/upload`` says when nobody told the server where the inbox is.
NO_INBOX = (
    "books are not set up here: turn the books switch on in deadwax.toml and set "
    "DEADWAX_AUDIOBOOK_INBOX, then restart request --serve"
)

#: The most videos a playlist pasted on the phone may hold to be imported: each
#: is a download, and a pasted link is one tap. ``REQUEST_PLAYLIST_MAX``.
DEFAULT_PLAYLIST_MAX = 500

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Reply:
    """An answer: a status and a JSON body."""

    status: HTTPStatus
    body: dict[str, object]
    #: Which of the gate's checks refused, for the log alone; never sent.
    check: str | None = field(default=None, compare=False)
    #: Headers beyond the content type and length.
    headers: tuple[tuple[str, str], ...] = ()


def refused(status: HTTPStatus, message: str, check: str | None = None) -> Reply:
    return Reply(status, {"error": message}, check)


@dataclass(frozen=True)
class Asked:
    """A request's line, and the headers the gate and the routes read."""

    method: str
    target: str
    #: Every copy of the login header the request carried.
    logins: tuple[str, ...] = ()
    #: Every copy of the capabilities header the request carried.
    capabilities: tuple[str, ...] = ()
    #: Every copy of the Authorization header the request carried.
    authorizations: tuple[str, ...] = ()
    origin: str | None = None
    fetch_site: str | None = None
    content_type: str | None = None
    #: Every copy of the Host header: where the phone reached the server.
    hosts: tuple[str, ...] = ()
    #: ``https`` when ``tailscale serve`` took the request over TLS.
    forwarded_proto: str | None = None
    #: The ``X-Filename`` an upload names its file in, as ``http.server`` decoded it.
    filename: str | None = None
    content_length: str | None = None
    transfer_encoding: str | None = None

    @property
    def path(self) -> str:
        return urlsplit(self.target).path


class App:
    """The routes, apart from HTTP: what each request gets back, and what it changes."""

    def __init__(
        self,
        *,
        owner: str | None = None,
        capability: str | None = None,
        token: str,
        client: MusicBrainzClient,
        #: None where the ``deezer`` switch is off: search asks MusicBrainz alone.
        deezer: Deezer | None,
        manifest_dir: Path,
        repository: Repository,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
        listened: Callable[[], Mapping[str, float]] = dict,
        clock: Callable[[], float] = time.monotonic,
        youtube_tool: Runner | None = None,
        playlist_max: int = DEFAULT_PLAYLIST_MAX,
        imports: Path | None = None,
        pairing: Path | None = None,
        shortcuts: Path | None = None,
        #: ``acquire --watch``'s pause marker, by default the home's (#56).
        pause_marker: Path | None = None,
        #: The deno a pasted video's read hands yt-dlp, or ``None`` for none (#274).
        js_runtime: str | None = None,
        #: Narrate's inbox, which ``/upload`` writes into; ``None`` refuses every upload.
        inbox: Path | None = None,
        #: Why there is no inbox, naming what to set: what ``/upload`` is told.
        no_inbox: str = NO_INBOX,
        #: The largest file ``/upload`` takes: ``REQUEST_UPLOAD_MAX_BYTES``.
        upload_max: int = upload.DEFAULT_MAX_BYTES,
    ) -> None:
        self._owner = (owner or "").strip()
        self._capability = (capability or "").strip()
        if not token:
            raise ValueError("the request server needs a token to compare against")
        self._token = token.encode()
        self._client = client
        self._searcher = search.Searcher(client, deezer, clock=clock)
        marker = pause_marker or pause.path()
        self._videos = youtube.Reader(
            youtube_tool or Subprocess(),
            clock=clock,
            paused=lambda: pause.read(marker),
            js_runtime=js_runtime,
        )
        self._playlist_max = playlist_max
        #: Where an import is noted for ``sync --watch`` to push: see
        #: :mod:`deadwax.sync.imports`. ``None`` notes nothing.
        self._imports = imports
        #: The pairing store ``GET /pair/<code>`` spends codes from; ``None`` pairs nothing.
        self._pairing = pairing
        self._shortcuts = shortcuts
        self._inbox = inbox
        self._no_inbox = no_inbox
        self._upload_max = upload_max
        self._manifest_dir = manifest_dir
        self._repository = repository
        self._now = now
        self._edited = EditTimes(repository.root, manifest_dir)
        #: Slug → its listened rank, higher for one played from more lately: see
        #: :mod:`deadwax.sync.sessions`.
        self._listened = listened

    @property
    def capability(self) -> str | None:
        """The capability that recognises the owner's device, if one is configured."""
        return self._capability or None

    def gate(self, asked: Asked) -> Reply | None:
        """The refusal for anyone but the owner's shortcut, or ``None`` to let it through.

        Read before the body is, so nobody else learns anything about it.
        ``/pair/`` is not gated here: the phone has no token yet, so the route
        makes its own checks, spending the code first (see :meth:`_pair`).
        """
        if is_pairing(asked.path):
            return None
        who = self.recognised(asked)
        if isinstance(who, Reply):
            return Reply(who.status, who.body, "identity")
        if not self._carries_token(asked):
            return refused(HTTPStatus.UNAUTHORIZED, WRONG_TOKEN, "token")
        if asked.origin is not None or asked.fetch_site not in (None, "none"):
            return refused(
                HTTPStatus.FORBIDDEN,
                "a web page may not call this; the shortcut calls it",
                "browser",
            )
        return None

    def _carries_token(self, asked: Asked) -> bool:
        """Whether the one Authorization header is this install's bearer token."""
        if len(asked.authorizations) != 1:
            return False
        scheme, _, credentials = asked.authorizations[0].strip().partition(" ")
        if scheme.lower() != BEARER:
            return False
        return hmac.compare_digest(credentials.strip().encode(), self._token)

    def recognised(self, asked: Asked) -> str | Reply:
        """Who the owner was recognised as, for the commit to name, or the refusal."""
        logins = {login.strip() for login in asked.logins}
        if len(logins) > 1:
            return refused(
                HTTPStatus.FORBIDDEN, f"the request carries {len(logins)} different {LOGIN_HEADER}s"
            )
        if len(asked.capabilities) > 1:
            return refused(
                HTTPStatus.FORBIDDEN, f"the request carries more than one {CAPABILITIES_HEADER}"
            )
        login = next(iter(logins), "")
        if self._owner and login.casefold() == self._owner.casefold():
            return login
        granted = asked.capabilities[0] if asked.capabilities else ""
        if self._capability and holds(granted, self._capability):
            return f"the device holding {self._capability}"
        if login:
            return refused(HTTPStatus.FORBIDDEN, f"{login} may not add songs here")
        return refused(HTTPStatus.FORBIDDEN, self._unrecognised())

    def _unrecognised(self) -> str:
        """Why a request naming nobody is refused, and what to check."""
        if not self._capability:
            return (
                f"no {LOGIN_HEADER} on the request. Reach this through 'tailscale serve' "
                "on the tailnet, never through Funnel."
            )
        return (
            f"this device does not hold {self._capability}. Check that the tailnet policy "
            "grants it to the phone, and that 'tailscale serve' runs with "
            f"--accept-app-caps={self._capability}; never Funnel this."
        )

    def handle(self, asked: Asked, body: bytes = b"", stream: BinaryIO | None = None) -> Reply:
        """Answer one request, the gate first.

        ``body`` is a song route's, read whole; ``stream`` is an upload's, read
        only once every check of it has passed.
        """
        if is_pairing(asked.path):
            return self._pair(asked)
        refusal = self.gate(asked)
        if refusal is not None:
            return refusal
        expected = ROUTES.get(asked.path)
        if expected is None:
            return refused(HTTPStatus.NOT_FOUND, f"no route {asked.path}; there are {_routes()}")
        if asked.method != expected:
            return refused(HTTPStatus.METHOD_NOT_ALLOWED, f"{asked.path} takes {expected}")
        try:
            if asked.path == "/search":
                return self._search(urlsplit(asked.target).query)
            if asked.path == "/playlists":
                return self._playlists(urlsplit(asked.target).query)
            if asked.path == "/import":
                return self._import(asked, body)
            if asked.path == UPLOAD_PATH:
                return self._upload(asked, stream)
            return self._add(asked, body)
        except MusicBrainzError as exc:
            return refused(HTTPStatus.BAD_GATEWAY, _musicbrainz_trouble(exc))
        except (RefusedError, BannedError) as exc:
            nothing = "nothing was imported" if asked.path == "/import" else "nothing was added"
            return refused(HTTPStatus.SERVICE_UNAVAILABLE, f"{nothing}: {exc}")
        except youtube.Refused as exc:
            return refused(exc.status, str(exc))
        except (ManifestError, OSError, ValueError) as exc:
            # ValueError: a title the manifest cannot be encoded with, on write.
            logger.exception("%s %s failed", asked.method, asked.path)
            return refused(HTTPStatus.INTERNAL_SERVER_ERROR, f"{asked.path} failed: {exc}")

    def _upload(self, asked: Asked, stream: BinaryIO | None) -> Reply:
        """A shared book into the inbox, every check made before a byte is read."""
        if self._inbox is None:
            return refused(HTTPStatus.SERVICE_UNAVAILABLE, self._no_inbox)
        try:
            name = upload.file_name(asked.filename)
            length = upload.declared_length(
                asked.content_length, asked.transfer_encoding, self._upload_max
            )
            if stream is None:
                raise upload.UploadRefused(HTTPStatus.BAD_REQUEST, "the upload has no body")
            chunks = upload.body(stream, length, self._upload_max)
            stored = upload.store(self._inbox, name, chunks, self._now())
        except upload.UploadRefused as exc:
            return refused(exc.status, str(exc))
        logger.info("queued %s in %s for narration", stored, self._inbox)
        return Reply(
            HTTPStatus.CREATED,
            {"queued": stored, "message": f"Queued {name} for narration."},
        )

    def _pair(self, asked: Asked) -> Reply:
        """The shortcut's import file, for the owner holding the live pairing code.

        The code is spent before anything else is checked, so a request that
        is refused for any reason still leaves it dead. No refusal holds the token.
        """
        code = asked.path.removeprefix(PAIR_PREFIX)
        valid = self._pairing is not None and pairing.consume(self._pairing, code, now=self._now())
        if asked.method != "GET":
            return refused(HTTPStatus.METHOD_NOT_ALLOWED, f"{PAIR_PREFIX}<code> takes GET")
        who = self.recognised(asked)
        if isinstance(who, Reply):
            return Reply(HTTPStatus.UNAUTHORIZED, who.body, "identity")
        if not valid:
            return refused(HTTPStatus.UNAUTHORIZED, PAIRING_SPENT, "pairing code")
        if asked.origin is not None or asked.fetch_site not in (None, "none"):
            return refused(HTTPStatus.FORBIDDEN, "a web page may not pair a phone", "browser")
        base = _base(asked)
        if base is None:
            return refused(
                HTTPStatus.BAD_REQUEST, "the request does not say which address it was sent to"
            )
        try:
            shortcut = pairing.Shortcut.load(self._shortcuts or pairing.shortcuts_dir())
            document = pairing.import_file(shortcut, base=base, token=self._token.decode())
        except pairing.PairingError as exc:
            logger.error("%s", exc)
            return refused(HTTPStatus.INTERNAL_SERVER_ERROR, f"{exc}; nothing was paired")
        logger.info("paired %s with %s", who, base)
        return Reply(HTTPStatus.OK, document, headers=PAIRING_HEADERS)

    def _search(self, query: str) -> Reply:
        typed = (parse_qs(query).get("q") or [""])[0]
        if youtube.is_link(typed):
            return self._search_link(typed)
        try:
            found = self._searcher.search(typed)
        except search.QueryError as exc:
            return refused(HTTPStatus.BAD_REQUEST, str(exc))
        except search.Busy as exc:
            return refused(HTTPStatus.SERVICE_UNAVAILABLE, str(exc))
        answer: dict[str, object] = {"matches": [match.to_json() for match in found.matches]}
        message = found.message(typed)
        if message is not None:
            answer["message"] = message
        return Reply(HTTPStatus.OK, answer)

    def _search_link(self, link: str) -> Reply:
        """The one video a pasted link names, as the only match. Nobody else is asked."""
        video_id = youtube.video_id_in(link)
        if video_id is None and youtube.is_one_viewer_link(link):
            return refused(HTTPStatus.BAD_REQUEST, youtube.ONE_VIEWER_AT_SONG)
        if video_id is None and youtube.is_playlist_link(link):
            return refused(HTTPStatus.BAD_REQUEST, youtube.PLAYLIST_AT_SONG)
        if video_id is None:
            return refused(HTTPStatus.BAD_REQUEST, youtube.NOT_A_VIDEO)
        video = self._videos.video(video_id)
        match = search.Match(
            mbid=video.key,
            title=video.title,
            artists=video.artists,
            duration_ms=video.duration_ms,
            first_release=None,
            year=None,
            source=search.Source.YOUTUBE,
        )
        return Reply(HTTPStatus.OK, {"matches": [match.to_json()]})

    def _playlists(self, query: str) -> Reply:
        typed = (parse_qs(query).get("q") or [""])[0]
        if len(typed) > ranking.MAX_TYPED_LENGTH:
            return refused(
                HTTPStatus.BAD_REQUEST,
                f"a playlist's name is at most {ranking.MAX_TYPED_LENGTH} characters",
            )
        refusal = youtube.refusal_at_playlist_prompt(typed)
        if refusal is not None:
            return refused(HTTPStatus.BAD_REQUEST, refusal)
        playlist_id = youtube.playlist_id_in(typed)
        if playlist_id is not None:
            return self._offer(playlist_id)
        signals = ranking.Signals(
            now=self._now().timestamp(), edited=self._edited(), listened=self._listened()
        )
        ranked = ranking.rank(playlists.listing(self._manifest_dir), typed, signals)
        answer: dict[str, object] = {"playlists": [_listed(entry) for entry in ranked.playlists]}
        if ranked.only is not None:
            answer["only"] = _listed(ranked.only)
        if not ranked.playlists:
            answer["message"] = (
                f"No playlist's name matches {typed.strip()!r}." if typed.strip() else NO_PLAYLISTS
            )
        return Reply(HTTPStatus.OK, answer)

    def _offer(self, playlist_id: str) -> Reply:
        """A pasted playlist link: the manifest imported from it, or the import to confirm.

        One imported before is taken as the playlist without asking YouTube.
        """
        earlier = playlists.imported_from(self._manifest_dir, playlist_id)
        if earlier is not None:
            listed = _listed(earlier)
            message = (
                f"{earlier.name} was imported from this YouTube playlist before, so it is "
                "the playlist. Nothing was imported again."
            )
            return Reply(HTTPStatus.OK, {"playlists": [listed], "only": listed, "message": message})
        found = self._videos.playlist(playlist_id)
        refusal = self._too_large(found)
        if refusal is not None:
            return refusal
        return Reply(HTTPStatus.OK, _offered(found))

    def _too_large(self, found: YouTubePlaylist) -> Reply | None:
        count = len(found.entries)
        if count <= self._playlist_max:
            return None
        return refused(
            HTTPStatus.UNPROCESSABLE_ENTITY,
            f"{found.name} has {count} videos, more than the {self._playlist_max} a playlist "
            "imported from the phone may have (REQUEST_PLAYLIST_MAX). Nothing was imported.",
        )

    def _import(self, asked: Asked, body: bytes) -> Reply:
        if not _is_json(asked):
            return refused(
                HTTPStatus.UNSUPPORTED_MEDIA_TYPE, f"send the import as {JSON_MEDIA_TYPE}"
            )
        playlist_id = _import_request(body)
        if isinstance(playlist_id, Reply):
            return playlist_id
        who = self.recognised(asked)
        if isinstance(who, Reply):
            return who
        earlier = playlists.imported_from(self._manifest_dir, playlist_id)
        if earlier is not None:
            return Reply(HTTPStatus.OK, _imported(playlists.Import(earlier, commit=None)))
        found = self._videos.playlist(playlist_id)
        refusal = self._too_large(found)
        if refusal is not None:
            return refusal
        try:
            done = playlists.import_youtube(
                found,
                self._manifest_dir,
                repository=self._repository,
                requested_by=who,
                noting=self._imports,
            )
        except playlists.SlugTaken as exc:
            return refused(HTTPStatus.CONFLICT, str(exc))
        return Reply(HTTPStatus.OK, _imported(done))

    def _add(self, asked: Asked, body: bytes) -> Reply:
        if not _is_json(asked):
            return refused(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, f"send the add as {JSON_MEDIA_TYPE}")
        named = _add_request(body)
        if isinstance(named, Reply):
            return named
        mbid, slug = named
        who = self.recognised(asked)
        if isinstance(who, Reply):
            return who
        video_id = youtube.video_id_of_key(mbid)
        try:
            path = playlists.find(self._manifest_dir, slug)
            if video_id is not None:
                added = playlists.add_video(
                    self._videos.video(video_id),
                    path,
                    repository=self._repository,
                    requested_by=who,
                    added_at=_stamp(self._now()),
                )
                return Reply(HTTPStatus.OK, _added(added, slug))
            recording = self._recording(mbid)
            if recording is None:
                return refused(HTTPStatus.NOT_FOUND, f"MusicBrainz has no recording {mbid}")
            added = playlists.add(
                recording,
                path,
                repository=self._repository,
                requested_by=who,
                added_at=_stamp(self._now()),
            )
        except playlists.PlaylistGone as exc:
            return refused(HTTPStatus.NOT_FOUND, str(exc))
        except playlists.NotDownloadable as exc:
            return refused(HTTPStatus.UNPROCESSABLE_ENTITY, str(exc))
        except playlists.Banned as exc:
            return refused(HTTPStatus.CONFLICT, str(exc))
        return Reply(HTTPStatus.OK, _added(added, slug))

    def _recording(self, mbid: str) -> Recording | None:
        """The recording an add names. MusicBrainz busy here keeps searches off it too."""
        try:
            return self._client.recording(mbid)
        except MusicBrainzError as exc:
            self._searcher.heard(exc)
            raise


def is_pairing(path: str) -> bool:
    return path.startswith(PAIR_PREFIX)


def unpaired(text: str) -> str:
    """``text`` with any pairing code in it blanked: a code is a secret until spent.

    Matched anywhere, so an absolute-form target and the stdlib's own request
    line, which names methods the app never sees, are blanked too.
    """
    return PAIRED_CODE.sub(PAIR_PREFIX + "…", text)


def _base(asked: Asked) -> str | None:
    """The URL the phone reached the server at, which is where the shortcut will call it.

    ``tailscale serve`` keeps the phone's Host and says whether it came over TLS.
    """
    if len(asked.hosts) != 1 or not HOST_PATTERN.fullmatch(asked.hosts[0].strip()):
        return None
    scheme = "https" if (asked.forwarded_proto or "").strip().lower() == "https" else "http"
    return f"{scheme}://{asked.hosts[0].strip().lower()}"


def holds(header: str, capability: str) -> bool:
    """Whether a ``Tailscale-App-Capabilities`` value grants ``capability``.

    Serve sends a JSON object naming each granted capability with the list of
    values the policy gave it. Anything else — not JSON, not an object, the
    capability named with something other than a list — grants nothing, so a
    header that is wrong in any way is never taken for the owner.
    """
    try:
        document: Any = json.loads(header)
    except (json.JSONDecodeError, UnicodeDecodeError, RecursionError):
        return False
    if not isinstance(document, dict):
        return False
    return isinstance(cast("dict[str, Any]", document).get(capability), list)


def _is_json(asked: Asked) -> bool:
    return (asked.content_type or "").partition(";")[0].strip().lower() == JSON_MEDIA_TYPE


def _import_request(body: bytes) -> str | Reply:
    """The YouTube playlist id an import names, or the refusal saying what is wrong."""
    if len(body) > MAX_BODY_BYTES:
        return refused(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "an import is a playlist id")
    try:
        document: Any = json.loads(body or b"null")
    except (json.JSONDecodeError, UnicodeDecodeError):
        document = None
    if not isinstance(document, dict):
        return refused(HTTPStatus.BAD_REQUEST, 'send {"youtube_playlist": ...} as JSON')
    playlist_id = cast("dict[str, Any]", document).get("youtube_playlist")
    # Checked here, and only a checked id reaches the URL the read builds.
    if not isinstance(playlist_id, str) or not PLAYLIST_ID_PATTERN.fullmatch(playlist_id):
        return refused(HTTPStatus.BAD_REQUEST, "youtube_playlist is not a YouTube playlist id")
    return playlist_id


def _offered(found: YouTubePlaylist) -> dict[str, object]:
    """The import to confirm. What YouTube will not serve is counted apart from what will play."""
    count = len(found.entries)
    gone = sum(1 for entry in found.entries if entry.unavailable)
    by = f" by {found.uploader}" if found.uploader else ""
    videos = f"{count} video{'' if count == 1 else 's'}"
    if gone:
        videos += f", {gone} of them unavailable on YouTube, so {count - gone} to download"
    return {
        "import": {
            "youtube_playlist": found.playlist_id,
            "title": found.name,
            "uploader": found.uploader,
            "videos": count,
            "unavailable": gone,
        },
        "message": f"Import {found.name}{by} ({videos})?",
    }


def _imported(done: playlists.Import) -> dict[str, object]:
    """Answered like a playlist pick, so the shortcut carries on to the song prompt."""
    name = done.playlist.name
    if done.already:
        message = f"{name} was imported from this YouTube playlist before. Nothing was imported."
    else:
        message = f"Imported {name}. Its songs are waiting to download."
    return {
        "imported": not done.already,
        "slug": done.playlist.slug,
        "name": name,
        "commit": done.commit,
        "message": message,
    }


def _add_request(body: bytes) -> tuple[str, str] | Reply:
    """The MBID or video key and playlist slug an add names, or the refusal saying what is wrong."""
    if len(body) > MAX_BODY_BYTES:
        return refused(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "an add is an mbid and a playlist")
    try:
        document: Any = json.loads(body or b"null")
    except (json.JSONDecodeError, UnicodeDecodeError):
        document = None
    if not isinstance(document, dict):
        return refused(HTTPStatus.BAD_REQUEST, 'send {"mbid": ..., "playlist": ...} as JSON')
    fields = cast("dict[str, Any]", document)
    mbid, slug = fields.get("mbid"), fields.get("playlist")
    if not isinstance(mbid, str):
        return refused(HTTPStatus.BAD_REQUEST, "mbid is not a MusicBrainz recording ID")
    if youtube.video_id_of_key(mbid) is None and not MBID_PATTERN.fullmatch(mbid):
        return refused(
            HTTPStatus.BAD_REQUEST, "mbid is not a MusicBrainz recording ID or a YouTube video"
        )
    if not isinstance(slug, str) or not slug:
        return refused(HTTPStatus.BAD_REQUEST, "playlist is not a playlist's slug")
    # A video id is case-sensitive; an MBID is not, and is kept lowercase.
    return (mbid if mbid.startswith(youtube.KEY_PREFIX) else mbid.lower()), slug


def _listed(playlist: playlists.Playlist) -> dict[str, object]:
    return {"slug": playlist.slug, "name": playlist.name}


def _added(added: playlists.Added, slug: str) -> dict[str, object]:
    row = added.row
    song = f"{row.title or 'untitled'} — {', '.join(row.artists) or 'unknown artist'}"
    if added.already:
        message = f"{song} is already in {added.playlist}. Nothing was added."
    elif added.held_in is not None:
        message = (
            f"Added {song} to {added.playlist}. It is the song {added.held_in} already has, "
            "so it is not downloaded twice."
        )
    else:
        message = f"Added {song} to {added.playlist}. It is waiting to download."
    return {
        "added": not added.already,
        "playlist": added.playlist,
        "slug": slug,
        "title": row.title,
        "artists": list(row.artists),
        "commit": added.commit,
        "message": message,
    }


def _musicbrainz_trouble(exc: MusicBrainzError) -> str:
    """What the phone is told when MusicBrainz could not be asked."""
    if is_busy(exc):
        return search.BUSY_MESSAGE
    return f"MusicBrainz could not be asked: {exc}"


def _routes() -> str:
    return ", ".join(f"{method} {path}" for path, method in ROUTES.items())


def _stamp(moment: datetime) -> str:
    """``added_at`` in the shape every other row has it."""
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


class Server(ThreadingHTTPServer):
    """A thread per request, on loopback, finishing the ones in flight when stopped."""

    #: Joined on close, so stopping the server lets an add finish its commit.
    daemon_threads = False

    def __init__(self, app: App, port: int) -> None:
        self.app = app
        super().__init__((HOST, port), Handler)


class Handler(BaseHTTPRequestHandler):
    """HTTP in and out; :class:`App` decides everything."""

    timeout = CONNECTION_TIMEOUT_SECONDS
    server_version = "deadwax-request"

    def do_GET(self) -> None:
        self._answer()

    def do_POST(self) -> None:
        self._answer()

    def _answer(self) -> None:
        app = cast("Server", self.server).app
        asked = Asked(
            method=self.command,
            target=self.path,
            logins=tuple(self.headers.get_all(LOGIN_HEADER) or ()),
            capabilities=tuple(self.headers.get_all(CAPABILITIES_HEADER) or ()),
            authorizations=tuple(self.headers.get_all(AUTHORIZATION_HEADER) or ()),
            origin=self.headers.get("Origin"),
            fetch_site=self.headers.get("Sec-Fetch-Site"),
            content_type=self.headers.get("Content-Type"),
            hosts=tuple(self.headers.get_all("Host") or ()),
            forwarded_proto=self.headers.get("X-Forwarded-Proto"),
            filename=self.headers.get(upload.FILENAME_HEADER),
            content_length=self.headers.get("Content-Length"),
            transfer_encoding=self.headers.get("Transfer-Encoding"),
        )
        reply = app.gate(asked)
        streamed = reply is None and asked.path == UPLOAD_PATH
        if streamed:
            # Streamed by the route, never read here: the song routes' cap is not its.
            # Whatever it leaves unread is dropped with the connection.
            self.close_connection = True
            reply = app.handle(asked, stream=cast("BinaryIO", self.rfile))
        elif reply is None:
            body = self._body()
            reply = body if isinstance(body, Reply) else app.handle(asked, body)
        payload = json.dumps(reply.body, ensure_ascii=False).encode()
        self.send_response(reply.status)
        # Logged before end_headers() sends anything: tests read the log as soon
        # as they hold the answer. The line records what the server decided,
        # not that the phone received it.
        who = ", ".join(asked.logins) or ("a capability" if asked.capabilities else "nobody")
        by = f", refused by the {reply.check} check" if reply.check else ""
        logger.info("%s %s %d for %s%s", self.command, unpaired(self.path), reply.status, who, by)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        for name, value in reply.headers:
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(payload)
        if streamed and reply.status >= HTTPStatus.BAD_REQUEST:
            self._linger()

    def _linger(self) -> None:
        """Close a refused upload's connection without resetting it.

        A socket closed with the body still arriving is reset, and the reset can
        reach the phone before the answer does, so it shows a broken connection
        instead of why. The sending half is shut first, so the phone has the whole
        answer, and what it still sends is dropped for :data:`LINGER_SECONDS`.
        """
        deadline = time.monotonic() + LINGER_SECONDS
        # The phone may have gone already: then there is nothing left to drop.
        with contextlib.suppress(OSError):
            self.connection.shutdown(socket.SHUT_WR)
            self.connection.settimeout(LINGER_SECONDS)
            while time.monotonic() < deadline and self.rfile.read1(upload.CHUNK_BYTES):
                pass

    def _body(self) -> bytes | Reply:
        """The body, read only up to the length it declares, and only once that is sane."""
        if self.headers.get("Transfer-Encoding") is not None:
            return refused(HTTPStatus.LENGTH_REQUIRED, "send the body with a Content-Length")
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = -1
        if length < 0:
            return refused(HTTPStatus.BAD_REQUEST, "Content-Length is not a length")
        if length > MAX_BODY_BYTES:
            return refused(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "an add is an mbid and a playlist")
        return self.rfile.read(length) if length else b""

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002 -- the stdlib's name
        logger.debug(format, *(unpaired(arg) if isinstance(arg, str) else arg for arg in args))
