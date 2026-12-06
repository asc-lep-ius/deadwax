"""Writing the identity into the file, because the downloader will not.

spotDL leaves ``{isrc}`` unrendered, so a track arrives correct in every respect
except the one this project exists for: nothing in the file says which recording
it is. A library of those is a pile of audio whose connection to the manifest
lives only in the order it happened to be downloaded.

So deadwax writes the ISRC itself, before the file is allowed into the library.
The tag is the durable copy -- it survives a rename, a move, and being read by
something that never heard of deadwax -- and :data:`~deadwax.library.layout.OUTPUT_TEMPLATE`
puts it in the filename as well, which is what makes finding one track among
twelve thousand a name comparison rather than a tag read of every file.

Formats differ on where an ISRC goes, and there is no universal key. Vorbis
comments (Opus, Ogg, FLAC) have a conventional ``isrc`` field; MP3 has the
ID3 ``TSRC`` frame the standard defines for exactly this; MP4 has no standard
field at all and everyone uses the iTunes freeform atom. A container this cannot
write is refused rather than quietly left unidentified.
"""

# mutagen ships incomplete annotations, so strict mode cannot see through it.
# The relaxation is deliberately confined to this module, which is the whole of
# the untyped boundary: nothing leaves here that is not narrowed to str or None.
# pyright: reportUnknownMemberType=false, reportUnknownVariableType=false
# pyright: reportUnknownArgumentType=false
from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Sequence
    from pathlib import Path

    from mutagen import FileType
    from mutagen.id3 import ID3, Frame, ID3FileType

#: The Vorbis comment field, used by Opus, Ogg Vorbis and FLAC.
VORBIS_FIELD = "isrc"

#: ID3v2's own frame for a recording's ISRC.
ID3_FRAME = "TSRC"

#: MP4 has no standard ISRC field; this is the atom every tagger settled on.
MP4_ATOM = "----:com.apple.iTunes:ISRC"

#: The MusicBrainz *recording* id, under the name Picard gave it and every MBID
#: reader since has honoured -- Navidrome's ``musicBrainzId``, its ListenBrainz
#: scrobbler, beets. "Track" is Picard's historical misnomer: the release
#: track's own id is ``musicbrainz_releasetrackid``, and deadwax never writes
#: that one or the album's. Navidrome derives its track and album IDs from
#: them, so writing either would orphan every play count and star (#25).
#: Vorbis comment names are case-insensitive, so this is
#: ``MUSICBRAINZ_TRACKID`` to anything that reads it.
MBID_FIELD = "musicbrainz_trackid"

#: ID3's place for the recording MBID: a UFID frame owned by MusicBrainz,
#: rather than a TXXX frame nothing would look in.
MBID_ID3_OWNER = "http://musicbrainz.org"

#: The freeform atom Picard writes the recording MBID to in MP4.
MBID_MP4_ATOM = "----:com.apple.iTunes:MusicBrainz Track Id"

#: The genre, one value per genre (#26). Every container keeps it as a list:
#: one ``GENRE=`` comment each in Vorbis, null-separated values in ID3v2.4's
#: ``TCON``, several data boxes under MP4's ``©gen``. Navidrome reads all three
#: as multi-valued, and no Navidrome ID is derived from a genre.
GENRE_FIELD = "genre"
GENRE_ID3_FRAME = "TCON"
GENRE_MP4_ATOM = "\xa9gen"

#: The genres deadwax itself wrote, set in the same save as the genre tag and
#: never on its own (#226). Multi-valued exactly as the genre tag is, so a later
#: run can tell its own tag from one another tagger or the owner left.
GENRES_WRITTEN_FIELD = "deadwax_genres"

#: The loudness correction a player applies, and the peak its clipping
#: prevention reads (#47). ReplayGain's own names rather than Opus's ``R128_*``:
#: Navidrome prefers them, and so do more of the players that open a rendered
#: playlist. Measured by :mod:`deadwax.library.loudness`, never by a guess.
GAIN_FIELD = "REPLAYGAIN_TRACK_GAIN"
PEAK_FIELD = "REPLAYGAIN_TRACK_PEAK"

#: Fields MP4 keeps under a conventional atom rather than one named after them.
_MP4_ATOMS = {VORBIS_FIELD: MP4_ATOM, MBID_FIELD: MBID_MP4_ATOM}


class TaggingError(Exception):
    """The ISRC could not be written into a file."""


#: What produced this file. Recorded on the file rather than expressed by which
#: folder it sits in: a playlist mixing a Spotify track and a YouTube rip is the
#: point, so the two cannot live in separate libraries.
SOURCE_FIELD = "deadwax_source"

#: The source written for a video a search chose for a row naming no source at
#: all (#30): neither a Spotify id nor a video id, only MusicBrainz metadata.
#: Kept apart from ``youtube`` -- a video a playlist named or a person pinned --
#: because a search is a guess, and a guess must stay findable.
SOURCE_FROM_SEARCH = "youtube-search"

#: The YouTube video a directly-fetched file's audio came from. Provenance, never
#: identity: it is what lets a later artwork run fetch that video's thumbnail
#: rather than whichever id a manifest or an override names today, and for a
#: video a search chose it is the only record of which one that was (#30).
VIDEO_ID_FIELD = "deadwax_video_id"

#: The identity in the file, whichever tier it belongs to. The ISRC field says
#: what the industry called it; this says what deadwax calls it, and for a
#: locally-minted key it is the only place that answer exists.
KEY_FIELD = "deadwax_key"

#: The Chromaprint, stored on the file so the library can be asked "do I already
#: have this audio" without decoding every file again.
FINGERPRINT_FIELD = "deadwax_fingerprint"

#: What the embedded cover art actually depicts. A YouTube thumbnail is the
#: picture an uploader chose for a video -- a lyric-video frame, a channel
#: banner, a music-video still -- and only sometimes the release cover that a
#: player's "album art" means. Recording where a picture came from keeps the
#: file honest about a claim it cannot otherwise qualify, in the same spirit as
#: the empty album field a directly-fetched track already carries.
ARTWORK_SOURCE_FIELD = "deadwax_artwork_source"

#: The value written for art taken from a YouTube video's thumbnail. It is not
#: a release cover, and this field exists to say so rather than let a later
#: reader assume otherwise.
ARTWORK_FROM_VIDEO = "youtube-thumbnail"

#: Vorbis comments carry a picture as a base64 FLAC picture block under this
#: field. Lower case because mutagen folds comment keys on read, and matching
#: what it reads back is what makes :func:`has_artwork` agree with what
#: :func:`write_artwork` wrote.
PICTURE_FIELD = "metadata_block_picture"

#: The picture's role, from FLAC's picture-type table. 3 is the front cover,
#: which is the one players look for.
FRONT_COVER = 3


def write_identity(path: Path, key: str, *, source: str, recording: str | None = None) -> None:
    """Record what this recording is and where it came from.

    The ISRC field is written only when the key actually is one. A locally
    minted key is not an ISRC and putting it in that field would hand a wrong
    answer to every other tool that reads it. ``recording`` is the MBID the
    manifest resolved, when it has one; it is copied in so that everything
    matching by MBID finds the file, and it is never a key.
    """
    from deadwax.library import identity

    fields = {KEY_FIELD: key, SOURCE_FIELD: source}
    if not identity.is_local(key):
        fields[VORBIS_FIELD] = key
    if recording is not None:
        fields[MBID_FIELD] = recording
    write_fields(path, fields)


def write_isrc(path: Path, isrc: str) -> None:
    """Write ``isrc`` into ``path``'s tags, in place, leaving everything else alone.

    In place matters: the file already carries artist, album, track numbers and
    embedded cover art that spotDL put there correctly, and re-muxing to add one
    field is how those get lost.
    """
    write_fields(path, {VORBIS_FIELD: isrc})


def write_fields(path: Path, fields: dict[str, str], *, genres: Sequence[str] = ()) -> None:
    """Write tag fields in place, leaving everything else alone.

    In place matters: the file already carries artist, album, track numbers and
    embedded cover art that spotDL put there correctly, and re-muxing to add one
    field is how those get lost.

    Every field is single-valued. ``genres``, when given, become the one
    multi-valued genre tag, and :data:`GENRES_WRITTEN_FIELD` the record that
    deadwax wrote them, in the same save: a file is opened and rewritten once
    per backfill, and never left holding half of what it was meant to get.
    """
    from mutagen.id3 import ID3FileType
    from mutagen.mp4 import MP4

    audio = _open_for_tagging(path)
    named = [*fields, GENRE_FIELD, GENRES_WRITTEN_FIELD] if genres else list(fields)
    try:
        for field, value in fields.items():
            if isinstance(audio, MP4):
                audio[_mp4_atom(field)] = [value.encode()]
            elif isinstance(audio, ID3FileType):
                _id3_tags(path, audio).add(_id3_frame(field, value))
            else:
                # Vorbis comments: Opus, Ogg, FLAC. Plain string fields.
                audio[field] = [value]
        if genres:
            _put_genres(path, audio, genres)
        audio.save()
    except Exception as exc:
        raise TaggingError(f"could not write {', '.join(named)} into {path}: {exc}") from exc


def write_genres(path: Path, genres: Sequence[str]) -> None:
    """Write ``genres`` as one multi-valued genre tag, in place, replacing any there."""
    write_fields(path, {}, genres=genres)


def _put_genres(path: Path, audio: FileType, genres: Sequence[str]) -> None:
    """One value per genre, in the container's own list, and the record beside it.

    Never joined: "trip hop; dub" in one value is a single genre of that name
    to everything that reads it.
    """
    from mutagen.id3 import TCON, TXXX, ID3FileType
    from mutagen.mp4 import MP4

    if isinstance(audio, MP4):
        audio[GENRE_MP4_ATOM] = list(genres)
        audio[_mp4_atom(GENRES_WRITTEN_FIELD)] = [name.encode() for name in genres]
    elif isinstance(audio, ID3FileType):
        tags = _id3_tags(path, audio)
        tags.add(TCON(encoding=3, text=list(genres)))
        tags.add(TXXX(encoding=3, desc=GENRES_WRITTEN_FIELD, text=list(genres)))
    else:
        audio[GENRE_FIELD] = list(genres)
        audio[GENRES_WRITTEN_FIELD] = list(genres)


def read_genres_written(path: Path) -> tuple[str, ...]:
    """The genres deadwax recorded writing to a file, in order. None when it wrote none."""
    try:
        audio = _open_for_tagging(path)
    except TaggingError:
        return ()
    return _written_of(audio)


def read_genre_record(path: Path) -> tuple[tuple[str, ...], tuple[str, ...]] | None:
    """The genre tag and :data:`GENRES_WRITTEN_FIELD`, in one open, or ``None`` unreadable.

    Each the full ordered list of values, trimmed and with blank values
    dropped: the form whose tag a file's genre is is judged on (#239).
    """
    try:
        audio = _open_for_tagging(path)
    except TaggingError:
        return None
    return _trimmed(_genres_of(audio)), _trimmed(_written_of(audio))


def _trimmed(values: Sequence[str]) -> tuple[str, ...]:
    return tuple(stripped for value in values if (stripped := value.strip()))


def _written_of(audio: FileType) -> tuple[str, ...]:
    from mutagen.id3 import ID3FileType
    from mutagen.mp4 import MP4

    if isinstance(audio, MP4):
        raw = audio.get(_mp4_atom(GENRES_WRITTEN_FIELD)) or []
        return tuple(bytes(value).decode(errors="replace") for value in raw)
    if isinstance(audio, ID3FileType):
        frame = audio.get(f"TXXX:{GENRES_WRITTEN_FIELD}")
        return () if frame is None else tuple(str(value) for value in frame.text)
    return tuple(str(value) for value in audio.get(GENRES_WRITTEN_FIELD) or [])


def read_genres(path: Path) -> tuple[str, ...]:
    """Every genre value a file carries, in order. Unreadable files carry none."""
    import mutagen

    try:
        audio = mutagen.File(path)
    except Exception:
        return ()
    return () if audio is None else _genres_of(audio)


def _genres_of(audio: FileType) -> tuple[str, ...]:
    from mutagen.id3 import ID3FileType
    from mutagen.mp4 import MP4

    if isinstance(audio, MP4):
        # mutagen reads the numeric ID3v1-style ``gnre`` atom into this one too.
        values = audio.get(GENRE_MP4_ATOM) or []
    elif isinstance(audio, ID3FileType):
        frame = audio.get(GENRE_ID3_FRAME)
        values = [] if frame is None else frame.text
    else:
        values = audio.get(GENRE_FIELD) or []
    return tuple(str(value) for value in values)


def _open_for_tagging(path: Path) -> FileType:
    import mutagen

    try:
        audio = mutagen.File(path)
    except Exception as exc:  # mutagen raises a different type per format
        raise TaggingError(f"could not open {path} to tag it: {exc}") from exc
    if audio is None:
        raise TaggingError(f"{path} is not an audio file mutagen recognises")
    return audio


def _id3_tags(path: Path, audio: ID3FileType) -> ID3:
    if audio.tags is None:
        # A freshly converted file may carry no ID3 header at all.
        audio.add_tags()
    tags = audio.tags
    if tags is None:
        raise TaggingError(f"{path} has no ID3 tags and would not take any")
    return tags


def _mp4_atom(field: str) -> str:
    return _MP4_ATOMS.get(field, f"----:com.apple.iTunes:{field}")


def _id3_frame(field: str, value: str) -> Frame:
    """The frame ID3 keeps ``field`` in: a standard one where there is one."""
    from mutagen.id3 import TSRC, TXXX, UFID

    if field == VORBIS_FIELD:
        return TSRC(encoding=3, text=[value])
    if field == MBID_FIELD:
        return UFID(owner=MBID_ID3_OWNER, data=value.encode("ascii"))
    return TXXX(encoding=3, desc=field, text=[value])


def read_field(path: Path, field: str) -> str | None:
    """One tag field, or ``None``. Unreadable files are absent, not fatal.

    Used to index a library by fingerprint, where a file that cannot be read is
    one the index does not know about rather than a reason to stop.
    """
    found = read_fields(path, (field,))
    return None if found is None else found.get(field)


def read_fields(path: Path, fields: Sequence[str]) -> dict[str, str] | None:
    """Several tag fields in one open, or ``None`` if the file cannot be read.

    One open rather than one per field, which is what makes auditing a library
    of thousands a single pass over the files rather than three. ``None`` is
    the distinction :func:`read_field` cannot make: a file mutagen will not
    open is *unreadable*, and reporting it as merely untagged would send
    somebody looking for a missing tag on a file that is actually corrupt.
    """
    read = read_fields_and_length(path, fields)
    return None if read is None else read[0]


def read_fields_and_length(
    path: Path, fields: Sequence[str]
) -> tuple[dict[str, str], float | None] | None:
    """:func:`read_fields`, and how many seconds of audio the file holds, in one open.

    The length is the container's own figure, which mutagen reads from the
    headers without decoding anything. ``None`` when the container gives none.
    """
    import mutagen

    try:
        audio = mutagen.File(path)
    except Exception:
        return None
    if audio is None:
        return None
    found: dict[str, str] = {}
    for field in fields:
        value = _read_value(audio, field)
        if value is not None and (stripped := value.strip()):
            found[field] = stripped
    length = getattr(audio.info, "length", None)
    return found, float(length) if isinstance(length, (int, float)) and length > 0 else None


def _read_value(audio: FileType, field: str) -> str | None:
    """One field out of an open file, wherever its container keeps it."""
    from mutagen.id3 import ID3FileType
    from mutagen.mp4 import MP4

    if field == GENRE_FIELD:
        # Text, under each container's own standard name: not where the generic
        # mapping below would look. Blank only when every value is (#226):
        # spotDL leaves a single empty one, which is no genre at all.
        return next((value for value in _genres_of(audio) if value.strip()), None)
    if isinstance(audio, MP4):
        raw = audio.get(_mp4_atom(field))
        return raw[0].decode(errors="replace") if raw else None
    if isinstance(audio, ID3FileType):
        if field == MBID_FIELD:
            frame = audio.get(f"UFID:{MBID_ID3_OWNER}")
            return None if frame is None else frame.data.decode(errors="replace")
        frame = audio.get(ID3_FRAME if field == VORBIS_FIELD else f"TXXX:{field}")
        return None if frame is None else str(frame)
    values = audio.get(field)
    if values is None:
        return None
    return str(values[0] if isinstance(values, list) else values)


@dataclass(frozen=True)
class Recording:
    """What a file's own tags say it is: enough to write a manifest row from."""

    title: str | None
    artists: tuple[str, ...]
    album: str | None
    album_artist: str | None
    musicbrainz_recording_id: str | None
    duration_ms: int | None


def read_recording(path: Path) -> Recording | None:
    """The descriptive tags of one file, or ``None`` if it cannot be read.

    mutagen's "easy" interface, so ID3 and MP4 answer to the same names the
    Vorbis comments use. Every artist value is kept, because a file may carry
    one per artist and a derived key is a hash of the whole list.
    """
    import mutagen

    try:
        audio = mutagen.File(path, easy=True)
    except Exception:
        return None
    if audio is None:
        return None

    def values(field: str) -> tuple[str, ...]:
        raw = audio.get(field)
        found = raw if isinstance(raw, list) else [] if raw is None else [raw]
        return tuple(text for item in found if (text := str(item).strip()))

    def first(field: str) -> str | None:
        found = values(field)
        return found[0] if found else None

    length = getattr(audio.info, "length", None)
    return Recording(
        title=first("title"),
        artists=values("artist"),
        album=first("album"),
        album_artist=first("albumartist"),
        musicbrainz_recording_id=first("musicbrainz_trackid"),
        duration_ms=round(length * 1000) if isinstance(length, (int, float)) else None,
    )


def read_isrc(path: Path) -> str | None:
    """The ISRC a file carries, or ``None``. For verifying what was written."""
    import mutagen
    from mutagen.mp4 import MP4

    try:
        audio = mutagen.File(path)
    except Exception:
        return None
    if audio is None:
        return None
    if isinstance(audio, MP4):
        raw = audio.get(MP4_ATOM)
        return raw[0].decode(errors="replace") if raw else None
    values = audio.get(VORBIS_FIELD) or audio.get(ID3_FRAME)
    if values is None:
        return None
    first = values[0] if isinstance(values, list) else values
    # spotDL writes the field and leaves it empty, which is why the filenames
    # come out as "[]". An empty tag is an absent one as far as this is concerned.
    return str(first).strip() or None


def has_artwork(path: Path) -> bool:
    """Whether this file already carries embedded cover art.

    An unreadable file answers ``False``. A backfill that cannot open a file
    has nothing to add to it either, and ``deadwax library`` is where an
    unreadable file is somebody's problem rather than here.
    """
    import mutagen

    try:
        audio = mutagen.File(path)
    except Exception:
        return False
    if audio is None:
        return False
    if getattr(audio, "pictures", None):
        return True
    return bool(audio.get(PICTURE_FIELD))


def write_artwork(path: Path, image: bytes, *, mime: str, source: str) -> None:
    """Embed cover art in place, recording what the picture actually is.

    In place, through mutagen, for the reason #12 settled: ffmpeg cannot add
    artwork to an ``.opus`` without rewriting every byte of the audio, and this
    project does not spend quality on metadata.

    The provenance field is written in the same save as the picture, never
    after it. A file carrying art whose origin went unrecorded is exactly what
    this is meant to avoid -- nothing downstream could then tell a release
    cover from a video thumbnail, and those are not the same claim.
    """
    import base64

    import mutagen
    from mutagen.flac import FLAC, Picture
    from mutagen.oggopus import OggOpus
    from mutagen.oggvorbis import OggVorbis

    try:
        audio = mutagen.File(path)
    except Exception as exc:  # mutagen raises a different type per format
        raise TaggingError(f"could not open {path} to embed artwork: {exc}") from exc
    if audio is None:
        raise TaggingError(f"{path} is not an audio file mutagen recognises")

    picture = Picture()
    picture.mime = mime
    picture.data = image
    picture.type = FRONT_COVER

    try:
        if isinstance(audio, FLAC):
            # FLAC holds pictures in their own blocks rather than in a comment.
            audio.clear_pictures()
            audio.add_picture(picture)
        elif isinstance(audio, (OggOpus, OggVorbis)):
            audio[PICTURE_FIELD] = [base64.b64encode(picture.write()).decode("ascii")]
        else:
            raise TaggingError(
                f"{path} is a {type(audio).__name__}, and artwork is only written into "
                "Vorbis-comment files (Opus, Ogg, FLAC). The library is Opus throughout, so "
                "another container turning up here wants its own branch, not a guess"
            )
        audio[ARTWORK_SOURCE_FIELD] = [source]
        audio.save()
    except TaggingError:
        raise
    except Exception as exc:
        raise TaggingError(f"could not embed artwork into {path}: {exc}") from exc


#: The lyric a player shows: LRC lines when timed, the words alone when plain.
#: Navidrome reads LRC timestamps inside it as timed lines.
LYRICS_FIELD = "lyrics"

#: The SHA-256, in hex, of exactly the lyric deadwax wrote. A ``lyrics`` that
#: hashes to it is deadwax's own; any other is somebody else's, and final.
LYRICS_HASH_FIELD = "deadwax_lyrics"

#: Another tool's name for an untimed lyric. Read as a lyric, never written.
UNSYNCED_LYRICS_FIELD = "unsyncedlyrics"

#: A language variant, ``lyrics:eng`` and the like. Read as a lyric, never written.
LYRICS_VARIANT_PREFIX = "lyrics:"


@dataclass(frozen=True)
class LyricFields:
    """What a file's own tags say about its lyric, each value stripped, blanks absent."""

    #: The first value of ``lyrics``.
    lyric: str | None
    #: Every other lyric field holding a value: ``unsyncedlyrics``, ``lyrics:<lang>``.
    others: tuple[str, ...]
    #: The first value of ``deadwax_lyrics``.
    digest: str | None

    @property
    def whose(self) -> Whose:
        """Whose lyric the file holds, from these fields alone."""
        if self.lyric is None and not self.others:
            return Whose.NOBODY if self.digest is None else Whose.REMOVED
        if self.others or self.digest is None or self.digest != lyrics_digest(self.lyric or ""):
            return Whose.OWNER
        return Whose.DEADWAX


class Whose(StrEnum):
    """Whose lyric a file holds, as a log line names it."""

    #: No lyric of any name and no ``deadwax_lyrics``: nothing was ever written.
    NOBODY = "never written"
    #: A ``lyrics`` that hashes to its ``deadwax_lyrics``, and no other lyric field.
    DEADWAX = "deadwax's"
    #: Any other lyric: edited by the owner, or written by another tool. Final.
    OWNER = "the owner's"
    #: ``deadwax_lyrics`` with no lyric beside it: the owner removed it. Final.
    REMOVED = "removed"


def lyrics_digest(text: str) -> str:
    """The ``deadwax_lyrics`` value for ``text``, stripped as it is written."""
    import hashlib

    return hashlib.sha256(text.strip().encode()).hexdigest()


def _open_vorbis(path: Path) -> FileType | None:
    """``path`` opened, when it holds Vorbis comments (Opus, Ogg, FLAC); else ``None``."""
    import mutagen
    from mutagen.flac import FLAC
    from mutagen.oggopus import OggOpus
    from mutagen.oggvorbis import OggVorbis

    try:
        audio = mutagen.File(path)
    except Exception:
        return None
    return audio if isinstance(audio, (OggOpus, OggVorbis, FLAC)) else None


def read_lyric_fields(path: Path) -> LyricFields | None:
    """The lyric fields of a Vorbis-comment file; ``None`` for any other or an unreadable one."""
    audio = _open_vorbis(path)
    if audio is None:
        return None
    tags = audio.tags

    def values(name: str) -> list[str]:
        raw = [] if tags is None else tags.get(name) or []
        return [text for value in raw if (text := str(value).strip())]

    # A Vorbis comment iterates as (name, value) pairs, so its names come from keys().
    names = sorted({str(name).lower() for name in audio.keys()})  # noqa: SIM118
    others = tuple(
        name
        for name in names
        if (name == UNSYNCED_LYRICS_FIELD or name.startswith(LYRICS_VARIANT_PREFIX))
        and values(name)
    )
    lyric = values(LYRICS_FIELD)
    digest = values(LYRICS_HASH_FIELD)
    return LyricFields(lyric[0] if lyric else None, others, digest[0] if digest else None)


def write_lyrics(path: Path, text: str) -> None:
    """Write ``text``, stripped, as the lyric and its hash beside it, in one save, in place.

    Vorbis comments only; any other container is refused. Every other field,
    the cover art and the audio stay as they were.
    """
    audio = _open_vorbis(path)
    if audio is None:
        raise TaggingError(f"{path} holds no Vorbis comments, and lyrics are only written there")
    lyric = text.strip()
    try:
        audio[LYRICS_FIELD] = [lyric]
        audio[LYRICS_HASH_FIELD] = [lyrics_digest(lyric)]
        audio.save()
    except Exception as exc:
        raise TaggingError(f"could not write the lyrics into {path}: {exc}") from exc
