"""Driving spotDL, and reading what went wrong when it did.

spotDL is handed one video and one Spotify track and asked to put the first on
disk with the second's metadata on it. It is not asked to search: by the time
this module runs, :mod:`deadwax.acquire.matching` has already decided which
video the recording is, and spotDL's own matcher would be second-guessing a
decision made with better information.

**The invocation must never re-encode.** ``--bitrate disable`` is the whole of
that guarantee: it makes spotDL copy the audio stream rather than hand it to an
encoder. YouTube's ceiling is ~160 kbps Opus, and the difference between
archiving that and archiving an MP3 made from it is permanent. The format is
the container the source stream is already in, so the step is a remux; a source
this container cannot hold fails the download, which is the correct outcome
under an invariant that says quality is never silently spent.

Classification is the other half, and it lives in :mod:`deadwax.acquire.ytdlp`
rather than here: the phrases that mean "YouTube has decided I am a robot" are
YouTube's words, and every tool that talks to YouTube relays them. Telling that
apart from "this song is not on YouTube Music" is what keeps a run from either
hammering a service that has asked it to stop or quietly writing off a
library's worth of tracks as missing.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from deadwax.acquire.processes import DOWNLOAD_TIMEOUT_SECONDS
from deadwax.acquire.ytdlp import WATCH_URL, Verdict, classify

if TYPE_CHECKING:
    from deadwax.acquire.processes import Runner

EXECUTABLE = "spotdl"

SPOTIFY_TRACK_URL = "https://open.spotify.com/track/{spotify_id}"

#: spotDL's own name for the YouTube Music provider.
AUDIO_PROVIDER = "youtube-music"

#: The container, not a conversion target. itag 251 — the best stream YouTube
#: Music serves — is Opus already, so this is the format that lets the bytes
#: through untouched.
AUDIO_FORMAT = "opus"

#: The flag that keeps an encoder out of the path. Nothing about this module is
#: correct without it; see the module docstring.
BITRATE_DISABLED = "disable"

#: One at a time. Not exposed as an option, because every value above one is a
#: way of getting this connection's IP flagged faster.
THREADS = "1"

#: Verbose on purpose. spotDL catches yt-dlp's exception and re-reports it as a
#: bare ``AudioProviderError: YT-DLP download error - <url>``, which says that a
#: download failed and nothing whatever about why. The reason yt-dlp gave — an
#: age gate, a takedown, a challenge — is what
#: :func:`deadwax.acquire.ytdlp.classify` exists to read, and at any quieter
#: level it never reaches this process: measured against one age-restricted
#: video, ``WARNING`` produced 163 bytes and ``INFO`` 406, neither mentioning
#: the age gate that caused the failure, while ``DEBUG`` carried yt-dlp's own
#: sentence through. The output is captured rather than logged, so the cost is
#: forty kilobytes held for the length of one call.
#:
#: It arrives hard-wrapped at eighty columns, which is why
#: :func:`deadwax.acquire.ytdlp.scannable` flattens whitespace before matching.
#: Without that, this flag makes things worse rather than better: an age gate
#: reads as a bot challenge and stops the run.
LOG_LEVEL = "DEBUG"

#: Bare, so spotDL's providers are an empty list (``nargs="*"`` in 4.5.2): left
#: on, it scrapes Genius, AZLyrics and Musixmatch from the home address and
#: embeds a lyric that, being another tool's, shuts LRCLIB out of that song for
#: good (#192). After the query, and before another flag, so it swallows neither.
NO_LYRICS = "--lyrics"

logger = logging.getLogger(__name__)


def download_argv(
    *,
    video_id: str,
    spotify_id: str,
    output_template: str,
    cookie_file: str | None = None,
) -> list[str]:
    """The spotDL invocation for one already-chosen video.

    The ``youtube|spotify`` pair is spotDL's syntax for "download this video,
    tag it as this track" — the same path its own documentation gives for
    correcting a bad match by hand, which is exactly what deadwax is doing here
    for every track rather than only the wrong ones.
    """
    argv = [
        EXECUTABLE,
        "download",
        f"{WATCH_URL.format(video_id=video_id)}|{SPOTIFY_TRACK_URL.format(spotify_id=spotify_id)}",
        NO_LYRICS,
        "--audio",
        AUDIO_PROVIDER,
        "--format",
        AUDIO_FORMAT,
        "--bitrate",
        BITRATE_DISABLED,
        "--output",
        output_template,
        "--threads",
        THREADS,
        "--log-level",
        LOG_LEVEL,
    ]
    if cookie_file is not None:
        argv += ["--cookie-file", cookie_file]
    return argv


class Downloader:
    """Fetches one chosen video into the library, without re-encoding it."""

    def __init__(
        self, runner: Runner, *, output_template: str, cookie_file: str | None = None
    ) -> None:
        self._runner = runner
        self._output_template = output_template
        self._cookie_file = cookie_file

    def download(self, *, video_id: str, spotify_id: str) -> Verdict:
        result = self._runner.run(
            download_argv(
                video_id=video_id,
                spotify_id=spotify_id,
                output_template=self._output_template,
                cookie_file=self._cookie_file,
            ),
            timeout=DOWNLOAD_TIMEOUT_SECONDS,
        )
        verdict = classify(result)
        logger.debug("%s: %s", video_id, verdict.describe())
        return verdict
