"""``deadwax init --answers FILE``: every answer from a TOML file (#144).

For CI and scripted installs. The file names each answer by the variable it
sets in ``secrets/.env`` -- ``NAVIDROME_URL = "..."`` -- plus two keys of its
own: ``features``, a list of switch names, and ``spotify``, which is an
Exportify zip's path or its name in ``<home>/exports/``, ``false`` for no
Spotify, or ``"api"`` for the Spotify Web API.

An answer the file leaves out is kept from ``secrets/.env`` where that holds
it, or taken from init's suggestion where it has one (a new ``REQUEST_TOKEN``,
the Tailscale login); otherwise it is missing. An empty string is refused, but
for three keys, where it means set nothing, as enter does. One is
``REQUEST_OWNER_LOGIN``, since a tagged phone has no login; its
``REQUEST_OWNER_CAPABILITY``, which interactive init does not ask, comes from
this file (#287). The other two are the audiobook folders, which the compose
stack's books service sets itself (#293). Every
missing or refused answer is collected and named together, and then nothing is
written: the wizard only ever changes the env file in memory, and init saves
nothing after a failure.

The file may hold the Navidrome password, so it belongs beside
``secrets/.env``, mode 600. A copy that others can read is warned about.
"""

from __future__ import annotations

import stat
import tomllib
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pathlib import Path

FEATURES_KEY = "features"
SPOTIFY_KEY = "spotify"
#: The ``spotify`` answer that chooses the Spotify Web API over an Exportify zip.
SPOTIFY_API = "api"
#: Group- or world-readable.
OTHERS_READ = stat.S_IRGRP | stat.S_IROTH


class AnswersError(Exception):
    """The answers file cannot be read, or init asked what it cannot answer."""


@dataclass
class Answers:
    path: Path
    values: dict[str, object]
    missing: list[str] = field(default_factory=list[str])
    refused: list[str] = field(default_factory=list[str])

    @classmethod
    def read(cls, path: Path) -> Answers:
        try:
            with path.open("rb") as handle:
                values = tomllib.load(handle)
        except OSError as exc:
            raise AnswersError(f"cannot read the answers file {path}: {exc.strerror}") from exc
        except tomllib.TOMLDecodeError as exc:
            raise AnswersError(f"the answers file {path} is not TOML: {exc}") from exc
        return cls(path, values)

    def readable_by_others(self) -> bool:
        return bool(stat.S_IMODE(self.path.stat().st_mode) & OTHERS_READ)

    def get(self, key: str) -> object | None:
        return self.values.get(key)

    def lack(self, key: str, label: str) -> None:
        self.missing.append(f"{key} ({label})")

    def refuse(self, key: str, problem: str) -> None:
        self.refused.append(f"{key}: {problem}")

    def unknown(self, known: set[str]) -> list[str]:
        return sorted(set(self.values) - known)

    def failures(self) -> list[str]:
        missing = [f"missing: {entry}" for entry in self.missing]
        return [*missing, *self.refused]
