"""``deadwax narrate --watch``: a book shared from the phone, narrated with no shell (#83).

**Two lanes, so neither starves the other (#93).** The *intake* lane looks at
the inbox (:mod:`deadwax.narrate.intake`) every ``--interval`` and takes in,
one at a time and oldest first, every file that has arrived -- hashing,
sorting, extraction, and the OCR and conversion later formats need. It runs
in a thread of its own, so a long OCR never holds up listening. The
*narration* lane reads the ``extracted`` books a part at a time, in the order
:mod:`deadwax.narrate.queue` gives: upload order, with a new book's part 1
read right after the part in flight. A book giving way leaves every part so
far whole, and carries on from them at its next turn. The order is rebuilt
from the manifests and the part tags on disk at every turn, so a restart
picks up where the watch left: never re-narrating a part already there under
its hash (#92).

**Scans are targeted and coalesced.** As each part is renamed into place, a
scan of *that book's folder* in the audiobook library is wanted from
Navidrome, before the next part is started, through the sync module's
:class:`~deadwax.sync.subsonic.Scans` (#76): while a scan runs, the folders
wanted meanwhile are remembered and asked for together once it ends, and the
narration lane asks again at each turn and each idle look, so the last part
of a book always gets its scan. The library's id is looked up by its name
(``DEADWAX_AUDIOBOOK_LIBRARY``, by default ``Audiobooks``) through
``getMusicFolders`` at start, and a name the server does not list stops the
watch there: a book it could never scan is not narrated. When each folder was
last scanned is kept in ``cache/narrate/scans.json``, and at start every book
folder holding a file newer than its last scan is wanted again, so a watch
that died with a scan owed still pays it.

A scan Navidrome refuses -- an account that is no admin, a library deleted
since the watch started -- is logged once to ``narrate.log`` as an error
naming the account, the folders and the server's reason, with what would
change its answer (#111). The part stays written and its scan stays owed, so
the first scan the server accepts afterwards pays it, with no restart.

**Stopping.** A stop signal is taken between two chunks: the chunk in flight
is finished, the part is abandoned under its dot-name -- never its final one --
the intake lane finishes the file in hand, and the watch asks for the scan it
still owes and exits. A second signal stops at once. The book stays
``extracted``, so a restart narrates it again, keeping the parts already on
disk by their hash tags (#92). A book whose lock another narration holds is
passed over until nothing else waits, then tried again after an interval.

A book whose narration fails is logged and left ``extracted``, and is not tried
again until the watch restarts. A book manifest with uncommitted changes is
the owner's edit, and is skipped until ``narrate --apply`` commits it.

**Held books are retried at start (#94).** Before its first look, the intake
lane extracts again every held book whose ``held_on`` has moved since -- the
tool it names installed, an extractor for its format registered, or that
extractor's version moved -- keeping the owner's include choices. A narrated
book is never touched: a rule or engine bump reaches it only through
``narrate --redo``.

**The disk (#94).** Before each upload is taken in and each turn is read, and
between every two chunks spoken, the audiobook library's disk and the kept
sources' are asked for their free space. Below ``--min-free`` (5 GB unless
given) the watch stops with an error naming the disk that is short, rather than write a partial
file: the chunk in flight is finished and its part left under its dot-name.
"""

from __future__ import annotations

import json
import logging
import math
import os
import shutil
import signal
import tempfile
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from deadwax import home
from deadwax.command import EXIT_FAILURE, EXIT_OK
from deadwax.narrate.intake import IntakeError
from deadwax.narrate.manifest import MANIFEST_SUFFIX, BookManifestError
from deadwax.narrate.queue import Turn, Waiting, begun, next_turn
from deadwax.sync import audiobooks

if TYPE_CHECKING:
    import argparse
    from collections.abc import Callable, Generator, Mapping
    from types import FrameType

    from deadwax.narrate.audio import Encoder
    from deadwax.narrate.commits import BookStore
    from deadwax.narrate.intake import Arrivals, Intake
    from deadwax.narrate.manifest import Book
    from deadwax.narrate.paths import BookPaths
    from deadwax.narrate.protocols import Engine, Extractor
    from deadwax.narrate.textcache import TextCache
    from deadwax.sync.subsonic import Scans, Subsonic

    TagReader = Callable[[Path], str | None]

LIBRARY_VARIABLE = audiobooks.LIBRARY_VARIABLE
DEFAULT_LIBRARY = audiobooks.DEFAULT_LIBRARY
#: When each book folder was last scanned at the watch's asking; NVMe, gitignored.
#: Relative to the checkout holding the book manifests, as the caches are.
SCAN_LEDGER = home.SCAN_LEDGER

STOP_SIGNALS = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)
#: The free space below which the watch stops rather than write another file.
DEFAULT_MIN_FREE_GB = 5.0
GIGABYTE = 1_000_000_000
#: How long a watch going away waits for Navidrome's running scan to end, so
#: that the scan it still owes is asked for after it rather than dropped.
SCAN_FLUSH_SECONDS = 600.0

logger = logging.getLogger(__name__)


class WatchError(Exception):
    """The watch cannot start, naming what has to change first."""


class LowDiskError(WatchError):
    """The audiobook disk has less free space than ``--min-free`` allows."""


class FreeSpace:
    """Whether the disks the watch writes to have ``minimum`` bytes free, each asked afresh."""

    def __init__(
        self,
        paths: tuple[Path, ...],
        minimum: int,
        *,
        usage: Callable[[Path], Any] = shutil.disk_usage,
    ) -> None:
        self._paths = paths
        self._minimum = minimum
        self._usage = usage

    def short(self) -> str | None:
        """Why the watch has to stop for space, or ``None`` while there is enough."""
        for path in self._paths:
            free = int(self._usage(_existing(path)).free)
            if free < self._minimum:
                return (
                    f"{path} has {free / GIGABYTE:.1f} GB free, below --min-free "
                    f"{self._minimum / GIGABYTE:g} GB; nothing more is written until space "
                    "is freed and the watch is started again"
                )
        return None

    def check(self) -> None:
        """Raise :class:`LowDiskError` when :meth:`short` has a reason."""
        why = self.short()
        if why is not None:
            raise LowDiskError(why)


def _existing(path: Path) -> Path:
    """``path``, or its nearest parent that exists: a root not made yet is on its parent's disk."""
    for candidate in (path, *path.parents):
        if candidate.exists():
            return candidate
    return path


def audiobook_library(server: Subsonic, environ: Mapping[str, str]) -> str:
    """The audiobook library's id, by the name ``DEADWAX_AUDIOBOOK_LIBRARY`` gives it."""
    name = environ.get(LIBRARY_VARIABLE) or DEFAULT_LIBRARY
    libraries = server.music_folders()
    if name not in libraries:
        listed = ", ".join(repr(each) for each in sorted(libraries)) or "none"
        raise WatchError(
            f"Navidrome lists no library named {name!r} to {server.user} (it lists {listed}), "
            f"so no narrated part could ever be scanned; add the library, give {server.user} "
            f"access to it, or set {LIBRARY_VARIABLE}"
        )
    return libraries[name]


class ScanLedger:
    """When each folder was last scanned at the watch's asking, kept across restarts.

    Losing it costs one scan of every book folder, never a scan: a ledger that
    cannot be read or written is said and treated as empty.
    """

    def __init__(self, path: Path, *, clock: Callable[[], float] = time.time) -> None:
        self._path = path
        self._clock = clock
        self._lock = threading.Lock()
        self._asked = self._load()

    def record(self, targets: tuple[str, ...]) -> None:
        """The server accepted a scan of ``targets``; a whole scan names none and is not kept."""
        if not targets:
            return
        with self._lock:
            now = self._clock()
            self._asked.update(dict.fromkeys(targets, now))
            self._save()

    def owed(self, target: str, folder: Path) -> bool:
        """Whether ``folder`` holds a finished file newer than its last scan."""
        newest = _newest(folder)
        with self._lock:
            return newest is not None and newest > self._asked.get(target, -math.inf)

    def _load(self) -> dict[str, float]:
        try:
            loaded: Any = json.loads(self._path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as exc:
            logger.warning("%s unreadable, so every book folder is scanned: %s", self._path, exc)
            return {}
        if not isinstance(loaded, dict):
            logger.warning("%s is not a ledger, so every book folder is scanned", self._path)
            return {}
        entries = cast("dict[object, object]", loaded)
        return {
            str(key): float(value)
            for key, value in entries.items()
            if isinstance(value, int | float)
        }

    def _save(self) -> None:
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            handle, name = tempfile.mkstemp(dir=self._path.parent, prefix=f".{self._path.name}.")
        except OSError as exc:
            logger.warning("%s not written; a restart scans again: %s", self._path, exc)
            return
        try:
            with os.fdopen(handle, "w", encoding="utf-8") as stream:
                json.dump(self._asked, stream, indent=1, sort_keys=True)
            os.replace(name, self._path)
        except OSError as exc:
            Path(name).unlink(missing_ok=True)
            logger.warning("%s not written; a restart scans again: %s", self._path, exc)


def _newest(folder: Path) -> float | None:
    from deadwax.narrate.layout import WRITING_PREFIX

    try:
        times = [
            path.stat().st_mtime
            for path in folder.iterdir()
            if path.is_file() and not path.name.startswith(WRITING_PREFIX)
        ]
    except OSError:
        return None
    return max(times, default=None)


class Narration:
    """The books waiting to be read, in the queue's order, and the reading of one turn."""

    def __init__(
        self,
        store: BookStore,
        cache: TextCache,
        *,
        engine_for: Callable[[Book], Engine],
        encoder: Encoder,
        engine: str | None,
        scans: Scans,
        library_id: str,
        stop: threading.Event,
        ledger: ScanLedger | None = None,
        hash_of: TagReader | None = None,
        readers: Mapping[str, Callable[[Path], Any]] | None = None,
        free_space: FreeSpace | None = None,
    ) -> None:
        from deadwax.narrate.listing import part_hash_tag

        self._store = store
        self._cache = cache
        self._engine_for = engine_for
        self._encoder = encoder
        self._engine = engine
        self._scans = scans
        self._library_id = library_id
        self._stop = stop
        self._ledger = ledger
        self._hash_of = hash_of or part_hash_tag
        #: The narrator's other tag readers (``book_of``, ``seconds_of``), for the tests' fakes.
        self._readers = dict(readers or {})
        self._free_space = free_space
        #: Why the disk stopped the turn in flight, raised once the turn has ended.
        self._short: str | None = None
        self._failed: set[str] = set()
        #: Books another narration held the lock of: passed over until nothing else waits.
        self._busy: set[str] = set()
        self._said: set[tuple[str, str]] = set()
        #: Set by the intake lane when it extracts a book, which may have to go first.
        self._fresh = threading.Event()

    def arrived(self) -> None:
        """A book was extracted: the turn in flight asks the queue again once its part lands."""
        self._fresh.set()

    def next(self) -> Turn | None:
        """The turn the queue gives to the books that can be read now, or ``None``."""
        self._fresh.clear()
        waiting = self._waiting()
        if not waiting:
            # A busy book is tried again on the look after this one, an interval away.
            self._busy.clear()
        return next_turn(waiting)

    def narrate(self, turn: Turn) -> bool:
        """Read one turn, a part at a time, wanting a scan of its folder after each part.

        Returns whether the turn was read: ``False`` when another narration holds
        its lock, which leaves it to a later look rather than to the next one.
        """
        from deadwax.narrate import cover, lifecycle
        from deadwax.narrate.locks import BookBusyError
        from deadwax.narrate.narrator import BookNarrator, NarrationStopped, NarrationYielded

        slug = turn.slug
        narrator = BookNarrator(
            self._store.paths.root,
            engine_for=self._engine_for,
            encoder=self._encoder,
            landed=self.landed,
            cleared=self.cleared,
            stopping=self._stopping,
            gives_way=lambda: self._gives_way(turn),
            hash_of=self._hash_of,
            cover_of=lambda book: cover.of_book(book, self._store.paths),
            **self._readers,
        )
        book_id = self._store.read(slug).id
        logger.info("%s: narrating%s", slug, " its part 1 first" if turn.first_part_only else "")
        try:
            commit = lifecycle.narrate(
                self._store, self._cache, narrator, slug, engine=self._engine
            )
        except NarrationYielded as exc:
            logger.info("%s: %s to a book before it in the queue", slug, exc)
            return True
        except NarrationStopped as exc:
            if self._short is not None:
                raise LowDiskError(f"{slug}: {exc}: {self._short}") from exc
            logger.info("%s: %s; it resumes from its finished parts once restarted", slug, exc)
            return True
        except BookBusyError as exc:
            self._busy.add(book_id)
            self._once(slug, f"{slug}: {exc}; tried again once nothing else waits")
            return False
        except _narration_errors() as exc:
            self._failed.add(book_id)
            logger.error("%s: not narrated, and not tried again until restarted: %s", slug, exc)
            return True
        logger.info("%s: narrated%s", slug, "" if commit is None else f" in {commit}")
        return True

    def catch_up(self) -> None:
        """Want a scan of every book folder holding a file newer than its last scan."""
        if self._ledger is None:
            return
        from deadwax.narrate.layout import LayoutError, book_folder

        for slug, _ in self._manifests():
            try:
                book = self._store.read(slug)
                folder = book_folder(book, self._store.paths.root)
            except (BookManifestError, LayoutError):
                continue
            target = self._target(folder)
            if self._ledger.owed(target, folder):
                logger.info("%s: parts newer than its last scan; scanned again", slug)
                self._scans.want(target)

    def check_free_space(self) -> None:
        if self._free_space is not None:
            self._free_space.check()

    def _stopping(self) -> bool:
        if self._stop.is_set():
            return True
        if self._free_space is not None:
            self._short = self._free_space.short()
        return self._short is not None

    def _gives_way(self, turn: Turn) -> bool:
        """Whether the queue, asked again now a part has landed, puts another book first."""
        if not (turn.first_part_only or self._fresh.is_set()):
            return False
        self._fresh.clear()
        after = next_turn(self._waiting())
        return after is not None and after.slug != turn.slug

    def _waiting(self) -> list[Waiting]:
        waiting: list[Waiting] = []
        # Under the checkout's lock, so a manifest the intake lane is committing
        # is read before its write or after its commit, never between.
        with self._store.repository.lock():
            books = [(slug, self._readable(slug, path)) for slug, path in self._manifests()]
        for slug, book in books:
            if book is None or book.state != "extracted" or book.id in self._failed:
                continue
            if book.id in self._busy:
                continue
            started = begun(book, self._store, self._cache, self._hash_of)
            waiting.append(Waiting(slug, book.received_at, started))
        return waiting

    def _manifests(self) -> list[tuple[str, Path]]:
        return [
            (path.name.removesuffix(MANIFEST_SUFFIX), path)
            for path in sorted(self._store.directory.glob(f"*{MANIFEST_SUFFIX}"))
        ]

    def landed(self, path: Path) -> None:
        """A part, or a dropped audiobook, is in place: want a scan of its folder."""
        self._scans.want(self._target(path.parent))

    def cleared(self, folder: Path) -> None:
        """An earlier folder of a book lost its files (#116): want a scan of ``folder`` above it.

        The library's own root is no folder to target, so a whole scan is wanted there.
        """
        if folder.resolve() == self._store.paths.root.resolve():
            self._scans.want()
            return
        self._scans.want(self._target(folder))

    def _target(self, folder: Path) -> str:
        relative = folder.resolve().relative_to(self._store.paths.root.resolve()).as_posix()
        return f"{self._library_id}:{relative}"

    def _readable(self, slug: str, path: Path) -> Book | None:
        try:
            book = self._store.read(slug)
        except BookManifestError as exc:
            self._once(slug, f"{path} cannot be read, so it is not narrated: {exc}")
            return None
        if book.state == "extracted" and self._store.repository.changed(path):
            self._once(slug, f"{path} has the owner's changes: run narrate --apply {slug}")
            return None
        return book

    def _once(self, slug: str, message: str) -> None:
        if (slug, message) not in self._said:
            self._said.add((slug, message))
            logger.warning("%s", message)


def _narration_errors() -> tuple[type[Exception], ...]:
    """What failing one book raises; anything else is the checkout's or the box's, and stops."""
    from deadwax.narrate.audio import EncodeError
    from deadwax.narrate.commits import OwnerEditError
    from deadwax.narrate.layout import LayoutError
    from deadwax.narrate.lifecycle import LifecycleError
    from deadwax.narrate.narrator import NarrationError
    from deadwax.narrate.parts import PlanError
    from deadwax.narrate.protocols import EngineError
    from deadwax.narrate.textcache import TextCacheError

    return (
        BookManifestError,
        EncodeError,
        EngineError,
        LayoutError,
        LifecycleError,
        NarrationError,
        OwnerEditError,
        PlanError,
        TextCacheError,
    )


class Watch:
    """The intake lane and the narration lane, until stopped."""

    def __init__(
        self, arrivals: Arrivals, intake: Intake, narration: Narration, scans: Scans
    ) -> None:
        self._arrivals = arrivals
        self._intake = intake
        self._narration = narration
        self._scans = scans
        self._stuck: set[Path] = set()

    def retry_held(self) -> None:
        """The intake lane's start: extract again every held book whose hold has moved."""
        self._narration.check_free_space()
        if self._intake.retry_held():
            self._narration.arrived()

    def take_in(self, stop: threading.Event) -> None:
        """The intake lane's one look: take in, oldest first, what has arrived."""
        for upload in self._arrivals.poll():
            if stop.is_set():
                return
            self._narration.check_free_space()
            try:
                slug = self._intake.take(upload)
            except IntakeError as exc:
                # Not even set aside: left where it is, and said once, never fatal.
                if upload not in self._stuck:
                    self._stuck.add(upload)
                    logger.error("%s: left in the inbox: %s", upload.name, exc)
                continue
            if slug is not None:
                self._narration.arrived()

    def read(self, stop: threading.Event) -> bool:
        """The narration lane's one turn. Returns whether a book was read."""
        self._scans.settle()
        if stop.is_set():
            return False
        turn = self._narration.next()
        if turn is None:
            return False
        self._narration.check_free_space()
        return self._narration.narrate(turn)

    def look(self, stop: threading.Event) -> bool:
        """One look of each lane, in turn. Returns whether a book was read."""
        self.take_in(stop)
        return self.read(stop)

    def run(self, stop: threading.Event, interval: float) -> None:
        """Both lanes, every ``interval`` until ``stop``; reading straight on after a turn.

        The intake lane runs in a thread of its own. Whichever lane fails stops
        the other, and the failure is raised here once both have ended.
        """
        logger.info("watching %s", self._intake.inbox)
        self._narration.catch_up()
        failed: list[BaseException] = []
        intake = threading.Thread(
            target=self._intake_lane, args=(stop, interval, failed), name="narrate-intake"
        )
        intake.start()
        try:
            while not stop.is_set():
                if not self.read(stop):
                    stop.wait(interval)
        finally:
            stop.set()
            if intake.is_alive():
                logger.info("waiting for the intake lane to finish the upload in hand")
            intake.join()
        if failed:
            raise failed[0]

    def _intake_lane(
        self, stop: threading.Event, interval: float, failed: list[BaseException]
    ) -> None:
        try:
            self.retry_held()
            while not stop.is_set():
                self.take_in(stop)
                stop.wait(interval)
        except BaseException as exc:  # handed to run(), which raises it in the main thread
            failed.append(exc)
            stop.set()


def serve(watch: Watch, scans: Scans, stop: threading.Event, interval: float) -> None:
    """Run the watch, then ask for the scan it still owes, however it ended."""
    try:
        watch.run(stop, interval)
    finally:
        scans.flush(SCAN_FLUSH_SECONDS)


def run(args: argparse.Namespace, engine_loader: Callable[[Path], Callable[[Book], Engine]]) -> int:
    """``narrate --watch``, until a stop signal. Returns the exit code.

    ``secrets/.env`` wins over the environment, as it does for ``acquire``,
    for every variable the watch reads: the roots, the voices and the library.
    """
    from deadwax.narrate.paths import BookPaths
    from deadwax.sync.repository import RefusedError
    from deadwax.sync.subsonic import NavidromeError

    if args.interval <= 0:
        logger.error("--interval must be above 0")
        return EXIT_FAILURE
    if not 0 <= args.min_free < math.inf:
        logger.error("--min-free must be a number of gigabytes, 0 or above")
        return EXIT_FAILURE
    environ = home.settings(args.env_file)
    stop = threading.Event()
    try:
        watch, scans = _assemble(
            args, BookPaths.from_settings(environ, args.env_file), environ, stop, engine_loader
        )
    except (home.MissingSettingError, NavidromeError, OSError, RefusedError, WatchError) as exc:
        logger.error("narrate --watch cannot start: %s", exc)
        return EXIT_FAILURE
    try:
        with stopped_by_signals(stop):
            serve(watch, scans, stop, args.interval)
    except (RefusedError, OSError, WatchError) as exc:
        logger.error("the watch has stopped: %s", exc)
        return EXIT_FAILURE
    logger.info("stopped")
    return EXIT_OK


def _assemble(
    args: argparse.Namespace,
    paths: BookPaths,
    environ: Mapping[str, str],
    stop: threading.Event,
    engine_loader: Callable[[Path], Callable[[Book], Engine]],
) -> tuple[Watch, Scans]:
    """The watch over this checkout and server, refusing one whose library Navidrome lacks."""
    from deadwax.narrate import lifecycle
    from deadwax.narrate.audio import FfmpegEncoder
    from deadwax.narrate.commits import BookStore
    from deadwax.narrate.intake import Arrivals, Intake
    from deadwax.narrate.paths import TEXT_CACHE_DIR, TTS_CACHE_DIR
    from deadwax.narrate.textcache import TextCache
    from deadwax.snapshot.transport import UrllibTransport
    from deadwax.sync.repository import Repository
    from deadwax.sync.subsonic import Scans, Subsonic, load_credentials

    repository = Repository.for_home(home.home(), args.book_dir)
    server = Subsonic(load_credentials(args.env_file), UrllibTransport())
    library_id = audiobook_library(server, environ)
    store = BookStore(args.book_dir, paths, repository)
    cache = TextCache(repository.root / TEXT_CACHE_DIR)
    engine = lifecycle.installed_engine()
    ledger = ScanLedger(repository.root / SCAN_LEDGER)
    scans = Scans(server, asked=ledger.record)
    free_space = FreeSpace((paths.root, paths.sources), int(args.min_free * GIGABYTE))
    narration = Narration(
        store,
        cache,
        engine_for=engine_loader(repository.root / TTS_CACHE_DIR),
        encoder=FfmpegEncoder(),
        engine=engine,
        scans=scans,
        library_id=library_id,
        stop=stop,
        ledger=ledger,
        free_space=free_space,
    )
    intake = Intake(
        store,
        cache,
        engine=engine,
        environ=environ,
        landed=narration.landed,
        extractors=_extractors(repository.root / TEXT_CACHE_DIR, stop, environ),
    )
    return Watch(Arrivals(paths.inbox), intake, narration, scans), scans


def _extractors(
    cache: Path, stop: threading.Event, environ: Mapping[str, str]
) -> dict[str, Callable[[], Extractor]]:
    """The registered extractors, the PDF one OCR'ing a scan on the intake lane (#97)."""
    from deadwax.narrate import ocr
    from deadwax.narrate.extract import EXTRACTORS
    from deadwax.narrate.pdf import PdfExtractor

    try:
        limit = ocr.time_limit(environ)
    except ValueError as exc:
        raise WatchError(str(exc)) from exc
    reader = ocr.Ocr(cache, stop=stop, time_limit=limit)
    return {**EXTRACTORS, "pdf": lambda: PdfExtractor(ocr=reader)}


@contextmanager
def stopped_by_signals(stop: threading.Event) -> Generator[None]:
    """Turn the stop signals into ``stop``. A second one stops at once, mid-chunk."""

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
