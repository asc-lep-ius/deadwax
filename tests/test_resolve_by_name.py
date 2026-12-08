"""Rung 5: an artist found in MusicBrainz by name, for a song with no recording MBID (#230).

The search answers are invented, shaped as MusicBrainz's artist search and
artist lookup answer; every second of rate limiting is spent on the fake clock.
"""

from __future__ import annotations

import itertools
import logging
import subprocess
from dataclasses import replace
from typing import TYPE_CHECKING

from conftest import (
    TEST_CONTACT,
    FakeClock,
    RecordedMusicBrainz,
    ResolveRun,
    artist_query,
    built,
    mb_recorded,
)

from deadwax.command import EXIT_FAILURE, EXIT_OK
from deadwax.library import identity
from deadwax.library.recordings import credits
from deadwax.resolve import by_name, cli, genres
from deadwax.resolve.cache import Cache
from deadwax.resolve.genres import ArtistSongs, Choice, Source
from deadwax.resolve.musicbrainz import (
    MIN_REQUEST_INTERVAL_SECONDS,
    Genre,
    MusicBrainzClient,
    RateLimiter,
    RecordingGenres,
    escape,
)
from deadwax.snapshot import manifest
from deadwax.snapshot.jsonread import read_objects
from deadwax.snapshot.manifest import Manifest, Track
from deadwax.snapshot.transport import SpotifyHTTPError

if TYPE_CHECKING:
    from collections.abc import Mapping
    from pathlib import Path

    import pytest

    from deadwax.snapshot.jsonread import JsonObject

VELVET = "Velvet Harbour"
VELVET_MBID = "a1a1a1a1-0000-4000-8000-000000000001"
TIDEWATER = "MC Tidewater"
OKAFOR_MBID = "a1a1a1a1-0000-4000-8000-000000000003"
NORTHLIGHT = "Northlight"
#: The one of Northlight's candidates the recorded title search credits on "Salt Lanterns".
NORTHLIGHT_MBID = "b2b2b2b2-0000-4000-8000-000000000001"


def song(position: int, *artists: str, title: str = "Salt Lanterns") -> Track:
    """A row with no ISRC and no MBID, as a YouTube import writes one."""
    return Track(
        position=position,
        isrc=None,
        spotify_id=None,
        title=title,
        artists=artists,
        album=None,
        album_artist=None,
        duration_ms=200_000 + position * 1000,
        added_at=None,
        musicbrainz_recording_id=None,
    )


def given(run: ResolveRun, *tracks: Track, stem: str = "pasted") -> Path:
    path = run.path(stem)
    manifest.write(path, Manifest(stem, None, "listener", None, tracks))
    return path


def chosen(run: ResolveRun, track: Track) -> Choice | None:
    paths = sorted(run.manifests.glob("*.json"))
    key = identity.key_for(track)
    assert key is not None
    with Cache.open(run.cache) as cache:
        others = ArtistSongs(credits(paths))
        return genres.choose(
            cache, track.musicbrainz_recording_id, track.isrc, others=others, key=key
        )


def velvet(api: RecordedMusicBrainz) -> None:
    api.answer_artist_search(VELVET, mb_recorded("artist_search_velvet_harbour"))
    api.answer_with(VELVET_MBID, mb_recorded("artist_velvet_harbour"))


def lookups(api: RecordedMusicBrainz) -> list[str]:
    """The path of every artist request sent: ``artist`` for a search, else the MBID."""
    return [
        request.url.split("/ws/2/", 1)[1].split("?", 1)[0]
        for request in api.sent
        if "/ws/2/artist" in request.url
    ]


# --- Scenario: an artist found unambiguously by name --------------------------


def test_a_song_with_no_mbid_takes_the_genres_of_the_one_artist_of_its_name(
    resolve_run: ResolveRun,
) -> None:
    velvet(resolve_run.api)
    track = song(0, VELVET)
    given(resolve_run, track)

    assert resolve_run("--genres") == EXIT_OK

    assert chosen(resolve_run, track) == Choice(Source.ARTIST_BY_NAME, ("harbour pop",))
    assert lookups(resolve_run.api) == ["artist", f"artist/{VELVET_MBID}"]


def test_the_name_is_answered_from_the_cache_on_the_next_run(resolve_run: ResolveRun) -> None:
    velvet(resolve_run.api)
    given(resolve_run, song(0, VELVET))
    resolve_run("--genres")
    sent = len(resolve_run.api.sent)

    assert resolve_run("--genres") == EXIT_OK

    assert len(resolve_run.api.sent) == sent


def test_a_genre_of_one_vote_of_the_artist_of_the_name_comes_last(
    resolve_run: ResolveRun,
) -> None:
    """Rung 8 (#231): nothing else answers, so the single opinion is taken, from the last rung."""
    resolve_run.api.answer_artist_search(VELVET, mb_recorded("artist_search_velvet_harbour"))
    resolve_run.api.answer_with(
        VELVET_MBID, {"id": VELVET_MBID, "genres": [{"name": "brine wave", "count": 1}]}
    )
    track = song(0, VELVET)
    given(resolve_run, track)

    resolve_run("--genres")

    assert chosen(resolve_run, track) == Choice(Source.ARTIST_BY_NAME_FEW_VOTES, ("brine wave",))


def test_the_artists_other_songs_rank_above_the_artist_of_the_name(tmp_path: Path) -> None:
    track = song(0, VELVET)
    sibling = replace(song(1, VELVET, title="Low Tide Choir"), isrc="ZZX0Q2600031")
    manifests = tmp_path / "manifests"
    manifests.mkdir()
    path = manifests / "pasted.json"
    manifest.write(path, Manifest("pasted", None, "listener", None, (track, sibling)))
    with Cache.open(tmp_path / "mb.sqlite") as cache:
        cache.put_export_genres({"ZZX0Q2600031": ("tidal hum",)})
        cache.put_artist_name("velvet harbour", VELVET_MBID, (Genre("harbour pop", 5),))
        key = identity.key_for(track)
        assert key is not None
        choice = genres.choose(cache, None, None, others=ArtistSongs(credits([path])), key=key)

    assert choice == Choice(Source.ARTIST_SONGS, ("tidal hum",))


def test_a_song_the_artists_other_songs_answer_is_never_searched_for(
    resolve_run: ResolveRun,
) -> None:
    given(resolve_run, song(0, VELVET))
    sibling = replace(song(1, VELVET, title="Low Tide Choir"), isrc="ZZX0Q2600031")
    given(resolve_run, sibling, stem="exported")
    with Cache.open(resolve_run.cache) as cache:
        cache.put_export_genres({"ZZX0Q2600031": ("tidal hum",)})

    resolve_run("--genres")

    assert resolve_run.api.artist_searches == []


# --- Scenario: an alias counts as the name ------------------------------------


def test_an_artist_whose_alias_is_the_name_is_accepted(
    musicbrainz_api: RecordedMusicBrainz, mb_clock: FakeClock, tmp_path: Path
) -> None:
    musicbrainz_api.answer_artist_search(TIDEWATER, mb_recorded("artist_search_mc_tidewater"))
    musicbrainz_api.answer_with(OKAFOR_MBID, {"id": OKAFOR_MBID, "genres": []})

    with Cache.open(tmp_path / "mb.sqlite") as cache:
        done = by_name.fetch(
            {"mc tidewater": by_name.Name(TIDEWATER)},
            client=client(musicbrainz_api, mb_clock),
            cache=cache,
        )
        found = cache.artist_by_name("mc tidewater")

    assert done.accepted == (by_name.Accepted(TIDEWATER, OKAFOR_MBID),)
    assert found is not None
    assert found.artist_mbid == OKAFOR_MBID


def test_a_hit_sharing_only_a_word_of_the_name_is_no_candidate() -> None:
    hits = MusicBrainzClient(
        TEST_CONTACT, _Answering(mb_recorded("artist_search_velvet_harbour"))
    ).search_artists(VELVET)

    assert [hit.mbid for hit in by_name.matching("velvet harbour", hits)] == [VELVET_MBID]


# --- several candidates, or none ----------------------------------------------


def shared(
    api: RecordedMusicBrainz, title: str = "Salt Lanterns", answer: JsonObject | None = None
) -> None:
    """Northlight's three candidates, and a title search for ``title`` answered as recorded."""
    api.answer_artist_search(NORTHLIGHT, mb_recorded("artist_search_northlight"))
    recorded = mb_recorded("title_search_northlight") if answer is None else answer
    api.answer_search(title_query(NORTHLIGHT, title), recorded)


def title_query(name: str, *titles: str) -> str:
    either = " OR ".join(f'recording:"{escape(title)}"' for title in titles)
    return f'artist:"{escape(name)}" AND ({either})'


def paths(api: RecordedMusicBrainz) -> list[str]:
    """The path of every request sent: ``artist`` or ``recording`` for a search, else with an id."""
    return [request.url.split("/ws/2/", 1)[1].split("?", 1)[0] for request in api.sent]


def test_a_shared_name_is_settled_by_the_one_artist_credited_on_a_title(
    resolve_run: ResolveRun, caplog: pytest.LogCaptureFixture
) -> None:
    shared(resolve_run.api)
    resolve_run.api.answer_with(
        NORTHLIGHT_MBID, {"id": NORTHLIGHT_MBID, "genres": [{"name": "polar hum", "count": 3}]}
    )
    track = song(0, NORTHLIGHT)
    given(resolve_run, track)
    caplog.set_level(logging.INFO)

    assert resolve_run("--genres") == EXIT_OK

    assert chosen(resolve_run, track) == Choice(Source.ARTIST_BY_NAME, ("polar hum",))
    assert paths(resolve_run.api) == ["artist", "recording", f"artist/{NORTHLIGHT_MBID}"]
    assert "1 shared by several artists and settled by a title" in caplog.text
    assert f"  {NORTHLIGHT} — {NORTHLIGHT_MBID}, credited on 'Salt Lanterns'" in caplog.text


def test_a_shared_name_no_title_of_the_librarys_settles_is_unmatched_and_not_asked_again(
    resolve_run: ResolveRun, caplog: pytest.LogCaptureFixture
) -> None:
    """The search answers recordings, but none of them is titled as the library's song."""
    shared(resolve_run.api, "Ember Road")
    track = song(0, NORTHLIGHT, title="Ember Road")
    given(resolve_run, track)
    caplog.set_level(logging.INFO)

    resolve_run("--genres")
    sent = len(resolve_run.api.sent)
    resolve_run("--genres")

    assert chosen(resolve_run, track) is None
    assert paths(resolve_run.api) == ["artist", "recording"]
    assert len(resolve_run.api.sent) == sent
    assert "0 shared by several artists and settled by a title, 1 unmatched" in caplog.text
    with Cache.open(resolve_run.cache) as cache:
        found = cache.artist_by_name("northlight")
    assert found is not None
    assert found.artist_mbid is None


def test_a_shared_name_whose_title_credits_two_of_its_artists_is_unmatched(
    resolve_run: ResolveRun, caplog: pytest.LogCaptureFixture
) -> None:
    answer = mb_recorded("title_search_northlight")
    second = read_objects(answer, "recordings")[1]
    second["title"] = "Salt Lanterns"
    shared(resolve_run.api, answer=answer)
    track = song(0, NORTHLIGHT)
    given(resolve_run, track)
    caplog.set_level(logging.INFO)

    resolve_run("--genres")
    sent = len(resolve_run.api.sent)
    resolve_run("--genres")

    assert chosen(resolve_run, track) is None
    assert paths(resolve_run.api) == ["artist", "recording"]
    assert len(resolve_run.api.sent) == sent
    assert "1 unmatched" in caplog.text


def test_a_title_credited_only_to_an_artist_outside_the_candidates_settles_nothing(
    musicbrainz_api: RecordedMusicBrainz, mb_clock: FakeClock, tmp_path: Path
) -> None:
    answer = mb_recorded("title_search_northlight")
    recordings = answer["recordings"]
    assert isinstance(recordings, list)
    answer["recordings"] = recordings[2:]
    shared(musicbrainz_api, answer=answer)

    with Cache.open(tmp_path / "mb.sqlite") as cache:
        done = by_name.fetch(
            {"northlight": by_name.Name(NORTHLIGHT, ("Salt Lanterns",))},
            client=client(musicbrainz_api, mb_clock),
            cache=cache,
        )

    assert done.settled == ()
    assert done.unmatched == 1


def test_a_shared_name_with_no_title_to_search_is_unmatched_without_a_title_search(
    musicbrainz_api: RecordedMusicBrainz, mb_clock: FakeClock, tmp_path: Path
) -> None:
    shared(musicbrainz_api)

    with Cache.open(tmp_path / "mb.sqlite") as cache:
        done = by_name.fetch(
            {"northlight": by_name.Name(NORTHLIGHT)},
            client=client(musicbrainz_api, mb_clock),
            cache=cache,
        )

    assert done.unmatched == 1
    assert paths(musicbrainz_api) == ["artist"]


def test_the_title_search_names_up_to_three_of_the_librarys_titles_by_key(
    resolve_run: ResolveRun,
) -> None:
    tracks = [
        song(position, NORTHLIGHT, title=title)
        for position, title in enumerate(
            ("Salt Lanterns", "Ember Road", "ember road ", "Pale Signal", "Quiet Ferry")
        )
    ]
    path = given(resolve_run, *tracks)
    index = credits([path])
    by_key = sorted(index.by_artist["northlight"])
    expected: dict[str, str] = {}
    for key in by_key:
        title = (index.songs[key].title or "").strip()
        expected.setdefault(title.casefold(), title)
    with Cache.open(resolve_run.cache) as cache:
        names = by_name.names_in([path], cache)

    assert names["northlight"] == by_name.Name(NORTHLIGHT, tuple(expected.values())[:3])


def test_a_name_no_artist_holds_is_counted_unmatched_and_not_asked_again(
    resolve_run: ResolveRun, caplog: pytest.LogCaptureFixture
) -> None:
    given(resolve_run, song(0, "Nobody Of This Name"))
    caplog.set_level(logging.INFO)

    resolve_run("--genres")
    resolve_run("--genres")

    assert len(resolve_run.api.artist_searches) == 1
    assert (
        "0 accepted on their one candidate, 0 shared by several artists and settled by "
        "a title, 1 unmatched"
    ) in caplog.text


# --- Scenario: a song that has a recording MBID is never looked up by name -----


def test_a_song_with_a_recording_mbid_is_never_searched_for_by_name(
    resolve_run: ResolveRun,
) -> None:
    recording = "00000000-0000-4000-8000-000000000077"
    resolve_run.api.answer_with(recording, {"genres": [], "artist-credit": []})
    track = replace(song(0, VELVET), musicbrainz_recording_id=recording)
    given(resolve_run, track)
    velvet(resolve_run.api)

    assert resolve_run("--genres") == EXIT_OK

    assert resolve_run.api.artist_searches == []


def test_a_cached_artist_of_the_name_never_answers_for_a_song_with_a_recording(
    tmp_path: Path,
) -> None:
    recording = "00000000-0000-4000-8000-000000000077"
    track = replace(song(0, VELVET), musicbrainz_recording_id=recording)
    path = tmp_path / "pasted.json"
    manifest.write(path, Manifest("pasted", None, "listener", None, (track,)))
    with Cache.open(tmp_path / "mb.sqlite") as cache:
        cache.put_genres(recording, genres_answer())
        cache.put_artist_name("velvet harbour", VELVET_MBID, (Genre("harbour pop", 5),))
        key = identity.key_for(track)
        assert key is not None
        choice = genres.choose(cache, recording, None, others=ArtistSongs(credits([path])), key=key)

    assert choice == Choice(Source.ARTIST_FEW_VOTES, ())


def genres_answer() -> RecordingGenres:
    return RecordingGenres()


# --- only the first artist ----------------------------------------------------


def test_only_the_first_credited_artist_is_searched_for(resolve_run: ResolveRun) -> None:
    given(resolve_run, song(0, VELVET, NORTHLIGHT))
    velvet(resolve_run.api)

    resolve_run("--genres")

    assert resolve_run.api.artist_searches == [artist_query(VELVET)]


def test_only_the_first_credited_artist_is_settled_by_a_title(resolve_run: ResolveRun) -> None:
    """A shared first artist is settled under its own name; the second is never asked."""
    shared(resolve_run.api)
    given(resolve_run, song(0, NORTHLIGHT, VELVET))
    velvet(resolve_run.api)

    resolve_run("--genres")

    assert resolve_run.api.searches == [
        artist_query(NORTHLIGHT),
        title_query(NORTHLIGHT, "Salt Lanterns"),
    ]


# --- Scenario: a name with query punctuation is searched safely ---------------


def test_a_name_with_query_punctuation_is_sent_as_a_literal(
    musicbrainz_api: RecordedMusicBrainz, mb_clock: FakeClock
) -> None:
    client(musicbrainz_api, mb_clock).search_artists('Ack/Bar: "Deep" + Tide')

    assert musicbrainz_api.artist_searches == [
        r'artist:"Ack\/Bar\: \"Deep\" \+ Tide" OR alias:"Ack\/Bar\: \"Deep\" \+ Tide"'
    ]


# --- the cost, the resumption and the limiter --------------------------------


def test_the_cost_is_said_before_the_first_search(
    resolve_run: ResolveRun, caplog: pytest.LogCaptureFixture
) -> None:
    given(resolve_run, song(0, VELVET), song(1, NORTHLIGHT), song(2, "Nobody Of This Name"))
    caplog.set_level(logging.INFO)
    sent_when_logged: list[int] = []

    class Counting(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            if record.getMessage().startswith("genres by artist name: 3 name(s)"):
                sent_when_logged.append(len(resolve_run.api.sent))

    handler = Counting()
    logging.getLogger("deadwax.resolve.by_name").addHandler(handler)
    try:
        resolve_run("--genres")
    finally:
        logging.getLogger("deadwax.resolve.by_name").removeHandler(handler)

    assert sent_when_logged == [0]
    assert "That is at most 9 request(s), about 9 s at one a second" in caplog.text


def test_a_pass_stopped_by_musicbrainz_resumes_with_the_names_left(
    resolve_run: ResolveRun,
) -> None:
    names = [f"Unheard Artist {number}" for number in range(4)]
    given(resolve_run, *(song(position, name) for position, name in enumerate(names)))
    resolve_run.api.fail_after(2, SpotifyHTTPError(500, "https://musicbrainz.org/", "broken"))

    assert resolve_run("--genres") == EXIT_FAILURE
    resolve_run.api.recover()
    before = len(resolve_run.api.artist_searches)

    assert resolve_run("--genres") == EXIT_OK

    assert before == 3
    assert resolve_run.api.artist_searches[before:] == [artist_query(name) for name in names[2:]]


def test_the_accepted_names_are_listed_with_their_artist(
    resolve_run: ResolveRun, caplog: pytest.LogCaptureFixture
) -> None:
    velvet(resolve_run.api)
    given(resolve_run, song(0, VELVET))
    caplog.set_level(logging.INFO)

    resolve_run("--genres")

    assert f"  {VELVET} — {VELVET_MBID}" in caplog.text


class _Shedding:
    """A transport answering 503 for the first ``sheds`` requests, stamping each on the clock."""

    def __init__(self, answers: Mapping[str, JsonObject], clock: FakeClock, sheds: int) -> None:
        self._answers = answers
        self._clock = clock
        self.sheds = sheds
        self.at: list[float] = []

    def request(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        form: Mapping[str, str] | None = None,
    ) -> JsonObject:
        self.at.append(self._clock())
        if self.sheds:
            self.sheds -= 1
            raise SpotifyHTTPError(503, url, "currently busy", 1.0)
        path = url.split("/ws/2/", 1)[1].split("?", 1)[0]
        return self._answers.get(path, {"count": 0, "artists": []})


def test_every_retry_of_a_shed_request_waits_its_turn_at_the_limiter(tmp_path: Path) -> None:
    clock = FakeClock()
    transport = _Shedding(
        {
            "artist": mb_recorded("artist_search_velvet_harbour"),
            f"artist/{VELVET_MBID}": mb_recorded("artist_velvet_harbour"),
        },
        clock,
        sheds=by_name.BUSY_RETRIES,
    )
    limiter = RateLimiter(sleep=clock.sleep, clock=clock)
    shedding = MusicBrainzClient(
        TEST_CONTACT, transport, limiter=limiter, busy_retries=by_name.BUSY_RETRIES
    )

    with Cache.open(tmp_path / "mb.sqlite") as cache:
        done = by_name.fetch(
            {"velvet harbour": by_name.Name(VELVET), "nobody": by_name.Name("Nobody")},
            client=shedding,
            cache=cache,
        )

    gaps = [later - earlier for earlier, later in itertools.pairwise(transport.at)]
    assert done.reason is None
    assert len(transport.at) == by_name.BUSY_RETRIES + 3
    assert all(gap >= MIN_REQUEST_INTERVAL_SECONDS for gap in gaps)


def test_a_shed_outlasting_the_retries_stops_the_pass_and_asks_nothing_more(
    tmp_path: Path,
) -> None:
    clock = FakeClock()
    transport = _Shedding({}, clock, sheds=by_name.BUSY_RETRIES + 1)
    limiter = RateLimiter(sleep=clock.sleep, clock=clock)
    shedding = MusicBrainzClient(
        TEST_CONTACT, transport, limiter=limiter, busy_retries=by_name.BUSY_RETRIES
    )

    with Cache.open(tmp_path / "mb.sqlite") as cache:
        done = by_name.fetch(
            {"a": by_name.Name("A"), "b": by_name.Name("B")}, client=shedding, cache=cache
        )
        assert cache.artist_by_name("a") is None

    assert done.reason is not None
    assert "503" in done.reason
    assert len(transport.at) == by_name.BUSY_RETRIES + 1


def test_the_pass_client_shares_the_limiter_and_its_transport_retries_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    built: list[dict[str, object]] = []

    def transport(**options: object) -> _Answering:
        built.append(options)
        return _Answering({})

    monkeypatch.setattr("deadwax.snapshot.transport.UrllibTransport", transport)
    clock = FakeClock()
    limiter = RateLimiter(sleep=clock.sleep, clock=clock)
    cli.name_client(TEST_CONTACT, limiter).search_artists("A")
    cli.name_client(TEST_CONTACT, limiter).search_artists("B")

    assert built == [{"max_retries": 0}, {"max_retries": 0}]
    assert clock.now == MIN_REQUEST_INTERVAL_SECONDS


def test_the_pass_client_waits_out_a_shed_request_itself(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = FakeClock()
    shedding = _Shedding({"artist": mb_recorded("artist_search_velvet_harbour")}, clock, sheds=1)
    monkeypatch.setattr("deadwax.snapshot.transport.UrllibTransport", built(shedding))
    limiter = RateLimiter(sleep=clock.sleep, clock=clock)

    hits = cli.name_client(TEST_CONTACT, limiter).search_artists(VELVET)

    assert VELVET_MBID in {hit.mbid for hit in hits}
    assert shedding.at == [0.0, 1.0]


def test_resolve_runs_the_name_pass_on_a_client_whose_every_retry_waits_its_turn(
    resolve_run: ResolveRun, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The pass is never run on the client whose transport resends outside the limiter."""
    shedding = _Shedding(
        {
            "artist": mb_recorded("artist_search_velvet_harbour"),
            f"artist/{VELVET_MBID}": mb_recorded("artist_velvet_harbour"),
        },
        resolve_run.clock,
        sheds=by_name.BUSY_RETRIES,
    )

    def transport(**options: object) -> _Shedding | RecordedMusicBrainz:
        return shedding if options == {"max_retries": 0} else resolve_run.api

    monkeypatch.setattr("deadwax.snapshot.transport.UrllibTransport", transport)
    track = song(0, VELVET)
    given(resolve_run, track)

    assert resolve_run("--genres") == EXIT_OK

    gaps = [later - earlier for earlier, later in itertools.pairwise(shedding.at)]
    assert chosen(resolve_run, track) == Choice(Source.ARTIST_BY_NAME, ("harbour pop",))
    assert len(shedding.at) == by_name.BUSY_RETRIES + 2
    assert all(gap >= MIN_REQUEST_INTERVAL_SECONDS for gap in gaps)
    assert resolve_run.api.artist_searches == []


# --- no manifest changes ------------------------------------------------------


def test_the_pass_changes_no_manifest_and_commits_nothing(resolve_run: ResolveRun) -> None:
    velvet(resolve_run.api)
    path = given(resolve_run, song(0, VELVET))
    subprocess.run(["git", "-C", str(resolve_run.root), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(resolve_run.root), "commit", "-qm", "seed"], check=True)
    before = path.read_bytes()
    head = _head(resolve_run)

    resolve_run("--genres")

    assert path.read_bytes() == before
    assert _head(resolve_run) == head


def _head(run: ResolveRun) -> str:
    return subprocess.run(
        ["git", "-C", str(run.root), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout


class _Answering:
    """A transport giving one answer to everything."""

    def __init__(self, answer: JsonObject) -> None:
        self._answer = answer

    def request(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        form: Mapping[str, str] | None = None,
    ) -> JsonObject:
        return self._answer


def client(api: RecordedMusicBrainz, clock: FakeClock) -> MusicBrainzClient:
    return MusicBrainzClient(TEST_CONTACT, api, limiter=RateLimiter(sleep=clock.sleep, clock=clock))
