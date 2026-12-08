"""Asking AcoustID which recording a file's audio is (#51).

Every file in the library already carries its Chromaprint fingerprint
(:mod:`deadwax.library.fingerprint`), so this decodes nothing: it sends the
fingerprint and the file's length, and AcoustID answers with the MusicBrainz
recordings that audio has been submitted as. That is the one check that does
not trust what anybody *called* an upload. A live cut fingerprints as the live
recording, or as nothing at all -- never as the studio one, because Chromaprint
matches near-identical audio and a performance is a different audio stream.

Three answers, and only one of them is a judgement against a file:

* **confirmed** -- AcoustID returns the recording the manifest names, by MBID;
  or a recording of the same title on the live album the manifest's row names
  (#57: Slaid Cleaves' *Sorrow & Smoke* is a live album, and asked for as one);
  or a recording of the same title on a plain album, single or EP, with no
  same-titled match that looks live.
* **live** -- the same-titled recordings it returns look live, and none is on
  a plain release: on live albums only, or titled "(live)". The ``Live``
  secondary type is MusicBrainz's, set by editors on the release group.
* **unknown** -- no match, matches that settle nothing, or both kinds at once.
  Obscure tracks are often simply not in AcoustID; measured on 80 random files
  of this library, 22 had no match, nearly all of them small artists.

Compilations are no evidence either way, and that is measured rather than
assumed. Bob Marley's Lyceum "No Woman, No Cry" is the version on *Legend* and
a dozen other compilations, and came out as a plain single too. Its AcoustID
cluster holds both that and recordings titled "(live)", so it reads as both
kinds and is left to the title -- where counting a compilation as a studio
release would have confirmed a live recording outright.

``unknown`` is not a verdict that the file is wrong. It is what the slower,
title-based check in :mod:`deadwax.acquire.versions` is for.

AcoustID asks for no more than three requests a second, and this client keeps
to that by itself, so the caller has nothing to get wrong.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING

from deadwax.resolve.musicbrainz import RateLimiter
from deadwax.snapshot.jsonread import read_objects, read_str, read_strs
from deadwax.snapshot.transport import USER_AGENT, SpotifyError, SpotifyHTTPError

if TYPE_CHECKING:
    from collections.abc import Sequence

    from deadwax.snapshot.jsonread import JsonObject
    from deadwax.snapshot.transport import Transport

API_URL = "https://api.acoustid.org/v2/lookup"

#: The variable the application key is read from, in ``secrets/.env``.
KEY_VARIABLE = "ACOUSTID_API_KEY"

#: AcoustID's documented ceiling: three requests a second.
SECONDS_BETWEEN_REQUESTS = 1 / 3

#: What to ask AcoustID to send back with each match: the recordings, and the
#: release groups they appear on, which carry MusicBrainz's ``Live`` type.
META = "recordings releasegroups"

#: Below this AcoustID is matching on a fragment, and a fragment of a studio
#: track is in its live performance too. Every real match in the sample scored
#: above 0.9.
MIN_SCORE = 0.5

#: MusicBrainz's secondary release-group type for a live album.
LIVE_TYPE = "Live"

#: How MusicBrainz titles a recording that was performed live, when it says so
#: in the title at all: "No Woman No Cry (live)".
_LIVE_TITLE = re.compile(r"[(\[][^)\]]*\blive\b", re.IGNORECASE)

#: Brackets and what follows a separator, which say which *edit* a recording
#: is -- "(Remastered 2011)", "- Radio Edit" -- and not which song.
_EDIT_SUFFIX = re.compile(r"\s*(?:[(\[].*?[)\]]|\s[-–—]\s.*)", re.UNICODE)
_NOT_LETTERS = re.compile(r"[^a-z0-9]+")


class AcoustIDError(Exception):
    """AcoustID could not be asked, or answered with an error. Never carries the key."""


@dataclass(frozen=True)
class ReleaseGroup:
    """One album, single or EP a recording appears on, as AcoustID names it."""

    title: str | None
    #: MusicBrainz's secondary types. Empty for a plain album, single or EP.
    types: tuple[str, ...] = ()

    @property
    def live(self) -> bool:
        return LIVE_TYPE in self.types


class Kind(StrEnum):
    """What AcoustID says about one file."""

    CONFIRMED = "confirmed"
    LIVE = "live"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class Match:
    """One recording AcoustID says the audio is."""

    recording_id: str
    title: str | None
    score: float
    release_groups: tuple[ReleaseGroup, ...] = ()

    @property
    def only_live(self) -> bool:
        """Whether MusicBrainz lists this recording on live albums and nothing else."""
        return bool(self.release_groups) and all(group.live for group in self.release_groups)

    @property
    def looks_live(self) -> bool:
        """Whether MusicBrainz lists it only on live albums, or titles it live."""
        return self.only_live or bool(self.title and _LIVE_TITLE.search(self.title))

    @property
    def on_plain_release(self) -> bool:
        """Whether it is on an album, single or EP with no secondary type at all.

        A compilation does not count: the live take a label put on a best-of is
        still the live take.
        """
        return not self.looks_live and any(not group.types for group in self.release_groups)


@dataclass(frozen=True)
class AudioVerdict:
    """What AcoustID said, and the evidence a person reads to check it."""

    kind: Kind
    evidence: str


class Client:
    """Looks fingerprints up on AcoustID, at most three a second."""

    def __init__(
        self,
        key: str,
        transport: Transport,
        *,
        limiter: RateLimiter | None = None,
        api_url: str = API_URL,
    ) -> None:
        self._key = key
        self._transport = transport
        self._limiter = limiter or RateLimiter(SECONDS_BETWEEN_REQUESTS)
        self._api_url = api_url

    def lookup(self, fingerprint: str, duration_seconds: int) -> tuple[Match, ...]:
        """The recordings this audio has been identified as, best first.

        A POST, so the fingerprint -- kilobytes of it -- and the key travel in
        the body rather than in a URL that ends up in a log.

        :raises AcoustIDError: the request failed, or AcoustID refused it.
        """
        self._limiter.wait()
        form = {
            "client": self._key,
            "meta": META,
            "duration": str(duration_seconds),
            "fingerprint": fingerprint,
            "format": "json",
        }
        try:
            payload = self._transport.request(
                "POST", self._api_url, headers={"User-Agent": USER_AGENT}, form=form
            )
        except SpotifyHTTPError as exc:
            # The transport is shared with Spotify, whose name its errors carry.
            # Its detail is AcoustID's own message: "invalid API key" for a bad one.
            raise AcoustIDError(f"AcoustID answered {exc.status}: {exc.detail}") from exc
        except SpotifyError as exc:
            raise AcoustIDError(f"AcoustID could not be reached: {exc}") from exc
        if read_str(payload, "status") != "ok":
            raise AcoustIDError(f"AcoustID refused the lookup: {payload.get('error')}")
        return parse(payload)


def parse(payload: JsonObject) -> tuple[Match, ...]:
    """Every recording in a lookup response, flattened across its results."""
    matches: list[Match] = []
    for result in read_objects(payload, "results"):
        score = result.get("score")
        if not isinstance(score, (int, float)):
            continue
        for recording in read_objects(result, "recordings"):
            recording_id = read_str(recording, "id")
            if recording_id is None:
                continue
            groups = tuple(
                ReleaseGroup(read_str(group, "title"), read_strs(group, "secondarytypes"))
                for group in read_objects(recording, "releasegroups")
            )
            matches.append(Match(recording_id, read_str(recording, "title"), float(score), groups))
    return tuple(matches)


def classify(
    matches: Sequence[Match], *, mbid: str | None, title: str | None, album: str | None = None
) -> AudioVerdict:
    """What AcoustID's matches say about a file the manifest calls ``title`` / ``mbid``.

    ``album`` is the album the manifest's row is from. When that is a live
    album MusicBrainz lists one of the matches on, the row asked for the live
    recording, and the file is it.
    """
    confident = [match for match in matches if match.score >= MIN_SCORE]
    if not confident:
        return AudioVerdict(Kind.UNKNOWN, "AcoustID has no match for this audio")
    if mbid is not None:
        for match in confident:
            if match.recording_id == mbid:
                return AudioVerdict(
                    Kind.CONFIRMED,
                    f"AcoustID matches the manifest's recording {mbid} ({match.score:.2f})",
                )
    wanted = song_of(title)
    same = [match for match in confident if wanted and song_of(match.title) == wanted]
    named = _on_the_live_album_named(same, album)
    if named is not None:
        return named
    studio = next((match for match in same if match.on_plain_release), None)
    live = sorted({match.recording_id for match in same if match.looks_live})
    if studio is not None and live:
        return AudioVerdict(
            Kind.UNKNOWN,
            f"AcoustID knows this audio as studio recording {studio.recording_id} and as live "
            f"recording(s) {', '.join(live)}",
        )
    if studio is not None:
        return AudioVerdict(
            Kind.CONFIRMED,
            f"AcoustID matches {studio.recording_id} ({studio.title!r}, {studio.score:.2f}), "
            "which MusicBrainz lists on a plain album, single or EP",
        )
    if live:
        return AudioVerdict(
            Kind.LIVE,
            f"AcoustID matches only live recording(s) {', '.join(live)}: on live albums "
            "and nothing else, or titled live",
        )
    named = ", ".join(sorted({repr(match.title) for match in confident if match.title}))
    return AudioVerdict(
        Kind.UNKNOWN,
        f"AcoustID matches recording(s) that settle nothing: {named or 'untitled'}",
    )


def _on_the_live_album_named(same: Sequence[Match], album: str | None) -> AudioVerdict | None:
    """Confirmation from a live album the manifest names, or ``None``.

    Only a release group typed Live counts. A deluxe edition's bonus live take
    shares the studio album's group, so the studio album's name says nothing
    about which take the row wanted. Nor does a name a studio release shares
    (MusicBrainz has a live *British Steel* beside the studio one): that is
    left to the audio, as before.
    """
    wanted = _album_of(album)
    if not wanted:
        return None
    named = [
        (match, group)
        for match in same
        for group in match.release_groups
        if _album_of(group.title) == wanted
    ]
    if not named or any(not group.live for _, group in named):
        return None
    match, group = named[0]
    return AudioVerdict(
        Kind.CONFIRMED,
        f"AcoustID matches {match.recording_id} ({match.score:.2f}) on "
        f"{group.title!r}, the live album the manifest's row names",
    )


def _album_of(name: str | None) -> str:
    """An album title folded for comparing, keeping all of it.

    Unlike :func:`song_of` nothing is cut: "Dystopia (Live)" is a different
    album from "Dystopia", and the bracket is where it says so.
    """
    if not name:
        return ""
    folded = unicodedata.normalize("NFKD", name.replace("&", " and "))
    return _NOT_LETTERS.sub("", folded.encode("ascii", "ignore").decode().lower())


def song_of(title: str | None) -> str:
    """A title folded to the song it names, without the edit it is."""
    if not title:
        return ""
    folded = unicodedata.normalize("NFKD", title).encode("ascii", "ignore").decode().lower()
    return _NOT_LETTERS.sub("", _EDIT_SUFFIX.sub("", folded))
