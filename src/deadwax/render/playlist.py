"""The ``.m3u8`` document itself: what goes into it, and where its paths point.

Three decisions shape every line below.

*Every path is relative to the playlist file.* Navidrome resolves an ``.m3u``
entry against the directory the playlist is in, not against the library root, so
an absolute path is not a portability wart here — it is the failure mode. A
playlist full of absolute library paths imports with zero tracks and no error,
which from the server's side is indistinguishable from success.

*The bytes are a function of the inputs.* No timestamp, no run counter, no host
name. The same manifest against the same library renders the same file, which
is what lets :mod:`~deadwax.render.runner` leave an unchanged playlist alone
instead of moving its mtime under a watching server.

*A track that cannot be written is named, not dropped quietly.* Every omission
comes back with the reason it was omitted, because the manifest still holds the
track and the run is the only place that difference is visible. A banned one
(#55) is one of them, whether or not its file is still on disk somewhere.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from deadwax.library import identity

if TYPE_CHECKING:
    from collections.abc import Collection, Mapping

    from deadwax.snapshot.manifest import Manifest, Track

M3U_HEADER = "#EXTM3U"

#: What an M3U puts in ``#EXTINF`` when nobody knows how long the track is.
UNKNOWN_DURATION = -1

BANNED = (
    "banned in banned.csv: deleted from the phone, so it is never written into a playlist. "
    "Delete its row there, and move its file back from the archive, to have it back."
)

NO_IDENTITY = (
    "the manifest has no ISRC, title or artist for this track, so there is nothing to "
    "identify it by and nothing to look it up by in the library. Give it at least a title "
    "and an artist in the manifest first."
)

#: Everything that ends a line somewhere. The ASCII controls, and the three
#: code points Python, Java and half the tooling in between also break lines on
#: — ``str.splitlines`` splits on all three, so a title carrying one really can
#: add an entry to a playlist a Python program reads back.
_LINE_BREAKERS = r"\x00-\x1f\x7f\u0085\u2028\u2029"

#: A path that would not survive being written on a line of its own and read
#: back. A line breaker inside one ends the entry early and hands the rest to
#: the playlist as another entry; a parser strips the surrounding whitespace
#: off before resolving it; and a leading ``#`` is not a path at all but a
#: comment, which is the one failure that costs the entry silently — the
#: playlist parses, with one track fewer than it claims. None of that is
#: deadwax's to fix, and a silently wrong entry is worse than a named omission.
UNWRITABLE_IN_A_PATH = re.compile(rf"[{_LINE_BREAKERS}]|\A[\s#]|\s\Z")

#: The same characters, wherever they turn up in text this module writes. A
#: manifest is meant to be hand-editable, so a title is external input however
#: it got there, and a line breaker in one would otherwise end a comment line
#: and turn whatever followed it into a playlist entry. Built from the same
#: class as the path check on purpose: two guards that disagree about what a
#: line break is are one guard and one hole.
_CONTROL_CHARACTERS = re.compile(f"[{_LINE_BREAKERS}]")


@dataclass(frozen=True)
class Entry:
    """One recording, and the path a player will find it at."""

    track: Track
    #: Relative to the directory holding the playlist file. Never absolute.
    path: str


@dataclass(frozen=True)
class Omission:
    """One manifest track that could not be written, and why not."""

    track: Track
    reason: str


@dataclass(frozen=True)
class Playlist:
    """A rendered playlist, before it reaches disk."""

    name: str
    #: The manifest this was generated from, by filename. See :func:`_provenance`.
    source: str
    entries: tuple[Entry, ...] = ()
    omitted: tuple[Omission, ...] = ()


def build(
    document: Manifest,
    index: Mapping[str, Path],
    *,
    playlist_dir: Path,
    source: str,
    banned: Collection[str] = (),
) -> Playlist:
    """Join a manifest against a library index, in manifest order.

    The index is the only thing consulted about the library: no stat, no walk,
    no network. Rendering is the fast path, and it stays runnable when every
    other part of the pipeline is blocked.
    """
    entries: list[Entry] = []
    omitted: list[Omission] = []
    for track in document.tracks:
        if identity.key_for(track) in banned:
            omitted.append(Omission(track, BANNED))
            continue
        found = _locate(track, index, playlist_dir)
        if isinstance(found, Omission):
            omitted.append(found)
        else:
            entries.append(found)
    return Playlist(
        name=document.name,
        source=source,
        entries=tuple(entries),
        omitted=tuple(omitted),
    )


def _locate(track: Track, index: Mapping[str, Path], playlist_dir: Path) -> Entry | Omission:
    """Where this recording is, seen from the playlist file, or why it is not there.

    Looked up by the key in :mod:`deadwax.library.identity`, which is the ISRC
    where one exists and a key derived from the recording where none does. It
    has to be both, and asking only for the ISRC is how a track could be *in
    the library and unreachable* — acquired, on disk, and omitted from every
    playlist that names it. That is the whole of what the second tier is for,
    and a remix is exactly the track it happens to.

    An MBID would be the better key and the manifest carries one, but nothing
    on disk is named by it yet; that is the library's to expose, not render's
    to guess at.
    """
    key = identity.key_for(track)
    if key is None:
        return Omission(track, NO_IDENTITY)
    audio = index.get(key)
    if audio is None:
        return Omission(track, _not_acquired(key))
    relative = relative_path(audio, playlist_dir)
    if UNWRITABLE_IN_A_PATH.search(relative):
        return Omission(track, _unwritable(audio))
    return Entry(track, relative)


def relative_path(audio: Path, playlist_dir: Path) -> str:
    """The path to write for one track: where it is, from where the playlist is.

    Computed lexically rather than by resolving symlinks, because that is how
    the server reads it back — it joins the entry onto the playlist's own
    directory and looks there.
    """
    return Path(os.path.relpath(audio, playlist_dir)).as_posix()


def to_text(playlist: Playlist) -> str:
    """Serialise a playlist. Byte-identical for identical input — no run metadata."""
    # ``#PLAYLIST:`` is the extension carrying a playlist's display name, so the
    # manifest's own name survives being rendered rather than being inferred
    # back out of the filename. A player that does not know it sees a comment.
    lines = [M3U_HEADER, f"#PLAYLIST:{_one_line(playlist.name)}", *_provenance(playlist.source)]
    for entry in playlist.entries:
        lines.append(f"#EXTINF:{_seconds(entry.track.duration_ms)},{_label(entry.track)}")
        lines.append(entry.path)
    return "".join(f"{line}\n" for line in lines)


def _provenance(source: str) -> list[str]:
    """The generated-file header, naming the manifest to edit instead of this file.

    The manifest's filename, not its path: where a manifest sits is this
    machine's business, it may well be an absolute path, and an absolute path
    inside a rendered playlist is the exact thing this module exists to keep
    out of one.
    """
    return [
        f"# Generated by deadwax from {_one_line(source)}. Do not edit: this file is",
        "# rebuilt from the manifest on every render, and an edit made here is lost.",
    ]


def _label(track: Track) -> str:
    """The ``#EXTINF`` title: what a player shows when it has no tags to read."""
    artists = ", ".join(track.artists) or "unknown artist"
    return _one_line(f"{artists} - {track.title or 'untitled'}")


def _seconds(duration_ms: int | None) -> int:
    return UNKNOWN_DURATION if duration_ms is None else round(duration_ms / 1000)


def _one_line(value: str) -> str:
    return _CONTROL_CHARACTERS.sub(" ", value).strip()


def _not_acquired(key: str) -> str:
    return (
        f"no file carrying {key} is in the library. The track keeps its place in the "
        "manifest; run 'deadwax acquire' and render again."
    )


def _unwritable(audio: Path) -> str:
    return (
        f"{audio} cannot be written as an M3U entry: a path that breaks a line, that "
        "has whitespace at either end, or that starts with '#' does not survive being "
        "read back as the path it is. Rename the file."
    )
