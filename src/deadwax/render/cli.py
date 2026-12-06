"""CLI wiring for the ``render`` module.

Module imports stay inside :func:`run`: the shell imports every ``cli.py``
eagerly to build ``--help``, so anything imported at module scope here is
imported even when the user asked about a different subcommand entirely.

There is deliberately no flag for where the playlists go. Navidrome resolves an
``.m3u`` entry relative to the playlist file, so a playlist written anywhere but
inside the library tree imports with no tracks and no error — an option to put
it elsewhere would be an option to break every rendered playlist at once.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import TYPE_CHECKING

from deadwax import home
from deadwax.command import EXIT_FAILURE, EXIT_OK, Command

if TYPE_CHECKING:
    import argparse

    from deadwax.render.runner import Summary

logger = logging.getLogger(__name__)


def configure(parser: argparse.ArgumentParser) -> None:
    """Declare this subcommand's arguments."""
    parser.add_argument(
        "manifests",
        nargs="*",
        type=Path,
        metavar="MANIFEST",
        help="manifests to render; default: every .json in --manifest-dir",
    )
    parser.add_argument(
        "--manifest-dir",
        type=Path,
        default=home.path(home.MANIFESTS),
        metavar="DIR",
        help="where manifests are read from (default: %(default)s)",
    )
    parser.add_argument(
        "--library",
        type=Path,
        metavar="DIR",
        help="the library holding the audio; playlists are written to its Playlists/ "
        f"directory (default: ${home.LIBRARY_ROOT_VARIABLE} from {home.env_file()} or the "
        "environment)",
    )
    parser.add_argument(
        "--banned",
        type=Path,
        default=home.path(home.BANNED),
        metavar="FILE",
        help="the recordings deleted from the phone, which are never written "
        "(default: %(default)s)",
    )


def run(args: argparse.Namespace) -> int:
    """Execute the subcommand, returning a process exit code."""
    from deadwax.library import banned
    from deadwax.render import runner

    try:
        library = home.library_root(args.library, home.env_file())
    except home.MissingSettingError as exc:
        logger.error("%s", exc)
        return EXIT_FAILURE
    paths = args.manifests or sorted(args.manifest_dir.glob("*.json"))
    if not paths:
        logger.error(
            "no manifests in %s. Run 'deadwax snapshot' first, or name a manifest.",
            args.manifest_dir,
        )
        return EXIT_FAILURE
    try:
        bans = banned.load(args.banned)
    except banned.BannedError as exc:
        logger.error("%s. Nothing was rendered: a ban that cannot be read is no ban.", exc)
        return EXIT_FAILURE
    return report(runner.render(paths, library_root=library, banned=bans.keys))


def report(summary: Summary) -> int:
    """Log what each manifest rendered to, and what it could not. Returns the exit code."""
    for outcome in summary.rendered:
        logger.info(
            "%s: %d of %d track(s)%s",
            outcome.target,
            outcome.entries,
            outcome.entries + len(outcome.omitted),
            "" if outcome.written else " (unchanged)",
        )
        if outcome.entries == 0:
            # The known Navidrome failure, and it looks like success from the
            # container's side: the playlist appears, with nothing in it.
            logger.warning(
                "%s has no entries at all. A server will import it as an empty playlist; "
                "nothing in %s is in the library yet.",
                outcome.target,
                outcome.path,
            )
    _report_omitted(summary)
    for outcome in summary.failed:
        logger.error("%s: %s", outcome.path, outcome.reason)
    return EXIT_FAILURE if summary.failed else EXIT_OK


def _report_omitted(summary: Summary) -> None:
    """Name every track left out. A silent omission is the bug this guards against."""
    omitted = summary.omitted
    if not omitted:
        return
    logger.warning(
        "%d track(s) are in a manifest but not in the rendered playlist. They keep their "
        "place in the manifest:\n%s",
        len(omitted),
        "\n".join(
            f"  {path}: {omission.track.describe()} — {omission.reason}"
            for path, omission in omitted
        ),
    )


COMMAND = Command(
    name="render",
    help="render a manifest to an .m3u8 playlist",
    configure=configure,
    run=run,
)
