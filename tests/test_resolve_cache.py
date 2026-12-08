"""The cache's one promise: pay for a lookup once, and never for a miss."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import pytest

from deadwax.resolve.cache import (
    DEFAULT_NEGATIVE_TTL,
    SCHEMA,
    Cache,
    Cached,
    CacheError,
    NamedArtist,
)
from deadwax.resolve.musicbrainz import Genre

if TYPE_CHECKING:
    from pathlib import Path

ISRC = "GBAYE0601498"
MBID = "b9ad642e-b012-41c7-b72a-42cf4911f9ff"


def test_a_resolution_survives_the_process_that_made_it(tmp_path: Path) -> None:
    path = tmp_path / "cache" / "mb.sqlite"

    with Cache.open(path) as cache:
        cache.put(ISRC, MBID)

    with Cache.open(path) as reopened:
        assert reopened.get(ISRC) == Cached(MBID)


def test_an_unknown_isrc_reads_back_as_a_miss(tmp_path: Path) -> None:
    with Cache.open(tmp_path / "mb.sqlite") as cache:
        assert cache.get(ISRC) is None


def test_the_cache_directory_is_created_rather_than_demanded(tmp_path: Path) -> None:
    path = tmp_path / "nested" / "deeper" / "mb.sqlite"

    with Cache.open(path) as cache:
        cache.put(ISRC, MBID)

    assert path.is_file()


def test_resolving_the_same_isrc_twice_leaves_one_row(tmp_path: Path) -> None:
    """MusicBrainz merging two recordings must not make the cache ambiguous."""
    path = tmp_path / "mb.sqlite"
    other = "f0c9e2b7-5d3a-4c81-9f6e-2a7b4d8c1e55"

    with Cache.open(path) as cache:
        cache.put(ISRC, MBID)
        cache.put(ISRC, other)
        assert cache.get(ISRC) == Cached(other)

    with sqlite3.connect(path) as connection:
        assert connection.execute("SELECT count(*) FROM isrc_recording").fetchone()[0] == 1


def test_a_write_is_committed_before_the_next_lookup_is_made(tmp_path: Path) -> None:
    """A run killed mid-flight must not have to buy back the requests it made."""
    path = tmp_path / "mb.sqlite"
    cache = Cache.open(path)
    cache.put(ISRC, MBID)

    # A second connection sees it only if the first one committed.
    with sqlite3.connect(path) as connection:
        stored = connection.execute(
            "SELECT recording_mbid FROM isrc_recording WHERE isrc = ?", (ISRC,)
        ).fetchone()

    assert stored[0] == MBID
    cache.close()


@pytest.mark.parametrize(
    "stored",
    [
        "not-an-mbid",
        "'; DROP TABLE isrc_recording; --",
        "",
        "b9ad642e-b012-41c7",
        f"{MBID}\n",
    ],
)
def test_a_row_that_is_not_an_mbid_is_a_miss_rather_than_a_value(
    tmp_path: Path, stored: str, caplog: pytest.LogCaptureFixture
) -> None:
    """Nothing else validates this file, so it is the one way a non-identifier
    could reach a manifest that is meant to outlive the program."""
    path = tmp_path / "mb.sqlite"
    with sqlite3.connect(path) as connection:
        for statement in SCHEMA:
            connection.execute(statement)
        connection.execute(
            "INSERT INTO isrc_recording VALUES (?, ?, ?)", (ISRC, stored, "2026-09-13T00:00:00")
        )

    with Cache.open(path) as cache:
        assert cache.get(ISRC) is None
    assert ISRC in caplog.text


def test_a_miss_heals_the_row_that_caused_it(tmp_path: Path) -> None:
    """A fresh lookup overwrites the bad value rather than leaving it to recur."""
    path = tmp_path / "mb.sqlite"
    with Cache.open(path) as cache:
        cache.put(ISRC, "not-an-mbid")
        assert cache.get(ISRC) is None
        cache.put(ISRC, MBID)
        assert cache.get(ISRC) == Cached(MBID)


def test_a_file_that_is_not_a_database_is_reported_not_crashed(tmp_path: Path) -> None:
    path = tmp_path / "mb.sqlite"
    path.write_text("this is not a database")

    with pytest.raises(CacheError, match="could not open"):
        Cache.open(path)


def test_a_closed_cache_reports_rather_than_raising_sqlite_internals(tmp_path: Path) -> None:
    cache = Cache.open(tmp_path / "mb.sqlite")
    cache.close()

    with pytest.raises(CacheError, match="could not read"):
        cache.get(ISRC)


def test_closing_twice_is_not_an_error(tmp_path: Path) -> None:
    """close() runs from __exit__, including on the way out of a failed run."""
    cache = Cache.open(tmp_path / "mb.sqlite")
    cache.close()
    cache.close()


# --- the exports' genre names (#222) ------------------------------------------


def test_an_exports_names_survive_in_their_order(tmp_path: Path) -> None:
    path = tmp_path / "mb.sqlite"
    with Cache.open(path) as cache:
        cache.put_export_genres({ISRC: ("velvet drift", "ashgaze")})

    with Cache.open(path) as cache:
        assert cache.export_genres(ISRC) == ("velvet drift", "ashgaze")


def test_a_later_read_replaces_what_it_names_and_keeps_the_rest(tmp_path: Path) -> None:
    other = "ZZX0Q2600009"
    with Cache.open(tmp_path / "mb.sqlite") as cache:
        cache.put_export_genres({ISRC: ("velvet drift",), other: ("moss pop",)})
        cache.put_export_genres({ISRC: ("ashgaze", "quillcore")})

        assert cache.export_genres(ISRC) == ("ashgaze", "quillcore")
        assert cache.export_genres(other) == ("moss pop",)


def test_an_isrc_no_export_named_has_no_names(tmp_path: Path) -> None:
    with Cache.open(tmp_path / "mb.sqlite") as cache:
        assert cache.export_genres(ISRC) == ()


def test_a_damaged_export_row_reads_as_no_names(tmp_path: Path) -> None:
    path = tmp_path / "mb.sqlite"
    Cache.open(path).close()
    with sqlite3.connect(path) as connection:
        connection.execute(
            "INSERT INTO isrc_export_genres VALUES (?, ?, ?)", (ISRC, "not json", "2026-12-01")
        )

    with Cache.open(path) as cache:
        assert cache.export_genres(ISRC) == ()


# --- the artist name table (#230) ---------------------------------------------

ARTIST = "a1a1a1a1-0000-4000-8000-000000000001"


def test_an_artist_found_by_name_is_kept_with_its_genres(tmp_path: Path) -> None:
    path = tmp_path / "mb.sqlite"

    with Cache.open(path) as cache:
        cache.put_artist_name("velvet harbour", ARTIST, (Genre("harbour pop", 2),))

    with Cache.open(path) as reopened:
        assert reopened.artist_by_name("velvet harbour") == NamedArtist(ARTIST)
        assert reopened.artist_genres(ARTIST) == (Genre("harbour pop", 2),)


def test_a_name_never_searched_for_is_unknown(tmp_path: Path) -> None:
    with Cache.open(tmp_path / "mb.sqlite") as cache:
        assert cache.artist_by_name("velvet harbour") is None


def test_a_name_that_found_nobody_is_believed_for_the_negative_lifetime(tmp_path: Path) -> None:
    with Cache.open(tmp_path / "mb.sqlite") as cache:
        cache.put_artist_unmatched("nobody")
        assert cache.artist_by_name("nobody") == NamedArtist(None)


def test_a_name_that_found_nobody_is_searched_again_once_stale(tmp_path: Path) -> None:
    path = tmp_path / "mb.sqlite"
    with Cache.open(path) as cache:
        cache.put_artist_unmatched("nobody")
    stale = (datetime.now(UTC) - DEFAULT_NEGATIVE_TTL - timedelta(days=1)).isoformat()
    with sqlite3.connect(path) as connection:
        connection.execute("UPDATE artist_name SET checked_at = ?", (stale,))

    with Cache.open(path) as cache:
        assert cache.artist_by_name("nobody") is None


def test_a_name_row_that_is_not_an_mbid_is_searched_again(tmp_path: Path) -> None:
    path = tmp_path / "mb.sqlite"
    with Cache.open(path) as cache:
        cache.put_artist_name("velvet harbour", ARTIST, ())
    with sqlite3.connect(path) as connection:
        connection.execute("UPDATE artist_name SET artist_mbid = 'not-an-id'")

    with Cache.open(path) as cache:
        assert cache.artist_by_name("velvet harbour") is None
