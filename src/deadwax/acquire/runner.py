"""Walking a manifest, fetching what is missing, and stopping when told to.

This is the module the rest of the project is protected from. Everything else
in deadwax is fast, local and repeatable; acquisition is slow, remote, and run
against a party that is actively trying to prevent it. The design follows from
that asymmetry.

*Nothing here writes a manifest.* Not one byte. A YouTube block, a missing
cookie jar, an uninstalled spotDL — none of them can cost playlist state,
because playlist state is not reachable from this file. Re-read the module
table in ``CLAUDE.md``: that boundary is the point of the split.

*Stop rather than hammer.* A bot challenge ends the run where it stands. Not a
retry, not the next track — the next track would meet the same challenge, and
the cost of asking again is not a wasted request but a connection that gets
flagged for every other use it has. A video that is age-restricted or simply
gone is the opposite case and is reported like any other track that could not
be had: the service answered, and answered about that video, so the walk
carries on and the breaker is left alone.

*Every run is capped.* A full re-sync of a three-thousand-track library is the
expensive mistake here, so a run does a bounded amount of work and says how much
is left. Sequential, paced, with no option anywhere to make it otherwise.

*A request goes first.* A row the phone asked for is wanted now, not after the
bulk import a run happens to be walking, so every requested row still missing
from the library is walked before the manifests the run was given -- from every
manifest, whatever the selection says, oldest request first (#53). It is an
ordering and never a second budget: the cap, the pacer and the breakers are the
same ones, and a recording walked there is not walked again.

*A dry run touches nothing.* It is the default, and it answers "what would this
fetch?" from the manifest and the library alone — no search, no download, not
one packet. The cheapest way not to get flagged is not to ask.
"""

from __future__ import annotations

import itertools
import logging
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING

from deadwax.acquire import matching, overrides, pacing, routes, thumbnails, ytdlp
from deadwax.acquire.processes import ToolUnavailableError
from deadwax.library import fingerprint, fingerprint_index, identity, layout, tagging
from deadwax.snapshot import manifest
from deadwax.snapshot.manifest import MANIFEST_SUFFIX, ManifestError

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
    from pathlib import Path

    from deadwax.acquire.overrides import Override, Unmatched
    from deadwax.acquire.processes import Runner
    from deadwax.acquire.routes import Ready
    from deadwax.acquire.spotdl import Downloader
    from deadwax.acquire.ytdlp import AudioDownloader, Searcher
    from deadwax.snapshot.manifest import Track

#: Re-exported from :mod:`deadwax.acquire.pacing`, which owns the gap and the
#: burst ceiling together. The name stays because it is what the suite and the
#: acceptance tests already call it.
SECONDS_BETWEEN_TRACKS = pacing.SECONDS_BETWEEN_TRACKS

#: How many tracks may fail at the tool, with no evidence in between that the
#: service is still answering, before the run gives up. The enumerated block
#: phrases are the fast path and they drift; this is the backstop for a refusal
#: worded in a way nobody has seen yet.
#:
#: Deliberately generous. At five it fired constantly on things that were not
#: blocks at all: a handful of age-restricted uploads, which can never be
#: fetched without cookies and sit at a fixed place in the walk, stalled every
#: run they were reached in, and ordinary transient errors cost two passes in
#: four. A breaker that fires on bad tracks protects nothing and throws away
#: half the throughput.
CONSECUTIVE_FAILURE_LIMIT = 20

#: A ceiling on tool failures for the whole run, however they are spaced. The
#: consecutive count answers "has the service stopped talking to us"; this
#: answers "is this run achieving anything", and stops one where nothing works
#: from spending its entire cap finding that out.
TOOL_FAILURE_LIMIT = 60

GIVING_UP = (
    f"{CONSECUTIVE_FAILURE_LIMIT} tracks failed at the tool rather than at the match, with "
    "no search answering in between. A service still talking to us answers searches, so the "
    "run stopped rather than spending the rest of its cap finding out what changed."
)

SPENT = (
    f"{TOOL_FAILURE_LIMIT} tracks failed at the tool in this run. Searches were still being "
    "answered, so this is not a block, but a run failing this much is not making progress "
    "either and the rest of the cap is better spent once somebody has looked."
)

CAPPED = "this run's track cap was reached; re-run to carry on from here"

BANNED = (
    "banned in banned.csv: deleted from the phone, so it is never fetched again. Delete "
    "its row there to have it back"
)


NO_IDENTITY = (
    "the manifest has no ISRC, title or artist for this track, so there is nothing to "
    "identify it by. Give it at least a title and an artist in the manifest first."
)

NO_DURATION = (
    "the manifest has no duration for this track, and duration is the only check there is "
    "against a candidate — YouTube Music does not expose ISRCs"
)

logger = logging.getLogger(__name__)


def default_pacer() -> pacing.Pacer:
    """This run's one pacer. A seam, so tests need not really wait.

    One instance for the whole run, handed to every call site that talks to
    YouTube, because the ceiling it carries is a ceiling on the *total* and a
    per-call-site limiter would bound each kind of request and the total not at
    all.
    """
    return pacing.Pacer()


class Status(StrEnum):
    """What became of one track this run."""

    ACQUIRED = "acquired"
    #: Already in the library. Costs nothing and asks nobody.
    PRESENT = "present"
    #: A dry run would have fetched this one.
    PLANNED = "planned"
    #: Still in the manifest, but past this run's cap. The next run starts here.
    DEFERRED = "deferred"
    #: Reported in unmatched.csv, with the reason, for a human to look at.
    UNMATCHED = "unmatched"
    #: The run ended on this track. Not a verdict about the track.
    BLOCKED = "blocked"
    #: Deleted from the phone and banned in banned.csv (#55). Never fetched.
    BANNED = "banned"


@dataclass(frozen=True)
class Outcome:
    """One track, and what this run did about it."""

    track: Track
    manifest_path: Path
    status: Status
    reason: str = ""
    video_id: str | None = None
    #: Set when a tool failed, as opposed to the track simply not matching. A
    #: run of these back to back is the circuit breaker's input.
    tool_failure: bool = False
    #: Set when a search ran and returned nothing usable. Recorded so the next
    #: run need not ask the same question to get the same answer.
    no_match: bool = False
    #: A video id YouTube said is gone, recorded so the next run can skip it
    #: rather than rediscovering it. Only ever the id that actually failed.
    gone_video_id: str | None = None
    #: A video id YouTube would not serve to a signed-out client, recorded only
    #: when this run had no cookie jar. Separate from :attr:`gone_video_id`
    #: because it stops being true the moment there is a session.
    age_gated_video_id: str | None = None
    #: The file already holding this audio under another key, when there is one.
    #: The track is filed under its own key regardless; this is what the run
    #: reports so a person can decide whether two identities for one recording
    #: is the industry's doing or a bad match.
    duplicate_of: Path | None = None

    @property
    def key(self) -> str | None:
        """What this track is, for the two CSVs to file it under.

        The identity rather than the ISRC specifically: a remix with no ISRC is
        exactly the kind of track that ends up unmatched and needs a hand-picked
        video id, so keying the report by ISRC would close the manual path to
        the tracks that need it most.
        """
        return identity.key_for(self.track)


@dataclass(frozen=True)
class Replacement:
    """A file already in the library that is the wrong cut of its recording (#51).

    Fetched again as though it were missing, except that the video it came from
    is refused and the new file lands on the old one's path.
    """

    track: Track
    manifest_path: Path
    old_path: Path
    #: The upload the wrong file came from, when it is known. Never chosen again.
    refused_video_id: str | None = None


@dataclass(frozen=True)
class Requested:
    """A row somebody asked for from the phone, and the manifest holding it (#53)."""

    track: Track
    manifest_path: Path


def requested_rows(manifest_dir: Path) -> list[Requested]:
    """Every requested row in every manifest in ``manifest_dir``, oldest request first.

    Every manifest, not the run's: a request is an explicit ask, and one made
    into a playlist the selection leaves out is still one somebody is waiting
    for. The glob is not recursive, so an archived manifest is never read. Rows
    already in the library are left in; the walk finds them present for free.
    """
    found: list[Requested] = []
    for path in sorted(manifest_dir.glob(f"*{MANIFEST_SUFFIX}")):
        try:
            document = manifest.read(path)
        except ManifestError as exc:
            logger.warning("not looking in %s for requested songs: %s", path, exc)
            continue
        found.extend(Requested(track, path) for track in document.tracks if track.requested)
    # Stable, so two requests stamped the same second keep the order above.
    return sorted(found, key=lambda row: (row.track.added_at is None, row.track.added_at or ""))


@dataclass(frozen=True)
class Kept:
    """A swap that fetched the very audio it was meant to replace, and so changed nothing."""

    reason: str


@dataclass(frozen=True)
class Adopted:
    """Where a download ended up, and what it turned out to be."""

    path: Path
    #: Set when the library already held this audio under a different key.
    duplicate_of: Path | None = None


@dataclass(frozen=True)
class Summary:
    """What a run did, and what it left for the next one."""

    outcomes: tuple[Outcome, ...] = ()
    #: Manifests that could not be read. One bad file does not end a run.
    failed: tuple[tuple[Path, str], ...] = ()
    #: Set when the run ended before it ran out of tracks, and why.
    stopped: str | None = None
    #: Set instead when it was held back, not stopped: the rest is still owed.
    held: str | None = None

    def of(self, status: Status) -> tuple[Outcome, ...]:
        return tuple(outcome for outcome in self.outcomes if outcome.status is status)

    @property
    def unmatched(self) -> tuple[Outcome, ...]:
        return self.of(Status.UNMATCHED)

    @property
    def duplicated(self) -> tuple[Outcome, ...]:
        """Tracks whose audio the library already held under another key."""
        return tuple(outcome for outcome in self.outcomes if outcome.duplicate_of is not None)

    @property
    def evaluated(self) -> set[str]:
        """Recordings this run actually reached a verdict on.

        A deferred or blocked track is not one of them: nothing was learned
        about it, so nothing already on file for it may be overwritten.
        """
        verdicts = (Status.ACQUIRED, Status.PRESENT, Status.UNMATCHED)
        return {
            key
            for outcome in self.outcomes
            if outcome.status in verdicts and (key := outcome.key) is not None
        }


@dataclass(frozen=True)
class Forecast:
    """What a run expects to fetch, by route and by manifest, before it asks anybody.

    The route is what #23 is about: a manifest of tracks carrying their own video
    ids changes what a run sends YouTube, and nobody was told when one went in.
    """

    #: Tracks a search has to find first, counted by manifest stem.
    searched: Mapping[str, int]
    #: Tracks whose video id is already on file -- in the manifest, or pinned in
    #: overrides.csv -- counted by manifest stem.
    direct: Mapping[str, int]
    #: Tracks naming no source at all, which a search on their own metadata has
    #: to find (#30). Kept apart from :attr:`searched`, because every row that
    #: used to stop for having no source becomes one of these the moment the
    #: route exists, and that is worth seeing before the first search goes out.
    by_metadata: Mapping[str, int]
    #: How many of the fetches above are rows requested from the phone, which
    #: go before everything else (#53).
    requested: int = 0
    #: Recordings the manifests name that banned.csv bans (#55): never fetched.
    banned: int = 0

    @property
    def fetches(self) -> int:
        counts = (self.searched, self.by_metadata, self.direct)
        return sum(sum(route.values()) for route in counts)


class Acquisition:
    """One run: a library, two tools, a budget, and manifests to walk."""

    def __init__(
        self,
        *,
        library_root: Path,
        searcher: Searcher,
        downloader: Downloader,
        audio: AudioDownloader,
        pinned: Mapping[str, Override],
        limit: int,
        gone: Mapping[str, str] | None = None,
        age_gated: Mapping[str, str] | None = None,
        no_match: Mapping[str, str] | None = None,
        retry_unmatched: bool = False,
        cookies_configured: bool = False,
        pacer: pacing.Pacer | None = None,
        download: bool = False,
        fingerprinter: Runner | None = None,
        fingerprint_cache: Path | None = None,
        artwork: thumbnails.Fetcher | None = None,
        banned: Collection[str] = (),
        landed: Callable[[Outcome, Mapping[str, Path]], str | None] | None = None,
        held: Callable[[], str | None] | None = None,
    ) -> None:
        self._library_root = library_root
        #: Asked before each track: a reason ends the run with the rest owed,
        #: which is how switching ``download`` off reaches a watch's run (#126).
        self._held = held
        self._held_by: str | None = None
        #: Called with each acquired track and the library as it now stands,
        #: before the next track is considered: how ``acquire --watch`` makes a
        #: song playable as it lands rather than when the run ends (#74). What
        #: it returns, when anything, is a refusal that ends the run (#75).
        self._landed = landed
        #: Recordings deleted from the phone (#55), by key. Never fetched, even
        #: by a manifest an older checkout still has them in.
        self._banned = frozenset(banned)
        self._searcher = searcher
        self._downloader = downloader
        self._audio = audio
        self._pinned = pinned
        #: Video ids a previous run found gone, by recording key. Consulted only
        #: against the exact id this run would otherwise fetch.
        self._gone = gone or {}
        #: Whether this run has a cookie jar to offer. The only thing that makes
        #: an age-restricted id worth asking for again, and so the only thing
        #: that decides whether a recorded one is skipped or retried.
        self._cookies_configured = cookies_configured
        #: Video ids a previous run found age-restricted, by key. Consulted only
        #: when there is still no cookie jar, and ignored entirely when the
        #: operator asks for a retry -- the same escape hatch no-match has.
        self._age_gated = {} if (retry_unmatched or cookies_configured) else (age_gated or {})
        #: Recordings a previous run searched for in vain, by key, with that
        #: run's reason. Ignored entirely when the operator asks for a retry.
        self._no_match = {} if retry_unmatched else (no_match or {})
        self._pacer = pacer or default_pacer()
        self._download = download
        #: ``None`` is "no cap", which the operator has to ask for explicitly.
        self._budget: int | None = None if limit <= 0 else limit
        self._present = layout.index(library_root)
        #: Recordings a dry run has already said it would fetch.
        self._planned: set[str] = set()
        self._failures_in_a_row = 0
        self._tool_failures = 0
        #: ``None`` disables fingerprint dedupe entirely. Key dedupe still
        #: applies, so a run without fpcalc is degraded rather than wrong.
        self._fingerprinter = fingerprinter
        #: Where the library's fingerprints are kept between runs (#58).
        self._fingerprint_cache = fingerprint_cache
        self._fingerprints: dict[str, Path] | None = None
        #: ``None`` disables artwork entirely, which is what every path that
        #: does not want image requests passes. Cleared mid-run when YouTube
        #: refuses one: a picture is never worth asking twice for after that.
        self._artwork = artwork
        #: Recordings this run is swapping rather than filling in, by key. Empty
        #: on every run but :meth:`replace`.
        self._replacing: dict[str, Replacement] = {}
        #: Recordings this run walked as requests, before any manifest. Not
        #: walked again when a manifest reaches them, whatever became of them.
        self._walked_first: set[str] = set()

    def _known_fingerprints(self) -> dict[str, Path]:
        """Every fingerprint already in the library, read from tags.

        Built once and from tags rather than by decoding audio, so asking "do I
        already have this" costs one pass over the files rather than an hour --
        and, with the index kept between runs, only over the files that changed.
        """
        if self._fingerprints is None:
            self._fingerprints = fingerprint_index.known(
                self._present.values(), self._fingerprint_cache
            )
        return self._fingerprints

    def run(self, paths: Sequence[Path], requested: Sequence[Requested] = ()) -> Summary:
        """Walk the requests, then every manifest, stopping the moment something says stop."""
        outcomes: list[Outcome] = []
        failed: list[tuple[Path, str]] = []
        stopped = self._walk_requested(requested, outcomes)
        if stopped is not None:
            return self._ended(outcomes, (), stopped)
        for path in paths:
            try:
                document = manifest.read(path)
            except ManifestError as exc:
                # One unreadable manifest is that manifest's problem; the next
                # is a different file and may well be fine.
                failed.append((path, str(exc)))
                continue
            stopped = self._walk(document.tracks, path, outcomes)
            if stopped is not None:
                break
        return self._ended(outcomes, failed, stopped)

    def _ended(
        self, outcomes: Sequence[Outcome], failed: Sequence[tuple[Path, str]], stopped: str | None
    ) -> Summary:
        if self._held_by is not None:
            return Summary(tuple(outcomes), tuple(failed), held=self._held_by)
        return Summary(tuple(outcomes), tuple(failed), stopped)

    def replace(self, replacements: Sequence[Replacement]) -> Summary:
        """Fetch each of these recordings again, over the file the library holds (#51).

        Only these, and each once: a recording two playlists share is one file.
        Everything else about the fetch -- the search, the cap, the pacer, the
        circuit breaker, a dry run -- is the ordinary one.
        """
        self._replacing = {}
        for replacement in replacements:
            key = identity.key_for(replacement.track)
            if key is not None:
                self._replacing.setdefault(key, replacement)
        outcomes: list[Outcome] = []
        stopped: str | None = None
        # A copy: a swap that lands takes its recording out of the mapping.
        for replacement in list(self._replacing.values()):
            stopped = self._walk([replacement.track], replacement.manifest_path, outcomes)
            if stopped is not None:
                break
        return Summary(tuple(outcomes), (), stopped)

    def _walk_requested(
        self, requested: Sequence[Requested], outcomes: list[Outcome]
    ) -> str | None:
        """Fetch the requested rows the library is missing, each recording once."""
        for row in requested:
            key = identity.key_for(row.track)
            if key is None or key in self._present or key in self._walked_first:
                continue
            stopped = self._walk([row.track], row.manifest_path, outcomes)
            if stopped is not None:
                return stopped
            # After the walk, which would otherwise skip it as already walked.
            self._walked_first.add(key)
        return None

    def _walk(self, tracks: Sequence[Track], path: Path, outcomes: list[Outcome]) -> str | None:
        """Fetch what this manifest is missing. Returns why the run ended, if it did."""
        for position, track in enumerate(tracks):
            if self._walked_first and identity.key_for(track) in self._walked_first:
                # Walked as a request already: fetched, or reported, once.
                continue
            if self._held is not None and (reason := self._held()) is not None:
                self._held_by = reason
                return reason
            try:
                outcome = self._consider(track, path)
            except ToolUnavailableError as exc:
                # Every later track would fail on the same missing program.
                return str(exc)
            outcomes.append(outcome)
            if outcome.status is Status.ACQUIRED and self._landed is not None:
                refused = self._landed(outcome, self._present)
                if refused is not None:
                    return refused
            if outcome.status is Status.BLOCKED:
                logger.debug("stopped inside %s at track %d", path, position)
                return outcome.reason
            if self._tripped(outcome):
                return f"{self._giving_up()} Last failure: {outcome.reason}"
        return None

    def _service_answered(self) -> None:
        """Note direct evidence that YouTube is still talking to this client.

        A search that comes back is exactly that, and it is the evidence the
        breaker was missing. Before this only a completed download reset the
        count, so a run of tracks that could not be downloaded -- age-restricted
        uploads, a dead video, a bad few minutes -- read identically to the
        service refusing us, and stopped the run every time it met one.
        """
        self._failures_in_a_row = 0

    def _tripped(self, outcome: Outcome) -> bool:
        """Whether to stop, either for a silent service or for a futile run.

        A track already in the library costs no request and proves nothing —
        and in the library this project is built to end up with, nine tracks in
        ten are exactly that. Letting those reset the count would mean the
        breaker never fires at all, since the missing tracks are scattered
        rather than adjacent. Only a request that got an answer counts.
        """
        if outcome.status is Status.ACQUIRED:
            self._service_answered()
            return False
        if not outcome.tool_failure:
            # A duration no-match is a verdict about the track, not evidence
            # about the service, and a manifest can hold a run of them.
            return False
        self._failures_in_a_row += 1
        self._tool_failures += 1
        return (
            self._failures_in_a_row >= CONSECUTIVE_FAILURE_LIMIT
            or self._tool_failures >= TOOL_FAILURE_LIMIT
        )

    def _giving_up(self) -> str:
        """Which ceiling was reached. The two mean different things to a reader."""
        return SPENT if self._tool_failures >= TOOL_FAILURE_LIMIT else GIVING_UP

    def forecast(self, paths: Sequence[Path], requested: Sequence[Requested] = ()) -> Forecast:
        """What a run over these manifests would fetch, and by which route.

        Asks nobody anything and changes nothing: the same cheap checks the walk
        makes, in the walk's order -- requests first -- stopping where the cap
        would. A recording that several manifests name is counted once, because
        once it lands the walk finds it present.
        """
        searched: dict[str, int] = {}
        direct: dict[str, int] = {}
        by_metadata: dict[str, int] = {}
        counted: set[str] = set()
        banned: set[str] = set()
        first = 0
        budget = self._budget
        asked = ((row.track, row.manifest_path, True) for row in requested)
        for track, path, is_request in itertools.chain(asked, _rows(paths)):
            if budget == 0:
                break
            ready = self._pending(track, path)
            if isinstance(ready, Outcome) and ready.status is Status.BANNED and ready.key:
                banned.add(ready.key)
            if isinstance(ready, Outcome) or ready.key in counted:
                continue
            counted.add(ready.key)
            if budget is not None:
                budget -= 1
            if is_request:
                first += 1
            if not self._needs_search(ready):
                route = direct
            elif ready.by_metadata:
                route = by_metadata
            else:
                route = searched
            route[path.stem] = route.get(path.stem, 0) + 1
        return Forecast(searched, direct, by_metadata, first, len(banned))

    def _consider(self, track: Track, path: Path) -> Outcome:
        """Decide what this track needs, cheapest check first."""
        ready = self._pending(track, path)
        if isinstance(ready, Outcome):
            return ready
        if not self._download and ready.key in self._planned:
            # A real run finds it present by now and spends nothing on it, so a
            # rehearsal of that run does not either -- as :meth:`forecast` does.
            return _outcome(track, path, Status.PLANNED)
        if self._budget == 0:
            return _outcome(track, path, Status.DEFERRED, CAPPED)
        if self._budget is not None:
            self._budget -= 1
        if not self._download:
            self._planned.add(ready.key)
            return _outcome(track, path, Status.PLANNED)
        return self._fetch(track, ready, path)

    def _pending(self, track: Track, path: Path) -> Ready | Outcome:
        """The track narrowed to an attempt, or the outcome that makes one pointless.

        Everything here is answered from the manifest, the library and what
        earlier runs wrote down. Nothing asks the network and nothing spends the
        budget, which is what lets :meth:`forecast` share it with the walk.
        """
        key = identity.key_for(track)
        if key is None:
            return _outcome(track, path, Status.UNMATCHED, NO_IDENTITY)
        if key in self._banned:
            return _outcome(track, path, Status.BANNED, BANNED)
        if key in self._present and key not in self._replacing:
            # Before anything asks the network anything. This is the check that
            # makes re-running an acquired playlist free.
            return _outcome(track, path, Status.PRESENT)
        ready = routes.ready(track, key, pinned=self._pinned.get(key) is not None)
        if isinstance(ready, str):
            return _outcome(track, path, Status.UNMATCHED, ready)
        already_gone = self._skip_if_gone(track, ready, path)
        if already_gone is not None:
            return already_gone
        rated_already = self._skip_if_age_gated(track, ready, path)
        if rated_already is not None:
            return rated_already
        searched_already = self._skip_if_searched(track, ready, path)
        if searched_already is not None:
            return searched_already
        return ready

    def _needs_search(self, ready: Ready) -> bool:
        """Whether :meth:`_choose` would have to search. Its own two shortcuts, inverted."""
        return self._pinned.get(ready.key) is None and ready.video_id is None

    def _fetch(self, track: Track, ready: Ready, path: Path) -> Outcome:
        """Choose a video for this track and download it."""
        chosen = self._choose(track, ready, path)
        if isinstance(chosen, Outcome):
            return chosen
        video_id = chosen
        if self._gone.get(ready.key) == video_id:
            # The search keeps returning the best match for the recording, and
            # the best match is allowed to be a video that has since been taken
            # down. Nothing is saved by fetching it again to be told so.
            return _outcome(
                track, path, Status.UNMATCHED, _gone_already(video_id), gone_video_id=video_id
            )
        if self._age_gated.get(ready.key) == video_id:
            # The same shape, for the same reason. A recording whose only source
            # is rated is searched again every pass on purpose -- a different
            # upload of it may not be -- but once the search has answered with
            # the id already known to need a session this run does not have,
            # there is nothing left to learn by asking for it.
            return _outcome(
                track,
                path,
                Status.UNMATCHED,
                _age_gated_already(video_id),
                age_gated_video_id=video_id,
            )

        self._pacer.wait_for_video()
        # What is in staging before the download is the only way to know which
        # file the download produced. Anything already there is somebody else's.
        before = set(layout.staged(self._library_root))
        verdict = self._fetch_audio(track, ready, video_id)
        landed = self._adopt(track, ready, before, video_id)
        if isinstance(landed, Kept):
            # Not a tool failure: the tools worked, and the answer was the same.
            return _outcome(track, path, Status.UNMATCHED, landed.reason, video_id)
        if isinstance(landed, str):
            return _outcome(track, path, Status.UNMATCHED, landed, video_id, tool_failure=True)
        if landed is not None:
            # The audio is on disk. Whatever the output said outranks nothing:
            # both tools echo titles, so a song called "Sign in to confirm"
            # reads as a challenge, and halting on one would halt on a name.
            return self._acquired(track, ready, path, video_id, landed)
        if verdict.blocked:
            return _outcome(
                track, path, Status.BLOCKED, _blocked_at(track, verdict.detail), video_id
            )
        if verdict.failure is ytdlp.Failure.UNAVAILABLE:
            # Recorded against the id, not the recording: a different upload of
            # the same track is still worth fetching. Age restriction is
            # deliberately not recorded this way -- it turns on whether there is
            # a signed-in session, so it is worth trying again once there is.
            return _outcome(
                track,
                path,
                Status.UNMATCHED,
                verdict.describe(),
                video_id,
                gone_video_id=video_id,
            )
        if verdict.failure is ytdlp.Failure.AGE_RESTRICTED and not self._cookies_configured:
            # No session to offer and none coming, so the next pass would spend a
            # slot and a pacer wait to be told this again. Recorded against the
            # id rather than the recording, like a takedown, so a different
            # upload of the same track is still worth searching up -- and in a
            # column of its own, so configuring a cookie jar is the whole of the
            # way back in.
            return _outcome(
                track,
                path,
                Status.UNMATCHED,
                verdict.describe(),
                video_id,
                age_gated_video_id=video_id,
            )
        if verdict.failure is not None and verdict.failure.answered_about_the_video:
            # Reported like any other track that cannot be had, and deliberately
            # not counted as a tool failure. The service answered, and answered
            # about this video: a run that walks past a cluster of rated or
            # deleted uploads is working, and spending the breaker on them is
            # what used to stall a run at a fixed place every time it was
            # reached.
            return _outcome(track, path, Status.UNMATCHED, verdict.describe(), video_id)
        if not verdict.ok:
            return _outcome(
                track, path, Status.UNMATCHED, verdict.describe(), video_id, tool_failure=True
            )
        reason = (
            f"{ytdlp.Failure.NOTHING_WRITTEN}: the downloader reported no error but wrote "
            f"nothing into {layout.staging_root(self._library_root)}"
        )
        return _outcome(track, path, Status.UNMATCHED, reason, video_id, tool_failure=True)

    def _skip_if_gone(self, track: Track, ready: Ready, path: Path) -> Outcome | None:
        """The outcome for a track whose only source a previous run found gone.

        Checked before the budget, because a track that is not going to be
        fetched should not spend a slot another track could have used. Only the
        ids knowable without asking anybody are compared -- an override and the
        manifest's own -- so a track that would be searched is still searched,
        and may well find a different upload of the same recording.
        """
        dead = self._gone.get(ready.key)
        if dead is None:
            return None
        pinned = self._pinned.get(ready.key)
        candidate = pinned.video_id if pinned is not None else ready.video_id
        if candidate != dead:
            return None
        return _outcome(track, path, Status.UNMATCHED, _gone_already(dead), gone_video_id=dead)

    def _skip_if_age_gated(self, track: Track, ready: Ready, path: Path) -> Outcome | None:
        """The outcome for a track whose only source needs a session this run lacks.

        Only reached when no cookie jar is configured -- :attr:`_age_gated` is
        empty otherwise -- so the question "would this work now?" has already
        been answered no before the record is consulted. Compared against the
        exact id this run would fetch, like :meth:`_skip_if_gone`, so a pinned
        id or a fresh search is untouched.
        """
        rated = self._age_gated.get(ready.key)
        if rated is None:
            return None
        pinned = self._pinned.get(ready.key)
        candidate = pinned.video_id if pinned is not None else ready.video_id
        if candidate != rated:
            return None
        return _outcome(
            track, path, Status.UNMATCHED, _age_gated_already(rated), age_gated_video_id=rated
        )

    def _skip_if_searched(self, track: Track, ready: Ready, path: Path) -> Outcome | None:
        """The outcome for a track a previous run searched for and did not find.

        Before the budget, which is the whole point: a search whose answer is
        already known should not spend a slot that an unfetched track could use.
        Only tracks that would be searched are considered -- a pinned id or the
        manifest's own is a source needing no search, and is how somebody
        overrides this without clearing anything.

        The recorded reason is reused rather than replaced, so the row keeps the
        candidate list and durations that explain the verdict.
        """
        if self._pinned.get(ready.key) is not None or ready.video_id is not None:
            return None
        reason = self._no_match.get(ready.key)
        if reason is None:
            return None
        return _outcome(track, path, Status.UNMATCHED, reason, no_match=True)

    def _choose(self, track: Track, ready: Ready, path: Path) -> str | Outcome:
        """Which video to fetch: a decision on file, the manifest's, or a search.

        An override outranks the manifest. Both are somebody's decision, but the
        override is the later one and the more specific -- it is what gets
        written when the video a manifest names has since been taken down.
        """
        pinned = self._pinned.get(ready.key)
        if pinned is not None:
            logger.info("%s: using the video id on file, without searching", ready.key)
            return pinned.video_id
        if ready.video_id is not None:
            logger.info("%s: using the video id the manifest came from", ready.key)
            return ready.video_id
        return self._search(track, ready, path)

    def _fetch_audio(self, track: Track, ready: Ready, video_id: str) -> ytdlp.Verdict:
        """Fetch one video, through whichever tool this track can be fetched by."""
        if ready.spotify_id is not None:
            return self._downloader.download(video_id=video_id, spotify_id=ready.spotify_id)
        return self._audio.download(
            video_id=video_id,
            output_template=layout.youtube_output_template(
                self._library_root,
                # From the manifest, not from the video: deadwax already read a
                # better artist and title out of the row than yt-dlp would read
                # back off the upload.
                artist=track.artists[0] if track.artists else None,
                title=track.title,
            ),
        )

    def _adopt(
        self, track: Track, ready: Ready, before: set[Path], video_id: str
    ) -> Adopted | Kept | str | None:
        """Identify what this download produced and move it into the library.

        Returns the file's new home, a reason it could not be given one, or
        ``None`` when the downloader wrote nothing -- three outcomes the caller
        has to tell apart, because only the middle one is deadwax's fault.

        Which file to take is decided by what *appeared*, never by what is
        newest. Debris from a run that died between downloading and identifying
        sits in staging looking exactly like a fresh download, and tagging one
        of those writes a recording's ISRC onto somebody else's audio -- the one
        corruption this project exists to prevent, arrived at by being helpful.

        The ISRC is written here rather than asked of spotDL, which renders the
        field empty (#12). Until it is written the file stays out of the library
        entirely. The recording MBID goes in with it, in the same save, whenever
        the manifest has resolved one (#25).

        A directly-fetched track gets its descriptive tags written here too,
        with the id of the video it came from, and, once it is in the library,
        its cover art. spotDL's whole
        contribution was tagging from the Spotify record -- artwork included --
        and a track fetched without one arrives carrying whatever the uploader
        typed into YouTube, which is what the manifest row was parsed out of in
        the first place. The art is the video's thumbnail and is tagged as such;
        see :mod:`deadwax.acquire.artwork` for why that is a qualified claim
        rather than a cover.

        **The art is fetched after :func:`~deadwax.library.layout.adopt`, never
        before it.** Everything between writing the identity and adopting the
        file is time the file spends in staging already tagged, and a file left
        there is left there for good: the next run's ``before`` set contains it,
        so ``appeared`` excludes it, nothing drains staging, and the track is
        re-downloaded at the cost of a real request. A pacer wait plus three
        HTTP timeouts is up to about fifty seconds of that window, in a loop
        that runs unattended for hours. Tagging after adoption is what
        :meth:`_remember_fingerprint` already does, one line above.

        Audio the library already holds under another key is *reported and
        filed anyway*. Deleting it would leave nothing on disk carrying this
        key, and a key that resolves to no file is a track the next run fetches
        again forever and a track ``render`` leaves out of every playlist that
        names it. Two ISRCs for one recording is routine -- the industry issues
        them per release -- and both are identities a manifest may name.
        """
        appeared = [path for path in layout.staged(self._library_root) if path not in before]
        if not appeared:
            return None
        if len(appeared) > 1:
            names = ", ".join(sorted(path.name for path in appeared))
            return (
                f"one download produced {len(appeared)} files ({names}); refusing to guess "
                f"which of them is {ready.key}"
            )
        staged = appeared[0]
        # Read before the file moves, and used to report rather than to delete.
        # Chromaprint is explicit that it trades precision for search speed and
        # targets near-identical audio, which is not enough confidence to throw
        # away something already downloaded.
        duplicate = self._already_have(staged)
        replacing = self._replacing.get(ready.key)
        if replacing is not None and duplicate == replacing.old_path:
            # Another upload of the same audio -- a live cut AcoustID caught,
            # re-uploaded under a clean title. Swapping it in would report a
            # fix and change nothing.
            staged.unlink(missing_ok=True)
            return Kept(
                f"the only upload a search would take is the same audio as {replacing.old_path}, "
                "so the file was kept. Pin the released recording's video in overrides.csv"
            )
        try:
            if ready.spotify_id is None:
                tagging.write_fields(
                    staged, {**_describing(track), tagging.VIDEO_ID_FIELD: video_id}
                )
            tagging.write_identity(
                staged,
                ready.key,
                source=routes.source_of(ready, searched=self._needs_search(ready)),
                recording=track.musicbrainz_recording_id,
            )
        except tagging.TaggingError as exc:
            # Discarded rather than left: an untagged file in staging is
            # indistinguishable from a fresh download to the next track's run.
            staged.unlink(missing_ok=True)
            return f"downloaded but could not be identified, so it was discarded: {exc}"
        replacing = self._replacing.pop(ready.key, None)
        if replacing is None:
            landed = layout.adopt(self._library_root, staged, ready.key)
        else:
            landed = layout.swap(self._library_root, staged, ready.key, replacing.old_path)
        self._remember_fingerprint(landed)
        if ready.spotify_id is None:
            self._embed_artwork(landed, ready.key, video_id)
        if duplicate is not None:
            logger.info(
                "%s: the same audio is already in the library as %s. Filed under its own "
                "key anyway, because a key with no file is fetched again on every run and "
                "left out of every playlist that names it.",
                ready.key,
                duplicate,
            )
        return Adopted(landed, duplicate)

    def _embed_artwork(self, landed: Path, key: str, video_id: str) -> None:
        """Give a directly-fetched file the video's thumbnail, or leave it bare.

        Never fatal, and never in the way. The file is in the library before
        this runs, so a picture that cannot be fetched costs an empty tag and
        nothing else -- not the audio, and not the adoption. Every failure is
        logged and the track stays exactly where it landed.

        A refusal is different from a failure: it disables artwork for the rest
        of the run rather than being retried once per track, because YouTube
        saying stop is the one answer that gets worse for being asked again.
        """
        if self._artwork is None:
            return
        self._pacer.wait()
        try:
            picture = self._artwork.fetch(video_id)
        except thumbnails.Blocked as exc:
            logger.warning(
                "artwork is off for the rest of this run: %s. The audio path is unaffected "
                "and every track fetched from here on is simply filed without a picture; "
                "'deadwax acquire --artwork --download' fills them in later.",
                exc,
            )
            self._artwork = None
            return
        except thumbnails.ThumbnailError as exc:
            logger.debug("%s: no artwork: %s", key, exc)
            return
        if picture is None:
            logger.debug("%s: %s has no thumbnail worth embedding", key, video_id)
            return
        try:
            tagging.write_artwork(
                landed, picture.data, mime=picture.mime, source=tagging.ARTWORK_FROM_VIDEO
            )
        except tagging.TaggingError as exc:
            logger.debug("%s: artwork could not be embedded: %s", key, exc)

    def _already_have(self, staged: Path) -> Path | None:
        """Whether this audio is in the library under some other name."""
        printed = self._fingerprint(staged)
        if printed is None:
            return None
        return self._known_fingerprints().get(printed.value)

    def _remember_fingerprint(self, landed: Path) -> None:
        """Record the fingerprint on the file, so the next run can ask cheaply."""
        printed = self._fingerprint(landed)
        if printed is None:
            return
        try:
            tagging.write_fields(landed, {tagging.FINGERPRINT_FIELD: printed.value})
        except tagging.TaggingError as exc:
            # The track is identified and in the library; only the shortcut for
            # next time is missing.
            logger.debug("could not record the fingerprint of %s: %s", landed, exc)
            return
        self._known_fingerprints()[printed.value] = landed

    def _fingerprint(self, path: Path) -> fingerprint.Fingerprint | None:
        """The file's fingerprint, or ``None`` when fingerprinting is unavailable."""
        if self._fingerprinter is None:
            return None
        try:
            return fingerprint.of(path, self._fingerprinter)
        except (fingerprint.FingerprintError, ToolUnavailableError) as exc:
            # Dedupe is a safeguard, not the identity: losing it degrades a run
            # rather than invalidating it, so one unreadable file is not a stop.
            logger.warning("could not fingerprint %s: %s", path, exc)
            return None

    def _search(self, track: Track, ready: Ready, path: Path) -> str | Outcome:
        """The video id to fetch, or the outcome saying why there is not one."""
        if ready.duration_ms is None:
            # Checked here rather than when the track is narrowed, because this
            # is the only thing duration is for. A track whose video somebody
            # has already chosen needs no check against a candidate, and
            # refusing it for a missing duration would refuse a decision that
            # has already been made. A row naming no source never gets here
            # without one: routes.ready refuses it first, naming what it lacks.
            return _outcome(track, path, Status.UNMATCHED, NO_DURATION)
        self._pacer.wait()
        candidates, result = self._searcher.candidates(track)
        signature = ytdlp.block_signature(ytdlp.diagnostic_output(result))
        if signature is not None:
            # An empty results page and a refused request look identical from
            # here unless the output is read. They could not be more different.
            # Only the tool's own lines are read: the rest is somebody's titles.
            return _outcome(
                track, path, Status.BLOCKED, _blocked_at(track, _search_block_detail(signature))
            )
        if not candidates and not result.ok:
            # A yt-dlp that rejected its own command line prints nothing and
            # exits non-zero, which is indistinguishable from an empty results
            # page unless the exit status is read. One of them is a bug here.
            return _outcome(
                track,
                path,
                Status.UNMATCHED,
                # Redacted for the same reason a download's detail is: this
                # lands in the report, and the report is a file people paste.
                _search_failed(ytdlp.redact(result.last_line)),
                tool_failure=True,
            )
        # The search came back. Whatever it found, the service is answering,
        # which is the one thing the consecutive count is trying to measure.
        self._service_answered()
        replacing = self._replacing.get(ready.key)
        if replacing is not None and replacing.refused_video_id is not None:
            # The upload the wrong file came from. It may well pass every check
            # -- a live cut AcoustID caught with a clean title does -- and
            # fetching it again would swap the file for itself.
            candidates = [c for c in candidates if c.video_id != replacing.refused_video_id]
        choice = matching.choose(
            candidates,
            ready.duration_ms,
            explicit=track.explicit,
            # A row naming no source has no Spotify record to have said whether
            # the label released it clean, and a censored upload tagged with
            # the row's ISRC and MBID is a confidently wrong file. Refused
            # unless the row says otherwise, so a miss stays unmatched.
            unknown_is_explicit=ready.by_metadata,
            performance_named=matching.names_performance(track.title, track.album),
            artists=track.artists,
            song=track.title,
        )
        if choice.candidate is None:
            return _outcome(
                track,
                path,
                Status.UNMATCHED,
                matching.no_match_reason(choice, len(candidates)),
                no_match=True,
            )
        return choice.candidate.video_id

    def _acquired(
        self, track: Track, ready: Ready, path: Path, video_id: str, landed: Adopted
    ) -> Outcome:
        """Record a track that is now on disk, so nothing asks for it twice."""
        self._present[ready.key] = landed.path
        logger.info("%s: %s", ready.key, landed.path)
        return Outcome(
            track,
            path,
            Status.ACQUIRED,
            video_id=video_id,
            duplicate_of=landed.duplicate_of,
        )


def _rows(paths: Sequence[Path]) -> Iterator[tuple[Track, Path, bool]]:
    """Every row of these manifests, in order. The run reports an unreadable one itself."""
    for path in paths:
        try:
            document = manifest.read(path)
        except ManifestError:
            continue
        for track in document.tracks:
            yield track, path, False


def _describing(track: Track) -> dict[str, str]:
    """The tags spotDL would have written, from the manifest row instead.

    No album: this track has none, and "Singles" is the shelf it is filed on
    rather than a release it belongs to. An empty field is an honest answer and
    a wrong one is not.
    """
    fields: dict[str, str] = {}
    if track.title:
        fields["title"] = track.title
    if track.artists:
        fields["artist"] = ", ".join(track.artists)
    return fields


def _outcome(
    track: Track,
    path: Path,
    status: Status,
    reason: str = "",
    video_id: str | None = None,
    *,
    tool_failure: bool = False,
    no_match: bool = False,
    gone_video_id: str | None = None,
    age_gated_video_id: str | None = None,
) -> Outcome:
    return Outcome(
        track,
        path,
        status,
        reason,
        video_id,
        tool_failure=tool_failure,
        no_match=no_match,
        gone_video_id=gone_video_id,
        age_gated_video_id=age_gated_video_id,
    )


def _gone_already(video_id: str) -> str:
    """Why a track was passed over without a request being made for it."""
    return (
        f"{ytdlp.Failure.UNAVAILABLE}: {video_id} was found gone on an earlier run and is the "
        "only source this track has, so this run did not ask for it again. Put a working "
        "YouTube id in the youtube_id column to take the recording from another upload."
    )


def _age_gated_already(video_id: str) -> str:
    """Why a rated track was passed over without a request being made for it."""
    return (
        f"{ytdlp.Failure.AGE_RESTRICTED}: {video_id} needs a signed-in client and this run has "
        "no cookie jar, so it was not asked for again. Point --cookie-file at a live session "
        "and the next run tries it; or put a different YouTube id in the youtube_id column."
    )


def _blocked_at(track: Track, detail: str) -> str:
    """Name the track the run stopped on. Undiagnosable otherwise."""
    return f"{detail} (stopped at {track.describe()})"


def _search_failed(detail: str) -> str:
    return f"the search itself failed rather than coming back empty: {detail or 'no output'}"


def _search_block_detail(signature: str) -> str:
    return (
        f"YouTube answered the search with a bot challenge ({signature!r}). Nothing was "
        "downloaded for this track, and the run stopped here rather than asking again."
    )


def unmatched_rows(summary: Summary) -> list[Unmatched]:
    """This run's unmatched tracks, as rows for the report.

    A track with no ISRC, no title and no artist has no identity at all, so it
    is reported in the run summary instead. It is the one thing this report
    cannot hold, and the fix for it is upstream in the manifest rather than
    here: give the row something to be identified by.
    """
    return [
        overrides.Unmatched(
            isrc=key,
            reason=outcome.reason,
            title=outcome.track.title or "",
            artists=", ".join(outcome.track.artists),
            album=outcome.track.album or "",
            manifest=str(outcome.manifest_path),
            # What was tried, recorded as that and nothing more. Writing it into
            # the column a person fills in is how a failure became a decision.
            tried=outcome.video_id or "",
            gone=outcome.gone_video_id or "",
            age_gated=outcome.age_gated_video_id or "",
            no_match="1" if outcome.no_match else "",
        )
        for outcome in summary.unmatched
        if (key := outcome.key) is not None
    ]
