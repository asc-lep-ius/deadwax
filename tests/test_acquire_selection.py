"""Choosing which playlists are worth downloading.

The failure worth catching is a selection that quietly matched less than it was
meant to: a run that fetches a shorter library and reports success looks exactly
like a run that finished.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from deadwax.acquire import selection
from deadwax.acquire.selection import SelectionError

if TYPE_CHECKING:
    from pathlib import Path


def given_manifests(root: Path, *stems: str) -> list[Path]:
    root.mkdir(parents=True, exist_ok=True)
    made: list[Path] = []
    for stem in stems:
        path = root / f"{stem}.json"
        path.write_text("{}", encoding="utf-8")
        made.append(path)
    return sorted(made)


def test_a_selection_file_is_read_in_the_order_written(tmp_path: Path) -> None:
    path = tmp_path / "selection.txt"
    path.write_text("bangers\n\n# a comment\n  doom  \n", encoding="utf-8")

    assert selection.read(path) == ["bangers", "doom"]


def test_a_selection_naming_nothing_is_refused(tmp_path: Path) -> None:
    """Ambiguous between "everything" and "nothing", so it is neither."""
    path = tmp_path / "selection.txt"
    path.write_text("# I meant to fill this in\n\n", encoding="utf-8")

    with pytest.raises(SelectionError, match="names no playlists"):
        selection.read(path)


def test_a_name_is_matched_the_way_a_player_shows_it(tmp_path: Path) -> None:
    """The file should be writable as "a waltz for a rainy night", not as a stem."""
    available = given_manifests(tmp_path, "a-waltz-for-a-rainy-night", "doom")

    chosen, missing = selection.resolve(available, ["a waltz for a rainy night"])

    assert [p.stem for p in chosen] == ["a-waltz-for-a-rainy-night"]
    assert missing == []


def test_a_name_matching_nothing_is_returned_rather_than_dropped(tmp_path: Path) -> None:
    available = given_manifests(tmp_path, "doom")

    chosen, missing = selection.resolve(available, ["doom", "a playlist I deleted"])

    assert [p.stem for p in chosen] == ["doom"]
    assert missing == ["a playlist I deleted"]


def test_selection_is_returned_in_manifest_order_not_selection_order(tmp_path: Path) -> None:
    """So a run walks the library the same way every time."""
    available = given_manifests(tmp_path, "alt", "bangers", "doom")

    chosen, _ = selection.resolve(available, ["doom", "alt"])

    assert [p.stem for p in chosen] == ["alt", "doom"]


def test_no_selection_file_means_everything(tmp_path: Path) -> None:
    """Adding this changes nothing for anyone who has not written one."""
    available = given_manifests(tmp_path, "alt", "doom")

    chosen, missing = selection.apply(available, tmp_path / "absent.txt", take_everything=False)

    assert chosen == available
    assert missing == []


def test_take_everything_wins_over_a_selection_that_exists(tmp_path: Path) -> None:
    available = given_manifests(tmp_path, "alt", "doom")
    path = tmp_path / "selection.txt"
    path.write_text("alt\n", encoding="utf-8")

    chosen, _ = selection.apply(available, path, take_everything=True)

    assert chosen == available


def test_a_selection_that_matches_nothing_at_all_is_refused(tmp_path: Path) -> None:
    """Fetching an empty library and calling it done is the bad outcome."""
    available = given_manifests(tmp_path, "alt")
    path = tmp_path / "selection.txt"
    path.write_text("something else entirely\n", encoding="utf-8")

    with pytest.raises(SelectionError, match="none of them exist"):
        selection.apply(available, path, take_everything=False)


def test_a_selection_file_that_cannot_be_read_is_reported(tmp_path: Path) -> None:
    path = tmp_path / "selection.txt"
    path.mkdir()

    with pytest.raises(SelectionError, match="could not read"):
        selection.read(path)
