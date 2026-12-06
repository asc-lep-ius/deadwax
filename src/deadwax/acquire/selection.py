"""Which playlists are worth having on disk.

Acquiring is the only expensive stage -- snapshot and resolve are metadata and
render is local -- so it is the only one that needs an opinion about scope. All
seventy-one playlists is 9589 tracks and roughly fifty hours, and some of them
are "your top songs 2020" and one is called "_".

Naming manifests on the command line already works and is not selection: it is
retyping. What belongs in the library is a decision, so it lives in a file in
the repo, where it can be read, reviewed and changed with a commit.

*Selection is not a cap.* A playlist is either wanted or it is not; a playlist
fetched halfway is the outcome this must never produce. Nothing is lost by
leaving a name out, either -- the manifest stays complete and the tracks are
simply not downloaded yet.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from deadwax.snapshot.manifest import slugify

if TYPE_CHECKING:
    from collections.abc import Sequence
    from pathlib import Path

logger = logging.getLogger(__name__)


class SelectionError(Exception):
    """The selection file cannot be read, or names nothing."""


def read(path: Path) -> list[str]:
    """The playlist names in a selection file, in the order written.

    Blank lines and ``#`` comments are ignored, so the file can carry the
    reasoning for a choice next to the choice.
    """
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise SelectionError(f"could not read {path}: {exc}") from exc
    names = [
        stripped
        for line in text.splitlines()
        if (stripped := line.strip()) and not stripped.startswith("#")
    ]
    if not names:
        raise SelectionError(
            f"{path} names no playlists. Name some, or delete the file to take everything."
        )
    return names


def resolve(available: Sequence[Path], wanted: Sequence[str]) -> tuple[list[Path], list[str]]:
    """Split ``available`` into what was asked for and what was asked for in vain.

    A name is matched by its slug, so a selection can be written the way the
    playlist reads in a player -- "a waltz for a rainy night" -- rather than the
    way its filename does. Returned in manifest order rather than selection
    order, so a run walks the library the same way every time.
    """
    by_slug = {path.stem: path for path in available}
    chosen: dict[str, Path] = {}
    missing: list[str] = []
    for name in wanted:
        stem = slugify(name) or name
        found = by_slug.get(stem)
        if found is None:
            missing.append(name)
        else:
            chosen[stem] = found
    return [path for path in available if path.stem in chosen], missing


def apply(
    available: Sequence[Path], path: Path, *, take_everything: bool
) -> tuple[list[Path], list[str]]:
    """The manifests a run covers, and any selected name that matched nothing.

    ``take_everything`` wins, and an absent selection file means everything --
    so adding this changes nothing for anyone who has not written one.
    """
    if take_everything or not path.is_file():
        return list(available), []
    selected, missing = resolve(available, read(path))
    if not selected:
        raise SelectionError(
            f"{path} names {len(missing)} playlist(s) and none of them exist: {', '.join(missing)}"
        )
    return selected, missing
