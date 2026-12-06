"""Running somebody else's program, and nothing more.

spotDL and yt-dlp are invoked as processes rather than imported, which is a
durability decision: an archive tool is only as installable as its dependency
list, and these two move fast, pin aggressively and are the most likely things
in the stack to be unavailable in a decade. A process boundary means a broken
one is a failed run, not a failed import.

It is also the seam the whole module is tested through. Nothing below opens a
socket; :class:`Subprocess` is the only thing that reaches the outside world,
and every test replaces it with recorded output.
"""

from __future__ import annotations

import logging
import subprocess
from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from collections.abc import Sequence

#: A search is a page fetch; a download is a whole track over a throttled
#: connection. Neither may hang a run forever, so both are bounded.
SEARCH_TIMEOUT_SECONDS = 120.0
DOWNLOAD_TIMEOUT_SECONDS = 900.0

logger = logging.getLogger(__name__)


class ToolUnavailableError(Exception):
    """A program this module drives is not installed, or would not start.

    Every later track would fail identically, so this stops a run rather than
    being recorded against the track that happened to be first.
    """


@dataclass(frozen=True)
class Result:
    """What one invocation said and how it ended."""

    argv: tuple[str, ...]
    returncode: int
    stdout: str
    stderr: str

    @property
    def ok(self) -> bool:
        return self.returncode == 0

    @property
    def output(self) -> str:
        """Both streams together.

        Which one a message lands on is not a stable property of either tool —
        yt-dlp reports the same block as a warning or an error depending on
        version — and classifying a failure by stream would make the answer
        depend on the version installed.
        """
        return f"{self.stdout}\n{self.stderr}"

    @property
    def last_line(self) -> str:
        """The most specific thing a tool said, which is almost always its last word."""
        lines = [line.strip() for line in self.output.splitlines() if line.strip()]
        return lines[-1] if lines else ""


class Runner(Protocol):
    """What :mod:`deadwax.acquire` needs from the outside world."""

    def run(self, argv: Sequence[str], *, timeout: float) -> Result: ...


class Subprocess:
    """The real thing: argv straight to :mod:`subprocess`, never through a shell."""

    def run(self, argv: Sequence[str], *, timeout: float) -> Result:
        """Run to completion, capturing both streams. A non-zero exit is data, not an error."""
        command = tuple(argv)
        logger.debug("running %s", " ".join(command))
        try:
            # An argv list, never a string and never shell=True: a track title is
            # arbitrary text from a third party and has no business being parsed
            # by a shell on its way to a downloader.
            completed = subprocess.run(
                command,
                capture_output=True,
                text=True,
                errors="replace",
                # A tool that decides to prompt must fail rather than wait for a
                # keypress nobody is at the terminal to give it.
                stdin=subprocess.DEVNULL,
                timeout=timeout,
                check=False,
            )
        except FileNotFoundError as exc:
            raise ToolUnavailableError(_install_advice(command[0])) from exc
        except OSError as exc:
            raise ToolUnavailableError(f"could not run {command[0]}: {exc}") from exc
        except subprocess.TimeoutExpired:
            return Result(command, _TIMED_OUT, "", f"timed out after {timeout:.0f}s")
        return Result(command, completed.returncode, completed.stdout, completed.stderr)


#: Not a code either tool returns; a timeout has no exit status of its own.
_TIMED_OUT = -1


def _install_advice(executable: str) -> str:
    return (
        f"{executable} is not on PATH. deadwax drives it as an external program rather "
        f"than importing it, so install it however this machine installs tools "
        f"(uv tool install {executable}, pipx, or a package manager) and re-run."
    )
