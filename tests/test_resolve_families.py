"""A genre name's family, from the tree shipped with deadwax (#182, #233).

Every tree here but the shipped one is written in the test, with invented
names; the fourteen families are the only real genre names outside the pinned
list, whose answers are what a regenerated tree must not move unseen.
"""

from __future__ import annotations

import socket
from importlib.resources import files
from typing import TYPE_CHECKING

import pytest

from deadwax.resolve import families
from deadwax.resolve.families import FAMILIES, Tree, TreeError, family, fold, shipped

if TYPE_CHECKING:
    from importlib.resources.abc import Traversable
    from pathlib import Path


def tree(*edges: tuple[str, str]) -> Tree:
    return Tree.from_edges(edges)


def test_a_narrow_name_resolves_through_the_tree() -> None:
    edges = tree(("glimmerstep", "Velvet Bass"), ("Velvet Bass", "electronic music"))

    assert family("glimmerstep", edges) == "electronic"


@pytest.mark.parametrize(
    ("name", "expected"),
    [("Hip-Hop", "hip hop"), ("Heavy Metal", "metal"), ("hip hop music", "hip hop")],
)
def test_a_family_is_its_own_family_however_it_is_spelled(name: str, expected: str) -> None:
    assert family(name, tree()) == expected


def test_the_nearest_family_wins() -> None:
    edges = tree(("grindwhorl", "metal music"), ("metal music", "rock music"))

    assert family("grindwhorl", edges) == "metal"


def test_the_nearest_family_wins_over_a_longer_path_to_an_earlier_one() -> None:
    edges = tree(
        ("grindwhorl", "metal music"),
        ("grindwhorl", "Ashen Pulse"),
        ("Ashen Pulse", "electronic music"),
    )

    assert family("grindwhorl", edges) == "metal"


def test_a_name_the_tree_does_not_reach_a_family_from_has_none() -> None:
    edges = tree(("moss wave", "Tidal Hum"))

    assert family("moss wave", edges) is None
    assert family("Never Heard Of", edges) is None


def test_a_cycle_without_a_family_ends() -> None:
    edges = tree(("Loopcore", "Spiralcore"), ("Spiralcore", "Loopcore"))

    assert family("Loopcore", edges) is None


def test_two_families_at_the_same_distance_go_to_the_earlier_in_the_list() -> None:
    edges = tree(("Brasswhirl", "hip hop music"), ("Brasswhirl", "electronic music"))

    assert family("Brasswhirl", edges) == "electronic"


def test_a_tie_is_settled_by_the_list_whatever_order_the_edges_came_in() -> None:
    edges = tree(
        ("Brasswhirl", "Reed Drift"),
        ("Brasswhirl", "Copper Shuffle"),
        ("Reed Drift", "classical music"),
        ("Copper Shuffle", "jazz"),
    )

    assert family("Brasswhirl", edges) == "jazz"


def chain(length: int, top: str) -> Tree:
    names = [f"Rung {index}" for index in range(length)] + [top]
    return tree(*zip(names, names[1:], strict=False))


def test_a_family_six_levels_up_is_found() -> None:
    assert families.MAX_LEVELS == 6
    assert family("Rung 0", chain(6, "rock music")) == "rock"


def test_a_family_seven_levels_up_is_not_found() -> None:
    assert family("Rung 0", chain(7, "rock music")) is None


def test_a_far_family_is_not_found_even_beside_a_cycle() -> None:
    looped = tree(
        *(
            (child, parent)
            for child, parents in chain(7, "rock").parents.items()
            for parent in parents
        ),
        ("Rung 0", "Rung 0 Echo"),
        ("Rung 0 Echo", "Rung 0"),
    )

    assert family("Rung 0", looped) is None


def test_a_cycle_without_a_family_ends_from_either_name() -> None:
    edges = tree(("Loopcore", "Spiralcore"), ("Spiralcore", "Loopcore"))

    assert family("Spiralcore", edges) is None


def test_a_cycle_on_the_way_to_a_family_still_reaches_it() -> None:
    edges = tree(
        ("Loopcore", "Spiralcore"),
        ("Spiralcore", "Loopcore"),
        ("Spiralcore", "punk rock"),
    )

    assert family("Loopcore", edges) == "punk"


def test_a_family_is_derived_with_no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    attempts: list[object] = []

    def refuse(*args: object, **kwargs: object) -> None:
        attempts.append(args)
        raise OSError("no route to the internet")

    monkeypatch.setattr(socket, "socket", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)
    monkeypatch.setattr(socket, "getaddrinfo", refuse)
    shipped.cache_clear()

    assert family("techno", shipped()) == "electronic"
    assert family("Brasswhirl", tree(("Brasswhirl", "hip hop"))) == "hip hop"
    assert attempts == []
    shipped.cache_clear()


@pytest.mark.parametrize(
    ("name", "folded"),
    [
        ("Velvet-Bass", "velvet bass"),
        ("  Velvet \t  Bass  Music ", "velvet bass"),
        ("heavy metal", "metal"),
        ("Punk Rock", "punk"),
        ("rhythm and blues", "r&b"),
        ("Contemporary R&B", "r&b"),
        ("Latin American music", "latin"),
        ("music", "music"),
    ],
)
def test_names_are_compared_folded_with_the_listed_aliases(name: str, folded: str) -> None:
    assert fold(name) == folded


def test_no_other_alias_ships() -> None:
    assert set(families.ALIASES) == {
        "heavy metal",
        "punk rock",
        "rhythm and blues",
        "contemporary r&b",
        "latin american",
    }


def test_the_families_are_the_fixed_list_in_order() -> None:
    assert FAMILIES == (
        "electronic",
        "hip hop",
        "rock",
        "metal",
        "punk",
        "pop",
        "r&b",
        "jazz",
        "blues",
        "country",
        "folk",
        "reggae",
        "latin",
        "classical",
    )


def test_the_file_format_is_read_past_its_header() -> None:
    text = "# a comment\n# Query:\n#   SELECT\nchild\tparent\nglimmerstep\tVelvet Bass\n"

    assert Tree.parse(text).parents == {"glimmerstep": frozenset({"velvet bass"})}


@pytest.mark.parametrize(
    "text",
    ["glimmerstep\tVelvet Bass\n", "child\tparent\nglimmerstep\n", "child\tparent\na\t\n"],
)
def test_a_file_that_is_not_the_format_is_refused(text: str) -> None:
    with pytest.raises(TreeError):
        Tree.parse(text)


#: The families the shipped tree gives these names. A regenerated tree that
#: moves one fails here, so the move is seen and reviewed, never absorbed.
PINNED = {
    "techno": "electronic",
    "house music": "electronic",
    "drum and bass": "electronic",
    "dubstep": "electronic",
    "gabber": "electronic",
    "hardstyle": "electronic",
    "speedcore": "electronic",
    "trap music": "hip hop",
    "gangsta rap": "hip hop",
    "boom bap": "hip hop",
    "drill music": "hip hop",
    "thrash metal": "metal",
    "black metal": "metal",
    "Neue Deutsche Härte": "metal",
    "grunge": "rock",
    "shoegaze": "rock",
    "indie rock": "rock",
    "post-punk": "punk",
    "emo": "punk",
    "soul music": "r&b",
    "bebop": "jazz",
    "delta blues": "blues",
    "bluegrass": "country",
    "dancehall": "reggae",
    "salsa": "latin",
    "cumbia": "latin",
    "baroque music": "classical",
    "opera": "classical",
    "schlager": "pop",
    "lo-fi": None,
    "vaporwave": None,
    "k-pop": None,
}


@pytest.mark.parametrize(("name", "expected"), PINNED.items())
def test_the_shipped_tree_resolves_the_pinned_names(name: str, expected: str | None) -> None:
    assert family(name, shipped()) == expected


def test_the_shipped_tree_holds_every_family() -> None:
    held = set(shipped().parents) | {p for names in shipped().parents.values() for p in names}

    assert held >= set(FAMILIES)


def test_the_tree_is_package_data_read_through_importlib_resources(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    resource = files("deadwax.resolve").joinpath("data", "genre-tree.tsv")
    monkeypatch.chdir(tmp_path)
    shipped.cache_clear()
    read: list[str] = []
    real = families.files

    def spy(package: str) -> Traversable:
        read.append(package)
        return real(package)

    monkeypatch.setattr(families, "files", spy)

    assert shipped() == Tree.parse(resource.read_text(encoding="utf-8"))
    assert read == ["deadwax.resolve"]
    shipped.cache_clear()


# --- a song's family, the names with none, and genres.csv (#235)


def test_a_song_takes_the_family_of_its_first_genre_that_has_one() -> None:
    edges = tree(("moss wave", "Tidal Hum"), ("velvet drift", "pop music"))

    assert families.song_family(("moss wave", "velvet drift"), edges) == "pop"


def test_a_song_whose_genres_have_no_family_has_none() -> None:
    assert families.song_family(("moss wave", "quillcore"), tree()) is None


def test_the_names_with_no_family_are_counted_by_song_most_songs_first() -> None:
    edges = tree(("velvet drift", "pop music"))
    songs = [
        ("ashgaze", "velvet drift"),
        ("Quillcore", "ashgaze"),
        ("quillcore",),
        ("quillcore", "QUILLCORE"),
        ("moss wave",),
    ]

    assert families.without_family(songs, edges) == [
        ("Quillcore", 3),
        ("ashgaze", 2),
        ("moss wave", 1),
    ]


def corrections(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "genres.csv"
    path.write_text(text, encoding="utf-8")
    return path


def test_the_owner_gives_a_name_a_family(tmp_path: Path) -> None:
    rows = families.read_corrections(corrections(tmp_path, "genre,parent\nMoss Wave,hip hop\n"))

    assert family("moss wave", tree().corrected(rows)) == "hip hop"


def test_a_correction_replaces_what_the_tree_says(tmp_path: Path) -> None:
    edges = tree(("glimmerstep", "popular music"), ("popular music", "Tidal Hum"))
    rows = families.read_corrections(
        corrections(tmp_path, "genre,parent\nglimmerstep,electronic\n")
    )

    corrected = edges.corrected(rows)

    assert family("glimmerstep", corrected) == "electronic"
    assert corrected.parents["glimmerstep"] == frozenset({"electronic"})


def test_both_columns_are_matched_folded(tmp_path: Path) -> None:
    rows = families.read_corrections(
        corrections(tmp_path, "genre,parent\nGlimmer-Step Music,Heavy  Metal\n")
    )

    assert rows == {"glimmer step": "metal"}
    assert family("glimmer step", tree().corrected(rows)) == "metal"


def test_no_genres_csv_means_no_corrections(tmp_path: Path) -> None:
    assert families.read_corrections(tmp_path / "genres.csv") == {}


def test_the_shipped_tree_is_corrected_by_the_homes_genres_csv(tmp_path: Path) -> None:
    path = corrections(tmp_path, "genre,parent\nmoss wave,reggae\n")

    assert family("moss wave", families.corrected(path)) == "reggae"
    assert family("moss wave", shipped()) is None


@pytest.mark.parametrize(
    ("text", "line"),
    [("moss wave,reggae\n", 1), ("genre,parent\nmoss wave,reggae,pop\n", 2)],
)
def test_a_genres_csv_that_is_not_the_format_is_refused_naming_the_line(
    tmp_path: Path, text: str, line: int
) -> None:
    with pytest.raises(families.CorrectionsError, match=f"genres.csv line {line}:"):
        families.read_corrections(corrections(tmp_path, text))


def test_a_genres_csv_with_a_byte_order_mark_is_read(tmp_path: Path) -> None:
    path = tmp_path / "genres.csv"
    path.write_bytes(b"\xef\xbb\xbfgenre,parent\nmoss wave,reggae\n")

    assert families.read_corrections(path) == {"moss wave": "reggae"}


def test_a_genres_csv_that_is_not_utf_8_is_refused_naming_the_file(tmp_path: Path) -> None:
    path = tmp_path / "genres.csv"
    path.write_bytes(b"genre,parent\nm\xfass wave,pop\n")

    with pytest.raises(families.CorrectionsError, match="genres.csv is not UTF-8 text"):
        families.read_corrections(path)


def test_a_correction_to_a_name_the_tree_holds_finds_that_names_family(tmp_path: Path) -> None:
    path = corrections(tmp_path, "genre,parent\nmoss wave,techno\n")

    assert family("techno", shipped()) == "electronic"
    assert family("moss wave", families.corrected(path)) == "electronic"


def test_a_correction_may_point_at_another_correction(tmp_path: Path) -> None:
    rows = families.read_corrections(
        corrections(tmp_path, "genre,parent\nmoss wave,Glimmer Step\nglimmer-step,rock\n")
    )

    assert family("moss wave", tree().corrected(rows)) == "rock"


def test_comments_and_blank_lines_are_skipped(tmp_path: Path) -> None:
    text = "genre,parent\n\n# moss wave is the label's own name\n   \nmoss wave,reggae\n"

    assert families.read_corrections(corrections(tmp_path, text)) == {"moss wave": "reggae"}


def test_corrections_that_form_a_cycle_are_refused_naming_both_lines(tmp_path: Path) -> None:
    text = "genre,parent\nmoss wave,glimmerstep\n# between\nglimmerstep,Moss Wave\n"

    with pytest.raises(families.CorrectionsError, match="genres.csv lines 2 and 4:"):
        families.read_corrections(corrections(tmp_path, text))


def test_a_longer_cycle_names_every_line_of_it_and_no_other(tmp_path: Path) -> None:
    text = (
        "genre,parent\nquillcore,ashgaze\nashgaze,velvet drift\n"
        "velvet drift,tidal hum\ntidal hum,ashgaze\n"
    )

    with pytest.raises(families.CorrectionsError, match="genres.csv lines 3, 4 and 5:"):
        families.read_corrections(corrections(tmp_path, text))


def test_a_genre_that_is_its_own_parent_is_refused(tmp_path: Path) -> None:
    text = "genre,parent\nmoss wave,reggae\nGlimmer-Step,glimmer step music\n"

    with pytest.raises(families.CorrectionsError, match="genres.csv line 3: .*own parent"):
        families.read_corrections(corrections(tmp_path, text))


def test_a_cycle_reached_through_another_row_names_only_its_own_lines(tmp_path: Path) -> None:
    text = "genre,parent\nquillcore,ashgaze\nashgaze,moss wave\nmoss wave,ashgaze music\n"

    with pytest.raises(families.CorrectionsError, match="genres.csv lines 3 and 4:"):
        families.read_corrections(corrections(tmp_path, text))


def test_rows_sharing_a_parent_are_not_a_cycle(tmp_path: Path) -> None:
    text = "genre,parent\nquillcore,ashgaze\nashgaze,moss wave\nvelvet drift,moss wave\n"
    edges = tree(("moss wave", "Tidal Hum"))
    assert families.read_corrections(corrections(tmp_path, text), edges) == {
        "quillcore": "ashgaze",
        "ashgaze": "moss wave",
        "velvet drift": "moss wave",
    }


# --- a genres.csv that cannot be read is refused, naming the line (#237)


def test_a_row_with_three_columns_is_refused_naming_its_line(tmp_path: Path) -> None:
    text = "genre,parent\nmoss wave,reggae\n# a note\nashgaze,rock,pop\nquillcore,metal\n"

    with pytest.raises(families.CorrectionsError, match="genres.csv line 4: expected a genre"):
        families.read_corrections(corrections(tmp_path, text))


@pytest.mark.parametrize("row", ["ashgaze,", ",rock", "ashgaze", " , "])
def test_a_row_with_an_empty_column_is_refused_naming_its_line(tmp_path: Path, row: str) -> None:
    text = f"genre,parent\nmoss wave,reggae\n{row}\n"

    with pytest.raises(families.CorrectionsError, match="genres.csv line 3: expected a genre"):
        families.read_corrections(corrections(tmp_path, text))


def test_a_first_line_that_is_a_correction_is_refused_naming_line_1(tmp_path: Path) -> None:
    text = "moss wave,reggae\ngenre,parent\n"

    with pytest.raises(families.CorrectionsError, match="genres.csv line 1: expected the header"):
        families.read_corrections(corrections(tmp_path, text))


def test_a_genre_in_two_rows_is_refused_naming_both_lines(tmp_path: Path) -> None:
    rows = [
        "moss wave,reggae",
        "",
        "# notes",
        "ashgaze,rock",
        "quillcore,metal",
        "",
        "Moss-Wave,pop",
    ]
    text = "genre,parent\n" + "\n".join(["velvet drift,jazz", *rows]) + "\n"

    with pytest.raises(families.CorrectionsError, match="genres.csv lines 3 and 9: .*two rows"):
        families.read_corrections(corrections(tmp_path, text))


def test_a_genre_repeated_with_the_same_parent_is_still_two_rows(tmp_path: Path) -> None:
    text = "genre,parent\nmoss wave,reggae\nmoss wave,reggae\n"

    with pytest.raises(families.CorrectionsError, match="genres.csv lines 2 and 3:"):
        families.read_corrections(corrections(tmp_path, text))


def test_a_parent_nothing_knows_is_refused_naming_the_line_and_the_parent(tmp_path: Path) -> None:
    text = "genre,parent\nmoss wave,reggae\nashgaze,Glimmerstep\n"

    with pytest.raises(families.CorrectionsError, match="genres.csv line 3: .*'Glimmerstep'"):
        families.read_corrections(corrections(tmp_path, text), tree(("velvet drift", "rock")))


@pytest.mark.parametrize(
    "parent", ["Electronic", "velvet drift", "tidal hum", "quillcore", "Heavy Metal"]
)
def test_a_parent_is_known_as_a_family_either_end_of_an_edge_or_another_row(
    tmp_path: Path, parent: str
) -> None:
    text = f"genre,parent\nashgaze,{parent}\nquillcore,rock\n"
    edges = tree(("velvet drift", "tidal hum"))

    assert families.read_corrections(corrections(tmp_path, text), edges)["ashgaze"] == fold(parent)


def test_a_parent_is_checked_against_the_shipped_tree_by_default(tmp_path: Path) -> None:
    known = corrections(tmp_path, "genre,parent\nmoss wave,techno\n")
    assert families.read_corrections(known) == {"moss wave": "techno"}

    known.write_text("genre,parent\nmoss wave,glimmerstep\n", encoding="utf-8")
    with pytest.raises(families.CorrectionsError, match="'glimmerstep'"):
        families.corrected(known)
