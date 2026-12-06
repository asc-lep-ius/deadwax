"""deadwax.toml's switches: one parser, one table, and the shell's gate before run()."""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import pytest

from deadwax import cli as cli_module
from deadwax import features
from deadwax.cli import COMMANDS, main
from deadwax.command import EXIT_FAILURE, EXIT_OK, Command

FIXTURES = Path(__file__).parent / "fixtures" / "config"

#: Each feature that switches a whole command off, and an invocation of it
#: that parses without touching anything.
GATED = (
    ("books", ["narrate", "--watch"]),
    ("phone", ["request", "--serve"]),
    ("download", ["acquire", "--watch"]),
    ("lyrics", ["lyrics"]),
    ("radio", ["radio"]),
)


def home_with(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fixture: str | None) -> Path:
    """A DEADWAX_HOME holding ``fixture`` as its deadwax.toml, or none."""
    monkeypatch.setenv("DEADWAX_HOME", str(tmp_path))
    if fixture is not None:
        shutil.copy(FIXTURES / fixture, tmp_path / features.CONFIG)
    return tmp_path / features.CONFIG


class Spy:
    """A command's run() that only records that it was reached."""

    def __init__(self) -> None:
        self.calls = 0

    def __call__(self, args: argparse.Namespace) -> int:
        self.calls += 1
        return EXIT_OK


def spied(monkeypatch: pytest.MonkeyPatch, name: str) -> Spy:
    spy = Spy()
    commands = tuple(
        replace(command, run=spy) if command.name == name else command for command in COMMANDS
    )
    monkeypatch.setattr(cli_module, "COMMANDS", commands)
    return spy


# --- The parser -----------------------------------------------------------------


def test_an_absent_file_switches_every_feature_on_but_deezer(tmp_path: Path) -> None:
    switches = features.load(tmp_path / features.CONFIG)

    on = {feature.name for feature in features.FEATURES if switches.enabled(feature.name)}
    assert on == {"phone", "download", "spotify-api", "books", "versions", "lyrics", "radio"}


def test_an_empty_file_switches_every_feature_on_but_deezer() -> None:
    switches = features.load(FIXTURES / "empty.toml")

    assert switches.off == frozenset()
    assert not switches.enabled("deezer")
    assert switches.enabled("phone")


def test_deezer_is_the_one_switch_off_by_default() -> None:
    assert [f.name for f in features.FEATURES if not f.default] == ["deezer"]
    assert "approved" in features.BY_NAME["deezer"].caution


def test_a_file_leaving_deezer_out_leaves_it_off() -> None:
    switches = features.load(FIXTURES / "deezer-left-out.toml")

    assert not switches.enabled("deezer")
    assert all(switches.enabled(name) for name in ("phone", "download", "books", "versions"))


@pytest.mark.parametrize(("value", "on"), [("true", True), ("false", False)])
def test_deezer_reads_true_and_false(tmp_path: Path, value: str, on: bool) -> None:
    config = tmp_path / features.CONFIG
    config.write_text(f"[features]\ndeezer = {value}\n")

    assert features.load(config).enabled("deezer") is on


def test_a_valid_file_switches_off_exactly_what_it_says() -> None:
    switches = features.load(FIXTURES / "books-off.toml")

    assert switches.off == {"books", "spotify-api", "versions"}


def test_every_switch_can_be_off() -> None:
    switches = features.load(FIXTURES / "all-off.toml")

    assert switches.off == {feature.name for feature in features.FEATURES}


def test_a_core_part_is_refused_as_the_core() -> None:
    with pytest.raises(features.FeatureError, match="sync is part of the core and has no switch"):
        features.load(FIXTURES / "core-key.toml")


def test_an_unknown_switch_is_refused_naming_it_and_the_known_ones() -> None:
    with pytest.raises(features.FeatureError) as caught:
        features.load(FIXTURES / "unknown-key.toml")

    message = str(caught.value)
    assert "'bookz'" in message
    assert "phone, download, spotify-api, books, versions, deezer" in message


@pytest.mark.parametrize(
    ("fixture", "said"),
    [
        ("wrong-type.toml", "'books' must be true or false, not 'no'"),
        ("deezer-yes.toml", "'deezer' must be true or false, not 'yes'"),
        ("unknown-table.toml", "'feature'"),
        ("not-a-table.toml", "must be a table"),
        ("invalid.toml", "is not valid TOML"),
    ],
)
def test_a_file_that_does_not_read_as_switches_is_refused(fixture: str, said: str) -> None:
    with pytest.raises(features.FeatureError, match=said) as caught:
        features.load(FIXTURES / fixture)

    assert str((FIXTURES / fixture).absolute()) in str(caught.value)


def test_every_feature_names_what_it_needs() -> None:
    for feature in features.FEATURES:
        if feature.name == "deezer":
            # Deezer's public search takes no key and runs no tool.
            continue
        assert feature.variables or feature.tools or feature.extras, feature.name
        assert set(feature.one_of) <= set(feature.variables), feature.name
    assert features.BY_NAME["books"].extras == ("narrate",)


def test_the_needs_table_names_what_the_code_reads() -> None:
    """Pinned to the modules' own constants, so the table doctor and init read cannot drift."""
    from deadwax import home
    from deadwax.acquire import spotdl, ytdlp
    from deadwax.library import acoustid
    from deadwax.narrate import paths
    from deadwax.request import cli as request_cli
    from deadwax.sync import subsonic

    navidrome = {subsonic.URL_VARIABLE, subsonic.USER_VARIABLE, subsonic.PASSWORD_VARIABLE}
    needs = {feature.name: feature for feature in features.FEATURES}
    owners = {request_cli.OWNER_VARIABLE, request_cli.CAPABILITY_VARIABLE}
    assert set(needs["phone"].one_of) == owners
    assert {home.LIBRARY_ROOT_VARIABLE, *navidrome} <= set(needs["download"].variables)
    assert {spotdl.EXECUTABLE, ytdlp.EXECUTABLE} <= set(needs["download"].tools)
    assert {paths.ROOT_VARIABLE, paths.INBOX_VARIABLE, *navidrome} <= set(needs["books"].variables)
    assert acoustid.KEY_VARIABLE in needs["versions"].variables


def test_the_core_and_the_switches_never_share_a_name() -> None:
    assert not set(features.CORE) & set(features.BY_NAME)


# --- The shell's gate -------------------------------------------------------------


def test_no_configuration_file_keeps_todays_behaviour(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home_with(tmp_path, monkeypatch, None)
    spy = spied(monkeypatch, "narrate")

    assert main(["narrate", "--watch"]) == EXIT_OK
    assert spy.calls == 1


@pytest.mark.parametrize(("feature", "argv"), GATED)
def test_a_switched_off_feature_refuses_before_doing_anything(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    feature: str,
    argv: list[str],
) -> None:
    config = home_with(tmp_path, monkeypatch, "all-off.toml")
    spy = spied(monkeypatch, argv[0])

    assert main(argv) == EXIT_FAILURE

    assert spy.calls == 0
    assert f"{feature} = false in {config.absolute()}" in caplog.text
    assert f"'{feature} = true'" in caplog.text


@pytest.mark.parametrize(("feature", "argv"), GATED)
def test_a_switched_on_feature_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, feature: str, argv: list[str]
) -> None:
    (tmp_path / features.CONFIG).write_text(f"[features]\n{feature} = true\n")
    monkeypatch.setenv("DEADWAX_HOME", str(tmp_path))
    spy = spied(monkeypatch, argv[0])

    assert main(argv) == EXIT_OK
    assert spy.calls == 1


@pytest.mark.parametrize("name", ["snapshot", "resolve", "render", "library", "sync"])
def test_the_core_needs_no_switch(name: str) -> None:
    command: Command = next(command for command in COMMANDS if command.name == name)

    assert command.features(argparse.Namespace()) == frozenset()


@pytest.mark.parametrize(
    ("fixture", "said"),
    [
        ("core-key.toml", "sync is part of the core and has no switch"),
        ("unknown-key.toml", "sets 'bookz', which is not a switch"),
        ("deezer-yes.toml", "'deezer' must be true or false, not 'yes'"),
    ],
)
def test_a_bad_file_stops_every_command(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    fixture: str,
    said: str,
) -> None:
    home_with(tmp_path, monkeypatch, fixture)
    spy = spied(monkeypatch, "render")

    assert main(["render"]) == EXIT_FAILURE
    assert spy.calls == 0
    assert said in caplog.text


def test_help_marks_a_command_whose_switches_read_its_flags(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A switch needed only by a flag (#142) is not the command's; --help still answers."""
    home_with(tmp_path, monkeypatch, "all-off.toml")

    def by_flag(args: argparse.Namespace) -> frozenset[str]:
        return frozenset({"download", "versions"} if args.check_versions else {"download"})

    commands = tuple(
        replace(command, features=by_flag) if command.name == "acquire" else command
        for command in COMMANDS
    )
    monkeypatch.setattr(cli_module, "COMMANDS", commands)
    monkeypatch.setenv("COLUMNS", "400")

    with pytest.raises(SystemExit) as exited:
        main(["--help"])

    assert exited.value.code == 0
    acquire_line = next(line for line in capsys.readouterr().out.splitlines() if "acquire" in line)
    assert "(off: download = false in deadwax.toml)" in acquire_line


def run_deadwax(home: Path, *argv: str) -> subprocess.CompletedProcess[str]:
    # Wide enough that argparse never wraps a command's help onto a second line.
    environment = {**os.environ, "DEADWAX_HOME": str(home), "COLUMNS": "400"}
    return subprocess.run(
        [sys.executable, "-m", "deadwax", *argv],
        capture_output=True,
        text=True,
        env=environment,
        cwd=home,
        check=False,
    )


def test_help_lists_every_command_and_marks_the_ones_off(tmp_path: Path) -> None:
    shutil.copy(FIXTURES / "books-off.toml", tmp_path / features.CONFIG)

    result = run_deadwax(tmp_path, "--help")

    assert result.returncode == 0
    for command in COMMANDS:
        assert command.name in result.stdout
    narrate_line = next(line for line in result.stdout.splitlines() if "narrate" in line)
    assert "off: books = false" in narrate_line
    request_line = next(line for line in result.stdout.splitlines() if "request" in line)
    assert "off:" not in request_line


def test_narrate_watch_refuses_end_to_end_without_reading_the_inbox(tmp_path: Path) -> None:
    shutil.copy(FIXTURES / "books-off.toml", tmp_path / features.CONFIG)

    result = run_deadwax(tmp_path, "narrate", "--watch")

    assert result.returncode == EXIT_FAILURE
    assert "books = false" in result.stderr
    assert str((tmp_path / features.CONFIG).absolute()) in result.stderr
    # Not the missing DEADWAX_AUDIOBOOK_INBOX: narrate never got as far as asking.
    assert "DEADWAX_AUDIOBOOK" not in result.stderr


# --- Switches that cover part of a command (#142) ---------------------------------


NONE: set[str] = set()


def parsed(*argv: str) -> argparse.Namespace:
    return cli_module.build_parser().parse_args(list(argv))


def reached(*argv: str) -> set[str]:
    args = parsed(*argv)
    return {feature.name for feature in features.gated(args.command.name, args)}


@pytest.mark.parametrize(
    ("argv", "needs"),
    [
        (["snapshot"], {"spotify-api"}),
        (["snapshot", "37i9dQZF1DXcBWIGoYBM5M"], {"spotify-api"}),
        (["snapshot", "--authorize"], {"spotify-api"}),
        (["snapshot", "--auth"], {"spotify-api"}),
        (["snapshot", "--from-csv", "export.zip"], NONE),
        (["snapshot", "--from-csv=export.zip"], NONE),
        (["snapshot", "--from-c", "export.zip"], NONE),
        (["snapshot", "--from-youtube", "PLx"], NONE),
        (["snapshot", "--from-y=PLx"], NONE),
        # The CSV path refuses --authorize itself; the switch refuses it first.
        (["snapshot", "--from-csv", "export.zip", "--authorize"], {"spotify-api"}),
        (["acquire"], NONE),
        (["acquire", "--download"], NONE),
        (["acquire", "--watch"], NONE),
        (["acquire", "--versions", "v.csv", "--versions-cache", "v.sqlite"], NONE),
        (["acquire", "--check-versions"], {"versions"}),
        (["acquire", "--check"], {"versions"}),
        (["acquire", "--ch"], {"versions"}),
        (["acquire", "--replace-versions"], {"versions"}),
        (["acquire", "--repl"], {"versions"}),
        (["acquire", "--rep", "--download"], {"versions"}),
        (["acquire", "--check-versions", "--download", "--all"], {"versions"}),
        (["render"], NONE),
        (["sync", "--once"], NONE),
    ],
)
def test_each_gate_reads_the_parsed_flags(argv: list[str], needs: set[str]) -> None:
    assert reached(*argv) == needs


@pytest.mark.parametrize("flag", ["--check-versions=1", "--replace-versions=yes", "--ch=true"])
def test_a_version_flag_given_a_value_never_reaches_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, flag: str
) -> None:
    """argparse refuses a value on a store_true flag: that spelling is a usage error."""
    home_with(tmp_path, monkeypatch, "books-off.toml")
    spy = spied(monkeypatch, "acquire")

    with pytest.raises(SystemExit) as exited:
        main(["acquire", flag])

    assert exited.value.code == 2
    assert spy.calls == 0


def test_every_gate_names_a_command_that_does_not_already_need_it() -> None:
    by_command = {command.name: command for command in COMMANDS}
    for feature in features.FEATURES:
        if feature.gate is None:
            continue
        command = by_command[feature.gate.command]
        assert feature.name not in command.features(parsed(command.name))


@pytest.mark.parametrize(
    "argv",
    [
        ["snapshot", "--from-csv", "export.zip"],
        ["snapshot", "--from-csv=export.zip"],
        ["snapshot", "--from-c", "export.zip"],
        ["snapshot", "--from-youtube", "PLx"],
    ],
)
def test_the_csv_and_youtube_imports_run_with_spotify_api_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, argv: list[str]
) -> None:
    home_with(tmp_path, monkeypatch, "all-off.toml")
    spy = spied(monkeypatch, "snapshot")

    assert main(argv) == EXIT_OK
    assert spy.calls == 1


@pytest.mark.parametrize(
    "argv",
    [
        ["snapshot"],
        ["snapshot", "--no-liked"],
        ["snapshot", "37i9dQZF1DXcBWIGoYBM5M"],
        ["snapshot", "--authorize"],
        ["snapshot", "--auth"],
    ],
)
def test_the_spotify_api_path_refuses_naming_the_switch_and_the_way_in(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    argv: list[str],
) -> None:
    config = home_with(tmp_path, monkeypatch, "books-off.toml")
    spy = spied(monkeypatch, "snapshot")

    assert main(argv) == EXIT_FAILURE

    assert spy.calls == 0
    assert f"spotify-api = false in {config.absolute()}" in caplog.text
    assert "'spotify-api = true'" in caplog.text
    assert "--from-csv" in caplog.text
    assert "Exportify" in caplog.text


@pytest.mark.parametrize(
    "argv",
    [
        ["acquire", "--check-versions"],
        ["acquire", "--check"],
        ["acquire", "--ch", "--all"],
        ["acquire", "--replace-versions"],
        ["acquire", "--repl", "--download"],
        ["acquire", "--rep"],
    ],
)
def test_the_version_check_refuses_naming_versions(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    argv: list[str],
) -> None:
    config = home_with(tmp_path, monkeypatch, "books-off.toml")
    spy = spied(monkeypatch, "acquire")

    assert main(argv) == EXIT_FAILURE

    assert spy.calls == 0
    assert f"versions = false in {config.absolute()}" in caplog.text
    assert "'versions = true'" in caplog.text
    assert "download = false" not in caplog.text


@pytest.mark.parametrize("argv", [["acquire"], ["acquire", "--download"], ["acquire", "--watch"]])
def test_downloads_are_not_refused_by_the_versions_switch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, argv: list[str]
) -> None:
    home_with(tmp_path, monkeypatch, "books-off.toml")
    spy = spied(monkeypatch, "acquire")

    assert main(argv) == EXIT_OK
    assert spy.calls == 1


def test_download_off_refuses_acquire_as_a_whole_before_its_versions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    home_with(tmp_path, monkeypatch, "all-off.toml")
    spy = spied(monkeypatch, "acquire")

    assert main(["acquire", "--check-versions"]) == EXIT_FAILURE

    assert spy.calls == 0
    assert "deadwax acquire is switched off: download = false" in caplog.text


@pytest.mark.parametrize(
    ("feature", "argv"),
    [("spotify-api", ["snapshot"]), ("versions", ["acquire", "--check-versions"])],
)
def test_a_switched_on_part_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, feature: str, argv: list[str]
) -> None:
    (tmp_path / features.CONFIG).write_text(f"[features]\n{feature} = true\n")
    monkeypatch.setenv("DEADWAX_HOME", str(tmp_path))
    spy = spied(monkeypatch, argv[0])

    assert main(argv) == EXIT_OK
    assert spy.calls == 1


def test_help_never_marks_a_command_off_for_a_part_of_it(tmp_path: Path) -> None:
    shutil.copy(FIXTURES / "books-off.toml", tmp_path / features.CONFIG)

    result = run_deadwax(tmp_path, "--help")

    assert result.returncode == 0
    for name in ("snapshot", "acquire"):
        line = next(line for line in result.stdout.splitlines() if line.strip().startswith(name))
        assert "off:" not in line


def test_the_csv_import_runs_end_to_end_with_spotify_api_off(tmp_path: Path) -> None:
    from test_exportify_parsing import export, row

    shutil.copy(FIXTURES / "all-off.toml", tmp_path / features.CONFIG)
    exports = tmp_path / "export.csv"
    exports.write_text(export(row(), name="Late Night").text, encoding="utf-8")

    result = run_deadwax(tmp_path, "snapshot", "--from-csv", str(exports))

    assert result.returncode == EXIT_OK, result.stderr
    assert "spotify-api" not in result.stderr
    assert list((tmp_path / "manifests").glob("*.json"))


def test_plain_snapshot_refuses_end_to_end_without_reading_credentials(tmp_path: Path) -> None:
    shutil.copy(FIXTURES / "books-off.toml", tmp_path / features.CONFIG)

    result = run_deadwax(tmp_path, "snapshot")

    assert result.returncode == EXIT_FAILURE
    assert "spotify-api = false" in result.stderr
    assert str((tmp_path / features.CONFIG).absolute()) in result.stderr
    # Not the missing SPOTIFY_CLIENT_ID: snapshot never got as far as asking.
    assert "SPOTIFY_CLIENT_ID" not in result.stderr
    assert not (tmp_path / "manifests").exists()
