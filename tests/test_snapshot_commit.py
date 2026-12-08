"""The scenarios #139 was specified in: ``snapshot --commit`` imports a whole catalogue.

The data repo is a real temporary git checkout, Navidrome is the suite's fake,
and acquire's tools are recorded: nothing reaches Spotify, YouTube or a server.
The Exportify exports are the parsing suite's rows, zipped the way Export All
zips them.
"""

from __future__ import annotations

import errno
import logging
import shlex
import shutil
import threading
import zipfile
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from conftest import git
from test_acquire_requests import requested
from test_exportify_parsing import current_export, current_row
from test_sync_watch import start_watching

from deadwax import home
from deadwax.acquire import pause
from deadwax.acquire.cli import DEFAULT_TRACK_LIMIT
from deadwax.acquire.pacing import SECONDS_BETWEEN_VIDEO_FETCHES
from deadwax.acquire.watch import Checkout, Watch
from deadwax.cli import main
from deadwax.command import EXIT_FAILURE, EXIT_OK
from deadwax.init import cli as init_cli
from deadwax.snapshot import forecast, manifest
from deadwax.snapshot.manifest import Manifest
from deadwax.sync import imports
from deadwax.sync.repository import Repository
from deadwax.sync.watch import FULL_CHECK_SECONDS

if TYPE_CHECKING:
    from conftest import AcquireRun, SyncRun

#: ISRCs the fake Navidrome's library holds, so the sync has songs to push.
SMOKESTACK = "USMC15746289"
TOMORROW = "GBAYE0601498"
SO_WHAT = "USSM15900123"
#: One the library does not hold: waiting on acquire.
NOT_YET = "GBXXX2600001"

PLAYLISTS = {
    "Road_Trip": [SMOKESTACK, NOT_YET],
    "Late_Night": [TOMORROW],
    "Jazz": [SO_WHAT, SMOKESTACK],
}
STEMS = ["jazz", "late-night", "road-trip"]
#: How many looks acquire --watch gets to see a commit before a test calls it missed.
LOOKS_BEFORE_GIVING_UP = 50


def song(isrc: str, number: int) -> list[str]:
    return current_row(
        **{
            "ISRC": isrc,
            "Track URI": f"spotify:track:{isrc}{number:010d}",
            "Track Name": f"Song {isrc}",
            "Artist Name(s)": f"Artist {isrc}",
        }
    )


def zipped(directory: Path, playlists: dict[str, list[str]]) -> Path:
    """An Export All zip: one current-format CSV per playlist, named as Exportify names it."""
    archive = directory / "export.zip"
    with zipfile.ZipFile(archive, "w") as handle:
        for name, isrcs in playlists.items():
            rows = [song(isrc, number) for number, isrc in enumerate(isrcs)]
            handle.writestr(f"{name}.csv", current_export(*rows).text)
    return archive


def importing(run: SyncRun, archive: Path, *extra: str) -> int:
    return main(
        [
            "snapshot",
            "--manifest-dir",
            str(run.manifests),
            "--from-csv",
            str(archive),
            "--commit",
            "--library",
            str(run.library),
            "--state-dir",
            str(run.state_dir),
            *extra,
        ]
    )


def committed_files(run: SyncRun, revision: str = "HEAD") -> list[str]:
    return git(run.root, "show", "--name-only", "--format=", revision).splitlines()


@pytest.fixture
def archive(tmp_path: Path) -> Path:
    return zipped(tmp_path, PLAYLISTS)


# --- Scenario: an Exportify zip becomes committed manifests and server playlists


def test_an_exportify_zip_becomes_one_commit_and_three_server_playlists(
    sync_run: SyncRun, archive: Path, caplog: pytest.LogCaptureFixture
) -> None:
    before = git(sync_run.root, "rev-parse", "HEAD")

    assert importing(sync_run, archive) == EXIT_OK

    assert git(sync_run.root, "rev-list", "--count", f"{before}..HEAD") == "1"
    assert sync_run.commits()[0] == "snapshot: import 3 playlists from export.zip"
    assert committed_files(sync_run) == [f"manifests/{stem}.json" for stem in STEMS]
    assert git(sync_run.root, "status", "--porcelain", "--", "manifests") == ""
    noted = imports.directory_in(sync_run.state_dir)
    assert sorted(imports.noted(noted)) == STEMS
    assert {imports.asked(noted, stem) for stem in STEMS} == {"spotify:"}
    assert "1 of 2 song(s) on disk now; the rest arrive as acquire fetches them" in caplog.text

    start_watching(sync_run).round(after=0)

    server = sync_run.server
    assert sorted(stored.name for stored in server.playlists.values()) == [
        "Jazz",
        "Late Night",
        "Road Trip",
    ]
    assert list(imports.noted(noted)) == []
    assert "jazz: created from its import with all 2 of its song(s)" in caplog.text
    assert (
        "road-trip: created from its import with 1 of its 2 song(s), the ones on disk now; "
        "the rest arrive as acquire fetches them"
    ) in caplog.text


def test_acquire_watch_sees_the_import_commit_and_starts_a_run(
    sync_run: SyncRun, archive: Path
) -> None:
    """The watch's own loop: it looks, the import lands, and its next look starts a run."""
    stop = threading.Event()
    runs: list[str] = []
    imported: list[bool] = []

    def import_once() -> None:
        if not imported:
            imported.append(True)
            assert importing(sync_run, archive) == EXIT_OK

    def fetch() -> None:
        runs.append(git(sync_run.root, "log", "-1", "--format=%s"))
        stop.set()

    watch = Watch(
        Checkout(sync_run.manifests),
        fetch,
        settle=0,
        each_look=import_once,
        marker=sync_run.root / pause.MARKER,
    )
    assert watch.run(stop, interval=0.01) is None

    assert runs == ["snapshot: import 3 playlists from export.zip"]


def test_a_requested_row_still_goes_before_the_imported_backlog(
    sync_run: SyncRun, archive: Path, acquire_run: AcquireRun
) -> None:
    """The import adds a backlog; it never moves a phone request behind it."""
    request = requested(0, "SkeeYee", "SkeeYeeVid4", "2026-11-21T09:00:00Z")
    sync_run.commit_manifest("asked", Manifest("asked", None, None, None, (request,)))
    assert importing(sync_run, archive) == EXIT_OK

    assert acquire_run("--download", "--manifest-dir", str(sync_run.manifests)) == EXIT_OK

    fetches = [argv for argv in acquire_run.tools.calls if argv[0] in ("spotdl", "yt-dlp")]
    assert fetches[0][-1].endswith("SkeeYeeVid4")
    assert len(fetches) > 1, "the imported rows were attempted after it"


# --- Scenario: the import init names reaches Navidrome and acquire (#149) -------


@pytest.mark.parametrize("fresh", [False, True], ids=["stocked library", "fresh install"])
def test_the_import_init_names_run_as_written_reaches_navidrome_and_acquire(
    sync_run: SyncRun, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fresh: bool
) -> None:
    """init's own command, with only the zip filled in: every other path is the home's.

    A fresh install has downloaded nothing, so Navidrome lists no songs at all.
    """
    if fresh:
        sync_run.server.songs.clear()
    monkeypatch.setenv(home.LIBRARY_ROOT_VARIABLE, str(sync_run.library))
    watched = replace(sync_run, state_dir=home.path(home.SYNC_STATE))
    archive = zipped(tmp_path, {"Road_Trip": PLAYLISTS["Road_Trip"], "Jazz": PLAYLISTS["Jazz"]})
    command = shlex.split(init_cli.IMPORT_FROM_CSV.replace("<exportify.zip>", str(archive)))
    assert command[0] == "deadwax"
    # Compose order: the acquire container waits for a manifest, and the import
    # has committed it by the time the watch starts.
    assert main(command[1:]) == EXIT_OK
    stop = threading.Event()
    runs: list[str] = []
    looks: list[None] = []

    def give_up() -> None:
        looks.append(None)
        if len(looks) > LOOKS_BEFORE_GIVING_UP:
            stop.set()

    def fetch() -> None:
        runs.append(git(sync_run.root, "log", "-1", "--format=%s"))
        stop.set()

    watch = Watch(
        Checkout(sync_run.manifests),
        fetch,
        settle=0,
        each_look=give_up,
        marker=sync_run.root / pause.MARKER,
    )
    assert watch.run(stop, interval=0.01) is None

    assert runs == ["snapshot: import 2 playlists from export.zip"]
    assert git(sync_run.root, "status", "--porcelain", "--", "manifests") == ""
    start_watching(watched).round(after=0)
    assert sorted(stored.name for stored in sync_run.server.playlists.values()) == [
        "Jazz",
        "Road Trip",
    ]


def test_a_fresh_install_waits_for_its_first_download_without_an_error(
    sync_run: SyncRun, archive: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """The rounds after an imported playlist is made empty are waiting, not failing."""
    sync_run.server.songs.clear()
    assert importing(sync_run, archive) == EXIT_OK
    watching = start_watching(sync_run)
    watching.round(after=0)
    assert sync_run.server.find("deadwax:jazz").entries == []
    caplog.clear()

    watching.round(after=FULL_CHECK_SECONDS)
    watching.round(after=FULL_CHECK_SECONDS)

    assert not [record for record in caplog.records if record.levelno >= logging.ERROR]
    assert "not in the playlist" in caplog.text
    assert git(sync_run.root, "status", "--porcelain", "--", "manifests") == ""


def test_a_synced_playlist_is_never_emptied_by_a_listing_of_no_songs(
    sync_run: SyncRun, archive: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Creating on an empty listing (#149) leaves the refusal for a playlist that exists."""
    assert importing(sync_run, archive) == EXIT_OK
    start_watching(sync_run).round(after=0)
    before = {stored.name: list(stored.entries) for stored in sync_run.server.playlists.values()}
    assert before["Jazz"], "the stocked library filled it"
    # The playlist is still served, as a real server's is; only the listing is empty.
    sync_run.server.unlisted.update(sync_run.server.songs)
    caplog.clear()

    assert sync_run("jazz") == EXIT_FAILURE

    assert "Navidrome listed no songs at all" in caplog.text

    after = {stored.name: list(stored.entries) for stored in sync_run.server.playlists.values()}
    assert after == before
    assert git(sync_run.root, "status", "--porcelain", "--", "manifests") == ""


# --- Scenario: an existing manifest is never overwritten by an import ----------


def test_an_existing_manifest_is_kept_byte_identical_and_named(
    sync_run: SyncRun, archive: Path, caplog: pytest.LogCaptureFixture
) -> None:
    existing = sync_run.commit_manifest("road-trip", Manifest("road trip", None, None, None, ()))
    held = existing.read_bytes()

    assert importing(sync_run, archive) == EXIT_OK

    assert existing.read_bytes() == held
    assert f"skipped Road Trip: {existing} already exists" in caplog.text
    assert committed_files(sync_run) == ["manifests/jazz.json", "manifests/late-night.json"]
    assert sync_run.commits()[0] == "snapshot: import 2 playlists from export.zip"
    assert sorted(imports.noted(imports.directory_in(sync_run.state_dir))) == [
        "jazz",
        "late-night",
    ]


def test_a_manifest_deleted_but_not_committed_is_not_written_over(
    sync_run: SyncRun, archive: Path
) -> None:
    """Git still knows it: an import commit would publish the owner's half-done change."""
    existing = sync_run.commit_manifest("jazz", Manifest("jazz", None, None, None, ()))
    existing.unlink()

    assert importing(sync_run, archive) == EXIT_OK

    assert not existing.exists()
    assert "manifests/jazz.json" not in committed_files(sync_run)


def test_nothing_new_makes_no_commit(sync_run: SyncRun, archive: Path) -> None:
    assert importing(sync_run, archive) == EXIT_OK
    head = git(sync_run.root, "rev-parse", "HEAD")

    assert importing(sync_run, archive) == EXIT_OK

    assert git(sync_run.root, "rev-parse", "HEAD") == head


def test_a_manifest_that_cannot_be_placed_leaves_none_placed(
    sync_run: SyncRun, archive: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A full disk on the second manifest: the first is taken back, nothing committed."""
    copy = shutil.copyfile
    copied: list[str] = []

    def filling_up(source: str, target: str) -> str:
        if copied:
            Path(target).write_bytes(b"{")
            raise OSError(errno.ENOSPC, "No space left on device")
        copied.append(target)
        return copy(source, target)

    monkeypatch.setattr(shutil, "copyfile", filling_up)
    head = git(sync_run.root, "rev-parse", "HEAD")

    assert importing(sync_run, archive) == EXIT_FAILURE

    assert sorted(sync_run.manifests.iterdir()) == []
    assert git(sync_run.root, "rev-parse", "HEAD") == head
    assert list(imports.noted(imports.directory_in(sync_run.state_dir))) == []


def test_a_checkout_off_the_default_branch_commits_nothing_and_writes_nothing(
    sync_run: SyncRun, archive: Path
) -> None:
    git(sync_run.root, "switch", "--quiet", "-c", "feature")

    assert importing(sync_run, archive) == EXIT_FAILURE

    assert sorted(sync_run.manifests.glob("*.json")) == []
    assert list(imports.noted(imports.directory_in(sync_run.state_dir))) == []


def test_commit_without_an_import_is_refused(sync_run: SyncRun) -> None:
    assert main(["snapshot", "--manifest-dir", str(sync_run.manifests), "--commit"]) == (
        EXIT_FAILURE
    )


# --- Scenario: the forecast sets expectations ----------------------------------


def test_the_forecast_states_the_songs_to_fetch_and_days(
    sync_run: SyncRun, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    unique = [f"GBZZZ26{number:05d}" for number in range(2400)]
    archive = zipped(tmp_path, {"Everything": unique[:1500], "More": unique[1500:]})

    assert importing(sync_run, archive) == EXIT_OK

    said = next(r.getMessage() for r in caplog.records if "unique song(s)" in r.getMessage())
    assert "2400 unique song(s): 0 already in the library and 2400 to fetch" in said
    assert f"one video every {SECONDS_BETWEEN_VIDEO_FETCHES:g} seconds" in said
    assert "the whole backlog is at least 0.7 days" in said
    assert (
        f"acquire --watch fetches them all, {DEFAULT_TRACK_LIMIT} a run (its --limit), starting "
        "at this commit and going straight on to the next run until none are left or a run gets no "
        "further"
    ) in said, "a backlog past the cap drains on its own (#147), and is said to"
    assert "'deadwax acquire --resume'" in said, "a refusal pauses the drain, and says so"
    assert "selection.txt" in said


def test_a_backlog_within_the_cap_is_fetched_in_one_run(
    sync_run: SyncRun, archive: Path, caplog: pytest.LogCaptureFixture
) -> None:
    assert importing(sync_run, archive) == EXIT_OK

    assert "acquire --watch fetches them in one run, started by this commit" in caplog.text
    assert "going straight on to the next run" not in caplog.text


def test_a_backlog_already_waiting_is_counted_with_a_small_import(
    sync_run: SyncRun, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """The watch's run on the new commit spends its cap on the older backlog first."""
    first = tmp_path / "first"
    first.mkdir()
    backlog = [f"GBYYY26{number:05d}" for number in range(120)]
    assert importing(sync_run, zipped(first, {"Backlog": backlog})) == EXIT_OK
    caplog.clear()

    later = [f"GBWWW26{number:05d}" for number in range(3)]
    assert importing(sync_run, zipped(tmp_path, {"Zz_Later": later})) == EXIT_OK

    said = next(r.getMessage() for r in caplog.records if "unique song(s)" in r.getMessage())
    assert "3 unique song(s): 0 already in the library and 3 to fetch" in said
    assert "the other manifests are still waiting for, 123 are to fetch in all" in said
    assert "fetches them in one run" not in said
    assert f"fetches them all, {DEFAULT_TRACK_LIMIT} a run" in said


def test_the_forecast_counts_a_song_on_disk_once_and_as_present(
    sync_run: SyncRun, archive: Path
) -> None:
    assert importing(sync_run, archive) == EXIT_OK
    paths = [manifest.path_for(sync_run.manifests, stem) for stem in STEMS]

    found = forecast.forecast(paths, sync_run.library)

    assert (found.songs, found.present, found.fetches) == (4, 3, 1)
    assert [(entry.stem, entry.songs, entry.present) for entry in found.playlists] == [
        ("jazz", 2, 2),
        ("late-night", 1, 1),
        ("road-trip", 2, 1),
    ]


@pytest.mark.parametrize(
    ("fetches", "said"),
    [(1, "24 seconds"), (3, "1 minute(s)"), (2400, "0.7 days (17 hours)"), (20000, "5.8 days")],
)
def test_a_duration_is_given_in_days(fetches: int, said: str) -> None:
    found = forecast.Forecast((), fetches, 0, fetches)

    assert forecast.duration(found.seconds) == said


# --- Scenario: the lock is respected -------------------------------------------


def test_an_import_waits_for_the_lock_and_commits_on_a_fresh_read(
    sync_run: SyncRun, archive: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Sync holds the lock and commits road-trip meanwhile: the import keeps it."""
    caplog.set_level(logging.INFO)
    repository = Repository.for_home(sync_run.root)
    holding = threading.Event()
    release = threading.Event()

    def sync_holding_the_lock() -> None:
        with repository.lock():
            holding.set()
            release.wait(timeout=10)
            sync_run.commit_manifest("road-trip", Manifest("road trip", None, None, None, ()))

    holder = threading.Thread(target=sync_holding_the_lock)
    holder.start()
    assert holding.wait(timeout=10)
    result: list[int] = []
    importer = threading.Thread(target=lambda: result.append(importing(sync_run, archive)))
    importer.start()
    importer.join(timeout=0.5)
    assert importer.is_alive(), "the import waits while the lock is held"
    assert not manifest.path_for(sync_run.manifests, "jazz").exists()

    release.set()
    holder.join(timeout=10)
    importer.join(timeout=10)

    assert result == [EXIT_OK]
    assert sync_run.commits()[:2] == [
        "snapshot: import 2 playlists from export.zip",
        "add road-trip",
    ]
    assert manifest.read(manifest.path_for(sync_run.manifests, "road-trip")).tracks == ()
