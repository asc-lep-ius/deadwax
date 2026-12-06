"""Importing Exportify CSV exports as manifests.

Spotify closed Development Mode to accounts without Premium in February 2026, so
the API path in :mod:`deadwax.snapshot.spotify` answers 403 for everyone else.
Exportify exports the same playlists -- ISRC included -- through its own
extended-quota app, and this turns those CSVs into the manifests the API would
have produced. Same schema, same ordering, same atomic write: nothing downstream
can tell which path a manifest came from, and nothing should try.

*This import is terminal.* It runs against an account being abandoned, so there
is no second export to diff against and a row lost here is lost for good. That
is why a structurally broken file is refused whole rather than imported minus
the rows that happened to parse -- a short manifest is the failure that looks
exactly like success.
"""

from __future__ import annotations

import csv
import io
import logging
import re
import zipfile
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from deadwax.snapshot import manifest
from deadwax.snapshot.manifest import LIKED_SONGS_NAME, Manifest, Track
from deadwax.snapshot.runner import Outcome, Status, Summary

if TYPE_CHECKING:
    from collections.abc import Iterator, Sequence

#: Columns without which a file is not an Exportify export. Track URI and ISRC
#: carry identity. Everything else is read when present and left null when not.
REQUIRED_COLUMNS = ("Track URI", "Track Name", "Artist Name(s)", "ISRC")

#: Exportify has written two formats. The first escapes a comma inside a name and
#: joins artists with ", ", with this column to count them against; the current
#: one, which has no such column, joins them with ";" and escapes nothing. It
#: is told apart by the duration column it renamed, so a first-format file with
#: its URI column cut away is refused rather than read as the current format.
ARTIST_URIS_COLUMN = "Artist URI(s)"
CURRENT_DURATION_COLUMN = "Duration (ms)"
CURRENT_ARTIST_SEPARATOR = ";"

ADDED_BY_COLUMN = "Added By"
#: The genres Spotify gave the track's artists, joined with a bare comma. Read by
#: :func:`read_genres` for ``resolve --genres`` alone: no genre reaches a manifest.
GENRES_COLUMN = "Genres"
GENRE_SEPARATOR = ","
EXPLICIT_COLUMN = "Explicit"
CSV_SUFFIX = ".csv"
ZIP_SUFFIX = ".zip"
TRACK_URI_PREFIX = "spotify:track:"

#: Exportify joins repeated values with ", " and escapes a comma *inside* a
#: value as "\\,". Nothing else is escaped -- "Axwell /\\ Ingrosso" is exported
#: with its backslash bare -- so only this one sequence is undone on the way in,
#: and a backslash that is part of a name survives untouched.
MULTI_VALUE_SEPARATOR = ", "
ESCAPED_COMMA = "\\,"
_UNESCAPED_SEPARATOR = re.compile(r"(?<!\\), ")

logger = logging.getLogger(__name__)


class ExportError(Exception):
    """A file that should hold an Exportify export cannot be read as one."""


@dataclass(frozen=True)
class Export:
    """One CSV waiting to be imported, and what it will be called."""

    name: str
    #: How to name this file in a message -- a path, or "archive.zip:inner.csv".
    origin: str
    text: str


def import_exports(path: Path, *, manifest_dir: Path) -> Summary:
    """Import every export under ``path``, which may be a CSV, a directory or a zip."""
    exports = collect(path)
    outcomes: list[Outcome] = []
    for export, stem in zip(exports, _stems(exports), strict=True):
        outcomes.append(_import_one(export, stem, manifest_dir))
    return Summary(tuple(outcomes))


def _import_one(export: Export, stem: str | None, manifest_dir: Path) -> Outcome:
    if stem is None:
        # Two files whose names slugify alike, with no Spotify id to tell them
        # apart. Writing both would leave one playlist silently overwritten by
        # the other, which is the one outcome this import must never produce.
        reason = f"{export.origin}: filename collides with another export; rename one and re-run"
        return Outcome(name=export.name, status=Status.FAILED, reason=reason)
    try:
        document = parse(export)
    except ExportError as exc:
        return Outcome(name=export.name, status=Status.FAILED, reason=str(exc))
    path = manifest.path_for(manifest_dir, stem)
    try:
        manifest.write(path, document)
    except (OSError, ValueError) as exc:
        return Outcome(
            name=export.name, status=Status.FAILED, reason=f"could not write {path}: {exc}"
        )
    logger.debug("wrote %s (%d tracks) from %s", path, len(document.tracks), export.origin)
    return Outcome(
        name=export.name,
        status=Status.WRITTEN,
        path=path,
        track_count=len(document.tracks),
        unidentified=document.unidentified,
    )


def _stems(exports: Sequence[Export]) -> list[str | None]:
    """A filename stem per export, or ``None`` where two of them collide.

    :func:`manifest.unique_stems` resolves a collision with the Spotify id, and a
    CSV export carries none at playlist level -- so a collision here cannot be
    disambiguated and is refused instead.
    """
    stems = [manifest.slugify(export.name) or "playlist" for export in exports]
    collisions = {stem for stem, count in Counter(stems).items() if count > 1}
    return [None if stem in collisions else stem for stem in stems]


def collect(path: Path) -> list[Export]:
    """Gather every export under ``path``, in a deterministic order."""
    if not path.exists():
        raise ExportError(f"{path} does not exist")
    if path.is_dir():
        found = sorted(p for p in path.iterdir() if p.suffix.lower() == CSV_SUFFIX)
        if not found:
            raise ExportError(f"no {CSV_SUFFIX} files in {path}")
        return [_read_file(p) for p in found]
    if path.suffix.lower() == ZIP_SUFFIX:
        return _read_zip(path)
    if path.suffix.lower() == CSV_SUFFIX:
        return [_read_file(path)]
    raise ExportError(f"{path} is neither a {CSV_SUFFIX}, a {ZIP_SUFFIX} nor a directory")


def _read_file(path: Path) -> Export:
    try:
        # utf-8-sig: a CSV saved through a browser or a spreadsheet may carry a
        # BOM, which would otherwise ride along inside the first header name.
        text = path.read_text(encoding="utf-8-sig")
    except OSError as exc:
        raise ExportError(f"could not read {path}: {exc}") from exc
    except UnicodeDecodeError as exc:
        raise ExportError(f"{path} is not UTF-8 text: {exc}") from exc
    return Export(name=playlist_name(path.name, text), origin=str(path), text=text)


def _read_zip(path: Path) -> list[Export]:
    try:
        with zipfile.ZipFile(path) as archive:
            names = sorted(
                info.filename
                for info in archive.infolist()
                if not info.is_dir() and info.filename.lower().endswith(CSV_SUFFIX)
            )
            if not names:
                raise ExportError(f"no {CSV_SUFFIX} files in {path}")
            return [_read_member(archive, path, name) for name in names]
    except zipfile.BadZipFile as exc:
        raise ExportError(f"{path} is not a readable zip: {exc}") from exc
    except OSError as exc:
        raise ExportError(f"could not read {path}: {exc}") from exc


def _read_member(archive: zipfile.ZipFile, path: Path, name: str) -> Export:
    raw = archive.read(name)
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ExportError(f"{path}:{name} is not UTF-8 text: {exc}") from exc
    return Export(name=playlist_name(name, text), origin=f"{path}:{name}", text=text)


def read_genres(path: Path) -> Iterator[tuple[str, tuple[str, ...]]]:
    """Each ISRC and the genre names its row lists, from every export under ``path``.

    For ``resolve --genres`` (#222, #223), and apart from :func:`collect` and
    :func:`parse` on purpose. ``path`` is walked at any depth and into every
    zip, where :func:`collect` reads one directory deep for ``snapshot
    --from-csv``. An import refuses a broken file because a row lost there is
    lost for good, while a genre read here is only a cache entry, so a file that
    is not an export is skipped whole with a warning and the others read. A row
    with a malformed ISRC or a blank cell yields nothing.
    """
    for found in export_files(path):
        try:
            exports = _read_zip(found) if _suffix(found) == ZIP_SUFFIX else [_read_file(found)]
        except ExportError as exc:
            logger.warning("skipping %s: %s", found, exc)
            continue
        for export in exports:
            yield from _genre_rows(export)


def export_files(path: Path) -> list[Path]:
    """Every CSV and zip at or under ``path``, in a deterministic order.

    A symlinked directory is not followed, so a link back up the tree cannot
    make the walk endless.
    """
    if path.is_file():
        return [path] if _suffix(path) in (CSV_SUFFIX, ZIP_SUFFIX) else []
    if not path.is_dir():
        return []
    found = [
        directory / name
        for directory, _, names in path.walk()
        for name in names
        if _suffix(Path(name)) in (CSV_SUFFIX, ZIP_SUFFIX)
    ]
    return sorted(found)


def _suffix(path: Path) -> str:
    return path.suffix.lower()


def _genre_rows(export: Export) -> Iterator[tuple[str, tuple[str, ...]]]:
    rows = list(csv.reader(io.StringIO(export.text, newline="")))
    header = rows[0] if rows else []
    missing = [column for column in REQUIRED_COLUMNS if column not in header]
    if missing:
        logger.warning(
            "skipping %s: not an Exportify export, no %s column(s)",
            export.origin,
            ", ".join(missing),
        )
        return
    if GENRES_COLUMN not in header:
        return
    isrc_at, genres_at = header.index("ISRC"), header.index(GENRES_COLUMN)
    try:
        fields = [_fields(export, header, row, number) for number, row in enumerate(rows[1:], 2)]
    except ExportError as exc:
        logger.warning("skipping %s", exc)
        return
    for row in fields:
        isrc = manifest.normalise_isrc(row[isrc_at])
        names = split_genres(row[genres_at])
        if isrc is not None and names:
            yield isrc, names


def split_genres(cell: str) -> tuple[str, ...]:
    """A ``Genres`` cell as names: split on commas, trimmed, lowercased, blanks dropped."""
    parts = (part.strip().lower() for part in cell.split(GENRE_SEPARATOR))
    return tuple(part for part in parts if part)


def playlist_name(filename: str, text: str = "") -> str:
    """The playlist a file holds, with Exportify's filename munging undone.

    Exportify writes one CSV per playlist and puts the playlist name in the
    filename -- the only place it appears, since the columns are all track
    data -- having replaced spaces with underscores. Punctuation and non-ASCII
    survive ("this_is_$uicideboy$", "düne"), so the underscore really is a
    space and putting it back loses nothing. Capitalisation does not survive
    and cannot be recovered.

    Liked songs are a playlist in every sense that matters here, and the API
    path calls them :data:`LIKED_SONGS_NAME`. Using the same name keeps a later
    snapshot with credentials landing on the same manifest instead of a second
    one beside it.
    """
    if _holds_saved_tracks(text):
        return LIKED_SONGS_NAME
    raw = Path(filename).stem
    # A name made entirely of separators unmungs to whitespace, which reads as
    # nameless. Keeping the original at least shows what Exportify wrote.
    stem = raw.replace("_", " ").strip() or raw
    if manifest.slugify(stem) == manifest.slugify(LIKED_SONGS_NAME):
        return LIKED_SONGS_NAME
    return stem


def _holds_saved_tracks(text: str) -> bool:
    """Whether every row lacks an adder, which is what saved tracks look like.

    A playlist item records who added it; a saved track has nobody to record.
    Across a 71-playlist export the split was total -- one file with no adder on
    any of its 591 rows, and not one blank row anywhere else -- so this reads
    the distinction rather than guessing from a filename that happened to say
    "liked".

    The current format turned it around: saved tracks name the owner as adder,
    and the playlists Spotify generates ("This Is ...", "Your Top Songs ...")
    name nobody. There the filename is all that tells saved tracks apart.
    """
    rows = list(csv.reader(io.StringIO(text, newline="")))
    if len(rows) < 2:
        return False
    header = rows[0]
    if ADDED_BY_COLUMN not in header or ARTIST_URIS_COLUMN not in header:
        return False
    at = header.index(ADDED_BY_COLUMN)
    return all(len(row) == len(header) and not row[at].strip() for row in rows[1:])


def parse(export: Export) -> Manifest:
    """Turn one export into a manifest, or refuse it whole."""
    rows = list(csv.reader(io.StringIO(export.text, newline="")))
    if not rows:
        raise ExportError(f"{export.origin} is empty")
    header = rows[0]
    missing = [column for column in REQUIRED_COLUMNS if column not in header]
    if missing:
        raise ExportError(
            f"{export.origin} is not an Exportify export: no {', '.join(missing)} column(s)"
        )
    if ARTIST_URIS_COLUMN not in header and CURRENT_DURATION_COLUMN not in header:
        raise ExportError(
            f"{export.origin} is not an Exportify export: no {ARTIST_URIS_COLUMN} column, "
            f"and no {CURRENT_DURATION_COLUMN} to read it as the current format by"
        )
    index = {column: position for position, column in enumerate(header)}
    tracks = tuple(
        _track(_fields(export, header, row, number), index, position)
        # Row 1 is the header, so the first track is on row 2 and is position 0.
        for position, (number, row) in enumerate(enumerate(rows[1:], start=2))
    )
    return Manifest(name=export.name, spotify_id=None, owner=None, snapshot_id=None, tracks=tracks)


def _fields(export: Export, header: Sequence[str], row: Sequence[str], number: int) -> list[str]:
    """One row's fields, refusing the whole file if the row is the wrong width."""
    if len(row) != len(header):
        raise ExportError(
            f"{export.origin} row {number} has {len(row)} fields, not {len(header)}; "
            "refusing the file rather than importing it a row short"
        )
    return list(row)


def _track(fields: Sequence[str], index: dict[str, int], position: int) -> Track:
    def value(column: str) -> str | None:
        at = index.get(column)
        if at is None:
            return None
        return fields[at].strip() or None

    return Track(
        position=position,
        isrc=_isrc(value("ISRC")),
        spotify_id=_track_id(value("Track URI")),
        title=value("Track Name"),
        artists=(
            split_artists(value("Artist Name(s)"), value(ARTIST_URIS_COLUMN))
            if ARTIST_URIS_COLUMN in index
            else split_current_artists(value("Artist Name(s)"))
        ),
        album=value("Album Name"),
        # Also a joined multi-value column, so it carries the same escaping --
        # and the API path stores it joined with the same separator.
        album_artist=MULTI_VALUE_SEPARATOR.join(
            split_artists(value("Album Artist Name(s)"), value("Album Artist URI(s)"))
        )
        or None,
        duration_ms=_duration(value("Track Duration (ms)") or value(CURRENT_DURATION_COLUMN)),
        added_at=value("Added At"),
        explicit=_explicit(value(EXPLICIT_COLUMN)),
    )


def split_artists(names: str | None, uris: str | None) -> tuple[str, ...]:
    """Split ``Artist Name(s)``, honouring Exportify's escaping of embedded commas.

    Splitting on the separator alone turns "Tyler, The Creator" into two
    artists and corrupts the identity of every track by anyone whose name holds
    a comma. Exportify escapes those commas -- ``Grover Washington\\, Jr., Bill
    Withers`` is two artists, not three -- so the boundary is recoverable, and
    ``Artist URI(s)`` gives a count to check the result against.

    The two disagreeing means the export is not shaped the way this reads it.
    The names are then kept joined rather than split somewhere invented, since
    a wrong name is a false identity in a migration with no second export to
    catch it, while a joined one is visible and still holds every character.
    """
    if names is None:
        return ()
    parts = _split_values(names)
    expected = len(_split_values(uris)) if uris else 0
    if expected == 0:
        # Nothing to check against: keep the value whole rather than trust a
        # split no other column corroborates.
        return (_unescape(names),)
    if len(parts) != expected:
        logger.warning(
            "%r lists %d artist(s) but splits into %d; keeping the names joined, as the "
            "export is not escaped the way this reads it and the boundary cannot be trusted",
            names,
            expected,
            len(parts),
        )
        return (_unescape(names),)
    return tuple(parts)


def split_current_artists(names: str | None) -> tuple[str, ...]:
    """Split ``Artist Name(s)`` as the current format writes it: on ";" alone.

    A comma is part of a name here -- ``Tyler, The Creator`` is one artist -- and
    a backslash is a character, not an escape. An empty part means the value is
    not joined the way this reads it, so it is kept whole, as in the first format.
    """
    if names is None:
        return ()
    parts = tuple(part.strip() for part in names.split(CURRENT_ARTIST_SEPARATOR))
    if not all(parts):
        logger.warning(
            "%r has an empty artist part; keeping the names joined rather than inventing "
            "a boundary",
            names,
        )
        return (names,)
    return parts


def _split_values(joined: str) -> tuple[str, ...]:
    """One Exportify multi-value field, split on unescaped separators and unescaped."""
    return tuple(_unescape(part) for part in _UNESCAPED_SEPARATOR.split(joined))


def _unescape(value: str) -> str:
    return value.replace(ESCAPED_COMMA, ",")


def _track_id(uri: str | None) -> str | None:
    """The bare track id from a ``spotify:track:`` URI, or ``None``."""
    if uri is None or not uri.startswith(TRACK_URI_PREFIX):
        return None
    return uri.removeprefix(TRACK_URI_PREFIX) or None


def _isrc(raw: str | None) -> str | None:
    if raw is None:
        return None
    normalised = manifest.normalise_isrc(raw)
    if normalised is None:
        logger.warning("discarding %r: not a well-formed ISRC", raw)
    return normalised


def _explicit(raw: str | None) -> bool | None:
    """Exportify writes "true"/"false"; anything else is nobody having said.

    ``None`` rather than ``False`` for an unreadable value, because the two mean
    different things to ``acquire``: it refuses a censored upload only on a
    positive answer, and guessing ``False`` here would quietly disable that for
    the export it could not read.
    """
    if raw is None:
        return None
    lowered = raw.strip().lower()
    if lowered in ("true", "false"):
        return lowered == "true"
    logger.warning("discarding %r: not a true/false explicit flag", raw)
    return None


def _duration(raw: str | None) -> int | None:
    """A field-level value problem, unlike a short row: warn and carry the null.

    Losing a duration costs ``acquire`` its strongest match filter for that one
    track. Refusing the file over it would cost the playlist.
    """
    if raw is None:
        return None
    try:
        return int(raw)
    except ValueError:
        logger.warning("discarding %r: not a track duration in milliseconds", raw)
        return None
