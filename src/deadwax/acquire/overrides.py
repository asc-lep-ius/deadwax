"""The two CSVs: what could not be matched, and what a human decided instead.

Automatic matching gets roughly nine tracks in ten. The tenth is not a bug to
be fixed with a better heuristic — it is a cover, a re-recording, a regional
release or something genuinely absent from YouTube Music — and the only thing
that resolves it is a person looking. These two files are that conversation.

``unmatched.csv`` is the run's report: every track it could not place, with the
reason it could not. It is rewritten each run, and it has a ``youtube_id``
column that starts empty. Filling one in is the whole of the manual interface.

``overrides.csv`` is where a filled-in id *goes*. It has to be a different file,
because the report is regenerated and the decision must not be: a track fixed by
hand drops out of the report on the very next run, and an answer that only
survives until it works would be no answer at all. So every run files the
annotations before it does anything else, and from then on the id is used
without searching — for this playlist, for any other playlist the recording
appears in, and for a library rebuilt from scratch years later.

Keyed by the recording, never by video id. The id is an attribute of one
acquisition and they die constantly — takedowns, region blocks, deleted
channels. The recording is what the decision is *about*.

That key is whichever tier identifies the recording: an ISRC where one exists,
and the locally-minted key from :mod:`deadwax.library.identity` where none does.
The column is called ``isrc`` because that is what this file has always called
it and the committed one is not worth rewriting over a name, but a remix with
no ISRC is exactly the kind of track that needs a hand-picked id, and refusing
to hold one would leave the manual path closed to the tracks that need it most.

Neither file is rewritten when it would not change, so an idle run leaves both
byte-identical and a diff means something happened.
"""

from __future__ import annotations

import csv
import io
import logging
import os
import stat
import tempfile
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING

from deadwax.acquire.ytdlp import parse_video_id
from deadwax.library import identity

if TYPE_CHECKING:
    from collections.abc import Container, Iterable, Mapping, Sequence

#: Matches a manifest: these are files meant to be read, edited and committed.
NEW_FILE_MODE = 0o644

OVERRIDE_FIELDS = ("isrc", "youtube_id", "title")
UNMATCHED_FIELDS = (
    "isrc",
    "youtube_id",
    "tried",
    "gone",
    "age_gated",
    "no_match",
    "reason",
    "title",
    "artists",
    "album",
    "manifest",
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Override:
    """One recording a person pinned to one video."""

    #: The recording's key, either tier. Named for the column it is read from.
    isrc: str
    video_id: str
    #: Carried purely so the file is readable by the person who wrote it.
    title: str = ""


@dataclass(frozen=True)
class Unmatched:
    """One row of the report: a track, and why this run could not place it.

    The two video-id fields are deliberately separate, and keeping them so is
    the whole of #20. A run writing what it *tried* into the column it later
    reads as what a person *chose* means deadwax files its own failures as
    decisions: the track is pinned to the id that just failed, never searched
    again, and a handful of those in a row stops the run at the circuit
    breaker. One column cannot be both an output and an input.
    """

    isrc: str
    reason: str
    title: str = ""
    artists: str = ""
    album: str = ""
    manifest: str = ""
    #: The id this run attempted. Output only: written to ``tried``, and never
    #: read back as intent by anything.
    tried: str = ""
    #: A video id this run found permanently gone -- deleted, private, or
    #: members-only. Written and read back by the run itself, which is why it is
    #: a column of its own rather than a value in ``tried``: it records a fact
    #: YouTube stated about one id, not a decision about the recording, and it
    #: is only ever acted on when the id about to be fetched is that same id.
    #: A person pinning a different id in ``youtube_id`` therefore overrides it
    #: without having to clear anything.
    gone: str = ""
    #: A video id YouTube would not serve because of its rating, recorded only
    #: when this run had no cookie jar to offer. Deliberately a column of its
    #: own rather than a value in ``gone``: a takedown does not heal and a
    #: rating does, the moment there is a signed-in session. Read back only
    #: while there is still no cookie file, so configuring one is the whole of
    #: the way back in -- nothing to clear, no flag to remember.
    #:
    #: A populated cell is not necessarily this run's verdict: it is carried
    #: across rewrites, so after a run *with* a jar it still holds what the
    #: jar-less runs found. That is inert while a jar exists, and the right
    #: state again if the jar is taken away.
    age_gated: str = ""
    #: Set when a search completed and returned nothing usable for this
    #: recording -- no results at all, or none within the duration tolerance.
    #: Read back the same way ``gone`` is, and for the same reason: the answer
    #: is deterministic, so asking again every pass buys nothing. Unlike a
    #: takedown it can stop being true when somebody uploads a better copy,
    #: which is what ``--retry-unmatched`` is for.
    no_match: str = ""
    #: What a person wrote into the ``youtube_id`` column. Input only, and the
    #: only thing :func:`annotated` will ever act on.
    annotation: str = ""


def load_overrides(path: Path) -> dict[str, Override]:
    """Every pinned recording, by key. A missing file is simply no overrides."""
    found: dict[str, Override] = {}
    for row in _rows(path):
        override = _override_from(row)
        if override is not None:
            found[override.isrc] = override
    return found


def _override_from(row: Mapping[str, str]) -> Override | None:
    isrc = identity.normalise(row.get("isrc", ""))
    video_id = parse_video_id(row.get("youtube_id", ""))
    if isrc is None or video_id is None:
        logger.warning(
            "ignoring an override row that names no recording key and video id: %r", dict(row)
        )
        return None
    return Override(isrc, video_id, row.get("title", ""))


def annotated(path: Path) -> dict[str, Override]:
    """The rows of ``unmatched.csv`` somebody has filled a video id into.

    A row left alone is not an annotation, and a row filled in with something
    that is not a video id is reported rather than pinned — the value ends up in
    an argv, and a typo that reached one would be found the hard way.
    """
    found: dict[str, Override] = {}
    for row in _rows(path):
        raw = row.get("youtube_id", "").strip()
        if not raw:
            continue
        isrc = identity.normalise(row.get("isrc", ""))
        video_id = parse_video_id(raw)
        if isrc is None or video_id is None:
            logger.warning(
                "%s: %r is not a YouTube video id or watch link; leaving that row unmatched. "
                "The value is kept in the file so it can be corrected rather than retyped.",
                path,
                raw,
            )
            continue
        found[isrc] = Override(isrc, video_id, row.get("title", ""))
    return found


def written_ids(path: Path) -> dict[str, str]:
    """Whatever is in the report's ``youtube_id`` column, by key, valid or not.

    Deliberately unvalidated, and the counterpart to :func:`annotated`. A
    refused value is somebody's typing, and the rewrite that follows a run must
    not be the thing that loses it.
    """
    found: dict[str, str] = {}
    for row in _rows(path):
        raw = row.get("youtube_id", "").strip()
        isrc = identity.normalise(row.get("isrc", ""))
        if raw and isrc is not None:
            found[isrc] = raw
    return found


def keep_annotations(rows: Sequence[Unmatched], path: Path) -> list[Unmatched]:
    """Carry each row's hand-written id across a rewrite of the report.

    A valid annotation is already in ``overrides.csv`` by the time this runs, so
    what this is really for is the invalid one: a watch link a character short
    is rejected, the track comes back unmatched, and rebuilding the row from the
    run alone would blank the column and send somebody back to YouTube to find
    a video they had already found.

    Only ever the person's column. What the run tried is rebuilt from the run.
    """
    previous = written_ids(path)
    return [replace(row, annotation=row.annotation or previous.get(row.isrc, "")) for row in rows]


def gone_ids(path: Path) -> dict[str, str]:
    """Video ids a run found permanently gone, by recording key.

    The one thing a run reads back out of its own report, and the reason it is
    a column of its own rather than a use of ``tried``. ``tried`` is an id this
    run *chose*, so reading it back would file a failure as a decision and pin
    the track to the id that just failed -- #20, exactly. This is YouTube's
    verdict on one id, and it is only ever used to skip that same id again.
    Anything else -- a fresh search, a hand-picked annotation -- is untouched,
    so the manual path out stays open without clearing anything first.
    """
    found: dict[str, str] = {}
    for row in _rows(path):
        isrc = identity.normalise(row.get("isrc", ""))
        video_id = parse_video_id(row.get("gone", ""))
        if isrc and video_id is not None:
            found[isrc] = video_id
    return found


def keep_gone_ids(rows: Sequence[Unmatched], path: Path) -> list[Unmatched]:
    """Carry each row's recorded dead id across a rewrite of the report.

    A run that skips a dead id never attempts it, so it never learns it is dead
    a second time. Without this the record would survive exactly one run and the
    id would go back to being fetched every pass.
    """
    previous = gone_ids(path)
    return [replace(row, gone=row.gone or previous.get(row.isrc, "")) for row in rows]


def age_gated_ids(path: Path) -> dict[str, str]:
    """Video ids a previous run found age-restricted, by recording key.

    Read back only by a run that still has no cookie jar, which is what makes
    this safe to act on: the record says "this id needs a signed-in client", and
    a run with one is a run for which that is no longer an answer.
    """
    found: dict[str, str] = {}
    for row in _rows(path):
        isrc = identity.normalise(row.get("isrc", ""))
        video_id = parse_video_id(row.get("age_gated", ""))
        if isrc and video_id is not None:
            found[isrc] = video_id
    return found


def keep_age_gated(rows: Sequence[Unmatched], path: Path) -> list[Unmatched]:
    """Carry each row's age-gated id across a rewrite of the report.

    A run that skips the id never attempts it, so it never learns it is rated a
    second time -- the same reason :func:`keep_gone_ids` exists.
    """
    previous = age_gated_ids(path)
    return [replace(row, age_gated=row.age_gated or previous.get(row.isrc, "")) for row in rows]


def no_match_reasons(path: Path) -> dict[str, str]:
    """Recordings a previous run searched for and found nothing usable, by key.

    Note there is no ``keep_no_match`` beside :func:`keep_gone_ids` and
    :func:`keep_age_gated`, and the asymmetry is deliberate rather than an
    omission. Those two record a fact about a video id that a later run skips
    and therefore never rediscovers, so the record has to be carried or it lasts
    one run. This mark is different: every path that writes a row for such a
    track sets it again -- the skip in ``_skip_if_searched`` reports
    ``no_match=True``, and a run that deliberately re-searches under
    ``--retry-unmatched`` and finds something has made the mark false anyway. A
    carry-over here was unreachable in every path, and an untested line that
    cannot run is worse than no line.

    The value is that run's reason, carried so a skipped track keeps the
    candidate list and the durations that explain it. Rebuilding the row from a
    run that deliberately did not search would replace a diagnosis with the
    word "skipped".

    Only consulted for a track that would otherwise be searched. An override or
    a manifest's own video id is a source that needs no search, so neither is
    affected, and filling in ``youtube_id`` remains the way out.
    """
    found: dict[str, str] = {}
    for row in _rows(path):
        isrc = identity.normalise(row.get("isrc", ""))
        reason = row.get("reason", "").strip()
        # A mark with no reason behind it would skip the track and explain
        # nothing, so the row reads as "not fetched" with a blank beside it.
        # Better to search again and record a real answer.
        if isrc and row.get("no_match", "").strip() and reason:
            found[isrc] = reason
    return found


def file_annotations(unmatched_path: Path, overrides_path: Path) -> dict[str, Override]:
    """Move any hand-written ids from the report into the record, and return all of them.

    Done before a run looks at a single track, and done on a dry run too. The
    most likely moment for an annotation to be lost is the run immediately after
    it was written, and a dry run is the most likely thing to be run then.

    A fresh annotation wins over an older override for the same recording: somebody
    editing the report is correcting what is on file, not restating it.
    """
    recorded = load_overrides(overrides_path)
    written = annotated(unmatched_path)
    fresh = {isrc: entry for isrc, entry in written.items() if recorded.get(isrc) != entry}
    if not fresh:
        return recorded
    merged = {**recorded, **written}
    save_overrides(overrides_path, merged.values())
    logger.info(
        "filed %d hand-picked video id(s) into %s; they will be used without searching from now on",
        len(fresh),
        overrides_path,
    )
    return merged


def save_overrides(path: Path, entries: Iterable[Override]) -> bool:
    """Write the record, sorted by key. Returns whether the file changed."""
    rows = [
        {"isrc": entry.isrc, "youtube_id": entry.video_id, "title": entry.title}
        for entry in sorted(entries, key=lambda entry: entry.isrc)
    ]
    return _write_if_changed(path, _render(OVERRIDE_FIELDS, rows))


def save_unmatched(path: Path, rows: Sequence[Unmatched]) -> bool:
    """Write the report. Returns whether the file changed."""
    rendered = [
        {
            "isrc": row.isrc,
            # Empty unless a person filled it in. A run reporting what it tried
            # here is what turned failures into permanent pins.
            "youtube_id": row.annotation,
            "tried": row.tried,
            "gone": row.gone,
            "age_gated": row.age_gated,
            "no_match": row.no_match,
            "reason": row.reason,
            "title": row.title,
            "artists": row.artists,
            "album": row.album,
            "manifest": row.manifest,
        }
        for row in sorted(rows, key=lambda row: (row.manifest, row.isrc))
    ]
    return _write_if_changed(path, _render(UNMATCHED_FIELDS, rendered))


def carried_over(path: Path, evaluated: Container[str]) -> list[Unmatched]:
    """Rows of an existing report this run never got to, so they are not lost.

    A run is capped, and a blocked run stops early. Rewriting the report with
    only what was looked at would quietly retract every verdict from every
    earlier run — which, for a library big enough to need the cap, is most of
    them.
    """
    kept: list[Unmatched] = []
    for row in _rows(path):
        isrc = identity.normalise(row.get("isrc", ""))
        if isrc is None or isrc in evaluated:
            continue
        kept.append(
            Unmatched(
                isrc=isrc,
                reason=row.get("reason", ""),
                title=row.get("title", ""),
                artists=row.get("artists", ""),
                album=row.get("album", ""),
                manifest=row.get("manifest", ""),
                tried=row.get("tried", "").strip(),
                gone=row.get("gone", "").strip(),
                age_gated=row.get("age_gated", "").strip(),
                no_match=row.get("no_match", "").strip(),
                annotation=row.get("youtube_id", "").strip(),
            )
        )
    return kept


def _rows(path: Path) -> list[dict[str, str]]:
    """Read a CSV written by this module, or hand-edited since. Never raises."""
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return []
    except OSError as exc:
        logger.warning("could not read %s: %s", path, exc)
        return []
    try:
        reader = csv.DictReader(io.StringIO(text))
        return [{key: (value or "") for key, value in row.items() if key} for row in reader]
    except csv.Error as exc:
        # A half-written or hand-mangled CSV must not take a run down with it:
        # the worst case is a track being searched for again, which is cheap.
        logger.warning("could not parse %s: %s", path, exc)
        return []


def _render(fields: Sequence[str], rows: Sequence[Mapping[str, str]]) -> str:
    buffer = io.StringIO(newline="")
    writer = csv.DictWriter(buffer, fieldnames=list(fields), lineterminator="\n")
    writer.writeheader()
    writer.writerows(rows)
    return buffer.getvalue()


def _write_if_changed(path: Path, text: str) -> bool:
    """Write atomically, and only when it would make a difference."""
    try:
        if path.read_text(encoding="utf-8") == text:
            return False
    except (OSError, UnicodeDecodeError):
        pass
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    temporary = Path(name)
    try:
        with os.fdopen(handle, "w", encoding="utf-8", newline="") as stream:
            stream.write(text)
        _relax_mode(temporary, path)
        os.replace(temporary, path)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise
    return True


def _relax_mode(temporary: Path, path: Path) -> None:
    """mkstemp creates at 0600, and these are files somebody is meant to open.

    Best effort, exactly as for a manifest: a filesystem that answers chmod with
    EPERM must not turn a write that would have succeeded into a failed run.
    """
    try:
        mode = stat.S_IMODE(path.stat().st_mode) if path.exists() else NEW_FILE_MODE
        os.chmod(temporary, mode)
    except (OSError, NotImplementedError) as exc:
        logger.debug("could not set the mode on %s: %s", temporary, exc)
