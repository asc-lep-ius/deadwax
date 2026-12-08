"""LRCLIB's answers, kept in ``cache/lyrics.sqlite`` by identity key.

One row per key: the answer, its text, LRCLIB's id for it, the duration that
was asked and when. LRCLIB's id is provenance; the key is the deadwax identity.

Whether an answer is still fresh:

- *timed* stays fresh while the file's length is within two seconds of the
  duration asked;
- *plain*, *instrumental* and *nothing* stay fresh for 30 days, after which a
  run asks again, so a plain lyric can become a timed one;
- any answer asked at a duration more than two seconds from the file's present
  length is stale: the file was replaced by another cut.

Opened with a busy timeout, because ``acquire --watch`` will write it too (#192).
Lyric text deadwax has no licence to redistribute lives here, which is why
``cache/*.sqlite`` is never committed.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Self

from deadwax.lyrics.lrclib import Answer, Kind

if TYPE_CHECKING:
    from pathlib import Path
    from types import TracebackType

SCHEMA = """
    CREATE TABLE IF NOT EXISTS answers (
        key        TEXT PRIMARY KEY,
        answer     TEXT NOT NULL,
        text       TEXT,
        lrclib_id  INTEGER,
        duration   INTEGER NOT NULL,
        asked_at   TEXT NOT NULL
    )
"""

#: At most one row: LRCLIB's last refusal and the time before which nobody asks.
REFUSAL_SCHEMA = """
    CREATE TABLE IF NOT EXISTS refusal (
        one          INTEGER PRIMARY KEY CHECK (one = 1),
        refused_at   TEXT NOT NULL,
        until        TEXT NOT NULL,
        wait_seconds REAL NOT NULL
    )
"""

#: How long nobody asks after a first refusal, unless Retry-After says longer.
FIRST_REFUSAL_WAIT = timedelta(hours=1)

#: The longest a doubled wait grows to; a longer Retry-After is still honoured.
LONGEST_REFUSAL_WAIT = timedelta(days=1)

#: The longest Retry-After believed, so a hostile header cannot overflow a date.
LONGEST_RETRY_AFTER = timedelta(days=30)

#: How long an answer other than timed is believed.
UNTIMED_LIFETIME = timedelta(days=30)

#: LRCLIB matches a duration within two seconds; so does staleness here.
DURATION_TOLERANCE_SECONDS = 2

BUSY_TIMEOUT_SECONDS = 30.0


class CacheError(Exception):
    """The cache cannot be opened, read or written."""


@dataclass(frozen=True)
class Refusal:
    """LRCLIB's last refusal: when, and the time before which it is not asked."""

    refused_at: datetime
    until: datetime
    wait: timedelta


def next_wait(previous: Refusal | None, retry_after: float | None) -> timedelta:
    """An hour, doubled per refusal with no answer between, up to a day; Retry-After if longer.

    Retry-After is believed up to :data:`LONGEST_RETRY_AFTER`.
    """
    wait = FIRST_REFUSAL_WAIT
    if previous is not None:
        wait = max(wait, min(previous.wait * 2, LONGEST_REFUSAL_WAIT))
    if retry_after is not None:
        wait = max(wait, timedelta(seconds=min(retry_after, LONGEST_RETRY_AFTER.total_seconds())))
    return wait


@dataclass(frozen=True)
class Kept:
    """One kept answer, with what was asked and when."""

    answer: Answer
    duration: int
    asked_at: datetime

    def fresh(self, length: int, now: datetime) -> bool:
        """Whether this answer still holds for a file ``length`` seconds long."""
        if abs(self.duration - length) > DURATION_TOLERANCE_SECONDS:
            return False
        if self.answer.kind is Kind.TIMED:
            return True
        return now - self.asked_at < UNTIMED_LIFETIME


class LyricsCache:
    """The persistent key → answer map."""

    def __init__(self, connection: sqlite3.Connection) -> None:
        self._connection = connection

    @classmethod
    def open(cls, path: Path) -> Self:
        """Open the cache at ``path``, creating the file and its table if need be."""
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            connection = sqlite3.connect(path, timeout=BUSY_TIMEOUT_SECONDS)
            connection.execute(SCHEMA)
            connection.execute(REFUSAL_SCHEMA)
            connection.commit()
        except (OSError, sqlite3.Error) as exc:
            raise CacheError(f"cannot open the lyrics cache at {path}: {exc}") from exc
        return cls(connection)

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.close()

    def close(self) -> None:
        self._connection.close()

    def get(self, key: str) -> Kept | None:
        """The answer kept for ``key``, or ``None`` when it was never asked."""
        try:
            row = self._connection.execute(
                "SELECT answer, text, lrclib_id, duration, asked_at FROM answers WHERE key = ?",
                (key,),
            ).fetchone()
        except sqlite3.Error as exc:
            raise CacheError(f"cannot read the lyrics cache: {exc}") from exc
        if row is None:
            return None
        answer, text, lrclib_id, duration, asked_at = row
        try:
            kind = Kind(answer)
            when = _utc(asked_at)
        except ValueError:
            # A row this build cannot read is no answer: the song is asked again.
            return None
        return Kept(Answer(kind, text, lrclib_id), int(duration), when)

    def put(self, key: str, answer: Answer, duration: int, asked_at: datetime) -> None:
        """Keep ``answer`` for ``key``, replacing whatever was kept before."""
        try:
            with self._connection:
                self._connection.execute(
                    "INSERT OR REPLACE INTO answers "
                    "(key, answer, text, lrclib_id, duration, asked_at) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (
                        key,
                        answer.kind.value,
                        answer.text,
                        answer.lrclib_id,
                        duration,
                        asked_at.astimezone(UTC).isoformat(),
                    ),
                )
        except sqlite3.Error as exc:
            raise CacheError(f"cannot write the lyrics cache: {exc}") from exc

    def refusal(self) -> Refusal | None:
        """The refusal every asker reads before each song it asks about, or ``None``."""
        try:
            row = self._connection.execute(
                "SELECT refused_at, until, wait_seconds FROM refusal"
            ).fetchone()
        except sqlite3.Error as exc:
            raise CacheError(f"cannot read the lyrics cache: {exc}") from exc
        if row is None:
            return None
        refused_at, until, wait_seconds = row
        try:
            return Refusal(_utc(refused_at), _utc(until), timedelta(seconds=float(wait_seconds)))
        except ValueError as exc:
            # Unlike an unreadable answer, an unreadable refusal is not ignored:
            # ignoring it is asking a service that said no.
            raise CacheError(f"cannot read the refusal kept in the lyrics cache: {exc}") from exc

    def refuse(self, refused_at: datetime, retry_after: float | None) -> Refusal:
        """Record a refusal, doubling the wait of one still kept; return what was kept."""
        wait = next_wait(self.refusal(), retry_after)
        kept = Refusal(refused_at, refused_at + wait, wait)
        try:
            with self._connection:
                self._connection.execute(
                    "INSERT OR REPLACE INTO refusal (one, refused_at, until, wait_seconds) "
                    "VALUES (1, ?, ?, ?)",
                    (
                        refused_at.astimezone(UTC).isoformat(),
                        kept.until.astimezone(UTC).isoformat(),
                        wait.total_seconds(),
                    ),
                )
        except sqlite3.Error as exc:
            raise CacheError(f"cannot write the lyrics cache: {exc}") from exc
        return kept

    def clear_refusal(self, seen: Refusal) -> None:
        """Forget the refusal ``seen`` before a request LRCLIB has since answered.

        Only that row: one another asker recorded while the request was in
        flight is newer than the answer, and stands (#220). The stamps are
        compared as times, so a stamp written with no zone still matches.
        """
        try:
            with self._connection:
                self._connection.execute(
                    "DELETE FROM refusal WHERE julianday(refused_at) = julianday(?)"
                    " AND julianday(until) = julianday(?)",
                    (
                        seen.refused_at.astimezone(UTC).isoformat(),
                        seen.until.astimezone(UTC).isoformat(),
                    ),
                )
        except sqlite3.Error as exc:
            raise CacheError(f"cannot write the lyrics cache: {exc}") from exc


def _utc(stamp: str) -> datetime:
    """Every stamp is UTC, SQLite's own ``datetime('now')`` included, zone or none."""
    when = datetime.fromisoformat(stamp)
    return when if when.tzinfo is not None else when.replace(tzinfo=UTC)
