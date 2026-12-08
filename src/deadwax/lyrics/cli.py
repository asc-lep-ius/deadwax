"""CLI wiring for the ``lyrics`` module.

Module imports stay inside :func:`run`: the shell imports every ``cli.py``
eagerly to build ``--help``.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import TYPE_CHECKING

from deadwax import home
from deadwax.command import EXIT_FAILURE, EXIT_OK, Command

if TYPE_CHECKING:
    import argparse

#: The deadwax.toml switch every invocation needs.
FEATURE = "lyrics"

logger = logging.getLogger(__name__)


def configure(parser: argparse.ArgumentParser) -> None:
    """Declare this subcommand's arguments."""
    parser.add_argument(
        "--library",
        type=Path,
        metavar="DIR",
        help=f"the library holding the audio (default: ${home.LIBRARY_ROOT_VARIABLE} from "
        f"{home.env_file()} or the environment)",
    )
    parser.add_argument(
        "--manifest-dir",
        type=Path,
        default=home.path(home.MANIFESTS),
        metavar="DIR",
        help="where the live manifests are read from (default: %(default)s)",
    )
    parser.add_argument(
        "--cache",
        type=Path,
        default=home.path(home.LYRICS_CACHE),
        metavar="FILE",
        help="where LRCLIB's answers are kept (default: %(default)s)",
    )
    parser.add_argument(
        "--fingerprint-cache",
        type=Path,
        default=home.path(home.FINGERPRINT_CACHE),
        metavar="FILE",
        help="the library's fingerprints as last read, kept current for each file written, "
        "so a download run does not open it again (default: %(default)s)",
    )
    parser.add_argument(
        "--limit",
        type=_positive,
        metavar="N",
        help="ask about at most N songs, and write at most N files",
    )
    parser.add_argument(
        "--write",
        action="store_true",
        help="write each kept lyric into a file that holds no lyric (default: only count them)",
    )


def _positive(value: str) -> int:
    import argparse

    try:
        number = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"not a whole number: {value!r}") from exc
    if number < 1:
        raise argparse.ArgumentTypeError(f"must be at least 1, not {number}")
    return number


def run(args: argparse.Namespace) -> int:
    """Execute the subcommand, returning a process exit code."""
    from deadwax.lyrics import lrclib, runner
    from deadwax.lyrics.cache import CacheError, LyricsCache
    from deadwax.lyrics.pace import PaceError

    try:
        library = home.library_root(args.library, home.env_file())
    except home.MissingSettingError as exc:
        logger.error("%s", exc)
        return EXIT_FAILURE
    manifests = sorted(args.manifest_dir.glob("*.json"))
    try:
        with LyricsCache.open(args.cache) as cache:
            summary = runner.run(
                library_root=library,
                manifests=manifests,
                cache=cache,
                client=lrclib.client(args.cache),
                limit=args.limit,
                write=args.write,
                fingerprint_cache=args.fingerprint_cache,
            )
    except (CacheError, PaceError) as exc:
        logger.error("%s", exc)
        return EXIT_FAILURE
    if summary.wait_until is not None:
        logger.error(
            "LRCLIB refused a request earlier; nothing was asked. It may be asked again from %s.",
            runner.when(summary.wait_until),
        )
        if not args.write:
            return EXIT_FAILURE
    logger.info("%s", runner.coverage_line(summary))
    logger.info("%s", runner.write_line(summary, write=args.write))
    if summary.written.total():
        _scan()
    if summary.unwritten is not None:
        if summary.busy:
            logger.error(
                "a download is running, so no file was written; the answers asked are kept. "
                "Run --write again once it ends (%s)",
                summary.unwritten,
            )
        else:
            logger.error("no file was written; the answers asked are kept: %s", summary.unwritten)
    if summary.stopped is not None:
        logger.error("the pass ended early: %s. Run it again later to go on.", summary.stopped)
    failed = summary.wait_until, summary.unwritten, summary.stopped
    return EXIT_FAILURE if summary.failed or any(f is not None for f in failed) else EXIT_OK


def _scan() -> None:
    """One Navidrome scan for every file written, asked before the command exits.

    ``want`` alone only remembers a scan while another runs, and this process
    is about to go: ``flush`` waits for that one to end, with the patience
    ``acquire --watch`` has, and then asks.
    """
    from deadwax.acquire.watch import SCAN_FLUSH_SECONDS
    from deadwax.snapshot.transport import UrllibTransport
    from deadwax.sync.subsonic import NavidromeError, Scans, Subsonic, load_credentials

    try:
        credentials = load_credentials(home.env_file())
    except NavidromeError as exc:
        logger.warning(
            "a Navidrome scan is needed before the lyrics written show, and none was asked: %s",
            exc,
        )
        return
    scans = Scans(Subsonic(credentials, UrllibTransport()))
    scans.want()
    scans.flush(SCAN_FLUSH_SECONDS)


COMMAND = Command(
    name="lyrics",
    help="ask LRCLIB for each library song's lyrics, keep the answers and write them",
    configure=configure,
    run=run,
    features=lambda _: frozenset({FEATURE}),
)
