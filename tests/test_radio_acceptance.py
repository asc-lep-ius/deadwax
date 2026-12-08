"""``deadwax radio`` over a small home: the vibes it prints and what it says instead (#243).

Every manifest, play and genre name here is invented.
"""

from __future__ import annotations

import hashlib
import shutil
import socket
import sqlite3
import subprocess
from collections import Counter
from contextlib import closing
from dataclasses import dataclass, replace
from datetime import datetime, tzinfo
from typing import TYPE_CHECKING, NoReturn

import pytest

from deadwax import features, home
from deadwax.cli import main
from deadwax.command import EXIT_FAILURE, EXIT_OK
from deadwax.library import banned, identity
from deadwax.radio import cli as radio_cli
from deadwax.resolve.cache import Cache
from deadwax.snapshot import manifest
from deadwax.snapshot.manifest import Manifest, Track
from deadwax.sync import listening
from deadwax.sync.listening import Play, Record

if TYPE_CHECKING:
    from pathlib import Path

#: The newest play in every record here.
NEWEST = 1_900_000_000

#: Filler songs nobody plays, so that no name is carried by every song.
FILLER = {f"ZZF0Q27{n:05d}": (f"filler name {n}",) for n in range(20)}


@dataclass(frozen=True)
class World:
    home: Path
    library: Path

    @property
    def plays(self) -> Path:
        return self.home / radio_cli.PLAYS

    @property
    def cache(self) -> Path:
        return self.home / home.MB_CACHE

    def songs(self, **names: tuple[str, ...]) -> None:
        """A manifest of one song per ISRC, and the export names each carries."""
        listed = {**FILLER, **names}
        tracks = tuple(track(position, isrc) for position, isrc in enumerate(listed))
        manifest.write(
            self.home / home.MANIFESTS / "evening.json",
            Manifest("evening", None, "listener", None, tracks),
        )
        with Cache.open(self.cache) as cache:
            cache.put_export_genres({isrc: held for isrc, held in listed.items() if held})
        for isrc in listed:
            self.hold(isrc)

    def hold(self, key: str) -> None:
        """A file in the library for ``key``, named as ``acquire`` names one."""
        path = self.library / "Artist" / f"Song [{key}].opus"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"not audio")

    def played(self, *sessions: tuple[float, list[str]]) -> None:
        """Sessions, each starting so many hours before the newest play, three minutes a play."""
        plays = [
            Play(NEWEST - int(hours * 3600) + 180 * at, isrc)
            for hours, isrcs in sessions
            for at, isrc in enumerate(isrcs)
        ]
        self.plays.parent.mkdir(parents=True, exist_ok=True)
        listening.write(self.plays, Record(NEWEST - 90 * 86400, tuple(sorted(plays))))

    def banned(self, *keys: str) -> None:
        """A ``banned.csv`` naming ``keys``, as the sync writes it."""
        bans = (
            banned.Ban(key, key, None, f"Banned {key}", ("Artist",), "2026-01-01T00:00:00Z", ())
            for key in keys
        )
        path = self.home / home.BANNED
        banned.write(path, banned.with_ban(path, *bans))

    def snapshot(self) -> dict[str, str]:
        return {
            str(path.relative_to(self.home)): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in sorted(self.home.rglob("*"))
            if path.is_file()
        }


def track(position: int, isrc: str) -> Track:
    return Track(
        position=position,
        isrc=isrc,
        spotify_id=None,
        title=f"Song {position}",
        artists=(f"Artist {position}",),
        album=None,
        album_artist=None,
        duration_ms=200_000,
        added_at=None,
    )


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> World:
    root = tmp_path / "home"
    (root / home.MANIFESTS).mkdir(parents=True)
    monkeypatch.setenv(home.HOME_VARIABLE, str(root))
    library = tmp_path / "music"
    monkeypatch.setenv(home.LIBRARY_ROOT_VARIABLE, str(library))
    return World(root, library)


def radio(capsys: pytest.CaptureFixture[str], code: int = EXIT_OK) -> str:
    assert main(["radio"]) == code
    return capsys.readouterr().out


def told(capsys: pytest.CaptureFixture[str]) -> list[str]:
    """What the run says about its slots and vibes: every line but the songs under a slot."""
    return [line for line in radio(capsys).splitlines() if not line.startswith("  ")]


A1, A2, B1, Z1 = "ZZA0Q2700001", "ZZA0Q2700002", "ZZB0Q2700001", "ZZZ0Q2700001"

#: A song a live manifest names that carries no genre name.
N1 = "ZZN0Q2700001"


def test_the_default_record_is_the_one_the_sync_keeps() -> None:
    assert f"{home.SYNC_STATE}/{listening.RECORD.as_posix()}" == radio_cli.PLAYS


# --- Scenario: sessions that sound alike make one vibe ------------------------


def test_sessions_that_sound_alike_make_one_vibe(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    world.songs(**{A1: ("aaa", "bbb"), A2: ("aaa",), B1: ("bbb",)})
    world.played((48, [A1, A2, B1] * 4), (1, [B1, A2, A1] * 4))

    out = radio(capsys)

    assert out.splitlines()[0] == (
        "radio-now-aaa: 24 plays in 2 sessions, last played 0 days before the newest play, "
        "12 of the last day's 12 plays; aaa 67%, bbb 67%"
    )


# --- Scenario: sessions that do not sound alike make two ----------------------


def test_sessions_with_no_name_in_common_are_two_vibes(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    world.songs(**{A1: ("aaa",), Z1: ("zzz",)})
    world.played((48, [A1] * 12), (1, [Z1] * 10))

    lines = told(capsys)

    assert lines[:2] == [
        "radio-now-zzz: 10 plays in 1 session, last played 0 days before the newest play, "
        "10 of the last day's 10 plays; zzz 100%",
        "radio-aaa: 12 plays in 1 session, last played 1 day before the newest play; aaa 100%",
    ]


# --- Scenario: a vibe is named for the name most of its plays carry -----------


def test_a_vibe_is_named_for_the_name_most_of_its_plays_carry(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    # 20 plays: 14 of songs carrying aaa, 9 of songs carrying bbb.
    world.songs(**{A1: ("aaa",), A2: ("aaa", "bbb"), B1: ("bbb",)})
    world.played((1, [A1] * 11 + [A2] * 3 + [B1] * 6))

    out = radio(capsys)

    assert out.splitlines()[0].endswith("; aaa 70%, bbb 45%")
    assert out.startswith("radio-now-aaa: 20 plays in 1 session, ")


# --- Scenario: a tie in the name goes to the rarer one (#244) -----------------


def test_a_tie_in_the_name_goes_to_the_rarer_one(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    # Every play carries aaa and bbb; aaa is on two more songs in the library.
    world.songs(**{A1: ("aaa", "bbb"), A2: ("aaa",), B1: ("aaa",)})
    world.played((1, [A1] * 12))

    out = radio(capsys)

    assert out.startswith("radio-now-bbb: 12 plays in 1 session, ")


# --- Scenario: the artist stands in only when the song has nothing (#244) -----


def test_a_song_with_no_name_is_named_by_its_artists_other_songs(world: World) -> None:
    named, genreless = (
        replace(track(at, isrc), artists=("Artist Shared",)) for at, isrc in enumerate((A1, A2))
    )
    manifest.write(
        world.home / home.MANIFESTS / "evening.json",
        Manifest("evening", None, "listener", None, (named, genreless)),
    )
    with Cache.open(world.cache) as cache:
        cache.put_export_genres({A1: ("aaa",)})

        names = radio_cli.song_names(radio_cli.song_credits(world.home / home.MANIFESTS), cache)

    key = identity.key_for(genreless)
    assert key is not None
    assert names[key] == {"aaa"}


# --- Scenario: an empty or missing record is said, not failed -----------------


def test_no_record_of_plays_is_no_listening(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    world.songs(**{A1: ("aaa",)})

    out = radio(capsys)

    assert out.startswith("No listening to go by: there is no record of plays at ")
    assert not world.plays.exists()


def test_a_record_with_no_plays_is_no_listening(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    world.songs(**{A1: ("aaa",)})
    world.played()

    out = radio(capsys)

    assert out.startswith("No listening to go by: the record of plays at ")
    assert out.rstrip().endswith("holds no plays.")


# --- The pre-mortem: no genre cache is said, and never made -------------------


def test_no_genre_cache_is_said_and_not_created(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    world.played((1, [A1] * 12))

    out = radio(capsys)

    assert out.startswith("No vibe can be named: there is no genre cache at ")
    assert "deadwax resolve --genres" in out
    assert not world.cache.exists()
    assert not world.cache.parent.joinpath("mb.sqlite-journal").exists()


@pytest.mark.parametrize("tables", [(), ("isrc_recording",)], ids=["empty", "before-222"])
def test_a_genre_cache_without_genre_tables_is_said_and_left_alone(
    world: World, capsys: pytest.CaptureFixture[str], tables: tuple[str, ...]
) -> None:
    world.songs(**{A1: ("aaa",)})
    world.played((1, [A1] * 12))
    world.cache.unlink()
    with closing(sqlite3.connect(world.cache)) as connection:
        for table in tables:
            connection.execute(f"CREATE TABLE {table} (isrc TEXT PRIMARY KEY)")
        connection.commit()
    before = world.cache.read_bytes()

    out = radio(capsys)

    assert out == (
        f"No vibe can be named: the genre cache at {world.cache} holds no genre names yet. "
        "Run 'deadwax resolve --genres' first.\n"
    )
    assert world.cache.read_bytes() == before
    assert [path.name for path in world.cache.parent.glob("mb.sqlite*")] == ["mb.sqlite"]


def test_no_named_vibe_is_said_with_what_was_mixed_and_unnamed(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    world.songs(**{A1: ("aaa",), N1: ()})
    world.played((1, [A1] * 2 + [N1] * 8))

    out = radio(capsys)

    assert out == (
        "No vibe could be named. 8 of the 10 plays are of songs with no genre name. "
        "Run 'deadwax resolve --genres' first. "
        "Of the 10 plays in the 30 days up to the newest of 10: "
        "10 in mixed vibes, 80% of songs with no genre name.\n"
    )


def test_the_run_writes_nothing_and_says_the_same_twice(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    world.songs(**{A1: ("aaa",), Z1: ("zzz",)})
    world.played((48, [A1] * 12), (1, [Z1] * 10))
    before = world.snapshot()

    first, second = radio(capsys), radio(capsys)

    assert first == second
    assert world.snapshot() == before


# --- Scenario: the dry run changes nothing (#247) -----------------------------


def test_the_dry_run_asks_nobody_and_writes_nothing_in_the_home_or_the_library(
    world: World,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With every setting the finished feature needs, the dry run still reads neither."""
    library = tmp_path / "library"
    (library / "Playlists").mkdir(parents=True)
    (library / "Artist 0" / "song.opus").parent.mkdir()
    (library / "Artist 0" / "song.opus").write_bytes(b"not audio")
    monkeypatch.setenv(home.LIBRARY_ROOT_VARIABLE, str(library))
    monkeypatch.setenv("NAVIDROME_URL", "http://navidrome.invalid:4533")
    monkeypatch.setenv("NAVIDROME_USER", "listener")
    monkeypatch.setenv("NAVIDROME_PASSWORD", "never-sent")
    asked: list[object] = []

    def refuse(*args: object, **kwargs: object) -> NoReturn:
        asked.append(args)
        raise AssertionError(f"the dry run asked something: {args!r}")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)
    monkeypatch.setattr(socket, "getaddrinfo", refuse)
    monkeypatch.setattr(subprocess, "Popen", refuse)
    world.songs(**{A1: ("aaa",), Z1: ("zzz",)})
    world.played((48, [A1] * 12), (1, [Z1] * 10))
    home_before = world.snapshot()
    library_before = sorted((str(path), path.stat().st_mtime_ns) for path in library.rglob("*"))

    out = radio(capsys)

    assert out.startswith("radio-now-zzz: ")
    assert asked == []
    assert world.snapshot() == home_before
    assert sorted((str(p), p.stat().st_mtime_ns) for p in library.rglob("*")) == library_before


# --- Scenario: the same inputs give the same vibes (#247) ---------------------


def test_the_same_inputs_give_the_same_vibes_from_a_fresh_copy(
    world: World,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two homes holding the same bytes print the same, so nothing but the inputs counts."""
    world.songs(**{A1: ("aaa", "bbb"), A2: ("aaa",), B1: ("bbb",), Z1: ("zzz",)})
    world.played((200, [Z1] * 12), (48, [A1, A2, B1] * 4), (1, [B1, A2, A1] * 4))
    first = radio(capsys)
    copy = tmp_path / "copy"
    shutil.copytree(world.home, copy)
    monkeypatch.setenv(home.HOME_VARIABLE, str(copy))

    second = radio(capsys)

    assert first == second
    assert first.count("\n") > 2


# --- Scenario: the same inputs give the same lists (#252) ---------------------


def full_lists(world: World) -> None:
    """A vibe with every pool full and a rediscover list, so every list is printed."""
    played = [f"ZZP0Q27{n:05d}" for n in range(15)]
    same = [f"ZZS0Q27{n:05d}" for n in range(10)]
    other = [f"ZZO0Q27{n:05d}" for n in range(45)]
    shelve(
        world,
        {
            **{isrc: f"Played {n}" for n, isrc in enumerate(played)},
            **{isrc: f"Played {n}" for n, isrc in enumerate(same)},
            **{isrc: f"Newcomer {n}" for n, isrc in enumerate(other)},
        },
    )
    world.played((48, played), (1, [Z1] * 10))


def test_the_same_inputs_give_the_same_lists_hours_apart(
    world: World, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Nothing but the newest play anchors a list: not the hour, nor a cached miss's age."""
    full_lists(world)
    hours = iter([0, 30])

    def at(offset: int) -> None:
        clock = float(NEWEST + 3600 + offset * 3600)

        class Moved(datetime):
            @classmethod
            def now(cls, tz: tzinfo | None = None) -> Moved:
                return cls.fromtimestamp(clock, tz)

        monkeypatch.setattr("time.time", lambda: clock)
        monkeypatch.setattr("deadwax.resolve.cache.datetime", Moved)

    at(next(hours))
    first = radio(capsys)
    at(next(hours))
    second = radio(capsys)

    assert first == second
    assert len(under(first, "radio-aaa")) == 50
    assert len(under(first, "radio-rediscover")) >= 20


def test_the_dry_run_with_full_lists_asks_nobody_and_writes_nothing(
    world: World, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(*args: object, **kwargs: object) -> NoReturn:
        raise AssertionError(f"the dry run asked something: {args!r}")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)
    monkeypatch.setattr(socket, "getaddrinfo", refuse)
    monkeypatch.setattr(subprocess, "Popen", refuse)
    full_lists(world)
    home_before = world.snapshot()
    library_before = sorted((str(p), p.stat().st_mtime_ns) for p in world.library.rglob("*"))

    out = radio(capsys)

    assert len(under(out, "radio-aaa")) == 50
    assert world.snapshot() == home_before
    assert sorted((str(p), p.stat().st_mtime_ns) for p in world.library.rglob("*")) == (
        library_before
    )


# --- Scenario: the switch turns it off (#247) ---------------------------------


def test_radio_switched_off_is_refused_naming_the_switch(
    world: World, capsys: pytest.CaptureFixture[str], caplog: pytest.LogCaptureFixture
) -> None:
    world.songs(**{A1: ("aaa",)})
    world.played((1, [A1] * 12))
    (world.home / features.CONFIG).write_text("[features]\nradio = false\n")
    before = world.snapshot()

    out = radio(capsys, EXIT_FAILURE)

    assert out == ""
    assert f"radio = false in {(world.home / features.CONFIG).absolute()}" in caplog.text
    assert "'radio = true' under [features]" in caplog.text
    assert world.snapshot() == before


# --- Scenario: a small or mixed vibe gets no slot (#245) ----------------------


def test_a_small_or_mixed_vibe_gets_no_slot(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    # Forty songs, eight carrying each of five names: no name on 30% of the 40 plays.
    spread = {f"ZZM0Q27{n:05d}": (f"mmm{n % 5}",) for n in range(40)}
    world.songs(**{A1: ("aaa",), Z1: ("sss",)}, **spread)
    world.played((1, [A1] * 12), (24, [Z1] * 6), (48, list(spread)))

    lines = told(capsys)

    slots = lines[:4]
    assert slots[0].startswith("radio-now-aaa: 12 plays in 1 session, ")
    assert slots[1:] == [f"vibe-{n}: no vibe to fill it." for n in (1, 2, 3)]
    assert not any("sss" in line or "mmm" in line for line in lines)
    assert lines[-1].startswith(
        "Of the 58 plays in the 30 days up to the newest of 58: 46 in mixed"
    )


# --- Scenario: now is what was played in the last day of listening (#245) -----


def test_now_is_what_was_played_in_the_last_day_of_listening(
    world: World, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    # The newest play is nine days old: the day that counts is the one before it.
    monkeypatch.setattr("time.time", lambda: float(NEWEST + 9 * listening.DAY_SECONDS))
    world.songs(**{A1: ("aaa",), B1: ("bbb",)})
    world.played((72, [B1] * 40), (10, [B1] * 4), (2, [A1] * 12))

    lines = told(capsys)

    assert lines[0].startswith("radio-now-aaa: 12 plays in 1 session, ")
    assert ", 12 of the last day's 16 plays; " in lines[0]
    assert lines[1].startswith("radio-bbb: 44 plays in 2 sessions, ")


# --- Scenario: the three strongest other vibes follow (#245) ------------------


def test_the_three_strongest_other_vibes_follow(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    a, b, c, d = "ZZA0Q2700001", "ZZB0Q2700001", "ZZC0Q2700001", "ZZD0Q2700001"
    world.songs(**{a: ("aaa",), b: ("bbb",), c: ("ccc",), d: ("ddd",)})
    world.played((21 * 24, [c] * 60), (48, [b] * 30), (36, [d] * 12), (2, [a] * 12))

    lines = told(capsys)

    assert [line.split(":")[0] for line in lines[:4]] == [
        "radio-now-aaa",
        "radio-bbb",
        "radio-ddd",
        "radio-ccc",
    ]


# --- Scenario: fewer vibes fill fewer slots (#245) ----------------------------


def test_fewer_vibes_fill_fewer_slots(world: World, capsys: pytest.CaptureFixture[str]) -> None:
    world.songs(**{A1: ("aaa",), Z1: ("zzz",)})
    world.played((48, [A1] * 12), (1, [Z1] * 10))

    lines = told(capsys)

    assert [line.split(":")[0] for line in lines[:2]] == ["radio-now-zzz", "radio-aaa"]
    assert lines[2:4] == ["vibe-2: no vibe to fill it.", "vibe-3: no vibe to fill it."]
    assert lines[4].startswith("radio-rediscover: ")
    assert len(lines) == 6


def test_a_named_vibe_past_the_slots_is_still_told(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    keys = {f"ZZ{letter.upper()}0Q2700001": letter * 3 for letter in "abcde"}
    world.songs(**{isrc: (name,) for isrc, name in keys.items()})
    world.played(
        *((hours, [isrc] * 10) for hours, isrc in zip((1, 30, 60, 90, 120), keys, strict=True))
    )

    lines = told(capsys)

    assert [line.split(":")[0] for line in lines[:4]] == [
        "radio-now-aaa",
        "radio-bbb",
        "radio-ccc",
        "radio-ddd",
    ]
    assert lines[4].startswith("radio-rediscover: ")
    assert lines[5].startswith("Another vibe, eee: 10 plays in 1 session, last played 4 days ")


# --- Scenario: a session of unnamed songs joins nothing (#246) ----------------


def test_a_session_of_unnamed_songs_joins_nothing(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    world.songs(**{A1: ("aaa",), N1: ()})
    world.played((48, [A1] * 12), (1, [N1] * 12))

    lines = told(capsys)

    assert lines[0].startswith("radio-now-aaa: 12 plays in 1 session, ")
    assert lines[-1] == (
        "Of the 24 plays in the 30 days up to the newest of 24: "
        "0 in mixed vibes, 50% of songs with no genre name."
    )


def test_plays_of_a_song_no_live_manifest_names_count_for_nothing(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    world.songs(**{A1: ("aaa",)})
    world.played((48, [A1] * 12), (1, ["ZZU0Q2700001"] * 12))

    lines = told(capsys)

    assert lines[0].startswith("radio-now-aaa: 12 plays in 1 session, ")
    assert lines[-1] == (
        "Of the 12 plays in the 30 days up to the newest of 12: "
        "0 in mixed vibes, 0% of songs with no genre name."
    )


# --- Scenario: a banned song's plays are ignored (#246) -----------------------


def test_a_banned_songs_plays_are_ignored(world: World, capsys: pytest.CaptureFixture[str]) -> None:
    # Still in a manifest, as between the ban and the sync's removal of it.
    world.songs(**{A1: ("aaa",), B1: ("bbb",)})
    world.played((48, [A1] * 12), (1, [B1] * 30))
    world.banned(B1)

    lines = told(capsys)

    assert lines[0].startswith("radio-now-aaa: 12 plays in 1 session, ")
    assert not any("bbb" in line for line in lines)
    assert lines[-1].startswith("Of the 12 plays in the 30 days up to the newest of 12: ")


# --- Scenario: a malformed banned.csv stops the command (#246) ----------------


def test_a_malformed_banned_csv_stops_the_command_naming_the_row(
    world: World, capsys: pytest.CaptureFixture[str], caplog: pytest.LogCaptureFixture
) -> None:
    world.songs(**{A1: ("aaa",)})
    world.played((1, [A1] * 12))
    world.banned(B1)
    path = world.home / home.BANNED
    path.write_text(path.read_text(encoding="utf-8") + "not a key,,,,,,\n", encoding="utf-8")
    before = world.snapshot()

    out = radio(capsys, EXIT_FAILURE)

    assert out == ""
    assert f"{path} line 3" in caplog.text
    assert world.snapshot() == before


# --- Scenario: a record from a newer deadwax is refused (#246) ----------------


@pytest.mark.parametrize(
    "text",
    [
        '{"version": 2, "begun": 1, "plays": []}',
        "{not json",
    ],
    ids=["newer", "not-json"],
)
def test_a_record_from_a_newer_deadwax_or_not_json_is_refused_and_left_alone(
    world: World,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
    text: str,
) -> None:
    world.songs(**{A1: ("aaa",)})
    world.plays.parent.mkdir(parents=True)
    world.plays.write_text(text, encoding="utf-8")
    before = world.plays.read_bytes()

    out = radio(capsys, EXIT_FAILURE)

    assert out == ""
    assert str(world.plays) in caplog.text
    assert world.plays.read_bytes() == before


# --- Scenario: the three pools fill their shares (#248) -----------------------


def test_the_three_pools_fill_their_shares(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    played = [f"ZZP0Q27{n:05d}" for n in range(15)]
    same = [f"ZZS0Q27{n:05d}" for n in range(10)]
    other = [f"ZZO0Q27{n:05d}" for n in range(25)]
    shelve(
        world,
        {
            **{isrc: f"Played {n}" for n, isrc in enumerate(played)},
            **{isrc: f"Played {n}" for n, isrc in enumerate(same)},
            **{isrc: f"Newcomer {n}" for n, isrc in enumerate(other)},
        },
    )
    world.played((48, played), (1, [Z1] * 10))

    out = radio(capsys)

    assert under(out, "radio-now-zzz") == [
        "no playlist: no song qualifies, and a playlist needs at least 20."
    ]
    pools = Counter(line.split(": ", 1)[0].split(". ", 1)[1] for line in under(out, "radio-aaa"))
    assert pools == {"familiar": 15, "same artists": 10, "other artists": 25}
    assert "Played 3 - Song " in out
    assert "Newcomer 24 - Song " in out


def test_songs_are_picked_only_from_files_the_library_holds(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    world.songs(**{A1: ("aaa",), A2: ("aaa",), Z1: ("zzz",)})
    world.played((48, [A1] * 12), (1, [Z1] * 10))
    for path in world.library.rglob(f"*{A2}*"):
        path.unlink()

    out = radio(capsys)

    assert under(out, "radio-aaa") == [
        "no playlist: only 1 song qualifies, and a playlist needs at least 20."
    ]


# --- Scenario: the dry run needs the library (#248) ---------------------------


def test_with_no_library_the_dry_run_refuses_naming_the_variable(
    world: World,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world.songs(**{A1: ("aaa",)})
    world.played((1, [A1] * 12))
    monkeypatch.delenv(home.LIBRARY_ROOT_VARIABLE)
    before = world.snapshot()

    out = radio(capsys, EXIT_FAILURE)

    assert out == ""
    assert f"{home.LIBRARY_ROOT_VARIABLE} is not set" in caplog.text
    assert "--library" in caplog.text
    assert world.snapshot() == before


def test_the_library_flag_stands_in_for_the_variable(
    world: World, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    world.songs(**{A1: ("aaa",), Z1: ("zzz",)})
    world.played((48, [A1] * 12), (1, [Z1] * 10))
    monkeypatch.delenv(home.LIBRARY_ROOT_VARIABLE)

    assert main(["radio", "--library", str(world.library)]) == EXIT_OK
    assert under(capsys.readouterr().out, "radio-aaa") == [
        "no playlist: only 1 song qualifies, and a playlist needs at least 20."
    ]


# --- Scenario: no more than two unplayed and two familiar songs by one first artist


def test_no_more_than_two_played_and_two_unplayed_songs_by_one_first_artist(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    played = [f"ZZP0Q27{n:05d}" for n in range(5)]
    unplayed = [f"ZZS0Q27{n:05d}" for n in range(9)]
    other = {f"ZZO0Q27{n:05d}": f"Newcomer {n}" for n in range(30)}
    shelve(world, {**dict.fromkeys([*played, *unplayed], "Big Name"), **other})
    world.played((48, played * 2), (1, [Z1] * 10))

    out = radio(capsys)

    songs = under(out, "radio-aaa")
    by_big = [line.split(": ", 1)[0].split(". ", 1)[1] for line in songs if "Big Name" in line]
    assert sorted(by_big) == ["familiar", "familiar", "same artists", "same artists"]


# --- Scenario: a short pool is made up by the others (#249) --------------------


def test_a_short_pool_is_made_up_by_the_others(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    played = [f"ZZP0Q27{n:05d}" for n in range(15)]
    same = [f"ZZS0Q27{n:05d}" for n in range(4)]
    other = [f"ZZO0Q27{n:05d}" for n in range(40)]
    shelve(
        world,
        {
            **{isrc: f"Played {n}" for n, isrc in enumerate(played)},
            **{isrc: f"Played {n}" for n, isrc in enumerate(same)},
            **{isrc: f"Newcomer {n}" for n, isrc in enumerate(other)},
        },
    )
    world.played((48, played), (1, [Z1] * 10))

    songs = under(radio(capsys), "radio-aaa")

    assert len(songs) == 50
    assert sum(": Newcomer " in line for line in songs) == 31


# --- Scenario: a playlist too short is not made (#249) -------------------------


def test_a_playlist_too_short_is_not_made_and_the_output_says_why(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    played = [f"ZZP0Q27{n:05d}" for n in range(12)]
    shelve(world, {isrc: f"Played {n}" for n, isrc in enumerate(played)})
    world.played((48, played), (1, [Z1] * 10))

    out = radio(capsys)

    assert under(out, "radio-aaa") == [
        "no playlist: only 12 songs qualify, and a playlist needs at least 20."
    ]


# --- Scenario: a song just played is left out (#250) ---------------------------


def test_a_song_just_played_is_in_no_radio_playlist(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    played = [f"ZZP0Q27{n:05d}" for n in range(25)]
    other = {f"ZZO0Q27{n:05d}": f"Newcomer {n}" for n in range(30)}
    just = "ZZJ0Q2700001"
    shelve(
        world,
        {**{isrc: f"Played {n}" for n, isrc in enumerate(played)}, just: "Just Heard", **other},
    )
    world.played((48, [just, *played]), (3, [just]), (1, [Z1] * 10))

    out = radio(capsys)

    assert len(under(out, "radio-aaa")) == 50
    assert "familiar: Played 24 - " in out
    assert "Just Heard" not in out


# --- Scenario: a banned song and a song with no file are never picked (#250) ----


def test_a_banned_song_and_a_song_with_no_file_are_never_picked(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    played = [f"ZZP0Q27{n:05d}" for n in range(15)]
    other = {f"ZZO0Q27{n:05d}": f"Newcomer {n}" for n in range(40)}
    # Sorting first, so among songs scoring alike they would be given first.
    gone, ban = "ZZA0Q2700001", "ZZA0Q2700002"
    shelve(
        world,
        {
            **{isrc: f"Played {n}" for n, isrc in enumerate(played)},
            gone: "Fileless",
            ban: "Banished",
            **other,
        },
    )
    for path in world.library.rglob(f"*{gone}*"):
        path.unlink()
    world.banned(ban)
    world.played((48, played), (1, [Z1] * 10))

    out = radio(capsys)

    songs = under(out, "radio-aaa")
    assert len(songs) == 50
    assert ": Newcomer 0 - " in out
    assert "Fileless" not in out
    assert "Banished" not in out


# --- Scenario: a song is given to one playlist only (#251) ---------------------


def test_a_song_is_given_to_the_earlier_slots_playlist_only(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    aaa = {f"ZZA0Q27{n:05d}": ("aaa",) for n in range(32)}
    bbb = {f"ZZB0Q27{n:05d}": ("bbb",) for n in range(32)}
    both = "ZZC0Q2700001"
    world.songs(**aaa, **bbb, **{both: ("aaa", "bbb")})
    title = f"Song {len(FILLER) + len(aaa) + len(bbb)}"
    world.played((48, list(aaa)[:12]), (1, list(bbb)[:12]))

    out = radio(capsys)

    assert len(under(out, "radio-now-bbb")) > 20
    assert len(under(out, "radio-aaa")) > 20
    assert [line for line in under(out, "radio-now-bbb") if line.endswith(f" - {title}")]
    assert not [line for line in under(out, "radio-aaa") if line.endswith(f" - {title}")]


def test_a_slot_too_short_to_make_leaves_its_songs_to_the_later_ones(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    played = [f"ZZP0Q27{n:05d}" for n in range(12)]
    newcomers = [f"ZZO0Q27{n:05d}" for n in range(10)]
    unplayed_zzz = [f"ZZY0Q27{n:05d}" for n in range(5)]
    shared = "ZZC0Q2700001"
    world.songs(
        **dict.fromkeys([*played, *newcomers], ("aaa",)),
        **dict.fromkeys([*unplayed_zzz, Z1], ("zzz",)),
        **{shared: ("aaa", "zzz")},
    )
    # The shared song credits the first played aaa song's artist, so aaa gives it
    # whatever it scores, and now's zzz would give it first.
    credited = {
        shared: ("Played 0", "Sharer"),
        **{isrc: (f"Played {n}",) for n, isrc in enumerate(played)},
    }
    listed = [*FILLER, *played, *newcomers, *unplayed_zzz, Z1, shared]
    rows = tuple(
        replace(track(at, isrc), artists=credited.get(isrc, (f"Other {at}",)))
        for at, isrc in enumerate(listed)
    )
    manifest.write(
        world.home / home.MANIFESTS / "evening.json",
        Manifest("evening", None, "listener", None, rows),
    )
    world.played((48, played), (1, [Z1] * 10))

    out = radio(capsys)

    assert under(out, "radio-now-zzz") == [
        "no playlist: only 6 songs qualify, and a playlist needs at least 20."
    ]
    assert [line for line in under(out, "radio-aaa") if ": Played 0, Sharer - " in line]


# --- Scenario: rediscover holds only songs never played in the record (#251) ----


def test_rediscover_holds_only_songs_never_played_and_none_a_slot_gave(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    played = [f"ZZP0Q27{n:05d}" for n in range(12)]
    unplayed = [f"ZZU0Q27{n:05d}" for n in range(80)]
    world.songs(**dict.fromkeys([*played, *unplayed], ("aaa",)))
    world.played((48, played), (1, played[:2]))
    titles = {isrc: f"Song {at}" for at, isrc in enumerate([*FILLER, *played, *unplayed])}

    out = radio(capsys)

    def given(playlist: str) -> set[str]:
        return {line.rsplit(" - ", 1)[1] for line in under(out, playlist)}

    rediscovered = given("radio-rediscover")
    assert len(rediscovered) == 80 - (50 - 10)
    assert rediscovered <= {titles[isrc] for isrc in unplayed}
    assert not rediscovered & given("radio-now-aaa")
    assert all(
        line.split(". ", 1)[1].startswith("aaa: ") for line in under(out, "radio-rediscover")
    )


# --- Scenario: neighbours do not share an artist where that can be avoided (#251)


def test_two_songs_by_one_first_artist_are_not_neighbours(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    played = [f"ZZP0Q27{n:05d}" for n in range(15)]
    other = [f"ZZO0Q27{n:05d}" for n in range(35)]
    credited = {
        **{isrc: f"Played {n}" for n, isrc in enumerate(played)},
        **{isrc: f"Newcomer {n}" for n, isrc in enumerate(other)},
    }
    # The second and third other-artist songs, which dealing alone puts side by side.
    credited[other[1]] = credited[other[2]] = "Twin"
    shelve(world, credited)
    world.played((48, played), (1, [Z1] * 10))

    songs = under(radio(capsys), "radio-aaa")

    assert len(songs) == 50
    twins = [at for at, line in enumerate(songs) if ": Twin - " in line]
    assert len(twins) == 2
    assert twins[1] - twins[0] > 1


def shelve(world: World, credited: dict[str, str]) -> None:
    """One manifest: each of ``credited``'s songs by its one artist and carrying aaa, and Z1 zzz.

    Every filler song is by an artist of its own, so none is a vibe's artist.
    """
    world.songs(**{isrc: ("aaa",) for isrc in credited}, **{Z1: ("zzz",)})
    rows = tuple(
        replace(track(at, isrc), artists=(credited.get(isrc, f"Filler {at}"),))
        for at, isrc in enumerate([*FILLER, *credited, Z1])
    )
    manifest.write(
        world.home / home.MANIFESTS / "evening.json",
        Manifest("evening", None, "listener", None, rows),
    )


def under(out: str, playlist: str) -> list[str]:
    """The song lines printed under ``playlist``'s slot line, without their indent."""
    lines = out.splitlines()
    start = next(at for at, line in enumerate(lines) if line.startswith(f"{playlist}: "))
    found: list[str] = []
    for line in lines[start + 1 :]:
        if not line.startswith("  "):
            break
        found.append(line[2:])
    return found
