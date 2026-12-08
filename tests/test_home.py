"""One home for every data path, and no library default built into the code (#124)."""

from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path

import pytest

from deadwax import home
from deadwax.acquire import cli as acquire_cli
from deadwax.cli import COMMANDS, build_parser, main
from deadwax.sync import cli as sync_cli

#: What each subcommand cannot parse without, as tests/test_cli.py has it.
REQUIRED = {"sync": ("--once", "chill"), "request": ("--serve",)}

EXAMPLE = Path(__file__).parent.parent / "secrets" / ".env.example"


@pytest.fixture
def dw(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A home that is not the working directory, with an empty env file."""
    root = tmp_path / "home"
    (root / "secrets").mkdir(parents=True)
    (root / "secrets" / ".env").write_text("")
    (root / "secrets" / ".env").chmod(0o600)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    monkeypatch.setenv(home.HOME_VARIABLE, str(root))
    for variable in (home.LIBRARY_ROOT_VARIABLE, acquire_cli.COOKIES_VARIABLE):
        monkeypatch.delenv(variable, raising=False)
    return root


def write_env(root: Path, text: str) -> Path:
    env_file = root / "secrets" / ".env"
    env_file.write_text(text)
    return env_file


# --- the home ------------------------------------------------------------------


def test_an_unset_home_is_the_working_directory_as_it_always_was() -> None:
    assert home.home({}) == Path()
    assert home.path(home.MANIFESTS, {}) == Path("manifests")
    assert home.env_file({home.HOME_VARIABLE: ""}) == Path("secrets/.env")


def test_every_default_path_follows_the_home(dw: Path) -> None:
    """No parser keeps a path relative to wherever the command happens to run."""
    for command in COMMANDS:
        args = build_parser().parse_args([command.name, *REQUIRED.get(command.name, ())])
        for name, value in vars(args).items():
            if isinstance(value, Path):
                assert value.is_relative_to(dw), f"{command.name} --{name} defaults to {value}"


def test_help_shows_the_home_and_no_mount_point() -> None:
    result = subprocess.run(
        [sys.executable, "-m", "deadwax", "render", "--help"],
        env={"DEADWAX_HOME": "/srv/dw", "PATH": "/usr/bin:/bin"},
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )

    assert "/srv/dw/manifests" in result.stdout
    assert "/mnt/" not in result.stdout


def test_the_home_is_never_read_from_the_env_file_it_locates(dw: Path, tmp_path: Path) -> None:
    env_file = write_env(dw, f"DEADWAX_HOME={tmp_path / 'moved'}\nDEADWAX_LIBRARY_ROOT=music\n")

    assert home.library_root(None, env_file) == dw / "music"


# --- precedence: flag, then secrets/.env, then the environment, then the default ----


def test_the_flag_wins(dw: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env_file = write_env(dw, "DEADWAX_LIBRARY_ROOT=/from/file\n")
    monkeypatch.setenv(home.LIBRARY_ROOT_VARIABLE, "/from/environment")

    assert home.library_root(Path("/from/flag"), env_file) == Path("/from/flag")


def test_the_env_file_wins_over_the_environment(dw: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env_file = write_env(dw, "DEADWAX_LIBRARY_ROOT=/from/file\n")
    monkeypatch.setenv(home.LIBRARY_ROOT_VARIABLE, "/from/environment")

    assert home.library_root(None, env_file) == Path("/from/file")


def test_the_environment_is_read_when_the_file_is_silent(
    dw: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(home.LIBRARY_ROOT_VARIABLE, "/from/environment")

    assert home.library_root(None, home.env_file()) == Path("/from/environment")


def test_the_default_is_used_when_nothing_is_set(dw: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The archive's derived default, ``<library>-archive``, is unchanged."""
    monkeypatch.delenv("DEADWAX_ARCHIVE_ROOT", raising=False)
    args = argparse.Namespace(env_file=home.env_file(), library=Path("/srv/music"))

    queue = sync_cli.delete_queue(args)

    assert queue is not None
    assert queue.archive_root == Path("/srv/music-archive")


# --- the library has no default ----------------------------------------------------


@pytest.mark.parametrize(
    "command",
    [["render"], ["library"], ["acquire"], ["sync", "--once", "chill"]],
    ids=lambda command: command[0],
)
def test_a_command_needing_the_library_refuses_without_one(
    dw: Path, command: list[str], caplog: pytest.LogCaptureFixture
) -> None:
    assert main(command) == 1

    message = caplog.text
    assert "DEADWAX_LIBRARY_ROOT" in message
    assert str(dw / "secrets" / ".env") in message
    assert "deadwax init" in message
    assert "/mnt" not in message


def test_a_library_from_the_env_file_is_used(dw: Path, caplog: pytest.LogCaptureFixture) -> None:
    write_env(dw, "DEADWAX_LIBRARY_ROOT=music\n")

    assert main(["render"]) == 1

    assert "DEADWAX_LIBRARY_ROOT" not in caplog.text
    assert f"no manifests in {dw / 'manifests'}" in caplog.text


# --- the audiobook roots have no default -------------------------------------------


def test_narrate_refuses_to_start_without_its_roots(
    dw: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.delenv("DEADWAX_AUDIOBOOK_ROOT", raising=False)
    monkeypatch.delenv("DEADWAX_AUDIOBOOK_INBOX", raising=False)

    assert main(["narrate", "--list"]) == 1

    assert "DEADWAX_AUDIOBOOK_ROOT and DEADWAX_AUDIOBOOK_INBOX are not set" in caplog.text
    assert str(dw / "secrets" / ".env") in caplog.text
    assert "deadwax init" in caplog.text


# --- a relative path in secrets/.env is under the home -----------------------------


def test_a_relative_cookie_jar_is_found_under_the_home(dw: Path) -> None:
    """``YOUTUBE_COOKIES_FILE=cookies/youtube.txt``, secrets/.env.example's line uncommented."""
    env_file = write_env(dw, "YOUTUBE_COOKIES_FILE=cookies/youtube.txt\n")
    (dw / "cookies").mkdir()
    (dw / "cookies" / "youtube.txt").write_text("# Netscape HTTP Cookie File\n")
    args = argparse.Namespace(cookie_file=None, env_file=env_file)

    assert acquire_cli.cookie_file(args) == str(dw / "cookies" / "youtube.txt")


def test_a_relative_archive_root_is_under_the_home(dw: Path) -> None:
    env_file = write_env(dw, "DEADWAX_ARCHIVE_ROOT=archive\n")
    args = argparse.Namespace(env_file=env_file, library=Path("/srv/music"))

    queue = sync_cli.delete_queue(args)

    assert queue is not None
    assert queue.archive_root == dw / "archive"


def test_a_run_with_no_cookie_jar_goes_on_anonymously(
    dw: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Rule 16: a jar is optional and the user's own choice, never account advice."""
    args = argparse.Namespace(cookie_file=None, env_file=write_env(dw, ""))

    assert acquire_cli.cookie_file(args) is None

    warning = caplog.text.lower()
    assert "anonymously" in warning
    assert "optional" in warning
    assert "your own choice" in warning
    assert "account" not in warning
    assert "bot challenge" not in warning


# --- the example env file ----------------------------------------------------------


def test_the_example_lists_the_library_and_leaves_the_home_to_the_environment() -> None:
    example = EXAMPLE.read_text()

    assert f"\n{home.LIBRARY_ROOT_VARIABLE}=" in example
    assert f"\n{home.HOME_VARIABLE}=" not in example
    assert home.HOME_VARIABLE in example


def test_the_example_ships_the_cookie_jar_commented_out() -> None:
    """Without a jar a hand run is anonymous, which is the default (rule 16)."""
    lines = EXAMPLE.read_text().splitlines()

    assert "# YOUTUBE_COOKIES_FILE=cookies/youtube.txt" in lines
    assert not any(line.startswith("YOUTUBE_COOKIES_FILE=") for line in lines)


def test_the_cookie_file_help_names_the_jar_optional_with_no_account_advice(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit):
        build_parser().parse_args(["acquire", "--help"])

    help_text = " ".join(capsys.readouterr().out.split()).lower()
    assert "optional" in help_text
    assert "account" not in help_text
