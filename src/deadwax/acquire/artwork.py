"""Filling in cover art for tracks no Spotify record ever described.

A track fetched through spotDL arrives with the release cover embedded, because
spotDL was handed a Spotify id and went and got it. A track fetched straight
from YouTube has no Spotify id to hand over -- that is the whole reason it took
the other path -- so nothing ever fetched a picture for it, and the library has
seventeen hundred files carrying no art at all.

What this fills them with is the video's thumbnail, and
:mod:`deadwax.acquire.thumbnails` is explicit that a thumbnail is not a release
cover. The file says so too: every picture written here is accompanied by
:data:`deadwax.library.tagging.ARTWORK_SOURCE_FIELD`, so nothing downstream has
to guess whether the art is the record sleeve or a frame somebody picked out of
a lyric video. That is the same reasoning that leaves the album field empty on
these tracks rather than filling it with "Singles" -- an empty field is an
honest answer and a wrong one is not, and a qualified field is honest too.

**Which tracks, and how they are found.** The row lives in a manifest and the
file lives in the library, so the two are joined by the recording key:
:func:`deadwax.library.identity.key_for` for the row,
:func:`deadwax.library.layout.index` for the file. The manifest's ``spotify_id``
decides which rows are even candidates, which is the same thing
``routes.ready`` decides a download path by; the file's own
:data:`~deadwax.library.tagging.SOURCE_FIELD` is then checked as well, so a row
whose audio actually came from spotDL is left alone whatever the manifest says.
The video is the one the file records it came from, when it records one; files
fetched before that was recorded fall back to the override and the manifest.

**This module makes no audio requests.** It cannot download a track, cannot
create one, and skips every key the library does not already hold. A blocked
artwork run therefore costs nothing but artwork, which is the point of it being
separable from the audio path at all.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from enum import StrEnum
from typing import TYPE_CHECKING

from deadwax.acquire import pacing, thumbnails, ytdlp
from deadwax.library import identity, layout, tagging
from deadwax.snapshot import manifest
from deadwax.snapshot.manifest import SOURCE_YOUTUBE, ManifestError

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence
    from pathlib import Path

    from deadwax.acquire.overrides import Override
    from deadwax.snapshot.manifest import Track

#: The sources whose files took the direct path and so arrived with no release
#: cover: a video a playlist named or a person picked, and one a search chose.
DIRECTLY_FETCHED = (SOURCE_YOUTUBE, tagging.SOURCE_FROM_SEARCH)

logger = logging.getLogger(__name__)


def default_pacer() -> pacing.Pacer:
    """This run's one pacer. A seam, so tests need not really wait.

    The same gap and the same burst ceiling the audio path uses, deliberately:
    ``i.ytimg.com`` is a lighter path than the watch endpoints, but it is the
    same company's infrastructure and the same address asking, and the failure
    being guarded against was never about which host answered.
    """
    return pacing.Pacer()


class Status(StrEnum):
    """What became of one track's artwork this run."""

    FILLED = "filled"
    PLANNED = "planned"
    PRESENT = "present"
    ABSENT = "absent"
    UNHELD = "unheld"
    FAILED = "failed"
    CAPPED = "capped"


@dataclass(frozen=True)
class Outcome:
    """One track's artwork, and what this run did about it."""

    track: Track
    manifest_path: Path
    status: Status
    reason: str = ""
    file: Path | None = None

    def describe(self) -> str:
        title = self.track.title or "untitled"
        artists = ", ".join(self.track.artists) or "unknown artist"
        detail = f" — {self.reason}" if self.reason else ""
        return f"{self.track.position}. {title} — {artists}{detail}"


@dataclass(frozen=True)
class Summary:
    """Everything one artwork run decided, and why it stopped if it did."""

    outcomes: tuple[Outcome, ...] = ()
    failed_manifests: tuple[tuple[Path, str], ...] = ()
    stopped: str | None = None
    considered: int = field(default=0)

    def of(self, status: Status) -> tuple[Outcome, ...]:
        return tuple(outcome for outcome in self.outcomes if outcome.status is status)


class Backfill:
    """One artwork run: a library, a fetcher, a budget, and manifests to walk."""

    def __init__(
        self,
        *,
        library_root: Path,
        fetcher: thumbnails.Fetcher,
        limit: int,
        pinned: Mapping[str, Override] | None = None,
        pacer: pacing.Pacer | None = None,
        write: bool = False,
    ) -> None:
        self._library_root = library_root
        self._fetcher = fetcher
        #: Hand-picked video ids, by recording key. They outrank the manifest
        #: for the same reason they do in ``runner._choose``: an override is
        #: the later and more specific decision, and it is what somebody wrote
        #: down when the video the manifest named turned out to be gone. Taking
        #: the manifest's id here would fetch the *dead* video's thumbnail --
        #: which ``i.ytimg.com`` still serves -- and write a real picture of
        #: the wrong upload onto the file, tagged as though it belonged.
        self._pinned = pinned or {}
        self._pacer = pacer or default_pacer()
        self._write = write
        #: ``None`` is "no cap", which the operator has to ask for explicitly.
        self._budget: int | None = None if limit <= 0 else limit
        self._present = layout.index(library_root)
        #: Keys already handled this run. One recording can appear in a dozen
        #: playlists, and fetching its thumbnail a dozen times would spend the
        #: cap on work already done.
        self._seen: set[str] = set()

    def run(self, paths: Sequence[Path]) -> Summary:
        """Walk every manifest, stopping the moment YouTube says stop."""
        outcomes: list[Outcome] = []
        failed: list[tuple[Path, str]] = []
        stopped: str | None = None
        considered = 0
        for path in paths:
            try:
                document = manifest.read(path)
            except ManifestError as exc:
                failed.append((path, str(exc)))
                continue
            for track in document.tracks:
                if not _candidate(track):
                    continue
                considered += 1
                try:
                    outcome = self._consider(track, path)
                except thumbnails.Blocked as exc:
                    stopped = str(exc)
                    # Counted rather than dropped. It was considered, so
                    # leaving it in no bucket makes the report's own numbers
                    # disagree with each other under a stop message, which is
                    # the one moment an operator is reading them closely.
                    outcomes.append(Outcome(track, path, Status.CAPPED, "the run stopped here"))
                    break
                if outcome is not None:
                    outcomes.append(outcome)
            if stopped is not None:
                break
        return Summary(tuple(outcomes), tuple(failed), stopped, considered)

    def _consider(self, track: Track, path: Path) -> Outcome | None:
        """Decide what this track's artwork needs, cheapest check first.

        ``None`` means the row is not this run's business and should not swell
        the report -- a duplicate of a key already handled, most often.
        """
        key = identity.key_for(track)
        if key is None:
            return None
        if key in self._seen:
            return None
        held = self._present.get(key)
        if held is None:
            self._seen.add(key)
            return Outcome(
                track,
                path,
                Status.UNHELD,
                "the library holds no file for this track yet, so there is nothing to embed "
                "art into. Run 'deadwax acquire --download' first",
            )
        self._seen.add(key)
        fields = tagging.read_fields(held, (tagging.SOURCE_FIELD, tagging.VIDEO_ID_FIELD))
        if fields is None:
            return Outcome(track, path, Status.FAILED, f"{held} could not be read", held)
        source = fields.get(tagging.SOURCE_FIELD)
        if source not in DIRECTLY_FETCHED:
            # spotDL's file, and spotDL's art. A manifest row that disagrees
            # with the file is the file's word against a guess.
            return None
        if tagging.has_artwork(held):
            return Outcome(track, path, Status.PRESENT, file=held)
        raw = self._video_for(key, track, fields)
        if raw is None:
            reason = (
                "a search chose this file's video and the file does not record which, so "
                "there is no telling whose thumbnail belongs on it"
                if source == tagging.SOURCE_FROM_SEARCH
                else "the file came from YouTube but neither the manifest row nor the "
                "overrides carry a video id, so there is nothing to fetch a thumbnail from"
            )
            return Outcome(track, path, Status.FAILED, reason, held)
        # Parsed rather than trusted, as every other consumer of this column
        # does: a manifest is meant to be hand-editable, and somebody pasting a
        # watch URL here would otherwise produce a nonsense CDN path, a 404 and
        # a silent "no thumbnail" that says nothing about the real cause.
        video_id = ytdlp.parse_video_id(raw)
        if video_id is None:
            return Outcome(
                track,
                path,
                Status.FAILED,
                f"{raw!r} is not a YouTube video id, and is not a URL carrying one, so no "
                "thumbnail could be fetched for it",
                held,
            )
        if self._budget == 0:
            return Outcome(track, path, Status.CAPPED, "the run's cap is spent", held)
        if self._budget is not None:
            self._budget -= 1
        if not self._write:
            return Outcome(track, path, Status.PLANNED, f"would fetch {video_id}", held)
        return self._fill(track, path, held, video_id)

    def _video_for(self, key: str, track: Track, fields: Mapping[str, str]) -> str | None:
        """The video this file's audio came from, as nearly as the run can know it.

        The file's own record outranks everything, because it is the video the
        audio was actually taken from. A file fetched before that was recorded
        falls back to the override and then the manifest. A file a search chose
        has no fallback: neither names the video the search picked, and an
        override written since names some other upload.
        """
        recorded = fields.get(tagging.VIDEO_ID_FIELD)
        if recorded:
            return recorded
        if fields.get(tagging.SOURCE_FIELD) == tagging.SOURCE_FROM_SEARCH:
            return None
        override = self._pinned.get(key)
        return override.video_id if override is not None else track.youtube_id

    def _fill(self, track: Track, path: Path, held: Path, video_id: str) -> Outcome:
        """Fetch one thumbnail and embed it.

        :raises thumbnails.Blocked: propagated, because nothing below this call
            should carry on asking once YouTube has refused.
        """
        status, reason = embed(held, video_id, fetcher=self._fetcher, pacer=self._pacer)
        if status is Status.FILLED:
            logger.info("%s: %s (%s)", identity.key_for(track), held.name, reason)
        return Outcome(track, path, status, reason, held)


def wants_art(held: Path) -> bool | None:
    """Whether this file took the direct path and carries no picture yet.

    ``None`` when its tags cannot be read. A spotDL file is never wanting:
    spotDL's art is the release's, and the file's word outranks the manifest's.
    """
    fields = tagging.read_fields(held, (tagging.SOURCE_FIELD,))
    if fields is None:
        return None
    if fields.get(tagging.SOURCE_FIELD) not in DIRECTLY_FETCHED:
        return False
    return not tagging.has_artwork(held)


def embed(
    held: Path, video_id: str, *, fetcher: thumbnails.Fetcher, pacer: pacing.Pacer
) -> tuple[Status, str]:
    """Fetch one video's thumbnail, counted by ``pacer``, and embed it in ``held``.

    Returns :attr:`Status.FILLED` with what was embedded, or :attr:`Status.ABSENT`
    or :attr:`Status.FAILED` with why nothing was. The one request is the
    shared pacer's like every other, so ``acquire --watch`` asking for art
    between two videos is still one budget (#75).

    :raises thumbnails.Blocked: YouTube refused this address; the caller stops.
    """
    pacer.wait()
    try:
        picture = fetcher.fetch(video_id)
    except thumbnails.Blocked:
        raise
    except thumbnails.ThumbnailError as exc:
        return Status.FAILED, str(exc)
    if picture is None:
        return Status.ABSENT, f"{video_id} has no thumbnail worth embedding"
    try:
        tagging.write_artwork(
            held, picture.data, mime=picture.mime, source=tagging.ARTWORK_FROM_VIDEO
        )
    except tagging.TaggingError as exc:
        # The audio is untouched: mutagen edits the comment in place and
        # fails before writing rather than halfway through.
        return Status.FAILED, str(exc)
    return Status.FILLED, picture.describe()


def _candidate(track: Track) -> bool:
    """Whether this row could be a directly-fetched track at all.

    Deliberately looser than ``routes.ready``, which also requires the Spotify
    id to match ``SPOTIFY_ID_PATTERN``. This is a pre-filter whose only job is
    to keep a run from opening thirteen thousand files to find seventeen
    hundred, and the file's own ``deadwax_source`` tag is what actually decides
    -- so a row this lets through wrongly is rejected one step later, at no
    cost but a tag read.

    Looser in the safe direction, and only just: a row carrying a *malformed*
    Spotify id takes the direct path -- or, with no video id either, is searched
    for and lands as ``youtube-search`` -- and so does want art, and this returns
    ``False`` for it. No manifest currently holds one.
    """
    return track.spotify_id is None
