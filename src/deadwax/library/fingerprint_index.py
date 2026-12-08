"""Which fingerprint each library file carries, without opening every file (#58).

acquire's fingerprint dedupe asks "do I already have this audio?" of the whole
library, and the answer is in each file's tags. Reading them all is an open, a
read and a seek per file: over 12,735 files, 19 s with their pages cached and
270 s on the reference box's disk without -- measured 2026-10-31, the morning that
cost alone outran the download loop's 300 s watchdog twice.

So the answers are kept on NVMe beside the other caches, each under the file's
size and modification time. A file whose stat still says the same is not
opened; one that changed -- re-tagged, swapped, new -- is read again, and one
that no longer exists is forgotten. Everything else costs its metadata only,
which the kernel keeps far longer than file contents.

A cache, never a record. Delete it and the next run reads every tag once, as
every run used to; and a cache that cannot be opened, read or written is
passed over with a warning rather than stopping anything, because the question
is asked after a download, when stopping would strand the file in staging.
"""

from __future__ import annotations

import logging
import sqlite3
from pathlib import Path
from typing import TYPE_CHECKING

from deadwax.library import tagging

if TYPE_CHECKING:
    import os
    from collections.abc import Iterable, Sequence

_SCHEMA = """
CREATE TABLE IF NOT EXISTS fingerprints (
    path TEXT PRIMARY KEY,
    size INTEGER NOT NULL,
    mtime_ns INTEGER NOT NULL,
    fingerprint TEXT
)
"""
_UPSERT = "INSERT OR REPLACE INTO fingerprints VALUES (?, ?, ?, ?)"
_CARRY = (
    "UPDATE fingerprints SET size = ?, mtime_ns = ? WHERE path = ? AND size = ? AND mtime_ns = ?"
)

#: A fill is committed this often, so one the download loop's watchdog
#: interrupts keeps what it read and the next run carries on from there.
ROWS_PER_COMMIT = 500

#: A fill of more files than this says so first: its silence in a transcript
#: is otherwise indistinguishable from YouTube's.
ANNOUNCE_A_FILL_OF = 100

#: How long to wait for a cache another process holds before passing it over.
SECONDS_TO_WAIT_FOR_THE_CACHE = 5.0

#: What the index last saw of one file: its size, mtime and fingerprint.
type _Seen = tuple[int, int, str | None]

logger = logging.getLogger(__name__)


def known(files: Iterable[Path], cache: Path | None) -> dict[str, Path]:
    """Each fingerprint the files' tags hold, to the first file holding it.

    ``cache`` is where the index is kept between runs. ``None`` reads every
    file's tags, every time.
    """
    if cache is None:
        return _first_holders(
            (path, tagging.read_field(path, tagging.FINGERPRINT_FIELD)) for path in files
        )
    db, held = _open(cache)
    try:
        present = [(path, stat) for path in files if (stat := _stat(path)) is not None]
        values: dict[Path, str | None] = {}
        stale: list[tuple[Path, os.stat_result]] = []
        for path, stat in present:
            seen = held.pop(str(path), None)
            if seen is not None and seen[:2] == (stat.st_size, stat.st_mtime_ns):
                values[path] = seen[2]
            else:
                stale.append((path, stat))
        db = _fill(db, cache, stale, values)
        # A stat rather than exists(), which raises on a directory gone unsearchable.
        _forget(db, cache, [name for name in held if _stat(Path(name)) is None])
    finally:
        if db is not None:
            db.close()
    return _first_holders((path, values.get(path)) for path, _ in present)


def carry(rewritten: Iterable[tuple[Path, os.stat_result, os.stat_result]], cache: Path) -> None:
    """Keep up with files rewritten without their fingerprint tag changing (#207).

    Each is the file and its stat before and after the rewrite. Only a row
    that was current before it moves to the new size and time, keeping its
    fingerprint: a row already stale may name a fingerprint the file no
    longer carries, and is left for the next run to read.
    """
    rows = [
        (after.st_size, after.st_mtime_ns, str(path), before.st_size, before.st_mtime_ns)
        for path, before, after in rewritten
    ]
    if not rows:
        return
    try:
        # A stat rather than exists(), which raises on a directory gone unsearchable.
        cache.stat()
        db = sqlite3.connect(cache, timeout=SECONDS_TO_WAIT_FOR_THE_CACHE)
    except FileNotFoundError:
        return
    except (OSError, sqlite3.Error) as exc:
        logger.warning("the fingerprint cache %s cannot be used (%s)", cache, exc)
        return
    try:
        _write(db, cache, _CARRY, rows)
    finally:
        db.close()


def _open(cache: Path) -> tuple[sqlite3.Connection | None, dict[str, _Seen]]:
    """The cache and what it holds, or no cache and nothing if it cannot be used."""
    db: sqlite3.Connection | None = None
    try:
        cache.parent.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(cache, timeout=SECONDS_TO_WAIT_FOR_THE_CACHE)
        db.execute(_SCHEMA)
        rows = db.execute("SELECT path, size, mtime_ns, fingerprint FROM fingerprints")
        return db, {row[0]: (row[1], row[2], row[3]) for row in rows}
    except (OSError, sqlite3.Error) as exc:
        logger.warning(
            "the fingerprint cache %s cannot be used (%s); reading every library "
            "file's tags this run instead",
            cache,
            exc,
        )
        if db is not None:
            db.close()
        return None, {}


def _fill(
    db: sqlite3.Connection | None,
    cache: Path,
    stale: Sequence[tuple[Path, os.stat_result]],
    values: dict[Path, str | None],
) -> sqlite3.Connection | None:
    """Read the files the index cannot answer for, keeping each as it goes.

    Returns the cache still worth writing to, which a failed write ends.
    """
    if len(stale) > ANNOUNCE_A_FILL_OF:
        logger.info(
            "reading the fingerprint tags of %d library file(s) the index has not seen%s",
            len(stale),
            f"; kept in {cache}, so this is once" if db is not None else "",
        )
    rows: list[tuple[str, int, int, str | None]] = []
    for path, stat in stale:
        fields = tagging.read_fields(path, (tagging.FINGERPRINT_FIELD,))
        values[path] = None if fields is None else fields.get(tagging.FINGERPRINT_FIELD)
        # Unreadable is not untagged: no row, so the next run tries it again.
        if fields is not None:
            rows.append((str(path), stat.st_size, stat.st_mtime_ns, values[path]))
        if len(rows) >= ROWS_PER_COMMIT:
            db = _write(db, cache, _UPSERT, rows)
            rows = []
    return _write(db, cache, _UPSERT, rows)


def _forget(db: sqlite3.Connection | None, cache: Path, gone: Sequence[str]) -> None:
    """Drop the files that no longer exist -- not every file this run did not name.

    A run against another library shares the default cache, and its files are
    still there.
    """
    _write(db, cache, "DELETE FROM fingerprints WHERE path = ?", [(name,) for name in gone])


def _write(
    db: sqlite3.Connection | None, cache: Path, statement: str, rows: Sequence[tuple[object, ...]]
) -> sqlite3.Connection | None:
    """One committed batch, or the cache given up on for the rest of the run."""
    if db is None or not rows:
        return db
    try:
        with db:
            db.executemany(statement, rows)
    except sqlite3.Error as exc:
        logger.warning("the fingerprint cache %s cannot be written (%s)", cache, exc)
        db.close()
        return None
    return db


def _stat(path: Path) -> os.stat_result | None:
    try:
        return path.stat()
    except OSError:
        return None


def _first_holders(printed: Iterable[tuple[Path, str | None]]) -> dict[str, Path]:
    found: dict[str, Path] = {}
    for path, value in printed:
        if value:
            found.setdefault(value, path)
    return found
