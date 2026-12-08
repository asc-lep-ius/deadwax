"""The scenarios #32 was specified in: playlists created, renamed or deleted in the app.

Rounds of ``deadwax sync --watch`` are driven one at a time, as in
``test_sync_watch.py``; the command itself is driven where what matters is that
it starts, adopts, or refuses to. "Tempus" is :class:`~fake_navidrome.FakeNavidrome`:
:meth:`~fake_navidrome.FakeNavidrome.create`, ``rename`` and ``delete`` are what
its New playlist, Rename and Delete do over Subsonic.
"""

from __future__ import annotations

import fcntl
import json
import os
import signal
import threading
from contextlib import contextmanager
from datetime import date
from typing import TYPE_CHECKING

import pytest
from conftest import git
from fake_navidrome import (
    BLUE_IN_GREEN,
    BLUE_IN_GREEN_KEY,
    LAYLA,
    LAYLA_KEY,
    OWNER,
    PASSWORD,
    SMOKESTACK,
    SMOKESTACK_KEY,
    SO_WHAT,
    SO_WHAT_KEY,
    TOMORROW,
    TOMORROW_KEY,
    URL,
    VOICE_MEMO,
)
from test_sync_acceptance import keys, playlist, row
from test_sync_watch import Watching, start_watching, watch_command

from deadwax.cli import main
from deadwax.command import EXIT_FAILURE, EXIT_OK
from deadwax.radio.push import comment_for
from deadwax.snapshot import manifest
from deadwax.snapshot.manifest import SOURCE_NAVIDROME
from deadwax.snapshot.transport import SpotifyError
from deadwax.sync import lifecycle, state
from deadwax.sync.lifecycle import ServerLost
from deadwax.sync.repository import LOCK_NAME, Repository
from deadwax.sync.runner import MARKER_PREFIX, RADIO_MARKER_PREFIX
from deadwax.sync.subsonic import Credentials, Subsonic
from deadwax.sync.watch import FULL_CHECK_SECONDS

if TYPE_CHECKING:
    from collections.abc import Generator
    from pathlib import Path

    from conftest import SyncRun


@pytest.fixture
def watching(sync_run: SyncRun) -> Watching:
    return start_watching(sync_run)


def marker_words(run: SyncRun, playlist_id: str) -> list[str]:
    return run.server.playlists[playlist_id].comment.split()


def tracked(run: SyncRun) -> list[str]:
    return git(run.root, "ls-files", "manifests").splitlines()


# --- Scenario: a new playlist I create becomes a manifest ----------------------


def test_a_playlist_created_in_tempus_becomes_a_manifest(watching: Watching) -> None:
    run = watching.run

    # Signed in to Tempus as the owner: New playlist, "Late bus", two songs.
    late_bus = run.server.create("Late bus", [SO_WHAT, BLUE_IN_GREEN])
    watching.round(after=0)

    assert keys(run, "late-bus") == [SO_WHAT_KEY, BLUE_IN_GREEN_KEY]
    document = manifest.read(run.manifests / "late-bus.json")
    assert document.name == "Late bus"
    assert document.source == SOURCE_NAVIDROME
    assert "deadwax:late-bus" in marker_words(run, late_bus)
    assert run.commits()[0] == "chore(manifests): adopt late-bus from navidrome"
    assert tracked(run) == ["manifests/late-bus.json"]
    # Adopting changes the comment and nothing else: its songs are already right.
    assert run.server.writes == ["updatePlaylist"]
    assert run.server.entries(late_bus) == [SO_WHAT, BLUE_IN_GREEN]
    assert not run.server.playlists[late_bus].public


def test_an_adoption_commits_while_holding_the_manifest_lock(
    watching: Watching, monkeypatch: pytest.MonkeyPatch
) -> None:
    """So it cannot collide with a request (#31) committing to another manifest."""
    run = watching.run
    run.server.create("Late bus", [SO_WHAT])
    committing = Repository.add
    held: list[bool] = []

    def probing(self: Repository, manifest_path: Path, subject: str, body: str) -> str:
        with (run.root / ".git" / LOCK_NAME).open("a") as other:
            try:
                fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                held.append(True)
            else:
                held.append(False)
        return committing(self, manifest_path, subject, body)

    monkeypatch.setattr(Repository, "add", probing)
    watching.round(after=0)

    assert held == [True]
    assert run.commits()[0] == "chore(manifests): adopt late-bus from navidrome"


def test_an_adopted_playlist_is_kept_in_step_from_the_next_round(watching: Watching) -> None:
    run = watching.run
    late_bus = run.server.create("Late bus", [SO_WHAT])
    watching.round(after=0)

    run.server.edit(late_bus, [SO_WHAT, BLUE_IN_GREEN])
    watching.round()

    assert keys(run, "late-bus") == [SO_WHAT_KEY, BLUE_IN_GREEN_KEY]
    assert run.commits()[0] == "chore(manifests): late-bus +1 -0 from navidrome"


def test_an_adopted_row_is_copied_from_the_manifest_that_already_holds_it(
    watching: Watching,
) -> None:
    run = watching.run
    run.commit_manifest("jazz", playlist(row(SO_WHAT_KEY), name="jazz"))

    run.server.create("Late bus", [SO_WHAT])
    watching.round(after=0)

    (adopted,) = manifest.read(run.manifests / "late-bus.json").tracks
    assert adopted.spotify_id == f"sp{SO_WHAT_KEY}"
    assert adopted.added_at != row(SO_WHAT_KEY).added_at


def test_the_owners_own_comment_is_kept_beside_the_marker(watching: Watching) -> None:
    run = watching.run
    late_bus = run.server.create("Late bus", [SO_WHAT])
    run.server.playlists[late_bus].comment = "for the 23:40 home"

    watching.round(after=0)

    comment = run.server.playlists[late_bus].comment
    assert comment.startswith("for the 23:40 home")
    assert "deadwax:late-bus" in comment.split()


def test_a_playlist_with_a_song_nobody_can_identify_is_not_adopted_until_it_can_be(
    watching: Watching, caplog: pytest.LogCaptureFixture
) -> None:
    run = watching.run
    late_bus = run.server.create("Late bus", [SO_WHAT, VOICE_MEMO])

    watching.round(after=0)
    watching.round()
    watching.round(after=600)

    assert not (run.manifests / "late-bus.json").exists()
    assert run.server.playlists[late_bus].comment == ""
    assert caplog.text.count("could not be mapped to a deadwax identity") == 1

    run.server.edit(late_bus, [SO_WHAT])
    watching.round()
    assert keys(run, "late-bus") == [SO_WHAT_KEY]


def test_a_name_a_manifest_already_has_is_not_adopted(
    watching: Watching, caplog: pytest.LogCaptureFixture
) -> None:
    """Navidrome's import of a rendered file is one way to get there; a second "chill" another."""
    run = watching.run
    path = run.commit_manifest("chill", playlist(row(SMOKESTACK_KEY)))
    before = path.read_bytes()
    copy = run.server.create("Chill", [LAYLA])

    watching.round(after=0)
    watching.round()

    assert path.read_bytes() == before
    assert run.server.writes == []
    assert run.server.playlists[copy].comment == ""
    assert caplog.text.count("is not adopted: ") == 1


def test_a_failed_commit_leaves_neither_the_manifest_nor_the_marker(
    watching: Watching, caplog: pytest.LogCaptureFixture
) -> None:
    run = watching.run
    # Signing with a program that is not there: a commit that fails, as a hook can make
    # it, without running anything from a temp directory that may be mounted noexec.
    git(run.root, "config", "commit.gpgsign", "true")
    git(run.root, "config", "gpg.program", str(run.root / "no-such-gpg"))
    late_bus = run.server.create("Late bus", [SO_WHAT])

    watching.round(after=0)

    assert "git commit failed" in caplog.text
    assert not (run.manifests / "late-bus.json").exists()
    assert git(run.root, "status", "--porcelain") == ""
    assert run.server.playlists[late_bus].comment == ""


# --- Scenario: generated playlists are never adopted ---------------------------


def test_generated_playlists_are_never_adopted(watching: Watching) -> None:
    run = watching.run
    run.server.add_playlist("Weekly Exploration", [SMOKESTACK, TOMORROW])
    run.server.add_playlist("Most played", [LAYLA], smart=True)

    watching.round(after=0)

    assert list(run.manifests.glob("*.json")) == []
    assert run.server.writes == []


@pytest.mark.parametrize(
    ("name", "options"),
    [
        pytest.param("ListenBrainz Daily Jams", {}, id="the ListenBrainz plugin's default name"),
        pytest.param("Weekly Jams for listener", {}, id="a ListenBrainz playlist, renamed"),
        pytest.param("\N{LARGE ORANGE CIRCLE} Morning", {}, id="a NaviBeat mix"),
        pytest.param("Recently added", {"smart": True}, id="smart"),
        pytest.param(
            "doom",
            {"synced": True, "comment": "Auto-imported from 'Playlists/doom.m3u8'"},
            id="a rendered playlist Navidrome imported",
        ),
        pytest.param("mine", {"owner": "friend", "public": True}, id="another account's"),
    ],
)
def test_a_playlist_the_owner_does_not_fill_is_never_adopted(
    watching: Watching, name: str, options: dict[str, object]
) -> None:
    watching.run.server.add_playlist(name, [SMOKESTACK], **options)  # pyright: ignore[reportArgumentType]

    watching.round(after=0)

    assert list(watching.run.manifests.glob("*.json")) == []
    assert watching.run.server.writes == []


# --- Scenarios (#253): the radio playlists are views the sync leaves alone -----

#: The five slots radio builds (#195), and a comment as a build writes it: a
#: sentence of radio's own, then the marker.
RADIO_SLOTS = ("now", "vibe-1", "vibe-2", "vibe-3", "rediscover")


def radio_comment(slot: str) -> str:
    """The comment a radio build writes, as it writes it (#254)."""
    comment = comment_for(slot, date(2026, 11, 30))
    assert comment.endswith(f"{RADIO_MARKER_PREFIX}{slot}")
    return comment


def test_the_sync_never_adopts_a_radio_playlist(
    watching: Watching, caplog: pytest.LogCaptureFixture
) -> None:
    run = watching.run
    watching.pushed("chill", row(SMOKESTACK_KEY))
    watching.pushed("jazz", row(SO_WHAT_KEY))
    commits = run.commits()
    before = {path.name: path.read_bytes() for path in run.manifests.glob("*.json")}
    names = ("radio-now-dub", "radio-dub", "radio-krautrock", "radio-house", "radio-rediscover")
    for slot, name in zip(RADIO_SLOTS, names, strict=True):
        run.server.add_playlist(name, [LAYLA, TOMORROW], comment=radio_comment(slot))
    run.server.calls.clear()

    watching.round(after=0)
    watching.round(after=FULL_CHECK_SECONDS)

    assert {path.name: path.read_bytes() for path in run.manifests.glob("*.json")} == before
    assert run.commits() == commits
    assert run.server.writes == []
    assert "unclaimed" not in caplog.text
    assert "gone from Navidrome" not in caplog.text
    assert "never adopted" not in caplog.text


def test_a_radio_playlist_renamed_by_the_owner_is_still_not_adopted(watching: Watching) -> None:
    """The marker keeps it out, whatever the name: the build gives it its radio name back."""
    watching.run.server.add_playlist("morning", [LAYLA], comment=radio_comment("now"))

    watching.round(after=0)

    assert list(watching.run.manifests.glob("*.json")) == []
    assert watching.run.server.writes == []


def test_a_radio_playlist_is_not_one_of_the_synced_for_the_loss_check(
    watching: Watching,
) -> None:
    """One synced playlist of two gone is a deletion, however many radio ones there are."""
    run = watching.run
    chill = watching.pushed("chill", row(SMOKESTACK_KEY))
    watching.pushed("jazz", row(SO_WHAT_KEY))
    for slot in RADIO_SLOTS:
        run.server.add_playlist(f"radio-{slot}", [LAYLA], comment=radio_comment(slot))
    watching.round(after=0)

    run.server.delete(chill)
    watching.round()
    watching.round()

    assert (run.manifests / "archive" / "chill.json").exists()
    assert not list((run.manifests / "archive").glob("radio*"))


@pytest.mark.parametrize("name", ["radio-aaa", "Radio-Hits"])
def test_a_playlist_named_radio_that_has_no_marker_yet_is_not_adopted(
    watching: Watching, caplog: pytest.LogCaptureFixture, name: str
) -> None:
    run = watching.run
    playlist_id = run.server.create(name, [SO_WHAT])

    watching.round(after=0)
    watching.round(after=FULL_CHECK_SECONDS)

    assert list(run.manifests.glob("*.json")) == []
    assert run.server.writes == []
    assert run.server.playlists[playlist_id].comment == ""
    # The owner who named it so hears why, once.
    assert caplog.text.count(f"{name!r} ({playlist_id}) is never adopted") == 1


def test_a_radio_comment_holds_no_sync_marker(sync_run: SyncRun) -> None:
    run = sync_run
    for slot in RADIO_SLOTS:
        run.server.add_playlist(f"radio-{slot}", [LAYLA], comment=radio_comment(slot))
    playlists = Subsonic(Credentials(URL, OWNER, PASSWORD), run.server).playlists()

    assert lifecycle.unclaimed([], playlists, OWNER) == []
    assert all(
        not word.startswith(MARKER_PREFIX)
        for playlist in playlists
        for word in (playlist.comment or "").split()
    )
    assert lifecycle.adoptable(playlists, OWNER, ()) == []


# --- Scenario: deleting a playlist in the app archives its manifest ------------


def test_deleting_a_playlist_in_tempus_archives_its_manifest(watching: Watching) -> None:
    run = watching.run
    watching.pushed("chill", row(SMOKESTACK_KEY))
    old_stuff = watching.pushed("old-stuff", row(TOMORROW_KEY))
    watching.round(after=0)

    run.server.delete(old_stuff)
    watching.round()
    assert (run.manifests / "old-stuff.json").exists()
    watching.round()

    assert not (run.manifests / "old-stuff.json").exists()
    assert keys(run, "archive/old-stuff") == [TOMORROW_KEY]
    assert run.commits()[0] == "chore(manifests): archive old-stuff, deleted in navidrome"
    moved = git(run.root, "show", "--name-status", "--format=", "HEAD")
    assert moved.split() == ["R100", "manifests/old-stuff.json", "manifests/archive/old-stuff.json"]
    assert not state.path_for(run.state_dir, "old-stuff").exists()
    assert len(kept_states(run)) == 1
    assert [p.name for p in run.server.playlists.values()] == ["chill"]


def test_render_no_longer_writes_an_archived_playlist(watching: Watching) -> None:
    run = watching.run
    watching.pushed("chill", row(SMOKESTACK_KEY))
    old_stuff = watching.pushed("old-stuff", row(TOMORROW_KEY))
    watching.round(after=0)
    run.server.delete(old_stuff)
    watching.round()
    watching.round()

    assert main(
        ["render", "--manifest-dir", str(run.manifests), "--library", str(run.library)]
    ) == (EXIT_OK)

    rendered = sorted(path.name for path in (run.library / "Playlists").iterdir())
    assert rendered == ["chill.m3u8"]


def test_an_archived_manifest_moved_back_is_a_playlist_again(watching: Watching) -> None:
    run = watching.run
    watching.pushed("chill", row(SMOKESTACK_KEY))
    old_stuff = watching.pushed("old-stuff", row(TOMORROW_KEY))
    watching.round(after=0)
    run.server.delete(old_stuff)
    watching.round()
    watching.round()

    git(run.root, "mv", "manifests/archive/old-stuff.json", "manifests/old-stuff.json")
    git(run.root, "commit", "--quiet", "--message", "restore old-stuff")
    assert run("old-stuff") == EXIT_OK

    restored = run.server.find("deadwax:old-stuff")
    assert restored.entries == [TOMORROW]


def test_a_playlist_archived_that_turns_up_again_syncs_once_its_manifest_is_back(
    watching: Watching, caplog: pytest.LogCaptureFixture
) -> None:
    """A partial loss read as two deletions: the playlists come back, edited meanwhile."""
    run = watching.run
    watching.pushed("chill", row(SMOKESTACK_KEY))
    watching.pushed("jazz", row(SO_WHAT_KEY))
    old_stuff = watching.pushed("old-stuff", row(TOMORROW_KEY))
    watching.round(after=0)
    stored = run.server.playlists.pop(old_stuff)
    watching.round()
    watching.round()
    assert keys(run, "archive/old-stuff") == [TOMORROW_KEY]

    run.server.playlists[old_stuff] = stored
    run.server.edit(old_stuff, [TOMORROW, LAYLA])
    watching.round()
    assert "a playlist carries deadwax:old-stuff, but" in caplog.text
    assert not (run.manifests / "old-stuff.json").exists()

    git(run.root, "mv", "manifests/archive/old-stuff.json", "manifests/old-stuff.json")
    git(run.root, "commit", "--quiet", "--message", "restore old-stuff")
    watching.round()

    assert keys(run, "old-stuff") == [TOMORROW_KEY, LAYLA_KEY]
    assert run.server.entries(old_stuff) == [TOMORROW, LAYLA]


def test_a_new_manifest_named_like_an_archived_one_gets_no_old_state(watching: Watching) -> None:
    run = watching.run
    watching.pushed("chill", row(SMOKESTACK_KEY))
    old_stuff = watching.pushed("old-stuff", row(TOMORROW_KEY))
    watching.round(after=0)
    run.server.delete(old_stuff)
    watching.round()
    watching.round()

    run.commit_manifest("old-stuff", playlist(row(SO_WHAT_KEY), name="old-stuff"))
    assert run("old-stuff") == EXIT_OK

    assert run.server.find("deadwax:old-stuff").entries == [SO_WHAT]
    assert len(kept_states(run)) == 1


def test_an_archived_manifest_deleted_leaves_its_state_to_nothing_new(
    watching: Watching,
) -> None:
    """Archived while its playlist lived on; then the archive deleted, and a new old-stuff.

    The new manifest shares only the name. Restoring the old state onto it would
    merge the old playlist's songs into it; without it, the sync refuses.
    """
    run = watching.run
    watching.pushed("chill", row(SMOKESTACK_KEY))
    watching.pushed("jazz", row(SO_WHAT_KEY))
    old_stuff = watching.pushed("old-stuff", row(TOMORROW_KEY))
    watching.round(after=0)
    stored = run.server.playlists.pop(old_stuff)
    watching.round()
    watching.round()
    run.server.playlists[old_stuff] = stored
    run.server.edit(old_stuff, [TOMORROW, LAYLA])
    git(run.root, "rm", "--quiet", "manifests/archive/old-stuff.json")
    git(run.root, "commit", "--quiet", "--message", "drop the archived old-stuff")
    path = run.commit_manifest("old-stuff", playlist(row(SO_WHAT_KEY), name="old-stuff"))
    before = path.read_bytes()

    assert run("old-stuff") == EXIT_FAILURE

    assert path.read_bytes() == before
    assert run.server.entries(old_stuff) == [TOMORROW, LAYLA]
    assert not state.path_for(run.state_dir, "old-stuff").exists()


def kept_states(run: SyncRun) -> list[Path]:
    return sorted((run.state_dir / "archive").glob("*.json"))


def test_an_archive_never_overwrites_an_earlier_one(watching: Watching) -> None:
    run = watching.run
    earlier = run.manifests / "archive" / "old-stuff.json"
    earlier.parent.mkdir()
    earlier.write_text("an earlier old stuff\n")
    git(run.root, "add", str(earlier))
    git(run.root, "commit", "--quiet", "--message", "archive an earlier one")
    watching.pushed("chill", row(SMOKESTACK_KEY))
    old_stuff = watching.pushed("old-stuff", row(TOMORROW_KEY))
    watching.round(after=0)

    run.server.delete(old_stuff)
    watching.round()
    watching.round()

    assert earlier.read_text() == "an earlier old stuff\n"
    assert keys(run, "archive/old-stuff-2") == [TOMORROW_KEY]


def test_the_archive_moves_a_song_requested_into_the_playlist_just_before(
    watching: Watching, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The archive's check and move are made under the manifest lock.

    A request (#31) holding it first commits its row, which then moves with the
    manifest; without the lock, its write could land after the move and leave
    a stray manifest where the archived one was.
    """
    run = watching.run
    watching.pushed("chill", row(SMOKESTACK_KEY))
    old_stuff = watching.pushed("old-stuff", row(TOMORROW_KEY))
    watching.round(after=0)
    run.server.delete(old_stuff)
    watching.round()
    requested = playlist(row(TOMORROW_KEY), row(SO_WHAT_KEY), name="old-stuff")
    held = Repository.lock

    @contextmanager
    def requested_first(self: Repository) -> Generator[None]:
        run.commit_manifest("old-stuff", requested)
        with held(self):
            yield

    monkeypatch.setattr(Repository, "lock", requested_first)
    watching.round()

    assert not (run.manifests / "old-stuff.json").exists()
    assert keys(run, "archive/old-stuff") == [TOMORROW_KEY, SO_WHAT_KEY]


# --- Scenario: a wiped server archives nothing ---------------------------------


def test_a_wiped_server_archives_nothing_and_stops_the_watch(
    sync_run: SyncRun, caplog: pytest.LogCaptureFixture
) -> None:
    for stem, key in (("chill", SMOKESTACK_KEY), ("jazz", SO_WHAT_KEY)):
        sync_run.commit_manifest(stem, playlist(row(key), name=stem))
        assert sync_run(stem) == EXIT_OK
    before = {path.name: path.read_bytes() for path in sync_run.manifests.glob("*.json")}
    commits = sync_run.commits()
    sync_run.server.playlists.clear()
    # Even a playlist that would be adopted is left alone: the account may be the wrong one.
    sync_run.server.create("Late bus", [SO_WHAT])
    sync_run.server.calls.clear()

    assert main(watch_command(sync_run)) == EXIT_FAILURE

    assert "Navidrome reports 2 of the 2 playlists the sync keeps as gone" in caplog.text
    assert "(chill, jazz)" in caplog.text
    assert "'deadwax sync --push-all' recreates every one" in caplog.text
    assert {p.name: p.read_bytes() for p in sync_run.manifests.glob("*.json")} == before
    assert not (sync_run.manifests / "archive").exists()
    assert sync_run.commits() == commits
    assert sync_run.server.calls == ["getPlaylists"]


def push_all_command(run: SyncRun, *arguments: str) -> list[str]:
    return ["--push-all" if word == "--watch" else word for word in watch_command(run, *arguments)]


def test_push_all_puts_every_synced_playlist_back_and_changes_no_manifest(
    sync_run: SyncRun,
) -> None:
    for stem, key in (("chill", SMOKESTACK_KEY), ("jazz", SO_WHAT_KEY)):
        sync_run.commit_manifest(stem, playlist(row(key), name=stem))
        assert sync_run(stem) == EXIT_OK
    sync_run.commit_manifest("never-synced", playlist(row(TOMORROW_KEY), name="never-synced"))
    before = {path.name: path.read_bytes() for path in sync_run.manifests.glob("*.json")}
    commits = sync_run.commits()
    sync_run.server.playlists.clear()

    assert main(push_all_command(sync_run)) == EXIT_OK

    assert sync_run.server.find("deadwax:chill").entries == [SMOKESTACK]
    assert sync_run.server.find("deadwax:jazz").entries == [SO_WHAT]
    assert sorted(p.name for p in sync_run.server.playlists.values()) == ["chill", "jazz"]
    assert {p.name: p.read_bytes() for p in sync_run.manifests.glob("*.json")} == before
    assert sync_run.commits() == commits


def test_push_all_refuses_the_music_library_named_for_the_books(
    sync_run: SyncRun, caplog: pytest.LogCaptureFixture
) -> None:
    """#300: every song would be a part, never mapped; nothing is put back."""
    sync_run.commit_manifest("chill", playlist(row(SMOKESTACK_KEY)))
    assert sync_run("chill") == EXIT_OK
    with sync_run.env_file.open("a", encoding="utf-8") as env:
        env.write("DEADWAX_AUDIOBOOK_LIBRARY=Music Library\n")
    sync_run.server.playlists.clear()

    assert main(push_all_command(sync_run)) == EXIT_FAILURE

    assert "almost certainly the music library" in caplog.text
    assert sync_run.server.playlists == {}


def test_push_all_with_nothing_synced_says_so(
    sync_run: SyncRun, caplog: pytest.LogCaptureFixture
) -> None:
    sync_run.commit_manifest("chill", playlist(row(SMOKESTACK_KEY)))

    assert main(push_all_command(sync_run)) == EXIT_FAILURE

    assert "has a sync state" in caplog.text
    assert sync_run.server.playlists == {}


def test_push_all_takes_no_manifest(sync_run: SyncRun, caplog: pytest.LogCaptureFixture) -> None:
    assert main([*push_all_command(sync_run), "chill"]) == EXIT_FAILURE

    assert "takes no MANIFEST" in caplog.text


def test_a_server_nothing_was_synced_to_yet_is_not_a_lost_one(watching: Watching) -> None:
    watching.run.commit_manifest("chill", playlist(row(SMOKESTACK_KEY)))

    watching.round(after=0)


def test_the_guard_counts_only_the_marked_playlists(watching: Watching) -> None:
    """Every marked playlist gone and an unmarked one there is still a lost server."""
    run = watching.run
    chill = watching.pushed("chill", row(SMOKESTACK_KEY))
    jazz = watching.pushed("jazz", row(SO_WHAT_KEY))
    watching.round(after=0)
    run.server.delete(chill)
    run.server.delete(jazz)
    run.server.create("Late bus", [SO_WHAT])

    with pytest.raises(ServerLost):
        watching.round()

    assert keys(run) == [SMOKESTACK_KEY]
    assert not (run.manifests / "late-bus.json").exists()


def test_more_than_half_gone_at_once_is_a_lost_server(watching: Watching) -> None:
    """A restored older backup keeps some playlists: the rest are not the owner's deletions."""
    run = watching.run
    ids = [
        watching.pushed(stem, row(key))
        for stem, key in (("chill", SMOKESTACK_KEY), ("jazz", SO_WHAT_KEY), ("old", TOMORROW_KEY))
    ]
    watching.round(after=0)
    run.server.delete(ids[1])
    run.server.delete(ids[2])

    for _ in range(2):
        with pytest.raises(ServerLost):
            watching.round()

    assert sorted(p.name for p in run.manifests.glob("*.json")) == [
        "chill.json",
        "jazz.json",
        "old.json",
    ]
    assert not (run.manifests / "archive").exists()


def test_putting_back_one_lost_playlist_does_not_archive_the_rest(sync_run: SyncRun) -> None:
    """The old advice, --once one at a time, then the watch: the rest read as deleted."""
    for stem, key in (("chill", SMOKESTACK_KEY), ("jazz", SO_WHAT_KEY), ("old", TOMORROW_KEY)):
        sync_run.commit_manifest(stem, playlist(row(key), name=stem))
        assert sync_run(stem) == EXIT_OK
    sync_run.server.playlists.clear()
    assert sync_run("chill") == EXIT_OK
    watching = start_watching(sync_run)

    for _ in range(2):
        with pytest.raises(ServerLost, match="2 of the 3 playlists"):
            watching.round()

    assert not (sync_run.manifests / "archive").exists()


def test_the_only_synced_playlist_deleted_in_tempus_is_archived(watching: Watching) -> None:
    """One synced playlist gone cannot be told from a lost server, and is read as deleted."""
    run = watching.run
    late_bus = watching.pushed("late-bus", row(SO_WHAT_KEY))
    watching.round(after=0)

    run.server.delete(late_bus)
    watching.round()
    watching.round()

    assert not (run.manifests / "late-bus.json").exists()
    assert keys(run, "archive/late-bus") == [SO_WHAT_KEY]
    assert run.commits()[0] == "chore(manifests): archive late-bus, deleted in navidrome"


# --- Losing a playlist for a moment is not deleting it -------------------------


def test_a_playlist_missing_from_one_listing_is_not_archived(
    watching: Watching, caplog: pytest.LogCaptureFixture
) -> None:
    run = watching.run
    watching.pushed("chill", row(SMOKESTACK_KEY))
    jazz = watching.pushed("jazz", row(SO_WHAT_KEY))
    watching.round(after=0)

    # A scan, a restart: one getPlaylists leaves it out, the next has it again.
    stored = run.server.playlists.pop(jazz)
    watching.round()
    run.server.playlists[jazz] = stored
    watching.round()
    run.server.playlists.pop(jazz)
    watching.round()

    assert (run.manifests / "jazz.json").exists()
    assert "its playlist is back" in caplog.text


def test_a_round_navidrome_did_not_answer_does_not_agree_it_is_gone(watching: Watching) -> None:
    run = watching.run
    watching.pushed("chill", row(SMOKESTACK_KEY))
    jazz = watching.pushed("jazz", row(SO_WHAT_KEY))
    watching.round(after=0)

    def unreachable() -> None:
        raise SpotifyError("connection refused")

    run.server.delete(jazz)
    watching.round()
    run.server.before["getPlaylists"] = unreachable
    watching.round()
    watching.round()

    assert (run.manifests / "jazz.json").exists()
    watching.round()
    assert not (run.manifests / "jazz.json").exists()


def test_a_playlist_that_answers_with_no_songs_is_refilled_not_archived(
    watching: Watching,
) -> None:
    run = watching.run
    watching.pushed("chill", row(SMOKESTACK_KEY))
    jazz = watching.pushed("jazz", row(SO_WHAT_KEY), row(BLUE_IN_GREEN_KEY))
    watching.round(after=0)

    run.server.edit(jazz, [])
    watching.round()
    watching.round()

    assert keys(run, "jazz") == [SO_WHAT_KEY, BLUE_IN_GREEN_KEY]
    assert run.server.entries(jazz) == [SO_WHAT, BLUE_IN_GREEN]


def test_a_playlist_whose_marker_was_edited_away_is_neither_archived_nor_adopted(
    watching: Watching, caplog: pytest.LogCaptureFixture
) -> None:
    run = watching.run
    watching.pushed("chill", row(SMOKESTACK_KEY))
    jazz = watching.pushed("jazz", row(SO_WHAT_KEY))
    watching.round(after=0)

    run.server.playlists[jazz].comment = "jazz, mostly"
    watching.round()
    watching.round()

    assert (run.manifests / "jazz.json").exists()
    assert sorted(path.name for path in run.manifests.glob("*.json")) == ["chill.json", "jazz.json"]
    assert caplog.text.count("no longer carries deadwax:jazz") == 1


def test_markers_edited_off_most_playlists_are_not_a_lost_server(
    watching: Watching, caplog: pytest.LogCaptureFixture
) -> None:
    """Still listed, under the IDs last synced: the playlists are there, only unmarked."""
    run = watching.run
    watching.pushed("chill", row(SMOKESTACK_KEY))
    jazz = watching.pushed("jazz", row(SO_WHAT_KEY))
    old = watching.pushed("old", row(TOMORROW_KEY))
    watching.round(after=0)

    run.server.playlists[jazz].comment = "jazz, mostly"
    run.server.playlists[old].comment = ""
    watching.round()
    watching.round()

    assert sorted(path.name for path in run.manifests.glob("*.json")) == [
        "chill.json",
        "jazz.json",
        "old.json",
    ]
    assert "no longer carries deadwax:jazz" in caplog.text
    assert "no longer carries deadwax:old" in caplog.text


def test_push_all_makes_no_second_playlist_beside_an_unmarked_one(
    sync_run: SyncRun, caplog: pytest.LogCaptureFixture
) -> None:
    for stem, key in (("chill", SMOKESTACK_KEY), ("jazz", SO_WHAT_KEY)):
        sync_run.commit_manifest(stem, playlist(row(key), name=stem))
        assert sync_run(stem) == EXIT_OK
    jazz = sync_run.server.find("deadwax:jazz")
    jazz.comment = "jazz, mostly"
    names = sorted(p.name for p in sync_run.server.playlists.values())

    assert main(push_all_command(sync_run)) == EXIT_FAILURE

    assert sorted(p.name for p in sync_run.server.playlists.values()) == names
    assert "its playlist 'jazz' no longer carries deadwax:jazz" in caplog.text
    assert "1 of 2 not put back: jazz" in caplog.text


# --- Renamed in the app --------------------------------------------------------


def test_a_rename_in_tempus_renames_the_manifest_and_keeps_its_file(watching: Watching) -> None:
    run = watching.run
    chill = watching.pushed("chill", row(SMOKESTACK_KEY))
    watching.round(after=0)

    run.server.rename(chill, "Chill, late")
    watching.round()

    assert manifest.read(run.manifests / "chill.json").name == "Chill, late"
    assert sorted(path.name for path in run.manifests.glob("*.json")) == ["chill.json"]
    assert run.commits()[0] == "chore(manifests): chill renamed in navidrome"
    body = git(run.root, "log", "-1", "--format=%b")
    assert "Renamed in Navidrome from 'chill' to 'Chill, late'." in body
    assert "deadwax:chill" in marker_words(run, chill)


def test_a_rename_and_an_edit_in_one_round_are_one_commit(sync_run: SyncRun) -> None:
    sync_run.commit_manifest("chill", playlist(row(SMOKESTACK_KEY)))
    assert sync_run() == EXIT_OK
    chill = sync_run.server.find("deadwax:chill").id
    before = len(sync_run.commits())

    sync_run.server.rename(chill, "Chill, late")
    sync_run.server.edit(chill, [SMOKESTACK, TOMORROW])
    assert sync_run() == EXIT_OK

    assert len(sync_run.commits()) == before + 1
    assert sync_run.commits()[0] == "chore(manifests): chill +1 -0 and renamed from navidrome"
    assert manifest.read(sync_run.manifests / "chill.json").name == "Chill, late"
    assert keys(sync_run) == [SMOKESTACK_KEY, TOMORROW_KEY]


def test_a_manifest_renamed_on_disk_keeps_its_name(watching: Watching) -> None:
    run = watching.run
    watching.pushed("chill", row(SMOKESTACK_KEY))
    watching.round(after=0)
    commits = run.commits()

    run.commit_manifest("chill", playlist(row(SMOKESTACK_KEY), name="Chill, by hand"))
    watching.round()
    watching.round(after=600)

    assert manifest.read(run.manifests / "chill.json").name == "Chill, by hand"
    assert run.commits()[1:] == commits


def test_a_state_file_with_no_name_takes_the_playlists(sync_run: SyncRun) -> None:
    """Written before names were recorded: the playlist is where a person was looking."""
    sync_run.commit_manifest("chill", playlist(row(SMOKESTACK_KEY)))
    assert sync_run() == EXIT_OK
    chill = sync_run.server.find("deadwax:chill").id
    saved = state.path_for(sync_run.state_dir, "chill")
    document = json.loads(saved.read_text())
    del document["name"]
    saved.write_text(json.dumps(document))

    sync_run.server.rename(chill, "Chill, late")
    assert sync_run() == EXIT_OK

    assert manifest.read(sync_run.manifests / "chill.json").name == "Chill, late"


# --- The command ---------------------------------------------------------------


def watch_once(run: SyncRun, *arguments: str) -> int:
    """``deadwax sync --watch`` for one round: stopped during the pause after it."""
    stopper = threading.Timer(0.2, os.kill, (os.getpid(), signal.SIGTERM))
    run.server.before["getPlaylists"] = stopper.start
    return main(watch_command(run, "--interval", "3600", *arguments))


def test_the_watch_command_adopts_a_playlist_created_in_tempus(sync_run: SyncRun) -> None:
    late_bus = sync_run.server.create("Late bus", [SO_WHAT, BLUE_IN_GREEN])

    assert watch_once(sync_run) == EXIT_OK

    assert keys(sync_run, "late-bus") == [SO_WHAT_KEY, BLUE_IN_GREEN_KEY]
    assert "deadwax:late-bus" in marker_words(sync_run, late_bus)


def test_never_adopt_adds_to_the_plugins_names(sync_run: SyncRun) -> None:
    sync_run.server.create("Gym, generated", [SO_WHAT])
    sync_run.server.create("Weekly Exploration", [LAYLA])
    sync_run.server.create("Late bus", [BLUE_IN_GREEN])

    assert watch_once(sync_run, "--never-adopt", "gym*") == EXIT_OK

    adopted: list[Path] = sorted(sync_run.manifests.glob("*.json"))
    assert [path.name for path in adopted] == ["late-bus.json"]
    assert manifest.read(adopted[0]).owner == OWNER
