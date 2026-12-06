"""Walking manifests, filling in what is missing, and stopping safely.

A resolve run is thousands of small, slow, independent steps against somebody
else's free service, so the question that shapes this module is not what happens
when it succeeds but what is left behind when it stops halfway.

Two rules answer it. *A manifest is written only when it changed*, so a fully
cached re-run leaves the file byte-identical rather than merely equivalent. And
*an upstream failure stops the run after saving*, so every MBID bought before
the failure is on disk and in the cache, and re-running resumes from there
rather than paying for them again. A track is either resolved or untouched;
there is no state in between for a run to die in.

What a run fills in is committed, in one commit naming every manifest it
changed (#158), because ``sync`` refuses a manifest with uncommitted changes: an
uncommitted MBID would stop that playlist syncing until somebody ran git by
hand. The walks touch only the cache; the writes and their commit come after,
together, under the checkout-wide lock ``sync`` and ``request`` commit under.

A manifest that cannot be read is this manifest's problem and the run carries on
to the next one. A MusicBrainz outage is every manifest's problem, so it does
not.

Those two rules only hold because the cache remembers misses as well as hits
(#10). An ISRC MusicBrainz has no recording for is still reported as unmatched
on every run, but it is asked about once per retention window, not once per
restart -- otherwise resuming means re-walking a wall of known answers before
reaching any new ground, and a run that stops often enough never gets past it.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

from deadwax import home
from deadwax.resolve.cache import CacheError
from deadwax.resolve.musicbrainz import MusicBrainzError
from deadwax.snapshot import manifest
from deadwax.snapshot.manifest import ManifestError
from deadwax.sync.repository import RefusedError, Repository

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence
    from pathlib import Path

    from deadwax.resolve.cache import Cache
    from deadwax.resolve.musicbrainz import MusicBrainzClient
    from deadwax.snapshot.manifest import Manifest, Track

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Outcome:
    """What became of one manifest."""

    path: Path
    resolved: int = 0
    from_cache: int = 0
    #: Tracks whose ISRC MusicBrainz has no recording for *yet*. Left null in the
    #: manifest and retried on every later run, because coverage grows.
    unmatched: tuple[Track, ...] = ()
    written: bool = False
    reason: str | None = None
    #: Set when ``reason`` is upstream's rather than this manifest's: the next
    #: manifest would fail identically, so the run stops here.
    stopped: bool = False


class _Tally:
    """Counts gathered while a manifest is walked, including a partial walk."""

    def __init__(self) -> None:
        self.resolved = 0
        self.from_cache = 0
        self.unmatched: list[Track] = []


@dataclass(frozen=True)
class Summary:
    outcomes: tuple[Outcome, ...] = ()
    #: The short hash of the run's one commit; ``None`` when nothing was written.
    commit: str | None = None

    @property
    def failed(self) -> tuple[Outcome, ...]:
        return tuple(outcome for outcome in self.outcomes if outcome.reason is not None)

    @property
    def unmatched(self) -> tuple[tuple[Path, Track], ...]:
        """Every ISRC MusicBrainz had no match for, paired with its manifest."""
        return tuple(
            (outcome.path, track) for outcome in self.outcomes for track in outcome.unmatched
        )

    @property
    def resolved(self) -> int:
        return sum(outcome.resolved for outcome in self.outcomes)

    @property
    def from_cache(self) -> int:
        return sum(outcome.from_cache for outcome in self.outcomes)


def repository_for(paths: Sequence[Path]) -> Repository:
    """The home's data repo, which every manifest named must be in, ready to commit.

    Raises :class:`RefusedError` before anything is written: a home that is not
    a repo and cannot be made one, a manifest in somebody else's repo, a
    checkout off its default branch or with something staged.
    """
    root = home.home()
    # Every path before the home, so a manifest in another repo is refused
    # before an empty home is made a repo it would then not be committed in.
    for path in paths:
        Repository.for_home(root, path)
    repository = Repository.for_home(root)
    repository.check_branch()
    return repository


def resolve(
    paths: Sequence[Path], *, client: MusicBrainzClient, cache: Cache, repository: Repository
) -> Summary:
    """Resolve every manifest given, then write and commit what was found in one commit.

    The walks come first and touch nothing but the cache, so ``sync`` and
    ``request`` are never shut out of a manifest for the hours a walk can take,
    and a run that stops early still writes and commits what it found.
    """
    walked: list[_Walked] = []
    for path in paths:
        walk = _walk_manifest(path, client, cache)
        walked.append(walk)
        if walk.outcome.stopped:
            remaining = len(paths) - len(walked)
            if remaining:
                logger.warning("stopping: %d manifest(s) not looked at this run", remaining)
            break
    return _commit(repository, walked)


@dataclass(frozen=True)
class _Walked:
    """One manifest's walk: what it cost, and the MBID found for each ISRC it filled in."""

    outcome: Outcome
    found: Mapping[str, str]


def _walk_manifest(path: Path, client: MusicBrainzClient, cache: Cache) -> _Walked:
    try:
        document = manifest.read(path)
    except ManifestError as exc:
        return _Walked(Outcome(path=path, reason=str(exc)), {})
    tally = _Tally()
    tracks, failure = _walk(document, client, cache, tally)
    return _Walked(_outcome(path, tally, failure=failure), _found(document.tracks, tracks))


def _commit(repository: Repository, walked: Sequence[_Walked]) -> Summary:
    """Fill in every manifest that found something, and commit them together.

    Under the lock ``sync`` and ``request`` commit under, so neither lands
    between a write and its commit. A manifest with a change this run did not
    make is left alone, since committing it would publish somebody's
    half-finished edit under resolve's name.
    """
    outcomes = [walk.outcome for walk in walked]
    with repository.lock():
        written: dict[int, tuple[bytes, int]] = {}
        for index, walk in enumerate(walked):
            if not walk.found:
                continue
            try:
                filled = _fill_in(repository, walk.outcome.path, walk.found)
            except (OSError, ValueError, ManifestError, RefusedError) as exc:
                # One manifest's problem: the lookups it cost are in the cache
                # already, so the others still commit and a re-run is free.
                outcomes[index] = _failed(walk.outcome, str(exc))
                continue
            if filled is not None:
                written[index] = filled
                outcomes[index] = replace(walk.outcome, written=True)
        if not written:
            return Summary(tuple(outcomes))
        changed = [(outcomes[index].path, count) for index, (_, count) in written.items()]
        try:
            commit = repository.commit_files(
                [path for path, _ in changed], *commit_message(changed)
            )
        except RefusedError as exc:
            for index, (before, _) in written.items():
                outcomes[index].path.write_bytes(before)
                outcomes[index] = _failed(
                    replace(outcomes[index], written=False), f"could not commit: {exc}"
                )
            return Summary(tuple(outcomes))
    return Summary(tuple(outcomes), commit)


def _failed(outcome: Outcome, reason: str) -> Outcome:
    """``outcome`` with this manifest's own failure, keeping upstream's if there was one."""
    if outcome.reason is not None:
        reason = f"{outcome.reason}; {reason}"
    return replace(outcome, reason=reason)


def _fill_in(
    repository: Repository, path: Path, found: Mapping[str, str]
) -> tuple[bytes, int] | None:
    """Write ``found`` into the manifest as it is now, not as read. Lock held by the caller.

    A walk takes a second per uncached ISRC, and ``sync --watch`` and
    ``request`` commit edits from the phone meanwhile. Writing back the copy
    read before the walk would put their rows out again, and committing that
    would carry the removal to the playlist too. So the write is made on a fresh
    read and changes nothing but the MBIDs.

    Returns the bytes it replaced and how many MBIDs it filled in, or ``None``
    when there was nothing left to fill.
    """
    change = repository.uncommitted(path)
    if change is not None:
        raise RefusedError(
            f"left unwritten: it has an uncommitted change resolve did not make ({change}). "
            "Commit or discard that change, then run 'deadwax resolve' again"
        )
    before = path.read_bytes()
    current = manifest.read(path)
    tracks = tuple(_filled(track, found) for track in current.tracks)
    filled = sum(new != old for new, old in zip(tracks, current.tracks, strict=True))
    if not filled:
        return None
    manifest.write(path, replace(current, tracks=tracks))
    return before, filled


def commit_message(changed: Sequence[tuple[Path, int]]) -> tuple[str, str]:
    """The subject counts the MBIDs and names the playlist; the body names each manifest."""
    total = sum(count for _, count in changed)
    where = changed[0][0].stem if len(changed) == 1 else f"{len(changed)} playlists"
    subject = f"chore(manifests): resolve {total} recording{'' if total == 1 else 's'} in {where}"
    lines = [f"{path.stem}: {count} MusicBrainz recording ID(s)" for path, count in changed]
    return subject, "\n".join(["Filled in by deadwax resolve.", "", *lines])


def _found(before: Sequence[Track], after: Sequence[Track]) -> dict[str, str]:
    """The MBID the walk found for each ISRC it filled in."""
    return {
        isrc: mbid
        for old, new in zip(before, after, strict=True)
        if (mbid := new.musicbrainz_recording_id) is not None
        and old.musicbrainz_recording_id is None
        and (isrc := new.lookup_isrc) is not None
    }


def _filled(track: Track, found: Mapping[str, str]) -> Track:
    mbid = found.get(track.lookup_isrc or "")
    if track.musicbrainz_recording_id is not None or mbid is None:
        return track
    return replace(track, musicbrainz_recording_id=mbid)


def _walk(
    document: Manifest, client: MusicBrainzClient, cache: Cache, tally: _Tally
) -> tuple[tuple[Track, ...], str | None]:
    """Resolve tracks in order, handing back what is done the moment one fails.

    The tracks after a failure are returned exactly as they were read, so the
    manifest that gets written is the original with a prefix filled in.
    """
    pending = list(document.tracks)
    done: list[Track] = []
    for index, track in enumerate(pending):
        try:
            done.append(_resolve_track(track, client, cache, tally))
        except (MusicBrainzError, CacheError) as exc:
            return (*done, *pending[index:]), str(exc)
    return tuple(done), None


def _resolve_track(track: Track, client: MusicBrainzClient, cache: Cache, tally: _Tally) -> Track:
    isrc = track.lookup_isrc
    if isrc is None or track.musicbrainz_recording_id is not None:
        return track
    cached = cache.get(isrc)
    if cached is not None:
        tally.from_cache += 1
        if cached.recording_mbid is None:
            # Asked recently, and MusicBrainz had nothing. Still unmatched, still
            # reported, but not asked again -- re-asking is what deadlocked #10.
            tally.unmatched.append(track)
            return track
        return replace(track, musicbrainz_recording_id=cached.recording_mbid)
    recording = client.recording_mbid(isrc)
    if recording is None:
        cache.put_absent(isrc)
        tally.unmatched.append(track)
        return track
    cache.put(isrc, recording)
    tally.resolved += 1
    return replace(track, musicbrainz_recording_id=recording)


def _outcome(path: Path, tally: _Tally, *, failure: str | None) -> Outcome:
    """What one manifest's walk cost and yielded, including when it ended early.

    A walk fails only on MusicBrainz or the cache, which the next manifest would
    hit identically, so a failure here stops the run.
    """
    return Outcome(
        path=path,
        resolved=tally.resolved,
        from_cache=tally.from_cache,
        unmatched=tuple(tally.unmatched),
        reason=failure,
        stopped=failure is not None,
    )
