"""Which playlists a sweep decides to capture, and what it names their manifests."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from conftest import ME_PATH, PLAYLISTS_PATH, RecordedTransport, recorded, tracks_path

from deadwax.snapshot import runner
from deadwax.snapshot.runner import Status
from deadwax.snapshot.spotify import SpotifyClient
from deadwax.snapshot.transport import SpotifyError

if TYPE_CHECKING:
    from pathlib import Path

    from deadwax.snapshot.jsonread import JsonObject

MINE = "1BxfuPKGuaTgP7aM0Bbdwr"
THEIRS = "5Rrf7mqe2YnMcOFOjBNQMz"


def listing(*items: JsonObject) -> JsonObject:
    page = recorded("me_playlists")
    page["items"] = list(items)
    return page


def entry(playlist_id: str, name: str, owner_id: str) -> JsonObject:
    return {
        "id": playlist_id,
        "name": name,
        "snapshot_id": "MyxhNzA5ZDkzYTQ0MWQ0",
        "owner": {"id": owner_id, "display_name": owner_id},
    }


def sweep(api: RecordedTransport, manifest_dir: Path) -> runner.Summary:
    return runner.snapshot(
        SpotifyClient("test-access-token", api),
        manifest_dir=manifest_dir,
        include_liked=False,
    )


def test_a_skipped_playlist_does_not_rename_the_one_that_is_written(tmp_path: Path) -> None:
    """Otherwise following a friend's 'Late Night' orphans my own late-night.json.

    Worse, an explicit run of the same playlist sees no collision and writes the
    unsuffixed name, so the manifest forks into two files that diverge.
    """
    api = RecordedTransport(
        {
            ME_PATH: [recorded("me")],
            PLAYLISTS_PATH: [
                listing(
                    entry(MINE, "Late Night", "listener"),
                    entry(THEIRS, "Late Night", "someone-else"),
                )
            ],
            tracks_path(MINE): [recorded("odds_and_ends_tracks")],
        },
        {},
    )

    summary = sweep(api, tmp_path)

    assert [outcome.path for outcome in summary.written] == [tmp_path / "late-night.json"]
    assert [outcome.status for outcome in summary.skipped] == [Status.SKIPPED]


def test_two_playlists_i_own_sharing_a_name_are_both_disambiguated(tmp_path: Path) -> None:
    api = RecordedTransport(
        {
            ME_PATH: [recorded("me")],
            PLAYLISTS_PATH: [
                listing(
                    entry(MINE, "Mixtape", "listener"),
                    entry(THEIRS, "Mixtape", "listener"),
                )
            ],
            tracks_path(MINE): [recorded("odds_and_ends_tracks")],
            tracks_path(THEIRS): [recorded("odds_and_ends_tracks")],
        },
        {},
    )

    summary = sweep(api, tmp_path)

    assert [outcome.path for outcome in summary.written] == [
        tmp_path / f"mixtape-{MINE}.json",
        tmp_path / f"mixtape-{THEIRS}.json",
    ]


def test_an_account_with_no_id_fails_rather_than_capturing_everything(tmp_path: Path) -> None:
    """Without an id there is no ownership filter, and 'out of scope' stops meaning anything."""
    api = RecordedTransport({ME_PATH: [{"display_name": "Listener"}]})

    with pytest.raises(SpotifyError, match="no account id"):
        sweep(api, tmp_path)


def test_a_name_that_cannot_be_written_is_reported_not_raised(tmp_path: Path) -> None:
    """UnicodeEncodeError is a ValueError; the narrow except OSError missed it."""
    api = RecordedTransport(
        {
            ME_PATH: [recorded("me")],
            PLAYLISTS_PATH: [listing(entry(MINE, "Late \ud800 Night", "listener"))],
            tracks_path(MINE): [recorded("odds_and_ends_tracks")],
        }
    )

    summary = sweep(api, tmp_path)

    assert [outcome.status for outcome in summary.outcomes] == [Status.FAILED]
    assert list(tmp_path.iterdir()) == []
