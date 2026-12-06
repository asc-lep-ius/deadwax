"""The scenarios #41 was specified in: the playlist first, ranked as typed.

The shortcut is driven as the README's script drives it, by :class:`Shortcut`,
over loopback, with what the owner types and taps scripted in. When each
playlist was edited is real git history in the temporary checkout, its commits
dated with ``GIT_COMMITTER_DATE``; the server reads it as it would in
the deployment checkout. The search is Deezer's and MusicBrainz's recorded answers for
"teardrop massive attack".
"""

from __future__ import annotations

import os
import subprocess
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING
from urllib.parse import quote

import pytest
from conftest import (
    TEARDROP_1998_MBID,
    TEST_CONTACT,
    mb_recorded,
)
from recorded_search import record_searches
from request_phone import OWNER_LOGIN, TOKEN, Phone, serving, start
from test_request_acceptance import ADD_TEARDROP

from deadwax.request.deezer import Deezer
from deadwax.request.ranking import MAX_TYPED_LENGTH
from deadwax.request.server import App, Server
from deadwax.resolve.musicbrainz import MusicBrainzClient, RateLimiter
from deadwax.snapshot import manifest
from deadwax.snapshot.manifest import Manifest
from deadwax.sync.repository import Repository

if TYPE_CHECKING:
    from pathlib import Path

    from conftest import FakeClock, RecordedMusicBrainz
    from recorded_search import RecordedDeezer

    from deadwax.snapshot.jsonread import JsonObject

HOUR = 60 * 60
DAY = 24 * HOUR

#: Another recording Deezer's search turns up, for a second song.
TEARDROP_LIVE_MBID = "2980a6bd-aca8-46e5-806f-9ce1222fac86"
TEARDROP_1998_LABEL = "Teardrop — Massive Attack · 5:30 · Mezzanine, 1998"
TEARDROP_LIVE_LABEL = (
    "Teardrop (live) — Massive Attack · 5:23 · Mezzanine Concert Broadcast (Live), 2020"
)


@pytest.fixture
def owner(
    checkout: Path,
    musicbrainz_api: RecordedMusicBrainz,
    deezer_api: RecordedDeezer,
    mb_clock: FakeClock,
    running: list[Server],
) -> Phone:
    """The owner's phone and its server, over a checkout with no playlists yet."""
    record_searches(musicbrainz_api)
    musicbrainz_api.answer_with(TEARDROP_LIVE_MBID, live_teardrop())
    client = MusicBrainzClient(
        TEST_CONTACT, musicbrainz_api, limiter=RateLimiter(sleep=mb_clock.sleep, clock=mb_clock)
    )
    server = serving(checkout, client, Deezer(deezer_api), clock=mb_clock)
    return Phone(checkout, start(server, running), musicbrainz_api)


def live_teardrop() -> JsonObject:
    """The live Teardrop's lookup, derived from the 1998 one and its line in the search."""
    listed = next(
        recording
        for recording in mb_recorded("search_teardrop")["recordings"]  # type: ignore[union-attr]
        if recording["id"] == TEARDROP_LIVE_MBID  # type: ignore[index]
    )
    recording = mb_recorded("recording_teardrop_isrcs")
    recording.update(
        id=TEARDROP_LIVE_MBID,
        title=listed["title"],  # type: ignore[index]
        length=listed["length"],  # type: ignore[index]
        isrcs=listed["isrcs"],  # type: ignore[index]
    )
    return recording


def edit(phone: Phone, ago: float, *named: tuple[str, str]) -> None:
    """One commit, ``ago`` seconds back, writing each ``(slug, name)`` manifest."""
    for slug, name in named:
        path = manifest.path_for(phone.manifests, slug)
        version = manifest.read(path).snapshot_id if path.exists() else None
        document = Manifest(
            name=name,
            spotify_id=None,
            owner=None,
            snapshot_id=f"{version or ''}+",
            tracks=(),
        )
        manifest.write(path, document)
        phone.git("add", str(path))
    stamp = f"@{int(time.time() - ago)} +0000"
    subprocess.run(
        ["git", "-C", str(phone.root), "commit", "--quiet", "--message", "edit"],
        check=True,
        env={**os.environ, "GIT_AUTHOR_DATE": stamp, "GIT_COMMITTER_DATE": stamp},
    )


CHILL = ("chill", "chill")
CHRISTMAS = ("christmas", "christmas")
JAZZ = ("mostly-jazz-and-chill", "(mostly) jazz and chill")
SPOOKY = ("spookysongs", "__spookySongs__")
BLACK_DEPTH = ("black-depth", "black depth")


def names(phone: Phone, typed: str) -> list[str]:
    answer = phone.get("/playlists?q=" + quote(typed, safe=""))
    assert answer.status == 200
    return [entry["name"] for entry in answer.body["playlists"]]


class Aborted(Exception):
    """The script called ``abort()``."""


@dataclass
class Shortcut:
    """The README's script, step for step, with the owner's answers scripted in.

    ``typed`` is what the owner answers each prompt with, ``None`` for cancel;
    ``tapped`` the label tapped in each list, ``None`` for dismissing it.
    """

    phone: Phone
    typed: list[str | None]
    tapped: list[str | None]
    prompts: list[str] = field(default_factory=list[str])
    lists: list[list[str]] = field(default_factory=list[list[str]])
    dialogs: list[tuple[str, str]] = field(default_factory=list[tuple[str, str]])

    def run(self) -> None:
        try:
            playlist = self.choose_playlist()
            while self.add_song(playlist):
                pass
        except Aborted:
            pass
        assert self.typed == [], "the script stopped before the owner was done"

    def choose_playlist(self) -> JsonObject:
        typed = self.prompt("Which playlist? A letter or two of its name, or nothing for all.")
        if typed is None:
            raise Aborted
        listed = self.call("GET", "/playlists?q=" + quote(typed, safe=""))
        if listed is None:
            raise Aborted
        if "only" in listed:
            return listed["only"]  # type: ignore[return-value]
        playlists: list[JsonObject] = listed["playlists"]  # type: ignore[assignment]
        if not playlists:
            self.dialog(str(listed["message"]), "deadwax")
            raise Aborted
        picked = self.select({f"p{index}": str(p["name"]) for index, p in enumerate(playlists)})
        if not picked:
            raise Aborted
        return playlists[int(picked[1:])]

    def add_song(self, playlist: JsonObject) -> bool:
        name = str(playlist["name"])
        typed = self.prompt(f"Which song for {name}? Its title and its artist.")
        if not typed:
            return False
        found = self.call("GET", "/search?q=" + quote(typed, safe=""), name)
        if found is None:
            return True
        matches: list[JsonObject] = found["matches"]  # type: ignore[assignment]
        if not matches:
            self.dialog(str(found["message"]), name)
            return True
        mbid = self.select({str(match["mbid"]): str(match["label"]) for match in matches})
        if not mbid:
            return True
        added = self.call("POST", "/add", name, {"mbid": mbid, "playlist": playlist["slug"]})
        if added is not None:
            self.dialog(str(added["message"]), name)
        return True

    def call(
        self, method: str, target: str, title: str = "deadwax", body: object = None
    ) -> JsonObject | None:
        answer = self.phone.get(target) if method == "GET" else self.phone.post(target, body)
        if answer.status >= 400:
            self.dialog(f"deadwax answered: {answer.body['error']}", title)
            return None
        return answer.body

    def prompt(self, message: str) -> str | None:
        self.prompts.append(message)
        return self.typed.pop(0)

    def select(self, options: dict[str, str]) -> str | None:
        self.lists.append(list(options.values()))
        label = self.tapped.pop(0)
        return next((key for key, shown in options.items() if shown == label), None)

    def dialog(self, message: str, title: str) -> None:
        self.dialogs.append((title, message))


# --- Scenario: a recently edited playlist comes first ----------------------------


def test_a_recently_edited_playlist_comes_first(owner: Phone) -> None:
    edit(owner, 30 * DAY, CHILL)
    edit(owner, 20 * DAY, CHRISTMAS)
    assert names(owner, "ch") == ["chill", "christmas"]

    edit(owner, HOUR, CHRISTMAS)

    assert names(owner, "ch") == ["christmas", "chill"]


def test_the_newest_edit_comes_first_among_this_weeks(owner: Phone) -> None:
    edit(owner, 3 * DAY, CHRISTMAS)
    edit(owner, HOUR, CHILL)

    assert names(owner, "ch") == ["chill", "christmas"]


def test_nothing_typed_lists_every_playlist_edited_first(owner: Phone) -> None:
    edit(owner, 30 * DAY, CHILL, CHRISTMAS, JAZZ, SPOOKY)
    edit(owner, HOUR, JAZZ)

    assert names(owner, "") == [
        "(mostly) jazz and chill",
        "__spookySongs__",
        "chill",
        "christmas",
    ]


# --- Scenario: one match skips the list --------------------------------------------


def test_one_match_skips_the_list_and_the_song_prompt_names_it(owner: Phone) -> None:
    edit(owner, DAY, JAZZ, CHILL, CHRISTMAS, BLACK_DEPTH)
    shortcut = Shortcut(owner, typed=["jaz", None], tapped=[])

    shortcut.run()

    assert shortcut.lists == []
    assert (
        shortcut.prompts[1] == "Which song for (mostly) jazz and chill? Its title and its artist."
    )
    answer = owner.get("/playlists?q=jaz")
    assert answer.body["only"] == {"slug": JAZZ[0], "name": JAZZ[1]}


def test_one_match_by_its_letters_alone_is_listed_to_be_confirmed(owner: Phone) -> None:
    edit(owner, DAY, CHILL, BLACK_DEPTH)
    shortcut = Shortcut(owner, typed=["bdth", None], tapped=["black depth"])

    shortcut.run()

    assert shortcut.lists == [["black depth"]]
    assert "only" not in owner.get("/playlists?q=bdth").body
    assert shortcut.prompts[1] == "Which song for black depth? Its title and its artist."


# --- Scenario: words inside a name --------------------------------------------------


def test_a_word_inside_a_name_matches_by_its_start(owner: Phone) -> None:
    edit(owner, DAY, SPOOKY, CHILL)

    assert names(owner, "spo") == ["__spookySongs__"]
    assert names(owner, "songs") == ["__spookySongs__"]


# --- Scenario: letters in order only as a last resort ------------------------------


def test_letters_in_order_are_not_listed_when_a_name_starts_with_what_was_typed(
    owner: Phone,
) -> None:
    edit(owner, DAY, CHILL, BLACK_DEPTH)

    assert names(owner, "ch") == ["chill"]
    assert names(owner, "bdth") == ["black depth"]


# --- Scenario: several songs into one playlist ---------------------------------------


def test_several_songs_go_into_one_playlist_until_a_blank_answer(owner: Phone) -> None:
    edit(owner, DAY, CHILL, CHRISTMAS)
    shortcut = Shortcut(
        owner,
        typed=["ch", "teardrop massive attack", "teardrop massive attack", ""],
        tapped=["chill", TEARDROP_1998_LABEL, TEARDROP_LIVE_LABEL],
    )

    shortcut.run()

    assert shortcut.lists[0] == ["chill", "christmas"]
    assert shortcut.prompts[1:] == ["Which song for chill? Its title and its artist."] * 3
    assert [title for title, _ in shortcut.dialogs] == ["chill", "chill"]
    assert shortcut.dialogs[0][1].startswith("Added Teardrop — Massive Attack to chill.")
    assert shortcut.dialogs[1][1].startswith("Added Teardrop (live) — Massive Attack to chill.")
    mbids = [track.musicbrainz_recording_id for track in owner.tracks("chill")]
    assert mbids == [TEARDROP_1998_MBID, TEARDROP_LIVE_MBID]
    assert owner.commits()[:2] == ["chore(manifests): chill +1 requested"] * 2


def test_a_cancelled_song_prompt_ends_it_too(owner: Phone) -> None:
    edit(owner, DAY, CHILL)
    shortcut = Shortcut(owner, typed=["chill", None], tapped=[])

    shortcut.run()

    assert len(shortcut.prompts) == 2
    assert owner.tracks("chill") == ()


def test_a_refused_add_names_the_playlist_and_asks_for_the_next_song(owner: Phone) -> None:
    """A recording with no length cannot be added; another can, into the same playlist."""
    recording = mb_recorded("recording_teardrop_isrcs")
    recording.pop("length")
    owner.api.answer_with(TEARDROP_1998_MBID, recording)
    edit(owner, DAY, CHILL)
    shortcut = Shortcut(
        owner,
        typed=["chill", "teardrop massive attack", "teardrop massive attack", ""],
        tapped=[TEARDROP_1998_LABEL, TEARDROP_LIVE_LABEL],
    )

    shortcut.run()

    (title, refusal), (_, added) = shortcut.dialogs
    assert title == "chill"
    assert "Nothing was added to chill" in refusal
    assert added.startswith("Added Teardrop (live) — Massive Attack to chill.")


# --- Scenario: bulk commits are not edits --------------------------------------------


def test_a_commit_touching_every_manifest_is_not_an_edit(owner: Phone) -> None:
    edit(owner, 30 * DAY, CHILL)
    edit(owner, 2 * DAY, CHRISTMAS)
    edit(owner, DAY, CHILL, CHRISTMAS)

    assert names(owner, "ch") == ["christmas", "chill"]


# --- The seam #40 fills ----------------------------------------------------------------


def test_after_this_weeks_edits_the_most_listened_comes_first(
    owner: Phone, deezer_api: RecordedDeezer, running: list[Server]
) -> None:
    edit(owner, 30 * DAY, CHILL, CHRISTMAS, BLACK_DEPTH)
    edit(owner, HOUR, BLACK_DEPTH)
    app = App(
        owner=OWNER_LOGIN,
        token=TOKEN,
        client=MusicBrainzClient(TEST_CONTACT, owner.api),
        deezer=Deezer(deezer_api),
        manifest_dir=owner.manifests,
        repository=Repository(owner.root),
        listened=lambda: {"christmas": 5.0, "black-depth": 1.0},
    )
    listening = Phone(owner.root, start(Server(app, 0), running), owner.api)

    assert names(listening, "") == ["black depth", "christmas", "chill"]


# --- What was typed -------------------------------------------------------------------


def test_typing_what_no_name_matches_says_so(owner: Phone) -> None:
    edit(owner, DAY, CHILL)

    answer = owner.get("/playlists?q=xyz")

    assert answer.body == {"playlists": [], "message": "No playlist's name matches 'xyz'."}


def test_typing_too_much_is_refused(owner: Phone) -> None:
    edit(owner, DAY, CHILL)

    answer = owner.get("/playlists?q=" + "c" * (MAX_TYPED_LENGTH + 1))

    assert answer.status == 400


def test_only_the_slug_is_sent_back(owner: Phone) -> None:
    """Names that fold alike are told apart by slug, and the slug is what the add names."""
    edit(owner, DAY, ("chill-2", "CHILL"), ("chill-1", "𝙘𝙝𝙞𝙡𝙡"))

    listed = owner.get("/playlists?q=chill").body["playlists"]

    assert [entry["slug"] for entry in listed] == ["chill-1", "chill-2"]
    added = owner.post("/add", {**ADD_TEARDROP, "playlist": "chill-2"})
    assert added.body["playlist"] == "CHILL"
