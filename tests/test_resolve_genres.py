"""Genres from MusicBrainz, fetched by ``resolve --genres`` and chosen from the cache (#26).

Every answer is a recorded one from ``tests/fixtures/musicbrainz/`` and every
second of rate limiting is spent on the fake clock, as for the MBID lookups.
"""

from __future__ import annotations

import itertools
import json
import logging
import sqlite3
from contextlib import closing
from dataclasses import replace
from typing import TYPE_CHECKING, Any

import pytest
from conftest import (
    MASSIVE_ATTACK_MBID,
    TEARDROP_BARE_MBID,
    TEARDROP_MBID,
    TEST_CONTACT,
    FakeClock,
    RecordedMusicBrainz,
    ResolveRun,
    mb_recorded,
    service_unavailable,
)

from deadwax.command import EXIT_FAILURE, EXIT_OK
from deadwax.library import identity
from deadwax.library.recordings import credits
from deadwax.resolve import genres
from deadwax.resolve.cache import Cache
from deadwax.resolve.genres import Choice, Source
from deadwax.resolve.musicbrainz import (
    MIN_REQUEST_INTERVAL_SECONDS,
    ArtistGenres,
    Genre,
    MusicBrainzClient,
    RateLimiter,
    RecordingGenres,
)
from deadwax.snapshot import manifest
from deadwax.snapshot.manifest import Manifest, Track

if TYPE_CHECKING:
    from collections.abc import Mapping
    from pathlib import Path

    from deadwax.snapshot.jsonread import JsonObject

#: What Massive Attack's genres come to under the rule: the three most voted.
MASSIVE_ATTACK_GENRES = ("tidal hum", "emberlit", "dovetone")


def row(position: int, mbid: str | None) -> Track:
    return Track(
        position=position,
        isrc=None,
        spotify_id=None,
        title="Teardrop",
        artists=("Massive Attack",),
        album="Mezzanine",
        album_artist="Massive Attack",
        duration_ms=330_000,
        added_at=None,
        musicbrainz_recording_id=mbid,
    )


def given_manifest(run: ResolveRun, *mbids: str | None, stem: str = "late-night") -> Path:
    path = run.path(stem)
    tracks = tuple(row(position, mbid) for position, mbid in enumerate(mbids))
    manifest.write(path, Manifest(stem, None, "listener", None, tracks))
    return path


def chosen(run: ResolveRun, mbid: str) -> Choice | None:
    with Cache.open(run.cache) as cache:
        return genres.choose(cache, mbid)


def recording(
    *votes: tuple[str, int],
    artist: Mapping[str, int] | None = None,
    artist_id: str = MASSIVE_ATTACK_MBID,
) -> JsonObject:
    """A recording answer shaped like MusicBrainz's, for votes no fixture carries."""
    credit: list[dict[str, Any]] = []
    if artist is not None:
        listed = [{"name": name, "count": count} for name, count in artist.items()]
        credit.append({"artist": {"id": artist_id, "genres": listed}})
    return {
        "genres": [{"name": name, "count": count} for name, count in votes],
        "artist-credit": credit,
    }


def mbid(number: int) -> str:
    return f"00000000-0000-4000-8000-{number:012d}"


# --- the rule: thresholds, cap, order ---------------------------------------


def test_genres_with_fewer_than_two_votes_are_dropped() -> None:
    assert genres.select([Genre("tidal hum", 2), Genre("brindle", 1)]) == ("tidal hum",)


def test_at_most_three_are_kept_most_voted_first() -> None:
    listed = [
        Genre("dunewave", 6),
        Genre("tidal hum", 23),
        Genre("ambrosine", 7),
        Genre("emberlit", 18),
    ]

    assert genres.select(listed) == ("tidal hum", "emberlit", "ambrosine")


def test_a_tie_is_broken_by_name_so_the_answer_never_depends_on_server_order() -> None:
    forwards = [
        Genre("tidal hum", 2),
        Genre("emberlit", 2),
        Genre("clovewave", 2),
        Genre("ambrosine", 2),
    ]

    assert genres.select(forwards) == genres.select(reversed(forwards))
    assert genres.select(forwards) == ("ambrosine", "clovewave", "emberlit")


def test_a_genre_on_two_artists_counts_at_its_highest_vote_not_the_sum() -> None:
    """Two artists with one vote each are still two single opinions."""
    assert genres.select([Genre("pebblewave", 1), Genre("pebblewave", 1)]) == ()
    assert genres.select([Genre("pebblewave", 1), Genre("pebblewave", 4)]) == ("pebblewave",)


# --- the client --------------------------------------------------------------


def client(api: RecordedMusicBrainz, clock: FakeClock) -> MusicBrainzClient:
    return MusicBrainzClient(TEST_CONTACT, api, limiter=RateLimiter(sleep=clock.sleep, clock=clock))


def test_a_recording_answers_its_own_genres_and_its_artists(
    musicbrainz_api: RecordedMusicBrainz, mb_clock: FakeClock
) -> None:
    answer = client(musicbrainz_api, mb_clock).recording_genres(TEARDROP_MBID)

    assert Genre("tidal hum", 2) in answer.genres
    assert Genre("brindle", 1) in answer.genres
    assert [artist.mbid for artist in answer.artists] == [MASSIVE_ATTACK_MBID]
    assert Genre("tidal hum", 23) in answer.artists[0].genres


def test_one_request_carries_the_recording_and_its_artists_genres(
    musicbrainz_api: RecordedMusicBrainz, mb_clock: FakeClock
) -> None:
    """The fallback rides on the recording's request; no artist is looked up."""
    client(musicbrainz_api, mb_clock).recording_genres(TEARDROP_BARE_MBID)

    [sent] = musicbrainz_api.sent
    assert f"/recording/{TEARDROP_BARE_MBID}?inc=genres+artist-credits&fmt=json" in sent.url
    assert sent.headers["User-Agent"].endswith(f"( {TEST_CONTACT} )")


def test_a_recording_gone_upstream_answers_empty(
    musicbrainz_api: RecordedMusicBrainz, mb_clock: FakeClock
) -> None:
    assert client(musicbrainz_api, mb_clock).recording_genres(mbid(404)) == RecordingGenres()


# --- the cache ---------------------------------------------------------------


def test_the_raw_votes_survive_the_cache(tmp_path: Path) -> None:
    """Unfiltered, so a change of threshold is a change of code, not another pass."""
    answer = RecordingGenres(
        genres=(Genre("tidal hum", 2), Genre("brindle", 1)),
        artists=(ArtistGenres(MASSIVE_ATTACK_MBID, (Genre("dunewave", 6),)),),
    )
    with Cache.open(tmp_path / "mb.sqlite") as cache:
        cache.put_genres(TEARDROP_MBID, answer)
    with Cache.open(tmp_path / "mb.sqlite") as cache:
        cached = cache.recording_genres(TEARDROP_MBID)
        assert cached is not None
        assert cached.genres == answer.genres
        assert cached.artists == (MASSIVE_ATTACK_MBID,)
        assert cache.artist_genres(MASSIVE_ATTACK_MBID) == (Genre("dunewave", 6),)


def test_an_empty_answer_is_cached_as_asked(tmp_path: Path) -> None:
    with Cache.open(tmp_path / "mb.sqlite") as cache:
        cache.put_genres(TEARDROP_MBID, RecordingGenres())

        assert cache.recording_genres(TEARDROP_MBID) is not None
        assert genres.choose(cache, TEARDROP_MBID) == Choice(Source.ARTIST_FEW_VOTES, ())


def test_a_recording_never_fetched_has_no_choice_yet(tmp_path: Path) -> None:
    with Cache.open(tmp_path / "mb.sqlite") as cache:
        assert genres.choose(cache, TEARDROP_MBID) is None


@pytest.mark.parametrize(
    ("column", "stored"),
    [("genres", '[["dunewave"], 7, "x'), ("genres", '{"dunewave": 6}'), ("artists", "not json")],
)
def test_a_damaged_genre_row_is_unknown_so_it_is_asked_again(
    tmp_path: Path, column: str, stored: str
) -> None:
    """As a damaged MBID row is. Read as empty, it would take the artist's for good."""
    path = tmp_path / "mb.sqlite"
    with Cache.open(path) as cache:
        cache.put_genres(TEARDROP_MBID, RecordingGenres(genres=(Genre("dunewave", 6),)))
    with sqlite3.connect(path) as connection:
        connection.execute(f"UPDATE recording_genres SET {column} = ?", (stored,))

    with Cache.open(path) as cache:
        assert genres.choose(cache, TEARDROP_MBID) is None


def test_a_damaged_row_is_healed_by_the_next_pass(resolve_run: ResolveRun) -> None:
    given_manifest(resolve_run, TEARDROP_MBID)
    resolve_run("--genres")
    with sqlite3.connect(resolve_run.cache) as connection:
        connection.execute("UPDATE recording_genres SET genres = 'not json'")

    assert resolve_run("--genres") == EXIT_OK

    assert resolve_run.api.isrcs == [TEARDROP_MBID, TEARDROP_MBID]
    assert chosen(resolve_run, TEARDROP_MBID) == Choice(Source.RECORDING, ("emberlit", "tidal hum"))


def test_a_damaged_artist_row_reads_as_no_genres_rather_than_failing(tmp_path: Path) -> None:
    path = tmp_path / "mb.sqlite"
    answer = RecordingGenres(artists=(ArtistGenres(MASSIVE_ATTACK_MBID, (Genre("dunewave", 6),)),))
    with Cache.open(path) as cache:
        cache.put_genres(TEARDROP_BARE_MBID, answer)
    with sqlite3.connect(path) as connection:
        connection.execute("UPDATE artist_genres SET genres = '[[\"dunewave\", true], 7'")

    with Cache.open(path) as cache:
        assert cache.artist_genres(MASSIVE_ATTACK_MBID) == ()
        assert genres.choose(cache, TEARDROP_BARE_MBID) == Choice(Source.ARTIST_FEW_VOTES, ())


# --- Scenario: a recording with genres gets them ---------------------------


def test_a_recordings_own_genres_are_chosen_highest_votes_first(resolve_run: ResolveRun) -> None:
    given_manifest(resolve_run, TEARDROP_MBID)

    assert resolve_run("--genres") == EXIT_OK

    assert chosen(resolve_run, TEARDROP_MBID) == Choice(Source.RECORDING, ("emberlit", "tidal hum"))


def test_without_the_flag_no_genre_is_fetched(resolve_run: ResolveRun) -> None:
    given_manifest(resolve_run, TEARDROP_MBID)

    assert resolve_run() == EXIT_OK

    assert resolve_run.api.sent == []
    assert chosen(resolve_run, TEARDROP_MBID) is None


# --- Scenario: a recording without genres falls back to its artist ---------


def test_a_recording_with_no_genres_takes_its_artists(resolve_run: ResolveRun) -> None:
    given_manifest(resolve_run, TEARDROP_BARE_MBID)

    assert resolve_run("--genres") == EXIT_OK

    assert chosen(resolve_run, TEARDROP_BARE_MBID) == Choice(Source.ARTIST, MASSIVE_ATTACK_GENRES)


def test_the_cache_records_that_the_genres_came_from_the_artist(resolve_run: ResolveRun) -> None:
    given_manifest(resolve_run, TEARDROP_BARE_MBID)

    resolve_run("--genres")

    with sqlite3.connect(resolve_run.cache) as connection:
        own, credited = connection.execute(
            "SELECT genres, artists FROM recording_genres WHERE recording_mbid = ?",
            (TEARDROP_BARE_MBID,),
        ).fetchone()
        [(artist,)] = connection.execute(
            "SELECT genres FROM artist_genres WHERE artist_mbid = ?", (MASSIVE_ATTACK_MBID,)
        ).fetchall()
    assert json.loads(own) == []
    assert json.loads(credited) == [MASSIVE_ATTACK_MBID]
    assert ["tidal hum", 23] in json.loads(artist)


def test_a_recording_with_genres_never_falls_back(resolve_run: ResolveRun) -> None:
    """The artist's are richer here, and still not the recording's."""
    given_manifest(resolve_run, TEARDROP_MBID)

    resolve_run("--genres")

    choice = chosen(resolve_run, TEARDROP_MBID)
    assert choice is not None
    assert choice.source is Source.RECORDING
    assert "dovetone" not in choice.names


# --- Scenario: a recording with only single-vote genres no longer gets nothing (#225)


def test_a_single_vote_recording_takes_its_artists_two_vote_genres(
    resolve_run: ResolveRun,
) -> None:
    resolve_run.api.answer_with(
        mbid(1), recording(("brindle", 1), artist={"tidal hum": 2, "cindercore": 1})
    )
    given_manifest(resolve_run, mbid(1))

    resolve_run("--genres")

    assert chosen(resolve_run, mbid(1)) == Choice(Source.ARTIST, ("tidal hum",))


def test_with_no_such_artist_genre_the_single_vote_genre_is_chosen(
    resolve_run: ResolveRun,
) -> None:
    """Rungs are never mixed: the artist's single vote does not join the recording's."""
    resolve_run.api.answer_with(
        mbid(1), recording(("brindle", 1), ("cindercore", 1), artist={"tidal hum": 1})
    )
    given_manifest(resolve_run, mbid(1))

    resolve_run("--genres")

    assert chosen(resolve_run, mbid(1)) == Choice(
        Source.RECORDING_FEW_VOTES, ("brindle", "cindercore")
    )


def test_two_vote_recording_genres_keep_the_single_votes_out(resolve_run: ResolveRun) -> None:
    resolve_run.api.answer_with(
        mbid(1), recording(("brindle", 2), ("cindercore", 1), artist={"tidal hum": 5})
    )
    given_manifest(resolve_run, mbid(1))

    resolve_run("--genres")

    assert chosen(resolve_run, mbid(1)) == Choice(Source.RECORDING, ("brindle",))


def test_a_recording_with_no_genre_takes_its_artists_single_votes_last(
    resolve_run: ResolveRun,
) -> None:
    resolve_run.api.answer_with(mbid(1), recording(artist={"tidal hum": 1, "cindercore": 1}))
    given_manifest(resolve_run, mbid(1))

    resolve_run("--genres")

    assert chosen(resolve_run, mbid(1)) == Choice(
        Source.ARTIST_FEW_VOTES, ("cindercore", "tidal hum")
    )


# --- Scenario: the rate limit is the existing one ---------------------------


def test_a_hundred_recordings_are_fetched_no_faster_than_one_a_second(
    resolve_run: ResolveRun,
) -> None:
    for number in range(100):
        resolve_run.api.answer_with(mbid(number), recording(("dunewave", 2)))
    given_manifest(resolve_run, *(mbid(number) for number in range(100)))

    assert resolve_run("--genres") == EXIT_OK

    at = resolve_run.api.at
    assert len(at) == 100
    assert all(
        later - earlier >= MIN_REQUEST_INTERVAL_SECONDS
        for earlier, later in zip(at, at[1:], strict=False)
    )


def test_a_second_run_asks_nothing_it_already_knows(resolve_run: ResolveRun) -> None:
    """Including the recordings that answered empty, and the one gone upstream."""
    given_manifest(resolve_run, TEARDROP_MBID, TEARDROP_BARE_MBID, mbid(404))
    resolve_run("--genres")
    asked = len(resolve_run.api.sent)

    assert resolve_run("--genres") == EXIT_OK

    assert asked == 3
    assert len(resolve_run.api.sent) == asked


def test_a_recording_in_two_manifests_is_fetched_once(resolve_run: ResolveRun) -> None:
    given_manifest(resolve_run, TEARDROP_MBID, stem="late-night")
    given_manifest(resolve_run, TEARDROP_MBID, None, stem="bangers")

    resolve_run("--genres")

    assert resolve_run.api.isrcs == [TEARDROP_MBID]


def test_the_cost_is_forecast_before_the_first_request(
    resolve_run: ResolveRun, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    given_manifest(resolve_run, TEARDROP_MBID, TEARDROP_BARE_MBID)
    forecast_already_said: list[bool] = []
    request = resolve_run.api.request

    def watched(method: str, url: str, **kwargs: Any) -> JsonObject:
        forecast_already_said.append("2 recording(s) to fetch" in caplog.text)
        return request(method, url, **kwargs)

    monkeypatch.setattr(resolve_run.api, "request", watched)

    resolve_run("--genres")

    assert forecast_already_said == [True, True]
    assert "2 request(s), about 2 s at one a second" in caplog.text


def test_an_outage_keeps_what_was_fetched_and_the_next_run_carries_on(
    resolve_run: ResolveRun, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    given_manifest(resolve_run, TEARDROP_MBID, TEARDROP_BARE_MBID)
    resolve_run.api.fail_after(1, service_unavailable())

    assert resolve_run("--genres") == EXIT_FAILURE
    assert "503" in caplog.text
    assert chosen(resolve_run, TEARDROP_MBID) is not None

    resolve_run.api.recover()
    assert resolve_run("--genres") == EXIT_OK

    assert resolve_run.api.isrcs == [TEARDROP_MBID, TEARDROP_BARE_MBID, TEARDROP_BARE_MBID]


def test_the_recorded_fixture_is_the_one_the_scenarios_describe() -> None:
    """Two genres at two votes, the rest at one: scenario 1 as MusicBrainz answered it."""
    counts = {
        genre["name"]: genre["count"] for genre in mb_recorded("recording_teardrop")["genres"]
    }
    assert sorted(name for name, count in counts.items() if count >= 2) == [
        "emberlit",
        "tidal hum",
    ]


# --- the kept Spotify exports (#222) ------------------------------------------

#: Synthetic ISRCs: well-formed, and assigned to no recording anyone released.
EXPORTED_ISRC = "ZZX0Q2600001"
UNEXPORTED_ISRC = "ZZX0Q2600002"

EXPORT_HEADER = (
    "Track URI",
    "ISRC",
    "Track Name",
    "Artist Name(s)",
    "Duration (ms)",
    "Genres",
)


def given_export(directory: Path, *rows: tuple[str, str], name: str = "late_night.csv") -> None:
    """An Exportify export of the current format: one ``(isrc, genres cell)`` per row."""
    directory.mkdir(parents=True, exist_ok=True)
    lines = [",".join(EXPORT_HEADER)]
    for number, (isrc, cell) in enumerate(rows):
        lines.append(
            f'spotify:track:{number:022d},{isrc},Lantern Hour,The Quiet Ferns,330000,"{cell}"'
        )
    (directory / name).write_text("\n".join(lines) + "\n", encoding="utf-8")


def given_songs(run: ResolveRun, *songs: tuple[str | None, str | None]) -> Path:
    """A manifest of ``(isrc, recording mbid)`` rows, each crediting an artist of its own.

    Of its own so that no song takes genres from another by their artist (#227).
    """
    path = run.path("late-night")
    tracks = tuple(
        replace(row(position, mbid_), isrc=isrc, artists=(f"Artist {position}",))
        for position, (isrc, mbid_) in enumerate(songs)
    )
    manifest.write(path, Manifest("late-night", None, "listener", None, tracks))
    return path


def chosen_song(run: ResolveRun, isrc: str | None, mbid_: str | None) -> Choice | None:
    with Cache.open(run.cache) as cache:
        return genres.choose(cache, mbid_, isrc)


# --- Scenario: an export names genres for a song MusicBrainz also knows -------


def test_an_exports_genres_come_first_in_its_order(resolve_run: ResolveRun) -> None:
    given_export(resolve_run.root / "exports", (EXPORTED_ISRC, "velvet drift,ashgaze"))
    resolve_run.api.answer_with(mbid(1), recording(("brindle", 3)))
    given_songs(resolve_run, (EXPORTED_ISRC, mbid(1)))

    assert resolve_run("--genres") == EXIT_OK

    choice = chosen_song(resolve_run, EXPORTED_ISRC, mbid(1))
    assert choice == Choice(Source.EXPORT, ("velvet drift", "ashgaze"))


def test_musicbrainz_is_still_asked_and_kept_beneath_the_export(resolve_run: ResolveRun) -> None:
    given_export(resolve_run.root / "exports", (EXPORTED_ISRC, "velvet drift,ashgaze"))
    resolve_run.api.answer_with(mbid(1), recording(("brindle", 3)))
    given_songs(resolve_run, (EXPORTED_ISRC, mbid(1)))

    resolve_run("--genres")

    assert chosen_song(resolve_run, None, mbid(1)) == Choice(Source.RECORDING, ("brindle",))


def test_genre_exports_names_another_directory(resolve_run: ResolveRun, tmp_path: Path) -> None:
    given_export(tmp_path / "kept", (EXPORTED_ISRC, "velvet drift"))
    given_songs(resolve_run, (EXPORTED_ISRC, None))

    assert resolve_run("--genres", "--genre-exports", str(tmp_path / "kept")) == EXIT_OK

    assert chosen_song(resolve_run, EXPORTED_ISRC, None) == Choice(Source.EXPORT, ("velvet drift",))


def test_reading_the_exports_changes_no_manifest_and_commits_nothing(
    resolve_run: ResolveRun,
) -> None:
    given_export(resolve_run.root / "exports", (EXPORTED_ISRC, "velvet drift"))
    path = given_songs(resolve_run, (EXPORTED_ISRC, mbid(1)))
    resolve_run.api.answer_with(mbid(1), recording(("brindle", 3)))
    resolve_run.commit(path)
    before, log = path.read_bytes(), resolve_run.log()

    resolve_run("--genres")

    assert path.read_bytes() == before
    assert resolve_run.log() == log


# --- Scenario: an export lists more names than a tag holds --------------------


def test_only_the_first_three_of_an_exports_names_are_chosen(tmp_path: Path) -> None:
    given_export(tmp_path, (EXPORTED_ISRC, "velvet drift,ashgaze,quillcore,moss pop,tin sway"))

    with Cache.open(tmp_path / "mb.sqlite") as cache:
        genres.read_exports(tmp_path, cache)
        choice = genres.choose(cache, None, EXPORTED_ISRC)

    assert choice == Choice(Source.EXPORT, ("velvet drift", "ashgaze", "quillcore"))


# --- Scenario: no export row, so MusicBrainz answers --------------------------


def test_with_no_export_row_the_recordings_genres_answer(resolve_run: ResolveRun) -> None:
    given_export(resolve_run.root / "exports", (EXPORTED_ISRC, "velvet drift"))
    resolve_run.api.answer_with(mbid(1), recording(("brindle", 2)))
    given_songs(resolve_run, (UNEXPORTED_ISRC, mbid(1)))

    resolve_run("--genres")

    assert chosen_song(resolve_run, UNEXPORTED_ISRC, mbid(1)) == Choice(
        Source.RECORDING, ("brindle",)
    )


def test_a_blank_genres_cell_is_no_export_row(tmp_path: Path) -> None:
    given_export(tmp_path, (EXPORTED_ISRC, ""))

    with Cache.open(tmp_path / "mb.sqlite") as cache:
        genres.read_exports(tmp_path, cache)
        assert genres.choose(cache, None, EXPORTED_ISRC) is None


# --- Scenario: an export row answers where MusicBrainz was never asked --------


def test_an_export_row_answers_for_a_song_with_no_recording(resolve_run: ResolveRun) -> None:
    given_export(resolve_run.root / "exports", (EXPORTED_ISRC, "velvet drift,ashgaze"))
    given_songs(resolve_run, (EXPORTED_ISRC, None))

    resolve_run("--genres")

    assert chosen_song(resolve_run, EXPORTED_ISRC, None) == Choice(
        Source.EXPORT, ("velvet drift", "ashgaze")
    )


def test_with_neither_an_export_row_nor_a_recording_nothing_was_fetched(tmp_path: Path) -> None:
    with Cache.open(tmp_path / "mb.sqlite") as cache:
        assert genres.choose(cache, None, UNEXPORTED_ISRC) is None
        assert genres.choose(cache, None, None) is None


def test_where_exports_disagree_the_answer_does_not_depend_on_reading_order(
    tmp_path: Path,
) -> None:
    given_export(tmp_path, (EXPORTED_ISRC, "velvet drift"), name="a.csv")
    given_export(tmp_path, (EXPORTED_ISRC, "moss pop,ashgaze"), name="b.csv")
    given_export(tmp_path, (EXPORTED_ISRC, "ashgaze,moss pop"), name="c.csv")

    with Cache.open(tmp_path / "mb.sqlite") as cache:
        genres.read_exports(tmp_path, cache)
        choice = genres.choose(cache, None, EXPORTED_ISRC)

    assert choice == Choice(Source.EXPORT, ("ashgaze", "moss pop"))


@pytest.mark.parametrize("order", list(itertools.permutations(range(3))))
def test_the_longest_list_wins_whatever_order_the_exports_are_read_in(
    tmp_path: Path, order: tuple[int, ...]
) -> None:
    cells = ("", "moss pop,ashgaze", "quillcore,velvet drift,tin sway")
    for name, at in zip(("a.csv", "b.csv", "c.csv"), order, strict=True):
        given_export(tmp_path, (EXPORTED_ISRC, cells[at]), name=name)

    with Cache.open(tmp_path / "mb.sqlite") as cache:
        genres.read_exports(tmp_path, cache)
        listed = cache.export_genres(EXPORTED_ISRC)

    assert listed == ("quillcore", "velvet drift", "tin sway")


@pytest.mark.parametrize("names", [("a.csv", "b.csv"), ("b.csv", "a.csv")])
def test_two_lists_as_long_resolve_to_the_one_that_sorts_first(
    tmp_path: Path, names: tuple[str, str]
) -> None:
    given_export(tmp_path, (EXPORTED_ISRC, "moss pop,ashgaze"), name=names[0])
    given_export(tmp_path / "deeper", (EXPORTED_ISRC, "ashgaze,moss pop"), name=names[1])

    with Cache.open(tmp_path / "mb.sqlite") as cache:
        genres.read_exports(tmp_path, cache)
        assert cache.export_genres(EXPORTED_ISRC) == ("ashgaze", "moss pop")


# --- Scenario: there are no exports (#224) ---------------------------------


def test_with_no_exports_directory_the_run_says_so_and_musicbrainz_answers(
    resolve_run: ResolveRun, caplog: pytest.LogCaptureFixture
) -> None:
    given_manifest(resolve_run, TEARDROP_MBID)
    assert not (resolve_run.root / "exports").exists()

    assert resolve_run("--genres") == EXIT_OK

    assert "no export was read" in caplog.text
    assert resolve_run.api.isrcs == [TEARDROP_MBID]
    assert chosen(resolve_run, TEARDROP_MBID) == Choice(Source.RECORDING, ("emberlit", "tidal hum"))


def test_an_exports_path_holding_no_export_reads_nothing_and_musicbrainz_answers(
    resolve_run: ResolveRun, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    given_manifest(resolve_run, TEARDROP_MBID)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "notes.txt").write_text("not an export\n", encoding="utf-8")

    assert resolve_run("--genres", "--genre-exports", str(elsewhere)) == EXIT_OK

    assert f"no export was read from {elsewhere}" in caplog.text
    assert chosen(resolve_run, TEARDROP_MBID) == Choice(Source.RECORDING, ("emberlit", "tidal hum"))


def test_exports_naming_no_genre_are_told_apart_from_no_export(
    resolve_run: ResolveRun, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    given_manifest(resolve_run, TEARDROP_MBID)
    given_export(tmp_path / "blank", (EXPORTED_ISRC, ""))

    assert resolve_run("--genres", "--genre-exports", str(tmp_path / "blank")) == EXIT_OK

    assert "no export was read" not in caplog.text
    assert "named a genre" in caplog.text


# --- Scenario: the run says what each source supplied (#225) -------------------


def test_the_run_counts_the_distinct_songs_each_rung_supplies(
    resolve_run: ResolveRun, caplog: pytest.LogCaptureFixture
) -> None:
    given_export(resolve_run.root / "exports", (EXPORTED_ISRC, "velvet drift"))
    resolve_run.api.answer_with(mbid(1), recording(("brindle", 2)))
    resolve_run.api.answer_with(mbid(2), recording(("brindle", 1), artist={"tidal hum": 2}))
    resolve_run.api.answer_with(mbid(3), recording(("brindle", 1)))
    # An artist of its own: the cache holds one answer per artist.
    resolve_run.api.answer_with(mbid(4), recording(artist={"tidal hum": 1}, artist_id=mbid(40)))
    resolve_run.api.answer_with(mbid(5), recording())
    given_songs(
        resolve_run,
        (EXPORTED_ISRC, None),
        ("ZZX0Q2600011", mbid(1)),
        # The same song twice is one song.
        ("ZZX0Q2600011", mbid(1)),
        ("ZZX0Q2600012", mbid(2)),
        ("ZZX0Q2600013", mbid(3)),
        ("ZZX0Q2600014", mbid(4)),
        ("ZZX0Q2600015", mbid(5)),
        # Never resolved, so nothing could be fetched for it.
        (UNEXPORTED_ISRC, None),
    )

    assert resolve_run("--genres") == EXIT_OK

    assert (
        "genres: of 7 song(s) in the manifests, 1 have them from the Spotify exports, "
        "1 from their recording's genres with 2 or more votes, 1 from their artists' with "
        "2 or more, 0 from their artist's other songs, 0 from the artist of their artist's "
        "name, 1 from their recording's with fewer, 1 from their artists' with fewer, "
        "0 from the artist of their artist's name with fewer, and 2 get nothing"
    ) in caplog.text


def test_the_count_is_logged_after_the_genres_are_fetched(
    resolve_run: ResolveRun, caplog: pytest.LogCaptureFixture
) -> None:
    given_manifest(resolve_run, TEARDROP_MBID)

    resolve_run("--genres")

    messages = [record.getMessage() for record in caplog.records]
    fetched = next(i for i, m in enumerate(messages) if m.startswith("genres: 1 fetched"))
    counted = next(i for i, m in enumerate(messages) if m.startswith("genres: of 1 song(s)"))
    assert fetched < counted
    assert "1 from their recording's genres with 2 or more votes" in messages[counted]


# --- Scenario: a song with no genre takes its artist's other songs' (#227) ----

LANTERN = "The Lantern Ferns"
GENRELESS_ISRC = "ZZX0Q2700099"


def song(
    isrc: str | None, *artists: str, title: str = "Lantern Hour", mbid_: str | None = None
) -> Track:
    return Track(
        position=0,
        isrc=isrc,
        spotify_id=None,
        title=title,
        artists=artists,
        album=None,
        album_artist=None,
        duration_ms=200_000,
        added_at=None,
        musicbrainz_recording_id=mbid_,
    )


def write_manifest(directory: Path, stem: str, *tracks: Track) -> Path:
    path = directory / f"{stem}.json"
    rows = tuple(replace(track, position=at) for at, track in enumerate(tracks))
    manifest.write(path, Manifest(stem, None, "listener", None, rows))
    return path


def chosen_by_artist(paths: list[Path], cache: Cache, track: Track) -> genres.Choice | None:
    key = identity.key_for(track)
    others = genres.ArtistSongs(credits(paths))
    return genres.choose(cache, track.musicbrainz_recording_id, track.isrc, others=others, key=key)


def test_a_song_with_no_genre_takes_its_artists_other_songs_genre(tmp_path: Path) -> None:
    genreless = song(None, LANTERN, title="Uploaded Live")
    paths = [
        write_manifest(
            tmp_path,
            "night",
            song("ZZX0Q2700001", LANTERN),
            song("ZZX0Q2700002", LANTERN, title="Brass Tide"),
            genreless,
        )
    ]
    with Cache.open(tmp_path / "mb.sqlite") as cache:
        cache.put_export_genres({"ZZX0Q2700001": ("moss pop",), "ZZX0Q2700002": ("moss pop",)})

        choice = chosen_by_artist(paths, cache, genreless)

    assert choice == Choice(Source.ARTIST_SONGS, ("moss pop",))
    assert Source.ARTIST_SONGS.from_artist


def test_without_the_artists_songs_the_song_has_nothing(tmp_path: Path) -> None:
    with Cache.open(tmp_path / "mb.sqlite") as cache:
        cache.put_export_genres({"ZZX0Q2700001": ("moss pop",)})

        assert genres.choose(cache, None, None) is None


def test_the_names_most_of_the_artists_songs_carry_come_first(tmp_path: Path) -> None:
    genreless = song(GENRELESS_ISRC, LANTERN, title="Uploaded Live")
    paths = [
        write_manifest(
            tmp_path,
            "night",
            song("ZZX0Q2700001", LANTERN, title="One"),
            song("ZZX0Q2700002", LANTERN, title="Two"),
            song("ZZX0Q2700003", LANTERN, title="Three"),
            genreless,
        )
    ]
    with Cache.open(tmp_path / "mb.sqlite") as cache:
        cache.put_export_genres(
            {
                "ZZX0Q2700001": ("ashgaze",),
                "ZZX0Q2700002": ("velvet drift",),
                "ZZX0Q2700003": ("velvet drift",),
            }
        )

        choice = chosen_by_artist(paths, cache, genreless)

    assert choice == Choice(Source.ARTIST_SONGS, ("velvet drift", "ashgaze"))


def test_a_song_in_several_manifests_counts_once(tmp_path: Path) -> None:
    genreless = song(GENRELESS_ISRC, LANTERN, title="Uploaded Live")
    repeated = song("ZZX0Q2700001", LANTERN, title="One")
    paths = [
        write_manifest(tmp_path, "a", repeated, genreless),
        write_manifest(tmp_path, "b", repeated),
        write_manifest(tmp_path, "c", repeated),
        write_manifest(
            tmp_path,
            "d",
            song("ZZX0Q2700002", LANTERN, title="Two"),
            song("ZZX0Q2700003", LANTERN, title="Three"),
        ),
    ]
    with Cache.open(tmp_path / "mb.sqlite") as cache:
        cache.put_export_genres(
            {
                "ZZX0Q2700001": ("ashgaze",),
                "ZZX0Q2700002": ("velvet drift",),
                "ZZX0Q2700003": ("velvet drift",),
            }
        )

        choice = chosen_by_artist(paths, cache, genreless)

    # Counted three times, ashgaze would come first.
    assert choice == Choice(Source.ARTIST_SONGS, ("velvet drift", "ashgaze"))


def test_an_artist_with_no_other_song_with_genres_falls_to_the_lower_vote_rungs(
    tmp_path: Path,
) -> None:
    genreless = song(GENRELESS_ISRC, LANTERN, title="Uploaded Live", mbid_=mbid(7))
    paths = [
        write_manifest(
            tmp_path,
            "night",
            # The artist's other song has no genre of its own either.
            song("ZZX0Q2700001", LANTERN, title="One"),
            # Another artist's song has one, and is no evidence.
            song("ZZX0Q2700002", "Tin Orchard", title="Two"),
            genreless,
        )
    ]
    with Cache.open(tmp_path / "mb.sqlite") as cache:
        cache.put_export_genres({"ZZX0Q2700002": ("velvet drift",)})
        cache.put_genres(mbid(7), RecordingGenres((Genre("brindle", 1),), ()))

        choice = chosen_by_artist(paths, cache, genreless)

    assert choice == Choice(Source.RECORDING_FEW_VOTES, ("brindle",))


def test_the_artists_songs_rank_below_the_artist_genres_with_enough_votes(
    tmp_path: Path,
) -> None:
    genreless = song(GENRELESS_ISRC, LANTERN, title="Uploaded Live", mbid_=mbid(7))
    paths = [write_manifest(tmp_path, "night", song("ZZX0Q2700001", LANTERN), genreless)]
    with Cache.open(tmp_path / "mb.sqlite") as cache:
        cache.put_export_genres({"ZZX0Q2700001": ("velvet drift",)})
        cache.put_genres(
            mbid(7),
            RecordingGenres(
                (Genre("brindle", 1),), (ArtistGenres(mbid(70), (Genre("tidal hum", 2),)),)
            ),
        )

        choice = chosen_by_artist(paths, cache, genreless)

    assert choice == Choice(Source.ARTIST, ("tidal hum",))


def test_the_artists_songs_rank_above_the_genres_with_fewer_votes(tmp_path: Path) -> None:
    genreless = song(GENRELESS_ISRC, LANTERN, title="Uploaded Live", mbid_=mbid(7))
    paths = [
        write_manifest(
            tmp_path,
            "night",
            song("ZZX0Q2700001", LANTERN, title="One"),
            song("ZZX0Q2700002", LANTERN, title="Two"),
            genreless,
        )
    ]
    with Cache.open(tmp_path / "mb.sqlite") as cache:
        cache.put_export_genres(
            {"ZZX0Q2700001": ("velvet drift",), "ZZX0Q2700002": ("velvet drift",)}
        )
        cache.put_genres(
            mbid(7),
            RecordingGenres(
                (Genre("brindle", 1),), (ArtistGenres(mbid(70), (Genre("tidal hum", 1),)),)
            ),
        )

        choice = chosen_by_artist(paths, cache, genreless)

    assert choice == Choice(Source.ARTIST_SONGS, ("velvet drift",))


def test_the_run_counts_the_songs_the_artists_other_songs_supply(
    resolve_run: ResolveRun, caplog: pytest.LogCaptureFixture
) -> None:
    given_export(resolve_run.root / "exports", (EXPORTED_ISRC, "velvet drift"))
    path = resolve_run.path("late-night")
    tracks = (
        replace(row(0, None), isrc=EXPORTED_ISRC),
        replace(row(1, None), title="Uploaded Live"),
    )
    manifest.write(path, Manifest("late-night", None, "listener", None, tracks))

    assert resolve_run("--genres") == EXIT_OK

    assert "1 have them from the Spotify exports" in caplog.text
    assert "1 from their artist's other songs" in caplog.text
    assert "and 0 get nothing" in caplog.text


HARBOUR = "Harbour Glass"


@pytest.mark.parametrize(
    ("evidence", "expected"),
    [
        pytest.param({"ZZX0Q2700002": ("tidecore",)}, ("tidecore",), id="only-the-second"),
        pytest.param(
            {"ZZX0Q2700001": ("moss pop",), "ZZX0Q2700002": ("tidecore",)},
            ("moss pop",),
            id="both-the-first-wins",
        ),
    ],
)
def test_the_first_credited_artist_with_evidence_supplies_the_names(
    tmp_path: Path, evidence: dict[str, tuple[str, ...]], expected: tuple[str, ...]
) -> None:
    genreless = song(GENRELESS_ISRC, LANTERN, HARBOUR, title="Uploaded Live")
    paths = [
        write_manifest(
            tmp_path,
            "night",
            song("ZZX0Q2700001", LANTERN, title="One"),
            song("ZZX0Q2700002", HARBOUR, title="Two"),
            genreless,
        )
    ]
    with Cache.open(tmp_path / "mb.sqlite") as cache:
        cache.put_export_genres(evidence)

        choice = chosen_by_artist(paths, cache, genreless)

    assert choice == Choice(Source.ARTIST_SONGS, expected)


def test_a_feature_credit_counts_as_evidence(tmp_path: Path) -> None:
    genreless = song(GENRELESS_ISRC, HARBOUR, title="Uploaded Live")
    paths = [
        write_manifest(
            tmp_path,
            "night",
            song("ZZX0Q2700001", LANTERN, HARBOUR, title="Featuring"),
            genreless,
        )
    ]
    with Cache.open(tmp_path / "mb.sqlite") as cache:
        cache.put_export_genres({"ZZX0Q2700001": ("moss pop", "tidecore")})

        choice = chosen_by_artist(paths, cache, genreless)

    assert choice == Choice(Source.ARTIST_SONGS, ("moss pop", "tidecore"))


def test_inherited_genres_are_not_evidence_for_another_song(tmp_path: Path) -> None:
    alone = song("ZZX0Q2700001", LANTERN, title="One")
    shared = song("ZZX0Q2700002", LANTERN, HARBOUR, title="Two")
    paths = [
        write_manifest(
            tmp_path, "night", alone, shared, song("ZZX0Q2700003", HARBOUR, title="Three")
        )
    ]
    with Cache.open(tmp_path / "mb.sqlite") as cache:
        cache.put_export_genres({"ZZX0Q2700003": ("tidecore",)})
        others = genres.ArtistSongs(credits(paths))

        def chosen_for(track: Track) -> Choice | None:
            key = identity.key_for(track)
            return genres.choose(cache, None, track.isrc, others=others, key=key)

        # The shared song inherits through its second artist; the other song by
        # its first artist must not inherit that in turn.
        assert chosen_for(shared) == Choice(Source.ARTIST_SONGS, ("tidecore",))
        assert chosen_for(alone) is None


def test_names_that_differ_only_outside_ascii_are_different_artists(tmp_path: Path) -> None:
    kana, cyrillic = "ハナミズキ", "Ёлка"
    assert not set(kana) & set(cyrillic)
    genreless = song(GENRELESS_ISRC, cyrillic, title="Uploaded Live")
    kana_genreless = song("ZZX0Q2700098", kana, title="Uploaded Live")
    paths = [
        write_manifest(
            tmp_path,
            "night",
            song("ZZX0Q2700001", kana, title="One"),
            song("ZZX0Q2700002", kana, title="Two"),
            genreless,
            kana_genreless,
        )
    ]
    with Cache.open(tmp_path / "mb.sqlite") as cache:
        cache.put_export_genres({"ZZX0Q2700001": ("moss pop",), "ZZX0Q2700002": ("moss pop",)})

        assert chosen_by_artist(paths, cache, genreless) is None
        # An ASCII-only fold would empty both names, so this one would take nothing too.
        assert chosen_by_artist(paths, cache, kana_genreless) == Choice(
            Source.ARTIST_SONGS, ("moss pop",)
        )


def test_case_and_width_do_not_make_two_artists(tmp_path: Path) -> None:
    shouted = song("ZZX0Q2700001", "ＴＨＥ ＬＡＮＴＥＲＮ ＦＥＲＮＳ", title="One")
    quiet = song("ZZX0Q2700002", "  the lantern ferns ", title="Two")
    paths = [write_manifest(tmp_path, "night", shouted, quiet)]

    index = credits(paths)

    assert index.by_artist == {"the lantern ferns": tuple(index.songs)}


def test_a_name_empty_after_folding_matches_nothing(tmp_path: Path) -> None:
    genreless = song(GENRELESS_ISRC, "   ", title="Uploaded Live")
    paths = [write_manifest(tmp_path, "night", song("ZZX0Q2700001", " ", title="One"), genreless)]
    with Cache.open(tmp_path / "mb.sqlite") as cache:
        cache.put_export_genres({"ZZX0Q2700001": ("moss pop",)})

        assert credits(paths).by_artist == {}
        assert chosen_by_artist(paths, cache, genreless) is None


def test_the_rung_asks_nobody_and_writes_nothing(tmp_path: Path) -> None:
    """The coverage pass, rung 4 included, reads the cache and the manifests alone:
    it is given no client, so it cannot ask, and neither changes a byte."""
    paths = [
        write_manifest(
            tmp_path,
            "night",
            song("ZZX0Q2700001", LANTERN, title="One"),
            song(None, LANTERN, title="Uploaded Live"),
        )
    ]
    database = tmp_path / "mb.sqlite"
    with Cache.open(database) as cache:
        cache.put_export_genres({"ZZX0Q2700001": ("moss pop",)})
    manifests_before = {path: path.read_bytes() for path in paths}
    rows_before = dumped(database)

    with Cache.open(database) as cache:
        covered = genres.coverage(paths, cache)

    assert covered.supplied[Source.ARTIST_SONGS] == 1
    assert {path: path.read_bytes() for path in paths} == manifests_before
    assert dumped(database) == rows_before


def dumped(database: Path) -> list[str]:
    with closing(sqlite3.connect(database)) as connection:
        return list(connection.iterdump())


# --- rung 8: the artist of the name, with fewer votes (#231) -------------------


BY_NAME_MBID = "a1a1a1a1-0000-4000-8000-000000000031"


def test_the_artist_of_the_names_single_vote_genre_is_the_last_rung(tmp_path: Path) -> None:
    genreless = song(None, LANTERN, title="Uploaded Live")
    paths = [write_manifest(tmp_path, "night", genreless)]
    with Cache.open(tmp_path / "mb.sqlite") as cache:
        cache.put_artist_name("the lantern ferns", BY_NAME_MBID, (Genre("fernwave", 1),))

        choice = chosen_by_artist(paths, cache, genreless)

    assert choice == Choice(Source.ARTIST_BY_NAME_FEW_VOTES, ("fernwave",))
    assert Source.ARTIST_BY_NAME_FEW_VOTES.from_artist


def test_the_artist_of_the_names_two_vote_genre_outranks_its_single_votes(
    tmp_path: Path,
) -> None:
    genreless = song(None, LANTERN, title="Uploaded Live")
    paths = [write_manifest(tmp_path, "night", genreless)]
    with Cache.open(tmp_path / "mb.sqlite") as cache:
        cache.put_artist_name(
            "the lantern ferns",
            BY_NAME_MBID,
            (Genre("fernwave", 1), Genre("mossgaze", 2)),
        )

        choice = chosen_by_artist(paths, cache, genreless)

    assert choice == Choice(Source.ARTIST_BY_NAME, ("mossgaze",))


def test_a_name_whose_artist_lists_no_genre_leaves_the_song_with_nothing(
    tmp_path: Path,
) -> None:
    genreless = song(None, LANTERN, title="Uploaded Live")
    paths = [write_manifest(tmp_path, "night", genreless)]
    with Cache.open(tmp_path / "mb.sqlite") as cache:
        cache.put_artist_name("the lantern ferns", BY_NAME_MBID, ())

        assert chosen_by_artist(paths, cache, genreless) is None


# --- #240: the old rule, kept to recognise tags written before deadwax_genres


def test_the_old_rule_never_lets_a_voted_artist_stand_in_for_a_single_vote_recording(
    tmp_path: Path,
) -> None:
    """Where today's rule and the old one part: any genre on the recording kept its artists out."""
    with Cache.open(tmp_path / "mb.sqlite") as cache:
        cache.put_genres(
            TEARDROP_MBID,
            RecordingGenres(
                genres=(Genre("brindle", 1),),
                artists=(ArtistGenres(MASSIVE_ATTACK_MBID, (Genre("tidal hum", 2),)),),
            ),
        )

        assert genres.choose_old_rule(cache, TEARDROP_MBID) == Choice(Source.RECORDING, ())
        assert genres.choose(cache, TEARDROP_MBID) == Choice(Source.ARTIST, ("tidal hum",))


def test_the_old_rule_takes_the_artists_when_the_recording_lists_none(tmp_path: Path) -> None:
    artist = {"tidal hum": 4, "emberlit": 3, "dovetone": 2, "cindercore": 2, "brindle": 1}
    with Cache.open(tmp_path / "mb.sqlite") as cache:
        cache.put_genres(
            TEARDROP_MBID,
            RecordingGenres(
                artists=(
                    ArtistGenres(
                        MASSIVE_ATTACK_MBID,
                        tuple(Genre(name, votes) for name, votes in artist.items()),
                    ),
                )
            ),
        )

        assert genres.choose_old_rule(cache, TEARDROP_MBID.upper()) == Choice(
            Source.ARTIST, ("tidal hum", "emberlit", "cindercore")
        )


def test_the_old_rule_knows_nothing_of_a_recording_never_fetched_or_of_the_exports(
    tmp_path: Path,
) -> None:
    with Cache.open(tmp_path / "mb.sqlite") as cache:
        cache.put_export_genres({"GBAAA9800151": ("velvet drone",)})

        assert genres.choose_old_rule(cache, TEARDROP_MBID) is None


# --- Every name a song has, for comparing songs (#193, #243) ------------------

EVERY_ISRC = "ZZX0Q2700201"


def test_every_name_is_the_union_of_the_export_and_the_recording(tmp_path: Path) -> None:
    recording_genres = (
        Genre("ashgaze", 1),
        Genre("velvet drift", 4),
        Genre("tidal hum", 1),
        Genre("emberlit", 2),
        Genre("dovetone", 1),
    )
    with Cache.open(tmp_path / "mb.sqlite") as cache:
        cache.put_export_genres({EVERY_ISRC: ("velvet drift", "moss pop")})
        cache.put_genres(mbid(201), RecordingGenres(genres=recording_genres))
        before = genres.choose(cache, mbid(201), EVERY_ISRC)

        every = genres.every_name(cache, mbid(201), EVERY_ISRC)

        assert genres.choose(cache, mbid(201), EVERY_ISRC) == before
    assert every == {"velvet drift", "moss pop", "ashgaze", "tidal hum", "emberlit", "dovetone"}
    assert before == Choice(Source.EXPORT, ("velvet drift", "moss pop"))


def test_a_recording_with_no_names_gives_its_artists_at_any_vote(tmp_path: Path) -> None:
    answer = RecordingGenres(
        artists=(ArtistGenres(MASSIVE_ATTACK_MBID, (Genre("dunewave", 1), Genre("ashgaze", 3))),)
    )
    with Cache.open(tmp_path / "mb.sqlite") as cache:
        cache.put_genres(mbid(202), answer)

        assert genres.every_name(cache, mbid(202), None) == {"dunewave", "ashgaze"}


def test_names_are_compared_trimmed_and_lowercased_and_no_further(tmp_path: Path) -> None:
    answer = RecordingGenres(genres=(Genre("aaa", 1), Genre("aaa bbb", 1)))
    with Cache.open(tmp_path / "mb.sqlite") as cache:
        cache.put_export_genres({EVERY_ISRC: ("Aaa ", "aaa-bbb")})
        cache.put_genres(mbid(203), answer)

        assert genres.every_name(cache, mbid(203), EVERY_ISRC) == {"aaa", "aaa-bbb", "aaa bbb"}


def test_a_song_nothing_names_has_no_name(tmp_path: Path) -> None:
    with Cache.open(tmp_path / "mb.sqlite") as cache:
        assert genres.every_name(cache, mbid(204), EVERY_ISRC) == frozenset()
        assert genres.every_name(cache, None, None) == frozenset()


def test_names_differing_only_in_case_are_one_name(tmp_path: Path) -> None:
    with Cache.open(tmp_path / "mb.sqlite") as cache:
        cache.put_export_genres({EVERY_ISRC: ("Aaa ",)})
        cache.put_genres(mbid(205), RecordingGenres(genres=(Genre("aaa", 3),)))

        assert genres.every_name(cache, mbid(205), EVERY_ISRC) == {"aaa"}


# --- Every name: the artist stands in only when the song has nothing (#244) ---


def every_name_by_artist(paths: list[Path], cache: Cache, track: Track) -> frozenset[str]:
    others = genres.ArtistSongs(credits(paths))
    return genres.every_name(
        cache,
        track.musicbrainz_recording_id,
        track.isrc,
        others=others,
        key=identity.key_for(track),
    )


def test_a_song_with_no_name_of_its_own_takes_its_artists_other_songs(tmp_path: Path) -> None:
    genreless = song(None, LANTERN, title="Uploaded Live")
    paths = [
        write_manifest(tmp_path, "night", song("ZZX0Q2700001", LANTERN, title="One"), genreless)
    ]
    with Cache.open(tmp_path / "mb.sqlite") as cache:
        cache.put_export_genres({"ZZX0Q2700001": ("aaa",)})

        assert every_name_by_artist(paths, cache, genreless) == {"aaa"}


def test_a_song_with_a_name_of_its_own_borrows_none(tmp_path: Path) -> None:
    named = song("ZZX0Q2700003", LANTERN, title="Named")
    paths = [write_manifest(tmp_path, "night", song("ZZX0Q2700001", LANTERN, title="One"), named)]
    with Cache.open(tmp_path / "mb.sqlite") as cache:
        cache.put_export_genres({"ZZX0Q2700001": ("aaa",), "ZZX0Q2700003": ("bbb",)})
        cache.put_artist_name("the lantern ferns", BY_NAME_MBID, (Genre("fernwave", 4),))

        assert every_name_by_artist(paths, cache, named) == {"bbb"}


def test_failing_the_other_songs_the_artist_of_the_name_stands_in_at_any_vote(
    tmp_path: Path,
) -> None:
    genreless = song(None, LANTERN, title="Uploaded Live")
    paths = [write_manifest(tmp_path, "night", genreless)]
    with Cache.open(tmp_path / "mb.sqlite") as cache:
        cache.put_artist_name(
            "the lantern ferns", BY_NAME_MBID, (Genre("Fernwave ", 1), Genre("mossgaze", 3))
        )

        assert every_name_by_artist(paths, cache, genreless) == {"fernwave", "mossgaze"}


def test_the_other_songs_outrank_the_artist_of_the_name(tmp_path: Path) -> None:
    genreless = song(None, LANTERN, title="Uploaded Live")
    paths = [
        write_manifest(tmp_path, "night", song("ZZX0Q2700001", LANTERN, title="One"), genreless)
    ]
    with Cache.open(tmp_path / "mb.sqlite") as cache:
        cache.put_export_genres({"ZZX0Q2700001": ("aaa",)})
        cache.put_artist_name("the lantern ferns", BY_NAME_MBID, (Genre("fernwave", 4),))

        assert every_name_by_artist(paths, cache, genreless) == {"aaa"}


def test_a_song_with_a_recording_never_asks_the_artist_of_the_name(tmp_path: Path) -> None:
    """A recording names its own artists, as choose has it: the name is for a song with none."""
    genreless = song(None, LANTERN, title="Uploaded Live", mbid_=mbid(206))
    paths = [write_manifest(tmp_path, "night", genreless)]
    with Cache.open(tmp_path / "mb.sqlite") as cache:
        cache.put_genres(mbid(206), RecordingGenres())
        cache.put_artist_name("the lantern ferns", BY_NAME_MBID, (Genre("fernwave", 4),))

        assert every_name_by_artist(paths, cache, genreless) == frozenset()


def test_a_recording_never_fetched_waits_rather_than_borrowing(tmp_path: Path) -> None:
    """As in choose: an unfetched recording may have names of its own."""
    pending = song(None, LANTERN, title="Pending", mbid_=mbid(207))
    paths = [write_manifest(tmp_path, "night", song("ZZX0Q2700001", LANTERN, title="One"), pending)]
    with Cache.open(tmp_path / "mb.sqlite") as cache:
        cache.put_export_genres({"ZZX0Q2700001": ("aaa",)})

        assert every_name_by_artist(paths, cache, pending) == frozenset()
