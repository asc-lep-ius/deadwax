"""What radio remembers between builds: ``cache/radio/state.json`` (#254).

For each slot, the ID its playlist had on the server when it was last seen.
Only a convenience: the marker in a playlist's comment is what identifies it,
so a lost state file costs nothing. The ID settles which of two playlists
carrying one slot's marker is the slot's, and finds a playlist a build created
and never marked (#255).

*The radio days* (#259). For the radio day a build belongs to, and each of the
:data:`~deadwax.radio.picks.REPEAT_DAYS` radio days built before it: its date,
the identity keys each slot's playlist was given, and whether its build
finished. That is what the picks' rotation takes as the past builds. Building
again in a radio day replaces that day's entry, and a day is never counted
against itself, so a second build with nothing played since makes the same
lists. Identity keys and playlist IDs, nothing else: no server song ID, title
or artist.

Written whole to a temporary file beside it and renamed over it, so a build
killed mid-write leaves the last state or the new one, never half of either.

*One build at a time* (#258). A build holds an exclusive ``flock`` on
``.lock`` beside the state for its whole length, taken without waiting: a
second build finds it held and is refused before it asks the server anything.
The file is left in place on release: removing it would race a build that has
opened it and is about to lock it.
"""

from __future__ import annotations

import errno
import fcntl
import json
import os
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import date
from typing import TYPE_CHECKING, Any, cast

from deadwax.radio.picks import REPEAT_DAYS, Build

if TYPE_CHECKING:
    from collections.abc import Generator, Mapping
    from pathlib import Path

#: What this build writes. A newer one is refused rather than written over
#: without the fields it does not know about. Version 1 had no radio days.
VERSION = 2

#: The lock a build holds, beside the state it writes.
LOCK_NAME = ".lock"


class StateError(Exception):
    """The state file exists and cannot be read as one this build understands."""


class Busy(Exception):
    """Another build holds the lock."""


class Unlockable(Exception):
    """The lock file cannot be made or opened; nothing was asked."""


@dataclass(frozen=True)
class Day:
    """One radio day's build: the keys it gave each slot, and whether it finished."""

    day: date
    #: Slot → the identity keys its playlist was given, in play order.
    given: Mapping[str, tuple[str, ...]] = field(default_factory=dict[str, tuple[str, ...]])
    finished: bool = False


@dataclass(frozen=True)
class State:
    #: Slot → the ID of its playlist when last seen.
    playlists: Mapping[str, str] = field(default_factory=dict[str, str])
    #: The radio days kept, oldest first.
    days: tuple[Day, ...] = ()

    def seen(self, slot: str, playlist_id: str) -> State:
        """This state with ``slot``'s playlist last seen as ``playlist_id``."""
        return replace(self, playlists={**self.playlists, slot: playlist_id})

    def forgot(self, slot: str) -> State:
        """This state with no playlist for ``slot``, whose playlist a build deleted."""
        return replace(self, playlists={k: v for k, v in self.playlists.items() if k != slot})

    def builds(self, today: date) -> tuple[Build, ...]:
        """The builds of the radio days before ``today``, oldest first, as the picks take them."""
        return tuple(Build(day.day, day.given) for day in self.before(today))

    def before(self, today: date) -> tuple[Day, ...]:
        """The newest :data:`REPEAT_DAYS` days kept from before ``today``, oldest first."""
        return tuple(day for day in self.days if day.day < today)[-REPEAT_DAYS:]

    def began(self, today: date) -> State:
        """This state with a new, empty entry for ``today``, replacing any it had.

        Only the :data:`REPEAT_DAYS` days before it are kept: older ones, and
        any dated after it by a clock since set back, count for nothing.
        """
        return replace(self, days=(*self.before(today), Day(today)))

    def gave(self, slot: str, keys: tuple[str, ...]) -> State:
        """This state with the newest day's ``slot`` given ``keys``."""
        *earlier, newest = self.days
        given = {**newest.given, slot: keys}
        return replace(self, days=(*earlier, replace(newest, given=given)))

    def finished(self) -> State:
        """This state with the newest day's build finished."""
        *earlier, newest = self.days
        return replace(self, days=(*earlier, replace(newest, finished=True)))


def load(path: Path) -> State:
    """The state at ``path``; an empty one when there is none yet.

    :raises StateError: it is not JSON, not a state, or from a newer deadwax.
    """
    try:
        raw: Any = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return State()
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise StateError(f"could not read {path}: {exc}") from exc
    if not isinstance(raw, dict):
        raise StateError(f"{path} is not a radio state")
    document = cast("dict[str, Any]", raw)
    version = document.get("version")
    if not isinstance(version, int) or version > VERSION:
        raise StateError(
            f"{path} is version {version!r}, and this deadwax reads up to {VERSION}: "
            "it was left as it is"
        )
    playlists: Any = document.get("playlists", {})
    if not isinstance(playlists, dict):
        raise StateError(f"{path} holds no playlists by slot")
    found = cast("dict[Any, Any]", playlists)
    return State(
        {
            slot: playlist_id
            for slot, playlist_id in found.items()
            if isinstance(slot, str) and isinstance(playlist_id, str) and playlist_id
        },
        days_read(path, document.get("days", [])),
    )


def days_read(path: Path, raw: Any) -> tuple[Day, ...]:
    """The radio days of a state document, oldest first.

    :raises StateError: they are not a list of days, each a date, slots of keys and a flag.
    """
    if not isinstance(raw, list):
        raise StateError(f"{path} holds no list of radio days")
    days: list[Day] = []
    for entry in cast("list[Any]", raw):
        try:
            days.append(day_read(entry))
        except (TypeError, ValueError) as exc:
            raise StateError(f"{path} holds a radio day that cannot be read: {exc}") from exc
    return tuple(sorted(days, key=lambda day: day.day))


def day_read(entry: Any) -> Day:
    """:raises TypeError, ValueError: ``entry`` is not a radio day."""
    if not isinstance(entry, dict):
        raise TypeError("not an object")
    fields = cast("dict[str, Any]", entry)
    given: Any = fields.get("given")
    finished: Any = fields.get("finished")
    if not isinstance(given, dict) or not isinstance(finished, bool):
        raise TypeError("no slots or no finished flag")
    slots: dict[str, tuple[str, ...]] = {}
    for slot, keys in cast("dict[Any, Any]", given).items():
        if not isinstance(slot, str) or not isinstance(keys, list):
            raise TypeError(f"slot {slot!r} holds no list of keys")
        listed = cast("list[Any]", keys)
        if not all(isinstance(key, str) for key in listed):
            raise TypeError(f"slot {slot!r} holds something other than keys")
        slots[slot] = tuple(listed)
    return Day(date.fromisoformat(str(fields.get("day"))), slots, finished)


def save(path: Path, state: State) -> None:
    """Write ``state`` to ``path`` by temporary file and rename."""
    path.parent.mkdir(parents=True, exist_ok=True)
    document = {
        "version": VERSION,
        "playlists": dict(sorted(state.playlists.items())),
        "days": [
            {"day": day.day.isoformat(), "finished": day.finished, "given": dict(day.given)}
            for day in state.days
        ],
    }
    handle, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as out:
            json.dump(document, out, indent=2)
            out.write("\n")
        os.replace(temporary, path)
    except BaseException:
        os.unlink(temporary)
        raise


def lock_path(state_path: Path) -> Path:
    """The lock guarding the state at ``state_path``."""
    return state_path.with_name(LOCK_NAME)


@contextmanager
def building(state_path: Path) -> Generator[None]:
    """Hold the build lock for the block, or raise :class:`Busy` at once.

    :raises Unlockable: the lock file cannot be made or opened.
    """
    path = lock_path(state_path)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        handle = path.open("a")
    except OSError as exc:
        raise Unlockable(f"could not take the build lock {path}: {exc}") from exc
    with handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno not in (errno.EAGAIN, errno.EACCES):
                raise
            raise Busy(f"A radio build is running: it holds {path}") from exc
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)
