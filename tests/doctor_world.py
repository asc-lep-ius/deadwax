"""The faked world ``deadwax doctor`` is tested in, shared by its two test modules.

Tools answer through a fake runner, Navidrome through ``tests/fake_navidrome.py``
and the phone path through a real ``request --serve`` on an ephemeral loopback
port, whose MusicBrainz, Deezer and yt-dlp all fail the test if asked anything.
The Tailscale node answers with the recordings in ``tests/fixtures/tailscale/``.
``tests/conftest.py`` loads it as a plugin for its ``served`` and ``world`` fixtures.
"""

from __future__ import annotations

import os
import socket
import subprocess
import threading
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, NoReturn

import pytest
from fake_navidrome import OWNER, PASSWORD, URL, FakeNavidrome
from request_phone import OWNER_LOGIN, TOKEN

from deadwax import features, home
from deadwax.acquire.processes import Result
from deadwax.doctor import checks
from deadwax.doctor import cli as doctor_cli
from deadwax.doctor.checks import Finding, Probe
from deadwax.request.deezer import Deezer
from deadwax.request.server import App, Server
from deadwax.resolve.musicbrainz import MusicBrainzClient
from deadwax.sync.repository import Repository

if TYPE_CHECKING:
    from collections.abc import Iterator, Sequence

NOW = datetime(2026, 11, 21, 12, 0, tzinfo=UTC)
FRESH_YTDLP = "2026.11.10"
#: Every feature but the two scenario 1 names.
ONLY_PHONE_AND_DOWNLOAD = "[features]\nbooks = false\nspotify-api = false\nversions = false\n"
UPSTREAMS = ("youtube", "musicbrainz", "deezer", "spotify", "acoustid")
TAILSCALE_FIXTURES = Path(__file__).parent / "fixtures" / "tailscale"
#: The request server's address as the recorded serve config names it.
RECORDED_TARGET = "127.0.0.1:8790"
TAILSCALE_READS: dict[tuple[str, ...], str] = {
    ("tailscale", "serve", "status", "--json"): "serve",
    ("tailscale", "status", "--json"): "status",
    ("tailscale", "debug", "prefs"): "prefs",
}


class Forbidden:
    """A transport or runner standing in for an upstream: any use of it fails the test."""

    def _refuse(self, name: str) -> NoReturn:
        pytest.fail(f"doctor reached an upstream through {name}")

    def request(self, *args: Any, **kwargs: Any) -> NoReturn:
        self._refuse(f"request{args}")

    def request_json(self, *args: Any, **kwargs: Any) -> NoReturn:
        self._refuse(f"request_json{args}")

    def open(self, *args: Any, **kwargs: Any) -> NoReturn:
        self._refuse(f"open{args}")

    def run(self, *args: Any, **kwargs: Any) -> NoReturn:
        self._refuse(f"run{args}")


@dataclass
class FakeTools:
    """``yt-dlp --version``, ``tesseract --list-langs`` and the three Tailscale reads.

    Each Tailscale read answers with its recorded fixture, ``<read>-<case>.json``,
    pointed at ``port``; ``tailscaled_down`` makes each answer as the CLI does
    with no daemon behind its socket.
    """

    port: int = 8790
    ytdlp: str = FRESH_YTDLP
    languages: tuple[str, ...] = ("eng", "deu", "osd")
    tailscale: dict[str, str] = field(
        default_factory=lambda: {"serve": "plain", "status": "plain", "prefs": "plain"}
    )
    tailscaled_down: bool = False
    calls: list[tuple[str, ...]] = field(default_factory=list[tuple[str, ...]])

    def run(self, argv: Sequence[str], *, timeout: float) -> Result:
        command = tuple(argv)
        self.calls.append(command)
        if command == ("yt-dlp", "--version"):
            return Result(command, 0, f"{self.ytdlp}\n", "")
        if command == ("tesseract", "--list-langs"):
            listed = "\n".join(self.languages)
            return Result(command, 0, f'List of available languages in "/usr" (3):\n{listed}\n', "")
        if command in TAILSCALE_READS:
            if self.tailscaled_down:
                said = "failed to connect to local tailscaled; it doesn't appear to be running"
                return Result(command, 1, "", f"{said}\n")
            read = TAILSCALE_READS[command]
            text = (TAILSCALE_FIXTURES / f"{read}-{self.tailscale[read]}.json").read_text()
            return Result(command, 0, text.replace(RECORDED_TARGET, f"127.0.0.1:{self.port}"), "")
        pytest.fail(f"doctor ran {command}, which it has no business running")


def git(root: Path, *arguments: str) -> str:
    return subprocess.run(
        ["git", "-C", str(root), *arguments], capture_output=True, text=True, check=True
    ).stdout.strip()


@dataclass
class World:
    home: Path
    library: Path
    env_file: Path
    navidrome: FakeNavidrome
    tools: FakeTools
    port: int
    missing_tools: set[str] = field(default_factory=set[str])
    cuda_failures: dict[Path, str] | None = field(default_factory=dict[Path, str])
    #: The image's environment, as its Dockerfile sets it, over the home alone.
    image_environ: dict[str, str] = field(default_factory=dict[str, str])
    #: Whether doctor runs in a container, and which paths are mounted there (#284).
    in_container: bool = False
    mounts: set[Path] = field(default_factory=set[Path])
    #: Which of the container's paths exist, such as the tailscale socket (#294).
    present: set[Path] = field(default_factory=set[Path])

    @property
    def spotdl_deno(self) -> Path:
        """Where ``spotdl --download-deno`` would leave deno: in the test, never the real home."""
        return self.home.parent / "spotdl" / "deno"

    @property
    def cache_tools(self) -> Path:
        """Where the image's entrypoint installs the downloaders (#159)."""
        return self.home / "cache" / "tools"

    def pinned(self, tool: str) -> None:
        """An install of ``tool`` under ``cache/tools/pinned/``, as a start leaves one."""
        (self.cache_tools / "pinned" / f"{tool}-0123456789abcdef").mkdir(parents=True)

    def failed(self, service: str, tool: str, at: str, reason: str) -> None:
        """The record ``service``'s start leaves when it cannot install ``tool`` (#178)."""
        failed = self.cache_tools / "failed"
        failed.mkdir(parents=True, exist_ok=True)
        (failed / f"{service}.{tool}").write_text(
            f"{at}\ncould not install {tool}: {reason}\n", encoding="utf-8"
        )

    def env(self, **changes: str) -> None:
        lines = dict(line.split("=", 1) for line in self.env_file.read_text().splitlines())
        lines.update(changes)
        self.env_file.write_text("".join(f"{key}={value}\n" for key, value in lines.items()))

    def switch_off(self, text: str) -> None:
        (self.home / features.CONFIG).write_text(text)

    def probe(self) -> Probe:
        environ = {home.HOME_VARIABLE: str(self.home), **self.image_environ}
        return Probe(
            home=self.home,
            env_file=self.env_file,
            environ=environ,
            values=home.settings(self.env_file, environ),
            switches=features.load(self.home / features.CONFIG),
            runner=self.tools,
            which=lambda name: None if name in self.missing_tools else f"/usr/bin/{name}",
            navidrome=self.navidrome,
            loopback=doctor_cli.loopback,
            cuda=lambda: self.cuda_failures,
            now=NOW,
            request_port=self.port,
            deno_candidates=(self.spotdl_deno,),
            in_container=self.in_container,
            mounted=lambda path: path in self.mounts,
            exists=lambda path: path in self.present,
        )

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Make ``deadwax doctor`` through the shell read this world."""

        def probe(*_: object) -> Probe:
            return self.probe()

        monkeypatch.setattr(doctor_cli, "_probe", probe)

    def findings(self) -> list[Finding]:
        return checks.run(self.probe())

    def finding(self, check: str) -> Finding:
        found = [finding for finding in self.findings() if finding.check == check]
        assert len(found) == 1, found
        return found[0]


@pytest.fixture
def served(tmp_path: Path) -> Iterator[Server]:
    """``request --serve`` over the home, on a free loopback port, upstreams forbidden."""
    root = tmp_path / "home"
    root.mkdir()
    (root / "manifests").mkdir()
    app = App(
        owner=OWNER_LOGIN,
        token=TOKEN,
        client=MusicBrainzClient("doctor@example.invalid", Forbidden()),
        deezer=Deezer(Forbidden()),
        manifest_dir=root / "manifests",
        repository=Repository(root),
        youtube_tool=Forbidden(),
    )
    server = Server(app, 0)
    threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
    yield server
    server.shutdown()
    server.server_close()


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, served: Server) -> World:
    """A healthy recommended setup: phone and download on, every prerequisite met."""
    for variable in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"):
        monkeypatch.delenv(variable, raising=False)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "gitconfig"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    root = tmp_path / "home"
    monkeypatch.setenv(home.HOME_VARIABLE, str(root))
    git(root, "init", "--quiet", "--initial-branch", "main")
    git(root, "config", "deadwax.branch", "main")
    git(root, "config", "user.name", "deadwax")
    git(root, "config", "user.email", "deadwax@example.invalid")
    git(root, "config", "commit.gpgsign", "false")
    (root / ".gitignore").write_text("cache/\nsecrets/\n")
    git(root, "add", ".gitignore")
    git(root, "commit", "--quiet", "--message", "start")
    library = tmp_path / "library"
    library.mkdir()
    env_file = root / "secrets" / ".env"
    env_file.parent.mkdir()
    env_file.write_text(
        f"DEADWAX_LIBRARY_ROOT={library}\n"
        f"NAVIDROME_URL={URL}\nNAVIDROME_USER={OWNER}\nNAVIDROME_PASSWORD={PASSWORD}\n"
        f"REQUEST_OWNER_LOGIN={OWNER_LOGIN}\nREQUEST_TOKEN={TOKEN}\n"
        "MUSICBRAINZ_CONTACT=doctor@example.invalid\n"
    )
    env_file.chmod(0o600)
    port = served.server_address[1]
    found = World(root, library, env_file, FakeNavidrome(), FakeTools(port=port), port)
    found.switch_off(ONLY_PHONE_AND_DOWNLOAD)
    return found


@pytest.fixture
def read_only_tools(world: World) -> Iterator[Path]:
    """``world``'s ``cache/tools``, there and not writable by its user."""
    if os.geteuid() == 0:
        pytest.skip("root writes any directory")
    world.cache_tools.mkdir(parents=True)
    world.cache_tools.chmod(0o500)
    yield world.cache_tools
    world.cache_tools.chmod(0o700)


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]
