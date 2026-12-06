"""How often this project may talk to YouTube, and for how long at a stretch.

Three limits, because different things get an address flagged and a gap between
requests is only one of them.

**A gap between requests.** :data:`SECONDS_BETWEEN_TRACKS` is the floor, and it
is what :class:`deadwax.resolve.musicbrainz.RateLimiter` has always enforced
here. Not configurable and not parallelisable: the failure being guarded against
is not a slow run, it is an address YouTube stops serving for every other use it
has on this connection.

**A ceiling on video fetches** (#23). The gap is a floor and not a rate: what
actually spaces a Spotify-sourced track is spotDL itself, twenty-odd seconds a
run, so the gap almost never binds there. A track carrying its own video id has
no spotDL and no search, reaches its fetch in seconds, and so the same gap let
the direct path fetch videos about three times as fast -- for five hours, after
which the address was refused and has stayed refused. Only video fetches are
counted, because those are the requests YouTube's player answers and the ones it
refused: a search reads a results page and a thumbnail comes off an image CDN.
See :data:`SECONDS_BETWEEN_VIDEO_FETCHES` for the figure.

**A ceiling on how many go off in a row.** This is the one the gap does not
give you, and it is the one that was actually measured. ``acquire-loop.sh``
records it in its own words:

    Raising the cap to 500 and cutting the rest to 120s looked free -- neither
    changes the request rate inside a pass -- but a 500-track cap is a
    two-and-a-half hour unbroken session rather than seventy-five minutes, and
    the challenges started partway through the first one. The cap's real job is
    bounding how long we talk without pausing, which is exactly what got spent.

So the lever is unbroken session length, and until now nothing inside deadwax
held it. It was held by the *shell loop outside* deadwax, through ``--limit``,
which leaves two holes:

*``--limit 0`` bounds nothing at all.* Its own help text says lifting the cap is
"how an address gets flagged", and then the tool lifts it and talks until the
manifests run out.

*A cap counted in tracks is not a cap on what goes out, and the two came
apart.* A Spotify-sourced track costs **two** operations -- a search and a
download -- while a track that carries its own video id is fetched without
searching. That used to cost one, which is why the same ``--limit 250`` that
bought a seventy-five minute session on the Spotify-sourced playlists bought
half of one once five YouTube-sourced playlists went in. It now costs two as
well, because the thumbnail fetch draws on this same pacer. Counting operations
rather than tracks is what keeps the two paths costing the same when they next
diverge.

**The unit is an operation, not a packet.** One :meth:`Pacer.wait` is one tool
invocation or one thumbnail fetch, and either is *several* HTTP requests: the
thumbnail ladder alone is up to three GETs back to back, one yt-dlp download is
a watch page and a player fetch and a media stream, and one spotDL run talks to
Spotify and YouTube Music before it talks to yt-dlp. Do not divide
:data:`OPERATIONS_BEFORE_REST` by a duration and conclude the address is barely
being asked anything. The number this bounds is how long the process talks
without pausing, which is the lever the measurement actually identified.

**Where the numbers come from.** Both are read off the configuration that ran a
full day without a single challenge, rather than chosen: ``LIMIT=250`` tracks
and ``REST=300`` seconds, at two operations per Spotify-sourced track.

**What this does not transplant.** A pass in ``acquire-loop.sh`` is two
mitigations, not one: the rest, *and* a fresh cookie jar installed at the top of
every iteration. That second half is measured too -- "a jar verified good at
09:24 was dead by 10:00: 24 cookies down to 22, and every download failing 'The
page needs to be reloaded'". This holds the session length and nothing else, so
a long single-process run -- ``--limit 0``, say -- still degrades that way after
about half an hour. The shell loop remains the way to run unattended.

**``bot challenge`` is a reserved phrase in this process's output.**
``acquire-loop.sh`` greps the whole transcript for it to decide a pass was
refused, and answers with an hour's backoff, then two, then it gives up and
tells the operator their address is flagged. Only a real refusal may emit those
two words -- see :func:`deadwax.acquire.ytdlp.classify`, which is the one place
that should. A log line here that mentions them in passing is read as a block.
"""

from __future__ import annotations

import fcntl
import logging
import time
from contextlib import contextmanager
from typing import TYPE_CHECKING

from deadwax.resolve.musicbrainz import RateLimiter

if TYPE_CHECKING:
    from collections.abc import Callable, Generator
    from pathlib import Path

#: Seconds before each request this module makes -- a searched track therefore
#: waits twice, once before the search and once before the download. Not
#: configurable and not parallelisable: the failure being guarded against is not
#: a slow run, it is an address YouTube stops serving for every other use it has
#: on this connection. MusicBrainz's limiter exists for the same reason, which
#: is why this borrows it rather than growing a second one.
SECONDS_BETWEEN_TRACKS = 4.0

#: The fewest seconds between the starts of two video fetches: 2.5 a minute.
#: Read off the run that went thirty hours without a refusal, not chosen --
#: passes 2 to 18 of the anonymous loop fetched 2.3 to 2.6 videos a minute
#: through spotDL, and the direct path's 6 to 7.5 a minute is what preceded the
#: address being refused. A Spotify-sourced track already averages 24 to 26
#: seconds a fetch, so this almost never holds one back; it exists for the track
#: that reaches its fetch in seconds.
SECONDS_BETWEEN_VIDEO_FETCHES = 24.0

#: How many *operations* may go off in a row before the run has to stop and
#: rest -- one per :meth:`Pacer.wait`, which is one tool invocation or one
#: thumbnail fetch, and therefore several HTTP requests. See the module
#: docstring: this is not a packet count and must not be read as one.
#:
#: 250 tracks at two operations each -- the search and the download a
#: Spotify-sourced track costs -- which is the pass length that ran a full day
#: without a challenge. Counted in operations rather than tracks so that a
#: playlist needing no search cannot spend the same allowance twice as fast.
#:
#: Note the boundary this lands on: a ``--limit 250`` pass of Spotify-sourced
#: or video-id tracks spends at most 500 operations, so the rest never fires
#: inside ``acquire-loop.sh``'s default pass. A row naming no source (#30) costs
#: three -- a search, a fetch and a thumbnail -- so a pass heavy with those does
#: reach it, and resting then is the ceiling working, not a failure.
OPERATIONS_BEFORE_REST = 500

#: How long that rest is. ``REST=300`` in ``acquire-loop.sh``, for the same
#: reason and from the same measurement.
SECONDS_OF_REST = 300.0

#: Beside the library rather than in ``cache/``, because the deployment and the
#: development checkout each have a ``cache/`` of their own and share the
#: library -- a lock in either would not see a run started from the other.
LOCK_SUFFIX = ".youtube.lock"

logger = logging.getLogger(__name__)


class ClientBusy(Exception):
    """Another process on this library is already talking to YouTube."""


@contextmanager
def one_client(library_root: Path) -> Generator[None]:
    """Hold the one right to talk to YouTube for this library, or refuse at once.

    A :class:`Pacer` bounds one process. Two processes are two pacers and
    twice the rate against one address, which ``artwork-then-audio.sh`` prevents
    by running its passes one at a time -- and which nothing prevented for a
    second command started by hand beside it (#51). Refused rather than waited
    for: whoever started the second one should hear about the first.

    :raises ClientBusy: the lock is held by another process.
    """
    # Resolved, so two spellings of one library -- a symlink -- are one lock.
    root = library_root.resolve()
    path = root.parent / f"{root.name}{LOCK_SUFFIX}"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        handle = path.open("a")
    except OSError as exc:
        raise ClientBusy(
            f"cannot take the YouTube lock at {path}: {exc}. Is --library the library's real "
            "path, and its parent writable?"
        ) from exc
    with handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ClientBusy(
                f"another deadwax run is already talking to YouTube for this library (it holds "
                f"{path}). Two at once is twice the request rate against one address; wait "
                "for it to finish, or stop it"
            ) from exc
        yield


class Pacer:
    """A request gap, a ceiling on video fetches, and a rest after a long session.

    Drop-in for :class:`~deadwax.resolve.musicbrainz.RateLimiter` -- one
    :meth:`wait` before each request -- so every existing call site paces
    itself against the burst ceiling by doing nothing differently. The one
    call site that fetches a video calls :meth:`wait_for_video` instead.

    One instance per run, shared by every call site that talks to YouTube. That
    is the whole point of it: a per-call-site limiter bounds each kind of
    request and bounds the total not at all, which is how the search path, the
    download path and the artwork path could each look polite while the address
    saw three times the traffic any of them thought it was sending.
    """

    def __init__(
        self,
        interval: float = SECONDS_BETWEEN_TRACKS,
        *,
        video_interval: float = SECONDS_BETWEEN_VIDEO_FETCHES,
        burst: int = OPERATIONS_BEFORE_REST,
        rest: float = SECONDS_OF_REST,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._gap = RateLimiter(interval, sleep=sleep, clock=clock)
        self._video_interval = video_interval
        self._last_video: float | None = None
        #: ``0`` or less disables the ceiling. Nothing in the project asks for
        #: that; it exists so a test can isolate the gap from the rest.
        self._burst = burst
        self._rest = rest
        self._sleep = sleep
        self._clock = clock
        self._since_rest = 0

    @property
    def since_rest(self) -> int:
        """Operations since the last rest. Read by tests and by nothing else."""
        return self._since_rest

    def wait(self) -> None:
        """Block until the next request is allowed, resting first if it is due.

        The rest is taken *before* the request that would exceed the ceiling
        rather than after it, so the ceiling is a number this process never
        goes over rather than one it notices having passed.
        """
        self._rest_if_due()
        self._gap.wait()
        self._since_rest += 1

    def wait_for_video(self) -> None:
        """:meth:`wait`, for a request that fetches a video rather than a page or an image.

        The fetch is stamped once the gap is paid, not by a second limiter
        stamping before it: the gap can still sleep after the ceiling is met,
        and a stamp taken earlier than the fetch lets the next one in early.
        """
        self._rest_if_due()
        if self._last_video is not None:
            remaining = self._video_interval - (self._clock() - self._last_video)
            if remaining > 0:
                self._sleep(remaining)
        self._gap.wait()
        self._last_video = self._clock()
        self._since_rest += 1

    def _rest_if_due(self) -> None:
        if 0 < self._burst <= self._since_rest:
            logger.info(
                "%d operations since the last pause; resting %.0fs before the next one. "
                "This is the ceiling that keeps an unbroken session near the length that "
                "ran a full day without a refusal from YouTube, and it is not a failure. "
                "Deliberately worded to avoid the phrase acquire-loop.sh greps for.",
                self._since_rest,
                self._rest,
            )
            self._sleep(self._rest)
            self._since_rest = 0
