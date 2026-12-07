"""The questions ``deadwax init`` asks, in the order the features need them.

What is asked follows :data:`deadwax.features.FEATURES`: the core's settings
always, then each variable of each feature switched on, once, in the table's
order. A variable with no question of its own here is asked plainly, naming
``secrets/.env.example``, so a feature added to the table is asked about without
a change here.

Every answer goes into the :class:`~deadwax.init.envfile.EnvFile` in memory; the
caller writes it, so a quit keeps what was answered and nothing half-checked.
Enter keeps what the file holds. Only on a first run -- no env file yet -- does
enter also take a suggestion for an unset key: the Tailscale login, a new
``REQUEST_TOKEN``, the container's paths. On a re-run an unset key stays unset
on enter, and ``+`` takes the suggestion, so pressing enter throughout leaves
the file byte-identical. The phone's login comes first, then a tagged phone's
capability, which enter skips; a capability given after enter took the suggested
login drops that login, since a tagged phone has none.

A secret is read with ``getpass``, never echoed, never printed back: one already
set is shown as ``(set)``.

After the core questions comes Spotify (#144): yes asks for an Exportify zip, by
its path or its name in ``<home>/exports/``, for the caller to import once the
home is saved, or turns on ``spotify-api`` for the advanced Web API path; no
points at Tempus, whose new playlists ``sync --watch`` adopts. With an
:class:`~deadwax.init.answers.Answers` file nothing is asked: each answer comes
from the file, and one it lacks is recorded there rather than asked.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from deadwax import container, features, home
from deadwax.acquire.processes import ToolUnavailableError
from deadwax.init.answers import FEATURES_KEY, SPOTIFY_API, SPOTIFY_KEY
from deadwax.init.envfile import UnstorableValueError, check_storable
from deadwax.request.cli import (
    CAPABILITY_PATTERN,
    CAPABILITY_VARIABLE,
    OWNER_VARIABLE,
    TOKEN_PATTERN,
    TOKEN_VARIABLE,
)
from deadwax.resolve.musicbrainz import ContactError, user_agent
from deadwax.sync.subsonic import (
    PASSWORD_VARIABLE,
    URL_VARIABLE,
    USER_VARIABLE,
    Credentials,
    NavidromeError,
    Subsonic,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from deadwax.acquire.processes import Runner
    from deadwax.init.answers import Answers
    from deadwax.init.envfile import EnvFile
    from deadwax.sync.subsonic import Http

#: The switches a new install starts with: the phone, the downloads, and the
#: lyrics and the radio, which are on by default and need nothing the core does
#: not (#190, #193).
RECOMMENDED = frozenset({"phone", "download", "lyrics", "radio"})
CONTACT_VARIABLE = "MUSICBRAINZ_CONTACT"
#: The capability docker/serve.json's AcceptAppCaps already lists.
DEFAULT_CAPABILITY = "example.com/cap/deadwax-request"
AUDIOBOOK_ROOT = "DEADWAX_AUDIOBOOK_ROOT"
AUDIOBOOK_INBOX = "DEADWAX_AUDIOBOOK_INBOX"
#: The keys an answers file may give as "", which sets nothing, as enter does: a tagged
#: phone has no login (#287), and the compose stack's books service sets its own folders
#: (#293). Every other key's "" is refused.
EMPTY_SETS_NOTHING = frozenset({OWNER_VARIABLE, AUDIOBOOK_ROOT, AUDIOBOOK_INBOX})
#: Said where an answers file lacks a book folder: what to write when the stack sets it.
LEFT_TO_THE_BOOKS_SERVICE = '"" where the compose stack\'s books service sets it'
#: What a variable's name says about it being a secret, read with getpass.
SECRET_SUFFIXES = ("_PASSWORD", "_SECRET", "_TOKEN", "_KEY")
#: Variables a question here never asks: written by another command.
NOT_ASKED = {
    "SPOTIFY_REFRESH_TOKEN": "written by 'deadwax snapshot --authorize'",
}
#: A login failure is any of the three answers' fault, so it is named under all three.
LOGIN_KEYS = f"{URL_VARIABLE}/{USER_VARIABLE}/{PASSWORD_VARIABLE}"
#: Typed on a re-run to take a suggestion that enter would not.
TAKE = "+"
#: The compose file's paths (#129), offered as defaults inside a container.
CONTAINER_LIBRARY = str(container.LIBRARY)
CONTAINER_NAVIDROME = "http://navidrome:4533"
TAILSCALE_TIMEOUT_SECONDS = 10.0
SPOTIFY_FEATURE = "spotify-api"
EXPORTIFY_STEPS = (
    "  1. Open https://exportify.app/ and log in with Spotify.",
    "  2. Press 'Export All'; it downloads one .zip holding every playlist.",
    "  3. Give that zip's path below, or put it in {exports}/ and give its name.",
)
NO_SPOTIFY = (
    "No Spotify import, then. To bring in a YouTube playlist instead, run "
    "'deadwax snapshot --from-youtube <playlist url> --commit'."
)


class Quit(Exception):
    """The user ended the questions: end of input, or Ctrl-C."""


@dataclass
class Console:
    """Where questions go and answers come from: a terminal, or a test's script."""

    read: Callable[[str], str]
    read_secret: Callable[[str], str]
    say: Callable[[str], None]

    def ask(self, prompt: str, *, secret: bool = False) -> str:
        try:
            return (self.read_secret if secret else self.read)(prompt)
        except (EOFError, KeyboardInterrupt) as exc:
            raise Quit from exc


@dataclass
class Wizard:
    """One run's questions, and what the answers will change."""

    console: Console
    env: EnvFile
    home: Path
    navidrome: Http
    #: The tailnet login of this node's owner, or None where it cannot be read.
    owner_login: Callable[[], str | None]
    new_token: Callable[[], str]
    in_container: bool = False
    #: Whether a path is a mount point: a test says which are, rather than the machine.
    mounted: Callable[[Path], bool] = os.path.ismount
    #: The switches turned on; the caller writes them to deadwax.toml.
    on: frozenset[str] = RECOMMENDED
    #: Directories the user agreed to have made.
    make: list[Path] = field(default_factory=list[Path])
    #: Whether the features question was answered, so deadwax.toml is to be written.
    chosen: bool = False
    asked: set[str] = field(default_factory=set[str])
    #: Keys whose suggestion was taken by enter rather than typed.
    defaulted: set[str] = field(default_factory=set[str])
    #: An Exportify export inside ``exports/`` to import once the home is saved.
    spotify_export: Path | None = None
    #: Where every answer comes from instead of the console, or None to ask.
    answers: Answers | None = None

    @property
    def fresh(self) -> bool:
        return not self.env.existed

    def run(self, current: frozenset[str]) -> None:
        """Ask everything. Raises :class:`Quit`, the answers so far kept in ``self``."""
        self.choose_features(current)
        self.library()
        self.navidrome_login()
        self.contact()
        self.spotify()
        for feature in features.FEATURES:
            if feature.name in self.on:
                self.feature_variables(feature)

    def choose_features(self, current: frozenset[str]) -> None:
        self.console.say("Which features should this install run? (the playlist core always runs)")
        for feature in features.FEATURES:
            mark = "x" if feature.name in current else " "
            self.console.say(f"  [{mark}] {feature.name:<12} {feature.description}")
        for feature in features.FEATURES:
            if feature.caution and feature.name not in current:
                self.console.say(f"  {feature.name} is off: {feature.caution}.")
        if self.answers is not None:
            self._answered_features(self.answers, current)
            return
        while True:
            typed = self.console.ask("Features, comma-separated, 'none', or enter for the ticked: ")
            try:
                self.on = _features(typed, current)
            except ValueError as exc:
                self.console.say(str(exc))
                continue
            self.chosen = True
            return

    def library(self) -> None:
        self.console.say(
            "\nThe music library is where the audio lives; Navidrome must serve the same folder."
        )
        self._directory(home.LIBRARY_ROOT_VARIABLE, "Music library folder", CONTAINER_LIBRARY)

    def navidrome_login(self) -> None:
        """Ask the URL, user and password, and log in with them before keeping any."""
        self.asked.update((URL_VARIABLE, USER_VARIABLE, PASSWORD_VARIABLE))
        self.console.say(
            "\nNavidrome plays the library and holds the synced playlists. Its admin account "
            "must exist first: open Navidrome in a browser once and create it there."
        )
        suggested = CONTAINER_NAVIDROME if self.in_container else None
        url = self._answer(URL_VARIABLE, "Navidrome URL", suggestion=suggested)
        user = self._answer(USER_VARIABLE, "Navidrome user")
        while True:
            password = self._answer(PASSWORD_VARIABLE, "Navidrome password", secret=True)
            if not (url and user and password) and self.answers is not None:
                return
            if not (url and user and password):
                # Not checkable, so nothing typed here is kept: only a login keeps them.
                self.console.say(
                    "Navidrome not set up: URL, user and password are all needed to log in, "
                    "and none of them is kept until it does. Run 'deadwax init' again to finish."
                )
                return
            try:
                folders = Subsonic(
                    Credentials(url.rstrip("/"), user, password), self.navidrome
                ).music_folders()
            except (NavidromeError, OSError, ValueError) as exc:
                if self.answers is not None:
                    self.answers.refuse(LOGIN_KEYS, f"Navidrome did not log in: {exc}")
                    return
                self.console.say(f"Navidrome did not log in: {exc}. Try again (Ctrl-D quits).")
                url = self._typed(URL_VARIABLE, "Navidrome URL", url)
                user = self._typed(USER_VARIABLE, "Navidrome user", user)
                continue
            for key, value in (
                (URL_VARIABLE, url),
                (USER_VARIABLE, user),
                (PASSWORD_VARIABLE, password),
            ):
                self._set(key, value)
            self.console.say(
                f"Logged in to Navidrome as {user}; it serves {len(folders)} libraries."
            )
            return

    def contact(self) -> None:
        self.asked.add(CONTACT_VARIABLE)
        self.console.say(
            "\nMusicBrainz asks every program to name a way to reach whoever runs it, and "
            "throttles anonymous ones first. Give an email address or a project URL."
        )
        self._ask(CONTACT_VARIABLE, "MusicBrainz contact", check=_contact_problem)

    def feature_variables(self, feature: features.Feature) -> None:
        for variable in feature.variables:
            if variable in self.asked:
                continue
            self.asked.add(variable)
            if variable in NOT_ASKED:
                continue
            if variable in (CAPABILITY_VARIABLE, OWNER_VARIABLE):
                self._phone_identity()
            elif variable == TOKEN_VARIABLE:
                self._token()
            elif variable in (AUDIOBOOK_ROOT, AUDIOBOOK_INBOX):
                self._book_folder(variable)
            else:
                self._ask(
                    variable,
                    f"{variable} ({feature.name}; see secrets/.env.example)",
                    secret=variable.endswith(SECRET_SUFFIXES),
                )

    def _phone_identity(self) -> None:
        """The owner's login, then a tagged phone's capability: the two ways to know the owner."""
        self.asked.update((OWNER_VARIABLE, CAPABILITY_VARIABLE))
        if self.answers is not None:
            self._ask(OWNER_VARIABLE, "Owner's Tailscale login", suggestion=self.owner_login())
            if self.answers.get(CAPABILITY_VARIABLE) is not None:
                # A file without it lacks nothing: a phone with a login needs none (#287).
                self._ask(
                    CAPABILITY_VARIABLE, "Phone's tailnet capability", check=_capability_problem
                )
            return
        self.console.say(
            "\nThe phone reaches deadwax over Tailscale. Give the Tailscale login the phone is "
            "signed in with: only that account may add songs. A phone tagged on the tailnet "
            "has no login: leave this empty and give its capability next."
        )
        login = self._answer(
            OWNER_VARIABLE, "Owner's Tailscale login", suggestion=self.owner_login()
        )
        self.console.say(
            "\nOnly for a tagged phone: the tailnet app capability your policy grants it, "
            f"such as {DEFAULT_CAPABILITY}. Enter skips it."
        )
        try:
            capability = self._answer(
                CAPABILITY_VARIABLE, "Phone's tailnet capability", check=_capability_problem
            )
        except Quit:
            # A quit keeps what was answered: the login given before it.
            self._set(OWNER_VARIABLE, login)
            raise
        if capability and OWNER_VARIABLE in self.defaulted:
            # Enter took the tailnet's suggestion, but a capability says the phone is
            # tagged and has no login: the suggestion is this server's owner, not the phone.
            self.console.say(
                f"A tagged phone has no login, so {login} is not kept; type it at the login "
                "question to keep both."
            )
            login = None
        if capability and capability != DEFAULT_CAPABILITY:
            self.console.say(
                f"docker/serve.json's AcceptAppCaps must name {capability} too, or the sidecar "
                "strips it and every request is refused."
            )
        self._set(OWNER_VARIABLE, login)
        self._set(CAPABILITY_VARIABLE, capability)

    def _token(self) -> None:
        self._ask(
            TOKEN_VARIABLE,
            "REQUEST_TOKEN, the phone shortcut's secret",
            secret=True,
            suggestion=self.new_token(),
            shown="a new one",
            check=lambda token: (
                None
                if TOKEN_PATTERN.fullmatch(token)
                else "a token is at least 43 URL-safe characters; enter makes one"
            ),
        )

    def _book_folder(self, key: str) -> None:
        label = "Audiobook library" if key == AUDIOBOOK_ROOT else "Audiobook inbox"
        label = f"{label} folder"
        if self.answers is not None:
            # Named only where the file lacks the key: a newcomer is told what to write.
            label = f"{label}, or {LEFT_TO_THE_BOOKS_SERVICE}"
        self._directory(key, label, None, check=lambda value: self._unheld_book_folder(key, value))

    def _unheld_book_folder(self, key: str, value: str) -> str | None:
        """Why this container cannot hold the book folder ``value``, or None if it can.

        In the compose stack only the books services mount ``/data/books``; init runs in
        the sync container, where a folder under it could never be made (#293).
        """
        typed = Path(value)
        where = Path(os.path.normpath(typed if typed.is_absolute() else self.home / typed))
        if not self.in_container or not where.is_relative_to(container.BOOKS_MOUNT):
            return None
        if self.mounted(container.BOOKS_MOUNT):
            return None
        return (
            f"{container.BOOKS_MOUNT} is not mounted in this container: the books service "
            f'sets {key} itself, so leave it unset ("" in an answers file)'
        )

    def _directory(
        self,
        key: str,
        label: str,
        container_default: str | None,
        *,
        check: Callable[[str], str | None] | None = None,
    ) -> None:
        self.asked.add(key)
        suggestion = container_default if self.in_container else None
        value = self._ask(key, label, suggestion=suggestion, check=check)
        if value is None:
            return
        typed = Path(value)
        where = typed if typed.is_absolute() else self.home / typed
        problem = check(value) if check else None
        if problem is not None:
            # Kept from secrets/.env, which no check reads; a typed or named one was refused.
            self.console.say(f"Not making {where}, which {self.env.path} sets: {problem}")
            return
        if where.is_dir() or where in self.make:
            return
        if self.answers is not None:
            # The file named the folder; a scripted install has nobody to ask.
            self.make.append(where)
            return
        create = self.console.ask(f"{where} does not exist. Create it? [Y/n] ").strip().lower()
        if create in ("", "y", "yes"):
            self.make.append(where)

    def _ask(
        self,
        key: str,
        label: str,
        *,
        secret: bool = False,
        suggestion: str | None = None,
        shown: str | None = None,
        check: Callable[[str], str | None] | None = None,
    ) -> str | None:
        """Ask for ``key`` until the answer is storable and passes ``check``; set it."""
        value = self._answer(
            key, label, secret=secret, suggestion=suggestion, shown=shown, check=check
        )
        self._set(key, value)
        return value

    def _answer(
        self,
        key: str,
        label: str,
        *,
        secret: bool = False,
        suggestion: str | None = None,
        shown: str | None = None,
        check: Callable[[str], str | None] | None = None,
    ) -> str | None:
        """The value ``key`` should have: kept, suggested or typed. Sets nothing."""
        current = self.env.get(key) or None
        offered = suggestion if current is None else None
        if self.answers is not None:
            return self._answered(key, label, current or offered, check)
        hint = self._hint(current, offered, secret=secret, shown=shown)
        while True:
            typed = self.console.ask(f"{label} [{hint}]: ", secret=secret)
            typed = typed if secret else typed.strip()
            if not typed:
                if current is None and offered is not None and self.fresh:
                    self.defaulted.add(key)
                return current if current is not None else (offered if self.fresh else None)
            if typed == TAKE and offered is not None:
                return offered
            problem = check(typed) if check else None
            if problem is None:
                problem = _unstorable(key, typed)
            if problem is None:
                return typed
            self.console.say(problem)

    def spotify(self) -> None:
        """Ask whether there is a Spotify catalogue to import, and where its export is."""
        exports = self.home / home.EXPORTS
        if self.answers is not None:
            self._answered_spotify(self.answers, exports)
            return
        while True:
            typed = (
                self.console.ask("\nDo you have Spotify playlists to bring over? [Y/n] ")
                .strip()
                .lower()
            )
            if typed in ("", "y", "yes", "n", "no"):
                break
        if typed.startswith("n"):
            self.console.say(NO_SPOTIFY)
            return
        self.console.say("Export them with Exportify; nothing needs a Spotify password here:")
        for step in EXPORTIFY_STEPS:
            self.console.say(step.format(exports=exports))
        while True:
            typed = self.console.ask(
                f"The zip's path, or its name in {exports}/ (enter skips; '{SPOTIFY_API}' uses "
                "the Spotify Web API instead, advanced): "
            ).strip()
            if not typed:
                self.console.say(
                    "No import now. Later: 'deadwax snapshot --from-csv <zip> --commit'."
                )
                return
            if typed.lower() == SPOTIFY_API:
                self._spotify_api()
                return
            found, problem = _export(exports, typed)
            if found is not None:
                self.spotify_export = found
                return
            self.console.say(problem)

    def _spotify_api(self) -> None:
        self.on = self.on | {SPOTIFY_FEATURE}
        self.console.say(
            "The Spotify Web API needs a Spotify developer app: its client id and secret are "
            "asked below, then 'deadwax snapshot --authorize' and 'deadwax snapshot' import."
        )

    def _answered_spotify(self, answers: Answers, exports: Path) -> None:
        value = answers.get(SPOTIFY_KEY)
        if value is None:
            answers.lack(
                SPOTIFY_KEY, f"an Exportify zip in {exports}/, false for none, or '{SPOTIFY_API}'"
            )
        elif value is False:
            self.console.say(NO_SPOTIFY)
        elif value == SPOTIFY_API:
            self._spotify_api()
        elif isinstance(value, str) and value:
            found, problem = _export(exports, value)
            if found is None:
                answers.refuse(SPOTIFY_KEY, problem)
            self.spotify_export = found
        else:
            answers.refuse(
                SPOTIFY_KEY, f"name a zip in {exports}/, false for none, or '{SPOTIFY_API}'"
            )

    def _answered_features(self, answers: Answers, current: frozenset[str]) -> None:
        value = answers.get(FEATURES_KEY)
        if value is None:
            answers.lack(FEATURES_KEY, 'the features to run, a list such as ["phone"]')
            return
        listed = cast("list[object]", value) if isinstance(value, list) else None
        if listed is None or not all(isinstance(name, str) for name in listed):
            answers.refuse(FEATURES_KEY, 'a list of feature names, such as ["phone"]')
            return
        names = [str(name) for name in listed]
        try:
            self.on = _features(",".join(names), current) if names else frozenset()
        except ValueError as exc:
            answers.refuse(FEATURES_KEY, str(exc))
            return
        self.chosen = True

    def _answered(
        self,
        key: str,
        label: str,
        otherwise: str | None,
        check: Callable[[str], str | None] | None,
    ) -> str | None:
        """``key``'s answer from the file, else what is kept or suggested; None if neither."""
        assert self.answers is not None
        value = self.answers.get(key)
        if value == "" and key in EMPTY_SETS_NOTHING:
            # "" is enter on a re-run, keeping what is set and taking no suggestion.
            return self.env.get(key) or None
        if value is None:
            if otherwise is None:
                self.answers.lack(key, label)
            return otherwise
        if not isinstance(value, str) or not value:
            self.answers.refuse(key, "give it as a non-empty string")
            return None
        problem = (check(value) if check else None) or _unstorable(key, value)
        if problem is not None:
            self.answers.refuse(key, problem)
            return None
        return value

    def _typed(self, key: str, label: str, before: str) -> str:
        """Asked again after a refused login: enter keeps what was just given."""
        while True:
            typed = self.console.ask(f"{label} [{before}]: ").strip()
            if not typed:
                return before
            problem = _unstorable(key, typed)
            if problem is None:
                return typed
            self.console.say(problem)

    def _hint(
        self, current: str | None, offered: str | None, *, secret: bool, shown: str | None
    ) -> str:
        if current is not None:
            return "(set), enter keeps it" if secret else f"{current}, enter keeps it"
        if offered is None:
            return "not set, enter leaves it unset"
        said = shown or ("(suggested)" if secret else offered)
        if self.fresh:
            return f"enter takes {said}"
        return f"not set, enter leaves it unset, '{TAKE}' takes {said}"

    def _set(self, key: str, value: str | None) -> None:
        if value:
            self.env.set(key, value)


def _features(typed: str, current: frozenset[str]) -> frozenset[str]:
    text = typed.strip().lower()
    if not text:
        return current
    if text == "none":
        return frozenset()
    names = {name.strip() for name in text.split(",") if name.strip()}
    unknown = sorted(names - set(features.BY_NAME))
    if unknown:
        known = ", ".join(feature.name for feature in features.FEATURES)
        raise ValueError(f"Not a feature: {', '.join(unknown)}. The features are: {known}")
    return frozenset(names)


def _export(exports: Path, typed: str) -> tuple[Path | None, str]:
    """The export ``typed`` names, or None and why not.

    A bare or relative name is looked for in ``exports``, which sits inside the
    home and so is the folder a container sees too; an absolute or ``~`` path is
    taken as it is, as the issue's "gives that path" says.
    """
    given = Path(typed).expanduser()
    where = given if given.is_absolute() else exports / given
    if not where.is_file():
        return None, (
            f"No file at {where}. Give the zip's path, or put it in {exports}/ (the folder "
            "a container sees, inside DEADWAX_HOME) and give its name."
        )
    return where.resolve(), ""


def known_answers() -> set[str]:
    """Every key an answers file may hold: init's own two and each variable it sets."""
    variables = {variable for feature in features.FEATURES for variable in feature.variables}
    return {FEATURES_KEY, SPOTIFY_KEY, CONTACT_VARIABLE, *variables} - set(NOT_ASKED)


def _capability_problem(capability: str) -> str | None:
    if CAPABILITY_PATTERN.fullmatch(capability):
        return None
    return (
        "not a capability Tailscale would grant: it takes a domain-shaped name, such as "
        f"{DEFAULT_CAPABILITY}"
    )


def _contact_problem(contact: str) -> str | None:
    try:
        user_agent(contact)
    except ContactError as exc:
        return str(exc)
    return None


def _unstorable(key: str, value: str) -> str | None:
    try:
        check_storable(key, value)
    except UnstorableValueError as exc:
        return str(exc)
    return None


def tailscale_login(runner: Runner, which: Callable[[str], str | None]) -> str | None:
    """The login owning this node, from ``tailscale status --json``; None if unreadable.

    A tagged node has no human owner, so it suggests nothing: its ``User`` entry
    names the tailnet (``<tailnet>.ts.net``) or ``tagged-devices``, never a person.
    """
    if which("tailscale") is None:
        return None
    try:
        result = runner.run(["tailscale", "status", "--json"], timeout=TAILSCALE_TIMEOUT_SECONDS)
        status = json.loads(result.stdout) if result.ok else None
    except (ToolUnavailableError, ValueError):
        return None
    if not isinstance(status, dict):
        return None
    document = cast("dict[str, Any]", status)
    me = document.get("Self")
    users = document.get("User")
    if not isinstance(me, dict) or not isinstance(users, dict):
        return None
    node = cast("dict[str, Any]", me)
    if node.get("Tags"):
        return None
    owner = cast("dict[str, Any]", users).get(str(node.get("UserID")))
    login = cast("dict[str, Any]", owner).get("LoginName") if isinstance(owner, dict) else None
    if not isinstance(login, str) or not login or login == "tagged-devices":
        return None
    return login
