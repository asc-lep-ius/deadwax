"""Keeping every synced playlist in step with its manifest, round after round.

``deadwax sync --watch`` makes a pass over the manifests every interval, 30
seconds by default. A pass is one ``getPlaylists``. A playlist is pulled with
``getPlaylist`` only when its ``changed`` stamp moved, its manifest changed on
disk, or it is due its periodic full check, and the library is listed only
when some playlist needs a whole round trip.

``changed`` is a cheap first check, never the last word: Navidrome's native
and Jellyfin APIs reorder a playlist without moving it. So every
:data:`FULL_CHECK_SECONDS` a round is a full one, which compares every
playlist's songs whatever its stamp says. A stamp that moved over the same
songs costs that one ``getPlaylist`` and nothing more — which is also what the
sync's own push looks like on the next round.

Nor does either side change when a row becomes pushable on its own: a track
``acquire`` downloads and Navidrome scans in, or a withheld song whose file is
back. A playlist with rows waiting on the library is taken through a whole
round trip in the full round, and the library is listed once for that round
however many playlists are waiting.

What does move is Navidrome's scan answer (#102). While a playlist is waiting,
an ordinary round asks ``getScanStatus`` once every :data:`SCAN_CHECK_SECONDS`
and, when no scan is running and the answer differs from the last check's,
takes every waiting playlist through a round trip as the full round would. A
download then reaches its playlist within about three minutes of its scan. A
server whose answer never moves leaves it to the full round, ten minutes at
most, which costs what it always did: some playlist is nearly always waiting,
so nothing cheaper than a moved answer may list the library.

*What is watched* is every manifest whose playlist carries its
``deadwax:<name>`` marker. A manifest without one is left alone, and
``deadwax sync --once <name>`` makes one -- except a playlist ``request``
imported from the phone or ``snapshot --commit`` imported from a catalogue,
whose playlist the next round creates just as ``--once`` would: see
:mod:`deadwax.sync.imports`. A playlist that was synced and is
gone is never recreated, which would make one deleted in the app impossible to
delete: :mod:`deadwax.sync.lifecycle` archives its manifest once two rounds in
a row find it gone, adopts each playlist the owner creates in the app, and
stops the watch when the server is missing more than half of them at once. A
round adopts after it has synced, so a playlist it adopts is watched from the
next round.

*A playlist of audiobook parts* (#299), such as a "to listen" list made in
Tempus, is never adopted: it is named once at info level and not fetched again
until its ``changed`` stamp moves, full rounds included. An empty playlist is
not one. The audiobook library is listed afresh each pass that needs it, so a
book narrated while the watch runs is recognised. Before its first pass does
anything, the watch checks that library is not the music library, and stops
if it is: see :func:`deadwax.sync.audiobooks.check_not_music`.

*The delete queue* is emptied first, before any manifest is visited, so the
round trips that follow push a deleted song out of every playlist that held
it: see :mod:`deadwax.sync.deletion`. It is never adopted.

*What is said* is what changed. A round trip that changed nothing and has
nothing new to report — the same rows still waiting on a download, the same
song nobody can identify — is logged at debug level, so the warnings a person
must read, a held removal or a song kept out of its playlist, are not buried
under the same pending list every ten minutes.

Everything remembered between rounds is in memory. A Navidrome ID is a fact
about one server on one day, and a restart costs one round trip per playlist,
and one report of everything standing. The one thing a round writes for
others to read is the plays it heard in the songs it read, recorded once it
is over by :mod:`deadwax.sync.listening`.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

from deadwax.library.banned import BannedError
from deadwax.snapshot import manifest
from deadwax.snapshot.manifest import MANIFEST_SUFFIX, ManifestError
from deadwax.sync import audiobooks, deletion, imports, lifecycle, runner, state
from deadwax.sync.repository import RefusedError
from deadwax.sync.rows import Library
from deadwax.sync.runner import SyncError
from deadwax.sync.state import StateError
from deadwax.sync.subsonic import NavidromeError

if TYPE_CHECKING:
    import threading
    from collections.abc import Callable, Mapping, Sequence
    from pathlib import Path

    from deadwax.sync.audiobooks import AudiobookLibrary, Parts
    from deadwax.sync.listening import Listening
    from deadwax.sync.repository import Repository
    from deadwax.sync.runner import Outcome
    from deadwax.sync.subsonic import PlaylistSummary, ScanStatus, Subsonic

#: How often a playlist's songs are compared in full though its stamp is still.
#: The reorders it is there to catch are made at a desk, not on the phone, so a
#: few minutes late costs nothing, and twenty quiet rounds out of twenty-one
#: then cost one request each.
FULL_CHECK_SECONDS = 600.0

#: How often a round may ask Navidrome whether a scan landed, while rows wait on
#: the library. Each check is one ``getScanStatus``; only a moved answer lists
#: the library, so a drain costs one listing every two minutes at most.
SCAN_CHECK_SECONDS = 120.0

#: What stops one manifest's round trip and not the pass: reported, and tried
#: again when its playlist or its manifest next changes, or in the full round.
RECOVERABLE = (
    BannedError,
    ManifestError,
    NavidromeError,
    RefusedError,
    StateError,
    SyncError,
    OSError,
)

#: What a marked playlist with no manifest is logged under, per slug.
UNCLAIMED = "unclaimed "

#: What a failure of the delete queue is logged under.
QUEUE = "delete queue"

#: What a failure to read the scan status is logged under.
SCAN = "scan status"

#: What a failure to check the audiobook library at start is logged under.
AUDIOBOOKS = "audiobook library"

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class _Seen:
    """What this process last knew about one manifest's playlist."""

    changed: str | None
    #: The playlist's songs after the last round trip, or ``None`` if it did
    #: not finish, which makes the next look at it a whole round trip.
    song_ids: tuple[str, ...] | None
    #: The manifest file as it stood then.
    stamp: tuple[int, int, int] | None
    #: Whether rows were waiting on the library: worth a round trip in the
    #: full round even if neither side changed.
    waiting: bool = False
    #: What the last report said that lasts: see :func:`_standing`.
    standing: tuple[str, ...] = ()
    #: The playlist's name: a rename moves ``changed`` over the same songs.
    name: str | None = None


class Watch:
    """Passes over every manifest in a directory, remembering what each one saw."""

    def __init__(
        self,
        manifest_dir: Path,
        *,
        server: Subsonic,
        native: Callable[[], Callable[[], Mapping[str, str]]],
        repository: Repository,
        state_dir: Path,
        library_root: Path,
        report: Callable[[Outcome], object],
        never_adopt: Sequence[str] = (),
        clock: Callable[[], float] = time.monotonic,
        full_check: float = FULL_CHECK_SECONDS,
        scan_check: float = SCAN_CHECK_SECONDS,
        listening: Listening | None = None,
        delete_queue: deletion.Queue | None = None,
        audiobooks: AudiobookLibrary | None = None,
    ) -> None:
        self._manifest_dir = manifest_dir
        self._audiobooks = audiobooks
        #: Whether the audiobook library has been checked not to be the music library.
        self._library_checked = audiobooks is None
        #: Playlists of audiobook parts, by ID: the ``changed`` stamp they were read at.
        self._audiobook_playlists: dict[str, str | None] = {}
        self._queue = delete_queue
        #: What the last report on the queue said that lasts.
        self._queue_standing: tuple[str, ...] = ()
        self._listening = listening
        self._server = server
        self._native = native
        self._repository = repository
        self._state_dir = state_dir
        self._library_root = library_root
        self._report = report
        self._clock = clock
        self._full_check = full_check
        self._scan_check = scan_check
        #: The scan answer the last check got while no scan ran; ``None`` until one has.
        self._scan_seen: ScanStatus | None = None
        self._next_scan_check: float | None = None
        self._never_adopt = tuple(never_adopt)
        self._seen: dict[str, _Seen] = {}
        #: Manifests whose playlist the last round found gone: archived if this one agrees.
        self._gone: set[str] = set()
        #: Playlists not adopted, by ID: the ``changed`` stamp and report of the last try.
        self._unadopted: dict[str, tuple[str | None, tuple[str, ...]]] = {}
        #: Playlists left out by their name alone, by ID, each named in the log once.
        self._named_out: set[str] = set()
        #: The last failure logged for each manifest, and for the pass ("").
        self._failing: dict[str, str] = {}
        self._rounds = 0
        self._next_full: float | None = None

    def run(self, stop: threading.Event, interval: float) -> None:
        """Pass after pass, ``interval`` seconds apart, until ``stop`` is set."""
        while not stop.is_set():
            self.round(stop)
            stop.wait(interval)

    def round(self, stop: threading.Event | None = None) -> None:
        """One pass over every manifest. ``stop`` ends it between two manifests.

        Raises :class:`~deadwax.sync.lifecycle.ServerLost`, having changed
        nothing, if the server is missing more than half of the marked playlists.
        """
        context = runner.Context(
            self._manifest_dir,
            server=self._server,
            native=self._native(),
            repository=self._repository,
            state_dir=self._state_dir,
            library=Library(self._library_root),
            listening=self._listening,
            audiobooks=self._audiobooks,
        )
        try:
            self._pass(context, stop)
        finally:
            context.record_plays()

    def _pass(self, context: runner.Context, stop: threading.Event | None) -> None:
        try:
            playlists = context.playlists()
        except NavidromeError as exc:
            self._fail("", f"could not list Navidrome's playlists: {exc}. Trying every round.")
            # A round with no reading does not agree that anything is gone.
            self._gone.clear()
            return
        self._recover("", "Navidrome answers again")
        paths = sorted(self._manifest_dir.glob(f"*{MANIFEST_SUFFIX}"))
        lifecycle.check_not_lost(paths, playlists, self._server.user, self._state_dir)
        if not self._check_library(context, paths):
            return
        self._empty_queue(context)
        full = self._full_round()
        if full:
            logger.debug("full round: comparing every playlist")
        waiting = full or self._scan_landed()
        watched = 0
        gone: set[str] = set()
        for path in paths:
            if stop is not None and stop.is_set():
                return
            watched += self._visit(path, context, full=full, waiting=waiting, gone=gone)
        present = {path.stem for path in paths}
        self._seen = {slug: seen for slug, seen in self._seen.items() if slug in present}
        self._forget_imports()
        self._gone = gone
        self._report_unclaimed(paths, playlists)
        self._adopt(context, full=full, stop=stop)
        self._rounds += 1
        if self._rounds == 1:
            logger.info(
                "watching %d playlist(s). %d manifest(s) in %s have none and are left alone; "
                "'deadwax sync --once NAME' makes one.",
                watched,
                len(paths) - watched,
                self._manifest_dir,
            )

    def _check_library(self, context: runner.Context, paths: Sequence[Path]) -> bool:
        """Whether the audiobook library has passed its check; raises if it is the music one.

        Tried each pass until a listing answers, and nothing else is done
        meanwhile: a check that passed on no listing would let the music
        library's songs all read as parts once a later listing worked.
        """
        if self._library_checked or self._audiobooks is None:
            return True
        parts = context.audiobook_parts()
        try:
            if parts is None or parts.failed:
                raise NavidromeError(parts.unknown if parts is not None else "not listed")
            synced = self._synced_song_ids(context, paths)
            measured = audiobooks.check_not_music(
                self._audiobooks.name,
                parts,
                synced,
                lambda song_id: context.catalogue().carries_identity(song_id),
            )
        except NavidromeError as exc:
            self._fail(
                AUDIOBOOKS,
                f"could not check that the audiobook library {self._audiobooks.name!r} is not "
                f"the music library: {exc}. Nothing is synced until it can be; trying every "
                "round.",
            )
            return False
        self._recover(AUDIOBOOKS, "the audiobook library is listed again")
        logger.info("%s", measured)
        self._library_checked = True
        return True

    def _synced_song_ids(self, context: runner.Context, paths: Sequence[Path]) -> set[str]:
        """Every song in the playlists carrying a manifest's marker: one ``getPlaylist`` each."""
        found: set[str] = set()
        for path in paths:
            try:
                marked = context.marked(path.stem)
            except SyncError:
                continue
            if marked is not None:
                found.update(context.server.playlist(marked.id).song_ids)
        return found

    def _empty_queue(self, context: runner.Context) -> None:
        """Delete every song in the delete queue, and say so when anything changed."""
        if self._queue is None:
            return
        try:
            emptied = self._queue.round(context, self._repository)
        except RECOVERABLE as exc:
            self._fail(QUEUE, f"the {self._queue.name!r} playlist: {exc}")
            return
        self._recover(QUEUE, f"the {self._queue.name!r} playlist is read again")
        standing = emptied.standing if emptied is not None else ()
        if emptied is not None and (emptied.deleted or standing != self._queue_standing):
            deletion.report(emptied)
        elif emptied is not None:
            logger.debug("the %r playlist: nothing new", self._queue.name)
        self._queue_standing = standing

    def _report_unclaimed(
        self, paths: Sequence[Path], playlists: Sequence[PlaylistSummary]
    ) -> None:
        """Name each marked playlist with no manifest, once, until it has one again."""
        unclaimed = set(lifecycle.unclaimed(paths, playlists, self._server.user))
        for slug in sorted(unclaimed):
            self._fail(
                f"{UNCLAIMED}{slug}",
                f"a playlist carries {runner.marker_for(slug)}, but {self._manifest_dir} has "
                f"no {slug}{MANIFEST_SUFFIX}: archived while the playlist lived on, or renamed "
                "on disk. It is neither synced nor adopted. Move the manifest back to sync it, "
                "or take the marker out of the playlist's comment to have it adopted anew.",
            )
        for about in [key for key in self._failing if key.startswith(UNCLAIMED)]:
            if about.removeprefix(UNCLAIMED) not in unclaimed:
                del self._failing[about]

    def _full_round(self) -> bool:
        """Whether this round compares every playlist in full. Every ``full_check`` seconds."""
        now = self._clock()
        if self._next_full is not None and now < self._next_full:
            return False
        self._next_full = now + self._full_check
        return True

    def _scan_landed(self) -> bool:
        """Whether a scan has landed since the last check: the waiting playlists' cue.

        Asks only while some playlist waits on the library, and at most once
        every ``scan_check`` seconds. A scan still running is looked at again
        by the next check, its answer not taken as the one to compare against.
        """
        waiting = sorted(slug for slug, seen in self._seen.items() if seen.waiting)
        now = self._clock()
        if not waiting or (self._next_scan_check is not None and now < self._next_scan_check):
            return False
        self._next_scan_check = now + self._scan_check
        try:
            status = self._server.scan_status()
        except NavidromeError as exc:
            self._fail(
                SCAN,
                f"could not read Navidrome's scan status: {exc}. Playlists waiting on the "
                "library get their round trip in the full round.",
            )
            return False
        self._recover(SCAN, "Navidrome's scan status is read again")
        if status.scanning:
            logger.debug("waiting-playlist check: Navidrome is scanning; looking again later")
            return False
        last, self._scan_seen = self._scan_seen, status
        if last is not None and (last.count, last.last_scan) == (status.count, status.last_scan):
            return False
        logger.info(
            "waiting-playlist check: %s; %d playlist(s) waiting on the library get a "
            "round trip: %s",
            _scan_change(last, status),
            len(waiting),
            ", ".join(waiting),
        )
        return True

    def _visit(
        self, path: Path, context: runner.Context, *, full: bool, waiting: bool, gone: set[str]
    ) -> bool:
        """Sync one manifest if anything says it is due. Returns whether it has a playlist.

        ``waiting`` says a playlist with rows waiting on the library is due a
        whole round trip this round. A manifest whose playlist is gone is added
        to ``gone``, unless this round archived it.
        """
        slug = path.stem
        try:
            found = context.marked(slug)
        except SyncError as exc:
            self._fail(slug, f"{path}: {exc}")
            return True
        if found is None:
            self._seen.pop(slug, None)
            if self._create_imported(path, context):
                return True
            if self._went(path, context):
                gone.add(slug)
            return False
        if slug in self._gone:
            logger.info("%s: its playlist is back, so the manifest stays where it is", slug)
        seen = self._seen.get(slug)
        whole = seen is None or (waiting and seen.waiting)
        if seen is not None and not (full or whole) and not _moved(seen, found, path):
            return True
        try:
            if not whole and self._unmoved(slug, seen, found, path, context):
                return True
            outcome = context.sync(path)
        except RECOVERABLE as exc:
            self._fail(slug, f"{path}: {exc}")
            self._seen[slug] = _Seen(found.changed, None, _stamp(path), name=found.name)
            return True
        self._recover(slug, f"{slug}: syncing again")
        standing = _standing(outcome)
        if seen is not None and _quiet(outcome) and standing == seen.standing:
            logger.debug("%s: nothing changed", slug)
        else:
            self._report(outcome)
        if outcome.again:
            self._seen.pop(slug, None)
        else:
            stamp = _stamp(path)
            self._seen[slug] = _Seen(
                found.changed, outcome.song_ids, stamp, outcome.waiting, standing, found.name
            )
        return True

    def _unmoved(
        self,
        slug: str,
        seen: _Seen | None,
        found: PlaylistSummary,
        path: Path,
        context: runner.Context,
    ) -> bool:
        """Whether the playlist and manifest hold what they did. Costs one ``getPlaylist``."""
        if seen is None or seen.song_ids is None or _stamp(path) != seen.stamp:
            return False
        if found.name != seen.name:
            return False
        if tuple(context.server.playlist(found.id).song_ids) != seen.song_ids:
            return False
        self._seen[slug] = replace(seen, changed=found.changed)
        return True

    def _fail(self, about: str, message: str) -> None:
        """Log a failure when it starts or changes, not on every round it lasts."""
        if self._failing.get(about) == message:
            logger.debug("%s", message)
            return
        self._failing[about] = message
        logger.error("%s", message)

    def _recover(self, about: str, message: str) -> None:
        if self._failing.pop(about, None) is not None:
            logger.info("%s", message)

    def _create_imported(self, path: Path, context: runner.Context) -> bool:
        """Create the playlist for a manifest imported elsewhere. Whether one was noted.

        Only while the manifest still came from the noted playlist, and only
        for one never synced: a synced manifest's playlist that is gone was
        deleted in the app, which archiving answers, never recreating.
        """
        slug = path.stem
        noted = imports.directory_in(self._state_dir)
        try:
            source = imports.asked(noted, slug)
        except OSError as exc:
            self._fail(slug, f"could not read the note that {slug} was imported: {exc}")
            return False
        if source is None:
            return False
        try:
            document = manifest.read(path)
        except ManifestError as exc:
            self._fail(slug, f"{path}: {exc}")
            return True
        if imports.source_of(document) != source or state.path_for(self._state_dir, slug).exists():
            logger.info("%s: no longer the playlist imported from %s", slug, source)
            imports.done(noted, slug)
            return False
        try:
            outcome = context.sync(path)
        except RECOVERABLE as exc:
            self._fail(slug, f"{path}: {exc}")
            return True
        imports.done(noted, slug)
        self._recover(slug, f"{slug}: syncing again")
        self._report(outcome)
        _report_filling(slug, outcome, len(document.tracks))
        return True

    def _forget_imports(self) -> None:
        """Drop a note whose manifest is gone: archived, renamed or reverted before its push.

        Looked for on disk now, not in the round's listing: an import committed
        while the round ran has a note and a manifest the listing never saw.
        """
        noted = imports.directory_in(self._state_dir)
        try:
            for slug in imports.noted(noted):
                if manifest.path_for(self._manifest_dir, slug).exists():
                    continue
                logger.info("%s: imported, but its manifest is gone; not creating it", slug)
                imports.done(noted, slug)
        except OSError as exc:
            self._fail(imports.DIRECTORY, f"could not read the imports in {noted}: {exc}")

    def _went(self, path: Path, context: runner.Context) -> bool:
        """Note a synced manifest's playlist gone; archive it if the last round agreed.

        Returns whether it is still waiting to be archived. A manifest never
        synced from here has no playlist to lose and is left alone.
        """
        slug = path.stem
        state_path = state.path_for(self._state_dir, slug)
        if not state_path.exists():
            return False
        try:
            previous = state.load(state_path)
        except StateError as exc:
            self._fail(slug, f"{path}: {exc}")
            return False
        playlist_id = previous.playlist_id if previous is not None else None
        unmarked = lifecycle.still_there(playlist_id, context.playlists(), self._server.user)
        if unmarked is not None:
            self._fail(
                slug,
                f"{slug}: its playlist {unmarked.name!r} no longer carries "
                f"{runner.marker_for(slug)} in its comment, so it is neither synced nor "
                "archived. Put the marker back to sync it again.",
            )
            return False
        if slug not in self._gone:
            logger.warning(
                "%s: its playlist is gone from Navidrome. If the next round finds the same, "
                "it was deleted in the app, and %s moves to the archive.",
                slug,
                path,
            )
            return True
        try:
            outcome = lifecycle.archive(
                path, repository=self._repository, state_dir=self._state_dir
            )
        except RECOVERABLE as exc:
            self._fail(slug, f"{path}: {exc}")
            return True
        self._recover(slug, f"{slug}: archived")
        self._report(outcome)
        return False

    def _adopt(self, context: runner.Context, *, full: bool, stop: threading.Event | None) -> None:
        """Adopt each playlist the owner created in the app, as a new manifest.

        One that could not be is tried again when its ``changed`` stamp moves,
        or in the full round. A playlist some manifest's state still names is
        that manifest's, whatever its comment says now, and is never adopted.
        """
        owner = self._server.user
        self._report_named_out(context.playlists(), owner)
        candidates = [
            playlist
            for playlist in lifecycle.adoptable(context.playlists(), owner, self._never_adopt)
            if self._queue is None or not self._queue.is_queue(playlist, owner)
        ]
        ids = {playlist.id for playlist in candidates}
        self._unadopted = {key: tried for key, tried in self._unadopted.items() if key in ids}
        self._audiobook_playlists = {
            key: changed for key, changed in self._audiobook_playlists.items() if key in ids
        }
        if not candidates:
            return
        claimed = {
            loaded.playlist_id
            for path in self._state_dir.glob(f"*{MANIFEST_SUFFIX}")
            if (loaded := _quietly_load(path)) is not None
        }
        for playlist in candidates:
            if stop is not None and stop.is_set():
                return
            last = self._unadopted.get(playlist.id)
            if playlist.id in claimed or (last and last[0] == playlist.changed and not full):
                continue
            known = self._audiobook_playlists
            if playlist.id in known and known[playlist.id] == playlist.changed:
                continue
            standing = self._adopt_one(playlist, context, last[1] if last else None)
            if standing is None:
                self._unadopted.pop(playlist.id, None)
            else:
                self._unadopted[playlist.id] = (playlist.changed, standing)

    def _report_named_out(self, playlists: Sequence[PlaylistSummary], owner: str) -> None:
        """Name, once each, the owner's playlists that only their name keeps from adoption.

        A playlist the owner calls ``Radio-Hits`` is never adopted, and without
        this nothing would say why. Radio's own, marked ones are not named.
        """
        named_out = {
            playlist.id: playlist
            for playlist in lifecycle.adoptable(playlists, owner, ())
            if lifecycle.never_adopted_by_name(playlist, self._never_adopt)
        }
        for playlist_id in sorted(named_out.keys() - self._named_out):
            logger.info(
                "%r (%s) is never adopted as a manifest: its name matches a never-adopt "
                "pattern. If you made it yourself and want it kept as a manifest, rename it.",
                named_out[playlist_id].name,
                playlist_id,
            )
        self._named_out = set(named_out)

    def _adopt_one(
        self, playlist: PlaylistSummary, context: runner.Context, reported: tuple[str, ...] | None
    ) -> tuple[str, ...] | None:
        """Try to adopt one playlist. Returns what stands in its way, or ``None``.

        ``None`` when it was adopted, or is a playlist of audiobook parts, which
        is never adopted and is remembered until its stamp moves. What stands is
        reported when it differs from ``reported``, last time's.
        """
        about = f"adopting {playlist.id}"
        try:
            outcome = lifecycle.adopt(
                playlist,
                context,
                manifest_dir=self._manifest_dir,
                repository=self._repository,
                state_dir=self._state_dir,
            )
        except RECOVERABLE as exc:
            self._fail(about, str(exc))
            return ()
        self._failing.pop(about, None)
        if outcome.unmapped and (parts := context.audiobook_parts()) is not None:
            outcome = audiobooks.classify(outcome, parts)
            if _all_parts(outcome, parts):
                if playlist.id not in self._audiobook_playlists:
                    logger.info("%s: a playlist of audiobook parts, not synced", playlist.name)
                self._audiobook_playlists[playlist.id] = playlist.changed
                return None
        self._audiobook_playlists.pop(playlist.id, None)
        standing = None if outcome.adopted else _standing(outcome)
        if standing is not None and standing == reported:
            logger.debug("%r: still not adopted", playlist.name)
        else:
            self._report(outcome)
        return standing


def _report_filling(slug: str, outcome: Outcome, rows: int) -> None:
    """Say how full a playlist created from an import is, so a half-empty one never reads as done.

    An import is mostly songs not downloaded yet: the playlist starts with the
    ones on disk and grows as ``acquire --watch`` drains the rest, a
    ``--limit`` at a time, run after run (#147).
    """
    if outcome.pushed is None:
        return
    if outcome.pushed >= rows:
        logger.info("%s: created from its import with all %d of its song(s)", slug, rows)
        return
    logger.info(
        "%s: created from its import with %d of its %d song(s), the ones on disk now; "
        "the rest arrive as acquire fetches them, a --limit at a time, run after run",
        slug,
        outcome.pushed,
        rows,
    )


def _all_parts(outcome: Outcome, parts: Parts) -> bool:
    """Whether a playlist that could not be adopted holds audiobook parts and nothing else."""
    return bool(outcome.song_ids) and parts.ids.issuperset(outcome.song_ids or ())


def _scan_change(last: ScanStatus | None, status: ScanStatus) -> str:
    """How a scan answer differs from the last check's, for the log."""
    if last is None:
        shown = f"count {status.count}"
        if status.last_scan is not None:
            shown += f", lastScan {status.last_scan}"
        return f"Navidrome's scan answer is the first this watch has read ({shown})"
    moved = f"count {last.count} -> {status.count}"
    if last.last_scan is not None or status.last_scan is not None:
        moved += f", lastScan {last.last_scan} -> {status.last_scan}"
    return f"Navidrome's scan answer moved ({moved})"


def _quiet(outcome: Outcome) -> bool:
    """Whether a round trip changed nothing on either side and was not held back."""
    left = outcome.merged.left_library if outcome.merged is not None else ()
    return not (
        outcome.created
        or outcome.commit is not None
        or outcome.pushed is not None
        or outcome.refilled
        or outcome.again
        or left
    )


def _standing(outcome: Outcome) -> tuple[str, ...]:
    """What a round trip reports that can stay true round after round."""
    return (
        *(f"pending {reason}: {track.describe()}" for track, reason in outcome.pending),
        *(
            f"unmapped {entry.position}: {entry.song.id}{' (audiobook)' if entry.audiobook else ''}"
            for entry in outcome.unmapped
        ),
        *(f"unbuildable {entry.key}: {entry.reason}" for entry in outcome.unbuildable),
        *(() if outcome.audiobooks_unknown is None else (outcome.audiobooks_unknown,)),
    )


def _quietly_load(path: Path) -> state.State | None:
    """A state file's contents, or ``None``: a broken one is reported by its own manifest."""
    try:
        return state.load(path)
    except StateError:
        return None


def _moved(seen: _Seen, found: PlaylistSummary, path: Path) -> bool:
    """Whether the cheap signs say either side changed: the stamp, or the file."""
    return found.changed != seen.changed or _stamp(path) != seen.stamp


def _stamp(path: Path) -> tuple[int, int, int] | None:
    """Enough of a file's status to tell it was replaced: manifests are written by rename."""
    try:
        status = path.stat()
    except OSError:
        return None
    return (status.st_ino, status.st_mtime_ns, status.st_size)
