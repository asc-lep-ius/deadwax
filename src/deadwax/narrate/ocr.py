"""OCR a scanned PDF with ocrmypdf, so the born-digital reader can read it (#97, from #69).

``ocrmypdf -l deu+eng --skip-text --output-type pdf`` runs as an external
process, never imported. ``--skip-text`` OCRs only the pages with no text
layer, so a book that mixes real text and scans keeps its real text.

The kept source is only ever read. The OCR'd file is a cache,
``cache/books/<id>/ocr.pdf``, rebuildable from the kept source for the
versions :meth:`Ocr.version` records as ``versions.ocr_version``.

**Abuse.** A hostile PDF reaches Ghostscript and Tesseract through ocrmypdf,
so it runs as the watch's user, under ``nice``, with ``--jobs 2``, in a
temporary directory inside the book's cache, and is killed past a time limit
per book (:data:`TIME_LIMIT_HOURS`, or ``DEADWAX_OCR_HOURS``).

**Stopping.** The watch's stop event is polled while OCR runs: a stop kills the
whole process group, removes the temporary directory and raises
:class:`OcrCancelled`, so no ``ocr.pdf`` is left and the next start runs OCR
again. The output reaches ``ocr.pdf`` only by a rename once ocrmypdf has
succeeded, so a cache is never half-written.

**Progress.** ocrmypdf prefixes each of its per-page log lines with the page
number; every :data:`PROGRESS_PAGES` pages seen is logged, beside the start
and the end.
"""

from __future__ import annotations

import logging
import os
import re
import shutil
import signal
import subprocess
import tempfile
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import IO, TYPE_CHECKING

from deadwax.narrate.manifest import SHA256_PATTERN, HeldOn

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

OCRMYPDF = "ocrmypdf"
TESSERACT = "tesseract"
#: Both of the voices' languages, whichever the book turns out to be in.
LANGUAGES = "deu+eng"
JOBS = 2
NICENESS = 10
TIME_LIMIT_HOURS = 4.0
TIME_LIMIT_VARIABLE = "DEADWAX_OCR_HOURS"
PROGRESS_PAGES = 50
OCR_FILE = "ocr.pdf"
TEMPORARY_PREFIX = ".ocr-"
#: How often the stop event and the clock are looked at while OCR runs.
POLL_SECONDS = 0.5
#: How long a killed ocrmypdf is given to go before it is killed outright.
GRACE_SECONDS = 10.0
VERSION_SECONDS = 30.0
#: ocrmypdf's exit code for a missing dependency, such as a Tesseract language.
MISSING_DEPENDENCY_EXIT = 3
#: Kept from ocrmypdf's log, to name why it failed.
TAIL_LINES = 5

MISSING_REASON = "scanned PDF: install ocrmypdf (and tesseract-ocr-eng, tesseract-ocr-deu)"
MISSING_HOLD = HeldOn(kind="tool", value=OCRMYPDF)
FAILED_HOLD = HeldOn(kind="check", value="ocr")
TIME_HOLD = HeldOn(kind="check", value="time")

_PAGE_LINE = re.compile(r"^\s*(\d+)\s")
_VERSION = re.compile(r"\d+(?:\.\d+)+\S*")

logger = logging.getLogger(__name__)


class OcrCancelled(Exception):
    """The watch was stopped while OCR ran; nothing was left in the cache."""


class OcrFailed(Exception):
    """OCR could not make a text layer: ``reason`` and ``held_on`` hold the book."""

    def __init__(self, reason: str, held_on: HeldOn) -> None:
        super().__init__(reason)
        self.reason = reason
        self.held_on = held_on


def time_limit(environ: Mapping[str, str]) -> float:
    """The per-book limit in seconds, from ``DEADWAX_OCR_HOURS``; empty means the default."""
    raw = environ.get(TIME_LIMIT_VARIABLE, "").strip()
    if not raw:
        return TIME_LIMIT_HOURS * 3600
    try:
        hours = float(raw)
    except ValueError as exc:
        raise ValueError(f"{TIME_LIMIT_VARIABLE}={raw!r} is not a number of hours") from exc
    if not 0 < hours < float("inf"):
        raise ValueError(f"{TIME_LIMIT_VARIABLE}={raw!r} must be above 0")
    return hours * 3600


@dataclass(frozen=True)
class Ocr:
    """ocrmypdf over a kept source, into ``<cache>/<id>/ocr.pdf``."""

    #: ``cache/books/``: the text cache's directory, one directory per book id.
    cache: Path
    #: Set when the watch is asked to stop; OCR in flight is cancelled.
    stop: threading.Event = field(default_factory=threading.Event)
    time_limit: float = TIME_LIMIT_HOURS * 3600
    #: A factory, not a default: a function stored on the class would bind as a method.
    which: Callable[[str], str | None] = field(default_factory=lambda: shutil.which)
    #: How each tool is started; a test runs fakes through the interpreter.
    ocrmypdf: tuple[str, ...] = (OCRMYPDF,)
    tesseract: tuple[str, ...] = (TESSERACT,)
    poll: float = POLL_SECONDS

    def missing(self) -> str | None:
        """The first tool OCR needs that is not on the box, or ``None``."""
        for name, command in ((OCRMYPDF, self.ocrmypdf), (TESSERACT, self.tesseract)):
            if self.which(command[0]) is None:
                return name
        return None

    def version(self) -> str:
        """``ocrmypdf-16.0.4+tesseract-5.3.4``: what made the text layer."""
        found = (_version_of(self.ocrmypdf), _version_of(self.tesseract))
        return f"{OCRMYPDF}-{found[0]}+{TESSERACT}-{found[1]}"

    def path(self, book_id: str) -> Path:
        if not SHA256_PATTERN.match(book_id):
            raise OcrFailed(f"{book_id!r} is not a book's id, so it has no OCR cache", FAILED_HOLD)
        return self.cache / book_id / OCR_FILE

    def run(self, source: Path, book_id: str, pages: int) -> Path:
        """OCR ``source`` into the book's ``ocr.pdf`` and return it.

        Raises :class:`OcrFailed` to hold the book, and :class:`OcrCancelled`
        when the stop event is set, leaving no ``ocr.pdf`` either way.
        """
        target = self.path(book_id)
        target.parent.mkdir(parents=True, exist_ok=True)
        _clear(target)
        work = Path(tempfile.mkdtemp(dir=target.parent, prefix=TEMPORARY_PREFIX))
        logger.info("%s: OCR of %d pages started", book_id[:8], pages)
        started = time.monotonic()
        try:
            output = work / OCR_FILE
            self._ocrmypdf(source, output, work, book_id, pages)
            if not output.is_file():
                raise OcrFailed("OCR ended without writing its output", FAILED_HOLD)
            os.replace(output, target)
        finally:
            shutil.rmtree(work, ignore_errors=True)
        minutes = (time.monotonic() - started) / 60
        logger.info("%s: OCR of %d pages done in %.1f min", book_id[:8], pages, minutes)
        return target

    def _ocrmypdf(self, source: Path, output: Path, work: Path, book_id: str, pages: int) -> None:
        command = [
            "nice",
            "-n",
            str(NICENESS),
            *self.ocrmypdf,
            "-l",
            LANGUAGES,
            "--skip-text",
            "--output-type",
            "pdf",
            "--jobs",
            str(JOBS),
            "-v",
            "1",
            "--",
            str(source),
            str(output),
        ]
        environment = {**os.environ, "TMPDIR": str(work)}
        process = subprocess.Popen(  # noqa: S603 -- a fixed command; the paths are ours
            command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            cwd=work,
            env=environment,
            text=True,
            errors="replace",
            start_new_session=True,
        )
        progress = _Progress(book_id, pages)
        assert process.stderr is not None
        reader = threading.Thread(
            target=progress.follow, args=(process.stderr,), name="ocr-log", daemon=True
        )
        reader.start()
        try:
            self._wait(process)
        finally:
            if process.poll() is None:
                _kill(process)
            reader.join(GRACE_SECONDS)
        if process.returncode != 0:
            raise _failure(process.returncode, progress.tail())

    def _wait(self, process: subprocess.Popen[str]) -> None:
        deadline = time.monotonic() + self.time_limit
        while process.poll() is None:
            if self.stop.is_set():
                _kill(process)
                raise OcrCancelled("the watch was stopped during OCR")
            if time.monotonic() > deadline:
                _kill(process)
                hours = self.time_limit / 3600
                raise OcrFailed(f"OCR took over {hours:g} h", TIME_HOLD)
            try:
                process.wait(self.poll)
            except subprocess.TimeoutExpired:
                continue


class _Progress:
    """ocrmypdf's log, read for the pages it has reached and the lines that end it."""

    def __init__(self, book_id: str, pages: int) -> None:
        self._book = book_id[:8]
        self._pages = pages
        self._seen: set[int] = set()
        self._said = 0
        self._tail: deque[str] = deque(maxlen=TAIL_LINES)

    def follow(self, stream: IO[str]) -> None:
        for line in stream:
            self.read(line)

    def read(self, line: str) -> None:
        text = line.strip()
        if text:
            self._tail.append(text)
        matched = _PAGE_LINE.match(line)
        if matched is None:
            return
        self._seen.add(int(matched.group(1)))
        reached = len(self._seen) // PROGRESS_PAGES * PROGRESS_PAGES
        if reached > self._said:
            self._said = reached
            logger.info("%s: OCR reached %d of %d pages", self._book, reached, self._pages)

    def tail(self) -> str:
        return self._tail[-1] if self._tail else "nothing"


def _failure(code: int, said: str) -> OcrFailed:
    if code == MISSING_DEPENDENCY_EXIT:
        return OcrFailed(f"{MISSING_REASON}: {said}", MISSING_HOLD)
    return OcrFailed(f"OCR failed with exit {code}: {said}", FAILED_HOLD)


def _kill(process: subprocess.Popen[str]) -> None:
    """End ocrmypdf and every Tesseract and Ghostscript it started.

    The group is killed outright at the end even when ocrmypdf went at the
    polite signal: a child that ignored it would outlive its work directory.
    """
    try:
        os.killpg(process.pid, signal.SIGTERM)
        process.wait(GRACE_SECONDS)
    except ProcessLookupError:
        return
    except subprocess.TimeoutExpired:
        pass
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        return
    process.wait()


def _clear(target: Path) -> None:
    """Drop this book's old ``ocr.pdf`` and any work a hard kill left beside it."""
    target.unlink(missing_ok=True)
    for left in target.parent.glob(f"{TEMPORARY_PREFIX}*"):
        shutil.rmtree(left, ignore_errors=True)


def _version_of(tool: tuple[str, ...]) -> str:
    try:
        done = subprocess.run(  # noqa: S603 -- a fixed command
            [*tool, "--version"],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=VERSION_SECONDS,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return "unknown"
    # Tesseract before 4 printed its version to stderr.
    found = _VERSION.search(done.stdout or done.stderr)
    return found.group(0) if found else "unknown"
