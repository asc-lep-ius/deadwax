"""``deadwax init``: a few questions write ``secrets/.env`` and ``deadwax.toml`` (#130).

Driven with scripted answers through :class:`~deadwax.init.questions.Console`,
Navidrome through ``tests/fake_navidrome.py`` and ``doctor`` through the faked
world ``tests/doctor_world.py`` builds, so nothing here reaches the network.
The Spotify step's import (#139's ``snapshot --from-csv --commit``) is faked
in most tests, which check that init hands it the export and prints its
output before doctor's; one runs the real import, to see it land in one commit.
"""

from __future__ import annotations

import json
import logging
import stat
import subprocess
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from conftest import contents
from doctor_world import FakeTools, World, free_port
from fake_navidrome import OWNER, PASSWORD, URL, FakeNavidrome
from request_phone import OWNER_LOGIN, TOKEN
from test_exportify_parsing import export, row

from deadwax import container, features, home
from deadwax.acquire.processes import Result
from deadwax.command import EXIT_FAILURE, EXIT_OK
from deadwax.doctor import checks
from deadwax.doctor import cli as doctor_cli
from deadwax.init import cli as init_cli
from deadwax.init.answers import Answers
from deadwax.init.envfile import EnvFile
from deadwax.init.questions import (
    CONTAINER_LIBRARY,
    CONTAINER_NAVIDROME,
    Console,
    Wizard,
    tailscale_login,
)
from deadwax.request.cli import (
    CAPABILITY_PATTERN,
    CAPABILITY_VARIABLE,
    OWNER_VARIABLE,
    TOKEN_VARIABLE,
)

if TYPE_CHECKING:
    from collections.abc import Sequence

CONTACT = "owner@example.org"
WRONG = "not the password"
NO_SPOTIFY = "n"
FORECAST = "forecast: 2 playlists, 2 songs to fetch"

#: What init's recommended switches leave off: deezer among them, by its terms (#160).
RECOMMENDED_OFF = {"books", "spotify-api", "versions", "deezer"}


@dataclass
class Script:
    """A terminal whose user types ``answers`` in order, then presses Ctrl-D."""

    answers: list[str]
    prompts: list[str] = field(default_factory=list[str])
    said: list[str] = field(default_factory=list[str])
    secret_prompts: list[str] = field(default_factory=list[str])

    def read(self, prompt: str) -> str:
        self.prompts.append(prompt)
        if not self.answers:
            raise EOFError
        return self.answers.pop(0)

    def read_secret(self, prompt: str) -> str:
        self.secret_prompts.append(prompt)
        return self.read(prompt)

    @property
    def console(self) -> Console:
        return Console(self.read, self.read_secret, self.said.append)

    @property
    def transcript(self) -> str:
        return "\n".join([*self.prompts, *self.said])


@dataclass
class Setup:
    root: Path
    library: Path
    navidrome: FakeNavidrome = field(default_factory=FakeNavidrome)
    doctor_runs: int = 0
    imported: list[Path] = field(default_factory=list["Path"])
    import_code: int = EXIT_OK
    #: Run snapshot's real committing import rather than the fake.
    real_import: bool = False

    @property
    def env_file(self) -> Path:
        return self.root / home.ENV_FILE

    @property
    def exports(self) -> Path:
        return self.root / home.EXPORTS

    def run(
        self,
        script: Script,
        *,
        owner: str | None = OWNER_LOGIN,
        in_container: bool = False,
        answers: Answers | None = None,
        mounts: frozenset[Path] = frozenset(),
    ) -> int:
        def doctor() -> None:
            self.doctor_runs += 1
            port = free_port()
            world = World(
                self.root, self.library, self.env_file, self.navidrome, FakeTools(port=port), port
            )
            script.said.append(doctor_cli.render(checks.run(world.probe())))

        def import_export(path: Path) -> int:
            self.imported.append(path)
            if self.real_import:
                script.said.append("import started")
                return init_cli._import_export(path)  # pyright: ignore[reportPrivateUsage]
            script.said.append(FORECAST)
            return self.import_code

        return init_cli.init(
            self.root,
            script.console,
            navidrome=self.navidrome,
            owner_login=lambda: owner,
            new_token=lambda: TOKEN,
            in_container=in_container,
            doctor=doctor,
            import_export=import_export,
            answers=answers,
            mounted=lambda path: path in mounts,
        )


@pytest.fixture
def setup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Setup:
    for variable in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"):
        monkeypatch.delenv(variable, raising=False)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "gitconfig"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    root = tmp_path / "home"
    root.mkdir()
    monkeypatch.setenv(home.HOME_VARIABLE, str(root))
    return Setup(root, tmp_path / "library")


def _git(root: Path, *arguments: str) -> str:
    return subprocess.run(
        ["git", "-C", str(root), *arguments], capture_output=True, text=True, check=True
    ).stdout.strip()


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def _recommended(setup: Setup, *, password: Sequence[str] = (PASSWORD,)) -> list[str]:
    """Features: enter. Library: typed, created. Navidrome. Contact. No Spotify.

    Then enter at the phone's three: the login, the capability, the token.
    """
    navidrome = [URL, OWNER, password[0]]
    for retry in password[1:]:
        navidrome += ["", "", retry]
    return ["", str(setup.library), "", *navidrome, CONTACT, NO_SPOTIFY, "", "", ""]


def test_the_recommended_setup_from_nothing(setup: Setup) -> None:
    script = Script(_recommended(setup))

    assert setup.run(script) == EXIT_OK

    assert script.answers == []
    values = home.read_env_file(setup.env_file)
    assert values == {
        "DEADWAX_LIBRARY_ROOT": str(setup.library),
        "NAVIDROME_URL": URL,
        "NAVIDROME_USER": OWNER,
        "NAVIDROME_PASSWORD": PASSWORD,
        "MUSICBRAINZ_CONTACT": CONTACT,
        "REQUEST_OWNER_LOGIN": OWNER_LOGIN,
        "REQUEST_TOKEN": TOKEN,
    }
    assert _mode(setup.env_file) == 0o600
    assert _mode(setup.env_file.parent) == 0o700
    assert setup.library.is_dir()
    switches = features.load(setup.root / features.CONFIG)
    assert switches.off == RECOMMENDED_OFF
    written = (setup.root / features.CONFIG).read_text()
    assert "deezer = false" in written
    assert "https://developers.deezer.com/termsofuse" in written
    assert "deezer is off: Deezer's developer terms reserve its API" in script.transcript
    assert _git(setup.root, "rev-parse", "--show-toplevel") == str(setup.root.resolve())
    assert "deadwax.toml" in _git(setup.root, "ls-files").splitlines()
    assert _git(setup.root, "status", "--porcelain") == ""
    assert setup.doctor_runs == 1
    assert "ok      core        data repo:" in script.transcript
    assert "ok      core        Navidrome: logged in" in script.transcript
    assert "ok      phone       variables:" in script.transcript
    # A phone with a login is told the capability is for a tagged phone, and enter skips it.
    assert "Only for a tagged phone" in script.transcript
    assert "Enter skips it." in script.transcript
    assert CAPABILITY_VARIABLE not in values


def test_the_password_is_read_with_getpass_and_never_shown(setup: Setup) -> None:
    script = Script(_recommended(setup))
    setup.run(script)

    assert any("password" in prompt for prompt in script.secret_prompts)
    assert any("REQUEST_TOKEN" in prompt for prompt in script.secret_prompts)
    assert PASSWORD not in script.transcript
    assert TOKEN not in script.transcript

    rerun = Script([""] * 40)
    setup.run(rerun)
    assert "(set)" in rerun.transcript
    assert PASSWORD not in rerun.transcript
    assert TOKEN not in rerun.transcript


def test_a_refused_login_is_said_and_asked_again(setup: Setup) -> None:
    written: list[bool] = []
    script = Script(_recommended(setup, password=(WRONG, PASSWORD)))
    read = script.read

    def watching(prompt: str) -> str:
        written.append(setup.env_file.exists())
        return read(prompt)

    script.read = watching

    assert setup.run(script) == EXIT_OK

    assert "Navidrome did not log in" in script.transcript
    assert "refused" in script.transcript
    assert script.secret_prompts.count("Navidrome password [not set, enter leaves it unset]: ") == 2
    assert not any(written)
    assert home.read_env_file(setup.env_file)["NAVIDROME_PASSWORD"] == PASSWORD


def test_quitting_after_a_refused_login_keeps_only_what_was_accepted(setup: Setup) -> None:
    answers = ["", str(setup.library), "", URL, OWNER, WRONG]
    script = Script(answers)

    assert setup.run(script) == EXIT_FAILURE

    values = home.read_env_file(setup.env_file)
    assert values == {"DEADWAX_LIBRARY_ROOT": str(setup.library)}
    assert features.load(setup.root / features.CONFIG).off == RECOMMENDED_OFF
    assert setup.doctor_runs == 0
    assert "Run 'deadwax init' again" in script.transcript


def test_leaving_the_password_empty_after_a_refusal_keeps_no_navidrome_answer(
    setup: Setup,
) -> None:
    answers = _recommended(setup, password=(WRONG, ""))
    script = Script(answers)

    setup.run(script)

    values = home.read_env_file(setup.env_file)
    assert not {"NAVIDROME_URL", "NAVIDROME_USER", "NAVIDROME_PASSWORD"} & set(values)
    assert values["MUSICBRAINZ_CONTACT"] == CONTACT
    assert "none of them is kept until it does" in script.transcript


def test_a_data_repo_on_another_branch_is_refused_before_any_question(setup: Setup) -> None:
    setup.run(Script(_recommended(setup)))
    _git(setup.root, "switch", "--quiet", "-c", "elsewhere")
    env = setup.env_file.read_bytes()
    script = Script([])

    assert setup.run(script) == EXIT_FAILURE

    assert script.prompts == []
    assert "not the default branch main" in script.transcript
    assert setup.env_file.read_bytes() == env


class _ComposeNavidrome(FakeNavidrome):
    """The fake, answering at the compose file's service name instead of its own URL."""

    def request_json(self, method: str, url: str, **kwargs: Any) -> Any:
        return super().request_json(method, url.replace(CONTAINER_NAVIDROME, URL), **kwargs)


def test_in_a_container_enter_takes_the_compose_paths(setup: Setup) -> None:
    # Features, library (enter, then decline creating it), Navidrome URL (enter).
    script = Script(["", "", "n", "", OWNER, PASSWORD, CONTACT, NO_SPOTIFY, "", ""])
    setup.navidrome = _ComposeNavidrome()

    setup.run(script, in_container=True)

    values = home.read_env_file(setup.env_file)
    assert values["DEADWAX_LIBRARY_ROOT"] == CONTAINER_LIBRARY
    assert values["NAVIDROME_URL"] == CONTAINER_NAVIDROME
    assert "Logged in to Navidrome" in script.transcript


def test_re_running_keeps_what_is_there(setup: Setup) -> None:
    before = f"# kept by hand, not by init\nNAVIDROME_URL={URL}\n"
    setup.env_file.parent.mkdir()
    setup.env_file.write_text(before)
    setup.env_file.chmod(0o600)
    script = Script([""] * 40)

    assert setup.run(script) == EXIT_OK

    assert setup.env_file.read_bytes() == before.encode()
    # Configured without a deadwax.toml means every feature was at its default: it stays so.
    assert features.load(setup.root / features.CONFIG).off == {"deezer"}


def test_a_second_run_with_every_answer_kept_changes_nothing(setup: Setup) -> None:
    setup.run(Script(_recommended(setup)))
    env, config = setup.env_file.read_bytes(), (setup.root / features.CONFIG).read_bytes()
    head = _git(setup.root, "rev-parse", "HEAD")

    assert setup.run(Script([""] * 40)) == EXIT_OK

    assert setup.env_file.read_bytes() == env
    assert (setup.root / features.CONFIG).read_bytes() == config
    assert _git(setup.root, "rev-parse", "HEAD") == head


def test_on_a_re_run_a_suggestion_is_taken_only_when_asked(setup: Setup) -> None:
    setup.env_file.parent.mkdir()
    setup.env_file.write_text("# configured\n")
    # Features: phone only; then enter until the owner login, which '+' takes; the
    # capability is skipped, and '+' takes the token.
    script = Script(["phone", "", "", "", "", "", NO_SPOTIFY, "+", "", "+"])

    setup.run(script)

    values = home.read_env_file(setup.env_file)
    assert values == {"REQUEST_OWNER_LOGIN": OWNER_LOGIN, "REQUEST_TOKEN": TOKEN}


def test_changing_the_features_edits_only_their_lines(setup: Setup) -> None:
    setup.run(Script(_recommended(setup)))
    config = setup.root / features.CONFIG
    config.write_text(config.read_text().replace("# narrate:", "# my note\n# narrate:"))
    _git(setup.root, "commit", "--quiet", "-am", "my note")

    setup.run(Script(["phone,books", *[""] * 40]))

    text = config.read_text()
    assert "# my note\n" in text
    assert features.load(config).off == {
        "download",
        "spotify-api",
        "versions",
        "deezer",
        "lyrics",
        "radio",
    }
    assert _git(setup.root, "status", "--porcelain") == ""


def test_a_home_holding_other_files_is_refused_before_any_question(setup: Setup) -> None:
    (setup.root / "notes.txt").write_text("mine")
    script = Script([])

    assert setup.run(script) == EXIT_FAILURE

    assert script.prompts == []
    assert "will not make it its data repo" in script.transcript
    assert sorted(p.name for p in setup.root.iterdir()) == ["notes.txt"]


def test_init_names_the_file_that_stops_it(setup: Setup) -> None:
    """Scenario: init names the file that stops it (#285)."""
    for name in ("exports", "secrets"):
        (setup.root / name).mkdir()
    (setup.root / "answers.toml").write_text(ANSWERS.format(library=setup.library))
    before = contents(setup.root)
    script = Script([])

    assert setup.run(script, answers=Answers.read(setup.root / "answers.toml")) == EXIT_FAILURE

    assert script.prompts == []
    assert "will not make it its data repo" in script.transcript
    assert "In the way: answers.toml." in script.transcript
    assert (
        "A new home may hold only .deadwax-init.lock, cache, deadwax.toml, exports, secrets "
        "and an empty manifests/." in script.transcript
    )
    assert f"Move it out of {setup.root.resolve()}" in script.transcript
    assert "run 'deadwax init' again" in script.transcript
    assert "'deadwax init --answers secrets/answers.toml'" in script.transcript
    assert contents(setup.root) == before


def test_a_refusal_names_five_entries_and_counts_the_rest(setup: Setup) -> None:
    """Scenario: Many entries are summarised (#285)."""
    for number in range(12):
        (setup.root / f"notes-{number:02}.txt").write_text("mine")
    before = contents(setup.root)
    script = Script([])

    assert setup.run(script) == EXIT_FAILURE

    named = ", ".join(f"notes-{number:02}.txt" for number in range(5))
    assert f"In the way: {named} and 7 more." in script.transcript
    assert "notes-05.txt" not in script.transcript
    assert f"Move them out of {setup.root.resolve()}" in script.transcript
    assert "answers file" not in script.transcript
    assert contents(setup.root) == before


def test_a_contact_musicbrainz_would_refuse_is_asked_again(setup: Setup) -> None:
    answers = _recommended(setup)
    answers.insert(answers.index(CONTACT), "nobody")
    script = Script(answers)

    setup.run(script)

    assert "not an email address or an http(s) URL" in script.transcript
    assert home.read_env_file(setup.env_file)["MUSICBRAINZ_CONTACT"] == CONTACT


def test_the_written_template_turns_on_what_was_chosen(tmp_path: Path) -> None:
    config = tmp_path / features.CONFIG
    assert init_cli.write_config(config, {"books"})
    off = {"phone", "download", "spotify-api", "versions", "deezer", "lyrics", "radio"}
    assert features.load(config).off == off
    assert config.read_text().startswith("# Which parts of deadwax")
    assert not init_cli.write_config(config, {"books"})


class _Status:
    """``tailscale status --json``, cut down to what the login lookup reads.

    Shaped after tailscale's ``ipnstate.Status`` (``Self.UserID`` keying ``User``),
    not recorded.
    """

    def __init__(self, login: str, tags: Sequence[str] = ()) -> None:
        node: dict[str, object] = {"UserID": 42, "HostName": "server"}
        if tags:
            node["Tags"] = list(tags)
        self.document = {
            "Self": node,
            "User": {"42": {"ID": 42, "LoginName": login}},
        }

    def run(self, argv: Sequence[str], *, timeout: float) -> Result:
        assert tuple(argv) == ("tailscale", "status", "--json")
        return Result(tuple(argv), 0, json.dumps(self.document), "")


def test_the_owner_login_is_read_from_this_node() -> None:
    assert tailscale_login(_Status("alice@github"), lambda _: "/usr/bin/tailscale") == (
        "alice@github"
    )


def test_a_tagged_node_or_no_tailscale_suggests_no_login() -> None:
    assert tailscale_login(_Status("tagged-devices"), lambda _: "/usr/bin/tailscale") is None
    # A tagged node's user entry names the tailnet, as tailscale 1.104 prints it.
    tagged = _Status("example-tailnet.ts.net", tags=["tag:server"])
    assert tailscale_login(tagged, lambda _: "/usr/bin/tailscale") is None
    assert tailscale_login(_Status("alice@github"), lambda _: None) is None


def _zip_export(setup: Setup, *names: str) -> Path:
    """An Exportify Export All zip in the home's exports/, one CSV per playlist."""
    setup.exports.mkdir(parents=True, exist_ok=True)
    archive = setup.exports / "spotify_playlists.zip"
    with zipfile.ZipFile(archive, "w") as bundle:
        for name in names:
            bundle.writestr(f"{name.lower().replace(' ', '_')}.csv", export(row(), name=name).text)
    return archive


def _with_spotify(setup: Setup, *spotify: str) -> list[str]:
    answers = _recommended(setup)
    at = answers.index(NO_SPOTIFY)
    return [*answers[:at], *spotify, *answers[at + 1 :]]


def test_a_spotify_export_is_imported_and_its_forecast_printed_before_doctor(
    setup: Setup,
) -> None:
    archive = _zip_export(setup, "Road Trip", "Late Night")
    script = Script(_with_spotify(setup, "", archive.name))

    assert setup.run(script) == EXIT_OK

    assert script.answers == []
    assert setup.imported == [archive.resolve()]
    assert "Export All" in script.transcript
    assert str(setup.exports) in script.transcript
    said = script.said
    forecast = said.index(FORECAST)
    assert forecast < said.index("\ndeadwax doctor:")
    # The import runs on a saved home: the data repo and its env file exist by then.
    assert _git(setup.root, "rev-parse", "--show-toplevel") == str(setup.root.resolve())
    assert features.load(setup.root / features.CONFIG).off == RECOMMENDED_OFF


def test_an_export_of_two_playlists_lands_in_one_commit_before_doctor(
    setup: Setup, caplog: pytest.LogCaptureFixture
) -> None:
    """#144 scenario 1 on #139's import: two manifests, one commit, the forecast first."""
    caplog.set_level(logging.INFO)
    setup.real_import = True
    archive = _zip_export(setup, "Road Trip", "Late Night")
    before = len(caplog.records)
    script = Script(_with_spotify(setup, "", archive.name))

    assert setup.run(script) == EXIT_OK

    landed = _git(setup.root, "show", "--name-only", "--format=", "HEAD").splitlines()
    assert sorted(landed) == ["manifests/late-night.json", "manifests/road-trip.json"]
    said = [record.getMessage() for record in caplog.records[before:]]
    assert any("2 playlist(s) imported" in line for line in said), said
    assert setup.doctor_runs == 1
    assert script.said.index("import started") < script.said.index("\ndeadwax doctor:")


def test_an_export_given_by_its_path_outside_the_home_is_imported(
    setup: Setup, tmp_path: Path
) -> None:
    outside = tmp_path / "export.zip"
    _zip_export(setup, "Road Trip").rename(outside)
    script = Script(_with_spotify(setup, "y", str(outside)))

    assert setup.run(script) == EXIT_OK

    assert setup.imported == [outside.resolve()]


def test_after_an_import_what_is_left_starts_at_resolve_not_another_import(
    setup: Setup,
) -> None:
    archive = _zip_export(setup, "Road Trip")
    script = Script(_with_spotify(setup, "y", archive.name))

    assert setup.run(script) == EXIT_OK

    assert f"  1. {init_cli.RESOLVE}" in script.said
    assert any(line.startswith("  2. Keep 'deadwax sync --watch'") for line in script.said)
    assert "Import a playlist" not in script.transcript


def test_a_failed_import_still_lists_importing_as_what_is_left(setup: Setup) -> None:
    archive = _zip_export(setup, "Road Trip")
    setup.import_code = EXIT_FAILURE
    script = Script(_with_spotify(setup, "y", archive.name))

    assert setup.run(script) == EXIT_FAILURE

    assert "Import a playlist" in script.transcript


def test_the_imports_named_as_left_are_the_ones_that_commit(setup: Setup) -> None:
    """#149: sync --watch and acquire --watch only see an import that was committed."""
    script = Script(_recommended(setup))

    assert setup.run(script) == EXIT_OK

    assert f"'{init_cli.IMPORT_FROM_YOUTUBE}'" in script.transcript
    assert f"'{init_cli.IMPORT_FROM_CSV}'" in script.transcript
    assert all(
        line.endswith("--commit")
        for line in (init_cli.IMPORT_FROM_YOUTUBE, init_cli.IMPORT_FROM_CSV)
    )
    assert "mirrors the playlists" not in script.transcript


def test_what_is_left_names_resolve_right_after_the_import(setup: Setup) -> None:
    """#158: resolve commits what it fills in, so init names it again (#155's veto)."""
    script = Script(_recommended(setup))

    assert setup.run(script) == EXIT_OK

    assert any(line.startswith("  1. Import a playlist") for line in script.said)
    assert f"  2. {init_cli.RESOLVE}" in script.said


def test_a_missing_export_is_named_and_asked_again(setup: Setup, tmp_path: Path) -> None:
    missing = tmp_path / "export.zip"
    archive = _zip_export(setup, "Road Trip")
    script = Script(_with_spotify(setup, "y", str(missing), str(setup.exports), archive.name))

    assert setup.run(script) == EXIT_OK

    assert script.transcript.count(f"No file at {missing}.") == 1
    assert script.transcript.count(f"No file at {setup.exports}.") == 1
    assert setup.imported == [archive.resolve()]


def test_a_failed_import_fails_init_but_doctor_still_runs(setup: Setup) -> None:
    archive = _zip_export(setup, "Road Trip")
    setup.import_code = EXIT_FAILURE
    script = Script(_with_spotify(setup, "", archive.name))

    assert setup.run(script) == EXIT_FAILURE

    assert "The import did not finish" in script.transcript
    assert setup.doctor_runs == 1


def test_no_spotify_points_at_a_youtube_import_and_leaves_the_api_off(setup: Setup) -> None:
    script = Script(_recommended(setup))

    assert setup.run(script) == EXIT_OK

    assert "deadwax snapshot --from-youtube <playlist url> --commit" in script.transcript
    assert "Tempus" not in script.transcript
    assert setup.imported == []
    assert not features.load(setup.root / features.CONFIG).enabled("spotify-api")


def test_the_spotify_web_api_is_the_advanced_choice_and_turns_it_on(setup: Setup) -> None:
    # Spotify: yes, then 'api'; the API's client id and secret come after the phone's.
    script = Script([*_with_spotify(setup, "", "api"), "client-id", "client-secret"])

    assert setup.run(script) == EXIT_OK

    assert features.load(setup.root / features.CONFIG).enabled("spotify-api")
    values = home.read_env_file(setup.env_file)
    assert values["SPOTIFY_CLIENT_ID"] == "client-id"
    assert values["SPOTIFY_CLIENT_SECRET"] == "client-secret"
    assert setup.imported == []


ANSWERS = f"""\
features = ["phone", "download", "lyrics", "radio"]
spotify = false
DEADWAX_LIBRARY_ROOT = "{{library}}"
NAVIDROME_URL = "{URL}"
NAVIDROME_USER = "{OWNER}"
NAVIDROME_PASSWORD = "{PASSWORD}"
MUSICBRAINZ_CONTACT = "{CONTACT}"
"""


def _answers(setup: Setup, text: str, *, mode: int = 0o600) -> Answers:
    path = setup.root.parent / "answers.toml"
    path.write_text(text.format(library=setup.library))
    path.chmod(mode)
    return Answers.read(path)


def test_an_answers_file_sets_up_a_home_without_a_question(setup: Setup) -> None:
    script = Script([])

    assert setup.run(script, answers=_answers(setup, ANSWERS)) == EXIT_OK

    assert script.prompts == []
    assert home.read_env_file(setup.env_file) == {
        "DEADWAX_LIBRARY_ROOT": str(setup.library),
        "NAVIDROME_URL": URL,
        "NAVIDROME_USER": OWNER,
        "NAVIDROME_PASSWORD": PASSWORD,
        "MUSICBRAINZ_CONTACT": CONTACT,
        "REQUEST_OWNER_LOGIN": OWNER_LOGIN,
        "REQUEST_TOKEN": TOKEN,
    }
    assert setup.library.is_dir()
    assert features.load(setup.root / features.CONFIG).off == RECOMMENDED_OFF
    assert setup.doctor_runs == 1
    assert "Warning" not in script.transcript


def test_an_answers_file_imports_the_export_it_names(setup: Setup) -> None:
    archive = _zip_export(setup, "Road Trip", "Late Night")
    text = ANSWERS.replace("spotify = false", f'spotify = "{archive.name}"')
    script = Script([])

    assert setup.run(script, answers=_answers(setup, text)) == EXIT_OK

    assert setup.imported == [archive.resolve()]
    assert script.said.index(FORECAST) < script.said.index("\ndeadwax doctor:")


def test_an_answers_file_missing_the_password_names_it_and_writes_nothing(setup: Setup) -> None:
    text = "\n".join(
        line for line in ANSWERS.splitlines() if not line.startswith("NAVIDROME_PASSWORD")
    )
    script = Script([])

    assert setup.run(script, answers=_answers(setup, text)) == EXIT_FAILURE

    assert "  missing: NAVIDROME_PASSWORD (Navidrome password)" in script.said
    assert "Nothing was written." in script.said
    assert list(setup.root.iterdir()) == []
    assert setup.doctor_runs == 0
    assert not setup.library.exists()


def test_an_answers_file_names_every_missing_and_wrong_answer_at_once(setup: Setup) -> None:
    text = 'features = ["phone", "jukebox"]\nNAVIDROME_URL = "' + URL + '"\nSPOTIFY = false\n'
    script = Script([])

    assert setup.run(script, answers=_answers(setup, text)) == EXIT_FAILURE

    said = "\n".join(script.said)
    for expected in (
        "features: Not a feature: jukebox",
        "missing: DEADWAX_LIBRARY_ROOT",
        "missing: NAVIDROME_USER",
        "missing: MUSICBRAINZ_CONTACT",
        "missing: spotify",
        "not a question init asks: SPOTIFY",
    ):
        assert expected in said
    assert list(setup.root.iterdir()) == []


def test_an_answers_file_whose_login_navidrome_refuses_writes_nothing(setup: Setup) -> None:
    text = ANSWERS.replace(f'"{PASSWORD}"', f'"{WRONG}"')
    script = Script([])

    assert setup.run(script, answers=_answers(setup, text)) == EXIT_FAILURE

    assert any(
        "NAVIDROME_URL/NAVIDROME_USER/NAVIDROME_PASSWORD: Navidrome did not log in" in line
        for line in script.said
    )
    assert list(setup.root.iterdir()) == []


def test_an_answers_file_others_can_read_is_warned_about(setup: Setup) -> None:
    script = Script([])

    assert setup.run(script, answers=_answers(setup, ANSWERS, mode=0o644)) == EXIT_OK

    assert "can be read by other users" in script.transcript
    assert "chmod 600" in script.transcript


CAPABILITY = "example.com/cap/deadwax-request"
#: A tagged phone: no login, and the tailnet capability its grant names (#287).
TAGGED = ANSWERS + f'REQUEST_OWNER_LOGIN = ""\nREQUEST_OWNER_CAPABILITY = "{CAPABILITY}"\n'


def _phone_variables(script: Script) -> str:
    return next(line for line in script.transcript.splitlines() if "phone       variables" in line)


def test_an_answers_file_sets_up_a_tagged_phone(setup: Setup) -> None:
    script = Script([])

    assert setup.run(script, answers=_answers(setup, TAGGED)) == EXIT_OK

    values = home.read_env_file(setup.env_file)
    assert values[CAPABILITY_VARIABLE] == CAPABILITY
    assert OWNER_VARIABLE not in values
    assert values[TOKEN_VARIABLE] == TOKEN
    assert _phone_variables(script).startswith("ok ")
    assert "REQUEST_OWNER_CAPABILITY set" in _phone_variables(script)
    # What request --serve reads at its start: a capability it accepts, and no login.
    served = home.settings(setup.env_file, {})
    assert served.get(OWNER_VARIABLE, "") == ""
    assert CAPABILITY_PATTERN.fullmatch(served[CAPABILITY_VARIABLE])


def _phone(setup: Setup, login: str, *capability: str) -> list[str]:
    """The recommended answers, with the phone's login and capability answers given."""
    return [*_recommended(setup)[:-3], login, *capability, ""]


@pytest.mark.parametrize("suggested", [OWNER_LOGIN, None])
def test_interactive_init_sets_up_a_tagged_phone(setup: Setup, suggested: str | None) -> None:
    script = Script(_phone(setup, "", CAPABILITY))

    # Enter at the login, then the capability: even a suggested login is not kept.
    assert setup.run(script, owner=suggested, in_container=True) == EXIT_OK

    assert script.answers == []
    values = home.read_env_file(setup.env_file)
    assert values[CAPABILITY_VARIABLE] == CAPABILITY
    assert OWNER_VARIABLE not in values
    assert "leave this empty and give its capability next" in script.transcript
    assert "AcceptAppCaps" not in script.transcript
    assert _phone_variables(script).startswith("ok ")
    # What request --serve reads at its start: a capability it accepts, and no login.
    served = home.settings(setup.env_file, {})
    assert served.get(OWNER_VARIABLE, "") == ""
    assert CAPABILITY_PATTERN.fullmatch(served[CAPABILITY_VARIABLE])


def test_the_login_is_asked_before_the_capability(setup: Setup) -> None:
    script = Script(_recommended(setup))

    setup.run(script)

    login = next(i for i, p in enumerate(script.prompts) if p.startswith("Owner's Tailscale"))
    capability = next(i for i, p in enumerate(script.prompts) if "capability" in p)
    assert login < capability


def test_a_typed_login_and_a_capability_are_both_kept(setup: Setup) -> None:
    script = Script(_phone(setup, OWNER_LOGIN, CAPABILITY))

    assert setup.run(script) == EXIT_OK

    values = home.read_env_file(setup.env_file)
    assert values[OWNER_VARIABLE] == OWNER_LOGIN
    assert values[CAPABILITY_VARIABLE] == CAPABILITY


@pytest.mark.parametrize("then", [CAPABILITY, ""])
def test_a_malformed_capability_is_refused_and_asked_again(setup: Setup, then: str) -> None:
    written: list[bool] = []
    script = Script(_phone(setup, "", "deadwax-request", then))
    read = script.read

    def watching(prompt: str) -> str:
        written.append(setup.env_file.exists())
        return read(prompt)

    script.read = watching

    assert setup.run(script) == EXIT_OK

    assert script.answers == []
    assert script.transcript.count("not a capability Tailscale would grant") == 1
    assert sum("capability [" in prompt for prompt in script.prompts) == 2
    assert not any(written)
    values = home.read_env_file(setup.env_file)
    assert values.get(CAPABILITY_VARIABLE) == (then or None)


def test_quitting_at_the_capability_keeps_the_login_given(setup: Setup) -> None:
    # The script ends after the login: Ctrl-D at the capability question.
    script = Script(_phone(setup, OWNER_LOGIN)[:-1])

    setup.run(script)

    values = home.read_env_file(setup.env_file)
    assert values[OWNER_VARIABLE] == OWNER_LOGIN
    assert CAPABILITY_VARIABLE not in values


def test_a_capability_of_another_name_must_be_named_in_serve_json(setup: Setup) -> None:
    other = "example.org/cap/songs"
    script = Script(_phone(setup, "", other))

    assert setup.run(script) == EXIT_OK

    assert home.read_env_file(setup.env_file)[CAPABILITY_VARIABLE] == other
    assert f"docker/serve.json's AcceptAppCaps must name {other} too" in script.transcript


PAIR_IN_THE_STACK = "docker compose exec request deadwax request --pair"


@pytest.mark.parametrize("in_container", [False, True])
def test_the_phone_step_matches_where_deadwax_runs(setup: Setup, in_container: bool) -> None:
    script = Script([])

    assert setup.run(script, answers=_answers(setup, ANSWERS), in_container=in_container) == EXIT_OK

    left = "\n".join(script.said[script.said.index("\nWhat is left:") :])
    phone = next(line for line in left.splitlines() if "request --serve" in line)
    # In the compose stack the phone profile's sidecar serves request (#288).
    assert (PAIR_IN_THE_STACK in phone) is in_container
    assert ("tailscale serve" in phone) is not in_container
    assert "deadwax request --pair" in phone


def test_an_empty_login_answer_takes_no_suggestion(setup: Setup) -> None:
    script = Script([])
    text = ANSWERS + 'REQUEST_OWNER_LOGIN = ""\n'

    # The tailnet suggests the owner's login; the empty answer declines it.
    assert setup.run(script, owner=OWNER_LOGIN, answers=_answers(setup, text)) == EXIT_OK

    values = home.read_env_file(setup.env_file)
    assert OWNER_VARIABLE not in values
    assert CAPABILITY_VARIABLE not in values
    # Written as interactive init would; doctor names the phone's missing identity.
    assert _phone_variables(script).startswith("fail ")
    assert "REQUEST_OWNER_LOGIN missing" in _phone_variables(script)


def test_an_empty_login_answer_keeps_the_login_already_set(setup: Setup) -> None:
    setup.env_file.parent.mkdir()
    setup.env_file.write_text("REQUEST_OWNER_LOGIN=kept@example.org\n")
    setup.env_file.chmod(0o600)
    script = Script([])

    assert setup.run(script, answers=_answers(setup, TAGGED)) == EXIT_OK

    values = home.read_env_file(setup.env_file)
    assert values[OWNER_VARIABLE] == "kept@example.org"
    assert values[CAPABILITY_VARIABLE] == CAPABILITY


def test_an_answers_file_whose_capability_tailscale_would_not_grant_writes_nothing(
    setup: Setup,
) -> None:
    script = Script([])
    text = TAGGED.replace(CAPABILITY, "deadwax-request")

    assert setup.run(script, answers=_answers(setup, text)) == EXIT_FAILURE

    assert any(
        line.startswith("  REQUEST_OWNER_CAPABILITY: not a capability Tailscale would grant")
        for line in script.said
    )
    assert "Nothing was written." in script.said
    assert list(setup.root.iterdir()) == []


@pytest.mark.parametrize(
    ("line", "refusal"),
    [
        ('NAVIDROME_URL = ""', "NAVIDROME_URL: give it as a non-empty string"),
        ("REQUEST_OWNER_LOGIN = 3", "REQUEST_OWNER_LOGIN: give it as a non-empty string"),
        (
            'REQUEST_OWNER_CAPABILITY = ""',
            "REQUEST_OWNER_CAPABILITY: give it as a non-empty string",
        ),
    ],
)
def test_an_empty_answer_is_still_refused_for_every_other_key(
    setup: Setup, line: str, refusal: str
) -> None:
    key = line.split()[0]
    kept = [entry for entry in ANSWERS.splitlines() if not entry.startswith(key)]
    script = Script([])

    assert setup.run(script, answers=_answers(setup, "\n".join([*kept, line]))) == EXIT_FAILURE

    assert f"  {refusal}" in script.said
    assert list(setup.root.iterdir()) == []


AUDIOBOOK_FOLDERS = ("DEADWAX_AUDIOBOOK_ROOT", "DEADWAX_AUDIOBOOK_INBOX")
#: Books on, its two folders left to the compose stack's books service (#293).
BOOKS = (
    ANSWERS.replace('"radio"]', '"radio", "books"]')
    + 'DEADWAX_AUDIOBOOK_ROOT = ""\nDEADWAX_AUDIOBOOK_INBOX = ""\n'
)
UNHELD_BOOKS = "/data/books is not mounted in this container: the books service sets"


def _books_variables(script: Script) -> str:
    return next(line for line in script.transcript.splitlines() if "books       variables" in line)


@pytest.mark.parametrize("in_container", [False, True])
def test_an_answers_file_turns_books_on_and_leaves_its_folders_unset(
    setup: Setup, in_container: bool
) -> None:
    script = Script([])

    assert setup.run(script, answers=_answers(setup, BOOKS), in_container=in_container) == EXIT_OK

    assert features.load(setup.root / features.CONFIG).enabled("books")
    values = home.read_env_file(setup.env_file)
    assert not set(AUDIOBOOK_FOLDERS) & set(values)
    assert not any(UNHELD_BOOKS in line for line in script.said)


def test_books_on_a_host_with_its_folders_unset_is_named_by_doctor(setup: Setup) -> None:
    # Outside the stack no books service sets them, so doctor's report says they are unset.
    script = Script([])

    assert setup.run(script, answers=_answers(setup, BOOKS)) == EXIT_OK

    line = _books_variables(script)
    assert line.startswith("fail ")
    assert "DEADWAX_AUDIOBOOK_ROOT missing" in line
    assert "DEADWAX_AUDIOBOOK_INBOX missing" in line


def test_an_empty_book_folder_answer_keeps_the_folder_already_set(setup: Setup) -> None:
    kept = setup.root.parent / "audiobooks"
    setup.env_file.parent.mkdir()
    setup.env_file.write_text(f"DEADWAX_AUDIOBOOK_ROOT={kept}\n")
    setup.env_file.chmod(0o600)
    script = Script([])

    assert setup.run(script, answers=_answers(setup, BOOKS)) == EXIT_OK

    values = home.read_env_file(setup.env_file)
    assert values["DEADWAX_AUDIOBOOK_ROOT"] == str(kept)
    assert "DEADWAX_AUDIOBOOK_INBOX" not in values


def test_a_book_folder_the_container_cannot_hold_is_refused_before_anything_is_written(
    setup: Setup,
) -> None:
    text = BOOKS.replace(
        'DEADWAX_AUDIOBOOK_ROOT = ""', 'DEADWAX_AUDIOBOOK_ROOT = "/data/books/audiobooks"'
    )
    script = Script([])

    assert setup.run(script, answers=_answers(setup, text), in_container=True) == EXIT_FAILURE

    refusal = next(line for line in script.said if UNHELD_BOOKS in line)
    assert refusal.startswith("  DEADWAX_AUDIOBOOK_ROOT: ")
    assert 'leave it unset ("" in an answers file' in refusal
    assert "Nothing was written." in script.said
    # Refused before Repository.for_home: the home is not even a repo.
    assert list(setup.root.iterdir()) == []


def test_a_relative_book_folder_under_the_unmounted_books_folder_is_refused(
    setup: Setup,
) -> None:
    # Climbing past the filesystem's root stops at it, wherever the test's home is.
    climb = "../" * len(setup.root.parts) + "data/books/audiobooks"
    text = BOOKS.replace('DEADWAX_AUDIOBOOK_ROOT = ""', f'DEADWAX_AUDIOBOOK_ROOT = "{climb}"')
    script = Script([])

    assert setup.run(script, answers=_answers(setup, text), in_container=True) == EXIT_FAILURE

    assert any(line.startswith("  DEADWAX_AUDIOBOOK_ROOT: ") for line in script.said)
    assert list(setup.root.iterdir()) == []


def test_a_kept_book_folder_the_container_cannot_hold_is_not_made(setup: Setup) -> None:
    setup.env_file.parent.mkdir()
    setup.env_file.write_text("DEADWAX_AUDIOBOOK_ROOT=/data/books/audiobooks\n")
    setup.env_file.chmod(0o600)
    script = Script([])

    # Made, it would fail on the container's read-only root after the home became a repo.
    assert setup.run(script, answers=_answers(setup, BOOKS), in_container=True) == EXIT_OK

    assert any(line.startswith("Not making /data/books/audiobooks") for line in script.said)
    values = home.read_env_file(setup.env_file)
    assert values["DEADWAX_AUDIOBOOK_ROOT"] == "/data/books/audiobooks"


@pytest.mark.parametrize(
    ("in_container", "mounts", "folder", "refused"),
    [
        (True, frozenset[Path](), "/data/books/audiobooks", True),
        (True, frozenset[Path](), "/data/books", True),
        (False, frozenset[Path](), "/data/books/audiobooks", False),
        (True, frozenset({container.BOOKS_MOUNT}), "/data/books/audiobooks", False),
        (True, frozenset[Path](), "/data/booksX/audiobooks", False),
    ],
)
def test_only_a_container_without_the_books_mount_refuses_a_folder_under_it(
    tmp_path: Path, in_container: bool, mounts: frozenset[Path], folder: str, refused: bool
) -> None:
    wizard = Wizard(
        Script([]).console,
        EnvFile.read(tmp_path / home.ENV_FILE),
        tmp_path,
        FakeNavidrome(),
        lambda: None,
        lambda: TOKEN,
        in_container=in_container,
        mounted=lambda path: path in mounts,
    )

    problem = wizard._unheld_book_folder("DEADWAX_AUDIOBOOK_ROOT", folder)  # pyright: ignore[reportPrivateUsage]

    assert (problem is not None) is refused


def test_a_typed_book_folder_the_container_cannot_hold_is_asked_again(setup: Setup) -> None:
    answers = [
        "phone,download,lyrics,radio,books",
        str(setup.library),
        "",
        URL,
        OWNER,
        PASSWORD,
        CONTACT,
        NO_SPOTIFY,
        "",
        "",
        "",
        "/data/books/audiobooks",
        "",
        "",
    ]
    script = Script(answers)

    assert setup.run(script, in_container=True) == EXIT_OK

    assert script.answers == []
    assert script.transcript.count(UNHELD_BOOKS) == 1
    assert sum(p.startswith("Audiobook library folder") for p in script.prompts) == 2
    assert not set(AUDIOBOOK_FOLDERS) & set(home.read_env_file(setup.env_file))


def test_an_answers_file_lacking_the_book_folders_says_what_to_write(setup: Setup) -> None:
    text = "\n".join(line for line in BOOKS.splitlines() if not line.startswith("DEADWAX_AUDIO"))
    script = Script([])

    assert setup.run(script, answers=_answers(setup, text), in_container=True) == EXIT_FAILURE

    for variable in AUDIOBOOK_FOLDERS:
        line = next(line for line in script.said if line.startswith(f"  missing: {variable}"))
        assert '"" where the compose stack\'s books service sets it' in line
    assert "Nothing was written." in script.said
    assert list(setup.root.iterdir()) == []


def test_init_hands_the_export_to_snapshots_committing_import(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    argv: list[Sequence[str]] = []

    def main(arguments: Sequence[str]) -> int:
        argv.append(arguments)
        return EXIT_OK

    monkeypatch.setattr("deadwax.cli.main", main)
    archive = tmp_path / "export.zip"

    assert init_cli._import_export(archive) == EXIT_OK  # pyright: ignore[reportPrivateUsage]

    assert argv == [["snapshot", "--from-csv", str(archive), "--commit"]]


def test_without_a_terminal_init_asks_for_an_answers_file(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    import argparse
    import io

    monkeypatch.setattr("sys.stdin", io.StringIO(""))

    assert init_cli.run(argparse.Namespace(answers=None)) == EXIT_FAILURE

    assert "--answers FILE" in caplog.text


def _quickstart() -> str:
    from pathlib import Path

    readme = (Path(__file__).resolve().parent.parent / "README.md").read_text()
    start = readme.index("## Quickstart")
    end = readme.index("\n## ", start + 1)
    return readme[start:end]


def _commands(text: str) -> set[str]:
    """Each ``deadwax <subcommand> [--flag]`` the text names, without its arguments."""
    import re

    return set(re.findall(r"deadwax [a-z]+(?: --[a-z-]+)?", text))


def test_the_readme_quickstart_names_what_init_leaves() -> None:
    """The README's quickstart and init's "What is left" name the same steps."""
    steps = [step for _, step in init_cli.NEXT_STEPS] + [init_cli.CONTAINER_PHONE_STEP]
    left = _commands(" ".join(steps))
    assert left
    assert left <= _commands(_quickstart())
    assert ("resolve" in " ".join(left)) == ("deadwax resolve" in _quickstart())


def test_what_is_left_names_the_radio_watch_only_with_radio_on() -> None:
    named = [
        feature
        for feature, step in init_cli.NEXT_STEPS
        if step.startswith("Keep 'deadwax radio --watch' running")
    ]
    assert named == ["radio"]


def test_what_is_left_offers_the_two_imports_and_no_empty_playlist() -> None:
    """A playlist made in the player starts empty, so a first install is not sent there."""
    first = init_cli.NEXT_STEPS[0][1]
    assert init_cli.IMPORT_FROM_YOUTUBE in first
    assert init_cli.IMPORT_FROM_CSV in first
    assert "your player" not in first
