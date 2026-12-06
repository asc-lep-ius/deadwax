"""What a recording is, when nobody has agreed on a name for it.

An ISRC is an identity the industry minted and everyone honours. 99.94% of the
Spotify library has one. A remix by a producer with three hundred followers has
none, will never have one, and its only identifier is a YouTube video that may
not exist next year.

Those are not two kinds of music, they are two kinds of identity, and forcing
one through the other is what breaks. So there are two tiers in one namespace:

* **Tier 1** -- the ISRC, exactly as before.
* **Tier 2** -- a key derived from the recording's own metadata, for everything
  else.

The model is MessyBrainz, which mints a local id for anything it cannot identify
and maps it to a real MBID later. Identity *upgrades over time* rather than being
demanded up front, and a track without one is a first-class citizen in the
meantime rather than a row that ``find`` cannot see.

**The key is derived, never stored.** It is a function of the manifest row, so
there is no field to migrate, no second source of truth to drift, and no way for
the key in a filename to disagree with the track it names. A manifest written
before this existed yields the same keys as one written after.

*Derived from the recording, never from where it came from.* A YouTube video id
is the most volatile identifier in the chain -- takedowns, re-uploads, region
blocks -- so it is recorded as provenance and never as identity. A key that
changes when a video dies would defeat the entire point of the manifest.
"""

from __future__ import annotations

import hashlib
import re
import unicodedata
from typing import TYPE_CHECKING

from deadwax.snapshot.manifest import normalise_isrc

if TYPE_CHECKING:
    from collections.abc import Sequence

    from deadwax.snapshot.manifest import Track

#: Marks a locally-minted key. An ISRC is exactly twelve characters in a fixed
#: shape, so a sixteen-character key starting with these letters cannot be
#: mistaken for one -- no separator is needed, which matters because a colon in
#: a filename is unreadable from Windows.
LOCAL_PREFIX = "DW"

#: Enough hash to make a collision not worth thinking about, short enough to
#: leave a filename readable.
LOCAL_DIGEST_LENGTH = 14

#: Durations are rounded before hashing. The same recording served by two
#: sources routinely differs by a few hundred milliseconds -- a trailing silence
#: trimmed, a different encoder -- and a key that changed with it would mint a
#: new identity for the same track on every re-download.
DURATION_BUCKET_SECONDS = 2

_LOCAL_KEY = re.compile(rf"^{LOCAL_PREFIX}[0-9A-F]{{{LOCAL_DIGEST_LENGTH}}}$")
_UNINTERESTING = re.compile(r"[^a-z0-9]+")


def key_for(track: Track) -> str | None:
    """The identity of ``track``: its ISRC, or a key derived from what it is.

    ``None`` only when there is nothing to derive from -- no ISRC, no title and
    no artist -- which is a row that needs a human before it can be anything.
    """
    if track.isrc is not None and (isrc := normalise_isrc(track.isrc)) is not None:
        return isrc
    return local_key(track.title, track.artists, track.duration_ms)


def local_key(title: str | None, artists: Sequence[str], duration_ms: int | None) -> str | None:
    """A deterministic key for a recording nobody has issued an ISRC for.

    Built from normalised title, artists and a coarse duration, so the same
    recording yields the same key from a Spotify row, a YouTube title or a
    hand-written manifest entry.
    """
    parts = [_normalise(title or ""), *sorted(_normalise(a) for a in artists)]
    if not any(parts):
        return None
    if duration_ms is not None:
        bucket = round(duration_ms / 1000 / DURATION_BUCKET_SECONDS)
        parts.append(str(bucket))
    digest = hashlib.sha256("\x1f".join(parts).encode()).hexdigest().upper()
    return f"{LOCAL_PREFIX}{digest[:LOCAL_DIGEST_LENGTH]}"


def is_local(key: str) -> bool:
    """Whether a key was minted here rather than issued by the industry."""
    return bool(_LOCAL_KEY.match(key))


def normalise(key: str) -> str | None:
    """A key in its canonical form, whichever tier it belongs to.

    The one place that decides whether something found in a filename is an
    identity at all, so that ``find`` and ``index`` agree with each other and
    with what was written.
    """
    candidate = key.strip().upper()
    if _LOCAL_KEY.match(candidate):
        return candidate
    return normalise_isrc(key)


def _normalise(value: str) -> str:
    """Fold a title or artist to the part that identifies it.

    Accents, case and punctuation all differ between a Spotify row and a YouTube
    title for the same recording, and none of them change which recording it is.
    """
    folded = unicodedata.normalize("NFKD", value).encode("ascii", "ignore").decode()
    return _UNINTERESTING.sub(" ", folded.lower()).strip()
