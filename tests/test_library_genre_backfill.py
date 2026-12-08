"""The scenarios #26 specified for files on disk, driven through the CLI.

``resolve --genres`` caches what MusicBrainz lists; ``deadwax library --write``
copies the genres the rule keeps into every file that carries none. The cache
here is filled from the same recorded answers the resolve tests replay, and
every file is real Opus, read back through mutagen.
"""

from __future__ import annotations

import json
from dataclasses import replace
from typing import TYPE_CHECKING

import pytest
from conftest import (
    MASSIVE_ATTACK_MBID,
    TEARDROP_BARE_MBID,
    TEARDROP_MBID,
    TEST_CONTACT,
    FakeClock,
    RecordedMusicBrainz,
    audio_packets,
)

from deadwax.command import EXIT_FAILURE, EXIT_OK
from deadwax.library import identity, tagging
from deadwax.resolve.cache import Cache
from deadwax.resolve.musicbrainz import (
    ArtistGenres,
    Genre,
    MusicBrainzClient,
    RateLimiter,
    RecordingGenres,
)
from deadwax.snapshot import manifest
from deadwax.snapshot.manifest import Manifest, Track

if TYPE_CHECKING:
    from pathlib import Path

    from conftest import LibraryRun

ISRC = "GBAAA9800151"
OTHER_ISRC = "GBAAA0500123"
ARTIST_GENRES = ("tidal hum", "emberlit", "dovetone")
EXPORT_GENRES = ("velvet drone", "harbourcore")
LOCAL_KEY = "DW0123456789ABCD"


def row(mbid: str | None, isrc: str = ISRC, position: int = 0) -> Track:
    return Track(
        position=position,
        isrc=isrc,
        spotify_id=None,
        title="Teardrop",
        artists=("Massive Attack",),
        album="Mezzanine",
        album_artist="Massive Attack",
        duration_ms=330_000,
        added_at=None,
        musicbrainz_recording_id=mbid,
    )


def given_manifest(run: LibraryRun, *tracks: Track) -> None:
    manifest.write(
        run.manifests / "late-night.json", Manifest("late-night", None, "listener", None, tracks)
    )


def given_file(run: LibraryRun, isrc: str = ISRC) -> Path:
    """A file acquire wrote: identity and fingerprint, no MBID, no genre."""
    path = run.given_file(f"Massive Attack/Mezzanine/Teardrop [{isrc}].opus")
    tagging.write_identity(path, isrc, source="spotify")
    tagging.write_fields(
        path,
        {
            tagging.FINGERPRINT_FIELD: "AQADalready",
            # Measured already (#47), so the gain is not what these tests see written.
            tagging.GAIN_FIELD: "+23.10 dB",
            tagging.PEAK_FIELD: "0.012882",
        },
    )
    return path


def given_fetched(run: LibraryRun, api: RecordedMusicBrainz, clock: FakeClock, *mbids: str) -> None:
    """What ``resolve --genres`` leaves in the cache, from the recorded answers."""
    client = MusicBrainzClient(
        TEST_CONTACT, api, limiter=RateLimiter(sleep=clock.sleep, clock=clock)
    )
    with Cache.open(run.cache) as cache:
        for mbid in mbids:
            cache.put_genres(mbid, client.recording_genres(mbid))


def given_exported(run: LibraryRun, names: dict[str, tuple[str, ...]]) -> None:
    """What ``resolve --genres`` keeps from the exports, without MusicBrainz."""
    with Cache.open(run.cache) as cache:
        cache.put_export_genres(names)


def given_cached(run: LibraryRun, mbid: str, answer: RecordingGenres) -> None:
    with Cache.open(run.cache) as cache:
        cache.put_genres(mbid, answer)


# --- Scenario: a recording with genres gets them on the file ----------------


def test_a_file_gets_its_recordings_genres_highest_votes_first(
    library_run: LibraryRun, musicbrainz_api: RecordedMusicBrainz, mb_clock: FakeClock
) -> None:
    given_manifest(library_run, row(TEARDROP_MBID))
    path = given_file(library_run)
    given_fetched(library_run, musicbrainz_api, mb_clock, TEARDROP_MBID)

    assert library_run("--write") == EXIT_OK

    assert tagging.read_genres(path) == ("emberlit", "tidal hum")


def test_the_audio_is_untouched_by_the_genre_backfill(
    library_run: LibraryRun, musicbrainz_api: RecordedMusicBrainz, mb_clock: FakeClock
) -> None:
    given_manifest(library_run, row(TEARDROP_MBID))
    path = given_file(library_run)
    given_fetched(library_run, musicbrainz_api, mb_clock, TEARDROP_MBID)
    before = audio_packets(path)

    library_run("--write")

    assert audio_packets(path) == before


def test_the_file_also_gains_the_mbid_the_genres_were_chosen_for(
    library_run: LibraryRun, musicbrainz_api: RecordedMusicBrainz, mb_clock: FakeClock
) -> None:
    given_manifest(library_run, row(TEARDROP_MBID))
    path = given_file(library_run)
    given_fetched(library_run, musicbrainz_api, mb_clock, TEARDROP_MBID)

    library_run("--write")

    assert tagging.read_field(path, tagging.MBID_FIELD) == TEARDROP_MBID


def test_an_mbid_already_on_the_file_is_the_one_its_genres_come_from(
    library_run: LibraryRun, musicbrainz_api: RecordedMusicBrainz, mb_clock: FakeClock
) -> None:
    """No manifest names this file; the MBID it carries is enough."""
    path = given_file(library_run)
    tagging.write_fields(path, {tagging.MBID_FIELD: TEARDROP_BARE_MBID})
    given_fetched(library_run, musicbrainz_api, mb_clock, TEARDROP_BARE_MBID)

    library_run("--write")

    assert tagging.read_genres(path) == ARTIST_GENRES


# --- Scenario: a recording without genres falls back to its artist ----------


def test_a_file_whose_recording_lists_none_gets_its_artists(
    library_run: LibraryRun,
    musicbrainz_api: RecordedMusicBrainz,
    mb_clock: FakeClock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    given_manifest(library_run, row(TEARDROP_BARE_MBID))
    path = given_file(library_run)
    given_fetched(library_run, musicbrainz_api, mb_clock, TEARDROP_BARE_MBID)

    library_run("--write")

    assert tagging.read_genres(path) == ARTIST_GENRES
    assert "genres: 0 file(s) gained their recording's, 1 their artists'" in caplog.text


# --- Scenario: a recording with only single-vote genres no longer gets nothing (#225)


def test_a_file_whose_genres_all_have_one_vote_gets_them_rather_than_none(
    library_run: LibraryRun, caplog: pytest.LogCaptureFixture
) -> None:
    given_manifest(library_run, row(TEARDROP_MBID))
    path = given_file(library_run)
    given_cached(
        library_run,
        TEARDROP_MBID,
        RecordingGenres(genres=(Genre("brindle", 1), Genre("pebblewave", 1))),
    )

    assert library_run("--write") == EXIT_OK

    assert tagging.read_genres(path) == ("brindle", "pebblewave")
    assert "genres: 1 file(s) gained their recording's" in caplog.text


def test_a_file_whose_single_vote_recording_has_a_voted_artist_gets_the_artists(
    library_run: LibraryRun, caplog: pytest.LogCaptureFixture
) -> None:
    given_manifest(library_run, row(TEARDROP_MBID))
    path = given_file(library_run)
    given_cached(
        library_run,
        TEARDROP_MBID,
        RecordingGenres(
            genres=(Genre("brindle", 1),),
            artists=(ArtistGenres(MASSIVE_ATTACK_MBID, (Genre("tidal hum", 2),)),),
        ),
    )

    library_run("--write")

    assert tagging.read_genres(path) == ("tidal hum",)
    assert "0 file(s) gained their recording's, 1 their artists'" in caplog.text


# --- Misuse: a genre already on the file ------------------------------------


def test_a_genre_already_on_a_file_is_left_and_reported(
    library_run: LibraryRun,
    musicbrainz_api: RecordedMusicBrainz,
    mb_clock: FakeClock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    given_manifest(library_run, row(TEARDROP_MBID))
    path = given_file(library_run)
    # Another tagger's: a genre and no record of deadwax writing it.
    tagging.write_fields(path, {tagging.MBID_FIELD: TEARDROP_MBID, tagging.GENRE_FIELD: "shoegaze"})
    given_fetched(library_run, musicbrainz_api, mb_clock, TEARDROP_MBID)
    before = path.read_bytes()

    library_run("--write")

    assert path.read_bytes() == before
    assert "1 file(s) already carry a genre deadwax did not record writing" in caplog.text


# --- What a run reports and what a second one costs --------------------------


def test_the_report_counts_every_reason_a_file_got_a_genre_or_did_not(
    library_run: LibraryRun,
    musicbrainz_api: RecordedMusicBrainz,
    mb_clock: FakeClock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    unfetched = "4c1d6a6e-7f1d-4a0e-9a3d-1f8b2c5d9e11"
    bare = "b9ad642e-b012-41c7-b72a-42cf4911f9ff"
    isrcs = ["GBAAA9800001", "GBAAA9800002", "GBAAA9800003", "GBAAA9800004", "GBAAA9800005"]
    mbids = [TEARDROP_MBID, TEARDROP_BARE_MBID, None, bare, unfetched]
    given_manifest(
        library_run,
        # An artist each, so no row lends another its genres (#229).
        *(
            replace(row(mbid, isrc, position), artists=(f"Artist {position}",))
            for position, (mbid, isrc) in enumerate(zip(mbids, isrcs, strict=True))
        ),
    )
    for isrc in isrcs:
        given_file(library_run, isrc)
    # Tagged by another tool, or from a playlist since archived: no manifest names it.
    unlisted = given_file(library_run, "GBAAA9800006")
    tagging.write_fields(unlisted, {tagging.MBID_FIELD: "3a8d1c40-6b29-4f7e-8d05-9c1b7e2a4f68"})
    given_fetched(library_run, musicbrainz_api, mb_clock, TEARDROP_MBID, TEARDROP_BARE_MBID)
    # Asked, and neither the recording nor its artists list any genre.
    given_cached(library_run, bare, RecordingGenres())
    # No manifest, no MBID, but an export names its ISRC.
    given_file(library_run, "GBAAA9800007")
    given_exported(library_run, {"GBAAA9800007": EXPORT_GENRES})
    # A derived key and no MBID: no rung can apply.
    given_file(library_run, LOCAL_KEY)

    library_run("--write")

    assert (
        "genres: 1 file(s) gained their recording's, 1 their artists', 1 the Spotify "
        "export's; 1 have no recording MBID and an ISRC no export lists, 1 neither an "
        "ISRC nor a recording MBID, 1 no genre listed for the recording or its artists, "
        "1 an MBID whose genres 'deadwax resolve --genres' has not fetched yet, and 1 an "
        "MBID no manifest names, which it never fetches"
    ) in caplog.text


def test_an_mbid_in_a_manifest_in_another_case_still_finds_its_genres(
    library_run: LibraryRun, musicbrainz_api: RecordedMusicBrainz, mb_clock: FakeClock
) -> None:
    """The cache is keyed lower case; a hand-edited manifest need not be."""
    given_manifest(library_run, row(TEARDROP_MBID.upper()))
    path = given_file(library_run)
    given_fetched(library_run, musicbrainz_api, mb_clock, TEARDROP_MBID)

    library_run("--write")

    assert tagging.read_genres(path) == ("emberlit", "tidal hum")


def test_a_failed_genre_write_leaves_the_whole_file_as_it_was(
    library_run: LibraryRun,
    musicbrainz_api: RecordedMusicBrainz,
    mb_clock: FakeClock,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """One save per file: the MBID is not written without the genres beside it,
    so the counts the run reports are what is on disk."""
    given_manifest(library_run, row(TEARDROP_MBID))
    path = given_file(library_run)
    given_fetched(library_run, musicbrainz_api, mb_clock, TEARDROP_MBID)
    before = path.read_bytes()

    def refuse(*_: object) -> None:
        raise ValueError("no room for a genre")

    monkeypatch.setattr(tagging, "_put_genres", refuse)

    assert library_run("--write") == EXIT_FAILURE

    assert path.read_bytes() == before
    assert "recording MBID: 0 file(s) gained it" in caplog.text
    assert "genres: 0 file(s) gained their recording's" in caplog.text
    assert "no room for a genre" in caplog.text


def test_a_dry_run_counts_the_genres_and_writes_none(
    library_run: LibraryRun,
    musicbrainz_api: RecordedMusicBrainz,
    mb_clock: FakeClock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    given_manifest(library_run, row(TEARDROP_MBID))
    path = given_file(library_run)
    given_fetched(library_run, musicbrainz_api, mb_clock, TEARDROP_MBID)
    before = path.read_bytes()

    assert library_run() == EXIT_OK

    assert path.read_bytes() == before
    assert "genres: 1 file(s) would gain their recording's" in caplog.text


def test_a_second_run_changes_nothing(
    library_run: LibraryRun, musicbrainz_api: RecordedMusicBrainz, mb_clock: FakeClock
) -> None:
    given_manifest(library_run, row(TEARDROP_MBID))
    path = given_file(library_run)
    given_fetched(library_run, musicbrainz_api, mb_clock, TEARDROP_MBID)
    library_run("--write")
    after_first = path.read_bytes()

    assert library_run("--write") == EXIT_OK

    assert path.read_bytes() == after_first


def test_without_a_cache_no_genre_is_written_and_none_is_created(
    library_run: LibraryRun, caplog: pytest.LogCaptureFixture
) -> None:
    given_manifest(library_run, row(TEARDROP_MBID))
    path = given_file(library_run)

    assert library_run("--write") == EXIT_OK

    assert tagging.read_genres(path) == ()
    assert not library_run.cache.exists()
    assert "no MusicBrainz cache" in caplog.text
    assert "genres:" not in caplog.text


# --- Scenario: a file with no recording MBID is tagged from the export (#226)


def test_a_file_with_no_mbid_is_tagged_from_the_export(
    library_run: LibraryRun, caplog: pytest.LogCaptureFixture
) -> None:
    path = given_file(library_run)
    given_exported(library_run, {ISRC: EXPORT_GENRES})

    assert library_run("--write") == EXIT_OK

    assert tagging.read_genres(path) == EXPORT_GENRES
    assert tagging.read_genres_written(path) == EXPORT_GENRES
    assert tagging.read_field(path, tagging.MBID_FIELD) is None
    assert "1 the Spotify export's" in caplog.text


def test_the_export_wins_over_musicbrainz_on_the_file(
    library_run: LibraryRun, musicbrainz_api: RecordedMusicBrainz, mb_clock: FakeClock
) -> None:
    given_manifest(library_run, row(TEARDROP_MBID))
    path = given_file(library_run)
    given_fetched(library_run, musicbrainz_api, mb_clock, TEARDROP_MBID)
    given_exported(library_run, {ISRC: EXPORT_GENRES})

    library_run("--write")

    assert tagging.read_genres(path) == EXPORT_GENRES


def test_a_derived_key_is_never_asked_of_the_export(
    library_run: LibraryRun, caplog: pytest.LogCaptureFixture
) -> None:
    path = given_file(library_run, LOCAL_KEY)
    given_exported(library_run, {LOCAL_KEY: EXPORT_GENRES})

    library_run("--write")

    assert tagging.read_genres(path) == ()
    assert "1 neither an ISRC nor a recording MBID" in caplog.text


def test_a_musicbrainz_write_records_its_genres_too(
    library_run: LibraryRun, musicbrainz_api: RecordedMusicBrainz, mb_clock: FakeClock
) -> None:
    given_manifest(library_run, row(TEARDROP_MBID))
    path = given_file(library_run)
    given_fetched(library_run, musicbrainz_api, mb_clock, TEARDROP_MBID)

    library_run("--write")

    assert tagging.read_genres_written(path) == ("emberlit", "tidal hum")


# --- Scenario: a blank genre tag is no genre ---------------------------------


def test_a_blank_genre_tag_is_tagged_as_a_file_with_none_is(library_run: LibraryRun) -> None:
    path = given_file(library_run)
    tagging.write_fields(path, {tagging.GENRE_FIELD: ""})
    assert tagging.read_genres(path) == ("",)
    given_exported(library_run, {ISRC: EXPORT_GENRES})

    library_run("--write")

    assert tagging.read_genres(path) == EXPORT_GENRES
    assert tagging.read_genres_written(path) == EXPORT_GENRES


# --- Scenario: a file already carrying a genre is left -----------------------


def test_a_file_with_one_non_blank_genre_among_blanks_is_left(
    library_run: LibraryRun, caplog: pytest.LogCaptureFixture
) -> None:
    path = given_file(library_run)
    tagging.write_genres(path, ("", "shoegaze"))
    given_exported(library_run, {ISRC: EXPORT_GENRES})

    library_run("--write")

    assert tagging.read_genres(path) == ("", "shoegaze")
    # Deadwax's, blanks dropped from both lists, so counted for a refresh (#239).
    assert "1 file(s) carry a genre deadwax wrote that a refresh would change" in caplog.text


def test_a_file_carrying_a_genre_gains_no_record(library_run: LibraryRun) -> None:
    path = given_file(library_run)
    given_exported(library_run, {ISRC: EXPORT_GENRES})
    tagging.write_fields(path, {tagging.GENRE_FIELD: "shoegaze"})
    before = path.read_bytes()

    library_run("--write")

    assert path.read_bytes() == before
    assert tagging.read_genres_written(path) == ()


# --- Scenario: a file with no ISRC and no MBID takes its artist's (#229) -----


def test_a_file_with_neither_identity_takes_its_artists_other_songs_genres(
    library_run: LibraryRun, caplog: pytest.LogCaptureFixture
) -> None:
    uploaded = replace(row(None), isrc=None, title="Uploaded Live", position=2)
    key = identity.key_for(uploaded)
    assert key is not None
    given_manifest(
        library_run,
        row(None, "GBAAA9800001", 0),
        replace(row(None, "GBAAA9800002", 1), artists=("MASSIVE ATTACK",)),
        uploaded,
    )
    path = given_file(library_run, key)
    given_exported(library_run, {"GBAAA9800001": EXPORT_GENRES, "GBAAA9800002": EXPORT_GENRES})
    before = {p: p.read_bytes() for p in library_run.manifests.glob("*.json")}

    assert library_run("--write") == EXIT_OK

    # Two songs carry each name, so they come in name order.
    assert tagging.read_genres(path) == tuple(sorted(EXPORT_GENRES))
    assert tagging.read_genres_written(path) == tuple(sorted(EXPORT_GENRES))
    assert {p: p.read_bytes() for p in library_run.manifests.glob("*.json")} == before
    assert "0 neither an ISRC nor a recording MBID" in caplog.text


def test_an_unfetched_recording_waits_rather_than_taking_its_artists_songs(
    library_run: LibraryRun, caplog: pytest.LogCaptureFixture
) -> None:
    """A file tagged now is never rewritten, so the recording's own answer,
    once fetched, would never reach it."""
    given_manifest(
        library_run,
        row(TEARDROP_MBID),
        row(None, "GBAAA9800001", 1),
        row(None, "GBAAA9800002", 2),
    )
    path = given_file(library_run)
    given_exported(library_run, {"GBAAA9800001": EXPORT_GENRES, "GBAAA9800002": EXPORT_GENRES})

    library_run("--write")

    assert tagging.read_genres(path) == ()
    assert "1 an MBID whose genres 'deadwax resolve --genres' has not fetched yet" in caplog.text


# --- #239: --refresh-genres rewrites the tags deadwax recorded writing ------

NAMES = ("tidal hum", "emberlit")
WITH_FAMILY = ("electronic", "tidal hum", "emberlit")


def given_home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, *rows: str) -> Path:
    """A home whose genres.csv gives ``rows`` their parents, and where a refresh journals."""
    home = tmp_path / "home"
    home.mkdir()
    (home / "genres.csv").write_text("\n".join(("genre,parent", *rows)) + "\n")
    monkeypatch.setenv("DEADWAX_HOME", str(home))
    return home


def given_deadwax_tagged(run: LibraryRun, *values: str) -> Path:
    """A file deadwax tagged before the names had a family: tag and record equal."""
    path = given_file(run)
    tagging.write_genres(path, values)
    return path


def journal(home: Path) -> list[dict[str, object]]:
    lines = (home / "cache/library/genre-refreshes.jsonl").read_text().splitlines()
    return [json.loads(line) for line in lines]


def test_a_tag_deadwax_wrote_with_no_family_is_refreshed(
    library_run: LibraryRun,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    given_home(monkeypatch, tmp_path, "tidal hum,electronic", "emberlit,electronic")
    path = given_deadwax_tagged(library_run, *NAMES)
    given_exported(library_run, {ISRC: NAMES})

    assert library_run("--write", "--refresh-genres") == EXIT_OK

    assert tagging.read_genres(path) == WITH_FAMILY
    assert tagging.read_genres_written(path) == WITH_FAMILY
    assert f"{path}: genre tidal hum; emberlit refreshed to electronic; tidal hum; emberlit" in (
        caplog.text
    )


def test_a_refresh_records_each_files_old_values_under_the_home(
    library_run: LibraryRun, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Pre-mortem: a terminal's scrollback is not where an old value may only live."""
    home = given_home(monkeypatch, tmp_path, "tidal hum,electronic", "emberlit,electronic")
    path = given_deadwax_tagged(library_run, *NAMES)
    given_exported(library_run, {ISRC: NAMES})

    library_run("--write", "--refresh-genres")

    [entry] = journal(home)
    assert entry["path"] == str(path)
    assert entry["key"] == ISRC
    assert entry["old"] == list(NAMES)
    assert entry["new"] == list(WITH_FAMILY)


def test_a_refresh_that_cannot_record_the_old_values_rewrites_nothing(
    library_run: LibraryRun, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    home = given_home(monkeypatch, tmp_path, "tidal hum,electronic", "emberlit,electronic")
    (home / "cache/library/genre-refreshes.jsonl").mkdir(parents=True)
    path = given_deadwax_tagged(library_run, *NAMES)
    given_exported(library_run, {ISRC: NAMES})
    before = path.read_bytes()

    assert library_run("--write", "--refresh-genres") == EXIT_FAILURE

    assert path.read_bytes() == before


def test_without_the_flag_a_tag_deadwax_wrote_is_left_and_counted(
    library_run: LibraryRun,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    given_home(monkeypatch, tmp_path, "tidal hum,electronic", "emberlit,electronic")
    path = given_deadwax_tagged(library_run, *NAMES)
    given_exported(library_run, {ISRC: NAMES})
    before = path.read_bytes()

    assert library_run("--write") == EXIT_OK

    assert path.read_bytes() == before
    assert "1 file(s) carry a genre deadwax wrote that a refresh would change" in caplog.text


def test_a_tag_the_owner_edited_after_deadwax_wrote_it_is_kept(
    library_run: LibraryRun,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    given_home(monkeypatch, tmp_path, "tidal hum,electronic", "emberlit,electronic")
    path = given_deadwax_tagged(library_run, *NAMES)
    tagging.write_fields(path, {tagging.GENRE_FIELD: "shoegaze"})
    given_exported(library_run, {ISRC: NAMES})

    assert library_run("--write", "--refresh-genres") == EXIT_OK

    assert tagging.read_genres(path) == ("shoegaze",)
    assert tagging.read_genres_written(path) == NAMES
    assert "1 file(s) already carry a genre deadwax did not record writing" in caplog.text


def test_the_order_of_values_makes_a_tag_someone_elses(
    library_run: LibraryRun, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    given_home(monkeypatch, tmp_path, "tidal hum,electronic", "emberlit,electronic")
    path = given_deadwax_tagged(library_run, *NAMES)
    _reorder_genre_tag(path)
    given_exported(library_run, {ISRC: NAMES})

    library_run("--write", "--refresh-genres")

    assert tagging.read_genres(path) == tuple(reversed(NAMES))


def _reorder_genre_tag(path: Path) -> None:
    from mutagen.oggopus import OggOpus

    audio = OggOpus(path)
    audio[tagging.GENRE_FIELD] = list(reversed(NAMES))
    audio.save()  # pyright: ignore[reportUnknownMemberType]


def test_a_refresh_never_blanks_a_tag(
    library_run: LibraryRun, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The cache knows nothing for the song now: the tag deadwax wrote stays."""
    given_home(monkeypatch, tmp_path, "tidal hum,electronic", "emberlit,electronic")
    path = given_deadwax_tagged(library_run, *NAMES)
    given_exported(library_run, {OTHER_ISRC: NAMES})
    before = path.read_bytes()

    assert library_run("--write", "--refresh-genres") == EXIT_OK

    assert path.read_bytes() == before


def test_a_second_refresh_changes_nothing(
    library_run: LibraryRun, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    home = given_home(monkeypatch, tmp_path, "tidal hum,electronic", "emberlit,electronic")
    path = given_deadwax_tagged(library_run, *NAMES)
    given_exported(library_run, {ISRC: NAMES})
    library_run("--write", "--refresh-genres")
    before, written_at = path.read_bytes(), path.stat().st_mtime_ns

    assert library_run("--write", "--refresh-genres") == EXIT_OK

    assert path.read_bytes() == before
    assert path.stat().st_mtime_ns == written_at
    assert len(journal(home)) == 1


def test_a_refresh_leaves_the_audio_untouched(
    library_run: LibraryRun, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    given_home(monkeypatch, tmp_path, "tidal hum,electronic", "emberlit,electronic")
    path = given_deadwax_tagged(library_run, *NAMES)
    given_exported(library_run, {ISRC: NAMES})
    before = audio_packets(path)
    tags_before = other_tags(path)

    library_run("--write", "--refresh-genres")

    assert audio_packets(path) == before
    assert other_tags(path) == tags_before
    assert tagging.read_genres(path) == WITH_FAMILY


def other_tags(path: Path) -> dict[str, list[str]]:
    """Every Vorbis comment but the two a refresh rewrites."""
    from mutagen.oggopus import OggOpus

    rewritten = {tagging.GENRE_FIELD, tagging.GENRES_WRITTEN_FIELD}
    pairs: list[tuple[str, str]] = list(OggOpus(path).tags or [])  # pyright: ignore[reportUnknownArgumentType]
    kept: dict[str, list[str]] = {}
    for key, value in pairs:
        if key.lower() not in rewritten:
            kept.setdefault(key.lower(), []).append(value)
    return kept


# --- #240: a tag from before deadwax_genres existed --------------------------

#: The credited artist's genres, which the old rule takes for a recording listing none.
OLD_ARTIST_ANSWER = RecordingGenres(
    artists=(ArtistGenres(MASSIVE_ATTACK_MBID, (Genre("tidal hum", 5), Genre("emberlit", 3))),)
)


def given_exports_read(run: LibraryRun) -> None:
    """A cache ``resolve --genres`` filled with the kept exports, none listing this song."""
    given_exported(run, {OTHER_ISRC: ("brindle",)})


def given_old_tagged(run: LibraryRun, *values: str, mbid: str | None = TEARDROP_MBID) -> Path:
    """A file the build before deadwax_genres tagged: every other field, and the genre alone."""
    from mutagen.oggopus import OggOpus

    path = given_file(run)
    if mbid is not None:
        tagging.write_fields(path, {tagging.MBID_FIELD: mbid})
    audio = OggOpus(path)
    audio[tagging.GENRE_FIELD] = list(values)
    audio.save()  # pyright: ignore[reportUnknownMemberType]
    assert tagging.read_genres_written(path) == ()
    return path


def test_a_tag_deadwax_wrote_before_the_field_existed_is_refreshed(
    library_run: LibraryRun,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    home = given_home(monkeypatch, tmp_path, "tidal hum,electronic", "emberlit,electronic")
    path = given_old_tagged(library_run, *NAMES)
    given_cached(library_run, TEARDROP_MBID, OLD_ARTIST_ANSWER)
    given_exports_read(library_run)

    assert library_run("--write", "--refresh-genres") == EXIT_OK

    assert tagging.read_genres(path) == WITH_FAMILY
    assert tagging.read_genres_written(path) == WITH_FAMILY
    assert f"{path}: genre tidal hum; emberlit refreshed to electronic; tidal hum; emberlit" in (
        caplog.text
    )
    [entry] = journal(home)
    assert (entry["old"], entry["new"]) == (list(NAMES), list(WITH_FAMILY))


def test_the_old_rule_judges_by_the_mbid_the_manifests_resolved(
    library_run: LibraryRun, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    given_home(monkeypatch, tmp_path, "tidal hum,electronic", "emberlit,electronic")
    given_manifest(library_run, row(TEARDROP_MBID))
    path = given_old_tagged(library_run, *NAMES, mbid=None)
    given_cached(library_run, TEARDROP_MBID, OLD_ARTIST_ANSWER)
    given_exports_read(library_run)

    library_run("--write", "--refresh-genres")

    assert tagging.read_genres(path) == WITH_FAMILY
    assert tagging.read_genres_written(path) == WITH_FAMILY


def test_without_the_flag_an_old_tag_is_left_and_counted(
    library_run: LibraryRun,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    given_home(monkeypatch, tmp_path, "tidal hum,electronic", "emberlit,electronic")
    path = given_old_tagged(library_run, *NAMES)
    given_cached(library_run, TEARDROP_MBID, OLD_ARTIST_ANSWER)
    before = path.read_bytes()

    assert library_run("--write") == EXIT_OK

    assert path.read_bytes() == before
    assert "1 file(s) carry a genre deadwax wrote that a refresh would change" in caplog.text


def test_an_old_tag_that_is_already_right_is_claimed(
    library_run: LibraryRun,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # No row gives the names a family, so today's values are the old rule's.
    home = given_home(monkeypatch, tmp_path)
    path = given_old_tagged(library_run, *NAMES)
    given_cached(library_run, TEARDROP_MBID, OLD_ARTIST_ANSWER)

    assert library_run("--write", "--refresh-genres") == EXIT_OK

    assert tagging.read_genres(path) == NAMES
    assert tagging.read_genres_written(path) == NAMES
    assert "1 genre tag(s) deadwax wrote before it recorded writing them" in caplog.text
    assert not (home / "cache/library/genre-refreshes.jsonl").exists()


def test_a_claimed_tag_is_left_alone_by_a_second_refresh(
    library_run: LibraryRun, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    given_home(monkeypatch, tmp_path)
    path = given_old_tagged(library_run, *NAMES)
    given_cached(library_run, TEARDROP_MBID, OLD_ARTIST_ANSWER)
    library_run("--write", "--refresh-genres")
    before = path.read_bytes()

    library_run("--write", "--refresh-genres")

    assert path.read_bytes() == before


def test_an_old_tag_is_not_claimed_without_the_flag(
    library_run: LibraryRun,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    given_home(monkeypatch, tmp_path)
    path = given_old_tagged(library_run, *NAMES)
    given_cached(library_run, TEARDROP_MBID, OLD_ARTIST_ANSWER)
    before = path.read_bytes()

    library_run("--write")

    assert path.read_bytes() == before
    assert "1 file(s) carry a genre deadwax wrote before it recorded writing them" in caplog.text


def test_the_old_rules_values_in_another_order_are_someone_elses(
    library_run: LibraryRun,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    given_home(monkeypatch, tmp_path, "tidal hum,electronic", "emberlit,electronic")
    path = given_old_tagged(library_run, *reversed(NAMES))
    given_cached(library_run, TEARDROP_MBID, OLD_ARTIST_ANSWER)
    before = path.read_bytes()

    library_run("--write", "--refresh-genres")

    assert path.read_bytes() == before
    assert "1 file(s) already carry a genre deadwax did not record writing" in caplog.text


def test_a_file_the_old_rule_cannot_judge_is_counted_and_left(
    library_run: LibraryRun,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    given_home(monkeypatch, tmp_path, "tidal hum,electronic", "emberlit,electronic")
    # An MBID the cache holds nothing for, though today's rule has an answer.
    path = given_old_tagged(library_run, *NAMES)
    given_exported(library_run, {ISRC: NAMES})
    before = path.read_bytes()

    assert library_run("--write", "--refresh-genres") == EXIT_OK

    assert path.read_bytes() == before
    assert "1 file(s) carry a genre with no record of who wrote it that the old rule " in (
        caplog.text
    )
    assert "already carry a genre deadwax did not record writing" not in caplog.text


def test_a_file_with_no_recording_mbid_cannot_be_told(
    library_run: LibraryRun,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    given_home(monkeypatch, tmp_path)
    path = given_old_tagged(library_run, *NAMES, mbid=None)
    given_exported(library_run, {ISRC: NAMES})
    before = path.read_bytes()

    library_run("--write", "--refresh-genres")

    assert path.read_bytes() == before
    assert "cannot tell, and left as they are" in caplog.text


def test_a_tag_where_the_old_rule_kept_nothing_is_someone_elses(
    library_run: LibraryRun,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The old rule judged, and deadwax wrote nothing: not "cannot tell"."""
    given_home(monkeypatch, tmp_path)
    path = given_old_tagged(library_run, *NAMES)
    given_cached(library_run, TEARDROP_MBID, RecordingGenres(genres=(Genre("brindle", 1),)))
    before = path.read_bytes()

    library_run("--write", "--refresh-genres")

    assert path.read_bytes() == before
    assert "1 file(s) already carry a genre deadwax did not record writing" in caplog.text
    assert "cannot tell" not in caplog.text


# --- #241: corrections reach the files, nothing is blanked, the dry run lists -

THIRD_ISRC = "GBAAA0700042"


def given_someone_elses(run: LibraryRun, isrc: str, *values: str) -> Path:
    """A file carrying every other field, whose genre deadwax never recorded writing."""
    from mutagen.oggopus import OggOpus

    path = given_file(run, isrc)
    tagging.write_fields(path, {tagging.MBID_FIELD: TEARDROP_MBID})
    audio = OggOpus(path)
    audio[tagging.GENRE_FIELD] = list(values)
    audio.save()  # pyright: ignore[reportUnknownMemberType]
    return path


def test_a_tag_someone_else_set_is_kept(
    library_run: LibraryRun,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    given_home(monkeypatch, tmp_path, "tidal hum,electronic", "emberlit,electronic")
    # The old rule yields "tidal hum; emberlit" for the recording, not this.
    path = given_someone_elses(library_run, ISRC, "shoegaze")
    given_cached(library_run, TEARDROP_MBID, OLD_ARTIST_ANSWER)
    given_exports_read(library_run)
    before = path.read_bytes()

    assert library_run("--write", "--refresh-genres") == EXIT_OK

    assert path.read_bytes() == before
    assert "1 file(s) already carry a genre deadwax did not record writing" in caplog.text


def test_a_correction_in_genres_csv_reaches_the_files(
    library_run: LibraryRun, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    home = given_home(monkeypatch, tmp_path)
    path = given_deadwax_tagged(library_run, "tidal hum")
    given_exported(library_run, {ISRC: ("tidal hum",)})
    library_run("--write", "--refresh-genres")
    assert tagging.read_genres(path) == ("tidal hum",)

    (home / "genres.csv").write_text("genre,parent\ntidal hum,electronic\n")
    assert library_run("--write", "--refresh-genres") == EXIT_OK

    assert tagging.read_genres(path) == ("electronic", "tidal hum")
    assert tagging.read_genres_written(path) == ("electronic", "tidal hum")


def test_a_refresh_with_the_cache_deleted_never_blanks_a_tag(
    library_run: LibraryRun, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    given_home(monkeypatch, tmp_path, "tidal hum,electronic", "emberlit,electronic")
    path = given_deadwax_tagged(library_run, *WITH_FAMILY)
    assert not library_run.cache.exists()
    before = path.read_bytes()

    assert library_run("--write", "--refresh-genres") == EXIT_OK

    assert path.read_bytes() == before
    assert tagging.read_genres(path) == WITH_FAMILY
    assert tagging.read_genres_written(path) == WITH_FAMILY


def test_a_tag_whose_choice_was_cleared_is_kept_and_listed(
    library_run: LibraryRun,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Pre-mortem: a wrong guess cleared from the cache stays on the file, so it is shown."""
    given_home(monkeypatch, tmp_path, "tidal hum,electronic", "emberlit,electronic")
    path = given_deadwax_tagged(library_run, *WITH_FAMILY)
    given_exports_read(library_run)
    before = path.read_bytes()

    assert library_run("--refresh-genres") == EXIT_OK

    assert path.read_bytes() == before
    assert "1 file(s) carry a genre deadwax wrote for which nothing is chosen today" in (
        caplog.text
    )
    assert f"  {path}: electronic; tidal hum; emberlit" in caplog.text


def test_a_refresh_from_a_cache_without_the_exports_rewrites_nothing(
    library_run: LibraryRun,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Pre-mortem: Spotify's names are never replaced by MusicBrainz's for want of an export."""
    home = given_home(monkeypatch, tmp_path)
    path = given_deadwax_tagged(library_run, *EXPORT_GENRES)
    tagging.write_fields(path, {tagging.MBID_FIELD: TEARDROP_MBID})
    given_cached(library_run, TEARDROP_MBID, OLD_ARTIST_ANSWER)
    before = path.read_bytes()

    assert library_run("--write", "--refresh-genres") == EXIT_OK

    assert path.read_bytes() == before
    assert "1 genre tag(s) deadwax wrote that today's family and names would change" in (
        caplog.text
    )
    assert "holds no Spotify export's genres" in caplog.text
    assert not (home / "cache/library/genre-refreshes.jsonl").exists()


def test_the_dry_run_lists_and_counts_and_writes_nothing(
    library_run: LibraryRun,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    home = given_home(monkeypatch, tmp_path, "tidal hum,electronic", "emberlit,electronic")
    stale = given_deadwax_tagged(library_run, *NAMES)
    someone_elses = given_someone_elses(library_run, OTHER_ISRC, "shoegaze")
    cannot_tell = given_someone_elses(library_run, THIRD_ISRC, "brindle")
    tagging.write_fields(cannot_tell, {tagging.MBID_FIELD: TEARDROP_BARE_MBID})
    given_cached(library_run, TEARDROP_MBID, OLD_ARTIST_ANSWER)
    given_exported(library_run, {ISRC: NAMES})
    paths = (stale, someone_elses, cannot_tell)
    before = [path.read_bytes() for path in paths]

    assert library_run("--refresh-genres") == EXIT_OK

    assert [path.read_bytes() for path in paths] == before
    assert "1 genre tag(s) deadwax wrote a refresh would change:" in caplog.text
    assert f"  {stale}: tidal hum; emberlit -> electronic; tidal hum; emberlit" in caplog.text
    assert "1 file(s) already carry a genre deadwax did not record writing" in caplog.text
    assert "1 file(s) carry a genre with no record of who wrote it" in caplog.text
    assert str(someone_elses) not in caplog.text
    assert not (home / "cache/library/genre-refreshes.jsonl").exists()


def test_the_dry_run_lists_the_old_tags_a_refresh_would_claim(
    library_run: LibraryRun,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    given_home(monkeypatch, tmp_path)
    path = given_old_tagged(library_run, *NAMES)
    given_cached(library_run, TEARDROP_MBID, OLD_ARTIST_ANSWER)
    before = path.read_bytes()

    library_run("--refresh-genres")

    assert path.read_bytes() == before
    assert f"would record, their values unchanged:\n  {path}: tidal hum; emberlit" in caplog.text


# --- #242: a refused genres.csv stops library before any file ----------------


@pytest.mark.parametrize(
    "flags", [("--write", "--refresh-genres"), ("--refresh-genres",), ()], ids=str
)
def test_a_refused_genres_csv_stops_library_before_any_file_is_opened(
    flags: tuple[str, ...],
    library_run: LibraryRun,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from deadwax.library.audit import Audit

    given_home(
        monkeypatch, tmp_path, "tidal hum,electronic", "emberlit,electronic", "dovetone,pop,rock"
    )
    path = given_deadwax_tagged(library_run, *NAMES)
    given_exported(library_run, {ISRC: NAMES})
    before = path.read_bytes()

    def opened(*_: object, **__: object) -> None:
        raise AssertionError("a library file was opened under a refused genres.csv")

    monkeypatch.setattr(Audit, "run", opened)
    monkeypatch.setattr(Audit, "file", opened)

    assert library_run(*flags) == EXIT_FAILURE

    assert path.read_bytes() == before
    assert "genres.csv line 4" in caplog.text
    assert "No file was read or modified" in caplog.text
