"""The recordings the owner deleted, and must never get back by accident.

``banned.csv`` sits at the root of the checkout beside ``overrides.csv``, and
for the same reason: it is a decision somebody made once, so it is committed,
and every run that could bring a recording back reads it. ``sync`` is the one
writer — a song added to the Delete playlist on the phone is banned in the
same commit that takes it out of every manifest (#55) — and everything else
honours it: ``acquire`` never fetches a banned recording, ``render`` never
writes one, ``request`` refuses one, and ``sync`` never carries one back in
from a playlist.

*Keyed by identity.* The ban is on the recording, either tier of
:mod:`deadwax.library.identity`, so another upload of the same recording is
banned too. Another ISRC for the same audio is a different identity and is not
banned: that is the same "audio the library holds under another key" case
``acquire`` already reports, and guessing it here would ban by resemblance.

*A row that cannot be read is refused, never skipped.* Skipping a malformed
row would quietly unban a recording, which is the one failure this file
exists to prevent, so every reader stops on one with the line and the reason.
A missing file is simply nothing banned.

*Undo is by hand*, and every row says what it needs: delete the row, move the
files named in ``archived`` back from the archive into the library at the same
relative path, and add the song to the playlists it belongs in again — git
history has the removal, in the commit that made the row.
"""

from __future__ import annotations

import csv
import io
import os
import tempfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING

from deadwax.library import identity
from deadwax.snapshot.manifest import normalise_isrc

if TYPE_CHECKING:
    from collections.abc import Collection, Iterator

#: At the root of the checkout, beside ``overrides.csv``.
BANNED_NAME = "banned.csv"

FIELDS = ("key", "isrc", "mbid", "title", "artists", "banned_at", "archived")

#: Between two artists in the ``artists`` column.
ARTIST_SEPARATOR = "; "

#: Between two archived files in the ``archived`` column. The library's own
#: names never hold it: :func:`deadwax.library.layout.safe_component` takes
#: ``|`` out of every directory and file name it writes.
ARCHIVED_SEPARATOR = " | "

#: Matches a manifest: a file meant to be read, edited and committed.
NEW_FILE_MODE = 0o644


class BannedError(Exception):
    """``banned.csv`` exists and cannot be read as one: nothing was done."""


@dataclass(frozen=True)
class Ban:
    """One recording the owner deleted, and where its files went."""

    key: str
    isrc: str | None
    mbid: str | None
    title: str
    artists: tuple[str, ...]
    #: When it was banned, as a manifest's ``added_at`` reads.
    banned_at: str
    #: The files moved to the archive, relative to the library and the archive alike.
    archived: tuple[PurePosixPath, ...]

    def describe(self) -> str:
        artists = ", ".join(self.artists) or "unknown artist"
        return f"{self.title or 'untitled'} — {artists}"

    def undo(self) -> str:
        """The manual steps that bring it back, for a message to name."""
        files = ", ".join(str(path) for path in self.archived) or "its file"
        return (
            f"delete the {self.key} row from {BANNED_NAME}, move {files} from the archive back "
            "into the library at the same path, and add it to the playlists you want it in"
        )


@dataclass(frozen=True)
class Bans:
    """Every row of ``banned.csv``, by identity."""

    by_key: dict[str, Ban]

    @property
    def keys(self) -> frozenset[str]:
        return frozenset(self.by_key)

    def __contains__(self, key: object) -> bool:
        return key in self.by_key

    def __len__(self) -> int:
        return len(self.by_key)

    def __iter__(self) -> Iterator[Ban]:
        return iter(self.by_key.values())

    def get(self, key: str | None) -> Ban | None:
        return None if key is None else self.by_key.get(key)

    def matching(self, key: str | None, isrcs: Collection[str], mbid: str | None) -> Ban | None:
        """The ban on a recording known by this identity, any of these ISRCs, or this MBID."""
        found = self.get(key)
        if found is not None:
            return found
        for isrc in isrcs:
            if (found := self.get(isrc)) is not None:
                return found
        wanted = (mbid or "").lower()
        if not wanted:
            return None
        return next((ban for ban in self if (ban.mbid or "").lower() == wanted), None)


NOTHING_BANNED = Bans({})


def load(path: Path) -> Bans:
    """Every ban in ``path``. A missing file is nothing banned; a broken one raises."""
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return NOTHING_BANNED
    except (OSError, UnicodeDecodeError) as exc:
        raise BannedError(f"could not read {path}: {exc}") from exc
    try:
        rows = list(csv.reader(io.StringIO(text, newline="")))
    except csv.Error as exc:
        raise BannedError(f"{path} is not a CSV file: {exc}") from exc
    if not rows:
        return NOTHING_BANNED
    if tuple(rows[0]) != FIELDS:
        raise BannedError(
            f"{path} starts {','.join(rows[0])!r}, not the header {','.join(FIELDS)!r}; "
            "nothing was done until it is put back"
        )
    by_key: dict[str, Ban] = {}
    for line, row in enumerate(rows[1:], start=2):
        if not any(cell.strip() for cell in row):
            continue
        ban = _ban(path, line, row)
        if ban.key in by_key:
            raise BannedError(f"{path} line {line}: {ban.key} is banned twice; keep one row")
        by_key[ban.key] = ban
    return Bans(by_key)


def with_ban(path: Path, *bans: Ban) -> str:
    """The file's text with ``bans`` appended: every earlier row exactly as it was."""
    try:
        existing = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        existing = ""
    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer, lineterminator="\n")
    if not existing.strip():
        existing = ""
        writer.writerow(FIELDS)
    elif not existing.endswith("\n"):
        existing += "\n"
    writer.writerows(_cells(ban) for ban in bans)
    return existing + buffer.getvalue()


def write(path: Path, text: str) -> None:
    """Replace the file by temporary file and rename: a reader sees the old or the new."""
    handle, name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    temporary = Path(name)
    try:
        with os.fdopen(handle, "w", encoding="utf-8", newline="") as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        temporary.chmod(NEW_FILE_MODE)
        os.replace(temporary, path)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise


def _cells(ban: Ban) -> list[str]:
    return [
        ban.key,
        ban.isrc or "",
        ban.mbid or "",
        ban.title,
        ARTIST_SEPARATOR.join(ban.artists),
        ban.banned_at,
        ARCHIVED_SEPARATOR.join(str(path) for path in ban.archived),
    ]


def _ban(path: Path, line: int, row: list[str]) -> Ban:
    """One row, or :class:`BannedError` naming the line and what is wrong with it."""
    where = f"{path} line {line}"
    if len(row) != len(FIELDS):
        raise BannedError(f"{where} has {len(row)} columns, not the {len(FIELDS)} of the header")
    cells = dict(zip(FIELDS, (cell.strip() for cell in row), strict=True))
    key = identity.normalise(cells["key"])
    if key is None or key != cells["key"]:
        raise BannedError(f"{where}: {cells['key']!r} is not a deadwax identity")
    isrc = cells["isrc"] or None
    if isrc is not None and normalise_isrc(isrc) != isrc:
        raise BannedError(f"{where}: {isrc!r} is not an ISRC")
    if not cells["banned_at"]:
        raise BannedError(f"{where}: {key} has no banned_at")
    archived = tuple(
        _relative(where, part)
        for part in cells["archived"].split(ARCHIVED_SEPARATOR.strip())
        if part.strip()
    )
    return Ban(
        key=key,
        isrc=isrc,
        mbid=cells["mbid"] or None,
        title=cells["title"],
        artists=tuple(
            a.strip() for a in cells["artists"].split(ARTIST_SEPARATOR.strip()) if a.strip()
        ),
        banned_at=cells["banned_at"],
        archived=archived,
    )


def _relative(where: str, written: str) -> PurePosixPath:
    """An archived path as written: relative, and never climbing out of the library."""
    relative = PurePosixPath(written.strip())
    if relative.is_absolute() or ".." in relative.parts:
        raise BannedError(f"{where}: {written.strip()!r} is not a path inside the library")
    return relative
