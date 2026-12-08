"""``acquire --resume``, and the pause a run by hand honours (#143).

The pause a refusal leaves (#127) guards the home address, not one process, so
``--download`` refuses while it holds as the watch does. ``--resume`` is the one
way past it: it says why the pause was there, records the lift in
``cache/acquire/resumes.jsonl`` for ``doctor`` to count, and removes the marker,
which a running watch reads as a reason to start the run it owes.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from deadwax import home
from deadwax.acquire import pause
from deadwax.command import EXIT_FAILURE, EXIT_OK

if TYPE_CHECKING:
    import argparse

logger = logging.getLogger(__name__)


def run(args: argparse.Namespace) -> int:
    """``--resume``: lift the pause, saying why it was there, and leave a record of it."""
    if not args.resume:
        logger.error("--force only applies to --resume")
        return EXIT_FAILURE
    if args.watch or args.download:
        logger.error("--resume is a run of its own: it lifts the pause and fetches nothing")
        return EXIT_FAILURE
    try:
        held = pause.resume(pause.path(), home.path(pause.RESUMES), force=args.force)
    except (pause.TooSoon, pause.PauseError) as exc:
        logger.error("%s", exc)
        return EXIT_FAILURE
    if held is None:
        logger.info("the watch is not paused; there is nothing to resume")
        return EXIT_OK
    logger.info("lifted the pause of %s: %s", held.at, held.reason)
    return EXIT_OK


def refuse_while_paused() -> bool:
    """Whether a pause holds, having said so naming ``--resume``."""
    held = pause.read(pause.path())
    if held is None:
        return False
    logger.error(
        "the watch is paused since %s: %s. Nothing was fetched; 'deadwax acquire --resume' "
        "lifts the pause once the block has passed",
        held.at,
        held.reason,
    )
    return True
