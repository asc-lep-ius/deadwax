"""What was typed on the phone, as the MusicBrainz searches that forgive how it was typed.

The owner types on a phone keyboard, often while doing something else: a typo,
two words run together, a word split in two, half a title. Requiring every
typed word as typed found none of ``teardorp masive atack``, ``massiveattack
teardrop``, ``losing my relegion`` or ``bohemian rhaps`` (#42). So each word is
asked for with the ways it was likely mistyped beside it:

- *fuzzed by its length*: one edit for a word of five to seven letters, two
  from eight. A word of four letters or fewer is neither fuzzed nor required.
  Lucene keeps only the 50 nearest terms of a fuzzy word, and a short one has
  hundreds — ``lik~1`` lost "like" — so a short word only lifts the matches
  that have it, and those are mostly ``my``, ``ft`` and ``the`` anyway;
- *a prefix on the last word*, since the owner stops typing early;
- *run together with its neighbour*, so ``tear drop`` finds "Teardrop";
- *split in two*, when it is long, so ``massiveattack`` finds "Massive Attack".

Every other word must appear in the recording's title or its artist credit, in
one of those forms. That finds the song from either half, and keeps out the
thousands of recordings that share one common word with it. When that finds
nothing, :func:`any_word` asks for the same words with none required.

``dismax=true`` is not used: it makes every word optional with no minimum
match, so the rare misspelt words win — it returned "Atack" and "Relegion".
"""

from __future__ import annotations

from deadwax.resolve.musicbrainz import escape

#: A title and an artist with room to spare. Anything longer is not a search.
MAX_QUERY_LENGTH = 200

#: Shorter words are neither fuzzed nor required.
FUZZY_FROM = 5
#: From this length a word is allowed two edits rather than one.
TWO_EDITS_FROM = 8
#: The last word is also asked for as a prefix once it is this long.
PREFIX_FROM = 3
#: A word this long is also tried as two words, each at least ``SPLIT_PART`` long.
SPLIT_FROM = 8
SPLIT_PART = 3
#: Longer words are not split: every split point is two more clauses.
SPLIT_UP_TO = 24

#: Where a typed word is looked for: the recording's title and its artist credit.
FIELDS = ("recording", "artist")

#: Lifts a recording with an ISRC above the equally good matches without one.
RELEASED_BOOST = "isrc:*^4"


class QueryError(ValueError):
    """What was typed cannot be searched for."""


def words(typed: str) -> list[str]:
    """The words typed, lower-cased, refusing what cannot be searched for.

    Lower-cased, so ``AND``, ``OR`` and ``NOT`` typed as words stay words. A
    word with no letter or digit in it is dropped: a dash between the title and
    the artist is not something either of them contains.
    """
    if len(typed) > MAX_QUERY_LENGTH:
        raise QueryError(f"a search is at most {MAX_QUERY_LENGTH} characters")
    found = [word.lower() for word in typed.split() if any(c.isalnum() for c in word)]
    if not found:
        raise QueryError("type a song's title and its artist to search for it")
    return found


def fuzzy(typed: list[str]) -> str:
    """Each word in one of its forms, required once it is long enough to fuzz; then the boost.

    A search of short words alone requires none of them, and is
    :func:`any_word`'s: with nothing required the boost alone would match.
    """
    if not any(_required(word) for word in typed):
        return any_word(typed)
    clauses = (
        f"+({group})" if _required(word) else f"({group})"
        for word, group in zip(typed, _groups(typed), strict=True)
    )
    return f"{' '.join(clauses)} {RELEASED_BOOST}"


def any_word(typed: list[str]) -> str:
    """:func:`fuzzy`'s words with none of them required, though at least one must match."""
    groups = " ".join(f"({group})" for group in _groups(typed))
    return f"+({groups}) {RELEASED_BOOST}"


def by_isrc(isrcs: list[str]) -> str:
    """Every recording carrying any of ``isrcs``, which are well-formed and need no escaping."""
    return f"isrc:({' OR '.join(isrcs)})"


def _required(word: str) -> bool:
    """Long enough to fuzz, counting only its letters and digits: ``ac/dc`` has four."""
    return sum(character.isalnum() for character in word) >= FUZZY_FROM


def _groups(typed: list[str]) -> list[str]:
    """Each word's alternatives, ORed: one group per word, in the order typed."""
    return [" OR ".join(_alternatives(typed, index)) for index in range(len(typed))]


def _alternatives(typed: list[str], index: int) -> list[str]:
    word = typed[index]
    terms = [_fuzzed(word)]
    if index == len(typed) - 1 and word.isalnum() and len(word) >= PREFIX_FROM:
        terms.append(f"{word}*")
    terms.extend(_fuzzed(joined) for joined in _joined(typed, index))
    found = [f"{field}:{term}" for term in terms for field in FIELDS]
    found.extend(f'{field}:"{left} {right}"' for left, right in _splits(word) for field in FIELDS)
    return found


def _fuzzed(word: str) -> str:
    """The word as a term: escaped if it holds punctuation, which is never fuzzed.

    A fuzzy term skips the analyser, so ``ac/dc~1`` would look for "ac/dc"
    itself rather than the words the index split it into.
    """
    if not word.isalnum():
        return escape(word)
    if len(word) < FUZZY_FROM:
        return word
    return f"{word}~{2 if len(word) >= TWO_EDITS_FROM else 1}"


def _joined(typed: list[str], index: int) -> list[str]:
    """The word run together with the word before it and with the word after it."""
    pairs = ((index - 1, index), (index, index + 1))
    return [
        typed[first] + typed[second]
        for first, second in pairs
        if first >= 0 and second < len(typed) and typed[first].isalnum() and typed[second].isalnum()
    ]


def _splits(word: str) -> list[tuple[str, str]]:
    """Every way a long word could be two that were typed without the space between."""
    if not word.isalpha() or not SPLIT_FROM <= len(word) <= SPLIT_UP_TO:
        return []
    return [(word[:cut], word[cut:]) for cut in range(SPLIT_PART, len(word) - SPLIT_PART + 1)]
