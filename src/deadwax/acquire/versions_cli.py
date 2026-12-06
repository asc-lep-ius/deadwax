"""The two ``acquire`` runs that deal with the wrong cut already on disk (#51).

Kept out of :mod:`deadwax.acquire.cli` so that file stays the audio run's, and
imported only by its dispatch, so ``deadwax --help`` imports none of this.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from deadwax.command import EXIT_FAILURE, EXIT_OK

if TYPE_CHECKING:
    import argparse
    from collections.abc import Mapping
    from pathlib import Path

    from deadwax.acquire.runner import Summary
    from deadwax.acquire.versions import Report

logger = logging.getLogger(__name__)


def run_check(args: argparse.Namespace, paths: list[Path]) -> int:
    """Write ``versions.csv``: every file the manifests name, and what it turned out to be."""
    from deadwax.acquire import cli, overrides, versions
    from deadwax.library import acoustid
    from deadwax.snapshot.transport import UrllibTransport

    key = cli.from_environment(args.env_file, acoustid.KEY_VARIABLE)
    if key is None:
        logger.error(
            "no AcoustID key: set %s in %s. Register an application at "
            "https://acoustid.org/new-application to get one.",
            acoustid.KEY_VARIABLE,
            args.env_file,
        )
        return EXIT_FAILURE
    pinned = overrides.file_annotations(args.unmatched, args.overrides)
    found, failed = versions.subjects(paths, args.library, pinned)
    titles = None
    if args.download:
        # No retries underneath: a 429 from YouTube is an answer, not a blip.
        titles = versions.TitleLookup(
            UrllibTransport(max_retries=0), versions.default_title_pacer()
        )
    logger.info("checking %d file(s) against AcoustID", len(found))
    with versions.Cache(args.versions_cache) as cache:
        check = versions.Check(
            client=acoustid.Client(key, UrllibTransport()),
            cache=cache,
            titles=titles,
            limit=args.limit,
        )
        result = check.run(found)
    versions.save(args.versions, result.rows)
    for path, reason in failed:
        logger.error("%s could not be read: %s", path, reason)
    return report_check(result, args, unchecked=len(found) - len(result.rows))


def report_check(result: Report, args: argparse.Namespace, *, unchecked: int) -> int:
    """Log what the check found. Returns the exit code."""
    from deadwax.acquire.versions import SECONDS_BETWEEN_TITLE_LOOKUPS, Verdict

    counted = ", ".join(f"{result.count(verdict)} {verdict}" for verdict in Verdict)
    logger.info(
        "%d file(s) checked: %s. %d title(s) looked up on YouTube this run. Report: %s",
        len(result.rows),
        counted,
        result.looked_up,
        args.versions,
    )
    flagged = [row for row in result.rows if row.flagged]
    if flagged:
        logger.warning(
            "%d file(s) are the wrong cut of their recording:\n%s",
            len(flagged),
            "\n".join(f"  {row.title} — {row.evidence}" for row in flagged),
        )
        logger.info(
            "read %s, delete any row whose file you want to keep, then run "
            "'deadwax acquire --replace-versions --download' to swap the rest",
            args.versions,
        )
    if result.awaiting_title:
        logger.info(
            "%d file(s) AcoustID could not settle still need their upload's title. %s, "
            "%.0fs apart and at most --limit a run.",
            result.awaiting_title,
            "Run again to look up the next batch" if args.download else "Pass --download",
            SECONDS_BETWEEN_TITLE_LOOKUPS,
        )
    if result.stopped is not None:
        logger.error(
            "the check stopped with %d file(s) unchecked: %s. Every answer so far is cached, "
            "so the next run carries on from here.",
            unchecked,
            result.stopped,
        )
        return EXIT_FAILURE
    return EXIT_OK


def run_replace(args: argparse.Namespace, paths: list[Path]) -> int:
    """Swap every file ``versions.csv`` still flags for the released recording."""
    from deadwax.acquire import cli, versions
    from deadwax.library import identity

    if not args.versions.is_file():
        logger.error(
            "%s does not exist. Run 'deadwax acquire --check-versions' first.", args.versions
        )
        return EXIT_FAILURE
    rows = versions.flagged(args.versions)
    if not rows:
        logger.info("%s flags no file; nothing to replace", args.versions)
        return EXIT_OK
    replacements, missing = versions.replacements(rows, paths, args.library)
    for reason in missing:
        logger.warning("not replaced: %s", reason)
    summary = cli.build_acquisition(args).replace(replacements)
    replacing = {
        key: replacement.old_path
        for replacement in replacements
        if (key := identity.key_for(replacement.track)) is not None
    }
    return report_replace(summary, download=args.download, replacing=replacing)


def report_replace(summary: Summary, *, download: bool, replacing: Mapping[str, Path]) -> int:
    """Log what the swap did, or on a dry run each swap it would make. Returns the exit code."""
    from deadwax.acquire.runner import Status

    swapped = summary.of(Status.ACQUIRED)
    planned = summary.of(Status.PLANNED)
    kept = summary.of(Status.UNMATCHED)
    logger.info(
        "%d file(s) %s, %d kept for want of a better upload, %d left for the next run",
        len(swapped) if download else len(planned),
        "swapped for the released recording" if download else "would be swapped",
        len(kept),
        len(summary.of(Status.DEFERRED)),
    )
    if kept:
        logger.warning(
            "%d file(s) were left as they are:\n%s\nPut the id of the released upload in "
            "overrides.csv for any of them and the next run fetches it without searching.",
            len(kept),
            "\n".join(f"  {outcome.track.describe()} — {outcome.reason}" for outcome in kept),
        )
    if swapped:
        logger.info(
            "the new files carry their identity and fingerprint. Run 'deadwax library --write' "
            "to give them their genres and ReplayGain again."
        )
    if not download:
        if planned:
            logger.info(
                "would swap:\n%s",
                "\n".join(
                    f"  {outcome.track.describe()} — over {replacing.get(outcome.key or '', '?')}"
                    for outcome in planned
                ),
            )
        logger.info("dry run: nothing was fetched or changed. Pass --download to swap them.")
    if summary.stopped is not None:
        logger.error("the run stopped early: %s", summary.stopped)
        return EXIT_FAILURE
    return EXIT_OK
