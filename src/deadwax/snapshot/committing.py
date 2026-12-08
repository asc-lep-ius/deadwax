"""``snapshot --commit``: an import's manifests, committed once and handed to the watches (#139).

Without ``--commit``, ``snapshot`` writes manifests and leaves them for the owner
to commit. A newcomer's catalogue is tens of playlists, and both watches act
only on what is committed: ``acquire --watch`` on a commit touching a manifest,
``sync`` refusing any manifest with uncommitted changes. So with ``--commit``
the import is read into a scratch directory exactly as it would be written
without it, and then, under the checkout-wide lock ``sync`` and ``request``
take:

* each manifest is placed beside the others **only where its slug is free** --
  an existing manifest, or one git knows and the working tree has lost, is
  somebody's playlist state and is skipped and named, never overwritten;
* the placed ones are committed in **one** commit naming only them, so
  ``git revert`` undoes the whole import and nothing else is published by it;
* each is noted in :mod:`deadwax.sync.imports`, so ``sync --watch`` creates its
  server playlist on its next round.

The existence check is made once the lock is held, so a manifest ``sync`` or
``request`` committed while the import waited is found and kept.
"""

from __future__ import annotations

import logging
import shutil
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

from deadwax.snapshot import manifest
from deadwax.snapshot.runner import Outcome, Status, Summary
from deadwax.sync import imports

if TYPE_CHECKING:
    from pathlib import Path

    from deadwax.sync.repository import Repository

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Committed:
    """The import as it landed: outcomes naming the real paths, and the commit if any."""

    summary: Summary
    commit: str | None
    placed: tuple[Path, ...]


def commit(
    staged: Summary,
    *,
    manifest_dir: Path,
    repository: Repository,
    noting: Path,
    source: str,
) -> Committed:
    """Place every staged manifest whose slug is free, commit them in one commit, note each.

    Raises :class:`~deadwax.sync.repository.RefusedError` when the checkout is
    not one to commit in, and passes on whatever stopped a manifest being
    placed; nothing is left placed either way.
    """
    with repository.lock():
        repository.check_branch()
        outcomes: list[Outcome] = []
        placed: list[Path] = []
        kept: list[str] = []
        try:
            for outcome in staged.outcomes:
                if outcome.status is not Status.WRITTEN or outcome.path is None:
                    outcomes.append(outcome)
                    continue
                target = manifest.path_for(manifest_dir, outcome.path.stem)
                if target.exists() or repository.changed(target):
                    outcomes.append(_kept(outcome, target))
                    kept.append(target.stem)
                    continue
                placed.append(target)
                shutil.copyfile(outcome.path, target)
                outcomes.append(replace(outcome, path=target))
            made = None
            if placed:
                made = repository.commit_files(placed, *message(outcomes, kept, source))
        except BaseException:
            for path in placed:
                path.unlink(missing_ok=True)
            raise
        for path in placed:
            _note(noting, path)
    return Committed(Summary(tuple(outcomes)), made, tuple(placed))


def _kept(outcome: Outcome, target: Path) -> Outcome:
    reason = (
        f"{target} already exists, and an import with --commit never overwrites a manifest; "
        "snapshot it without --commit to replace it"
    )
    return replace(outcome, status=Status.SKIPPED, path=None, reason=reason)


def message(outcomes: list[Outcome], kept: list[str], source: str) -> tuple[str, str]:
    """The subject counts the playlists; the body names each, and what was kept."""
    written = [outcome for outcome in outcomes if outcome.status is Status.WRITTEN]
    count = len(written)
    subject = f"snapshot: import {count} playlist{'' if count == 1 else 's'} from {source}"
    lines = [
        f"- {outcome.path.stem if outcome.path else outcome.name}: {outcome.track_count} tracks"
        for outcome in written
    ]
    if kept:
        lines += ["", "Kept as they were, not overwritten:", *(f"- {name}" for name in kept)]
    return subject, "\n".join(lines)


def _note(noting: Path, path: Path) -> None:
    """Ask the watch for the server playlist. A failure here costs the push, not the import."""
    try:
        imports.ask(noting, path.stem, imports.source_of(manifest.read(path)))
    except (OSError, manifest.ManifestError) as exc:
        logger.error(
            "imported %s, but could not ask sync --watch to create its playlist (%s); "
            "'deadwax sync --once %s' creates it",
            path.stem,
            exc,
            path.stem,
        )
