"""Which parts of deadwax this install runs: the ``[features]`` table of ``deadwax.toml``.

The playlist core -- manifests, ``snapshot`` from a CSV or a YouTube playlist,
``resolve``, ``render``, ``library`` and ``sync`` -- is always on and has no
switch. Everything else is a feature, listed once in :data:`FEATURES` with what
it needs to run, so the shell's gate, ``doctor`` (#131) and ``init`` (#130)
read one table rather than each keeping a copy.

An absent ``deadwax.toml`` means every feature is on, and so does a switch the
file leaves out: a file only ever turns something off by saying so. The one
exception is ``deezer``, whose :attr:`Feature.default` is off: Deezer's
developer terms reserve its API to developers Deezer has approved, so an
install asks it only once the owner turns it on by saying so. Anything
the parser does not recognise -- an unknown switch, a core part, a value that
is not ``true`` or ``false``, a table it has no use for -- is refused, because a
typo that silently leaves a feature on or off is worse than a refusal.

Standard library only: the shell reads it before any module is imported.
"""

from __future__ import annotations

import tomllib
from dataclasses import dataclass
from typing import TYPE_CHECKING, cast

from deadwax import home

if TYPE_CHECKING:
    import argparse
    from collections.abc import Callable, Iterable, Mapping
    from pathlib import Path

#: ``deadwax.toml``, relative to the home.
CONFIG = "deadwax.toml"
TABLE = "features"


@dataclass(frozen=True)
class Gate:
    """Where a switch covers only part of a command: the flags that reach that part.

    Read from the parsed arguments, so every spelling argparse accepts for a
    flag -- a prefix, ``--flag=value`` -- is the one destination it parses to.
    """

    command: str
    #: The gated part, as a refusal names it.
    part: str
    reaches: Callable[[argparse.Namespace], bool]
    #: What still works with the switch off, said after the refusal.
    otherwise: str = ""


def _reaches_spotify_api(args: argparse.Namespace) -> bool:
    imported = args.from_csv is not None or args.from_youtube is not None
    return bool(args.authorize) or not imported


def _reaches_versions(args: argparse.Namespace) -> bool:
    return bool(args.check_versions) or bool(args.replace_versions)


@dataclass(frozen=True)
class Feature:
    """One switch, and what an install that turns it on has to provide."""

    name: str
    description: str
    #: Settings read from ``secrets/.env`` or the environment. Where any one of
    #: a group will do, ``one_of`` says so and ``variables`` lists them all.
    variables: tuple[str, ...] = ()
    #: External programs the feature runs or is reached through, never imported.
    tools: tuple[str, ...] = ()
    #: Optional Python extras, as ``pip install deadwax-playlists[<extra>]`` names them.
    extras: tuple[str, ...] = ()
    #: Variables of which one set is enough, rather than every one.
    one_of: tuple[str, ...] = ()
    #: Set where the switch covers part of a command rather than a whole one,
    #: which the command's own ``Command.features`` names instead.
    gate: Gate | None = None
    #: Whether the switch is on where ``deadwax.toml`` leaves it out.
    default: bool = True
    #: What an owner should know before turning it on, said where it is off.
    caution: str = ""


NAVIDROME = ("NAVIDROME_URL", "NAVIDROME_USER", "NAVIDROME_PASSWORD")

FEATURES: tuple[Feature, ...] = (
    Feature(
        "phone",
        "request --serve: songs and playlists from the phone",
        # Who may add songs: the phone's tailnet capability, or a login; and
        # the install's token, which every request also carries (#128).
        variables=("REQUEST_OWNER_CAPABILITY", "REQUEST_OWNER_LOGIN", "REQUEST_TOKEN"),
        one_of=("REQUEST_OWNER_CAPABILITY", "REQUEST_OWNER_LOGIN"),
        # tailscale serve is the one way in, and sets the identity headers.
        tools=("tailscale", "yt-dlp"),
    ),
    Feature(
        "download",
        "acquire: fetch audio from YouTube",
        # Navidrome is asked to scan by acquire --watch, the deployed form.
        variables=("DEADWAX_LIBRARY_ROOT", *NAVIDROME),
        # deno: yt-dlp's documentation lists it as a requirement.
        tools=("yt-dlp", "deno", "spotdl", "ffmpeg", "fpcalc"),
    ),
    Feature(
        "spotify-api",
        "snapshot's Spotify Web API path (the Exportify CSV path needs no switch)",
        variables=("SPOTIFY_CLIENT_ID", "SPOTIFY_CLIENT_SECRET", "SPOTIFY_REFRESH_TOKEN"),
        gate=Gate(
            "snapshot",
            "Spotify Web API path (snapshot without --from-csv or --from-youtube, "
            "or with --authorize)",
            _reaches_spotify_api,
            otherwise="Without it, export your playlists with Exportify "
            "(https://exportify.app/) and import them with "
            "'deadwax snapshot --from-csv <export.zip> --commit', or import a YouTube "
            "playlist with 'deadwax snapshot --from-youtube <url> --commit'; neither needs "
            "credentials",
        ),
    ),
    Feature(
        "books",
        "narrate",
        # Navidrome is asked to scan each part by narrate --watch.
        variables=("DEADWAX_AUDIOBOOK_ROOT", "DEADWAX_AUDIOBOOK_INBOX", *NAVIDROME),
        tools=("ffmpeg", "ocrmypdf", "tesseract", "pandoc", "ebook-convert"),
        extras=("narrate",),
    ),
    Feature(
        "versions",
        "acquire --check-versions / --replace-versions (AcoustID)",
        variables=("ACOUSTID_API_KEY",),
        tools=("fpcalc",),
        gate=Gate(
            "acquire",
            "version check (--check-versions and --replace-versions)",
            _reaches_versions,
            otherwise="acquire without either flag still runs",
        ),
    ),
    Feature(
        "deezer",
        "request's Deezer search front end",
        default=False,
        caution="Deezer's developer terms reserve its API to developers Deezer has "
        "approved, so it stays off until you turn it on having read them; search "
        "uses MusicBrainz alone meanwhile",
    ),
    Feature(
        "lyrics",
        "lyrics: ask LRCLIB for each song's lyrics and keep them",
        # LRCLIB needs no key; the library is where the songs are found.
        variables=(home.LIBRARY_ROOT_VARIABLE,),
    ),
    Feature(
        "radio",
        "radio: the vibes of recent listening, and the radio playlists they fill",
        # What the finished feature needs (#193): the library its picks come
        # from (#194), which the dry run reads, and the Navidrome its playlists
        # are pushed to (#195), which it does not.
        variables=(home.LIBRARY_ROOT_VARIABLE, *NAVIDROME),
    ),
)

BY_NAME: Mapping[str, Feature] = {feature.name: feature for feature in FEATURES}

#: The parts that are always on. Named so a switch for one is refused as the
#: core rather than as a typo.
CORE = ("manifests", "snapshot", "resolve", "render", "library", "sync")


class FeatureError(Exception):
    """``deadwax.toml`` does not read as a set of known switches."""


@dataclass(frozen=True)
class Features:
    """The switches as one ``deadwax.toml`` sets them, and where it is."""

    path: Path
    #: The switches the file sets to false.
    off: frozenset[str] = frozenset()
    #: The switches the file sets to true.
    on: frozenset[str] = frozenset()

    def enabled(self, name: str) -> bool:
        if name not in BY_NAME:
            raise KeyError(name)
        if name in self.off:
            return False
        return name in self.on or BY_NAME[name].default

    def refusal(self, command: str, names: Iterable[str]) -> str | None:
        """Why ``command`` may not run with ``names`` switched on, or None if it may."""
        off = [name for name in names if not self.enabled(name)]
        if not off:
            return None
        return self._switched_off(f"deadwax {command}", off)

    def part_refusal(self, reached: Iterable[Feature]) -> str | None:
        """Why the gated parts ``reached`` may not run, or None if every one may."""
        off = [feature for feature in reached if not self.enabled(feature.name)]
        if not off:
            return None
        sentences: list[str] = []
        for feature in off:
            gate = feature.gate
            if gate is None:
                raise ValueError(f"{feature.name} covers a whole command, not part of one")
            sentences.append(
                self._switched_off(f"deadwax {gate.command}'s {gate.part}", [feature.name])
            )
            if gate.otherwise:
                sentences.append(gate.otherwise)
        return ". ".join(sentences)

    def _switched_off(self, subject: str, off: list[str]) -> str:
        settings = ", ".join(f"{name} = false" for name in off)
        lines = " and ".join(f"'{name} = true'" for name in off)
        return (
            f"{subject} is switched off: {settings} in {self.path.absolute()}. "
            f"To use it, change that to {lines} under [{TABLE}]"
        )


def gated(command: str, args: argparse.Namespace) -> tuple[Feature, ...]:
    """The switches whose gated part of ``command`` the parsed ``args`` reach."""
    return tuple(
        feature
        for feature in FEATURES
        if feature.gate is not None
        and feature.gate.command == command
        and feature.gate.reaches(args)
    )


def config_path(environ: Mapping[str, str] | None = None) -> Path:
    """``<home>/deadwax.toml``."""
    return home.path(CONFIG, environ)


def load(path: Path) -> Features:
    """Read ``path``. Absent, every feature is at its default. Raises :class:`FeatureError`."""
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return Features(path)
    except OSError as exc:
        raise FeatureError(f"{path.absolute()} cannot be read: {exc}") from exc
    try:
        document = tomllib.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise FeatureError(f"{path.absolute()} is not valid TOML: {exc}") from exc
    switches = _switches(path, document)
    return Features(
        path,
        off=frozenset(name for name, value in switches.items() if not value),
        on=frozenset(name for name, value in switches.items() if value),
    )


def _switches(path: Path, document: Mapping[str, object]) -> dict[str, bool]:
    where = path.absolute()
    unknown = sorted(set(document) - {TABLE})
    if unknown:
        raise FeatureError(
            f"{where} has {', '.join(map(repr, unknown))}, which deadwax does not know; "
            f"the only table it reads is [{TABLE}]"
        )
    table = document.get(TABLE, {})
    if not isinstance(table, dict):
        raise FeatureError(f"{where}: '{TABLE}' must be a table, [{TABLE}]")
    switches: dict[str, bool] = {}
    for name, value in cast("dict[str, object]", table).items():
        if name in CORE:
            raise FeatureError(
                f"{where} sets '{name}', but {name} is part of the core and has no switch; "
                f"remove it. The switches are: {_known()}"
            )
        if name not in BY_NAME:
            raise FeatureError(
                f"{where} sets '{name}', which is not a switch. The switches are: {_known()}"
            )
        if not isinstance(value, bool):
            raise FeatureError(f"{where}: '{name}' must be true or false, not {value!r}")
        switches[name] = value
    return switches


def _known() -> str:
    return ", ".join(feature.name for feature in FEATURES)
