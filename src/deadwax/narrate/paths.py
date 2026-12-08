"""Where a book's files live, and the check that keeps every one of them there.

Three roots outside the repository, read from ``secrets/.env`` or the
environment, and two caches inside it. The library and the inbox have no
default: a path right on one box is wrong on every other, so narrate refuses to
start without them. A path a manifest names is external input -- the owner
edits the manifest by hand -- so it is resolved and refused unless it sits
inside the root it belongs to, before anything opens it.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from deadwax import home

if TYPE_CHECKING:
    from collections.abc import Mapping

ROOT_VARIABLE = "DEADWAX_AUDIOBOOK_ROOT"
INBOX_VARIABLE = "DEADWAX_AUDIOBOOK_INBOX"
SOURCES_VARIABLE = "DEADWAX_AUDIOBOOK_SOURCES"

#: Beside the library rather than inside it, so Navidrome never serves a source.
SOURCES_SUFFIX = "-sources"

#: Relative to the checkout holding the book manifests, by default the home.
#: Committed: the manifests. Gitignored: the caches.
BOOK_MANIFEST_DIR = home.BOOK_MANIFESTS
TEXT_CACHE_DIR = home.TEXT_CACHE
TTS_CACHE_DIR = home.TTS_CACHE


class OutsideRootError(Exception):
    """A path names somewhere outside the root it has to stay inside."""


@dataclass(frozen=True)
class BookPaths:
    """The audiobook library, the inbox uploads land in, and the kept sources."""

    root: Path
    inbox: Path
    sources: Path

    @classmethod
    def from_settings(
        cls,
        values: Mapping[str, str],
        env_file: Path,
        environ: Mapping[str, str] | None = None,
    ) -> BookPaths:
        """The roots ``values`` configures, a relative one under the home.

        ``values`` is :func:`deadwax.home.settings`; ``environ`` the process
        environment the home is read from. Raises
        :class:`~deadwax.home.MissingSettingError` naming each of the library
        and the inbox that is unset; the sources default beside the library.
        """
        root = home.setting_path(ROOT_VARIABLE, values, environ)
        inbox = home.setting_path(INBOX_VARIABLE, values, environ)
        if root is None or inbox is None:
            configured = ((ROOT_VARIABLE, root), (INBOX_VARIABLE, inbox))
            unset = tuple(name for name, found in configured if found is None)
            raise home.MissingSettingError(unset, env_file)
        sources = home.setting_path(SOURCES_VARIABLE, values, environ)
        return cls(root=root, inbox=inbox, sources=sources or Path(f"{root}{SOURCES_SUFFIX}"))


def inside(root: Path, name: str | Path) -> Path:
    """``name`` resolved against ``root``, refused unless it lands strictly inside it.

    Resolved, so neither ``..`` nor a symlink can walk out, and an absolute
    ``name`` is held to the same rule rather than trusted. The root itself is
    refused too: every path a manifest names is a file below its root.
    """
    base = root.resolve()
    target = (base / name).resolve()
    if target == base or not target.is_relative_to(base):
        raise OutsideRootError(f"{str(name)!r} is not inside {root}")
    return target
