"""``deadwax acquire --watch``: the scenarios #74 ships of #59, against the fakes.

The commit trigger is a real temporary git checkout; YouTube is the recorded
tools of :func:`conftest.acquire_run`, and Navidrome the in-memory
:class:`~fake_navidrome.FakeNavidrome` answering the real Subsonic client. Time
is a :class:`Timeline` the watch waits on, so "within 30 seconds" is a script
of commits at given seconds rather than a test that sleeps.
"""

from __future__ import annotations

import os
import signal
import sqlite3
import threading
import time
from contextlib import ExitStack
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from itertools import pairwise
from typing import TYPE_CHECKING

import pytest
from conftest import (
    SILENT_OPUS,
    SMOKESTACK_VIDEO,
    TEARDROP_MBID,
    TEST_CONTACT,
    YTDLP_FIXTURES,
    Download,
    FakeClock,
    RecordedFfmpeg,
    RecordedFpcalc,
    RecordedMusicBrainz,
    Tools,
    a_jpeg,
    artist_query,
    git,
    mb_error,
    mb_recorded,
    tool_output,
)
from fake_navidrome import (
    OWNER,
    PASSWORD,
    SMOKESTACK,
    SMOKESTACK_KEY,
    TOMORROW,
    TOMORROW_KEY,
    URL,
    FakeNavidrome,
)
from lrclib_double import FakeLrclib, fixture, spaced
from test_acquire_acceptance import (
    SMOKESTACK_ISRC,
    TOMORROW_ISRC,
    given_one_good_candidate,
    track,
    video_track,
)
from test_lyrics_acceptance import Library, Songs
from test_lyrics_lrclib import held_elsewhere
from test_sync_acceptance import row
from test_sync_watch import start_watching

from deadwax import home
from deadwax.acquire import pacing, pause, thumbnails, ytdlp
from deadwax.acquire import runner as acquire_runner
from deadwax.acquire.genre_step import FAILURES_TO_REST, REST_SECONDS, GenreStep
from deadwax.acquire.pacing import SECONDS_BETWEEN_TRACKS, SECONDS_BETWEEN_VIDEO_FETCHES, Pacer
from deadwax.acquire.watch import (
    LYRICS_REST_SECONDS,
    LYRICS_TURN_SECONDS,
    UNBANNABLE,
    UNLISTABLE,
    Art,
    Busy,
    Capped,
    Checkout,
    Downloads,
    Finish,
    Genres,
    Held,
    Lyrics,
    Watch,
    download_held,
    lyrics_step,
    serve,
)
from deadwax.cli import build_parser, main
from deadwax.command import EXIT_FAILURE, EXIT_OK
from deadwax.library import identity, layout, tagging
from deadwax.library.audit import AUDITED
from deadwax.library.cli import Tagger
from deadwax.lyrics import cache as lyrics_cache
from deadwax.lyrics import pace
from deadwax.lyrics import runner as lyrics_runner
from deadwax.lyrics.cache import LyricsCache
from deadwax.lyrics.lrclib import Answer, Kind, LrclibClient
from deadwax.lyrics.pace import SharedPacer
from deadwax.resolve.cache import Cache
from deadwax.resolve.musicbrainz import Genre, MusicBrainzClient, RateLimiter
from deadwax.snapshot import manifest
from deadwax.snapshot.manifest import Manifest, Track
from deadwax.snapshot.transport import SpotifyError
from deadwax.sync.subsonic import Credentials, NavidromeError, Scans, Subsonic
from deadwax.sync.watch import SCAN_CHECK_SECONDS

if TYPE_CHECKING:
    import argparse
    from collections.abc import Callable, Sequence
    from pathlib import Path

    from conftest import AcquireRun, SyncRun

INTERVAL = 60.0
SETTLE = 30.0
SEARCH_EMPTY = "search_empty.jsonl"


class Timeline:
    """A stop event whose waits move a clock, running each scripted event as it falls due.

    It sets itself once the clock passes ``until``, which is how a test ends
    the watch's loop.
    """

    def __init__(self, until: float) -> None:
        self.now = 0.0
        self.until = until
        self.events: list[tuple[float, Callable[[], object]]] = []
        self._set = False

    def at(self, when: float, event: Callable[[], object]) -> None:
        self.events.append((when, event))
        self.events.sort(key=lambda pair: pair[0])

    def clock(self) -> float:
        return self.now

    def is_set(self) -> bool:
        return self._set

    def wait(self, timeout: float | None = None) -> bool:
        self.now += timeout or 0.0
        while self.events and self.events[0][0] <= self.now:
            self.events.pop(0)[1]()
        if self.now >= self.until:
            self._set = True
        return self._set


@dataclass(frozen=True)
class Watched:
    """An acquire run whose manifests live in a git checkout, and a Navidrome to scan."""

    run: AcquireRun
    root: Path
    server: FakeNavidrome

    @property
    def manifests(self) -> Path:
        return self.root / "manifests"

    def args(self, *extra: str) -> argparse.Namespace:
        return build_parser().parse_args(self.argv("--watch", *extra)[1:])

    def argv(self, *extra: str) -> list[str]:
        run = self.run
        return [
            "deadwax",
            "acquire",
            "--manifest-dir",
            str(self.manifests),
            "--library",
            str(run.library),
            "--unmatched",
            str(run.unmatched),
            "--overrides",
            str(run.overrides),
            "--env-file",
            str(run.env_file),
            "--selection",
            str(run.selection),
            "--banned",
            str(run.banned),
            "--fingerprint-cache",
            str(run.fingerprint_cache),
            *extra,
        ]

    def commit(self, stem: str, *tracks: Track) -> Path:
        path = manifest.path_for(self.manifests, stem)
        path.parent.mkdir(parents=True, exist_ok=True)
        manifest.write(path, Manifest(stem, f"{stem}-id", OWNER, "snap", tracks))
        git(self.root, "add", str(path))
        git(self.root, "commit", "--quiet", "--message", f"request into {stem}")
        return path

    def downloads(
        self,
        *,
        pacer: Pacer | None = None,
        genres: Genres | None = None,
        ffmpeg: RecordedFfmpeg | None = None,
        scans: Scans | None = None,
        held: Callable[[], str | None] | None = None,
        limit: int | None = None,
        lyrics: Lyrics | None = None,
        tag: Callable[[Path], Sequence[str]] | None = None,
    ) -> Downloads:
        args = self.args(*(() if limit is None else ("--limit", str(limit))))
        pacer = pacer or acquire_runner.default_pacer()
        tagger = Tagger(
            Tools(RecordedFpcalc(), ffmpeg or RecordedFfmpeg()),
            manifest_dir=self.manifests,
            cache_path=self.mb_cache,
            corrections=self.root / "genres.csv",
        )
        finish = Finish(
            manifest_dir=self.manifests,
            library_root=self.run.library,
            banned=(),
            scans=scans or self.scans(),
            art=Art(thumbnails.Fetcher(), pacer),
            genres=genres,
            tag=tag or tagger,
            lyrics=lyrics,
        )
        return Downloads(args, pacer=pacer, finish=finish, held=held)

    def scans(self) -> Scans:
        return Scans(Subsonic(Credentials(URL, OWNER, PASSWORD), self.server))

    @property
    def mb_cache(self) -> Path:
        return self.root.parent / "cache" / "mb.sqlite"

    def watch(
        self,
        fetch: Callable[[], str | Capped | None],
        timeline: Timeline,
        each_look: Callable[[], object] | None = None,
        held: Callable[[], str | None] | None = None,
    ) -> Watch:
        return Watch(
            Checkout(self.manifests),
            fetch,
            settle=SETTLE,
            clock=timeline.clock,
            each_look=each_look,
            held=held,
            marker=self.marker,
        )

    @property
    def marker(self) -> Path:
        return self.root / pause.MARKER

    def paused(self) -> pause.Pause | None:
        return pause.read(self.marker)

    def rendered(self, stem: str) -> str:
        return layout.playlist_path(self.run.library, stem).read_text(encoding="utf-8")


@pytest.fixture
def watched(acquire_run: AcquireRun, checkout: Path) -> Watched:
    return Watched(
        replace(acquire_run, manifests=checkout / "manifests"), checkout, FakeNavidrome()
    )


class Counted:
    """A fetch that counts its calls, and answers each with ``answers`` in turn."""

    def __init__(self, *answers: str | Capped | Exception | None) -> None:
        self.calls = 0
        self._answers = list(answers)

    def __call__(self) -> str | Capped | None:
        self.calls += 1
        answer = self._answers.pop(0) if self._answers else None
        if isinstance(answer, Exception):
            raise answer
        return answer


def requested(position: int, title: str, video_id: str) -> Track:
    return replace(video_track(position, title, video_id), requested=True)


# --- Scenario: A song requested from the phone is playable without a shell ---


def test_a_requested_song_lands_is_rendered_and_scanned(watched: Watched) -> None:
    given_one_good_candidate(watched.run)
    downloads = watched.downloads()
    rendered_at_scan: list[bool] = []
    playlist = layout.playlist_path(watched.run.library, "phone")
    watched.server.before["startScan"] = lambda: rendered_at_scan.append(
        SMOKESTACK_ISRC in playlist.read_text(encoding="utf-8")
    )
    timeline = Timeline(until=200)
    timeline.at(5, lambda: watched.commit("phone", replace(track(), requested=True)))

    assert watched.watch(downloads, timeline).run(timeline, INTERVAL) is None

    assert layout.find(watched.run.library, SMOKESTACK_ISRC) is not None
    assert SMOKESTACK_ISRC in watched.rendered("phone")
    # Asked once the playlist names the song, never before.
    assert rendered_at_scan == [True]
    assert watched.server.scans_started == 1


def test_each_song_is_rendered_and_scanned_before_the_next_is_fetched(watched: Watched) -> None:
    watched.commit(
        "phone", requested(0, "Ani Kuni", "AniKuniVid1"), requested(1, "Plastic", "PlasticVid2")
    )
    fetched_at_scan: list[int] = []

    def scanning() -> None:
        fetched_at_scan.append(len(watched.run.tools.fetched_directly))
        # The fake runs a hook once; this one is wanted at every scan.
        watched.server.before["startScan"] = scanning

    watched.server.before["startScan"] = scanning

    assert watched.downloads()() is None

    assert fetched_at_scan == [1, 2]


def test_the_song_is_fetched_anonymously_whatever_jar_is_configured(watched: Watched) -> None:
    given_one_good_candidate(watched.run)
    watched.commit("phone", track())

    watched.downloads()()

    search, download = watched.run.tools.calls
    assert "--cookies" not in search
    assert "--cookie-file" not in download


def test_the_next_sync_round_puts_the_song_in_its_playlist(
    acquire_run: AcquireRun, sync_run: SyncRun, caplog: pytest.LogCaptureFixture
) -> None:
    """The last step of scenario 1, through the real sync watch against the fake server.

    The round that pushes it is the first check 120 s after the last, not the
    full round ten minutes on (#102).
    """
    server = sync_run.server
    # Not downloaded yet: neither on disk nor in Navidrome's library.
    tomorrow = server.songs.pop(TOMORROW)
    sync_run.library_file(TOMORROW_KEY).unlink()
    watching = start_watching(sync_run)
    asked = replace(track(1, TOMORROW_ISRC), title="Tomorrow Never Knows", requested=True)
    playlist_id = watching.pushed("chill", row(SMOKESTACK_KEY), asked)
    watching.round(after=0)
    # The watch's first check, before the song is fetched.
    watching.round()
    assert server.entries(playlist_id) == [SMOKESTACK]

    # What a scan does on the real server: the landed file becomes a song.
    server.before["startScan"] = lambda: server.songs.__setitem__(TOMORROW, tomorrow)
    watched = Watched(replace(acquire_run, manifests=sync_run.manifests), sync_run.root, server)
    given_one_good_candidate(acquire_run)
    assert watched.downloads()() is None
    assert layout.find(acquire_run.library, TOMORROW_ISRC) is not None

    caplog.clear()
    watching.round(after=SCAN_CHECK_SECONDS)
    assert server.entries(playlist_id) == [SMOKESTACK, TOMORROW]
    assert "round trip: chill" in caplog.text


def test_a_refused_scan_leaves_the_song_rendered_and_the_run_going(watched: Watched) -> None:
    watched.commit(
        "phone", requested(0, "Ani Kuni", "AniKuniVid1"), requested(1, "Plastic", "PlasticVid2")
    )

    def refuse() -> None:
        watched.server.before["startScan"] = refuse
        raise NavidromeError("Navidrome is restarting")

    watched.server.before["startScan"] = refuse

    assert watched.downloads()() is None

    assert len(watched.run.tools.fetched_directly) == 2
    assert "Plastic" in watched.rendered("phone")


# --- Scenario: A requested song arrives finished (#75) --------------------------


def finished(path: Path) -> dict[str, object]:
    """What a landed file carries of the four things a finished song needs."""
    fields = tagging.read_fields(path, (*AUDITED, tagging.ARTWORK_SOURCE_FIELD)) or {}
    return {
        "art": tagging.has_artwork(path),
        "art source": fields.get(tagging.ARTWORK_SOURCE_FIELD),
        "genre": tagging.GENRE_FIELD in fields,
        "gain": tagging.GAIN_FIELD in fields,
        "fingerprint": tagging.FINGERPRINT_FIELD in fields,
    }


def test_a_requested_song_carries_art_genres_gain_and_fingerprint_before_its_scan(
    watched: Watched, musicbrainz_api: RecordedMusicBrainz, mb_clock: FakeClock
) -> None:
    given_one_good_candidate(watched.run)
    watched.run.images.serves(SMOKESTACK_VIDEO, "hqdefault", a_jpeg())
    client = MusicBrainzClient(
        TEST_CONTACT, musicbrainz_api, limiter=RateLimiter(sleep=mb_clock.sleep, clock=mb_clock)
    )
    # As request writes a phone pick: ISRC and MBID from MusicBrainz, no Spotify record.
    asked = replace(track(spotify_id=None), requested=True, musicbrainz_recording_id=TEARDROP_MBID)
    watched.commit("phone", asked)
    at_scan: list[dict[str, object]] = []

    def scanning() -> None:
        landed = layout.find(watched.run.library, SMOKESTACK_ISRC)
        assert landed is not None
        at_scan.append(finished(landed))

    watched.server.before["startScan"] = scanning

    assert watched.downloads(genres=Genres(client, watched.mb_cache))() is None

    assert at_scan == [
        {
            "art": True,
            "art source": tagging.ARTWORK_FROM_VIDEO,
            "genre": True,
            "gain": True,
            "fingerprint": True,
        }
    ]


def test_a_landed_song_with_no_mbid_carries_its_export_genres_and_their_record(
    watched: Watched,
) -> None:
    """#226: the tag step asks by ISRC as well, so the export answers a row
    MusicBrainz never resolved, and the record is written in the same save."""
    given_one_good_candidate(watched.run)
    exported = ("velvet drone", "harbourcore")
    watched.mb_cache.parent.mkdir(parents=True, exist_ok=True)
    with Cache.open(watched.mb_cache) as cache:
        cache.put_export_genres({SMOKESTACK_ISRC: exported})
    watched.commit("phone", replace(track(spotify_id=None), requested=True))
    at_scan: list[tuple[tuple[str, ...], tuple[str, ...]]] = []

    def scanning() -> None:
        landed = layout.find(watched.run.library, SMOKESTACK_ISRC)
        assert landed is not None
        at_scan.append((tagging.read_genres(landed), tagging.read_genres_written(landed)))

    watched.server.before["startScan"] = scanning

    assert watched.downloads()() is None

    assert at_scan == [(exported, exported)]


def test_a_landed_song_carries_its_family_first_and_the_record_from_that_one_save(
    watched: Watched, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#238: the tag step writes the family, the names and deadwax_genres in
    the one save it makes, before the lyrics."""
    given_one_good_candidate(watched.run)
    (watched.root / "genres.csv").write_text("genre,parent\nvelvet drone,electronic\n")
    watched.mb_cache.parent.mkdir(parents=True, exist_ok=True)
    with Cache.open(watched.mb_cache) as cache:
        cache.put_export_genres({SMOKESTACK_ISRC: ("velvet drone", "harbourcore")})
    watched.commit("phone", replace(track(spotify_id=None), requested=True))
    saves: list[Path] = []
    write_fields = tagging.write_fields

    def counted(path: Path, fields: dict[str, str], *, genres: Sequence[str] = ()) -> None:
        if genres:
            saves.append(path)
        write_fields(path, fields, genres=genres)

    monkeypatch.setattr(tagging, "write_fields", counted)
    at_scan: list[tuple[tuple[str, ...], tuple[str, ...]]] = []

    def scanning() -> None:
        landed = layout.find(watched.run.library, SMOKESTACK_ISRC)
        assert landed is not None
        at_scan.append((tagging.read_genres(landed), tagging.read_genres_written(landed)))

    watched.server.before["startScan"] = scanning

    assert watched.downloads()() is None

    values = ("electronic", "velvet drone", "harbourcore")
    assert at_scan == [(values, values)]
    assert len(saves) == 1


def test_a_refused_genres_csv_lands_the_song_with_every_other_tag_and_no_genre(
    watched: Watched, caplog: pytest.LogCaptureFixture
) -> None:
    """#242: the refusal costs the song its genres, logged against it, and nothing else."""
    given_one_good_candidate(watched.run)
    (watched.root / "genres.csv").write_text("genre,parent\nvelvet drone,electronic,extra\n")
    watched.mb_cache.parent.mkdir(parents=True, exist_ok=True)
    with Cache.open(watched.mb_cache) as cache:
        cache.put_export_genres({SMOKESTACK_ISRC: ("velvet drone", "harbourcore")})
    watched.commit("phone", replace(track(spotify_id=None), requested=True))

    assert watched.downloads()() is None

    landed = layout.find(watched.run.library, SMOKESTACK_ISRC)
    assert landed is not None
    carried = finished(landed)
    assert (carried["genre"], carried["gain"], carried["fingerprint"]) == (False, True, True)
    assert tagging.read_genres_written(landed) == ()
    assert (
        f"{landed}: the tags step failed, and the song goes on without it: "
        f"no genre written: {watched.root / 'genres.csv'} line 2"
    ) in caplog.text


def test_a_landed_song_with_neither_identity_takes_its_artists_genres(watched: Watched) -> None:
    """#229: a pasted link's row has no ISRC and no MBID; the tag step, before
    the lyrics, gives it what its artist's other songs in the manifests carry."""
    carried = ("velvet drone",)
    known = [
        replace(
            track(), position=at, isrc=isrc, title=f"Known {at}", artists=("the quiet engines",)
        )
        for at, isrc in ((1, "ZZX0Q2900001"), (2, "ZZX0Q2900002"))
    ]
    watched.mb_cache.parent.mkdir(parents=True, exist_ok=True)
    with Cache.open(watched.mb_cache) as cache:
        cache.put_export_genres({row.isrc or "": carried for row in known})
    watched.commit("phone", lanterns(), *known)
    at_scan: list[tuple[str, ...]] = []

    def scanning() -> None:
        landed = layout.find(watched.run.library, lanterns_key())
        assert landed is not None
        at_scan.append(tagging.read_genres(landed))

    watched.server.before["startScan"] = scanning

    assert watched.downloads(limit=1)() is not None

    assert at_scan == [carried]


# --- Scenario: a song added from YouTube is tagged when it lands (#232) ------

VELVET = "Velvet Harbour"
VELVET_MBID = "a1a1a1a1-0000-4000-8000-000000000001"


def pasted(position: int, artist: str) -> Track:
    """A pasted link's row: no ISRC, no MBID, crediting ``artist``."""
    asked = requested(position, f"Pasted Song {position}", f"PastedVid{position:02d}")
    return replace(asked, artists=(artist,))


def named_genres(
    musicbrainz_api: RecordedMusicBrainz, mb_clock: FakeClock, cache_path: Path
) -> Genres:
    client = MusicBrainzClient(
        TEST_CONTACT, musicbrainz_api, limiter=RateLimiter(sleep=mb_clock.sleep, clock=mb_clock)
    )
    return Genres(client, cache_path)


def test_a_pasted_song_carries_the_genres_of_the_one_artist_of_its_name(
    watched: Watched, musicbrainz_api: RecordedMusicBrainz, mb_clock: FakeClock
) -> None:
    musicbrainz_api.answer_artist_search(VELVET, mb_recorded("artist_search_velvet_harbour"))
    musicbrainz_api.answer_with(VELVET_MBID, mb_recorded("artist_velvet_harbour"))
    watched.commit("phone", pasted(0, VELVET))
    at_scan: list[tuple[str, ...]] = []

    def scanning() -> None:
        [landed] = layout.audio_files(watched.run.library)
        at_scan.append(tagging.read_genres(landed))

    watched.server.before["startScan"] = scanning

    genres = named_genres(musicbrainz_api, mb_clock, watched.mb_cache)
    assert watched.downloads(genres=genres)() is None

    assert at_scan == [("harbour pop",)]
    assert musicbrainz_api.artist_searches == [artist_query(VELVET)]


def test_a_name_the_cache_answers_is_not_searched_for_again_when_a_song_lands(
    watched: Watched, musicbrainz_api: RecordedMusicBrainz, mb_clock: FakeClock
) -> None:
    watched.mb_cache.parent.mkdir(parents=True, exist_ok=True)
    with Cache.open(watched.mb_cache) as cache:
        cache.put_artist_name("velvet harbour", VELVET_MBID, (Genre("harbour pop", 3),))
    watched.commit("phone", pasted(0, VELVET))

    genres = named_genres(musicbrainz_api, mb_clock, watched.mb_cache)
    assert watched.downloads(genres=genres)() is None

    assert musicbrainz_api.sent == []
    [landed] = layout.audio_files(watched.run.library)
    assert tagging.read_genres(landed) == ("harbour pop",)


def test_a_song_musicbrainz_cannot_be_asked_about_still_lands_with_the_failure_logged(
    watched: Watched,
    musicbrainz_api: RecordedMusicBrainz,
    mb_clock: FakeClock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    musicbrainz_api.fail_after(0, mb_error(503, "error_503"))
    watched.commit("phone", pasted(0, VELVET))

    genres = named_genres(musicbrainz_api, mb_clock, watched.mb_cache)
    assert watched.downloads(genres=genres)() is None

    [landed] = layout.audio_files(watched.run.library)
    assert "Pasted Song 0" in watched.rendered("phone")
    assert f"{landed}: the genres step failed" in caplog.text
    assert "`deadwax resolve --genres` asks again" in caplog.text


def test_after_five_failed_asks_in_a_row_the_next_landed_song_asks_musicbrainz_nothing(
    watched: Watched,
    musicbrainz_api: RecordedMusicBrainz,
    mb_clock: FakeClock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The operator's pre-mortem: a drain while MusicBrainz refuses must not ask
    it again for every landed song."""
    musicbrainz_api.fail_after(0, mb_error(503, "error_503"))
    watched.commit(
        "phone", *(pasted(n, f"Unheard Artist {n}") for n in range(FAILURES_TO_REST + 2))
    )

    genres = named_genres(musicbrainz_api, mb_clock, watched.mb_cache)
    assert watched.downloads(genres=genres)() is None

    assert len(musicbrainz_api.sent) == FAILURES_TO_REST
    assert len(layout.audio_files(watched.run.library)) == FAILURES_TO_REST + 2
    assert "the genre step rests" in caplog.text
    assert caplog.text.count("genres not asked: the genre step rests until") == 2


def test_the_rest_ends_and_the_next_landed_song_is_asked_about(
    watched: Watched, musicbrainz_api: RecordedMusicBrainz, mb_clock: FakeClock
) -> None:
    now = [datetime(2026, 12, 1, tzinfo=UTC)]
    client = MusicBrainzClient(
        TEST_CONTACT, musicbrainz_api, limiter=RateLimiter(sleep=mb_clock.sleep, clock=mb_clock)
    )
    step = GenreStep(
        Genres(client, watched.mb_cache, now=lambda: now[0]),
        watched.manifests,
        retag=lambda _held: None,
    )
    musicbrainz_api.fail_after(0, mb_error(503, "error_503"))
    songs = [pasted(n, f"Unheard Artist {n}") for n in range(FAILURES_TO_REST + 1)]
    watched.commit("phone", *songs)
    watched.mb_cache.parent.mkdir(parents=True, exist_ok=True)
    held = watched.root / "landed.opus"

    for song in songs[:FAILURES_TO_REST]:
        step(held, identity.key_for(song) or "", song)
    step(held, identity.key_for(songs[-1]) or "", songs[-1])
    assert len(musicbrainz_api.sent) == FAILURES_TO_REST

    now[0] += timedelta(seconds=REST_SECONDS)
    musicbrainz_api.recover()
    step(held, identity.key_for(songs[-1]) or "", songs[-1])

    assert len(musicbrainz_api.sent) == FAILURES_TO_REST + 1


def test_a_song_whose_ask_failed_is_tagged_once_a_later_landing_finds_musicbrainz_answering(
    watched: Watched, musicbrainz_api: RecordedMusicBrainz, mb_clock: FakeClock
) -> None:
    """The operator's pre-mortem: a failed ask at landing is owed, not forgotten."""
    musicbrainz_api.answer_artist_search(VELVET, mb_recorded("artist_search_velvet_harbour"))
    musicbrainz_api.answer_with(VELVET_MBID, mb_recorded("artist_velvet_harbour"))
    musicbrainz_api.fail_after(0, mb_error(503, "error_503"))
    first, second = pasted(0, VELVET), pasted(1, "Unheard Artist 01")
    watched.commit("phone", first, second)
    first_key = identity.key_for(first)
    assert first_key is not None
    at_scan: list[tuple[str, ...]] = []

    def scanning() -> None:
        landed = layout.find(watched.run.library, first_key)
        assert landed is not None
        at_scan.append(tagging.read_genres(landed))
        # MusicBrainz answers again after the first song's landing.
        musicbrainz_api.recover()
        watched.server.before["startScan"] = scanning

    watched.server.before["startScan"] = scanning

    genres = named_genres(musicbrainz_api, mb_clock, watched.mb_cache)
    assert watched.downloads(genres=genres)() is None

    assert at_scan == [(), ("harbour pop",)]


def test_one_answered_ask_breaks_the_row_of_failures(
    watched: Watched, musicbrainz_api: RecordedMusicBrainz, mb_clock: FakeClock
) -> None:
    """Five failures *in a row* rest the step, not five in all."""
    step = GenreStep(
        named_genres(musicbrainz_api, mb_clock, watched.mb_cache),
        watched.manifests,
        retag=lambda _held: None,
    )
    songs = [pasted(n, f"Unheard Artist {n}") for n in range(2 * FAILURES_TO_REST)]
    watched.commit("phone", *songs)
    watched.mb_cache.parent.mkdir(parents=True, exist_ok=True)
    held = watched.root / "never-landed.opus"
    outage = mb_error(503, "error_503")

    def land(song: Track) -> int:
        before = len(musicbrainz_api.sent)
        step(held, identity.key_for(song) or "", song)
        return len(musicbrainz_api.sent) - before

    musicbrainz_api.fail_after(0, outage)
    for song in songs[: FAILURES_TO_REST - 1]:
        land(song)
    musicbrainz_api.recover()
    land(songs[FAILURES_TO_REST - 1])
    musicbrainz_api.fail_after(0, outage)
    for song in songs[FAILURES_TO_REST : 2 * FAILURES_TO_REST - 2]:
        land(song)

    assert land(songs[-1]) == 1


# --- Scenario: A playlist fills in one song at a time -------------------------


def test_forty_songs_each_reach_the_playlist_after_their_own_download(watched: Watched) -> None:
    songs = [requested(n, f"Song {n}", f"Video{n:06d}") for n in range(40)]
    watched.commit("phone", *songs)
    at_scan: list[tuple[int, int]] = []

    def scanning() -> None:
        lines = watched.rendered("phone").splitlines()
        listed = sum(1 for line in lines if line and not line.startswith("#"))
        at_scan.append((len(watched.run.tools.fetched_directly), listed))
        watched.server.before["startScan"] = scanning

    watched.server.before["startScan"] = scanning

    assert watched.downloads()() is None

    assert at_scan == [(n, n) for n in range(1, 41)]


# --- Scenario: A YouTube-direct file gets art without an artwork pass ---------


def test_a_youtube_direct_file_carries_the_thumbnail_tagged_as_one_before_its_scan(
    watched: Watched,
) -> None:
    watched.run.images.serves("AniKuniVid1", "maxresdefault", a_jpeg())
    watched.commit("phone", requested(0, "Ani Kuni", "AniKuniVid1"))
    at_scan: list[dict[str, object]] = []

    def scanning() -> None:
        [landed] = layout.audio_files(watched.run.library)
        at_scan.append(finished(landed))

    watched.server.before["startScan"] = scanning

    assert watched.downloads()() is None

    [seen] = at_scan
    assert seen["art"] is True
    assert seen["art source"] == tagging.ARTWORK_FROM_VIDEO


def test_the_thumbnail_is_paced_and_locked_like_the_video(watched: Watched) -> None:
    """Pre-mortem: one more request from the home address is counted, not hidden."""
    clock = FakeClock()
    pacer = Pacer(sleep=clock.sleep, clock=clock)
    watched.run.images.serves("AniKuniVid1", "hqdefault", a_jpeg())
    watched.commit("phone", requested(0, "Ani Kuni", "AniKuniVid1"))
    locked: list[bool] = []

    def held(url: str) -> None:
        try:
            with pacing.one_client(watched.run.library):
                locked.append(False)
        except pacing.ClientBusy:
            locked.append(True)

    watched.run.images.observer = held

    assert watched.downloads(pacer=pacer)() is None

    # The video and its thumbnail: two requests, one pacer.
    assert pacer.since_rest == 2
    assert locked and all(locked)


def test_a_refused_thumbnail_ends_the_run_once_its_song_is_playable(watched: Watched) -> None:
    """Pre-mortem: a refusal is never passed over as an ordinary failed step."""
    watched.run.images.refuses_everything(
        thumbnails.Blocked("YouTube answered 429 for the thumbnail")
    )
    watched.commit(
        "phone", requested(0, "Ani Kuni", "AniKuniVid1"), requested(1, "Plastic", "PlasticVid2")
    )

    stopped = watched.downloads()()

    assert isinstance(stopped, str) and "429" in stopped
    assert len(watched.run.tools.fetched_directly) == 1
    assert "Ani Kuni" in watched.rendered("phone")
    assert watched.server.scans_started == 1


# --- Scenario: Post-processing fails for one song -----------------------------


class Broken(dict[str, str]):
    """ffmpeg's answers when every measurement fails."""

    def get(self, key: str, default: str | None = None) -> str:  # type: ignore[override]
        return "broken"


def test_a_failed_loudness_measurement_is_logged_and_the_song_still_lands(
    watched: Watched, caplog: pytest.LogCaptureFixture
) -> None:
    ffmpeg = RecordedFfmpeg()
    ffmpeg.answers = Broken()
    watched.commit("phone", requested(0, "Ani Kuni", "AniKuniVid1"))

    assert watched.downloads(ffmpeg=ffmpeg)() is None

    [landed] = layout.audio_files(watched.run.library)
    [line] = [r.getMessage() for r in caplog.records if "the tags step failed" in r.getMessage()]
    assert str(landed) in line
    assert "loudness" in line
    assert "Ani Kuni" in watched.rendered("phone")
    assert watched.server.scans_started == 1
    # Everything but the gain went in regardless.
    assert finished(landed)["fingerprint"] is True
    assert finished(landed)["gain"] is False


# --- Scenario: A new song gets its lyrics as it lands (#209) -------------------

#: An invented song, landed from the phone; the file is one second of silence.
LANTERNS = "LanternVid1"
SILENT_SECONDS = round(lyrics_runner.file_length(SILENT_OPUS) or 0.0)


def lanterns() -> Track:
    asked = requested(0, "Paper Lanterns", LANTERNS)
    return replace(asked, artists=("The Quiet Engines",), album="Harbour Lights")


def timed_at_the_file_s_length() -> dict[str, object]:
    return {**fixture("timed"), "duration": float(SILENT_SECONDS)}


@dataclass
class Lyricked:
    """The landed song's lyrics step: LRCLIB's double and the cache it keeps answers in."""

    fake: FakeLrclib
    cache_path: Path
    paced_beside: list[Path] = field(default_factory=list["Path"])

    def step(self) -> Lyrics:
        return Lyrics(LrclibClient(self.fake, limiter=RateLimiter(0.0)), self.cache_path)

    def kept(self, key: str) -> Answer | None:
        with LyricsCache.open(self.cache_path) as cache:
            kept = cache.get(key)
        return None if kept is None else kept.answer


@pytest.fixture
def lyricked(watched: Watched) -> Lyricked:
    return Lyricked(FakeLrclib(), watched.root.parent / "cache" / "lyrics.sqlite")


def lyric_fields(path: Path) -> dict[str, str]:
    names = (tagging.LYRICS_FIELD, tagging.LYRICS_HASH_FIELD)
    return dict(tagging.read_fields(path, names) or {})


def lanterns_key() -> str:
    key = identity.key_for(lanterns())
    assert key is not None
    return key


def test_a_landed_song_carries_its_lyrics_before_it_is_scanned(
    watched: Watched, lyricked: Lyricked
) -> None:
    lyricked.fake.answers["Paper Lanterns"] = timed_at_the_file_s_length()
    watched.commit("phone", lanterns())
    at_scan: list[dict[str, str]] = []

    def scanning() -> None:
        [landed] = layout.audio_files(watched.run.library)
        at_scan.append(lyric_fields(landed))

    watched.server.before["startScan"] = scanning

    assert watched.downloads(lyrics=lyricked.step())() is None

    [fields] = at_scan
    assert fields[tagging.LYRICS_FIELD] == fixture("timed")["syncedLyrics"]
    assert fields[tagging.LYRICS_HASH_FIELD] == tagging.lyrics_digest(fields[tagging.LYRICS_FIELD])
    # The landing row's names and the file's own length, one request.
    assert lyricked.fake.query(0) == {
        "track_name": "Paper Lanterns",
        "artist_name": "The Quiet Engines",
        "album_name": "Harbour Lights",
        "duration": str(SILENT_SECONDS),
    }
    assert len(lyricked.fake.asked) == 1


def test_a_song_lrclib_does_not_have_still_lands(watched: Watched, lyricked: Lyricked) -> None:
    watched.commit("phone", lanterns())

    assert watched.downloads(lyrics=lyricked.step())() is None

    kept = lyricked.kept(lanterns_key())
    assert kept is not None and kept.kind is Kind.NOTHING
    # The exact lookup's 404, then the one search, which found nothing.
    assert [lyricked.fake.is_search(i) for i in range(len(lyricked.fake.asked))] == [False, True]
    [landed] = layout.audio_files(watched.run.library)
    assert finished(landed)["fingerprint"] is True
    assert lyric_fields(landed) == {}
    assert "Paper Lanterns" in watched.rendered("phone")
    assert watched.server.scans_started == 1


def test_a_song_over_an_hour_lands_without_a_lyrics_request(
    watched: Watched, lyricked: Lyricked, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#221: LRCLIB refuses a duration over 3600 s, so it is not asked one."""
    read = tagging.read_fields_and_length

    def an_hour_and_more(
        path: Path, names: Sequence[str]
    ) -> tuple[dict[str, str], float | None] | None:
        found = read(path, names)
        # Only the lyrics step reads a length with no fields; the tag steps read theirs.
        return found if found is None or names else (found[0], 4369.0)

    monkeypatch.setattr(tagging, "read_fields_and_length", an_hour_and_more)
    lyricked.fake.answers["Paper Lanterns"] = timed_at_the_file_s_length()
    watched.commit("phone", lanterns())

    assert watched.downloads(lyrics=lyricked.step())() is None

    assert lyricked.fake.asked == []
    assert lyricked.kept(lanterns_key()) == Answer(Kind.NOTHING)
    [landed] = layout.audio_files(watched.run.library)
    assert finished(landed)["fingerprint"] is True
    assert "Paper Lanterns" in watched.rendered("phone")
    assert watched.server.scans_started == 1


def test_a_kept_answer_is_not_asked_again(watched: Watched, lyricked: Lyricked) -> None:
    timed = fixture("timed")
    with LyricsCache.open(lyricked.cache_path) as cache:
        answer = Answer(Kind.TIMED, timed["syncedLyrics"], timed["id"])
        cache.put(lanterns_key(), answer, SILENT_SECONDS, datetime.now(UTC) - timedelta(days=400))
    watched.commit("phone", lanterns())

    assert watched.downloads(lyrics=lyricked.step())() is None

    [landed] = layout.audio_files(watched.run.library)
    assert lyric_fields(landed)[tagging.LYRICS_FIELD] == timed["syncedLyrics"]
    assert lyricked.fake.asked == []


def test_a_file_that_lands_with_a_lyric_keeps_it(watched: Watched, lyricked: Lyricked) -> None:
    lyricked.fake.answers["Paper Lanterns"] = timed_at_the_file_s_length()
    theirs = "Words another tool put here"

    def tagged_by_another_tool(path: Path) -> Sequence[str]:
        tagging.write_fields(path, {tagging.LYRICS_FIELD: theirs})
        return ()

    watched.commit("phone", lanterns())

    downloads = watched.downloads(lyrics=lyricked.step(), tag=tagged_by_another_tool)
    assert downloads() is None

    [landed] = layout.audio_files(watched.run.library)
    assert lyric_fields(landed) == {tagging.LYRICS_FIELD: theirs}
    assert watched.server.scans_started == 1
    # The step ran: LRCLIB was asked and its answer kept, only not written.
    kept = lyricked.kept(lanterns_key())
    assert kept is not None and kept.kind is Kind.TIMED


# --- Scenario: A lyrics failure never fails a song or pauses the watch (#210) --

#: What the transport raises when LRCLIB cannot be reached at all.
UNREACHABLE = SpotifyError("https://lrclib.net/api/get failed mid-request: timed out")


def lyrics_step_lines(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if "the lyrics step failed" in r.getMessage()]


def manifest_bytes(watched: Watched) -> dict[str, bytes]:
    return {path.name: path.read_bytes() for path in sorted(watched.manifests.rglob("*.json"))}


def test_a_lyrics_failure_does_not_fail_the_song(
    watched: Watched, lyricked: Lyricked, caplog: pytest.LogCaptureFixture
) -> None:
    lyricked.fake.failing[1] = UNREACHABLE
    watched.commit("phone", lanterns())
    before = manifest_bytes(watched)

    assert watched.downloads(lyrics=lyricked.step())() is None

    [landed] = layout.audio_files(watched.run.library)
    [line] = lyrics_step_lines(caplog)
    assert str(landed) in line
    assert "could not be asked" in line
    assert "Paper Lanterns" in watched.rendered("phone")
    assert watched.server.scans_started == 1
    assert lyricked.kept(lanterns_key()) is None
    assert lyric_fields(landed) == {}
    assert manifest_bytes(watched) == before


def test_a_locked_lyrics_cache_does_not_stop_the_watch(
    watched: Watched,
    lyricked: Lyricked,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A ``deadwax lyrics`` run writing the cache holds it past the busy timeout."""
    monkeypatch.setattr(lyrics_cache, "BUSY_TIMEOUT_SECONDS", 0.05)
    lyricked.fake.answers["Paper Lanterns"] = timed_at_the_file_s_length()
    with LyricsCache.open(lyricked.cache_path):
        pass
    other = sqlite3.connect(lyricked.cache_path, isolation_level=None)
    other.execute("BEGIN EXCLUSIVE")
    downloads = watched.downloads(lyrics=lyricked.step())
    timeline = Timeline(until=600)
    timeline.at(1, lambda: watched.commit("phone", lanterns()))
    second = requested(1, "Ani Kuni", "AniKuniVid1")
    committed: dict[str, bytes] = {}

    def commit_the_second() -> None:
        watched.commit("phone", lanterns(), second)
        committed.update(manifest_bytes(watched))

    timeline.at(300, commit_the_second)
    try:
        assert watched.watch(downloads, timeline).run(timeline, INTERVAL) is None
    finally:
        other.rollback()
        other.close()

    assert watched.paused() is None
    assert not watched.marker.exists()
    # The watch went on: the song committed after the first had landed landed too.
    assert len(watched.run.tools.fetched_directly) == 2
    rendered = watched.rendered("phone")
    assert "Paper Lanterns" in rendered and "Ani Kuni" in rendered
    assert watched.server.scans_started == 2
    lines = lyrics_step_lines(caplog)
    assert len(lines) == 2
    assert all("locked" in line for line in lines)
    assert lyricked.fake.asked == []
    assert manifest_bytes(watched) == committed


#: A rest short enough to fall twice inside a four-song run, and easy to tell apart.
REST = 1000.0


@pytest.mark.parametrize("with_lyrics", [False, True], ids=["without", "with"])
def test_the_lyrics_step_leaves_youtube_s_pacing_as_it_was(
    watched: Watched, lyricked: Lyricked, with_lyrics: bool
) -> None:
    """The same waits, gaps and rests with the step as without: its limiter is its own.

    Both runs assert the same numbers, so the comparison is between them. The
    LRCLIB limiter waits on a clock of its own, as the step's requests never
    pass through the pacer; only what the pacer imposes is measured.
    """
    clock = watched.run.clock
    slept: list[float] = []

    def sleep(seconds: float) -> None:
        slept.append(seconds)
        clock.sleep(seconds)

    pacer = Pacer(sleep=sleep, clock=clock, burst=3, rest=REST)
    lyricked.fake.answers["Song 1"] = {**fixture("timed"), "duration": float(SILENT_SECONDS)}
    lrclib_clock = FakeClock()
    limiter = RateLimiter(1.0, sleep=lrclib_clock.sleep, clock=lrclib_clock)
    lyrics = Lyrics(LrclibClient(lyricked.fake, limiter=limiter), lyricked.cache_path)
    watched.commit("phone", *(requested(n, f"Song {n}", f"Video{n:06d}") for n in range(4)))
    before = manifest_bytes(watched)

    assert watched.downloads(pacer=pacer, lyrics=lyrics if with_lyrics else None)() is None

    # Song 1 is found by the exact lookup; the other three miss it and are searched.
    assert len(lyricked.fake.asked) == (7 if with_lyrics else 0)
    gaps = [b - a for a, b in pairwise(watched.run.tools.video_fetches_at)]
    # A video and its thumbnail are two requests, so the ceiling of three falls
    # before the second song's thumbnail and again before the fourth's video.
    after_rest = REST + SECONDS_BETWEEN_TRACKS
    assert gaps == [SECONDS_BETWEEN_VIDEO_FETCHES, after_rest, after_rest]
    assert slept.count(REST) == 2
    assert pacer.since_rest == 2
    assert manifest_bytes(watched) == before


# --- Scenario: The lyrics step rests after a refusal, not the watch (#211) -----


class Moment:
    """The lyrics step's wall clock, moved by the test rather than by sleeping."""

    def __init__(self) -> None:
        self.now = datetime(2026, 11, 30, 12, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now

    def advance(self, by: timedelta) -> None:
        self.now += by


def rested(lyricked: Lyricked, moment: Moment) -> Lyrics:
    return replace(lyricked.step(), now=moment)


def kept_refusal(lyricked: Lyricked) -> lyrics_cache.Refusal | None:
    with LyricsCache.open(lyricked.cache_path) as cache:
        return cache.refusal()


def songs(first: int, count: int) -> tuple[Track, ...]:
    return tuple(requested(n, f"Song {n}", f"Video{n:06d}") for n in range(first, first + count))


def test_a_refusal_rests_the_step_not_the_watch(watched: Watched, lyricked: Lyricked) -> None:
    lyricked.fake.failing[1] = 429
    downloads = watched.downloads(lyrics=lyricked.step())
    timeline = Timeline(until=1200)
    first, *three = songs(0, 4)
    timeline.at(1, lambda: watched.commit("phone", first))
    # Three more land within the hour, each committed once the one before has landed.
    for n in range(1, 4):
        timeline.at(1 + 300 * n, lambda n=n: watched.commit("phone", first, *three[:n]))

    assert watched.watch(downloads, timeline).run(timeline, INTERVAL) is None

    # The first song's lookup was refused; the three after it asked nothing.
    assert len(lyricked.fake.asked) == 1
    assert len(watched.run.tools.fetched_directly) == 4
    rendered = watched.rendered("phone")
    assert all(str(track.title) in rendered for track in (first, *three))
    assert watched.server.scans_started == 4
    assert watched.paused() is None
    assert not watched.marker.exists()
    refusal = kept_refusal(lyricked)
    assert refusal is not None and refusal.wait == lyrics_cache.FIRST_REFUSAL_WAIT

    # A restarted watch builds its step afresh, and still honours the kept refusal.
    restarted = watched.downloads(lyrics=lyricked.step())
    timeline = Timeline(until=600)
    timeline.at(1, lambda: watched.commit("phone", first, *three, *songs(4, 1)))
    committed: dict[str, bytes] = {}
    timeline.at(2, lambda: committed.update(manifest_bytes(watched)))

    assert watched.watch(restarted, timeline).run(timeline, INTERVAL) is None

    assert len(watched.run.tools.fetched_directly) == 5
    assert len(lyricked.fake.asked) == 1
    assert "Song 4" in watched.rendered("phone")
    assert watched.paused() is None
    assert manifest_bytes(watched) == committed


def test_the_step_wakes_after_its_rest(watched: Watched, lyricked: Lyricked) -> None:
    moment = Moment()
    step = rested(lyricked, moment)
    lyricked.fake.failing[1] = 429
    watched.commit("phone", *songs(0, 1))
    assert watched.downloads(lyrics=step)() is None
    first = kept_refusal(lyricked)
    assert first is not None

    moment.now = first.until
    lyricked.fake.failing[2] = 429
    watched.commit("phone", *songs(0, 2))
    assert watched.downloads(lyrics=step)() is None

    # Asked once the named time came, and refused again: the wait doubled.
    assert len(lyricked.fake.asked) == 2
    second = kept_refusal(lyricked)
    assert second is not None
    assert second.wait == 2 * first.wait
    assert second.until == first.until + 2 * first.wait


def test_at_most_two_requests_a_song_in_turn(watched: Watched, lyricked: Lyricked) -> None:
    lrclib_clock = FakeClock()
    sent_at: list[float] = []
    answer = lyricked.fake.request_json

    def timed(method: str, url: str) -> object:
        sent_at.append(lrclib_clock())
        return answer(method, url)

    lyricked.fake.request_json = timed  # type: ignore[method-assign]
    limiter = RateLimiter(1.0, sleep=lrclib_clock.sleep, clock=lrclib_clock)
    lyrics = Lyrics(LrclibClient(lyricked.fake, limiter=limiter), lyricked.cache_path)
    watched.commit("phone", lanterns())

    assert watched.downloads(lyrics=lyrics)() is None

    # The exact lookup missed, so one search followed it, a second later.
    assert [lyricked.fake.is_search(i) for i in range(len(lyricked.fake.asked))] == [False, True]
    [lookup, search] = sent_at
    assert search - lookup >= 1.0


# --- Scenario: one request to LRCLIB at a time from the whole deployment (#219) --

#: The pacing these tests share, shorter than LRCLIB's second so they run fast;
#: the client every asker builds paces at the full second, measured across two
#: processes in ``test_lyrics_lrclib.py``.
SPACING = 0.25

#: How long each request takes at the double, so overlapping ones would show.
HOLDING = 0.05

#: A pass's backlog: invented songs with no answer kept, each a 200 s file.
BACKLOG: Songs = {
    f"QZAAA261{n:04d}": (f"Backlog {n}", ("The Quiet Engines",), "Harbour Lights", 200.0)
    for n in range(4)
}


@dataclass
class Beside:
    """``deadwax lyrics`` run beside the watch: its own library, the deployment's cache."""

    backlog: Library
    fake: FakeLrclib
    cache_path: Path
    summary: lyrics_runner.Summary | None = None

    def run(self) -> None:
        client = LrclibClient(self.fake, pacer=SharedPacer(pace.beside(self.cache_path), SPACING))
        with LyricsCache.open(self.cache_path) as cache:
            self.summary = lyrics_runner.run(
                library_root=self.backlog.library,
                manifests=sorted(self.backlog.manifests.glob("*.json")),
                cache=cache,
                client=client,
                length_of=self.backlog.length_of,
            )

    def start(self) -> threading.Thread:
        thread = threading.Thread(target=self.run)
        thread.start()
        return thread


@pytest.fixture
def beside(tmp_path: Path, lyricked: Lyricked) -> Beside:
    """A pass over :data:`BACKLOG`, each request taking :data:`HOLDING`, as the step's do."""
    lyricked.fake.holding = HOLDING
    answers: dict[str, dict[str, object] | int] = {
        title: {**fixture("timed"), "duration": length} for title, _, _, length in BACKLOG.values()
    }
    fake = FakeLrclib(answers, holding=HOLDING)
    return Beside(Library(tmp_path / "pass", BACKLOG), fake, lyricked.cache_path)


def shared_step(lyricked: Lyricked) -> Lyrics:
    """The step as the watch builds it, paced on the file beside the deployment's cache."""
    pacer = SharedPacer(pace.beside(lyricked.cache_path), SPACING)
    return Lyrics(LrclibClient(lyricked.fake, pacer=pacer), lyricked.cache_path)


def landed_and_finished(watched: Watched) -> Path:
    """The one landed song, tagged with its lyric, rendered and scanned."""
    [landed] = layout.audio_files(watched.run.library)
    assert lyric_fields(landed)[tagging.LYRICS_FIELD] == fixture("timed")["syncedLyrics"]
    assert "Paper Lanterns" in watched.rendered("phone")
    assert watched.server.scans_started == 1
    return landed


def test_a_pass_started_while_the_step_asks_keeps_one_request_a_spacing(
    watched: Watched, lyricked: Lyricked, beside: Beside
) -> None:
    lyricked.fake.answers["Paper Lanterns"] = timed_at_the_file_s_length()
    threads: list[threading.Thread] = []
    # The owner starts the pass while the step's request is at LRCLIB.
    lyricked.fake.meanwhile[1] = lambda: threads.append(beside.start())
    watched.commit("phone", lanterns())

    assert watched.downloads(lyrics=shared_step(lyricked))() is None
    for thread in threads:
        thread.join()

    assert len(lyricked.fake.asked) == 1
    assert len(beside.fake.asked) == len(BACKLOG)
    assert spaced(lyricked.fake.arrivals + beside.fake.arrivals, SPACING) == []
    assert beside.summary is not None and beside.summary.stopped is None
    landed_and_finished(watched)


def test_a_song_landing_while_a_pass_asks_takes_a_turn_between_its_songs(
    watched: Watched, lyricked: Lyricked, beside: Beside
) -> None:
    lyricked.fake.answers["Paper Lanterns"] = timed_at_the_file_s_length()
    asking = threading.Event()
    beside.fake.meanwhile[1] = asking.set
    watched.commit("phone", lanterns())
    thread = beside.start()
    asking.wait()

    assert watched.downloads(lyrics=shared_step(lyricked))() is None
    thread.join()

    assert spaced(lyricked.fake.arrivals + beside.fake.arrivals, SPACING) == []
    assert len(beside.fake.asked) == len(BACKLOG)
    [(step, _)] = lyricked.fake.arrivals
    # The step waited for a song of the pass, never for the whole pass.
    assert step < beside.fake.arrivals[-1][0]
    landed_and_finished(watched)


def test_a_refusal_of_the_pass_stops_the_step_waiting_for_its_turn(
    watched: Watched, lyricked: Lyricked, beside: Beside
) -> None:
    lyricked.fake.answers["Paper Lanterns"] = timed_at_the_file_s_length()
    landing = threading.Event()

    def refused_meanwhile() -> None:
        # The step reaches its turn while this request is at LRCLIB.
        landing.set()
        time.sleep(0.3)

    beside.fake.failing[1] = 429
    beside.fake.meanwhile[1] = refused_meanwhile
    watched.commit("phone", lanterns())
    thread = beside.start()
    landing.wait()

    assert watched.downloads(lyrics=shared_step(lyricked))() is None
    thread.join()

    # Refused, and nobody asked LRCLIB again: the step read the kept refusal in its turn.
    assert len(beside.fake.asked) == 1
    assert lyricked.fake.asked == []
    assert kept_refusal(lyricked) is not None
    [landed] = layout.audio_files(watched.run.library)
    assert "Paper Lanterns" in watched.rendered("phone")
    assert watched.server.scans_started == 1
    assert tagging.LYRICS_FIELD not in lyric_fields(landed)


def test_a_refusal_of_the_step_stops_the_pass_waiting_for_its_turn(
    watched: Watched, lyricked: Lyricked, beside: Beside
) -> None:
    threads: list[threading.Thread] = []

    def started_meanwhile() -> None:
        # The owner starts a pass, which reaches its turn while the step is refused.
        threads.append(beside.start())
        time.sleep(0.3)

    lyricked.fake.failing[1] = 429
    lyricked.fake.meanwhile[1] = started_meanwhile
    watched.commit("phone", lanterns())

    assert watched.downloads(lyrics=shared_step(lyricked))() is None
    for thread in threads:
        thread.join()

    assert len(lyricked.fake.asked) == 1
    assert beside.fake.asked == []
    assert beside.summary is not None
    assert beside.summary.stopped is not None
    assert "another asker" in beside.summary.stopped


def resting_lines(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.getMessage().startswith("LRCLIB failed")]


def land_one_more(watched: Watched, downloads: Downloads, count: int) -> None:
    """Commit the playlist grown to ``count`` songs and run the watch's one ``Finish`` again."""
    watched.commit("phone", *songs(0, count))
    assert downloads() is None


def test_five_failed_requests_in_a_row_rest_the_step_in_memory(
    watched: Watched, lyricked: Lyricked, caplog: pytest.LogCaptureFixture
) -> None:
    moment = Moment()
    # One Finish for every run, as the watch keeps one for its whole life.
    downloads = watched.downloads(lyrics=rested(lyricked, moment))
    for request in range(1, 6):
        lyricked.fake.failing[request] = UNREACHABLE
    land_one_more(watched, downloads, 7)

    # Five songs, one failed request each; the two after them asked nothing.
    assert len(lyricked.fake.asked) == 5
    assert len(watched.run.tools.fetched_directly) == 7
    assert "Song 6" in watched.rendered("phone")
    assert watched.paused() is None
    [said] = resting_lines(caplog)
    assert lyrics_runner.when(moment.now + timedelta(seconds=LYRICS_REST_SECONDS)) in said
    # In memory only: nothing is kept for a restart or `deadwax lyrics` to read.
    assert kept_refusal(lyricked) is None

    # The rest outlives the run: a second before its end, still nothing is asked.
    moment.advance(timedelta(seconds=LYRICS_REST_SECONDS - 1))
    land_one_more(watched, downloads, 8)
    assert len(lyricked.fake.asked) == 5

    # At its end the step wakes: the exact lookup and its search for the next song.
    moment.advance(timedelta(seconds=1))
    land_one_more(watched, downloads, 9)
    assert len(lyricked.fake.asked) == 7
    assert len(resting_lines(caplog)) == 1


def test_an_answer_between_failures_breaks_the_row(
    watched: Watched, lyricked: Lyricked, caplog: pytest.LogCaptureFixture
) -> None:
    downloads = watched.downloads(lyrics=lyricked.step())
    # Songs 0-3 fail; song 4 is answered (a lookup and its search); songs 5-8 fail.
    for request in (1, 2, 3, 4, 7, 8, 9, 10):
        lyricked.fake.failing[request] = UNREACHABLE
    land_one_more(watched, downloads, 10)

    # Eight failures, never five in a row: song 9 is still asked, lookup and search.
    assert len(lyricked.fake.asked) == 12
    assert resting_lines(caplog) == []


def test_a_song_that_asks_nothing_does_not_break_the_row(
    watched: Watched, lyricked: Lyricked, caplog: pytest.LogCaptureFixture
) -> None:
    timed = fixture("timed")
    [kept] = songs(2, 1)
    key = identity.key_for(kept)
    assert key is not None
    with LyricsCache.open(lyricked.cache_path) as cache:
        answer = Answer(Kind.TIMED, timed["syncedLyrics"], timed["id"])
        cache.put(key, answer, SILENT_SECONDS, datetime.now(UTC))
    downloads = watched.downloads(lyrics=lyricked.step())
    # Songs 0, 1, 3, 4 and 5 fail; song 2's answer is kept, so it asks nothing.
    for request in range(1, 6):
        lyricked.fake.failing[request] = UNREACHABLE
    land_one_more(watched, downloads, 7)

    # Five failed requests in a row, song 2 between them: song 6 is not asked.
    assert len(lyricked.fake.asked) == 5
    assert len(resting_lines(caplog)) == 1
    [written] = [path for path in layout.audio_files(watched.run.library) if "Song 2" in path.name]
    assert lyric_fields(written)[tagging.LYRICS_FIELD] == timed["syncedLyrics"]


def test_a_refusal_is_not_counted_among_the_failures(
    watched: Watched, lyricked: Lyricked, caplog: pytest.LogCaptureFixture
) -> None:
    moment = Moment()
    downloads = watched.downloads(lyrics=rested(lyricked, moment))
    for request in (1, 2, 3, 4):
        lyricked.fake.failing[request] = UNREACHABLE
    lyricked.fake.failing[5] = 429
    land_one_more(watched, downloads, 5)

    # Four failures and a refusal: the refusal's wait is the cache's, not a rest.
    assert len(lyricked.fake.asked) == 5
    assert resting_lines(caplog) == []
    refusal = kept_refusal(lyricked)
    assert refusal is not None

    # Once the refusal's time has passed, one more failure is the fifth in a row.
    moment.now = refusal.until
    lyricked.fake.failing[6] = UNREACHABLE
    land_one_more(watched, downloads, 6)
    assert len(lyricked.fake.asked) == 6
    assert len(resting_lines(caplog)) == 1
    land_one_more(watched, downloads, 7)
    assert len(lyricked.fake.asked) == 6


# --- Scenario: the watch's landing never waits on another lyrics run (#279) ---

#: A bound short enough to spend twice in a test, and past two of a pass's
#: songs at :data:`SPACING`, each a lookup and its search taking :data:`HOLDING`.
TURN_WITHIN = 2 * 2 * (SPACING + HOLDING)


def bounded_step(lyricked: Lyricked) -> Lyrics:
    """:func:`shared_step`, waiting for the turn at most :data:`TURN_WITHIN`."""
    return replace(shared_step(lyricked), turn_within=TURN_WITHIN)


def gave_up_lines(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if "another lyrics run" in r.getMessage()]


def test_a_pass_holding_the_turn_does_not_stop_a_landing(
    watched: Watched, lyricked: Lyricked, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("INFO")
    lyricked.fake.answers["Paper Lanterns"] = timed_at_the_file_s_length()
    downloads = watched.downloads(lyrics=bounded_step(lyricked))
    timeline = Timeline(until=600)
    timeline.at(1, lambda: watched.commit("phone", lanterns()))
    second = requested(1, "Ani Kuni", "AniKuniVid1")
    timeline.at(300, lambda: watched.commit("phone", lanterns(), second))

    with held_elsewhere(pace.beside(lyricked.cache_path)):
        started = time.monotonic()
        assert watched.watch(downloads, timeline).run(timeline, INTERVAL) is None
        took = time.monotonic() - started

    assert watched.paused() is None
    assert not watched.marker.exists()
    # The watch went on: the song committed after the first landed too.
    assert len(watched.run.tools.fetched_directly) == 2
    rendered = watched.rendered("phone")
    assert "Paper Lanterns" in rendered and "Ani Kuni" in rendered
    assert watched.server.scans_started == 2
    landed = layout.audio_files(watched.run.library)
    assert len(landed) == 2
    assert all(finished(path)["fingerprint"] for path in landed)
    assert all(lyric_fields(path) == {} for path in landed)
    # One bound for the first; the holder had not let go, so none for the second.
    assert took < 2 * TURN_WITHIN + 5
    first, then = gave_up_lines(caplog)
    assert f"held LRCLIB's turn past {TURN_WITHIN:g} s" in first
    assert "since this asker last gave up" in then
    assert all("owed" in line and "deadwax lyrics --write" in line for line in (first, then))
    assert lyrics_step_lines(caplog) == []
    # Nothing sent, and nothing kept: each song stays owed, so the next pass asks it.
    assert lyricked.fake.asked == []
    assert lyricked.kept(lanterns_key()) is None
    second_key = identity.key_for(second)
    assert second_key is not None
    assert lyricked.kept(second_key) is None
    assert kept_refusal(lyricked) is None

    # The holder gone, the next pass catches the song up.
    with LyricsCache.open(lyricked.cache_path) as cache:
        summary = lyrics_runner.run(
            library_root=watched.run.library,
            manifests=sorted(watched.manifests.glob("*.json")),
            cache=cache,
            client=shared_step(lyricked).client,
            write=True,
        )
    assert summary.written[Kind.TIMED] == 1
    [caught_up] = [path for path in landed if "Paper Lanterns" in path.name]
    assert lyric_fields(caught_up)[tagging.LYRICS_FIELD] == fixture("timed")["syncedLyrics"]


def test_a_landing_while_a_pass_asks_waits_its_turn_inside_the_bound(
    watched: Watched, lyricked: Lyricked, beside: Beside, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("INFO")
    lyricked.fake.answers["Paper Lanterns"] = timed_at_the_file_s_length()
    asking = threading.Event()
    beside.fake.meanwhile[1] = asking.set
    watched.commit("phone", lanterns())
    thread = beside.start()
    asking.wait()

    assert watched.downloads(lyrics=bounded_step(lyricked))() is None
    thread.join()

    assert gave_up_lines(caplog) == []
    assert len(lyricked.fake.asked) == 1
    assert len(beside.fake.asked) == len(BACKLOG)
    assert spaced(lyricked.fake.arrivals + beside.fake.arrivals, SPACING) == []
    landed_and_finished(watched)


def test_the_bound_outlasts_a_song_of_a_pass_whose_requests_time_out() -> None:
    from deadwax.lyrics.lrclib import MIN_REQUEST_INTERVAL_SECONDS
    from deadwax.snapshot.transport import DEFAULT_TIMEOUT_SECONDS

    # A lookup and its search, each after the pace's wait and at the timeout.
    assert LYRICS_TURN_SECONDS > 2 * (MIN_REQUEST_INTERVAL_SECONDS + DEFAULT_TIMEOUT_SECONDS)


# --- Scenario: the switch turns the step off (#212) ---------------------------


def lyrics_off_lines(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if "lyrics are off" in r.getMessage()]


@pytest.fixture
def switched(
    watched: Watched, lyricked: Lyricked, monkeypatch: pytest.MonkeyPatch
) -> Callable[[str], Lyrics | None]:
    """The step as the watch builds it at start, from a ``deadwax.toml`` holding ``text``.

    The client it would build is LRCLIB's double, so a request made anyway is
    counted, and the cache it would pace beside is kept in ``paced_beside``.
    """
    monkeypatch.setenv("DEADWAX_HOME", str(watched.root))

    def client(cache: Path) -> LrclibClient:
        lyricked.paced_beside.append(cache)
        return LrclibClient(lyricked.fake, limiter=RateLimiter(0.0))

    monkeypatch.setattr("deadwax.lyrics.lrclib.client", client)

    def build(text: str) -> Lyrics | None:
        (watched.root / "deadwax.toml").write_text(text)
        return lyrics_step(watched.args())

    return build


def test_the_switch_turns_the_step_off(
    watched: Watched,
    lyricked: Lyricked,
    switched: Callable[[str], Lyrics | None],
    caplog: pytest.LogCaptureFixture,
) -> None:
    lyricked.fake.answers["Song 0"] = fixture("timed")
    lyricked.fake.answers["Song 1"] = fixture("timed")
    downloads = watched.downloads(lyrics=switched("[features]\nlyrics = false\n"))

    land_one_more(watched, downloads, 1)
    land_one_more(watched, downloads, 2)

    assert lyricked.fake.asked == []
    assert len(lyrics_off_lines(caplog)) == 1
    assert len(layout.audio_files(watched.run.library)) == 2


def test_the_switch_left_on_builds_the_step(
    lyricked: Lyricked,
    switched: Callable[[str], Lyrics | None],
    caplog: pytest.LogCaptureFixture,
) -> None:
    step = switched("[features]\nlyrics = true\n")

    assert step is not None
    assert lyrics_off_lines(caplog) == []
    # Paced with every other asker of the deployment's cache, a pass included.
    assert lyricked.paced_beside == [step.cache_path]
    assert step.cache_path == home.path(home.LYRICS_CACHE)


# --- Scenario: Several adds in a row are one run ------------------------------


def test_five_adds_within_thirty_seconds_are_one_run(watched: Watched) -> None:
    downloads = watched.downloads()
    runs = Counted()

    def fetch() -> str | Capped | None:
        runs()
        return downloads()

    timeline = Timeline(until=400)
    songs: list[Track] = []
    for second in range(5):

        def add(position: int = second) -> None:
            songs.append(requested(position, f"Song {position}", f"Video{position:06d}"))
            watched.commit("phone", *songs)

        timeline.at(1 + 7 * second, add)

    watched.watch(fetch, timeline).run(timeline, INTERVAL)

    assert runs.calls == 1
    assert len(watched.run.tools.fetched_directly) == 5


def test_a_commit_during_a_run_starts_the_next_run_once_it_settles(watched: Watched) -> None:
    timeline = Timeline(until=300)
    started_at: list[float] = []

    def fetch() -> str | None:
        started_at.append(timeline.now)
        if len(started_at) == 1:
            # The phone adds another song while this run is still fetching.
            watched.commit("phone", track(), track(1, TOMORROW_ISRC))
        return None

    timeline.at(1, lambda: watched.commit("phone", track()))

    watched.watch(fetch, timeline).run(timeline, INTERVAL)

    assert len(started_at) == 2
    # Noticed as the first run ended, and settled before the second started.
    assert started_at[1] - started_at[0] >= SETTLE


# --- Scenario: Nothing new is asked for ---------------------------------------


def test_a_commit_that_only_reorders_attempted_rows_asks_youtube_nothing(
    watched: Watched,
) -> None:
    watched.run.tools.answers_search_with(stdout=_search_empty())
    watched.commit("phone", track(0), replace(track(1, TOMORROW_ISRC), title="Tomorrow"))
    downloads = watched.downloads()
    downloads()
    asked = len(watched.run.tools.calls)

    watched.commit("phone", replace(track(0, TOMORROW_ISRC), title="Tomorrow"), track(1))
    assert downloads() is None

    assert len(watched.run.tools.calls) == asked


def test_a_commit_touching_no_manifest_starts_no_run(watched: Watched) -> None:
    timeline = Timeline(until=300)
    fetch = Counted()

    def edit_readme() -> None:
        (watched.root / "README.md").write_text("changed\n")
        git(watched.root, "commit", "--quiet", "--all", "--message", "docs")

    timeline.at(1, edit_readme)

    watched.watch(fetch, timeline).run(timeline, INTERVAL)

    assert fetch.calls == 1, "the run owed at start, and none for the commit"


def test_a_watch_started_after_a_manifest_commit_owes_it_one_run(watched: Watched) -> None:
    """#149: compose starts the watch only once the import has committed its manifests."""
    watched.commit("imported", track(), track(1, TOMORROW_ISRC))
    timeline = Timeline(until=300)
    fetch = Counted()

    watched.watch(fetch, timeline).run(timeline, INTERVAL)

    assert fetch.calls == 1


def test_the_run_owed_at_start_waits_for_a_pause_to_be_lifted(watched: Watched) -> None:
    watched.commit("imported", track())
    pause.write(watched.marker, pause.Pause("a bot challenge", "2026-11-23T00:00:00Z", None))
    timeline = Timeline(until=300)
    fetch = Counted()

    watched.watch(fetch, timeline).run(timeline, INTERVAL)

    assert fetch.calls == 0


def test_a_book_manifest_never_starts_a_download(watched: Watched) -> None:
    checkout = Checkout(watched.manifests)
    before = checkout.head()
    assert before is not None
    book = watched.manifests / "books" / "the-listener.json"
    book.parent.mkdir()
    book.write_text("{}\n")
    git(watched.root, "add", str(book))
    git(watched.root, "commit", "--quiet", "--message", "add a book")
    after = checkout.head()
    assert after is not None

    assert not checkout.touched(before, after)
    watched.commit("phone", track())
    assert checkout.touched(after, checkout.head() or "")


# --- Scenario: Earlier misses are left alone ----------------------------------


def test_only_the_new_song_is_searched_for(watched: Watched) -> None:
    watched.run.tools.answers_search_with(stdout=_search_empty())
    misses = [replace(track(n, f"USXX1600{n:04d}"), title=f"Missed {n}") for n in range(3)]
    watched.commit("phone", *misses)
    downloads = watched.downloads()
    downloads()
    assert len(watched.run.tools.searches) == 3
    assert len(watched.run.rows(watched.run.unmatched)) == 3

    fresh = replace(track(3, TOMORROW_ISRC), title="Tomorrow Never Knows")
    watched.commit("phone", *misses, fresh)
    downloads()

    searches = watched.run.tools.searches
    assert len(searches) == 4
    assert "Tomorrow Never Knows" in " ".join(searches[-1])


# --- Pre-mortem: a refusal pauses the watch, one pacer across runs ------------


def test_a_refused_run_pauses_the_watch_and_starts_no_other(watched: Watched) -> None:
    timeline = Timeline(until=600)
    fetch = Counted("Sign in to confirm you're not a bot (stopped at Smokestack Lightning)")
    timeline.at(1, lambda: watched.commit("phone", track()))
    timeline.at(200, lambda: watched.commit("phone", track(), track(1, TOMORROW_ISRC)))

    assert watched.watch(fetch, timeline).run(timeline, INTERVAL) is None

    paused = watched.paused()
    assert paused is not None and "Sign in to confirm" in paused.reason
    assert fetch.calls == 1


def test_a_held_lock_puts_the_run_off_to_the_next_interval(watched: Watched) -> None:
    timeline = Timeline(until=300)
    fetch = Counted(Busy("another deadwax run is already talking to YouTube"))
    timeline.at(1, lambda: watched.commit("phone", track()))

    assert watched.watch(fetch, timeline).run(timeline, INTERVAL) is None

    assert fetch.calls == 2


def test_download_switched_off_holds_the_owed_run_until_it_is_back_on(watched: Watched) -> None:
    timeline = Timeline(until=300)
    started: list[float] = []
    switch: dict[str, str | None] = {"reason": "download = false"}
    timeline.at(1, lambda: watched.commit("phone", track()))
    timeline.at(150, lambda: switch.update(reason=None))

    def fetch() -> str | None:
        started.append(timeline.clock())
        return None

    watched.watch(fetch, timeline, held=lambda: switch["reason"]).run(timeline, INTERVAL)

    assert len(started) == 1
    assert started[0] >= 150


def test_download_switched_off_mid_run_starts_no_further_song_and_owes_the_rest(
    watched: Watched, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DEADWAX_HOME", str(watched.root))
    config = watched.root / "deadwax.toml"
    watched.commit(
        "phone", requested(0, "Ani Kuni", "AniKuniVid1"), requested(1, "Plastic", "PlasticVid2")
    )

    def switch_off() -> None:
        config.write_text("[features]\ndownload = false\n")

    watched.server.before["startScan"] = switch_off
    downloads = watched.downloads(held=download_held)

    with pytest.raises(Held, match="download = false"):
        downloads()
    assert len(watched.run.tools.fetched_directly) == 1

    config.unlink()

    assert downloads() is None
    assert len(watched.run.tools.fetched_directly) == 2


def test_a_held_run_keeps_the_watch_going_and_the_rest_owed(watched: Watched) -> None:
    timeline = Timeline(until=300)
    fetch = Counted(Held("download = false"), None)
    timeline.at(1, lambda: watched.commit("phone", track()))

    assert watched.watch(fetch, timeline).run(timeline, INTERVAL) is None

    assert fetch.calls == 2


def test_download_switched_off_by_the_file_holds_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DEADWAX_HOME", str(tmp_path))
    assert download_held() is None
    (tmp_path / "deadwax.toml").write_text("[features]\ndownload = false\n")

    reason = download_held()

    assert reason is not None and "download = false" in reason


def test_a_new_run_keeps_the_gap_since_the_last_runs_video(watched: Watched) -> None:
    watched.commit("phone", requested(0, "Ani Kuni", "AniKuniVid1"))
    downloads = watched.downloads()
    downloads()
    watched.commit(
        "phone", requested(0, "Ani Kuni", "AniKuniVid1"), requested(1, "Plastic", "PlasticVid2")
    )
    downloads()

    first, second = watched.run.tools.video_fetches_at
    assert second - first >= SECONDS_BETWEEN_VIDEO_FETCHES


# --- Scenario: Scans coalesce (#76) -------------------------------------------


def held_scans(watched: Watched, timeline: Timeline) -> Scans:
    """Scans on the watch's own clock, against a server whose scans run until ended."""
    watched.server.holds_scans = True
    return Scans(
        Subsonic(Credentials(URL, OWNER, PASSWORD), watched.server),
        clock=timeline.clock,
        sleep=timeline.wait,
    )


def three_requested() -> tuple[Track, ...]:
    return (
        requested(0, "Ani Kuni", "AniKuniVid1"),
        requested(1, "Plastic", "PlasticVid2"),
        requested(2, "Kalinka", "KalinkaVid3"),
    )


def test_three_songs_landing_during_a_scan_ask_for_exactly_one_more_after_it(
    watched: Watched,
) -> None:
    timeline = Timeline(until=600)
    scans = held_scans(watched, timeline)
    watched.server.scanning = True
    asked_at: list[float] = []
    fetched_at_ask: list[int] = []

    def asked() -> None:
        asked_at.append(timeline.now)
        fetched_at_ask.append(len(watched.run.tools.fetched_directly))
        watched.server.before["startScan"] = asked

    watched.server.before["startScan"] = asked
    timeline.at(1, lambda: watched.commit("phone", *three_requested()))
    timeline.at(300, lambda: setattr(watched.server, "scanning", False))
    watch = watched.watch(watched.downloads(scans=scans), timeline, each_look=scans.settle)

    assert watch.run(timeline, INTERVAL) is None

    assert fetched_at_ask == [3]
    assert asked_at[0] >= 300
    assert watched.server.scans_started == 1


# --- Scenario: YouTube refuses (#76) ------------------------------------------


def refusing(watched: Watched, route: str, signature: str) -> Track:
    """A row YouTube refuses on ``route`` with ``signature``, in the tools' own words."""
    said = f"ERROR: [youtube] {signature}. Use --cookies for the authentication"
    if route == "search":
        watched.run.tools.answers_search_with(stderr=said)
        return replace(track(), requested=True)
    watched.run.tools.direct["PlasticVid2"] = Download(said, 1, None)
    return requested(1, "Plastic", "PlasticVid2")


@pytest.mark.parametrize("route", ["search", "direct"])
@pytest.mark.parametrize("signature", ytdlp.BLOCK_SIGNATURES)
def test_every_refusal_the_runner_reads_pauses_the_watch_naming_it(
    watched: Watched, route: str, signature: str
) -> None:
    """Pre-mortem: the classes are the runner's own, imported, so none can drift apart."""
    timeline = Timeline(until=1000)
    scans = held_scans(watched, timeline)
    refused = refusing(watched, route, signature)
    before: dict[str, bytes] = {}

    def request() -> None:
        path = watched.commit("phone", requested(0, "Ani Kuni", "AniKuniVid1"), refused)
        before[path.name] = path.read_bytes()

    timeline.at(1, request)
    # The song that landed is owed a scan the server is too busy to start.
    timeline.at(1, lambda: setattr(watched.server, "scanning", True))
    timeline.at(400, lambda: setattr(watched.server, "scanning", False))
    # Another request after the refusal: nothing may fetch it.
    timeline.at(200, lambda: watched.commit("later", requested(0, "Kalinka", "KalinkaVid3")))
    fetch = Counted()
    downloads = watched.downloads(scans=scans)

    def counted() -> str | Capped | None:
        fetch()
        return downloads()

    watch = watched.watch(counted, timeline, each_look=scans.settle)
    serve(watch, scans, timeline, INTERVAL)

    paused = watched.paused()
    assert paused is not None and signature in paused.reason.lower()
    assert fetch.calls == 1
    assert "KalinkaVid3" not in str(watched.run.tools.calls)
    assert {name: (watched.manifests / name).read_bytes() for name in before} == before
    # Not dropped on the way out: asked once the running scan ended.
    assert watched.server.scans_started == 1
    assert timeline.now >= 400


def test_an_error_ending_the_watch_still_asks_for_the_owed_scan(watched: Watched) -> None:
    timeline = Timeline(until=1000)
    scans = held_scans(watched, timeline)
    watched.server.scanning = True
    scans.want()
    timeline.at(1, lambda: watched.commit("phone", track()))
    timeline.at(100, lambda: setattr(watched.server, "scanning", False))
    watch = watched.watch(Counted(RuntimeError("disk full")), timeline)

    with pytest.raises(RuntimeError, match="disk full"):
        serve(watch, scans, timeline, INTERVAL)

    assert watched.server.scans_started == 1
    # Before the process exits, so no restart policy can loop against YouTube.
    paused = watched.paused()
    assert paused is not None and "disk full" in paused.reason


# --- Scenario: A refused watch stays paused until the owner resumes it (#127) -


def test_a_bot_challenge_pauses_instead_of_exiting(watched: Watched) -> None:
    timeline = Timeline(until=1000)
    refused = refusing(watched, "direct", "Sign in to confirm you're not a bot")
    timeline.at(1, lambda: watched.commit("phone", refused))
    # Requests after the refusal: the watch is still looking, and fetches none.
    timeline.at(200, lambda: watched.commit("later", requested(0, "Kalinka", "KalinkaVid3")))
    timeline.at(
        500,
        lambda: watched.commit(
            "later", requested(0, "Kalinka", "KalinkaVid3"), requested(1, "Ani Kuni", "AniKuniVid1")
        ),
    )
    looks: list[float] = []
    watch = watched.watch(
        watched.downloads(), timeline, each_look=lambda: looks.append(timeline.now)
    )

    assert watch.run(timeline, INTERVAL) is None

    paused = watched.paused()
    assert paused is not None
    assert "bot challenge" in paused.reason
    assert paused.at.endswith("+00:00")
    assert paused.head is not None and len(paused.head) == 40
    assert len(watched.run.tools.fetched_directly) == 1
    assert "KalinkaVid3" not in str(watched.run.tools.calls)
    # Still running to the end of the timeline, a look every interval.
    assert looks[-1] >= 1000 - INTERVAL


def test_a_restarted_watch_starts_paused_and_says_why(
    watched: Watched, caplog: pytest.LogCaptureFixture
) -> None:
    pause.write(watched.marker, pause.Pause.now("YouTube asked to sign in", None))
    timeline = Timeline(until=600)
    fetch = Counted()
    timeline.at(1, lambda: watched.commit("phone", track()))

    assert watched.watch(fetch, timeline).run(timeline, INTERVAL) is None

    assert fetch.calls == 0
    said = [r.getMessage() for r in caplog.records if "paused since" in r.getMessage()]
    assert said and all("YouTube asked to sign in" in line for line in said)
    # Once per interval, not once per look of a busier loop.
    assert len(said) == pytest.approx(600 / INTERVAL, abs=1)


def test_removing_the_marker_starts_the_run_the_pause_cut_short(watched: Watched) -> None:
    pause.write(watched.marker, pause.Pause.now("YouTube asked to sign in", None))
    timeline = Timeline(until=600)
    started: list[float] = []
    timeline.at(1, lambda: watched.commit("phone", track()))
    timeline.at(300, lambda: pause.clear(watched.marker))

    def fetch() -> str | None:
        started.append(timeline.clock())
        return None

    watched.watch(fetch, timeline).run(timeline, INTERVAL)

    assert len(started) == 1
    assert started[0] >= 300


def test_a_pause_the_disk_refuses_still_holds_for_the_life_of_the_watch(
    watched: Watched, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def refused(marker: Path, held: pause.Pause) -> None:
        raise pause.PauseError(f"the pause marker {marker} could not be written: disk full")

    monkeypatch.setattr(pause, "write", refused)
    timeline = Timeline(until=600)
    fetch = Counted("Sign in to confirm you're not a bot")
    timeline.at(1, lambda: watched.commit("phone", track()))
    timeline.at(200, lambda: watched.commit("phone", track(), track(1, TOMORROW_ISRC)))

    watched.watch(fetch, timeline).run(timeline, INTERVAL)

    assert fetch.calls == 1
    assert any("could not be written" in r.getMessage() for r in caplog.records)


def with_credentials(watched: Watched) -> None:
    with watched.run.env_file.open("a", encoding="utf-8") as env:
        env.write(f"NAVIDROME_URL={URL}\nNAVIDROME_USER={OWNER}\nNAVIDROME_PASSWORD={PASSWORD}\n")


def test_a_watch_that_could_not_pause_itself_does_not_start(
    watched: Watched, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("DEADWAX_HOME", str(watched.root))
    with_credentials(watched)
    watched.commit("phone", track())
    watched.marker.parent.parent.mkdir(parents=True, exist_ok=True)
    watched.marker.parent.write_text("not a directory", encoding="utf-8")

    assert main(watched.argv("--watch")[1:]) == EXIT_FAILURE

    assert any("cannot hold the pause marker" in r.getMessage() for r in caplog.records)
    assert watched.run.tools.calls == []


def test_a_stop_signal_ends_a_paused_watch_with_success_and_keeps_the_marker(
    watched: Watched, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("DEADWAX_HOME", str(watched.root))
    with_credentials(watched)
    watched.commit("phone", requested(0, "Ani Kuni", "AniKuniVid1"))
    pause.write(watched.marker, pause.Pause.now("YouTube asked to sign in", None))

    # Its ffmpeg probe is not what this asks about, and a paused watch tags nothing.
    def no_tagger(*args: object, **kwargs: object) -> None:
        return None

    monkeypatch.setattr("deadwax.library.cli.Tagger", no_tagger)
    signalled = threading.Timer(0.5, os.kill, (os.getpid(), signal.SIGTERM))
    signalled.start()
    try:
        code = main(watched.argv("--watch", "--interval", "0.1", "--settle", "0")[1:])
    finally:
        signalled.cancel()

    assert code == EXIT_OK
    assert watched.paused() is not None
    assert watched.run.tools.calls == []
    assert any("stopped, paused" in r.getMessage() for r in caplog.records)


# --- Scenario: Another run holds the YouTube lock (#76) -----------------------


def test_a_lock_another_run_holds_puts_the_request_off_and_asks_youtube_nothing(
    watched: Watched, caplog: pytest.LogCaptureFixture
) -> None:
    timeline = Timeline(until=600)
    loop = ExitStack()
    loop.enter_context(pacing.one_client(watched.run.library))
    asked_while_held: list[int] = []

    def loop_ends() -> None:
        asked_while_held.append(len(watched.run.tools.calls))
        loop.close()

    timeline.at(1, lambda: watched.commit("phone", requested(0, "Ani Kuni", "AniKuniVid1")))
    timeline.at(100, loop_ends)

    with loop:
        assert watched.watch(watched.downloads(), timeline).run(timeline, INTERVAL) is None

    assert asked_while_held == [0]
    assert len(watched.run.tools.fetched_directly) == 1
    assert any("already talking to YouTube" in r.getMessage() for r in caplog.records)


# --- The command line ----------------------------------------------------------


@pytest.mark.parametrize(
    ("extra", "said"),
    [
        (("--retry-unmatched",), "--watch does not take --retry-unmatched"),
        (("--cookie-file", "cookies.txt"), "--watch does not take --cookie-file"),
        (("--artwork",), "--watch does not take --artwork"),
        (("--interval", "0"), "--interval must be above 0"),
        (("--limit", "0"), "--watch is always capped"),
    ],
)
def test_watch_refuses_what_an_unattended_run_must_not_do(
    watched: Watched, extra: tuple[str, ...], said: str, caplog: pytest.LogCaptureFixture
) -> None:
    # Credentials that load, so the refusal is the only thing that can stop it.
    with watched.run.env_file.open("a", encoding="utf-8") as env:
        env.write(f"NAVIDROME_URL={URL}\nNAVIDROME_USER={OWNER}\nNAVIDROME_PASSWORD={PASSWORD}\n")

    assert main(watched.argv("--watch", *extra)[1:]) == EXIT_FAILURE

    assert any(said in record.getMessage() for record in caplog.records)
    assert watched.run.tools.calls == []


def test_a_selection_that_stopped_matching_refuses_the_run(watched: Watched) -> None:
    downloads = watched.downloads()
    watched.commit("phone", track())
    watched.run.given_selection("gone-from-the-checkout")

    assert downloads() == UNLISTABLE
    assert watched.run.tools.calls == []


def test_a_ban_that_stopped_reading_refuses_the_run(watched: Watched) -> None:
    downloads = watched.downloads()
    watched.commit("phone", track())
    watched.run.banned.write_text('not,a,ban\n"unterminated\n', encoding="utf-8")

    assert downloads() == UNBANNABLE
    assert watched.run.tools.calls == []


def test_watch_refuses_to_start_without_navidrome_credentials(watched: Watched) -> None:
    """The scan is part of making the song playable: no server, no watch."""
    assert main(watched.argv("--watch")[1:]) == EXIT_FAILURE


def _search_empty() -> str:
    return tool_output(YTDLP_FIXTURES, SEARCH_EMPTY)


# --- Scenario: Only the owner lifts a pause (#143) ----------------------------


def an_old_pause(watched: Watched, hours: float = 7) -> None:
    at = datetime.now(UTC) - timedelta(hours=hours)
    held = pause.Pause("YouTube asked to sign in", at.isoformat(timespec="seconds"), None)
    pause.write(watched.marker, held)


def test_the_owner_resumes_a_paused_watch_whose_head_never_moved(
    watched: Watched, caplog: pytest.LogCaptureFixture
) -> None:
    watched.commit("phone", track())
    an_old_pause(watched)
    timeline = Timeline(until=900)
    started: list[float] = []
    resumed: list[int] = []
    timeline.at(300, lambda: resumed.append(main(["acquire", "--resume"])))

    def fetch() -> str | None:
        started.append(timeline.clock())
        return None

    watched.watch(fetch, timeline).run(timeline, INTERVAL)

    assert resumed == [EXIT_OK]
    assert watched.paused() is None
    assert any(
        "lifted the pause" in r.getMessage() and "YouTube asked to sign in" in r.getMessage()
        for r in caplog.records
    )
    log = (watched.root / pause.RESUMES).read_text(encoding="utf-8").splitlines()
    assert len(log) == 1
    assert len(started) == 1
    assert 300 <= started[0] <= 300 + INTERVAL


def test_a_young_pause_is_not_resumed_without_force(
    watched: Watched, caplog: pytest.LogCaptureFixture
) -> None:
    an_old_pause(watched, hours=1)

    assert main(["acquire", "--resume"]) == EXIT_FAILURE
    assert watched.paused() is not None
    assert any("--force" in r.getMessage() for r in caplog.records)

    assert main(["acquire", "--resume", "--force"]) == EXIT_OK
    assert watched.paused() is None


def test_resume_without_a_pause_says_so_and_succeeds(
    watched: Watched, caplog: pytest.LogCaptureFixture
) -> None:
    assert main(["acquire", "--resume"]) == EXIT_OK

    assert any("not paused" in r.getMessage() for r in caplog.records)
    assert not (watched.root / pause.RESUMES).exists()


@pytest.mark.parametrize("extra", [("--download",), ("--watch",)])
def test_resume_is_a_run_of_its_own(watched: Watched, extra: tuple[str, ...]) -> None:
    an_old_pause(watched)

    assert main(watched.argv("--resume", *extra)[1:]) == EXIT_FAILURE
    assert watched.paused() is not None
    assert watched.run.tools.calls == []


@pytest.mark.parametrize("extra", [(), ("--artwork",), ("--check-versions",)])
def test_a_manual_download_honours_the_pause(
    watched: Watched, extra: tuple[str, ...], caplog: pytest.LogCaptureFixture
) -> None:
    watched.commit("phone", requested(0, "Ani Kuni", "AniKuniVid1"))
    an_old_pause(watched)

    assert main(watched.argv("--download", *extra)[1:]) == EXIT_FAILURE

    assert watched.run.tools.calls == []
    assert watched.run.images.asked == []
    assert any("--resume" in r.getMessage() for r in caplog.records)
    assert watched.paused() is not None


def test_a_manual_download_fetches_once_the_pause_is_lifted(watched: Watched) -> None:
    watched.commit("phone", requested(0, "Ani Kuni", "AniKuniVid1"))
    an_old_pause(watched)
    assert main(["acquire", "--resume"]) == EXIT_OK

    assert main(watched.argv("--download")[1:]) == EXIT_OK

    assert len(watched.run.tools.fetched_directly) == 1


# --- #147: an imported backlog drains on its own ------------------------------


def test_a_backlog_past_the_cap_drains_with_no_further_commit(watched: Watched) -> None:
    songs = [requested(n, f"Song {n}", f"Video{n:06d}") for n in range(5)]
    timeline = Timeline(until=2000)
    timeline.at(1, lambda: watched.commit("imported", *songs))
    heads: list[str] = []
    watch = watched.watch(
        watched.downloads(limit=2),
        timeline,
        each_look=lambda: heads.append(git(watched.root, "rev-parse", "HEAD")),
    )

    assert watch.run(timeline, INTERVAL) is None

    assert len(watched.run.tools.fetched_directly) == 5
    assert len(set(heads[1:])) == 1, "no commit after the import's started a run"
    assert watched.paused() is None


def test_drained_runs_keep_the_pacers_gap_between_them(watched: Watched) -> None:
    watched.commit("imported", *(requested(n, f"Song {n}", f"Video{n:06d}") for n in range(3)))
    downloads = watched.downloads(limit=1)

    assert downloads() == Capped(2)
    assert downloads() == Capped(1)
    assert downloads() is None

    gaps = [b - a for a, b in pairwise(watched.run.tools.video_fetches_at)]
    assert len(gaps) == 2
    assert all(gap >= SECONDS_BETWEEN_VIDEO_FETCHES for gap in gaps)


def test_a_capped_run_starts_the_next_and_a_refusal_still_pauses_the_drain(
    watched: Watched,
) -> None:
    timeline = Timeline(until=1000)
    fetch = Counted(Capped(4), Capped(2), "Sign in to confirm you're not a bot")
    timeline.at(1, lambda: watched.commit("imported", track()))

    assert watched.watch(fetch, timeline).run(timeline, INTERVAL) is None

    assert fetch.calls == 3
    paused = watched.paused()
    assert paused is not None and "Sign in to confirm" in paused.reason


def test_a_drain_whose_backlog_does_not_shrink_stops_until_the_next_commit(
    watched: Watched,
) -> None:
    timeline = Timeline(until=2000)
    fetch = Counted(Capped(4), Capped(4))
    seen: list[int] = []
    timeline.at(1, lambda: watched.commit("imported", track()))
    timeline.at(1000, lambda: seen.append(fetch.calls))
    timeline.at(1001, lambda: watched.commit("imported", track(), track(1)))

    assert watched.watch(fetch, timeline).run(timeline, INTERVAL) is None

    assert seen == [2], "a run leaving as much as the last one ends the drain"
    assert fetch.calls == 3, "the next commit starts a run again"
    assert watched.paused() is None


def test_rows_that_spend_a_slot_every_run_do_not_hold_the_watch_in_a_loop(
    watched: Watched,
) -> None:
    """A row with no duration is reported every run and never settled (#147 review)."""
    timeline = Timeline(until=5000)
    downloads = Counted()
    real = watched.downloads(limit=1)

    def counted() -> str | Capped | None:
        downloads()
        return real()

    timeline.at(1, lambda: watched.commit("imported", track(0, duration_ms=None), track(1)))

    assert watched.watch(counted, timeline).run(timeline, INTERVAL) is None

    assert downloads.calls == 2
    assert watched.run.tools.fetched_directly == []
