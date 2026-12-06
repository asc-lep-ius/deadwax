"""Where deadwax keeps its data: one home, and every default path under it.

``DEADWAX_HOME`` names the directory holding the manifests, the caches, the
committed decisions (``banned.csv``, ``overrides.csv``, ``selection.txt``,
``genres.csv``) and
``secrets/.env``. Unset, it is the working directory, which is how a checkout
has always been run. It is read from the process environment and nowhere else:
the env file it locates cannot also say where it is.

The libraries the audio lives in are not under the home and have no default
here. ``DEADWAX_LIBRARY_ROOT`` says where the music is, ``DEADWAX_AUDIOBOOK_ROOT``
and ``DEADWAX_AUDIOBOOK_INBOX`` where the books are; a command that needs one
and is not told refuses, rather than guessing a path that is right on one box.

Every setting shares one precedence: a command-line flag, then ``secrets/.env``,
then the process environment, then the default. A relative path from either of
the last two is under the home; one typed as a flag is the shell's, relative to
the working directory like any other argument.

Standard library only, imported by every ``cli.py`` to build ``--help``.
"""

from __future__ import annotations

import logging
import os
import stat
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Mapping

HOME_VARIABLE = "DEADWAX_HOME"
LIBRARY_ROOT_VARIABLE = "DEADWAX_LIBRARY_ROOT"

#: The layout, relative to the home. CLAUDE.md § Layout describes each.
MANIFESTS = "manifests"
BOOK_MANIFESTS = "manifests/books"
ENV_FILE = "secrets/.env"
SELECTION = "selection.txt"
OVERRIDES = "overrides.csv"
BANNED = "banned.csv"
#: The owner's corrections to the genre tree, ``genre,parent`` (#235).
GENRE_CORRECTIONS = "genres.csv"
UNMATCHED = "unmatched.csv"
VERSIONS = "versions.csv"
MB_CACHE = "cache/mb.sqlite"
VERSIONS_CACHE = "cache/versions.sqlite"
FINGERPRINT_CACHE = "cache/fingerprints.sqlite"
LYRICS_CACHE = "cache/lyrics.sqlite"
#: One JSON line per genre tag ``library --refresh-genres`` rewrote: its old and
#: new values, appended before the save (#239). The record a mistaken rewrite
#: is undone from.
GENRE_REFRESHES = "cache/library/genre-refreshes.jsonl"
SYNC_STATE = "cache/sync"
#: What radio remembers between builds: each slot's playlist ID (#254).
RADIO_STATE = "cache/radio/state.json"
PAIRING = "cache/request/pairing.json"
TEXT_CACHE = "cache/books"
TTS_CACHE = "cache/tts"
SCAN_LEDGER = "cache/narrate/scans.json"
#: Exportify CSVs and zips: what --from-csv imports and where resolve --genres reads
#: Spotify's genres from (#222). The one folder a container mounts for them.
EXPORTS = "exports"

#: Anything wider than owner-only on a file holding credentials is worth saying
#: out loud, even though it is the operator's call to make.
PRIVATE_FILE_MODE = 0o600

logger = logging.getLogger(__name__)


class MissingSettingError(Exception):
    """A setting with no default is unset; the message says where to set it."""

    def __init__(self, variables: tuple[str, ...], env_file: Path, flag: str | None = None) -> None:
        self.variables = variables
        names = " and ".join(variables)
        verb, has = ("is", "has") if len(variables) == 1 else ("are", "have")
        passed = f", or pass {flag}" if flag else ""
        super().__init__(
            f"{names} {verb} not set and {has} no default. Set {names} in {env_file}{passed}, "
            "or run 'deadwax init' to set up a new home"
        )


def home(environ: Mapping[str, str] | None = None) -> Path:
    """``DEADWAX_HOME`` from the process environment, or the working directory."""
    values = os.environ if environ is None else environ
    raw = values.get(HOME_VARIABLE, "").strip()
    return Path(raw) if raw else Path()


def path(relative: str, environ: Mapping[str, str] | None = None) -> Path:
    """``relative`` under the home; an absolute one stays where it says."""
    return home(environ) / relative


def env_file(environ: Mapping[str, str] | None = None) -> Path:
    """``<home>/secrets/.env``."""
    return path(ENV_FILE, environ)


def read_env_file(file: Path) -> dict[str, str]:
    """Parse ``KEY=value`` lines. Absent file, empty result — the caller decides."""
    if not file.is_file():
        return {}
    _warn_if_readable_by_others(file)
    values: dict[str, str] = {}
    for line in file.read_text(encoding="utf-8").splitlines():
        stripped = line.strip().removeprefix("export ")
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, _, value = stripped.partition("=")
        values[key.strip()] = value.strip().strip("'\"")
    return values


def _warn_if_readable_by_others(file: Path) -> None:
    mode = stat.S_IMODE(file.stat().st_mode)
    if mode & ~PRIVATE_FILE_MODE:
        logger.warning("%s is mode %o; credentials belong at %o", file, mode, PRIVATE_FILE_MODE)


def settings(file: Path, environ: Mapping[str, str] | None = None) -> dict[str, str]:
    """The env file over the process environment.

    The file wins: an exported variable left over from another shell silently
    shadowing the documented home of a value is a bad afternoon.
    """
    ambient = os.environ if environ is None else environ
    return {**ambient, **read_env_file(file)}


def setting_path(
    variable: str, values: Mapping[str, str], environ: Mapping[str, str] | None = None
) -> Path | None:
    """The path ``variable`` names in ``values``, under the home if relative; None if empty.

    ``environ`` is the process environment the home is read from, never
    ``values``, which carries the env file's lines too.
    """
    raw = values.get(variable, "").strip()
    return path(raw, environ) if raw else None


def library_root(flag: Path | None, file: Path, environ: Mapping[str, str] | None = None) -> Path:
    """``--library``, else ``DEADWAX_LIBRARY_ROOT``. Raises :class:`MissingSettingError`."""
    if flag is not None:
        return flag
    found = setting_path(LIBRARY_ROOT_VARIABLE, settings(file, environ), environ)
    if found is None:
        raise MissingSettingError((LIBRARY_ROOT_VARIABLE,), file, "--library")
    return found
