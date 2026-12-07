"""``deadwax doctor``: each check against a faked world, and the issue's scenarios (#131).

The world is ``tests/doctor_world.py``'s; the Tailscale checks (#145) are in
``tests/test_doctor_tailscale.py``.
"""

from __future__ import annotations

import argparse
import json
import os
import socket
import stat
import threading
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from doctor_world import (
    NOW,
    ONLY_PHONE_AND_DOWNLOAD,
    PASSWORD,
    TAILSCALE_READS,
    TOKEN,
    World,
    free_port,
    git,
)

from deadwax import container, features, home
from deadwax.acquire import pause
from deadwax.cli import main
from deadwax.doctor import checks
from deadwax.doctor import cli as doctor_cli
from deadwax.doctor.checks import Level
from deadwax.request import cli as request_cli

if TYPE_CHECKING:
    from collections.abc import Mapping


def test_a_healthy_recommended_setup_is_all_ok(
    world: World, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    world.install(monkeypatch)

    code = main(["doctor"])

    lines = [line for line in capsys.readouterr().out.splitlines() if line and "ok," not in line]
    assert code == 0
    assert lines
    assert all(line.startswith("ok ") for line in lines), lines
    checked = {finding.check for finding in world.findings()}
    assert {"request --serve", "Navidrome", "yt-dlp", "data repo"} <= checked


def test_a_world_readable_env_file_fails_with_its_fix(
    world: World, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    world.env_file.chmod(0o644)
    world.install(monkeypatch)

    code = main(["doctor"])

    failed = [line for line in capsys.readouterr().out.splitlines() if line.startswith("fail")]
    assert code == 1
    assert len(failed) == 1
    assert "secrets/.env" in failed[0]
    assert "chmod 600" in failed[0]


def test_disabled_features_are_not_checked(world: World) -> None:
    world.missing_tools = {"pandoc"}

    rendered = doctor_cli.render(world.findings())

    assert "pandoc" not in rendered
    world.switch_off("[features]\n")
    assert "pandoc" in doctor_cli.render(world.findings())


def test_a_file_leaving_deezer_out_lists_it_off(world: World) -> None:
    """The owner's deployment before #160's deploy step: every switch but deezer."""
    world.switch_off(
        "[features]\nphone = true\ndownload = true\nspotify-api = true\n"
        "books = true\nversions = true\n"
    )

    rendered = doctor_cli.render(world.findings())

    assert (
        "core        switches: on: phone, download, spotify-api, books, versions, lyrics, radio; "
        "off: deezer" in rendered
    )


def test_radio_on_says_it_builds_no_playlist_yet(world: World) -> None:
    """#247's pre-mortem: init turns radio on, and nothing named radio- appears."""
    rendered = doctor_cli.render(world.findings())

    assert "'deadwax radio --once' builds their radio- playlists, and nothing runs" in rendered
    assert "no record of plays at" in rendered
    plays = world.home / "cache" / "sync" / "plays" / "listening.json"
    plays.parent.mkdir(parents=True)
    plays.write_text("{}")
    assert f"it reads the plays in {plays}" in doctor_cli.render(world.findings())
    world.switch_off("[features]\nradio = false\n")
    assert "radio- playlist" not in doctor_cli.render(world.findings())


@pytest.mark.parametrize(
    ("value", "level", "said"),
    [
        (None, Level.OK, "RADIO_PUBLIC=no: the radio playlists are not public"),
        ("no", Level.OK, "RADIO_PUBLIC=no: the radio playlists are not public"),
        ("yes", Level.OK, "RADIO_PUBLIC=yes: the radio playlists are public"),
        ("true", Level.FAIL, "RADIO_PUBLIC='true' is neither yes nor no"),
    ],
)
def test_doctor_reports_the_radio_public_switch(
    world: World, value: str | None, level: Level, said: str
) -> None:
    """#282's misuse case: a switch left on, or a value read as neither, is reported."""
    if value is not None:
        world.env(RADIO_PUBLIC=value)

    finding = world.finding("public")

    assert (finding.feature, finding.level) == ("radio", level)
    assert said in finding.detail
    if level is Level.FAIL:
        assert str(world.env_file) in finding.fix


def test_deezer_switched_on_is_listed_on(world: World) -> None:
    world.switch_off("[features]\ndeezer = true\n")

    rendered = doctor_cli.render(world.findings())

    on = "phone, download, spotify-api, books, versions, deezer, lyrics, radio"
    assert f"on: {on}; off: none" in rendered


def test_doctor_does_not_touch_upstreams(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """Every feature on; the only sockets opened are to loopback, the only tools asked their
    version, and the request server's MusicBrainz, Deezer and yt-dlp are :class:`Forbidden`."""
    world.switch_off("[features]\n")
    connect = socket.create_connection

    def loopback_only(address: tuple[str, int], *args: Any, **kwargs: Any) -> socket.socket:
        assert address[0] == "127.0.0.1", f"doctor connected to {address}"
        return connect(address, *args, **kwargs)

    monkeypatch.setattr(socket, "create_connection", loopback_only)

    findings = world.findings()

    assert {finding.feature for finding in findings} >= {"phone", "download", "books"}
    asked = {("yt-dlp", "--version"), ("tesseract", "--list-langs"), *TAILSCALE_READS}
    assert set(world.tools.calls) <= asked
    navidrome_calls = [call for call in world.navidrome.calls if call != "auth/login"]
    assert navidrome_calls == ["getMusicFolders"]


def test_doctor_writes_nothing(world: World) -> None:
    world.switch_off("[features]\n")
    pause.write(world.home / pause.MARKER, pause.Pause("YouTube asked to sign in", NOW.isoformat()))
    before = _tree(world.home)
    _read_only(world.home)
    try:
        world.findings()
        doctor_cli.render_json(world.findings())
    finally:
        _writable(world.home)

    assert _tree(world.home) == before


def test_no_value_is_ever_printed(world: World) -> None:
    world.switch_off("[features]\n")
    world.env(REQUEST_TOKEN="x" * 43)  # the server then refuses it: a fail line, still no value
    findings = world.findings()

    for text in (doctor_cli.render(findings), doctor_cli.render_json(findings)):
        assert PASSWORD not in text
        assert "x" * 43 not in text
        assert TOKEN not in text


def test_json_prints_the_same_results(world: World) -> None:
    findings = world.findings()

    document = json.loads(doctor_cli.render_json(findings))

    assert document["failed"] is False
    assert [(c["feature"], c["check"], c["level"]) for c in document["checks"]] == [
        (f.feature, f.check, str(f.level)) for f in findings
    ]


def test_json_through_the_shell(
    world: World, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    world.env_file.chmod(0o640)
    world.install(monkeypatch)

    assert main(["doctor", "--json"]) == 1
    assert json.loads(capsys.readouterr().out)["failed"] is True


# The data repo -------------------------------------------------------------


def test_a_home_that_is_no_repo_fails(world: World, tmp_path: Path) -> None:
    other = tmp_path / "elsewhere"
    other.mkdir()
    probe = replace(world.probe(), home=other)

    [found] = checks.data_repo(probe)

    assert found.level == Level.FAIL
    assert "deadwax init" in found.fix
    assert not (other / ".git").exists()


def test_a_home_on_the_wrong_branch_fails(world: World) -> None:
    git(world.home, "switch", "--quiet", "-c", "feature")

    found = world.finding("data repo")

    assert found.level == Level.FAIL
    assert "default branch" in found.fix


def test_a_remote_warns_to_keep_it_private(world: World) -> None:
    git(world.home, "remote", "add", "origin", "https://gitlab.invalid/data.git")
    git(world.home, "update-ref", "refs/remotes/origin/main", "HEAD")
    git(world.home, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")

    found = world.finding("data repo remote")

    assert found.level == Level.WARN
    assert "listening history" in found.fix
    assert world.finding("data repo").level == Level.OK


# The env file and the variables --------------------------------------------


def test_a_missing_env_file_fails(world: World) -> None:
    world.env_file.unlink()

    found = world.finding("secrets/.env")

    assert found.level == Level.FAIL
    assert "chmod 600" in found.fix


def test_a_missing_variable_is_named_and_fails(world: World) -> None:
    world.env(REQUEST_OWNER_LOGIN="")

    [found] = [f for f in world.findings() if f.feature == "phone" and f.check == "variables"]

    assert found.level == Level.FAIL
    assert "REQUEST_OWNER_CAPABILITY or REQUEST_OWNER_LOGIN" in found.fix
    assert "REQUEST_TOKEN set" in found.detail


def test_an_enabled_feature_checks_its_own_variables(world: World) -> None:
    world.switch_off("[features]\nbooks = false\nspotify-api = false\n")

    [found] = [f for f in world.findings() if f.feature == "versions"]

    assert found.level == Level.FAIL
    assert found.detail == "ACOUSTID_API_KEY missing"


# Tools -----------------------------------------------------------------------


@pytest.mark.parametrize("tool", ["git", "ffmpeg", "yt-dlp", "deno", "spotdl"])
def test_a_missing_required_tool_fails(world: World, tool: str) -> None:
    world.missing_tools = {tool}

    found = world.finding(tool)

    assert found.level == Level.FAIL
    assert found.fix


def spotdl_deno(world: World, *, mode: int = 0o755) -> Path:
    """A deno where ``spotdl --download-deno`` leaves one, and none on PATH (#273)."""
    world.missing_tools = {"deno"}
    world.spotdl_deno.parent.mkdir(parents=True, exist_ok=True)
    world.spotdl_deno.write_text("#!/bin/sh\n")
    world.spotdl_deno.chmod(mode)
    return world.spotdl_deno


def test_spotdls_deno_off_path_passes_and_is_named(world: World) -> None:
    found_at = spotdl_deno(world)

    found = world.finding("deno")

    assert found.level == Level.OK
    assert found.detail == str(found_at)


def test_no_deno_anywhere_fails_naming_both_installs(world: World) -> None:
    world.missing_tools = {"deno"}

    found = world.finding("deno")

    assert found.level == Level.FAIL
    assert "spotdl --download-deno" in found.fix
    assert "on PATH" in found.fix


def test_a_deno_copy_nobody_may_run_is_not_counted(world: World) -> None:
    spotdl_deno(world, mode=0o644)

    assert world.finding("deno").level == Level.FAIL


def test_deno_on_path_is_named_before_spotdls_copy(world: World) -> None:
    spotdl_deno(world)
    world.missing_tools = set()

    assert world.finding("deno").detail == "/usr/bin/deno"


#: Root writes into a mode-0500 directory, so a read-only case proves nothing as root.
AS_ROOT = pytest.mark.skipif(os.geteuid() == 0, reason="root writes any directory")
IN_THE_IMAGE = {"DEADWAX_TOOLS_LOCK": "/usr/local/share/deadwax/tools.lock"}


DOWNLOADERS = ("yt-dlp", "deno", "spotdl")
FIRST_RUN_WAIT = {
    "acquire": "acquire installs it once init is done and a playlist exists",
    "request": "request installs it once init is done",
}


def only_download(world: World) -> None:
    world.switch_off(f"{ONLY_PHONE_AND_DOWNLOAD}phone = false\n")


@pytest.mark.parametrize(
    ("state", "level", "says"),
    [
        ("first run", Level.SKIPPED, FIRST_RUN_WAIT["acquire"]),
        ("failed", Level.FAIL, "acquire's start at 2026-11-21 11:00 UTC could not install"),
        pytest.param(
            "unwritable",
            Level.FAIL,
            "cache/tools cannot be written, so no service can install",
            marks=AS_ROOT,
        ),
        ("installed, not on PATH", Level.FAIL, "is not on PATH"),
    ],
)
@pytest.mark.parametrize("tool", DOWNLOADERS)
def test_in_the_image_a_missing_downloader_is_reported_by_what_its_start_left(
    world: World, tool: str, state: str, level: Level, says: str
) -> None:
    world.image_environ = dict(IN_THE_IMAGE)
    only_download(world)
    world.missing_tools = {tool}
    if state == "failed":
        world.failed("acquire", tool, "2026-11-21T11:00:00Z", "error: dns error")
    elif state == "unwritable":
        world.cache_tools.mkdir(parents=True)
        world.cache_tools.chmod(0o500)
    elif state == "installed, not on PATH":
        world.pinned(tool)
    try:
        found = world.finding(tool)
    finally:
        if world.cache_tools.exists():
            world.cache_tools.chmod(0o700)

    assert (found.feature, found.level) == ("download", level)
    assert says in found.detail
    assert "docker compose up -d" not in found.fix or state == "installed, not on PATH"


def test_a_newcomer_s_first_doctor_in_the_image_has_no_fail(world: World) -> None:
    world.image_environ = dict(IN_THE_IMAGE)
    only_download(world)
    world.missing_tools = set(DOWNLOADERS)

    findings = {finding.check: finding for finding in world.findings()}

    assert not [finding for finding in findings.values() if finding.level == Level.FAIL]
    for tool in DOWNLOADERS:
        assert findings[tool].level == Level.SKIPPED
        assert findings[tool].detail == f"not installed yet: {FIRST_RUN_WAIT['acquire']}"
        assert findings[tool].fix == "'docker compose logs acquire' shows its progress"


def test_a_failed_start_names_its_service_time_and_reason(world: World) -> None:
    world.image_environ = dict(IN_THE_IMAGE)
    only_download(world)
    world.missing_tools = {"spotdl"}
    world.failed("acquire", "spotdl", "2026-11-21T11:00:00Z", "sha256 mismatch")

    found = world.finding("spotdl")

    assert found.level == Level.FAIL
    assert found.detail == (
        "acquire's start at 2026-11-21 11:00 UTC could not install spotdl: sha256 mismatch"
    )
    assert "'docker compose logs acquire'" in found.fix


def test_records_from_two_services_are_both_named(world: World) -> None:
    world.image_environ = dict(IN_THE_IMAGE)
    world.missing_tools = {"deno"}
    world.failed("acquire", "deno", "2026-11-21T10:00:00Z", "cannot fetch it")
    world.failed("request", "deno", "2026-11-21T11:00:00Z", "sha256 mismatch")

    found = world.finding("deno")

    assert found.level == Level.FAIL
    assert "acquire's start at 2026-11-21 10:00 UTC could not install deno" in found.detail
    assert "request's start at 2026-11-21 11:00 UTC could not install deno" in found.detail
    assert "'docker compose logs acquire request'" in found.fix


def test_a_record_for_a_tool_on_path_is_not_read(world: World) -> None:
    world.image_environ = dict(IN_THE_IMAGE)
    world.failed("request", "deno", "2026-11-21T11:00:00Z", "sha256 mismatch")

    assert world.finding("deno").level == Level.OK


def test_cache_tools_nobody_can_write_fails_every_downloader(
    world: World, read_only_tools: Path
) -> None:
    world.image_environ = dict(IN_THE_IMAGE)
    only_download(world)
    world.missing_tools = set(DOWNLOADERS)

    for tool in DOWNLOADERS:
        found = world.finding(tool)
        assert found.level == Level.FAIL
        assert str(read_only_tools) in found.detail
        assert str(read_only_tools) in found.fix


def test_a_first_run_cache_tools_is_made_as_the_entrypoint_would(world: World) -> None:
    world.image_environ = dict(IN_THE_IMAGE)
    world.missing_tools = {"spotdl"}

    world.finding("spotdl")

    assert (world.cache_tools / "bin").is_dir()
    assert (world.cache_tools / ".lock").is_file()


def test_on_the_phone_a_first_run_yt_dlp_is_request_s_to_install(world: World) -> None:
    world.image_environ = dict(IN_THE_IMAGE)
    world.missing_tools = {"yt-dlp"}

    found = world.finding("yt-dlp")

    assert (found.feature, found.level) == ("phone", Level.SKIPPED)
    assert found.detail == f"not installed yet: {FIRST_RUN_WAIT['request']}"
    assert found.fix == "'docker compose logs request' shows its progress"


def test_installed_but_not_on_path_keeps_today_s_advice(world: World) -> None:
    world.image_environ = dict(IN_THE_IMAGE)
    world.missing_tools = {"spotdl"}
    world.pinned("spotdl")

    found = world.finding("spotdl")

    assert found.level == Level.FAIL
    assert "the acquire container's entrypoint installs it" in found.fix
    assert "'docker compose up -d acquire'" in found.fix


def test_outside_the_image_a_missing_yt_dlp_fails_with_the_install_by_hand(world: World) -> None:
    world.missing_tools = {"yt-dlp"}
    world.failed("acquire", "yt-dlp", "2026-11-21T11:00:00Z", "sha256 mismatch")

    found = world.finding("yt-dlp")

    assert (found.level, found.detail) == (Level.FAIL, "yt-dlp is not on PATH")
    assert found.fix == "install it with 'uv tool install yt-dlp' or pipx"


def test_an_image_told_to_install_nothing_gets_the_install_by_hand(world: World) -> None:
    world.image_environ = {**IN_THE_IMAGE, "DEADWAX_INSTALL_TOOLS": "0"}
    world.missing_tools = {"spotdl"}

    assert world.finding("spotdl").fix == "install it with 'uv tool install spotdl' or pipx"


def test_in_the_image_a_stale_yt_dlp_is_upgraded_by_a_restart(world: World) -> None:
    world.image_environ = dict(IN_THE_IMAGE)
    world.tools.ytdlp = "2026.10.01"

    found = world.finding("yt-dlp")

    assert found.level == Level.WARN
    assert "DEADWAX_UPDATE_YTDLP=1" in found.fix
    assert "'docker compose restart request'" in found.fix


def test_a_month_old_ytdlp_warns(world: World) -> None:
    world.tools.ytdlp = "2026.10.01"

    found = world.finding("yt-dlp")

    assert found.level == Level.WARN
    assert "2026.10.01 is 51 days old" in found.detail
    assert "upgrade" in found.fix


@pytest.mark.parametrize("tool", ["pandoc", "ebook-convert", "ocrmypdf", "tesseract"])
def test_a_missing_book_tool_warns_that_a_book_is_held(world: World, tool: str) -> None:
    world.switch_off("[features]\n")
    world.missing_tools = {tool}

    found = world.finding(tool)

    assert found.level == Level.WARN
    assert "held" in found.fix


def test_missing_german_ocr_data_warns(world: World) -> None:
    world.switch_off("[features]\n")
    world.tools.languages = ("eng", "osd")

    found = world.finding("tesseract")

    assert found.level == Level.WARN
    assert "tesseract-ocr-deu" in found.fix


@pytest.mark.parametrize(
    ("failures", "said"),
    [(None, "no CUDA wheels"), ({"/x/libcudnn.so.9": "no driver"}, "libcudnn.so.9: no driver")],
)
def test_cuda_unusable_warns_of_the_cpu_fallback(
    world: World, failures: Mapping[str, str] | None, said: str
) -> None:
    world.switch_off("[features]\n")
    world.cuda_failures = None if failures is None else {Path(k): v for k, v in failures.items()}

    found = world.finding("CUDA")

    assert found.level == Level.WARN
    assert said in found.detail
    assert "CPU" in found.detail


# Navidrome and the library ---------------------------------------------------


def test_a_wrong_navidrome_password_fails(world: World) -> None:
    world.env(NAVIDROME_PASSWORD="wrong")

    found = world.finding("Navidrome")

    assert found.level == Level.FAIL
    assert "NAVIDROME_PASSWORD" in found.fix


def test_a_missing_library_fails(world: World) -> None:
    world.library.rmdir()

    found = world.finding("library root")

    assert found.level == Level.FAIL
    assert "does not exist" in found.detail


def test_a_container_without_the_music_mount_skips_the_library(world: World) -> None:
    """request and narrate mount no music: the library is sync's to check (#284)."""
    world.in_container = True
    world.library.rmdir()

    found = world.finding("library root")

    assert found.level == Level.SKIPPED
    assert str(container.MUSIC_MOUNT) in found.detail
    assert found.fix == f"run where the music is mounted: {checks.SYNC_CONTAINER}"
    assert not [finding for finding in world.findings() if finding.check == "archive root"]


def test_a_container_with_the_music_mounted_fails_a_missing_library(world: World) -> None:
    world.in_container = True
    world.mounts.add(container.MUSIC_MOUNT)
    world.env(DEADWAX_LIBRARY_ROOT=str(container.LIBRARY))

    found = world.finding("library root")

    assert found.level == Level.FAIL
    assert "does not exist" in found.detail


def test_a_library_outside_the_mount_still_fails_where_the_music_is_mounted(
    world: World,
) -> None:
    """A home carried over from a bare-metal install names its old library (#284)."""
    world.in_container = True
    world.mounts.add(container.MUSIC_MOUNT)
    world.library.rmdir()

    found = world.finding("library root")

    assert found.level == Level.FAIL
    assert str(world.library) in found.detail


def test_the_command_tells_its_checks_whether_it_runs_in_a_container(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def in_a_container(*_: object) -> bool:
        return True

    monkeypatch.setattr(container, "detected", in_a_container)

    probe = doctor_cli._probe(  # pyright: ignore[reportPrivateUsage]
        argparse.Namespace(request_port=8790), features.Features(tmp_path), tmp_path / ".env"
    )

    assert probe.in_container


def test_an_archive_inside_the_library_fails(world: World) -> None:
    world.env(DEADWAX_ARCHIVE_ROOT=str(world.library / "archive"))

    found = world.finding("archive root")

    assert found.level == Level.FAIL
    assert "DEADWAX_ARCHIVE_ROOT" in found.fix


# The books, where they are mounted ------------------------------------------

BOOK_CHECKS = {"variables", "ocrmypdf", "tesseract", "pandoc", "ebook-convert", "CUDA"}
BOOK_TOOLS = {"ocrmypdf", "tesseract", "pandoc", "ebook-convert"}
#: phone, download, books, lyrics and radio: what scenario 1's owner typed into init.
WITH_BOOKS = "[features]\nspotify-api = false\nversions = false\n"


def in_sync(world: World) -> None:
    """The sync container: the music and the tailscale socket mounted, no books (#294)."""
    world.in_container = True
    world.mounts |= {container.MUSIC_MOUNT, container.TAILSCALE_SOCKET.parent}
    world.present.add(container.TAILSCALE_SOCKET)


def books_findings(world: World) -> list[checks.Finding]:
    return [finding for finding in world.findings() if finding.feature == "books"]


def test_the_sync_container_leaves_the_books_checks_to_narrate(
    world: World, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Scenario 1: books on, no folder variables and no book tools in the sync container."""
    world.switch_off(WITH_BOOKS)
    in_sync(world)
    world.missing_tools |= BOOK_TOOLS
    world.cuda_failures = None
    world.install(monkeypatch)

    code = main(["doctor"])

    out = capsys.readouterr().out
    found = books_findings(world)
    assert {finding.check for finding in found} == BOOK_CHECKS
    assert all(finding.level == Level.SKIPPED for finding in found)
    assert all(checks.NARRATE_CONTAINER in finding.fix for finding in found)
    assert str(container.BOOKS_MOUNT) in found[0].detail
    assert f"  books: pandoc: run where the books are mounted: {checks.NARRATE_CONTAINER}" in out
    assert out.rstrip().endswith("0 fail, 6 skipped")
    assert code == 0
    assert not [call for call in world.tools.calls if call[0] == "tesseract"]


def test_the_narrate_container_checks_the_books(world: World) -> None:
    world.switch_off(WITH_BOOKS)
    world.in_container = True
    world.mounts.add(container.BOOKS_MOUNT)
    world.env(DEADWAX_AUDIOBOOK_ROOT="/data/books/audiobooks")
    world.env(DEADWAX_AUDIOBOOK_INBOX="/data/books/inbox")

    found = books_findings(world)

    assert {finding.check for finding in found} == BOOK_CHECKS
    assert all(finding.level == Level.OK for finding in found)


def test_a_book_tool_missing_where_the_books_are_mounted_still_warns(world: World) -> None:
    """The pre-mortem's newcomer: narrate without pandoc must not read clean."""
    world.switch_off(WITH_BOOKS)
    world.in_container = True
    world.mounts.add(container.BOOKS_MOUNT)
    world.missing_tools.add("pandoc")

    found = world.finding("pandoc")

    assert found.level == Level.WARN
    assert "pandoc is not on PATH" in found.detail


def test_on_a_host_the_books_checks_run_without_the_mount(world: World) -> None:
    world.switch_off(WITH_BOOKS)

    found = {finding.check: finding.level for finding in books_findings(world)}

    assert found == dict.fromkeys(BOOK_CHECKS, Level.OK) | {"variables": Level.FAIL}


# The acquire pause -----------------------------------------------------------


def test_a_paused_acquire_warns_with_its_reason_and_age(world: World) -> None:
    held = pause.Pause("YouTube asked to sign in", "2026-11-20T09:00:00+00:00")
    pause.write(world.home / pause.MARKER, held)

    found = world.finding("acquire pause")

    assert found.level == Level.WARN
    assert "1 d 3 h ago: YouTube asked to sign in" in found.detail
    assert "deadwax acquire --resume" in found.fix


@pytest.mark.parametrize(
    ("lines", "level"),
    [
        ([("2026-11-19T00:00:00+00:00", False)], Level.OK),
        ([("2026-11-19T00:00:00+00:00", True)], Level.WARN),
        ([("2026-11-18T00:00:00+00:00", False), ("2026-11-20T00:00:00+00:00", False)], Level.WARN),
        ([("2026-11-01T00:00:00+00:00", True), ("2026-11-20T00:00:00+00:00", False)], Level.OK),
    ],
)
def test_resumes_in_the_last_week_are_counted(
    world: World, lines: list[tuple[str, bool]], level: Level
) -> None:
    log = world.home / pause.RESUMES
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text(
        "".join(
            json.dumps({"at": at, "reason": "r", "paused_at": at, "forced": forced}) + "\n"
            for at, forced in lines
        )
    )

    assert world.finding("acquire resumes").level == level


# The phone path --------------------------------------------------------------


def test_nothing_on_loopback_is_skipped_and_listed_again_at_the_end(world: World) -> None:
    world.port = free_port()  # the recorded serve config still forwards to the old one

    findings = world.findings()
    rendered = doctor_cli.render(findings)

    [found] = [f for f in findings if f.check == "request --serve"]
    assert found.level == Level.SKIPPED
    footer = rendered.split("Not verified here")[1]
    assert "docker compose exec request deadwax doctor" in footer
    assert all(f.level != Level.FAIL for f in findings)


def test_a_token_the_server_refuses_fails(world: World) -> None:
    world.env(REQUEST_TOKEN="y" * 43)

    found = world.finding("request --serve")

    assert found.level == Level.FAIL
    assert "refuses REQUEST_TOKEN" in found.detail


def test_no_token_fails_without_asking(world: World) -> None:
    world.env(REQUEST_TOKEN="")

    found = world.finding("request --serve")

    assert found.level == Level.FAIL
    assert "--new-token" in found.fix


def test_a_missing_musicbrainz_contact_fails(world: World) -> None:
    world.env(MUSICBRAINZ_CONTACT="")

    found = world.finding("MUSICBRAINZ_CONTACT")

    assert found.level == Level.FAIL
    assert "MUSICBRAINZ_CONTACT is unset" in found.fix


def test_a_contact_musicbrainz_would_refuse_fails(world: World) -> None:
    world.env(MUSICBRAINZ_CONTACT="nobody")

    assert world.finding("MUSICBRAINZ_CONTACT").level == Level.FAIL


def test_a_token_the_server_would_not_start_on_fails_rather_than_skips(world: World) -> None:
    world.port = free_port()
    world.env(REQUEST_TOKEN="short")

    found = world.finding("request --serve")

    assert found.level == Level.FAIL
    assert "will not start" in found.detail


def test_a_malformed_capability_fails_rather_than_skips(world: World) -> None:
    world.port = free_port()
    world.env(REQUEST_OWNER_CAPABILITY="not a capability")

    found = world.finding("request --serve")

    assert found.level == Level.FAIL
    assert "REQUEST_OWNER_CAPABILITY" in found.detail


def test_the_phone_checks_its_own_ytdlp_without_download(world: World) -> None:
    world.switch_off("[features]\ndownload = false\nbooks = false\n")
    world.missing_tools = {"yt-dlp"}

    found = world.finding("yt-dlp")

    assert (found.feature, found.level) == ("phone", Level.FAIL)


def test_a_tool_two_features_need_is_checked_once_at_the_stricter_level(world: World) -> None:
    world.missing_tools = {"fpcalc"}
    assert world.finding("fpcalc").level == Level.WARN

    world.switch_off("[features]\nbooks = false\nspotify-api = false\n")

    found = world.finding("fpcalc")
    assert (found.feature, found.level) == ("download", Level.FAIL)


def test_every_tool_a_feature_lists_is_checked(world: World) -> None:
    world.switch_off("[features]\n")
    checked = {finding.check.split()[0] for finding in world.findings()}

    listed = {tool for feature in features.FEATURES for tool in feature.tools}

    assert listed <= checked


def test_an_unreadable_env_file_fails_rather_than_crashes(
    world: World, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    if os.geteuid() == 0:
        pytest.skip("root reads every file")
    world.env_file.chmod(0o000)
    monkeypatch.setenv(home.HOME_VARIABLE, str(world.home))
    monkeypatch.setattr(doctor_cli, "_cuda", dict)
    try:
        code = main(["doctor", "--request-port", str(free_port())])
    finally:
        world.env_file.chmod(0o600)

    out = capsys.readouterr().out
    [line] = [line for line in out.splitlines() if "secrets/.env:" in line]
    assert code == 1
    assert line.startswith("fail") and "not readable by this user" in line


def test_an_unreadable_resume_log_warns_rather_than_crashes(world: World) -> None:
    (world.home / pause.RESUMES).mkdir(parents=True)

    found = world.finding("acquire resumes")

    assert found.level == Level.WARN
    assert "does not read" in found.detail


def test_a_redirect_is_not_followed(world: World) -> None:
    import http.server

    asked: list[str] = []

    class Redirecting(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            asked.append(self.path)
            self.send_response(302)
            self.send_header("Location", "http://127.0.0.1:9/elsewhere")
            self.end_headers()

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            pass

    redirecting = http.server.HTTPServer(("127.0.0.1", 0), Redirecting)
    threading.Thread(target=redirecting.serve_forever, args=(0.01,), daemon=True).start()
    try:
        world.port = world.tools.port = redirecting.server_address[1]
        found = world.finding("request --serve")
    finally:
        redirecting.shutdown()
        redirecting.server_close()

    assert found.level == Level.FAIL
    assert "HTTP 302" in found.detail
    assert asked == ["/playlists"]


def test_the_default_port_is_request_serves() -> None:
    assert doctor_cli.DEFAULT_REQUEST_PORT == request_cli.DEFAULT_PORT


# Helpers ---------------------------------------------------------------------


def _tree(root: Path) -> dict[str, tuple[bytes, int]]:
    return {
        str(path.relative_to(root)): (path.read_bytes(), path.stat().st_mtime_ns)
        for path in sorted(root.rglob("*"))
        if path.is_file()
    } | {str(path.relative_to(root)): (b"", 0) for path in root.rglob("*") if path.is_dir()}


def _read_only(root: Path) -> None:
    for path in [root, *root.rglob("*")]:
        mode = stat.S_IMODE(path.stat().st_mode)
        os.chmod(path, mode & ~(stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH))


def _writable(root: Path) -> None:
    for path in [root, *root.rglob("*")]:
        os.chmod(path, stat.S_IMODE(path.stat().st_mode) | stat.S_IWUSR)
