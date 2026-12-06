"""The container entrypoint (#129, #159), run by ``sh`` against stand-in programs.

``id``, ``sleep``, ``uv`` and ``deadwax`` are scripts on a ``PATH`` the test
puts first, so the waits, the root refusal, the pinned installs and the yt-dlp
upgrade are exercised without a container, a network or a minute's sleep. The
deno a test lock pins is a zip under the test's own directory, fetched over
``file://``, so its sha256 check is the real one. They have to
run from ``PATH``, so where the temp directory is mounted noexec,
the box is made under ``.pytest_cache/`` instead. ``sleep`` is
where the outside world moves: on the call a test chooses it makes the file
the entrypoint is waiting for, as ``deadwax init`` or a snapshot would.
"""

from __future__ import annotations

import hashlib
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from collections.abc import Iterator

ROOT = Path(__file__).parents[1]
ENTRYPOINT = ROOT / "docker" / "entrypoint.sh"
INIT_LINE = "run 'docker compose run --rm sync deadwax init'. Waiting."
MANIFEST_LINE = "no manifest in"
TIMEOUT_SECONDS = 30
PINNED_YTDLP = "2099.1.1"
PINNED_SPOTDL = "9.9.9"
DENO_VERSION = "2.9.8"

pytestmark = pytest.mark.skipif(shutil.which("flock") is None, reason="needs util-linux flock")


@dataclass
class Box:
    """A home, the stand-in programs, and what they recorded."""

    home: Path
    bin: Path
    record: Path
    lock: Path

    def program(self, name: str, body: str) -> None:
        path = self.bin / name
        path.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
        path.chmod(0o755)

    def run(
        self, *command: str, update: bool = False, install: bool = False
    ) -> subprocess.CompletedProcess[str]:
        environ = {
            "PATH": f"{self.bin}{os.pathsep}{os.environ['PATH']}",
            "DEADWAX_HOME": str(self.home),
            "DEADWAX_UPDATE_YTDLP": "1" if update else "0",
            "DEADWAX_INSTALL_TOOLS": "1" if install or update else "0",
            "DEADWAX_TOOLS_LOCK": str(self.lock),
            "DEADWAX_TOOLS_PYTHON": sys.executable,
            "RECORD": str(self.record),
            "HOME_DIR": str(self.home),
            # deadwax's own interpreter, so deadwax.toml is read by the real parser.
            "DEADWAX_PYTHON": sys.executable,
        }
        return subprocess.run(
            ["sh", str(ENTRYPOINT), *command],
            env=environ,
            capture_output=True,
            text=True,
            timeout=TIMEOUT_SECONDS,
            check=False,
        )

    def recorded(self) -> list[str]:
        if not self.record.exists():
            return []
        return self.record.read_text(encoding="utf-8").splitlines()

    def sleeps_then(self, calls: int, action: str) -> None:
        """``sleep`` returns at once, and on call ``calls`` runs ``action`` in the home."""
        self.program(
            "sleep",
            'echo sleep >>"$RECORD"\n'
            f'if [ "$(grep -c ^sleep "$RECORD")" -eq {calls} ]; then\n'
            f'cd "$HOME_DIR" && {action}\nfi',
        )

    def sleeps_until(self, calls: int, path: str) -> None:
        """``sleep`` returns at once, and on call ``calls`` makes ``path`` under the home."""
        self.program(
            "sleep",
            'echo sleep >>"$RECORD"\n'
            f'if [ "$(grep -c '
            '^sleep "$RECORD")" -ge '
            f'{calls} ]; then mkdir -p "$(dirname "$HOME_DIR/{path}")" '
            f'&& : >"$HOME_DIR/{path}"; fi',
        )


def runs_programs(directory: Path) -> bool:
    probe = directory / "probe"
    probe.write_text("#!/bin/sh\n", encoding="utf-8")
    probe.chmod(0o755)
    try:
        return subprocess.run([str(probe)], check=False).returncode == 0
    except PermissionError:
        return False
    finally:
        probe.unlink()


@pytest.fixture
def scratch(tmp_path: Path) -> Iterator[Path]:
    if runs_programs(tmp_path):
        yield tmp_path
        return
    cache = ROOT / ".pytest_cache"
    cache.mkdir(exist_ok=True)
    made = Path(tempfile.mkdtemp(prefix="entrypoint-", dir=cache))
    try:
        yield made
    finally:
        shutil.rmtree(made)


@pytest.fixture
def box(scratch: Path) -> Box:
    found = Box(scratch / "home", scratch / "bin", scratch / "record", scratch / "tools.lock")
    found.home.mkdir()
    found.bin.mkdir()
    found.program("id", "echo 10001")
    found.program("uv", pins())
    found.lock.write_text(a_lock(deno_zip(scratch)), encoding="utf-8")
    found.program("deadwax", 'echo "deadwax $*" >>"$RECORD"\necho "yt-dlp=$(command -v yt-dlp)"')
    found.program("sleep", 'echo sleep >>"$RECORD"; exit 1')
    return found


def configured(box: Box) -> None:
    (box.home / "secrets").mkdir()
    (box.home / "secrets" / ".env").write_text("", encoding="utf-8")


def test_root_is_refused_and_nothing_runs(box: Box) -> None:
    box.program("id", "echo 0")
    configured(box)

    result = box.run("deadwax", "sync", "--watch")

    assert result.returncode == 64
    assert "refusing to run as root" in result.stderr
    assert box.recorded() == []


def test_a_service_waits_for_init_logging_the_command_then_starts(box: Box) -> None:
    box.sleeps_until(2, "secrets/.env")

    result = box.run("deadwax", "sync", "--watch")

    assert result.returncode == 0, result.stderr
    assert result.stderr.count(INIT_LINE) == 2
    assert box.recorded() == ["sleep", "sleep", "deadwax sync --watch"]


def test_the_request_server_waits_for_init_too(box: Box) -> None:
    box.sleeps_until(1, "secrets/.env")

    result = box.run("deadwax", "request", "--serve")

    assert result.stderr.count(INIT_LINE) == 1
    assert box.recorded()[-1] == "deadwax request --serve"


@pytest.mark.parametrize(
    "command",
    [("deadwax", "init"), ("deadwax", "doctor"), ("deadwax", "--help"), ("id", "-u")],
)
def test_a_one_off_command_runs_at_once_before_init(box: Box, command: tuple[str, ...]) -> None:
    result = box.run(*command)

    assert INIT_LINE not in result.stderr
    assert "sleep" not in box.recorded()
    assert not (box.home / "cache").exists()


def test_acquire_watch_waits_for_a_manifest_rather_than_refusing_in_a_loop(box: Box) -> None:
    configured(box)
    box.sleeps_until(2, "manifests/first.json")

    result = box.run("deadwax", "acquire", "--watch")

    assert result.stderr.count(MANIFEST_LINE) == 2
    assert box.recorded() == ["sleep", "sleep", "deadwax acquire --watch"]


def test_the_wait_names_only_imports_that_commit_what_they_write(box: Box) -> None:
    """#149: an import left uncommitted never reaches sync --watch or acquire --watch."""
    configured(box)
    box.sleeps_until(1, "manifests/first.json")

    result = box.run("deadwax", "acquire", "--watch")

    waiting = next(line for line in result.stderr.splitlines() if MANIFEST_LINE in line)
    assert "snapshot --from-youtube <url> --commit'" in waiting
    assert "--from-csv <exportify.zip> --commit'" in waiting


def test_the_sync_watch_does_not_wait_for_a_manifest(box: Box) -> None:
    configured(box)

    result = box.run("deadwax", "sync", "--watch")

    assert MANIFEST_LINE not in result.stderr
    assert box.recorded() == ["deadwax sync --watch"]


# Installing (#159) ----------------------------------------------------------


def pins(latest: str = "2099.12.31") -> str:
    """A ``uv`` that installs what its ``-r`` file pins, else yt-dlp ``latest``."""
    return (
        'target=""; pinned=""\n'
        "while [ $# -gt 0 ]; do\n"
        '  case "$1" in --target) target="$2" ;; -r) pinned="$2" ;; esac; shift\n'
        "done\n"
        'if [ -z "$pinned" ]; then\n'
        f'  echo "uv latest" >>"$RECORD"; mkdir -p "$target/yt_dlp-{latest}.dist-info"; exit 0\n'
        "fi\n"
        'echo "uv pinned" >>"$RECORD"\n'
        "grep -o '^[a-z-]*==[^ ;]*' \"$pinned\" | while IFS= read -r pin; do\n"
        '  name="$(printf %s "${pin%%==*}" | tr - _)"\n'
        '  mkdir -p "$target/$name-${pin#*==}.dist-info"\n'
        "done"
    )


def offline(box: Box) -> None:
    box.program("uv", "echo 'error: dns error: failed to lookup pypi.org' >&2; exit 2")


def deno_zip(directory: Path, body: str = f"echo 'deno {DENO_VERSION}'") -> Path:
    archive = directory / "deno.zip"
    with zipfile.ZipFile(archive, "w") as bundle:
        bundle.writestr("deno", f"#!/bin/sh\n{body}\n")
    return archive


def a_lock(archive: Path, sha256: str | None = None) -> str:
    digest = sha256 or hashlib.sha256(archive.read_bytes()).hexdigest()
    return (
        "# a test lock\n"
        "[yt-dlp]\n"
        f"yt-dlp=={PINNED_YTDLP} \\\n    --hash=sha256:{'a' * 64}\n"
        "yt-dlp-ejs==0.8.0 \\\n"
        f"    --hash=sha256:{'b' * 64}\n"
        "[spotdl]\n"
        f"spotdl=={PINNED_SPOTDL} \\\n    --hash=sha256:{'c' * 64}\n"
        "[deno]\n"
        f"{platform.machine()} {DENO_VERSION} {digest} {archive.as_uri()}\n"
    )


def tools(box: Box) -> Path:
    return box.home / "cache" / "tools"


def test_a_service_s_first_start_installs_the_pinned_tools_and_logs_their_versions(
    box: Box,
) -> None:
    configured(box)

    result = box.run("deadwax", "request", "--serve", install=True)

    assert result.returncode == 0, result.stderr
    assert f"installed yt-dlp {PINNED_YTDLP} in" in result.stderr
    assert f"installed deno {DENO_VERSION} in" in result.stderr
    assert "spotdl" not in result.stderr
    assert f"yt-dlp={tools(box) / 'bin' / 'yt-dlp'}" in result.stdout
    assert subprocess.run(
        [tools(box) / "bin" / "deno"], capture_output=True, text=True, check=True
    ).stdout == (f"deno {DENO_VERSION}\n")
    assert box.recorded() == ["uv pinned", "deadwax request --serve"]


def test_acquire_installs_spotdl_too(box: Box) -> None:
    configured(box)
    (box.home / "manifests").mkdir()
    (box.home / "manifests" / "first.json").write_text("{}", encoding="utf-8")

    result = box.run("deadwax", "acquire", "--watch", install=True)

    assert f"installed spotdl {PINNED_SPOTDL} in" in result.stderr
    assert (tools(box) / "bin" / "spotdl").is_file()
    assert box.recorded()[-1] == "deadwax acquire --watch"


def test_a_restart_reuses_cache_tools_without_the_network(box: Box) -> None:
    configured(box)
    box.run("deadwax", "request", "--serve", install=True)
    offline(box)
    (box.home.parent / "deno.zip").unlink()
    box.record.unlink()

    result = box.run("deadwax", "request", "--serve", install=True)

    assert "could not install" not in result.stderr
    assert f"using yt-dlp {PINNED_YTDLP}, installed in" in result.stderr
    assert f"using deno {DENO_VERSION}, installed in" in result.stderr
    assert box.recorded() == ["deadwax request --serve"]


def test_a_tampered_hash_refuses_the_install_naming_the_tool_and_the_service_waits(
    box: Box,
) -> None:
    configured(box)
    good = box.lock.read_text(encoding="utf-8")
    box.lock.write_text(a_lock(box.home.parent / "deno.zip", "0" * 64), encoding="utf-8")
    (box.bin / "good.lock").write_text(good, encoding="utf-8")
    box.sleeps_then(1, f'cp "{box.bin / "good.lock"}" "{box.lock}"')

    result = box.run("deadwax", "request", "--serve", install=True)

    assert result.returncode == 0, result.stderr
    assert result.stderr.count("could not install deno: sha256 mismatch") == 1
    assert "trying again in a minute. Waiting." in result.stderr
    assert f"installed deno {DENO_VERSION} in" in result.stderr
    assert box.recorded()[-2:] == ["sleep", "deadwax request --serve"]


def test_an_offline_first_start_logs_each_round_and_never_exits(box: Box) -> None:
    configured(box)
    offline(box)
    # The second rest brings the network back, as a reconnected host would.
    box.program(
        "sleep",
        'echo sleep >>"$RECORD"\n'
        f'[ "$(grep -c ^sleep "$RECORD")" -eq 2 ] && cp "{box.bin / "online"}" "{box.bin / "uv"}"\n'
        "exit 0",
    )
    (box.bin / "online").write_text(f"#!/bin/sh\n{pins()}\n", encoding="utf-8")
    (box.bin / "online").chmod(0o755)

    result = box.run("deadwax", "request", "--serve", install=True)

    assert result.returncode == 0, result.stderr
    assert result.stderr.count("could not install yt-dlp: error: dns error") == 2
    assert result.stderr.count("without yt-dlp; trying again in a minute") == 2
    assert box.recorded()[-1] == "deadwax request --serve"


def test_a_youtube_import_installs_yt_dlp_and_never_upgrades(box: Box) -> None:
    configured(box)

    result = box.run("deadwax", "snapshot", "--from-youtube", "PLx", "--commit", update=True)

    assert f"installed yt-dlp {PINNED_YTDLP} in" in result.stderr
    assert "deno" not in result.stderr
    assert box.recorded() == ["uv pinned", "deadwax snapshot --from-youtube PLx --commit"]


def test_a_one_off_command_that_cannot_install_exits_rather_than_runs(box: Box) -> None:
    configured(box)
    offline(box)

    result = box.run("deadwax", "snapshot", "--from-youtube=PLx", install=True)

    assert result.returncode == 69
    assert "could not install yt-dlp: error: dns error" in result.stderr
    assert "cannot run without yt-dlp" in result.stderr
    assert box.recorded() == []


def with_a_manifest(box: Box) -> None:
    (box.home / "manifests").mkdir()
    (box.home / "manifests" / "first.json").write_text("{}", encoding="utf-8")


def failed(box: Box) -> Path:
    return tools(box) / "failed"


def test_a_failed_install_leaves_a_record_named_for_the_service_with_its_reason(
    box: Box,
) -> None:
    configured(box)
    with_a_manifest(box)
    offline(box)

    box.run("deadwax", "acquire", "--watch", install=True)

    assert sorted(path.name for path in failed(box).iterdir()) == [
        "acquire.spotdl",
        "acquire.yt-dlp",
    ]
    at, said = (failed(box) / "acquire.spotdl").read_text(encoding="utf-8").splitlines()
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", at)
    assert said == "could not install spotdl: error: dns error: failed to lookup pypi.org"


def test_a_one_off_command_s_record_is_named_for_its_own_command(box: Box) -> None:
    configured(box)
    offline(box)

    box.run("deadwax", "snapshot", "--from-youtube", "PLx", install=True)

    assert [path.name for path in failed(box).iterdir()] == ["snapshot.yt-dlp"]


def test_a_later_install_removes_that_service_s_record_and_no_other(box: Box) -> None:
    configured(box)
    with_a_manifest(box)
    failed(box).mkdir(parents=True)
    for name in ("acquire.spotdl", "request.deno"):
        (failed(box) / name).write_text("2026-11-29T10:00:00Z\ncould not install\n")

    result = box.run("deadwax", "acquire", "--watch", install=True)

    assert box.recorded()[-1] == "deadwax acquire --watch", result.stderr
    assert [path.name for path in failed(box).iterdir()] == ["request.deno"]


@pytest.mark.skipif(os.geteuid() == 0, reason="root writes any directory")
def test_a_tools_directory_nobody_can_write_records_nothing_and_waits_as_before(
    box: Box,
) -> None:
    configured(box)
    tools(box).mkdir(parents=True)
    tools(box).chmod(0o500)
    try:
        result = box.run("deadwax", "request", "--serve", install=True)
    finally:
        tools(box).chmod(0o700)

    assert f"could not install yt-dlp: cannot write {tools(box)}" in result.stderr
    assert "without yt-dlp deno; trying again in a minute. Waiting." in result.stderr
    assert not failed(box).exists()
    assert "deadwax request --serve" not in box.recorded()


@pytest.mark.parametrize(
    "command",
    [
        ("deadwax", "sync", "--watch"),
        ("deadwax", "init"),
        ("deadwax", "doctor"),
        ("deadwax", "narrate", "--watch"),
        ("deadwax", "snapshot", "--from-csv", "export.zip"),
        ("deadwax", "acquire", "--resume"),
    ],
)
def test_a_command_that_runs_no_downloader_installs_nothing(
    box: Box, command: tuple[str, ...]
) -> None:
    configured(box)
    (box.home / "manifests").mkdir()

    box.run(*command, update=True)

    assert box.recorded() == [" ".join(command)]
    assert not (box.home / "cache" / "tools" / "pinned").exists()


def test_install_tools_off_installs_nothing(box: Box) -> None:
    configured(box)

    result = box.run("deadwax", "request", "--serve")

    assert box.recorded() == ["deadwax request --serve"]
    assert str(tools(box)) not in result.stdout
    assert not (tools(box) / "pinned").exists()


def test_the_upgrade_lands_on_the_home_volume_and_comes_first_on_path(box: Box) -> None:
    configured(box)
    box.program("uv", pins("2099.1.2"))

    result = box.run("deadwax", "request", "--serve", update=True)

    assert "installed yt-dlp 2099.1.2, the latest, in" in result.stderr
    assert f"(pinned: {PINNED_YTDLP})" in result.stderr
    assert f"yt-dlp={tools(box) / 'bin' / 'yt-dlp'}" in result.stdout
    assert (tools(box) / "yt-dlp-2099.1.2").is_dir()
    assert str(tools(box) / "yt-dlp-2099.1.2") in (tools(box) / "bin" / "yt-dlp").read_text()


def test_a_second_upgrade_keeps_the_one_it_replaced_and_drops_older_ones(box: Box) -> None:
    configured(box)
    for version in ("2099.1.2", "2099.1.3", "2099.1.4"):
        box.program("uv", pins(version))
        box.run("deadwax", "request", "--serve", update=True)

    kept = sorted(path.name for path in tools(box).glob("yt-dlp-*"))
    assert kept == ["yt-dlp-2099.1.3", "yt-dlp-2099.1.4"]
    assert len(list((tools(box) / "pinned").glob("yt-dlp-*"))) == 1


def test_a_failed_upgrade_logs_and_starts_on_the_yt_dlp_already_there(box: Box) -> None:
    configured(box)
    box.program("uv", pins("2099.1.2"))
    box.run("deadwax", "request", "--serve", update=True)
    offline(box)

    result = box.run("deadwax", "request", "--serve", update=True)

    assert result.returncode == 0
    assert "yt-dlp upgrade failed: error: dns error" in result.stderr
    assert "continuing on yt-dlp 2099.1.2" in result.stderr.lower()
    assert str(tools(box) / "yt-dlp-2099.1.2") in (tools(box) / "bin" / "yt-dlp").read_text()
    assert not list(tools(box).glob(".staging.*"))


def test_a_one_off_import_keeps_the_upgrade_a_service_installed(box: Box) -> None:
    configured(box)
    box.program("uv", pins("2099.1.2"))
    box.run("deadwax", "request", "--serve", update=True)

    result = box.run("deadwax", "snapshot", "--from-youtube", "PLx", update=True)

    assert f"yt-dlp={tools(box) / 'bin' / 'yt-dlp'}" in result.stdout
    assert str(tools(box) / "yt-dlp-2099.1.2") in (tools(box) / "bin" / "yt-dlp").read_text()


def test_a_lock_bump_keeps_the_old_pins_one_more_start(box: Box) -> None:
    """Another container may still be running the yt-dlp the bump replaced."""
    configured(box)
    box.run("deadwax", "request", "--serve", install=True)
    [old] = (tools(box) / "pinned").glob("yt-dlp-*")
    box.lock.write_text(
        box.lock.read_text(encoding="utf-8").replace(PINNED_YTDLP, "2099.2.2"), encoding="utf-8"
    )

    box.run("deadwax", "request", "--serve", install=True)
    assert old.is_dir()
    box.run("deadwax", "request", "--serve", install=True)
    assert not old.exists()


def test_a_lock_bump_installs_the_new_pins(box: Box) -> None:
    configured(box)
    box.run("deadwax", "request", "--serve", install=True)
    box.lock.write_text(
        box.lock.read_text(encoding="utf-8").replace(PINNED_YTDLP, "2099.2.2"), encoding="utf-8"
    )

    result = box.run("deadwax", "request", "--serve", install=True)

    assert "installed yt-dlp 2099.2.2 in" in result.stderr
    target = Path((tools(box) / "bin" / "yt-dlp").read_text().split('"')[1])
    assert (target / "yt_dlp-2099.2.2.dist-info").is_dir()


def test_a_stopped_install_leaves_no_staging_behind_the_next_start(box: Box) -> None:
    configured(box)
    stale = tools(box) / ".staging.abc123"
    stale.mkdir(parents=True)

    box.run("deadwax", "request", "--serve", install=True)

    assert not stale.exists()


def test_the_image_lock_pins_every_tool_by_hash() -> None:
    lock = (ROOT / "docker" / "tools.lock").read_text(encoding="utf-8")
    sections = dict.fromkeys(("[yt-dlp]", "[spotdl]", "[deno]"), "")
    current = ""
    for line in lock.splitlines():
        if line in sections:
            current = line
        elif current:
            sections[current] += line + "\n"
    assert "yt-dlp==" in sections["[yt-dlp]"] and "yt-dlp-ejs==" in sections["[yt-dlp]"]
    assert "spotdl==" in sections["[spotdl]"]
    for section in ("[yt-dlp]", "[spotdl]"):
        pins = [line for line in sections[section].splitlines() if "==" in line]
        assert pins and all(line.endswith("\\") for line in pins), section
    rows = [line.split() for line in sections["[deno]"].splitlines()]
    assert {row[0] for row in rows} >= {"x86_64", "aarch64"}
    assert all(len(row[2]) == 64 and row[3].startswith("https://") for row in rows)


FEATURES_OFF = "[features]\ndownload = false\n"
OFF_LINE = "deadwax acquire is switched off: download = false"


def test_a_service_whose_feature_is_off_waits_rather_than_restarting_in_a_loop(box: Box) -> None:
    configured(box)
    (box.home / "manifests").mkdir()
    (box.home / "manifests" / "first.json").write_text("{}", encoding="utf-8")
    (box.home / "deadwax.toml").write_text(FEATURES_OFF, encoding="utf-8")
    box.sleeps_then(2, "rm deadwax.toml")

    result = box.run("deadwax", "acquire", "--watch")

    assert result.returncode == 0, result.stderr
    assert result.stderr.count(OFF_LINE) == 2
    assert "drop 'download' from COMPOSE_PROFILES" in result.stderr
    assert box.recorded() == ["sleep", "sleep", "deadwax acquire --watch"]


def test_a_deadwax_toml_deadwax_refuses_is_waited_on_too(box: Box) -> None:
    configured(box)
    (box.home / "deadwax.toml").write_text("[features]\nphone = 'yes'\n", encoding="utf-8")
    box.sleeps_then(1, "rm deadwax.toml")

    result = box.run("deadwax", "request", "--serve")

    assert "'phone' must be true or false" in result.stderr
    assert box.recorded() == ["sleep", "deadwax request --serve"]


def test_another_feature_switched_off_does_not_hold_a_service(box: Box) -> None:
    configured(box)
    (box.home / "deadwax.toml").write_text(FEATURES_OFF, encoding="utf-8")

    for command in (("sync", "--watch"), ("request", "--serve")):
        box.run("deadwax", *command)

    assert box.recorded() == ["deadwax sync --watch", "deadwax request --serve"]


def test_a_radio_container_with_radio_off_waits_rather_than_exiting(box: Box) -> None:
    configured(box)
    (box.home / "deadwax.toml").write_text("[features]\nradio = false\n", encoding="utf-8")
    box.sleeps_then(2, "rm deadwax.toml")

    result = box.run("deadwax", "radio", "--watch")

    assert result.returncode == 0, result.stderr
    assert result.stderr.count("deadwax radio is switched off: radio = false") == 2
    assert "drop 'radio' from COMPOSE_PROFILES" in result.stderr
    assert box.recorded() == ["sleep", "sleep", "deadwax radio --watch"]
