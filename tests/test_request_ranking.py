"""The order ``GET /playlists?q=`` offers playlists in, apart from HTTP (#41).

The tiers and the order inside them are a pure function of the names, what
was typed, and when each playlist was edited and listened to. When it was
edited is read from git, once, in a temporary repository here.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import PurePosixPath
from typing import TYPE_CHECKING

import pytest
from conftest import git

from deadwax.request.edits import EditTimes, edited_in
from deadwax.request.playlists import Playlist
from deadwax.request.ranking import (
    RECENT_SECONDS,
    Matched,
    Signals,
    fold,
    matched,
    rank,
    word_starts,
)

if TYPE_CHECKING:
    from pathlib import Path

NOW = 1_800_000_000.0
HOUR = 60 * 60
DAY = 24 * HOUR

CHILL = Playlist("chill", "chill")
CHRISTMAS = Playlist("christmas", "Christmas")
BLACK_DEPTH = Playlist("black-depth", "black depth")
JAZZ = Playlist("mostly-jazz-and-chill", "(mostly) jazz and chill")
SPOOKY = Playlist("spookysongs", "__spookySongs__")
SLUMBER = Playlist("long-slumber", "𝙡𝙤𝙣𝙜 𝙨𝙡𝙪𝙢𝙗𝙚𝙧")
ALL = [JAZZ, SPOOKY, BLACK_DEPTH, CHILL, CHRISTMAS, SLUMBER]


def slugs(playlists: list[Playlist]) -> list[str]:
    return [playlist.slug for playlist in playlists]


# --- The tiers ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "typed", "tier"),
    [
        ("chill", "ch", Matched.START),
        ("Christmas", "chr", Matched.START),
        ("__spookySongs__", "spo", Matched.WORD),
        ("__spookySongs__", "songs", Matched.WORD),
        ("(mostly) jazz and chill", "jaz", Matched.WORD),
        ("(mostly) jazz and chill", "jazz and", Matched.WORD),
        ("XMLParser", "parser", Matched.WORD),
        ("black depth", "ack", Matched.ANYWHERE),
        ("black depth", "ch", Matched.LETTERS),
        ("black depth", "b d", Matched.LETTERS),
        ("𝙡𝙤𝙣𝙜 𝙨𝙡𝙪𝙢𝙗𝙚𝙧", "sl", Matched.WORD),
        ("Café Tacvba", "cafe", Matched.START),
        ("Straße", "strasse", Matched.START),
        ("chill", "xyz", None),
        ("chill", "--", None),
        ("chill", "", Matched.EVERYTHING),
    ],
)
def test_a_name_matches_in_its_best_tier(name: str, typed: str, tier: Matched | None) -> None:
    assert matched(name, fold(typed)) == tier


def test_words_split_at_punctuation_underscores_and_camel_case() -> None:
    name = "__spookySongs__ of XMLParser"
    assert [name[start:].split("_")[0][:6] for start in word_starts(name)] == [
        "spooky",
        "Songs",
        "of XML",
        "XMLPar",
        "Parser",
    ]


def test_a_better_tier_comes_first_whatever_the_order_inside_it() -> None:
    playlists = [Playlist("rich", "rich"), Playlist("chill", "chill"), Playlist("ach", "a ch")]
    edited = {"rich": NOW - HOUR}

    ranked = rank(playlists, "ch", Signals(NOW, edited))

    assert slugs(ranked.playlists) == ["chill", "ach", "rich"]


def test_letters_in_order_are_left_out_when_a_name_matched() -> None:
    ranked = rank(ALL, "ch", Signals(NOW))

    assert BLACK_DEPTH not in ranked.playlists
    assert slugs(ranked.playlists) == ["chill", "christmas", "mostly-jazz-and-chill"]


def test_letters_in_order_are_the_last_resort() -> None:
    ranked = rank(ALL, "bdth", Signals(NOW))

    assert slugs(ranked.playlists) == ["black-depth"]


def test_folded_names_are_matched_and_the_slug_is_what_comes_back() -> None:
    ranked = rank(ALL, "sl", Signals(NOW))

    assert ranked.only == SLUMBER


# --- The one playlist taken without asking ----------------------------------


def test_one_name_matching_is_taken_without_a_list() -> None:
    assert rank(ALL, "jaz", Signals(NOW)).only == JAZZ


def test_one_name_matching_only_by_its_letters_is_still_asked_about() -> None:
    ranked = rank(ALL, "bdth", Signals(NOW))

    assert ranked.playlists == [BLACK_DEPTH]
    assert ranked.only is None


def test_nothing_typed_takes_nothing_without_asking() -> None:
    assert rank([CHILL], "", Signals(NOW)).only is None


def test_several_matching_take_nothing_without_asking() -> None:
    assert rank(ALL, "ch", Signals(NOW)).only is None


# --- The order inside a tier -------------------------------------------------


def test_edited_this_week_first_newest_first_then_listened_then_name() -> None:
    playlists = [Playlist(slug, slug) for slug in ("a", "b", "c", "d", "e", "f")]
    signals = Signals(
        NOW,
        edited={"e": NOW - DAY, "f": NOW - HOUR, "a": NOW - RECENT_SECONDS - 1},
        listened={"d": 3.0, "c": 7.0, "f": 100.0},
    )

    ranked = rank(playlists, "", signals)

    assert slugs(ranked.playlists) == ["f", "e", "c", "d", "a", "b"]


def test_an_edit_a_week_old_counts_and_one_older_does_not() -> None:
    playlists = [Playlist("a", "a"), Playlist("b", "b")]

    edge = rank(playlists, "", Signals(NOW, edited={"b": NOW - RECENT_SECONDS}))
    past = rank(playlists, "", Signals(NOW, edited={"b": NOW - RECENT_SECONDS - 1}))

    assert slugs(edge.playlists) == ["b", "a"]
    assert slugs(past.playlists) == ["a", "b"]


def test_names_that_fold_alike_are_ordered_by_slug() -> None:
    playlists = [Playlist("chill-2", "CHILL"), Playlist("chill-1", "𝙘𝙝𝙞𝙡𝙡")]

    assert slugs(rank(playlists, "", Signals(NOW)).playlists) == ["chill-1", "chill-2"]


def test_with_no_history_the_order_is_by_name() -> None:
    assert slugs(rank([CHRISTMAS, CHILL], "", Signals(NOW)).playlists) == ["chill", "christmas"]


# --- When each playlist was edited, from git ---------------------------------


def commit(root: Path, at: float, message: str, **manifests: str) -> None:
    """Commit ``manifests`` — stem → content — dated ``at``."""
    for stem, content in manifests.items():
        path = root / "manifests" / f"{stem}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
        git(root, "add", str(path))
    stamp = f"@{int(at)} +0000"
    subprocess.run(
        ["git", "-C", str(root), "commit", "--quiet", "--message", message],
        check=True,
        env={**os.environ, "GIT_AUTHOR_DATE": stamp, "GIT_COMMITTER_DATE": stamp},
    )


def test_an_edit_is_a_commit_touching_one_manifest(checkout: Path) -> None:
    commit(checkout, NOW - 30 * DAY, "add chill", chill="1")
    commit(checkout, NOW - 20 * DAY, "add christmas", christmas="1")
    commit(checkout, NOW - DAY, "resolve", chill="2", christmas="2")
    (checkout / "README.md").write_text("changed\n")
    git(checkout, "add", "README.md")
    commit(checkout, NOW - HOUR, "readme")

    edited = EditTimes(checkout, checkout / "manifests")()

    assert edited == {"chill": NOW - 30 * DAY, "christmas": NOW - 20 * DAY}


def test_a_move_into_the_archive_is_not_an_edit(checkout: Path) -> None:
    commit(checkout, NOW - 30 * DAY, "add chill", chill="1")
    (checkout / "manifests" / "archive").mkdir()
    git(checkout, "mv", "manifests/chill.json", "manifests/archive/chill.json")
    commit(checkout, NOW - DAY, "archive chill")
    commit(checkout, NOW - HOUR, "edit archived", **{"archive/chill": "2"})

    assert EditTimes(checkout, checkout / "manifests")() == {"chill": NOW - 30 * DAY}


def test_the_reading_is_kept_until_head_moves(
    checkout: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    commit(checkout, NOW - DAY, "add chill", chill="1")
    edits = EditTimes(checkout, checkout / "manifests")
    assert edits() == {"chill": NOW - DAY}
    logs: list[tuple[str, ...]] = []
    real = EditTimes._git  # pyright: ignore[reportPrivateUsage]

    def counted(self: EditTimes, *args: str) -> str | None:
        if "log" in args:
            logs.append(args)
        return real(self, *args)

    monkeypatch.setattr(EditTimes, "_git", counted)

    assert edits() == {"chill": NOW - DAY}
    assert logs == []

    commit(checkout, NOW - HOUR, "edit chill", chill="2")

    assert edits() == {"chill": NOW - HOUR}
    assert len(logs) == 1


def test_a_log_git_could_not_read_is_tried_again(
    checkout: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    commit(checkout, NOW - DAY, "add chill", chill="1")
    edits = EditTimes(checkout, checkout / "manifests")
    real = EditTimes._git  # pyright: ignore[reportPrivateUsage]

    def failing(self: EditTimes, *args: str) -> str | None:
        return None if "log" in args else real(self, *args)

    monkeypatch.setattr(EditTimes, "_git", failing)
    assert edits() == {}
    monkeypatch.setattr(EditTimes, "_git", real)

    assert edits() == {"chill": NOW - DAY}


def test_no_git_history_is_no_edits_and_no_fuss(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    for variable in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"):
        monkeypatch.delenv(variable, raising=False)
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.parent))
    (tmp_path / "manifests").mkdir()
    caplog.set_level("INFO")

    assert EditTimes(tmp_path, tmp_path / "manifests")() == {}
    assert caplog.records == []


def test_a_log_is_read_newest_edit_per_manifest() -> None:
    log = "".join(
        f"\x00{stamp}\n\n{paths}\n"
        for stamp, paths in [
            (300, "m/a.json"),
            (200, "m/a.json\nm/b.json"),
            (100, "m/b.json"),
            (50, "x/c.json"),
            (40, "m/archive/d.json"),
        ]
    )

    assert edited_in(log, PurePosixPath("m")) == {"a": 300.0, "b": 100.0}
