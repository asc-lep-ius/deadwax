"""Editing ``secrets/.env`` in place: only the keys asked about change.

Every other line -- a comment, a blank, a key init never asks about, the order
of all of them -- is kept byte for byte, so a hand-kept env file survives
``deadwax init`` run over it. A key is read the way :func:`deadwax.home.read_env_file`
reads it, so what init sees as set is what every command sees.

The file is replaced whole, through a temporary file made mode 600 in the same
directory and renamed over it, so a crash leaves the old file or the new one,
never half of each, and never one a permissive umask left readable by others.
Nothing is written at all when no key changed: a re-run that keeps everything
leaves the file byte-identical.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from deadwax.home import PRIVATE_FILE_MODE

if TYPE_CHECKING:
    from pathlib import Path

#: The directory holding the env file, when init makes it.
PRIVATE_DIRECTORY_MODE = 0o700
EXPORT = "export "


class UnstorableValueError(ValueError):
    """A value the env file's reader would read back as something else."""


def read_value(raw: str) -> str:
    """What the env file's reader makes of the text after ``=``."""
    return raw.strip().strip("'\"")


def check_storable(key: str, value: str) -> None:
    """Raise :class:`UnstorableValueError` unless ``KEY=value`` reads back as ``value``.

    The reader trims spaces and quotes from both ends and ends a value at the
    line, so a value with either at its edges, or a line break, cannot be kept.
    """
    if "\n" in value or "\r" in value or read_value(value) != value:
        raise UnstorableValueError(
            f"{key} cannot be stored in secrets/.env as typed: it may not begin or end "
            "with a space or a quote, or hold a line break"
        )


def _key_of(line: str) -> str | None:
    stripped = line.strip().removeprefix(EXPORT)
    if not stripped or stripped.startswith("#") or "=" not in stripped:
        return None
    return stripped.partition("=")[0].strip()


@dataclass
class EnvFile:
    """The lines of one env file, and the keys set in it."""

    path: Path
    lines: list[str] = field(default_factory=list[str])
    existed: bool = False
    changed: bool = False

    @classmethod
    def read(cls, path: Path) -> EnvFile:
        """The file at ``path``, or an empty one to be made there."""
        if not path.is_file():
            return cls(path)
        return cls(path, path.read_text(encoding="utf-8").splitlines(keepends=True), existed=True)

    def get(self, key: str) -> str | None:
        """The value the last line setting ``key`` gives it, as every reader sees it."""
        found: str | None = None
        for line in self.lines:
            if _key_of(line) == key:
                found = read_value(line.partition("=")[2])
        return found

    def set(self, key: str, value: str) -> None:
        """Set ``key``, in the place its last line already holds, else at the end."""
        check_storable(key, value)
        if self.get(key) == value:
            return
        assignment = f"{key}={value}"
        for index in range(len(self.lines) - 1, -1, -1):
            line = self.lines[index]
            if _key_of(line) == key:
                prefix = EXPORT if line.lstrip().startswith(EXPORT) else ""
                ending = line[len(line.rstrip("\r\n")) :] or "\n"
                self.lines[index] = f"{prefix}{assignment}{ending}"
                break
        else:
            if self.lines and not self.lines[-1].endswith("\n"):
                self.lines[-1] += "\n"
            self.lines.append(f"{assignment}\n")
        self.changed = True

    def save(self) -> bool:
        """Write the file if a key changed; whether it was written."""
        if not self.changed:
            return False
        # Through a link, never over it: a linked env file stays one file.
        target = self.path.resolve()
        directory = target.parent
        if not directory.is_dir():
            directory.mkdir(parents=True, mode=PRIVATE_DIRECTORY_MODE)
            # mkdir's mode is narrowed by the umask, never widened: say it outright.
            directory.chmod(PRIVATE_DIRECTORY_MODE)
        temporary = directory / f".{target.name}.{os.getpid()}.tmp"
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, PRIVATE_FILE_MODE)
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as written:
                os.fchmod(written.fileno(), PRIVATE_FILE_MODE)
                written.write("".join(self.lines))
                written.flush()
                os.fsync(written.fileno())
            os.replace(temporary, target)
        except BaseException:
            temporary.unlink(missing_ok=True)
            raise
        self.existed = True
        self.changed = False
        return True
