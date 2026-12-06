"""The scenarios #31 was specified in: adding a song nobody has yet, from the phone.

The phone is an HTTP client on loopback, sending what ``tailscale serve`` would:
the request, and the ``Tailscale-User-Login`` it vouches for. This is the one
module in the suite that opens a socket — its own server's, on 127.0.0.1,
because listening there and nowhere else is what the identity gate rests on.
The search for "teardrop massive attack" is Deezer's and MusicBrainz's
recorded answers (see ``tests/recorded_search.py``), and the lookup of the 1998
recording on *Mezzanine* is MusicBrainz's, as both answered on 2026-10-07;
neither can be seeded, and the suite never reaches the network.
"""

from __future__ import annotations

import json
import threading
import time
from contextlib import contextmanager
from dataclasses import replace
from typing import TYPE_CHECKING

import pytest
from conftest import (
    TEARDROP_1998_ISRC,
    TEARDROP_1998_MBID,
    TEST_CONTACT,
    FakeClock,
    RecordedMusicBrainz,
    mb_recorded,
)
from fake_navidrome import SMOKESTACK, SMOKESTACK_KEY, TOMORROW, TOMORROW_KEY
from recorded_search import EXAMPLES, RecordedDeezer, fuzzy_recorded, isrcs_recorded
from request_phone import FRIEND_LOGIN, OWNER_LOGIN, Phone, serving, start
from test_sync_acceptance import row

from deadwax.acquire import routes
from deadwax.command import EXIT_OK
from deadwax.library import identity
from deadwax.request.deezer import Deezer
from deadwax.request.server import HOST
from deadwax.resolve.musicbrainz import MusicBrainzClient, RateLimiter
from deadwax.snapshot import manifest
from deadwax.snapshot.jsonread import read_objects
from deadwax.sync.repository import Repository

if TYPE_CHECKING:
    from collections.abc import Generator, Mapping
    from pathlib import Path

    from conftest import SyncRun

    from deadwax.request.server import Server
    from deadwax.snapshot.jsonread import JsonObject
    from deadwax.snapshot.manifest import Track

ADD_TEARDROP = {"mbid": TEARDROP_1998_MBID, "playlist": "chill"}


# --- Scenario: search, pick, add -------------------------------------------------


def test_searching_picking_and_adding_puts_the_song_at_the_end_of_the_playlist(
    phone: Phone,
) -> None:
    searched = phone.get("/search?q=teardrop+massive+attack")
    assert searched.status == 200
    labels = {match["mbid"]: match["label"] for match in searched.body["matches"]}
    assert labels[TEARDROP_1998_MBID] == "Teardrop — Massive Attack · 5:30 · Mezzanine, 1998"

    listed = phone.get("/playlists")
    assert listed.status == 200
    assert listed.body["playlists"] == [{"slug": "chill", "name": "chill"}]

    added = phone.post("/add", ADD_TEARDROP)
    assert added.status == 200
    assert added.body["added"] is True
    assert added.body["playlist"] == "chill"
    assert "chill" in added.body["message"]
    assert "waiting to download" in added.body["message"]

    last = phone.tracks()[-1]
    assert last.musicbrainz_recording_id == TEARDROP_1998_MBID
    assert last.isrc == TEARDROP_1998_ISRC
    assert last.position == 1
    assert [identity.key_for(track) for track in phone.tracks()] == [
        SMOKESTACK_KEY,
        TEARDROP_1998_ISRC,
    ]


def test_the_addition_is_one_commit_naming_who_asked_for_what(phone: Phone) -> None:
    before = phone.commits()

    phone.post("/add", ADD_TEARDROP)

    assert phone.commits() == ["chore(manifests): chill +1 requested", *before]
    body = phone.git("show", "--no-patch", "--format=%b", "HEAD")
    assert f"Requested by {OWNER_LOGIN}:" in body
    assert f"Massive Attack - Teardrop [{TEARDROP_1998_ISRC}]" in body
    changed = phone.git("show", "--name-only", "--format=", "HEAD")
    assert changed == "manifests/chill.json"
    assert phone.git("status", "--porcelain") == ""


# --- A recording with no length is never offered (#39) --------------------------


def lengthless(payload: JsonObject, *mbids: str) -> JsonObject:
    """``payload`` as MusicBrainz would answer it if the named recordings had no length.

    Derived from the recorded answers, not recorded: the lengths are taken out.
    """
    recordings = read_objects(payload, "recordings") if "recordings" in payload else [payload]
    for recording in recordings:
        if not mbids or recording.get("id") in mbids:
            recording.pop("length", None)
    return payload


def test_a_recording_with_no_length_is_left_off_the_pick_list(phone: Phone) -> None:
    phone.api.index_isrcs(lengthless(isrcs_recorded(), TEARDROP_1998_MBID))

    searched = phone.get("/search?q=teardrop+massive+attack")

    assert searched.status == 200
    mbids = [match["mbid"] for match in searched.body["matches"]]
    # Deezer's ten hits are twelve recordings on MusicBrainz; ten are offered.
    assert len(mbids) == 10
    assert TEARDROP_1998_MBID not in mbids
    assert "message" not in searched.body


def test_a_search_where_no_match_has_a_length_says_so(phone: Phone) -> None:
    """Deezer's recordings first, then MusicBrainz's own: 103 between them, none with a length."""
    (example,) = (example for example in EXAMPLES if example.typed == "teardorp masive atack")
    query, answer = fuzzy_recorded(example)
    phone.api.index_isrcs(lengthless(isrcs_recorded()))
    phone.api.answer_search(query, lengthless(answer))

    searched = phone.get("/search?q=teardorp+masive+atack")

    assert searched.status == 200
    assert searched.body["matches"] == []
    assert searched.body["message"] == (
        "MusicBrainz has 103 recording(s) matching 'teardorp masive atack', but none has a "
        "length there, so none could be downloaded."
    )


def test_an_add_of_a_recording_with_no_length_is_refused(phone: Phone) -> None:
    phone.api.answer_with(TEARDROP_1998_MBID, lengthless(mb_recorded("recording_teardrop_isrcs")))
    chill = phone.manifests / "chill.json"
    before, commits = chill.read_bytes(), phone.commits()

    added = phone.post("/add", ADD_TEARDROP)

    assert added.status == 422
    assert "MusicBrainz has no length for Teardrop — Massive Attack" in added.body["error"]
    assert chill.read_bytes() == before
    assert phone.commits() == commits


# --- Scenario: it arrives ---------------------------------------------------------


def test_a_requested_song_reaches_the_playlist_once_navidrome_has_its_file(
    phone: Phone, sync_run: SyncRun
) -> None:
    """acquire's part is #30's to prove; what is proved here is both ends of it.

    The row is one ``acquire`` searches for by its own metadata, and once the
    file is in the library and Navidrome lists it, ``sync`` puts it in the
    playlist.
    """
    sync_run.server.songs.pop(TOMORROW)
    assert sync_run() == EXIT_OK
    playlist_id = sync_run.server.find("deadwax:chill").id
    phone.post("/add", ADD_TEARDROP)

    requested = phone.tracks()[-1]
    chosen = routes.ready(requested, TEARDROP_1998_ISRC)
    assert isinstance(chosen, routes.Ready) and chosen.by_metadata

    assert sync_run() == EXIT_OK
    assert sync_run.server.entries(playlist_id) == [SMOKESTACK]

    teardrop = scanned_in(sync_run, requested)
    assert sync_run() == EXIT_OK
    assert sync_run.server.entries(playlist_id) == [SMOKESTACK, teardrop]


def scanned_in(run: SyncRun, track: Track) -> str:
    """The file acquire wrote, as Navidrome lists it after a scan. Returns its song ID."""
    song_id = "1Td8xMa4sQw7eRt2yUi5Op"
    path = f"Massive Attack/Mezzanine/Teardrop [{track.isrc}].opus"
    song = dict(run.server.songs[SMOKESTACK])
    song.update(
        id=song_id,
        title=track.title,
        album="Mezzanine",
        artist="Massive Attack",
        artists=[{"id": "ar-massive", "name": "Massive Attack"}],
        duration=330,
        path=path,
        musicBrainzId=track.musicbrainz_recording_id,
        isrc=[track.isrc],
    )
    run.server.songs[song_id] = song
    (run.library / path).parent.mkdir(parents=True, exist_ok=True)
    (run.library / path).touch()
    return song_id


# --- Scenario: someone else on the tailnet cannot add ---------------------------


@pytest.mark.parametrize("login", [FRIEND_LOGIN, None, ""], ids=["friend", "absent", "blank"])
def test_anyone_but_the_owner_is_refused_and_nothing_is_written(
    phone: Phone, login: str | None
) -> None:
    path = manifest.path_for(phone.manifests, "chill")
    before, commits = path.read_bytes(), phone.commits()

    refused = phone.post("/add", ADD_TEARDROP, login=login)

    assert refused.status == 403
    assert "error" in refused.body
    assert path.read_bytes() == before
    assert phone.commits() == commits
    assert phone.api.sent == []


def test_the_owner_login_is_matched_ignoring_case(phone: Phone) -> None:
    assert phone.get("/playlists", login=OWNER_LOGIN.upper()).status == 200


@pytest.mark.parametrize(
    "sent",
    [
        {"Origin": "https://evil.example"},
        {"Sec-Fetch-Site": "cross-site"},
        {"Sec-Fetch-Site": "same-site"},
    ],
    ids=["origin", "cross-site", "same-site"],
)
def test_a_web_page_on_the_owners_phone_cannot_add(phone: Phone, sent: dict[str, str]) -> None:
    """``tailscale serve`` vouches for the phone, whatever on it sent the request.

    A page open in its browser sends these; the shortcut sends neither.
    """
    path = manifest.path_for(phone.manifests, "chill")
    before, commits = path.read_bytes(), phone.commits()

    refused = phone.post("/add", ADD_TEARDROP, headers=sent)

    assert refused.status == 403
    assert path.read_bytes() == before
    assert phone.commits() == commits
    assert phone.api.sent == []


def test_an_add_that_does_not_say_it_is_json_is_refused(phone: Phone) -> None:
    """A page can POST text/plain anywhere without asking first; JSON it cannot."""
    path = manifest.path_for(phone.manifests, "chill")
    before, commits = path.read_bytes(), phone.commits()

    refused = phone.post("/add", ADD_TEARDROP, headers={"Content-Type": "text/plain"})

    assert refused.status == 415
    assert path.read_bytes() == before
    assert phone.commits() == commits
    assert phone.api.sent == []


def test_the_owner_typing_an_address_into_the_browser_is_answered(phone: Phone) -> None:
    """A navigation the person made is ``Sec-Fetch-Site: none``, and is not a page's doing."""
    assert phone.get_with("/playlists", {"Sec-Fetch-Site": "none"}).status == 200


# --- Scenario: the server is not reachable except through tailscale serve -------


def test_the_server_listens_on_loopback_only(phone: Phone) -> None:
    """The one rule the identity header is trusted on: no tailnet peer can connect.

    Bound to the tailnet address, any device on it could send its own
    ``Tailscale-User-Login``; ``tailscale serve`` strips a forged one only from
    requests that come through it.
    """
    assert HOST == "127.0.0.1"
    assert phone.server.server_address[0] == "127.0.0.1"


# --- Scenario: adding a song twice does nothing ---------------------------------


def test_adding_the_same_recording_again_writes_nothing_and_says_so(phone: Phone) -> None:
    phone.post("/add", ADD_TEARDROP)
    path = manifest.path_for(phone.manifests, "chill")
    before, commits = path.read_bytes(), phone.commits()

    again = phone.post("/add", ADD_TEARDROP)

    assert again.status == 200
    assert again.body["added"] is False
    assert "already in chill" in again.body["message"]
    assert path.read_bytes() == before
    assert phone.commits() == commits


def test_a_row_with_the_same_mbid_and_another_isrc_is_already_there(phone: Phone) -> None:
    """The MBID ``resolve`` found decides, whatever ISRC the row came with."""
    spotify_row = replace(
        row(SMOKESTACK_KEY),
        title="Teardrop",
        isrc="GBAAA9800399",
        musicbrainz_recording_id=TEARDROP_1998_MBID,
    )
    phone.commit_manifest("chill", row(SMOKESTACK_KEY), spotify_row)
    commits = phone.commits()

    again = phone.post("/add", ADD_TEARDROP)

    assert again.body["added"] is False
    assert phone.commits() == commits
    assert len(phone.tracks()) == 2


def test_a_row_under_another_of_the_recordings_isrcs_is_already_there(phone: Phone) -> None:
    """A recording has several ISRCs, and a Spotify row carries whichever Spotify had.

    Nor can its MBID be relied on: half the rows have none yet, and ``resolve``
    may have picked another recording sharing that ISRC.
    """
    spotify_row = replace(
        row(SMOKESTACK_KEY), title="Teardrop", isrc="GBAAA9800322", musicbrainz_recording_id=None
    )
    phone.commit_manifest("chill", row(SMOKESTACK_KEY), spotify_row)
    commits = phone.commits()

    again = phone.post("/add", ADD_TEARDROP)

    assert again.body["added"] is False
    assert phone.commits() == commits
    assert len(phone.tracks()) == 2


# --- A song already held elsewhere keeps its identity (#39) -----------------------

#: The row Spotify gave the 1998 Teardrop: another of its ISRCs than the sorted-first.
SPOTIFY_TEARDROP_ISRC = "GBAAA9800322"


def spotify_teardrop(**changes: object) -> Track:
    fields: dict[str, object] = {
        "title": "Teardrop",
        "artists": ("Massive Attack",),
        "album": "Mezzanine",
        "isrc": SPOTIFY_TEARDROP_ISRC,
        "spotify_id": "67Hna13dNDkZvBpTXRIaOJ",
        "duration_ms": 330_773,
        "musicbrainz_recording_id": None,
    }
    fields.update(changes)
    return replace(row(SMOKESTACK_KEY), **fields)  # type: ignore[arg-type]


def test_a_song_another_playlist_holds_is_added_as_that_row(phone: Phone) -> None:
    held = spotify_teardrop()
    phone.commit_manifest("trip-hop", held)

    added = phone.post("/add", ADD_TEARDROP)

    assert added.status == 200
    assert added.body["added"] is True
    assert "the song trip-hop already has, so it is not downloaded twice" in added.body["message"]
    last = phone.tracks()[-1]
    assert last.requested is True
    assert replace(last, position=held.position, added_at=held.added_at, requested=False) == held
    assert identity.key_for(last) == SPOTIFY_TEARDROP_ISRC
    assert last.position == 1
    body = phone.git("show", "--no-patch", "--format=%b", "HEAD")
    assert f"MusicBrainz recording {TEARDROP_1998_MBID}. Copied from the row" in body


def test_a_song_held_only_by_its_mbid_is_added_as_that_row(phone: Phone) -> None:
    """An ISRC MusicBrainz does not list for the recording, but resolve gave it this MBID."""
    held = spotify_teardrop(isrc="GBXXX9800999", musicbrainz_recording_id=TEARDROP_1998_MBID)
    phone.commit_manifest("trip-hop", held)

    phone.post("/add", ADD_TEARDROP)

    assert identity.key_for(phone.tracks()[-1]) == "GBXXX9800999"


def test_a_song_an_archived_playlist_held_is_added_as_that_row(phone: Phone) -> None:
    path = phone.commit_manifest("trip-hop", spotify_teardrop())
    archived = path.parent / "archive" / path.name
    archived.parent.mkdir()
    phone.git("mv", str(path), str(archived))
    phone.git("commit", "--quiet", "--message", "archive trip-hop")

    phone.post("/add", ADD_TEARDROP)

    assert identity.key_for(phone.tracks()[-1]) == SPOTIFY_TEARDROP_ISRC


def test_a_held_row_with_no_length_is_copied_not_refused(phone: Phone) -> None:
    """acquire reports it present, or fetches it by its Spotify id: no length is needed."""
    phone.commit_manifest("trip-hop", spotify_teardrop(duration_ms=None))

    added = phone.post("/add", ADD_TEARDROP)

    assert added.status == 200
    assert added.body["added"] is True
    assert identity.key_for(phone.tracks()[-1]) == SPOTIFY_TEARDROP_ISRC


def test_a_recording_whose_length_is_zero_is_refused(phone: Phone) -> None:
    recording = mb_recorded("recording_teardrop_isrcs")
    recording["length"] = 0
    phone.api.answer_with(TEARDROP_1998_MBID, recording)
    commits = phone.commits()

    added = phone.post("/add", ADD_TEARDROP)

    assert added.status == 422
    assert phone.commits() == commits


def test_a_song_held_nowhere_gets_a_row_of_its_own(phone: Phone) -> None:
    phone.post("/add", ADD_TEARDROP)

    last = phone.tracks()[-1]
    assert last.isrc == TEARDROP_1998_ISRC
    assert last.spotify_id is None


# --- The request marks the row (#53) ----------------------------------------------


def test_the_row_a_request_appends_is_marked_requested(phone: Phone) -> None:
    """Scenario: the request marks the row -- what puts it first in acquire's queue."""
    phone.post("/add", ADD_TEARDROP)

    *before, last = phone.tracks()
    assert last.requested is True
    assert not any(track.requested for track in before)
    stored = json.loads(manifest.path_for(phone.manifests, "chill").read_text())
    assert stored["tracks"][-1]["requested"] is True


def test_a_row_copied_from_another_manifest_is_marked_too(phone: Phone) -> None:
    """The held row was nobody's request, but the copy is this one's."""
    phone.commit_manifest("trip-hop", spotify_teardrop())

    phone.post("/add", ADD_TEARDROP)

    assert phone.tracks()[-1].requested is True
    trip_hop = phone.manifests / "trip-hop.json"
    assert not any(track.requested for track in manifest.read(trip_hop).tracks)


# --- Request and sync write one manifest, one at a time ---------------------------


def test_an_add_builds_on_a_change_committed_while_it_waited_for_the_lock(
    phone: Phone, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The manifest is read once the lock is held, never before it.

    So a sync that held the lock first, and committed a row, is what the add
    builds on: both rows stand, and the add's commit adds only its own.
    """
    held = Repository.lock

    @contextmanager
    def synced_first(self: Repository) -> Generator[None]:
        phone.commit_manifest("chill", row(SMOKESTACK_KEY), row(TOMORROW_KEY))
        with held(self):
            yield

    monkeypatch.setattr(Repository, "lock", synced_first)

    assert phone.post("/add", ADD_TEARDROP).body["added"] is True

    keys = [identity.key_for(track) for track in phone.tracks()]
    assert keys == [SMOKESTACK_KEY, TOMORROW_KEY, TEARDROP_1998_ISRC]
    added = [
        line
        for line in phone.git("show", "--format=", "HEAD").splitlines()
        if line.startswith("+") and not line.startswith("+++")
    ]
    assert any(TEARDROP_1998_ISRC in line for line in added)
    assert not any(TOMORROW_KEY in line for line in added)


def test_an_add_waits_while_another_writer_holds_the_lock(phone: Phone) -> None:
    path = manifest.path_for(phone.manifests, "chill")
    before, commits = path.read_bytes(), phone.commits()
    answers: list[bool] = []

    def add() -> None:
        answers.append(phone.post("/add", ADD_TEARDROP).body["added"])

    with Repository(phone.root).lock():
        adding = threading.Thread(target=add)
        adding.start()
        time.sleep(0.3)
        assert path.read_bytes() == before
        assert phone.commits() == commits
    adding.join(timeout=10)

    assert answers == [True]
    assert phone.commits()[0] == "chore(manifests): chill +1 requested"


# --- Scenario: MusicBrainz's limit holds under impatience -----------------------


class _Stamped:
    """MusicBrainz answering every search, noting when each request arrived."""

    def __init__(self) -> None:
        self.at: list[float] = []

    def request(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        form: Mapping[str, str] | None = None,
    ) -> JsonObject:
        self.at.append(time.monotonic())
        return mb_recorded("search_teardrop")


def test_five_searches_at_once_reach_musicbrainz_one_interval_apart(
    checkout: Path, running: list[Server]
) -> None:
    """Five taps in two seconds, each served by its own thread, on the real clock.

    The interval is shortened to keep the suite fast; the spacing does not
    depend on its length, and the client's default is one second.
    """
    interval = 0.1
    transport = _Stamped()
    client = MusicBrainzClient(TEST_CONTACT, transport, limiter=RateLimiter(interval))
    deezer = Deezer(RecordedDeezer())
    phone = Phone(
        checkout,
        start(serving(checkout, client, deezer), running),
        RecordedMusicBrainz({}, FakeClock()),
    )
    go = threading.Barrier(5)
    answers: list[int] = []

    def search() -> None:
        go.wait()
        answers.append(phone.get("/search?q=teardrop+massive+attack").status)

    threads = [threading.Thread(target=search) for _ in range(5)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert answers == [200] * 5
    arrivals = sorted(transport.at)
    gaps = [later - earlier for earlier, later in zip(arrivals, arrivals[1:], strict=False)]
    # A scheduler's microseconds between the limiter's stamp and the request.
    assert min(gaps) >= interval - 0.01
