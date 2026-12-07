"""CLI wiring for the ``sync`` module.

Module imports stay inside :func:`run`: the shell imports every ``cli.py``
eagerly to build ``--help``, so anything imported at module scope here is
imported even when the user asked about a different subcommand entirely.
"""

from __future__ import annotations

import argparse
import logging
import math
import signal
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING

from deadwax import home
from deadwax.command import EXIT_FAILURE, EXIT_OK, Command

if TYPE_CHECKING:
    from collections.abc import Generator
    from types import FrameType

    from deadwax.sync.audiobooks import AudiobookLibrary
    from deadwax.sync.deletion import Queue
    from deadwax.sync.listening import Listening
    from deadwax.sync.runner import Context, Outcome, Unmapped

#: Seconds between two passes of --watch: a phone edit is in its manifest
#: within a minute, at one getPlaylists a pass while nothing changes.
DEFAULT_INTERVAL_SECONDS = 30.0

#: Ctrl-C, a kill, and tmux closing the pane: each ends --watch between two
#: manifests rather than between a manifest's write and its commit.
STOP_SIGNALS = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)

#: Names --watch never adopts, as case-insensitive shell patterns: what the
#: playlist plugins create in the owner's account, as ordinary playlists the
#: server cannot tell from the owner's own. The ListenBrainz Daily Playlist
#: plugin's default names start "ListenBrainz", and whatever it is told to call
#: them, ListenBrainz's own playlists keep these words; NaviBeat Mixes puts an
#: orange circle before the name of every mix it builds. ``radio-*`` is what
#: ``deadwax radio`` names its playlists, which covers the moment between
#: creating one and marking it; the cost is that a playlist the owner names
#: ``radio-…`` is never adopted either.
DEFAULT_NEVER_ADOPT = (
    "ListenBrainz *",
    "*Daily Jams*",
    "*Weekly Jams*",
    "*Weekly Exploration*",
    "\N{LARGE ORANGE CIRCLE} *",
    "radio-*",
)

logger = logging.getLogger(__name__)


def configure(parser: argparse.ArgumentParser) -> None:
    """Declare this subcommand's arguments."""
    parser.add_argument(
        "manifest",
        metavar="MANIFEST",
        nargs="?",
        help="with --once, the manifest to sync: its name, such as 'chill', or the path to "
        "its .json",
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument(
        "--once",
        action="store_true",
        help="do one round trip for MANIFEST and exit, creating its playlist if it has none",
    )
    mode.add_argument(
        "--watch",
        action="store_true",
        help="keep every manifest whose playlist exists in step with it, and adopt the "
        "playlists made in the app, until stopped",
    )
    mode.add_argument(
        "--push-all",
        action="store_true",
        help="do one round trip for every manifest this checkout has synced, recreating "
        "each playlist that is gone: how a wiped or restored server is put back",
    )
    mode.add_argument(
        "--migrate",
        action="store_true",
        help="hand every playlist Navidrome imports from a rendered .m3u8 over to the sync, "
        "keeping its ID: once, with auto-import already off",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="with --migrate, list every change it would make and make none",
    )
    parser.add_argument(
        "--interval",
        type=_seconds,
        default=DEFAULT_INTERVAL_SECONDS,
        metavar="SECONDS",
        help=f"with --watch, the pause between two passes (default: {DEFAULT_INTERVAL_SECONDS:g})",
    )
    parser.add_argument(
        "--never-adopt",
        action="append",
        default=[],
        metavar="PATTERN",
        help="with --watch, never adopt a playlist whose name matches this shell pattern, "
        "ignoring case. Repeatable, and in addition to the names the ListenBrainz and "
        "NaviBeat plugins give their playlists",
    )
    parser.add_argument(
        "--manifest-dir",
        type=Path,
        default=home.path(home.MANIFESTS),
        metavar="DIR",
        help="where a manifest named without a path is found (default: %(default)s)",
    )
    parser.add_argument(
        "--library",
        type=Path,
        metavar="DIR",
        help="the library: what tells a song whose file is gone from one taken out, and "
        f"whose tags describe a song added in the app (default: "
        f"${home.LIBRARY_ROOT_VARIABLE} from --env-file or the environment)",
    )
    parser.add_argument(
        "--env-file",
        type=Path,
        default=home.env_file(),
        metavar="FILE",
        help="Navidrome credentials and the library (default: %(default)s)",
    )
    parser.add_argument(
        "--state-dir",
        type=Path,
        default=home.path(home.SYNC_STATE),
        metavar="DIR",
        help="what was last pushed, per manifest, and the plays seen (default: %(default)s)",
    )


def run(args: argparse.Namespace) -> int:
    """Execute the subcommand, returning a process exit code."""
    from deadwax.library.banned import BannedError
    from deadwax.snapshot.manifest import ManifestError
    from deadwax.snapshot.transport import UrllibTransport
    from deadwax.sync import runner
    from deadwax.sync.repository import RefusedError, Repository
    from deadwax.sync.rows import Library
    from deadwax.sync.state import StateError
    from deadwax.sync.subsonic import NativePaths, NavidromeError, Subsonic, load_credentials

    if args.dry_run and not args.migrate:
        logger.error("--dry-run goes with --migrate; --once and --watch have no dry run")
        return EXIT_FAILURE
    if args.once and args.manifest is None:
        logger.error("sync --once needs the MANIFEST to sync; --watch keeps all of them in step")
        return EXIT_FAILURE
    try:
        args.library = home.library_root(args.library, args.env_file)
    except home.MissingSettingError as exc:
        logger.error("%s", exc)
        return EXIT_FAILURE
    from deadwax.sync.audiobooks import WrongLibrary

    if args.watch:
        return _watch(args)
    if args.push_all:
        return _push_all(args)
    if args.migrate:
        return _migrate(args)
    path = manifest_path(args.manifest, args.manifest_dir)
    try:
        credentials = load_credentials(args.env_file)
        transport = UrllibTransport()
        listening = _listening(args)
        outcome = runner.sync_once(
            path,
            server=Subsonic(credentials, transport, heard=listening.heard),
            native=NativePaths(credentials, transport),
            repository=Repository.for_home(home.home(), path),
            state_dir=args.state_dir,
            library=Library(args.library),
            listening=listening,
            audiobooks=_audiobooks(args),
        )
    except (
        BannedError,
        ManifestError,
        NavidromeError,
        RefusedError,
        StateError,
        runner.SyncError,
        WrongLibrary,
        OSError,
    ) as exc:
        logger.error("%s: %s", path, exc)
        return EXIT_FAILURE
    return report(outcome)


def _push_all(args: argparse.Namespace) -> int:
    """One round trip for every manifest with a sync state: each gone playlist made again.

    A lost server stops ``--watch`` before it archives anything; this is what
    puts the playlists back. All of them in one go, because a watch started
    with only some of them back reads the rest as deleted in the app.
    """
    if args.manifest is not None:
        logger.error("sync --push-all syncs every synced manifest and takes no MANIFEST")
        return EXIT_FAILURE
    paths = _synced(args.manifest_dir, args.state_dir)
    if not paths:
        logger.error(
            "no manifest in %s has a sync state in %s, so none had a playlist to put back; "
            "'deadwax sync --once NAME' makes one",
            args.manifest_dir,
            args.state_dir,
        )
        return EXIT_FAILURE
    context = _push_context(args)
    if context is None:
        return EXIT_FAILURE
    try:
        failed = _push_each(context, paths)
    finally:
        context.record_plays()
    if failed:
        logger.error("%d of %d not put back: %s", len(failed), len(paths), ", ".join(failed))
        return EXIT_FAILURE
    logger.info("all %d synced manifest(s) have their playlist", len(paths))
    return EXIT_OK


def _migrate(args: argparse.Namespace) -> int:
    """Hand the file-synced playlists over: plan them all, then carry the plan out."""
    from deadwax.snapshot.manifest import ManifestError
    from deadwax.snapshot.transport import UrllibTransport
    from deadwax.sync import migrate
    from deadwax.sync.runner import SyncError
    from deadwax.sync.state import StateError
    from deadwax.sync.subsonic import NativePlaylists, NavidromeError, load_credentials

    if args.manifest is not None:
        logger.error("sync --migrate hands over every file-synced playlist and takes no MANIFEST")
        return EXIT_FAILURE
    context = _push_context(args)
    if context is None:
        return EXIT_FAILURE
    try:
        native = NativePlaylists(load_credentials(args.env_file), UrllibTransport())
        found = migrate.plan(context, native, args.state_dir)
        migrate.report(found)
        if args.dry_run:
            logger.info("dry run: nothing was changed")
        else:
            migrate.carry_out(found, context, native, args.state_dir)
    except (ManifestError, NavidromeError, StateError, SyncError, OSError) as exc:
        logger.error("the migration stopped: %s", exc)
        return EXIT_FAILURE
    finally:
        context.record_plays()
    if not args.dry_run and found.handovers:
        logger.info("now 'deadwax sync --push-all' pushes what each base lacks, then --watch")
    return EXIT_FAILURE if found.refusals else EXIT_OK


def _synced(manifest_dir: Path, state_dir: Path) -> list[Path]:
    """The manifests this checkout has made a playlist for."""
    from deadwax.snapshot.manifest import MANIFEST_SUFFIX
    from deadwax.sync import state

    return [
        path
        for path in sorted(manifest_dir.glob(f"*{MANIFEST_SUFFIX}"))
        if state.path_for(state_dir, path.stem).exists()
    ]


def _push_context(args: argparse.Namespace) -> Context | None:
    """One pass's reading of the server, or ``None`` having logged why there is none."""
    from deadwax.snapshot.transport import UrllibTransport
    from deadwax.sync.repository import RefusedError, Repository
    from deadwax.sync.rows import Library
    from deadwax.sync.runner import Context
    from deadwax.sync.subsonic import NativePaths, NavidromeError, Subsonic, load_credentials

    try:
        credentials = load_credentials(args.env_file)
        repository = Repository.for_home(home.home(), args.manifest_dir)
        repository.check_branch()
    except (NavidromeError, RefusedError) as exc:
        logger.error("%s", exc)
        return None
    transport = UrllibTransport()
    listening = _listening(args)
    return Context(
        args.manifest_dir,
        server=Subsonic(credentials, transport, heard=listening.heard),
        native=NativePaths(credentials, transport),
        repository=repository,
        state_dir=args.state_dir,
        library=Library(args.library),
        listening=listening,
        audiobooks=_audiobooks(args),
    )


def _audiobooks(args: argparse.Namespace) -> AudiobookLibrary:
    """The audiobook library ``DEADWAX_AUDIOBOOK_LIBRARY`` names, whose parts are named as such."""
    from deadwax.sync.audiobooks import AudiobookLibrary

    return AudiobookLibrary.named_in(home.settings(args.env_file))


def _listening(args: argparse.Namespace) -> Listening:
    """The record of plays, below the sync states: read once, when the sync starts."""
    from deadwax.sync.listening import Listening, path_in

    return Listening(path_in(args.state_dir))


def _push_each(context: Context, paths: list[Path]) -> list[str]:
    """Round-trip each manifest, between two of them if stopped. Returns those not put back."""
    from deadwax.library.banned import BannedError
    from deadwax.snapshot.manifest import ManifestError
    from deadwax.sync.audiobooks import WrongLibrary
    from deadwax.sync.repository import RefusedError
    from deadwax.sync.runner import SyncError
    from deadwax.sync.state import StateError
    from deadwax.sync.subsonic import NavidromeError

    failed: list[str] = []
    stop = threading.Event()
    with _stopped_by_signals(stop):
        for index, path in enumerate(paths):
            if stop.is_set():
                logger.info("stopped before %s", path.stem)
                return failed + [rest.stem for rest in paths[index:]]
            try:
                code = report(context.sync(path))
            except (
                BannedError,
                ManifestError,
                NavidromeError,
                RefusedError,
                StateError,
                SyncError,
                OSError,
            ) as exc:
                logger.error("%s: %s", path, exc)
                code = EXIT_FAILURE
            except WrongLibrary as exc:
                logger.error("%s", exc)
                return [rest.stem for rest in paths[index:]] + failed
            if code != EXIT_OK:
                failed.append(path.stem)
    return failed


def _watch(args: argparse.Namespace) -> int:
    from deadwax.snapshot.transport import UrllibTransport
    from deadwax.sync.audiobooks import WrongLibrary
    from deadwax.sync.lifecycle import ServerLost
    from deadwax.sync.repository import RefusedError, Repository
    from deadwax.sync.subsonic import NativePaths, NavidromeError, Subsonic, load_credentials
    from deadwax.sync.watch import Watch

    if args.manifest is not None:
        logger.error(
            "sync --watch keeps every manifest in step and takes no MANIFEST; "
            "'deadwax sync --once %s' syncs that one",
            args.manifest,
        )
        return EXIT_FAILURE
    try:
        credentials = load_credentials(args.env_file)
        repository = Repository.for_home(home.home(), args.manifest_dir)
        repository.check_branch()
    except (NavidromeError, RefusedError) as exc:
        logger.error("%s", exc)
        return EXIT_FAILURE
    queue = delete_queue(args)
    if queue is None:
        return EXIT_FAILURE
    transport = UrllibTransport()
    listening = _listening(args)
    watch = Watch(
        args.manifest_dir,
        server=Subsonic(credentials, transport, heard=listening.heard),
        native=lambda: NativePaths(credentials, transport),
        repository=repository,
        state_dir=args.state_dir,
        library_root=args.library,
        report=report,
        never_adopt=(*DEFAULT_NEVER_ADOPT, *args.never_adopt),
        listening=listening,
        delete_queue=queue,
        audiobooks=_audiobooks(args),
    )
    stop = threading.Event()
    logger.info("watching %s every %gs", args.manifest_dir, args.interval)
    with _stopped_by_signals(stop):
        try:
            watch.run(stop, args.interval)
        except (ServerLost, WrongLibrary) as exc:
            logger.error("%s", exc)
            return EXIT_FAILURE
    logger.info("stopped")
    return EXIT_OK


def delete_queue(args: argparse.Namespace) -> Queue | None:
    """The delete queue, from the env file and the environment, or ``None`` having said why.

    An archive inside the library is refused: Navidrome would go on serving
    every file moved there, and the library index would go on finding it.
    """
    from deadwax.library import archive
    from deadwax.sync import deletion

    values = home.settings(args.env_file)
    name = values.get(deletion.DELETE_PLAYLIST_VARIABLE, "").strip()
    configured = home.setting_path(deletion.ARCHIVE_ROOT_VARIABLE, values)
    root = configured or archive.default_root(args.library)
    library = args.library.resolve()
    if root.resolve() == library or root.resolve().is_relative_to(library):
        logger.error(
            "%s=%s is inside the library %s, where Navidrome would go on serving every file "
            "deleted into it. Put the archive beside the library instead.",
            deletion.ARCHIVE_ROOT_VARIABLE,
            root,
            args.library,
        )
        return None
    return deletion.Queue(name or deletion.DEFAULT_DELETE_PLAYLIST, root)


@contextmanager
def _stopped_by_signals(stop: threading.Event) -> Generator[None]:
    """Turn the stop signals into ``stop`` while the loop runs. A second one stops at once."""

    def handle(number: int, frame: FrameType | None) -> None:
        if stop.is_set():
            raise KeyboardInterrupt
        stop.set()

    previous = {number: signal.signal(number, handle) for number in STOP_SIGNALS}
    try:
        yield
    finally:
        for number, handler in previous.items():
            signal.signal(number, handler)


def _seconds(value: str) -> float:
    try:
        seconds = float(value)
    except ValueError:
        seconds = 0.0
    # Bounded above too: a pause threading cannot wait for would end --watch
    # with an OverflowError after its first pass.
    if not (seconds > 0 and math.isfinite(seconds) and seconds <= threading.TIMEOUT_MAX):
        raise argparse.ArgumentTypeError(f"{value!r} is not a positive number of seconds")
    return seconds


def manifest_path(name: str, manifest_dir: Path) -> Path:
    """A bare name is a manifest in ``manifest_dir``; anything path-shaped is a path."""
    candidate = Path(name)
    if candidate.suffix == ".json" or len(candidate.parts) > 1:
        return candidate
    return manifest_dir / f"{name}.json"


def report(outcome: Outcome) -> int:
    """Log what the round trip did and what it could not. Returns the exit code."""
    name = outcome.path.stem
    if outcome.unmapped:
        logger.error(
            "%s: %d song(s) in the Navidrome playlist could not be mapped to a deadwax "
            "identity, so %s was neither written nor committed:\n%s",
            name,
            len(outcome.unmapped),
            outcome.path,
            "\n".join(_unmapped_line(entry) for entry in outcome.unmapped),
        )
        if any(entry.audiobook for entry in outcome.unmapped):
            logger.error(
                "%s: a music playlist cannot hold a part of an audiobook; take each one out of "
                "the playlist in the app and the sync continues with the next round",
                name,
            )
        if outcome.audiobooks_unknown is not None:
            logger.warning("%s: %s", name, outcome.audiobooks_unknown)
        return EXIT_FAILURE
    if outcome.unbuildable:
        logger.error(
            "%s: %d song(s) added in Navidrome could not be written as manifest rows, so %s "
            "was neither written nor committed:\n%s",
            name,
            len(outcome.unbuildable),
            outcome.path,
            "\n".join(f"  {e.song.describe()} — {e.reason}" for e in outcome.unbuildable),
        )
        return EXIT_FAILURE
    _report_changes(outcome)
    _report_refused(outcome)
    _report_left_library(outcome)
    _report_pending(outcome)
    return EXIT_OK


def _unmapped_line(entry: Unmapped) -> str:
    if entry.audiobook:
        return f"  {entry.position}. {entry.song.describe()} — an audiobook part, not a song"
    return (
        f"  {entry.position}. {entry.song.describe()} — no MusicBrainz ID a manifest "
        "carries, no ISRC, and no deadwax key in its file name"
    )


def _report_changes(outcome: Outcome) -> None:
    name = outcome.path.stem
    if _report_held_back(outcome) or _report_lifecycle(outcome):
        return
    if outcome.created:
        logger.info(
            "%s: created the Navidrome playlist with %d song(s); %s is unchanged",
            name,
            outcome.pushed or 0,
            outcome.path,
        )
        return
    merged = outcome.merged
    if outcome.commit is not None and merged is not None:
        changes = [f"+{len(merged.added)} -{len(merged.removed)}"] if merged.changed else []
        if merged.reordered:
            changes.append("reordered")
        if outcome.renamed is not None:
            changes.append(f"renamed to {outcome.renamed!r}")
        logger.info(
            "%s: %s from Navidrome, committed as %s", name, ", ".join(changes), outcome.commit
        )
    if outcome.raced:
        logger.warning(
            "%s: the playlist changed while this run was syncing it, so nothing was pushed. "
            "The next run carries the new edits over.",
            name,
        )
    elif outcome.refilled and outcome.pushed is not None:
        logger.warning(
            "%s: the playlist answered with no songs, though songs had been pushed to it. "
            "That is a server losing them, not an edit, so it was refilled with %d song(s) "
            "from the manifest, which is unchanged.",
            name,
            outcome.pushed or 0,
        )
    elif outcome.pushed is not None:
        logger.info("%s: pushed %d song(s) to Navidrome", name, outcome.pushed)
    elif outcome.commit is None:
        logger.info("%s: already in sync", name)


def _report_lifecycle(outcome: Outcome) -> bool:
    """Say that a playlist was adopted or a manifest archived. Returns whether either was."""
    name = outcome.path.stem
    if outcome.adopted:
        logger.info(
            "%s: adopted a playlist created in Navidrome, with %d song(s), as %s, committed as %s",
            name,
            len(outcome.song_ids or ()),
            outcome.path,
            outcome.commit,
        )
        return True
    if outcome.archived is not None:
        logger.info(
            "%s: its playlist was deleted in Navidrome, so %s moved to %s, committed as %s",
            name,
            outcome.path,
            outcome.archived,
            outcome.commit,
        )
        return True
    return False


def _report_held_back(outcome: Outcome) -> bool:
    """Say why a round trip changed nothing on purpose. Returns whether it did."""
    name = outcome.path.stem
    if outcome.manifest_changed:
        logger.warning(
            "%s: %s changed on disk while this run was syncing it, so nothing was written "
            "or pushed. The next run merges the new version.",
            name,
            outcome.path,
        )
        return True
    if outcome.held:
        logger.warning(
            "%s: %d song(s) are gone from the playlist since the last push, more than half "
            "of it. Nothing was changed: they are removed from the manifest only if the "
            "next run finds the same.\n%s",
            name,
            len(outcome.held),
            "\n".join(f"  {track.describe()}" for track in outcome.held),
        )
        return True
    return False


def _report_refused(outcome: Outcome) -> None:
    """Name every banned song somebody put back in the playlist, which the push takes out."""
    if not outcome.refused:
        return
    logger.warning(
        "%s: %d song(s) added to the playlist are banned in banned.csv, deleted from the "
        "phone, so they were not added to %s and are taken out of the playlist again: %s. "
        "To have one back, delete its row from banned.csv and move its file back from the "
        "archive.",
        outcome.path.stem,
        len(outcome.refused),
        outcome.path,
        ", ".join(outcome.refused),
    )


def _report_left_library(outcome: Outcome) -> None:
    """Name every row kept because its file went, rather than because nobody removed it."""
    left = outcome.merged.left_library if outcome.merged is not None else ()
    if not left:
        return
    logger.warning(
        "%s: %d song(s) left the playlist while their file is missing from the library, "
        "on disk or in Navidrome's listing. A lost file is not an edit, so they stay in "
        "the manifest, and out of the playlist until the file is back:\n%s",
        outcome.path.stem,
        len(left),
        "\n".join(f"  {track.describe()}" for track in left),
    )


def _report_pending(outcome: Outcome) -> None:
    """Name every row left out of the playlist. Leaving one out silently is the bug."""
    if not outcome.pending:
        return
    logger.warning(
        "%s: %d track(s) are in the manifest but not in the playlist. They keep their "
        "place in the manifest:\n%s",
        outcome.path.stem,
        len(outcome.pending),
        "\n".join(f"  {track.describe()} — {reason}" for track, reason in outcome.pending),
    )


COMMAND = Command(
    name="sync",
    help="carry a playlist's edits in Navidrome into its manifest, and back",
    configure=configure,
    run=run,
)
