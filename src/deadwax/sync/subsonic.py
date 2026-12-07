"""Navidrome, spoken to as an OpenSubsonic server.

Everything here goes through the OpenSubsonic API, so that another Subsonic
server can take Navidrome's place, with two exceptions that are named and fenced
off. :class:`NativePaths`: Subsonic reports a song's real file path only when
the calling player has *Report Real Path* enabled, and the path is the only
thing that identifies a song whose file carries no ISRC. :class:`NativePlaylists`:
whether a playlist is imported from a file, and turning that off, are
Navidrome's own and Subsonic has no word for either; only the one-off handover
of #29 asks.

*Credentials travel in the form body, never the URL.* Every call is a POST
(the ``formPost`` extension, which Navidrome 0.64 advertises), because a
Subsonic token and salt in a query string are replayable, and a URL is exactly
what an HTTP error message prints. It also keeps a three-thousand-song
``createPlaylist`` out of the request line.

*No ID leaves this module for a manifest.* Song and playlist IDs are what the
server calls things today; 0.64.0 re-encoded every one of them. They are looked
up on every run and are only ever held in memory, or in the sync state cache.

*Every song read is heard.* A song entry says when the calling account last
played it, so whoever is listening is handed each one the client reads anyway —
see :mod:`deadwax.sync.listening` — and nothing is asked for to learn it.
"""

from __future__ import annotations

import hashlib
import logging
import os
import secrets
import threading
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Protocol, cast

from deadwax.snapshot.jsonread import (
    JsonObject,
    as_object,
    read_bool,
    read_int,
    read_object,
    read_objects,
    read_str,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Mapping, Sequence
    from pathlib import Path

#: The Subsonic API version the calls below are written against. 1.16.1 is
#: what Navidrome reports, and 1.14.0 is the one ``createPlaylist`` started
#: returning the playlist it made in.
API_VERSION = "1.16.1"

#: How this program appears in Navidrome's player list. It is also the player
#: whose *Report Real Path* setting decides whether the native API is needed.
CLIENT_NAME = "deadwax"

#: Songs per ``search3`` page while listing the library. An empty query
#: returns everything, which OpenSubsonic requires of a server for offline
#: sync, and ten thousand songs at this size is about twenty requests.
SONG_PAGE_SIZE = 500

#: Songs per page of Navidrome's own song listing.
NATIVE_PAGE_SIZE = 500

#: Playlists asked for in one native listing: far more than any account has.
#: A listing that fills it is refused rather than read as complete.
NATIVE_PLAYLIST_LIMIT = 10_000

URL_VARIABLE = "NAVIDROME_URL"
USER_VARIABLE = "NAVIDROME_USER"
PASSWORD_VARIABLE = "NAVIDROME_PASSWORD"

#: How often :meth:`Scans.flush` asks whether the running scan has ended.
SCAN_POLL_SECONDS = 5.0

logger = logging.getLogger(__name__)


class NavidromeError(Exception):
    """Navidrome could not be reached, refused a call, or answered nonsense."""


class Refused(NavidromeError):
    """Navidrome answered, and its answer was no: a ``failed`` status, with its code.

    Kept apart from a server that could not be reached, because asking again
    gets the same answer until somebody changes the account or the request.
    """

    def __init__(self, method: str, user: str, code: int | None, reason: str) -> None:
        super().__init__(f"{method} was refused: {reason} (code {code})")
        self.method = method
        self.user = user
        self.code = code
        self.reason = reason


class Http(Protocol):
    """What this module needs from a transport. :class:`UrllibTransport` has it."""

    def request_json(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        form: Mapping[str, str] | Sequence[tuple[str, str]] | None = None,
        json_body: JsonObject | None = None,
    ) -> Any: ...


@dataclass(frozen=True)
class Credentials:
    """The account that owns every playlist the sync pushes."""

    url: str
    user: str
    password: str


def load_credentials(env_file: Path, environment: Mapping[str, str] | None = None) -> Credentials:
    """Read the Navidrome owner's credentials. The file wins over the environment."""
    from deadwax.snapshot.auth import read_env_file

    ambient = dict(os.environ) if environment is None else dict(environment)
    values = {**ambient, **read_env_file(env_file)}
    names = (URL_VARIABLE, USER_VARIABLE, PASSWORD_VARIABLE)
    missing = [name for name in names if not values.get(name)]
    if missing:
        raise NavidromeError(
            f"{', '.join(missing)} {'is' if len(missing) == 1 else 'are'} unset. Copy "
            f"secrets/.env.example to {env_file} (chmod 600) and fill in the Navidrome "
            "account the synced playlists belong to."
        )
    return Credentials(
        url=values[URL_VARIABLE].rstrip("/"),
        user=values[USER_VARIABLE],
        password=values[PASSWORD_VARIABLE],
    )


@dataclass(frozen=True)
class Song:
    """One song as the server describes it: its tags, and what it is called today."""

    id: str
    title: str | None
    artists: tuple[str, ...]
    album: str | None
    album_artist: str | None
    duration_seconds: int | None
    isrcs: tuple[str, ...]
    musicbrainz_id: str | None
    #: A real path only if the player reports real paths. Otherwise Navidrome
    #: makes one up from the tags, which carries no deadwax key.
    path: str | None
    #: When the calling account last played it, in seconds since the epoch:
    #: OpenSubsonic's ``played``, which Navidrome sets only once ``playCount``
    #: is above zero. Nothing says which playlist it was played from.
    played: float | None = None
    play_count: int | None = None

    def describe(self) -> str:
        artists = ", ".join(self.artists) or "unknown artist"
        return f"{artists} - {self.title or 'untitled'}"


@dataclass(frozen=True)
class PlaylistSummary:
    id: str
    name: str | None
    comment: str | None
    owner: str | None
    public: bool | None
    #: When the server last saw the playlist change. A cheap first check, not
    #: a complete one: Navidrome's native and Jellyfin APIs reorder without it.
    changed: str | None = None
    #: OpenSubsonic's ``readonly``. Navidrome sets it on a smart playlist, on a
    #: file-synced one, and on any playlist the calling account does not own.
    readonly: bool | None = None
    #: OpenSubsonic's ``validUntil``: when a smart playlist is next evaluated.
    #: Only a smart playlist has one.
    valid_until: str | None = None


@dataclass(frozen=True)
class Playlist:
    summary: PlaylistSummary
    songs: tuple[Song, ...]

    @property
    def song_ids(self) -> list[str]:
        return [song.id for song in self.songs]


class Subsonic:
    """The handful of OpenSubsonic calls one round trip needs.

    ``heard`` is handed every song a playlist or the library listing answers
    with, as it is read.
    """

    def __init__(
        self,
        credentials: Credentials,
        http: Http,
        *,
        heard: Callable[[Song], object] | None = None,
    ) -> None:
        self._credentials = credentials
        self._http = http
        self._heard = heard

    @property
    def user(self) -> str:
        return self._credentials.user

    def playlists(self) -> list[PlaylistSummary]:
        """Every playlist this account can see: its own, and other accounts' public ones."""
        body = self._call("getPlaylists")
        return [
            summary
            for entry in read_objects(read_object(body, "playlists"), "playlist")
            if (summary := _summary(entry)) is not None
        ]

    def playlist(self, playlist_id: str) -> Playlist:
        """One playlist and its songs, in order.

        An entry without an ID is refused rather than skipped: skipping it
        would make the song look removed, and a removal is the one thing a
        misreading here must never turn into.
        """
        entry = read_object(self._call("getPlaylist", [("id", playlist_id)]), "playlist")
        summary = _summary(entry)
        if summary is None:
            raise NavidromeError(f"getPlaylist {playlist_id} answered with no playlist in it")
        songs: list[Song] = []
        for position, child in enumerate(read_objects(entry, "entry")):
            song = song_from(child)
            if song is None:
                raise NavidromeError(
                    f"entry {position} of playlist {playlist_id} has no song ID, so it cannot "
                    "be told apart from a removal; nothing was synced"
                )
            songs.append(song)
        self._hear(songs)
        return Playlist(summary, tuple(songs))

    def songs(self) -> Iterator[Song]:
        """Every song in the library, a page at a time, each once."""
        for page in self._search_pages(()):
            self._hear(page)
            yield from page

    def library_song_ids(self, folder_id: str) -> frozenset[str]:
        """The ids of every song in one library: ``search3`` scoped by ``musicFolderId``.

        Its songs are not heard: a listing of one library is no reading of plays.
        """
        return frozenset(
            song.id for page in self._search_pages([("musicFolderId", folder_id)]) for song in page
        )

    def _search_pages(self, scope: Sequence[tuple[str, str]]) -> Iterator[list[Song]]:
        """``search3``'s songs a page at a time, each song once."""
        seen: set[str] = set()
        offset = 0
        while True:
            fields = [
                ("query", ""),
                ("songCount", str(SONG_PAGE_SIZE)),
                ("songOffset", str(offset)),
                ("artistCount", "0"),
                ("albumCount", "0"),
                *scope,
            ]
            page = read_objects(read_object(self._call("search3", fields), "searchResult3"), "song")
            songs = [song for child in page if (song := song_from(child)) is not None]
            fresh = [song for song in songs if song.id not in seen]
            if len(page) == SONG_PAGE_SIZE and not fresh:
                raise NavidromeError(_not_paging("search3", offset))
            seen.update(song.id for song in fresh)
            yield fresh
            if len(page) < SONG_PAGE_SIZE:
                return
            offset += SONG_PAGE_SIZE

    def create_playlist(self, name: str, song_ids: Sequence[str]) -> str:
        """Create an ordinary (not file-synced) playlist owned by this account."""
        fields = [("name", name), *(("songId", song_id) for song_id in song_ids)]
        created = _summary(read_object(self._call("createPlaylist", fields), "playlist"))
        if created is None:
            # Servers older than API 1.14.0 answer with an empty success, and
            # guessing which playlist was just made is how two get confused.
            raise NavidromeError(
                f"createPlaylist made {name!r} but did not say which playlist it is"
            )
        return created.id

    def replace_songs(self, playlist_id: str, song_ids: Sequence[str]) -> None:
        """Replace a playlist's songs wholesale: ``createPlaylist`` with its ID.

        Subsonic has no move operation, so order can only be set by replacing
        the whole list — which is also how Tempus saves an edit.
        """
        fields = [("playlistId", playlist_id), *(("songId", song_id) for song_id in song_ids)]
        self._call("createPlaylist", fields)

    def describe_playlist(
        self,
        playlist_id: str,
        *,
        comment: str,
        public: bool | None = None,
        name: str | None = None,
    ) -> None:
        """Set the comment, and the visibility and the name unless either is ``None``."""
        fields = [("playlistId", playlist_id), ("comment", comment)]
        if name is not None:
            fields.append(("name", name))
        if public is not None:
            fields.append(("public", "true" if public else "false"))
        self._call("updatePlaylist", fields)

    def delete_playlist(self, playlist_id: str) -> None:
        self._call("deletePlaylist", [("id", playlist_id)])

    def start_scan(self, targets: Sequence[str] = ()) -> None:
        """Ask the server to rescan, so a file taken out of it is no longer served.

        With no ``targets`` every library is walked. Each target is
        ``<library id>:<folder>``, a folder relative to that library's root,
        and only those folders are walked: Navidrome 0.59 and later, and an
        admin account. The scan runs on the server's side; the call answers
        before it is done.
        """
        self._call("startScan", [("target", target) for target in targets])

    def music_folders(self) -> dict[str, str]:
        """Every library the account can see, by name: ``{"Audiobooks": "2"}``.

        A name the server lists twice is refused rather than one picked: a scan
        of the wrong library's folder finds nothing and says nothing.
        """
        listing = read_object(self._call("getMusicFolders"), "musicFolders")
        found: dict[str, str] = {}
        for folder in read_objects(listing, "musicFolder"):
            name = read_str(folder, "name")
            # Navidrome sends a number; the spec allows a string.
            number = read_int(folder, "id")
            ident = read_str(folder, "id") if number is None else str(number)
            if name is None or ident is None:
                continue
            if name in found:
                raise NavidromeError(f"getMusicFolders lists two libraries named {name!r}")
            found[name] = ident
        return found

    def scan_status(self) -> ScanStatus:
        """Whether the server is scanning now, its count, and when it last scanned."""
        status = read_object(self._call("getScanStatus"), "scanStatus")
        scanning = read_bool(status, "scanning")
        if scanning is None:
            raise NavidromeError("getScanStatus did not say whether a scan is running")
        return ScanStatus(scanning, read_int(status, "count"), read_str(status, "lastScan"))

    def _hear(self, songs: Sequence[Song]) -> None:
        if self._heard is not None:
            for song in songs:
                self._heard(song)

    def _call(self, method: str, fields: Sequence[tuple[str, str]] = ()) -> JsonObject:
        salt = secrets.token_hex(8)
        token = hashlib.md5((self._credentials.password + salt).encode()).hexdigest()
        form = [
            ("u", self._credentials.user),
            ("t", token),
            ("s", salt),
            ("v", API_VERSION),
            ("c", CLIENT_NAME),
            ("f", "json"),
            *fields,
        ]
        url = f"{self._credentials.url}/rest/{method}"
        body = read_object(
            as_object(_request(self._http, "POST", url, form=form)), "subsonic-response"
        )
        if read_str(body, "status") != "ok":
            error = read_object(body, "error")
            message = read_str(error, "message") or "no reason given"
            raise Refused(method, self._credentials.user, read_int(error, "code"), message)
        return body


@dataclass(frozen=True)
class ScanStatus:
    """What ``getScanStatus`` says: a scan running or not, and its count when given.

    ``last_scan`` is the OpenSubsonic ``lastScan`` stamp, kept as the server
    wrote it: it is only ever compared with an earlier answer, never read as a
    time. ``count`` is every library's songs together, as 0.64.2 counts them (#102,
    pinned in tests/parity/).
    """

    scanning: bool
    count: int | None = None
    last_scan: str | None = None


class ScanServer(Protocol):
    """What :class:`Scans` asks of the server: :class:`Subsonic`, as far as scans go."""

    def scan_status(self) -> ScanStatus: ...

    def start_scan(self, targets: Sequence[str] = ()) -> None: ...


class Scans:
    """Scans asked for on behalf of many changes, never one per change (#76).

    :meth:`want` says the library changed. While a scan is running the want is
    remembered rather than sent, and :meth:`settle`, called again later, sends
    one scan for everything wanted meanwhile -- so three songs landing during
    one scan cost exactly one more, after it, and the last change always gets
    one. Navidrome does not queue a ``startScan`` sent during a scan, which is
    why asking anyway would drop the want rather than defer it.

    A want is only ever cleared by a scan the server accepted. A status that
    cannot be read counts as no scan running: a second scan costs the server a
    walk, and a dropped one leaves a song unplayable until the schedule runs.

    A want may name a target, ``<library id>:<folder>`` (#83): the folders
    wanted meanwhile are asked for together, in one scan of just those. A want
    with no target is the whole library, which covers every folder, so the scan
    owed is then a whole one.

    One instance may be shared by threads (#93's two lanes): each call holds
    it whole. ``asked`` is told the targets of every scan the server accepted,
    an empty tuple for a whole one, so a caller can remember what was scanned
    across a restart.
    """

    def __init__(
        self,
        server: ScanServer,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], object] = time.sleep,
        asked: Callable[[tuple[str, ...]], object] | None = None,
    ) -> None:
        self._server = server
        self._clock = clock
        self._sleep = sleep
        self._asked = asked
        self._whole = False
        self._targets: set[str] = set()
        #: The last refusal logged, so the same one asked again is not logged at every look.
        self._refusal: str | None = None
        self._lock = threading.RLock()

    @property
    def wanted(self) -> bool:
        """Whether a scan is owed that the server has not yet accepted."""
        return self._whole or bool(self._targets)

    def want(self, target: str | None = None) -> bool:
        """The library, or the one ``target`` in it, changed: scan now, or once the running
        scan ends.

        Returns whether a scan was asked for now.
        """
        with self._lock:
            if target is None:
                self._whole = True
            else:
                self._targets.add(target)
            return self.settle()

    def settle(self) -> bool:
        """Ask for an owed scan, unless one is running. Returns whether one was asked for."""
        with self._lock:
            if not self.wanted or self._running():
                return False
            return self._ask()

    def flush(self, patience: float) -> bool:
        """Ask for an owed scan before going away, waiting up to ``patience`` for one running.

        Past ``patience`` it is asked for anyway: it may be dropped by a server
        still scanning, but never by this side. Returns whether one was asked for.
        """
        with self._lock:
            return self._flush(patience)

    def _flush(self, patience: float) -> bool:
        deadline = self._clock() + patience
        if self.wanted:
            logger.info(
                "a scan is owed: waiting up to %gs for a running Navidrome scan to end first",
                patience,
            )
        while self.wanted and self._running():
            if self._clock() >= deadline:
                logger.warning(
                    "Navidrome is still scanning after %gs; the owed scan is asked for anyway",
                    patience,
                )
                break
            self._sleep(SCAN_POLL_SECONDS)
        if not self.wanted:
            return False
        if self._ask():
            return True
        logger.error("the owed scan was never accepted; the server's own schedule will find it")
        return False

    def _running(self) -> bool:
        try:
            status = self._server.scan_status()
        except (NavidromeError, OSError) as exc:
            logger.warning(
                "could not ask Navidrome whether it is scanning, so a scan is asked for: %s", exc
            )
            return False
        if status.scanning:
            logger.debug("Navidrome is scanning; another scan is owed once it ends")
        return status.scanning

    def _ask(self) -> bool:
        targets = () if self._whole else tuple(sorted(self._targets))
        try:
            self._server.start_scan(targets)
        except Refused as exc:
            self._refused(exc, targets)
            return False
        except (NavidromeError, OSError) as exc:
            logger.warning("Navidrome was not asked to scan, and will be asked again: %s", exc)
            return False
        self._refusal = None
        self._whole = False
        self._targets.clear()
        if targets:
            logger.info("Navidrome asked to scan %s", ", ".join(targets))
        else:
            logger.info("Navidrome asked to scan")
        if self._asked is not None:
            self._asked(targets)
        return True

    def _refused(self, exc: Refused, targets: tuple[str, ...]) -> None:
        """Say once what the server refused, for whom, and what would change its answer.

        The want is kept: the answer changes only when somebody changes the
        account or the server, and the next scan it accepts pays what is owed.
        """
        scan = ", ".join(targets) if targets else "the whole library"
        said = f"Navidrome refused {exc.user}'s scan of {scan}: {exc.reason} (code {exc.code})."
        owed = "The scan stays owed and is asked for again at each look."
        line = " ".join(part for part in (said, _remedy(exc, targets), owed) if part)
        if line == self._refusal:
            logger.debug("%s", line)
            return
        self._refusal = line
        logger.error("%s", line)


#: Navidrome's codes for a ``startScan`` it refuses, as 0.64.2 sends them
#: (tests/parity/): ``0`` a target it cannot read, ``50`` an account that is no
#: admin, ``70`` a library id it does not have.
_SCAN_REMEDIES = {
    50: (
        "Navidrome lets only an admin account ask for a scan: make {user} an admin, "
        f"or set {USER_VARIABLE} to one."
    ),
    70: (
        "The library that target names is gone from Navidrome: restart the command "
        "so it looks the library up by its name again."
    ),
    0: "Navidrome cannot read that target as <library id>:<folder>, which is a deadwax bug.",
}


def _remedy(exc: Refused, targets: tuple[str, ...]) -> str:
    """What would change the server's answer, where its code says; empty where it does not."""
    if exc.code is None or (exc.code == 0 and not targets):
        return ""
    return _SCAN_REMEDIES.get(exc.code, "").format(user=exc.user)


class NativePaths:
    """Navidrome's own API, asked one thing Subsonic may not answer: where a file is.

    The identity of a song whose file carries no ISRC is in its filename, and
    Subsonic returns a made-up path unless the deadwax player has *Report Real
    Path* enabled. Navidrome's native song listing always has the real one.
    Fetched at most once a run, when some manifest row has no song in the
    Subsonic listing (a track not downloaded yet is one) or a pulled song has
    no identity there — and never when any Subsonic path was real, which is
    what *Report Real Path* on looks like. See :class:`~deadwax.sync.identify.Catalogue`.
    """

    def __init__(self, credentials: Credentials, http: Http) -> None:
        self._credentials = credentials
        self._http = http
        self._paths: dict[str, str] | None = None

    def __call__(self) -> Mapping[str, str]:
        if self._paths is None:
            self._paths = self._fetch()
        return self._paths

    def _fetch(self) -> dict[str, str]:
        headers = native_headers(self._credentials, self._http)
        paths: dict[str, str] = {}
        seen: set[str] = set()
        start = 0
        while True:
            end = start + NATIVE_PAGE_SIZE
            url = f"{self._credentials.url}/api/song?_start={start}&_end={end}"
            reply = _request(self._http, "GET", url, headers=headers)
            if not isinstance(reply, list):
                raise NavidromeError(f"{url} did not answer with a list of songs")
            page = [as_object(item) for item in cast("list[Any]", reply)]
            ids = {song_id for song in page if (song_id := read_str(song, "id"))}
            if len(page) == NATIVE_PAGE_SIZE and ids <= seen:
                raise NavidromeError(_not_paging("/api/song", start))
            seen |= ids
            for song in page:
                song_id, path = read_str(song, "id"), read_str(song, "path")
                if song_id and path:
                    paths[song_id] = path
            if len(page) < NATIVE_PAGE_SIZE:
                logger.debug("native API: %d song path(s)", len(paths))
                return paths
            start = end


@dataclass(frozen=True)
class FileSynced:
    """A playlist Navidrome imports from a playlist file and keeps in step with it."""

    id: str
    name: str | None
    comment: str | None
    owner: str | None
    public: bool | None
    #: The file, as the server sees it: ``/music/Playlists/chill.m3u8``.
    path: str


class NativePlaylists:
    """Navidrome's own playlist API, asked what Subsonic cannot: which are file-synced.

    Navidrome 0.62 lets one playlist's file sync be turned off; it keeps its ID,
    owner, visibility and plays, and the next scan leaves it alone, because it
    re-imports only a playlist whose ``sync`` is still on. 0.64.2's ``PUT
    /api/playlist/{id}`` takes ``sync`` and ``comment`` in one body, so the
    marker arrives in the same write that ends the file's hold on the playlist.
    """

    def __init__(self, credentials: Credentials, http: Http) -> None:
        self._credentials = credentials
        self._http = http
        self._headers: dict[str, str] | None = None

    def file_synced(self) -> list[FileSynced]:
        """Every playlist this account can see that a playlist file keeps in step."""
        url = f"{self._credentials.url}/api/playlist?_start=0&_end={NATIVE_PLAYLIST_LIMIT}"
        reply = _request(self._http, "GET", url, headers=self._authorised())
        if not isinstance(reply, list):
            raise NavidromeError(f"{url} did not answer with a list of playlists")
        entries = [as_object(item) for item in cast("list[Any]", reply)]
        if len(entries) >= NATIVE_PLAYLIST_LIMIT:
            raise NavidromeError(
                f"Navidrome listed {len(entries)} playlists, as many as were asked for, so "
                "some may be missing. Nothing was handed over."
            )
        return [
            FileSynced(
                id=playlist_id,
                name=read_str(entry, "name"),
                comment=read_str(entry, "comment"),
                owner=read_str(entry, "ownerName"),
                public=read_bool(entry, "public"),
                path=path,
            )
            for entry in entries
            if read_bool(entry, "sync")
            and (playlist_id := read_str(entry, "id"))
            and (path := read_str(entry, "path"))
        ]

    def hand_over(self, playlist_id: str, comment: str) -> None:
        """Turn the file sync off and set the comment, in one write, and check both took.

        The server answers a PUT with the playlist as it now is. 0.64.2 ignores
        a ``sync`` it does not apply — on a playlist with no file — rather than
        refuse it, so the answer is read rather than the status trusted.
        """
        url = f"{self._credentials.url}/api/playlist/{playlist_id}"
        body: JsonObject = {"sync": False, "comment": comment}
        reply = _request(self._http, "PUT", url, headers=self._authorised(), json_body=body)
        now = as_object(reply) if isinstance(reply, dict) else {}
        if read_bool(now, "sync") is not False or read_str(now, "comment") != comment:
            raise NavidromeError(
                f"Navidrome accepted the handover of playlist {playlist_id} but answered with "
                f"sync={now.get('sync')!r} and comment {read_str(now, 'comment')!r}"
            )

    def _authorised(self) -> dict[str, str]:
        if self._headers is None:
            self._headers = native_headers(self._credentials, self._http)
        return self._headers


def native_headers(credentials: Credentials, http: Http) -> dict[str, str]:
    """Log in to Navidrome's own API: the header every native call carries."""
    body = {"username": credentials.user, "password": credentials.password}
    url = f"{credentials.url}/auth/login"
    token = read_str(as_object(_request(http, "POST", url, json_body=body)), "token")
    if token is None:
        raise NavidromeError("Navidrome's native login returned no token")
    return {"X-ND-Authorization": f"Bearer {token}"}


def _request(
    http: Http,
    method: str,
    url: str,
    *,
    headers: Mapping[str, str] | None = None,
    form: Sequence[tuple[str, str]] | None = None,
    json_body: JsonObject | None = None,
) -> Any:
    from deadwax.snapshot.transport import SpotifyError

    try:
        return http.request_json(method, url, headers=headers, form=form, json_body=json_body)
    except SpotifyError as exc:
        # The transport's name for any HTTP failure, whoever it is talking to.
        raise NavidromeError(f"Navidrome: {exc}") from exc


def _not_paging(listing: str, offset: int) -> str:
    """A full page of nothing new: the server ignored the offset, and would forever."""
    return (
        f"{listing} answered the page at offset {offset} with songs it had already listed, "
        "so it is not paging and the library listing would never end. Nothing was synced."
    )


def _summary(entry: JsonObject) -> PlaylistSummary | None:
    playlist_id = read_str(entry, "id")
    if not playlist_id:
        return None
    return PlaylistSummary(
        id=playlist_id,
        name=read_str(entry, "name"),
        comment=read_str(entry, "comment"),
        owner=read_str(entry, "owner"),
        public=read_bool(entry, "public"),
        changed=read_str(entry, "changed"),
        readonly=read_bool(entry, "readonly"),
        valid_until=read_str(entry, "validUntil"),
    )


def song_from(child: JsonObject) -> Song | None:
    """One Subsonic ``Child``, or ``None`` if it has no ID to call it by."""
    song_id = read_str(child, "id")
    if not song_id:
        return None
    return Song(
        id=song_id,
        title=read_str(child, "title"),
        artists=_artists(child),
        album=read_str(child, "album"),
        album_artist=_album_artist(child),
        duration_seconds=read_int(child, "duration"),
        isrcs=_strings(child.get("isrc")),
        musicbrainz_id=read_str(child, "musicBrainzId") or None,
        path=read_str(child, "path"),
        played=epoch_seconds(read_str(child, "played")),
        play_count=read_int(child, "playCount"),
    )


def epoch_seconds(stamp: str | None) -> float | None:
    """An ISO 8601 time as seconds since the epoch, one with no zone read as UTC.

    ``None`` for anything else, including a time that parses and lies outside
    what a date can hold once in UTC: ``0001-01-01T00:00:00+01:00`` is year 0.
    """
    if not stamp:
        return None
    try:
        moment = datetime.fromisoformat(stamp)
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=UTC)
        seconds = moment.timestamp()
        datetime.fromtimestamp(seconds, UTC)
    except (ValueError, OverflowError, OSError):
        return None
    return seconds


def _artists(child: JsonObject) -> tuple[str, ...]:
    """OpenSubsonic's ``artists`` list where there is one, the plain string otherwise."""
    named = tuple(name for a in read_objects(child, "artists") if (name := read_str(a, "name")))
    if named:
        return named
    artist = read_str(child, "artist")
    return (artist,) if artist else ()


def _album_artist(child: JsonObject) -> str | None:
    display = read_str(child, "displayAlbumArtist")
    if display:
        return display
    names = [name for a in read_objects(child, "albumArtists") if (name := read_str(a, "name"))]
    return ", ".join(names) or None


def _strings(value: Any) -> tuple[str, ...]:
    """``isrc`` is an array in OpenSubsonic; a lone string is read as a list of one."""
    if isinstance(value, str):
        return (value,) if value else ()
    if isinstance(value, list):
        return tuple(item for item in cast("list[Any]", value) if isinstance(item, str) and item)
    return ()
