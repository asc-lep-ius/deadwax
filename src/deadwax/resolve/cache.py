"""The ISRC → MBID cache, in SQLite on local disk.

MusicBrainz is limited to one request per second, so the first pass over a
3000-track library is a fifty-minute walk and every pass after it is free. That
asymmetry is the entire reason this file exists: without it, re-resolving would
cost the same as resolving, and nobody re-runs a command that costs an hour.

Misses are stored too, and separately. An ISRC MusicBrainz has no match for
today may well have one next month — MusicBrainz gains coverage over time — so a
miss is remembered with the date it was taken and believed only for
:data:`DEFAULT_NEGATIVE_TTL`. That distinguishes *a later run*, which should ask
again, from *a retry sixty seconds later*, which should not.

Not making that distinction is what deadlocked the first full run (#10): 2131
ISRCs with no match were re-queried from the top on every restart, 12649 times
in all, one of them 31 times, and a run that stopped on a 503 could never climb
back past them to reach anything new.

The file belongs on fast local storage (``cache/mb.sqlite``), not on the media
HDD. What MusicBrainz answered is rebuildable state, and rebuilding it is only
expensive in wall-clock politeness. The genre names read from the Spotify
exports (#222) are the exception: they rebuild only from the exports kept in
``exports/``, never from anything asked, so with those gone the table is the
last copy outside the tags already written.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, Self, cast

from deadwax.resolve.musicbrainz import MBID_PATTERN, Genre

if TYPE_CHECKING:
    from collections.abc import Mapping
    from pathlib import Path
    from types import TracebackType

    from deadwax.resolve.musicbrainz import RecordingGenres

#: Two tables, one direction: what was found, and what was looked for and not
#: found. Separate rather than a nullable column so that a cache written before
#: #10 opens and reads as it always did -- those rows cost an hour of somebody's
#: politeness and a schema migration is not worth risking them for.
SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS isrc_recording (
        isrc           TEXT PRIMARY KEY,
        recording_mbid TEXT NOT NULL,
        resolved_at    TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS isrc_absent (
        isrc       TEXT PRIMARY KEY,
        checked_at TEXT NOT NULL
    )
    """,
    # Genres (#26), raw: every name MusicBrainz listed with its vote count, as
    # a JSON array of [name, votes]. An empty array is an answer -- asked, and
    # nothing listed -- so it is never asked again. The thresholds are applied
    # by whoever reads these, which is what lets them change without a re-fetch.
    """
    CREATE TABLE IF NOT EXISTS recording_genres (
        recording_mbid TEXT PRIMARY KEY,
        genres         TEXT NOT NULL,
        artists        TEXT NOT NULL,
        fetched_at     TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS artist_genres (
        artist_mbid TEXT PRIMARY KEY,
        genres      TEXT NOT NULL,
        fetched_at  TEXT NOT NULL
    )
    """,
    # The names a kept Spotify export lists for an ISRC (#222), as a JSON array
    # in the export's order. Read from files, never asked of anyone.
    """
    CREATE TABLE IF NOT EXISTS isrc_export_genres (
        isrc    TEXT PRIMARY KEY,
        genres  TEXT NOT NULL,
        read_at TEXT NOT NULL
    )
    """,
    # An artist name, folded as deadwax.library.recordings.fold_name folds it,
    # to the one MusicBrainz artist found by it (#230), or NULL for a name that
    # found none, believed for the negative lifetime as a missing ISRC is. Kept
    # for genres alone: an artist found by name never reaches a manifest.
    """
    CREATE TABLE IF NOT EXISTS artist_name (
        folded_name TEXT PRIMARY KEY,
        artist_mbid TEXT,
        checked_at  TEXT NOT NULL
    )
    """,
)

#: What every genre reader asks, created by any :meth:`Cache.open`.
GENRE_TABLES = frozenset({"recording_genres", "artist_genres", "isrc_export_genres"})

#: How long MusicBrainz saying "no recording" is believed. Long enough that a
#: restart, or a week of them, never re-asks; short enough that coverage added
#: upstream is picked up without anyone remembering to clear a cache.
DEFAULT_NEGATIVE_TTL = timedelta(days=30)

logger = logging.getLogger(__name__)


class CacheError(Exception):
    """The cache cannot be opened, read or written."""


@dataclass(frozen=True)
class Cached:
    """What the cache knows about an ISRC.

    ``recording_mbid`` of ``None`` is not absence of knowledge -- it is the
    knowledge that MusicBrainz was asked and had nothing. The caller tells the
    two apart by whether it got a :class:`Cached` at all.
    """

    recording_mbid: str | None


@dataclass(frozen=True)
class NamedArtist:
    """What the cache knows about an artist name: the artist found by it, or that none was.

    ``artist_mbid`` of ``None`` is knowledge, as in :class:`Cached`: MusicBrainz
    was searched for the name, recently, and held no artist of it.
    """

    artist_mbid: str | None


class Cache:
    """A persistent ISRC → Recording MBID map."""

    def __init__(
        self, connection: sqlite3.Connection, negative_ttl: timedelta = DEFAULT_NEGATIVE_TTL
    ) -> None:
        self._connection = connection
        self._negative_ttl = negative_ttl

    @classmethod
    def open(cls, path: Path, negative_ttl: timedelta = DEFAULT_NEGATIVE_TTL) -> Self:
        """Open the cache at ``path``, creating the file and its tables if need be."""
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            connection = sqlite3.connect(path)
            for statement in SCHEMA:
                connection.execute(statement)
            connection.commit()
        except (OSError, sqlite3.Error) as exc:
            raise CacheError(f"could not open the cache at {path}: {exc}") from exc
        return cls(connection, negative_ttl)

    @classmethod
    def open_read_only(cls, path: Path) -> Self:
        """Open the cache at ``path`` for reading alone: never created, never written."""
        try:
            connection = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
        except (OSError, sqlite3.Error) as exc:
            raise CacheError(f"could not open the cache at {path}: {exc}") from exc
        return cls(connection)

    def get(self, isrc: str) -> Cached | None:
        """What is known about ``isrc``, or ``None`` if it must be looked up.

        ``None`` covers both never having asked and having asked so long ago that
        the answer is no longer worth believing. A :class:`Cached` carrying
        ``recording_mbid=None`` is the opposite: MusicBrainz was asked, recently,
        and had nothing.

        A row that is not an MBID is treated as unknown rather than trusted. This
        file is rebuildable local state and nothing else validates it, so it is
        the one path by which something that is not an identifier could reach a
        manifest — and treating it as unknown heals it, because the fresh lookup
        overwrites it.
        """
        found = self._recording(isrc)
        if found is not None:
            return Cached(found)
        return Cached(None) if self._absent_recently(isrc) else None

    def _recording(self, isrc: str) -> str | None:
        try:
            cursor = self._connection.execute(
                "SELECT recording_mbid FROM isrc_recording WHERE isrc = ?", (isrc,)
            )
            row = cast("tuple[Any, ...] | None", cursor.fetchone())
        except sqlite3.Error as exc:
            raise CacheError(f"could not read {isrc} from the cache: {exc}") from exc
        if row is None:
            return None
        stored = row[0]
        if isinstance(stored, str) and MBID_PATTERN.fullmatch(stored):
            return stored
        logger.warning("cached value for %s is not an MBID; looking it up again", isrc)
        return None

    def _absent_recently(self, isrc: str) -> bool:
        """Whether a recorded miss is recent enough to still act on."""
        try:
            cursor = self._connection.execute(
                "SELECT checked_at FROM isrc_absent WHERE isrc = ?", (isrc,)
            )
            row = cast("tuple[Any, ...] | None", cursor.fetchone())
        except sqlite3.Error as exc:
            raise CacheError(f"could not read {isrc} from the cache: {exc}") from exc
        return row is not None and self._recent(row[0], isrc)

    def _recent(self, stamp: object, what: str) -> bool:
        """Whether a miss taken at ``stamp`` is still within the negative lifetime."""
        try:
            checked_at = datetime.fromisoformat(str(stamp))
        except ValueError:
            # An unparseable date is a reason to ask again, not to fail a run.
            logger.warning("cached miss for %s has no readable date; looking it up again", what)
            return False
        if checked_at.tzinfo is None:
            checked_at = checked_at.replace(tzinfo=UTC)
        return datetime.now(UTC) - checked_at < self._negative_ttl

    def put(self, isrc: str, recording_mbid: str) -> None:
        """Record a resolution, committing at once.

        Per-lookup commits rather than one at the end: a run that dies halfway
        must not have to pay again for the requests it already made politely.
        """
        try:
            self._connection.execute(
                "INSERT OR REPLACE INTO isrc_recording (isrc, recording_mbid, resolved_at) "
                "VALUES (?, ?, ?)",
                (isrc, recording_mbid, _now()),
            )
            # An ISRC that resolves is no longer absent. Leaving the old row would
            # not change an answer, since a recording wins, but a cache that
            # contradicts itself is a bad thing to read at 2am.
            self._connection.execute("DELETE FROM isrc_absent WHERE isrc = ?", (isrc,))
            self._connection.commit()
        except sqlite3.Error as exc:
            raise CacheError(f"could not cache {isrc}: {exc}") from exc

    def put_absent(self, isrc: str) -> None:
        """Record that MusicBrainz had no recording for ``isrc``, and when.

        Committed per lookup for the same reason a resolution is: the point of
        writing it down is that a run which dies halfway does not pay again.
        """
        try:
            self._connection.execute(
                "INSERT OR REPLACE INTO isrc_absent (isrc, checked_at) VALUES (?, ?)",
                (isrc, _now()),
            )
            self._connection.commit()
        except sqlite3.Error as exc:
            raise CacheError(f"could not cache the miss for {isrc}: {exc}") from exc

    def put_genres(self, recording_mbid: str, answer: RecordingGenres) -> None:
        """Record a recording's genres and its credited artists', in one commit.

        One commit, so a recording is never cached without the artists its
        fallback would read. An artist credited on many recordings is simply
        rewritten with the latest answer each time it comes back.
        """
        fetched_at = _now()
        try:
            with self._connection:
                self._connection.execute(
                    "INSERT OR REPLACE INTO recording_genres "
                    "(recording_mbid, genres, artists, fetched_at) VALUES (?, ?, ?, ?)",
                    (
                        recording_mbid,
                        _encode(answer.genres),
                        json.dumps([artist.mbid for artist in answer.artists]),
                        fetched_at,
                    ),
                )
                self._connection.executemany(
                    "INSERT OR REPLACE INTO artist_genres (artist_mbid, genres, fetched_at) "
                    "VALUES (?, ?, ?)",
                    [
                        (artist.mbid, _encode(artist.genres), fetched_at)
                        for artist in answer.artists
                    ],
                )
        except sqlite3.Error as exc:
            raise CacheError(f"could not cache the genres of {recording_mbid}: {exc}") from exc

    def recording_genres(self, recording_mbid: str) -> CachedGenres | None:
        """The recording's own genres and credited artists, or ``None`` if never asked.

        A row that does not decode is ``None`` too, as a damaged MBID row is:
        the next genre pass asks again and overwrites it, where reading it as
        empty would hand the recording its artist's genres for good.
        """
        row = self._row(
            "SELECT genres, artists FROM recording_genres WHERE recording_mbid = ?", recording_mbid
        )
        if row is None:
            return None
        genres, artists = _load(row[0]), _load(row[1])
        if genres is None or artists is None:
            logger.warning("cached genres for %s are not readable; asking again", recording_mbid)
            return None
        return CachedGenres(
            genres=_genres(genres),
            artists=tuple(
                mbid for mbid in artists if isinstance(mbid, str) and MBID_PATTERN.fullmatch(mbid)
            ),
        )

    def artist_genres(self, artist_mbid: str) -> tuple[Genre, ...]:
        """Every genre cached for an artist; empty if none, never asked, or unreadable.

        An unreadable artist row heals the next time a recording crediting the
        artist is fetched, which rewrites it.
        """
        row = self._row("SELECT genres FROM artist_genres WHERE artist_mbid = ?", artist_mbid)
        if row is None:
            return ()
        genres = _load(row[0])
        if genres is None:
            logger.warning("cached genres for artist %s are not readable", artist_mbid)
            return ()
        return _genres(genres)

    def put_export_genres(self, names: Mapping[str, tuple[str, ...]]) -> None:
        """Replace the export's names for every ISRC given, in one commit.

        An ISRC not given keeps what it had: an export deleted since an earlier
        run takes nothing out of the cache with it.
        """
        read_at = _now()
        try:
            with self._connection:
                self._connection.executemany(
                    "INSERT OR REPLACE INTO isrc_export_genres (isrc, genres, read_at) "
                    "VALUES (?, ?, ?)",
                    [
                        (isrc, json.dumps(list(listed), ensure_ascii=False), read_at)
                        for isrc, listed in names.items()
                    ],
                )
        except sqlite3.Error as exc:
            raise CacheError(f"could not cache the exports' genres: {exc}") from exc

    def export_genres(self, isrc: str) -> tuple[str, ...]:
        """The names an export lists for ``isrc``, in its order; empty if none or unreadable."""
        row = self._row("SELECT genres FROM isrc_export_genres WHERE isrc = ?", isrc)
        if row is None:
            return ()
        listed = _load(row[0])
        if listed is None:
            logger.warning("cached export genres for %s are not readable", isrc)
            return ()
        return tuple(name for name in listed if isinstance(name, str) and name)

    def artist_by_name(self, folded_name: str) -> NamedArtist | None:
        """The artist found by ``folded_name``, that none was, or ``None`` to ask again.

        ``None`` covers never having searched, a miss older than the negative
        lifetime, and a row whose artist is not an MBID, which the next search
        overwrites.
        """
        row = self._row(
            "SELECT artist_mbid, checked_at FROM artist_name WHERE folded_name = ?", folded_name
        )
        if row is None:
            return None
        stored, checked_at = row
        if stored is None:
            return NamedArtist(None) if self._recent(checked_at, folded_name) else None
        if isinstance(stored, str) and MBID_PATTERN.fullmatch(stored):
            return NamedArtist(stored)
        logger.warning("cached artist for %r is not an MBID; searching again", folded_name)
        return None

    def put_artist_name(
        self, folded_name: str, artist_mbid: str, genres: tuple[Genre, ...]
    ) -> None:
        """Record the artist found by a name and its genres, in one commit.

        One commit, so a name is never cached as found without the genres the
        rung reads for it.
        """
        checked_at = _now()
        try:
            with self._connection:
                self._connection.execute(
                    "INSERT OR REPLACE INTO artist_name (folded_name, artist_mbid, checked_at) "
                    "VALUES (?, ?, ?)",
                    (folded_name, artist_mbid, checked_at),
                )
                self._connection.execute(
                    "INSERT OR REPLACE INTO artist_genres (artist_mbid, genres, fetched_at) "
                    "VALUES (?, ?, ?)",
                    (artist_mbid, _encode(genres), checked_at),
                )
        except sqlite3.Error as exc:
            raise CacheError(f"could not cache the artist named {folded_name!r}: {exc}") from exc

    def put_artist_unmatched(self, folded_name: str) -> None:
        """Record that a search for ``folded_name`` found no artist of that name, and when."""
        try:
            with self._connection:
                self._connection.execute(
                    "INSERT OR REPLACE INTO artist_name (folded_name, artist_mbid, checked_at) "
                    "VALUES (?, NULL, ?)",
                    (folded_name, _now()),
                )
        except sqlite3.Error as exc:
            raise CacheError(f"could not cache the miss for {folded_name!r}: {exc}") from exc

    def holds_export_genres(self) -> bool:
        """Whether any export's names were ever read into this cache."""
        try:
            row = self._connection.execute("SELECT 1 FROM isrc_export_genres LIMIT 1").fetchone()
        except sqlite3.Error as exc:
            raise CacheError(f"could not read the exports' genres from the cache: {exc}") from exc
        return row is not None

    def holds_genre_tables(self) -> bool:
        """Whether the tables the genre readers ask exist: a cache made before #222, or
        an empty file, lacks them until ``resolve --genres`` opens it."""
        try:
            rows = self._connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        except sqlite3.Error as exc:
            raise CacheError(f"could not read the cache's tables: {exc}") from exc
        return {row[0] for row in rows} >= GENRE_TABLES

    def _row(self, query: str, key: str) -> tuple[Any, ...] | None:
        try:
            return cast(
                "tuple[Any, ...] | None", self._connection.execute(query, (key,)).fetchone()
            )
        except sqlite3.Error as exc:
            raise CacheError(f"could not read {key!r} from the cache: {exc}") from exc

    def close(self) -> None:
        try:
            self._connection.close()
        except sqlite3.Error as exc:
            # Everything worth keeping was committed by put(); a failure to hang
            # up is not a reason to fail a run that already did its work.
            logger.debug("could not close the cache cleanly: %s", exc)

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.close()


@dataclass(frozen=True)
class CachedGenres:
    """What the cache holds for one recording: its own genres, and who is credited."""

    genres: tuple[Genre, ...]
    artists: tuple[str, ...]


def _encode(genres: tuple[Genre, ...]) -> str:
    return json.dumps([[genre.name, genre.votes] for genre in genres], ensure_ascii=False)


def _genres(entries: list[Any]) -> tuple[Genre, ...]:
    """Genres back out of a row, dropping any entry that is not ``[name, votes]``."""
    pairs = (cast("list[Any]", entry) for entry in entries if isinstance(entry, list))
    return tuple(
        Genre(pair[0], pair[1])
        for pair in pairs
        if len(pair) == 2
        and isinstance(pair[0], str)
        and isinstance(pair[1], int)
        and not isinstance(pair[1], bool)
    )


def _load(stored: object) -> list[Any] | None:
    """A stored JSON array, or ``None`` if the column holds anything else."""
    try:
        value = json.loads(str(stored))
    except ValueError:
        return None
    return cast("list[Any]", value) if isinstance(value, list) else None


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")
