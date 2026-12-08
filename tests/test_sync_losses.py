"""What the sync reads as a loss rather than an edit, table-driven.

The playlist dropped B. Whether that is the owner's removal turns on where B's
file still is — under ``--library``, in Navidrome's listing — and whether the
manifest goes on holding a song the playlist is not given back turns on the
same, round after round.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from test_sync_merge import LETTERS, listed, rows

from deadwax.sync import losses
from deadwax.sync.identify import Catalogue
from deadwax.sync.merge import Merge
from deadwax.sync.rows import Library
from deadwax.sync.subsonic import Song

if TYPE_CHECKING:
    from pathlib import Path


def library_holding(root: Path, letters: str) -> Library:
    for key in listed(letters):
        path = root / "Somebody" / "Somewhere" / f"Track [{key}].opus"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
    return Library(root)


def navidrome_listing(letters: str) -> Catalogue:
    songs = [
        Song(f"id-{key}", None, (), None, None, None, (key,), None, None) for key in listed(letters)
    ]
    return Catalogue(songs, by_mbid={})


def lettered(keys: tuple[str, ...] | set[str]) -> str:
    by_key = {key: letter for letter, key in LETTERS.items()}
    return "".join(sorted(by_key[key] for key in keys))


@pytest.mark.parametrize(
    ("on_disk", "in_navidrome", "expected"),
    [
        pytest.param("ABC", "ABC", "", id="both still have it: the owner removed it"),
        pytest.param("AC", "ABC", "B", id="the index lacks its file, Navidrome lists it"),
        pytest.param("ABC", "AC", "B", id="Navidrome lost it, its file is on disk"),
        pytest.param("AC", "AC", "B", id="its file left the library"),
    ],
)
def test_a_dropped_song_is_gone_if_either_side_lost_its_file(
    tmp_path: Path, on_disk: str, in_navidrome: str, expected: str
) -> None:
    gone = losses.gone(
        listed("ABC"),
        listed("AC"),
        library_holding(tmp_path, on_disk),
        navidrome_listing(in_navidrome),
    )

    assert lettered(gone) == expected


def test_a_library_with_no_files_cannot_judge_any_file_gone(tmp_path: Path) -> None:
    with pytest.raises(losses.LibraryMissing):
        losses.gone(listed("ABC"), listed("AC"), Library(tmp_path), navidrome_listing("ABC"))


def test_nothing_dropped_never_walks_the_library(tmp_path: Path) -> None:
    """Every quiet round takes this path; an unmounted disk must not fail it."""
    assert (
        losses.gone(listed("AB"), listed("BA"), Library(tmp_path), navidrome_listing("")) == set()
    )


@pytest.mark.parametrize(
    ("before", "base", "pulled", "manifest", "left", "on_disk", "expected"),
    [
        pytest.param("", "ABC", "AC", "ABC", "B", "AC", "B", id="kept this round, file missing"),
        pytest.param("", "ABC", "AC", "ABC", "B", "ABC", "", id="kept because Navidrome lost it"),
        pytest.param("B", "AC", "AC", "ABC", "", "AC", "B", id="still missing a round later"),
        pytest.param("B", "AC", "AC", "ABC", "", "ABC", "", id="its file is back"),
        pytest.param("B", "AC", "ACB", "ACB", "", "AC", "", id="the owner added it again"),
        pytest.param("B", "AC", "AC", "AC", "", "AC", "", id="the manifest dropped it"),
        pytest.param("", "ABCB", "AC", "ABCB", "BB", "AC", "BB", id="both copies"),
    ],
)
def test_a_kept_song_is_withheld_from_the_playlist_while_its_file_is_missing(
    tmp_path: Path,
    before: str,
    base: str,
    pulled: str,
    manifest: str,
    left: str,
    on_disk: str,
    expected: str,
) -> None:
    merged = Merge(tuple(rows(*listed(manifest))), left_library=tuple(rows(*listed(left))))

    withheld = losses.withheld(
        listed(before),
        base=listed(base),
        pulled=listed(pulled),
        merged=merged,
        library=library_holding(tmp_path, on_disk),
    )

    assert lettered(withheld) == expected


@pytest.mark.parametrize(
    ("base", "removed", "previous", "expected"),
    [
        pytest.param("ABCD", "AB", None, None, id="half is applied at once"),
        pytest.param("ABCD", "ABC", None, "ABC", id="more than half is held"),
        pytest.param("ABCD", "ABC", "ABC", None, id="the second reading agrees"),
        pytest.param("ABCD", "ABC", "ABD", "ABC", id="the second reading differs"),
    ],
)
def test_a_removal_of_more_than_half_waits_for_a_second_reading(
    base: str, removed: str, previous: str | None, expected: str | None
) -> None:
    merged = Merge((), removed=tuple(rows(*listed(removed))))
    held_before = None if previous is None else tuple(sorted(listed(previous)))

    held = losses.held_removal(merged, listed(base), held_before)

    assert (None if held is None else lettered(held)) == expected
