"""``radio --watch``: one build per radio day, by ``--once``'s build (#260).

A build is due whenever the current radio day has no finished build in the
state: at start when the day has none, then each time a new radio day begins,
at ``RADIO_HOUR`` local time. A day whose entry says its build did not finish,
after a failure or a stop partway, has none, so three of today's playlists
never stand beside two of yesterday's until tomorrow.

A build that fails or refuses, or finds another build holding the lock, has
said why in its own log line; the watch tries again every
:data:`RETRY_SECONDS` until the day has a build (#261). A build with nothing
to go by counts as the day's: it writes the day as built, with no keys.

A stop signal ends the watch with exit 0 (#262): a wait ends at once, and a
build in progress finishes the slot in hand and starts no other, its radio
day left unfinished for the next start to build again.

The hour and the dates are the process's local time zone's. Between builds the
watch sleeps until the next radio day starts, worked out on the wall clock, so
a daylight-saving change moves the wait and not the hour.
"""

from __future__ import annotations

import logging
import os
import signal
import threading
import time as clock_time
from contextlib import contextmanager
from datetime import date, datetime, time, timedelta
from typing import TYPE_CHECKING

from deadwax.command import EXIT_OK

if TYPE_CHECKING:
    from collections.abc import Callable, Generator
    from pathlib import Path
    from types import FrameType

STOP_SIGNALS = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)

#: How long after a build that did not finish the watch tries again.
RETRY_SECONDS = 1800.0

#: The shortest wait, so that a clock read a moment early never spins the loop.
MIN_WAIT_SECONDS = 1.0

logger = logging.getLogger(__name__)


def built(state_path: Path, today: date) -> bool:
    """Whether the state records a finished build for the radio day ``today``.

    A state that cannot be read records none: the build that follows says why.
    """
    from deadwax.radio import state

    try:
        days = state.load(state_path).days
    except state.StateError:
        return False
    return any(day.day == today and day.finished for day in days)


def next_start(moment: datetime, hour: int) -> datetime:
    """When the radio day after the one ``moment`` belongs to begins, local time."""
    from deadwax.radio.cli import radio_day

    return datetime.combine(radio_day(moment, hour) + timedelta(days=1), time(hour))


def seconds_until(later: datetime, moment: datetime) -> float:
    """The wall-clock seconds from ``moment`` to ``later``, both local and naive.

    Through timestamps, not by subtracting the two: across a daylight-saving
    change the naive difference is an hour out.
    """
    return max(later.timestamp() - moment.timestamp(), MIN_WAIT_SECONDS)


def zone(moment: datetime) -> str:
    """The local time zone as ``TZ`` names it, else as the system abbreviates it, and its offset.

    Named at start so that a container left on UTC says so in its first line.
    The offset is the one in effect, not one worked out from the name: a ``TZ``
    the system does not know leaves the clock on UTC whatever it is called.
    """
    named = os.environ.get("TZ") or clock_time.tzname[0]
    return f"{named} (UTC{moment.astimezone():%z} now)"


def unknown_zone() -> str | None:
    """``TZ`` when it names no zone in the tz database, which leaves the clock on UTC."""
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

    named = os.environ.get("TZ", "").removeprefix(":")
    if not named:
        return None
    try:
        ZoneInfo(named)
    except (ZoneInfoNotFoundError, ValueError):
        return named
    return None


def waited(stop: threading.Event, seconds: float) -> bool:
    """Wait ``seconds`` or until a stop signal, returning whether one came."""
    return stop.wait(seconds)


def watch(build: Callable[[threading.Event], int], state_path: Path, hour: int) -> int:
    """Build once per radio day until a stop signal, returning exit 0."""
    from deadwax.radio import cli

    logger.info("A radio day begins at %02d:00 local time, in %s.", hour, zone(cli.clock()))
    if (named := unknown_zone()) is not None:
        logger.warning(
            "TZ=%s names no time zone this system knows, so its clock may be on UTC: "
            "set TZ to a tz database name such as Europe/Vienna.",
            named,
        )
    stop = threading.Event()
    with stopped_by_signals(stop):
        return loop(build, state_path, hour, stop)


def loop(
    build: Callable[[threading.Event], int], state_path: Path, hour: int, stop: threading.Event
) -> int:
    """The watch itself: a build when the day has none, then a wait for the next day or a retry.

    ``build`` is handed ``stop``, which it looks at between slots.
    """
    from deadwax.radio import cli

    while not stop.is_set():
        now = cli.clock()
        today = cli.radio_day(now, hour)
        if built(state_path, today):
            logger.info("The radio day %s is already built.", today.isoformat())
        else:
            logger.info("The radio day %s has no build: building it.", today.isoformat())
            build(stop)
            if stop.is_set():
                break
        # Due from the moment before the build: one that runs across the hour
        # finds the new radio day already begun, and builds it at once.
        due = next_start(now, hour)
        if not built(state_path, today):
            due = min(due, cli.clock() + timedelta(seconds=RETRY_SECONDS))
            logger.info(
                "The radio day %s has no build yet: trying again at %s.",
                today.isoformat(),
                due.strftime("%Y-%m-%d %H:%M"),
            )
        else:
            logger.info("The next radio build is due at %s.", due.strftime("%Y-%m-%d %H:%M"))
        if waited(stop, seconds_until(due, cli.clock())):
            break
    logger.info("The radio watch stopped.")
    return EXIT_OK


@contextmanager
def stopped_by_signals(stop: threading.Event) -> Generator[None]:
    """Turn the stop signals into ``stop`` while the watch runs. A second one stops at once."""

    def handle(number: int, frame: FrameType | None) -> None:
        if stop.is_set():
            raise KeyboardInterrupt
        stop.set()

    previous = {number: signal.signal(number, handle) for number in STOP_SIGNALS}
    try:
        yield
    finally:
        for number, handler in previous.items():
            signal.signal(number, handler)
