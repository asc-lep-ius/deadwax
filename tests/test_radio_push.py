"""``deadwax radio --once`` against the fake Navidrome: five playlists, as views (#254).

Every manifest, play and genre name here is invented.
"""

from __future__ import annotations

import json
import logging
import shutil
import subprocess
from copy import deepcopy
from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING, cast

import pytest
from fake_navidrome import GUEST, GUEST_PASSWORD, OWNER, PASSWORD, URL, FakeNavidrome
from test_radio_acceptance import FILLER, NEWEST, World, under

from deadwax import home
from deadwax.cli import main
from deadwax.command import EXIT_FAILURE, EXIT_OK
from deadwax.radio import cli as radio_cli
from deadwax.radio import push, state
from deadwax.radio.picks import MIN_SIZE
from deadwax.snapshot import transport as transport_module
from deadwax.sync.identify import Catalogue
from deadwax.sync.repository import DATA_GITIGNORE
from deadwax.sync.subsonic import Credentials, Song, Subsonic

if TYPE_CHECKING:
    from pathlib import Path

#: Each vibe's genre name, the hours before the newest play its session started,
#: and the slot it fills: the strongest after now's take vibe-1 to vibe-3.
VIBES = {"aaa": (1, "now"), "bbb": (30, "vibe-1"), "ccc": (54, "vibe-2"), "ddd": (78, "vibe-3")}
PLAYED = 15
UNPLAYED = 50
NAMES = {
    "now": "radio-now-aaa",
    "vibe-1": "radio-bbb",
    "vibe-2": "radio-ccc",
    "vibe-3": "radio-ddd",
    "rediscover": "radio-rediscover",
}


FILLER_KEY = next(iter(FILLER))

#: When every build here runs, unless a test moves the clock: mid-morning, so
#: the radio day is the calendar date.
NOW = datetime(2026, 12, 12, 9, 0)
TODAY = NOW.date()


def isrc(genre: str, kind: str, n: int) -> str:
    return f"ZZ{genre[0].upper()}{kind}Q27{n:05d}"


class Radio:
    """A home with four vibes' worth of plays, and a Navidrome listing every song in it."""

    def __init__(
        self,
        world: World,
        server: FakeNavidrome,
        vibes: dict[str, tuple[int, str]] = VIBES,
        unplayed: int = UNPLAYED,
    ) -> None:
        self.world = world
        self.server = server
        #: The local time a build reads as now.
        self.now = NOW
        names: dict[str, tuple[str, ...]] = {}
        sessions: list[tuple[float, list[str]]] = []
        for genre, (hours, _) in vibes.items():
            played = [isrc(genre, "P", n) for n in range(PLAYED)]
            names.update(dict.fromkeys(played, (genre,)))
            names.update({isrc(genre, "U", n): (genre,) for n in range(unplayed)})
            sessions.append((hours, played))
        world.songs(**names)
        world.played(*sessions)
        #: Every song's position in the manifest, which names its title.
        self.order = [*FILLER, *names]
        self.by_title = {f"Song {at}": key for at, key in enumerate(self.order)}
        self.song_ids = {
            key: server.add_song(key, f"Song {at}", f"Artist {at}")
            for at, key in enumerate(self.order)
        }
        self.keys_of = {song_id: key for key, song_id in self.song_ids.items()}

    def expected(self, out: str, playlist: str) -> list[str]:
        """The keys the run printed under ``playlist``, in order."""
        return [self.by_title[line.rsplit(" - ", 1)[1]] for line in under(out, playlist)]

    def held(self, playlist_id: str) -> list[str]:
        return [self.keys_of[song_id] for song_id in self.server.entries(playlist_id)]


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


def served(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    vibes: dict[str, tuple[int, str]],
    unplayed: int = UNPLAYED,
) -> Radio:
    """A :class:`Radio` of ``vibes`` whose Navidrome every ``--once`` talks to."""
    server = FakeNavidrome()
    monkeypatch.setattr(transport_module, "UrllibTransport", lambda: server)
    env_file = world.home / home.ENV_FILE
    env_file.parent.mkdir(parents=True, exist_ok=True)
    env_file.write_text(
        f"NAVIDROME_URL={URL}\nNAVIDROME_USER={OWNER}\nNAVIDROME_PASSWORD={PASSWORD}\n"
    )
    env_file.chmod(0o600)
    for variable in ("NAVIDROME_URL", "NAVIDROME_USER", "NAVIDROME_PASSWORD", "RADIO_HOUR"):
        monkeypatch.delenv(variable, raising=False)
    radio = Radio(world, server, vibes, unplayed)
    monkeypatch.setattr(radio_cli, "clock", lambda: radio.now)
    return radio


def once(capsys: pytest.CaptureFixture[str], code: int = EXIT_OK) -> str:
    assert main(["radio", "--once"]) == code
    return capsys.readouterr().out


def marked(server: FakeNavidrome, slot: str) -> list[str]:
    """The IDs of every playlist carrying ``slot``'s marker."""
    return [p.id for p in server.playlists.values() if push.marker(slot) in p.comment.split()]


# --- Scenario: the first build makes the playlists ----------------------------


def test_the_first_build_makes_five_private_playlists_holding_the_lists(
    radio: Radio, capsys: pytest.CaptureFixture[str]
) -> None:
    out = once(capsys)

    playlists = list(radio.server.playlists.values())
    assert sorted(p.name for p in playlists) == sorted(NAMES.values())
    for slot, name in NAMES.items():
        (stored,) = [p for p in playlists if p.name == name]
        assert stored.owner == OWNER
        assert stored.comment.split()[-1] == f"deadwax-radio:{slot}"
        assert not stored.public
        assert len(radio.expected(out, name)) >= 20
        assert radio.held(stored.id) == radio.expected(out, name)
        assert f"{name}: created in Navidrome with {len(stored.entries)} songs." in out


def test_a_new_playlist_is_private_before_any_song_is_put_in_it(
    radio: Radio, capsys: pytest.CaptureFixture[str]
) -> None:
    """The server makes a new playlist public; one holding the owner's songs never is."""
    assert radio.server.new_playlists_public

    once(capsys)

    assert radio.server.filled_while_public == []
    assert radio.server.calls.count("createPlaylist") == 10


def test_the_comment_dates_the_newest_play_it_was_built_from(
    radio: Radio, capsys: pytest.CaptureFixture[str]
) -> None:
    """The operator's pre-mortem: a record that stopped growing shows in the comment."""
    once(capsys)

    day = date.fromtimestamp(NEWEST).isoformat()
    assert all(day in p.comment for p in radio.server.playlists.values())


# --- Scenario: the next build reuses each slot's playlist --------------------


def test_the_next_build_reuses_the_slots_playlist_and_renames_it(
    radio: Radio, capsys: pytest.CaptureFixture[str]
) -> None:
    kept = radio.server.add_playlist(
        "radio-aaa",
        [radio.song_ids[FILLER_KEY]],
        comment=push.comment_for("vibe-1", date(2026, 1, 1)),
    )

    out = once(capsys)

    assert marked(radio.server, "vibe-1") == [kept]
    stored = radio.server.playlists[kept]
    assert stored.name == "radio-bbb"
    assert radio.held(kept) == radio.expected(out, "radio-bbb")
    assert "radio-bbb: refilled in Navidrome with" in out
    assert (
        json.loads((radio.world.home / home.RADIO_STATE).read_text())["playlists"]["vibe-1"] == kept
    )


def test_a_second_build_creates_nothing(radio: Radio, capsys: pytest.CaptureFixture[str]) -> None:
    once(capsys)
    first = {p.id: p.name for p in radio.server.playlists.values()}
    radio.server.calls.clear()

    once(capsys)

    assert {p.id: p.name for p in radio.server.playlists.values()} == first
    assert all(len(marked(radio.server, slot)) == 1 for slot in NAMES)
    assert radio.server.calls.count("createPlaylist") == len(NAMES)


def test_another_accounts_playlist_with_the_marker_is_not_the_slots(
    radio: Radio, capsys: pytest.CaptureFixture[str]
) -> None:
    theirs = radio.server.add_playlist(
        "radio-now-aaa",
        [],
        owner="friend",
        public=True,
        comment=push.comment_for("now", date.today()),
    )

    once(capsys)

    assert radio.server.playlists[theirs].entries == []
    assert len(marked(radio.server, "now")) == 2


# --- Scenario: nothing in the home changes but the radio cache ---------------


def git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(root), *args], check=True, capture_output=True, text=True
    ).stdout


def committed(root: Path) -> str:
    """``root`` made a repo with everything in it committed; its HEAD."""
    (root / ".gitignore").write_text(DATA_GITIGNORE, encoding="utf-8")
    git(root, "init", "-q", "-b", "main")
    git(root, "add", "-A")
    git(root, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-qm", "home")
    return git(root, "rev-parse", "HEAD")


def test_nothing_in_the_home_changes_but_the_radio_cache(
    radio: Radio, capsys: pytest.CaptureFixture[str]
) -> None:
    root = radio.world.home
    committed(root)
    before = radio.world.snapshot()
    library_before = sorted(str(p) for p in radio.world.library.rglob("*"))

    once(capsys)

    after = radio.world.snapshot()
    changed = {path for path in before.keys() | after.keys() if before.get(path) != after.get(path)}
    assert changed == {home.RADIO_STATE, "cache/radio/.lock"}
    assert git(root, "status", "--porcelain") == ""
    assert sorted(str(p) for p in radio.world.library.rglob("*")) == library_before
    assert not [p for p in (*root.rglob("*.m3u8"), *radio.world.library.rglob("*.m3u8"))]


def test_the_state_holds_keys_and_playlist_ids_only(
    radio: Radio, capsys: pytest.CaptureFixture[str]
) -> None:
    once(capsys)

    text = (radio.world.home / home.RADIO_STATE).read_text()
    ids = {slot: marked(radio.server, slot)[0] for slot in NAMES}
    given = {slot: radio.held(ids[slot]) for slot in NAMES}
    assert json.loads(text) == {
        "version": state.VERSION,
        "playlists": ids,
        "days": [{"day": TODAY.isoformat(), "finished": True, "given": given}],
    }
    for song_id in radio.song_ids.values():
        assert f'"{song_id}"' not in text
    assert "Song " not in text
    assert "Artist " not in text


# --- Scenario: the settings are checked first --------------------------------


@pytest.mark.parametrize(
    ("lines", "named"),
    [
        ("", "NAVIDROME_URL, NAVIDROME_USER, NAVIDROME_PASSWORD are unset"),
        (f"NAVIDROME_URL={URL}\nNAVIDROME_USER={OWNER}\n", "NAVIDROME_PASSWORD is unset"),
        (
            f"NAVIDROME_URL={URL}\nNAVIDROME_USER={OWNER}\nNAVIDROME_PASSWORD={PASSWORD}\n"
            "RADIO_HOUR=24\n",
            "RADIO_HOUR='24' is not an hour from 0 to 23",
        ),
    ],
)
def test_the_settings_are_checked_before_any_request(
    radio: Radio,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
    lines: str,
    named: str,
) -> None:
    (radio.world.home / home.ENV_FILE).write_text(lines)

    with caplog.at_level(logging.ERROR):
        once(capsys, EXIT_FAILURE)

    assert named in caplog.text
    assert radio.server.calls == []
    assert not (radio.world.home / home.RADIO_STATE).exists()


def test_without_once_the_dry_run_asks_nobody(
    radio: Radio, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["radio"]) == EXIT_OK

    assert "radio-now-aaa: " in capsys.readouterr().out
    assert radio.server.calls == []
    assert not (radio.world.home / home.RADIO_STATE).exists()


@pytest.mark.parametrize(("raw", "hour"), [("", 5), ("0", 0), ("23", 23), (" 7 ", 7)])
def test_the_radio_hour_is_a_whole_hour_from_0_to_23(raw: str, hour: int) -> None:
    assert radio_cli.radio_hour({"RADIO_HOUR": raw}) == hour
    assert radio_cli.radio_hour({}) == radio_cli.DEFAULT_HOUR


@pytest.mark.parametrize("raw", ["24", "-1", "5.5", "five", "٣"])
def test_any_other_radio_hour_is_refused_by_name(raw: str) -> None:
    with pytest.raises(radio_cli.Refused, match="RADIO_HOUR"):
        radio_cli.radio_hour({"RADIO_HOUR": raw})


# --- Names --------------------------------------------------------------------


@pytest.mark.parametrize(
    ("genre", "name"),
    [
        ("drum and bass", "drum and bass"),
        ("  ac/dc\\core\x00\x1b\n ", "acdccore"),
        ("x" * 80, "x" * push.NAME_LIMIT),
    ],
)
def test_a_genre_name_is_cleaned_and_cut(genre: str, name: str) -> None:
    assert push.cleaned(genre) == name


def test_the_playlist_names_follow_the_slot() -> None:
    assert push.playlist_name("now", "dub") == "radio-now-dub"
    assert push.playlist_name("vibe-2", "dub/techno") == "radio-dubtechno"
    assert push.playlist_name("vibe-3", "//") == "radio-vibe-3"


# --- Scenario: a slot is found by its marker alone (#255) --------------------


def state_of(radio: Radio) -> dict[str, str]:
    return json.loads((radio.world.home / home.RADIO_STATE).read_text())["playlists"]


def name_in_state(radio: Radio, slot: str, playlist_id: str) -> None:
    state.save(radio.world.home / home.RADIO_STATE, state.State().seen(slot, playlist_id))


def test_a_slot_is_found_by_its_marker_with_no_state_and_a_new_name(
    radio: Radio, capsys: pytest.CaptureFixture[str]
) -> None:
    once(capsys)
    (now,) = marked(radio.server, "now")
    (radio.world.home / home.RADIO_STATE).unlink()
    radio.server.rename(now, "morning")
    radio.server.edit(now, [radio.song_ids[FILLER_KEY]])

    out = once(capsys)

    assert marked(radio.server, "now") == [now]
    assert radio.server.playlists[now].name == "radio-now-aaa"
    assert radio.held(now) == radio.expected(out, "radio-now-aaa")
    assert state_of(radio)["now"] == now
    assert len(radio.server.playlists) == len(NAMES)


def test_a_state_naming_a_gone_playlist_costs_nothing(
    radio: Radio, capsys: pytest.CaptureFixture[str]
) -> None:
    """A re-encoded ID: the state names what no longer exists, the marker still finds it."""
    kept = radio.server.add_playlist("x", [], comment=push.comment_for("now", date(2026, 1, 1)))
    name_in_state(radio, "now", "pl-before-reencoding")

    once(capsys)

    assert marked(radio.server, "now") == [kept]
    assert state_of(radio)["now"] == kept


# --- Scenario: only a marked playlist is deleted or refilled -----------------


def test_an_unmarked_namesake_is_untouched_and_radio_makes_its_own(
    radio: Radio, capsys: pytest.CaptureFixture[str]
) -> None:
    mine = radio.server.add_playlist(
        "radio-rediscover", [radio.song_ids[FILLER_KEY]], comment="my own digging"
    )
    before = deepcopy(radio.server.playlists[mine])

    out = once(capsys)

    assert radio.server.playlists[mine] == before
    (made,) = marked(radio.server, "rediscover")
    assert made != mine
    assert radio.server.playlists[made].name == "radio-rediscover"
    assert radio.held(made) == radio.expected(out, "radio-rediscover")


@pytest.mark.parametrize(
    ("name", "comment", "owner"),
    [
        ("radio-ccc", "my own notes", OWNER),
        ("morning", "", OWNER),
        ("radio-ccc", "", "friend"),
    ],
)
def test_a_playlist_the_state_names_is_not_taken_unless_a_leftover(
    radio: Radio, capsys: pytest.CaptureFixture[str], name: str, comment: str, owner: str
) -> None:
    """Not a radio name, a comment of someone's or another account's: never refilled."""
    theirs = radio.server.add_playlist(
        name, [radio.song_ids[FILLER_KEY]], comment=comment, owner=owner, public=True
    )
    name_in_state(radio, "vibe-2", theirs)
    before = deepcopy(radio.server.playlists[theirs])

    once(capsys)

    assert radio.server.playlists[theirs] == before
    (made,) = marked(radio.server, "vibe-2")
    assert made != theirs
    assert state_of(radio)["vibe-2"] == made


# --- Scenario: two playlists with one slot's marker --------------------------


def two_marked(radio: Radio) -> tuple[str, str]:
    comment = push.comment_for("now", date(2026, 1, 1))
    song = radio.song_ids[FILLER_KEY]
    first = radio.server.add_playlist("radio-now-old", [song], comment=comment)
    second = radio.server.add_playlist("radio-now-older", [song], comment=comment)
    assert first < second
    return first, second


@pytest.mark.parametrize("state_names", ["second", "neither"])
def test_of_two_marked_playlists_the_states_or_else_the_smallest_is_refilled(
    radio: Radio,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
    state_names: str,
) -> None:
    first, second = two_marked(radio)
    if state_names == "second":
        name_in_state(radio, "now", second)
        used, left = second, first
    else:
        name_in_state(radio, "now", "pl-neither")
        used, left = first, second
    before = deepcopy(radio.server.playlists[left])

    with caplog.at_level(logging.WARNING):
        out = once(capsys)

    assert radio.server.playlists[left] == before
    assert radio.server.playlists[used].name == "radio-now-aaa"
    assert radio.held(used) == radio.expected(out, "radio-now-aaa")
    assert state_of(radio)["now"] == used
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    (logged,) = [line for line in warnings if left in line]
    assert before.name in logged
    assert "left untouched" in logged


# --- Scenario: a playlist created but never marked is reused -----------------


def test_a_playlist_created_and_never_marked_is_marked_and_filled(
    radio: Radio, capsys: pytest.CaptureFixture[str]
) -> None:
    """What the last build left when it failed between createPlaylist and the marking."""
    leftover = radio.server.add_playlist("radio-ccc", [], public=True)
    name_in_state(radio, "vibe-2", leftover)

    out = once(capsys)

    assert marked(radio.server, "vibe-2") == [leftover]
    stored = radio.server.playlists[leftover]
    assert stored.comment == push.comment_for("vibe-2", date.fromtimestamp(NEWEST))
    assert not stored.public
    assert radio.held(leftover) == radio.expected(out, "radio-ccc")
    assert [p.name for p in radio.server.playlists.values()].count("radio-ccc") == 1
    assert len(radio.server.playlists) == len(NAMES)
    assert radio.server.filled_while_public == []


def test_a_build_that_failed_before_marking_leaves_one_playlist_for_the_slot(
    radio: Radio, capsys: pytest.CaptureFixture[str]
) -> None:
    """The failure itself, then the next build: no second playlist for the slot."""

    def refuse() -> None:
        if radio.server.calls.count("createPlaylist") == 1:
            raise PermissionError("the server stopped answering")

    radio.server.before["updatePlaylist"] = refuse
    once(capsys, EXIT_FAILURE)
    (leftover,) = radio.server.playlists
    assert radio.server.playlists[leftover].comment == ""
    assert state_of(radio) == {"now": leftover}
    radio.server.before.pop("updatePlaylist", None)

    once(capsys)

    assert marked(radio.server, "now") == [leftover]
    assert len(radio.server.playlists) == len(NAMES)


# --- Scenario: an edit lasts until the next build (#256) ---------------------


def test_an_edit_lasts_until_the_next_build(
    radio: Radio, capsys: pytest.CaptureFixture[str]
) -> None:
    once(capsys)
    (vibe_1,) = marked(radio.server, "vibe-1")
    edited = [*radio.server.entries(vibe_1)[3:], radio.song_ids[FILLER_KEY]]
    radio.server.edit(vibe_1, edited)
    radio.server.playlists[vibe_1].public = True

    out = once(capsys)

    stored = radio.server.playlists[vibe_1]
    assert radio.held(vibe_1) == radio.expected(out, "radio-bbb")
    assert radio.server.entries(vibe_1) != edited
    assert not stored.public
    assert marked(radio.server, "vibe-1") == [vibe_1]


# --- Scenario: an empty slot loses its playlist (#256) -----------------------

THREE_VIBES = {genre: VIBES[genre] for genre in ("aaa", "bbb", "ccc")}


def test_an_empty_slot_loses_its_playlist(
    world: World, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    three = served(world, monkeypatch, THREE_VIBES)
    stale = three.server.add_playlist(
        "radio-ddd",
        [three.song_ids[FILLER_KEY]],
        comment=push.comment_for("vibe-3", date(2026, 1, 1)),
    )
    name_in_state(three, "vibe-3", stale)
    head = committed(three.world.home)
    manifests = {p: p.read_bytes() for p in (three.world.home / home.MANIFESTS).glob("*.json")}

    out = once(capsys)

    assert stale not in three.server.playlists
    assert marked(three.server, "vibe-3") == []
    assert "vibe-3" not in state_of(three)
    assert git(three.world.home, "rev-parse", "HEAD") == head
    assert git(three.world.home, "status", "--porcelain") == ""
    assert {
        p: p.read_bytes() for p in (three.world.home / home.MANIFESTS).glob("*.json")
    } == manifests
    assert "radio-ddd: deleted in Navidrome, the vibe-3 slot is empty: no vibe fills it." in out
    assert sorted(p.name for p in three.server.playlists.values()) == sorted(
        name for slot, name in NAMES.items() if slot != "vibe-3"
    )


def test_an_empty_slot_with_no_playlist_deletes_nothing(
    world: World, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    three = served(world, monkeypatch, THREE_VIBES)
    mine = three.server.add_playlist("radio-ddd", [three.song_ids[FILLER_KEY]], comment="mine")
    before = deepcopy(three.server.playlists[mine])

    out = once(capsys)

    assert three.server.playlists[mine] == before
    assert "deletePlaylist" not in three.server.calls
    assert "The vibe-3 slot is empty: no vibe fills it." in out


# --- Scenario: a song the server does not list is dropped (#256) -------------


def test_a_song_the_server_does_not_list_is_dropped_and_the_rest_kept_in_order(
    radio: Radio, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["radio"]) == EXIT_OK
    wanted = radio.expected(capsys.readouterr().out, "radio-ccc")
    gone = wanted[1:8:2]
    radio.server.unlisted.update(radio.song_ids[key] for key in gone)

    out = once(capsys)

    assert radio.expected(out, "radio-ccc") == wanted
    (vibe_2,) = marked(radio.server, "vibe-2")
    assert radio.held(vibe_2) == [key for key in wanted if key not in gone]
    kept = len(wanted) - len(gone)
    assert (
        f"radio-ccc: created in Navidrome with {kept} songs, "
        f"{len(gone)} the server lists no song for left out." in out
    )


# --- Scenario: a list the server cannot fill is an empty slot (#256) ---------


def test_a_list_the_server_cannot_fill_makes_no_playlist(
    radio: Radio, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["radio"]) == EXIT_OK
    wanted = radio.expected(capsys.readouterr().out, "radio-ddd")
    radio.server.unlisted.update(radio.song_ids[key] for key in wanted[12:])

    out = once(capsys)

    assert marked(radio.server, "vibe-3") == []
    assert "radio-ddd" not in [p.name for p in radio.server.playlists.values()]
    assert all(len(marked(radio.server, slot)) == 1 for slot in NAMES if slot != "vibe-3")
    assert (
        f"The vibe-3 slot is empty: the server lists only 12 of its {len(wanted)} songs, "
        f"{len(wanted) - 12} left out, and a playlist needs at least {MIN_SIZE}." in out
    )


def test_a_list_the_server_cannot_fill_deletes_the_slots_playlist(
    radio: Radio, capsys: pytest.CaptureFixture[str]
) -> None:
    once(capsys)
    (vibe_3,) = marked(radio.server, "vibe-3")
    wanted = radio.held(vibe_3)
    radio.server.unlisted.update(radio.song_ids[key] for key in wanted[12:])

    out = once(capsys)

    assert vibe_3 not in radio.server.playlists
    assert "vibe-3" not in state_of(radio)
    assert "radio-ddd: deleted in Navidrome, the vibe-3 slot is empty: " in out


def test_a_thin_list_with_nothing_dropped_says_how_few_qualify(
    radio: Radio, capsys: pytest.CaptureFixture[str]
) -> None:
    """A vibe that fills its slot with too few songs is not a slot no vibe fills."""
    once(capsys)
    (vibe_3,) = marked(radio.server, "vibe-3")
    kept = set(radio.held(vibe_3)[:12])
    for key in radio.order:
        if key.startswith("ZZD") and key not in kept:
            (radio.world.library / "Artist" / f"Song [{key}].opus").unlink()

    out = once(capsys)

    assert under(out, "radio-ddd") == [
        f"no playlist: only 12 songs qualify, and a playlist needs at least {MIN_SIZE}."
    ]
    assert vibe_3 not in radio.server.playlists
    assert (
        f"radio-ddd: deleted in Navidrome, the vibe-3 slot is empty: only 12 songs qualify, "
        f"and a playlist needs at least {MIN_SIZE}." in out
    )


def test_an_empty_slot_leaves_its_unmarked_leftover_and_no_later_slot_claims_it(
    world: World, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A playlist a build created and never marked; the state names it for two slots (#270)."""
    three = served(world, monkeypatch, THREE_VIBES)
    leftover = three.server.add_playlist("radio-ddd", [], public=True)
    before = deepcopy(three.server.playlists[leftover])
    state.save(
        three.world.home / home.RADIO_STATE,
        state.State().seen("vibe-3", leftover).seen("rediscover", leftover),
    )

    out = once(capsys)

    assert three.server.playlists[leftover] == before
    assert "deletePlaylist" not in three.server.calls
    assert "vibe-3" not in state_of(three)
    assert (
        f"radio-ddd ({leftover}): left on the server, unmarked, and no longer the vibe-3 "
        "slot's, which is empty: no vibe fills it. "
        "Delete it in Navidrome if you do not want it." in out
    )
    (rediscover,) = marked(three.server, "rediscover")
    assert state_of(three)["rediscover"] == rediscover != leftover
    assert three.held(rediscover) == three.expected(out, "radio-rediscover")


def test_a_left_leftover_stays_beside_the_playlist_a_later_build_makes_for_its_slot(
    radio: Radio, capsys: pytest.CaptureFixture[str]
) -> None:
    """Forgotten, the leftover is the owner's to delete: the slot's next build makes its own."""
    leftover = radio.server.add_playlist("radio-ddd", [])
    name_in_state(radio, "vibe-3", leftover)
    ddd = {song_id for key, song_id in radio.song_ids.items() if key.startswith("ZZD")}
    radio.server.unlisted.update(ddd)

    first = once(capsys)
    assert f"radio-ddd ({leftover}): left on the server, unmarked" in first
    assert "vibe-3" not in state_of(radio)
    radio.server.unlisted.difference_update(ddd)
    out = once(capsys)

    (vibe_3,) = marked(radio.server, "vibe-3")
    assert state_of(radio)["vibe-3"] == vibe_3 != leftover
    assert radio.server.playlists[leftover].comment == ""
    assert radio.server.entries(leftover) == []
    assert sorted(p.id for p in radio.server.playlists.values() if p.name == "radio-ddd") == sorted(
        [leftover, vibe_3]
    )
    assert "radio-ddd: created in Navidrome" in out
    assert "deletePlaylist" not in radio.server.calls


# --- Scenarios: a build refuses before any change (#257) ---------------------

#: What a refused build logs, after saying why.
LEFT = radio_cli.LEFT_AS_THEY_WERE


def built_before(radio: Radio, capsys: pytest.CaptureFixture[str]) -> dict[str, object]:
    """Five radio playlists from an earlier build, as the server and the state hold them."""
    once(capsys)
    radio.server.calls.clear()
    return {"playlists": deepcopy(radio.server.playlists), "state": state_of(radio)}


def as_it_was(radio: Radio, before: dict[str, object]) -> None:
    assert radio.server.playlists == before["playlists"]
    assert state_of(radio) == before["state"]
    assert radio.server.writes == []
    assert "deletePlaylist" not in radio.server.calls


def test_a_server_that_lists_nothing_changes_nothing(
    radio: Radio, capsys: pytest.CaptureFixture[str], caplog: pytest.LogCaptureFixture
) -> None:
    before = built_before(radio, capsys)
    radio.server.unlisted.update(radio.server.songs)

    with caplog.at_level(logging.ERROR):
        once(capsys, EXIT_FAILURE)

    as_it_was(radio, before)
    assert f"The radio build failed: Navidrome listed no songs at all. {LEFT}" in caplog.text


def test_a_server_that_lists_too_little_changes_nothing(
    radio: Radio, capsys: pytest.CaptureFixture[str], caplog: pytest.LogCaptureFixture
) -> None:
    """Only aaa's songs are listed: a quarter of what the build picked, or about."""
    before = built_before(radio, capsys)
    radio.server.unlisted.update(
        song_id for key, song_id in radio.song_ids.items() if not key.startswith("ZZA")
    )

    with caplog.at_level(logging.ERROR):
        once(capsys, EXIT_FAILURE)

    as_it_was(radio, before)
    assert "fewer than half" in caplog.text
    assert LEFT in caplog.text


@pytest.mark.parametrize("missing", [True, False], ids=["missing", "empty"])
def test_a_missing_library_changes_nothing(
    radio: Radio,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
    missing: bool,
) -> None:
    before = built_before(radio, capsys)
    shutil.rmtree(radio.world.library)
    if not missing:
        radio.world.library.mkdir()

    with caplog.at_level(logging.ERROR):
        once(capsys, EXIT_FAILURE)

    as_it_was(radio, before)
    assert radio.server.calls == []
    assert (
        f"The radio build failed: the library at {radio.world.library} holds no songs. {LEFT}"
        in caplog.text
    )


def catalogue_listing(*keys: str) -> Catalogue:
    """A server's listing that places exactly ``keys``."""
    return Catalogue(
        [
            Song(f"s{n}", None, (), None, None, None, (key,), None, None)
            for n, key in enumerate(keys)
        ],
        by_mbid={},
    )


A, B, C, D, E = (isrc("key", "P", n) for n in range(5))


def test_exactly_half_the_keys_listed_is_enough() -> None:
    wanted = [push.Wanted("now", "radio-now-a", (A, B)), push.Wanted("vibe-1", "radio-b", (C, D))]

    push.refuse_thin(catalogue_listing(E, A, C), wanted)
    with pytest.raises(push.Refused, match="only 1 of the 4"):
        push.refuse_thin(catalogue_listing(E, A), wanted)


def test_a_key_two_slots_picked_counts_once() -> None:
    wanted = [push.Wanted("now", "radio-now-a", (A, B)), push.Wanted("vibe-1", "radio-b", (A, C))]

    with pytest.raises(push.Refused, match="only 1 of the 3"):
        push.refuse_thin(catalogue_listing(A), wanted)


def test_a_listing_with_no_songs_is_refused_whatever_was_picked() -> None:
    with pytest.raises(push.Refused, match="no songs at all"):
        push.refuse_thin(catalogue_listing(), [push.Wanted("now", "radio-now-a", ())])


# --- Scenario: a build that fails partway keeps what it finished (#257) ------


def test_a_build_that_fails_partway_keeps_what_it_finished(
    radio: Radio, capsys: pytest.CaptureFixture[str]
) -> None:
    once(capsys)
    ids = {slot: marked(radio.server, slot)[0] for slot in NAMES}
    for playlist_id in ids.values():
        radio.server.edit(playlist_id, [radio.song_ids[FILLER_KEY]])
    (radio.world.home / home.RADIO_STATE).unlink()
    before = deepcopy(radio.server.playlists)
    assert main(["radio"]) == EXIT_OK
    wanted = capsys.readouterr().out
    described = 0

    def stop_after_the_second_slot() -> None:
        nonlocal described
        described += 1
        if described > 2:
            raise PermissionError("the server stopped answering")
        radio.server.before["updatePlaylist"] = stop_after_the_second_slot

    radio.server.before["updatePlaylist"] = stop_after_the_second_slot
    once(capsys, EXIT_FAILURE)

    finished, rest = ["now", "vibe-1"], ["vibe-2", "vibe-3", "rediscover"]
    for slot in finished:
        assert radio.held(ids[slot]) == radio.expected(wanted, NAMES[slot])
    assert state_of(radio) == {slot: ids[slot] for slot in finished}
    for slot in rest:
        assert radio.server.playlists[ids[slot]] == before[ids[slot]]


# --- A new install: no listening, no library, no songs on the server (#257) --


@pytest.mark.parametrize("record", [False, True], ids=["no-record", "no-plays"])
def test_a_new_install_has_nothing_to_go_by_rather_than_a_failed_build(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    record: bool,
) -> None:
    """Nothing to go by wins over the refusals: exit 0, and the server is never asked."""
    fresh = served(world, monkeypatch, {})
    fresh.server.unlisted.update(fresh.server.songs)
    shutil.rmtree(world.library, ignore_errors=True)
    if record:
        world.played()
    else:
        world.plays.unlink(missing_ok=True)

    out = once(capsys)

    assert out.startswith("No listening to go by: ")
    assert fresh.server.calls == []


# --- Scenarios: nothing to go by changes nothing (#258) ----------------------


def test_plays_with_no_named_vibe_change_nothing(
    radio: Radio, capsys: pytest.CaptureFixture[str]
) -> None:
    """One session of four vibes' songs in turn: no one name carries 30% of its plays."""
    before = built_before(radio, capsys)
    radio.world.played(
        (1, [isrc(genre, "P", n) for n in range(3) for genre in ("aaa", "bbb", "ccc", "ddd")])
    )

    out = once(capsys)

    as_it_was(radio, before)
    # Asked only which playlists it holds, to apply RADIO_PUBLIC to them (#282).
    assert radio.server.calls == ["getPlaylists"]
    assert out.startswith("No vibe could be named. Of the 12 plays ")
    assert out.endswith(f"\n{LEFT}\n")


@pytest.mark.parametrize("record", [False, True], ids=["no-record", "no-plays"])
def test_no_listening_changes_nothing(
    radio: Radio, capsys: pytest.CaptureFixture[str], record: bool
) -> None:
    before = built_before(radio, capsys)
    if record:
        radio.world.played()
    else:
        radio.world.plays.unlink()

    out = once(capsys)

    as_it_was(radio, before)
    assert radio.server.calls == ["getPlaylists"]
    assert out.startswith("No listening to go by: ")
    assert out.endswith(f"\n{LEFT}\n")


# --- Scenario: two builds never run at once (#258) ---------------------------


def test_a_build_finding_another_running_asks_nothing_and_fails(
    radio: Radio, capsys: pytest.CaptureFixture[str], caplog: pytest.LogCaptureFixture
) -> None:
    lock = state.lock_path(radio.world.home / home.RADIO_STATE)
    assert lock == radio.world.home / "cache" / "radio" / ".lock"

    with state.building(radio.world.home / home.RADIO_STATE), caplog.at_level(logging.ERROR):
        out = once(capsys, EXIT_FAILURE)

    assert radio.server.calls == []
    assert radio.server.playlists == {}
    assert out == ""
    assert f"A radio build is running: it holds {lock}. This one asked nothing" in caplog.text
    once(capsys)
    assert len(radio.server.playlists) == len(NAMES)


def test_the_lock_is_released_when_a_build_fails(tmp_path: Path) -> None:
    path = tmp_path / "radio" / "state.json"
    with pytest.raises(RuntimeError), state.building(path):
        raise RuntimeError("the build failed")

    with state.building(path), pytest.raises(state.Busy), state.building(path):
        pass


def test_the_dry_run_takes_no_lock(radio: Radio, capsys: pytest.CaptureFixture[str]) -> None:
    with state.building(radio.world.home / home.RADIO_STATE):
        assert main(["radio"]) == EXIT_OK
    assert capsys.readouterr().out.startswith("radio-now-aaa: ")


# --- Scenario: a banned song leaves the radio (#258) -------------------------


def test_a_song_banned_through_delete_is_in_no_radio_playlist_next_build(
    radio: Radio, capsys: pytest.CaptureFixture[str]
) -> None:
    once(capsys)
    given = {key for playlist in radio.server.playlists for key in radio.held(playlist)}
    unplayed, played = isrc("bbb", "U", 0), isrc("ccc", "P", 0)
    assert {unplayed, played} <= given
    radio.world.banned(unplayed, played)

    out = once(capsys)

    assert len(radio.server.playlists) == len(NAMES)
    for playlist in radio.server.playlists:
        assert {unplayed, played}.isdisjoint(radio.held(playlist))
    assert f"Song {radio.order.index(unplayed)}\n" not in out


def test_a_lock_that_cannot_be_taken_is_a_failed_build_not_a_traceback(
    radio: Radio, capsys: pytest.CaptureFixture[str], caplog: pytest.LogCaptureFixture
) -> None:
    (radio.world.home / "cache").mkdir(exist_ok=True)
    (radio.world.home / "cache" / "radio").write_text("not a directory")

    with caplog.at_level(logging.ERROR):
        out = once(capsys, EXIT_FAILURE)

    assert radio.server.calls == []
    assert out == ""
    assert "The radio build failed: could not take the build lock " in caplog.text
    assert LEFT in caplog.text


# --- Scenario: building twice in a radio day replaces the day's entry (#259) -


def given_by_slot(radio: Radio) -> dict[str, list[str]]:
    """Each slot's playlist's keys; a slot with no playlist is left out."""
    return {slot: radio.held(ids[0]) for slot in NAMES if (ids := marked(radio.server, slot))}


def days_of(radio: Radio) -> list[dict[str, object]]:
    return json.loads((radio.world.home / home.RADIO_STATE).read_text())["days"]


def test_building_twice_in_a_radio_day_makes_the_same_lists_and_one_entry(
    radio: Radio, capsys: pytest.CaptureFixture[str]
) -> None:
    once(capsys)
    first = given_by_slot(radio)
    radio.now = NOW + timedelta(hours=10)

    once(capsys)

    assert given_by_slot(radio) == first
    assert days_of(radio) == [{"day": TODAY.isoformat(), "finished": True, "given": first}]


def test_a_second_build_in_the_day_keeps_the_days_before_it(
    radio: Radio, capsys: pytest.CaptureFixture[str]
) -> None:
    once(capsys)
    yesterday = days_of(radio)
    radio.now = NOW + timedelta(days=1)
    once(capsys)
    second = given_by_slot(radio)
    radio.now += timedelta(hours=3)

    once(capsys)

    assert given_by_slot(radio) == second
    assert [day["day"] for day in days_of(radio)] == [
        TODAY.isoformat(),
        (TODAY + timedelta(days=1)).isoformat(),
    ]
    assert days_of(radio)[0] == yesterday[0]


# --- Scenario: a build before the hour belongs to the day before (#259) ------


def test_a_build_before_the_radio_hour_is_dated_the_day_before(
    radio: Radio, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("RADIO_HOUR", "5")
    radio.now = datetime(2026, 12, 12, 2, 0)

    once(capsys)

    assert [day["day"] for day in days_of(radio)] == ["2026-12-11"]


def test_a_build_at_the_radio_hour_is_dated_that_day(
    radio: Radio, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("RADIO_HOUR", "5")
    radio.now = datetime(2026, 12, 12, 5, 0)

    once(capsys)

    assert [day["day"] for day in days_of(radio)] == ["2026-12-12"]


# --- Scenario: the three-build rule reads the state (#259) -------------------


def test_a_song_the_previous_days_build_gave_is_in_no_playlist_today(
    world: World, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Each vibe has 150 unplayed songs: enough for today's lists without yesterday's.

    Its 15 played songs are the only familiar ones there are, so those come back.
    """
    radio = served(world, monkeypatch, VIBES, unplayed=150)
    once(capsys)
    yesterday = given_by_slot(radio)
    assert len(yesterday) == len(NAMES)
    unplayed = {key for keys in yesterday.values() for key in keys if "UQ27" in key}
    radio.now = NOW + timedelta(days=1)

    once(capsys)

    today = given_by_slot(radio)
    assert len(today) == len(NAMES)
    assert unplayed.isdisjoint(key for keys in today.values() for key in keys)


def test_without_the_state_yesterdays_songs_come_back(
    radio: Radio, capsys: pytest.CaptureFixture[str]
) -> None:
    """The control: it is the state, and nothing else, that keeps them out."""
    once(capsys)
    yesterday = given_by_slot(radio)
    (radio.world.home / home.RADIO_STATE).unlink()
    radio.now = NOW + timedelta(days=1)

    once(capsys)

    assert given_by_slot(radio) == yesterday


def test_the_dry_run_prints_the_lists_the_state_leaves_room_for(
    radio: Radio, capsys: pytest.CaptureFixture[str]
) -> None:
    once(capsys)
    radio.now = NOW + timedelta(days=1)
    assert main(["radio"]) == EXIT_OK
    dry = capsys.readouterr().out

    once(capsys)

    for slot, keys in given_by_slot(radio).items():
        assert keys == radio.expected(dry, NAMES[slot])


def test_a_build_that_fails_partway_leaves_its_day_unfinished(
    radio: Radio, capsys: pytest.CaptureFixture[str]
) -> None:
    once(capsys)
    radio.now = NOW + timedelta(days=1)
    described = 0

    def stop_after_the_first_slot() -> None:
        nonlocal described
        described += 1
        if described > 1:
            raise PermissionError("the server stopped answering")
        radio.server.before["updatePlaylist"] = stop_after_the_first_slot

    radio.server.before["updatePlaylist"] = stop_after_the_first_slot
    once(capsys, EXIT_FAILURE)

    yesterday, today = days_of(radio)
    assert (yesterday["day"], yesterday["finished"]) == (TODAY.isoformat(), True)
    assert (today["day"], today["finished"]) == ((TODAY + timedelta(days=1)).isoformat(), False)
    assert list(cast("dict[str, object]", today["given"])) == ["now"]


# --- Scenarios: the owner shares their radio, and stops (#282) ---------------


def switch(radio: Radio, value: str) -> None:
    """``RADIO_PUBLIC=value`` in the owner's ``secrets/.env``, under every other setting."""
    env_file = radio.world.home / home.ENV_FILE
    kept = [
        line for line in env_file.read_text().splitlines() if not line.startswith("RADIO_PUBLIC=")
    ]
    env_file.write_text("".join(f"{line}\n" for line in [*kept, f"RADIO_PUBLIC={value}"]))


def guest_sees(radio: Radio) -> dict[str, str]:
    """Each playlist another account's ``getPlaylists`` lists, by ID: its name."""
    guest = Subsonic(Credentials(URL, GUEST, GUEST_PASSWORD), radio.server)
    return {playlist.id: playlist.name or "" for playlist in guest.playlists()}


def shared(slot: str) -> str:
    return f"{NAMES[slot]} ({OWNER})"


def test_the_owner_shares_their_radio(radio: Radio, capsys: pytest.CaptureFixture[str]) -> None:
    once(capsys)
    plain = {slot: radio.server.find(push.marker(slot)).id for slot in NAMES}
    switch(radio, "yes")

    out = once(capsys)

    seen = guest_sees(radio)
    for slot, playlist_id in plain.items():
        stored = radio.server.find(push.marker(slot))
        assert stored.id == playlist_id
        assert stored.public
        assert stored.name == shared(slot)
        assert seen[playlist_id] == shared(slot)
        assert stored.comment.startswith(f"{OWNER}'s radio, rebuilt daily by deadwax from ")
        assert stored.comment.split()[-1] == push.marker(slot)
        assert f"{shared(slot)}: refilled in Navidrome with" in out
    guest = Subsonic(Credentials(URL, GUEST, GUEST_PASSWORD), radio.server)
    assert guest.playlist(plain["rediscover"]).song_ids == radio.server.entries(plain["rediscover"])


def test_a_first_build_with_sharing_on_makes_the_lists_public_and_suffixed(
    radio: Radio, capsys: pytest.CaptureFixture[str]
) -> None:
    switch(radio, "yes")

    once(capsys)

    assert sorted(guest_sees(radio).values()) == sorted(shared(slot) for slot in NAMES)


def test_the_owner_stops_sharing_and_each_list_gets_its_plain_name_back(
    radio: Radio, capsys: pytest.CaptureFixture[str]
) -> None:
    switch(radio, "yes")
    once(capsys)
    switch(radio, "no")

    once(capsys)

    assert guest_sees(radio) == {}
    for slot, name in NAMES.items():
        stored = radio.server.find(push.marker(slot))
        assert (stored.name, stored.public) == (name, False)
        assert stored.comment.startswith("Rebuilt daily by deadwax radio from your plays")


@pytest.mark.parametrize("record", [False, True], ids=["no-record", "no-plays"])
def test_the_owner_stops_sharing_on_a_day_with_nothing_to_go_by(
    radio: Radio, capsys: pytest.CaptureFixture[str], record: bool
) -> None:
    switch(radio, "yes")
    once(capsys)
    songs = {p.id: list(p.entries) for p in radio.server.playlists.values()}
    kept = state_of(radio)
    dated = {p.id: p.comment.split(" plays up to ")[1] for p in radio.server.playlists.values()}
    if record:
        radio.world.played()
    else:
        radio.world.plays.unlink()
    switch(radio, "no")
    radio.server.calls.clear()

    out = once(capsys)

    assert radio.server.calls == ["getPlaylists", *["updatePlaylist"] * len(NAMES)]
    assert guest_sees(radio) == {}
    for slot, name in NAMES.items():
        stored = radio.server.find(push.marker(slot))
        assert (stored.name, stored.public) == (name, False)
        assert stored.entries == songs[stored.id]
        assert (
            stored.comment
            == "Rebuilt daily by deadwax radio from your plays up to " + (dated[stored.id])
        )
        assert f"  {shared(slot)}: made not public, named {name}." in out
    assert state_of(radio) == kept


def test_sharing_turned_on_with_nothing_to_go_by_makes_the_kept_lists_public(
    radio: Radio, capsys: pytest.CaptureFixture[str]
) -> None:
    once(capsys)
    radio.world.played()
    switch(radio, "yes")

    once(capsys)

    assert sorted(guest_sees(radio).values()) == sorted(shared(slot) for slot in NAMES)


def test_nothing_to_go_by_with_the_lists_as_the_switch_wants_writes_nothing(
    radio: Radio, capsys: pytest.CaptureFixture[str]
) -> None:
    switch(radio, "yes")
    before = built_before(radio, capsys)
    radio.world.played()

    out = once(capsys)

    as_it_was(radio, before)
    assert out.endswith(f"\n{LEFT}\n")


def test_a_public_duplicate_left_untouched_says_it_is_public(
    radio: Radio, capsys: pytest.CaptureFixture[str], caplog: pytest.LogCaptureFixture
) -> None:
    """The pre-mortem: a duplicate stays public under RADIO_PUBLIC=no, and the log says so."""
    first, second = two_marked(radio)
    name_in_state(radio, "now", first)
    radio.server.playlists[second].public = True
    radio.server.playlists[second].name = f"radio-now-old ({OWNER})"
    switch(radio, "no")

    with caplog.at_level(logging.INFO):
        once(capsys)

    assert radio.server.playlists[second].public
    (logged,) = [r.getMessage() for r in caplog.records if second in r.getMessage()]
    assert f"radio-now-old ({OWNER}) ({second}) also carries deadwax-radio:now" in logged
    assert "left untouched, public, so every account on the server sees it" in logged
    (said,) = [r.getMessage() for r in caplog.records if "RADIO_PUBLIC=no" in r.getMessage()]
    assert "the radio playlists a build keeps are made not public" in said


def test_a_public_playlist_of_a_slot_come_up_empty_is_deleted(
    world: World, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    three = served(world, monkeypatch, THREE_VIBES)
    stale = three.server.add_playlist(
        f"radio-ddd ({OWNER})",
        [three.song_ids[FILLER_KEY]],
        comment=push.comment_for("vibe-3", date(2026, 1, 1), OWNER),
        public=True,
    )
    name_in_state(three, "vibe-3", stale)
    switch(three, "no")

    once(capsys)

    assert stale not in three.server.playlists
    assert all(not p.public for p in three.server.playlists.values())


@pytest.mark.parametrize("value", ["true", "1", "Yes", "ye", "off"])
def test_a_radio_public_neither_yes_nor_no_is_refused_by_name(
    radio: Radio, capsys: pytest.CaptureFixture[str], caplog: pytest.LogCaptureFixture, value: str
) -> None:
    switch(radio, value)

    with caplog.at_level(logging.ERROR):
        once(capsys, EXIT_FAILURE)

    assert f"RADIO_PUBLIC={value!r} is neither yes nor no: set it to yes or no" in caplog.text
    assert str(radio.world.home / home.ENV_FILE) in caplog.text
    assert radio.server.calls == []


@pytest.mark.parametrize(("raw", "public"), [("", False), ("no", False), (" yes ", True)])
def test_radio_public_is_yes_or_no_and_off_unset(raw: str, public: bool) -> None:
    assert radio_cli.radio_public({"RADIO_PUBLIC": raw}) is public
    assert radio_cli.radio_public({}) is False
