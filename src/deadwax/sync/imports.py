"""Imported manifests waiting for ``sync --watch`` to create their playlists (#77, #139).

The watch leaves a manifest with no marked playlist alone: one snapshotted from
a shell is pushed when somebody runs ``deadwax sync --once``, and some are never
meant to be. A YouTube playlist imported from the phone is meant to be, and so
is a catalogue ``snapshot --commit`` imported, and nobody is at a shell for
either. So ``request`` and ``snapshot --commit`` leave a note here naming the
manifest and the source it was imported from, and the watch's next round
creates its server playlist through the same path ``sync --once`` takes, then
removes the note. The watch owns the Navidrome write; neither importer ever
talks to Navidrome.

A note is a file below the sync's state directory, in a directory of its own:
every ``<state dir>/<name>.json`` is a manifest's state. It holds the source the
manifest itself records, as :func:`source_of` spells it -- ``youtube:<id>``, or
``spotify:`` for an Exportify import, which records no playlist id -- and is
honoured only while the manifest of that name still records that source, so a
note outliving its manifest cannot push another one that took the name. A note
written before #139 holds a bare YouTube playlist id, and still reads as one.
Like the rest of the state directory it is this checkout's memory, gitignored
and never committed.
"""

from __future__ import annotations

import logging
import os
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterator

    from deadwax.snapshot.manifest import Manifest

DIRECTORY = "imports"

#: Between a note's source and the upstream id; a YouTube id never holds one.
SEPARATOR = ":"
#: What a note written before the source was recorded came from (#77).
LEGACY_SOURCE = "youtube"

logger = logging.getLogger(__name__)


def directory_in(state_dir: Path) -> Path:
    """Where the notes are kept for a sync state directory."""
    return state_dir / DIRECTORY


def source_of(document: Manifest) -> str:
    """The source ``document`` records, as a note holds it: ``<source>:<upstream id>``."""
    from deadwax.snapshot.manifest import SOURCE_YOUTUBE

    upstream = document.youtube_id if document.source == SOURCE_YOUTUBE else document.spotify_id
    return f"{document.source}{SEPARATOR}{upstream or ''}"


def ask(directory: Path, slug: str, source: str) -> None:
    """Note that ``slug`` was imported from ``source`` and wants a server playlist."""
    directory.mkdir(parents=True, exist_ok=True)
    handle, name = tempfile.mkstemp(dir=directory, prefix=f".{slug}.", suffix=".tmp")
    temporary = Path(name)
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            stream.write(f"{source}\n")
        os.replace(temporary, directory / slug)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise


def asked(directory: Path, slug: str) -> str | None:
    """The source ``slug`` was noted as imported from, as :func:`source_of` spells it."""
    try:
        noted = (directory / slug).read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return None
    if not noted:
        return None
    if SEPARATOR not in noted:
        return f"{LEGACY_SOURCE}{SEPARATOR}{noted}"
    return noted


def done(directory: Path, slug: str) -> None:
    (directory / slug).unlink(missing_ok=True)


def noted(directory: Path) -> Iterator[str]:
    """Every slug with a note waiting."""
    if not directory.is_dir():
        return
    for path in sorted(directory.iterdir()):
        if path.is_file() and not path.name.startswith("."):
            yield path.name
