"""The order a search's matches are offered in: the song first, its versions after.

A well-known song is on MusicBrainz as a hundred recordings — the album take,
compilations of it, live takes, remixes, covers, karaoke — and a forgiving
search matches them all about equally well. MusicBrainz's score cannot tell
them apart, but the answer it comes with can, and nothing here costs another
request:

- *releases*: the recording everyone means is on hundreds of releases, and a
  live take on one or two. Counted on a log scale, ``15·log10(1 + releases)``,
  so a hundred releases is worth 30 and the thousandth adds little;
- *a plain album, single or EP* among them, with no secondary type: the
  recording was issued as itself, not only on a compilation;
- *an ISRC*: a label issued it;
- *live, remix, edit, demo, karaoke or cover* in its title or disambiguation
  counts against it, unless that word was typed: whoever types "remix" means it.

Those settle the order; closeness of the title and artists to what was typed
breaks a tie, as trigram Jaccard similarity. In the research probes for #42 the
rule put the studio recording first in each of the eight searches that found it.
"""

from __future__ import annotations

import math
import re
from typing import TYPE_CHECKING

from deadwax.request.ranking import fold

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence

    from deadwax.resolve.musicbrainz import Hit

RELEASES_WEIGHT = 15.0
PLAIN_RELEASE_BONUS = 10.0
ISRC_BONUS = 5.0
VARIANT_PENALTY = 40.0

#: What a recording that is not the song itself says it is.
VARIANT_WORDS = frozenset({"live", "remix", "edit", "demo", "karaoke", "cover"})

_NOT_A_WORD = re.compile(r"[^0-9a-z]+")


def ranked(hits: Iterable[Hit], typed: str) -> list[Hit]:
    """``hits`` best first. A tie keeps MusicBrainz's order, so the answer is the same each time."""
    wanted = _words(typed)
    return sorted(hits, key=lambda hit: (-worth(hit, wanted), -closeness(hit, typed)))


def by_isrc_order(hits: Iterable[Hit], isrcs: Sequence[str], typed: str) -> list[Hit]:
    """``hits`` in the order ``isrcs`` came in, :func:`ranked` among those sharing one.

    A recording carrying several of them is placed at the first.
    """
    position = {isrc: index for index, isrc in enumerate(isrcs)}

    def first(hit: Hit) -> int:
        return min(
            (position[isrc] for isrc in hit.recording.isrcs if isrc in position), default=len(isrcs)
        )

    return sorted(ranked(hits, typed), key=first)


def worth(hit: Hit, typed: frozenset[str]) -> float:
    """MusicBrainz's score, with what the hit says about being the song itself."""
    text = _words(" ".join((hit.recording.title or "", hit.disambiguation)))
    return (
        hit.score
        + RELEASES_WEIGHT * math.log10(1 + hit.releases)
        + (PLAIN_RELEASE_BONUS if hit.plain_release else 0.0)
        + (ISRC_BONUS if hit.recording.isrcs else 0.0)
        - (VARIANT_PENALTY if (VARIANT_WORDS & text) - typed else 0.0)
    )


def closeness(hit: Hit, typed: str) -> float:
    """How alike the hit's title and artists are to what was typed: 0 to 1.

    By trigrams, so a typo, a missing space or a different word order costs a
    few of them rather than the whole word.
    """
    named = " ".join((hit.recording.title or "", *hit.recording.artists))
    ours, theirs = _trigrams(typed), _trigrams(named)
    union = ours | theirs
    return len(ours & theirs) / len(union) if union else 0.0


def _words(text: str) -> frozenset[str]:
    return frozenset(_plain(text).split())


def _plain(text: str) -> str:
    return _NOT_A_WORD.sub(" ", fold(text)).strip()


def _trigrams(text: str) -> set[str]:
    padded = f"  {_plain(text)} "
    return {padded[index : index + 3] for index in range(len(padded) - 2)}
