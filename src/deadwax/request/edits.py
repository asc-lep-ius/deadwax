"""When each playlist was last edited, as git remembers it.

An edit is a commit that touches exactly one manifest: a sync carrying a change
made on the phone, a request, an adoption. A commit touching many — a
snapshot, a resolve, a migration — says nothing about which playlist the owner
had in mind, and is not counted. File mtimes, ``added_at`` and Navidrome's
``changed`` were measured and rejected: a checkout, a removal and the sync's
own pushes all move them.

One ``git log`` reads the whole history, kept in memory until HEAD moves and
never written anywhere. A checkout git cannot read — none at all, or git
missing — has no edits, and the order falls back to the rest quietly. A
shallow clone has only the edits it holds.
"""

from __future__ import annotations

import logging
import subprocess
import threading
from pathlib import PurePosixPath
from typing import TYPE_CHECKING

from deadwax.snapshot.manifest import MANIFEST_SUFFIX
from deadwax.sync.repository import GIT_TIMEOUT_SECONDS

if TYPE_CHECKING:
    from collections.abc import Mapping
    from pathlib import Path

logger = logging.getLogger(__name__)

#: Begins each commit's line in the log; no path git lists can hold it.
_COMMIT_MARK = "\0"


class EditTimes:
    """Slug → when its manifest was last edited on its own, in epoch seconds."""

    def __init__(self, root: Path, manifest_dir: Path) -> None:
        self._root = root
        self._manifest_dir = manifest_dir
        self._lock = threading.Lock()
        self._head: str | None = None
        self._edited: dict[str, float] = {}

    def __call__(self) -> Mapping[str, float]:
        with self._lock:
            head = self._git("rev-parse", "--verify", "--quiet", "HEAD")
            if head is None:
                return {}
            if head != self._head:
                edited = self._read()
                if edited is None:
                    return {}
                self._edited, self._head = edited, head
            return self._edited

    def _read(self) -> dict[str, float] | None:
        """The edits, or ``None`` when git could not be read, so the next call tries again."""
        try:
            directory = self._manifest_dir.resolve().relative_to(self._root.resolve())
        except ValueError:
            logger.debug("%s is outside %s; no edits to read", self._manifest_dir, self._root)
            return {}
        log = self._git(
            "-c",
            "core.quotePath=false",
            "log",
            "--no-show-signature",
            "--no-renames",
            "--format=%x00%ct",
            "--name-only",
            "--",
            directory.as_posix(),
        )
        if log is None:
            return None
        return edited_in(log, PurePosixPath(directory.as_posix()))

    def _git(self, *args: str) -> str | None:
        try:
            result = subprocess.run(
                ["git", "-C", str(self._root), *args],
                capture_output=True,
                text=True,
                timeout=GIT_TIMEOUT_SECONDS,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            logger.debug("no edit times: could not run git in %s: %s", self._root, exc)
            return None
        if result.returncode != 0:
            logger.debug("no edit times: git %s failed: %s", args[0], result.stderr.strip())
            return None
        return result.stdout


def edited_in(log: str, directory: PurePosixPath) -> dict[str, float]:
    """Slug → its latest single-manifest commit, from ``git log --format=<mark>%ct --name-only``.

    A path is a manifest when it is directly in ``directory``: the archive is a
    directory below, and a move into it touches two paths anyway.
    """
    edited: dict[str, float] = {}
    for commit in log.split(_COMMIT_MARK):
        stamp, _, listing = commit.partition("\n")
        paths = [PurePosixPath(line) for line in listing.splitlines() if line]
        if len(paths) != 1 or not stamp.strip().isdigit():
            continue
        path = paths[0]
        if path.parent != directory or path.suffix != MANIFEST_SUFFIX:
            continue
        edited[path.stem] = max(edited.get(path.stem, 0.0), float(stamp))
    return edited
