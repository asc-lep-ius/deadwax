"""``deadwax init``: set up a home from a few questions (#130).

It asks which features to run and what each needs (:mod:`deadwax.init.questions`),
keeps Navidrome's credentials only once they log in, and then, in this order:
makes ``DEADWAX_HOME`` the data repo (#125), makes the folders the user agreed
to, writes ``secrets/.env`` (:mod:`deadwax.init.envfile`), writes
``deadwax.toml`` and commits it. Then it runs ``doctor`` and says what is left.

A quit -- end of input or Ctrl-C -- saves what was answered so far and stops
before ``doctor``. Nothing is written before the questions end either way.

Given a Spotify export (#144), init imports it once the home is saved, through
``deadwax snapshot --from-csv <zip> --commit`` (#139), so the import's forecast
is printed before ``doctor``'s report. ``--answers FILE`` takes every answer
from a TOML file (:mod:`deadwax.init.answers`) and needs no terminal; any answer
missing or refused fails the run, each named, with nothing written.

Module imports stay inside :func:`run`: the shell imports every ``cli.py``
eagerly to build ``--help``.
"""

from __future__ import annotations

import logging
import os
import re
from pathlib import Path
from typing import TYPE_CHECKING

from deadwax import links
from deadwax.command import EXIT_FAILURE, EXIT_OK, Command

if TYPE_CHECKING:
    import argparse
    from collections.abc import Callable, Iterable

    from deadwax.init.answers import Answers
    from deadwax.init.questions import Console, Wizard
    from deadwax.sync.repository import Repository
    from deadwax.sync.subsonic import Http

logger = logging.getLogger(__name__)

TEMPLATE = "deadwax.toml.template"
COMMIT_SUBJECT = "chore(init): choose which features this install runs"

#: The imports init names: each commits its manifests and notes them for ``sync --watch``
#: (#139), so nothing it writes waits on a git command (#149).
IMPORT_FROM_YOUTUBE = "deadwax snapshot --from-youtube <playlist url> --commit"
IMPORT_FROM_CSV = "deadwax snapshot --from-csv <exportify.zip> --commit"
#: Named after each import: it commits the MBIDs it fills in (#158), so the sync
#: never finds the manifest it changed uncommitted.
RESOLVE = (
    "Run 'deadwax resolve' after each import: it fills in the songs' MusicBrainz "
    "recording IDs and commits them"
)
#: What is left after init, per feature, in the order they are best done.
NEXT_STEPS: tuple[tuple[str | None, str], ...] = (
    (
        None,
        f"Import a playlist: '{IMPORT_FROM_YOUTUBE}' or '{IMPORT_FROM_CSV}'",
    ),
    (None, RESOLVE),
    (
        None,
        "Keep 'deadwax sync --watch' running: it creates each imported playlist in Navidrome "
        "and carries edits made in the player back",
    ),
    ("download", "Keep 'deadwax acquire --watch' running: it downloads what the manifests name"),
    (
        "phone",
        "Keep 'deadwax request --serve' running, forward it with 'tailscale serve', then run "
        "'deadwax request --pair' and scan its link with the phone "
        f"({links.PHONE})",
    ),
    (
        "radio",
        "Keep 'deadwax radio --watch' running: it rebuilds the radio playlists from your plays "
        "once a day, at RADIO_HOUR in the local time zone",
    ),
    ("books", "Keep 'deadwax narrate --watch' running, and copy a book into the inbox"),
    (None, "Run 'deadwax doctor' again after each step"),
)
#: The phone step in the compose stack, whose ``phone`` profile runs request --serve
#: beside the tailscale sidecar that docker/serve.json configures to forward :8443 to it.
CONTAINER_PHONE_STEP = (
    "Put 'phone' in COMPOSE_PROFILES and run 'docker compose up -d': the phone profile keeps "
    "'deadwax request --serve' running, and its tailscale sidecar forwards :8443 to it "
    "(docker/serve.json). Then run 'docker compose exec request deadwax request --pair' and "
    f"scan its link with the phone ({links.PHONE})"
)


def configure(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--answers",
        type=Path,
        metavar="FILE",
        help="take every answer from this TOML file instead of the terminal, for CI and "
        "scripted installs; it may hold the Navidrome password, so keep it beside "
        f"secrets/.env, mode 600 ({links.SETUP})",
    )


def run(args: argparse.Namespace) -> int:
    import getpass
    import secrets
    import shutil
    import sys

    from deadwax import container, home
    from deadwax.acquire.processes import Subprocess
    from deadwax.doctor import cli as doctor_cli
    from deadwax.init.answers import Answers, AnswersError
    from deadwax.init.questions import Console, tailscale_login
    from deadwax.request.cli import TOKEN_BYTES
    from deadwax.snapshot.transport import UrllibTransport

    answers: Answers | None = None
    if args.answers is not None:
        try:
            answers = Answers.read(args.answers)
        except AnswersError as exc:
            logger.error("%s", exc)
            return EXIT_FAILURE
    elif not sys.stdin.isatty():
        logger.error(
            "deadwax init asks questions, so it runs on a terminal only; "
            "give the answers with --answers FILE instead"
        )
        return EXIT_FAILURE

    def say(line: str) -> None:
        sys.stdout.write(f"{line}\n")
        sys.stdout.flush()

    def doctor() -> None:
        doctor_cli.run(_doctor_args(doctor_cli.DEFAULT_REQUEST_PORT))

    console = (
        Console(_unasked, _unasked, say)
        if answers is not None
        else Console(input, getpass.getpass, say)
    )
    return init(
        home.home(),
        console,
        navidrome=UrllibTransport(timeout=doctor_cli.NAVIDROME_TIMEOUT_SECONDS, max_retries=0),
        owner_login=lambda: tailscale_login(Subprocess(), shutil.which),
        new_token=lambda: secrets.token_urlsafe(TOKEN_BYTES),
        in_container=container.detected(),
        doctor=doctor,
        import_export=_import_export,
        answers=answers,
    )


def _unasked(prompt: str) -> str:
    from deadwax.init.answers import AnswersError

    raise AnswersError(f"init asked {prompt.strip()!r}, which an answers file cannot answer")


def _import_export(export: Path) -> int:
    """#139's committing import, run as the shell runs it: its forecast is logged."""
    from deadwax.cli import main

    try:
        return main(["snapshot", "--from-csv", str(export), "--commit"])
    except SystemExit as exc:
        # argparse refused the arguments, and has said why on stderr.
        return exc.code if isinstance(exc.code, int) else EXIT_FAILURE


def _doctor_args(port: int) -> argparse.Namespace:
    import argparse

    return argparse.Namespace(json=False, request_port=port)


def init(
    root: Path,
    console: Console,
    *,
    navidrome: Http,
    owner_login: Callable[[], str | None],
    new_token: Callable[[], str],
    in_container: bool,
    doctor: Callable[[], None],
    import_export: Callable[[Path], int],
    answers: Answers | None = None,
    mounted: Callable[[Path], bool] = os.path.ismount,
) -> int:
    """Ask, save, import, check; the exit code."""
    from deadwax import features, home
    from deadwax.init.answers import AnswersError
    from deadwax.init.envfile import EnvFile
    from deadwax.init.questions import RECOMMENDED, Quit, Wizard, known_answers
    from deadwax.sync.repository import RefusedError

    if answers is not None and answers.readable_by_others():
        console.say(
            f"Warning: {answers.path} can be read by other users and may hold the Navidrome "
            f"password. Keep it in {Path(home.ENV_FILE).parent}/, mode 600: "
            f"chmod 600 {answers.path}"
        )
    refusal = _unusable(root, None if answers is None else answers.path)
    if refusal:
        console.say(refusal)
        return EXIT_FAILURE
    config = root / features.CONFIG
    env = EnvFile.read(root / home.ENV_FILE)
    try:
        current = _current(config, env.existed, RECOMMENDED)
    except features.FeatureError as exc:
        console.say(f"{exc}. Fix or remove it, then run 'deadwax init' again.")
        return EXIT_FAILURE
    wizard = Wizard(
        console,
        env,
        root,
        navidrome,
        owner_login,
        new_token,
        in_container=in_container,
        mounted=mounted,
        on=current,
        answers=answers,
    )
    quit_early = False
    try:
        wizard.run(current)
    except Quit:
        quit_early = True
        console.say("\nStopped. Keeping what was answered so far.")
    except AnswersError as exc:
        console.say(f"{exc}. Nothing was written.")
        return EXIT_FAILURE
    if answers is not None:
        failures = answers.failures() + [
            f"not a question init asks: {key}" for key in answers.unknown(known_answers())
        ]
        if failures:
            console.say(f"{answers.path} does not answer everything init asks:")
            for failure in failures:
                console.say(f"  {failure}")
            console.say("Nothing was written.")
            return EXIT_FAILURE
    try:
        _save(wizard, config)
    except (RefusedError, OSError) as exc:
        console.say(f"Nothing more was written: {exc}")
        return EXIT_FAILURE
    if quit_early:
        console.say("Run 'deadwax init' again to finish; it keeps every answer already given.")
        return EXIT_FAILURE
    imported = True
    if wizard.spotify_export is not None:
        console.say(f"\nImporting {wizard.spotify_export}:")
        imported = import_export(wizard.spotify_export) == EXIT_OK
        if not imported:
            console.say(
                "The import did not finish, as said above. Once it is fixed: "
                f"'deadwax snapshot --from-csv {wizard.spotify_export} --commit'"
            )
    console.say("\ndeadwax doctor:")
    doctor()
    console.say("\nWhat is left:")
    did_import = wizard.spotify_export is not None and imported
    for number, step in enumerate(
        _steps(wizard.on, imported=did_import, in_container=in_container), start=1
    ):
        console.say(f"  {number}. {step}")
    return EXIT_OK if imported else EXIT_FAILURE


def _unusable(root: Path, answers: Path | None = None) -> str | None:
    """Why ``root`` cannot be a home init sets up, or None if it can."""
    from deadwax import home
    from deadwax.sync.repository import RefusedError, Repository, in_the_way

    try:
        found = Repository.existing(root)
        if found is not None:
            # Refused now, before any question, rather than at the commit after them.
            found.check_branch()
            return None
        if Repository.makeable(root):
            return None
    except RefusedError as exc:
        return f"{exc}. Nothing was written"
    refusal = (
        f"{root.resolve()} holds files and is not a git repo, so deadwax will not make it "
        f"its data repo. {in_the_way(root)}, or point DEADWAX_HOME at an empty directory "
        "or at an existing data repo, then run 'deadwax init' again"
    )
    if answers is not None and answers.resolve().parent == root.resolve():
        # Moved out of a container's home, it is out of the container's reach too.
        secrets = Path(home.ENV_FILE).parent
        refusal += (
            f". The answers file belongs in {secrets}/, beside .env, where init "
            f"still reads it: 'deadwax init --answers {secrets / answers.name}'"
        )
    return f"{refusal}. Nothing was written"


def _current(config: Path, configured: bool, recommended: frozenset[str]) -> frozenset[str]:
    """The switches on now: deadwax.toml's, else each one's default on a configured home."""
    from deadwax import features

    if config.exists():
        switches = features.load(config)
        return frozenset(f.name for f in features.FEATURES if switches.enabled(f.name))
    if configured:
        return frozenset(f.name for f in features.FEATURES if f.default)
    return recommended


def _save(wizard: Wizard, config: Path) -> None:
    """The data repo first, then the folders, the env file, and the switches."""
    from deadwax.sync.repository import Repository

    say = wizard.console.say
    wizard.home.mkdir(parents=True, exist_ok=True)
    repository = Repository.for_home(wizard.home)
    for directory in wizard.make:
        directory.mkdir(parents=True, exist_ok=True)
        say(f"Created {directory}")
    if wizard.env.save():
        say(f"Wrote {wizard.env.path} (mode 600)")
    if not wizard.chosen:
        return
    hand_edited = (
        config.exists() and repository.changed(config) and repository.committed(config) is not None
    )
    written = write_config(config, wizard.on)
    if not written and not repository.changed(config):
        return
    if written:
        say(f"Wrote {config}")
    if hand_edited:
        say(f"Not committing {config}: it had changes of yours; commit them when ready")
        return
    _commit(repository, config, wizard.on)


def _commit(repository: Repository, config: Path, on: frozenset[str]) -> None:
    from deadwax import features

    off = [f.name for f in features.FEATURES if f.name not in on]
    body = f"On: {', '.join(sorted(on)) or 'none'}. Off: {', '.join(off) or 'none'}."
    with repository.lock():
        repository.check_branch()
        repository.commit_files([config], COMMIT_SUBJECT, body)


def write_config(path: Path, on: Iterable[str]) -> bool:
    """Write the switches to ``path``, editing only their lines in an existing file.

    Whether the file changed.
    """
    from deadwax import features

    chosen = {f.name: f.name in set(on) for f in features.FEATURES}
    if not path.exists():
        text = _template().format(**{name: _toml(value) for name, value in chosen.items()})
        _replace(path, text)
        return True
    before = path.read_text(encoding="utf-8")
    after = _edited(before, chosen)
    if after == before:
        return False
    _replace(path, after)
    return True


def _edited(text: str, chosen: dict[str, bool]) -> str:
    lines = text.splitlines(keepends=True)
    seen: set[str] = set()
    for index, line in enumerate(lines):
        match = _SWITCH.match(line)
        if match is None or match["name"] not in chosen:
            continue
        name = match["name"]
        seen.add(name)
        lines[index] = f"{match['lead']}{_toml(chosen[name])}{match['rest']}"
    missing = [name for name in chosen if name not in seen]
    if missing:
        if lines and not lines[-1].endswith("\n"):
            lines[-1] += "\n"
        if not any(line.strip() == "[features]" for line in lines):
            lines.append("[features]\n")
        lines.extend(f"{name} = {_toml(chosen[name])}\n" for name in missing)
    return "".join(lines)


_SWITCH = re.compile(r'^(?P<lead>\s*"?(?P<name>[a-z-]+)"?\s*=\s*)(?:true|false)(?P<rest>.*)$', re.S)


def _toml(value: bool) -> str:
    return "true" if value else "false"


def _template() -> str:
    from importlib.resources import files

    return files("deadwax.init").joinpath(TEMPLATE).read_text(encoding="utf-8")


def _replace(path: Path, text: str) -> None:
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    temporary.write_text(text, encoding="utf-8")
    os.replace(temporary, path)


def _steps(on: frozenset[str], *, imported: bool = False, in_container: bool = False) -> list[str]:
    """What is left; after init's own import, importing is no longer among it."""
    steps = [
        CONTAINER_PHONE_STEP if in_container and feature == "phone" else step
        for feature, step in NEXT_STEPS
        if feature is None or feature in on
    ]
    return steps[1:] if imported else steps


COMMAND = Command(
    name="init",
    help="set up a new home: ask a few questions, write secrets/.env and deadwax.toml, "
    "then run doctor",
    configure=configure,
    run=run,
)
