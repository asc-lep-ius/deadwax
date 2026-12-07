"""One function per check, each answering ``ok``, ``warn``, ``fail`` or ``skipped`` with its fix.

Every check reads the world through a :class:`Probe`, so a test hands in a fake
runner, a fake Navidrome and a fake loopback, and the real command hands in the
real ones. Each reuses the owning module's own loader rather than a copy of it:
the env file through :mod:`deadwax.home`, the data repo through
:class:`~deadwax.sync.repository.Repository`, the pause through
:mod:`deadwax.acquire.pause`, the feature table through :mod:`deadwax.features`.

A variable is reported as ``set`` or ``missing``, never with its value.
"""

from __future__ import annotations

import json
import os
import re
import stat
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from typing import TYPE_CHECKING

from deadwax import container, features, home
from deadwax.acquire import pause
from deadwax.acquire.ytdlp import SPOTDL_DENO_PATHS
from deadwax.library import archive
from deadwax.sync import deletion
from deadwax.sync.repository import ForeignRepositoryError, RefusedError, Repository
from deadwax.sync.subsonic import (
    PASSWORD_VARIABLE,
    URL_VARIABLE,
    USER_VARIABLE,
    NavidromeError,
    Subsonic,
    load_credentials,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence
    from pathlib import Path

    from deadwax.acquire.processes import Runner
    from deadwax.sync.subsonic import Http

CORE = "core"
CONTACT_VARIABLE = "MUSICBRAINZ_CONTACT"
#: The variables the core needs: the library ``render``, ``library`` and
#: ``sync`` work in, the Navidrome account ``sync`` pushes to, and the contact
#: ``resolve`` (and ``request --serve``) names to MusicBrainz.
CORE_VARIABLES = (
    home.LIBRARY_ROOT_VARIABLE,
    URL_VARIABLE,
    USER_VARIABLE,
    PASSWORD_VARIABLE,
    CONTACT_VARIABLE,
)
CORE_TOOLS = ("git", "ffmpeg")
#: Reached through ``tailscale serve``; read by :mod:`deadwax.doctor.tailscale`, not looked
#: for on PATH alone.
TAILSCALE = "tailscale"
#: The features whose traffic must not leave through an exit node: the first enabled one
#: reports that check.
EXIT_NODE_FEATURES = ("phone", "download")
TESSERACT = "tesseract"
TESSERACT_LANGUAGES = ("eng", "deu")
YTDLP = "yt-dlp"
#: YouTube changes faster than this; an older yt-dlp is the usual first suspect.
YTDLP_STALE = timedelta(days=30)
YTDLP_VERSION = re.compile(r"(\d{4})\.(\d{1,2})\.(\d{1,2})")
RESUME_WINDOW = timedelta(days=7)
TOOL_TIMEOUT_SECONDS = 30.0
REQUEST_CONTAINER = "docker compose exec request deadwax doctor"
#: Where the library's checks run in the stack: a service that mounts the music (#284).
#: It mounts the tailscale sidecar's socket in every stack, so the exit node is checked
#: there too (#294).
SYNC_CONTAINER = "docker compose run --rm sync deadwax doctor"
BOOKS = "books"
#: Where the books' checks run in the stack: the one service that mounts the books (#294).
NARRATE_CONTAINER = "docker compose exec narrate deadwax doctor"

INSTALL = {
    "git": "install git with this machine's package manager",
    "ffmpeg": "install ffmpeg with this machine's package manager (apt install ffmpeg)",
    YTDLP: "install it with 'uv tool install yt-dlp' or pipx",
    "deno": (
        "run 'spotdl --download-deno', or install Deno (https://deno.com) on PATH; yt-dlp's "
        "documentation lists it as a requirement"
    ),
    "spotdl": "install it with 'uv tool install spotdl' or pipx",
    "pandoc": "install pandoc (apt install pandoc); until then a document book is held",
    "ebook-convert": "install Calibre, which provides ebook-convert; until then an ebook is held",
    "ocrmypdf": "install ocrmypdf (apt install ocrmypdf); until then a scanned PDF is held",
    TESSERACT: "install tesseract-ocr-eng and tesseract-ocr-deu; until then a scanned PDF is held",
    "fpcalc": "install Chromaprint's fpcalc (apt install libchromaprint-tools)",
}


#: Set by the image, which ships none of :data:`ENTRYPOINT_TOOLS`: its entrypoint installs
#: them into the home's cache/tools/ at a service's start (#159).
TOOLS_LOCK_VARIABLE = "DEADWAX_TOOLS_LOCK"
#: ``0`` leaves the entrypoint installing nothing, and the tools to whoever runs the image.
INSTALL_TOOLS_VARIABLE = "DEADWAX_INSTALL_TOOLS"
ENTRYPOINT_TOOLS = frozenset({YTDLP, "deno", "spotdl"})
#: The compose service whose start installs a feature's downloaders.
TOOL_SERVICES = {"phone": "request", "download": "acquire"}


class Level(StrEnum):
    OK = "ok"
    WARN = "warn"
    FAIL = "fail"
    #: Not verifiable from where doctor runs; the fix says where it is.
    SKIPPED = "skipped"


#: A feature whose missing tools hold its work rather than stop it.
DEGRADES = frozenset({BOOKS})
#: A missing tool that one feature works on without: acquire identifies songs
#: without fingerprints, where the version check cannot work at all.
DEGRADES_WITHOUT = frozenset({("download", "fpcalc")})


@dataclass(frozen=True)
class Finding:
    """One line of the report: what was checked, for which feature, and what to do."""

    feature: str
    check: str
    level: Level
    detail: str
    fix: str = ""


@dataclass(frozen=True)
class Probe:
    """Everything a check reads, so a test can hand in a fake of each."""

    home: Path
    env_file: Path
    environ: Mapping[str, str]
    #: The env file over the environment, as every module reads its settings.
    values: Mapping[str, str]
    switches: features.Features
    runner: Runner
    which: Callable[[str], str | None]
    navidrome: Http
    #: GET a loopback URL with these headers; the HTTP status. Raises
    #: ``ConnectionRefusedError`` when nothing listens, ``OSError`` otherwise.
    loopback: Callable[[str, Mapping[str, str]], int]
    #: The CUDA libraries that did not load, or ``None`` with no CUDA wheels.
    cuda: Callable[[], Mapping[Path, str] | None]
    now: datetime
    request_port: int
    #: Where a deno off PATH is looked for, as acquire looks (#273): a test points it away
    #: from the real home, which may hold ``spotdl --download-deno``'s copy.
    deno_candidates: Sequence[Path] = SPOTDL_DENO_PATHS
    #: Whether doctor runs in a container, where a service without the music mount is
    #: not where the library is checked (#284).
    in_container: bool = False
    #: Whether a path is a mount point: a test says which are, rather than the machine.
    mounted: Callable[[Path], bool] = os.path.ismount
    #: Whether a path exists, such as the tailscale sidecar's socket (#294).
    exists: Callable[[Path], bool] = os.path.exists


type Check = Callable[[Probe], list[Finding]]


def data_repo(probe: Probe) -> list[Finding]:
    """DEADWAX_HOME is a data repo, on the branch deadwax commits on (#125, #141)."""
    name = "data repo"
    try:
        repository = Repository.existing(probe.home)
    except ForeignRepositoryError as exc:
        return [_fail(CORE, name, "DEADWAX_HOME is inside another repo", str(exc))]
    except RefusedError as exc:
        return [_fail(CORE, name, "git could not read DEADWAX_HOME", str(exc))]
    if repository is None:
        return [
            _fail(
                CORE,
                name,
                f"{probe.home.resolve()} is not a git repo",
                "point DEADWAX_HOME at your data repo, or run 'deadwax init' to set up a new one",
            )
        ]
    try:
        repository.check_branch()
    except RefusedError as exc:
        return [_fail(CORE, name, "the branch rule refuses commits here", str(exc))]
    findings = [_ok(CORE, name, f"{probe.home.resolve()} is a data repo on its commit branch")]
    if repository.has_remote():
        findings.append(
            Finding(
                CORE,
                "data repo remote",
                Level.WARN,
                "the data repo has a remote",
                "the data repo holds your listening history; keep that remote private",
            )
        )
    else:
        findings.append(_ok(CORE, "data repo remote", "no remote; nothing is pushed anywhere"))
    return findings


def switch_states(probe: Probe) -> list[Finding]:
    """Which switches are on and which off, so one a file leaves out is shown at its default."""
    on = [f.name for f in features.FEATURES if probe.switches.enabled(f.name)]
    off = [f.name for f in features.FEATURES if f.name not in on]
    detail = f"on: {', '.join(on) or 'none'}; off: {', '.join(off) or 'none'}"
    return [_ok(CORE, "switches", detail)]


def env_file(probe: Probe) -> list[Finding]:
    """``secrets/.env`` exists and nobody but its owner can read it."""
    file = probe.env_file
    if not file.is_file():
        return [
            _fail(
                CORE,
                "secrets/.env",
                f"{file} does not exist",
                f"copy secrets/.env.example to {file}, fill it in, and chmod 600 {file}",
            )
        ]
    try:
        with file.open("rb"):
            pass
    except OSError as exc:
        return [
            _fail(
                CORE,
                "secrets/.env",
                f"{file} is not readable by this user: {exc.strerror}",
                f"chown {file} to the user deadwax runs as, then chmod 600 {file}",
            )
        ]
    mode = stat.S_IMODE(file.stat().st_mode)
    if mode & ~home.PRIVATE_FILE_MODE:
        return [
            _fail(
                CORE,
                "secrets/.env",
                f"{file} is mode {mode:o}, readable by others, and holds credentials",
                f"chmod 600 {file}",
            )
        ]
    return [_ok(CORE, "secrets/.env", f"{file} is mode {mode:o}")]


def variables_for(feature: str, names: tuple[str, ...], one_of: tuple[str, ...] = ()) -> Check:
    """The check that ``names`` are set; of ``one_of``, any one will do. Never their values."""

    def check(probe: Probe) -> list[Finding]:
        if not names:
            return []
        missing = [name for name in names if name not in one_of and not _set(probe, name)]
        if one_of and not any(_set(probe, name) for name in one_of):
            missing.append(" or ".join(one_of))
        shown = ", ".join(f"{name} {'set' if _set(probe, name) else 'missing'}" for name in names)
        if missing:
            return [
                _fail(
                    feature,
                    "variables",
                    shown,
                    f"set {', '.join(missing)} in {probe.env_file} "
                    "(secrets/.env.example lists each)",
                )
            ]
        return [_ok(feature, "variables", shown)]

    return check


def musicbrainz_contact(probe: Probe) -> list[Finding]:
    """The contact MusicBrainz is told, in the shape ``resolve`` and ``request`` accept."""
    from deadwax.resolve.musicbrainz import ContactError, user_agent

    try:
        user_agent(probe.values.get(CONTACT_VARIABLE))
    except ContactError as exc:
        return [_fail(CORE, CONTACT_VARIABLE, "MusicBrainz would be asked by nobody", str(exc))]
    return [_ok(CORE, CONTACT_VARIABLE, "an email address or a URL")]


def acquire_pause(probe: Probe) -> list[Finding]:
    """Whether ``acquire --watch`` is paused (#127), and how often it was resumed (#143)."""
    return [_paused(probe), _resumes(probe)]


def _paused(probe: Probe) -> Finding:
    marker = home.path(pause.MARKER, probe.environ)
    try:
        held = pause.read(marker)
    except ValueError as exc:
        # Not UTF-8: the watch reads it as a pause all the same.
        held = pause.Pause(f"the pause marker {marker} does not read: {exc}", "unknown")
    if held is None:
        return _ok("download", "acquire pause", "acquire --watch is not paused")
    try:
        since = f"{_days_hours(probe.now - datetime.fromisoformat(held.at))} ago"
    except (ValueError, TypeError):
        since = "at an unknown time"
    return Finding(
        "download",
        "acquire pause",
        Level.WARN,
        f"acquire --watch paused {since}: {held.reason}",
        "once the block has lifted, run 'deadwax acquire --resume'; nothing else lifts it",
    )


def _resumes(probe: Probe) -> Finding:
    log = home.path(pause.RESUMES, probe.environ)
    try:
        lines = _resume_lines(log)
    except (OSError, ValueError) as exc:
        return Finding(
            "download",
            "acquire resumes",
            Level.WARN,
            f"{log} does not read: {exc}",
            f"make {log} a file this user can read; 'deadwax acquire --resume' appends to it",
        )
    recent = [line for line in lines if probe.now - line[0] <= RESUME_WINDOW]
    forced = sum(1 for _, was_forced in recent if was_forced)
    detail = f"{len(recent)} resume(s) in the last 7 days, {forced} forced"
    if len(recent) > 1 or forced:
        return Finding(
            "download",
            "acquire resumes",
            Level.WARN,
            detail,
            "a pause that keeps coming back is a block that has not lifted; "
            "leave the next one longer before 'deadwax acquire --resume'",
        )
    return _ok("download", "acquire resumes", detail)


def _resume_lines(log: Path) -> list[tuple[datetime, bool]]:
    try:
        text = log.read_text(encoding="utf-8")
    except FileNotFoundError:
        return []
    lines: list[tuple[datetime, bool]] = []
    for raw in text.splitlines():
        try:
            entry = json.loads(raw)
            at = datetime.fromisoformat(str(entry["at"]))
        except (ValueError, KeyError, TypeError):
            continue
        if at.tzinfo is not None:
            lines.append((at, bool(entry.get("forced"))))
    return lines


def cuda(probe: Probe) -> list[Finding]:
    """The CUDA libraries the GPU path preloads (``narrate/cuda.py``), else the CPU fallback."""
    failures = probe.cuda()
    if failures is None:
        return [
            Finding(
                BOOKS,
                "CUDA",
                Level.WARN,
                "no CUDA wheels are installed, so narration runs on the CPU",
                "on a machine with an NVIDIA card, install deadwax with the narrate extra "
                "(uv sync --extra narrate); otherwise the CPU fallback is slower but works",
            )
        ]
    if failures:
        first, reason = next(iter(failures.items()))
        return [
            Finding(
                BOOKS,
                "CUDA",
                Level.WARN,
                f"{len(failures)} CUDA libraries did not load ({first.name}: {reason}), "
                "so narration falls back to the CPU",
                "check the NVIDIA driver with nvidia-smi; the CPU fallback is slower but works",
            )
        ]
    return [_ok(BOOKS, "CUDA", "the CUDA libraries load")]


def navidrome(probe: Probe) -> list[Finding]:
    """One authenticated Subsonic call: the login and the API answer together."""
    name = "Navidrome"
    fix = (
        f"check {URL_VARIABLE}, {USER_VARIABLE} and {PASSWORD_VARIABLE} in {probe.env_file}, "
        "and that Navidrome is running and reachable from here"
    )
    try:
        credentials = load_credentials(probe.env_file, probe.environ)
        folders = Subsonic(credentials, probe.navidrome).music_folders()
    except (NavidromeError, OSError, ValueError) as exc:
        return [_fail(CORE, name, str(exc), fix)]
    return [_ok(CORE, name, f"logged in; {len(folders)} libraries served")]


def library_root(probe: Probe) -> list[Finding]:
    """The library exists and is writable, and the archive is not inside it."""
    library = home.setting_path(home.LIBRARY_ROOT_VARIABLE, probe.values, probe.environ)
    if library is None:
        missing = home.MissingSettingError((home.LIBRARY_ROOT_VARIABLE,), probe.env_file)
        return [_fail(CORE, "library root", "the library root is not set", str(missing))]
    if not library.is_dir():
        if probe.in_container and not probe.mounted(container.MUSIC_MOUNT):
            # request and narrate mount no music on purpose; a sync container that
            # mounts it still fails a missing library, wherever secrets/.env puts it.
            return [
                Finding(
                    CORE,
                    "library root",
                    Level.SKIPPED,
                    f"this container mounts no music at {container.MUSIC_MOUNT}",
                    f"run where the music is mounted: {SYNC_CONTAINER}",
                )
            ]
        return [
            _fail(
                CORE,
                "library root",
                f"{library} does not exist",
                f"create it, or point {home.LIBRARY_ROOT_VARIABLE} at the music library",
            )
        ]
    if not os.access(library, os.W_OK | os.X_OK):
        return [
            _fail(
                CORE,
                "library root",
                f"{library} is not writable by this user",
                f"give this user write access to {library} (chown or chmod)",
            )
        ]
    findings = [_ok(CORE, "library root", f"{library} exists and is writable")]
    configured = home.setting_path(deletion.ARCHIVE_ROOT_VARIABLE, probe.values, probe.environ)
    root = configured or archive.default_root(library)
    resolved = library.resolve()
    if root.resolve().is_relative_to(resolved):
        findings.append(
            _fail(
                CORE,
                "archive root",
                f"{root} is inside the library, where Navidrome would serve every deleted song",
                f"set {deletion.ARCHIVE_ROOT_VARIABLE} to a directory beside the library",
            )
        )
    else:
        findings.append(_ok(CORE, "archive root", f"{root} is outside the library"))
    return findings


def request_server(probe: Probe) -> list[Finding]:
    """``request --serve`` answers ``GET /playlists`` on loopback with this install's token.

    The route reads only local manifests: no MusicBrainz, Deezer or YouTube call.
    """
    from deadwax.request import cli as request_cli
    from deadwax.request import server

    name = "request --serve"
    token = probe.values.get(request_cli.TOKEN_VARIABLE, "").strip()
    if not token:
        return [
            _fail(
                "phone",
                name,
                f"{request_cli.TOKEN_VARIABLE} is not set, so the server cannot be asked",
                "run 'deadwax request --new-token', then give the token to the phone",
            )
        ]
    owner = probe.values.get(request_cli.OWNER_VARIABLE, "").strip()
    capability = probe.values.get(request_cli.CAPABILITY_VARIABLE, "").strip()
    # What the server refuses to start on, said here rather than hidden behind a skip.
    if not request_cli.TOKEN_PATTERN.fullmatch(token):
        return [
            _fail(
                "phone",
                name,
                f"{request_cli.TOKEN_VARIABLE} is not a token the server accepts, so it "
                "will not start",
                "run 'deadwax request --new-token', then give the token to the phone",
            )
        ]
    if capability and not request_cli.CAPABILITY_PATTERN.fullmatch(capability):
        return [
            _fail(
                "phone",
                name,
                f"{request_cli.CAPABILITY_VARIABLE} is not a capability name, so the server "
                "will not start",
                "set it to the name the tailnet policy grants, shaped example.com/cap/name",
            )
        ]
    headers = {server.AUTHORIZATION_HEADER: f"Bearer {token}"}
    if owner:
        headers[server.LOGIN_HEADER] = owner
    elif capability:
        headers[server.CAPABILITIES_HEADER] = json.dumps({capability: []})
    address = f"127.0.0.1:{probe.request_port}"
    try:
        status = probe.loopback(f"http://{address}/playlists", headers)
    except ConnectionRefusedError:
        return [
            Finding(
                "phone",
                name,
                Level.SKIPPED,
                f"nothing answers on {address} here",
                f"run in the request container: {REQUEST_CONTAINER}; or start "
                "'deadwax request --serve' if it runs on this machine",
            )
        ]
    except OSError as exc:
        return [_fail("phone", name, f"{address} did not answer: {exc}", _restart())]
    if status == 200:
        return [_ok("phone", name, f"answers on {address} with this install's token")]
    if status == 401:
        return [
            _fail(
                "phone",
                name,
                f"the server on {address} refuses {request_cli.TOKEN_VARIABLE} from "
                f"{probe.env_file}",
                _restart(),
            )
        ]
    return [_fail("phone", name, f"{address} answered HTTP {status}", _restart())]


def _restart() -> str:
    return (
        "restart 'deadwax request --serve' so it reads the env file doctor read, "
        "and see its log for the refusal"
    )


def plan(switches: features.Features) -> list[Check]:
    """The checks to run, in report order: the core, then each enabled feature.

    Each feature's variables and tools are read from :data:`features.FEATURES`.
    A tool two features need is checked once, under the first, at the level of
    the one that needs it most; so is the exit node, under phone or download.
    """
    from deadwax.doctor import tailscale, tools

    enabled = [feature for feature in features.FEATURES if switches.enabled(feature.name)]
    checks: list[Check] = [
        data_repo,
        switch_states,
        env_file,
        variables_for(CORE, CORE_VARIABLES),
        musicbrainz_contact,
        tools.tools_for(CORE, CORE_TOOLS, Level.FAIL),
        navidrome,
        library_root,
    ]
    levels = _tool_levels(enabled)
    exit_owner = next((f.name for f in enabled if f.name in EXIT_NODE_FEATURES), None)
    for feature in enabled:
        here = books_here if feature.name == BOOKS else _anywhere
        # A variable the core already checked is not reported twice.
        own = tuple(name for name in feature.variables if name not in CORE_VARIABLES)
        if own:
            checks.append(here("variables", variables_for(feature.name, own, feature.one_of)))
        checks.extend(
            here(name, tools.tool_for(feature.name, name, level))
            for name, (owner, level) in levels.items()
            if owner == feature.name
        )
        checks.extend(_FEATURE_CHECKS.get(feature.name, ()))
        if feature.name == "phone":
            checks.append(tailscale.serve)
        if feature.name == exit_owner:
            checks.append(tailscale.exit_node_for(feature.name))
    return checks


def books_here(name: str, check: Check) -> Check:
    """``check``, or ``name`` skipped in a container that mounts no books (#294).

    The image makes the folder in every service, so only a mount point there says
    this is the books service; only it sets the folders and installs their tools.
    """

    def guarded(probe: Probe) -> list[Finding]:
        if probe.in_container and not probe.mounted(container.BOOKS_MOUNT):
            return [
                Finding(
                    BOOKS,
                    name,
                    Level.SKIPPED,
                    f"this container mounts no books at {container.BOOKS_MOUNT}",
                    f"run where the books are mounted: {NARRATE_CONTAINER} (or narrate-cuda)",
                )
            ]
        return check(probe)

    return guarded


def _anywhere(_name: str, check: Check) -> Check:
    return check


def _tool_levels(enabled: list[features.Feature]) -> dict[str, tuple[str, Level]]:
    """Each tool the enabled features list, but the core's: its first feature and its level."""
    levels: dict[str, tuple[str, Level]] = {}
    for feature in enabled:
        for name in feature.tools:
            if name in CORE_TOOLS or name == TAILSCALE:
                continue
            level = (
                Level.WARN
                if feature.name in DEGRADES or (feature.name, name) in DEGRADES_WITHOUT
                else Level.FAIL
            )
            owner, held = levels.get(name, (feature.name, level))
            levels[name] = (owner, Level.FAIL if Level.FAIL in (held, level) else level)
    return levels


def radio_state(probe: Probe) -> list[Finding]:
    """What the radio switch does today, and whether there are plays for it to read.

    Its variables are the core's, so without this row a newcomer whose init
    turned it on sees radio only in the switches line, and no ``radio-``
    playlist to explain it.
    """
    from deadwax.radio.cli import PLAYS

    plays = home.path(PLAYS, probe.environ)
    return [playlists_state(plays), radio_public_state(probe)]


def playlists_state(plays: Path) -> Finding:
    """What ``radio`` builds, and whether there are plays at ``plays`` for it to read."""
    heard = (
        f"it reads the plays in {plays}"
        if plays.is_file()
        else f"no record of plays at {plays} yet: 'deadwax sync --watch' starts one "
        "once it hears a play"
    )
    return _ok(
        "radio",
        "playlists",
        "'deadwax radio' prints the vibes and their songs, 'deadwax radio --once' builds "
        f"their radio- playlists, and nothing runs on its own yet; {heard}",
    )


def radio_public_state(probe: Probe) -> Finding:
    """``RADIO_PUBLIC`` (#282), said either way so a switch left on is seen; a bad one fails."""
    from deadwax.radio.cli import PUBLIC_VARIABLE, Refused, radio_public

    try:
        public = radio_public(probe.values, probe.env_file)
    except Refused as exc:
        return _fail(
            "radio",
            "public",
            str(exc),
            f"set {PUBLIC_VARIABLE}=yes or {PUBLIC_VARIABLE}=no in {probe.env_file}",
        )
    if public:
        return _ok(
            "radio",
            "public",
            f"{PUBLIC_VARIABLE}=yes: the radio playlists are public, named with the Navidrome "
            "user's login as a suffix, and every account on the server can see and play them",
        )
    return _ok(
        "radio",
        "public",
        f"{PUBLIC_VARIABLE}=no: the radio playlists are not public; only the Navidrome user "
        "who owns them sees them",
    )


#: What a feature needs beyond its variables and tools.
_FEATURE_CHECKS: dict[str, tuple[Check, ...]] = {
    "download": (acquire_pause,),
    BOOKS: (books_here("CUDA", cuda),),
    "phone": (request_server,),
    "radio": (radio_state,),
}


def run(probe: Probe) -> list[Finding]:
    """Every check the enabled features call for, in report order."""
    findings: list[Finding] = []
    for check in plan(probe.switches):
        findings.extend(check(probe))
    return findings


def _set(probe: Probe, name: str) -> bool:
    return bool(probe.values.get(name, "").strip())


def _ok(feature: str, check: str, detail: str) -> Finding:
    return Finding(feature, check, Level.OK, detail)


def _fail(feature: str, check: str, detail: str, fix: str) -> Finding:
    return Finding(feature, check, Level.FAIL, detail, fix)


def _days_hours(span: timedelta) -> str:
    hours = int(span.total_seconds() // 3600)
    return f"{hours // 24} d {hours % 24} h"
