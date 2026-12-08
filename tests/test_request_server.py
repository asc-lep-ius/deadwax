"""Every refusal ``request --serve`` can answer with, and how it starts.

The acceptance tests walk the shortcut's happy path and the identity gate.
These are the rest: a route or method that does not exist, an add that names
no recording or no playlist, MusicBrainz failing, a checkout the add may not
commit in, and the command: refusing to start without what it needs, and
asking Deezer and MusicBrainz once each, never again.
"""

from __future__ import annotations

import base64
import dataclasses
import io
import json
import logging
import stat
import urllib.error
import urllib.request
from email.message import Message
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import quote

import pytest
from conftest import (
    SMOKESTACK_MBID,
    TEARDROP_1998_MBID,
    TEST_CONTACT,
    UPLOADS_PLAYLIST_ID,
    YTDLP_FIXTURES,
    git,
    service_unavailable,
    tool_output,
)
from fake_navidrome import TOMORROW_KEY
from request_phone import (
    BEARER,
    FRIEND_LOGIN,
    OWNER_LOGIN,
    TOKEN,
    TOKEN_LINE,
    Answer,
    RecordedVideos,
)
from test_request_acceptance import ADD_TEARDROP
from test_sync_acceptance import row

from deadwax import container, home
from deadwax.acquire import ytdlp
from deadwax.cli import main
from deadwax.command import EXIT_FAILURE, EXIT_OK
from deadwax.request import deezer
from deadwax.request import server as server_module
from deadwax.request.search import MUSICBRAINZ_BUSY_RETRIES
from deadwax.request.server import LOGIN_HEADER, MAX_BODY_BYTES, App, Asked, Server
from deadwax.snapshot import manifest
from deadwax.sync import imports

if TYPE_CHECKING:
    from recorded_search import RecordedDeezer
    from request_phone import Phone

JSON = {"Content-Type": "application/json"}


@pytest.mark.parametrize("target", ["/search?q=teardrop", "/playlists", "/import"])
def test_every_route_is_the_owners_alone(phone: Phone, target: str) -> None:
    """Funnel sends no identity at all, so through it every request is refused."""
    assert phone.get(target, login=None).status == 403
    assert phone.api.sent == []


def test_an_unknown_route_is_not_found(phone: Phone) -> None:
    answer = phone.get("/nowhere")

    assert answer.status == 404
    assert "GET /search" in answer.body["error"]


@pytest.mark.parametrize(
    ("method", "target"),
    [("POST", "/search"), ("GET", "/add"), ("POST", "/playlists"), ("GET", "/import")],
)
def test_a_route_asked_with_the_wrong_method_says_which_it_takes(
    phone: Phone, method: str, target: str
) -> None:
    assert phone.call(method, target).status == 405


@pytest.mark.parametrize("typed", ["", "   ", "- / -", "x" * 201])
def test_a_search_for_nothing_searchable_is_refused_before_musicbrainz(
    phone: Phone, typed: str
) -> None:
    answer = phone.get(f"/search?q={typed}".replace(" ", "+"))

    assert answer.status == 400
    assert phone.api.sent == []


def test_musicbrainz_busy_is_a_bad_gateway_saying_what_to_do_on_the_phone(phone: Phone) -> None:
    phone.api.fail_after(0, service_unavailable())

    answer = phone.get("/search?q=teardrop")

    assert answer.status == 502
    assert "MusicBrainz is busy" in answer.body["error"]
    assert "try again in a minute" in answer.body["error"]
    # resolve's advice is for somebody at a terminal, not on a phone.
    assert "deadwax resolve" not in answer.body["error"]


def test_a_search_sending_another_query_than_was_recorded_is_refused(phone: Phone) -> None:
    """The double answers only the query its recording was made for."""
    assert phone.get("/search?q=teardrop").status == 502


@pytest.mark.parametrize(
    "body",
    [
        b"not json",
        b"[]",
        b'{"playlist": "chill"}',
        b'{"mbid": "teardrop", "playlist": "chill"}',
        b'{"mbid": "' + TEARDROP_1998_MBID.encode() + b'"}',
        b'{"mbid": "' + TEARDROP_1998_MBID.encode() + b'", "playlist": 7}',
    ],
)
def test_an_add_that_does_not_name_a_recording_and_a_playlist_is_refused(
    phone: Phone, body: bytes
) -> None:
    commits = phone.commits()

    assert phone.call("POST", "/add", body=body, headers=JSON).status == 400
    assert phone.commits() == commits
    assert phone.api.sent == []


@pytest.mark.parametrize(
    "body",
    [
        b"not json",
        b"[]",
        b"{}",
        b'{"youtube_playlist": 7}',
        b'{"youtube_playlist": "short"}',
        b'{"youtube_playlist": "PL../../etc/passwd"}',
        b'{"youtube_playlist": "https://www.youtube.com/playlist?list=PLZZZZZZZZZZZZZZZZ"}',
    ],
)
def test_an_import_that_does_not_name_a_playlist_id_is_refused_unread(
    phone: Phone, body: bytes
) -> None:
    """Only an id that matched the pattern reaches the URL the read builds."""
    commits = phone.commits()

    assert phone.call("POST", "/import", body=body, headers=JSON).status == 400
    assert phone.commits() == commits
    assert phone.youtube.calls == []


def test_an_import_not_sent_as_json_is_refused(phone: Phone) -> None:
    body = b'{"youtube_playlist": "PLZZZZZZZZZZZZZZZZ"}'

    answer = phone.call("POST", "/import", body=body, headers={"Content-Type": "text/plain"})

    assert answer.status == 415
    assert phone.youtube.calls == []


def test_an_add_too_large_to_be_one_is_refused_unread(phone: Phone) -> None:
    oversized = b" " * (MAX_BODY_BYTES + 1)

    assert phone.call("POST", "/add", body=oversized, headers=JSON).status == 413


def test_nobody_but_the_owner_learns_anything_about_the_body(phone: Phone) -> None:
    """The gate is read before the body is, so a stranger's oversize add is just refused."""
    oversized = b" " * (MAX_BODY_BYTES + 1)

    assert phone.call("POST", "/add", login=None, body=oversized, headers=JSON).status == 403


def test_a_body_with_no_length_is_refused_as_such(phone: Phone) -> None:
    connection = phone.connect()
    connection.putrequest("POST", "/add")
    connection.putheader(LOGIN_HEADER, OWNER_LOGIN)
    connection.putheader("Authorization", BEARER)
    connection.putheader("Content-Type", "application/json")
    connection.putheader("Transfer-Encoding", "chunked")
    connection.endheaders()
    connection.send(b"0\r\n\r\n")
    status = connection.getresponse().status
    connection.close()

    assert status == 411


@pytest.mark.parametrize("length", ["-1", "many"])
def test_a_length_that_is_not_one_is_a_bad_request(phone: Phone, length: str) -> None:
    connection = phone.connect()
    connection.putrequest("POST", "/add")
    connection.putheader(LOGIN_HEADER, OWNER_LOGIN)
    connection.putheader("Authorization", BEARER)
    connection.putheader("Content-Length", length)
    connection.endheaders()
    status = connection.getresponse().status
    connection.close()

    assert status == 400


@pytest.mark.parametrize("playlist", ["jazz", "../chill", "archive/old-stuff", "chill.json"])
def test_an_add_to_a_playlist_there_is_no_manifest_for_is_not_found(
    phone: Phone, playlist: str
) -> None:
    archived = phone.manifests / "archive" / "old-stuff.json"
    archived.parent.mkdir()
    manifest.write(archived, manifest.read(phone.manifests / "chill.json"))
    commits = phone.commits()

    answer = phone.post("/add", {"mbid": TEARDROP_1998_MBID, "playlist": playlist})

    assert answer.status == 404
    assert phone.commits() == commits
    assert phone.api.sent == []


def test_a_recording_musicbrainz_does_not_have_is_not_found(phone: Phone) -> None:
    commits = phone.commits()

    answer = phone.post("/add", {"mbid": SMOKESTACK_MBID, "playlist": "chill"})

    assert answer.status == 404
    assert SMOKESTACK_MBID in answer.body["error"]
    assert phone.commits() == commits


def test_the_playlists_are_every_manifest_by_name_and_never_the_archive(phone: Phone) -> None:
    phone.commit_manifest("a-jazz", row(TOMORROW_KEY))
    archived = phone.manifests / "archive" / "old-stuff.json"
    archived.parent.mkdir()
    manifest.write(archived, manifest.read(phone.manifests / "chill.json"))
    (phone.manifests / "broken.json").write_text("{")

    listed = phone.get("/playlists").body["playlists"]

    assert listed == [{"slug": "a-jazz", "name": "a-jazz"}, {"slug": "chill", "name": "chill"}]


def test_a_home_with_no_playlist_names_both_ways_to_get_one(phone: Phone) -> None:
    (phone.manifests / "chill.json").unlink()

    answer = phone.get("/playlists?q=")

    assert answer.status == 200
    assert answer.body["playlists"] == []
    message = answer.body["message"]
    assert "Tempus" in message
    assert "sync --watch" in message
    assert "adopts" in message
    assert "YouTube playlist link" in message


def test_a_typed_name_matching_nothing_still_says_so(phone: Phone) -> None:
    answer = phone.get("/playlists?q=zz")

    assert answer.body == {"playlists": [], "message": "No playlist's name matches 'zz'."}


def test_an_add_on_a_feature_branch_is_refused_and_writes_nothing(phone: Phone) -> None:
    """The deployment checkout is on the default branch; a development one is not."""
    git(phone.root, "switch", "--quiet", "--create", "31-something")
    before = (phone.manifests / "chill.json").read_bytes()

    answer = phone.post("/add", ADD_TEARDROP)

    assert answer.status == 503
    assert "not the default branch" in answer.body["error"]
    assert (phone.manifests / "chill.json").read_bytes() == before
    assert phone.commits()[0] == "add chill"


def test_an_add_to_a_manifest_with_uncommitted_changes_is_refused(phone: Phone) -> None:
    """Committing it would publish somebody's unfinished hand edit as the request."""
    path = phone.manifests / "chill.json"
    path.write_text(path.read_text().replace('"chill"', '"chill, being edited"'))
    edited = path.read_bytes()

    answer = phone.post("/add", ADD_TEARDROP)

    assert answer.status == 503
    assert "uncommitted changes" in answer.body["error"]
    assert path.read_bytes() == edited


def test_a_login_header_sent_twice_with_two_logins_is_nobodys(phone: Phone) -> None:
    connection = phone.connect()
    connection.putrequest("GET", "/playlists")
    connection.putheader(LOGIN_HEADER, OWNER_LOGIN)
    connection.putheader(LOGIN_HEADER, FRIEND_LOGIN)
    connection.endheaders()
    response = connection.getresponse()
    status, body = response.status, json.loads(response.read())
    connection.close()

    assert status == 403
    assert "2 different" in body["error"]


# --- The command ------------------------------------------------------------------


def request_command(root: Path, env_file: Path, *arguments: str) -> int:
    return main(
        [
            "request",
            "--serve",
            "--manifest-dir",
            str(root / "manifests"),
            "--env-file",
            str(env_file),
            *arguments,
        ]
    )


@pytest.fixture
def owner_env(tmp_path: Path) -> Path:
    path = tmp_path / "request.env"
    path.write_text(
        f"REQUEST_OWNER_LOGIN={OWNER_LOGIN}\nMUSICBRAINZ_CONTACT={TEST_CONTACT}\n" + TOKEN_LINE
    )
    path.chmod(0o600)
    return path


@pytest.mark.parametrize("in_container", [False, True])
def test_the_command_serves_on_loopback_until_stopped(
    checkout: Path,
    owner_env: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    in_container: bool,
) -> None:
    served: list[Server] = []
    monkeypatch.setattr(container, "detected", lambda: in_container)

    class Stopped(Server):
        def __init__(self, app: App, port: int) -> None:
            super().__init__(app, 0)
            served.append(self)

        def serve_forever(self, poll_interval: float = 0.5) -> None:
            raise KeyboardInterrupt

    monkeypatch.setattr(server_module, "Server", Stopped)
    caplog.set_level(logging.INFO)

    assert request_command(checkout, owner_env) == EXIT_OK

    assert served[0].server_address[0] == "127.0.0.1"
    port = served[0].server_address[1]
    assert f"on http://127.0.0.1:{port}" in caplog.text
    assert "never with Funnel" in caplog.text
    # In the compose stack the sidecar's docker/serve.json forwards to it (#288):
    # a serve made by hand there would be a second, conflicting config.
    assert ("tailscale serve" in caplog.text) is not in_container
    assert ("docker/serve.json" in caplog.text) is in_container


SPOTDL_DENO = "/home/owner/.config/spotdl/deno"
PASTED_VIDEO = "MusicVideo1"


@pytest.mark.parametrize(
    ("found", "said", "flag"),
    [
        (SPOTDL_DENO, f"a pasted video is read with deno at {SPOTDL_DENO}", f"deno:{SPOTDL_DENO}"),
        (None, "a pasted video is read with no deno, so yt-dlp asks through", None),
    ],
)
def test_the_command_hands_its_reads_the_deno_acquire_finds(
    checkout: Path,
    owner_env: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    found: str | None,
    said: str,
    flag: str | None,
) -> None:
    """request --serve asks acquire's lookup once, says so, and its reads use it (#274)."""
    served: list[Server] = []

    class Stopped(Server):
        def __init__(self, app: App, port: int) -> None:
            super().__init__(app, 0)
            served.append(self)

        def serve_forever(self, poll_interval: float = 0.5) -> None:
            raise KeyboardInterrupt

    videos = RecordedVideos()
    videos.answer(PASTED_VIDEO, stdout=tool_output(YTDLP_FIXTURES, "video_music_video.jsonl"))
    monkeypatch.setattr(ytdlp, "find_js_runtime", lambda: found)
    monkeypatch.setattr(server_module, "Subprocess", lambda: videos)
    monkeypatch.setattr(server_module, "Server", Stopped)
    caplog.set_level(logging.INFO)

    assert request_command(checkout, owner_env) == EXIT_OK
    assert said in caplog.text

    pasted = quote(f"https://youtu.be/{PASTED_VIDEO}", safe="")
    reply = served[0].app.handle(
        Asked("GET", f"/search?q={pasted}", logins=(OWNER_LOGIN,), authorizations=(BEARER,))
    )

    assert reply.status == 200
    (argv,) = videos.calls
    assert argv[-1] == f"https://www.youtube.com/watch?v={PASTED_VIDEO}"
    if flag is None:
        assert "--js-runtimes" not in argv
    else:
        assert argv[-3:-1] == ("--js-runtimes", flag)


@pytest.mark.parametrize("value", ["0", "-5", "many", "1.5"])
def test_the_command_will_not_start_with_a_playlist_limit_that_is_not_one(
    checkout: Path, owner_env: Path, caplog: pytest.LogCaptureFixture, value: str
) -> None:
    owner_env.write_text(owner_env.read_text() + f"REQUEST_PLAYLIST_MAX={value}\n")

    assert request_command(checkout, owner_env) == EXIT_FAILURE

    assert f"REQUEST_PLAYLIST_MAX={value} is not a number of videos" in caplog.text


def test_there_is_no_way_to_bind_anywhere_but_loopback(checkout: Path, owner_env: Path) -> None:
    with pytest.raises(SystemExit) as exited:
        request_command(checkout, owner_env, "--host", "0.0.0.0")

    assert exited.value.code == 2


def test_the_command_needs_serve(checkout: Path) -> None:
    with pytest.raises(SystemExit) as exited:
        main(["request"])

    assert exited.value.code == 2


def test_the_command_will_not_start_without_an_owner(
    checkout: Path, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    env_file = tmp_path / "no-owner.env"
    env_file.write_text(f"MUSICBRAINZ_CONTACT={TEST_CONTACT}\n" + TOKEN_LINE)
    env_file.chmod(0o600)

    assert request_command(checkout, env_file) == EXIT_FAILURE

    assert "neither REQUEST_OWNER_LOGIN nor REQUEST_OWNER_CAPABILITY is set" in caplog.text


def test_the_command_will_not_start_without_a_musicbrainz_contact(
    checkout: Path,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("MUSICBRAINZ_CONTACT", raising=False)
    env_file = tmp_path / "no-contact.env"
    env_file.write_text(f"REQUEST_OWNER_LOGIN={OWNER_LOGIN}\n" + TOKEN_LINE)
    env_file.chmod(0o600)

    assert request_command(checkout, env_file) == EXIT_FAILURE

    assert "MUSICBRAINZ_CONTACT is unset" in caplog.text


def test_the_command_will_not_start_on_a_feature_branch(
    checkout: Path, owner_env: Path, caplog: pytest.LogCaptureFixture
) -> None:
    git(checkout, "switch", "--quiet", "--create", "31-something")

    assert request_command(checkout, owner_env) == EXIT_FAILURE

    assert "not the default branch" in caplog.text


class _BusyEverywhere:
    """An opener for which every service answers 503, noting what was opened and how patiently."""

    def __init__(self) -> None:
        self.opened: list[tuple[str, float | None]] = []

    def open(
        self, fullurl: urllib.request.Request, data: None = None, timeout: float | None = None
    ) -> object:
        self.opened.append((fullurl.full_url, timeout))
        raise urllib.error.HTTPError(fullurl.full_url, 503, "busy", Message(), io.BytesIO(b""))


@pytest.mark.parametrize("deezer_on", [True, False], ids=["deezer on", "deezer off"])
def test_the_served_search_waits_out_only_musicbrainz_short_sheds(
    checkout: Path,
    owner_env: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    deezer_on: bool,
) -> None:
    """Both busy: Deezer is asked once where it is switched on, never where it is off;
    MusicBrainz once and its retries; then the phone is told.

    MusicBrainz's 503 here names no wait, so each retry waits one interval, on
    the real clock: two seconds of this test are the retries it proves.
    """
    served: list[Server] = []

    class Stopped(Server):
        def __init__(self, app: App, port: int) -> None:
            super().__init__(app, 0)
            served.append(self)

        def serve_forever(self, poll_interval: float = 0.5) -> None:
            raise KeyboardInterrupt

    opener = _BusyEverywhere()

    def build_opener(*handlers: urllib.request.BaseHandler) -> _BusyEverywhere:
        return opener

    monkeypatch.setattr(server_module, "Server", Stopped)
    monkeypatch.setattr(urllib.request, "build_opener", build_opener)
    caplog.set_level(logging.INFO)
    if deezer_on:
        (checkout / "deadwax.toml").write_text("[features]\ndeezer = true\n")
    assert request_command(checkout, owner_env) == EXIT_OK
    asked = Asked(
        "GET", "/search?q=losing+my+relegion", logins=(OWNER_LOGIN,), authorizations=(BEARER,)
    )

    reply = served[0].app.handle(asked)
    again = served[0].app.handle(asked)

    assert reply.status == 502
    assert "MusicBrainz is busy" in str(reply.body["error"])
    hosts = [(url.split("/")[2], timeout) for url, timeout in opener.opened]
    musicbrainz = ["musicbrainz.org"] * (1 + MUSICBRAINZ_BUSY_RETRIES)
    if deezer_on:
        assert hosts[0] == ("api.deezer.com", deezer.TIMEOUT_SECONDS)
        assert [host for host, _ in hosts] == ["api.deezer.com", *musicbrainz]
        assert "search asks Deezer for ISRCs first" in caplog.text
    else:
        assert [host for host, _ in hosts] == musicbrainz
        assert "search asks MusicBrainz alone" in caplog.text
        assert "after 0 Deezer and 1 MusicBrainz request(s)" in caplog.text
    assert again.status == 503
    assert len(opener.opened) == len(hosts)


# --- #78: what the playlist prompt refuses, and declining an import -----------------

SHORTCUT = Path(__file__).parent.parent / "shortcuts" / "deadwax-request.js"


def _written(phone: Phone) -> tuple[list[str], list[str], list[str]]:
    """Every manifest, every commit and every import noted for the sync."""
    noted = imports.directory_in(phone.root.parent / "cache" / "sync")
    return (
        sorted(path.name for path in phone.manifests.glob("*.json")),
        phone.commits(),
        sorted(imports.noted(noted)),
    )


@pytest.mark.parametrize(
    ("link", "why"),
    [
        (
            "https://www.youtube.com/watch?v=MusicVideo1&list=RDMusicVideo1&start_radio=1",
            "it is not a playlist that can be imported",
        ),
        ("https://www.youtube.com/playlist?list=WL", "it is not a playlist that can be imported"),
        ("https://www.youtube.com/playlist?list=LL", "it is not a playlist that can be imported"),
        (
            "https://open.spotify.com/playlist/37i9dQZF1DXcBWIGoYBM5M",
            "Spotify playlists are imported on the server from an Exportify export",
        ),
        (
            f"https://www.youtube.com/watch?v=MusicVideo1&list={UPLOADS_PLAYLIST_ID}",
            "paste it at the song prompt",
        ),
    ],
)
def test_the_playlist_prompt_refuses_a_link_it_cannot_import(
    phone: Phone, deezer_api: RecordedDeezer, link: str, why: str
) -> None:
    before = _written(phone)

    answer = phone.get(f"/playlists?q={quote(link, safe='')}")

    assert answer.status == 400
    assert why in answer.body["error"]
    assert "Nothing was imported" in answer.body["error"]
    assert "playlists" not in answer.body
    assert phone.youtube.calls == []
    assert deezer_api.sent == []
    assert phone.api.sent == []
    assert _written(phone) == before


def test_an_offer_declined_writes_nothing(phone: Phone) -> None:
    """Scenario 1: the offer is a read; only the confirmed /import writes anything."""
    phone.youtube.answer(
        UPLOADS_PLAYLIST_ID, stdout=tool_output(YTDLP_FIXTURES, "playlist_public.jsonl")
    )
    before = _written(phone)
    link = f"https://www.youtube.com/playlist?list={UPLOADS_PLAYLIST_ID}"

    offer = phone.get(f"/playlists?q={quote(link, safe='')}")

    assert offer.status == 200
    assert offer.body["import"]["youtube_playlist"] == UPLOADS_PLAYLIST_ID
    assert _written(phone) == before
    assert phone.git("status", "--porcelain") == ""


def test_the_shortcut_ends_when_the_import_is_declined() -> None:
    """Scenario 1's other half: No at the confirm aborts before /import is posted."""
    script = SHORTCUT.read_text(encoding="utf-8")
    body = script[script.index("function importPlaylist(") :]

    declined = body.index("if (!confirm(listed.message)) abort();")
    assert declined < body.index('call("/import"')


# --- #128: the install's token, beside the identity -----------------------------------

WRONG_TOKEN = "d3JvbmctdG9rZW4tZnJvbS1zb21lYm9keS1lbHNlLWVudGlyZWx5"
ROUTE_CALLS = [
    ("GET", "/search?q=teardrop+massive+attack", b""),
    ("GET", "/playlists?q=", b""),
    ("POST", "/add", json.dumps(ADD_TEARDROP).encode()),
    ("POST", "/import", b'{"youtube_playlist": "' + UPLOADS_PLAYLIST_ID.encode() + b'"}'),
]


def _undated(answer: Answer) -> Answer:
    return dataclasses.replace(
        answer, headers={name: value for name, value in answer.headers.items() if name != "Date"}
    )


@pytest.mark.parametrize(("method", "target", "body"), ROUTE_CALLS)
@pytest.mark.parametrize("token", [TOKEN, WRONG_TOKEN, None], ids=["right", "wrong", "missing"])
@pytest.mark.parametrize("login", [OWNER_LOGIN, FRIEND_LOGIN, None], ids=["owner", "other", "none"])
def test_every_route_wants_the_owner_and_the_token(
    phone: Phone, method: str, target: str, body: bytes, token: str | None, login: str | None
) -> None:
    """Neither check stands in for the other; the identity is refused first, as before."""
    commits = phone.commits()
    tracks = phone.tracks()

    answer = phone.call(method, target, login=login, token=token, body=body, headers=JSON)

    if login != OWNER_LOGIN:
        unknown = phone.call(method, target, login=login, token=None, body=body, headers=JSON)
        # Date is the second each was sent in, which two calls can straddle.
        assert _undated(answer) == _undated(unknown)
        assert answer.status == 403
    elif token != TOKEN:
        assert answer.status == 401
        assert answer.body == {"error": server_module.WRONG_TOKEN}
    else:
        assert answer.status not in (401, 403)
        return
    assert phone.commits() == commits
    assert phone.tracks() == tracks
    assert phone.api.sent == []
    assert phone.youtube.calls == []


def test_the_owners_phone_with_the_token_is_served(phone: Phone) -> None:
    """Scenario: the owner's phone with the token is served."""
    answer = phone.get("/search?q=teardrop+massive+attack", token=TOKEN)

    assert answer.status == 200
    assert answer.body["matches"]


def test_the_owners_identity_without_the_token_adds_nothing(phone: Phone) -> None:
    """Scenario: the owner's identity without the token is refused."""
    commits = phone.commits()
    before = (phone.manifests / "chill.json").read_bytes()

    answer = phone.post("/add", ADD_TEARDROP, token=None)

    assert answer.status == 401
    assert str(answer.body["error"]).startswith("missing or wrong token")
    assert "deadwax request --pair" in str(answer.body["error"])
    assert (phone.manifests / "chill.json").read_bytes() == before
    assert phone.commits() == commits
    assert phone.git("status", "--porcelain") == ""


def test_the_token_without_the_owners_identity_is_refused_as_before(phone: Phone) -> None:
    """Scenario: the token without the owner's identity is refused."""
    with_token = phone.get("/playlists?q=b", login=FRIEND_LOGIN, token=TOKEN)

    assert with_token == phone.get("/playlists?q=b", login=FRIEND_LOGIN, token=None)
    assert with_token.status == 403
    assert with_token.body == {"error": f"{FRIEND_LOGIN} may not add songs here"}


@pytest.mark.parametrize(
    "authorization",
    [f"Basic {TOKEN}", TOKEN, f"Bearer {TOKEN}x", f"Bearer {TOKEN[:-1]}", "Bearer", ""],
)
def test_only_the_token_as_a_bearer_credential_is_the_token(
    phone: Phone, authorization: str
) -> None:
    answer = phone.call("GET", "/playlists", token=None, headers={"Authorization": authorization})

    assert answer.status == 401


def test_the_token_sent_twice_is_not_the_token(phone: Phone) -> None:
    connection = phone.connect()
    connection.putrequest("GET", "/playlists")
    connection.putheader(LOGIN_HEADER, OWNER_LOGIN)
    connection.putheader("Authorization", BEARER)
    connection.putheader("Authorization", BEARER)
    connection.endheaders()
    status = connection.getresponse().status
    connection.close()

    assert status == 401


def test_the_log_names_the_check_that_refused_and_never_the_token(
    phone: Phone, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)

    phone.get("/playlists", token=WRONG_TOKEN)
    phone.get("/playlists", login=FRIEND_LOGIN)
    phone.get_with("/playlists", {"Origin": "https://evil.example"})
    phone.get("/playlists")

    assert "401 for owner@example.com, refused by the token check" in caplog.text
    assert "403 for friend@example.com, refused by the identity check" in caplog.text
    assert "refused by the browser check" in caplog.text
    assert "GET /playlists 200 for owner@example.com\n" in caplog.text + "\n"
    assert TOKEN not in caplog.text
    assert WRONG_TOKEN not in caplog.text


def test_the_log_line_is_written_before_the_answer_is_sent(
    phone: Phone, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    caplog.set_level(logging.INFO)
    logged_when_sent: list[str] = []
    end_headers = server_module.Handler.end_headers

    def snapshot(handler: server_module.Handler) -> None:
        logged_when_sent.append(caplog.text)
        end_headers(handler)

    monkeypatch.setattr(server_module.Handler, "end_headers", snapshot)

    phone.get("/playlists")

    assert "GET /playlists 200 for owner@example.com" in logged_when_sent[0]


@pytest.mark.parametrize(
    "line", ["", "REQUEST_TOKEN=\n", "REQUEST_TOKEN=short\n", "REQUEST_TOKEN=not a token at all!\n"]
)
def test_the_command_will_not_start_without_a_token(
    checkout: Path,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    line: str,
) -> None:
    """Scenario: no token, no server — refused before anything is bound."""
    monkeypatch.delenv("REQUEST_TOKEN", raising=False)
    env_file = tmp_path / "no-token.env"
    env_file.write_text(f"REQUEST_OWNER_LOGIN={OWNER_LOGIN}\nMUSICBRAINZ_CONTACT={TEST_CONTACT}\n")
    env_file.write_text(env_file.read_text() + line)
    env_file.chmod(0o600)
    bound: list[int] = []

    def bind(app: App, port: int) -> None:
        bound.append(port)

    monkeypatch.setattr(server_module, "Server", bind)

    assert request_command(checkout, env_file) == EXIT_FAILURE

    assert bound == []
    assert "deadwax request --new-token" in caplog.text
    value = line.partition("=")[2].strip()
    if value:
        assert value not in caplog.text


def new_token(env_file: Path) -> int:
    return main(["request", "--new-token", "--env-file", str(env_file)])


def test_a_new_token_is_written_in_place_and_said_nowhere(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, capsys: pytest.CaptureFixture[str]
) -> None:
    env_file = tmp_path / "secrets" / ".env"
    env_file.parent.mkdir()
    kept = [
        "# the owner",
        f"REQUEST_OWNER_LOGIN={OWNER_LOGIN}",
        "",
        "# REQUEST_TOKEN=a commented line is left alone",
        f"REQUEST_TOKEN={TOKEN}",
        f"MUSICBRAINZ_CONTACT={TEST_CONTACT}",
    ]
    env_file.write_text("\n".join(kept) + "\n")
    env_file.chmod(0o600)
    caplog.set_level(logging.DEBUG)

    assert new_token(env_file) == EXIT_OK

    lines = env_file.read_text().splitlines()
    token = home.read_env_file(env_file)["REQUEST_TOKEN"]
    assert token != TOKEN
    assert len(base64.urlsafe_b64decode(token + "=")) == 32
    assert lines == [*kept[:4], f"REQUEST_TOKEN={token}", kept[5]]
    assert stat.S_IMODE(env_file.stat().st_mode) == 0o600
    assert list(env_file.parent.iterdir()) == [env_file]
    printed = capsys.readouterr()
    assert token not in caplog.text + printed.out + printed.err
    assert str(env_file) in caplog.text
    assert "restarts" in caplog.text


def test_a_new_token_is_written_through_a_linked_env_file(tmp_path: Path) -> None:
    """A deployment's ``secrets/.env`` linked to the dev checkout's stays one file."""
    target = tmp_path / "dev" / ".env"
    target.parent.mkdir()
    target.write_text(f"REQUEST_OWNER_LOGIN={OWNER_LOGIN}\n")
    target.chmod(0o600)
    link = tmp_path / "deploy" / ".env"
    link.parent.mkdir()
    link.symlink_to(target)

    assert new_token(link) == EXIT_OK

    assert link.is_symlink() and link.resolve() == target
    assert "REQUEST_TOKEN" in home.read_env_file(target)
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    assert list(target.parent.iterdir()) == [target]
    assert list(link.parent.iterdir()) == [link]


def test_a_new_token_is_added_to_an_env_file_without_one(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(f"REQUEST_OWNER_LOGIN={OWNER_LOGIN}")
    env_file.chmod(0o644)

    assert new_token(env_file) == EXIT_OK

    first, second = env_file.read_text().splitlines()
    assert first == f"REQUEST_OWNER_LOGIN={OWNER_LOGIN}"
    assert second.startswith("REQUEST_TOKEN=")
    assert stat.S_IMODE(env_file.stat().st_mode) == 0o600


def test_the_server_starts_with_the_token_new_token_wrote(
    checkout: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(f"REQUEST_OWNER_LOGIN={OWNER_LOGIN}\nMUSICBRAINZ_CONTACT={TEST_CONTACT}\n")
    env_file.chmod(0o600)
    served: list[App] = []

    class Stopped(Server):
        def __init__(self, app: App, port: int) -> None:
            super().__init__(app, 0)
            served.append(app)

        def serve_forever(self, poll_interval: float = 0.5) -> None:
            raise KeyboardInterrupt

    monkeypatch.setattr(server_module, "Server", Stopped)
    assert new_token(env_file) == EXIT_OK

    assert request_command(checkout, env_file) == EXIT_OK
    token = home.read_env_file(env_file)["REQUEST_TOKEN"]
    asked = Asked("GET", "/nowhere", logins=(OWNER_LOGIN,), authorizations=(f"Bearer {token}",))
    assert served[0].handle(asked).status == 404


@pytest.mark.parametrize("arguments", [["--serve", "--new-token"], []])
def test_serve_and_new_token_are_one_or_the_other(arguments: list[str]) -> None:
    with pytest.raises(SystemExit) as exited:
        main(["request", *arguments])

    assert exited.value.code == 2


def test_the_shortcut_sends_the_token_from_its_global_variable() -> None:
    script = SHORTCUT.read_text()

    assert 'getVariable("deadwax_token")' in script
    assert '"Authorization": "Bearer " + token' in script
