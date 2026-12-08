"""The OpenSubsonic client: what it sends, and how it reads what comes back.

The replies are the fixtures in ``tests/fixtures/navidrome/`` — synthesised
from the spec, apart from the two recorded ones; see the README there.
"""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from conftest import FakeClock
from fake_navidrome import (
    BLUE_IN_GREEN,
    BOSSA,
    LAYLA,
    LAYLA_MBID,
    OWNER,
    PASSWORD,
    SMOKESTACK,
    TOMORROW,
    URL,
    FakeNavidrome,
    fixture,
    pairs_of,
)

from deadwax.snapshot.transport import SpotifyError
from deadwax.sync.subsonic import (
    Credentials,
    NativePaths,
    NavidromeError,
    Refused,
    Scans,
    ScanStatus,
    Subsonic,
    load_credentials,
)

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from deadwax.snapshot.jsonread import JsonObject

CREDENTIALS = Credentials(URL, OWNER, PASSWORD)


class Replay:
    """Answers each Subsonic method with one fixture, recording what was sent."""

    def __init__(self, replies: Mapping[str, Any]) -> None:
        self._replies = dict(replies)
        self.sent: list[tuple[str, str, list[tuple[str, str]]]] = []

    def request_json(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        form: Mapping[str, str] | Sequence[tuple[str, str]] | None = None,
        json_body: JsonObject | None = None,
    ) -> Any:
        self.sent.append((method, url, pairs_of(form)))
        reply = self._replies[url.rsplit("/", 1)[-1]]
        if isinstance(reply, BaseException):
            raise reply
        return reply


def test_credentials_travel_in_the_body_and_never_the_url() -> None:
    """A token in a query string is replayable, and URLs are what errors print."""
    replay = Replay({"getPlaylists": fixture("getPlaylists.json")})

    Subsonic(CREDENTIALS, replay).playlists()

    ((method, url, form),) = replay.sent
    fields = dict(form)
    assert method == "POST"
    assert url == f"{URL}/rest/getPlaylists"
    assert fields["u"] == OWNER
    assert fields["t"] == hashlib.md5((PASSWORD + fields["s"]).encode()).hexdigest()
    assert PASSWORD not in url and PASSWORD not in fields.values()
    assert (fields["v"], fields["c"], fields["f"]) == ("1.16.1", "deadwax", "json")


def test_every_call_gets_a_fresh_salt() -> None:
    replay = Replay({"getPlaylists": fixture("getPlaylists.json")})
    client = Subsonic(CREDENTIALS, replay)

    client.playlists()
    client.playlists()

    assert dict(replay.sent[0][2])["s"] != dict(replay.sent[1][2])["s"]


def test_the_server_advertises_the_form_post_extension_the_client_relies_on() -> None:
    """Recorded from the live 0.64.0 server: every call here is a form POST."""
    extensions = fixture("getOpenSubsonicExtensions.json")["subsonic-response"]
    assert "formPost" in {extension["name"] for extension in extensions["openSubsonicExtensions"]}


def test_playlists_are_read_with_their_owner_comment_and_visibility() -> None:
    replay = Replay({"getPlaylists": fixture("getPlaylists.json")})

    playlists = Subsonic(CREDENTIALS, replay).playlists()

    assert [(p.name, p.owner, p.public) for p in playlists] == [
        ("chill", OWNER, True),
        ("chill (mine)", "friend", True),
        ("doom", OWNER, False),
    ]
    assert playlists[0].comment is not None and "deadwax:chill" in playlists[0].comment


def test_a_playlists_songs_come_back_in_order_with_their_identity_fields() -> None:
    replay = Replay({"getPlaylist": fixture("getPlaylist.json")})

    playlist = Subsonic(CREDENTIALS, replay).playlist("1Aa2Bb3Cc4Dd5Ee6Ff7Gg8")

    assert playlist.song_ids == [SMOKESTACK, TOMORROW]
    first = playlist.songs[0]
    assert first.isrcs == ("USMC15746289",)
    assert first.title == "Smokestack Lightning"
    assert first.artists == ("Howlin' Wolf",)
    assert first.album_artist == "Howlin' Wolf"
    assert first.duration_seconds == 191
    assert dict(replay.sent[0][2])["id"] == "1Aa2Bb3Cc4Dd5Ee6Ff7Gg8"


def test_an_entry_with_no_id_stops_the_read_rather_than_vanishing() -> None:
    """Skipped, it would look removed — and a removal is what must never be invented."""
    reply = fixture("getPlaylist.json")
    del reply["subsonic-response"]["playlist"]["entry"][1]["id"]

    with pytest.raises(NavidromeError, match="cannot be told apart from a removal"):
        Subsonic(CREDENTIALS, Replay({"getPlaylist": reply})).playlist("1Aa2Bb3Cc4Dd5Ee6Ff7Gg8")


def test_song_entries_carry_isrc_arrays_mbids_and_every_artist() -> None:
    replay = Replay({"search3": fixture("search3.json")})

    songs = {song.id: song for song in Subsonic(CREDENTIALS, replay).songs()}

    assert songs[LAYLA].musicbrainz_id == LAYLA_MBID
    assert songs[LAYLA].isrcs == ()
    assert songs[BOSSA].musicbrainz_id is None
    assert songs[BLUE_IN_GREEN].artists == ("Miles Davis", "Bill Evans")
    fields = dict(replay.sent[0][2])
    assert fields["query"] == ""
    assert (fields["artistCount"], fields["albumCount"]) == ("0", "0")


def test_a_played_song_says_when_and_how_often() -> None:
    """``played`` is the account's last play; Navidrome sends it only once there was one."""
    server = FakeNavidrome()
    server.play(SMOKESTACK, datetime(2026, 10, 7, 20, 5, tzinfo=UTC))
    server.play(SMOKESTACK, datetime(2026, 10, 7, 21, 0, tzinfo=UTC))

    songs = {song.id: song for song in Subsonic(CREDENTIALS, server).songs()}

    assert songs[SMOKESTACK].played == datetime(2026, 10, 7, 21, 0, tzinfo=UTC).timestamp()
    assert songs[SMOKESTACK].play_count == 2
    assert (songs[TOMORROW].played, songs[TOMORROW].play_count) == (None, None)


@pytest.mark.parametrize(
    ("played", "expected"),
    [
        ("2026-10-07T22:00:00.5+02:00", datetime(2026, 10, 7, 20, 0, 0, 500000, tzinfo=UTC)),
        ("2026-10-07T20:00:00", datetime(2026, 10, 7, 20, 0, tzinfo=UTC)),
        ("0001-01-01T00:00:00+01:00", None),
        ("yesterday", None),
        ("", None),
    ],
)
def test_a_played_time_is_read_in_any_zone_and_nonsense_is_none(
    played: str, expected: datetime | None
) -> None:
    reply = fixture("getPlaylist.json")
    reply["subsonic-response"]["playlist"]["entry"][0].update(played=played, playCount=1)

    song = Subsonic(CREDENTIALS, Replay({"getPlaylist": reply})).playlist("x").songs[0]

    assert song.played == (None if expected is None else expected.timestamp())


def test_every_song_read_is_heard_and_nothing_more_is_asked() -> None:
    server = FakeNavidrome()
    playlist = server.add_playlist("chill", [SMOKESTACK, TOMORROW])
    heard: list[str] = []
    client = Subsonic(CREDENTIALS, server, heard=lambda song: heard.append(song.id))

    client.playlist(playlist)
    listed = [song.id for song in client.songs()]

    assert heard == [SMOKESTACK, TOMORROW, *listed]
    assert server.calls == ["getPlaylist", "search3"]


def test_the_library_is_listed_a_page_at_a_time(monkeypatch: pytest.MonkeyPatch) -> None:
    from deadwax.sync import subsonic

    monkeypatch.setattr(subsonic, "SONG_PAGE_SIZE", 3)
    server = FakeNavidrome()

    songs = list(Subsonic(CREDENTIALS, server).songs())

    assert [song.id for song in songs] == list(server.songs)
    assert server.calls == ["search3", "search3", "search3"]


def test_one_librarys_songs_are_listed_page_after_page_and_no_others(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A long book runs past one page; the music beside it is never one of its parts."""
    from deadwax.sync import subsonic

    monkeypatch.setattr(subsonic, "SONG_PAGE_SIZE", 2)
    server = FakeNavidrome()
    parts = {
        server.add_part("A. Writer/Long Book [0001]", f"{n:03d} - Part {n}") for n in (1, 2, 3)
    }
    heard: list[str] = []
    client = Subsonic(CREDENTIALS, server, heard=lambda song: heard.append(song.id))

    assert client.library_song_ids("2") == parts
    assert server.calls == ["search3", "search3"]
    assert client.library_song_ids("1") == set(server.songs) - parts
    assert heard == []


def test_a_library_the_account_cannot_see_is_refused_with_the_servers_code() -> None:
    with pytest.raises(Refused) as refused:
        Subsonic(CREDENTIALS, FakeNavidrome()).library_song_ids("99")

    assert (refused.value.code, refused.value.reason) == (
        70,
        "Library 99 not found or not accessible",
    )


def test_a_listing_that_ignores_its_offset_is_refused_rather_than_read_forever(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from deadwax.sync import subsonic

    monkeypatch.setattr(subsonic, "SONG_PAGE_SIZE", 3)
    server = FakeNavidrome(ignores_offset=True)

    with pytest.raises(NavidromeError, match="not paging"):
        list(Subsonic(CREDENTIALS, server).songs())

    assert server.calls == ["search3", "search3"]


def test_a_native_listing_that_ignores_its_offset_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from deadwax.sync import subsonic

    monkeypatch.setattr(subsonic, "NATIVE_PAGE_SIZE", 3)
    server = FakeNavidrome(ignores_offset=True)

    with pytest.raises(NavidromeError, match="not paging"):
        NativePaths(CREDENTIALS, server)()

    assert server.calls == ["auth/login", "api/song 0-3", "api/song 3-6"]


def test_a_new_playlist_is_created_with_its_songs_and_its_id_returned() -> None:
    replay = Replay({"createPlaylist": fixture("createPlaylist.json")})

    playlist_id = Subsonic(CREDENTIALS, replay).create_playlist("chill", [SMOKESTACK])

    assert playlist_id == "2Rr3Ss4Tt5Uu6Vv7Ww8Xx9"
    form = replay.sent[0][2]
    assert ("name", "chill") in form
    assert [value for name, value in form if name == "songId"] == [SMOKESTACK]


def test_a_creation_that_does_not_name_its_playlist_is_refused() -> None:
    """Pre-1.14 servers answer with a bare success; guessing the playlist is not safe."""
    reply = {"subsonic-response": {"status": "ok", "version": "1.13.0"}}

    with pytest.raises(NavidromeError, match="did not say which playlist"):
        Subsonic(CREDENTIALS, Replay({"createPlaylist": reply})).create_playlist("chill", [])


def test_replacing_a_playlists_songs_sends_the_whole_list_in_order() -> None:
    server = FakeNavidrome()
    playlist_id = server.add_playlist("chill", [SMOKESTACK])

    Subsonic(CREDENTIALS, server).replace_songs(playlist_id, [TOMORROW, SMOKESTACK, LAYLA])

    assert server.entries(playlist_id) == [TOMORROW, SMOKESTACK, LAYLA]


def test_describing_a_playlist_sets_its_name_comment_and_visibility() -> None:
    server = FakeNavidrome()
    playlist_id = server.add_playlist("radio-aaa", [SMOKESTACK], public=True)

    Subsonic(CREDENTIALS, server).describe_playlist(
        playlist_id, name="radio-bbb", comment="rebuilt", public=False
    )

    stored = server.playlists[playlist_id]
    assert (stored.name, stored.comment, stored.public) == ("radio-bbb", "rebuilt", False)


def test_describing_a_playlist_without_a_name_leaves_its_name() -> None:
    replay = Replay({"updatePlaylist": {"subsonic-response": {"status": "ok"}}})

    Subsonic(CREDENTIALS, replay).describe_playlist("pl1", comment="kept")

    assert [name for name, _ in replay.sent[0][2]].count("name") == 0


def test_a_playlist_created_is_public_where_the_server_makes_new_ones_public() -> None:
    """``ND_DEFAULTPLAYLISTPUBLICVISIBILITY=true``, as the owner's server has it."""
    server = FakeNavidrome()

    playlist_id = Subsonic(CREDENTIALS, server).create_playlist("new", [])

    assert server.playlists[playlist_id].public


def test_wrong_credentials_are_reported_with_the_servers_reason() -> None:
    replay = Replay({"getPlaylists": fixture("error_wrong_credentials.json")})

    with pytest.raises(NavidromeError, match="Wrong username or password"):
        Subsonic(CREDENTIALS, replay).playlists()


def test_the_error_envelope_the_real_server_sends_is_read() -> None:
    """Recorded: what 0.64.0 actually answers a request with no username."""
    replay = Replay({"getPlaylists": fixture("error_missing_parameter.json")})

    with pytest.raises(NavidromeError, match=r"missing parameter: 'u' \(code 10\)"):
        Subsonic(CREDENTIALS, replay).playlists()


def test_another_accounts_playlist_cannot_be_changed() -> None:
    server = FakeNavidrome()
    playlist_id = server.add_playlist("theirs", [SMOKESTACK], owner="friend", public=True)

    with pytest.raises(NavidromeError, match="Only the owner"):
        Subsonic(CREDENTIALS, server).replace_songs(playlist_id, [])

    assert server.entries(playlist_id) == [SMOKESTACK]


def test_an_unreachable_server_is_a_navidrome_error() -> None:
    replay = Replay({"getPlaylists": SpotifyError("could not reach the server")})

    with pytest.raises(NavidromeError, match="could not reach"):
        Subsonic(CREDENTIALS, replay).playlists()


# --- Scans (#76) -----------------------------------------------------------------


def envelope(body: JsonObject) -> JsonObject:
    return {"subsonic-response": {"status": "ok", "version": "1.16.1", **body}}


@pytest.mark.parametrize("scanning", [True, False])
def test_the_scan_status_says_whether_a_scan_is_running_and_its_count(scanning: bool) -> None:
    reply = envelope({"scanStatus": {"scanning": scanning, "count": 1203, "folderCount": 4}})
    replay = Replay({"getScanStatus": reply})

    assert Subsonic(CREDENTIALS, replay).scan_status() == ScanStatus(scanning, 1203)


def test_the_scan_status_carries_the_last_scan_where_the_server_gives_one() -> None:
    reply = envelope(
        {"scanStatus": {"scanning": False, "count": 1204, "lastScan": "2026-11-29T03:44:39Z"}}
    )
    replay = Replay({"getScanStatus": reply})

    assert Subsonic(CREDENTIALS, replay).scan_status() == ScanStatus(
        False, 1204, "2026-11-29T03:44:39Z"
    )


def test_a_scan_status_without_a_last_scan_reads_as_none() -> None:
    replay = Replay({"getScanStatus": envelope({"scanStatus": {"scanning": False}})})

    assert Subsonic(CREDENTIALS, replay).scan_status() == ScanStatus(False, None, None)


def test_a_scan_status_that_does_not_say_whether_it_is_scanning_is_refused() -> None:
    replay = Replay({"getScanStatus": envelope({"scanStatus": {"count": 1203}})})

    with pytest.raises(NavidromeError, match="whether a scan is running"):
        Subsonic(CREDENTIALS, replay).scan_status()


def scanning_server() -> tuple[FakeNavidrome, Scans]:
    """A server whose scans run until the test ends them, and the scans asked of it."""
    server = FakeNavidrome(holds_scans=True)
    return server, Scans(Subsonic(CREDENTIALS, server))


def test_wants_during_a_scan_are_one_scan_once_it_ends() -> None:
    server, scans = scanning_server()
    server.scanning = True

    assert [scans.want(), scans.want(), scans.want()] == [False, False, False]
    assert scans.settle() is False
    assert server.scans_started == 0

    server.scanning = False
    assert scans.settle() is True
    assert scans.settle() is False
    assert server.scans_started == 1
    assert not scans.wanted


def test_a_want_with_no_scan_running_is_asked_for_at_once() -> None:
    server, scans = scanning_server()

    assert scans.want() is True
    assert server.calls == ["getScanStatus", "startScan"]


class Unreadable:
    """A server whose scan status cannot be read, counting the scans asked of it."""

    def __init__(self) -> None:
        self.started = 0

    def scan_status(self) -> ScanStatus:
        raise NavidromeError("getScanStatus was refused: not implemented (code 0)")

    def start_scan(self, targets: Sequence[str] = ()) -> None:
        del targets
        self.started += 1


def test_a_status_that_cannot_be_read_still_asks_for_the_scan() -> None:
    server = Unreadable()

    assert Scans(server).want() is True
    assert server.started == 1


def test_a_refused_scan_stays_owed_and_is_asked_for_again() -> None:
    server, scans = scanning_server()

    def restarting() -> None:
        raise NavidromeError("Navidrome is restarting")

    server.before["startScan"] = restarting

    assert scans.want() is False
    assert scans.wanted
    assert scans.settle() is True
    assert server.scans_started == 1


def test_a_flush_waits_for_the_running_scan_and_then_asks() -> None:
    server, _ = scanning_server()
    clock = FakeClock()
    scans = Scans(Subsonic(CREDENTIALS, server), clock=clock, sleep=clock.sleep)
    server.scanning = True
    looks = 0

    def look() -> None:
        nonlocal looks
        looks += 1
        # The scan ends on the third look: the want, then two during the flush.
        server.scanning = looks < 3
        server.before["getScanStatus"] = look

    server.before["getScanStatus"] = look
    scans.want()

    assert scans.flush(600) is True
    assert server.scans_started == 1
    assert 0 < clock() < 600


def test_a_flush_past_its_patience_asks_anyway() -> None:
    server, _ = scanning_server()
    clock = FakeClock()
    scans = Scans(Subsonic(CREDENTIALS, server), clock=clock, sleep=clock.sleep)
    server.scanning = True
    scans.want()

    assert scans.flush(60) is True
    assert clock() >= 60
    assert server.calls[-1] == "startScan"
    assert not scans.wanted


def test_a_flush_with_nothing_owed_asks_nothing() -> None:
    server, scans = scanning_server()

    assert scans.flush(600) is False
    assert server.calls == []


def test_native_paths_are_fetched_once_after_a_login() -> None:
    server = FakeNavidrome()
    native = NativePaths(CREDENTIALS, server)

    first = native()
    native()

    assert first[BOSSA] == "potsu/Singles/bossa uh [DW1C5CAA97850EB2].opus"
    assert server.calls == ["auth/login", "api/song 0-500"]


def test_native_paths_page_until_a_short_page(monkeypatch: pytest.MonkeyPatch) -> None:
    from deadwax.sync import subsonic

    monkeypatch.setattr(subsonic, "NATIVE_PAGE_SIZE", 5)
    server = FakeNavidrome()

    paths = NativePaths(CREDENTIALS, server)()

    assert len(paths) == len(server.songs)
    assert server.calls == ["auth/login", "api/song 0-5", "api/song 5-10"]


def test_credentials_are_read_from_the_env_file(tmp_path: Path) -> None:
    env = tmp_path / ".env"
    env.write_text(f"NAVIDROME_URL={URL}/\nNAVIDROME_USER={OWNER}\nNAVIDROME_PASSWORD=pw\n")
    env.chmod(0o600)

    credentials = load_credentials(env, environment={})

    assert credentials == Credentials(URL, OWNER, "pw")


def test_missing_credentials_are_named() -> None:
    with pytest.raises(NavidromeError, match="NAVIDROME_USER, NAVIDROME_PASSWORD are unset"):
        load_credentials(Path("/nonexistent/.env"), environment={"NAVIDROME_URL": URL})


def test_targets_wanted_during_a_scan_are_one_scan_of_just_those_folders() -> None:
    server, scans = scanning_server()
    server.scanning = True

    for target in ("2:A/One [1]", "2:A/One [1]", "2:B/Two [2]"):
        scans.want(target)
    server.scanning = False

    assert scans.settle() is True
    assert server.scan_targets == [["2:A/One [1]", "2:B/Two [2]"]]
    assert not scans.wanted


def test_a_whole_library_want_covers_the_targets_owed_beside_it() -> None:
    server, scans = scanning_server()
    server.scanning = True
    scans.want("2:A/One [1]")
    scans.want()
    server.scanning = False

    assert scans.settle() is True
    assert server.scan_targets == [[]]


def test_a_refused_scan_is_said_once_with_its_code_and_stays_owed(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """#111: asked again at every look, the same refusal is one error, not one per look."""
    server, scans = scanning_server()
    server.accounts[OWNER].admin = False

    for _ in range(3):
        assert scans.want("2:A/One [1]") is False

    errors = [r.getMessage() for r in caplog.records if r.levelname == "ERROR"]
    assert errors == [
        f"Navidrome refused {OWNER}'s scan of 2:A/One [1]: User is not authorized for the given "
        f"operation (code 50). Navidrome lets only an admin account ask for a scan: make {OWNER} "
        "an admin, or set NAVIDROME_USER to one. The scan stays owed and is asked for again at "
        "each look."
    ]
    assert scans.wanted
    server.accounts[OWNER].admin = True
    assert scans.settle() is True
    assert server.scan_targets == [["2:A/One [1]"]]


def test_a_refusal_carries_the_account_and_the_servers_code() -> None:
    server = FakeNavidrome()

    with pytest.raises(Refused) as refused:
        Subsonic(CREDENTIALS, server).start_scan(["2"])

    assert (refused.value.user, refused.value.code) == (OWNER, 0)
    assert str(refused.value) == (
        'startScan was refused: Invalid target parameter: invalid target format: "2" '
        "(expected libraryID:folderPath) (code 0)"
    )


def test_libraries_are_found_by_name() -> None:
    server = FakeNavidrome()

    assert Subsonic(CREDENTIALS, server).music_folders() == {
        "Music Library": "1",
        "Audiobooks": "2",
    }
