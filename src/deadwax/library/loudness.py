"""How loud a file is, so a player can even it out (#47).

Two tracks in the same playlist can sit 22 dB apart: one mastered hot, one
mastered low and left with headroom it never used. Neither is damaged, and
neither is changed here. The correction is *measured* and stored as a
ReplayGain tag, and the player applies it -- Navidrome hands it to the phone as
the OpenSubsonic ``replayGain`` field, and Tempus applies it in its audio
pipeline. Removing the two tags restores the file exactly; no audio byte is ever
written, because *never re-encode* is not negotiable for a gain either.

The measurement is ffmpeg's EBU R128 meter, run as an external process like
fpcalc, spotDL and yt-dlp: ffmpeg is already required, so this costs the
dependency list nothing. The gain is the distance from the integrated loudness
to ReplayGain 2.0's -18 LUFS reference, and the peak is the sample peak as a
linear value, which is what a player's clipping prevention reads.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING

from deadwax.acquire.processes import ToolUnavailableError

if TYPE_CHECKING:
    from pathlib import Path

    from deadwax.acquire.processes import Runner

EXECUTABLE = "ffmpeg"

#: ReplayGain 2.0's reference level. A track measured at -28 LUFS gets +10 dB.
REFERENCE_LUFS = -18.0

#: The meter's absolute gate. Audio that never rises above it leaves the
#: integrated loudness at exactly this value, which means "nothing to measure"
#: rather than "very quiet": a gain computed from it would be +52 dB.
SILENCE_LUFS = -70.0

#: Decoding is fast, but the library lives on a disk that is not, and a long
#: mix is a lot of audio to read.
TIMEOUT_SECONDS = 600.0

#: The summary is printed to 0.1 dB, so every gain ends in 0 and the peak can be
#: up to 0.05 dB low. Inaudible, and well inside the -6 dB preamp's headroom.
#:
#: ``framelog=verbose`` keeps the meter's ten-lines-a-second progress out of
#: the output, which leaves only the summary this reads.
FILTER = "ebur128=peak=sample:framelog=verbose"

_NUMBER = r"(-?inf|-?\d+(?:\.\d+)?)"
_INTEGRATED = re.compile(rf"^\s*I:\s+{_NUMBER}\s+LUFS\s*$", re.MULTILINE)
_PEAK = re.compile(rf"^\s*Peak:\s+{_NUMBER}\s+dBFS\s*$", re.MULTILINE)
_SUMMARY = "Summary:"


class LoudnessError(Exception):
    """A file could not be measured."""


@dataclass(frozen=True)
class Loudness:
    """What the meter says about one file."""

    #: Integrated loudness over the whole track, in LUFS.
    integrated: float
    #: The highest sample, in dBFS. ``-inf`` for digital silence.
    peak: float

    @property
    def silent(self) -> bool:
        """Nothing passed the meter's gate, so there is no gain to give."""
        return not math.isfinite(self.integrated) or self.integrated <= SILENCE_LUFS

    @property
    def gain(self) -> str:
        """``REPLAYGAIN_TRACK_GAIN``'s value, in the form every reader expects."""
        return f"{REFERENCE_LUFS - self.integrated:+.2f} dB"

    @property
    def peak_ratio(self) -> str:
        """``REPLAYGAIN_TRACK_PEAK``'s value: linear, where 1.0 is full scale."""
        ratio = 10 ** (self.peak / 20) if math.isfinite(self.peak) else 0.0
        return f"{ratio:.6f}"


def argv(path: Path) -> list[str]:
    """The ffmpeg invocation that measures one file and writes nothing.

    ``file:`` so that a colon in a track's name is never read as a protocol,
    and only the first audio stream, so embedded cover art is not decoded.
    """
    return [
        EXECUTABLE,
        "-hide_banner",
        "-nostats",
        "-nostdin",
        "-i",
        f"file:{path}",
        "-map",
        "0:a:0",
        "-af",
        FILTER,
        "-f",
        "null",
        "-",
    ]


def measure(path: Path, runner: Runner) -> Loudness:
    """Measure one file.

    A missing ffmpeg raises :class:`ToolUnavailableError` from the runner and is
    not caught, for the reason :func:`deadwax.library.fingerprint.of` gives:
    every later file would fail identically.
    """
    result = runner.run(argv(path), timeout=TIMEOUT_SECONDS)
    if not result.ok:
        raise LoudnessError(f"ffmpeg could not measure it: {result.last_line or 'no output'}")
    return parse(result.stderr)


def parse(output: str) -> Loudness:
    """Read the meter's summary. Anything unreadable is a failure, not a zero."""
    _, found, summary = output.rpartition(_SUMMARY)
    if not found:
        raise LoudnessError("ffmpeg printed no loudness summary")
    integrated = _INTEGRATED.search(summary)
    peak = _PEAK.search(summary)
    if integrated is None:
        raise LoudnessError("ffmpeg's loudness summary has no integrated loudness")
    if peak is None:
        raise LoudnessError("ffmpeg's loudness summary has no sample peak")
    return Loudness(integrated=float(integrated.group(1)), peak=float(peak.group(1)))


def available(runner: Runner) -> bool:
    """Whether ffmpeg can be run at all, for a check that fails early."""
    try:
        runner.run([EXECUTABLE, "-version"], timeout=10.0)
    except ToolUnavailableError:
        return False
    return True
