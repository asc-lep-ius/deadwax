"""``deadwax radio --watch``: one build per radio day (#260), retried until it has one (#261),
stopped cleanly and logging no song (#262).

On a fake clock and a fake Navidrome; no test sleeps. Every manifest, play and
name here is invented.
"""

from __future__ import annotations

import logging
import signal
import subprocess
import threading
import time
from contextlib import ExitStack
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import TYPE_CHECKING

import pytest
from fake_navidrome import OWNER, PASSWORD, URL, StoredPlaylist
from test_radio_acceptance import World
from test_radio_push import VIBES, Radio, once, served, switch

from deadwax import home
from deadwax.cli import main
from deadwax.command import EXIT_FAILURE, EXIT_OK
from deadwax.radio import cli as radio_cli
from deadwax.radio import state, watch
from deadwax.snapshot.transport import SpotifyError
from deadwax.sync.subsonic import Subsonic

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Sequence
    from pathlib import Path

TODAY = datetime(2026, 12, 12)


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> World:
    root = tmp_path / "home"
    (root / home.MANIFESTS).mkdir(parents=True)
    monkeypatch.setenv(home.HOME_VARIABLE, str(root))
    library = tmp_path / "music"
    monkeypatch.setenv(home.LIBRARY_ROOT_VARIABLE, str(library))
    return World(root, library)


@pytest.fixture
def radio(world: World, monkeypatch: pytest.MonkeyPatch) -> Radio:
    return served(world, monkeypatch, VIBES)


@dataclass
class Watched:
    """What a watch did on the fake clock: when it built, and each wait it began."""

    radio: Radio
    #: How many waits end the watch, as a stop signal would at the last one.
    waits: int
    #: When each build began, by the fake clock.
    builds: list[datetime] = field(default_factory=list[datetime])
    #: Each wait: when it began, how long it was, and the requests made by then.
    waited: list[tuple[datetime, float, int]] = field(
        default_factory=list[tuple[datetime, float, int]]
    )

    #: The radio days the state held as each wait began.
    held: list[list[state.Day]] = field(default_factory=list[list[state.Day]])
    #: Runs as each wait ends, given how many waits there have been.
    after_wait: Callable[[int], None] = lambda _: None

    def wait(self, stop: threading.Event, seconds: float) -> bool:
        self.waited.append((self.radio.now, seconds, len(self.radio.server.calls)))
        self.held.append(days(self.radio))
        self.radio.now += timedelta(seconds=seconds)
        self.after_wait(len(self.waited))
        return len(self.waited) >= self.waits


def watched(
    radio: Radio,
    monkeypatch: pytest.MonkeyPatch,
    waits: int,
    takes: timedelta = timedelta(0),
    meanwhile: Callable[[], None] = lambda: None,
    after_wait: Callable[[int], None] = lambda _: None,
) -> Watched:
    """Run ``radio --watch`` until its ``waits``-th wait, which stops it.

    Each build takes ``takes`` on the fake clock, and ``meanwhile`` runs as it starts.
    """
    seen = Watched(radio, waits, after_wait=after_wait)
    monkeypatch.setattr(watch, "waited", seen.wait)
    build = radio_cli.once

    def once(*args: object, **kwargs: object) -> int:
        if kwargs.get("watched"):
            seen.builds.append(radio.now)
        meanwhile()
        code = build(*args, **kwargs)  # type: ignore[arg-type]
        radio.now += takes
        return code

    monkeypatch.setattr(radio_cli, "once", once)
    assert main(["radio", "--watch"]) == EXIT_OK
    return seen


def built_once(radio: Radio, at: datetime, capsys: pytest.CaptureFixture[str]) -> None:
    """A ``radio --once`` by hand at ``at``."""
    radio.now = at
    assert main(["radio", "--once"]) == EXIT_OK
    capsys.readouterr()
    radio.server.calls.clear()


def days(radio: Radio) -> list[state.Day]:
    return list(state.load(radio.world.home / home.RADIO_STATE).days)


def unreachable(radio: Radio, tries: int) -> None:
    """Navidrome cannot be reached for the next ``tries`` listings of its songs."""
    left = [tries]

    def refused() -> None:
        if left[0] > 0:
            left[0] -= 1
            raise SpotifyError(f"could not reach {URL}: [Errno 111] Connection refused")

    radio.server.before["search3"] = refused


# --- Scenario: the watch builds at start when the day has no build -----------


def test_the_watch_builds_at_once_when_the_day_has_no_build(
    radio: Radio, monkeypatch: pytest.MonkeyPatch
) -> None:
    radio.now = TODAY.replace(hour=9)

    seen = watched(radio, monkeypatch, waits=1)

    assert seen.builds == [TODAY.replace(hour=9)]
    assert seen.waited[0][2] > 0
    [day] = days(radio)
    assert (day.day, day.finished) == (TODAY.date(), True)


def test_a_day_whose_build_did_not_finish_has_none(
    radio: Radio, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = radio.world.home / home.RADIO_STATE
    state.save(path, state.State().began(TODAY.date()).gave("now", ("ZZA0Q2700001",)))
    radio.now = TODAY.replace(hour=9)

    seen = watched(radio, monkeypatch, waits=1)

    assert seen.builds == [TODAY.replace(hour=9)]
    assert days(radio)[-1].finished


# --- Scenario: the watch waits when the day is already built ----------------


def test_the_watch_waits_for_the_hour_when_the_day_is_built(
    radio: Radio, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    built_once(radio, TODAY - timedelta(hours=18), capsys)  # 06:00 yesterday
    radio.now = TODAY.replace(hour=3)

    seen = watched(radio, monkeypatch, waits=2)

    first_began, first_wait, calls_by_then = seen.waited[0]
    assert first_began == TODAY.replace(hour=3)
    assert first_wait == 2 * 3600
    assert calls_by_then == 0
    assert seen.builds == [TODAY.replace(hour=5)]


# --- Scenario: a new radio day brings a new build ---------------------------


def test_a_new_radio_day_brings_a_new_build_and_not_before(
    radio: Radio, monkeypatch: pytest.MonkeyPatch
) -> None:
    radio.now = TODAY.replace(hour=5)

    seen = watched(radio, monkeypatch, waits=2)

    assert seen.builds == [TODAY.replace(hour=5), TODAY.replace(hour=5) + timedelta(days=1)]
    assert [seconds for _, seconds, _ in seen.waited] == [86400, 86400]
    assert [day.day for day in days(radio)] == [
        TODAY.date(),
        TODAY.date() + timedelta(days=1),
    ]


def test_a_build_across_the_hour_leaves_the_new_day_to_be_built_at_once(
    radio: Radio, monkeypatch: pytest.MonkeyPatch
) -> None:
    radio.now = TODAY.replace(hour=4, minute=58)

    seen = watched(radio, monkeypatch, waits=2, takes=timedelta(minutes=5))

    # The second after the first build ends: the shortest wait, not the next day's hour.
    assert seen.builds == [
        TODAY.replace(hour=4, minute=58),
        TODAY.replace(hour=5, minute=3, second=int(watch.MIN_WAIT_SECONDS)),
    ]
    assert [day.day for day in days(radio)] == [TODAY.date() - timedelta(days=1), TODAY.date()]
    assert all(day.finished for day in days(radio))


def test_the_hour_the_watch_started_with_dates_its_builds(
    radio: Radio, monkeypatch: pytest.MonkeyPatch
) -> None:
    env_file = radio.world.home / home.ENV_FILE
    radio.now = TODAY.replace(hour=6)

    def edited() -> None:
        env_file.write_text(f"{env_file.read_text()}RADIO_HOUR=nine\n")

    seen = watched(radio, monkeypatch, waits=1, meanwhile=edited)

    assert seen.builds == [TODAY.replace(hour=6)]
    [day] = days(radio)
    assert (day.day, day.finished) == (TODAY.date(), True)


# --- Scenario: a failed build is tried again ------------------------------------


def test_a_failed_build_is_tried_again_half_an_hour_later(
    radio: Radio, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    unreachable(radio, tries=1)
    radio.now = TODAY.replace(hour=5)

    with caplog.at_level(logging.INFO, logger="deadwax"):
        seen = watched(radio, monkeypatch, waits=2)

    failures = [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR]
    assert len(failures) == 1
    assert "Connection refused" in failures[0]
    assert seen.held[0] == []
    assert seen.waited[0][1] == watch.RETRY_SECONDS == 1800
    assert seen.builds == [TODAY.replace(hour=5), TODAY.replace(hour=5, minute=30)]
    [day] = days(radio)
    assert (day.day, day.finished) == (TODAY.date(), True)
    assert day.given
    # Built at last: the wait after it is for the next radio day.
    assert seen.waited[1][1] == 23.5 * 3600


def test_a_retry_never_runs_past_the_next_radio_day(
    radio: Radio, monkeypatch: pytest.MonkeyPatch
) -> None:
    unreachable(radio, tries=1)
    radio.now = TODAY.replace(hour=4, minute=50)

    seen = watched(radio, monkeypatch, waits=1)

    assert seen.waited[0][1] == 10 * 60


def test_a_build_begun_just_before_the_hour_is_dated_by_one_reading_of_the_clock(
    radio: Radio, monkeypatch: pytest.MonkeyPatch
) -> None:
    radio.now = TODAY.replace(hour=4, minute=59, second=59)
    worked_out = radio_cli.worked_out

    def two_seconds_on(*args: object, **kwargs: object) -> int:
        radio.now += timedelta(seconds=2)
        return worked_out(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(radio_cli, "worked_out", two_seconds_on)

    seen = watched(radio, monkeypatch, waits=2)

    assert [(day.day, day.finished) for day in days(radio)] == [
        (TODAY.date() - timedelta(days=1), True),
        (TODAY.date(), True),
    ]
    assert all(day.given for day in days(radio))
    assert len(seen.builds) == 2


# --- Scenario: nothing to go by is not retried -----------------------------------


def test_a_build_with_nothing_to_go_by_counts_as_the_days_build(
    radio: Radio, monkeypatch: pytest.MonkeyPatch
) -> None:
    radio.world.played()
    radio.now = TODAY.replace(hour=9)

    seen = watched(radio, monkeypatch, waits=2)

    assert seen.held[0] == [state.Day(TODAY.date(), {}, finished=True)]
    assert seen.waited[0][1] == 20 * 3600
    assert seen.builds == [TODAY.replace(hour=9), TODAY.replace(hour=5) + timedelta(days=1)]
    assert radio.server.calls == []


def test_a_day_with_nothing_to_go_by_keeps_a_build_it_already_has(
    radio: Radio, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    built_once(radio, TODAY.replace(hour=6), capsys)
    kept = days(radio)
    # Built, then the entry read as unfinished: a watch's build with nothing to go by.
    path = radio.world.home / home.RADIO_STATE
    assert radio_cli.settled(path, TODAY.date()) == EXIT_OK

    assert days(radio) == kept
    assert kept[0].given


# --- Scenario: the watch and a build by hand never overlap -------------------------


def test_the_watch_finds_a_build_by_hand_running_and_then_built(
    radio: Radio,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    radio.now = TODAY.replace(hour=5)
    by_hand = ExitStack()
    by_hand.enter_context(state.building(radio.world.home / home.RADIO_STATE))

    def hand_build_ends(waits: int) -> None:
        if waits == 1:
            by_hand.close()
            built_once(radio, TODAY.replace(hour=5, minute=10), capsys)
            radio.now = TODAY.replace(hour=5, minute=30)

    with caplog.at_level(logging.INFO, logger="deadwax"):
        seen = watched(radio, monkeypatch, waits=2, after_wait=hand_build_ends)

    assert "A radio build is running" in caplog.text
    assert seen.waited[0][1:] == (watch.RETRY_SECONDS, 0)
    assert seen.builds == [TODAY.replace(hour=5)]
    assert radio.server.calls == []
    assert seen.waited[1][1] == 23.5 * 3600


# --- Scenario: the hour is local time -----------------------------------------


@pytest.fixture
def vienna(monkeypatch: pytest.MonkeyPatch) -> Generator[None]:
    yield from zoned(monkeypatch, "Europe/Vienna")


@pytest.fixture
def misspelt_zone(monkeypatch: pytest.MonkeyPatch) -> Generator[None]:
    yield from zoned(monkeypatch, "Europe/Viena")


def zoned(monkeypatch: pytest.MonkeyPatch, name: str) -> Generator[None]:
    monkeypatch.setenv("TZ", name)
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


def epoch(utc: str) -> float:
    return datetime.fromisoformat(f"{utc}+00:00").timestamp()


@pytest.mark.usefixtures("vienna")
def test_the_hour_is_local_time_whatever_the_hour_in_utc(
    radio: Radio, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # 2026-12-12 04:30 in Vienna is 03:30 UTC, and 05:00 there 04:00 UTC: in
    # UTC the hour would come an hour later.
    built_once(radio, datetime.fromtimestamp(epoch("2026-12-11T08:00:00")), capsys)
    radio.now = datetime.fromtimestamp(epoch("2026-12-12T03:30:00"))
    assert radio.now == datetime(2026, 12, 12, 4, 30)

    seen = watched(radio, monkeypatch, waits=2)

    assert seen.waited[0][1:] == (1800, 0)
    assert [moment.timestamp() for moment in seen.builds] == [epoch("2026-12-12T04:00:00")]


@pytest.mark.usefixtures("vienna")
def test_the_watch_names_the_zone_its_hour_is_in_when_it_starts(
    radio: Radio, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger=watch.__name__)

    watched(radio, monkeypatch, waits=1)

    assert caplog.messages[0] == (
        "A radio day begins at 05:00 local time, in Europe/Vienna (UTC+0100 now)."
    )
    assert not [record for record in caplog.records if record.levelno >= logging.WARNING]


@pytest.mark.usefixtures("misspelt_zone")
def test_a_tz_naming_no_zone_says_the_clock_is_on_utc(
    radio: Radio, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger=watch.__name__)

    watched(radio, monkeypatch, waits=1)

    assert caplog.messages[0].endswith("in Europe/Viena (UTC+0000 now).")
    assert caplog.messages[1].startswith("TZ=Europe/Viena names no time zone this system knows")


def test_the_wait_is_counted_on_the_wall_clock_across_a_clock_change(
    vienna: None,
) -> None:
    # Vienna's clocks go back an hour in the night to 2026-10-25.
    before = datetime(2026, 10, 24, 12, 0)

    assert watch.seconds_until(watch.next_start(before, 5), before) == (17 + 1) * 3600


# --- Its settings, checked before it starts -----------------------------------


@pytest.mark.parametrize(
    ("lines", "named"),
    [
        ("", "NAVIDROME_URL"),
        (
            f"NAVIDROME_URL={URL}\nNAVIDROME_USER={OWNER}\nNAVIDROME_PASSWORD={PASSWORD}\n"
            "RADIO_HOUR=five\n",
            "RADIO_HOUR='five' is not an hour from 0 to 23",
        ),
    ],
)
def test_a_watch_with_a_setting_wrong_refuses_before_any_request(
    radio: Radio,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    lines: str,
    named: str,
) -> None:
    (radio.world.home / home.ENV_FILE).write_text(lines)
    waits: list[float] = []

    def fake(stop: threading.Event, seconds: float) -> bool:
        waits.append(seconds)
        return True

    monkeypatch.setattr(watch, "waited", fake)

    with caplog.at_level(logging.ERROR):
        assert main(["radio", "--watch"]) == EXIT_FAILURE

    assert named in caplog.text
    assert radio.server.calls == []
    assert waits == []
    assert not (radio.world.home / home.RADIO_STATE).exists()


def test_once_and_watch_are_not_given_together(radio: Radio) -> None:
    with pytest.raises(SystemExit):
        main(["radio", "--once", "--watch"])


# --- Scenario: a stop signal ends the watch cleanly (#262) ---------------------


def test_a_stop_signal_while_waiting_for_the_hour_ends_the_watch_with_exit_0(
    radio: Radio, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    built_once(radio, TODAY - timedelta(hours=18), capsys)  # 06:00 yesterday
    radio.now = TODAY.replace(hour=3)
    builds: list[object] = []

    def built(*args: object, **kwargs: object) -> int:
        builds.append(args)
        return EXIT_OK

    monkeypatch.setattr(radio_cli, "once", built)
    asked: list[float] = []

    def wait_for_the_hour(stop: threading.Event, seconds: float) -> bool:
        asked.append(seconds)
        signal.raise_signal(signal.SIGTERM)
        return stop.wait(0)

    monkeypatch.setattr(watch, "waited", wait_for_the_hour)
    before = signal.getsignal(signal.SIGTERM)

    assert main(["radio", "--watch"]) == EXIT_OK

    assert asked == [2 * 3600]
    assert builds == []
    assert radio.server.calls == []
    assert signal.getsignal(signal.SIGTERM) == before


# --- Scenario: a stop signal mid-build finishes the slot in hand (#262) --------


def test_a_stop_signal_mid_build_finishes_the_slot_in_hand_and_starts_no_other(
    radio: Radio, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    radio.now = TODAY.replace(hour=9)
    replace = Subsonic.replace_songs
    pushing: list[str] = []

    def replace_songs(self: Subsonic, playlist_id: str, song_ids: Sequence[str]) -> None:
        pushing.append(playlist_id)
        if len(pushing) == 3:
            signal.raise_signal(signal.SIGTERM)
        replace(self, playlist_id, song_ids)

    monkeypatch.setattr(Subsonic, "replace_songs", replace_songs)
    waits: list[float] = []

    def waited(stop: threading.Event, seconds: float) -> bool:
        waits.append(seconds)
        return True

    monkeypatch.setattr(watch, "waited", waited)

    with caplog.at_level(logging.INFO, logger="deadwax"):
        assert main(["radio", "--watch"]) == EXIT_OK

    assert len(pushing) == 3
    assert waits == []
    assert sorted(radio.server.playlists) == sorted(pushing)
    [day] = days(radio)
    assert not day.finished
    assert len(day.given) == 3
    saved = state.load(radio.world.home / home.RADIO_STATE)
    for slot, keys in day.given.items():
        assert radio.held(saved.playlists[slot]) == list(keys)
    assert radio.held(pushing[2]) and pushing[2] in saved.playlists.values()
    assert "stopped after 3 of its 5 slots" in caplog.text


def test_a_build_stopped_partway_is_built_again_at_the_next_start(
    radio: Radio, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = radio.world.home / home.RADIO_STATE
    stop = threading.Event()
    stop.set()
    radio.now = TODAY.replace(hour=9)
    monkeypatch.setattr(watch, "waited", stopped_at_once)
    build = radio_cli.once

    def stopped_build(*args: object, **kwargs: object) -> int:
        return build(*args, **{**kwargs, "stop": stop})  # type: ignore[arg-type]

    monkeypatch.setattr(radio_cli, "once", stopped_build)

    assert main(["radio", "--watch"]) == EXIT_OK
    assert radio.server.playlists == {}
    assert not state.load(path).days or not state.load(path).days[-1].finished

    monkeypatch.setattr(radio_cli, "once", build)
    watched(radio, monkeypatch, waits=1)

    assert days(radio)[-1].finished
    assert len(radio.server.playlists) == 5


# --- Scenario: the log names no song (#262) --------------------------------------


def test_the_watchs_log_has_one_line_per_slot_naming_no_song(
    radio: Radio,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    radio.now = TODAY.replace(hour=9)

    with caplog.at_level(logging.DEBUG, logger="deadwax"):
        watched(radio, monkeypatch, waits=1)

    captured = capsys.readouterr()
    lines = [*caplog.messages, *captured.out.splitlines(), *captured.err.splitlines()]
    playlists = list(radio.server.playlists.values())
    assert len(playlists) == 5
    for playlist in playlists:
        [line] = [line for line in lines if line.startswith(f"{playlist.name}:")]
        assert f"with {len(playlist.entries)} songs" in line
        assert "From each" in line
        counted = [int(part.split()[0]) for part in line.split(": ")[-1].rstrip(".").split(", ")]
        assert sum(counted) == len(playlist.entries)
    for line in lines:
        assert "Song " not in line
        assert "Artist " not in line
        assert not any(key in line for key in radio.keys_of.values())


def test_a_build_by_hand_still_prints_each_slots_songs_and_counts(
    radio: Radio, capsys: pytest.CaptureFixture[str]
) -> None:
    out = once(capsys)

    assert " - Song " in out
    assert "radio-rediscover: created in Navidrome with" in out
    assert "From each named vibe in turn:" in out
    assert "From each pool: " in out


# --- Scenario: no manifest changes (#262) ----------------------------------------


def test_three_radio_days_leave_every_manifest_byte_identical_and_commit_nothing(
    radio: Radio, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = radio.world.home
    git = ["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@example.invalid"]
    subprocess.run([*git, "init", "-q", "-b", "main"], check=True)
    subprocess.run([*git, "add", "-A"], check=True)
    subprocess.run([*git, "commit", "-q", "-m", "seed"], check=True)
    head = subprocess.run([*git, "rev-parse", "HEAD"], check=True, capture_output=True, text=True)
    manifests = {
        path: path.read_bytes() for path in sorted((root / home.MANIFESTS).rglob("*.json"))
    }
    assert manifests
    radio.now = TODAY.replace(hour=5)

    seen = watched(radio, monkeypatch, waits=3)

    assert len(seen.builds) == 3
    assert len({day.day for day in days(radio)}) == 3
    assert {
        path: path.read_bytes() for path in sorted((root / home.MANIFESTS).rglob("*.json"))
    } == manifests
    after = subprocess.run([*git, "rev-parse", "HEAD"], check=True, capture_output=True, text=True)
    assert after.stdout == head.stdout
    status = subprocess.run(
        [*git, "status", "--porcelain", "--", home.MANIFESTS],
        check=True,
        capture_output=True,
        text=True,
    )
    assert status.stdout == ""


def stopped_at_once(stop: threading.Event, seconds: float) -> bool:
    return True


# --- RADIO_PUBLIC, read afresh at each build (#282) -----------------------------


def test_a_radio_public_changed_between_two_builds_is_read_at_the_second(
    radio: Radio, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    radio.now = TODAY.replace(hour=9)
    seen: list[list[tuple[str, bool]]] = []

    def after(waits: int) -> None:
        seen.append(sorted((p.name, p.public) for p in radio.server.playlists.values()))
        if waits == 1:
            switch(radio, "yes")

    with caplog.at_level(logging.INFO, logger="deadwax"):
        watched(radio, monkeypatch, waits=2, after_wait=after)

    assert all(not public and "(" not in name for name, public in seen[0])
    assert seen[1]  # rediscover comes up empty on the second day, its songs rotated out
    assert all(public and name.endswith(f" ({OWNER})") for name, public in seen[1])
    said = [m for m in caplog.messages if m.startswith("RADIO_PUBLIC=")]
    # At start, then at each of the two builds.
    assert [m.split(":")[0] for m in said] == ["RADIO_PUBLIC=no"] * 2 + ["RADIO_PUBLIC=yes"]


def test_a_bad_radio_public_under_a_running_watch_refuses_that_build_by_name(
    radio: Radio, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The pre-mortem: a saved "Yes" neither keeps the last good value nor goes unsaid."""
    switch(radio, "yes")
    radio.now = TODAY.replace(hour=9)
    before: list[dict[str, StoredPlaylist]] = []

    def after(waits: int) -> None:
        if waits == 1:
            before.append(deepcopy(radio.server.playlists))
            switch(radio, "Yes")
            radio.server.calls.clear()

    with caplog.at_level(logging.INFO, logger="deadwax"):
        seen = watched(radio, monkeypatch, waits=2, after_wait=after)

    assert radio.server.calls == []
    assert radio.server.playlists == before[0]
    refused = [m for m in caplog.messages if "RADIO_PUBLIC='Yes'" in m]
    assert len(refused) == 1
    assert "is neither yes nor no: set it to yes or no" in refused[0]
    assert str(radio.world.home / home.ENV_FILE) in refused[0]
    # Not counted as built, so tried again in half an hour.
    assert seen.waited[1][1] == watch.RETRY_SECONDS
    assert not any(day.day == (TODAY + timedelta(days=1)).date() for day in days(radio))


def test_a_watch_with_a_bad_radio_public_refuses_at_start(
    radio: Radio, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    switch(radio, "true")
    monkeypatch.setattr(watch, "waited", stopped_at_once)

    with caplog.at_level(logging.ERROR):
        assert main(["radio", "--watch"]) == EXIT_FAILURE

    assert "RADIO_PUBLIC='true' is neither yes nor no: set it to yes or no" in caplog.text
    assert radio.server.calls == []
