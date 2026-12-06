"""The MusicBrainz side of resolution: one request per second, contactably.

Two constraints run this module, and both are conditions of being allowed to use
a free service at all:

*One request per second, on average.* Exceed it and MusicBrainz answers 503 to
everything until the rate drops. The limiter therefore lives in the client, not
in the caller — a caller that wanted to go faster could not, and concurrency is
deliberately not an option anyone can pass in. Nor is it one a caller can take:
``request --serve`` calls one client from a thread per phone request, and the
client lets one request through at a time.

*A User-Agent carrying contact information.* MusicBrainz throttles by
User-Agent, so an anonymous or dishonest one is not merely rude: it is how a
tool gets every one of its users blocked at once. The contact comes from
configuration and there is no default, because a default would be somebody
else's inbox.

The transport underneath is the stdlib one ``snapshot`` built. It is Spotify-
*named* rather than Spotify-*specific*, and the aliases below keep that naming
from leaking into this module's vocabulary.
"""

from __future__ import annotations

import logging
import re
import threading
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING
from urllib.parse import quote, urlencode

from deadwax import __version__
from deadwax.snapshot.jsonread import read_int, read_object, read_objects, read_str, read_strs
from deadwax.snapshot.transport import SpotifyError as TransportError
from deadwax.snapshot.transport import SpotifyHTTPError as TransportHTTPError

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from deadwax.snapshot.jsonread import JsonObject
    from deadwax.snapshot.transport import Transport

API_ROOT = "https://musicbrainz.org/ws/2"

#: The published limit. Not configurable: every way of making it larger is a way
#: of getting this project's User-Agent throttled for everybody using it.
MIN_REQUEST_INTERVAL_SECONDS = 1.0

#: Busy, not broken: 503 is over the rate limit, 429 a client asking too often.
BUSY_STATUSES = frozenset({429, 503})

#: The longest one busy retry waits. Since late 2026 MusicBrainz's global limiter
#: sheds about half of all requests with ``503`` and ``Retry-After: 1`` whoever
#: sent them, so a short wait usually gets through. A longer one is a backoff, and
#: a phone waiting through a backoff is a phone that gave up.
MAX_BUSY_WAIT_SECONDS = 2.0

#: MusicBrainz's own recommended shape: ``application/version ( contact )``.
USER_AGENT_TEMPLATE = "deadwax/{version} ( {contact} )"

#: A contact nobody can be reached at is the same as no contact at all, so the
#: check is for the shape of an address or a URL rather than for mere presence.
#: Parentheses are excluded because they delimit the contact inside the
#: User-Agent, and control characters because a header is a line-oriented format.
_NOT_IN_CONTACT = r"\s()\x00-\x1f\x7f"
CONTACT_PATTERN = re.compile(
    rf"^[^{_NOT_IN_CONTACT}]+@[^{_NOT_IN_CONTACT}]+\.[^{_NOT_IN_CONTACT}]+$"
    rf"|^https?://[^{_NOT_IN_CONTACT}]+$"
)

#: Anything MusicBrainz hands back as an id is checked before it is written into
#: a manifest that is meant to outlive this program. Always with fullmatch: "$"
#: also matches before a trailing newline, and an identifier does not end in one.
MBID_PATTERN = re.compile(r"^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$", re.IGNORECASE)

logger = logging.getLogger(__name__)


#: What a recording lookup asks for. ``artist-credits`` brings each credited
#: artist along, and with ``genres`` beside it MusicBrainz includes those
#: artists' genres too -- measured on 2026-10-06 -- so the artist fallback (#26)
#: rides on the recording's own request instead of costing one per artist.
RECORDING_INCLUDES = "genres+artist-credits"

#: What a recording lookup for a requested song asks for: enough for a row.
ROW_INCLUDES = "isrcs+artist-credits"

#: How many artists one search by name asks for (#230). Enough that the one
#: whose name or alias is the name is among them, however many share a word of it.
ARTIST_SEARCH_LIMIT = 25

#: How many recordings the search settling a shared name asks for (#231). Up to
#: three titles by every artist of the name, so a title several of them recorded
#: still brings back each one's.
TITLE_SEARCH_LIMIT = 25

#: Lucene's operators. Escaped, so punctuation in a name or in typed text is
#: searched for rather than parsed: a title with a colon in it is not a field
#: name. Here because the query syntax is MusicBrainz's, and both ``request``
#: and ``resolve`` send it (#230).
_LUCENE_SPECIAL = re.compile(r'([+\-&|!(){}\[\]^"~*?:\\/])')


def escape(text: str) -> str:
    """``text`` as a Lucene literal: every operator character backslash-escaped."""
    return _LUCENE_SPECIAL.sub(r"\\\1", text)


class MusicBrainzError(Exception):
    """A lookup could not be made, or could not be trusted."""


class ContactError(MusicBrainzError):
    """No usable contact address, so no request may be made at all."""


def user_agent(contact: str | None) -> str:
    """Build the User-Agent, refusing to make a request without a way back."""
    trimmed = (contact or "").strip()
    if not trimmed:
        raise ContactError(
            "MUSICBRAINZ_CONTACT is unset. MusicBrainz requires a User-Agent naming "
            "somebody it can reach — an email address or a project URL — and throttles "
            "by User-Agent, so an anonymous one is how every user of a tool gets blocked "
            "at once. Set it in secrets/.env (see secrets/.env.example)."
        )
    if not CONTACT_PATTERN.match(trimmed):
        raise ContactError(
            f"MUSICBRAINZ_CONTACT={trimmed!r} is not an email address or an http(s) URL. "
            "It goes into the User-Agent MusicBrainz would use to contact you, so it has "
            "to be something that actually reaches you."
        )
    return USER_AGENT_TEMPLATE.format(version=__version__, contact=trimmed)


class RateLimiter:
    """Spaces calls at no more than one per ``interval``, by sleeping."""

    def __init__(
        self,
        interval: float = MIN_REQUEST_INTERVAL_SECONDS,
        *,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._interval = interval
        self._sleep = sleep
        self._clock = clock
        self._last: float | None = None

    def wait(self) -> None:
        """Block until the next request would be within the limit."""
        if self._last is not None:
            remaining = self._interval - (self._clock() - self._last)
            if remaining > 0:
                self._sleep(remaining)
        # Re-read the clock rather than adding the interval to the previous
        # stamp: a slow response already spent the gap, and pretending otherwise
        # would let a stalled run burst the moment the service came back.
        self._last = self._clock()

    def defer(self, seconds: float) -> None:
        """Hold the next :meth:`wait` until ``seconds`` from now, if that is later."""
        self._last = max(self._last or 0.0, self._clock() + seconds - self._interval)


@dataclass(frozen=True)
class Genre:
    """One genre MusicBrainz lists for an entity, and how many voted for it."""

    name: str
    votes: int


@dataclass(frozen=True)
class ArtistGenres:
    """A credited artist and every genre listed for it, unfiltered."""

    mbid: str
    genres: tuple[Genre, ...]


@dataclass(frozen=True)
class RecordingGenres:
    """A recording's own genres and its credited artists', unfiltered.

    Unfiltered on purpose: what counts as a genre worth writing is decided when
    a file is tagged, so a change of threshold never costs another pass at one
    request a second. Empty is an answer too -- asked, and nothing listed.
    """

    genres: tuple[Genre, ...] = ()
    artists: tuple[ArtistGenres, ...] = ()


@dataclass(frozen=True)
class ArtistHit:
    """An artist as a search by name found it: enough to tell whether it is the name."""

    mbid: str
    name: str
    aliases: tuple[str, ...]
    #: ``None`` when the answer lists no genres at all, which a search answer
    #: does not (recorded 2026-12-01): they are then fetched on their own.
    genres: tuple[Genre, ...] | None


@dataclass(frozen=True)
class Recording:
    """One recording as a search or a lookup describes it, enough to tell it apart."""

    mbid: str
    title: str | None
    #: As credited on the recording, which is how a Spotify row names them too.
    artists: tuple[str, ...]
    length_ms: int | None
    #: Empty unless the lookup asked for them; a search lists them when it has any.
    isrcs: tuple[str, ...] = ()
    #: ``YYYY``, ``YYYY-MM`` or ``YYYY-MM-DD``, as MusicBrainz writes it.
    first_release_date: str | None = None
    #: The title of the earliest release a search found the recording on.
    first_release: str | None = None
    #: The MBIDs of the artists it credits, in credit order.
    artist_mbids: tuple[str, ...] = ()


#: The release-group types a recording's own release is issued as. A compilation,
#: a live album or a remix album says so in a secondary type.
PLAIN_RELEASE_TYPES = frozenset({"Album", "Single", "EP"})


@dataclass(frozen=True)
class Hit:
    """A recording as a search found it, with what the search said about it besides."""

    recording: Recording
    #: MusicBrainz's relevance, 0–100, against the best hit of the same search.
    score: int
    #: What tells it from recordings of the same name: "live, 2003-06-28", say.
    disambiguation: str
    #: How many releases it is on. A song everyone knows is on hundreds.
    releases: int
    #: Whether one of them is a plain album, single or EP, with no secondary type.
    plain_release: bool


class MusicBrainzClient:
    """Looks recordings up by ISRC, MBID or name, politely."""

    def __init__(
        self,
        contact: str | None,
        transport: Transport,
        *,
        limiter: RateLimiter | None = None,
        api_root: str = API_ROOT,
        busy_retries: int = 0,
    ) -> None:
        """``busy_retries`` is for a caller whose transport does not retry.

        Each one waits out a busy answer naming a wait of at most
        :data:`MAX_BUSY_WAIT_SECONDS`, and goes through the limiter, so the
        request after it is spaced from it too.
        """
        self._user_agent = user_agent(contact)
        self._transport = transport
        self._busy_retries = busy_retries
        self._limiter = limiter or RateLimiter()
        self._api_root = api_root.rstrip("/")
        self._one_at_a_time = threading.Lock()

    def recording_mbid(self, isrc: str) -> str | None:
        """The Recording MBID for ``isrc``, or ``None`` if MusicBrainz has no match."""
        url = f"{self._api_root}/isrc/{quote(isrc, safe='')}?fmt=json"
        payload = self._get(url)
        if payload is None:
            return None
        return _recording_mbid(payload, isrc)

    def recording_genres(self, mbid: str) -> RecordingGenres:
        """Genres for the recording ``mbid`` and for each artist it credits.

        A 404 -- a recording deleted upstream -- answers empty rather than
        failing: there is nothing to tag it with either way, and remembering
        that is what keeps the next run from asking again.
        """
        url = f"{self._api_root}/recording/{quote(mbid, safe='')}?inc={RECORDING_INCLUDES}&fmt=json"
        payload = self._get(url)
        if payload is None:
            return RecordingGenres()
        artists = (
            read_object(credit, "artist") for credit in read_objects(payload, "artist-credit")
        )
        return RecordingGenres(
            genres=_genres(payload),
            artists=tuple(
                ArtistGenres(artist_mbid, _genres(artist))
                for artist in artists
                if (artist_mbid := read_str(artist, "id")) and MBID_PATTERN.fullmatch(artist_mbid)
            ),
        )

    def recording(self, mbid: str) -> Recording | None:
        """The recording ``mbid`` with its ISRCs and artists, or ``None`` if there is none."""
        url = f"{self._api_root}/recording/{quote(mbid, safe='')}?inc={ROW_INCLUDES}&fmt=json"
        payload = self._get(url)
        return None if payload is None else _recording(payload)

    def search_recordings(self, query: str, *, limit: int) -> tuple[Hit, ...]:
        """The best matches for a Lucene ``query``, in MusicBrainz's order of score."""
        parameters = urlencode({"query": query, "limit": limit, "fmt": "json"})
        payload = self._get(f"{self._api_root}/recording?{parameters}")
        if payload is None:
            return ()
        found = (_hit(hit) for hit in read_objects(payload, "recordings"))
        return tuple(hit for hit in found if hit is not None)

    def search_artists(
        self, name: str, *, limit: int = ARTIST_SEARCH_LIMIT
    ) -> tuple[ArtistHit, ...]:
        """The artists whose name or alias is ``name`` as a phrase, in MusicBrainz's order.

        ``name`` is escaped here, never by the caller, so no name can change
        the search: it arrives from pasted YouTube links.
        """
        literal = escape(name)
        query = f'artist:"{literal}" OR alias:"{literal}"'
        parameters = urlencode({"query": query, "limit": limit, "fmt": "json"})
        payload = self._get(f"{self._api_root}/artist?{parameters}")
        if payload is None:
            return ()
        found = (_artist_hit(artist) for artist in read_objects(payload, "artists"))
        return tuple(hit for hit in found if hit is not None)

    def search_titles(
        self, name: str, titles: Sequence[str], *, limit: int = TITLE_SEARCH_LIMIT
    ) -> tuple[Hit, ...]:
        """Recordings credited to ``name`` whose title is one of ``titles``, as phrases.

        For telling apart the artists who share a name (#231): each hit's
        recording lists the MBIDs it credits. Every name and title is escaped
        here, never by the caller.
        """
        if not titles:
            return ()
        either = " OR ".join(f'recording:"{escape(title)}"' for title in titles)
        return self.search_recordings(f'artist:"{escape(name)}" AND ({either})', limit=limit)

    def artist_genres(self, mbid: str) -> tuple[Genre, ...]:
        """Every genre listed for the artist ``mbid``; empty for one MusicBrainz no longer has."""
        url = f"{self._api_root}/artist/{quote(mbid, safe='')}?inc=genres&fmt=json"
        payload = self._get(url)
        return () if payload is None else _genres(payload)

    def _get(self, url: str) -> JsonObject | None:
        """One rate-limited request. ``None`` is a 404, which is a real answer.

        The transport retries a 429 underneath this, outside the limiter's
        accounting. That is safe only because its fallback wait is longer than
        the interval here, so a retry cannot arrive early — worth knowing before
        either number is changed. It also holds only while one request is in
        flight at a time, which is why the lock is held across the request and
        not only the wait: another thread's request spaced a second after this
        one would otherwise land on top of this one's retry.

        The client's own busy retries (``busy_retries``) go through the limiter
        instead, under the same lock.
        """
        with self._one_at_a_time:
            for retry in range(self._busy_retries + 1):
                self._limiter.wait()
                try:
                    return self._send(url)
                except MusicBrainzError as exc:
                    wait = _busy_wait(exc)
                    if wait is None or retry == self._busy_retries:
                        raise
                    logger.info(
                        "MusicBrainz is busy; asking again in %.0fs (retry %d of %d)",
                        wait,
                        retry + 1,
                        self._busy_retries,
                    )
                    self._limiter.defer(wait)
            raise AssertionError("unreachable: the loop above either returns or raises")

    def _send(self, url: str) -> JsonObject | None:
        try:
            return self._transport.request("GET", url, headers={"User-Agent": self._user_agent})
        except TransportHTTPError as exc:
            if exc.status == 404:
                return None
            raise MusicBrainzError(_status_advice(exc)) from exc
        except TransportError as exc:
            raise MusicBrainzError(f"MusicBrainz lookup failed: {exc}") from exc


def is_busy(exc: MusicBrainzError) -> bool:
    """Whether MusicBrainz said it was busy, rather than that something was wrong."""
    cause = exc.__cause__
    return isinstance(cause, TransportHTTPError) and cause.status in BUSY_STATUSES


def _busy_wait(exc: MusicBrainzError) -> float | None:
    """How long to wait out a busy answer, or ``None`` when it is not worth waiting."""
    cause = exc.__cause__
    if not isinstance(cause, TransportHTTPError) or cause.status not in BUSY_STATUSES:
        return None
    wait = MIN_REQUEST_INTERVAL_SECONDS if cause.retry_after is None else cause.retry_after
    return wait if wait <= MAX_BUSY_WAIT_SECONDS else None


def _status_advice(exc: TransportHTTPError) -> str:
    if exc.status == 503:
        return (
            "MusicBrainz answered 503: the service is busy, or this client exceeded "
            "one request per second. Everything resolved so far is saved — wait, then "
            "re-run 'deadwax resolve' to carry on from the cache."
        )
    return f"MusicBrainz answered HTTP {exc.status}: {exc.detail}"


def _recording(payload: JsonObject) -> Recording | None:
    """A recording from a lookup or a search hit, or ``None`` if its id is not an MBID."""
    mbid = read_str(payload, "id")
    if mbid is None or not MBID_PATTERN.fullmatch(mbid):
        return None
    first_date = read_str(payload, "first-release-date")
    release = _first_release(read_objects(payload, "releases"), first_date)
    return Recording(
        mbid=mbid.lower(),
        title=read_str(payload, "title"),
        artists=tuple(
            name
            for credit in read_objects(payload, "artist-credit")
            if (name := read_str(credit, "name") or read_str(read_object(credit, "artist"), "name"))
        ),
        length_ms=read_int(payload, "length"),
        isrcs=read_strs(payload, "isrcs"),
        first_release_date=first_date or (read_str(release, "date") if release else None),
        first_release=read_str(release, "title") if release else None,
        artist_mbids=tuple(
            artist_mbid.lower()
            for credit in read_objects(payload, "artist-credit")
            if (artist_mbid := read_str(read_object(credit, "artist"), "id"))
            and MBID_PATTERN.fullmatch(artist_mbid)
        ),
    )


def _artist_hit(payload: JsonObject) -> ArtistHit | None:
    """An artist search hit, or ``None`` if its id is not an MBID or it has no name."""
    mbid = read_str(payload, "id")
    name = read_str(payload, "name")
    if mbid is None or not MBID_PATTERN.fullmatch(mbid) or not name:
        return None
    return ArtistHit(
        mbid=mbid.lower(),
        name=name,
        aliases=tuple(
            alias
            for entry in read_objects(payload, "aliases")
            if (alias := read_str(entry, "name"))
        ),
        genres=_genres(payload) if "genres" in payload else None,
    )


def _hit(payload: JsonObject) -> Hit | None:
    """A search hit, or ``None`` if its id is not an MBID."""
    recording = _recording(payload)
    if recording is None:
        return None
    releases = read_objects(payload, "releases")
    return Hit(
        recording=recording,
        score=read_int(payload, "score") or 0,
        disambiguation=read_str(payload, "disambiguation") or "",
        releases=len(releases),
        plain_release=any(_plain(read_object(release, "release-group")) for release in releases),
    )


def _plain(group: JsonObject) -> bool:
    return read_str(group, "primary-type") in PLAIN_RELEASE_TYPES and not read_strs(
        group, "secondary-types"
    )


def _first_release(releases: list[JsonObject], first_date: str | None) -> JsonObject | None:
    """The release the recording first came out on, if the listed ones say which.

    That is one dated ``first_date``. A search hit lists only some releases, so
    when none carries that date there is no telling, and an earlier-looking one
    from the list would be a wrong answer rather than no answer. Without a
    ``first_date`` the earliest dated release stands in. A tie goes to the
    title, so the answer does not depend on the order the server listed them in.
    """
    dated = [release for release in releases if read_str(release, "date")]
    if first_date is not None:
        dated = [release for release in dated if read_str(release, "date") == first_date]
    if not dated:
        return None
    return min(
        dated, key=lambda release: (read_str(release, "date"), read_str(release, "title") or "")
    )


def _genres(entity: JsonObject) -> tuple[Genre, ...]:
    """The genres listed on one entity, skipping any entry not shaped like one."""
    return tuple(
        Genre(name, votes)
        for genre in read_objects(entity, "genres")
        if (name := (read_str(genre, "name") or "").strip())
        and (votes := read_int(genre, "count")) is not None
    )


def _recording_mbid(payload: JsonObject, isrc: str) -> str | None:
    """Pick one recording out of the answer, the same way every time.

    An ISRC can map to several MusicBrainz recordings — the same performance
    entered twice, most often. Sorting before choosing means the manifest does
    not depend on the order the server happened to serialise them in, which is
    the difference between an identifier and a coin flip.
    """
    candidates = sorted(
        mbid
        for recording in read_objects(payload, "recordings")
        if (mbid := read_str(recording, "id")) and MBID_PATTERN.fullmatch(mbid)
    )
    if not candidates:
        return None
    if len(candidates) > 1:
        logger.warning(
            "%s matches %d MusicBrainz recordings; taking %s. They are probably "
            "duplicates worth merging upstream.",
            isrc,
            len(candidates),
            candidates[0],
        )
    return candidates[0]
