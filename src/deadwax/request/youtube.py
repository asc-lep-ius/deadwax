"""A YouTube link pasted where the phone asks for a song, read as that one video (#54).

Often the song being heard is a video: a phonk remix, a bootleg, a live set.
The link is then the one thing to hand, and a name search finds nothing or a
different take. So a link is not searched for. The video it names is read, once,
and offered as the only match, keyed ``youtube:<id>`` in the field the shortcut
already sends back, so the shortcut needs no change.

*One metadata read, and nothing else.* No Deezer, no MusicBrainz, no download
and no cookies: a public video's metadata needs no session, so there is no way
to use one here, and the read is anonymous whatever jar acquire is given. The
facts about YouTube -- what a video id looks like, which hosts are YouTube's,
what a bot challenge, an age gate and a takedown sound like, and which deno
yt-dlp is handed (#274) -- come from :mod:`deadwax.acquire.ytdlp`, so one
machine reaches YouTube as one client, and the artist and title from
:func:`deadwax.snapshot.youtube.split_title`, exactly as for a playlist import.

*The pasted text never reaches an argv.* Only an id that matched the pattern is
used, inside a URL this module builds.

*A playlist link* (#77) is the other thing pasted, where the phone asks for
the playlist: :func:`playlist_id_in` recognises one whose only target is a
playlist, and :meth:`Reader.playlist` lists it with ``snapshot``'s own flat
read, so an import from the phone is the import from the shell. What it cannot
import -- a video, a mix, Liked videos, Watch Later, a Spotify playlist -- is
refused by :func:`refusal_at_playlist_prompt` saying where it goes, before
anything is read (#78).

*The home address is asked as little as possible.* Reads go one at a time, a
read is kept for a few minutes so the add after a search -- or the import after
the offer -- does not ask again, and after a bot challenge nothing is read for
a minute, as for Deezer and MusicBrainz. Nothing is retried.

*Nothing is read while downloads are paused* (#56). ``acquire --watch`` pauses
when YouTube refuses it, and until the owner runs ``acquire --resume`` nothing
is meant to reach YouTube from the home address: a paste then is told so, and
why, rather than read. A read already kept is still answered, since that asks
YouTube nothing. ``<library>.youtube.lock`` stays acquire's: a paste never
waits on a drain, which holds it nearly all the time.
"""

from __future__ import annotations

import json
import logging
import threading
from dataclasses import dataclass
from http import HTTPStatus
from typing import TYPE_CHECKING
from urllib.parse import SplitResult, parse_qs, urlsplit

from deadwax.acquire import ytdlp
from deadwax.acquire.processes import Result, ToolUnavailableError
from deadwax.request.search import Cooldown
from deadwax.snapshot import youtube as snapshot_youtube
from deadwax.snapshot.jsonread import as_object, read_bool, read_str
from deadwax.snapshot.manifest import Track
from deadwax.snapshot.youtube import split_title

if TYPE_CHECKING:
    from collections.abc import Callable

    from deadwax.acquire.pause import Pause
    from deadwax.acquire.processes import Runner
    from deadwax.snapshot.jsonread import JsonObject
    from deadwax.snapshot.youtube import Playlist

#: The prefix that marks a match, and an add, as a video rather than an MBID.
KEY_PREFIX = "youtube:"

#: How long one read stands in for asking again: long enough to pick the match
#: and add it, short enough that a video taken down meanwhile is noticed.
CACHE_SECONDS = 600.0

#: One video's metadata. Shorter than a search's, because a phone is waiting.
READ_TIMEOUT_SECONDS = 60.0

#: Where on a YouTube host the path is a playlist and nothing else (#77). A
#: ``/watch`` link carrying a ``list`` is one video, as #54 decided.
_PLAYLIST_PATH = "/playlist"

#: Where on a YouTube host the path is a video. ``/watch`` carries it in ``v``.
_WATCH_PATH = "/watch"
_SHORTS_PREFIX = "/shorts/"
#: How a past live stream is shared, and a recorded live set is one of the
#: songs this exists for.
_LIVE_PREFIX = "/live/"
_SHORT_HOST = "youtu.be"

#: Lists YouTube makes for one viewer rather than one somebody made: Liked
#: videos and Watch Later, private to an account, and every mix, which starts
#: ``RD`` and is generated afresh each time it is opened. None is importable.
#: YouTube Music's curated playlists start ``RD`` too, but as ``RDCLAK5uy_``,
#: and are fixed lists somebody made: those import, from the shell and here.
_ONE_VIEWER_LISTS = ("LL", "WL")
_MIX_PREFIX = "RD"
_CURATED_PREFIX = "RDCLAK5uy_"

#: Spotify's hosts, recognised only so a Spotify link is told where it goes.
_SPOTIFY_HOST = "spotify.com"

#: Live states that mean the video is not a recording yet. ``was_live`` is
#: absent on purpose: a past stream is a recording, and a live set is one of
#: the things this exists for.
_NOT_YET_RECORDED = ("is_live", "is_upcoming", "post_live")

MILLISECONDS_PER_SECOND = 1000

NOT_A_VIDEO = (
    "Only a link to one YouTube video can be added: a playlist or a channel cannot. "
    "Nothing was added."
)
PLAYLIST_AT_SONG = (
    "That is a link to a YouTube playlist: paste it at the playlist prompt, where it can "
    "be imported. Nothing was added."
)
VIDEO_AT_PLAYLIST = (
    "That is a link to one video: paste it at the song prompt. Nothing was imported."
)
ONE_VIEWER_AT_SONG = (
    "That list is one YouTube makes for its viewer -- a mix, Liked videos or Watch Later -- "
    "so it can be neither added nor imported: paste one video's link here. Nothing was added."
)
NOT_IMPORTABLE = (
    "That list is one YouTube makes for its viewer -- a mix, Liked videos or Watch Later -- "
    "so it is not a playlist that can be imported. Nothing was imported."
)
SPOTIFY_AT_PLAYLIST = (
    "Spotify playlists are imported on the server from an Exportify export with deadwax "
    "snapshot; the phone takes YouTube links. Nothing was imported."
)
COOLING = "YouTube was refusing a moment ago; try later. Nothing was added."
PLAYLIST_COOLING = "YouTube was refusing a moment ago; try later. Nothing was imported."
PAUSED = (
    "Downloads are paused, so YouTube is not asked anything until the owner runs "
    "deadwax acquire --resume on the server. Why they paused: {reason} {nothing}"
)

logger = logging.getLogger(__name__)


class Refused(Exception):
    """A link that cannot be added, with what the phone is told and the status it carries."""

    def __init__(self, message: str, status: HTTPStatus) -> None:
        super().__init__(message)
        self.status = status


@dataclass(frozen=True)
class Video:
    """One video, as YouTube describes it and as a manifest row would name it."""

    video_id: str
    title: str | None
    artists: tuple[str, ...]
    duration_ms: int

    @property
    def key(self) -> str:
        return f"{KEY_PREFIX}{self.video_id}"

    @property
    def url(self) -> str:
        return ytdlp.VIDEO_URL.format(video_id=self.video_id)

    def row(self, *, position: int, added_at: str) -> Track:
        """The row an add appends: the video's own naming, pinned to the video."""
        return Track(
            position=position,
            isrc=None,
            spotify_id=None,
            title=self.title,
            artists=self.artists,
            album=None,
            album_artist=None,
            duration_ms=self.duration_ms,
            added_at=added_at,
            youtube_id=self.video_id,
            requested=True,
        )


def is_link(typed: str) -> bool:
    """Whether what was typed is a link to somewhere on YouTube, video or not.

    A pasted link is one word; a typed song is usually several. A scheme is
    not required, because a link copied out of some apps arrives without one.
    """
    candidate = typed.strip()
    if not candidate or any(character.isspace() for character in candidate):
        return False
    return ytdlp.is_video_host(_split(candidate).netloc)


def video_id_in(link: str) -> str | None:
    """The video a YouTube link names, or ``None`` when it names something else.

    ``/watch?v=``, ``/shorts/<id>``, ``/live/<id>`` and ``youtu.be/<id>``, on any of YouTube's
    hosts, with any other query parameters. Narrower than
    :func:`deadwax.acquire.ytdlp.parse_video_id` on purpose: that takes the last
    path segment of any YouTube URL, and a channel handle can be eleven
    characters too.
    """
    split = _split(link.strip())
    if split.scheme not in ("http", "https") or not ytdlp.is_video_host(split.netloc):
        return None
    host = split.netloc.partition(":")[0].lower()
    path = split.path.rstrip("/")
    if host == _SHORT_HOST:
        candidates = [path.removeprefix("/")]
    elif path == _WATCH_PATH:
        candidates = parse_qs(split.query).get("v", [])
    elif path.startswith(_SHORTS_PREFIX):
        candidates = [path.removeprefix(_SHORTS_PREFIX)]
    elif path.startswith(_LIVE_PREFIX):
        candidates = [path.removeprefix(_LIVE_PREFIX)]
    else:
        return None
    return next((value for value in candidates if ytdlp.VIDEO_ID_PATTERN.fullmatch(value)), None)


def playlist_id_in(link: str) -> str | None:
    """The playlist a link names when a playlist is all it names, or ``None``.

    ``/playlist?list=<id>`` on any of YouTube's hosts, the id checked by
    :func:`deadwax.snapshot.youtube.parse_playlist_id` as an import from the
    shell checks it. A ``/watch`` link with a ``list`` is a video, never this.
    """
    candidate = link.strip()
    if not is_link(candidate):
        return None
    split = _split(candidate)
    if split.scheme not in ("http", "https") or split.path.rstrip("/") != _PLAYLIST_PATH:
        return None
    return snapshot_youtube.parse_playlist_id(split.geturl())


def is_playlist_link(link: str) -> bool:
    """Whether a YouTube link is to a playlist page, importable or not (#78)."""
    candidate = link.strip()
    if not is_link(candidate):
        return False
    split = _split(candidate)
    return split.path.rstrip("/") == _PLAYLIST_PATH and "list" in parse_qs(split.query)


def refusal_at_playlist_prompt(typed: str) -> str | None:
    """Why a link pasted where the playlist's name goes cannot be imported, or ``None`` (#78).

    Only a one-word http(s) URL on a YouTube or Spotify host is a link here, so a
    name -- "Spotify chill", "LL", "spotify.com" -- is still matched as a name.
    A link pasted without its scheme counts only when it has a path past the host. A mix is refused
    before a video, since a mix link is a ``/watch`` link too. Nothing is read.
    """
    split = _pasted_url(typed)
    if split is None:
        return None
    if _is_spotify_host(split.netloc):
        return SPOTIFY_AT_PLAYLIST
    if not ytdlp.is_video_host(split.netloc):
        return None
    if is_one_viewer_link(typed):
        return NOT_IMPORTABLE
    if video_id_in(split.geturl()) is not None:
        return VIDEO_AT_PLAYLIST
    return None


def _pasted_url(typed: str) -> SplitResult | None:
    candidate = typed.strip()
    if not candidate or any(character.isspace() for character in candidate):
        return None
    split = _split(candidate)
    if "://" not in candidate and split.path in ("", "/"):
        return None
    return split if split.scheme in ("http", "https") else None


def _is_spotify_host(netloc: str) -> bool:
    host = netloc.partition(":")[0].lower()
    return host == _SPOTIFY_HOST or host.endswith(f".{_SPOTIFY_HOST}")


def is_one_viewer_link(link: str) -> bool:
    """Whether a YouTube link names a mix, Liked videos or Watch Later (#78)."""
    split = _pasted_url(link)
    if split is None or not ytdlp.is_video_host(split.netloc):
        return False
    return any(_one_viewer(listed) for listed in parse_qs(split.query).get("list", []))


def _one_viewer(playlist_id: str) -> bool:
    if playlist_id in _ONE_VIEWER_LISTS:
        return True
    return playlist_id.startswith(_MIX_PREFIX) and not playlist_id.startswith(_CURATED_PREFIX)


def video_id_of_key(key: str) -> str | None:
    """The video an add's ``youtube:<id>`` key names, or ``None`` if it is not one."""
    if not key.startswith(KEY_PREFIX):
        return None
    video_id = key.removeprefix(KEY_PREFIX)
    return video_id if ytdlp.VIDEO_ID_PATTERN.fullmatch(video_id) else None


def _split(candidate: str) -> SplitResult:
    has_scheme = "://" in candidate
    return urlsplit(candidate if has_scheme else f"https://{candidate}")


def read_argv(video_id: str, *, js_runtime: str | None = None) -> list[str]:
    """One video's metadata, and nothing else: no download, no cookies, no config.

    ``js_runtime`` is the deno :func:`deadwax.acquire.ytdlp.find_js_runtime`
    found, handed over as ``download_argv`` hands it: without one yt-dlp reads
    through the deprecated fallback client YouTube refuses first (#274).
    """
    argv = [
        ytdlp.EXECUTABLE,
        # A user config could add --extract-audio, or a cookie jar.
        "--ignore-config",
        "--no-cookies",
        "--no-playlist",
        # A full dump still picks a format, and where the player cannot be
        # solved that fails the read; the metadata is all that is wanted.
        "--ignore-no-formats-error",
        "--dump-json",
    ]
    if js_runtime is not None:
        argv += ["--js-runtimes", f"{ytdlp.JS_RUNTIME}:{js_runtime}"]
    argv.append(ytdlp.VIDEO_URL.format(video_id=video_id))
    return argv


class Reader:
    """Reads videos and playlists for every phone request, one at a time, remembering each.

    One lock and one cooldown for both: a bot challenge met reading a video
    keeps a playlist from being read for that minute too, and the other way
    round, since both are the same home address asking.
    """

    def __init__(
        self,
        runner: Runner,
        *,
        clock: Callable[[], float],
        paused: Callable[[], Pause | None] = lambda: None,
        js_runtime: str | None = None,
    ) -> None:
        self._runner = runner
        #: The deno a video read hands yt-dlp, or ``None`` for none (#274).
        self._js_runtime = js_runtime
        self._clock = clock
        #: Why ``acquire --watch`` is paused, or ``None``: asked before every read.
        self._paused = paused
        self._lock = threading.Lock()
        self._read: dict[str, tuple[float, Video]] = {}
        self._listed: dict[str, tuple[float, Playlist]] = {}
        self._cooldown = Cooldown(clock)

    def playlist(self, playlist_id: str) -> Playlist:
        """The playlist, from a read in the last few minutes, or from one flat read now.

        The read is :func:`deadwax.snapshot.youtube.read`, the one
        ``snapshot --from-youtube`` makes, so what an import writes is what
        that would have written.
        """
        with self._lock:
            kept = self._listed.get(playlist_id)
            if kept is not None and self._clock() - kept[0] < CACHE_SECONDS:
                return kept[1]
            self._refuse_if_paused("playlist", "Nothing was imported.")
            if self._cooldown.cooling:
                logger.info("playlist read refused: YouTube refused under a minute ago")
                raise Refused(PLAYLIST_COOLING, HTTPStatus.SERVICE_UNAVAILABLE)
            found = self._list(playlist_id)
            self._listed[playlist_id] = (self._clock(), found)
            self._forget_stale()
            return found

    def _refuse_if_paused(self, what: str, nothing: str) -> None:
        held = self._paused()
        if held is None:
            return
        logger.info("%s read refused: downloads are paused: %s", what, held.reason)
        reason = held.reason.rstrip()
        if not reason.endswith("."):
            reason += "."
        raise Refused(PAUSED.format(reason=reason, nothing=nothing), HTTPStatus.SERVICE_UNAVAILABLE)

    def _list(self, playlist_id: str) -> Playlist:
        try:
            found = snapshot_youtube.read(self._runner, playlist_id)
        except ToolUnavailableError as exc:
            raise Refused(
                f"YouTube cannot be read here: {exc} Nothing was imported.",
                HTTPStatus.SERVICE_UNAVAILABLE,
            ) from exc
        except snapshot_youtube.Blocked as exc:
            self._cooldown.start()
            logger.warning("%s", exc)
            raise Refused(
                "YouTube is refusing right now, try later. Nothing was imported.",
                HTTPStatus.SERVICE_UNAVAILABLE,
            ) from exc
        except snapshot_youtube.PlaylistError as exc:
            raise Refused(ytdlp.redact(str(exc)), HTTPStatus.BAD_GATEWAY) from exc
        logger.info("read playlist %s from YouTube: %d entries", playlist_id, len(found.entries))
        return found

    def video(self, video_id: str) -> Video:
        """The video, from a read in the last few minutes, or from asking YouTube now."""
        with self._lock:
            kept = self._read.get(video_id)
            if kept is not None and self._clock() - kept[0] < CACHE_SECONDS:
                return kept[1]
            self._refuse_if_paused("video", "Nothing was added.")
            if self._cooldown.cooling:
                logger.info("video read refused: YouTube refused under a minute ago")
                raise Refused(COOLING, HTTPStatus.SERVICE_UNAVAILABLE)
            found = self._ask(video_id)
            self._read[video_id] = (self._clock(), found)
            self._forget_stale()
            return found

    def _ask(self, video_id: str) -> Video:
        try:
            result = self._runner.run(
                read_argv(video_id, js_runtime=self._js_runtime), timeout=READ_TIMEOUT_SECONDS
            )
        except ToolUnavailableError as exc:
            # Not an OSError, so nothing above this would turn it into an
            # answer: the phone would see the connection drop.
            raise Refused(
                f"YouTube cannot be read here: {exc} Nothing was added.",
                HTTPStatus.SERVICE_UNAVAILABLE,
            ) from exc
        logger.info(
            "read video %s from YouTube with %s: exit %d",
            video_id,
            f"{ytdlp.JS_RUNTIME} at {self._js_runtime}"
            if self._js_runtime is not None
            else f"no {ytdlp.JS_RUNTIME}",
            result.returncode,
        )
        # Only the tool's own words are read for a verdict: the JSON is somebody
        # else's title, and a video called "Sign In To Confirm" is not a block.
        spoken = Result(result.argv, result.returncode, "", ytdlp.diagnostic_output(result))
        verdict = ytdlp.classify(spoken)
        if verdict.blocked:
            self._cooldown.start()
            raise Refused(
                "YouTube is refusing right now, try later. Nothing was added.",
                HTTPStatus.SERVICE_UNAVAILABLE,
            )
        if verdict.failure is ytdlp.Failure.AGE_RESTRICTED:
            raise Refused(_unavailable(video_id, "age-restricted"), HTTPStatus.UNPROCESSABLE_ENTITY)
        if verdict.failure is ytdlp.Failure.UNAVAILABLE:
            raise Refused(
                _unavailable(video_id, "private or removed"), HTTPStatus.UNPROCESSABLE_ENTITY
            )
        payload = _payload(result.stdout)
        if not result.ok or payload is None:
            raise Refused(
                f"YouTube could not be read for video {video_id}; nothing was added. "
                f"yt-dlp said: {ytdlp.redact(result.last_line) or 'nothing at all'}",
                HTTPStatus.BAD_GATEWAY,
            )
        return _video(video_id, payload)

    def _forget_stale(self) -> None:
        now = self._clock()
        for stale in [key for key, (at, _) in self._read.items() if now - at >= CACHE_SECONDS]:
            del self._read[stale]
        for stale in [key for key, (at, _) in self._listed.items() if now - at >= CACHE_SECONDS]:
            del self._listed[stale]


def _payload(stdout: str) -> JsonObject | None:
    """The one JSON object ``--dump-json`` prints for a video."""
    for line in stdout.splitlines():
        stripped = line.strip()
        if stripped.startswith("{"):
            try:
                return as_object(json.loads(stripped))
            except json.JSONDecodeError:
                return None
    return None


def _video(video_id: str, payload: JsonObject) -> Video:
    """The video as a song, or the refusal for one that is not a recording yet."""
    live = read_bool(payload, "is_live") or read_str(payload, "live_status") in _NOT_YET_RECORDED
    if live:
        raise Refused(
            f"Video {video_id} is a live stream, so there is no recording of it to add yet. "
            "Nothing was added.",
            HTTPStatus.UNPROCESSABLE_ENTITY,
        )
    seconds = ytdlp.read_duration(payload)
    if seconds is None or seconds <= 0:
        raise Refused(
            f"YouTube gives no length for video {video_id}, and a song is checked by its "
            "length, so it could never be downloaded. Nothing was added.",
            HTTPStatus.UNPROCESSABLE_ENTITY,
        )
    uploader = read_str(payload, "uploader") or read_str(payload, "channel")
    naming = split_title(read_str(payload, "title"), uploader)
    if not naming.title and not naming.artists:
        raise Refused(
            f"YouTube gives neither a title nor a channel for video {video_id}, so there is "
            "nothing to name it by. Nothing was added.",
            HTTPStatus.UNPROCESSABLE_ENTITY,
        )
    return Video(video_id, naming.title or None, naming.artists, seconds * MILLISECONDS_PER_SECOND)


def _unavailable(video_id: str, why: str) -> str:
    return f"YouTube will not show video {video_id}: it is {why}. Nothing was added."
