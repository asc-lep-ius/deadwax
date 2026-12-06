"""The CLI shell's contract: one subcommand per module, wired, each reporting cleanly."""

from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path

import pytest

from deadwax import __version__
from deadwax import cli as cli_module
from deadwax.cli import COMMANDS, build_parser, main
from deadwax.command import EXIT_NOT_IMPLEMENTED, Command

MODULES = (
    "snapshot",
    "resolve",
    "acquire",
    "render",
    "library",
    "lyrics",
    "sync",
    "request",
    "radio",
    "narrate",
    "doctor",
    "init",
)

#: What the optional ``narrate`` extra installs, by import name. Absent from the
#: core install that CI and ``deadwax --help`` have to work on.
NARRATE_EXTRA = ("sherpa_onnx", "pdfplumber", "pypdf", "nvidia")

#: Arguments a subcommand cannot parse without. sync needs a mode, and --once
#: one named manifest; request has one mode, and says so; every other module
#: defaults to all of them.
REQUIRED_ARGUMENTS = {"sync": ("--once", "chill"), "request": ("--serve",)}

#: argparse's own exit code for a malformed command line. Deliberately distinct
#: from EXIT_NOT_IMPLEMENTED — see the comment on that constant.
EXIT_USAGE = 2


def test_every_module_has_a_subcommand() -> None:
    assert tuple(command.name for command in COMMANDS) == MODULES


@pytest.mark.parametrize("name", MODULES)
def test_subcommand_parses_and_resolves_to_its_module(name: str) -> None:
    args = build_parser().parse_args([name, *REQUIRED_ARGUMENTS.get(name, ())])

    command: Command = args.command
    assert command.name == name
    # startswith, not equality: a module may move run() out of its cli.py as it
    # grows, and that must not redden a test about wiring.
    assert command.run.__module__.startswith(f"deadwax.{name}")


def test_a_module_without_an_implementation_reports_rather_than_crashes(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A skeleton subcommand must exit non-zero with a message, not a traceback.

    Every module has landed now -- snapshot in #4, resolve in #5, acquire in #6,
    render in #7, library in #16 -- so this drives a stub rather than a real
    one. The shell's handling is what is being tested, and it must not rot just
    because nothing currently needs it.
    """

    def unimplemented(args: argparse.Namespace) -> int:
        raise NotImplementedError("deadwax stub is not implemented yet (a later issue)")

    stub = Command(
        name="stub",
        help="a module that has not landed",
        configure=lambda _: None,
        run=unimplemented,
    )
    monkeypatch.setattr(cli_module, "COMMANDS", (stub,))

    assert main(["stub"]) == EXIT_NOT_IMPLEMENTED
    assert "not implemented yet" in caplog.text


def test_not_implemented_is_distinguishable_from_a_usage_error() -> None:
    """A scheduler reads exit codes, so these two must never be the same number."""
    assert EXIT_NOT_IMPLEMENTED != EXIT_USAGE


def test_help_lists_every_module(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exit_info:
        main(["--help"])

    assert exit_info.value.code == 0
    out = capsys.readouterr().out
    for name in MODULES:
        assert name in out


def test_no_subcommand_is_a_usage_error() -> None:
    with pytest.raises(SystemExit) as exit_info:
        main([])

    assert exit_info.value.code == EXIT_USAGE


def test_unknown_subcommand_is_a_usage_error() -> None:
    with pytest.raises(SystemExit) as exit_info:
        main(["transcode"])

    assert exit_info.value.code == EXIT_USAGE


@pytest.mark.parametrize("command", COMMANDS, ids=lambda command: command.name)
def test_configure_accepts_the_subparser_it_is_given(command: Command) -> None:
    """The hook each module's arguments will hang off must stay callable."""
    command.configure(argparse.ArgumentParser())


def _defaults(subcommand: str) -> argparse.Namespace:
    """What ``subcommand`` parses to when given only what it cannot do without."""
    return build_parser().parse_args([subcommand, *REQUIRED_ARGUMENTS.get(subcommand, ())])


def test_no_subcommand_defaults_a_library(monkeypatch: pytest.MonkeyPatch) -> None:
    """acquire writes the library, render reads it, library audits it, sync maps it.

    One setting, DEADWAX_LIBRARY_ROOT, read when the command runs: no parser
    carries a path that is right on one box and wrong on every other.
    """
    monkeypatch.setenv("DEADWAX_HOME", "/srv/dw")
    for subcommand in ("acquire", "render", "library", "sync", "snapshot"):
        assert _defaults(subcommand).library is None, subcommand


def test_the_musicbrainz_cache_is_one_setting(monkeypatch: pytest.MonkeyPatch) -> None:
    """resolve fills it and library reads its genres, so they have to agree."""
    monkeypatch.setenv("DEADWAX_HOME", "/srv/dw")
    assert _defaults("resolve").cache == Path("/srv/dw/cache/mb.sqlite")
    assert _defaults("library").cache == _defaults("resolve").cache
    assert _defaults("acquire").mb_cache == _defaults("resolve").cache


def test_the_sync_state_directory_is_one_setting(monkeypatch: pytest.MonkeyPatch) -> None:
    """sync records the plays it sees there, and request orders the playlists by them."""
    monkeypatch.setenv("DEADWAX_HOME", "/srv/dw")
    assert _defaults("sync").state_dir == Path("/srv/dw/cache/sync")
    assert _defaults("request").state_dir == _defaults("sync").state_dir
    assert _defaults("snapshot").state_dir == _defaults("sync").state_dir, "imports noted"


def test_building_the_parser_imports_no_module_logic() -> None:
    """--help must keep working on a machine where a module's tools are absent.

    configure() runs for every subcommand on every invocation, so a constant
    imported from a module's own code drags that module — and everything it
    imports — into merely asking for help.

    Out of process because sys.modules is global: by the time pytest runs this,
    the other test modules have long since imported the very things it checks
    for.
    """
    script = (
        "import sys\n"
        "from deadwax.cli import build_parser\n"
        "build_parser()\n"
        "print(' '.join(sorted(n for n in sys.modules if n.startswith('deadwax.'))))\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, check=True, timeout=30
    )

    imported = set(result.stdout.split())
    expected = {
        "deadwax.cli",
        "deadwax.command",
        "deadwax.features",
        "deadwax.home",
        "deadwax.links",
    }
    expected |= {f"deadwax.{module}" for module in MODULES}
    expected |= {f"deadwax.{module}.cli" for module in MODULES}
    assert imported == expected


def test_help_lists_narrate_without_the_extra_installed() -> None:
    """The narrate extra is optional, so a core install must still answer --help.

    Out of process, with every module the extra installs made unimportable: a
    ``None`` in ``sys.modules`` makes ``import`` raise, as a missing package
    would, whether or not this machine happens to have the extra.
    """
    script = (
        "import sys\n"
        f"for name in {NARRATE_EXTRA!r}:\n"
        "    sys.modules[name] = None\n"
        "from deadwax.cli import main\n"
        "main(['--help'])\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, timeout=30, check=False
    )

    assert result.returncode == 0, result.stderr
    assert "narrate" in result.stdout


def test_narrate_without_a_mode_reports_rather_than_crashes(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The shell ships before the modes do, and must say so rather than pretend to run."""
    monkeypatch.setenv("DEADWAX_AUDIOBOOK_ROOT", "/srv/books")
    monkeypatch.setenv("DEADWAX_AUDIOBOOK_INBOX", "/srv/books-inbox")

    assert main(["narrate"]) == EXIT_NOT_IMPLEMENTED
    assert "/srv/books" in caplog.text


def test_module_entry_point_runs_out_of_process() -> None:
    """In-process main() calls cannot catch a broken __main__ or console script."""
    result = subprocess.run(
        [sys.executable, "-m", "deadwax", "--version"],
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )

    assert result.stdout.strip() == f"deadwax {__version__}"


@pytest.mark.parametrize(
    "argv", [["sync", "--watch"], ["acquire", "--watch"], ["request", "--serve"]]
)
def test_a_process_that_runs_for_days_logs_the_time_of_each_line(argv: list[str]) -> None:
    """Its log is read after the fact, beside what the owner saw on the phone."""
    assert "%(asctime)s" in cli_module.log_format(build_parser().parse_args(argv))


def test_a_one_off_command_logs_no_time() -> None:
    assert "%(asctime)s" not in cli_module.log_format(build_parser().parse_args(["render"]))
