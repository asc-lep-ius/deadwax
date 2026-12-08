"""The plays the sync sees, kept so that ``request`` can tell which playlists are listened to.

Neither OpenSubsonic nor Navidrome counts plays per playlist, and nothing they
answer says which playlist a song was played from. What a song entry does say
is when the sync's own account last played it — and the sync reads song entries
anyway: every playlist it checks, and the library whenever it lists it. So a
``played`` time the record does not hold yet is one play: the song's deadwax
identity, and when. Which playlist it came from is
:mod:`deadwax.sync.sessions`'s to work out.

*Identity keys and times, nothing else.* A song is mapped as the sync maps it —
as the round trip read it back, else through the library listing — and one
nothing maps is not recorded. Navidrome's song IDs are held in memory for as
long as the process runs, as every other ID the sync sees is, and never written.

*A play is counted once.* ``played`` read again unchanged is the same identity
and time, which the record already holds; so is every song a restart reads
again. Two files of one recording played at different times are two plays.

*It is a cache.* :data:`RECORD` below the sync state directory — NVMe,
gitignored — written by temporary file and rename, holding
:data:`KEEP_SECONDS`. It sits in a directory of its own because every
``<slug>.json`` beside the states is a manifest's: a playlist named
"Listening", adopted, would otherwise be given the record as its state.
Losing it costs only the order of the phone's playlists, so a record that is
missing, truncated, unreadable or from a newer deadwax reads as empty with one
warning, and never stops a sync or the picker.

*Only the sync's account is heard.* Plays are per account, so the sync must run
as the account Tempus plays as; one that has heard nothing a day after it began
recording says so when it starts.
"""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from deadwax.snapshot.jsonread import as_object, read_int, read_objects, read_str
from deadwax.sync.state import write_json
from deadwax.sync.subsonic import epoch_seconds

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from deadwax.sync.identify import Catalogue
    from deadwax.sync.subsonic import Song

#: Below the sync state directory, in a directory no manifest's state can be
#: named: a slug has no slash in it.
RECORD = Path("plays") / "listening.json"

#: A newer one is read as empty, never written over with what this one knows.
VERSION = 1

DAY_SECONDS = 24 * 60 * 60

#: How long a play is kept: long enough for a playlist played monthly to count.
KEEP_SECONDS = 90 * DAY_SECONDS

#: How long recording may hear nothing before it is worth saying so.
QUIET_SECONDS = DAY_SECONDS

logger = logging.getLogger(__name__)


class Unreadable(Exception):
    """There is no record at the path, or not one this version of deadwax reads."""


class Newer(Unreadable):
    """The record was written by a newer deadwax, and is not this one's to write over."""


@dataclass(frozen=True, order=True)
class Play:
    """One song played: when, in whole seconds since the epoch, and its identity."""

    at: int
    key: str


@dataclass(frozen=True)
class Record:
    """Every play kept, oldest first, and when this record was begun."""

    since: int
    plays: tuple[Play, ...] = ()


def path_in(state_dir: Path) -> Path:
    """Where the record of plays is kept for a sync state directory."""
    return state_dir / RECORD


def read(path: Path) -> Record:
    """The record at ``path``. Raises :class:`Unreadable`, saying why, if there is none."""
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError as exc:
        raise Unreadable(f"there is no {path} yet") from exc
    except (OSError, UnicodeDecodeError) as exc:
        raise Unreadable(f"could not read {path}: {exc}") from exc
    try:
        document: Any = json.loads(text)
    except json.JSONDecodeError as exc:
        raise Unreadable(f"{path} is not valid JSON ({exc})") from exc
    payload = as_object(document)
    version = read_int(payload, "version")
    if version is not None and version > VERSION:
        raise Newer(f"{path} was written by a newer deadwax")
    if version != VERSION:
        raise Unreadable(f"{path} is not a record of plays")
    since = _seconds(read_str(payload, "since"))
    if since is None:
        raise Unreadable(f"{path} does not say when it was begun")
    plays = (
        Play(at, key)
        for entry in read_objects(payload, "plays")
        if (key := read_str(entry, "key")) and (at := _seconds(read_str(entry, "at"))) is not None
    )
    return Record(since, tuple(sorted(plays)))


def write(path: Path, record: Record) -> None:
    """Write the record by temporary file and rename, as the sync states are written."""
    write_json(
        path,
        {
            "version": VERSION,
            "since": _stamp(record.since),
            "plays": [{"key": play.key, "at": _stamp(play.at)} for play in record.plays],
        },
    )


class Listening:
    """What one sync process hears of the account's listening, and records.

    :meth:`heard` is handed every song the Subsonic client reads; :meth:`learn`
    every playlist a round trip mapped back to identities. :meth:`record`, once
    a pass is over, writes down each play heard whose song the pass could map.
    """

    def __init__(self, path: Path, *, clock: Callable[[], float] = time.time) -> None:
        self._path = path
        self._clock = clock
        #: Song ID → its ``played`` as last heard, since the last record.
        self._heard: dict[str, float] = {}
        #: Song ID → identity, as this process last saw the song mapped.
        self._keys: dict[str, str] = {}
        self._warned: str | None = None
        self._record, self._unsaved = self._load()
        self._check_heard_anything()

    def heard(self, song: Song) -> None:
        if song.played is not None and song.play_count != 0:
            self._heard[song.id] = song.played

    def learn(self, songs: Sequence[Song], keys: Sequence[str]) -> None:
        """Remember each song's identity as the round trip read it back."""
        for song, key in zip(songs, keys, strict=True):
            self._keys[song.id] = key

    def record(self, catalogue: Catalogue | None) -> None:
        """Keep each play heard since the last record, and forget those past keeping.

        A song no round trip mapped is looked up in ``catalogue``, the pass's
        library listing, without asking the native API for anything more.
        Never raises: a record that cannot be written is tried again next time.
        """
        heard, self._heard = self._heard, {}
        cutoff = self._clock() - KEEP_SECONDS
        before = set(self._record.plays)
        plays = {play for play in before if play.at >= cutoff}
        for song_id, played in heard.items():
            key = self._key_of(song_id, catalogue)
            if key is not None and played >= cutoff:
                plays.add(Play(int(played), key))
        if plays == before and not self._unsaved:
            return
        self._record = Record(self._record.since, tuple(sorted(plays)))
        self._unsaved = not self._save(cutoff)

    def _key_of(self, song_id: str, catalogue: Catalogue | None) -> str | None:
        key = self._keys.get(song_id)
        if key is None and catalogue is not None:
            key = catalogue.known(song_id)
            if key is not None:
                self._keys[song_id] = key
        return key

    def _load(self) -> tuple[Record, bool]:
        """The record, and whether it is new and so not on disk yet."""
        try:
            return read(self._path), False
        except Newer as exc:
            self._warn(_not_recorded(exc))
        except Unreadable as exc:
            self._warn(f"{exc}; starting a new record of plays")
        return Record(since=int(self._clock())), True

    def _save(self, cutoff: float) -> bool:
        """Write the record, with whatever another sync run added since it was read.

        A ``sync --once`` beside the watch is two processes recording, and the
        one writing last would otherwise drop the other's plays.
        """
        try:
            written = read(self._path)
        except Newer as exc:
            self._warn(_not_recorded(exc))
            return False
        except Unreadable as exc:
            logger.debug("writing a record of plays over what was there: %s", exc)
        else:
            kept = {play for play in written.plays if play.at >= cutoff}
            plays = tuple(sorted(kept.union(self._record.plays)))
            self._record = Record(min(written.since, self._record.since), plays)
        try:
            write(self._path, self._record)
        except (OSError, ValueError, OverflowError) as exc:
            # ValueError and OverflowError: a time no date can hold. Every time
            # is parsed to one that can, so this is the guard, not the plan.
            self._warn(_not_recorded(f"could not write {self._path}: {exc}"))
            return False
        self._warned = None
        return True

    def _check_heard_anything(self) -> None:
        if self._record.plays or self._clock() - self._record.since < QUIET_SECONDS:
            return
        logger.warning(
            "no play has been heard since %s, when %s was begun. Plays are the sync's own "
            "account's: it must be the account Tempus plays as, or the phone's playlists "
            "are never ordered by what was listened to. Or Navidrome sends no played "
            "times in the songs it lists.",
            _stamp(self._record.since),
            self._path,
        )

    def _warn(self, message: str) -> None:
        """Warn once about each problem, not on every pass it lasts."""
        if message != self._warned:
            self._warned = message
            logger.warning("%s", message)


def _not_recorded(why: object) -> str:
    return f"plays were not recorded: {why}"


def _seconds(stamp: str | None) -> int | None:
    seconds = epoch_seconds(stamp)
    return None if seconds is None else int(seconds)


def _stamp(seconds: int) -> str:
    return datetime.fromtimestamp(seconds, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
