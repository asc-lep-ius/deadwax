"""PCM in, Opus out: the one encode a narrated part ever gets.

#66's steps 4 and 6. Each chunk's edges are trimmed to a threshold, keeping
:data:`EDGE_PAD` of what lies outside it -- a hard trim clips first words
(epub2tts#299) -- and faded in and out over :data:`FADE`. Chunks are joined in
float PCM at the engine's rate with silence between them, and streamed into
ffmpeg, which encodes Opus at
the book's recorded bitrate (64 kb/s), mono, once, and writes the part's tags
in the same pass. Streaming keeps a 45-minute part out of memory, and means the
file on disk while a part is being spoken is the dot-prefixed one the narrator
named -- never anything Navidrome would serve.

ffmpeg is an external process, never imported, as everywhere else in deadwax.
The :class:`Encoder` seam is what the tests fake, so CI needs neither ffmpeg
nor an engine.
"""

from __future__ import annotations

import logging
import subprocess
import sys
import tempfile
from array import array
from typing import IO, TYPE_CHECKING, Protocol, cast

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping
    from pathlib import Path

logger = logging.getLogger(__name__)

FFMPEG = "ffmpeg"
STDERR_CHARACTERS = 500
#: The Vorbis comment ffmpeg's Ogg muxer writes for a ``-metadata`` key it renames.
VORBIS_NAMES = {"album_artist": "albumartist", "track": "tracknumber"}

#: Amplitude below which a chunk's edge counts as silence: -50 dBFS.
EDGE_THRESHOLD = 10 ** (-50 / 20)
#: Seconds kept outside the threshold at each edge, so a soft first consonant survives.
EDGE_PAD = 0.05
#: Seconds of linear fade at each edge; well inside the pad, so speech is never faded.
FADE = 0.008
_FLOAT_BYTES = 4
#: Samples copied at a time from a buffer into a stream.
_REPLAY_SAMPLES = 1 << 16


class EncodeError(Exception):
    """ffmpeg could not start, or did not finish a part, naming why."""


class Stream(Protocol):
    """One part being encoded."""

    def write(self, samples: array[float]) -> None:
        """Append mono float32 samples at the rate the stream was opened with."""
        ...

    def close(self) -> None:
        """Finish the file, raising :class:`EncodeError` if it could not be finished."""
        ...

    def abort(self) -> None:
        """Stop without finishing. What was written stays where it is."""
        ...


class Encoder(Protocol):
    def open(
        self, target: Path, *, rate: int, bitrate_kbps: int, tags: Mapping[str, str]
    ) -> Stream: ...

    def retag(self, path: Path, tags: Mapping[str, str]) -> None:
        """Set ``tags`` on a finished part in place, its audio and its other tags untouched."""
        ...

    def tags(self, path: Path, names: Iterable[str]) -> dict[str, str] | None:
        """Each of ``names`` the finished part carries, first value only; ``None`` if unreadable."""
        ...


def silence(seconds: float, rate: int) -> array[float]:
    return array("f", bytes(_FLOAT_BYTES * round(seconds * rate)))


def trim(samples: array[float], rate: int) -> array[float]:
    """``samples`` without the quiet at either edge beyond :data:`EDGE_PAD`.

    Nothing comes back when no sample reaches :data:`EDGE_THRESHOLD`: a chunk
    that is all silence said nothing.
    """
    first = _first_loud(samples)
    if first < 0:
        return array("f")
    after_last = len(samples) - _first_loud(samples[::-1])
    pad = round(EDGE_PAD * rate)
    return samples[max(0, first - pad) : min(len(samples), after_last + pad)]


def _first_loud(samples: array[float]) -> int:
    return next((index for index, value in enumerate(samples) if abs(value) >= EDGE_THRESHOLD), -1)


def fade(samples: array[float], rate: int) -> array[float]:
    """A copy of ``samples`` rising from silence and falling back to it over :data:`FADE`."""
    faded = array("f", samples)
    length = min(round(FADE * rate), len(faded) // 2)
    for index in range(length):
        gain = index / length
        faded[index] *= gain
        faded[-1 - index] *= gain
    return faded


class Buffer:
    """Float PCM held in a temporary file until it is known to be kept.

    A section is spoken whole before its length is checked, and a 45-minute
    section is a quarter of a gigabyte of float samples: on disk, not in memory.
    """

    def __init__(self) -> None:
        # Held for the buffer's life, so no with-block: close() closes it.
        self._file: IO[bytes] = tempfile.TemporaryFile()  # noqa: SIM115
        self.samples = 0

    def write(self, samples: array[float]) -> None:
        self._file.write(samples.tobytes())
        self.samples += len(samples)

    def replay(self, stream: Stream) -> None:
        """Everything written, in order, into ``stream``."""
        self._file.seek(0)
        while block := self._file.read(_REPLAY_SAMPLES * _FLOAT_BYTES):
            stream.write(array("f", block))

    def close(self) -> None:
        self._file.close()


def opus_command(
    target: Path, *, rate: int, bitrate_kbps: int, tags: Mapping[str, str]
) -> list[str]:
    """The ffmpeg call that encodes float PCM from stdin into ``target`` as tagged Opus."""
    metadata = [
        argument for key, value in tags.items() for argument in ("-metadata", f"{key}={value}")
    ]
    return [
        FFMPEG,
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-f",
        "f32le",
        "-ar",
        str(rate),
        "-ac",
        "1",
        "-i",
        "pipe:0",
        "-c:a",
        "libopus",
        "-b:a",
        f"{bitrate_kbps}k",
        "-ac",
        "1",
        *metadata,
        "-f",
        "opus",
        str(target),
    ]


class FfmpegEncoder:
    """The real :class:`Encoder`."""

    def open(
        self, target: Path, *, rate: int, bitrate_kbps: int, tags: Mapping[str, str]
    ) -> Stream:
        return _FfmpegStream(opus_command(target, rate=rate, bitrate_kbps=bitrate_kbps, tags=tags))

    def retag(self, path: Path, tags: Mapping[str, str]) -> None:
        """Rewrite the Vorbis comment through mutagen, under the names ffmpeg gave the tags.

        Never an ffmpeg copy, which drops the cover and rewrites every byte (#12).
        """
        from mutagen.oggopus import OggOpus

        try:
            audio = OggOpus(path)
            for key, value in tags.items():
                audio[VORBIS_NAMES.get(key, key).lower()] = [value]
            audio.save()  # pyright: ignore[reportUnknownMemberType]
        except Exception as exc:  # mutagen raises a different type per failure
            raise EncodeError(f"could not retag {path.name}: {exc}") from exc

    def tags(self, path: Path, names: Iterable[str]) -> dict[str, str] | None:
        """Read the Vorbis comment back under the names :meth:`open` and :meth:`retag` take."""
        from mutagen.oggopus import OggOpus

        try:
            audio = OggOpus(path)
        except Exception:  # mutagen raises a different type per failure
            return None
        found: dict[str, str] = {}
        for name in names:
            values: object = audio.get(VORBIS_NAMES.get(name, name).lower())  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
            if isinstance(values, list) and values:
                found[name] = str(cast("list[object]", values)[0])
        return found


class _FfmpegStream:
    def __init__(self, command: list[str]) -> None:
        # Held for the stream's life, so no with-block: close() and abort() close it.
        self._errors = tempfile.TemporaryFile()  # noqa: SIM115
        try:
            self._process = subprocess.Popen(
                command, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=self._errors
            )
        except OSError as exc:
            self._errors.close()
            raise EncodeError(f"could not run {FFMPEG}: {exc}") from exc

    def write(self, samples: array[float]) -> None:
        if sys.byteorder != "little":
            samples = array("f", samples)
            samples.byteswap()
        stdin = self._process.stdin
        if stdin is None:
            raise EncodeError(f"{FFMPEG} has no input to write to")
        try:
            stdin.write(samples.tobytes())
        except BrokenPipeError as exc:
            raise EncodeError(f"{FFMPEG} stopped reading: {self._stderr()}") from exc

    def close(self) -> None:
        try:
            if self._process.stdin is not None:
                self._process.stdin.close()
        except BrokenPipeError as exc:
            # ffmpeg exited before reading everything; its exit code says why.
            logger.debug("%s closed its input early: %s", FFMPEG, exc)
        code = self._process.wait()
        message = self._stderr()
        self._errors.close()
        if code != 0:
            raise EncodeError(f"{FFMPEG} exited {code}: {message}")

    def abort(self) -> None:
        self._process.kill()
        self._process.wait()
        if self._process.stdin is not None:
            self._process.stdin.close()
        self._errors.close()

    def _stderr(self) -> str:
        self._errors.seek(0)
        return self._errors.read().decode(errors="replace").strip()[-STDERR_CHARACTERS:]
