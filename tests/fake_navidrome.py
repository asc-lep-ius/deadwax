"""An OpenSubsonic server in memory, seeded from ``tests/fixtures/navidrome/``.

It answers the real :class:`~deadwax.sync.subsonic.Subsonic` client over its
transport seam, so the code under test builds every request and parses every
reply exactly as it would against Navidrome, and nothing opens a socket. The
song entries are the fixtures' own, verbatim; the fake only decides which of
them a playlist holds.

It keeps the server-side rules the sync depends on: a playlist belongs to the
account that created it, another account cannot change its songs, and
``createPlaylist`` with a ``playlistId`` replaces the whole list — which is how
Tempus saves an edit, and what :meth:`FakeNavidrome.edit` stands in for. Every
Subsonic write moves the playlist's ``changed``; a reorder through Navidrome's
native API does not, which is :meth:`FakeNavidrome.reorder_natively`.

A smart playlist and a file-synced one are reported as 0.64 reports them:
OpenSubsonic's ``readonly`` set on both, as on another account's, and
``validUntil`` on the smart one only. Neither takes a track edit.

A file-synced playlist also answers Navidrome's native ``GET /api/playlist``
and ``PUT /api/playlist/{id}`` as 0.64.2's ``updatePlaylistEntity`` does: only
the owner may write, ``sync`` is turned off only on a playlist with a file
``path`` and silently ignored on any other, and the answer is the playlist as it
now is. Shaped after the source and one live listing (2026-10-29), not recorded.

``startScan`` is answered at once with the scan status, the scan under way.
It changes the library only by a part :meth:`FakeNavidrome.place` put in a
folder the scan covers; the rest of a scan's effect is the test's to make. It
refuses as 0.64.2 refuses, code and words: an account that is no admin (50), a
target that is not ``<library id>:<folder>`` (0), and a library id the server
does not have (70). A folder nothing is in is accepted, and finds nothing.
``getScanStatus`` says whether one is running: by default a scan has ended by
the next question, and with :attr:`FakeNavidrome.holds_scans` it runs until the
test sets :attr:`FakeNavidrome.scanning` back, or until
:attr:`FakeNavidrome.scan_polls_left` questions have found it running. A
``startScan`` during a scan is answered the same and starts nothing, as
Navidrome does not queue one. Its ``count`` is the songs in every library, and
its ``lastScan`` moves each time a scan ends, not when it starts;
:attr:`FakeNavidrome.scan_answer` pins an answer that never moves (#102). Every
scan that started is kept in :attr:`FakeNavidrome.scan_targets` with the
``target`` folders it named, empty for a whole-library scan, and
``getMusicFolders`` lists :attr:`FakeNavidrome.libraries` the calling account
may see: the music library, under Navidrome's own default name, and, as the
deployment serves it, a second one for audiobooks (#83). ``search3`` with a
``musicFolderId`` lists only the songs of that library, and refuses one the
calling account cannot see with 70, as 0.64.2 does (#298); a song is in the
music library unless :meth:`FakeNavidrome.place` or
:meth:`FakeNavidrome.add_part` put it in another.

A play is :meth:`FakeNavidrome.play`, or a ``scrobble`` submitted. ``played``
and ``playCount`` are the owner's alone, and both are left out until the count
is above zero; ``played`` is Go's RFC 3339 with nanoseconds, trailing zeros
dropped.

What ``tests/parity/`` runs against a real Navidrome 0.64.2 as well, and so
pins, and what it leaves unpinned, is listed in ``tests/parity/README.md``:
everything above about scans, libraries and plays, and ``changed`` moving on a
Subsonic write. The playlist rules further up are not among it (#33, #36).

A second account is :attr:`FakeNavidrome.accounts`. It answers only the calls
in :data:`ANY_ACCOUNT`; anything else asked by an account but the owner fails
the test, since every other call here is the owner's.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs, urlsplit

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from deadwax.snapshot.jsonread import JsonObject

FIXTURES = Path(__file__).parent / "fixtures" / "navidrome"

OWNER = "listener"
PASSWORD = "correct horse battery staple"
#: An account that is no admin, given only the music library, as Navidrome gives a new one.
GUEST = "guest"
GUEST_PASSWORD = "a guest's password"
URL = "http://navidrome.test:4533"

SMOKESTACK = "2Wk9cQx1yVbN7pLr3TfH0a"
TOMORROW = "5Hn3vRt8kQm2xZc7bLp4Ds"
LAYLA = "7Jq1mWs5nBv9cXk2rTy6Ef"
BOSSA = "4Cx8pVn2mLq6wRt0yHb3Kd"
SO_WHAT = "9Lp2nXd6oCw3vYm8sUz1Gh"
BLUE_IN_GREEN = "3Mr4oYe7pDx5wZn9tVa2Ij"
VOICE_MEMO = "6Ns5qZf8rEy4aXo1uWb7Lm"
MIDNIGHT = "8Ot6rAg9sFz5bYp2vXc8Mn"

#: The identities those songs carry, as deadwax names them.
SMOKESTACK_KEY = "USMC15746289"
TOMORROW_KEY = "GBAYE0601498"
LAYLA_KEY = "USSM18700123"
LAYLA_MBID = "3f5c1e2a-7d4b-4c8e-9a61-2b7d0e9f4c13"
BOSSA_KEY = "DW1C5CAA97850EB2"
SO_WHAT_KEY = "USSM15900123"
BLUE_IN_GREEN_KEY = "USSM15900125"
MIDNIGHT_KEY = "DW75EF51079555A5"

#: In no library at all: a row that can only ever be pending.
SPOONFUL_KEY = "USMC16046324"

#: The ``lastScan`` the fake answers before any scan; each scan ended moves it on.
LAST_SCAN = datetime(2026, 11, 29, 3, 44, 31, tzinfo=UTC)

#: The calls an account other than the owner may make of the fake.
ANY_ACCOUNT = frozenset(
    {"getMusicFolders", "getScanStatus", "startScan", "search3", "getPlaylists", "getPlaylist"}
)

NOT_ADMIN = "User is not authorized for the given operation"


def pairs_of(form: Mapping[str, str] | Sequence[tuple[str, str]] | None) -> list[tuple[str, str]]:
    """A form body as the list of pairs it is on the wire, repeated fields and all."""
    if form is None:
        return []
    return list(form.items()) if isinstance(form, Mapping) else list(form)


def fixture(name: str) -> Any:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def library_songs() -> list[JsonObject]:
    return fixture("search3.json")["subsonic-response"]["searchResult3"]["song"]


@dataclass
class Account:
    password: str
    admin: bool = True
    #: The library ids it may see; ``None`` for every one, as an admin.
    libraries: set[int] | None = None


@dataclass
class StoredPlaylist:
    id: str
    name: str
    owner: str
    entries: list[str]
    comment: str = ""
    public: bool = False
    #: How many times a Subsonic write has changed it: ``changed``, as a counter.
    revision: int = 0
    #: Filled by rules from an ``.nsp`` file.
    smart: bool = False
    #: Imported from a playlist file, and kept in step with it by the server.
    synced: bool = False
    #: The file it was imported from, as the server sees it; empty if none.
    path: str = ""

    def touch(self) -> None:
        self.revision += 1


@dataclass
class FakeNavidrome:
    """Navidrome's playlists and library, answering the sync's transport calls."""

    songs: dict[str, JsonObject] = field(
        default_factory=lambda: {song["id"]: song for song in library_songs()}
    )
    playlists: dict[str, StoredPlaylist] = field(default_factory=dict[str, StoredPlaylist])
    #: Every Subsonic method called, in order, and every native path requested.
    calls: list[str] = field(default_factory=list[str])
    #: Runs just before a reply to the named method is built: how a test makes
    #: the phone edit the playlist in the middle of a sync.
    before: dict[str, Callable[[], None]] = field(default_factory=dict[str, "Callable[[], None]"])
    #: Whether a Subsonic reply carries real paths: the player's Report Real Path.
    report_real_path: bool = False
    #: Songs search3 leaves out, to stand in for a listing that comes back short.
    unlisted: set[str] = field(default_factory=set[str])
    #: Answer every listing page as if it were the first: a server that does
    #: not page, which the client must notice rather than list forever.
    ignores_offset: bool = False
    #: Answer a native PUT without applying its ``sync``, as 0.64.2 does on a
    #: playlist with no file: what the handover's check of the answer is for.
    ignores_sync: bool = False
    #: Whether a scan is running, as ``getScanStatus`` reports it.
    scanning: bool = False
    #: Keep a started scan running until the test ends it, rather than at once.
    holds_scans: bool = False
    #: Every ``startScan`` that started a scan, as opposed to one sent during one.
    scans_started: int = 0
    #: The ``target`` folders of each scan started, in order; empty for a whole one.
    scan_targets: list[list[str]] = field(default_factory=list[list[str]])
    #: End a running scan once ``getScanStatus`` has answered "scanning" this many
    #: more times: a scan that ends while a command waits on it, with nobody to end it.
    scan_polls_left: int | None = None
    #: What ``getScanStatus`` answers instead, if set: a server whose answer never moves.
    scan_answer: JsonObject | None = None
    #: What ``getMusicFolders`` lists: each library's id and name.
    libraries: dict[int, str] = field(default_factory=lambda: {1: "Music Library", 2: "Audiobooks"})
    #: Who may sign in: the owner, an admin, unless a test makes it otherwise.
    accounts: dict[str, Account] = field(
        default_factory=lambda: {
            OWNER: Account(PASSWORD),
            GUEST: Account(GUEST_PASSWORD, False, {1}),
        }
    )
    #: The library each song is in, where it is not the music library's ``1``.
    song_libraries: dict[str, int] = field(default_factory=dict[str, int])
    #: Songs written but not yet scanned, by the ``<library id>:<folder>`` they are in.
    unscanned: dict[str, list[JsonObject]] = field(default_factory=dict[str, list["JsonObject"]])
    #: What the running or last scan was, as ``getScanStatus``'s ``scanType`` says.
    scan_type: str = "quick"
    #: ``ND_DEFAULTPLAYLISTPUBLICVISIBILITY``: whether ``createPlaylist`` makes a
    #: new playlist public. True, as the owner's server has it.
    new_playlists_public: bool = True
    #: Every playlist given songs while public, by name: what a guest could have seen.
    filled_while_public: list[str] = field(default_factory=list[str])
    _next_id: int = 0
    _caller: str = OWNER

    @property
    def writes(self) -> list[str]:
        return [call for call in self.calls if call in ("createPlaylist", "updatePlaylist")]

    def add_playlist(
        self,
        name: str,
        entries: Sequence[str],
        *,
        owner: str = OWNER,
        comment: str = "",
        public: bool = False,
        playlist_id: str | None = None,
        smart: bool = False,
        synced: bool = False,
        path: str = "",
    ) -> str:
        playlist_id = playlist_id or self._new_id()
        self.playlists[playlist_id] = StoredPlaylist(
            playlist_id,
            name,
            owner,
            list(entries),
            comment,
            public,
            smart=smart,
            synced=synced,
            path=path,
        )
        return playlist_id

    def import_file(self, filename: str, entries: Sequence[str], *, public: bool = True) -> str:
        """What a scan does with a rendered playlist: a file-synced copy, as 0.64 names it."""
        return self.add_playlist(
            filename.rsplit(".", 1)[0].replace("-", " "),
            entries,
            comment=f"Auto-imported from '{filename}'",
            public=public,
            synced=True,
            path=f"/music/Playlists/{filename}",
        )

    def create(self, name: str, entries: Sequence[str]) -> str:
        """What Tempus does on "New playlist": the owner's, private, with no comment."""
        return self.add_playlist(name, entries)

    def rename(self, playlist_id: str, name: str) -> None:
        """A rename in Tempus: ``updatePlaylist`` with a new name."""
        self.playlists[playlist_id].name = name
        self.playlists[playlist_id].touch()

    def delete(self, playlist_id: str) -> None:
        """A delete in Tempus: ``deletePlaylist``."""
        del self.playlists[playlist_id]

    def edit(self, playlist_id: str, entries: Sequence[str]) -> None:
        """What Tempus does when an edit is saved: the whole list, replaced."""
        self.playlists[playlist_id].entries = list(entries)
        self.playlists[playlist_id].touch()

    def reorder_natively(self, playlist_id: str, entries: Sequence[str]) -> None:
        """A reorder in Navidrome's own UI: ``updated_at``, and so ``changed``, stays put."""
        stored = self.playlists[playlist_id]
        assert sorted(entries) == sorted(stored.entries), "a reorder, not an edit"
        stored.entries = list(entries)

    def play(self, song_id: str, at: datetime) -> None:
        """The owner playing a song in Tempus: a scrobble moves its count and ``played``.

        ``played`` is the latest play: one submitted late, with an earlier time, counts and
        leaves it where it is.
        """
        song = self.songs[song_id]
        song["playCount"] = song.get("playCount", 0) + 1
        latest = max(at, datetime.fromisoformat(song.get("played") or go_time(at)))
        song["played"] = go_time(latest)

    def place(self, target: str, title: str) -> str:
        """A file written into ``target``'s folder, found by the first scan that covers it."""
        song_id = f"so{hashlib.sha256(f'{target}/{title}'.encode()).hexdigest()[:20]}"
        song = deepcopy(library_songs()[0])
        song.update(id=song_id, title=title, isrc=[])
        for gone in ("musicBrainzId", "played", "playCount"):
            song.pop(gone, None)
        folder = target.split(":", 1)[1]
        song.update(
            artist="A. Writer",
            displayArtist="A. Writer",
            album=folder.rsplit("/", 1)[-1],
            path=f"{folder}/{title}.opus",
        )
        song["artists"] = [{"id": "ar-writer", "name": "A. Writer"}]
        self.unscanned.setdefault(target, []).append(song)
        self.song_libraries[song_id] = int(target.split(":", 1)[0])
        return song_id

    def add_part(
        self, folder: str, title: str, library: int = 2, *, isrc: str | None = None
    ) -> str:
        """An audiobook part already scanned into ``library``'s ``folder``.

        ``isrc`` is a ``TSRC`` frame the publisher left in the file, which
        narrate keeps byte-identical and Navidrome then answers in ``isrc`` (#300).
        """
        target = f"{library}:{folder}"
        song_id = self.place(target, title)
        self.songs.update((song["id"], song) for song in self.unscanned.pop(target))
        if isrc is not None:
            self.songs[song_id]["isrc"] = [isrc]
        return song_id

    def add_song(self, isrc: str, title: str, artist: str) -> str:
        """A song in the library for ``isrc``, shaped after the fixtures' first."""
        song = deepcopy(library_songs()[0])
        song_id = f"so{hashlib.sha256(isrc.encode()).hexdigest()[:20]}"
        song.update(id=song_id, isrc=[isrc], title=title, artist=artist, displayArtist=artist)
        song["artists"] = [{"id": f"ar-{song_id}", "name": artist}]
        self.songs[song_id] = song
        return song_id

    def entries(self, playlist_id: str) -> list[str]:
        return list(self.playlists[playlist_id].entries)

    def find(self, marker: str) -> StoredPlaylist:
        """The owner's one playlist carrying ``marker``. More than one fails the test."""
        (found,) = [
            p for p in self.playlists.values() if p.owner == OWNER and marker in p.comment.split()
        ]
        return found

    def request_json(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        form: Mapping[str, str] | Sequence[tuple[str, str]] | None = None,
        json_body: JsonObject | None = None,
    ) -> Any:
        split = urlsplit(url)
        assert f"{split.scheme}://{split.netloc}" == URL
        if split.path == "/auth/login":
            assert method == "POST" and json_body == {"username": OWNER, "password": PASSWORD}
            self.calls.append("auth/login")
            return fixture("auth_login.json")
        if split.path == "/api/song":
            return self._native_songs(headers or {}, parse_qs(split.query))
        if split.path.startswith("/api/playlist"):
            return self._native_playlist(method, split.path, headers or {}, json_body)
        assert split.path.startswith("/rest/") and method == "POST"
        return self._subsonic(split.path.removeprefix("/rest/"), pairs_of(form))

    def _subsonic(self, name: str, pairs: list[tuple[str, str]]) -> JsonObject:
        params: dict[str, list[str]] = {}
        for key, value in pairs:
            params.setdefault(key, []).append(value)
        one = {key: values[0] for key, values in params.items()}
        account = self.accounts.get(one.get("u", ""))
        expected = account and hashlib.md5((account.password + one["s"]).encode()).hexdigest()
        if not expected or one.get("t") != expected:
            return fixture("error_wrong_credentials.json")
        assert (one["v"], one["c"], one["f"]) == ("1.16.1", "deadwax", "json")
        self._caller = one["u"]
        assert self._caller == OWNER or name in ANY_ACCOUNT, f"{name} is the owner's call here"
        self.calls.append(name)
        if name in self.before:
            self.before.pop(name)()
        handler = getattr(self, f"_{name}")
        try:
            body = handler(one, params)
        except PermissionError as exc:
            return _failed(50, str(exc))
        except KeyError as exc:
            return _failed(70, f"not found: {exc}")
        except Refusal as refusal:
            return _failed(refusal.code, refusal.message)
        return {"subsonic-response": {**_ENVELOPE, **body}}

    def _getPlaylists(self, one: dict[str, str], params: dict[str, list[str]]) -> JsonObject:
        visible = [p for p in self.playlists.values() if self._sees(p)]
        return {"playlists": {"playlist": [self._summary(p) for p in visible]}}

    def _getPlaylist(self, one: dict[str, str], params: dict[str, list[str]]) -> JsonObject:
        stored = self.playlists[one["id"]]
        if not self._sees(stored):
            raise KeyError(one["id"])
        return {"playlist": {**self._summary(stored), "entry": self._children(stored.entries)}}

    def _search3(self, one: dict[str, str], params: dict[str, list[str]]) -> JsonObject:
        assert one["query"] == ""
        listed = [song_id for song_id in self.songs if song_id not in self.unlisted]
        if "musicFolderId" in one:
            library = int(one["musicFolderId"])
            seen = self.accounts[self._caller].libraries
            if library not in self.libraries or (seen is not None and library not in seen):
                raise Refusal(70, f"Library {library} not found or not accessible")
            listed = [i for i in listed if self.song_libraries.get(i, 1) == library]
        offset = 0 if self.ignores_offset else int(one["songOffset"])
        count = int(one["songCount"])
        return {"searchResult3": {"song": self._children(listed[offset : offset + count])}}

    def _createPlaylist(self, one: dict[str, str], params: dict[str, list[str]]) -> JsonObject:
        song_ids = params.get("songId", [])
        for song_id in song_ids:
            self.songs[song_id]  # noqa: B018 -- a KeyError is the server's "not found"
        if "playlistId" in one:
            stored = self.playlists[one["playlistId"]]
            self._check_owner(stored)
            if stored.smart or stored.synced:
                raise PermissionError("Playlist is not editable")
            stored.entries = list(song_ids)
            stored.touch()
        else:
            new = self.add_playlist(one["name"], song_ids, public=self.new_playlists_public)
            stored = self.playlists[new]
        if song_ids and stored.public:
            self.filled_while_public.append(stored.name)
        return {"playlist": {**self._summary(stored), "entry": self._children(stored.entries)}}

    def _updatePlaylist(self, one: dict[str, str], params: dict[str, list[str]]) -> JsonObject:
        stored = self.playlists[one["playlistId"]]
        self._check_owner(stored)
        if "name" in one:
            stored.name = one["name"]
        if "comment" in one:
            stored.comment = one["comment"]
        if "public" in one:
            stored.public = one["public"] == "true"
        stored.touch()
        return {}

    def _native_songs(self, headers: Mapping[str, str], query: dict[str, list[str]]) -> Any:
        token = fixture("auth_login.json")["token"]
        assert headers.get("X-ND-Authorization") == f"Bearer {token}"
        start, end = int(query["_start"][0]), int(query["_end"][0])
        self.calls.append(f"api/song {start}-{end}")
        if self.ignores_offset:
            start, end = 0, end - start
        listed = [song for song in fixture("native_songs.json") if song["id"] in self.songs]
        return listed[start:end]

    def _startScan(self, one: dict[str, str], params: dict[str, list[str]]) -> JsonObject:
        """Answered as 0.64.2 answers it: at once, with the scan under way, or refused."""
        if not self.accounts[self._caller].admin:
            raise Refusal(50, NOT_ADMIN)
        targets = params.get("target", [])
        for target in targets:
            self._check_target(target)
        if not self.scanning:
            self.scans_started += 1
            self.scan_targets.append(targets)
            self.scan_type = (
                "full"
                if one.get("fullScan") == "true"
                else "quick-selective"
                if targets
                else "quick"
            )
            for folder in [folder for folder in self.unscanned if not targets or folder in targets]:
                self.songs.update((song["id"], song) for song in self.unscanned.pop(folder))
            self.scanning = self.holds_scans
            return {"scanStatus": {**self._scan_status(), "scanning": True}}
        return {"scanStatus": self._scan_status()}

    def _check_target(self, target: str) -> None:
        number, colon, _ = target.partition(":")
        if not colon:
            raise Refusal(
                0,
                f"Invalid target parameter: invalid target format: {go_quote(target)} "
                "(expected libraryID:folderPath)",
            )
        if not number.lstrip("+-").isdigit():
            raise Refusal(
                0,
                f"Invalid target parameter: invalid library ID {go_quote(number)}: "
                f"strconv.Atoi: parsing {go_quote(number)}: invalid syntax",
            )
        if int(number) not in self.libraries:
            raise Refusal(70, f"Library with ID {int(number)} not found")

    def _getMusicFolders(self, one: dict[str, str], params: dict[str, list[str]]) -> JsonObject:
        seen = self.accounts[self._caller].libraries
        folders = [
            {"id": number, "name": name}
            for number, name in self.libraries.items()
            if seen is None or number in seen
        ]
        return {"musicFolders": {"musicFolder": folders}}

    def _getScanStatus(self, one: dict[str, str], params: dict[str, list[str]]) -> JsonObject:
        if self.scanning and self.scan_polls_left is not None:
            self.scanning = self.scan_polls_left > 0
            self.scan_polls_left = max(self.scan_polls_left - 1, 0)
        return {"scanStatus": self._scan_status()}

    def _scan_status(self) -> JsonObject:
        if self.scan_answer is not None:
            return {"scanning": self.scanning, **self.scan_answer}
        ended = max(self.scans_started - int(self.scanning), 0)
        last = LAST_SCAN + timedelta(seconds=8 * ended)
        return {
            "scanning": self.scanning,
            "count": len(self.songs),
            "lastScan": go_time(last),
            "scanType": self.scan_type,
        }

    def _scrobble(self, one: dict[str, str], params: dict[str, list[str]]) -> JsonObject:
        """A play submitted moves ``played`` and the count; "now playing" moves neither."""
        if one.get("submission", "true") != "true":
            return {}
        times = params.get("time", [])
        for n, song_id in enumerate(params["id"]):
            millis = int(times[n]) if n < len(times) else None
            at = datetime.now(UTC) if millis is None else datetime.fromtimestamp(millis / 1000, UTC)
            self.play(song_id, at)
        return {}

    def _deletePlaylist(self, one: dict[str, str], params: dict[str, list[str]]) -> JsonObject:
        stored = self.playlists[one["id"]]
        self._check_owner(stored)
        del self.playlists[stored.id]
        return {}

    def _native_playlist(
        self, method: str, path: str, headers: Mapping[str, str], body: JsonObject | None
    ) -> Any:
        from deadwax.snapshot.transport import SpotifyError

        token = fixture("auth_login.json")["token"]
        assert headers.get("X-ND-Authorization") == f"Bearer {token}"
        self.calls.append(f"{method} {path.removeprefix('/')}")
        if method == "GET" and path == "/api/playlist":
            visible = [p for p in self.playlists.values() if p.owner == OWNER or p.public]
            return [self._native(p) for p in visible]
        assert method == "PUT" and body is not None
        stored = self.playlists.get(path.removeprefix("/api/playlist/"))
        if stored is None:
            raise SpotifyError("HTTP 404: playlist not found")
        if stored.owner != OWNER:
            raise SpotifyError("HTTP 403: Updating playlist: Permission denied")
        if "sync" in body and stored.path and not self.ignores_sync:
            stored.synced = bool(body["sync"])
        if "comment" in body:
            stored.comment = str(body["comment"])
        return self._native(stored)

    def _native(self, stored: StoredPlaylist) -> JsonObject:
        return {
            "id": stored.id,
            "name": stored.name,
            "comment": stored.comment,
            "songCount": len(stored.entries),
            "ownerName": stored.owner,
            "public": stored.public,
            "path": stored.path,
            "sync": stored.synced,
            "rules": None,
        }

    def _sees(self, stored: StoredPlaylist) -> bool:
        """Whether the calling account is shown ``stored``: its own, or another's public one."""
        return stored.owner == self._caller or stored.public

    def _check_owner(self, stored: StoredPlaylist) -> None:
        if stored.owner != OWNER:
            raise PermissionError("Only the owner can edit this playlist")

    def _summary(self, stored: StoredPlaylist) -> JsonObject:
        summary: JsonObject = {
            "id": stored.id,
            "name": stored.name,
            "comment": stored.comment,
            "owner": stored.owner,
            "songCount": len(stored.entries),
            "readonly": stored.owner != OWNER or stored.smart or stored.synced,
            "changed": f"2026-10-06T12:{stored.revision // 60:02d}:{stored.revision % 60:02d}Z",
        }
        if stored.public:
            # 0.64.2 leaves the field out when it is false (#36), pinned by the parity suite.
            summary["public"] = True
        if stored.smart:
            summary["validUntil"] = "2026-10-06T13:00:00Z"
        return summary

    def _children(self, song_ids: Sequence[str]) -> list[JsonObject]:
        children = [deepcopy(self.songs[song_id]) for song_id in song_ids]
        if self._caller != OWNER:
            for child in children:
                child.pop("played", None)
                child.pop("playCount", None)
        if self.report_real_path:
            real = {song["id"]: song["path"] for song in fixture("native_songs.json")}
            for child in children:
                child["path"] = f"/music/{real[child['id']]}"
        return children

    def _new_id(self) -> str:
        self._next_id += 1
        return f"pl{self._next_id:020d}"


_ENVELOPE = {
    "status": "ok",
    "version": "1.16.1",
    "type": "navidrome",
    "serverVersion": "0.64.0 (1072e9f7)",
    "openSubsonic": True,
}


class Refusal(Exception):  # noqa: N818 -- the server's word, answered as a failed status
    """A call the server answers ``failed``, with its code and its words."""

    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def go_time(at: datetime) -> str:
    """``at`` as Go's ``time.RFC3339Nano`` writes it in UTC: trailing zeros dropped."""
    moment = at.astimezone(UTC)
    fraction = f".{moment.microsecond:06d}".rstrip("0").rstrip(".")
    return f"{moment:%Y-%m-%dT%H:%M:%S}{fraction}Z"


def go_quote(text: str) -> str:
    """``text`` as Go's ``%q`` quotes it, for the printable text a test sends."""
    return json.dumps(text, ensure_ascii=False)


def _failed(code: int, message: str) -> JsonObject:
    return {
        "subsonic-response": {
            **_ENVELOPE,
            "status": "failed",
            "error": {"code": code, "message": message},
        }
    }
