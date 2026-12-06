"""CLI wiring for the ``resolve`` module.

Module imports stay inside :func:`run`: the shell imports every ``cli.py``
eagerly to build ``--help``, so anything imported at module scope here is
imported even when the user asked about a different subcommand entirely.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import TYPE_CHECKING

from deadwax import home
from deadwax.command import EXIT_FAILURE, EXIT_OK, Command

if TYPE_CHECKING:
    import argparse

    from deadwax.resolve.by_name import ByName
    from deadwax.resolve.genres import Coverage, Fetched
    from deadwax.resolve.musicbrainz import MusicBrainzClient, RateLimiter
    from deadwax.resolve.runner import Summary

#: Not a secret, but the run does not start without it — see secrets/.env.example.
CONTACT_VARIABLE = "MUSICBRAINZ_CONTACT"

logger = logging.getLogger(__name__)


def configure(parser: argparse.ArgumentParser) -> None:
    """Declare this subcommand's arguments."""
    parser.add_argument(
        "manifests",
        nargs="*",
        type=Path,
        metavar="MANIFEST",
        help="manifest files to resolve; default: every .json in --manifest-dir",
    )
    parser.add_argument(
        "--manifest-dir",
        type=Path,
        default=home.path(home.MANIFESTS),
        metavar="DIR",
        help="where manifests are read from (default: %(default)s)",
    )
    parser.add_argument(
        "--cache",
        type=Path,
        default=home.path(home.MB_CACHE),
        metavar="FILE",
        help="ISRC to MBID and genre cache (default: %(default)s)",
    )
    parser.add_argument(
        "--env-file",
        type=Path,
        default=home.env_file(),
        metavar="FILE",
        help=f"where {CONTACT_VARIABLE} is read from (default: %(default)s)",
    )
    parser.add_argument(
        "--genres",
        action="store_true",
        help="after resolving, also fetch the genres of every resolved recording not yet "
        "cached, one request a second, for 'deadwax library --write' to tag files with, "
        "then search for the first artist, by name, of each song with no recording MBID "
        "that nothing else gives a genre. "
        "The first pass over a large library takes hours: run it apart from acquire. "
        "First reads the Genres column of the kept Spotify exports, asking nobody",
    )
    parser.add_argument(
        "--genre-exports",
        type=Path,
        default=home.path(home.EXPORTS),
        metavar="PATH",
        help="the Exportify CSVs whose Genres column --genres reads first: a CSV, a zip, "
        "or a directory read at any depth and into its zips (default: %(default)s)",
    )


def run(args: argparse.Namespace) -> int:
    """Execute the subcommand, returning a process exit code."""
    from deadwax.resolve import by_name, families, genres, runner
    from deadwax.resolve.cache import Cache, CacheError
    from deadwax.resolve.musicbrainz import MusicBrainzClient, MusicBrainzError, RateLimiter
    from deadwax.snapshot.transport import UrllibTransport
    from deadwax.sync.repository import RefusedError

    paths = args.manifests or sorted(args.manifest_dir.glob("*.json"))
    if not paths:
        logger.error(
            "no manifests in %s. Run 'deadwax snapshot' first, or name a manifest.",
            args.manifest_dir,
        )
        return EXIT_FAILURE
    try:
        # Before MusicBrainz is asked anything: what it answers is committed.
        repository = runner.repository_for(paths)
    except RefusedError as exc:
        logger.error("%s", exc)
        return EXIT_FAILURE
    tree = None
    if args.genres:
        try:
            # Before the first request: a family is never guessed around a bad row.
            tree = families.corrected(home.path(home.GENRE_CORRECTIONS))
            # Before the client: it needs no contact, and what it read is kept
            # whatever the MusicBrainz passes after it do.
            with Cache.open(args.cache) as cache:
                read = genres.read_exports(args.genre_exports, cache)
        except (families.CorrectionsError, OSError, CacheError) as exc:
            logger.error("%s", exc)
            return EXIT_FAILURE
        report_exports(read, args.genre_exports)
    contact = home.settings(args.env_file).get(CONTACT_VARIABLE)
    try:
        limiter = RateLimiter()
        client = MusicBrainzClient(contact, UrllibTransport(), limiter=limiter)
        with Cache.open(args.cache) as cache:
            summary = runner.resolve(paths, client=client, cache=cache, repository=repository)
            stopped = any(outcome.stopped for outcome in summary.outcomes)
            fetched = named = covered = None
            if args.genres and not stopped:
                recordings = genres.recordings_in(paths)
                fetched = genres.fetch(recordings, client=client, cache=cache)
            if fetched is not None and fetched.reason is None:
                names = by_name.names_in(paths, cache)
                named = by_name.fetch(names, client=name_client(contact, limiter), cache=cache)
            if args.genres:
                # Last, so it counts whatever the passes before it left in the cache.
                covered = genres.coverage(paths, cache)
    except (MusicBrainzError, CacheError) as exc:
        logger.error("%s", exc)
        return EXIT_FAILURE
    code = report(summary)
    if args.genres and stopped:
        logger.warning("genres were not fetched: the recordings stopped resolving first")
    if fetched is not None:
        code = report_genres(fetched) or code
    if named is not None:
        code = report_by_name(named) or code
    if covered is not None and tree is not None:
        report_coverage(covered)
        report_without_family(families.without_family(covered.chosen, tree))
    return code


def name_client(contact: str | None, limiter: RateLimiter) -> MusicBrainzClient:
    """The by-name pass's client: the MBID lookups' limiter, and every retry through it.

    Its transport retries nothing, so each shed request is waited out by the
    client, through the limiter, and the next one is spaced from it.
    """
    from deadwax.resolve.by_name import BUSY_RETRIES
    from deadwax.resolve.musicbrainz import MusicBrainzClient
    from deadwax.snapshot.transport import UrllibTransport

    return MusicBrainzClient(
        contact, UrllibTransport(max_retries=0), limiter=limiter, busy_retries=BUSY_RETRIES
    )


def report_exports(read: int, where: Path) -> None:
    """Log how many ISRCs the exports named genres for, or that there was no export."""
    from deadwax.snapshot import exportify

    if read:
        logger.info("genres: the exports in %s name genres for %d ISRC(s)", where, read)
    elif not exportify.export_files(where):
        logger.info("genres: no export was read from %s; MusicBrainz alone answers", where)
    else:
        logger.info("genres: no export in %s named a genre; MusicBrainz alone answers", where)


def report_coverage(covered: Coverage) -> None:
    """Log how many distinct songs of the manifests each rung supplies genres for."""
    from deadwax.resolve.genres import MIN_VOTES, Source

    supplied = covered.supplied
    logger.info(
        "genres: of %d song(s) in the manifests, %d have them from the Spotify exports, "
        "%d from their recording's genres with %d or more votes, %d from their artists' "
        "with %d or more, %d from their artist's other songs, %d from the artist of their "
        "artist's name, %d from their recording's with fewer, %d from their artists' with "
        "fewer, %d from the artist of their artist's name with fewer, and %d get nothing",
        covered.songs,
        supplied[Source.EXPORT],
        supplied[Source.RECORDING],
        MIN_VOTES,
        supplied[Source.ARTIST],
        MIN_VOTES,
        supplied[Source.ARTIST_SONGS],
        supplied[Source.ARTIST_BY_NAME],
        supplied[Source.RECORDING_FEW_VOTES],
        supplied[Source.ARTIST_FEW_VOTES],
        supplied[Source.ARTIST_BY_NAME_FEW_VOTES],
        covered.nothing,
    )


def report_without_family(nameless: list[tuple[str, int]]) -> None:
    """Log each chosen name with no family and how many songs carry it, most first:
    the rows ``genres.csv`` could add."""
    if not nameless:
        logger.info("genres: every chosen name has a family")
        return
    logger.info(
        "genres: %d chosen name(s) have no family; a row in %s gives one a parent:\n%s",
        len(nameless),
        home.GENRE_CORRECTIONS,
        "\n".join(f"  {name} — {songs} song(s)" for name, songs in nameless),
    )


def report_genres(fetched: Fetched) -> int:
    """Log what the genre pass fetched. Returns the exit code."""
    logger.info("genres: %d fetched, %d from cache", fetched.fetched, fetched.from_cache)
    if fetched.reason is None:
        return EXIT_OK
    logger.error(
        "genres stopped: %s. Everything fetched so far is cached; re-run to carry on.",
        fetched.reason,
    )
    return EXIT_FAILURE


def report_by_name(named: ByName) -> int:
    """Log what the search by artist name found, listing each name accepted. Returns the code.

    Every accepted name is listed with its artist: accepted on one candidate,
    with no title checked, a name MusicBrainz holds only for somebody else is
    found by reading this list, and corrected by clearing its row. A name
    several artists share is listed with the title that settled it (#231).
    """
    logger.info(
        "genres by artist name: %d searched, %d from cache; %d accepted on their one "
        "candidate, %d shared by several artists and settled by a title, %d unmatched",
        named.asked,
        named.from_cache,
        len(named.accepted),
        len(named.settled),
        named.unmatched,
    )
    if named.accepted:
        logger.info(
            "genres by artist name: accepted on one candidate, with no title checked:\n%s",
            "\n".join(f"  {found.name} — {found.artist_mbid}" for found in named.accepted),
        )
    if named.settled:
        logger.info(
            "genres by artist name: shared by several artists, settled by a title:\n%s",
            "\n".join(
                f"  {found.name} — {found.artist_mbid}, credited on {found.title!r}"
                for found in named.settled
            ),
        )
    if named.reason is None:
        return EXIT_OK
    logger.error(
        "the search by artist name stopped: %s. Every name answered so far is cached; "
        "re-run to carry on.",
        named.reason,
    )
    return EXIT_FAILURE


def report(summary: Summary) -> int:
    """Log what the run resolved, reused and could not match. Returns the exit code."""
    for outcome in summary.outcomes:
        if outcome.reason is None:
            logger.info(
                "%s: %d resolved, %d from cache%s",
                outcome.path,
                outcome.resolved,
                outcome.from_cache,
                "" if outcome.written else " (unchanged)",
            )
    for outcome in summary.failed:
        logger.error("%s: %s", outcome.path, outcome.reason)
    if summary.commit is not None:
        logger.info("committed the MBIDs filled in as %s", summary.commit)

    unmatched = summary.unmatched
    if unmatched:
        logger.warning(
            "%d ISRC(s) have no MusicBrainz recording yet; they stay in the manifest "
            "and a later run will retry them:\n%s",
            len(unmatched),
            "\n".join(f"  {path}: {track.isrc} — {track.describe()}" for path, track in unmatched),
        )
    return EXIT_FAILURE if summary.failed else EXIT_OK


COMMAND = Command(
    name="resolve",
    help="map manifest ISRCs to MusicBrainz Recording MBIDs and commit them, and fetch "
    "their genres",
    configure=configure,
    run=run,
)
