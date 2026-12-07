"""The LRCLIB client: an exact lookup per song, a search on a miss, each paced and sent once.

LRCLIB is volunteer-run and needs no key; what it asks of a client is that it
names itself and does not hammer it. So the client, not its caller, holds the
pace -- one request at a time, at least a second after the previous one, from
the whole deployment: :func:`client` paces on the file every asker of one
lyrics cache shares (:mod:`deadwax.lyrics.pace`, #219) -- and the transport
under it never retries: a 429 or a 503 retried by
``UrllibTransport`` would hide a refusal from the pass and send it five more
requests, so the first one reaches the caller as it was answered.

A request carries the song's title, first artist, album and duration as
encoded query parameters, and the ``deadwax/<version>`` User-Agent the
transport sets. Nothing about the owner: no contact, no account, no token.

*The search, on a miss.* A 404 from the exact lookup is followed by one
search by title and first artist. A candidate is taken only when its title and
artist equal the song's under :func:`fold_name` and its length is within
:data:`DURATION_MATCH_SECONDS` of the file's: another cut's timing must not
reach the file. Among several, timed lyrics go first, then plain words, then
an instrumental flag, then the lowest id. An exact lookup that answers 200 is
final, whatever it holds: only a miss is searched.

*A length LRCLIB will not be asked about.* LRCLIB refuses a duration outside
:data:`SHORTEST_ASKABLE_SECONDS` to :data:`LONGEST_ASKABLE_SECONDS` with 400,
on every ask, and a search could only take a record at the file's length, which
LRCLIB does not hold either. Such a song is nothing, and no request is sent
(#221).

What LRCLIB returns is untrusted text. It is kept as text, capped at
:data:`MAX_TEXT_BYTES`, and never logged in full.
"""

from __future__ import annotations

import logging
import re
import threading
from contextlib import contextmanager
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING, Any, Protocol, cast
from urllib.parse import urlencode

from deadwax.library.recordings import fold_name
from deadwax.lyrics import pace
from deadwax.resolve.musicbrainz import RateLimiter
from deadwax.snapshot.jsonread import JsonObject, as_object, read_str
from deadwax.snapshot.transport import SpotifyError as TransportError
from deadwax.snapshot.transport import SpotifyHTTPError as TransportHTTPError
from deadwax.snapshot.transport import UrllibTransport

if TYPE_CHECKING:
    from collections.abc import Generator, Mapping
    from contextlib import AbstractContextManager
    from pathlib import Path

    from deadwax.snapshot.transport import Opener

API_ROOT = "https://lrclib.net/api"

#: One request a second, both endpoints on the one limiter. Far under the
#: rate LRCLIB allows a client that names itself, and not configurable.
MIN_REQUEST_INTERVAL_SECONDS = 1.0

#: A lyric larger than this is not a song's lyric; it is kept as nothing.
MAX_TEXT_BYTES = 100 * 1024

#: LRCLIB saying no: too many requests, or this client is not welcome.
REFUSAL_STATUSES = frozenset({401, 403, 429})

NOT_FOUND = 404

#: The durations LRCLIB accepts, both ends included; any other is a 400
#: ``ValidationError`` (measured 2026-12-01: 3600 answered 404, 3601 400).
SHORTEST_ASKABLE_SECONDS = 1
LONGEST_ASKABLE_SECONDS = 3600

#: How far a search candidate's length may sit from the file's, as LRCLIB's
#: exact lookup matches it.
DURATION_MATCH_SECONDS = 2.0

#: A line LRCLIB's synced text starts with a time stamp, ``[mm:ss.xx]``. Text
#: carrying none -- only ``[ar:...]`` tags, or plain words in the wrong field --
#: is not timed, and keeping it as timed would keep it for good.
TIMED_LINE = re.compile(r"^\[\d{1,3}:\d{2}(?:\.\d{1,3})?\]", re.MULTILINE)

logger = logging.getLogger(__name__)


class Kind(StrEnum):
    """The four things LRCLIB can answer about a song."""

    TIMED = "timed"
    PLAIN = "plain"
    INSTRUMENTAL = "instrumental"
    NOTHING = "nothing"


@dataclass(frozen=True)
class Answer:
    """What LRCLIB said: the kind, the text for timed or plain, and its id for it."""

    kind: Kind
    text: str | None = None
    lrclib_id: int | None = None


NOTHING = Answer(Kind.NOTHING)


@dataclass(frozen=True)
class Song:
    """What a lookup sends: the manifest row's names and the file's own length."""

    title: str
    artist: str
    album: str | None
    #: Whole seconds, rounded from the file's length.
    duration: int


def askable(duration: int) -> bool:
    """Whether LRCLIB accepts a lookup at this many whole seconds."""
    return SHORTEST_ASKABLE_SECONDS <= duration <= LONGEST_ASKABLE_SECONDS


class LrclibError(Exception):
    """A request that brought no answer: a server error, a timeout, an odd reply.

    Never kept as an answer: an outage must not read as "no lyrics".
    """


class Refused(LrclibError):
    """LRCLIB refused the request (429, 401 or 403). The pass stops on it."""

    def __init__(self, status: int, retry_after: float | None) -> None:
        wait = "" if retry_after is None else f", Retry-After {retry_after:.0f}s"
        super().__init__(f"LRCLIB refused the request with {status}{wait}")
        self.status = status
        self.retry_after = retry_after


class JsonTransport(Protocol):
    """The one method of :class:`UrllibTransport` this client uses."""

    def request_json(self, method: str, url: str) -> Any: ...


def transport(opener: Opener | None = None) -> UrllibTransport:
    """The transport the command builds: no retries, so the first answer is the one seen."""
    return UrllibTransport(max_retries=0, opener=opener)


def client(cache: Path, opener: Opener | None = None) -> LrclibClient:
    """The client every asker builds: :func:`transport`, paced with every other asker of ``cache``.

    The pace file sits beside the lyrics cache, so ``deadwax lyrics`` and
    ``acquire --watch`` -- which read one refusal row there -- take one turn
    between them, one request a second from the deployment.
    """
    shared = pace.SharedPacer(pace.beside(cache), MIN_REQUEST_INTERVAL_SECONDS)
    return LrclibClient(transport(opener), pacer=shared)


class Pacer(Protocol):
    """Whose turn it is to ask, and when the next request may start."""

    def turn(self, within: float | None = None) -> AbstractContextManager[Any]:
        """Hold the turn: nobody else sends while it is held. Reentrant for its holder.

        Waited for at most ``within`` seconds, else :class:`~deadwax.lyrics.pace.TurnTimeout`.
        """
        ...

    def wait(self) -> None:
        """Inside the turn, sleep until the next request may start."""
        ...


class LocalPacer:
    """This process's pace alone: a client nothing else asks beside, as a test's."""

    def __init__(self, limiter: RateLimiter) -> None:
        self._limiter = limiter
        self._lock = threading.RLock()

    @contextmanager
    def turn(self, within: float | None = None) -> Generator[None]:
        if not self._lock.acquire(timeout=-1 if within is None else within):
            raise pace.TurnTimeout(f"another thread held LRCLIB's turn past {within:g} s")
        try:
            yield
        finally:
            self._lock.release()

    def wait(self) -> None:
        self._limiter.wait()


class LrclibClient:
    """Asks LRCLIB, one request at a time and a second apart."""

    def __init__(
        self,
        transport: JsonTransport,
        *,
        pacer: Pacer | None = None,
        limiter: RateLimiter | None = None,
        api_root: str = API_ROOT,
    ) -> None:
        self._transport = transport
        self._pacer = pacer or LocalPacer(limiter or RateLimiter(MIN_REQUEST_INTERVAL_SECONDS))
        self._api_root = api_root.rstrip("/")

    def turn(self, within: float | None = None) -> AbstractContextManager[Any]:
        """Hold the turn across more than one request, and what is read and kept between.

        ``within`` bounds the wait for it (#279): see :meth:`Pacer.turn`.
        """
        return self._pacer.turn(within)

    def get(self, song: Song) -> Answer:
        """The exact lookup, then one search on its 404. Raises :class:`LrclibError`.

        Two requests at most, each through the limiter and sent once, so a
        refusal of the search ends the pass as one of the lookup would; none,
        and nothing, for a length LRCLIB is not to be asked about.
        """
        if not askable(song.duration):
            return NOTHING
        payload = self._get("get", _query(song))
        if payload is None:
            return self.search(song)
        if not isinstance(payload, dict):
            raise LrclibError(f"LRCLIB answered {type(payload).__name__}, not an object")
        return answer_of(as_object(payload))

    def search(self, song: Song) -> Answer:
        """One search by title and artist; the best candidate at the file's length, or nothing."""
        payload = self._get("search", {"track_name": song.title, "artist_name": song.artist})
        if payload is None:
            return NOTHING
        if not isinstance(payload, list):
            raise LrclibError(f"LRCLIB's search answered {type(payload).__name__}, not a list")
        return best_candidate(song, cast("list[Any]", payload))

    def _get(self, endpoint: str, query: Mapping[str, str]) -> Any:
        url = f"{self._api_root}/{endpoint}?{urlencode(query)}"
        with self._pacer.turn():
            self._pacer.wait()
            try:
                return self._transport.request_json("GET", url)
            except TransportHTTPError as exc:
                if exc.status == NOT_FOUND:
                    return None
                if exc.status in REFUSAL_STATUSES:
                    # Uncapped: the transport's cap is for a sleep within one run,
                    # and this wait is kept across runs.
                    raise Refused(exc.status, exc.retry_after_named) from exc
                raise LrclibError(f"LRCLIB answered {exc.status}") from exc
            except TransportError as exc:
                raise LrclibError(f"LRCLIB could not be asked: {exc}") from exc


def _query(song: Song) -> dict[str, str]:
    query = {"track_name": song.title, "artist_name": song.artist}
    if song.album:
        query["album_name"] = song.album
    query["duration"] = str(song.duration)
    return query


def answer_of(payload: JsonObject) -> Answer:
    """Read one record LRCLIB returned. Raises :class:`LrclibError` on one without an id."""
    lrclib_id = payload.get("id")
    if not isinstance(lrclib_id, int) or isinstance(lrclib_id, bool):
        raise LrclibError("LRCLIB answered a record without an integer id")
    if payload.get("instrumental") is True:
        return Answer(Kind.INSTRUMENTAL, lrclib_id=lrclib_id)
    synced = read_str(payload, "syncedLyrics")
    # Synced text with no time stamp is words all the same: plain, and kept
    # only when the record has no plain text of its own.
    candidates = (
        (synced if synced and TIMED_LINE.search(synced) else None, Kind.TIMED),
        (read_str(payload, "plainLyrics"), Kind.PLAIN),
        (synced, Kind.PLAIN),
    )
    for text, kind in candidates:
        if not text or not text.strip():
            continue
        if len(text.encode("utf-8")) > MAX_TEXT_BYTES:
            logger.warning(
                "LRCLIB record %d holds %s lyrics over %d bytes; kept as nothing",
                lrclib_id,
                kind,
                MAX_TEXT_BYTES,
            )
            return NOTHING
        return Answer(kind, text, lrclib_id)
    return Answer(Kind.NOTHING, lrclib_id=lrclib_id)


def _same_name(theirs: object, ours: str) -> bool:
    if not isinstance(theirs, str):
        return False
    folded = fold_name(theirs)
    return bool(folded) and folded == fold_name(ours)


def accepts(song: Song, candidate: JsonObject) -> bool:
    """Whether a search candidate is this song: same title and artist, at the file's length."""
    duration = candidate.get("duration")
    if not isinstance(duration, int | float) or isinstance(duration, bool):
        return False
    return (
        _same_name(candidate.get("trackName"), song.title)
        and _same_name(candidate.get("artistName"), song.artist)
        and abs(duration - song.duration) <= DURATION_MATCH_SECONDS
    )


#: The order :func:`best_candidate` takes an accepted candidate's answer in.
CANDIDATE_TIERS = (Kind.TIMED, Kind.PLAIN, Kind.INSTRUMENTAL)


def best_candidate(song: Song, candidates: list[Any]) -> Answer:
    """Of the candidates :func:`accepts` takes: timed, then plain, then instrumental, lowest id.

    The tier is read off the answer :func:`answer_of` makes, never the raw record:
    a candidate read as nothing -- no words and no instrumental flag, or words
    over the cap -- holds no lyrics, so it is never taken at all, and words
    outrank another record's instrumental flag (#214).
    """
    accepted: list[tuple[int, Answer]] = []
    for candidate in candidates:
        record = as_object(candidate)
        if not accepts(song, record):
            continue
        try:
            answer = answer_of(record)
        except LrclibError as exc:
            logger.debug("A search candidate was passed over: %s", exc)
            continue
        if answer.kind is not Kind.NOTHING:
            # answer_of raised unless the record's id is an integer.
            accepted.append((cast("int", record["id"]), answer))
    if not accepted:
        return NOTHING
    return min(accepted, key=lambda pair: (CANDIDATE_TIERS.index(pair[1].kind), pair[0]))[1]
