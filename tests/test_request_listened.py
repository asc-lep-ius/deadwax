"""The phone's playlists in the order they were listened to, from the sync's record of plays.

Plays are written into the record as the sync would have; the attribution
itself is ``tests/test_sync_sessions.py``'s. The routes are asked directly,
without a socket, of an app the real command built, so ``--state-dir`` and
the record it names are part of what is tested.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import pytest
from conftest import TEST_CONTACT, git
from fake_navidrome import (
    BLUE_IN_GREEN_KEY,
    LAYLA_KEY,
    SMOKESTACK_KEY,
    SO_WHAT_KEY,
    SPOONFUL_KEY,
    TOMORROW_KEY,
)
from request_phone import BEARER, OWNER_LOGIN, TOKEN, TOKEN_LINE
from test_request_server import request_command
from test_sync_acceptance import playlist, row

from deadwax.command import EXIT_OK
from deadwax.request import server as server_module
from deadwax.request.deezer import Deezer
from deadwax.request.server import App, Asked, Server
from deadwax.resolve.musicbrainz import MusicBrainzClient
from deadwax.snapshot import manifest
from deadwax.sync import listening
from deadwax.sync.listening import RECORD, Play, Record, path_in
from deadwax.sync.repository import Repository
from deadwax.sync.sessions import ListenedOrder

if TYPE_CHECKING:
    from pathlib import Path

    from conftest import RecordedMusicBrainz, SyncRun
    from recorded_search import RecordedDeezer

NOW = datetime.now(UTC)

CHILL = (SMOKESTACK_KEY, TOMORROW_KEY, LAYLA_KEY)
CHRISTMAS = (SO_WHAT_KEY, BLUE_IN_GREEN_KEY, SPOONFUL_KEY)


@pytest.fixture
def env_file(tmp_path: Path) -> Path:
    path = tmp_path / "request.env"
    path.write_text(
        f"REQUEST_OWNER_LOGIN={OWNER_LOGIN}\nMUSICBRAINZ_CONTACT={TEST_CONTACT}\n" + TOKEN_LINE
    )
    path.chmod(0o600)
    return path


def commit_together(root: Path, playlists: dict[str, tuple[str, ...]]) -> None:
    """One commit for them all, as a snapshot makes: an edit to none of them."""
    for slug, keys in playlists.items():
        path = manifest.path_for(root / "manifests", slug)
        manifest.write(path, playlist(*map(row, keys), name=slug))
        git(root, "add", str(path))
    git(root, "commit", "--quiet", "--message", "snapshot")


def session(keys: tuple[str, ...], ended: datetime) -> list[Play]:
    """One play of each song, four minutes apart, the last at ``ended``."""
    last = int(ended.timestamp())
    return [Play(last - 240 * (len(keys) - 1 - index), key) for index, key in enumerate(keys)]


def built_by_command(
    root: Path, env_file: Path, state_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> App:
    """The app ``request --serve --state-dir`` builds, without serving it."""
    built: list[App] = []

    class Stopped(Server):
        def __init__(self, app: App, port: int) -> None:
            super().__init__(app, 0)
            built.append(app)

        def serve_forever(self, poll_interval: float = 0.5) -> None:
            raise KeyboardInterrupt

    monkeypatch.setattr(server_module, "Server", Stopped)
    assert request_command(root, env_file, "--state-dir", str(state_dir)) == EXIT_OK
    return built[0]


def blank_list(app: App) -> list[str]:
    reply = app.handle(
        Asked("GET", "/playlists?q=", logins=(OWNER_LOGIN,), authorizations=(BEARER,))
    )
    assert reply.status == 200, reply.body
    return [entry["name"] for entry in reply.body["playlists"]]  # type: ignore[union-attr]


# --- Manual verification, automated: an evening in one playlist leads the list -------------


def test_the_playlist_listened_to_last_leads_the_blank_list(
    checkout: Path, env_file: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    commit_together(checkout, {"chill": CHILL, "christmas": CHRISTMAS, "doom": (SPOONFUL_KEY,)})
    state_dir = tmp_path / "cache" / "sync"
    plays = [*session(CHILL, NOW - timedelta(days=5)), *session(CHRISTMAS, NOW - timedelta(days=2))]
    listening.write(
        path_in(state_dir), Record(int((NOW - timedelta(days=9)).timestamp()), tuple(plays))
    )
    app = built_by_command(checkout, env_file, state_dir, monkeypatch)

    assert blank_list(app) == ["christmas", "chill", "doom"]


def test_an_edit_this_week_still_comes_before_the_listened_order(
    checkout: Path, env_file: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    commit_together(checkout, {"chill": CHILL, "christmas": CHRISTMAS, "doom": (SPOONFUL_KEY,)})
    path = manifest.path_for(checkout / "manifests", "doom")
    manifest.write(path, playlist(row(SPOONFUL_KEY), row(SO_WHAT_KEY), name="doom"))
    git(checkout, "commit", "--quiet", "--all", "--message", "doom +1")
    state_dir = tmp_path / "cache" / "sync"
    plays = session(CHRISTMAS, NOW - timedelta(hours=3))
    listening.write(path_in(state_dir), Record(int(NOW.timestamp()), tuple(plays)))
    app = built_by_command(checkout, env_file, state_dir, monkeypatch)

    assert blank_list(app) == ["doom", "christmas", "chill"]


# --- A broken record stops neither the sync nor the picker ----------------------------------


def test_a_broken_record_stops_neither_the_sync_nor_the_picker(
    sync_run: SyncRun,
    musicbrainz_api: RecordedMusicBrainz,
    deezer_api: RecordedDeezer,
    caplog: pytest.LogCaptureFixture,
) -> None:
    commit_together(sync_run.root, {"chill": CHILL, "christmas": CHRISTMAS})
    record = path_in(sync_run.state_dir)
    record.parent.mkdir(parents=True)
    record.write_text('{"version": 1, "since": "2026-10-01T00:00:00Z", "plays": [{"key', "utf-8")
    app = App(
        owner=OWNER_LOGIN,
        token=TOKEN,
        client=MusicBrainzClient(TEST_CONTACT, musicbrainz_api),
        deezer=Deezer(deezer_api),
        manifest_dir=sync_run.manifests,
        repository=Repository(sync_run.root),
        listened=ListenedOrder(record, sync_run.manifests),
    )

    assert blank_list(app) == ["chill", "christmas"]
    assert blank_list(app) == ["chill", "christmas"]
    assert sync_run("chill") == EXIT_OK

    warned = [
        message.getMessage()
        for message in caplog.records
        if message.levelno == logging.WARNING and str(RECORD) in message.getMessage()
    ]
    assert len(warned) == 2, warned
    assert "not ordered by listening" in warned[0]
    assert "starting a new record of plays" in warned[1]
    assert listening.read(record).plays == ()
    assert blank_list(app) == ["chill", "christmas"]
