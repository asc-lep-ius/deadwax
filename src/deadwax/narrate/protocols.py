"""The seams a book passes through: an extractor makes its text, a narrator its audio.

``--apply``, ``--retry`` and ``--redo`` call these rather than any one
implementation, so the commands are tested with fakes and the EPUB, PDF and
narration issues register the real ones. Neither seam commits, writes a book
manifest or takes the checkout lock: that is :mod:`deadwax.narrate.lifecycle`'s,
so the number of commits a book costs is decided in one place.

Beneath the narrator sits an :class:`Engine`, the one voice that reads a whole
book. :mod:`deadwax.narrate.engines` makes the real ones; every other module
and every test but the opt-in ``narrate_engines`` one sees only this protocol.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Literal, Protocol

if TYPE_CHECKING:
    from array import array
    from collections.abc import Mapping
    from pathlib import Path

    from deadwax.narrate.manifest import Book, HeldOn, Part, Versions
    from deadwax.narrate.textcache import Block


#: Where an engine actually runs, which is not always where it was asked to.
Device = Literal["cuda", "cpu"]


class EngineError(Exception):
    """An engine cannot be loaded or cannot speak, naming why."""


@dataclass(frozen=True)
class ExtractedSection:
    """One section as the extractor found it, with its text rather than a hash of it."""

    title: str | None
    blocks: tuple[Block, ...]
    language: str
    include: bool
    include_reason: str
    #: The share of words Kokoro's lexicon lacks; None where it was not measured.
    unknown_word_rate: float | None = None
    warnings: tuple[str, ...] = ()


@dataclass(frozen=True)
class Extraction:
    """What an extractor made of a source: the book's facts and its sections, in order.

    ``held`` names why the book cannot be narrated yet, and what would clear it;
    a held extraction may still carry the sections it did find.
    """

    title: str | None
    author: str | None
    language: str
    #: Without ``engine``, which is the installed narrator's and filled in by the lifecycle.
    versions: Versions
    sections: tuple[ExtractedSection, ...]
    held: tuple[str, HeldOn] | None = None


class Extractor(Protocol):
    """Reads a kept source into sections. Pure: it writes nothing anywhere."""

    def extract(self, source: Path) -> Extraction: ...


@dataclass(frozen=True)
class Narration:
    """What a narrator made of a book: its parts, and what it found wrong in each section."""

    parts: tuple[Part, ...]
    #: Warnings for a section's manifest entry, by section ``n``, such as a reading
    #: whose length is far from its words' estimate.
    warnings: Mapping[int, tuple[str, ...]] = field(default_factory=dict[int, tuple[str, ...]])


class Narrator(Protocol):
    """Speaks a book's included sections into part files inside the audiobook library.

    ``texts`` holds every section that is read, and only those, keyed by its
    ``n``. The parts returned are what the book's end-of-book commit records;
    each one's ``hash`` must be :func:`deadwax.narrate.lifecycle.part_hash` of
    its span, or the lifecycle refuses them. The warnings are added to their
    sections in the same commit.
    """

    def narrate(self, book: Book, texts: Mapping[int, tuple[Block, ...]]) -> Narration: ...


class Engine(Protocol):
    """One voice of one model, speaking text into float32 PCM.

    ``device`` is where it runs now: an engine that started on the GPU and fell
    back says ``cpu`` from then on, with ``fallback_reason`` saying why. An
    engine is built per book, so a fallback lasts for the rest of that book.
    """

    @property
    def name(self) -> str: ...

    @property
    def language(self) -> str: ...

    @property
    def voice(self) -> str: ...

    @property
    def device(self) -> Device: ...

    @property
    def fallback_reason(self) -> str | None: ...

    @property
    def version(self) -> str | None: ...

    def synthesise(self, text: str) -> tuple[array[float], int]:
        """``text`` spoken: mono float32 samples and their rate in Hz. Never empty."""
        ...
