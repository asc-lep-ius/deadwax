"""The playlists a few typed letters could mean, the likeliest first.

The owner knows the playlist before the song, and the one they want is almost
always one they edited or played lately. So what was typed is matched against
every name in four tiers, best first:

1. the name starts with it;
2. a word in the name starts with it — words split at spaces, punctuation,
   underscores and camelCase, so ``spo`` finds ``__spookySongs__``;
3. it is anywhere in the name;
4. its letters are in the name in that order. Only when the first three found
   nothing: otherwise ``ch`` would list "black depth" under "chill".

Names and what was typed are compared folded — compatibility-decomposed,
casefolded and stripped of accents — so ``sl`` finds ``𝙡𝙤𝙣𝙜 𝙨𝙡𝙪𝙢𝙗𝙚𝙧``.

*Within a tier*, a playlist edited in the last week comes first, the newest
edit first; then the rest by how lately each was listened to — the latest
listening session played from it, see :mod:`deadwax.sync.sessions`; then by
name, and by slug where two names fold alike. Nothing typed lists every
playlist in that order.
"""

from __future__ import annotations

import unicodedata
from dataclasses import dataclass, field
from enum import IntEnum
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from deadwax.request.playlists import Playlist

#: How long an edit keeps a playlist above the listened order.
RECENT_SECONDS = 7 * 24 * 60 * 60

#: A playlist's name with room to spare. Anything longer is not one.
MAX_TYPED_LENGTH = 200


class Matched(IntEnum):
    """How a name matched what was typed, best first."""

    EVERYTHING = 0
    START = 1
    WORD = 2
    ANYWHERE = 3
    LETTERS = 4


@dataclass(frozen=True)
class Signals:
    """What orders the playlists within a tier."""

    #: Seconds since the epoch.
    now: float
    #: Slug → when the manifest was last edited on its own, in epoch seconds.
    edited: Mapping[str, float] = field(default_factory=dict[str, float])
    #: Slug → how much the playlist was listened to; more comes first.
    listened: Mapping[str, float] = field(default_factory=dict[str, float])


@dataclass(frozen=True)
class Ranked:
    """The playlists to offer, in order, and the one to take without asking."""

    playlists: list[Playlist]
    #: The one playlist whose name matched, when no other did. Never one that
    #: matched only by its letters in order: that is a guess, not an answer.
    only: Playlist | None = None


def rank(playlists: Sequence[Playlist], typed: str, signals: Signals) -> Ranked:
    """The playlists ``typed`` could mean, best first."""
    wanted = fold(typed.strip())
    tiers = {playlist.slug: matched(playlist.name, wanted) for playlist in playlists}
    found = [playlist for playlist in playlists if tiers[playlist.slug] is not None]
    if any(tiers[playlist.slug] != Matched.LETTERS for playlist in found):
        found = [playlist for playlist in found if tiers[playlist.slug] != Matched.LETTERS]
    found.sort(key=lambda playlist: (tiers[playlist.slug], *within(playlist, signals)))
    only = found[0] if len(found) == 1 and tiers[found[0].slug] != Matched.LETTERS else None
    return Ranked(found, only if wanted else None)


def matched(name: str, wanted: str) -> Matched | None:
    """The best tier ``name`` matches ``wanted`` in, ``wanted`` already folded."""
    if not wanted:
        return Matched.EVERYTHING
    folded = fold(name)
    if folded.startswith(wanted):
        return Matched.START
    composed = unicodedata.normalize("NFKC", name)
    if any(fold(composed[start:]).startswith(wanted) for start in word_starts(composed)):
        return Matched.WORD
    if wanted in folded:
        return Matched.ANYWHERE
    letters = [character for character in wanted if character.isalnum()]
    remaining = iter(folded)
    if letters and all(letter in remaining for letter in letters):
        return Matched.LETTERS
    return None


def within(playlist: Playlist, signals: Signals) -> tuple[bool, float, float, str, str]:
    """The order inside a tier: edited lately, newest first; then listened; then name."""
    edited = signals.edited.get(playlist.slug)
    recent = edited is not None and signals.now - edited <= RECENT_SECONDS
    return (
        not recent,
        -edited if recent and edited is not None else 0.0,
        -signals.listened.get(playlist.slug, 0.0),
        fold(playlist.name),
        playlist.slug,
    )


def fold(text: str) -> str:
    """``text`` compatibility-decomposed, casefolded and without its accents."""
    decomposed = unicodedata.normalize("NFKD", unicodedata.normalize("NFKD", text).casefold())
    return "".join(character for character in decomposed if not unicodedata.combining(character))


def word_starts(name: str) -> list[int]:
    """Where each word in ``name`` starts: after anything not a letter or digit, and at camelCase.

    ``__spookySongs__`` has words at ``spooky`` and ``Songs``; ``XMLParser`` at
    ``XML`` and ``Parser``.
    """
    starts: list[int] = []
    for index, character in enumerate(name):
        if not character.isalnum():
            continue
        previous = name[index - 1] if index else ""
        following = name[index + 1 : index + 2]
        if (
            not previous.isalnum()
            or (previous.islower() and character.isupper())
            or (previous.isupper() and character.isupper() and following.islower())
        ):
            starts.append(index)
    return starts
