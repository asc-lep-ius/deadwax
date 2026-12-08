"""A genre name's family, from the Wikidata tree shipped with deadwax (#182, #233).

The genre names deadwax holds do not line up with each other: nothing in the
export or in MusicBrainz's web service says that two hardcore subgenres belong
together. Wikidata's subclass edges between music genres do, so a copy of them
ships as package data, ``data/genre-tree.tsv``, regenerated only by a
maintainer running ``tools/genre-tree.py`` in a reviewed commit. deadwax never
fetches it: deriving a family needs no network, and a family never changes
because Wikidata did.

**A name's family** is the name itself when it is one of :data:`FAMILIES`,
else the nearest ancestor that is one, searched breadth first to at most
:data:`MAX_LEVELS` levels, two families at the same distance settled by the
list's order. A name the search does not reach a family from, including one
inside a cycle of the tree, has none. Names are compared folded (:func:`fold`); a name is
still written as its source gave it. **A song's family** is that of the first of
its chosen genres that has one (:func:`song_family`), and its genre tag holds
that family first, then the chosen names (:func:`tag_values`).

**The owner's corrections** are ``genres.csv`` in the home (#235), committed as
``overrides.csv`` is: a decision. Line 1 is the header ``genre,parent``; blank
lines and lines starting with ``#`` are skipped, and each other row gives a
genre, matched folded, the one parent that replaces every parent the tree gives
it (:meth:`Tree.corrected`). The parent may be a family, a name the tree holds
or another row's genre, and the family is searched onward from it. A genre
in two rows, a parent that is none of those three, and rows that form a cycle
among themselves, a genre that is its own parent included, are refused, naming
the lines, rather than read past (#237). Absent means no corrections.
The family is derived each run and stored nowhere, so an edit takes effect on
the next run.
"""

from __future__ import annotations

import csv
import re
from collections import Counter, defaultdict
from dataclasses import dataclass
from functools import cache
from importlib.resources import files
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping
    from pathlib import Path

#: The fixed families, in the order that also breaks ties.
FAMILIES: tuple[str, ...] = (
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

#: Folded names read as a family. No other alias ships: the rest are the owner's.
ALIASES: Mapping[str, str] = {
    "heavy metal": "metal",
    "punk rock": "punk",
    "rhythm and blues": "r&b",
    "contemporary r&b": "r&b",
    "latin american": "latin",
}

#: How many levels up the search looks: a family further away is not found.
MAX_LEVELS = 6

#: The most values a genre tag holds: the family and the chosen names (#238).
MAX_TAG_VALUES = 4

#: The shipped tree, inside this package.
TREE_PACKAGE = "deadwax.resolve"
TREE_FILE = "genre-tree.tsv"
TREE_PATH = ("data", TREE_FILE)
#: The column header between the file's ``#`` header and its edges.
COLUMNS = ("child", "parent")
#: ``genres.csv``'s header, its line 1.
CORRECTION_COLUMNS = ("genre", "parent")

_RANK = {name: index for index, name in enumerate(FAMILIES)}
_SPACE = re.compile(r"\s+")
_SUFFIX = " music"


class TreeError(ValueError):
    """The tree file is not one this build can read."""


class CorrectionsError(ValueError):
    """``genres.csv`` holds a line this build will not guess around."""


def fold(name: str) -> str:
    """A genre name as two are compared: lowercased, hyphens as spaces, one
    space per run, a trailing " music" dropped, then :data:`ALIASES`."""
    folded = _SPACE.sub(" ", name.lower().replace("-", " ")).strip()
    folded = folded.removesuffix(_SUFFIX)
    return ALIASES.get(folded, folded)


@dataclass(frozen=True)
class Tree:
    """Child-to-parent edges between folded genre names."""

    parents: Mapping[str, frozenset[str]]

    @classmethod
    def from_edges(cls, edges: Iterable[tuple[str, str]]) -> Tree:
        """Fold both ends of every edge; an edge folding onto itself is dropped."""
        parents: defaultdict[str, set[str]] = defaultdict(set)
        for child, parent in edges:
            folded_child, folded_parent = fold(child), fold(parent)
            if folded_child and folded_parent and folded_child != folded_parent:
                parents[folded_child].add(folded_parent)
        return cls({child: frozenset(names) for child, names in parents.items()})

    @classmethod
    def parse(cls, text: str) -> Tree:
        """Read the shipped format: ``#`` lines, the column header, then one
        tab-separated child and parent per line."""
        return cls.from_edges(_edges(text))

    def corrected(self, corrections: Mapping[str, str]) -> Tree:
        """This tree with each corrected genre's parents replaced by its one row's parent.

        ``corrections`` is folded genre to folded parent, as
        :func:`read_corrections` returns it.
        """
        parents = dict(self.parents)
        for genre, parent in corrections.items():
            parents[genre] = frozenset({parent})
        return Tree(parents)

    def names(self) -> frozenset[str]:
        """Every folded name at either end of an edge."""
        return frozenset(self.parents).union(*self.parents.values())


def _edges(text: str) -> Iterable[tuple[str, str]]:
    header_seen = False
    for number, line in enumerate(text.splitlines(), start=1):
        if not line.strip() or line.startswith("#"):
            continue
        columns = tuple(line.split("\t"))
        if not header_seen:
            if columns != COLUMNS:
                raise TreeError(f"{TREE_FILE} line {number}: expected the header child<TAB>parent")
            header_seen = True
            continue
        if len(columns) != 2 or not all(column.strip() for column in columns):
            raise TreeError(f"{TREE_FILE} line {number}: expected a child and a parent")
        yield columns[0], columns[1]
    if not header_seen:
        raise TreeError(f"{TREE_FILE}: no child<TAB>parent header")


@cache
def shipped() -> Tree:
    """The tree in the installed package, read through importlib.resources."""
    return Tree.parse(files(TREE_PACKAGE).joinpath(*TREE_PATH).read_text(encoding="utf-8"))


def family(name: str, tree: Tree) -> str | None:
    """``name``'s family: itself, else its nearest ancestor within
    :data:`MAX_LEVELS` that is one."""
    start = fold(name)
    if start in _RANK:
        return start
    seen = {start}
    frontier = [start]
    for _ in range(MAX_LEVELS):
        reached = {parent for child in frontier for parent in tree.parents.get(child, ())} - seen
        found = [parent for parent in reached if parent in _RANK]
        if found:
            return min(found, key=_RANK.__getitem__)
        if not reached:
            return None
        seen |= reached
        frontier = sorted(reached)
    return None


def song_family(names: Iterable[str], tree: Tree) -> str | None:
    """The family of the first of a song's chosen ``names`` that has one."""
    return next((found for name in names if (found := family(name, tree)) is not None), None)


def tag_values(names: Iterable[str], tree: Tree) -> tuple[str, ...]:
    """A song's genre tag: its family, then its chosen ``names`` (#238).

    A name that folds to the family is dropped, the family being written in its
    own spelling once; a song with no family is tagged with its names alone.
    At most :data:`MAX_TAG_VALUES` values.
    """
    chosen = tuple(names)
    found = song_family(chosen, tree)
    if found is None:
        return chosen[:MAX_TAG_VALUES]
    rest = tuple(name for name in chosen if fold(name) != found)
    return (found, *rest)[:MAX_TAG_VALUES]


def without_family(songs: Iterable[Iterable[str]], tree: Tree) -> list[tuple[str, int]]:
    """Each chosen name with no family, and how many of ``songs`` carry it, most first.

    ``songs`` holds one song's chosen names each, a song counted once per name
    however it spells it. A name is given as the first song carrying it spelled
    it; ties are in folded order.
    """
    carried: Counter[str] = Counter()
    spelled: dict[str, str] = {}
    for names in songs:
        folded = {fold(name): name for name in reversed(tuple(names))}
        for key, name in folded.items():
            if family(key, tree) is None:
                carried[key] += 1
                spelled.setdefault(key, name)
    ranked = sorted(carried, key=lambda key: (-carried[key], key))
    return [(spelled[key], carried[key]) for key in ranked]


def read_corrections(path: Path, tree: Tree | None = None) -> dict[str, str]:
    """``genres.csv``: folded genre to folded parent; absent, none.

    A parent is checked against ``tree``, the shipped one unless another is given.

    :raises CorrectionsError: the file is not UTF-8 text, there is no header on
        line 1, a row is not a genre and a parent, a genre is in two rows, rows
        form a cycle, or a parent is no family, in no edge of ``tree`` and no
        other row's genre; naming the file, and the lines.
    :raises OSError: the file exists and could not be read.
    """
    if not path.is_file():
        return {}
    try:
        # utf-8-sig: a spreadsheet's "CSV UTF-8" starts with a byte-order mark.
        text = path.read_text(encoding="utf-8-sig")
    except UnicodeDecodeError as exc:
        raise CorrectionsError(f"{path} is not UTF-8 text: {exc}") from exc
    corrections: dict[str, str] = {}
    lines: dict[str, int] = {}
    written: dict[str, str] = {}
    for number, line in enumerate(text.splitlines(), start=1):
        row: list[str] = next(iter(csv.reader([line])), None) or []
        if number == 1:
            if tuple(column.strip() for column in row) != CORRECTION_COLUMNS:
                raise CorrectionsError(f"{path} line 1: expected the header genre,parent")
            continue
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        folded = tuple(fold(column) for column in row)
        if len(folded) != len(CORRECTION_COLUMNS) or not all(folded):
            raise CorrectionsError(f"{path} line {number}: expected a genre and a parent")
        genre, parent = folded
        if genre in lines:
            raise CorrectionsError(
                f"{path} lines {lines[genre]} and {number}: the genre {row[0].strip()!r} "
                "is in two rows; keep the one whose parent is right"
            )
        corrections[genre] = parent
        lines[genre] = number
        written[genre] = row[1].strip()
    _refuse_cycles(path, corrections, lines)
    _refuse_unknown_parents(path, corrections, lines, written, tree or shipped())
    return corrections


def _refuse_unknown_parents(
    path: Path,
    corrections: Mapping[str, str],
    lines: Mapping[str, int],
    written: Mapping[str, str],
    tree: Tree,
) -> None:
    """Refuse the first row whose parent nothing knows: a typo is not a new genre."""
    held = tree.names()
    for genre, parent in corrections.items():
        if parent in _RANK or parent in corrections or parent in held:
            continue
        raise CorrectionsError(
            f"{path} line {lines[genre]}: the parent {written[genre]!r} is no family, "
            "no name in the genre tree and no other row's genre"
        )


def _refuse_cycles(path: Path, corrections: Mapping[str, str], lines: Mapping[str, int]) -> None:
    """Refuse the first cycle among the rows, naming every line of it.

    Each genre has one parent, so following parents from any genre either
    leaves the rows or comes back to a genre already on the same walk.
    """
    settled: set[str] = set()
    for start in corrections:
        walk: list[str] = []
        genre = start
        while genre in corrections and genre not in settled:
            if genre in walk:
                cycle = walk[walk.index(genre) :]
                raise CorrectionsError(_cycle_message(path, sorted(lines[name] for name in cycle)))
            walk.append(genre)
            genre = corrections[genre]
        settled.update(walk)


def _cycle_message(path: Path, numbers: list[int]) -> str:
    if len(numbers) == 1:
        return f"{path} line {numbers[0]}: a genre cannot be its own parent"
    named = ", ".join(str(number) for number in numbers[:-1]) + f" and {numbers[-1]}"
    return f"{path} lines {named}: these rows are each other's parents, so none has a family"


def corrected(path: Path) -> Tree:
    """The shipped tree with ``genres.csv``'s rows applied.

    :raises CorrectionsError: see :func:`read_corrections`.
    """
    tree = shipped()
    return tree.corrected(read_corrections(path, tree))
