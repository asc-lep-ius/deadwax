"""``narrate --check``: what this box will actually do with each engine.

For each language narrate reads, the engine is loaded exactly as a book would
load it, and the report says the sherpa-onnx version, the device it really
ended up on (with the reason, if it fell back), what the canary heard, and the
realtime factor over a fixed paragraph. An engine that cannot load, that the
canary refuses or that cannot speak the paragraph is unusable, and the check
then fails.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import TYPE_CHECKING

from deadwax.narrate import canary
from deadwax.narrate.models import ModelError
from deadwax.narrate.protocols import EngineError

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from deadwax.narrate.protocols import Engine

LANGUAGES = ("en", "de")
#: Plain prose without digits or rare words, so the factor measures speech, not the canary.
PARAGRAPHS = {
    "en": (
        "The house stood at the end of a long lane, half hidden by a row of old chestnut "
        "trees. In the evenings the light came through their leaves in narrow bands, and the "
        "children would sit on the steps and argue about which of them had seen the fox first. "
        "Nobody ever settled it. Their grandmother, who had lived there for most of her life, "
        "said the fox was older than all of them and would outlast the house."
    ),
    "de": (
        "Das Haus stand am Ende eines langen Weges, halb verborgen hinter einer Reihe alter "
        "Kastanien. Am Abend fiel das Licht in schmalen Streifen durch die Blätter, und die "
        "Kinder saßen auf den Stufen und stritten darüber, wer von ihnen den Fuchs zuerst "
        "gesehen hatte. Niemand konnte es entscheiden. Ihre Großmutter, die fast ihr ganzes "
        "Leben dort verbracht hatte, sagte, der Fuchs sei älter als sie alle und werde das "
        "Haus überdauern."
    ),
}


@dataclass(frozen=True)
class Report:
    """One engine as the box runs it, or why it does not."""

    language: str
    engine: Engine | None = None
    heard: tuple[canary.Heard, ...] = ()
    realtime: float | None = None
    words_per_minute: float | None = None
    problem: str | None = None

    @property
    def usable(self) -> bool:
        return self.problem is None

    def lines(self) -> list[str]:
        engine = self.engine
        if engine is None:
            return [f"{self.language}: unusable: {self.problem}"]
        device = engine.device
        if engine.fallback_reason is not None:
            device += f" (fell back: {engine.fallback_reason})"
        lines = [
            f"{self.language}: {engine.name} voice {engine.voice}, "
            f"sherpa-onnx {engine.version or 'not installed'}",
            f"  device: {device}",
        ]
        if self.heard:
            lines.append(f"  canary: {_canary(self.heard)}")
        if self.realtime is not None and self.words_per_minute is not None:
            lines.append(
                f"  speed: {self.realtime:.1f}x realtime, "
                f"{self.words_per_minute:.0f} words a minute"
            )
        lines.append("  usable" if self.usable else f"  unusable: {self.problem}")
        return lines


def check(
    open_engine: Callable[[str], Engine],
    languages: Sequence[str] = LANGUAGES,
    clock: Callable[[], float] = time.perf_counter,
) -> tuple[Report, ...]:
    """A report per language; ``open_engine`` loads one without its canary."""
    return tuple(_check(language, open_engine, clock) for language in languages)


def _check(
    language: str, open_engine: Callable[[str], Engine], clock: Callable[[], float]
) -> Report:
    try:
        engine = open_engine(language)
    except (EngineError, ModelError) as exc:
        return Report(language, problem=str(exc))
    try:
        heard = canary.listen(engine)
    except EngineError as exc:
        return Report(language, engine, problem=str(exc))
    if any(item.dropped for item in heard):
        return Report(language, engine, heard, problem="the canary heard words dropped")
    paragraph = PARAGRAPHS[language]
    started = clock()
    try:
        samples, rate = engine.synthesise(paragraph)
    except EngineError as exc:
        return Report(language, engine, heard, problem=str(exc))
    elapsed = clock() - started
    seconds = len(samples) / rate
    return Report(
        language,
        engine,
        heard,
        realtime=seconds / elapsed if elapsed > 0 else float("inf"),
        words_per_minute=len(paragraph.split()) / seconds * 60,
    )


def _canary(heard: Sequence[canary.Heard]) -> str:
    dropped = [item for item in heard if item.dropped]
    ratios = ", ".join(f"{item.probe.at_risk} {item.ratio:.2f}x" for item in heard)
    if not dropped:
        return f"ok ({ratios})"
    named = ", ".join(item.probe.at_risk for item in dropped)
    return f"DROPPED {named} ({ratios}; at least {canary.RATIO}x needed)"
