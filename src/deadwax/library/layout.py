"""Where a track's audio goes, and what is already there.

The library is a build artifact. Every file under it can be deleted and fetched
again from the manifest, so the layout is chosen for the things that read it —
Navidrome, beets, a human with a file manager — rather than for anything
deadwax needs to remember. Nothing here is ever written back into a manifest.

Two decisions do most of the work.

*The ISRC goes in the filename.* ``Miles Davis/Kind of Blue/So What [USSM15900123].opus``
is browsable by a human and greppable by a program, which means "do I already
have this recording?" is one directory scan rather than a tag read per file.
The identity is in the name because the name is the one part of a file that
survives being copied to another disk by somebody who has never heard of this
program.

*Artist and album directories, not a flat pile.* Navidrome resolves ``.m3u``
paths relative to the playlist file, so the rendered playlist and the audio have
to share a tree with stable relative depth. A flat directory would work today
and constrain every later choice.

The layout is not a promise. A file that moves or is re-fetched costs nothing,
because the manifest never learned where it was.
"""

from __future__ import annotations

import logging
import re
from typing import TYPE_CHECKING

from deadwax.library import identity

if TYPE_CHECKING:
    from pathlib import Path

#: In spotDL's own template vocabulary, because spotDL is what expands it. The
#: extension is left to ``{output-ext}`` so that whatever the downloader
#: actually wrote is what the name says — this template does not get to decide
#: the container, and must not be read as choosing one.
OUTPUT_TEMPLATE = "{album-artist}/{album}/{title} [{isrc}].{output-ext}"

#: What the downloader is actually given. The ISRC is left out because spotDL
#: does not render it -- it writes the field and leaves it empty, which is where
#: the "[]" in every filename came from (#12) -- so deadwax puts it in itself,
#: on the way out of staging.
STAGING_TEMPLATE = "{album-artist}/{album}/{title}.{output-ext}"

#: Downloads land beside the library and are moved in only once they carry their
#: ISRC. A file in the library is therefore always identifiable, and a run that
#: dies between the download and the tag leaves its debris where nothing reading
#: the library will find it.
#:
#: Beside rather than inside, and with no leading dot, for two reasons that both
#: came from the real thing. spotDL strips a leading dot from a path component,
#: so a ".staging" inside the library silently became "staging" -- visible to any
#: server scanning the music folder, which would have indexed half-written
#: downloads as albums. And hiding it with a server's own ignore-file would tie
#: the layout to one server, which is the thing this project exists not to do.
#:
#: A sibling keeps it on the same filesystem, so adopting a file is a rename.
STAGING_SUFFIX = "-staging"

#: Where a YouTube-sourced track is shelved. It has no album, because YouTube
#: has videos and not albums, and the layout still needs three levels so that a
#: rendered playlist's relative path to a track is the same whichever source it
#: came from. A shelf label rather than metadata: the *tag* is left empty, so
#: nothing downstream is told this track belongs to a release called "Singles".
SINGLES_DIRNAME = "Singles"

#: Stand-ins for a track whose manifest row has no artist or no title at all.
#: A path component has to be something, and an empty one would silently
#: collapse the layout by a level.
UNKNOWN_ARTIST_DIRNAME = "Unknown Artist"
UNKNOWN_TITLE = "Untitled"

#: Separators and the characters Windows and macOS refuse, plus the control
#: range. A video title is somebody else's text on its way to becoming a path,
#: and a "/" in one would otherwise silently create a directory level.
_UNSAFE_IN_COMPONENT = re.compile(r'[\\/:*?"<>|\x00-\x1f]')

#: Rendered playlists live *inside* the library rather than beside it, because
#: Navidrome resolves an ``.m3u`` entry relative to the playlist file. One fixed
#: directory at the root is what makes the path from a playlist to a track
#: computable at all, and moving it invalidates every rendered playlist at once.
PLAYLISTS_DIRNAME = "Playlists"

#: ``.m3u8`` rather than ``.m3u``: the 8 is the promise that the file is UTF-8,
#: and a library of track titles is not going to survive being anything else.
PLAYLIST_SUFFIX = ".m3u8"

#: What counts as the audio itself. A cover image or a lyrics file sitting
#: beside a track must not be mistaken for the track being present.
AUDIO_SUFFIXES = frozenset({".opus", ".ogg", ".m4a", ".mp3", ".flac", ".wav", ".webm"})

#: The bracketed key :data:`OUTPUT_TEMPLATE` puts in every filename. Loose on
#: purpose — a hand-renamed file may keep the separators ISO 3901 prints, and
#: :func:`~deadwax.library.identity.normalise` is what decides whether
#: what is in the brackets is an identifier at all.
KEY_IN_NAME = re.compile(r"\[([A-Za-z0-9-]{12,17})\]")

logger = logging.getLogger(__name__)


def output_template(root: Path) -> str:
    """The absolute output template to hand a downloader.

    It points into staging, not the library: the downloader cannot write the
    ISRC, so what it produces is not yet something the library should hold.
    """
    return str(staging_root(root) / STAGING_TEMPLATE)


def safe_component(value: str, fallback: str) -> str:
    """One path component from arbitrary text, or ``fallback`` if nothing survives.

    Leading dots go too. spotDL strips one from a path component, so a name
    beginning with one already means two different things depending on which
    downloader wrote it; and "." and ".." are not names this may ever produce.
    """
    cleaned = _UNSAFE_IN_COMPONENT.sub("_", value).strip().strip(".").strip()
    return cleaned or fallback


def youtube_output_template(root: Path, *, artist: str | None, title: str | None) -> str:
    """The absolute output template for one directly-fetched track.

    A literal path with only the extension left to yt-dlp, because deadwax has
    already read a better artist and title out of the manifest than yt-dlp
    would read back off the video. It points into staging, like every other
    download: a file without its identity written in is not yet something the
    library should hold.
    """
    directory = (
        staging_root(root) / safe_component(artist or "", UNKNOWN_ARTIST_DIRNAME) / SINGLES_DIRNAME
    )
    stem = safe_component(title or "", UNKNOWN_TITLE)
    # yt-dlp expands %(field)s in an output template, and a track title is
    # somebody else's text: "Rated 100%(real)s" would be read as a field
    # reference and expand to something else entirely.
    literal = str(directory / stem).replace("%", "%%")
    return f"{literal}.%(ext)s"


def staging_root(root: Path) -> Path:
    """Where a download lands before it has an identity: beside the library."""
    return root.parent / f"{root.name}{STAGING_SUFFIX}"


def staged(root: Path) -> list[Path]:
    """Audio files sitting in staging, oldest first.

    Normally one -- a download is a single file and staging is drained after
    each. More than one means a previous run died between writing and adopting,
    and the caller decides what to do about it rather than this guessing.
    """
    area = staging_root(root)
    if not area.is_dir():
        return []
    found = [p for p in area.rglob("*") if p.is_file() and p.suffix.lower() in AUDIO_SUFFIXES]
    return sorted(found, key=lambda p: p.stat().st_mtime)


def adopt(root: Path, path: Path, isrc: str) -> Path:
    """Move a staged file into the library, with its ISRC in the name.

    The downloader's own choice of artist and album directory is kept; only the
    filename gains the identity, in the shape :data:`OUTPUT_TEMPLATE` describes
    and :func:`find` looks for.
    """
    relative = path.relative_to(staging_root(root))
    target = root / relative.parent / f"{relative.stem} [{isrc}]{relative.suffix}"
    target.parent.mkdir(parents=True, exist_ok=True)
    # Same filesystem by construction -- staging is inside the library root --
    # so this is a rename rather than a copy, and it is atomic.
    path.replace(target)
    return target


def swap(root: Path, path: Path, key: str, old: Path) -> Path:
    """Put a staged file where ``old`` is, so the recording never leaves the library.

    Over ``old`` itself when the container is the same, which is one atomic
    rename and keeps the path every playlist and Navidrome's song id were made
    from. A different container cannot keep the path, so the new file is
    adopted first and ``old`` removed only once it has landed: the recording is
    in the library at every moment, under one name or the other.
    """
    if path.suffix.lower() == old.suffix.lower():
        path.replace(old)
        return old
    landed = adopt(root, path, key)
    if landed != old:
        old.unlink(missing_ok=True)
    return landed


def playlists_root(root: Path) -> Path:
    """The directory rendered playlists go in. Inside the library, never beside it."""
    return root / PLAYLISTS_DIRNAME


def playlist_path(root: Path, stem: str) -> Path:
    """Where the playlist rendered from one manifest belongs."""
    return playlists_root(root) / f"{stem}{PLAYLIST_SUFFIX}"


def find(root: Path, key: str) -> Path | None:
    """The file holding one recording, or ``None``.

    ``key`` is an ISRC or a locally-minted one -- see
    :mod:`deadwax.library.identity`. Both live in the same bracket and the same
    namespace, because a library that could only find half its tracks would not
    be a library.

    A walk for a single answer, because the layout puts a track under its album
    artist and there is no way to know which directory that is without looking.
    It stops at the first hit rather than indexing the library, which matters
    on the uncapped path: one full index per download over three thousand
    tracks is three thousand walks of a growing tree. The question it answers
    is "is this recording here", not "which of the duplicates is canonical" —
    :func:`index` is the one that has to be deterministic about that.
    """
    wanted = identity.normalise(key)
    if wanted is None:
        # Otherwise every file whose bracketed name is also not a key —
        # "[2024-REMASTER-1]" — compares equal to it and the first one wins.
        return None
    for path in root.rglob("*"):
        if path.suffix.lower() not in AUDIO_SUFFIXES:
            continue
        match = KEY_IN_NAME.search(path.stem)
        if match is not None and identity.normalise(match.group(1)) == wanted:
            return path
    return None


def audio_files(root: Path) -> list[Path]:
    """Every audio file under ``root``, in a deterministic order.

    Sorted so that two files claiming one key resolve to the same one of them on
    every run, which is the property :func:`index` depends on.
    """
    return [p for p in sorted(root.rglob("*")) if p.suffix.lower() in AUDIO_SUFFIXES]


def key_of(path: Path) -> str | None:
    """The identity in a filename, or ``None`` if what is bracketed is not one.

    The filename is where the library records identity, so this is the one
    reading of it -- :func:`index` and the tag audit must not disagree about
    what a file is called.
    """
    match = KEY_IN_NAME.search(path.stem)
    return None if match is None else identity.normalise(match.group(1))


def index(root: Path) -> dict[str, Path]:
    """Map every key already in the library to the file holding it.

    A missing root is an empty library, not an error: the first acquisition on
    a fresh install creates it. Walked in sorted order so that two files
    claiming one key — a leftover from a re-download under a changed title —
    resolve to the same one of them on every run.
    """
    found: dict[str, Path] = {}
    for path in audio_files(root):
        key = key_of(path)
        if key is None:
            logger.debug("%s carries no key in its name; not indexed", path)
            continue
        if key not in found:
            found[key] = path
    return found
