"""What the sync last pushed, kept between runs.

The diff is taken against this rather than against the manifest — see
:mod:`deadwax.sync.merge` for why — so losing it costs the ability to tell an
edit from a track that was never downloaded. It lives under ``cache/``, on
NVMe and gitignored: it is this checkout's memory of one server, not a fact
about the playlist, and it must never be committed beside the manifests.

The playlist ID is kept as a convenience and nothing more. The playlist is
always found by the marker in its comment, because Navidrome 0.64.0 re-encoded
every ID it had ever handed out.

It also holds a removal too large to take on one reading: the identities a
round would have taken out, waiting for the next round to see the same; and
the playlist's name as the sync last saw it, which is what tells a playlist
renamed in the app from a manifest renamed on disk.

A manifest archived because its playlist was deleted keeps its state, in
``archive/`` below the state directory under the hash of the manifest's bytes,
and gets it back once that manifest is moved back unchanged.
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from deadwax.snapshot.jsonread import as_object, read_int, read_str, read_strs

#: Version 2 added ``held``, ``withheld`` and ``name``. A version 1 file still
#: reads, and a build that knows only version 1 refuses a version 2 one rather
#: than drop what it cannot see: apply a held removal on its first reading, or
#: push a withheld song back over the owner's removal of it. A version 2 file
#: without ``name`` reads as a name never recorded.
STATE_VERSION = 2
READABLE_VERSIONS = (1, STATE_VERSION)

#: Below the state directory and below the manifest directory alike: where an
#: archived manifest, and the state that goes with it, are kept.
ARCHIVE_DIR = "archive"


class StateError(Exception):
    """The state file exists and cannot be read as one."""


@dataclass(frozen=True)
class State:
    #: The identities pushed last time, in playlist order.
    pushed: tuple[str, ...]
    playlist_id: str | None = None
    #: A removal of more than half the playlist, sorted, seen once and not yet
    #: applied. ``None`` when nothing is waiting.
    held: tuple[str, ...] | None = None
    #: Copies kept in the manifest but left out of the push, because the
    #: playlist dropped them while their file was missing from the library.
    withheld: tuple[str, ...] = ()
    #: The playlist's name when the sync last read it. ``None`` if never recorded.
    name: str | None = None


def path_for(state_dir: Path, slug: str) -> Path:
    return state_dir / f"{slug}.json"


def archive(state_dir: Path, slug: str, archived: bytes) -> None:
    """Keep an archived manifest's state, under the hash of the manifest's bytes.

    An archive is undone by moving the manifest back, and a playlist found gone
    may turn out not to be; either way the next round trip needs the base this
    state holds, without which an edit cannot be told from a pending row.
    """
    live = path_for(state_dir, slug)
    if not live.exists():
        return
    kept = _kept(state_dir, archived)
    kept.parent.mkdir(parents=True, exist_ok=True)
    os.replace(live, kept)


def unarchive(state_dir: Path, slug: str, manifest: bytes) -> None:
    """Bring back the state kept for these manifest bytes, if ``slug`` has none.

    Only the manifest that was archived, moved back as it was, hashes to its
    kept state: a new manifest that merely has an archived one's name gets
    none, and one archived as ``<slug>-2`` gets its own back under any name.
    """
    live = path_for(state_dir, slug)
    kept = _kept(state_dir, manifest)
    if live.exists() or not kept.exists():
        return
    os.replace(kept, live)


def _kept(state_dir: Path, manifest: bytes) -> Path:
    return path_for(state_dir / ARCHIVE_DIR, hashlib.sha256(manifest).hexdigest())


def load(path: Path) -> State | None:
    """The state from the last push, or ``None`` if this checkout never pushed."""
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise StateError(f"could not read {path}: {exc}") from exc
    try:
        document: Any = json.loads(text)
    except json.JSONDecodeError as exc:
        raise StateError(f"{path} is not valid JSON: {exc}") from exc
    payload = as_object(document)
    version = read_int(payload, "version")
    if version not in READABLE_VERSIONS or not isinstance(payload.get("pushed"), list):
        # Guessing at a base is how a pending row becomes a deletion, so an
        # unreadable one stops the run instead of being treated as empty.
        raise StateError(f"{path} is not a sync state file this version of deadwax reads")
    return State(
        pushed=read_strs(payload, "pushed"),
        playlist_id=read_str(payload, "playlist_id"),
        held=read_strs(payload, "held") if isinstance(payload.get("held"), list) else None,
        withheld=read_strs(payload, "withheld"),
        name=read_str(payload, "name"),
    )


def save(path: Path, state: State) -> None:
    """Write the state atomically, so a run that dies leaves the previous one."""
    document = {
        "version": STATE_VERSION,
        "playlist_id": state.playlist_id,
        "pushed": list(state.pushed),
        "held": None if state.held is None else list(state.held),
        "withheld": list(state.withheld),
        "name": state.name,
    }
    write_json(path, document)


def write_json(path: Path, document: object) -> None:
    """Write ``document`` by temporary file and rename: a reader sees the old or the new."""
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    temporary = Path(name)
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            stream.write(json.dumps(document, indent=2) + "\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise
