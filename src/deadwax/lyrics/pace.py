"""LRCLIB's turn, shared by every process of one deployment that asks it (#219).

``deadwax lyrics`` and ``acquire --watch``'s lyrics step each hold a client,
and a limiter in either alone paces only that process: together they would
reach two requests a second, two in flight at once. So the pace lives in a
file beside the lyrics cache both read, ``cache/lyrics.pace``:

- *one at a time.* A request is sent only while its sender holds an exclusive
  ``flock`` on the file, taken blocking. The kernel drops the lock with the
  process that held it, so a holder killed mid-request stalls nobody: the next
  asker takes its turn at once, and waits out what is left of the second.
- *a second apart.* The file holds the wall-clock time the last request
  started, whichever process sent it. The next one, under the lock, sleeps
  until a second has passed since then, and writes its own start before it
  sends. A stamp from the future -- the clock set back -- or one that cannot be
  read waits one whole interval, never longer.
- *taking turns.* An asker blocked on the lock is woken when it is let go,
  and takes it before its holder can again, so a pass of thousands of songs
  keeps the watch's step waiting for one of them, never for the whole pass.

A turn is reentrant within a holder, so the pass and the watch hold it across
one song -- the kept refusal read, the exact lookup, its search, a refusal
recorded -- and nobody else sends a request between a refusal and its keeping.
"""

from __future__ import annotations

import fcntl
import math
import os
import threading
import time
from contextlib import contextmanager
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable, Generator
    from pathlib import Path

#: The pace file's suffix, beside the lyrics cache it shares a stem with.
SUFFIX = ".pace"

#: Enough of the file to hold a stamp.
READ_BYTES = 64


class PaceError(Exception):
    """The pace file cannot be opened, locked, read or written."""


def beside(cache: Path) -> Path:
    """The pace file of the askers sharing the lyrics cache at ``cache``."""
    return cache.with_suffix(SUFFIX)


class SharedPacer:
    """One request at a time, each at least ``interval`` after the last, across processes."""

    def __init__(
        self,
        path: Path,
        interval: float,
        *,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.path = path
        self.interval = interval
        self._sleep = sleep
        self._clock = clock
        self._threads = threading.RLock()
        self._depth = 0
        self._handle: int | None = None

    @contextmanager
    def turn(self) -> Generator[None]:
        """Hold the deployment's turn; taken again by its holder, it is the same turn."""
        with self._threads:
            if self._depth == 0:
                self._handle = self._lock()
            self._depth += 1
            try:
                yield
            finally:
                self._depth -= 1
                if self._depth == 0:
                    handle, self._handle = self._handle, None
                    if handle is not None:
                        os.close(handle)

    def wait(self) -> None:
        """Sleep until the next request may start, then stamp its start. Takes the turn."""
        with self.turn():
            handle = self._handle
            assert handle is not None
            last = self._parse(self._read(handle))
            remaining = self._remaining(last)
            if remaining > 0:
                self._sleep(remaining)
            self._write(handle, self._clock())

    def _lock(self) -> int:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            handle = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o600)
        except OSError as exc:
            raise PaceError(f"cannot open LRCLIB's pace file at {self.path}: {exc}") from exc
        try:
            fcntl.flock(handle, fcntl.LOCK_EX)
        except OSError as exc:
            os.close(handle)
            raise PaceError(f"cannot lock LRCLIB's pace file at {self.path}: {exc}") from exc
        # Closing the descriptor releases the lock; a dead holder's closes with it.
        return handle

    def _remaining(self, last: float | None) -> float:
        if last is None:
            return 0.0
        elapsed = self._clock() - last
        return min(self.interval, max(0.0, self.interval - elapsed))

    def _parse(self, text: bytes) -> float | None:
        """The last request's start; an empty file, none."""
        stamp = text.decode("ascii", "replace").strip()
        if not stamp:
            return None
        try:
            last = float(stamp)
        except ValueError:
            last = math.nan
        # Unreadable is "just now": a whole interval, never a burst.
        return last if math.isfinite(last) else self._clock()

    def _read(self, handle: int) -> bytes:
        try:
            return os.pread(handle, READ_BYTES, 0)
        except OSError as exc:
            raise PaceError(f"cannot read LRCLIB's pace file at {self.path}: {exc}") from exc

    def _write(self, handle: int, started: float) -> None:
        try:
            os.ftruncate(handle, 0)
            os.pwrite(handle, f"{started!r}\n".encode("ascii"), 0)
        except OSError as exc:
            raise PaceError(f"cannot write LRCLIB's pace file at {self.path}: {exc}") from exc
