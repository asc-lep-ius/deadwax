"""Walking manifests, rendering each one, and leaving the unchanged ones alone.

A render is cheap, local and repeatable, which is the whole argument of the
project made operational: deleting every ``.m3u8`` under the library costs one
command to rebuild. Two rules keep it that way.

*A playlist is written only when it changed.* Not an optimisation — Navidrome
re-imports a playlist whose mtime moved, so rewriting the same bytes every run
would ask the server to redo the one job this run just proved was already done.

*A playlist is replaced, never edited in place.* The file is renamed over the
target, so a server that scans mid-run reads either the previous playlist or
the new one, and never half of one.

One unreadable manifest is that manifest's problem: there is no shared upstream
here that could make the next one fail too, so the run carries on and reports it
at the end.
"""

from __future__ import annotations

import logging
import os
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from deadwax.library import identity, layout
from deadwax.render import playlist
from deadwax.snapshot import manifest
from deadwax.snapshot.manifest import ManifestError

if TYPE_CHECKING:
    from collections.abc import Collection, Mapping, Sequence

    from deadwax.render.playlist import Omission, Playlist

#: Navidrome reads the library as some other user, in a container. A playlist
#: written at the 0600 a strict umask would give it is a playlist the server
#: cannot import, and that failure looks exactly like an empty playlist.
PLAYLIST_MODE = 0o644

#: And the directory holding them, which needs the traverse bit the files do
#: not. A 0644 playlist inside a 0700 directory is just as unreachable, one
#: level up, and just as invisible.
PLAYLISTS_DIR_MODE = 0o755

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Outcome:
    """What became of one manifest."""

    path: Path
    #: The ``.m3u8`` it renders to, or ``None`` if the manifest never parsed.
    target: Path | None = None
    rendered: Playlist | None = None
    written: bool = False
    reason: str | None = None

    @property
    def entries(self) -> int:
        return 0 if self.rendered is None else len(self.rendered.entries)

    @property
    def omitted(self) -> tuple[Omission, ...]:
        return () if self.rendered is None else self.rendered.omitted


@dataclass(frozen=True)
class Summary:
    outcomes: tuple[Outcome, ...] = ()

    @property
    def failed(self) -> tuple[Outcome, ...]:
        return tuple(outcome for outcome in self.outcomes if outcome.reason is not None)

    @property
    def rendered(self) -> tuple[Outcome, ...]:
        return tuple(outcome for outcome in self.outcomes if outcome.reason is None)

    @property
    def omitted(self) -> tuple[tuple[Path, Omission], ...]:
        """Every track left out of a playlist, paired with the manifest it is still in.

        Only from the manifests that rendered. A manifest that failed is
        reported as a failure, and describing what its playlist left out would
        be describing a playlist that was never written.
        """
        return tuple(
            (outcome.path, omission) for outcome in self.rendered for omission in outcome.omitted
        )


def render(
    paths: Sequence[Path],
    *,
    library_root: Path,
    banned: Collection[str] = (),
    index: Mapping[str, Path] | None = None,
) -> Summary:
    """Render every manifest given against one reading of the library.

    The library is indexed once for the whole run rather than once per manifest:
    the tree is the same tree, and a three-thousand-track library is a walk
    worth doing a single time. A caller already holding that reading -- a
    download run, which keeps it current as each file lands -- passes it as
    ``index`` and spares the walk altogether.
    """
    if index is None:
        index = layout.index(library_root)
    logger.debug("%d recording(s) in %s", len(index), library_root)
    outcomes: list[Outcome] = []
    claimed: dict[Path, Path] = {}
    # dict.fromkeys, not set: naming one manifest twice is a repeated argument
    # rather than a collision, and it must not become one. Order is the order
    # given, because that is the order the run reports in.
    for path in dict.fromkeys(paths):
        target = layout.playlist_path(library_root, path.stem)
        first = claimed.get(target)
        if first is not None:
            # Only reachable when two manifests are named explicitly from
            # different directories: within one --manifest-dir the filenames
            # are already unique. Rendering both would leave one playlist on
            # disk and no sign that the other was ever asked for.
            #
            # One file under two spellings — an absolute path and a relative
            # one, or a symlink — is reported as a collision too. Deliberate:
            # deciding they are the same file means resolving both, and a
            # resolved path is exactly what this project refuses to treat as
            # an identity.
            outcomes.append(Outcome(path=path, target=target, reason=_already_claimed(first)))
            continue
        claimed[target] = path
        outcomes.append(render_manifest(path, index, library_root=library_root, banned=banned))
    return Summary(tuple(outcomes))


def naming(paths: Sequence[Path], key: str) -> list[Path]:
    """The manifests among ``paths`` with a row whose recording is ``key``.

    An unreadable manifest names nothing here; rendering it is what reports it.
    """
    found: list[Path] = []
    for path in paths:
        try:
            document = manifest.read(path)
        except ManifestError:
            continue
        if any(identity.key_for(track) == key for track in document.tracks):
            found.append(path)
    return found


def _already_claimed(first: Path) -> str:
    return (
        f"{first} renders to the same playlist, having the same filename. Overwriting it "
        "silently is how a playlist goes missing, so this one was not rendered. Rename one "
        "of the two manifests."
    )


def render_manifest(
    path: Path,
    index: Mapping[str, Path],
    *,
    library_root: Path,
    banned: Collection[str] = (),
) -> Outcome:
    """Render one manifest to its playlist. The manifest is never written to."""
    try:
        document = manifest.read(path)
    except ManifestError as exc:
        return Outcome(path=path, reason=str(exc))
    # The manifest's own filename is the stem: snapshot already resolved the
    # collisions between two playlists sharing a name, and resolving them a
    # second time by another rule would only be a way of disagreeing with it.
    target = layout.playlist_path(library_root, path.stem)
    built = playlist.build(
        document, index, playlist_dir=target.parent, source=path.name, banned=banned
    )
    try:
        written = save(target, playlist.to_text(built))
    except (OSError, ValueError) as exc:
        # ValueError, not just OSError: a lone surrogate in a hand-edited
        # playlist name survives json.loads and raises UnicodeEncodeError on
        # the way out, and one unwritable manifest must not take the manifests
        # after it down with it.
        return Outcome(path=path, target=target, rendered=built, reason=f"could not write: {exc}")
    return Outcome(path=path, target=target, rendered=built, written=written)


def save(path: Path, text: str) -> bool:
    """Write a playlist unless it already holds exactly this. Returns whether it wrote."""
    payload = text.encode("utf-8")
    if _current(path) == payload:
        return False
    _ensure_directory(path.parent)
    _replace(path, payload)
    return True


def _ensure_directory(path: Path) -> None:
    """The playlists directory, traversable by whoever scans the library.

    Only when this run creates it. A directory somebody has deliberately
    locked down is theirs; the mode is deadwax's business only for the one it
    made, which under a strict umask would otherwise land at 0700 and hide
    every playlist in it however readable the files themselves are.
    """
    if path.is_dir():
        return
    path.mkdir(parents=True, exist_ok=True)
    _relax_mode(path, PLAYLISTS_DIR_MODE)


def _current(path: Path) -> bytes | None:
    """What is on disk now, byte for byte, or ``None`` if there is nothing to read.

    Bytes rather than decoded text. Reading as text applies newline
    translation, so a playlist somebody rewrote with CRLF endings compares
    equal to exactly the string this run was about to write — and would be left
    on disk in a form deadwax did not produce and will not reproduce.
    """
    try:
        return path.read_bytes()
    except OSError:
        return None


def _replace(path: Path, payload: bytes) -> None:
    """Put the playlist in place atomically, readable by whoever scans the library.

    ``mkstemp`` rather than a fixed ``.tmp`` name, matching
    :func:`deadwax.snapshot.manifest.write`: a cron render overlapping a manual
    one would otherwise share the temporary file, and one truncating it between
    the other's write and rename publishes a playlist with some of its tracks —
    which is the failure that looks like success.
    """
    handle, name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    temporary = Path(name)
    try:
        with os.fdopen(handle, "wb") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        _relax_mode(temporary, PLAYLIST_MODE)
        os.replace(temporary, path)
    except BaseException:
        # Not just OSError: an interrupt between mkstemp and the rename would
        # otherwise leave a hidden temporary in a directory a server scans, for
        # somebody else to make sense of later.
        temporary.unlink(missing_ok=True)
        raise


def _relax_mode(path: Path, mode: int) -> None:
    """Best-effort: the mode matters, and the write matters more.

    mkstemp creates at 0600 and os.replace carries that onto the playlist,
    which is a playlist the server cannot read. The mode is set rather than
    preserved from any existing file, because a build artifact does not carry
    state — including this. It follows that a playlist whose mode drifted is
    corrected on the next render that writes it, and not before.
    """
    try:
        path.chmod(mode)
    except (OSError, NotImplementedError) as exc:
        # A library on exFAT or a CIFS mount answers chmod with EPERM, and a
        # platform without chmod raises NotImplementedError. Neither must turn
        # a write that would have succeeded into a reported failure.
        logger.debug("could not set the mode on %s: %s", path, exc)
