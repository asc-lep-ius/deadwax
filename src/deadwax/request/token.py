"""Writing ``REQUEST_TOKEN`` into the env file in place (#128).

Every other line is kept as it was, comments included, and the file is
replaced whole so a crash leaves the old one or the new one, never half of
each. It is mode 600 afterwards whatever it was before: it now holds a secret.
A linked env file is written where its link points, so the link survives and
the two names stay one file.
"""

from __future__ import annotations

import os
import tempfile
from typing import TYPE_CHECKING

from deadwax.home import PRIVATE_FILE_MODE

if TYPE_CHECKING:
    from pathlib import Path


def write_token(env_file: Path, variable: str, token: str) -> None:
    """Set ``variable`` to ``token`` in ``env_file``, creating the file if need be."""
    lines = env_file.read_text(encoding="utf-8").splitlines() if env_file.is_file() else []
    assignment = f"{variable}={token}"
    replaced = False
    kept: list[str] = []
    for line in lines:
        if not _assigns(line, variable):
            kept.append(line)
        elif not replaced:
            kept.append(assignment)
            replaced = True
    if not replaced:
        kept.append(assignment)
    target = env_file.resolve()
    target.parent.mkdir(parents=True, exist_ok=True)
    descriptor, name = tempfile.mkstemp(dir=target.parent, prefix=f".{target.name}.")
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as written:
            os.fchmod(written.fileno(), PRIVATE_FILE_MODE)
            written.write("\n".join(kept) + "\n")
            written.flush()
            os.fsync(written.fileno())
        os.replace(name, target)
    except BaseException:
        os.unlink(name)
        raise


def _assigns(line: str, variable: str) -> bool:
    """Whether ``line`` sets ``variable``, as the env file's reader would read it."""
    stripped = line.strip().removeprefix("export ")
    key, equals, _ = stripped.partition("=")
    return bool(equals) and not stripped.startswith("#") and key.strip() == variable
