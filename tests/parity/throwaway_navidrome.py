"""A real Navidrome 0.64.2, started for one parity run and thrown away after it.

It holds a made-up library and nothing else: three songs by an artist who
does not exist, enough filler that a full scan lasts long enough to send a second
``startScan`` into, and an empty audiobook library the cases write parts into.
Its accounts are the fake's: the owner, an admin, and a guest who is not one.
Nothing in it came from the owner's server, and nothing of the owner's reaches it.

**It has no route out.** It runs on a Docker network created ``--internal``,
so the container has no gateway: Last.fm, Spotify, Deezer, ListenBrainz and
Navidrome's own update check and insights are switched off as well, and would
find no network if they were not. An internal network cannot publish a port,
so the suite talks to the container's address on that bridge, which only this
host routes to. :meth:`ThrowawayNavidrome.outbound` reads its log for any sign
of a call out, and the last case fails on one.

The image is pinned by digest and never pulled here (``--pull never``): a gate
run that fetched an image would be a gate run that talked to the internet.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fake_navidrome import GUEST, GUEST_PASSWORD, OWNER, PASSWORD
from mutagen.oggopus import OggOpus

IMAGE = (
    "deluan/navidrome:0.64.2"
    "@sha256:38dc2727bfcfd5ede290f8ada114fc90368146f265ae4701ddddbcbe2a44ee52"
)

#: Everything that could call out, off, and the scanner left to the cases alone.
ENVIRONMENT = {
    "ND_ENABLEEXTERNALSERVICES": "false",
    "ND_ENABLEINSIGHTSCOLLECTOR": "false",
    "ND_LASTFM_ENABLED": "false",
    "ND_DEEZER_ENABLED": "false",
    "ND_LISTENBRAINZ_ENABLED": "false",
    "ND_COVERARTPRIORITY": "embedded, cover.*, folder.*, front.*",
    "ND_ARTISTARTPRIORITY": "artist.*, album/artist.*",
    "ND_SCANNER_SCHEDULE": "0",
    "ND_SCANNER_WATCHERWAIT": "0",
    "ND_AUTOIMPORTPLAYLISTS": "false",
    "ND_LOGLEVEL": "info",
}

#: What the log says once the first line above has taken.
EXTERNAL_OFF = "All external integrations are DISABLED!"

#: What Go's net package writes when a call out is tried; with no route, every one fails.
OUTBOUND_SIGNS = ("dial tcp", "no such host", "network is unreachable", "lookup ")

#: The made-up songs the cases play, title and ISRC, by an artist nobody is; the fake
#: holds them too.
SONGS = (
    ("Made Up One", "XXDW00000001"),
    ("Made Up Two", "XXDW00000002"),
    ("Made Up Three", "XXDW00000003"),
)
ARTIST = "Nobody Real"

#: Filler for the full scan to walk: on the dev server 400 files take about a second.
FILLER = 400

AUDIO = Path(__file__).parent.parent / "fixtures" / "audio" / "sine.opus"

READY_SECONDS = 60.0


class ThrowawayError(Exception):
    """The throwaway server could not be started, or not the way the suite needs it."""


@dataclass
class ThrowawayNavidrome:
    """One container on one internal network, and the directories it reads and writes."""

    name: str
    url: str
    books: Path

    @classmethod
    def start(cls, scratch: Path) -> ThrowawayNavidrome:
        name = f"deadwax-parity-{os.getpid()}"
        music, books, data = scratch / "music", scratch / "books", scratch / "data"
        for directory in (music, books, data):
            directory.mkdir()
        _made_up_library(music)
        _docker("network", "create", "--internal", "--label", "deadwax.parity=1", name)
        try:
            if _docker("network", "inspect", "-f", "{{.Internal}}", name).strip() != "true":
                raise ThrowawayError(
                    f"network {name} is not internal, so the server could call out"
                )
            _docker(*_run_arguments(name, music, books, data))
            address = _docker(
                "inspect", "-f", "{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}", name
            ).strip()
            server = cls(name, f"http://{address}:4533", books)
            server._set_up()
        except BaseException:
            _docker("rm", "-f", name, check=False)
            _docker("network", "rm", name, check=False)
            raise
        return server

    def stop(self) -> None:
        _docker("rm", "-f", self.name, check=False)
        _docker("network", "rm", self.name, check=False)

    def log(self) -> str:
        done = subprocess.run(
            ["docker", "logs", self.name], capture_output=True, text=True, check=True
        )
        return done.stdout + done.stderr

    def outbound(self) -> list[str]:
        """Every log line that reads as a call out of the container."""
        return [
            line for line in self.log().splitlines() if any(sign in line for sign in OUTBOUND_SIGNS)
        ]

    def place(self, folder: str, title: str) -> None:
        """A part written into ``folder`` of the audiobook library, tagged ``title``."""
        path = self.books / folder / f"{title}.opus"
        path.parent.mkdir(parents=True, exist_ok=True)
        _tagged(path, title=title, artist="A. Writer", album=folder.rsplit("/", 1)[-1])

    def _set_up(self) -> None:
        self._wait_ready()
        if EXTERNAL_OFF not in self.log():
            raise ThrowawayError(f"the log never said {EXTERNAL_OFF!r}")
        self._native("POST", "/auth/createAdmin", {"username": OWNER, "password": PASSWORD})
        login = self._native("POST", "/auth/login", {"username": OWNER, "password": PASSWORD})
        headers = {"X-ND-Authorization": f"Bearer {login['token']}"}
        guest = {"userName": GUEST, "name": GUEST, "password": GUEST_PASSWORD, "isAdmin": False}
        self._native("POST", "/api/user", guest, headers)
        self._native("POST", "/api/library", {"name": "Audiobooks", "path": "/books"}, headers)

    def _wait_ready(self) -> None:
        deadline = time.monotonic() + READY_SECONDS
        while time.monotonic() < deadline:
            try:
                with urllib.request.urlopen(f"{self.url}/ping", timeout=2):
                    return
            except (urllib.error.URLError, OSError):
                time.sleep(0.25)
        raise ThrowawayError(f"{self.name} did not answer within {READY_SECONDS:g}s:\n{self.log()}")

    def _native(
        self, method: str, path: str, body: dict[str, Any], headers: dict[str, str] | None = None
    ) -> Any:
        request = urllib.request.Request(
            f"{self.url}{path}",
            data=json.dumps(body).encode(),
            method=method,
            headers={"Content-Type": "application/json", **(headers or {})},
        )
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                return json.loads(response.read())
        except urllib.error.HTTPError as exc:
            raise ThrowawayError(f"{method} {path} answered {exc.code}: {exc.read()!r}") from exc


def _run_arguments(name: str, music: Path, books: Path, data: Path) -> list[str]:
    environment = [part for key, value in ENVIRONMENT.items() for part in ("-e", f"{key}={value}")]
    return [
        "run",
        "--detach",
        "--rm",
        "--pull",
        "never",
        "--name",
        name,
        "--label",
        "deadwax.parity=1",
        "--network",
        name,
        "--memory",
        "1g",
        "--user",
        f"{os.getuid()}:{os.getgid()}",
        "-v",
        f"{music}:/music:ro",
        "-v",
        f"{books}:/books:ro",
        "-v",
        f"{data}:/data",
        *environment,
        IMAGE,
    ]


def _made_up_library(music: Path) -> None:
    album = music / ARTIST / "Invented"
    album.mkdir(parents=True)
    for number, (title, isrc) in enumerate(SONGS, 1):
        _tagged(
            album / f"{number:02d}.opus", title=title, artist=ARTIST, album="Invented", isrc=isrc
        )
    filler = music / "Filler"
    filler.mkdir()
    for number in range(FILLER):
        _tagged(
            filler / f"{number:03d}.opus", title=f"Filler {number}", artist="Filler", album="Filler"
        )


def _tagged(path: Path, **tags: str) -> None:
    shutil.copyfile(AUDIO, path)
    audio = OggOpus(path)
    for key, value in tags.items():
        audio[key] = value
    audio.save()  # pyright: ignore[reportUnknownMemberType]


def _docker(*arguments: str, check: bool = True) -> str:
    if shutil.which("docker") is None:
        raise ThrowawayError(
            "docker is not installed, so there is no real Navidrome to compare with"
        )
    done = subprocess.run(["docker", *arguments], capture_output=True, text=True, check=False)
    if check and done.returncode != 0:
        hint = f" (docker pull {IMAGE} once, by hand)" if "No such image" in done.stderr else ""
        raise ThrowawayError(f"docker {arguments[0]} failed{hint}: {done.stderr.strip()}")
    return done.stdout
