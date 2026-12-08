"""CLI wiring for the ``snapshot`` module.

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
    from collections.abc import Callable, Mapping

    from deadwax.snapshot.runner import Summary

logger = logging.getLogger(__name__)


def configure(parser: argparse.ArgumentParser) -> None:
    """Declare this subcommand's arguments."""
    parser.add_argument(
        "targets",
        nargs="*",
        metavar="PLAYLIST",
        help=(
            "playlist id, open.spotify.com URL or spotify: URI to capture; "
            "default: every playlist you own, plus liked songs"
        ),
    )
    parser.add_argument(
        "--manifest-dir",
        type=Path,
        default=home.path(home.MANIFESTS),
        metavar="DIR",
        help="where manifests are written (default: %(default)s)",
    )
    parser.add_argument(
        "--env-file",
        type=Path,
        default=home.env_file(),
        metavar="FILE",
        help="credentials file (default: %(default)s)",
    )
    parser.add_argument(
        "--no-liked",
        action="store_true",
        help="skip liked songs (which are captured only when no playlist is named)",
    )
    parser.add_argument(
        "--authorize",
        action="store_true",
        help="run the one-time browser authorisation and print the refresh token",
    )
    parser.add_argument(
        "--from-youtube",
        metavar="URL",
        help=(
            "import a public or unlisted YouTube playlist instead of calling the "
            "Spotify API: a playlist URL or bare id. Needs no credentials and reads "
            "no cookies. Private playlists are refused"
        ),
    )
    parser.add_argument(
        "--from-csv",
        type=Path,
        metavar="PATH",
        help=(
            "import Exportify CSV exports instead of calling the API: a .csv, a "
            "directory of them, or the .zip that Export All produces. Needs no "
            "credentials and makes no network request"
        ),
    )
    parser.add_argument(
        "--commit",
        action="store_true",
        help=(
            "with --from-csv or --from-youtube: commit every manifest the import wrote in one "
            "commit, under the lock sync and request share, and note each for sync --watch "
            "to create its playlist. An existing manifest is never overwritten; it is "
            "skipped and named. Says how long acquire will take to fetch the songs"
        ),
    )
    parser.add_argument(
        "--library",
        type=Path,
        metavar="DIR",
        help=f"--commit: the music library the forecast counts songs in (default: "
        f"${home.LIBRARY_ROOT_VARIABLE} from --env-file or the environment)",
    )
    parser.add_argument(
        "--state-dir",
        type=Path,
        default=home.path(home.SYNC_STATE),
        metavar="DIR",
        help="--commit: the sync's state directory, where each import is noted "
        "(default: %(default)s)",
    )


def run(args: argparse.Namespace) -> int:
    """Execute the subcommand, returning a process exit code."""
    from deadwax.snapshot import auth, authorize, exportify, runner
    from deadwax.snapshot.spotify import SpotifyClient
    from deadwax.snapshot.transport import SpotifyError, UrllibTransport

    if args.from_youtube is not None and args.from_csv is not None:
        logger.error("--from-youtube and --from-csv are two different imports; run one at a time")
        return EXIT_FAILURE
    if args.commit and args.from_youtube is None and args.from_csv is None:
        logger.error("--commit commits an import: use it with --from-csv or --from-youtube")
        return EXIT_FAILURE
    if args.from_youtube is not None:
        return import_youtube(args)
    if args.from_csv is not None:
        if args.authorize or args.targets:
            # Neither means anything without the API: --authorize exists to get a
            # token this path never uses, and a target names a playlist to fetch.
            logger.error(
                "--from-csv takes no playlist arguments and cannot be used with --authorize"
            )
            return EXIT_FAILURE

        def from_csv(manifest_dir: Path) -> Summary:
            return exportify.import_exports(args.from_csv, manifest_dir=manifest_dir)

        try:
            if args.commit:
                return import_committed(args, from_csv, args.from_csv.name)
            return report(from_csv(args.manifest_dir))
        except exportify.ExportError as exc:
            logger.error("%s", exc)
            return EXIT_FAILURE

    transport = UrllibTransport()
    try:
        credentials = auth.load_credentials(args.env_file)
        if args.authorize:
            refresh_token = authorize.authorize(credentials, transport)
            logger.info(
                "Authorised. Add this to %s as SPOTIFY_REFRESH_TOKEN. It is a password, "
                "and it is now in this terminal's scrollback:\n%s",
                args.env_file,
                refresh_token,
            )
            return EXIT_OK
        client = SpotifyClient(auth.access_token(credentials, transport), transport)
        summary = runner.snapshot(
            client,
            manifest_dir=args.manifest_dir,
            targets=args.targets,
            # Naming a playlist means that playlist. Sweeping the account is
            # what also sweeps up liked songs.
            include_liked=not args.no_liked and not args.targets,
        )
    except (auth.CredentialsError, SpotifyError) as exc:
        logger.error("%s", exc)
        return EXIT_FAILURE
    return report(summary)


def import_youtube(args: argparse.Namespace) -> int:
    """Import one YouTube playlist. Reaches no Spotify credential and no cookie jar."""
    from deadwax.acquire.processes import Subprocess, ToolUnavailableError
    from deadwax.snapshot import youtube

    if args.authorize or args.targets:
        # Neither means anything here: --authorize gets a Spotify token this
        # path never uses, and a target names a Spotify playlist to fetch.
        logger.error(
            "--from-youtube takes the playlist URL as its own value; it takes no playlist "
            "arguments and cannot be used with --authorize"
        )
        return EXIT_FAILURE
    runner = Subprocess()

    def from_youtube(manifest_dir: Path) -> Summary:
        return youtube.import_playlist(args.from_youtube, manifest_dir=manifest_dir, runner=runner)

    try:
        if args.commit:
            source = f"YouTube playlist {youtube.parse_playlist_id(args.from_youtube)}"
            return import_committed(args, from_youtube, source)
        summary = from_youtube(args.manifest_dir)
    except ToolUnavailableError as exc:
        logger.error("%s", exc)
        return EXIT_FAILURE
    return report(summary)


def import_committed(
    args: argparse.Namespace, importer: Callable[[Path], Summary], source: str
) -> int:
    """Import into a scratch directory, then commit it in one commit and note it (#139).

    The checkout is checked before the import is read, so a run that could
    never commit asks nobody anything; it is checked again under the lock.
    """
    import tempfile

    from deadwax.acquire.cli import DEFAULT_TRACK_LIMIT
    from deadwax.snapshot import committing, forecast
    from deadwax.sync import imports
    from deadwax.sync.repository import RefusedError, Repository

    try:
        library = home.library_root(args.library, args.env_file)
    except home.MissingSettingError as exc:
        logger.error("nothing was imported: %s", exc)
        return EXIT_FAILURE
    try:
        args.manifest_dir.mkdir(parents=True, exist_ok=True)
        repository = Repository.for_home(home.home(), args.manifest_dir)
        repository.check_branch()
        with tempfile.TemporaryDirectory(prefix="deadwax-import-") as scratch:
            staged = importer(Path(scratch))
            landed = committing.commit(
                staged,
                manifest_dir=args.manifest_dir,
                repository=repository,
                noting=imports.directory_in(args.state_dir),
                source=source,
            )
    except (OSError, RefusedError) as exc:
        logger.error("nothing was committed: %s", exc)
        return EXIT_FAILURE
    placed = set(landed.placed)
    others = [path for path in sorted(args.manifest_dir.glob("*.json")) if path not in placed]
    found = forecast.forecast(landed.placed, library, others=others)
    filling = {entry.stem: forecast.report_playlist(entry) for entry in found.playlists}
    code = report(landed.summary, filling=filling)
    if landed.commit is not None:
        logger.info(
            "committed %d manifest(s) as %s; sync --watch creates their playlists on its next "
            "round, and the commit starts acquire --watch on their songs",
            len(landed.placed),
            landed.commit,
        )
    else:
        logger.info("nothing new to commit")
    forecast.report(found, selection=home.path(home.SELECTION), limit=DEFAULT_TRACK_LIMIT)
    return code


def report(summary: Summary, *, filling: Mapping[str, str] | None = None) -> int:
    """Log what the run captured, skipped and could not read. Returns the exit code.

    ``filling`` says, by manifest stem, how much of each playlist is on disk.
    """
    for outcome in summary.written:
        full = (filling or {}).get(outcome.path.stem if outcome.path else "")
        logger.info(
            "%s: %d tracks -> %s%s",
            outcome.name,
            outcome.track_count,
            outcome.path,
            f" ({full})" if full else "",
        )
    for outcome in summary.skipped:
        logger.info("skipped %s: %s", outcome.name, outcome.reason)
    for outcome in summary.failed:
        logger.error("failed %s: %s", outcome.name, outcome.reason)

    unidentified = summary.needing_identification
    if unidentified:
        logger.warning(
            "%d track(s) have no ISRC and need manual identification:\n%s",
            len(unidentified),
            "\n".join(f"  {playlist}: {track.describe()}" for playlist, track in unidentified),
        )
    _report_imported(summary)
    return EXIT_FAILURE if summary.failed else EXIT_OK


def _report_imported(summary: Summary) -> None:
    """The two things a YouTube import has to say out loud.

    Both are cases where the manifest holds the best available answer and the
    best available answer is not a good one. Neither is a failure -- the row is
    written either way -- and neither may be left for somebody to discover by
    noticing a wrong artist in Navidrome months later.
    """
    unavailable = summary.unavailable
    if unavailable:
        logger.warning(
            "%d entr(ies) are deleted, private or otherwise unavailable. They keep their "
            "position with what metadata survived, and can be re-acquired from any other "
            "upload of the same recording:\n%s",
            len(unavailable),
            "\n".join(f"  {playlist}: {track.describe()}" for playlist, track in unavailable),
        )
    guessed = summary.needing_names
    if guessed:
        logger.warning(
            "%d track(s) have a video title that would not split into an artist and a "
            "title, so the uploader is standing in as the artist. Correct them in the "
            "manifest if it matters -- the identity is derived from what is there:\n%s",
            len(guessed),
            "\n".join(f"  {playlist}: {track.describe()}" for playlist, track in guessed),
        )


COMMAND = Command(
    name="snapshot",
    help="capture Spotify or YouTube playlists into a manifest",
    configure=configure,
    run=run,
)
