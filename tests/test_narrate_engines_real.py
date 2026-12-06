"""The real engines, opt-in: ``uv sync --extra narrate && uv run pytest -m narrate_engines``.

Deselected by default and skipped without the ``narrate`` extra. Both run on
the CPU, so the test does not depend on the GPU being free, over one sentence
each, and through the canary. The models come from ``cache/tts/``, fetched
against their pinned hashes on first use.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from deadwax.narrate import engines

pytestmark = pytest.mark.narrate_engines
pytest.importorskip("sherpa_onnx", reason="the narrate extra is not installed")

CACHE = Path(__file__).resolve().parents[1] / "cache" / "tts"


def test_kokoro_speaks_a_sentence_on_the_cpu_through_the_canary() -> None:
    engine = engines.load("en", CACHE, environ={}, prefer_gpu=False)

    samples, rate = engine.synthesise("The lamp's light fell across the table.")

    assert (engine.name, engine.voice, engine.device) == ("kokoro", "af_bella", "cpu")
    assert rate == 24_000
    assert len(samples) > rate


def test_supertonic_speaks_a_german_sentence_on_the_cpu_through_the_canary() -> None:
    engine = engines.load("de", CACHE, environ={}, prefer_gpu=False)

    samples, rate = engine.synthesise("Das Licht der Lampe fiel über den Tisch.")

    assert (engine.name, engine.voice, engine.device) == ("supertonic", "0", "cpu")
    assert rate == 44_100
    assert len(samples) > rate
