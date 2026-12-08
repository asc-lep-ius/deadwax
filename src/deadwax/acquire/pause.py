"""The pause marker: why ``acquire --watch`` stopped fetching, kept outside the process (#127).

A run YouTube refuses used to end the watch, and "nothing restarts it but the
owner" held only for as long as nothing wrapped the process in a restart
policy. The marker moves that rule into a file under ``DEADWAX_HOME``: while it
exists the watch starts no run, and a watch that starts and finds it starts
paused, so no supervisor, reboot or redeploy can send the home address back to
YouTube. Lifting it is the owner's alone.

The marker is runtime state under ``cache/``, never committed. It holds the
reason, the wall-clock time and the checkout's HEAD when the watch paused.
A marker that cannot be read still pauses: a doubt about whether YouTube
refused the last run is not a reason to ask it again.
"""

from __future__ import annotations

import json
import os
import tempfile
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

from deadwax import home

if TYPE_CHECKING:
    from pathlib import Path

#: Where the marker lives, under ``DEADWAX_HOME``.
MARKER = "cache/acquire/paused.json"

#: One line per lifted pause, under ``DEADWAX_HOME``, for ``doctor`` to count (#131).
RESUMES = "cache/acquire/resumes.jsonl"

#: How long a pause holds before ``--resume`` lifts it without ``--force``: a
#: block asked again within hours is a block renewed (#143).
SHORTEST_PAUSE = timedelta(hours=6)


class PauseError(Exception):
    """The marker could not be written, or its directory cannot hold one."""


@dataclass(frozen=True)
class Pause:
    """Why the watch paused, when, and at which commit of the checkout."""

    reason: str
    at: str
    head: str | None = None

    @classmethod
    def now(cls, reason: str, head: str | None) -> Pause:
        return cls(reason, datetime.now(UTC).isoformat(timespec="seconds"), head)


def path() -> Path:
    """The marker under the home, wherever the process was started from."""
    return home.path(MARKER)


def read(marker: Path) -> Pause | None:
    """The pause the marker holds, or ``None`` when there is no marker.

    A marker that exists and does not read is a pause all the same, its
    reason naming why it does not read.
    """
    try:
        text = marker.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except OSError as exc:
        return Pause(f"the pause marker {marker} does not read: {exc}", "unknown")
    try:
        held = json.loads(text)
        return Pause(str(held["reason"]), str(held["at"]), held.get("head"))
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        return Pause(f"the pause marker {marker} does not read: {exc!r}", "unknown")


def write(marker: Path, pause: Pause) -> None:
    """Write the marker atomically: a reader sees the old file or the new, never half."""
    try:
        marker.parent.mkdir(parents=True, exist_ok=True)
        descriptor, temporary = tempfile.mkstemp(dir=marker.parent, prefix=".paused-")
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as file:
                json.dump(asdict(pause), file, indent=2)
                file.write("\n")
                file.flush()
                os.fsync(file.fileno())
            os.replace(temporary, marker)
        except BaseException:
            os.unlink(temporary)
            raise
        _sync_directory(marker.parent)
    except OSError as exc:
        raise PauseError(f"the pause marker {marker} could not be written: {exc}") from exc


def clear(marker: Path) -> bool:
    """Remove the marker. Returns whether there was one to remove."""
    try:
        marker.unlink()
    except FileNotFoundError:
        return False
    return True


class TooSoon(Exception):
    """``--resume`` without ``--force`` on a pause younger than :data:`SHORTEST_PAUSE`."""

    def __init__(self, held: Pause, age: timedelta | None) -> None:
        self.held = held
        self.age = age
        since = "of unknown age" if age is None else f"{_hours(age)} old"
        super().__init__(
            f"the pause is {since}, and lifting one younger than "
            f"{_hours(SHORTEST_PAUSE)} asks YouTube again while the block likely holds: "
            f"{held.reason}. Wait, or pass --force to lift it now"
        )


def resume(marker: Path, log: Path, *, force: bool, now: datetime | None = None) -> Pause | None:
    """Lift the pause ``marker`` holds, recording it in ``log``; ``None`` when there is none.

    Raises :class:`TooSoon` for a pause younger than :data:`SHORTEST_PAUSE`, or
    of an age the marker does not say, unless ``force``; :class:`PauseError`
    when the record cannot be written, in which case the pause holds.
    """
    held = read(marker)
    if held is None:
        return None
    now = now or datetime.now(UTC)
    age = _age(held, now)
    if not force and (age is None or age < SHORTEST_PAUSE):
        raise TooSoon(held, age)
    # The record before the lift: a resume that leaves no trace is the misuse.
    line = {
        "at": now.isoformat(timespec="seconds"),
        "reason": held.reason,
        "paused_at": held.at,
        "forced": force,
    }
    try:
        log.parent.mkdir(parents=True, exist_ok=True)
        with log.open("a", encoding="utf-8") as file:
            file.write(json.dumps(line) + "\n")
            file.flush()
            os.fsync(file.fileno())
    except OSError as exc:
        raise PauseError(f"the resume could not be recorded in {log}: {exc}") from exc
    clear(marker)
    return held


def _age(held: Pause, now: datetime) -> timedelta | None:
    try:
        at = datetime.fromisoformat(held.at)
    except ValueError:
        return None
    return None if at.tzinfo is None else now - at


def _hours(span: timedelta) -> str:
    return f"{span.total_seconds() / 3600:.1f} h"


def check_writable(marker: Path) -> None:
    """Raise :class:`PauseError` unless a marker could be written where ``marker`` goes.

    Asked before the watch starts, so a watch that could not pause itself
    never sends YouTube anything.
    """
    try:
        marker.parent.mkdir(parents=True, exist_ok=True)
        # Real bytes, synced: an empty file can still be made on a disk whose
        # data blocks are gone, and the marker could not be.
        with tempfile.NamedTemporaryFile(dir=marker.parent, prefix=".probe-") as probe:
            probe.write(json.dumps(asdict(Pause.now("probe", None))).encode())
            probe.flush()
            os.fsync(probe.fileno())
    except OSError as exc:
        raise PauseError(
            f"{marker.parent} cannot hold the pause marker, and the watch does not start "
            f"without one: {exc}"
        ) from exc


def _sync_directory(directory: Path) -> None:
    """Persist the rename itself, so a power cut right after a pause cannot undo it."""
    descriptor = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
