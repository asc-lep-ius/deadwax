"""Identifying a recording by what it sounds like.

A key derived from metadata (:mod:`deadwax.library.identity`) is only as good as
the metadata. "potsu - bossa uh" from a YouTube title and "Bossa Uh" from a
Spotify row are the same recording and yield different keys, so a library fed
from both sources will eventually hold the same track twice under two names.

A fingerprint does not care what anyone called it. Chromaprint reads the audio
and produces the same fingerprint for the same recording however it was
labelled, which is what makes it the right tool for the one question metadata
cannot answer: *do I already have this?*

What it will and will not do, from AcoustID's own description -- it is
"optimized specifically for matching near-identical audio streams", not a
general purpose fingerprinter:

* two uploads of the same remix **match**, which is what dedupe needs
* a remix and the track it remixes **do not match**, which is correct; they are
  different recordings and both belong in the library
* audio nobody has ever fingerprinted yields no AcoustID, but the fingerprint is
  still deterministic, so it still answers the dedupe question

``fpcalc`` is invoked as an external process, like ffmpeg, yt-dlp and spotDL --
an archive tool is only as durable as the things it needs to still install, and
a binary on PATH is easier to still have in 2035 than a compiled extension.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from deadwax.acquire.processes import ToolUnavailableError
from deadwax.snapshot.jsonread import as_object, read_str

if TYPE_CHECKING:
    from pathlib import Path

    from deadwax.acquire.processes import Runner
    from deadwax.snapshot.jsonread import JsonObject

EXECUTABLE = "fpcalc"

#: Chromaprint reads this much audio and stops. The default is 120s; two minutes
#: of a track is more than enough to tell it from another, and reading a whole
#: 10-minute mix would cost time for no additional certainty.
SAMPLE_SECONDS = 120

#: Generous: fpcalc decodes audio, and the library lives on a FUSE-mounted NTFS
#: disk where a large file is not quick to read.
TIMEOUT_SECONDS = 120.0


@dataclass(frozen=True)
class Fingerprint:
    """What ``fpcalc`` says about one file."""

    #: The compressed Chromaprint, as fpcalc prints it.
    value: str
    #: Duration in seconds, as fpcalc measured it rather than as a tag claims.
    duration: int


class FingerprintError(Exception):
    """A file could not be fingerprinted."""


def argv(path: Path, *, sample_seconds: int = SAMPLE_SECONDS) -> list[str]:
    """The fpcalc invocation for one file."""
    return [EXECUTABLE, "-length", str(sample_seconds), "-json", str(path)]


def of(path: Path, runner: Runner, *, sample_seconds: int = SAMPLE_SECONDS) -> Fingerprint:
    """Fingerprint one file.

    A missing ``fpcalc`` raises :class:`ToolUnavailableError` from the runner and
    is deliberately not caught here: every later file would fail identically, so
    that belongs to the caller as a run-level decision rather than being recorded
    against whichever track happened to be first.
    """
    result = runner.run(argv(path, sample_seconds=sample_seconds), timeout=TIMEOUT_SECONDS)
    if not result.ok:
        raise FingerprintError(f"could not fingerprint {path}: {result.last_line or 'no output'}")
    return parse(result.stdout, path)


def parse(stdout: str, path: Path) -> Fingerprint:
    """Read fpcalc's JSON. Anything unreadable is a failure, not an empty result."""

    try:
        payload: Any = json.loads(stdout)
    except json.JSONDecodeError as exc:
        raise FingerprintError(f"fpcalc said something that is not JSON for {path}: {exc}") from exc
    if not isinstance(payload, dict):
        raise FingerprintError(
            f"fpcalc returned {type(payload).__name__} for {path}, not an object"
        )
    document = as_object(payload)
    value = read_str(document, "fingerprint")
    duration = _seconds(document)
    if not value:
        raise FingerprintError(f"fpcalc returned no fingerprint for {path}")
    if duration is None:
        raise FingerprintError(f"fpcalc returned no duration for {path}")
    return Fingerprint(value=value, duration=duration)


def _seconds(document: JsonObject) -> int | None:
    """fpcalc prints the duration as a float, and ``read_int`` is for integers.

    Truncated rather than rounded: this is "how much audio there is", and a
    fingerprint built from 210.9 seconds has not seen 211 of them.
    """
    value: Any = document.get("duration")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return int(value)


def available(runner: Runner) -> bool:
    """Whether ``fpcalc`` can be run at all, for a check that fails early."""
    try:
        runner.run([EXECUTABLE, "-version"], timeout=10.0)
    except ToolUnavailableError:
        return False
    return True
