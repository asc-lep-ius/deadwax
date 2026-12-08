"""The owner's phone, as ``request --serve`` sees it: an HTTP client behind tailscale serve.

What the shortcut sends is a request and the ``Tailscale-User-Login`` that
``tailscale serve`` vouches for — or, from a tagged phone, the
``Tailscale-App-Capabilities`` it forwards instead — so that is what
:class:`Phone` sends, to a server of its own on 127.0.0.1.
"""

from __future__ import annotations

import http.client
import json
import subprocess
import threading
import time
import urllib.parse
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING

from deadwax.acquire.processes import Result
from deadwax.request.server import AUTHORIZATION_HEADER, LOGIN_HEADER, App, Server
from deadwax.request.upload import DEFAULT_MAX_BYTES, FILENAME_HEADER
from deadwax.snapshot import manifest
from deadwax.snapshot.manifest import Manifest
from deadwax.sync.repository import Repository

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence
    from pathlib import Path

    from conftest import RecordedMusicBrainz

    from deadwax.request.deezer import Deezer
    from deadwax.resolve.musicbrainz import MusicBrainzClient
    from deadwax.snapshot.jsonread import JsonObject
    from deadwax.snapshot.manifest import Track

OWNER_LOGIN = "owner@example.com"
FRIEND_LOGIN = "friend@example.com"
OWNER_CAPABILITY = "example.com/cap/deadwax-request"
#: The install's token, as `request --new-token` shapes one; the shortcut sends it.
TOKEN = "dGVzdC10b2tlbi1mb3ItdGhlLXJlcXVlc3Qtc2VydmVy"
#: The header carrying it.
BEARER = f"Bearer {TOKEN}"
#: The env file line a served test needs beside the owner.
TOKEN_LINE = f"REQUEST_TOKEN={TOKEN}\n"


class RecordedVideos:
    """yt-dlp reading one video's metadata, answered from a recording by video id.

    A video nobody recorded fails as yt-dlp would, so a test that never meant to
    reach YouTube says so loudly rather than quietly getting an answer.
    """

    def __init__(self) -> None:
        self.calls: list[tuple[str, ...]] = []
        self._answers: dict[str, Result] = {}

    def answer(self, video_id: str, *, stdout: str = "", stderr: str = "", code: int = 0) -> None:
        self._answers[video_id] = Result((), code, stdout, stderr)

    def run(self, argv: Sequence[str], *, timeout: float) -> Result:
        command = tuple(argv)
        self.calls.append(command)
        video_id = command[-1].rpartition("=")[2]
        recorded = self._answers.get(video_id)
        if recorded is None:
            return Result(command, 1, "", f"ERROR: nothing recorded for {command[-1]}")
        return replace(recorded, argv=command)


@dataclass(frozen=True)
class Answer:
    status: int
    body: JsonObject
    headers: Mapping[str, str] = field(default_factory=dict[str, str])


@dataclass(frozen=True)
class Phone:
    """A request server over a temp checkout, and the shortcut's way of calling it."""

    root: Path
    server: Server
    api: RecordedMusicBrainz
    #: The one video read each pasted link costs (#54).
    youtube: RecordedVideos = field(default_factory=RecordedVideos)
    #: Narrate's inbox, which a shared book lands in (#295).
    inbox: Path | None = None

    @property
    def manifests(self) -> Path:
        return self.root / "manifests"

    def get(
        self, target: str, *, login: str | None = OWNER_LOGIN, token: str | None = TOKEN
    ) -> Answer:
        return self.call("GET", target, login=login, token=token)

    def get_with(self, target: str, headers: Mapping[str, str]) -> Answer:
        """A GET as the owner, with headers a browser would add."""
        return self.call("GET", target, headers=headers)

    def post(
        self,
        target: str,
        body: object,
        *,
        login: str | None = OWNER_LOGIN,
        token: str | None = TOKEN,
        headers: Mapping[str, str] | None = None,
    ) -> Answer:
        """A POST as the shortcut sends it: JSON, saying so."""
        sent = {"Content-Type": "application/json", **(headers or {})}
        return self.call(
            "POST", target, login=login, token=token, body=json.dumps(body).encode(), headers=sent
        )

    def share(
        self,
        name: str | None,
        data: bytes,
        *,
        login: str | None = OWNER_LOGIN,
        token: str | None = TOKEN,
        headers: Mapping[str, str] | None = None,
    ) -> Answer:
        """A file shared to the Narrate shortcut: the bytes, their length, the name encoded."""
        named = {} if name is None else {FILENAME_HEADER: urllib.parse.quote(name, safe="")}
        sent = {"Content-Type": "application/octet-stream", **named, **(headers or {})}
        return self.call("POST", "/upload", login=login, token=token, body=data, headers=sent)

    def queued(self) -> dict[str, bytes]:
        """What the inbox holds, by name, the dot-files a watch skips included."""
        assert self.inbox is not None
        return {path.name: path.read_bytes() for path in self.inbox.iterdir() if path.is_file()}

    def call(
        self,
        method: str,
        target: str,
        *,
        login: str | None = OWNER_LOGIN,
        token: str | None = TOKEN,
        body: bytes = b"",
        headers: Mapping[str, str] | None = None,
    ) -> Answer:
        connection = self.connect()
        sent = {
            **({} if login is None else {LOGIN_HEADER: login}),
            **({} if token is None else {AUTHORIZATION_HEADER: f"Bearer {token}"}),
            **(headers or {}),
        }
        try:
            connection.request(method, target, body=body or None, headers=sent)
            response = connection.getresponse()
            return Answer(response.status, json.loads(response.read()), dict(response.getheaders()))
        finally:
            connection.close()

    def connect(self) -> http.client.HTTPConnection:
        host, port = self.server.server_address[:2]
        return http.client.HTTPConnection(str(host), port, timeout=10)

    def tracks(self, stem: str = "chill") -> tuple[Track, ...]:
        return manifest.read(manifest.path_for(self.manifests, stem)).tracks

    def commits(self) -> list[str]:
        return self.git("log", "--format=%s").splitlines()

    def commit_manifest(self, stem: str, *tracks: Track) -> Path:
        path = manifest.path_for(self.manifests, stem)
        renumbered = tuple(replace(track, position=index) for index, track in enumerate(tracks))
        document = Manifest(
            name=stem, spotify_id=None, owner=None, snapshot_id=None, tracks=renumbered
        )
        manifest.write(path, document)
        self.git("add", str(path))
        self.git("commit", "--quiet", "--message", f"add {stem}")
        return path

    def git(self, *arguments: str) -> str:
        result = subprocess.run(
            ["git", "-C", str(self.root), *arguments], capture_output=True, text=True, check=True
        )
        return result.stdout.strip()


def serving(
    root: Path,
    client: MusicBrainzClient,
    deezer: Deezer | None,
    *,
    clock: Callable[[], float] = time.monotonic,
    capability: str | None = None,
    youtube: RecordedVideos | None = None,
    imports: Path | None = None,
    pairing: Path | None = None,
    js_runtime: str | None = None,
    inbox: Path | None = None,
    upload_max: int = DEFAULT_MAX_BYTES,
) -> Server:
    """A server for ``root``'s manifests, on an ephemeral loopback port.

    yt-dlp is always a recording, so no test can reach YouTube by accident.
    """
    app = App(
        owner=OWNER_LOGIN,
        capability=capability,
        token=TOKEN,
        client=client,
        deezer=deezer,
        manifest_dir=root / "manifests",
        repository=Repository(root),
        clock=clock,
        youtube_tool=youtube or RecordedVideos(),
        imports=imports,
        pairing=pairing,
        js_runtime=js_runtime,
        inbox=inbox,
        upload_max=upload_max,
    )
    return Server(app, 0)


def start(server: Server, running: list[Server]) -> Server:
    # Polled for shutdown every 10ms rather than every half second, per test.
    threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
    running.append(server)
    return server
