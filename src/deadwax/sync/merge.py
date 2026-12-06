"""Merging a playlist's edits with its manifest's, three ways.

Three lists meet here: the **base**, what the sync last pushed; the playlist as
**pulled** now; and the manifest's own rows. Each side's edits are whatever it
did since the base, and both sides' edits apply:

* *A removal on either side applies.* The playlist's takes the row out of the
  manifest; the manifest's leaves the song out of the next push. A row that was
  never pushed — a track not downloaded yet — can never read as a removal,
  because the playlist cannot drop what it was never sent. Nor can a song whose
  file has left the library: the playlist lost that one, nobody removed it.
* *An addition on either side applies.* One made in the playlist keeps its
  place in the playlist. One only the manifest holds stays behind the nearest
  row before it that both sides still hold, and is appended only if neither
  side holds any row it stood beside. Where both sides put something in the
  same gap, the side whose order wins keeps its own first: a song added on the
  phone and one appended to the manifest both land at the end, the phone's
  first.
* *If only one side reordered, its order wins.* If both did, the playlist's
  does: the phone is where a person was looking.

Diffing the playlist against the manifest instead of the base would read every
row Navidrome has never seen as a song somebody removed.

Counts, not sets: a playlist can hold one recording twice, and removing one of
two copies is an edit like any other. Tempus saves an edit by replacing the
whole list and Subsonic has no move operation, so there are no edit events to
replay — only full ordered lists to compare.

Pure functions over rows and identities; nothing here knows about a server.
"""

from __future__ import annotations

from collections import Counter, defaultdict, deque
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

from deadwax.library import identity

if TYPE_CHECKING:
    from collections.abc import Collection, Mapping, Sequence

    from deadwax.snapshot.manifest import Track

#: A manifest row by its index, or a row made for a song added in the playlist.
type _Item = int | Track


@dataclass(frozen=True)
class Merge:
    """The manifest's rows after both sides' edits, and what the playlist's were."""

    tracks: tuple[Track, ...]
    added: tuple[Track, ...] = ()
    removed: tuple[Track, ...] = ()
    reordered: bool = False
    #: Rows the playlist dropped whose file has left the library. Kept.
    left_library: tuple[Track, ...] = ()

    @property
    def changed(self) -> bool:
        return bool(self.added or self.removed or self.reordered)


def additions(base: Sequence[str], pulled: Sequence[str]) -> set[str]:
    """Identities the playlist holds more copies of than were pushed."""
    return set(Counter(pulled) - Counter(base))


def banned_additions(
    base: Sequence[str], pulled: Sequence[str], banned_keys: Collection[str]
) -> Counter[str]:
    """The copies of banned identities the playlist holds beyond what was pushed."""
    extra = Counter(pulled) - Counter(base)
    return Counter({key: count for key, count in extra.items() if key in banned_keys})


def without_additions(pulled: Sequence[str], refused: Counter[str]) -> list[str]:
    """``pulled`` less the refused copies, taken from the end as an addition would be."""
    left = Counter(refused)
    kept: list[str] = []
    for key in reversed(pulled):
        if left[key] > 0:
            left[key] -= 1
        else:
            kept.append(key)
    kept.reverse()
    return kept


def merge(
    rows: Sequence[Track],
    *,
    base: Sequence[str],
    pulled: Sequence[str],
    templates: Mapping[str, Track],
    added_at: str,
    gone: Collection[str] = (),
) -> Merge:
    """Merge the playlist's edits since ``base`` with the manifest's ``rows``.

    ``templates`` holds a row to copy for every identity in :func:`additions`;
    a new row is that template with ``added_at`` set to now. ``gone`` names
    identities whose file has left the library: the playlist dropping one of
    those is not a removal.
    """
    keys = [identity.key_for(row) for row in rows]
    kept, removed, left = _remove(rows, keys, base, pulled, gone)
    new_rows = _new_rows(keys, kept, base, pulled, templates, added_at)
    playlist = _match(keys, kept, pulled, new_rows)
    shared = {item for item in playlist if isinstance(item, int)}
    if _only_the_manifest_reordered(keys, kept, base, pulled):
        ordered = _weave(kept, playlist, shared)
    else:
        ordered = _weave(playlist, kept, shared)

    if not new_rows and ordered == kept and len(kept) == len(rows):
        return Merge(tuple(rows), left_library=tuple(left))
    tracks = tuple(
        replace(rows[item] if isinstance(item, int) else item, position=position)
        for position, item in enumerate(ordered)
    )
    surviving = [item for item in ordered if isinstance(item, int)]
    return Merge(
        tracks=tracks,
        added=tuple(track for _, track in new_rows),
        removed=tuple(removed),
        reordered=surviving != sorted(surviving),
        left_library=tuple(left),
    )


def _remove(
    rows: Sequence[Track],
    keys: Sequence[str | None],
    base: Sequence[str],
    pulled: Sequence[str],
    gone: Collection[str],
) -> tuple[list[int], list[Track], list[Track]]:
    """Drop one row per copy that was pushed and is now missing, from the end.

    Returns the surviving indices, the rows dropped, and the rows that would
    have been dropped but stay because their identity is in ``gone``.
    """
    missing = Counter(base) - Counter(pulled)
    dropped: set[int] = set()
    stayed: set[int] = set()
    for index in reversed(range(len(rows))):
        key = keys[index]
        if key is None or missing[key] <= 0:
            continue
        missing[key] -= 1
        (stayed if key in gone else dropped).add(index)
    kept = [index for index in range(len(rows)) if index not in dropped]
    return kept, [rows[i] for i in sorted(dropped)], [rows[i] for i in sorted(stayed)]


def _new_rows(
    keys: Sequence[str | None],
    kept: Sequence[int],
    base: Sequence[str],
    pulled: Sequence[str],
    templates: Mapping[str, Track],
    added_at: str,
) -> list[tuple[str, Track]]:
    """One row per copy added in the playlist that no manifest row already stands for.

    A row the manifest holds beyond what was pushed — one that was not in the
    library at the last push — is that copy already, so it is moved rather than
    duplicated. Without that, adding a song in the app that the manifest was
    only waiting to download would list it twice.
    """
    pushed = Counter(base)
    held = Counter(key for index in kept if (key := keys[index]) is not None)
    new: list[tuple[str, Track]] = []
    for key, extra in (Counter(pulled) - pushed).items():
        unpushed = max(0, held[key] - pushed[key])
        for _ in range(max(0, extra - unpushed)):
            new.append((key, replace(templates[key], added_at=added_at, requested=False)))
    return new


def _match(
    keys: Sequence[str | None],
    kept: Sequence[int],
    pulled: Sequence[str],
    new_rows: Sequence[tuple[str, Track]],
) -> list[_Item]:
    """The playlist, in its order, as the manifest rows and new rows standing for it.

    Each identity's surviving rows, in manifest order, then its new ones: the
    first that many are matched to the playlist's copies of it. A copy left
    unmatched is a song the manifest dropped since the last push, and the
    manifest's removal applies, so it is not brought back.
    """
    queues: dict[str, deque[_Item]] = defaultdict(deque)
    for index in kept:
        key = keys[index]
        if key is not None:
            queues[key].append(index)
    for key, track in new_rows:
        queues[key].append(track)
    return [queues[key].popleft() for key in pulled if queues[key]]


def _only_the_manifest_reordered(
    keys: Sequence[str | None], kept: Sequence[int], base: Sequence[str], pulled: Sequence[str]
) -> bool:
    """Whether the manifest moved songs both sides still hold, and the playlist did not.

    Order is compared over the copies all three lists hold, so an addition or a
    removal on either side never reads as a reorder.
    """
    held = [key for index in kept if (key := keys[index]) is not None]
    common = Counter(base) & Counter(pulled) & Counter(held)
    before = _restricted(base, common)
    return _restricted(held, common) != before and _restricted(pulled, common) == before


def _restricted(keys: Sequence[str], counts: Counter[str]) -> list[str]:
    """``keys`` in order, keeping only the first ``counts[key]`` copies of each."""
    left = Counter(counts)
    kept: list[str] = []
    for key in keys:
        if left[key] > 0:
            left[key] -= 1
            kept.append(key)
    return kept


def _weave(
    primary: Sequence[_Item], secondary: Sequence[_Item], shared: Collection[int]
) -> list[_Item]:
    """``primary``'s order, with every item only ``secondary`` holds woven in.

    Such an item follows the nearest shared item before it in ``secondary``,
    behind whatever ``primary`` itself put after that item; one with none
    before it leads, again behind ``primary``'s own. Only with no shared item
    on either side of it is it appended.
    """
    behind: dict[int | None, list[_Item]] = defaultdict(list)
    previous: int | None = None
    for item in secondary:
        if isinstance(item, int) and item in shared:
            previous = item
        else:
            behind[previous].append(item)

    if not shared:
        return [*primary, *behind[None]]
    ordered: list[_Item] = []
    due = behind[None]
    for item in primary:
        if isinstance(item, int) and item in shared:
            ordered.extend(due)
            due = behind[item]
        ordered.append(item)
    return [*ordered, *due]
