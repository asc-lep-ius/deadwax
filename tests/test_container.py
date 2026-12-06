"""Whether deadwax runs in a container (#284): Docker's marker file or podman's variable."""

from __future__ import annotations

from typing import TYPE_CHECKING

from deadwax import container

if TYPE_CHECKING:
    from pathlib import Path


def test_dockers_marker_file_says_it_is_a_container(tmp_path: Path) -> None:
    marker = tmp_path / ".dockerenv"
    marker.touch()

    assert container.detected({}, marker=marker)


def test_podmans_variable_says_it_is_a_container(tmp_path: Path) -> None:
    assert container.detected({container.PODMAN_VARIABLE: "podman"}, marker=tmp_path / "none")


def test_neither_says_it_is_not(tmp_path: Path) -> None:
    assert not container.detected({}, marker=tmp_path / "none")
