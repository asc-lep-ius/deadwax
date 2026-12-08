"""The scenarios #7 was specified in, exercised end to end through the CLI.

Every one of them runs against a synthetic library tree and a matching manifest,
because that is the whole of what rendering needs. No process, no socket, no
clock: if a test in here could fail because something upstream was down, the
module boundary the milestone is built on would already be broken.
"""

from __future__ import annotations

import json
import os
from dataclasses import replace
from typing import TYPE_CHECKING

import pytest
from conftest import LAYLA_ISRC, SMOKESTACK_ISRC, TOMORROW_ISRC, RenderRun

from deadwax.command import EXIT_FAILURE, EXIT_OK
from deadwax.library import identity
from deadwax.render import runner
from deadwax.snapshot import manifest
from deadwax.snapshot.manifest import Manifest, Track

if TYPE_CHECKING:
    from pathlib import Path

SMOKESTACK_FILE = "Howlin' Wolf/Moanin' in the Moonlight/Smokestack Lightning [USMC15746289].opus"
TOMORROW_FILE = "The Beatles/Revolver/Tomorrow Never Knows [GBAYE0601498].opus"
LAYLA_FILE = "Derek and the Dominos/Layla/Layla [USSM18700123].opus"


def track(
    position: int,
    isrc: str | None,
    title: str,
    *,
    artists: tuple[str, ...] = ("Howlin' Wolf",),
    duration_ms: int | None = 191_000,
) -> Track:
    return Track(
        position=position,
        isrc=isrc,
        spotify_id="0eGsygTp906u18L0Oimnem",
        title=title,
        artists=artists,
        album="Moanin' in the Moonlight",
        album_artist=artists[0],
        duration_ms=duration_ms,
        added_at="2024-03-01T18:22:41Z",
    )


def isrcs_of(entries: list[str]) -> list[str]:
    """The ISRC each entry's filename carries. Identity, read back out of a path."""
    return [entry.partition("[")[2].partition("]")[0] for entry in entries]


def given_manifest(run: RenderRun, stem: str, *tracks: Track, name: str | None = None) -> Path:
    path = run.manifests / f"{stem}.json"
    manifest.write(path, Manifest(name or stem, "spotify-id", "listener", "snap", tracks))
    return path


#: A lone surrogate survives json.dumps' \uXXXX escaping, so it reaches disk as
#: ASCII and comes back out of json.loads as a str. A hand-edited manifest can
#: really carry one, and UTF-8 cannot encode it on the way back out.
UNENCODABLE_NAME = "Late \ud800 Night"


def given_unwritable_manifest(run: RenderRun, stem: str, *tracks: Track) -> Path:
    """A manifest that reads cleanly and cannot be written back out.

    Written normally and then patched, because a name like this is precisely
    what ``manifest.write`` refuses to put on disk.
    """
    path = given_manifest(run, stem, *tracks)
    document = json.loads(path.read_text(encoding="utf-8"))
    document["playlist"]["name"] = UNENCODABLE_NAME
    path.write_text(json.dumps(document), encoding="utf-8")
    return path


def given_three_tracks(run: RenderRun) -> tuple[Path, ...]:
    """A manifest of three tracks, all three of them in the library."""
    given_manifest(
        run,
        "late-night",
        track(0, SMOKESTACK_ISRC, "Smokestack Lightning"),
        track(1, TOMORROW_ISRC, "Tomorrow Never Knows", artists=("The Beatles",)),
        track(2, LAYLA_ISRC, "Layla", artists=("Derek and the Dominos",)),
        name="Late Night",
    )
    return tuple(
        run.given_library_file(relative)
        for relative in (SMOKESTACK_FILE, TOMORROW_FILE, LAYLA_FILE)
    )


def test_a_playlist_renders_in_manifest_order(render_run: RenderRun) -> None:
    """Three tracks, all present, in the order the manifest puts them in."""
    given_three_tracks(render_run)

    assert render_run() == EXIT_OK
    assert render_run.path("late-night").is_file()
    entries = render_run.entries("late-night")
    assert isrcs_of(entries) == [SMOKESTACK_ISRC, TOMORROW_ISRC, LAYLA_ISRC]


def test_the_entry_count_is_the_manifest_track_count(render_run: RenderRun) -> None:
    """What Navidrome imports is the entry count, and it has to be the track count.

    An imported-but-empty playlist is the known failure here and it looks like
    success from the server's side, so the count is asserted on rather than the
    file merely existing.
    """
    given_three_tracks(render_run)

    assert render_run() == EXIT_OK
    assert len(render_run.entries("late-night")) == 3


def test_every_entry_resolves_from_the_playlist_file(render_run: RenderRun) -> None:
    """Navidrome joins an entry onto the playlist's own directory. So does this."""
    files = given_three_tracks(render_run)
    render_run()

    entries = render_run.entries("late-night")
    assert entries[0] == f"../{SMOKESTACK_FILE}"
    resolved = [(render_run.playlists / entry).resolve() for entry in entries]
    assert resolved == [path.resolve() for path in files]


def test_no_absolute_path_appears_anywhere_in_the_file(render_run: RenderRun) -> None:
    """Including in the header: an absolute path here imports zero tracks, silently."""
    given_three_tracks(render_run)
    render_run()

    text = render_run.rendered("late-night")
    assert str(render_run.library) not in text
    assert not any(line.startswith("/") for line in text.splitlines())


def test_the_header_names_the_manifest_to_edit_instead(render_run: RenderRun) -> None:
    """The mitigation for hand-editing a build artifact is knowing where to edit."""
    given_three_tracks(render_run)
    render_run()

    text = render_run.rendered("late-night")
    assert text.startswith("#EXTM3U\n")
    assert "#PLAYLIST:Late Night" in text
    assert "late-night.json" in text


def test_a_track_that_was_never_acquired_is_omitted_and_named(
    render_run: RenderRun, caplog: pytest.LogCaptureFixture
) -> None:
    """It leaves the playlist, it does not leave the manifest, and it is reported."""
    path = given_manifest(
        render_run,
        "late-night",
        track(0, SMOKESTACK_ISRC, "Smokestack Lightning"),
        track(1, TOMORROW_ISRC, "Tomorrow Never Knows", artists=("The Beatles",)),
    )
    render_run.given_library_file(SMOKESTACK_FILE)
    before = path.read_bytes()

    assert render_run() == EXIT_OK
    assert render_run.entries("late-night") == [f"../{SMOKESTACK_FILE}"]
    assert "Tomorrow Never Knows" in caplog.text
    assert TOMORROW_ISRC in caplog.text
    assert path.read_bytes() == before


def test_a_track_with_no_isrc_is_rendered_from_its_derived_key(
    render_run: RenderRun,
) -> None:
    """A recording nobody issued an ISRC for still reaches the playlist it is in.

    The headline of the second identity tier, seen from the end of the pipeline:
    acquired, on disk, and *in the playlist* rather than in the library and
    unreachable.
    """
    local = track(1, None, "Something Spotify Never Named")
    key = identity.key_for(local)
    assert key is not None
    given_manifest(
        render_run, "late-night", track(0, SMOKESTACK_ISRC, "Smokestack Lightning"), local
    )
    render_run.given_library_file(SMOKESTACK_FILE)
    render_run.given_library_file(f"Howlin' Wolf/Singles/Something [{key}].opus")

    assert render_run() == EXIT_OK

    assert len(render_run.entries("late-night")) == 2


def test_a_track_with_nothing_to_identify_it_is_omitted_for_its_own_reason(
    render_run: RenderRun, caplog: pytest.LogCaptureFixture
) -> None:
    """Unacquired and unidentifiable are different problems with different fixes."""
    given_manifest(
        render_run,
        "late-night",
        track(0, SMOKESTACK_ISRC, "Smokestack Lightning"),
        replace(track(1, None, ""), artists=()),
    )
    render_run.given_library_file(SMOKESTACK_FILE)

    assert render_run() == EXIT_OK
    assert len(render_run.entries("late-night")) == 1
    assert "no ISRC, title or artist" in caplog.text


def test_renaming_a_file_does_not_break_the_playlist(render_run: RenderRun) -> None:
    """The headline claim: the playlist is identities, the path is an output."""
    given_three_tracks(render_run)
    render_run()
    before = render_run.entries("late-night")

    renamed = render_run.library / SMOKESTACK_FILE
    moved = renamed.with_name(f"Smokestack Lightnin' (1956) [{SMOKESTACK_ISRC}].opus")
    renamed.rename(moved)

    assert render_run() == EXIT_OK
    after = render_run.entries("late-night")
    assert after != before
    assert after[0] == f"../{moved.relative_to(render_run.library).as_posix()}"
    assert isrcs_of(after) == isrcs_of(before)


def test_a_second_render_changes_nothing_at_all(
    render_run: RenderRun, caplog: pytest.LogCaptureFixture
) -> None:
    """Byte-identical, and not rewritten: a moved mtime is a re-import asked for."""
    given_three_tracks(render_run)
    render_run()
    first = render_run.path("late-night").read_bytes()
    stamp = render_run.path("late-night").stat().st_mtime_ns
    caplog.clear()

    assert render_run() == EXIT_OK
    assert render_run.path("late-night").read_bytes() == first
    assert render_run.path("late-night").stat().st_mtime_ns == stamp
    assert "(unchanged)" in caplog.text


def test_deleting_every_playlist_costs_one_command(render_run: RenderRun) -> None:
    """The reversibility claim, checked rather than asserted in a README."""
    given_three_tracks(render_run)
    render_run()
    first = render_run.path("late-night").read_bytes()
    render_run.path("late-night").unlink()

    assert render_run() == EXIT_OK
    assert render_run.path("late-night").read_bytes() == first


def test_a_playlist_with_nothing_in_the_library_says_so_loudly(
    render_run: RenderRun, caplog: pytest.LogCaptureFixture
) -> None:
    """An empty import is the failure that looks like success. It has to be noisy."""
    given_manifest(render_run, "late-night", track(0, SMOKESTACK_ISRC, "Smokestack Lightning"))

    assert render_run() == EXIT_OK
    assert render_run.entries("late-night") == []
    assert "no entries at all" in caplog.text


def test_an_unreadable_manifest_does_not_cost_the_others(
    render_run: RenderRun, caplog: pytest.LogCaptureFixture
) -> None:
    """There is no shared upstream here, so one bad file is one bad file."""
    given_three_tracks(render_run)
    (render_run.manifests / "broken.json").write_text("{not json", encoding="utf-8")

    assert render_run() == EXIT_FAILURE
    assert len(render_run.entries("late-night")) == 3
    assert "broken.json" in caplog.text


def test_naming_one_manifest_renders_only_that_one(render_run: RenderRun) -> None:
    given_three_tracks(render_run)
    given_manifest(render_run, "odds-and-ends", track(0, SMOKESTACK_ISRC, "Smokestack Lightning"))

    assert render_run(str(render_run.manifests / "odds-and-ends.json")) == EXIT_OK
    assert render_run.path("odds-and-ends").is_file()
    assert not render_run.path("late-night").exists()


def test_no_manifests_at_all_is_reported_rather_than_a_silent_success(
    render_run: RenderRun, caplog: pytest.LogCaptureFixture
) -> None:
    assert render_run() == EXIT_FAILURE
    assert "no manifests" in caplog.text


def test_the_playlist_is_readable_by_whoever_scans_the_library(render_run: RenderRun) -> None:
    """Navidrome reads this as another user, in a container. 0600 imports nothing.

    Rendered under a strict umask on purpose. Under the 022 every machine here
    happens to run, a plain open() already produces 0644 and this test would
    pass with the chmod deleted.
    """
    given_three_tracks(render_run)
    previous = os.umask(0o077)
    try:
        render_run()
    finally:
        os.umask(previous)

    assert render_run.path("late-night").stat().st_mode & 0o777 == runner.PLAYLIST_MODE
    # One level up, and just as invisible: a 0644 playlist inside a 0700
    # directory is a playlist the server cannot reach either.
    assert render_run.playlists.stat().st_mode & 0o777 == runner.PLAYLISTS_DIR_MODE


def test_a_manifest_that_cannot_be_written_is_reported_not_raised(
    render_run: RenderRun, caplog: pytest.LogCaptureFixture
) -> None:
    """UnicodeEncodeError is a ValueError, and a narrow except OSError misses it.

    The same bug snapshot fixed in #4. One unwritable manifest must cost that
    manifest and nothing else — not a traceback, and not the manifests queued
    behind it.
    """
    given_unwritable_manifest(
        render_run, "a-broken", track(0, SMOKESTACK_ISRC, "Smokestack Lightning")
    )
    given_three_tracks(render_run)

    assert render_run() == EXIT_FAILURE
    assert "a-broken.json" in caplog.text
    assert len(render_run.entries("late-night")) == 3
    assert not render_run.path("a-broken").exists()


def test_a_playlist_that_was_not_written_reports_no_omissions(
    render_run: RenderRun, caplog: pytest.LogCaptureFixture
) -> None:
    """Naming what a playlist left out describes a playlist. There is not one."""
    given_unwritable_manifest(render_run, "broken", track(0, TOMORROW_ISRC, "Tomorrow Never Knows"))

    assert render_run() == EXIT_FAILURE
    assert "not in the rendered playlist" not in caplog.text
    # The encode happens before anything is opened, so a run with nothing else
    # to do leaves no directory behind either.
    assert not render_run.playlists.exists()


def test_a_playlist_rewritten_with_crlf_is_put_back(render_run: RenderRun) -> None:
    """Unchanged is a claim about bytes. Decoded text calls a CRLF file identical."""
    given_three_tracks(render_run)
    render_run()
    original = render_run.path("late-night").read_bytes()
    render_run.path("late-night").write_bytes(original.replace(b"\n", b"\r\n"))

    assert render_run() == EXIT_OK
    assert render_run.path("late-night").read_bytes() == original


def test_two_manifests_with_one_filename_do_not_overwrite_each_other(
    render_run: RenderRun, caplog: pytest.LogCaptureFixture
) -> None:
    """One playlist on disk and no sign the other was asked for is how one goes missing."""
    given_three_tracks(render_run)
    elsewhere = render_run.manifests / "elsewhere"
    manifest.write(
        elsewhere / "late-night.json",
        Manifest("Elsewhere", None, None, None, (track(0, SMOKESTACK_ISRC, "Smokestack"),)),
    )

    exit_code = render_run(
        str(render_run.manifests / "late-night.json"), str(elsewhere / "late-night.json")
    )

    assert exit_code == EXIT_FAILURE
    assert len(render_run.entries("late-night")) == 3
    assert "Rename one of the two manifests" in caplog.text


def test_naming_one_manifest_twice_is_not_a_collision(render_run: RenderRun) -> None:
    """A repeated argument is a repeated argument, not two playlists fighting."""
    given_three_tracks(render_run)
    named = str(render_run.manifests / "late-night.json")

    assert render_run(named, named) == EXIT_OK
    assert len(render_run.entries("late-night")) == 3


def test_a_write_that_fails_leaves_nothing_behind(render_run: RenderRun) -> None:
    """A hidden temporary in a directory a server scans is litter somebody inherits."""
    target = render_run.path("late-night")
    # A directory where the playlist goes: os.replace onto one cannot succeed,
    # which is the cheapest way to fail the rename rather than the write.
    target.mkdir(parents=True)

    with pytest.raises(OSError):
        runner.save(target, "#EXTM3U\n")

    assert list(render_run.playlists.glob(".*")) == []


def test_a_playlists_directory_that_already_exists_keeps_its_mode(render_run: RenderRun) -> None:
    """Somebody who locked this directory down meant it.

    The mode is deadwax's business only for the directory it creates itself;
    anything else on the media disk belongs to whoever set it that way.
    """
    given_three_tracks(render_run)
    render_run.playlists.mkdir(parents=True)
    render_run.playlists.chmod(0o700)

    assert render_run() == EXIT_OK
    assert render_run.playlists.stat().st_mode & 0o777 == 0o700
    assert len(render_run.entries("late-night")) == 3
