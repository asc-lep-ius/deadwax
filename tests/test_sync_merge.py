"""The three-way merge: the last push, the playlist now, and the manifest now.

Pure: rows and identities in, rows out. The cases are the ones where getting it
wrong costs a row — a pending track read as a removal, a song the manifest
dropped brought back, a pending row shuffled to the end of the list, a song
whose file went missing read as one somebody took out.
"""

from __future__ import annotations

import pytest

from deadwax.library import identity
from deadwax.snapshot.manifest import Track
from deadwax.sync.merge import additions, merge

A, B, C, D = "USAAA2400001", "USAAA2400002", "USAAA2400003", "USAAA2400004"
#: Rows the playlist never held: not downloaded yet, so never pushed.
X, Y = "USAAA2400098", "USAAA2400099"
E = "USAAA2400005"
NOW = "2026-10-06T12:00:00Z"

LETTERS = {"A": A, "B": B, "C": C, "D": D, "E": E}


def row(key: str, position: int = 0) -> Track:
    return Track(
        position=position,
        isrc=key,
        spotify_id=None,
        title=f"Track {key[-2:]}",
        artists=("Somebody",),
        album=None,
        album_artist=None,
        duration_ms=200_000,
        added_at="2024-01-01T00:00:00Z",
    )


def rows(*keys: str) -> list[Track]:
    return [row(key, position) for position, key in enumerate(keys)]


def keys_of(tracks: tuple[Track, ...]) -> list[str | None]:
    return [identity.key_for(track) for track in tracks]


def test_a_playlist_that_matches_the_last_push_changes_nothing() -> None:
    original = rows(A, B, C)

    merged = merge(original, base=[A, B, C], pulled=[A, B, C], templates={}, added_at=NOW)

    assert merged.tracks == tuple(original)
    assert not merged.changed


def test_a_row_that_was_never_pushed_is_not_a_removal() -> None:
    """The playlist cannot hold what it was never sent; its absence means nothing."""
    original = rows(A, X, B)

    merged = merge(original, base=[A, B], pulled=[A, B], templates={}, added_at=NOW)

    assert keys_of(merged.tracks) == [A, X, B]
    assert not merged.changed


def test_a_song_removed_in_the_app_leaves_the_manifest() -> None:
    merged = merge(rows(A, B, C), base=[A, B, C], pulled=[A, C], templates={}, added_at=NOW)

    assert keys_of(merged.tracks) == [A, C]
    assert keys_of(merged.removed) == [B]
    assert [track.position for track in merged.tracks] == [0, 1]


def test_the_order_is_taken_from_the_playlist() -> None:
    merged = merge(rows(A, B, C), base=[A, B, C], pulled=[C, A, B], templates={}, added_at=NOW)

    assert keys_of(merged.tracks) == [C, A, B]
    assert merged.reordered
    assert [track.position for track in merged.tracks] == [0, 1, 2]


def test_a_song_added_in_the_app_is_appended_with_now_as_its_added_at() -> None:
    template = row(D)

    merged = merge(rows(A, B), base=[A, B], pulled=[A, B, D], templates={D: template}, added_at=NOW)

    assert keys_of(merged.tracks) == [A, B, D]
    assert merged.tracks[-1].added_at == NOW
    assert merged.tracks[-1].position == 2
    assert keys_of(merged.added) == [D]
    assert not merged.reordered


def test_a_pending_row_stays_behind_the_row_it_followed() -> None:
    merged = merge(rows(A, X, B, C), base=[A, B, C], pulled=[C, A, B], templates={}, added_at=NOW)

    assert keys_of(merged.tracks) == [C, A, X, B]


def test_a_pending_row_at_the_head_of_the_manifest_stays_at_the_head() -> None:
    merged = merge(rows(X, A, B), base=[A, B], pulled=[B, A], templates={}, added_at=NOW)

    assert keys_of(merged.tracks) == [X, B, A]


def test_a_pending_row_whose_neighbour_was_removed_follows_the_one_before() -> None:
    merged = merge(rows(A, B, X, C), base=[A, B, C], pulled=[C, A], templates={}, added_at=NOW)

    assert keys_of(merged.tracks) == [C, A, X]


def test_a_song_the_manifest_dropped_is_not_brought_back_by_the_playlist() -> None:
    """A hand edit or a re-run snapshot is a manifest-side change, and it wins."""
    original = rows(A, C)

    merged = merge(original, base=[A, B, C], pulled=[A, B, C], templates={}, added_at=NOW)

    assert merged.tracks == tuple(original)


def test_a_row_the_manifest_gained_since_the_push_keeps_its_place() -> None:
    merged = merge(rows(A, Y, B), base=[A, B], pulled=[B, A], templates={}, added_at=NOW)

    assert keys_of(merged.tracks) == [B, A, Y]


def test_removing_one_of_two_copies_leaves_the_other() -> None:
    merged = merge(rows(A, B, A), base=[A, B, A], pulled=[A, B], templates={}, added_at=NOW)

    assert keys_of(merged.tracks) == [A, B]
    assert keys_of(merged.removed) == [A]


def test_adding_a_song_the_manifest_was_waiting_for_moves_it_rather_than_copying_it() -> None:
    """X was not downloaded at the last push. Adding it in the app is that same row."""
    merged = merge(
        rows(A, X, B), base=[A, B], pulled=[A, B, X], templates={X: row(X)}, added_at=NOW
    )

    assert keys_of(merged.tracks) == [A, B, X]
    assert merged.added == ()


def test_adding_a_second_copy_in_the_app_adds_a_second_row() -> None:
    merged = merge(rows(A, B), base=[A, B], pulled=[A, B, A], templates={A: row(A)}, added_at=NOW)

    assert keys_of(merged.tracks) == [A, B, A]
    assert keys_of(merged.added) == [A]


def test_additions_count_copies_rather_than_identities() -> None:
    assert additions([A, B], [A, B, A, D]) == {A, D}
    assert additions([A, B, C], [C, B, A]) == set()


def listed(letters: str) -> list[str]:
    return [LETTERS[letter] for letter in letters]


def merged_letters(manifest: str, base: str, server: str, gone: str = "") -> str:
    templates = {key: row(key) for key in LETTERS.values()}
    merged = merge(
        rows(*listed(manifest)),
        base=listed(base),
        pulled=listed(server),
        templates=templates,
        added_at=NOW,
        gone=listed(gone),
    )
    by_key = {key: letter for letter, key in LETTERS.items()}
    return "".join(by_key[key] for key in keys_of(merged.tracks) if key is not None)


@pytest.mark.parametrize(
    ("manifest", "base", "server", "expected"),
    [
        pytest.param("ABC", "ABC", "ABC", "ABC", id="nothing changed"),
        pytest.param("ABC", "ABC", "AC", "AC", id="server removes"),
        pytest.param("AC", "ABC", "ABC", "AC", id="manifest removes"),
        pytest.param("AC", "ABC", "AC", "AC", id="both remove the same song"),
        pytest.param("A", "ABC", "AB", "A", id="each side removes a different song"),
        pytest.param("ABC", "ABC", "ADBC", "ADBC", id="server inserts"),
        pytest.param("ADBC", "ABC", "ABC", "ADBC", id="manifest inserts"),
        pytest.param("ABC", "ABC", "ABCD", "ABCD", id="server appends"),
        pytest.param("ABCE", "ABC", "ABC", "ABCE", id="manifest appends"),
        pytest.param("ABCE", "ABC", "ABCD", "ABCDE", id="both append, the phone's first"),
        pytest.param("ABCD", "ABC", "ABCD", "ABCD", id="both add the same song once"),
        pytest.param("ABC", "ABC", "CAB", "CAB", id="server reorders"),
        pytest.param("CAB", "ABC", "ABC", "CAB", id="manifest reorders"),
        pytest.param("CAB", "ABC", "BCA", "BCA", id="both reorder, the server's wins"),
        pytest.param("CAB", "ABC", "AC", "CA", id="manifest reorders, server removes"),
        pytest.param("ABC", "ABC", "CBD", "CBD", id="server reorders, removes and adds"),
        pytest.param("AEBC", "ABC", "CAB", "CAEB", id="server reorders, manifest inserts"),
        pytest.param("CABE", "ABC", "ABCD", "CDABE", id="manifest reorders, server appends"),
        pytest.param("ABCE", "ABC", "ACD", "ACDE", id="the issue's concurrent changes"),
        pytest.param("E", "ABC", "D", "DE", id="nothing shared is left, so appended"),
    ],
)
def test_the_three_way_merge(manifest: str, base: str, server: str, expected: str) -> None:
    assert merged_letters(manifest, base, server) == expected


@pytest.mark.parametrize(
    ("manifest", "base", "server", "gone", "expected"),
    [
        pytest.param("ABC", "ABC", "AC", "B", "ABC", id="its file left the library"),
        pytest.param("ABC", "ABC", "CA", "B", "CAB", id="kept behind its neighbour"),
        pytest.param("ABC", "ABC", "A", "B", "AB", id="only the song whose file is gone stays"),
        pytest.param("ABC", "ABC", "AC", "D", "AC", id="another song's file is gone"),
    ],
)
def test_a_song_whose_file_left_the_library_is_not_a_removal(
    manifest: str, base: str, server: str, gone: str, expected: str
) -> None:
    """The YouTube block leaves hundreds of rows without files; none of them is an edit."""
    assert merged_letters(manifest, base, server, gone) == expected


def test_a_song_whose_file_left_the_library_is_reported_rather_than_removed() -> None:
    merged = merge(
        rows(A, B, C), base=[A, B, C], pulled=[A, C], templates={}, added_at=NOW, gone=[B]
    )

    assert keys_of(merged.left_library) == [B]
    assert merged.removed == ()
    assert not merged.changed


def test_the_issues_concurrent_changes_are_counted_as_the_phones() -> None:
    """B and D are the phone's, and what the commit counts. E was the manifest's already."""
    merged = merge(
        rows(A, B, C, E), base=[A, B, C], pulled=[A, C, D], templates={D: row(D)}, added_at=NOW
    )

    assert keys_of(merged.added) == [D]
    assert keys_of(merged.removed) == [B]
    assert not merged.reordered
    assert [track.position for track in merged.tracks] == [0, 1, 2, 3]


def test_only_the_playlists_reorder_is_one_the_manifest_records() -> None:
    kept_its_own = merge(
        rows(C, A, B), base=[A, B, C], pulled=[A, B, C], templates={}, added_at=NOW
    )
    took_the_phones = merge(
        rows(C, A, B), base=[A, B, C], pulled=[B, C, A], templates={}, added_at=NOW
    )

    assert not kept_its_own.changed
    assert took_the_phones.reordered
