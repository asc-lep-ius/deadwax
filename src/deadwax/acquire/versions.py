"""Finding the performance cuts already in the library (#51).

:mod:`deadwax.acquire.matching` now refuses a live, acoustic or session upload
for a row that names the released recording (#50). Everything downloaded before
that went through a five-second duration check and nothing else, and nothing
recorded what the chosen upload was called, so the library cannot say how many
of its files are performances without asking. Duration cannot answer it either:
8,860 of 10,826 files match their manifest to the second, and a live cut that
happens to fit is among them.

Two questions answer it, cheapest first.

**What is the audio?** AcoustID, through :mod:`deadwax.library.acoustid`, on the
fingerprint every file already carries. No request goes to YouTube, and about
seven files in ten are settled here.

**What did the upload call itself?** Only for a file AcoustID could not settle,
and only on ``--download``: one oEmbed GET for the video id the file records,
read with the same marker the search now uses. That *is* YouTube traffic, so it
is paced harder than a search -- :data:`SECONDS_BETWEEN_TITLE_LOOKUPS` apart, on
the run's one :class:`~deadwax.acquire.pacing.Pacer` -- capped per run by
``--limit``, cached so a later pass resumes rather than repeats, and stopped by
the first refusal.

Exempt, and never looked up: a row whose video a person or a playlist chose --
a pin in ``overrides.csv``, or a row fetched by the video id it carries -- and
a row that names a performance itself, which wanted one.

Nothing here writes a manifest or a library file. The output is ``versions.csv``,
a report a person reads and may cut down before ``--replace-versions`` acts on it.
"""

from __future__ import annotations

import csv
import hashlib
import json
import logging
import sqlite3
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from typing import TYPE_CHECKING, Any, Self

from deadwax.acquire import matching, routes, ytdlp
from deadwax.library import acoustid, identity, layout, tagging
from deadwax.snapshot import manifest
from deadwax.snapshot.jsonread import read_str
from deadwax.snapshot.transport import SpotifyError, SpotifyHTTPError

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Mapping, Sequence
    from pathlib import Path
    from types import TracebackType

    from deadwax.acquire.overrides import Override
    from deadwax.acquire.pacing import Pacer
    from deadwax.acquire.runner import Replacement
    from deadwax.snapshot.manifest import Track
    from deadwax.snapshot.transport import Transport

#: Nearly four times the gap a search waits, because the owner asked for these
#: to go slowly (2026-10-29) and nothing is waiting on them: a check over two
#: thousand unsettled files is a night of passes rather than an afternoon.
SECONDS_BETWEEN_TITLE_LOOKUPS = 15.0

OEMBED_URL = (
    "https://www.youtube.com/oembed?format=json&url=https://www.youtube.com/watch?v={video_id}"
)

#: What oEmbed answers for a video it will not describe: deleted (404), private
#: or not embeddable (401), or an id it does not recognise (400 -- measured,
#: for an id that never existed). A fact about the video, cached like one.
GONE_STATUSES = frozenset({400, 401, 404})

#: Ambiguous: some videos that may not be embedded answer it, and so does an
#: address YouTube has had enough of. Both readings are honoured. The run stops,
#: as for a refusal; and the video is remembered as refused, so the next pass
#: walks past it rather than spending its first request on the same answer and
#: stopping there again. A refusal of a *different* video stops that pass too.
REFUSED_STATUS = 403

#: An address told to stop, unambiguously. Nothing is remembered about the video.
BLOCKED_STATUSES = frozenset({429})

#: The tag spotDL writes the watch URL into. Read for the video id, because a
#: file spotDL fetched carries it nowhere else.
COMMENT_FIELD = "comment"

#: How often a check says how far it has got. AcoustID alone is an hour over
#: ten thousand files, and an hour of silence reads as a hang.
PROGRESS_EVERY = 500

REPORT_FIELDS = ("key", "verdict", "evidence", "video_id", "path", "title", "manifest")

logger = logging.getLogger(__name__)


class Verdict(StrEnum):
    """What the check concluded about one file."""

    #: AcoustID says the audio is the recording the manifest names.
    CONFIRMED = "confirmed"
    #: AcoustID says the audio is a recording MusicBrainz lists only on live albums.
    LIVE = "live"
    #: The upload's own title says it is a live, acoustic or session cut.
    PERFORMANCE = "performance"
    #: AcoustID could not say, and the upload's title does not say performance.
    #: Not a confirmation -- only the absence of a label.
    UNLABELLED = "unlabelled"
    #: Nothing settled it: no fingerprint, no video id, a gone video, or a title
    #: this run did not look up.
    UNKNOWN = "unknown"
    #: Somebody chose this video, or the row wants a performance.
    EXEMPT = "exempt"


#: The verdicts ``--replace-versions`` acts on.
FLAGGED = frozenset({Verdict.LIVE, Verdict.PERFORMANCE})


class LookupBlocked(Exception):
    """YouTube refused a title lookup. The run stops rather than asking again."""


class LookupRefused(LookupBlocked):
    """YouTube answered 403 for one video: the run stops, and the video is remembered."""

    def __init__(self, message: str, video_id: str) -> None:
        super().__init__(message)
        self.video_id = video_id


@dataclass(frozen=True)
class Subject:
    """One recording the library holds, and what the manifests say it is."""

    key: str
    path: Path
    track: Track
    manifest_path: Path
    #: Why the file is not to be second-guessed, or ``None``.
    exempt: str | None = None


@dataclass(frozen=True)
class Row:
    """One line of ``versions.csv``."""

    key: str
    verdict: Verdict
    evidence: str
    video_id: str
    path: str
    title: str
    manifest: str

    @property
    def flagged(self) -> bool:
        return self.verdict in FLAGGED


@dataclass(frozen=True)
class Title:
    """What oEmbed said a video is called, or that it would not say."""

    title: str | None
    author: str | None = None
    #: YouTube answered 403 for this video rather than describing it.
    refused: bool = False

    @property
    def gone(self) -> bool:
        return self.title is None and not self.refused


def subjects(
    paths: Sequence[Path],
    library_root: Path,
    pinned: Mapping[str, Override],
) -> tuple[list[Subject], list[tuple[Path, str]]]:
    """Every recording the library holds that a manifest names, once each.

    The first row naming a recording describes it, as the walk would fetch it.
    Any row naming it can exempt it: a recording one playlist took from its own
    video and another found by search was still chosen by somebody.
    """
    present = layout.index(library_root)
    found: dict[str, Subject] = {}
    failed: list[tuple[Path, str]] = []
    for path in paths:
        try:
            document = manifest.read(path)
        except manifest.ManifestError as exc:
            failed.append((path, str(exc)))
            continue
        for track in document.tracks:
            key = identity.key_for(track)
            if key is None or key not in present:
                continue
            reason = _exemption(track, key, pinned)
            held = found.get(key)
            if held is None:
                found[key] = Subject(key, present[key], track, path, reason)
            elif held.exempt is None and reason is not None:
                found[key] = Subject(key, held.path, held.track, held.manifest_path, reason)
    return list(found.values()), failed


def _exemption(track: Track, key: str, pinned: Mapping[str, Override]) -> str | None:
    if key in pinned:
        return f"pinned to {pinned[key].video_id} in overrides.csv"
    ready = routes.ready(track, key)
    if not isinstance(ready, str) and ready.video_id is not None:
        return f"the playlist named video {ready.video_id}"
    if matching.names_performance(track.title, track.album):
        return "the manifest row names a live, acoustic or session version"
    return None


class Cache:
    """What AcoustID and oEmbed answered, in SQLite, so no question is asked twice.

    Keyed by the fingerprint and by the video id, never by the file: a swapped
    file has a new fingerprint and is checked afresh, and a video's title is a
    fact about the video wherever it ended up. AcoustID's matches are stored
    rather than the verdict drawn from them, so changing how they are read
    costs no request -- except where what is read was never stored: a row from
    before #57 kept each release group's types without its title, and one with
    a live album among them is asked again, since the title can now decide it.
    """

    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(path)
        self._db.executescript(
            """
            CREATE TABLE IF NOT EXISTS acoustid (
                fingerprint_sha256 TEXT PRIMARY KEY,
                matches TEXT NOT NULL,
                fetched_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS oembed (
                video_id TEXT PRIMARY KEY,
                title TEXT,
                author TEXT,
                refused INTEGER NOT NULL,
                fetched_at TEXT NOT NULL
            );
            """
        )

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self._db.close()

    def matches(self, fingerprint: str) -> tuple[acoustid.Match, ...] | None:
        row = self._db.execute(
            "SELECT matches FROM acoustid WHERE fingerprint_sha256 = ?", (_digest(fingerprint),)
        ).fetchone()
        if row is None:
            return None
        stored = json.loads(row[0])
        if any(
            isinstance(group, list) and acoustid.LIVE_TYPE in group
            for item in stored
            for group in item["release_groups"]
        ):
            return None
        return tuple(
            acoustid.Match(
                item["recording_id"],
                item["title"],
                item["score"],
                tuple(_group(group) for group in item["release_groups"]),
            )
            for item in stored
        )

    def keep_matches(self, fingerprint: str, matches: Iterable[acoustid.Match]) -> None:
        stored = [
            {
                "recording_id": match.recording_id,
                "title": match.title,
                "score": match.score,
                "release_groups": [
                    {"title": group.title, "types": list(group.types)}
                    for group in match.release_groups
                ],
            }
            for match in matches
        ]
        with self._db:
            self._db.execute(
                "INSERT OR REPLACE INTO acoustid VALUES (?, ?, ?)",
                (_digest(fingerprint), json.dumps(stored), _now()),
            )

    def title(self, video_id: str) -> Title | None:
        row = self._db.execute(
            "SELECT title, author, refused FROM oembed WHERE video_id = ?", (video_id,)
        ).fetchone()
        return None if row is None else Title(row[0], row[1], bool(row[2]))

    def keep_title(self, video_id: str, title: Title) -> None:
        with self._db:
            self._db.execute(
                "INSERT OR REPLACE INTO oembed VALUES (?, ?, ?, ?, ?)",
                (video_id, title.title, title.author, int(title.refused), _now()),
            )


def _group(stored: list[str] | dict[str, Any]) -> acoustid.ReleaseGroup:
    """A cached release group: ``{"title", "types"}``, or before #57 the bare types."""
    if isinstance(stored, list):
        return acoustid.ReleaseGroup(None, tuple(stored))
    return acoustid.ReleaseGroup(stored["title"], tuple(stored["types"]))


def _digest(fingerprint: str) -> str:
    return hashlib.sha256(fingerprint.encode()).hexdigest()


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def default_title_pacer(
    *, sleep: Callable[[float], None] = time.sleep, clock: Callable[[], float] = time.monotonic
) -> Pacer:
    """The check's one pacer for YouTube. A seam, so tests need not really wait."""
    from deadwax.acquire.pacing import Pacer

    return Pacer(SECONDS_BETWEEN_TITLE_LOOKUPS, sleep=sleep, clock=clock)


class TitleLookup:
    """Asks YouTube's oEmbed endpoint what one video is called, one paced GET at a time."""

    def __init__(self, transport: Transport, pacer: Pacer) -> None:
        self._transport = transport
        self._pacer = pacer

    def title(self, video_id: str) -> Title:
        """The video's title and channel, or a :class:`Title` saying it is gone.

        :raises LookupRefused: YouTube answered 403 for this video.
        :raises LookupBlocked: YouTube refused this address, or could not be asked.
        """
        self._pacer.wait()
        url = OEMBED_URL.format(video_id=video_id)
        try:
            payload = self._transport.request("GET", url)
        except SpotifyHTTPError as exc:
            if exc.status == REFUSED_STATUS:
                raise LookupRefused(
                    f"YouTube answered 403 to a title lookup for {video_id}. That is either "
                    "this video refusing to be described or this address being told to stop, "
                    "so the run stopped here; the next run walks past this video",
                    video_id,
                ) from exc
            if exc.status in BLOCKED_STATUSES:
                raise LookupBlocked(
                    f"YouTube answered {exc.status} to a title lookup for {video_id}. That is "
                    "this address being told to stop, so the run stopped here"
                ) from exc
            if exc.status in GONE_STATUSES:
                return Title(None)
            raise LookupBlocked(f"a title lookup for {video_id} failed: {exc}") from exc
        except SpotifyError as exc:
            raise LookupBlocked(f"a title lookup for {video_id} failed: {exc}") from exc
        return Title(read_str(payload, "title"), read_str(payload, "author_name"))


@dataclass(frozen=True)
class Report:
    """What a check found, and why it stopped if it did."""

    rows: tuple[Row, ...]
    failed: tuple[tuple[Path, str], ...] = ()
    stopped: str | None = None
    #: Title lookups this run made, as against answers it found in the cache.
    looked_up: int = 0
    #: Files AcoustID could not settle whose title this run did not ask for:
    #: a dry run, or a spent ``--limit``.
    awaiting_title: int = 0

    def count(self, verdict: Verdict) -> int:
        return sum(1 for row in self.rows if row.verdict is verdict)


class Check:
    """One pass over the library: AcoustID for every file, titles for what it cannot settle."""

    def __init__(
        self,
        *,
        client: acoustid.Client,
        cache: Cache,
        titles: TitleLookup | None,
        limit: int,
    ) -> None:
        self._client = client
        self._cache = cache
        #: ``None`` on a dry run: no title is asked for, only read from the cache.
        self._titles = titles
        self._budget: int | None = None if limit <= 0 else limit
        self._looked_up = 0
        self._awaiting_title = 0

    def run(self, found: Sequence[Subject]) -> Report:
        rows: list[Row] = []
        stopped: str | None = None
        for done, subject in enumerate(found):
            if done and done % PROGRESS_EVERY == 0:
                logger.info("%d of %d file(s) checked", done, len(found))
            try:
                rows.append(self._check(subject))
            except (acoustid.AcoustIDError, LookupBlocked) as exc:
                # A bad key fails every lookup the same way, and a refusal is a
                # reason to stop asking. Everything answered so far is cached.
                stopped = str(exc)
                break
        return Report(
            tuple(rows),
            stopped=stopped,
            looked_up=self._looked_up,
            awaiting_title=self._awaiting_title,
        )

    def _check(self, subject: Subject) -> Row:
        if subject.exempt is not None:
            return _row(subject, Verdict.EXEMPT, subject.exempt, "")
        fields = (tagging.FINGERPRINT_FIELD, tagging.MBID_FIELD, tagging.VIDEO_ID_FIELD)
        read = tagging.read_fields_and_length(subject.path, (*fields, COMMENT_FIELD))
        if read is None:
            return _row(subject, Verdict.UNKNOWN, "the file cannot be read", "")
        tags, length = read
        video_id = _video_id(tags)
        heard = self._heard(subject, tags, length)
        if heard.kind is acoustid.Kind.CONFIRMED:
            return _row(subject, Verdict.CONFIRMED, heard.evidence, video_id)
        if heard.kind is acoustid.Kind.LIVE:
            return _row(subject, Verdict.LIVE, heard.evidence, video_id)
        if not video_id:
            return _row(subject, Verdict.UNKNOWN, f"{heard.evidence}; no video id on file", "")
        title = self._title(video_id)
        if title is None:
            self._awaiting_title += 1
            return _row(
                subject,
                Verdict.UNKNOWN,
                f"{heard.evidence}; title not looked up (pass --download, or a later pass)",
                video_id,
            )
        if title.refused:
            return _row(
                subject,
                Verdict.UNKNOWN,
                f"{heard.evidence}; YouTube refused to describe the video (403)",
                video_id,
            )
        if title.gone:
            return _row(
                subject,
                Verdict.UNKNOWN,
                f"{heard.evidence}; YouTube no longer describes the video",
                video_id,
            )
        said = f"{title.title!r} by {title.author or 'an unnamed channel'}"
        upload = ytdlp.Candidate(video_id, title.title, uploader=title.author)
        if matching.is_performance(upload, subject.track.title):
            return _row(subject, Verdict.PERFORMANCE, f"the upload is {said}", video_id)
        return _row(
            subject, Verdict.UNLABELLED, f"{heard.evidence}; the upload is {said}", video_id
        )

    def _heard(
        self, subject: Subject, tags: Mapping[str, str], length: float | None
    ) -> acoustid.AudioVerdict:
        printed = tags.get(tagging.FINGERPRINT_FIELD)
        if not printed or length is None:
            return acoustid.AudioVerdict(acoustid.Kind.UNKNOWN, "no fingerprint on file")
        matches = self._cache.matches(printed)
        if matches is None:
            matches = self._client.lookup(printed, round(length))
            self._cache.keep_matches(printed, matches)
        mbid = tags.get(tagging.MBID_FIELD) or subject.track.musicbrainz_recording_id
        return acoustid.classify(
            matches, mbid=mbid, title=subject.track.title, album=subject.track.album
        )

    def _title(self, video_id: str) -> Title | None:
        cached = self._cache.title(video_id)
        if cached is not None or self._titles is None or self._budget == 0:
            return cached
        if self._budget is not None:
            self._budget -= 1
        self._looked_up += 1
        try:
            found = self._titles.title(video_id)
        except LookupRefused:
            self._cache.keep_title(video_id, Title(None, refused=True))
            raise
        self._cache.keep_title(video_id, found)
        return found


def _video_id(tags: Mapping[str, str]) -> str:
    """The video a file came from: deadwax's own tag, or the URL spotDL leaves."""
    for raw in (tags.get(tagging.VIDEO_ID_FIELD), tags.get(COMMENT_FIELD)):
        if raw and (video_id := ytdlp.parse_video_id(raw)) is not None:
            return video_id
    return ""


def _row(subject: Subject, verdict: Verdict, evidence: str, video_id: str) -> Row:
    return Row(
        key=subject.key,
        verdict=verdict,
        evidence=evidence,
        video_id=video_id,
        path=str(subject.path),
        title=subject.track.describe(),
        manifest=str(subject.manifest_path),
    )


def save(path: Path, rows: Sequence[Row]) -> None:
    """Write the report, flagged rows first, so the ones to read are at the top."""
    ordered = sorted(rows, key=lambda row: (not row.flagged, row.verdict, row.title))
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=REPORT_FIELDS)
        writer.writeheader()
        for row in ordered:
            writer.writerow(
                {
                    "key": row.key,
                    "verdict": row.verdict.value,
                    "evidence": row.evidence,
                    "video_id": row.video_id,
                    "path": row.path,
                    "title": row.title,
                    "manifest": row.manifest,
                }
            )


def flagged(path: Path) -> list[Row]:
    """The rows of a report ``--replace-versions`` acts on: the flagged ones still in it.

    A row a person deleted from the file is a file they decided to keep.
    """
    with path.open(newline="", encoding="utf-8") as handle:
        rows = list(csv.DictReader(handle))
    found: list[Row] = []
    for raw in rows:
        try:
            verdict = Verdict(raw.get("verdict", ""))
        except ValueError:
            logger.warning("%s: ignoring a row with no verdict this knows: %r", path, raw)
            continue
        key = identity.normalise(raw.get("key", ""))
        if verdict not in FLAGGED or key is None:
            continue
        found.append(
            Row(
                key=key,
                verdict=verdict,
                evidence=raw.get("evidence", ""),
                video_id=ytdlp.parse_video_id(raw.get("video_id", "")) or "",
                path=raw.get("path", ""),
                title=raw.get("title", ""),
                manifest=raw.get("manifest", ""),
            )
        )
    return found


def replacements(
    rows: Sequence[Row], paths: Sequence[Path], library_root: Path
) -> tuple[list[Replacement], list[str]]:
    """What ``--replace-versions`` fetches for each flagged row, and the rows it cannot.

    The manifest row and the library path are read again rather than taken from
    the report: the report is a file a person edits, and the library may have
    moved on since it was written. A recording no manifest names any more, or
    the library no longer holds, has nothing to be swapped.
    """
    from deadwax.acquire.runner import Replacement

    wanted = {row.key: row for row in rows}
    present = layout.index(library_root)
    found: dict[str, Replacement] = {}
    for path in paths:
        try:
            document = manifest.read(path)
        except manifest.ManifestError:
            continue
        for track in document.tracks:
            key = identity.key_for(track)
            if key is None or key not in wanted or key in found or key not in present:
                continue
            found[key] = Replacement(track, path, present[key], wanted[key].video_id or None)
    missing = [
        f"{row.title or row.key}: no manifest names it or the library no longer holds it"
        for key, row in wanted.items()
        if key not in found
    ]
    return list(found.values()), missing
