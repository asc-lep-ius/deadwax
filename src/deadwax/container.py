"""What deadwax knows of running in the compose stack's image (#129).

``init`` reads it to suggest the stack's paths and to refuse a book folder the
container cannot hold (#293); ``doctor`` reads it to tell a library that is
missing from one that is another container's to check (#284), and the books and
the tailscale node likewise (#294).
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Mapping

#: Where a container runtime says it is one: Docker's marker file, or podman's variable.
DOCKER_MARKER = Path("/.dockerenv")
PODMAN_VARIABLE = "container"
#: compose.yaml's music mount: the library, the YouTube lock beside it and the archive.
#: The image makes the folder itself, so it exists in every service; only those that
#: need the music mount a volume on it.
MUSIC_MOUNT = Path("/data/music")
LIBRARY = MUSIC_MOUNT / "library"
#: compose.yaml's books mount: the audiobooks, the inbox and the sources. Only the books
#: services mount it whole, and they set the audiobook folders themselves (request mounts
#: the inbox alone); in the sync container, where init runs, nothing is mounted there.
BOOKS_MOUNT = Path("/data/books")
#: The tailscale sidecar's socket, as compose.yaml's ``TS_SOCKET`` names it. Only sync and
#: request mount the volume holding it, at its folder.
TAILSCALE_SOCKET = Path("/var/run/tailscale/tailscaled.sock")


def detected(environ: Mapping[str, str] | None = None, marker: Path = DOCKER_MARKER) -> bool:
    """Whether this process runs in a container."""
    values = os.environ if environ is None else environ
    return marker.exists() or bool(values.get(PODMAN_VARIABLE))
