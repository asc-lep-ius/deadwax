"""``deadwax acquire --watch``: download what the phone asked for, unattended (#74).

``request --serve`` and ``sync`` commit every change they make to a manifest
themselves, so the checkout's HEAD moving over ``manifests/*.json`` is the
whole signal that something may have been asked for, besides the one run owed
when the watch starts, for a commit made before it began. The watch looks every
``--interval``, and once the manifests have stayed still for ``--settle`` --
so that five songs added from the phone in half a minute are one run, not five
-- it decides whether there is work from the dry run's own accounting, which
is local: a run that would fetch nothing sends YouTube nothing.

*What a run fetches* is the rows never attempted: a row an earlier run searched
for and did not find stays in ``unmatched.csv`` and is not asked about again,
because ``--retry-unmatched`` is never passed. The run is scoped to the
manifests holding those rows, capped by ``--limit``, anonymous -- an unattended
run never uses a cookie jar, whatever is configured -- under
``<library>.youtube.lock``, and paced by one :class:`~deadwax.acquire.pacing.Pacer`
kept for the life of the watch, so a new run never resets the gap since the
last video the previous one fetched.

*Each song is finished as it lands*, before the next is fetched, in
:class:`Finish`: a file taken straight from YouTube gets its video's thumbnail
(on the same pacer, under the same lock), the recording's genres are fetched
when the cache has none -- or, for a song with no recording that nothing else
answers, its first artist's, found by name (#232) -- the tags ``library
--write`` fills are written for that one file -- its genres among them, chosen
by its ISRC and its recording MBID, so a kept export answers a row MusicBrainz
never resolved (#226), and by its artist's other songs in the manifests where
it has neither (#229) -- its lyrics are asked of LRCLIB and written as ``lyrics
--write`` would (#192), the manifests naming it are rendered and a scan is
wanted -- so no song is scanned unfinished -- and the sync watch puts it in its
playlist on its next round. Scans coalesce (#76): while Navidrome is scanning,
a wanted scan is remembered and asked for once that one ends, at the watch's
next look, so a fast run never queues a scan per song and the last song always
gets one. A failed art, genre, tag or lyrics step is logged and does not hold
the song back; a refused thumbnail is a refusal like any other (#75). LRCLIB
refusing rests the lyrics step, never the watch: the refusal kept in the lyrics
cache, and an hour in memory after five failed requests in a row (#192). Nor
does another lyrics run holding LRCLIB's turn hold a landing: the step waits
for it a bounded time, then lets the song land owed (#279).

*A backlog drains on its own* (#147). A run that reaches ``--limit`` with
rows never attempted still waiting owes the next run at once, with no new
commit: a 2400-song import is fetched run after run rather than 50 songs and
a wait. Every run shares the one pacer, so the gap between videos and the rest
after every long stretch hold across the runs exactly as within one, and the
drain ends when nothing is left, when a refusal pauses the watch, or after a
run that left the backlog no smaller than the run before it: some rows spend a
slot on every run without ever being settled (a best match recorded gone, a
row with no duration), and once they fill ``--limit`` another run would only
ask the same again. The next manifest commit starts the drain afresh.

*It pauses rather than pushes* (#127). A run that ends early -- a bot
challenge, a "sign in to confirm", a tool gone missing, the breaker, a
selection or ban that stopped reading -- writes the pause marker,
``cache/acquire/paused.json`` under the home, and the watch goes on paused:
it starts no run while the marker exists, and still asks for the scans it
owes. A watch that starts and finds the marker starts paused, so a restart,
a reboot or a supervisor's restart policy never resumes it; only the owner
does, with ``acquire --resume`` (#143), whose removal of the marker starts the
run owed at the next look whether or not HEAD moved. An error escaping the loop writes the marker
before the process exits, and a watch whose ``cache/acquire/`` cannot hold
one does not start. A YouTube lock
held by another run is not a refusal: the run is put off to the next interval,
and the lock is what keeps two clients from talking to YouTube at once.

The fast path's boundary holds: the watch writes no manifest, and the commit
pathspec is ``:(glob)``, so a book manifest under ``manifests/books/`` never
starts a download.
"""

from __future__ import annotations

import argparse
import logging
import signal
import subprocess
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, Protocol

from deadwax import features, home
from deadwax.acquire import pause
from deadwax.acquire.genre_step import Genres, GenreStep
from deadwax.command import EXIT_FAILURE, EXIT_OK
from deadwax.lyrics.cache import FIRST_REFUSAL_WAIT
from deadwax.lyrics.lrclib import MIN_REQUEST_INTERVAL_SECONDS
from deadwax.snapshot.transport import DEFAULT_TIMEOUT_SECONDS

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Generator, Mapping, Sequence
    from contextlib import AbstractContextManager
    from pathlib import Path
    from types import FrameType

    from deadwax.acquire import thumbnails
    from deadwax.acquire.pacing import Pacer
    from deadwax.acquire.runner import Outcome, Summary
    from deadwax.lyrics.lrclib import Answer, Song
    from deadwax.lyrics.runner import Asker
    from deadwax.snapshot.manifest import Track
    from deadwax.sync.subsonic import Scans

STOP_SIGNALS = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)

#: How long one git command may take before the watch gives up on that look.
GIT_TIMEOUT_SECONDS = 30.0

#: How long a watch going away waits for Navidrome's running scan to end, so
#: that the scan it still owes is asked for after it rather than dropped.
SCAN_FLUSH_SECONDS = 600.0

#: The deadwax.toml switch the lyrics step needs.
LYRICS_FEATURE = "lyrics"

#: How long the lyrics step asks nothing after :data:`LYRICS_FAILURES_TO_REST`
#: failed requests in a row; the first refusal's wait, kept in memory (#192).
LYRICS_REST_SECONDS = FIRST_REFUSAL_WAIT.total_seconds()

#: Failed requests in a row, a refusal apart, before the lyrics step rests.
LYRICS_FAILURES_TO_REST = 5

#: The longest a running ``deadwax lyrics`` holds LRCLIB's turn for one song: a
#: lookup and its search, each after the pace's wait and up to the transport's
#: timeout.
LYRICS_SONG_TURN_SECONDS = 2 * (MIN_REQUEST_INTERVAL_SECONDS + DEFAULT_TIMEOUT_SECONDS)

#: How long the lyrics step waits for LRCLIB's turn before the song lands owed
#: (#279): two of a pass's songs, so a pass that is asking -- even one that takes
#: the turn back once before the step is woken -- never trips it, and only one
#: that is stopped while it holds the turn does.
LYRICS_TURN_SECONDS = 2 * LYRICS_SONG_TURN_SECONDS

logger = logging.getLogger(__name__)


class CheckoutError(Exception):
    """The manifest directory is not inside a git checkout the watch can read."""


class Checkout:
    """The git checkout holding the manifests, read and never written once found.

    Finding it in an empty home makes the data repo, as request and sync would:
    a ``.gitignore`` commit and an empty ``manifests/``, never a manifest.
    """

    def __init__(self, manifest_dir: Path) -> None:
        from deadwax.sync.repository import RefusedError, Repository

        # The rule request and sync commit under, so the watch reads the repo
        # they write, and an empty home has its first commit before HEAD is read.
        try:
            self.root = Repository.for_home(home.home(), manifest_dir).root
        except RefusedError as exc:
            raise CheckoutError(
                f"the watch is started by the commits request and sync make: {exc}"
            ) from exc
        relative = manifest_dir.resolve().relative_to(self.root.resolve()).as_posix()
        # :(glob), because a bare ``manifests/*.json`` matches in subdirectories
        # too, and a book manifest under manifests/books/ is not a playlist.
        self.pathspec = f":(glob){'' if relative == '.' else relative + '/'}*.json"

    def head(self) -> str | None:
        """The commit checked out now, or ``None`` having said why it cannot be read."""
        try:
            return self._run(self.root, "rev-parse", "--verify", "HEAD")
        except (OSError, subprocess.SubprocessError) as exc:
            logger.warning("could not read the checkout's HEAD: %s", exc)
            return None

    def touched(self, old: str, new: str) -> bool:
        """Whether any commit from ``old`` to ``new`` changed a playlist manifest.

        A diff that cannot be read counts as a change: what follows is the dry
        run, which is local, so a false alarm costs a library walk and nothing
        sent anywhere.
        """
        try:
            changed = self._run(self.root, "diff", "--name-only", old, new, "--", self.pathspec)
        except (OSError, subprocess.SubprocessError) as exc:
            logger.warning("could not compare %s with %s: %s", old[:12], new[:12], exc)
            return True
        return bool(changed)

    @staticmethod
    def _run(directory: Path, *arguments: str) -> str:
        result = subprocess.run(
            ["git", "-C", str(directory), *arguments],
            capture_output=True,
            text=True,
            check=True,
            timeout=GIT_TIMEOUT_SECONDS,
        )
        return result.stdout.strip()


class Stop(Protocol):
    """A :class:`threading.Event`, as far as the watch uses one."""

    def is_set(self) -> bool: ...

    def wait(self, timeout: float | None = None) -> bool: ...


class Busy(Exception):
    """Another run holds the YouTube lock; this one is put off, not refused."""


class Held(Exception):
    """The run stopped before a track because ``download`` is off; the rest is owed."""


@dataclass(frozen=True)
class Capped:
    """A run reached ``--limit`` with ``left`` rows never attempted still waiting (#147)."""

    left: int


class Watch:
    """Notice a manifest commit, let the manifests settle, then fetch once."""

    def __init__(
        self,
        checkout: Checkout,
        fetch: Callable[[], str | Capped | None],
        *,
        settle: float,
        clock: Callable[[], float] = time.monotonic,
        each_look: Callable[[], object] | None = None,
        held: Callable[[], str | None] | None = None,
        marker: Path,
    ) -> None:
        self._checkout = checkout
        #: The pause marker: while it exists, no run starts (#127).
        self._marker = marker
        #: A pause the marker could not be written for, held in memory instead.
        self._unwritten: pause.Pause | None = None
        self._was_paused = False
        self._lifted = False
        #: One download run. Returns why it stopped early, :class:`Capped` when
        #: its cap left a backlog, or ``None``; raises :class:`Busy` when
        #: another run holds the lock.
        self._fetch = fetch
        self._settle = settle
        self._clock = clock
        #: Run at every look, between runs: where an owed scan is asked for.
        self._each_look = each_look
        #: Asked before each run starts: a reason keeps the run owed, unstarted.
        self._held = held
        self._holding: str | None = None
        #: The backlog the last capped run of this drain left; a drain goes on
        #: only while each run leaves less than the one before it (#147).
        self._draining: int | None = None

    def run(self, stop: Stop, interval: float) -> None:
        """Look every ``interval`` until ``stop`` is set.

        A run that stops early pauses the watch rather than ending it, and so
        does an error escaping the loop, on its way out.
        """
        last = self._checkout.head()
        logger.info(
            "watching %s for manifest commits from %s, every %gs",
            self._checkout.root,
            (last or "an unreadable HEAD")[:12],
            interval,
        )
        # One run is owed at start: a commit made before the watch began -- the
        # import that let a container's watch start at all (#149), or one made
        # while it was down -- is never seen as HEAD moving. Its accounting is
        # local, so with nothing new it asks YouTube nothing.
        due: float | None = self._clock() + self._settle
        try:
            while not stop.is_set():
                if self._each_look is not None:
                    self._each_look()
                head = self._checkout.head()
                if head is not None and head != last:
                    if last is None or self._checkout.touched(last, head):
                        due = self._clock() + self._settle
                        self._draining = None
                    last = head
                if self._still_paused():
                    stop.wait(interval)
                    continue
                if self._lifted:
                    # The run the refusal cut short is owed; the dry run is local.
                    self._lifted = False
                    due = self._clock()
                now = self._clock()
                if due is not None and now >= due and not self._may_start():
                    due = now + interval
                elif due is not None and now >= due:
                    try:
                        stopped = self._fetch()
                    except Busy as exc:
                        logger.warning("%s. Trying again in %gs.", exc, interval)
                        due = self._clock() + interval
                    except Held:
                        # Logged by the next look's _may_start, which holds it there.
                        due = self._clock() + interval
                    else:
                        if isinstance(stopped, Capped):
                            due = self._drain(stopped)
                        else:
                            due, self._draining = None, None
                            if stopped is not None:
                                self._pause(stopped, last)
                    # A commit made during the run is looked for at once.
                    continue
                stop.wait(interval if due is None else min(interval, due - now))
        except Exception as exc:
            self._pause(f"the watch failed: {exc!r}", last)
            raise

    def _drain(self, capped: Capped) -> float | None:
        """When the next run of a drain is due: now while the backlog shrinks, else never."""
        before, self._draining = self._draining, capped.left
        if before is None or capped.left < before:
            logger.info(
                "%d song(s) still to fetch past this run's --limit; the next run starts now, "
                "on the same pacer",
                capped.left,
            )
            return self._clock()
        self._draining = None
        logger.warning(
            "the backlog did not shrink (%d song(s) left, behind rows every run asks for "
            "again); the drain stops until the next manifest commit -- see unmatched.csv",
            capped.left,
        )
        return None

    def _still_paused(self) -> bool:
        """Whether a pause holds now, saying so at every look it does."""
        held = pause.read(self._marker) or self._unwritten
        if held is None:
            if self._was_paused:
                logger.info("the pause is lifted; the run it cut short is owed")
                self._was_paused = False
                self._lifted = True
            return False
        self._was_paused = True
        logger.warning(
            "paused since %s, and no run starts until the owner runs "
            "'deadwax acquire --resume': %s",
            held.at,
            held.reason,
        )
        return True

    def _pause(self, reason: str, head: str | None) -> None:
        """Pause on ``reason``, on disk, and in memory too when the disk refuses it."""
        held = pause.Pause.now(reason, head)
        logger.error("the watch is paused and starts no run until the owner resumes it: %s", reason)
        try:
            pause.write(self._marker, held)
        except pause.PauseError as exc:
            # Held for this process's life: a restart then refuses on an unwritable cache.
            logger.error("%s; the pause holds until this watch exits", exc)
            self._unwritten = held

    def _may_start(self) -> bool:
        """Whether the run owed may start; a new reason not to is logged once."""
        reason = None if self._held is None else self._held()
        if reason != self._holding:
            if reason is None:
                logger.info("the run held back may start now")
            else:
                logger.warning("%s. The run owed waits until it is switched back on", reason)
            self._holding = reason
        return reason is None


def download_held() -> str | None:
    """Why ``deadwax.toml`` as it reads now holds a download run back, or None.

    Read on every look, so switching ``download`` off stops new runs without
    killing the one in progress, and switching it back on starts the one owed.
    """
    try:
        switches = features.load(features.config_path())
    except features.FeatureError as exc:
        return str(exc)
    return switches.refusal("acquire --watch", ["download"])


class Scanner(Protocol):
    """What :class:`Finish` asks of the server: :class:`~deadwax.sync.subsonic.Scans`."""

    def want(self) -> bool: ...


@dataclass(frozen=True)
class Art:
    """What fetches a YouTube-direct song's thumbnail: the run's own pacer, under its lock."""

    fetcher: thumbnails.Fetcher
    pacer: Pacer


@dataclass(frozen=True)
class Lyrics:
    """Where a landed song's lyrics are asked and kept, as ``deadwax lyrics --write`` (#192).

    The client is built once for the life of the watch and paces on the file
    beside the lyrics cache, so its one request a second holds across songs,
    runs and a ``deadwax lyrics`` asking at the same time (#219); it is apart
    from the YouTube pacer. The step waits for that turn at most
    ``turn_within`` seconds, so a pass stopped while it holds it never holds a
    landing (#279).
    """

    client: Asker
    cache_path: Path
    fingerprint_cache: Path | None = None
    now: Callable[[], datetime] = lambda: datetime.now(UTC)
    turn_within: float = LYRICS_TURN_SECONDS


class _Answered:
    """The lyrics step's client, counting the requests that brought an answer.

    Only such a request breaks a row of failures: a song that asked nothing,
    its answer kept or a refusal waited out, says nothing about LRCLIB.
    """

    def __init__(self, client: Asker) -> None:
        self._client = client
        self.count = 0

    def get(self, song: Song) -> Answer:
        answer = self._client.get(song)
        self.count += 1
        return answer

    def turn(self, within: float | None = None) -> AbstractContextManager[Any]:
        return self._client.turn(within)


class Finish:
    """Make one landed song playable and finished, before the next is fetched.

    Called by the runner with the library as it now stands. In order: the
    video's thumbnail for a file taken straight from YouTube, the recording's
    genres when the cache has none, or its first artist's by name where it has
    no recording (:mod:`~deadwax.acquire.genre_step`), the tags ``library --write`` fills for this
    one file, its lyrics from LRCLIB when the ``lyrics`` switch is on, the
    manifests naming it rendered, and a scan wanted -- so no song is scanned
    unfinished, and a playlist fills in a song at a time.

    A failed art, genre, tag or lyrics step is logged, one line naming the file
    and the step, and the song is still rendered and scanned: the loop's
    ``--artwork`` pass, ``library --write`` and ``lyrics --write`` remain the
    backfill. A thumbnail YouTube
    *refuses* is not a failure but a refusal, and ends the run once this song
    is rendered and scanned.
    """

    def __init__(
        self,
        *,
        manifest_dir: Path,
        library_root: Path,
        banned: Collection[str],
        scans: Scanner,
        art: Art | None = None,
        genres: Genres | None = None,
        tag: Callable[[Path], Sequence[str]] | None = None,
        lyrics: Lyrics | None = None,
    ) -> None:
        self._manifest_dir = manifest_dir
        self._library_root = library_root
        self._banned = banned
        self._scans = scans
        self._art = art
        self._genres = (
            None if genres is None else GenreStep(genres, manifest_dir, retag=self._write_tags)
        )
        self._tag = tag
        self._lyrics = lyrics
        self._answered = None if lyrics is None else _Answered(lyrics.client)
        self._lyrics_failures = 0
        self._lyrics_rest_until: datetime | None = None

    def __call__(self, outcome: Outcome, index: Mapping[str, Path]) -> str | None:
        """Finish one song. Returns YouTube's refusal of its thumbnail, when it refused."""
        key = outcome.key
        if key is None:
            return None
        held = index.get(key)
        refused = None
        if held is not None:
            refused = self._artwork(held, outcome.video_id)
            if self._genres is not None:
                self._genres(held, key, outcome.track)
            self._write_tags(held)
            self._fetch_lyrics(held, key, outcome.track)
        self._render(key, index)
        # Last, so no song is scanned unfinished. Coalesced: asked for now, or
        # owed until the running scan ends, and never dropped (#76).
        self._scans.want()
        return refused

    def _artwork(self, held: Path, video_id: str | None) -> str | None:
        from deadwax.acquire import artwork, thumbnails

        if self._art is None or video_id is None:
            return None
        wanted = artwork.wants_art(held)
        if wanted is None:
            _failed(held, "art", "its tags could not be read")
            return None
        if not wanted:
            return None
        try:
            status, reason = artwork.embed(
                held, video_id, fetcher=self._art.fetcher, pacer=self._art.pacer
            )
        except thumbnails.Blocked as exc:
            _failed(held, "art", str(exc))
            return f"YouTube refused the thumbnail of {video_id}: {exc}"
        if status is artwork.Status.FILLED:
            logger.info("%s: thumbnail embedded (%s)", held, reason)
        else:
            _failed(held, "art", reason)
        return None

    def _write_tags(self, held: Path) -> None:
        if self._tag is None:
            return
        problems = self._tag(held)
        if problems:
            _failed(held, "tags", "; ".join(problems))
        else:
            logger.info("%s: tagged", held)

    def _fetch_lyrics(self, held: Path, key: str, track: Track) -> None:
        from deadwax.lyrics import runner
        from deadwax.lyrics.cache import LyricsCache

        if self._lyrics is None or self._answered is None:
            return
        resting, answered = self._resting(), self._answered.count
        try:
            with LyricsCache.open(self._lyrics.cache_path) as cache:
                said = runner.land(
                    held,
                    key,
                    track,
                    cache=cache,
                    client=self._answered,
                    fingerprint_cache=self._lyrics.fingerprint_cache,
                    asking=resting is None,
                    within=self._lyrics.turn_within,
                    now=self._lyrics.now,
                )
        except Exception as exc:
            # Any error leaving Finish pauses the watch, and lyrics are not
            # worth a download run: the transport, the parser, the tag write and
            # a cache another lyrics run holds locked all end here (#192).
            _failed(held, "lyrics", str(exc) or repr(exc))
            self._count_lyrics_failure(exc)
            return
        if self._answered.count > answered:
            self._lyrics_failures = 0
        if resting is not None:
            said = f"{said}; not asked: the lyrics step rests until {resting}"
        logger.info("%s: %s", held, said)

    def _resting(self) -> str | None:
        """When the in-memory rest ends, while it lasts; ``None`` once it is over."""
        from deadwax.lyrics import runner

        until = self._lyrics_rest_until
        if until is None or self._lyrics is None:
            return None
        if self._lyrics.now() >= until:
            self._lyrics_rest_until = None
            return None
        return runner.when(until)

    def _count_lyrics_failure(self, exc: Exception) -> None:
        """Count a failed request; the fifth in a row rests the step, said once.

        A refusal is not counted: its wait is kept in the cache, where a
        restart and ``deadwax lyrics`` read it too. Nor is the cache's own
        error, which is no request.
        """
        from deadwax.lyrics.lrclib import LrclibError, Refused

        if self._lyrics is None or not isinstance(exc, LrclibError):
            return
        if isinstance(exc.__cause__, Refused):
            return
        self._lyrics_failures += 1
        if self._lyrics_failures < LYRICS_FAILURES_TO_REST:
            return
        from deadwax.lyrics import runner

        self._lyrics_failures = 0
        self._lyrics_rest_until = self._lyrics.now() + timedelta(seconds=LYRICS_REST_SECONDS)
        logger.warning(
            "LRCLIB failed %d requests in a row: the lyrics step rests, asking nothing"
            " before %s; songs landing meanwhile go on without lyrics, and"
            " `deadwax lyrics --write` catches them up",
            LYRICS_FAILURES_TO_REST,
            runner.when(self._lyrics_rest_until),
        )

    def _render(self, key: str, index: Mapping[str, Path]) -> None:
        from deadwax.render import runner as render

        paths = render.naming(sorted(self._manifest_dir.glob("*.json")), key)
        summary = render.render(
            paths, library_root=self._library_root, banned=self._banned, index=index
        )
        for outcome in summary.rendered:
            logger.info("%s: rendered %s", key, outcome.target)
        for outcome in summary.failed:
            logger.error("%s: %s could not be rendered: %s", key, outcome.path, outcome.reason)


def _failed(held: Path, step: str, reason: str) -> None:
    """One line per failed step, naming the file, so the backfill can be checked against it."""
    logger.warning(
        "%s: the %s step failed, and the song goes on without it: %s", held, step, reason
    )


class Downloads:
    """One download run of the watch: scoped, anonymous, locked, on the watch's pacer."""

    def __init__(
        self,
        args: argparse.Namespace,
        *,
        pacer: Pacer,
        finish: Callable[[Outcome, Mapping[str, Path]], str | None],
        held: Callable[[], str | None] | None = None,
    ) -> None:
        # --watch is a download run by definition; --download is not asked for.
        self._args = argparse.Namespace(**{**vars(args), "download": True})
        self._pacer = pacer
        self._finish = finish
        self._held = held

    def __call__(self) -> str | Capped | None:
        from deadwax.acquire import pacing

        try:
            with pacing.one_client(self._args.library):
                return self._run()
        except pacing.ClientBusy as exc:
            raise Busy(str(exc)) from exc

    def _run(self) -> str | Capped | None:
        from deadwax.acquire import cli, runner

        args = self._args
        paths = cli.manifest_paths(args)
        if paths is None:
            # The same answer next time, and the time after, so the watch pauses
            # rather than polling as if alive and never downloading again.
            return UNLISTABLE
        if not cli.bans_readable(args.banned):
            return UNBANNABLE
        # The thumbnail is the finish's to fetch, so that a refusal of it pauses
        # the watch rather than quietly turning artwork off (#75).
        acquisition = cli.build_acquisition(
            args,
            anonymous=True,
            pacer=self._pacer,
            landed=self._finish,
            artwork=False,
            held=self._held,
        )
        requested = runner.requested_rows(args.manifest_dir)
        forecast = acquisition.forecast(paths, requested)
        if forecast.fetches == 0:
            logger.info("nothing in the manifests is new to fetch; YouTube was not asked")
            return None
        wanted = {*forecast.searched, *forecast.direct, *forecast.by_metadata}
        scoped = [path for path in paths if path.stem in wanted]
        cli.report_forecast(forecast, download=True)
        summary = acquisition.run(scoped, requested)
        cli.save_report(summary, args.unmatched)
        cli.report(summary, download=True, unmatched_path=args.unmatched)
        if summary.held is not None:
            raise Held(summary.held)
        if summary.stopped is not None:
            return summary.stopped
        return capped(summary)


def capped(summary: Summary) -> Capped | None:
    """The backlog a run left at its cap, if any.

    Whether another run follows is :meth:`Watch._drain`'s call: a row can
    spend a slot on every run without being settled, so only a backlog that
    shrinks is worth another run.
    """
    from deadwax.acquire.runner import Status

    left = len(summary.of(Status.DEFERRED))
    return Capped(left) if left else None


#: Why a run paused the watch before asking anybody anything.
UNLISTABLE = "the manifests to download from could not be listed; see the error above"
UNBANNABLE = "banned.csv does not read, and nothing is fetched while a ban cannot be read"

#: Flags that make no sense on an unattended run, and what each would do.
REFUSED = (
    ("manifests", "a manifest named on the command line; the watch scopes each run itself"),
    ("artwork", "--artwork"),
    ("check_versions", "--check-versions"),
    ("replace_versions", "--replace-versions"),
    ("retry_unmatched", "--retry-unmatched; an unattended run never searches again"),
    ("cookie_file", "--cookie-file; an unattended run is always anonymous"),
)


def run(args: argparse.Namespace) -> int:
    """``acquire --watch``, until a stop signal. Returns the exit code.

    A refusal pauses the watch rather than ending it (#127), so only an
    unusable start, a stop signal or an error ends the process.
    """
    from deadwax.acquire import runner, thumbnails
    from deadwax.acquire.processes import Subprocess
    from deadwax.library import banned
    from deadwax.library.cli import Tagger
    from deadwax.snapshot.transport import UrllibTransport
    from deadwax.sync.subsonic import NavidromeError, Scans, Subsonic, load_credentials

    if not _usable(args):
        return EXIT_FAILURE
    marker = pause.path()
    try:
        pause.check_writable(marker)
        checkout = Checkout(args.manifest_dir)
        bans = banned.load(args.banned)
        server = Subsonic(load_credentials(args.env_file), UrllibTransport())
    except (pause.PauseError, CheckoutError, banned.BannedError, NavidromeError) as exc:
        logger.error("%s", exc)
        return EXIT_FAILURE
    # One for the life of the watch: a new run must not reset the gap since
    # the last video the previous one fetched. The thumbnails share it.
    pacer = runner.default_pacer()
    scans = Scans(server)
    finish = Finish(
        manifest_dir=args.manifest_dir,
        library_root=args.library,
        banned=bans.keys,
        scans=scans,
        art=Art(thumbnails.Fetcher(), pacer),
        genres=_genres(args),
        tag=Tagger(Subprocess(), manifest_dir=args.manifest_dir, cache_path=args.mb_cache),
        lyrics=lyrics_step(args),
    )
    downloads = Downloads(args, pacer=pacer, finish=finish, held=download_held)
    watch = Watch(
        checkout,
        downloads,
        settle=args.settle,
        each_look=scans.settle,
        held=download_held,
        marker=marker,
    )
    stop = threading.Event()
    with _stopped_by_signals(stop):
        serve(watch, scans, stop, args.interval)
    if pause.read(marker) is not None:
        logger.info("stopped, paused: the next watch starts paused too")
    else:
        logger.info("stopped")
    return EXIT_OK


def serve(watch: Watch, scans: Scans, stop: Stop, interval: float) -> None:
    """Run the watch, then ask for the scan it still owes, however it ended.

    A stop signal or an error: the songs that landed are on disk and rendered
    either way, and a scan wanted for them is never dropped. Only a second
    stop signal, which means "now", leaves it to the server's schedule.
    """
    try:
        watch.run(stop, interval)
    except Exception:
        scans.flush(SCAN_FLUSH_SECONDS)
        raise
    scans.flush(SCAN_FLUSH_SECONDS)


def _genres(args: argparse.Namespace) -> Genres | None:
    """Where a landed song's genres come from, or ``None`` having said why there is none.

    Not a refusal: a song without genres is still a song, and the loop's
    ``resolve --genres`` and ``library --write`` remain the backfill.
    """
    import os

    from deadwax.resolve.cli import CONTACT_VARIABLE
    from deadwax.resolve.musicbrainz import MusicBrainzClient, MusicBrainzError
    from deadwax.snapshot.auth import read_env_file
    from deadwax.snapshot.transport import UrllibTransport

    # The file wins over the environment, as it does for resolve.
    contact = {**os.environ, **read_env_file(args.env_file)}.get(CONTACT_VARIABLE)
    try:
        client = MusicBrainzClient(contact, UrllibTransport())
    except MusicBrainzError as exc:
        logger.warning("no genres are fetched for a landed song: %s", exc)
        return None
    return Genres(client, args.mb_cache)


def lyrics_step(args: argparse.Namespace) -> Lyrics | None:
    """The lyrics step, or ``None`` having said why there is none: the switch is off.

    Read once, at start: one client for the life of the watch, paced with
    every other asker of the lyrics cache.
    """
    from deadwax.lyrics import lrclib

    try:
        switches = features.load(features.config_path())
    except features.FeatureError as exc:
        logger.warning("no lyrics are asked for a landed song: %s", exc)
        return None
    if not switches.enabled(LYRICS_FEATURE):
        logger.info("lyrics are off in deadwax.toml: no landed song is asked about")
        return None
    cache = home.path(home.LYRICS_CACHE)
    return Lyrics(lrclib.client(cache), cache, args.fingerprint_cache)


def _usable(args: argparse.Namespace) -> bool:
    """Whether these arguments make an unattended run, having said why not."""
    from deadwax.acquire import cli

    refused = [what for name, what in REFUSED if getattr(args, name)]
    if refused:
        logger.error("--watch does not take %s", ", ".join(refused))
        return False
    if args.interval <= 0 or args.settle < 0:
        logger.error("--interval must be above 0 and --settle not below it")
        return False
    if args.limit <= 0:
        # The cap is one of the brakes on unattended traffic from the home address.
        logger.error("--watch is always capped; pass --limit N with N above 0")
        return False
    return cli.manifest_paths(args) is not None


@contextmanager
def _stopped_by_signals(stop: threading.Event) -> Generator[None]:
    """Turn the stop signals into ``stop``. A second one stops at once, mid-run."""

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
