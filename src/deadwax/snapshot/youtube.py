"""Importing a public or unlisted YouTube playlist as a manifest.

Half the music worth keeping was never distributed. A remix, an edit, a DJ set,
a track a small label put on one channel and nowhere else -- none of it has a
Spotify row, so none of it could reach a manifest at all. This turns a playlist
URL into the same manifest the Spotify path produces, and nothing downstream is
told which one it came from.

*Public and unlisted only.* That narrowing is what removes the work: a flat
``--dump-json`` read needs no credentials, no OAuth and no ``ytmusicapi``. A
playlist that requires sign-in is refused whole rather than imported as far as
it got.

*The metadata is worse, and pretending otherwise is the failure mode.* Spotify
hands over an artist, a title, an album and a release date. YouTube hands over a
video title and a channel name. ``Artist - Title (Official Video)`` splits into
the first two and is worth splitting; ``MOONLIGHT SONATA PHONK REMIX [FREE DL]``
is not, and no amount of parsing will make it one. A title that cannot be split
keeps the whole string as its title and takes the uploader as its artist, and is
reported -- **a wrong artist is worse than an honest unknown**, because a wrong
one is indistinguishable from a right one at every later stage.

*The video id is provenance, never identity.* Identity comes from
:mod:`deadwax.library.identity`, derived from the recording itself, so a video
that is taken down and re-uploaded under a new id is still the same track. This
module records the id it found the audio at and nothing more.

*Nothing is dropped.* A deleted or private entry keeps its position with
whatever metadata survived, exactly as a Spotify track with no ISRC does. That
is the expected case here rather than an edge case -- YouTube videos go away
routinely -- and the manifest is the only record that the playlist ever had
something in that slot.

yt-dlp is driven as a process through the same seam :mod:`deadwax.acquire` uses.
The two facts it reads back -- how a video id is spelled, and what a bot
challenge sounds like -- are imported from :mod:`deadwax.acquire.ytdlp` rather
than copied, because they are facts about YouTube rather than about either
module. The import stays inside the functions that need it, so ``deadwax
--help`` still works on a machine with no yt-dlp at all.
"""

from __future__ import annotations

import json
import logging
import re
import unicodedata
from dataclasses import dataclass
from typing import TYPE_CHECKING
from urllib.parse import parse_qs, urlsplit

from deadwax.snapshot import manifest
from deadwax.snapshot.jsonread import as_object, read_str
from deadwax.snapshot.manifest import SOURCE_YOUTUBE, Manifest, Track
from deadwax.snapshot.runner import Outcome, Status, Summary

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from deadwax.acquire.processes import Result, Runner
    from deadwax.snapshot.jsonread import JsonObject

PLAYLIST_URL = "https://www.youtube.com/playlist?list={playlist_id}"

#: A playlist id, checked rather than trusted: a URL is external input and this
#: ends up in an argv. Deliberately a charset-and-length check rather than an
#: enumeration of YouTube's prefixes -- ``PL``, ``UU``, ``OLAK5uy_``, ``RD``
#: and whatever is minted next all pass, and a shell metacharacter does not.
#: ``fullmatch`` everywhere: "$" also matches before a trailing newline.
PLAYLIST_ID_PATTERN = re.compile(r"[A-Za-z0-9_-]{12,64}")

#: A flat read of a few thousand entries is still one page fetch after another,
#: so it gets longer than a search and still cannot hang a run forever.
PLAYLIST_TIMEOUT_SECONDS = 300.0

MILLISECONDS_PER_SECOND = 1000

#: The separator in ``Artist - Title``, each spelling surrounded by whitespace.
#: A bare hyphen is part of "Jay-Z" and "Tom Misch - Sunshine"; splitting on one
#: would invent an artist out of half a word.
SEPARATORS = (" - ", " – ", " — ")

#: Parentheticals that describe the *video* rather than the recording, stripped
#: from the title half of a split. ``(Remix)``, ``(Live)``, ``(Radio Edit)`` and
#: ``[FREE DL]`` are deliberately absent -- each of those says which recording
#: this is, and dropping one would merge two different tracks into one identity.
_PRODUCTION_WORDS = (
    r"official\s+music\s+video|official\s+video|official\s+audio|"
    r"official\s+lyrics?\s+video|official\s+visuali[sz]er|official\s+visual|"
    r"lyrics?\s+video|lyrics?|visuali[sz]er|music\s+video|audio|video|m/?v|hd|hq|4k"
)
_PRODUCTION_MARKER = re.compile(rf"\s*[(\[]\s*(?:{_PRODUCTION_WORDS})\s*[)\]]\s*$", re.IGNORECASE)

#: The same words as a whole trailing segment rather than a bracketed one, for
#: the "Track | Official Audio" shape where the channel uses a pipe instead.
_PRODUCTION_SEGMENT = re.compile(rf"^(?:{_PRODUCTION_WORDS})$", re.IGNORECASE)

#: Delimiters a channel puts its own name after. The pipe is the common one;
#: the dashes are here because "Track - Series" is the same shape wearing the
#: separator the artist/title split is looking for, which is exactly why that
#: split reads it backwards.
_TRAILING_DELIMITERS = ("|", *SEPARATORS)

#: What may follow the channel's name inside a trailing segment for it to still
#: be branding. Equality, or the channel followed by punctuation that starts a
#: subtitle -- "SiIvaGunner: King for Another Day Tournament". Deliberately not
#: a bare space: "Eminem Freestyle" on Eminem's channel is a track name, and
#: matching on a prefix alone would eat the half that says which one.
_AFTER_CHANNEL = re.compile(r"^[\s]*[:\-\u2013\u2014|]")

_UNINTERESTING_IN_NAME = re.compile(r"[^a-z0-9]+")

logger = logging.getLogger(__name__)


class PlaylistError(Exception):
    """A URL that should name a readable playlist does not."""


class Blocked(PlaylistError):
    """YouTube answered the read with a bot challenge: a refusal, not a verdict on the playlist."""


@dataclass(frozen=True)
class Entry:
    """One row of a flat playlist read, as far as a flat read can be trusted."""

    video_id: str | None = None
    title: str | None = None
    duration_seconds: int | None = None
    uploader: str | None = None

    @property
    def unavailable(self) -> bool:
        """Whether YouTube listed this entry without being willing to serve it.

        The missing duration is the whole test. YouTube puts "[Deleted video]"
        or "[Private video]" in the title slot too, and matching on that would
        be both fragile -- the wording is localised and it drifts between
        releases -- and a way to let somebody's video title decide what this
        run does, which is the same mistake as reading a song called "Sign In
        To Confirm" as a bot challenge. A real track that happens to be called
        "[Deleted video]" has a duration and is perfectly fetchable.
        """
        return self.duration_seconds is None


@dataclass(frozen=True)
class Playlist:
    """A playlist as YouTube listed it, before any of it is interpreted."""

    playlist_id: str
    title: str | None
    uploader: str | None
    entries: tuple[Entry, ...]

    @property
    def name(self) -> str:
        """What the manifest is called. Never empty, so it always slugifies."""
        return (self.title or "").strip() or f"YouTube playlist {self.playlist_id}"


@dataclass(frozen=True)
class Naming:
    """An artist and a title read out of a video title, and how sure that is."""

    title: str
    artists: tuple[str, ...]
    #: ``False`` when the title would not split and the uploader is standing in
    #: as the artist. Those rows are reported rather than presented as facts.
    confident: bool


@dataclass(frozen=True)
class Imported:
    """A manifest, and the two things about it that need a person told."""

    manifest: Manifest
    needs_naming: tuple[Track, ...]
    unavailable: tuple[Track, ...]


def parse_playlist_id(raw: str) -> str | None:
    """A playlist id from a bare id or a pasted URL, or ``None``.

    Accepts the watch-page form too (``/watch?v=...&list=...``), because that is
    what the address bar holds when somebody is playing a playlist rather than
    looking at it.
    """
    candidate = raw.strip()
    if PLAYLIST_ID_PATTERN.fullmatch(candidate):
        return candidate
    from deadwax.acquire.ytdlp import is_video_host

    split = urlsplit(candidate)
    if split.scheme not in ("http", "https") or not is_video_host(split.netloc):
        return None
    for value in parse_qs(split.query).get("list", []):
        if PLAYLIST_ID_PATTERN.fullmatch(value):
            return value
    return None


def playlist_url(playlist_id: str) -> str:
    return PLAYLIST_URL.format(playlist_id=playlist_id)


def dump_argv(playlist_id: str) -> list[str]:
    """The yt-dlp invocation that lists a playlist and downloads none of it.

    No cookie jar: public and unlisted playlists need no credentials, and the
    surest way not to put an account at risk is to have no way to use one.
    """
    from deadwax.acquire.ytdlp import EXECUTABLE

    return [
        EXECUTABLE,
        # A user config file could add --extract-audio and quietly turn a
        # metadata read into a download of the entire playlist.
        "--ignore-config",
        "--flat-playlist",
        "--dump-json",
        playlist_url(playlist_id),
    ]


def _objects(stdout: str) -> Iterator[JsonObject]:
    """Every JSON object in ``--dump-json`` output, in the order yt-dlp printed it."""
    for line in stdout.splitlines():
        stripped = line.strip()
        if not stripped.startswith("{"):
            continue
        try:
            yield as_object(json.loads(stripped))
        except json.JSONDecodeError:
            logger.debug("ignoring a line of yt-dlp output that is not JSON")


def parse_dump(stdout: str, playlist_id: str) -> Playlist:
    """Read a flat playlist dump into entries, keeping every one of them.

    Unlike the search parser in :mod:`deadwax.acquire.ytdlp`, an entry with no
    usable video id is *kept*. There it means a line worth skipping; here it
    means a video that has gone, and the row is the only record that the
    playlist ever had something in that position.
    """
    from deadwax.acquire.ytdlp import parse_video_id, read_duration

    entries: list[Entry] = []
    title: str | None = None
    uploader: str | None = None
    for payload in _objects(stdout):
        title = title or read_str(payload, "playlist_title") or read_str(payload, "playlist")
        uploader = (
            uploader
            or read_str(payload, "playlist_uploader")
            or read_str(payload, "playlist_channel")
        )
        video_id = next(
            (
                found
                for key in ("id", "url", "webpage_url")
                if (raw := read_str(payload, key)) is not None
                and (found := parse_video_id(raw)) is not None
            ),
            None,
        )
        entries.append(
            Entry(
                video_id=video_id,
                title=read_str(payload, "title"),
                duration_seconds=read_duration(payload),
                uploader=read_str(payload, "uploader") or read_str(payload, "channel"),
            )
        )
    return Playlist(playlist_id, title, uploader, tuple(entries))


def _fold(value: str) -> str:
    """A name reduced to what identifies it, for comparing a channel to a title."""
    folded = unicodedata.normalize("NFKD", value).encode("ascii", "ignore").decode()
    return _UNINTERESTING_IN_NAME.sub(" ", folded.lower()).strip()


def _trailing_segment(raw: str) -> tuple[str, str] | None:
    """The title split at its **last** delimiter, or ``None`` if it has none."""
    at = max((raw.rfind(delimiter) for delimiter in _TRAILING_DELIMITERS), default=-1)
    if at <= 0:
        return None
    width = next(len(d) for d in _TRAILING_DELIMITERS if raw.startswith(d, at))
    return raw[:at].strip(" |"), raw[at + width :].strip(" |")


def _is_branding(segment: str, channel: str) -> bool:
    """Whether a trailing segment is the channel naming itself, or a format label."""
    if _PRODUCTION_SEGMENT.fullmatch(segment.strip()):
        return True
    if not channel:
        return False
    folded = _fold(segment)
    if folded == channel:
        return True
    return folded.startswith(channel) and bool(
        _AFTER_CHANNEL.match(segment.strip()[len(channel) :])
    )


def without_channel_branding(title: str, uploader: str | None) -> str:
    """Drop trailing segments that name the uploader rather than the recording.

    One rule covering two faults that turn out to be the same fault. A channel
    signing its uploads -- ``Track | GRM Daily`` -- leaves its name in the title,
    which inflates the derived key so the same recording from a differently
    branded upload keys differently. And a channel titling as ``Track - Series``
    puts that name where the artist/title split expects the artist, so the split
    comes out backwards.

    Gated on the uploader, never on the delimiter. A bare pipe rule would eat
    the ``Vol. 1`` from "Fantasy Bard/Tavern Music Compilation || Vol. 1", which
    is real information and not a channel's signature.
    """
    channel = _fold(_channel_artist(uploader)[0]) if _channel_artist(uploader) else ""
    current = title.strip()
    while (parts := _trailing_segment(current)) is not None:
        head, tail = parts
        # A strip that would leave nothing is refused: a title that is only the
        # channel's name is all the name there is.
        if not head or not _is_branding(tail, channel):
            return current
        current = head
    return current


def split_title(title: str | None, uploader: str | None) -> Naming:
    """Read an artist and a title out of a video title, or decline to.

    ``Artist - Track (Official Video)`` is the shape worth splitting, and the
    parenthetical is dropped from the title half only: once the string has
    proven it names an artist and a track, a trailing "(Official Video)" is a
    label on the upload rather than part of what the recording is called, and
    keeping it would give the same recording two identities depending on which
    upload it was found at.

    A title that will not split keeps **the whole string**, marker and all. At
    that point the string is the only identity there is, and trimming a piece
    off it is the same guess as inventing an artist.
    """
    raw = without_channel_branding(title or "", uploader)
    fallback = _channel_artist(uploader)
    bounds = _separator_at(raw)
    if bounds is None:
        return Naming(title=raw, artists=fallback, confident=False)
    start, end = bounds
    artist, named = raw[:start].strip(), raw[end:].strip()
    if not artist or not named:
        return Naming(title=raw, artists=fallback, confident=False)
    return Naming(
        title=_without_production_markers(named) or named,
        artists=(artist,),
        confident=True,
    )


def _separator_at(raw: str) -> tuple[int, int] | None:
    """Where the first artist/title separator is, whichever spelling it uses."""
    found = [
        (at, at + len(separator)) for separator in SEPARATORS if (at := raw.find(separator)) >= 0
    ]
    return min(found) if found else None


def _channel_artist(uploader: str | None) -> tuple[str, ...]:
    """The uploader as an artist, with YouTube's "- Topic" suffix removed."""
    from deadwax.acquire.ytdlp import TOPIC_SUFFIX

    name = (uploader or "").strip().removesuffix(TOPIC_SUFFIX).strip()
    return (name,) if name else ()


def _without_production_markers(value: str) -> str:
    """Strip trailing ``(Official Video)``-style markers, however many there are."""
    trimmed = value.strip()
    while (shorter := _PRODUCTION_MARKER.sub("", trimmed).strip()) != trimmed:
        trimmed = shorter
    return trimmed


def to_manifest(playlist: Playlist) -> Imported:
    """Turn a listed playlist into a manifest, and say what needs a person."""
    namings = [split_title(entry.title, entry.uploader) for entry in playlist.entries]
    tracks = tuple(
        _track(entry, naming, position)
        for position, (entry, naming) in enumerate(zip(playlist.entries, namings, strict=True))
    )
    return Imported(
        manifest=Manifest(
            name=playlist.name,
            spotify_id=None,
            owner=playlist.uploader,
            snapshot_id=None,
            tracks=tracks,
            source=SOURCE_YOUTUBE,
            youtube_id=playlist.playlist_id,
        ),
        needs_naming=tuple(
            track for track, naming in zip(tracks, namings, strict=True) if not naming.confident
        ),
        unavailable=tuple(
            track
            for track, entry in zip(tracks, playlist.entries, strict=True)
            if entry.unavailable
        ),
    )


def _track(entry: Entry, naming: Naming, position: int) -> Track:
    """One entry as a manifest row.

    No ISRC and no Spotify id, which is the whole point: the key comes from
    :func:`deadwax.library.identity.key_for`, derived from this row rather than
    stored in it, so it is the same key a Spotify row for the same recording
    would produce.
    """
    return Track(
        position=position,
        isrc=None,
        spotify_id=None,
        title=naming.title or None,
        artists=naming.artists,
        # YouTube has videos, not albums. Left null rather than filled with the
        # playlist name, which would be a claim about the release rather than
        # about where this copy was found.
        album=None,
        album_artist=None,
        duration_ms=(
            None
            if entry.duration_seconds is None
            else entry.duration_seconds * MILLISECONDS_PER_SECOND
        ),
        added_at=None,
        youtube_id=entry.video_id,
    )


def read(runner: Runner, playlist_id: str) -> Playlist:
    """List one playlist, or raise saying why it could not be listed."""
    from deadwax.acquire.ytdlp import block_signature, diagnostic_output

    result = runner.run(dump_argv(playlist_id), timeout=PLAYLIST_TIMEOUT_SECONDS)
    signature = block_signature(diagnostic_output(result))
    if signature is not None:
        # A refusal and an empty playlist look identical unless the output is
        # read, and only the tool's own lines are read: the rest is somebody
        # else's video titles, and a playlist called "Sign In To Confirm" must
        # not be able to report itself as a block.
        raise Blocked(_blocked(playlist_id, signature))
    playlist = parse_dump(result.stdout, playlist_id)
    if not result.ok or not playlist.entries:
        raise PlaylistError(_unreadable(playlist_id, result))
    return playlist


def import_playlist(target: str, *, manifest_dir: Path, runner: Runner) -> Summary:
    """Import one playlist URL, reporting rather than raising."""
    playlist_id = parse_playlist_id(target)
    if playlist_id is None:
        return _refused(target, _not_a_playlist(target))
    try:
        playlist = read(runner, playlist_id)
    except PlaylistError as exc:
        return _refused(target, str(exc))
    imported = to_manifest(playlist)
    document = imported.manifest
    path = manifest_path(manifest_dir, playlist)
    refusal = conflict(path, playlist_id)
    if refusal is not None:
        return _refused(document.name, refusal)
    try:
        manifest.write(path, document)
    except (OSError, ValueError) as exc:
        return _refused(document.name, f"could not write {path}: {exc}")
    logger.debug("wrote %s (%d tracks) from %s", path, len(document.tracks), playlist_id)
    return Summary(
        (
            Outcome(
                name=document.name,
                status=Status.WRITTEN,
                path=path,
                track_count=len(document.tracks),
                needs_naming=imported.needs_naming,
                unavailable=imported.unavailable,
            ),
        )
    )


def manifest_path(manifest_dir: Path, playlist: Playlist) -> Path:
    """Where the import of ``playlist`` is written, whoever imports it.

    The playlist title is somebody else's text and it reaches a filename, so
    it goes through the same slugging the Spotify path uses -- which keeps it
    to [a-z0-9-] and so cannot escape the manifest directory. A title that
    slugifies to nothing falls back to the id, which is checked charset.
    """
    return manifest.path_for(manifest_dir, manifest.slugify(playlist.name) or playlist.playlist_id)


def conflict(path: Path, playlist_id: str) -> str | None:
    """Why this import must not write ``path``, or ``None`` if it may.

    A re-import of the same playlist is meant to land on the manifest it wrote
    last time. Anything else sharing that filename -- a Spotify playlist whose
    name slugifies the same way -- is somebody's committed playlist state, and
    overwriting it would be the one failure that looks exactly like success.
    """
    if not path.exists():
        return None
    try:
        existing = manifest.read(path)
    except manifest.ManifestError as exc:
        return f"{path} already exists and cannot be read to check whose it is: {exc}"
    if existing.youtube_id == playlist_id:
        return None
    return (
        f"{path} already holds {existing.name!r}, which did not come from this playlist. "
        f"Rename one of them rather than have an import overwrite a manifest it did not write."
    )


def _refused(name: str, reason: str) -> Summary:
    """A failure, with no manifest written. Nothing here writes before it reads."""
    return Summary((Outcome(name=name, status=Status.FAILED, reason=reason),))


def _not_a_playlist(target: str) -> str:
    return (
        f"{target!r} is not a YouTube playlist id or URL. Expected something like "
        f"{PLAYLIST_URL.format(playlist_id='PL...')} or the bare id."
    )


def _unreadable(playlist_id: str, result: Result) -> str:
    return (
        f"{playlist_id} could not be read as a public or unlisted playlist, so no manifest "
        f"was written. Private playlists and anything else needing sign-in are out of scope. "
        f"yt-dlp said: {result.last_line or 'nothing at all'}"
    )


def _blocked(playlist_id: str, signature: str) -> str:
    return (
        f"YouTube answered the read of {playlist_id} with a bot challenge ({signature!r}) "
        f"rather than a playlist, so no manifest was written. This is not a verdict about "
        f"the playlist. Leave it a while, and check that this traffic is not going out "
        f"through a VPN: deadwax talks to YouTube from your own address, never through "
        f"a VPN exit."
    )
