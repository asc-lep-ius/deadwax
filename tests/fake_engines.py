"""Engines and an encoder that speak no word and run no ffmpeg, for the narrate tests.

#66's Test Planning: fake engines returning a steady tone as long as the words,
so no GPU and no sherpa-onnx is needed in CI. It is a tone rather than
silence so that the narrator's edge trim, which drops silence, keeps it.

The fake encoder writes its file when opened, as ffmpeg does, and fills it with
what it was given once closed: the rate, the sample count and the tags, as JSON
a test can read back.
"""

from __future__ import annotations

import json
from array import array
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from deadwax.narrate.parts import WORDS_PER_MINUTE

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Mapping
    from pathlib import Path

    from deadwax.narrate.protocols import Device

#: Low, so a seventy-minute section is a few hundred thousand samples, not millions.
FAKE_RATE = 100
#: What the fake engine "says": loud enough that the edge trim keeps all of it.
FAKE_LEVEL = 0.25


@dataclass
class FakeEngine:
    """A steady level as long as the words would take at the engine's measured rate."""

    name: str = "kokoro"
    language: str = "en"
    voice: str = "af_bella"
    device: Device = "cpu"
    fallback_reason: str | None = None
    version: str | None = "1.12.40"
    rate: int = FAKE_RATE
    #: Text containing this comes back as no audio at all.
    silent_on: str | None = None
    #: Called before each chunk is spoken, with its text.
    on_speak: Callable[[str], None] | None = None
    #: Each word of text containing a key is spoken this many times as long.
    stretch: dict[str, float] = field(default_factory=dict[str, float])
    spoken: list[str] = field(default_factory=list[str])

    def synthesise(self, text: str) -> tuple[array[float], int]:
        if self.on_speak is not None:
            self.on_speak(text)
        self.spoken.append(text)
        if self.silent_on is not None and self.silent_on in text:
            return array("f"), self.rate
        seconds = len(text.split()) / WORDS_PER_MINUTE[self.name] * 60
        seconds *= next((by for key, by in self.stretch.items() if key in text), 1.0)
        return array("f", [FAKE_LEVEL]) * max(1, round(seconds * self.rate)), self.rate


@dataclass
class FakeStream:
    target: Path
    rate: int
    bitrate_kbps: int
    tags: Mapping[str, str]
    samples: int = 0
    closed: bool = False
    #: Every sample written, in order, for a test that listens to the part.
    audio: array[float] = field(default_factory=lambda: array("f"))

    def write(self, samples: array[float]) -> None:
        self.samples += len(samples)
        self.audio.extend(samples)

    def close(self) -> None:
        self.closed = True
        document = {
            "rate": self.rate,
            "bitrate_kbps": self.bitrate_kbps,
            "samples": self.samples,
            "tags": dict(self.tags),
        }
        self.target.write_text(json.dumps(document), encoding="utf-8")

    def abort(self) -> None:
        self.closed = True


@dataclass
class FakeEncoder:
    streams: list[FakeStream] = field(default_factory=list[FakeStream])
    #: Every part retagged in place, in order.
    retagged: list[Path] = field(default_factory=list["Path"])

    def open(
        self, target: Path, *, rate: int, bitrate_kbps: int, tags: Mapping[str, str]
    ) -> FakeStream:
        target.write_bytes(b"")
        stream = FakeStream(target, rate, bitrate_kbps, tags)
        self.streams.append(stream)
        return stream

    def retag(self, path: Path, tags: Mapping[str, str]) -> None:
        """Rewrite a fake part's tags in place, its samples untouched."""
        written = encoded(path)
        written["tags"] = {**written["tags"], **tags}
        path.write_text(json.dumps(written), encoding="utf-8")
        self.retagged.append(path)

    def tags(self, path: Path, names: Iterable[str]) -> dict[str, str] | None:
        """A fake part's tags among ``names``, ``None`` from any other file."""
        try:
            written = encoded(path)["tags"]
        except (ValueError, KeyError, TypeError, UnicodeDecodeError):
            return None
        return {name: str(written[name]) for name in names if name in written}


def encoded(path: Path) -> dict[str, Any]:
    """What the fake encoder wrote into a finished part."""
    return json.loads(path.read_text(encoding="utf-8"))


def tag_reader(name: str) -> Callable[[Path], str | None]:
    """Reads the tag ``name`` back out of a fake part, ``None`` from any other file."""

    def read(path: Path) -> str | None:
        try:
            value = encoded(path)["tags"][name]
        except (ValueError, KeyError, TypeError, UnicodeDecodeError):
            return None
        return str(value)

    return read


def seconds_reader() -> Callable[[Path], float | None]:
    """Reads a fake part's length back, ``None`` from any other file."""

    def read(path: Path) -> float | None:
        try:
            written = encoded(path)
            return round(written["samples"] / written["rate"], 3)
        except (ValueError, KeyError, TypeError, ZeroDivisionError, UnicodeDecodeError):
            return None

    return read
