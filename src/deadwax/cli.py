"""The ``deadwax`` command-line shell.

argparse rather than a CLI framework: the shell does nothing a dependency would
do better, and every dependency here is one more thing that has to still install
in 2035 for an archive tool to remain runnable.
"""

from __future__ import annotations

import argparse
import logging
import sys
from typing import TYPE_CHECKING

from deadwax import __version__, features
from deadwax.acquire import cli as acquire_cli
from deadwax.command import EXIT_FAILURE, EXIT_NOT_IMPLEMENTED, Command
from deadwax.doctor import cli as doctor_cli
from deadwax.init import cli as init_cli
from deadwax.library import cli as library_cli
from deadwax.lyrics import cli as lyrics_cli
from deadwax.narrate import cli as narrate_cli
from deadwax.radio import cli as radio_cli
from deadwax.render import cli as render_cli
from deadwax.request import cli as request_cli
from deadwax.resolve import cli as resolve_cli
from deadwax.snapshot import cli as snapshot_cli
from deadwax.sync import cli as sync_cli

if TYPE_CHECKING:
    from collections.abc import Sequence

LOG_FORMAT = "%(levelname)s %(name)s: %(message)s"

#: A process that runs for days logs into a file read after the fact, where a
#: line without its time cannot be matched to what the owner saw on the phone.
LONG_RUNNING_LOG_FORMAT = f"%(asctime)s {LOG_FORMAT}"

#: Registration order is the order the modules run in a full pipeline, which is
#: also the order `--help` should read in.
COMMANDS: tuple[Command, ...] = (
    snapshot_cli.COMMAND,
    resolve_cli.COMMAND,
    acquire_cli.COMMAND,
    render_cli.COMMAND,
    library_cli.COMMAND,
    lyrics_cli.COMMAND,
    sync_cli.COMMAND,
    request_cli.COMMAND,
    radio_cli.COMMAND,
    narrate_cli.COMMAND,
    doctor_cli.COMMAND,
    init_cli.COMMAND,
)

logger = logging.getLogger("deadwax")


def build_parser(switches: features.Features | None = None) -> argparse.ArgumentParser:
    """Build the top-level parser with one subcommand per module.

    Every command is listed whatever ``switches`` says; one it switches off is
    marked as such in ``--help``.
    """
    parser = argparse.ArgumentParser(
        prog="deadwax",
        description="A playlist archive that outlives the players.",
    )
    parser.add_argument("--version", action="version", version=f"deadwax {__version__}")
    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="log at DEBUG level",
    )
    subparsers = parser.add_subparsers(dest="subcommand", metavar="<subcommand>", required=True)
    for command in COMMANDS:
        listed = command.help + _marked_off(command, switches)
        subparser = subparsers.add_parser(command.name, help=listed, description=listed)
        command.configure(subparser)
        subparser.set_defaults(command=command)
    return parser


class _NoFlags(argparse.Namespace):
    """The command line with no flags given: every one reads as absent, so ``--help``
    marks what the command needs before any flag asks for more."""

    def __getattr__(self, name: str) -> None:
        return None


def _marked_off(command: Command, switches: features.Features | None) -> str:
    """`` (off: books = false in deadwax.toml)`` for a command switched off as a whole.

    A switch covering only part of a command (:class:`features.Gate`) never marks
    it: ``snapshot`` with ``spotify-api`` off still imports a CSV.
    """
    if switches is None:
        return ""
    off = sorted(switches.off & command.features(_NoFlags()))
    if not off:
        return ""
    return f" (off: {', '.join(f'{name} = false' for name in off)} in {features.CONFIG})"


def log_format(args: argparse.Namespace) -> str:
    """Timed for ``--watch`` and ``--serve``, which run for days; bare for the rest."""
    long_running = getattr(args, "watch", False) or getattr(args, "serve", False)
    return LONG_RUNNING_LOG_FORMAT if long_running else LOG_FORMAT


def main(argv: Sequence[str] | None = None) -> int:
    """Run one subcommand. Returns the process exit code."""
    switches: features.Features | None = None
    problem: features.FeatureError | None = None
    try:
        switches = features.load(features.config_path())
    except features.FeatureError as exc:
        # Parsed first all the same, so --help still answers and names nothing off.
        problem = exc
    args = build_parser(switches).parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format=log_format(args),
        stream=sys.stderr,
    )
    command: Command = args.command
    if switches is None:
        logger.error("%s", problem)
        return EXIT_FAILURE
    # The whole command first: with it off, which of its parts was asked is moot.
    refusal = switches.refusal(command.name, sorted(command.features(args)))
    if refusal is None:
        refusal = switches.part_refusal(features.gated(command.name, args))
    if refusal is not None:
        logger.error("%s", refusal)
        return EXIT_FAILURE
    try:
        return command.run(args)
    except NotImplementedError as exc:
        # A skeleton subcommand is a known state, not a crash: report it the way
        # any other failed run is reported rather than as a traceback.
        logger.error("%s", exc)
        return EXIT_NOT_IMPLEMENTED
