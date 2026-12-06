"""Choosing what to snapshot, capturing it, and reporting what happened.

One playlist failing must not cost the others: every source is resolved into an
outcome, and a source that cannot be read produces a reported failure with no
file written rather than an exception that abandons the run.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from enum import StrEnum
from typing import TYPE_CHECKING

from deadwax.snapshot import manifest
from deadwax.snapshot.manifest import LIKED_SONGS_NAME
from deadwax.snapshot.spotify import editorial_advice, not_found_advice, parse_playlist_id
from deadwax.snapshot.transport import SpotifyError, SpotifyHTTPError

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence
    from pathlib import Path

    from deadwax.snapshot.jsonread import JsonObject
    from deadwax.snapshot.manifest import Track
    from deadwax.snapshot.spotify import PlaylistRef, SpotifyClient

logger = logging.getLogger(__name__)


class Status(StrEnum):
    WRITTEN = "written"
    SKIPPED = "skipped"
    FAILED = "failed"


@dataclass(frozen=True)
class Source:
    """One thing to capture, or one reason it will not be."""

    name: str
    spotify_id: str | None = None
    owner: str | None = None
    snapshot_id: str | None = None
    #: Liked songs: a playlist in every sense that matters, with no id.
    saved: bool = False
    #: Set when the source is already accounted for and will not be read at all.
    verdict: tuple[Status, str] | None = None


@dataclass(frozen=True)
class Outcome:
    """What became of one source."""

    name: str
    status: Status
    path: Path | None = None
    track_count: int = 0
    unidentified: tuple[Track, ...] = ()
    reason: str | None = None
    #: Imported tracks whose video title would not split into an artist and a
    #: title, so the uploader is standing in as the artist. Reported rather
    #: than presented as fact: a wrong artist is worse than an honest unknown.
    needs_naming: tuple[Track, ...] = ()
    #: Entries the upstream listed but would not serve -- a deleted or private
    #: video. They keep their position and whatever metadata survived.
    unavailable: tuple[Track, ...] = ()


@dataclass(frozen=True)
class Summary:
    outcomes: tuple[Outcome, ...] = field(default_factory=tuple)

    def _of(self, status: Status) -> tuple[Outcome, ...]:
        return tuple(outcome for outcome in self.outcomes if outcome.status is status)

    @property
    def written(self) -> tuple[Outcome, ...]:
        return self._of(Status.WRITTEN)

    @property
    def skipped(self) -> tuple[Outcome, ...]:
        return self._of(Status.SKIPPED)

    @property
    def failed(self) -> tuple[Outcome, ...]:
        return self._of(Status.FAILED)

    @property
    def needing_identification(self) -> tuple[tuple[str, Track], ...]:
        """Every captured track with no ISRC, paired with the playlist it is in."""
        return self._paired(lambda outcome: outcome.unidentified)

    @property
    def needing_names(self) -> tuple[tuple[str, Track], ...]:
        """Every imported track whose artist is a guess, paired with its playlist."""
        return self._paired(lambda outcome: outcome.needs_naming)

    @property
    def unavailable(self) -> tuple[tuple[str, Track], ...]:
        """Every imported track the upstream would not serve, paired with its playlist."""
        return self._paired(lambda outcome: outcome.unavailable)

    def _paired(
        self, select: Callable[[Outcome], tuple[Track, ...]]
    ) -> tuple[tuple[str, Track], ...]:
        return tuple((outcome.name, track) for outcome in self.written for track in select(outcome))


def snapshot(
    client: SpotifyClient,
    *,
    manifest_dir: Path,
    targets: Sequence[str] = (),
    include_liked: bool = True,
) -> Summary:
    """Capture the requested playlists, or the whole account when none is named."""
    sources = list(resolve_targets(client, targets) if targets else owned_playlists(client))
    if include_liked:
        sources.append(Source(name=LIKED_SONGS_NAME, saved=True))
    # Stems come from the sources that will actually be written, never from the
    # ones already accounted for. A playlist that is only ever skipped must not
    # be able to rename — and so orphan — a manifest that is being kept.
    capturable = [source for source in sources if source.verdict is None]
    stems = iter(manifest.unique_stems([(s.name, s.spotify_id) for s in capturable]))
    outcomes: list[Outcome] = []
    for source in sources:
        if source.verdict is not None:
            outcomes.append(_accounted(source.name, source.verdict))
            continue
        outcomes.append(capture(client, source, manifest.path_for(manifest_dir, next(stems))))
    return Summary(tuple(outcomes))


def _accounted(name: str, verdict: tuple[Status, str]) -> Outcome:
    """A source with a verdict is never read, so it never gets a filename."""
    status, reason = verdict
    return Outcome(name=name, status=status, reason=reason)


def resolve_targets(client: SpotifyClient, targets: Sequence[str]) -> list[Source]:
    """Look up each explicitly named playlist, recording why any of them cannot be."""
    return [_resolve_one(client, target) for target in targets]


def _resolve_one(client: SpotifyClient, target: str) -> Source:
    try:
        playlist_id = parse_playlist_id(target)
    except ValueError as exc:
        return Source(name=target, verdict=(Status.FAILED, str(exc)))
    try:
        found = client.playlist(playlist_id)
    except SpotifyHTTPError as exc:
        reason = not_found_advice(target) if exc.status == 404 else exc.detail
        return Source(name=target, verdict=(Status.FAILED, reason))
    except SpotifyError as exc:
        return Source(name=target, verdict=(Status.FAILED, str(exc)))
    if found.is_editorial:
        return Source(name=found.name, verdict=(Status.FAILED, editorial_advice(found.name)))
    return _source_for(found)


def owned_playlists(client: SpotifyClient) -> list[Source]:
    """Every playlist on the account, with the ones out of scope marked as skipped."""
    user_id = client.current_user_id()
    if user_id is None:
        # Carrying on would capture every playlist the account merely follows.
        raise SpotifyError("Spotify returned no account id for /me; cannot tell which are mine")
    return [_classify(found, user_id) for found in client.my_playlists()]


def _classify(found: PlaylistRef, user_id: str) -> Source:
    if found.is_editorial:
        return Source(name=found.name, verdict=(Status.SKIPPED, editorial_advice(found.name)))
    if found.owner_id != user_id:
        reason = f"owned by {found.owner or 'someone else'}; name it explicitly to capture it"
        return Source(name=found.name, verdict=(Status.SKIPPED, reason))
    return _source_for(found)


def _source_for(found: PlaylistRef) -> Source:
    return Source(
        name=found.name,
        spotify_id=found.spotify_id,
        owner=found.owner,
        snapshot_id=found.snapshot_id,
    )


def capture(client: SpotifyClient, source: Source, path: Path) -> Outcome:
    """Read one source and write its manifest."""
    try:
        items = _items_for(client, source)
    except SpotifyError as exc:
        return Outcome(name=source.name, status=Status.FAILED, reason=str(exc))
    document = manifest.build(
        source.name,
        items,
        spotify_id=source.spotify_id,
        owner=source.owner,
        snapshot_id=source.snapshot_id,
    )
    try:
        manifest.write(path, document)
    except (OSError, ValueError) as exc:
        # A full disk is not a reason to abandon the playlists that would fit.
        return Outcome(
            name=source.name, status=Status.FAILED, reason=f"could not write {path}: {exc}"
        )
    logger.debug("wrote %s (%d tracks)", path, len(document.tracks))
    return Outcome(
        name=source.name,
        status=Status.WRITTEN,
        path=path,
        track_count=len(document.tracks),
        unidentified=document.unidentified,
    )


def _items_for(client: SpotifyClient, source: Source) -> list[JsonObject]:
    if source.saved:
        return client.saved_tracks()
    if source.spotify_id is None:
        raise SpotifyError(f"{source.name!r} has no Spotify id to read")
    return client.playlist_items(source.spotify_id)
