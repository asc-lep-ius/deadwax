"""Which way a manifest row is fetched, decided by what the row carries.

Three routes, and the row picks one:

- **spotDL**, for a row with a usable Spotify id. spotDL is driven with a
  ``youtube|spotify`` pair and takes every tag it writes from the Spotify half,
  and gets artist, album, track number and release date right.
- **yt-dlp, directly**, for a row naming the video it came from. There is no
  Spotify record to tag from, so deadwax writes the tags itself.
- **A search, then yt-dlp**, for a row naming neither (#30). A song added by
  name is known only from MusicBrainz -- an MBID, perhaps an ISRC, a title,
  artists and a duration -- and is found the way a Spotify row's video always
  was: by searching on what the row says it is and checking the length. It is
  then fetched and tagged exactly as a YouTube-sourced row is.

Spotify wins where a row carries both ids, because the direct path has only what
somebody typed into a video title; it is the fallback rather than the choice.
Nothing about the Spotify route depends on the other two existing.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING

from deadwax.acquire import ytdlp
from deadwax.library import tagging
from deadwax.snapshot.manifest import SOURCE_SPOTIFY, SOURCE_YOUTUBE

if TYPE_CHECKING:
    from collections.abc import Sequence

    from deadwax.snapshot.manifest import Track

#: Spotify's base62 id, checked rather than trusted. A manifest is meant to be
#: hand-editable, so what is on disk is external input however it got there,
#: and this one is pasted into a URL that becomes an argv. Bounded rather than
#: pinned to today's 22 characters: the point is to exclude what is not an id,
#: not to break the day Spotify lengthens one.
SPOTIFY_ID_PATTERN = re.compile(r"[A-Za-z0-9]{16,48}")


@dataclass(frozen=True)
class Ready:
    """A track with everything an attempt needs, and which route it takes.

    At most one of the two ids is set. Neither is the third route: the row
    names no source, and a search on its own metadata has to find one.
    """

    key: str
    duration_ms: int | None
    #: Set when there is a Spotify record to tag a download from.
    spotify_id: str | None = None
    #: Set instead when the manifest names the video this recording came from.
    video_id: str | None = None

    @property
    def by_metadata(self) -> bool:
        """Whether the row names no source and is found by what it says it is."""
        return self.spotify_id is None and self.video_id is None


def ready(track: Track, key: str, *, pinned: bool = False) -> Ready | str:
    """The track narrowed down to an attempt, or why it cannot be one.

    ``pinned`` is whether somebody has already chosen this recording's video
    by hand. A row naming no source then needs no search, so nothing it lacks
    for one is a reason to refuse it.
    """
    if track.spotify_id is not None and SPOTIFY_ID_PATTERN.fullmatch(track.spotify_id):
        return Ready(key, track.duration_ms, spotify_id=track.spotify_id)
    video_id = None if track.youtube_id is None else ytdlp.parse_video_id(track.youtube_id)
    if video_id is not None:
        return Ready(key, track.duration_ms, video_id=video_id)
    missing = () if pinned else missing_for_search(track)
    if missing:
        return too_little_to_search(missing)
    return Ready(key, track.duration_ms)


def missing_for_search(track: Track) -> tuple[str, ...]:
    """The manifest fields a search on this row's own metadata would lack.

    All three, because each is load-bearing: the query is the first artist and
    the title, and the duration is the only check there is against what comes
    back. A row short of any of them is reported rather than searched, because
    a search on less than that is a guess.
    """
    missing: list[str] = []
    if not (track.title or "").strip():
        missing.append("title")
    if not (track.artists and track.artists[0].strip()):
        missing.append("artists")
    if track.duration_ms is None or track.duration_ms <= 0:
        missing.append("duration_ms")
    return tuple(missing)


def too_little_to_search(missing: Sequence[str]) -> str:
    """Why a row naming no source was not searched for, naming what it lacks."""
    lacking = " and no ".join(missing)
    return (
        "the manifest has neither a usable Spotify id nor a YouTube video id for this track, "
        f"so it can only be found by searching on its own metadata, and it has no {lacking} "
        "to search on. A search on less would be a guess. Fill in the missing field(s), or "
        "put a YouTube id in the youtube_id column of its unmatched.csv row and the next run "
        "fetches it without searching"
    )


def source_of(chosen: Ready, *, searched: bool) -> str:
    """What produced the file, recorded on it rather than implied by its folder.

    A video a search chose for a row naming no source is the run's own guess,
    however good, and is recorded as one, so the files resting on a guess stay
    findable apart from those whose video a playlist named or a person picked.
    A Spotify row is searched too, but spotDL tags it from the Spotify record.
    """
    if chosen.spotify_id is not None:
        return SOURCE_SPOTIFY
    if searched:
        return tagging.SOURCE_FROM_SEARCH
    return SOURCE_YOUTUBE
