"""resolve beside the sync and the phone: an MBID is filled in, and nothing else changes.

A resolve walk takes a second per uncached ISRC. Meanwhile ``sync --watch`` and
``request`` commit edits from the phone to the same manifest. Writing back the
copy resolve read before the walk would put those rows out again (#39), and
committing it (#158) would carry the removal to the playlist too.
"""

from __future__ import annotations

import threading
import time
from dataclasses import replace
from typing import TYPE_CHECKING

from conftest import LAYLA_ISRC, LAYLA_MBID, SMOKESTACK_ISRC, SMOKESTACK_MBID, git

from deadwax.resolve.cache import Cache
from deadwax.resolve.runner import Summary, repository_for, resolve
from deadwax.snapshot import manifest
from deadwax.snapshot.manifest import Manifest, Track
from deadwax.sync.repository import Repository

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping
    from pathlib import Path

PHONE_ISRC = "GBAAA9800001"


def row(position: int, isrc: str, title: str) -> Track:
    return Track(
        position=position,
        isrc=isrc,
        spotify_id=None,
        title=title,
        artists=("Someone",),
        album=None,
        album_artist=None,
        duration_ms=191000,
        added_at="2026-10-07T12:00:00Z",
    )


class _MusicBrainz:
    """Answers ISRC lookups from a table, running ``meanwhile`` before the first answer."""

    def __init__(self, answers: Mapping[str, str], meanwhile: Callable[[], None]) -> None:
        self._answers = answers
        self._meanwhile: Callable[[], None] | None = meanwhile

    def recording_mbid(self, isrc: str) -> str | None:
        if self._meanwhile is not None:
            meanwhile, self._meanwhile = self._meanwhile, None
            meanwhile()
        return self._answers.get(isrc)


def given(path: Path, *tracks: Track) -> None:
    """A manifest committed in its checkout, as snapshot or request leaves one."""
    manifest.write(path, Manifest(path.stem, None, "listener", None, tracks))
    committed(path, f"given {path.stem}")


def committed(path: Path, subject: str) -> None:
    root = path.parent.parent
    git(root, "add", "--", str(path))
    git(root, "commit", "--quiet", "--message", subject)


def run(path: Path, client: _MusicBrainz, cache_path: Path) -> Summary:
    with Cache.open(cache_path) as cache:
        return resolve(
            [path],
            client=client,  # type: ignore[arg-type]
            cache=cache,
            repository=repository_for([path]),
        )


def test_a_row_added_on_the_phone_mid_walk_survives_the_commit(checkout: Path) -> None:
    path = checkout / "manifests" / "chill.json"
    given(path, row(0, SMOKESTACK_ISRC, "Smokestack Lightning"), row(1, LAYLA_ISRC, "Layla"))
    added = row(2, PHONE_ISRC, "Added on the phone")

    def phone_edit() -> None:
        document = manifest.read(path)
        manifest.write(path, replace(document, tracks=(*document.tracks, added)))
        committed(path, "request: add a song from the phone")

    client = _MusicBrainz({SMOKESTACK_ISRC: SMOKESTACK_MBID, LAYLA_ISRC: LAYLA_MBID}, phone_edit)
    summary = run(path, client, checkout.parent / "mb.sqlite")

    assert summary.commit is not None
    assert [outcome.written for outcome in summary.outcomes] == [True]
    tracks = manifest.read(path).tracks
    assert [track.title for track in tracks] == ["Smokestack Lightning", "Layla", added.title]
    assert [track.musicbrainz_recording_id for track in tracks] == [
        SMOKESTACK_MBID,
        LAYLA_MBID,
        None,
    ]
    assert git(checkout, "status", "--porcelain") == ""


def test_a_row_taken_out_on_the_phone_mid_walk_stays_out(checkout: Path) -> None:
    path = checkout / "manifests" / "chill.json"
    given(path, row(0, SMOKESTACK_ISRC, "Smokestack Lightning"), row(1, LAYLA_ISRC, "Layla"))

    def phone_edit() -> None:
        document = manifest.read(path)
        manifest.write(path, replace(document, tracks=document.tracks[:1]))
        committed(path, "sync: a song removed in the player")

    client = _MusicBrainz({SMOKESTACK_ISRC: SMOKESTACK_MBID, LAYLA_ISRC: LAYLA_MBID}, phone_edit)
    run(path, client, checkout.parent / "mb.sqlite")

    tracks = manifest.read(path).tracks
    assert [(t.title, t.musicbrainz_recording_id) for t in tracks] == [
        ("Smokestack Lightning", SMOKESTACK_MBID)
    ]
    shown = git(checkout, "show", "--format=", "HEAD", "--", "manifests/chill.json")
    assert "Layla" not in shown


def test_the_write_and_commit_wait_for_the_checkouts_manifest_lock(checkout: Path) -> None:
    path = checkout / "manifests" / "chill.json"
    given(path, row(0, SMOKESTACK_ISRC, "Smokestack Lightning"))
    before = path.read_bytes()
    head = git(checkout, "rev-parse", "HEAD")
    client = _MusicBrainz({SMOKESTACK_ISRC: SMOKESTACK_MBID}, lambda: None)
    commits: list[str | None] = []

    def resolving() -> None:
        # Opened in the thread: a SQLite connection stays in the thread that made it.
        commits.append(run(path, client, checkout.parent / "mb.sqlite").commit)

    thread = threading.Thread(target=resolving)
    with Repository(checkout).lock():
        thread.start()
        time.sleep(0.3)
        assert path.read_bytes() == before
        assert git(checkout, "rev-parse", "HEAD") == head
    thread.join(timeout=10)

    assert commits[0] is not None
    assert [t.musicbrainz_recording_id for t in manifest.read(path).tracks] == [SMOKESTACK_MBID]
