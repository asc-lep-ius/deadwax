"""Recorded upstream responses, and the transports that replay them.

Nothing in this suite reaches the network. Every fixture under
``tests/fixtures/spotify/`` and ``tests/fixtures/musicbrainz/`` is a trimmed-down
recording of a real response, replayed by request path, so a test that reaches
for an endpoint nobody recorded fails loudly rather than quietly going to the
network. The one socket the suite opens is ``request --serve``'s own, on
127.0.0.1, since where it listens is what that module's identity gate rests
on: see ``tests/request_phone.py``.

The MusicBrainz half also replaces the clock. :class:`FakeClock` moves only when
the rate limiter sleeps on it, so the timestamps a run leaves behind are the
limiter's own behaviour rather than the machine's, and a ten-request run costs
no wall-clock seconds while still proving it would have taken ten.

The acquire half replaces the process runner instead of a transport, because
what it drives is spotDL and yt-dlp rather than an HTTP API. Same principle:
the recordings in ``tests/fixtures/ytdlp/`` and ``tests/fixtures/spotdl/`` are
what those two really printed, and no test starts a process or reaches
YouTube.
"""

from __future__ import annotations

import csv
import io
import json
import logging
import re
import subprocess
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import parse_qs, urlsplit

import pytest
from fake_navidrome import OWNER, PASSWORD, URL, FakeNavidrome
from fake_navidrome import fixture as fixture_of_navidrome
from recorded_search import RecordedDeezer, record_searches
from request_phone import Phone, RecordedVideos, serving, start

from deadwax.acquire import artwork as artwork_module
from deadwax.acquire import processes as processes_module
from deadwax.acquire import runner as acquire_runner
from deadwax.acquire import thumbnails as thumbnails_module
from deadwax.acquire import ytdlp as ytdlp_module
from deadwax.acquire.pacing import Pacer
from deadwax.acquire.processes import Result, ToolUnavailableError
from deadwax.acquire.runner import SECONDS_BETWEEN_TRACKS
from deadwax.cli import main
from deadwax.library import layout
from deadwax.resolve import musicbrainz as musicbrainz_module
from deadwax.resolve.musicbrainz import RateLimiter, escape
from deadwax.snapshot import transport as transport_module
from deadwax.snapshot.jsonread import (
    as_object,
    read_int,
    read_object,
    read_objects,
    read_str,
    read_strs,
)
from deadwax.snapshot.transport import SpotifyError, SpotifyHTTPError
from deadwax.sync.repository import Repository

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Mapping, Sequence

    from deadwax.request.server import Server
    from deadwax.snapshot.jsonread import JsonObject
    from deadwax.snapshot.manifest import Manifest

#: ``deadwax doctor``'s faked world: its ``served`` and ``world`` fixtures.
pytest_plugins = ("doctor_world",)

FIXTURES = Path(__file__).parent / "fixtures" / "spotify"
MB_FIXTURES = Path(__file__).parent / "fixtures" / "musicbrainz"

LATE_NIGHT_ID = "3cEYpjA9oz9GiPac4AsH4n"
ODDS_AND_ENDS_ID = "1BxfuPKGuaTgP7aM0Bbdwr"
DISCOVER_WEEKLY_ID = "37i9dQZEVXcJZyENOWUFo7"

TOKEN_PATH = "/api/token"
ME_PATH = "/v1/me"
PLAYLISTS_PATH = "/v1/me/playlists"
SAVED_TRACKS_PATH = "/v1/me/tracks"


def playlist_path(playlist_id: str) -> str:
    return f"/v1/playlists/{playlist_id}"


def tracks_path(playlist_id: str) -> str:
    return f"/v1/playlists/{playlist_id}/tracks"


def recorded(name: str) -> JsonObject:
    """One recorded response, fresh each call."""
    return as_object(json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8")))


def not_found(path: str) -> SpotifyHTTPError:
    """The 404 Spotify answers with for a playlist this app may not read."""
    body = read_object(recorded("error_404"), "error")
    return SpotifyHTTPError(404, path, read_str(body, "message") or "")


@dataclass(frozen=True)
class Sent:
    """One request the code under test made."""

    method: str
    url: str
    headers: dict[str, str]
    form: dict[str, str]


class RecordedTransport:
    """A :class:`~deadwax.snapshot.transport.Transport` backed by fixtures."""

    def __init__(
        self,
        pages: Mapping[str, list[JsonObject]],
        failures: Mapping[str, SpotifyError] | None = None,
    ) -> None:
        self._pages = {path: list(queue) for path, queue in pages.items()}
        self._failures = dict(failures or {})
        self._page_failures: dict[str, int] = {}
        self.sent: list[Sent] = []

    @property
    def calls(self) -> list[str]:
        return [f"{request.method} {request.url}" for request in self.sent]

    def fail(self, path: str, error: SpotifyError) -> None:
        """Make one endpoint start failing, mid-run."""
        self._failures[path] = error

    def fail_from_offset(self, path: str, offset: int) -> None:
        """Make one endpoint serve its early pages and then die partway through."""
        self._page_failures[path] = offset

    def request(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        form: Mapping[str, str] | None = None,
    ) -> JsonObject:
        path = urlsplit(url).path
        offset = int((parse_qs(urlsplit(url).query).get("offset") or ["0"])[0])
        self.sent.append(Sent(method, url, dict(headers or {}), dict(form or {})))
        failure = self._failures.get(path)
        if failure is not None:
            raise failure
        dies_at = self._page_failures.get(path)
        if dies_at is not None and offset >= dies_at:
            raise SpotifyError(f"{path} failed mid-request at offset {offset}")
        queue = self._pages.get(path)
        if queue is None:
            raise AssertionError(f"no recorded response for {method} {path}")
        if len(queue) == 1:
            return deepcopy(queue[0])
        # Multi-page endpoints are selected by offset rather than consumed in
        # order, so running the same snapshot twice replays the same pages.
        for page in queue:
            if read_int(page, "offset") == offset:
                return deepcopy(page)
        raise AssertionError(f"no recorded page at offset {offset} for {path}")


@pytest.fixture
def spotify_api() -> RecordedTransport:
    """An account with two owned playlists, one editorial, one followed, and likes."""
    return RecordedTransport(
        {
            TOKEN_PATH: [recorded("token")],
            ME_PATH: [recorded("me")],
            PLAYLISTS_PATH: [recorded("me_playlists")],
            SAVED_TRACKS_PATH: [recorded("saved_tracks")],
            playlist_path(LATE_NIGHT_ID): [recorded("playlist_late_night")],
            tracks_path(LATE_NIGHT_ID): [
                recorded("late_night_tracks_page1"),
                recorded("late_night_tracks_page2"),
            ],
            tracks_path(ODDS_AND_ENDS_ID): [recorded("odds_and_ends_tracks")],
        },
        {
            # Editorial playlists answer 404 to any app not in extended mode.
            playlist_path(DISCOVER_WEEKLY_ID): not_found(playlist_path(DISCOVER_WEEKLY_ID)),
            tracks_path(DISCOVER_WEEKLY_ID): not_found(tracks_path(DISCOVER_WEEKLY_ID)),
        },
    )


@pytest.fixture
def env_file(tmp_path: Path) -> Path:
    """A credentials file with values that are obviously not real credentials."""
    path = tmp_path / "env"
    path.write_text(
        "SPOTIFY_CLIENT_ID=test-client-id\n"
        "SPOTIFY_CLIENT_SECRET=test-client-secret\n"
        "SPOTIFY_REFRESH_TOKEN=test-refresh-token\n"
        f"MUSICBRAINZ_CONTACT={TEST_CONTACT}\n"
        f"YOUTUBE_COOKIES_FILE={path.parent / TEST_COOKIE_JAR}\n",
        encoding="utf-8",
    )
    path.chmod(0o600)
    (path.parent / TEST_COOKIE_JAR).write_text(COOKIE_JAR, encoding="utf-8")
    return path


@dataclass(frozen=True)
class SnapshotRun:
    """``deadwax snapshot`` pointed at the recorded account and a temp directory."""

    manifests: Path
    env_file: Path
    api: RecordedTransport

    def __call__(self, *arguments: str) -> int:
        return main(
            [
                "snapshot",
                "--env-file",
                str(self.env_file),
                "--manifest-dir",
                str(self.manifests),
                *arguments,
            ]
        )

    def manifest(self, stem: str) -> JsonObject:
        return as_object(json.loads(self.path(stem).read_text(encoding="utf-8")))

    def path(self, stem: str) -> Path:
        return self.manifests / f"{stem}.json"


@pytest.fixture
def snapshot_run(
    monkeypatch: pytest.MonkeyPatch,
    spotify_api: RecordedTransport,
    env_file: Path,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> SnapshotRun:
    """Substitute the transport, so a run reaches fixtures instead of the network."""
    monkeypatch.setattr(transport_module, "UrllibTransport", lambda: spotify_api)
    caplog.set_level(logging.INFO)
    return SnapshotRun(tmp_path / "manifests", env_file, spotify_api)


# --- MusicBrainz ------------------------------------------------------------

TEST_CONTACT = "deadwax@example.invalid"

#: The ISRCs the Spotify fixtures carry, and what MusicBrainz answers for each.
SMOKESTACK_ISRC = "USMC15746289"
TOMORROW_ISRC = "GBAYE0601498"
LAYLA_ISRC = "USSM18700123"
LIKED_ISRC = "GBAYE0601499"
#: Recorded with an empty ``recordings`` array: a real ISRC MusicBrainz has yet
#: to hear of, which is the case that must be retried rather than cached.
UNMATCHED_ISRC = "USSM18400321"

SMOKESTACK_MBID = "4c1d6a6e-7f1d-4a0e-9a3d-1f8b2c5d9e11"
TOMORROW_MBID = "b9ad642e-b012-41c7-b72a-42cf4911f9ff"
#: The lower of the two ids the Layla fixture returns, and the one a run must
#: pick however the server ordered them.
LAYLA_MBID = "3a8d1c40-6b29-4f7e-8d05-9c1b7e2a4f68"
LIKED_MBID = "d41f6c0a-2e58-4b93-a7c1-0b5e8d3f9a22"

#: Two recordings of Massive Attack's "Teardrop", answered with their genres and
#: their artist's (#26). The album version has two genres with two votes; the
#: other lists none of its own, so its artist's stand in.
TEARDROP_MBID = "7095027c-95e9-4af8-a879-1ebd83217096"
TEARDROP_BARE_MBID = "d15407b2-c865-4683-ac27-f5158369bc97"
MASSIVE_ATTACK_MBID = "10adbe5e-a2c0-4bf3-8249-2b4cbf6e6ca8"

#: A recording search's path ends here. search_teardrop.json answers any search
#: no test recorded a better answer for: what #31's strict search found for
#: "teardrop massive attack". The 1998 album recording in it is looked up with
#: its ISRCs; it lists three, and the first in sorted order is the one a
#: requested row carries.
SEARCH_PATH_END = "recording"
#: Where an artist search is sent, as a recording search is sent to ``recording``.
ARTIST_SEARCH_PATH_END = "artist"
TEARDROP_1998_MBID = "f3bba4cd-8018-468b-902e-bc8f029593e5"
TEARDROP_1998_ISRC = "GBAAA0600010"
TEARDROP_1998_LENGTH_MS = 330026

#: A search for the recordings carrying any of a list of ISRCs, as ``request`` sends it.
_ISRC_SEARCH = re.compile(r"isrc:\(([A-Z0-9]{12}(?: OR [A-Z0-9]{12})*)\)")


def built[T](transport: T) -> Callable[..., T]:
    """A stand-in for a transport's constructor: ``transport`` whatever it is built with."""

    def build(**_options: object) -> T:
        return transport

    return build


def mb_recorded(name: str) -> JsonObject:
    """One recorded MusicBrainz response, fresh each call."""
    return as_object(json.loads((MB_FIXTURES / f"{name}.json").read_text(encoding="utf-8")))


def mb_error(
    status: int, name: str, url: str = "https://musicbrainz.org/ws/2/isrc/"
) -> SpotifyHTTPError:
    """The error MusicBrainz answers with, carrying its own recorded wording."""
    return SpotifyHTTPError(status, url, read_str(mb_recorded(name), "error") or "")


def service_unavailable() -> SpotifyHTTPError:
    """The 503 every request gets once the rate limit has been tripped."""
    return mb_error(503, "error_503")


class FakeClock:
    """A monotonic clock that moves only when something sleeps on it."""

    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


class RecordedMusicBrainz:
    """A :class:`~deadwax.snapshot.transport.Transport` answering ISRC lookups."""

    def __init__(self, answers: Mapping[str, JsonObject], clock: FakeClock) -> None:
        self._answers = dict(answers)
        self._clock = clock
        self._fail_after: int | None = None
        self._failure: SpotifyError | None = None
        self._searches: dict[str, JsonObject] = {}
        self._artist_searches: dict[str, JsonObject] = {}
        self._isrc_index: JsonObject | None = None
        self.sent: list[Sent] = []
        #: The clock reading at each request, which is what proves the spacing.
        self.at: list[float] = []

    @property
    def isrcs(self) -> list[str]:
        """The last path segment of every request: an ISRC, or a recording's MBID."""
        return [request.url.rsplit("/", 1)[-1].partition("?")[0] for request in self.sent]

    def answer(self, isrc: str, recording_mbid: str) -> None:
        """Register one more recording, for a test needing more than the fixtures carry."""
        self._answers[isrc] = {"isrc": isrc, "recordings": [{"id": recording_mbid}]}

    def answer_with(self, identifier: str, payload: JsonObject) -> None:
        """Answer any lookup whose path ends in ``identifier``: an ISRC or an MBID."""
        self._answers[identifier] = payload

    def answer_search(self, query: str, payload: JsonObject) -> None:
        """Answer the search sending exactly ``query``.

        From then on a search nobody recorded is refused, so a change to the
        query cannot pass on an old recording.
        """
        self._searches[query] = payload

    def answer_artist_search(self, name: str, payload: JsonObject) -> None:
        """Answer the search by name for ``name`` with ``payload``.

        A name nobody recorded finds no artist, as MusicBrainz answers a name it
        does not know.
        """
        self._artist_searches[artist_query(name)] = payload

    @property
    def artist_searches(self) -> list[str]:
        """The query of every artist search sent, in order."""
        return [
            query
            for request in self.sent
            if urlsplit(request.url).path.endswith(f"/{ARTIST_SEARCH_PATH_END}")
            and (query := _query_of(request.url)) is not None
        ]

    def index_isrcs(self, payload: JsonObject) -> None:
        """Answer a search for ``isrc:(A OR B …)`` with ``payload``'s recordings carrying one."""
        self._isrc_index = payload

    @property
    def searches(self) -> list[str]:
        """The query of every search sent, in order."""
        return [query for request in self.sent if (query := _query_of(request.url)) is not None]

    def fail_after(self, requests: int, error: SpotifyError) -> None:
        """Serve this many lookups, then start failing — an outage mid-run."""
        self._fail_after = requests
        self._failure = error

    def recover(self) -> None:
        """End the outage, for a test about what the next run has to pay for."""
        self._fail_after = None
        self._failure = None

    def request(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        form: Mapping[str, str] | None = None,
    ) -> JsonObject:
        self.sent.append(Sent(method, url, dict(headers or {}), dict(form or {})))
        self.at.append(self._clock())
        if self._failure is not None and len(self.sent) > (self._fail_after or 0):
            raise self._failure
        isrc = self.isrcs[-1]
        if isrc == ARTIST_SEARCH_PATH_END:
            found = self._artist_searches.get(_query_of(url) or "")
            return deepcopy(found) if found is not None else {"count": 0, "artists": []}
        if isrc == SEARCH_PATH_END and (self._searches or self._isrc_index is not None):
            return self._searched(url, _query_of(url) or "")
        answer = self._answers.get(isrc)
        if answer is None:
            # MusicBrainz 404s an ISRC it has never been told about at all.
            raise mb_error(404, "error_404", url)
        return deepcopy(answer)

    def _searched(self, url: str, query: str) -> JsonObject:
        if query in self._searches:
            return deepcopy(self._searches[query])
        isrcs = _ISRC_SEARCH.fullmatch(query)
        if isrcs is not None and self._isrc_index is not None:
            asked = set(isrcs.group(1).split(" OR "))
            carrying = [
                recording
                for recording in read_objects(self._isrc_index, "recordings")
                if asked & set(read_strs(recording, "isrcs"))
            ]
            return {"count": len(carrying), "offset": 0, "recordings": deepcopy(carrying)}
        raise SpotifyHTTPError(400, url, f"no search was recorded for {query!r}")


def artist_query(name: str) -> str:
    """The query the client sends to search for an artist named ``name``."""
    literal = escape(name)
    return f'artist:"{literal}" OR alias:"{literal}"'


def _query_of(url: str) -> str | None:
    return (parse_qs(urlsplit(url).query).get("query") or [None])[0]


class RoutingTransport:
    """One transport over both upstreams, so a pipeline run can use both."""

    def __init__(self, spotify: RecordedTransport, musicbrainz: RecordedMusicBrainz) -> None:
        self._spotify = spotify
        self._musicbrainz = musicbrainz

    def request(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        form: Mapping[str, str] | None = None,
    ) -> JsonObject:
        upstream = self._musicbrainz if "musicbrainz.org" in urlsplit(url).netloc else self._spotify
        return upstream.request(method, url, headers=headers, form=form)


@pytest.fixture
def mb_clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def musicbrainz_api(mb_clock: FakeClock) -> RecordedMusicBrainz:
    """Every ISRC the Spotify fixtures carry, including one with no match, and Teardrop."""
    return RecordedMusicBrainz(
        {
            SMOKESTACK_ISRC: mb_recorded("isrc_smokestack"),
            TOMORROW_ISRC: mb_recorded("isrc_tomorrow"),
            LAYLA_ISRC: mb_recorded("isrc_layla_two_recordings"),
            LIKED_ISRC: mb_recorded("isrc_liked"),
            UNMATCHED_ISRC: mb_recorded("isrc_no_recordings"),
            TEARDROP_MBID: mb_recorded("recording_teardrop"),
            TEARDROP_BARE_MBID: mb_recorded("recording_teardrop_no_genres"),
            SEARCH_PATH_END: mb_recorded("search_teardrop"),
            TEARDROP_1998_MBID: mb_recorded("recording_teardrop_isrcs"),
        },
        mb_clock,
    )


@dataclass(frozen=True)
class ResolveRun:
    """``deadwax resolve`` pointed at recorded lookups and a home that is a data repo."""

    root: Path
    manifests: Path
    cache: Path
    env_file: Path
    api: RecordedMusicBrainz
    clock: FakeClock

    def __call__(self, *arguments: str) -> int:
        return main(
            [
                "resolve",
                "--env-file",
                str(self.env_file),
                "--manifest-dir",
                str(self.manifests),
                "--cache",
                str(self.cache),
                *arguments,
            ]
        )

    def manifest(self, stem: str) -> JsonObject:
        return as_object(json.loads(self.path(stem).read_text(encoding="utf-8")))

    def path(self, stem: str) -> Path:
        return self.manifests / f"{stem}.json"

    def mbids(self, stem: str) -> list[str | None]:
        return [
            read_str(track, "musicbrainz_recording_id")
            for track in read_objects(self.manifest(stem), "tracks")
        ]

    def commit(self, path: Path) -> None:
        """Commit ``path`` as snapshot or request would have, before resolve sees it."""
        git(self.root, "add", "--", str(path))
        git(self.root, "commit", "--quiet", "--message", f"given {path.stem}")

    def log(self) -> list[str]:
        """Every commit's subject, newest first."""
        return git(self.root, "log", "--format=%s").splitlines()

    def status(self) -> str:
        return git(self.root, "status", "--porcelain")


@pytest.fixture
def resolve_run(
    monkeypatch: pytest.MonkeyPatch,
    musicbrainz_api: RecordedMusicBrainz,
    mb_clock: FakeClock,
    env_file: Path,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> ResolveRun:
    """Substitute both the transport and the clock the rate limiter sleeps on.

    The home is empty when resolve first runs in it, as a newcomer's is after
    ``deadwax init``, and made a repo by the fixture so manifests can be given.
    """
    for variable in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"):
        monkeypatch.delenv(variable, raising=False)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "gitconfig"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    root = tmp_path / "home"
    root.mkdir()
    monkeypatch.setenv("DEADWAX_HOME", str(root))
    Repository.for_home(root)
    monkeypatch.setattr(transport_module, "UrllibTransport", built(musicbrainz_api))
    monkeypatch.setattr(
        musicbrainz_module,
        "RateLimiter",
        lambda: RateLimiter(sleep=mb_clock.sleep, clock=mb_clock),
    )
    caplog.set_level(logging.INFO)
    return ResolveRun(
        root,
        root / "manifests",
        tmp_path / "cache" / "mb.sqlite",
        env_file,
        musicbrainz_api,
        mb_clock,
    )


# --- acquire ----------------------------------------------------------------

SMOKESTACK_VIDEO = "StudioSmoke"
SMOKESTACK_SPOTIFY_ID = "0eGsygTp906u18L0Oimnem"

#: An empty cookie jar. These tests care that the path reaches both tools, not
#: what is in it — and a fixture holding a real session would be a credential.
TEST_COOKIE_JAR = "youtube-cookies.txt"
COOKIE_JAR = "# Netscape HTTP Cookie File\n"

YTDLP_FIXTURES = Path(__file__).parent / "fixtures" / "ytdlp"
SPOTDL_FIXTURES = Path(__file__).parent / "fixtures" / "spotdl"


def tool_output(directory: Path, name: str) -> str:
    """One recording of what yt-dlp or spotDL said."""
    return (directory / name).read_text(encoding="utf-8")


@dataclass
class Download:
    """What spotDL does when asked for one video, in a world with no network."""

    stdout: str = ""
    returncode: int = 0
    #: The ISRC whose file appears in the library, or ``None`` for "nothing landed".
    writes: str | None = None


class RecordedTools:
    """A :class:`~deadwax.acquire.processes.Runner` answering from fixtures.

    Asserting on :attr:`calls` is how the suite proves the expensive scenarios:
    a re-run that asks nobody anything, a dry run that asks nobody anything, and
    an override that skips the search but not the download.
    """

    def __init__(self, library_root: Path) -> None:
        self.library_root = library_root
        self.calls: list[tuple[str, ...]] = []
        self.search_stdout = ""
        self.search_stderr = ""
        self.search_returncode = 0
        self.downloads: dict[str, Download] = {}
        #: ``None`` means fpcalc is not installed. A mapping of path to fpcalc
        #: stdout turns it on for one test.
        self.fingerprints: dict[str, str] | None = None
        self.default_download = Download()
        #: The second download path: yt-dlp fetching a video directly, for a
        #: track with no Spotify record for spotDL to tag from.
        self.direct: dict[str, Download] = {}
        self.default_direct = Download(writes="written")
        #: The run's clock, when a test wants to know *when* each call went out.
        #: :attr:`at` then holds one reading per entry in :attr:`calls`.
        self.clock: FakeClock | None = None
        self.at: list[float] = []

    def serves(
        self, video_id: str, isrc: str | None = None, *, stdout: str = "", returncode: int = 0
    ) -> None:
        """Register what happens when this video is downloaded."""
        self.downloads[video_id] = Download(stdout, returncode, isrc)

    def answers_search_with(self, stdout: str = "", stderr: str = "") -> None:
        self.search_stdout = stdout
        self.search_stderr = stderr

    def fail_searches(self, stderr: str, returncode: int = 2) -> None:
        """A search that did not run at all, as opposed to one that found nothing."""
        self.search_stderr = stderr
        self.search_returncode = returncode

    @property
    def searches(self) -> list[tuple[str, ...]]:
        """yt-dlp listing candidates, not yt-dlp fetching one.

        The tool has two jobs now, and conflating them would let a test that
        asserts "this asked nobody anything" pass while a download went out.
        """
        return [argv for argv in self.calls if argv[0] == "yt-dlp" and "--remux-video" not in argv]

    @property
    def attempted(self) -> list[str]:
        """The video id of every download this run tried, in order."""
        return [
            argv[2].partition("|")[0].rpartition("=")[2]
            for argv in self.calls
            if argv[0] == "spotdl"
        ]

    @property
    def fetched_directly(self) -> list[tuple[str, ...]]:
        """Every yt-dlp invocation that downloaded rather than listed."""
        return [argv for argv in self.calls if argv[0] == "yt-dlp" and "--remux-video" in argv]

    def serves_video(self, video_id: str, *, writes: bool = True, returncode: int = 0) -> None:
        """Register what happens when yt-dlp is asked for this video directly."""
        self.direct[video_id] = Download("", returncode, "written" if writes else None)

    def run(self, argv: Sequence[str], *, timeout: float) -> Result:
        command = tuple(argv)
        if command[0] == "fpcalc":
            # Not installed, unless a test says otherwise. Fingerprinting is a
            # dedupe safeguard rather than an identity, so the default for the
            # suite is the degraded path every machine without it takes.
            if self.fingerprints is None:
                raise ToolUnavailableError("fpcalc is not on PATH")
            self._record(command)
            return Result(command, 0, self.fingerprints.get(command[-1], _FPCALC_DEFAULT), "")
        self._record(command)
        if command[0] == "yt-dlp":
            if "--remux-video" in command:
                return self._fetch_directly(command)
            return Result(command, self.search_returncode, self.search_stdout, self.search_stderr)
        return self._download(command)

    @property
    def video_fetches_at(self) -> list[float]:
        """When each video fetch went out, by either downloader."""
        return [
            when
            for argv, when in zip(self.calls, self.at, strict=True)
            if argv[0] == "spotdl" or (argv[0] == "yt-dlp" and "--remux-video" in argv)
        ]

    def _record(self, command: tuple[str, ...]) -> None:
        self.calls.append(command)
        self.at.append(self.clock() if self.clock is not None else 0.0)

    def _fetch_directly(self, command: tuple[str, ...]) -> Result:
        """What yt-dlp does for one video, in a world with no network.

        The file lands where the output template says rather than at a fixed
        path, because *that* is the half deadwax is responsible for: yt-dlp
        fills in the extension and deadwax decides everything to the left of
        it. Real audio, so the tags deadwax writes afterwards are really
        written.
        """
        video_id = command[-1].rpartition("=")[2]
        outcome = self.direct.get(video_id, self.default_direct)
        if outcome.writes is not None:
            template = command[command.index("--output") + 1]
            path = Path(template.replace("%%", "%").replace("%(ext)s", "opus"))
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(SILENT_OPUS.read_bytes())
        return Result(command, outcome.returncode, outcome.stdout, "")

    def _download(self, command: tuple[str, ...]) -> Result:
        video_id = command[2].partition("|")[0].rpartition("=")[2]
        outcome = self.downloads.get(video_id, self.default_download)
        if outcome.writes is not None:
            # What spotDL actually does: a real file, in staging, under its own
            # artist/album layout, with no ISRC anywhere -- it renders the field
            # empty (#12). Real audio rather than a placeholder, because deadwax
            # now tags it and a byte string would never have caught that.
            path = (
                layout.staging_root(self.library_root) / "Howlin' Wolf" / "Moanin'" / "Track.opus"
            )
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(SILENT_OPUS.read_bytes())
        return Result(command, outcome.returncode, outcome.stdout, "")


#: Where the suite says deno is. Pinned rather than looked up, so no result
#: depends on whether the machine running the tests has installed one.
FAKE_DENO = "/opt/deno/bin/deno"

#: A real one-second Ogg Opus, so the tagging deadwax does is exercised rather
#: than stood in for. 549 bytes.
SILENT_OPUS = Path(__file__).parent / "fixtures" / "audio" / "silence.opus"
#: A real one-second AAC in MP4, which an .m4b audiobook is under another suffix.
SILENT_M4A = Path(__file__).parent / "fixtures" / "audio" / "silence.m4a"


def audiobook(path: Path, *, title: str | None = None, author: str | None = None) -> Path:
    """A dropped audiobook at ``path``: the silent MP4, tagged as Audible tags an .m4b."""
    from mutagen.mp4 import MP4

    path.write_bytes(SILENT_M4A.read_bytes())
    tagged = MP4(path)
    if tagged.tags is None:
        tagged.add_tags()
    if title is not None:
        tagged["\xa9nam"] = [title]
        tagged["\xa9alb"] = [title]
    if author is not None:
        tagged["\xa9ART"] = [author]
    tagged.save()  # pyright: ignore[reportUnknownMemberType]
    return path


def audio_packets(path: Path) -> list[bytes]:
    """Every Ogg packet after the two headers: the audio itself, page framing aside.

    What "the audio was not touched" means for an Opus file whose tags grew: the
    comment header may spill onto another page and renumber every page after
    it, but not one packet of sound changes.
    """
    from mutagen.ogg import OggPage

    pages: list[OggPage] = []
    with path.open("rb") as stream:
        while True:
            try:
                pages.append(OggPage(stream))
            except EOFError:
                break
    packets: list[bytes] = OggPage.to_packets(pages)  # pyright: ignore[reportUnknownMemberType]
    return packets[2:]


def a_jpeg(size: int = 4096) -> bytes:
    """Bytes that pass for a photograph: the JPEG magic, bulk, and an end marker.

    Not a real image. Nothing in the path decodes one — mutagen stores the blob
    and :func:`deadwax.acquire.thumbnails.usable` checks the magic and the
    length — so a recording of a real thumbnail would only be four kilobytes of
    fixture proving something no code asks.
    """
    body = b"\xff\xd8\xff" + b"\x00" * (size - 5) + b"\xff\xd9"
    assert len(body) == size
    return body


#: YouTube's grey "this video has no thumbnail" placeholder is served with a
#: 200 and comes back about a kilobyte. Short enough that ``usable`` rejects it.
PLACEHOLDER_JPEG = a_jpeg(1024)


class RecordedImages:
    """What ``i.ytimg.com`` answers, per URL.

    An unrecorded URL is a 404, which is the honest default: ``maxresdefault``
    does not exist for most videos, and a fetcher that did not walk down the
    ladder would pass a test that recorded only the top rung.

    A plain class rather than a dataclass, like :class:`RecordedTools` beside
    it: ``field(default_factory=dict)`` comes out as ``dict[Unknown, Unknown]``
    under the strict type checker this suite is held to.
    """

    def __init__(self) -> None:
        self.responses: dict[str, bytes | Exception] = {}
        self.asked: list[str] = []
        #: Raised for every URL, whatever is recorded. How a test says "this
        #: address is refused" rather than "this video is missing".
        self.always: Exception | None = None
        #: Called with the URL before each answer. How a test observes *when* a
        #: fetch happened relative to everything else the run was doing.
        self.observer: Callable[[str], None] | None = None

    def serves(self, video_id: str, name: str, body: bytes) -> None:
        self.responses[thumbnails_module.THUMBNAIL_URL.format(video_id=video_id, name=name)] = body

    def refuses(self, video_id: str, name: str, error: Exception) -> None:
        self.responses[thumbnails_module.THUMBNAIL_URL.format(video_id=video_id, name=name)] = error

    def refuses_everything(self, error: Exception) -> None:
        self.always = error

    def fetch(self, url: str, *, timeout: float) -> bytes:
        self.asked.append(url)
        if self.observer is not None:
            self.observer(url)
        if self.always is not None:
            raise self.always
        answer = self.responses.get(url)
        if answer is None:
            raise thumbnails_module.Missing(f"{url} does not exist")
        if isinstance(answer, Exception):
            raise answer
        return answer


#: What fpcalc prints for a file no test gave a specific answer for.
_FPCALC_DEFAULT = '{"fingerprint": "AQADtGENERIC", "duration": 210.0}'


@dataclass(frozen=True)
class AcquireRun:
    """``deadwax acquire`` pointed at recorded tools and a temp library."""

    manifests: Path
    library: Path
    unmatched: Path
    overrides: Path
    env_file: Path
    tools: RecordedTools
    clock: FakeClock
    images: RecordedImages
    #: Pointed into the temp directory and absent unless a test writes it. The
    #: default is a relative path, so without this a test would pick up the
    #: repo's own selection.txt and silently run against a different library.
    selection: Path
    #: The same, for banned.csv (#55): absent unless a test writes it.
    banned: Path
    #: The fingerprint index kept between runs (#58). Its default is relative
    #: too, and would otherwise be written into the repo's own cache/.
    fingerprint_cache: Path

    def __call__(self, *arguments: str) -> int:
        return main(
            [
                "acquire",
                "--manifest-dir",
                str(self.manifests),
                "--library",
                str(self.library),
                "--unmatched",
                str(self.unmatched),
                "--overrides",
                str(self.overrides),
                "--env-file",
                str(self.env_file),
                "--selection",
                str(self.selection),
                "--banned",
                str(self.banned),
                "--fingerprint-cache",
                str(self.fingerprint_cache),
                *arguments,
            ]
        )

    def given_selection(self, *names: str) -> Path:
        self.selection.write_text("\n".join(names) + "\n", encoding="utf-8")
        return self.selection

    def given_library_file(self, isrc: str) -> Path:
        """Real audio, so a test can tag it and read the tag back."""
        path = self.library / f"Howlin' Wolf/Moanin'/Already Here [{isrc}].opus"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(SILENT_OPUS.read_bytes())
        return path

    def rows(self, path: Path) -> list[dict[str, str]]:
        """One CSV read back, as the run left it."""
        if not path.exists():
            return []
        return list(csv.DictReader(io.StringIO(path.read_text(encoding="utf-8"))))


@pytest.fixture
def acquire_run(
    monkeypatch: pytest.MonkeyPatch,
    env_file: Path,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> AcquireRun:
    """Substitute the process runner and the pacer, so no tool and no clock is real."""
    library = tmp_path / "library"
    tools = RecordedTools(library)
    clock = FakeClock()
    tools.clock = clock
    images = RecordedImages()
    monkeypatch.setattr(processes_module, "Subprocess", lambda: tools)
    monkeypatch.setattr(thumbnails_module, "fetch_bytes", images.fetch)
    monkeypatch.setattr(ytdlp_module, "find_js_runtime", lambda: FAKE_DENO)
    monkeypatch.setattr(
        acquire_runner,
        "default_pacer",
        lambda: Pacer(SECONDS_BETWEEN_TRACKS, sleep=clock.sleep, clock=clock),
    )
    monkeypatch.setattr(
        artwork_module,
        "default_pacer",
        lambda: Pacer(SECONDS_BETWEEN_TRACKS, sleep=clock.sleep, clock=clock),
    )
    caplog.set_level(logging.INFO)
    return AcquireRun(
        manifests=tmp_path / "manifests",
        library=library,
        unmatched=tmp_path / "unmatched.csv",
        overrides=tmp_path / "overrides.csv",
        env_file=env_file,
        tools=tools,
        clock=clock,
        images=images,
        selection=tmp_path / "selection.txt",
        banned=tmp_path / "banned.csv",
        fingerprint_cache=tmp_path / "cache" / "fingerprints.sqlite",
    )


# --- youtube import ---------------------------------------------------------

#: The invented playlist the yt-dlp fixtures answer for, and the two entries whose
#: titles the scenarios turn on: one that splits into an artist and a title,
#: and one that is a caption rather than a track name and cannot.
UPLOADS_PLAYLIST_ID = "PLInventedPlaylist000001"
UPLOADS_PLAYLIST_NAME = "Uploads from Quiet Fixture"
UPLOADS_PLAYLIST_STEM = "uploads-from-quiet-fixture"
UNSPLITTABLE_TITLE = "Very happy to finally share this with you. #quietfixture #newmusic #album"
LOWTIDE_VIDEO = "PlaylistVd2"
DELETED_VIDEO = "PlaylistDel"


class RecordedYouTube:
    """A :class:`~deadwax.acquire.processes.Runner` answering a flat playlist read.

    One recording in, one invocation out. Asserting on :attr:`calls` is how the
    suite proves the expensive property: an import is exactly one request, and
    a refused playlist is not retried.
    """

    def __init__(self) -> None:
        self.calls: list[tuple[str, ...]] = []
        self.stdout = ""
        self.stderr = ""
        self.returncode = 0

    def answers_with(self, stdout: str = "", stderr: str = "", returncode: int = 0) -> None:
        self.stdout = stdout
        self.stderr = stderr
        self.returncode = returncode

    def run(self, argv: Sequence[str], *, timeout: float) -> Result:
        command = tuple(argv)
        self.calls.append(command)
        return Result(command, self.returncode, self.stdout, self.stderr)


@dataclass(frozen=True)
class YouTubeImport:
    """``deadwax snapshot --from-youtube`` pointed at a recording and a temp directory."""

    manifests: Path
    env_file: Path
    tools: RecordedYouTube

    def __call__(self, *arguments: str) -> int:
        return main(
            [
                "snapshot",
                "--env-file",
                str(self.env_file),
                "--manifest-dir",
                str(self.manifests),
                *arguments,
            ]
        )

    def importing(self, name: str = "playlist_public", target: str | None = None) -> int:
        """Import the recorded playlist, answering the read with one fixture."""
        self.tools.answers_with(tool_output(YTDLP_FIXTURES, f"{name}.jsonl"))
        return self(
            "--from-youtube",
            target or f"https://www.youtube.com/playlist?list={UPLOADS_PLAYLIST_ID}",
        )

    def path(self, stem: str = UPLOADS_PLAYLIST_STEM) -> Path:
        return self.manifests / f"{stem}.json"

    def manifest(self, stem: str = UPLOADS_PLAYLIST_STEM) -> JsonObject:
        return as_object(json.loads(self.path(stem).read_text(encoding="utf-8")))

    def tracks(self, stem: str = UPLOADS_PLAYLIST_STEM) -> list[JsonObject]:
        return read_objects(self.manifest(stem), "tracks")


@pytest.fixture
def youtube_import(
    monkeypatch: pytest.MonkeyPatch,
    env_file: Path,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> YouTubeImport:
    """Substitute the process runner, so an import reaches a recording, not YouTube."""
    tools = RecordedYouTube()
    monkeypatch.setattr(processes_module, "Subprocess", lambda: tools)
    caplog.set_level(logging.INFO)
    return YouTubeImport(tmp_path / "manifests", env_file, tools)


# --- render -----------------------------------------------------------------


@dataclass(frozen=True)
class RenderRun:
    """``deadwax render`` pointed at a temp manifest directory and a temp library.

    Nothing is substituted here. Rendering reads a manifest, reads a directory
    and writes a file — there is no clock, no process and no socket to stand in
    for, which is the property the module boundary exists to protect.
    """

    manifests: Path
    library: Path
    #: Absent unless a test writes it, rather than the repo's own (#55).
    banned: Path

    def __call__(self, *arguments: str) -> int:
        return main(
            [
                "render",
                "--manifest-dir",
                str(self.manifests),
                "--library",
                str(self.library),
                "--banned",
                str(self.banned),
                *arguments,
            ]
        )

    @property
    def playlists(self) -> Path:
        """Spelled out rather than imported: the directory name is the contract."""
        return self.library / "Playlists"

    def path(self, stem: str) -> Path:
        return self.playlists / f"{stem}.m3u8"

    def rendered(self, stem: str) -> str:
        return self.path(stem).read_text(encoding="utf-8")

    def entries(self, stem: str) -> list[str]:
        """The playlist's track lines: every line that is not a comment."""
        return [
            line for line in self.rendered(stem).splitlines() if line and not line.startswith("#")
        ]

    def given_library_file(self, relative: str) -> Path:
        path = self.library / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"opus, allegedly")
        return path


@pytest.fixture
def render_run(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> RenderRun:
    caplog.set_level(logging.INFO)
    return RenderRun(
        manifests=tmp_path / "manifests",
        library=tmp_path / "library",
        banned=tmp_path / "banned.csv",
    )


# --- library audit ----------------------------------------------------------


class RecordedFpcalc:
    """A :class:`~deadwax.acquire.processes.Runner` answering ``fpcalc``.

    Counting :attr:`fingerprinted` is how the suite proves the expensive
    property: a second pass over an already-backfilled library must decode
    nothing at all, and only the call count can show that.
    """

    def __init__(self) -> None:
        self.calls: list[tuple[str, ...]] = []
        self.installed = True
        #: Filename to the fingerprint fpcalc reports for it.
        self.prints: dict[str, str] = {}

    def run(self, argv: Sequence[str], *, timeout: float) -> Result:
        command = tuple(argv)
        if not self.installed:
            raise ToolUnavailableError("fpcalc is not on PATH")
        self.calls.append(command)
        if "-version" in command:
            return Result(command, 0, "fpcalc version 1.5.1", "")
        name = Path(command[-1]).name
        value = self.prints.get(name, f"AQAD{name}")
        return Result(command, 0, json.dumps({"fingerprint": value, "duration": 210.0}), "")

    @property
    def fingerprinted(self) -> list[str]:
        """The files actually decoded, which is the cost this must not repeat."""
        return [command[-1] for command in self.calls if "-version" not in command]


FFMPEG_FIXTURES = Path(__file__).parent / "fixtures" / "ffmpeg"


def ebur128(name: str) -> str:
    """What ffmpeg's loudness meter really printed for one recorded file."""
    return (FFMPEG_FIXTURES / f"ebur128-{name}.txt").read_text()


class RecordedFfmpeg:
    """A :class:`~deadwax.acquire.processes.Runner` answering ffmpeg's loudness meter.

    Every file it is not told about measures as the recorded quiet sine, so a
    test that does not care about loudness still sees a gain written.
    """

    def __init__(self) -> None:
        self.calls: list[tuple[str, ...]] = []
        self.installed = True
        #: Filename to the recording ffmpeg answers for it, by fixture name.
        self.answers: dict[str, str] = {}
        #: Measurements after which ffmpeg disappears, as an uninstall mid-run would.
        self.vanishes_after: int | None = None

    def run(self, argv: Sequence[str], *, timeout: float) -> Result:
        command = tuple(argv)
        if not self.installed:
            raise ToolUnavailableError("ffmpeg is not on PATH")
        if "-version" in command:
            self.calls.append(command)
            return Result(command, 0, "ffmpeg version 6.1.1", "")
        if self.vanishes_after is not None and len(self.measured) >= self.vanishes_after:
            raise ToolUnavailableError("ffmpeg is not on PATH")
        self.calls.append(command)
        name = Path(command[command.index("-i") + 1].removeprefix("file:")).name
        answer = self.answers.get(name, "quiet")
        return Result(command, 183 if answer == "broken" else 0, "", ebur128(answer))

    @property
    def measured(self) -> list[str]:
        """The files actually decoded for their loudness."""
        return [
            Path(command[command.index("-i") + 1].removeprefix("file:")).name
            for command in self.calls
            if "-version" not in command
        ]


@dataclass(frozen=True)
class Tools:
    """Each external program the library run drives, answered by its own recording."""

    fpcalc: RecordedFpcalc
    ffmpeg: RecordedFfmpeg

    def run(self, argv: Sequence[str], *, timeout: float) -> Result:
        tool = self.ffmpeg if argv[0] == "ffmpeg" else self.fpcalc
        return tool.run(argv, timeout=timeout)


@dataclass(frozen=True)
class LibraryRun:
    """``deadwax library`` pointed at a temp library, a recorded fpcalc and ffmpeg."""

    library: Path
    fpcalc: RecordedFpcalc
    ffmpeg: RecordedFfmpeg
    #: Pointed into the temp directory. The default is a relative path, so
    #: without this a test would read the repo's own manifests.
    manifests: Path
    #: The same, for the genre cache. Not created: a test that wants genres
    #: fills it, and one that does not gets the run with no cache at all.
    cache: Path

    def __call__(self, *arguments: str) -> int:
        return main(
            [
                "library",
                "--library",
                str(self.library),
                "--manifest-dir",
                str(self.manifests),
                "--cache",
                str(self.cache),
                *arguments,
            ]
        )

    def given_file(self, relative: str) -> Path:
        """Real audio, so the tags this writes are really written and read back."""
        path = self.library / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(SILENT_OPUS.read_bytes())
        return path

    def tags(self, path: Path) -> dict[str, str]:
        from deadwax.library import tagging
        from deadwax.library.audit import AUDITED

        return tagging.read_fields(path, AUDITED) or {}


@pytest.fixture
def library_run(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> LibraryRun:
    """Substitute the process runner, so fpcalc and ffmpeg are recordings, not programs."""
    tools = Tools(RecordedFpcalc(), RecordedFfmpeg())
    monkeypatch.setattr(processes_module, "Subprocess", lambda: tools)
    caplog.set_level(logging.INFO)
    library = tmp_path / "library"
    library.mkdir()
    manifests = tmp_path / "manifests"
    manifests.mkdir()
    return LibraryRun(
        library, tools.fpcalc, tools.ffmpeg, manifests, tmp_path / "cache" / "mb.sqlite"
    )


def git(root: Path, *arguments: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(root), *arguments], capture_output=True, text=True, check=True
    )
    return result.stdout.strip()


def contents(root: Path) -> dict[str, bytes | None]:
    """Every path under ``root``, with each file's bytes: a directory's is None."""
    return {
        str(path.relative_to(root)): path.read_bytes() if path.is_file() else None
        for path in sorted(root.rglob("*"))
    }


@pytest.fixture
def checkout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A git checkout on its default branch, as the sync's deployment checkout is.

    Isolated from the machine's own git configuration and from any GIT_DIR a
    hook running this suite might have exported, so a commit made here lands
    here and nowhere else.
    """
    for variable in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"):
        monkeypatch.delenv(variable, raising=False)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "gitconfig"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    root = tmp_path / "deadwax"
    (root / "manifests").mkdir(parents=True)
    git(root, "init", "--quiet", "--initial-branch", "master")
    git(root, "config", "user.name", "deadwax sync")
    git(root, "config", "user.email", "sync@deadwax.invalid")
    git(root, "config", "commit.gpgsign", "false")
    (root / "README.md").write_text("the deployment checkout\n")
    git(root, "add", "README.md")
    git(root, "commit", "--quiet", "--message", "initial")
    # Never fetched from: the remote is there to be named, as the deployment's is.
    git(root, "remote", "add", "origin", "https://gitlab.invalid/deadwax.git")
    git(root, "update-ref", "refs/remotes/origin/master", "HEAD")
    git(root, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/master")
    # The checkout is the home, as the deployment's is: deadwax commits nowhere else.
    monkeypatch.setenv("DEADWAX_HOME", str(root))
    return root


@dataclass(frozen=True)
class SyncRun:
    """``deadwax sync --once`` against a temp checkout and a Navidrome in memory."""

    root: Path
    server: FakeNavidrome
    library: Path
    env_file: Path
    state_dir: Path

    @property
    def manifests(self) -> Path:
        return self.root / "manifests"

    def __call__(self, name: str = "chill", *arguments: str) -> int:
        return main(
            [
                "sync",
                "--once",
                name,
                "--manifest-dir",
                str(self.manifests),
                "--library",
                str(self.library),
                "--env-file",
                str(self.env_file),
                "--state-dir",
                str(self.state_dir),
                *arguments,
            ]
        )

    def commit_manifest(self, stem: str, document: Manifest) -> Path:
        from deadwax.snapshot import manifest

        path = manifest.path_for(self.manifests, stem)
        manifest.write(path, document)
        git(self.root, "add", str(path))
        git(self.root, "commit", "--quiet", "--message", f"add {stem}")
        return path

    def commits(self) -> list[str]:
        return git(self.root, "log", "--format=%s").splitlines()

    def library_file(self, key: str) -> Path:
        """The file holding ``key`` in the library, as acquire named it."""
        (found,) = [path for path in self.library.rglob("*") if f"[{key}]" in path.name]
        return found


@pytest.fixture
def sync_run(
    checkout: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> SyncRun:
    """Substitute the transport, so Navidrome is the fake and nothing opens a socket."""
    server = FakeNavidrome()
    monkeypatch.setattr(transport_module, "UrllibTransport", lambda: server)
    caplog.set_level(logging.INFO)
    env_file = tmp_path / "navidrome.env"
    env_file.write_text(
        f"NAVIDROME_URL={URL}\nNAVIDROME_USER={OWNER}\nNAVIDROME_PASSWORD={PASSWORD}\n"
    )
    env_file.chmod(0o600)
    library = tmp_path / "library"
    for song in fixture_of_navidrome("native_songs.json"):
        # Navidrome serves the deadwax library, so every song it lists has its
        # file there. Empty: nothing reads them but the index, which goes by name.
        path = library / song["path"]
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
    return SyncRun(checkout, server, library, env_file, tmp_path / "cache" / "sync")


# --- request ------------------------------------------------------------------


@pytest.fixture
def running() -> Generator[list[Server]]:
    """Request servers a test started, shut down after it whatever it did."""
    servers: list[Server] = []
    yield servers
    for server in servers:
        server.shutdown()
        server.server_close()


@pytest.fixture
def deezer_api() -> RecordedDeezer:
    """Deezer, answering every search recorded for #42 and refusing any other."""
    return RecordedDeezer.with_everything_recorded()


@pytest.fixture
def deezer_switch() -> bool:
    """Whether the phone's server asks Deezer first: on, unless a test parametrizes it off."""
    return True


@pytest.fixture
def owner_capability() -> str | None:
    """The app capability that recognises the owner's device: none, unless a module says."""
    return None


@pytest.fixture
def video_runtime() -> str | None:
    """The deno a pasted video's read hands yt-dlp: none, unless a test says (#274)."""
    return None


@pytest.fixture
def upload_max() -> int:
    """The largest book the phone's server takes: the default, unless a test sets a small one."""
    from deadwax.request.upload import DEFAULT_MAX_BYTES

    return DEFAULT_MAX_BYTES


@pytest.fixture
def phone(
    checkout: Path,
    musicbrainz_api: RecordedMusicBrainz,
    deezer_api: RecordedDeezer,
    deezer_switch: bool,
    mb_clock: FakeClock,
    running: list[Server],
    owner_capability: str | None,
    video_runtime: str | None,
    upload_max: int,
    tmp_path: Path,
) -> Phone:
    """The owner's phone, a manifest called chill holding one song, and the server it adds to.

    Searches are answered as Deezer and MusicBrainz answered them (see
    ``tests/recorded_search.py``), and nothing else is.
    """
    from deadwax.home import PAIRING
    from deadwax.request.deezer import Deezer
    from deadwax.resolve.musicbrainz import MusicBrainzClient
    from deadwax.snapshot.manifest import Track
    from deadwax.sync import imports

    record_searches(musicbrainz_api)
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    client = MusicBrainzClient(
        TEST_CONTACT, musicbrainz_api, limiter=RateLimiter(sleep=mb_clock.sleep, clock=mb_clock)
    )
    youtube = RecordedVideos()
    server = serving(
        checkout,
        client,
        Deezer(deezer_api) if deezer_switch else None,
        clock=mb_clock,
        capability=owner_capability,
        youtube=youtube,
        # Where sync_run keeps its state, so an import reaches a watch over it.
        imports=imports.directory_in(tmp_path / "cache" / "sync"),
        pairing=checkout / PAIRING,
        js_runtime=video_runtime,
        inbox=inbox,
        upload_max=upload_max,
    )
    found = Phone(checkout, start(server, running), musicbrainz_api, youtube, inbox)
    smokestack = Track(
        position=0,
        isrc=SMOKESTACK_ISRC,
        spotify_id=SMOKESTACK_SPOTIFY_ID,
        title="Smokestack Lightning",
        artists=("Howlin' Wolf",),
        album=None,
        album_artist=None,
        duration_ms=191_000,
        added_at="2023-05-01T10:00:00Z",
    )
    found.commit_manifest("chill", smokestack)
    return found
