"""Bringing the tags on files already on disk up to what this build writes.

A library accumulates in whatever state the build that fetched each file left
it. Files fetched before :mod:`deadwax.library.identity` existed carry only an
ISRC; files fetched before ``fpcalc`` was installed carry no fingerprint. None
of that breaks anything -- :func:`~deadwax.library.layout.index` reads the key
out of the filename, so every one of them still resolves -- but it quietly
disables the one check that filenames cannot do.

``acquire`` answers *do I already have this audio under another name* by
building an index of the fingerprints on the files it already holds. A file with
no fingerprint tag contributes nothing to that index, so a library where no file
has one is a library where the check compares against nothing and always says
no. That is invisible until something imports the same recording under a
different name, and then it is a duplicate nobody notices.

**Only derivable facts are written.** The key is copied from the filename, where
it already is and where ``find`` already treats it as authoritative; the tag is
the durable half of that pair, because it survives the rename the filename does
not. The fingerprint is computed from the audio. Both are facts about the file
in front of us.

*Provenance is deliberately not invented.* Nothing in a file says which
downloader fetched it. It is often deducible from when it was written, but a
deduction from repository history is not a fact about the artifact, and a tag is
exactly the wrong place to put a guess that reads identically to a measurement.
The count is reported and the field is left alone.

*The recording MBID is copied, never looked up* (#25). It is a fact about the
recording rather than the file, so it comes from the manifests that resolved
it, and only into a file that has none: a tag already there is never rewritten,
and an identity two manifests disagree about gets nothing until they agree. A
file whose recording no manifest resolved is counted, not guessed at.

*Genres are copied from the cache, never looked up* (#26). ``resolve --genres``
read the kept exports and fetched MusicBrainz; this writes the ones
:func:`deadwax.resolve.genres.choose` keeps for the file's ISRC -- its key, when
the key is one -- and its recording MBID, the one on the file or else the one
this run copies in (#226). Either alone is enough, and with neither the file
takes what its artist's other songs in the manifests carry, by its key (#229).
The tag holds the song's family first, then those names (#238). Every genre
write records the
values written in ``deadwax_genres``, in the same save. A genre tag whose every
value is blank is no genre.

*A tag deadwax wrote is refreshed only when asked* (#239). A file's genre is
deadwax's when its genre tag and ``deadwax_genres`` are equal as full ordered
lists of trimmed, non-blank values, and someone else's otherwise -- a tag
changed by hand since, and one with no ``deadwax_genres`` at all, included.
Someone else's is never rewritten. Under ``--refresh-genres`` deadwax's is
rewritten where today's values differ, its old values appended to a journal
under the home before the save and logged as it goes, so a refresh that is
stopped, or one whose terminal scrolled away, still says what each file held.
An empty or unknown choice never replaces a tag, and is counted, since a tag
whose choice was cleared from the cache may be one to clear by hand (#241).
Nor is a refresh run from a cache holding no export's names: it would replace
every name deadwax wrote from Spotify's with MusicBrainz's, so it rewrites
nothing and says why. Without the flag the file is left and counted among
those a refresh would change.

*A tag from before ``deadwax_genres`` existed is judged by the old rule* (#240):
:func:`deadwax.resolve.genres.choose_old_rule`, for the file's recording MBID.
Where the tag is exactly what it yields, in the same order, the tag is
deadwax's -- refreshed where today's values differ, and gaining
``deadwax_genres`` under the flag even where they do not, so it is never judged
by that rule again. With no recording MBID, or nothing cached for it, the old
rule cannot judge, and the file is counted as "cannot tell" and left.

*The loudness is measured from the audio* (#47), and written only into a file
with no ReplayGain gain at all, so a value another tagger wrote is kept. Unlike
the fingerprint it is measured on a dry run too, because the report names the
gain a write would give. Silence is reported rather than tagged: a gain taken
from a meter that heard nothing would be +52 dB.

*A second run costs a directory walk.* A file carrying everything it should is
never decoded, which is what keeps this re-runnable over a library of thousands
rather than being an hour every time.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from enum import StrEnum
from typing import TYPE_CHECKING

from deadwax.acquire.processes import ToolUnavailableError
from deadwax.library import fingerprint, identity, layout, loudness, tagging
from deadwax.resolve.genres import Source

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from deadwax.acquire.processes import Runner
    from deadwax.library.recordings import Recordings
    from deadwax.resolve.genres import Choice

    #: A recording MBID and an ISRC, either absent, and the song's identity
    #: key, to the values its genre tag holds -- the family, then the chosen
    #: genres (#238) -- or ``None`` if nothing is known.
    GenreLookup = Callable[[str | None, str | None, str], Choice | None]

    #: A recording MBID to the names the old rule yields for it, or ``None``
    #: where the cache holds nothing for the recording (#240).
    OldRule = Callable[[str], tuple[str, ...] | None]

#: The fields this reads. The first two are always written when missing, the
#: MBID when a manifest resolved it, the genre when the cache holds genres that
#: qualify, the gain and its peak when the audio could be measured, and
#: provenance never. Order is the order they are reported in.
AUDITED = (
    tagging.KEY_FIELD,
    tagging.FINGERPRINT_FIELD,
    tagging.SOURCE_FIELD,
    tagging.MBID_FIELD,
    tagging.GENRE_FIELD,
    tagging.GAIN_FIELD,
    tagging.PEAK_FIELD,
)

#: Derived from the file itself, so always written when missing.
DERIVABLE = (tagging.KEY_FIELD, tagging.FINGERPRINT_FIELD)

NO_KEY_IN_NAME = (
    "no identity in the filename, so there is nothing to copy into the tag. This file is "
    "already invisible to the library index; rename it to carry its key in brackets, or "
    "re-acquire it from the manifest that names the recording"
)

UNREADABLE = "not an audio file mutagen can open, so its tags cannot be read or written"

logger = logging.getLogger(__name__)


class Status(StrEnum):
    """What became of one file."""

    #: Carries everything this build would write. Never decoded.
    COMPLETE = "complete"
    #: Tags were written.
    BACKFILLED = "backfilled"
    #: A dry run would have written tags.
    PLANNED = "planned"
    #: Nothing in the filename says which recording this is.
    UNIDENTIFIED = "unidentified"
    #: Could not be read, or could not be written.
    FAILED = "failed"


class Mbid(StrEnum):
    """What the manifests say about a file's recording MBID."""

    #: The file carries one. Never rewritten.
    TAGGED = "tagged"
    #: A manifest resolved one and the file lacks it: there is something to copy.
    RESOLVED = "resolved"
    #: No manifest resolved this recording, so there is nothing to write.
    UNRESOLVED = "unresolved"
    #: Manifests disagree about it, so neither answer is written.
    DISPUTED = "disputed"


class Genre(StrEnum):
    """What the genre cache says about a file, and what this run does about it."""

    #: The file carries a genre that is someone else's: no ``deadwax_genres``,
    #: or a genre tag that no longer equals it. Never rewritten (#239).
    TAGGED = "tagged"
    #: The genre is deadwax's and already today's values.
    CURRENT = "current"
    #: The genre is deadwax's and today's choice is empty or unknown, so it
    #: is kept: a refresh never blanks a tag (#241). Counted, because a tag
    #: whose choice was cleared from the cache may be one to clear by hand.
    UNCHOSEN = "unchosen"
    #: The genre is deadwax's and today's values differ: rewritten under
    #: ``--refresh-genres``, counted otherwise.
    STALE = "stale"
    #: As :attr:`STALE`, but the refresh is held for the whole run, because
    #: the cache holds no export's names and would replace Spotify's with
    #: MusicBrainz's (#241). Never rewritten.
    HELD = "held"
    #: No ``deadwax_genres``, and the tag is what the old rule yields and
    #: today's values too: under ``--refresh-genres`` it gains the field (#240).
    CLAIMED = "claimed"
    #: No ``deadwax_genres``, and the old rule cannot judge the tag: no
    #: recording MBID, or nothing cached for it. Never rewritten (#240).
    CANNOT_TELL = "cannot-tell"
    #: A kept Spotify export lists names for the file's ISRC, and they are written.
    EXPORT = "spotify-export"
    #: The recording's own genres are written.
    RECORDING = "recording"
    #: Its credited artists' are written, the recording having none that rank first.
    ARTIST = "artist"
    #: The key is derived rather than an ISRC, neither the file nor any
    #: manifest says which recording this is, and no other song of its
    #: artists' has genres to lend it.
    NO_MBID = "no-mbid"
    #: The key is an ISRC no export lists, and no recording MBID is known.
    UNEXPORTED = "unexported"
    #: Fetched, and neither the recording nor its artists list a genre at all.
    NONE_QUALIFIED = "none-qualified"
    #: The recording is known, but ``resolve --genres`` has not fetched it yet.
    UNFETCHED = "unfetched"
    #: The file's own MBID is in no manifest, so ``resolve --genres``, which
    #: reads the manifests, will never fetch it: an archived playlist's track,
    #: or an MBID another tagger wrote.
    UNLISTED = "unlisted"


#: What :meth:`Audit._genre` makes of a file: its kind, the values this run
#: writes, the tag's values as they stand, and what a refresh would make them.
type Judged = tuple[Genre | None, tuple[str, ...], tuple[str, ...], tuple[str, ...]]


class Gain(StrEnum):
    """What the meter says about a file, and what this run does about it."""

    #: The file carries a gain already. Never measured again.
    TAGGED = "tagged"
    #: Measured, and a gain is written.
    MEASURED = "measured"
    #: Nothing passed the meter's gate, so no gain is written.
    SILENT = "silent"
    #: ffmpeg could not measure it. Left without a gain.
    UNMEASURED = "unmeasured"


@dataclass(frozen=True)
class Outcome:
    """One file, and what this run did or would do about it."""

    path: Path
    status: Status
    #: Fields the file lacks, whether or not this run filled them in.
    missing: tuple[str, ...] = ()
    #: Fields actually written. Empty on a dry run, by construction.
    written: tuple[str, ...] = ()
    reason: str = ""
    #: ``None`` when the run was given no manifests, or never read the tags.
    mbid: Mbid | None = None
    #: ``None`` when the run was given no genre cache, or never read the tags.
    genre: Genre | None = None
    #: The genres this run writes or would write. Empty unless there are some.
    genres: tuple[str, ...] = ()
    #: A genre tag deadwax wrote, as it stands: the values ``genres`` replace
    #: under a refresh, or that one keeps.
    previous: tuple[str, ...] = ()
    #: What a refresh would make a stale tag, whether or not this run refreshes.
    today: tuple[str, ...] = ()
    #: ``None`` when the run measures no loudness, or never read the tags.
    gain: Gain | None = None
    #: What the meter said, when it said anything.
    measured: loudness.Loudness | None = None
    #: Why the meter could not measure this file.
    unmeasured: str = ""

    @property
    def lacks_source(self) -> bool:
        return tagging.SOURCE_FIELD in self.missing


@dataclass(frozen=True)
class Summary:
    """What a run found, and what it left alone."""

    outcomes: tuple[Outcome, ...] = ()
    #: Set when fingerprints could not be computed at all, and why. The run is
    #: then degraded rather than wrong: keys are still backfilled.
    without_fingerprints: str | None = None
    #: The same, for loudness: set when ffmpeg could not be run at all.
    without_loudness: str | None = None
    #: Why a refresh rewrote no tag this run, when it was held.
    held: str = ""

    def of(self, status: Status) -> tuple[Outcome, ...]:
        return tuple(outcome for outcome in self.outcomes if outcome.status is status)

    def of_mbid(self, mbid: Mbid) -> tuple[Outcome, ...]:
        return tuple(outcome for outcome in self.outcomes if outcome.mbid is mbid)

    def of_genre(self, genre: Genre) -> tuple[Outcome, ...]:
        return tuple(outcome for outcome in self.outcomes if outcome.genre is genre)

    def of_gain(self, gain: Gain) -> tuple[Outcome, ...]:
        return tuple(outcome for outcome in self.outcomes if outcome.gain is gain)

    @property
    def lacking_source(self) -> tuple[Outcome, ...]:
        """Files with no provenance tag. Reported, never filled in."""
        return tuple(outcome for outcome in self.outcomes if outcome.lacks_source)

    @property
    def changed(self) -> bool:
        return any(outcome.written for outcome in self.outcomes)


class Audit:
    """One pass over a library: read every file, fill in what can be derived."""

    def __init__(
        self,
        *,
        write: bool = False,
        fingerprinter: Runner | None = None,
        recordings: Recordings | None = None,
        genres: GenreLookup | None = None,
        meter: Runner | None = None,
        refresh: bool = False,
        journal: Path | None = None,
        old_rule: OldRule | None = None,
        held: str = "",
    ) -> None:
        """``journal`` is where a refresh appends each file's old values before it
        rewrites them; a refresh with nowhere to record them rewrites nothing.
        Without ``old_rule`` a tag with no ``deadwax_genres`` is someone else's.
        ``held`` is why no stale tag may be rewritten this run, if one may not."""
        self._write = write
        self._refresh = refresh
        self._held = held
        self._journal = journal
        self._fingerprinter = fingerprinter
        self._meter = meter
        self._unmetered: str | None = None
        self._recordings = recordings
        self._genres = genres
        self._old_rule = old_rule
        self._listed = None if recordings is None else _listed(recordings)
        self._unavailable: str | None = None

    def run(self, root: Path) -> Summary:
        """Walk ``root``. One bad file is that file's problem, never the run's."""
        outcomes = [self._consider(path) for path in layout.audio_files(root)]
        return Summary(tuple(outcomes), self._unavailable, self._unmetered, self._held)

    def file(self, path: Path) -> Summary:
        """One file, exactly as :meth:`run` treats each, and nothing else read (#75).

        What ``acquire --watch`` tags a landed song with: a walk of the whole
        library per song is twelve thousand files to finish one.
        """
        return Summary((self._consider(path),), self._unavailable, self._unmetered, self._held)

    def _consider(self, path: Path) -> Outcome:
        key = layout.key_of(path)
        if key is None:
            return Outcome(path, Status.UNIDENTIFIED, reason=NO_KEY_IN_NAME)
        present = tagging.read_fields(path, AUDITED)
        if present is None:
            return Outcome(path, Status.FAILED, reason=UNREADABLE)
        missing = tuple(field for field in AUDITED if field not in present)
        mbid = self._mbid(key, present)
        genre, genres, previous, today = self._genre(path, key, present)
        unmeasured = self._meter is not None and tagging.GAIN_FIELD in missing
        found = Outcome(
            path,
            Status.PLANNED,
            missing=missing,
            mbid=mbid,
            genre=genre,
            genres=genres,
            previous=previous,
            today=today,
            gain=Gain.TAGGED if self._meter is not None and not unmeasured else None,
        )
        if (
            mbid is not Mbid.RESOLVED
            and not genres
            and not unmeasured
            and not any(field in missing for field in DERIVABLE)
        ):
            # Everything that can be written is already there, so the audio is
            # not touched. This is the path nine files in ten take on a second run.
            return replace(found, status=Status.COMPLETE)
        if unmeasured:
            found = self._measure(found)
        if not self._write:
            return found
        return self._backfill(found, key)

    def _mbid(self, key: str, present: dict[str, str]) -> Mbid | None:
        if self._recordings is None:
            return None
        if tagging.MBID_FIELD in present:
            return Mbid.TAGGED
        if key in self._recordings.disputed:
            return Mbid.DISPUTED
        if key in self._recordings.resolved:
            return Mbid.RESOLVED
        return Mbid.UNRESOLVED

    def _genre(self, path: Path, key: str, present: dict[str, str]) -> Judged:
        """What the cache says about this file's genres, the ones to write, the
        ones they replace, and what a refresh would make them."""
        if self._genres is None:
            return None, (), (), ()
        recording = present.get(tagging.MBID_FIELD)
        if recording is None and self._recordings is not None:
            recording = self._recordings.resolved.get(key)
        isrc = None if identity.is_local(key) else key
        if tagging.GENRE_FIELD in present:
            return self._judged(path, self._genres(recording, isrc, key), recording)
        choice = self._genres(recording, isrc, key)
        if choice is None:
            if recording is None and isrc is None:
                return Genre.NO_MBID, (), (), ()
            if recording is None:
                return Genre.UNEXPORTED, (), (), ()
            if self._listed is not None and recording.lower() not in self._listed:
                return Genre.UNLISTED, (), (), ()
            return Genre.UNFETCHED, (), (), ()
        if not choice.names:
            return Genre.NONE_QUALIFIED, (), (), ()
        return _genre_of(choice.source), choice.names, (), ()

    def _judged(self, path: Path, choice: Choice | None, recording: str | None) -> Judged:
        """Whose a file's genre tag is, and what a refresh would make of it (#239)."""
        record = tagging.read_genre_record(path)
        if record is None:
            return Genre.TAGGED, (), (), ()
        tag, written = record
        if not written:
            return self._unrecorded(tag, choice, recording)
        if tag != written:
            return Genre.TAGGED, (), (), ()
        if choice is None or not choice.names:
            # An empty or unknown choice never blanks a tag deadwax wrote.
            return Genre.UNCHOSEN, (), tag, ()
        if choice.names == tag:
            return Genre.CURRENT, (), (), ()
        return self._stale(tag, choice.names)

    def _unrecorded(
        self, tag: tuple[str, ...], choice: Choice | None, recording: str | None
    ) -> Judged:
        """A tag with no ``deadwax_genres``: deadwax's from before the field existed
        when it is exactly what the old rule yields for the recording (#240)."""
        if self._old_rule is None:
            return Genre.TAGGED, (), (), ()
        old = None if recording is None else self._old_rule(recording)
        if old is None:
            return Genre.CANNOT_TELL, (), (), ()
        if old != tag:
            return Genre.TAGGED, (), (), ()
        # An empty or unknown choice never blanks a tag: the file keeps what it
        # has, and is still claimed, so the old rule never judges it again.
        today = choice.names if choice is not None and choice.names else tag
        if today == tag:
            return Genre.CLAIMED, tag if self._refresh else (), (), tag
        return self._stale(tag, today)

    def _stale(self, tag: tuple[str, ...], today: tuple[str, ...]) -> Judged:
        """A tag deadwax wrote that today's values change, unless the run holds them."""
        if self._held:
            return Genre.HELD, (), tag, today
        return Genre.STALE, today if self._refresh else (), tag, today

    def _backfill(self, found: Outcome, key: str) -> Outcome:
        path, missing = found.path, found.missing
        fields: dict[str, str] = {}
        if found.mbid is Mbid.RESOLVED and self._recordings is not None:
            fields[tagging.MBID_FIELD] = self._recordings.resolved[key]
        if tagging.KEY_FIELD in missing:
            fields[tagging.KEY_FIELD] = key
        if tagging.FINGERPRINT_FIELD in missing:
            printed = self._fingerprint(path)
            if printed is not None:
                fields[tagging.FINGERPRINT_FIELD] = printed.value
        if found.gain is Gain.MEASURED and found.measured is not None:
            fields[tagging.GAIN_FIELD] = found.measured.gain
            fields[tagging.PEAK_FIELD] = found.measured.peak_ratio
        if not fields and not found.genres:
            # Only the fingerprint or the gain was missing and it could not be
            # taken. The file is no worse than it was, and the summary counts it.
            return found
        refreshing = found.genre is Genre.STALE and bool(found.genres)
        if refreshing:
            unrecorded = self._record(found, key)
            if unrecorded:
                return replace(found, status=Status.FAILED, reason=unrecorded)
        try:
            tagging.write_fields(path, fields, genres=found.genres)
        except tagging.TaggingError as exc:
            return replace(found, status=Status.FAILED, reason=str(exc))
        if refreshing:
            # As it happens, not at the end: a refresh stopped halfway has said
            # what it changed.
            logger.info(
                "%s: genre %s refreshed to %s",
                path,
                "; ".join(found.previous),
                "; ".join(found.genres),
            )
        elif found.genre is Genre.CLAIMED:
            logger.info("%s: genre %s claimed as deadwax's", path, "; ".join(found.genres))
        genres_written = (tagging.GENRE_FIELD, tagging.GENRES_WRITTEN_FIELD)
        written = (*fields, *genres_written) if found.genres else tuple(fields)
        return replace(found, status=Status.BACKFILLED, written=written)

    def _record(self, found: Outcome, key: str) -> str:
        """Append a refresh's old and new values to the journal, before the save.

        Returns why it could not, in which case the file is not rewritten: the
        journal is the one record of what a refreshed tag held.
        """
        if self._journal is None:
            return "no journal to record the old genre values in, so the tag is not refreshed"
        line = {
            "at": datetime.now(UTC).isoformat(timespec="seconds"),
            "path": str(found.path),
            "key": key,
            "old": list(found.previous),
            "new": list(found.genres),
        }
        try:
            self._journal.parent.mkdir(parents=True, exist_ok=True)
            with self._journal.open("a", encoding="utf-8") as journal:
                journal.write(json.dumps(line, ensure_ascii=False) + "\n")
        except OSError as exc:
            return (
                f"could not record the old genre values in {self._journal}, "
                f"so the tag is not refreshed: {exc}"
            )
        return ""

    def _fingerprint(self, path: Path) -> fingerprint.Fingerprint | None:
        """This file's fingerprint, or ``None`` with the reason recorded once."""
        if self._fingerprinter is None or self._unavailable is not None:
            return None
        try:
            return fingerprint.of(path, self._fingerprinter)
        except ToolUnavailableError as exc:
            # Every later file would fail identically, so this is a run-level
            # fact rather than something to record against each file in turn.
            self._unavailable = str(exc)
            return None
        except fingerprint.FingerprintError as exc:
            # This one file. A track that cannot be decoded still keeps its key.
            logger.warning("could not fingerprint %s: %s", path, exc)
            return None

    def _measure(self, found: Outcome) -> Outcome:
        """This file's loudness, or why there is none. Never a write."""
        if self._meter is None or self._unmetered is not None:
            return replace(found, gain=None)
        try:
            measured = loudness.measure(found.path, self._meter)
        except ToolUnavailableError as exc:
            # A run-level fact, as a missing fpcalc is.
            self._unmetered = str(exc)
            return replace(found, gain=None)
        except loudness.LoudnessError as exc:
            return replace(found, gain=Gain.UNMEASURED, unmeasured=str(exc))
        if measured.silent:
            return replace(found, gain=Gain.SILENT, measured=measured)
        # One line a file, as it is measured: the run that backfills a library
        # takes hours, and this is how it shows it is still going.
        logger.info(
            "%s: %.1f LUFS, peak %.1f dBFS, gain %s",
            found.path,
            measured.integrated,
            measured.peak,
            measured.gain,
        )
        return replace(found, gain=Gain.MEASURED, measured=measured)


def _genre_of(source: Source) -> Genre:
    """What the audit reports for the rung a choice came from."""
    if source is Source.EXPORT:
        return Genre.EXPORT
    return Genre.ARTIST if source.from_artist else Genre.RECORDING


def _listed(recordings: Recordings) -> frozenset[str]:
    """Every MBID some manifest names, disputed or not: what ``resolve --genres`` fetches."""
    disputed = (mbid for claims in recordings.disputed.values() for mbid in claims)
    return frozenset(mbid.lower() for mbid in (*recordings.resolved.values(), *disputed))
