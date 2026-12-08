"""The canary: an engine that silently drops words is refused before it reads a book.

sherpa-onnx 2.0.0 dropped Kokoro's espeak-ng fallback, after which every word
missing from the lexicon and every digit is skipped with nothing but a log line
-- "The budget is 1969 dollars" came out as "The budget is dollars". The
canary speaks each sentence with and without the word at risk, and the first
has to come out at least :data:`RATIO` times as long. A dropped word costs
its whole duration, so the two then come out about the same length.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from deadwax.narrate.protocols import EngineError

if TYPE_CHECKING:
    from deadwax.narrate.protocols import Engine

#: Measured on the reference box (GTX 1070) on 1.13.8: 2.05-2.08 for the digits, 1.75 for Zxqvorth,
#: and 1.69 for Supertonic's German digits.
RATIO = 1.5


@dataclass(frozen=True)
class Probe:
    """A sentence with a word at risk, the same sentence without it, and what the word is."""

    spoken: str
    without: str
    at_risk: str


PROBES: dict[str, tuple[Probe, ...]] = {
    "kokoro": (
        Probe("The budget is 1969 dollars.", "The budget is dollars.", "the digits 1969"),
        Probe("The word Zxqvorth is strange.", "The word is strange.", "the unknown word Zxqvorth"),
    ),
    "supertonic": (
        Probe("Das Budget beträgt 1969 Dollar.", "Das Budget beträgt Dollar.", "the digits 1969"),
    ),
}


class CanaryError(EngineError):
    """The engine dropped a word the canary listens for; nothing is narrated with it."""


@dataclass(frozen=True)
class Heard:
    """One probe, spoken both ways, in seconds."""

    probe: Probe
    spoken_seconds: float
    without_seconds: float

    @property
    def ratio(self) -> float:
        return self.spoken_seconds / self.without_seconds

    @property
    def dropped(self) -> bool:
        return self.ratio < RATIO


def listen(engine: Engine) -> tuple[Heard, ...]:
    """Speak every probe for the engine, each with and without its word at risk."""
    probes = PROBES.get(engine.name)
    if not probes:
        raise CanaryError(f"no canary listens for engine {engine.name!r}, so it is not trusted")
    return tuple(
        Heard(probe, _seconds(engine, probe.spoken), _seconds(engine, probe.without))
        for probe in probes
    )


def require(engine: Engine) -> tuple[Heard, ...]:
    """The canary's hearing, or :class:`CanaryError` naming the version and what was dropped."""
    heard = listen(engine)
    dropped = [item for item in heard if item.dropped]
    if dropped:
        named = "; ".join(
            f"{item.probe.at_risk} ({item.probe.spoken!r} came out {item.ratio:.2f}x as long "
            f"as {item.probe.without!r}, under {RATIO}x)"
            for item in dropped
        )
        raise CanaryError(
            f"sherpa-onnx {engine.version or 'unknown'} {engine.name} drops words: {named}; "
            "refusing to narrate"
        )
    return heard


def _seconds(engine: Engine, text: str) -> float:
    samples, rate = engine.synthesise(text)
    return len(samples) / rate
