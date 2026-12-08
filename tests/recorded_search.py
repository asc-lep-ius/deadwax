"""The searches #42 was specified with, as MusicBrainz answered them and Deezer would.

The MusicBrainz answers were recorded on 2026-10-07, within a budget of ten
requests, and trimmed to the fields deadwax reads:

- MusicBrainz's answer to each Example's forgiving query, exactly as
  :func:`deadwax.request.query.fuzzy` built it — the double answers that query
  and no other, so a change to the query cannot pass on the old recording;
- one MusicBrainz search for every ISRC the Deezer answers carry.

The Deezer answers, one for each typed Example and one for "teardrop massive
attack", are synthetic: written in the shape of Deezer's public search, with
invented ids and no ``rank``, since Deezer's terms bar keeping a copy of what
it answers. Each keeps the hits, their order, ISRCs, titles and artists the
searches were specified against, which are metadata MusicBrainz's CC0 data
also holds.

A search for the ISRCs of one Deezer answer is answered from that last one:
the recordings carrying any of them, which is what MusicBrainz would answer,
derived rather than recorded — recording it per Example would have cost nine
of the ten requests. Each recording keeps the score the combined search gave it.
"""

from __future__ import annotations

import json
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import parse_qs, urlsplit

from deadwax.snapshot.jsonread import as_object, read_object, read_objects
from deadwax.snapshot.transport import SpotifyError, SpotifyHTTPError

if TYPE_CHECKING:
    from collections.abc import Mapping

    from conftest import RecordedMusicBrainz

    from deadwax.snapshot.jsonread import JsonObject

FIXTURES = Path(__file__).parent / "fixtures"

#: The 1998 album take on *Mezzanine*, and MusicBrainz's duplicate of it under the same ISRC.
TEARDROP = frozenset(
    {"f3bba4cd-8018-468b-902e-bc8f029593e5", "ea5a4255-5bbf-4836-ad96-8c10aadaab7a"}
)
#: The 1975 take on *A Night at the Opera*.
BOHEMIAN_RHAPSODY = frozenset({"b1a9c0e9-d987-4042-ae91-78d6a3267d69"})
#: The take on *Nevermind*.
SMELLS_LIKE_TEEN_SPIRIT = frozenset({"5fb524f1-8cc8-4c04-a921-e34c0a911ea7"})
#: The take on *Out of Time*, under both MBIDs its ISRC has been listed with:
#: the manifests hold the one MusicBrainz no longer answers it with.
LOSING_MY_RELIGION = frozenset(
    {"d4e0a590-e461-499a-8f62-b595b6c65ada", "a4eaa9d6-6289-403a-a24d-4649bd5ffe0a"}
)


@dataclass(frozen=True)
class Example:
    """One row of the Examples table: what was typed, and the studio recording it means."""

    typed: str
    studio: frozenset[str]

    @property
    def stem(self) -> str:
        return "_".join(self.typed.split())


EXAMPLES = (
    Example("teardorp masive atack", TEARDROP),
    Example("massiveattack teardrop", TEARDROP),
    Example("tear drop massive", TEARDROP),
    Example("bohemian rapsody queen", BOHEMIAN_RHAPSODY),
    Example("bohemian rhaps", BOHEMIAN_RHAPSODY),
    Example("smells like teen spirt nirvana", SMELLS_LIKE_TEEN_SPIRIT),
    Example("losing my relegion", LOSING_MY_RELIGION),
    Example("smels lik teen spirt nirvsna", SMELLS_LIKE_TEEN_SPIRIT),
)

#: Deezer has one more answer, for the search #31's scenarios type.
DEEZER_RECORDED = (*(example.typed for example in EXAMPLES), "teardrop massive attack")


def _recorded(path: Path) -> JsonObject:
    return as_object(json.loads(path.read_text(encoding="utf-8")))


def deezer_recorded(typed: str) -> JsonObject:
    """The synthetic Deezer answer to ``typed``, fresh each call.

    A file without its ``synthetic`` note, or with a hit carrying Deezer's
    ``rank``, is refused: it would be a recorded answer, which is not committed.
    """
    stem = "_".join(typed.split())
    path = FIXTURES / "deezer" / f"search_{stem}.json"
    written = _recorded(path)
    answer = read_object(written, "answer")
    ranked = any("rank" in hit for hit in read_objects(answer, "data"))
    if "synthetic" not in written or "recorded" in written or ranked:
        raise AssertionError(f"{path.name} is not a synthetic Deezer answer")
    return answer


def fuzzy_recorded(example: Example) -> tuple[str, JsonObject]:
    """The forgiving query for ``example`` as it was sent, and MusicBrainz's answer to it."""
    recorded = _recorded(FIXTURES / "musicbrainz" / f"search_fuzzy_{example.stem}.json")
    return str(recorded["query"]), read_object(recorded, "answer")


def isrcs_recorded() -> JsonObject:
    """MusicBrainz's answer for every ISRC the Deezer answers carry."""
    return read_object(
        _recorded(FIXTURES / "musicbrainz" / "search_isrcs_deezer_found.json"), "answer"
    )


def record_searches(api: RecordedMusicBrainz) -> None:
    """Teach the MusicBrainz double every recorded search: each Example's, and the ISRCs."""
    for example in EXAMPLES:
        api.answer_search(*fuzzy_recorded(example))
    api.index_isrcs(isrcs_recorded())


class RecordedDeezer:
    """A :class:`~deadwax.snapshot.transport.Transport` answering Deezer searches from fixtures.

    A search with no answer written for it is refused, as a request the double cannot answer,
    which the search reads as Deezer failing.
    """

    def __init__(self, answers: Mapping[str, JsonObject] | None = None) -> None:
        self._answers = dict(answers or {})
        self._failure: SpotifyError | None = None
        #: Every URL asked for, in order.
        self.sent: list[str] = []

    @classmethod
    def with_everything_recorded(cls) -> RecordedDeezer:
        return cls({typed: deezer_recorded(typed) for typed in DEEZER_RECORDED})

    def answer(self, typed: str, payload: JsonObject) -> None:
        self._answers[typed] = payload

    def fail(self, error: SpotifyError | None) -> None:
        """Fail every search from now on, or stop failing with ``None``."""
        self._failure = error

    @property
    def typed(self) -> list[str]:
        """What each search sent as ``q``."""
        return [(parse_qs(urlsplit(url).query).get("q") or [""])[0] for url in self.sent]

    def request(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        form: Mapping[str, str] | None = None,
    ) -> JsonObject:
        self.sent.append(url)
        if self._failure is not None:
            raise self._failure
        answer = self._answers.get(self.typed[-1])
        if answer is None:
            raise SpotifyHTTPError(400, url, f"no Deezer answer was written for {self.typed[-1]!r}")
        return deepcopy(answer)
