"""``secrets/.env`` edited in place: only the keys set change, and it stays private (#130)."""

from __future__ import annotations

import os
import stat
from contextlib import contextmanager
from typing import TYPE_CHECKING

import pytest

from deadwax import home
from deadwax.init.envfile import EnvFile, UnstorableValueError

if TYPE_CHECKING:
    from collections.abc import Generator
    from pathlib import Path

KEPT = (
    "# a comment the owner wrote\n"
    "NAVIDROME_URL=http://old:4533\n"
    "\n"
    "UNRELATED='kept as it is'\n"
    "export NAVIDROME_USER=alice\n"
    "# trailing comment\n"
)


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def test_setting_a_key_changes_its_line_and_nothing_else(tmp_path: Path) -> None:
    path = tmp_path / ".env"
    path.write_text(KEPT)
    env = EnvFile.read(path)
    env.set("NAVIDROME_URL", "http://new:4533")
    env.set("NAVIDROME_USER", "bob")
    env.set("MUSICBRAINZ_CONTACT", "me@example.org")
    assert env.save()
    assert path.read_text() == (
        "# a comment the owner wrote\n"
        "NAVIDROME_URL=http://new:4533\n"
        "\n"
        "UNRELATED='kept as it is'\n"
        "export NAVIDROME_USER=bob\n"
        "# trailing comment\n"
        "MUSICBRAINZ_CONTACT=me@example.org\n"
    )
    assert home.read_env_file(path)["NAVIDROME_USER"] == "bob"


def test_a_value_set_to_what_it_already_is_writes_nothing(tmp_path: Path) -> None:
    path = tmp_path / ".env"
    path.write_text(KEPT)
    path.chmod(0o640)
    env = EnvFile.read(path)
    env.set("NAVIDROME_URL", "http://old:4533")
    env.set("UNRELATED", "kept as it is")
    assert not env.save()
    assert path.read_text() == KEPT
    assert _mode(path) == 0o640


def test_reads_a_key_as_every_command_does(tmp_path: Path) -> None:
    path = tmp_path / ".env"
    path.write_text(KEPT)
    env = EnvFile.read(path)
    assert env.get("UNRELATED") == home.read_env_file(path)["UNRELATED"]
    assert env.get("NAVIDROME_USER") == "alice"
    assert env.get("MISSING") is None


def test_a_file_without_a_final_newline_gains_one_before_an_appended_key(tmp_path: Path) -> None:
    path = tmp_path / ".env"
    path.write_text("A=1")
    env = EnvFile.read(path)
    env.set("B", "2")
    env.save()
    assert path.read_text() == "A=1\nB=2\n"


def test_a_new_file_is_private_in_a_private_directory(tmp_path: Path) -> None:
    path = tmp_path / "home" / "secrets" / ".env"
    with _umask(0o000):
        env = EnvFile.read(path)
        env.set("NAVIDROME_PASSWORD", "hunter2")
        env.save()
    assert _mode(path) == 0o600
    assert _mode(path.parent) == 0o700
    assert path.read_text() == "NAVIDROME_PASSWORD=hunter2\n"
    assert [p.name for p in path.parent.iterdir()] == [".env"]


def test_rewriting_a_readable_file_makes_it_private(tmp_path: Path) -> None:
    path = tmp_path / ".env"
    path.write_text(KEPT)
    path.chmod(0o644)
    env = EnvFile.read(path)
    env.set("NAVIDROME_URL", "http://new:4533")
    env.save()
    assert _mode(path) == 0o600


@pytest.mark.parametrize("value", [" leading", "trailing ", '"quoted"', "two\nlines"])
def test_a_value_that_would_read_back_differently_is_refused(tmp_path: Path, value: str) -> None:
    env = EnvFile.read(tmp_path / ".env")
    with pytest.raises(UnstorableValueError, match="NAVIDROME_PASSWORD"):
        env.set("NAVIDROME_PASSWORD", value)
    assert not env.changed


def test_a_value_with_inner_spaces_and_hashes_round_trips(tmp_path: Path) -> None:
    path = tmp_path / ".env"
    env = EnvFile.read(path)
    env.set("NAVIDROME_PASSWORD", "correct horse # battery 'staple")
    env.save()
    assert home.read_env_file(path)["NAVIDROME_PASSWORD"] == "correct horse # battery 'staple"


@contextmanager
def _umask(mask: int) -> Generator[None]:
    previous = os.umask(mask)
    try:
        yield
    finally:
        os.umask(previous)


def test_a_linked_env_file_is_written_through_its_link(tmp_path: Path) -> None:
    """A deployment's ``secrets/.env`` linked to the dev checkout's stays one file."""
    target = tmp_path / "dev" / ".env"
    target.parent.mkdir()
    target.write_text(KEPT)
    target.chmod(0o600)
    link = tmp_path / "deploy" / ".env"
    link.parent.mkdir()
    link.symlink_to(target)
    env = EnvFile.read(link)
    env.set("NAVIDROME_USER", "bob")

    assert env.save()

    assert link.is_symlink() and link.resolve() == target
    assert "export NAVIDROME_USER=bob\n" in target.read_text()
    assert _mode(target) == 0o600
    assert sorted(p.name for p in target.parent.iterdir()) == [".env"]
    assert sorted(p.name for p in link.parent.iterdir()) == [".env"]
