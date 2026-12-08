"""The real :class:`~deadwax.narrate.protocols.Narrator`: a book's text into Opus parts.

One engine reads a whole book, built once from the voice the manifest recorded
at extraction and never from the current configuration, so a configuration
change reaches an old book only through ``--redo``. A section detected in
another language is read in that same voice, with a warning.

Each part is planned (:mod:`~deadwax.narrate.parts`), chunked
(:mod:`~deadwax.narrate.chunking`), spoken chunk by chunk and streamed into
one Opus encode (:mod:`~deadwax.narrate.audio`) under a dot-prefixed name, and
renamed to its final name only once the encode has finished. Each chunk is
trimmed and faded at its edges (:func:`~deadwax.narrate.audio.trim`). A chunk
that comes back with no audio is asked for once more, and a second silence
fails the part rather than being joined around: the dot-file stays, nothing is
renamed and the book's manifest is not written.

Each section's share of a part is spoken into a buffer before it reaches the
encoder, and its length checked against its words at the engine's measured
rate (#66's step 5): a ratio outside :data:`DURATION_RATIO` is narrated once
more, and if the second reading is outside it too, the reading nearer the
estimate is kept and the section carries :data:`DURATION_WARNING`. The ratio
counts speech only, never the pauses put between chunks, since the measured
rate does not include them. A section split across two parts is checked a
piece at a time.

A rerun narrates only what changed (#66's steps 8 and 9). A part whose file
already stands at its final name carrying the ``DEADWAX_PART_HASH`` its span
gets today is kept as it is -- its tags read, never re-encoded or renamed -- so an
unchanged book loads no engine and touches no file, an applied edit re-narrates
only the parts whose hash it moved, and a narration stopped after part 5 starts
again at part 6. A part is identified by its hash, never its file name (#115):
one a title edit, or a part added or dropped before it, left under another name
or in an earlier folder is found there (:mod:`~deadwax.narrate.kept`), copied
to its dot-name, retagged through mutagen and renamed into place, its audio
byte for byte as it was. One kept at its final name is retagged the same way
only when a tag it carries is not the one its slot gives it today. The hash
covers the voice the manifest recorded, never today's configuration
(:func:`~deadwax.narrate.lifecycle.part_hash`), so a configured voice change
re-narrates nothing. A kept part's length is the one the manifest already
records for that hash and file, or else is read off the file; a file whose
length cannot be read is narrated again.

A book whose source names a cover (:mod:`~deadwax.narrate.cover`) has it
written into each part's dot-file as its front cover once the encode has
finished and before the rename, through mutagen and never by encoding again
(#110); a part kept as it stands is not opened to add one. A book without a
cover narrates exactly as it did before.

Once every part has landed, a file left in the book's folder by an earlier
narration -- a part whose boundaries or title have since moved -- is removed,
but only one directly in this book's folder whose ``DEADWAX_BOOK`` tag is this
book's id (#66's step 8). A file without that tag, or with another book's, is
never touched, whoever put it there. The same holds in each folder the
manifest's earlier parts name, where an edited title or author left the last
narration (#116): its files tagged with this book's id are removed, and the
folder, then its author's, only once nothing at all is left in it. A folder a
part names outside the library, or the library itself, is never looked in.
``cleared`` is told the nearest folder still standing above what was removed,
so Navidrome can be asked to scan it.

Nothing here commits: :func:`deadwax.narrate.lifecycle.narrate` records every
part in one commit once the book is done. What wants to know sooner -- the
watch asking Navidrome to scan a part's folder before the next part starts --
is told through ``landed``, each part as it is renamed into place, and a watch
being stopped says so through ``stopping``, asked before each chunk: the chunk
in flight is finished, the part is abandoned under its dot-name, and
:class:`NarrationStopped` is raised. The watch's queue putting another book
first says so through ``gives_way``, asked once each part but the last has
landed: :class:`NarrationYielded` is raised there, between two whole parts,
and the book carries on from its parts on disk at its next turn (#93).
"""

from __future__ import annotations

import logging
import math
import os
import shutil
from dataclasses import dataclass, field
from functools import cache
from itertools import groupby
from typing import TYPE_CHECKING

from deadwax.narrate import chunking, kept, layout, parts
from deadwax.narrate.audio import Buffer, fade, silence, trim
from deadwax.narrate.cover import CoverError, embed
from deadwax.narrate.lifecycle import part_hash
from deadwax.narrate.manifest import Part
from deadwax.narrate.protocols import Narration

if TYPE_CHECKING:
    from array import array
    from collections.abc import Callable, Mapping, Sequence
    from pathlib import Path

    from deadwax.narrate.audio import Encoder, Stream
    from deadwax.narrate.chunking import Chunk
    from deadwax.narrate.cover import Cover
    from deadwax.narrate.manifest import Book
    from deadwax.narrate.parts import PlannedPart
    from deadwax.narrate.protocols import Engine
    from deadwax.narrate.textcache import Block

logger = logging.getLogger(__name__)

GENRE = "Audiobook"
BOOK_TAG = "DEADWAX_BOOK"
PART_HASH_TAG = "DEADWAX_PART_HASH"

#: Spoken seconds over estimated seconds that a section's reading must fall within.
DURATION_RATIO = (0.7, 1.3)
DURATION_WARNING = "suspected dropped or truncated text"


class NarrationError(Exception):
    """A part could not be spoken whole, naming the part and why."""


class NarrationStopped(Exception):
    """Narration was asked to stop between two chunks; no part was left under its final name."""


class NarrationYielded(Exception):
    """Narration gave way to another book between two parts, every part so far whole."""


@dataclass
class BookNarrator:
    """Narrates into ``root`` with the engine ``engine_for`` builds for the book."""

    root: Path
    engine_for: Callable[[Book], Engine]
    encoder: Encoder
    #: Told each part's final path once it is renamed into place.
    landed: Callable[[Path], object] | None = None
    #: Told the nearest standing folder above an earlier folder this book's files left.
    cleared: Callable[[Path], object] | None = None
    #: Asked before each chunk is spoken; true stops the book there.
    stopping: Callable[[], bool] | None = None
    #: Asked once each part but the last has landed; true gives way to another book there.
    gives_way: Callable[[], bool] | None = None
    #: Reads a file's ``DEADWAX_BOOK`` tag, or ``None`` when it carries none.
    book_of: Callable[[Path], str | None] = field(default=lambda path: _book_tag(path))
    #: Reads a file's ``DEADWAX_PART_HASH`` tag, or ``None`` when it carries none.
    hash_of: Callable[[Path], str | None] = field(default=lambda path: _part_hash_tag(path))
    #: Reads a file's length in seconds, or ``None`` when it cannot be read.
    seconds_of: Callable[[Path], float | None] = field(default=lambda path: _seconds(path))
    #: The book's cover, asked once a part is to be narrated; ``None`` embeds none.
    cover_of: Callable[[Book], Cover | None] = field(default=lambda book: None)

    def narrate(self, book: Book, texts: Mapping[int, tuple[Block, ...]]) -> Narration:
        voice = book.voice
        if voice is None or book.language not in ("en", "de"):
            raise NarrationError(f"book {book.id} has no voice to narrate it in")
        planned = parts.plan(book, texts)
        folder = layout.book_folder(book, self.root)
        for section in book.sections:
            if section.include and section.language != book.language:
                logger.warning(
                    "%s: section %d reads as %s; narrated in the book's %s voice %s",
                    book.id[:8],
                    section.n,
                    section.language,
                    book.language,
                    voice.voice,
                )
        folder.mkdir(parents=True, exist_ok=True)
        reader = _Reader(book, lambda: self._engine(book), self.stopping)
        cover = cache(lambda: self.cover_of(book))
        slots = {
            digest: _Slot(each, layout.part_path(folder, self.root, each.n, each.title), digest)
            for each in planned
            for digest in (part_hash(book, each.span),)
        }
        if len(slots) != len(planned):
            raise NarrationError(f"book {book.id} plans two parts that speak the same span")
        earlier = kept.earlier_folders(book, self.root, folder)
        found = kept.Found(book.id, [folder, *earlier], slots, self.hash_of, self.book_of)
        shelf = _Shelf(book, len(planned), slots, found)
        narrated = tuple(
            self._part(book, texts, reader, cover, shelf, slot) for slot in slots.values()
        )
        standing = {self.root.resolve() / part.file for part in narrated}
        for each in earlier:
            self._remove_stale(book, each, standing)
            self._clear(each)
        self._remove_stale(book, folder, standing)
        return Narration(narrated, {n: tuple(found) for n, found in reader.warnings.items()})

    def _engine(self, book: Book) -> Engine:
        """The book's engine, loaded only once a part has to be spoken."""
        assert book.voice is not None
        engine = self.engine_for(book)
        if (engine.name, engine.voice) != (book.voice.engine, book.voice.voice):
            raise NarrationError(
                f"the engine loaded is {engine.name} {engine.voice}, but the book records "
                f"{book.voice.engine} {book.voice.voice}; a book is only ever read in its "
                "recorded voice"
            )
        return engine

    def _kept(self, shelf: _Shelf, slot: _Slot) -> Part | None:
        """The part already narrated for this hash, put in its slot, or ``None`` to narrate it.

        At its final name it is kept as it stands, retagged only when a tag it
        carries is not the one its slot gives it today -- a title edited past
        the cut a file name takes, or a book whose count of parts moved.
        Anywhere else in the book's folders it is retagged and renamed into its
        slot, never encoded again.
        """
        book, target, digest = shelf.book, slot.target, slot.digest
        if target.is_file() and not target.is_symlink() and self.hash_of(target) == digest:
            shelf.found.settle(digest)
            part = self._standing(book, slot, target, target)
            if part is not None and self._retitled(shelf, slot):
                self._shelve(shelf, slot, target)
            return part
        source = shelf.found.claim(digest)
        if source is None:
            return None
        part = self._standing(book, slot, source, target)
        if part is not None:
            self._shelve(shelf, slot, source)
        return part

    def _retitled(self, shelf: _Shelf, slot: _Slot) -> bool:
        """Whether the file at ``slot``'s target carries a tag other than the slot's own.

        One whose tags cannot be read is left as it stands.
        """
        wanted = _tags(shelf.book, slot.planned, shelf.total, slot.digest)
        written = self.encoder.tags(slot.target, wanted)
        if written is None:
            return False
        return any(written.get(name) != value for name, value in wanted.items())

    def _standing(self, book: Book, slot: _Slot, source: Path, target: Path) -> Part | None:
        """``source`` as ``slot``'s part at ``target``, or ``None`` if its length is lost."""
        root = self.root.resolve()
        file = source.relative_to(root).as_posix()
        recorded = (p.seconds for p in book.parts if p.hash == slot.digest and p.file == file)
        seconds = next(recorded, None)
        if seconds is None:
            seconds = self.seconds_of(source)
        if seconds is None:
            return None
        logger.info("%s: part %d kept, its hash unchanged", book.id[:8], slot.planned.n)
        return Part(
            n=slot.planned.n,
            title=slot.planned.title,
            span=slot.planned.span,
            hash=slot.digest,
            seconds=seconds,
            file=target.relative_to(root).as_posix(),
        )

    def _shelve(self, shelf: _Shelf, slot: _Slot, source: Path) -> None:
        """Put ``source`` in ``slot`` with the slot's tags, its audio untouched.

        It is copied to the slot's dot-name, retagged there and renamed into
        place, as an encode is, so a crash leaves either the old file or the
        new one whole. One from the slot's own folder is then removed; one from
        an earlier folder stays until every part has landed (#116).
        """
        shelf.found.settle(slot.digest)
        if source != slot.target:
            self._vacate(shelf, slot.target)
        writing = layout.writing_path(slot.target)
        shutil.copyfile(source, writing)
        self.encoder.retag(writing, _tags(shelf.book, slot.planned, shelf.total, slot.digest))
        os.replace(writing, slot.target)
        if source != slot.target and source.parent == slot.target.parent:
            source.unlink()
        logger.info(
            "%s: part %d retagged as %s from %s, not narrated again",
            shelf.book.id[:8],
            slot.planned.n,
            slot.target.name,
            source.relative_to(self.root.resolve()).as_posix(),
        )
        if self.landed is not None:
            self.landed(slot.target)

    def _vacate(self, shelf: _Shelf, target: Path) -> None:
        """Move a later part's file out of ``target`` into its own slot before it is written over.

        A part found under another number -- an earlier part dropped or added
        -- may stand where this one goes; it goes on to its own slot first. A
        slot's hash is settled before its file moves, so the chain ends.
        """
        digest = shelf.found.take(target)
        if digest is not None:
            self._shelve(shelf, shelf.slots[digest], target)

    def _cover(self, book: Book, writing: Path, cover: Cover | None) -> None:
        """Embed ``cover`` in the finished encode; a part that cannot carry one lands without."""
        if cover is None:
            return
        try:
            embed(writing, cover)
        except CoverError as exc:
            logger.warning("%s: %s; the part lands without it", book.id[:8], exc)

    def _clear(self, earlier: Path) -> None:
        """Remove ``earlier``, then its parent, while each is empty, and say what still stands."""
        root = self.root.resolve()
        standing = earlier
        while standing != root and not any(standing.iterdir()):
            standing.rmdir()
            logger.info("removed the emptied folder %s", standing.relative_to(root).as_posix())
            standing = standing.parent
        if self.cleared is not None:
            self.cleared(standing)

    def _remove_stale(self, book: Book, folder: Path, standing: set[Path]) -> None:
        """Remove what an earlier narration of this book left in ``folder``, and nothing else."""
        for path in sorted(folder.iterdir()):
            if path in standing or path.is_symlink() or not path.is_file():
                continue
            if self.book_of(path) != book.id:
                continue
            path.unlink()
            logger.info("%s: removed stale %s", book.id[:8], path.name)

    def _part(
        self,
        book: Book,
        texts: Mapping[int, Sequence[Block]],
        reader: _Reader,
        cover: Callable[[], Cover | None],
        shelf: _Shelf,
        slot: _Slot,
    ) -> Part:
        assert book.voice is not None
        planned, target, digest, total = slot.planned, slot.target, slot.digest, shelf.total
        writing = layout.writing_path(target)
        already = self._kept(shelf, slot)
        if already is not None:
            return already
        tags = _tags(book, planned, total, digest)
        stream: Stream | None = None
        samples = 0
        try:
            chunks = chunking.chunks(planned.pieces, texts, book.voice.engine)
            for section, run in groupby(chunks, key=lambda chunk: chunk.section):
                take = reader.section(planned.n, section, list(run))
                try:
                    if stream is None:
                        stream = self.encoder.open(
                            writing,
                            rate=take.rate,
                            bitrate_kbps=book.voice.bitrate_kbps,
                            tags=tags,
                        )
                    take.buffer.replay(stream)
                    samples += take.buffer.samples
                finally:
                    take.buffer.close()
            if stream is None:
                raise NarrationError(f"part {planned.n} has nothing to say")
            stream.close()
        except BaseException:
            if stream is not None:
                stream.abort()
            raise
        self._cover(book, writing, cover())
        shelf.found.settle(digest)
        self._vacate(shelf, target)
        os.replace(writing, target)
        logger.info("%s: part %d of %d, %s", book.id[:8], planned.n, total, target.name)
        if self.landed is not None:
            self.landed(target)
        if planned.n < total and self.gives_way is not None and self.gives_way():
            raise NarrationYielded(f"part {planned.n} of {total} landed; giving way")
        return Part(
            n=planned.n,
            title=planned.title,
            span=planned.span,
            hash=digest,
            seconds=round(samples / reader.rate, 3),
            file=target.relative_to(self.root.resolve()).as_posix(),
        )


@dataclass(frozen=True)
class _Slot:
    """A planned part, the final path it lands at and the hash it is spoken for."""

    planned: PlannedPart
    target: Path
    digest: str


@dataclass(frozen=True)
class _Shelf:
    """One narration's slots by hash, and what its folders already hold for them."""

    book: Book
    total: int
    slots: Mapping[str, _Slot]
    found: kept.Found


@dataclass(frozen=True)
class _Take:
    """One reading of a section's share of a part: pauses and speech, buffered."""

    buffer: Buffer
    rate: int
    ratio: float


@dataclass
class _Reader:
    """Speaks a book's chunks with its one engine, at the one rate that engine first used."""

    book: Book
    load: Callable[[], Engine]
    stopping: Callable[[], bool] | None
    rate: int = 0
    warnings: dict[int, list[str]] = field(default_factory=dict[int, list[str]])
    _engine: Engine | None = None

    @property
    def engine(self) -> Engine:
        if self._engine is None:
            self._engine = self.load()
        return self._engine

    def section(self, part: int, section: int, chunks: Sequence[Chunk]) -> _Take:
        """The section read, read once more if its length is off, and warned of if still off."""
        take = self._read(part, chunks)
        if _within(take.ratio):
            return take
        logger.warning(
            "%s: section %d ran %.2f of its estimate; narrating it once more",
            self.book.id[:8],
            section,
            take.ratio,
        )
        again = self._read(part, chunks)
        kept, dropped = sorted((take, again), key=lambda each: abs(math.log(each.ratio)))
        dropped.buffer.close()
        if not _within(kept.ratio):
            logger.warning(
                "%s: section %d still ran %.2f of its estimate: %s; the audio is kept",
                self.book.id[:8],
                section,
                kept.ratio,
                DURATION_WARNING,
            )
            found = self.warnings.setdefault(section, [])
            if DURATION_WARNING not in found:
                found.append(DURATION_WARNING)
        return kept

    def _read(self, part: int, chunks: Sequence[Chunk]) -> _Take:
        buffer = Buffer()
        speech = 0
        try:
            for chunk in chunks:
                if self.stopping is not None and self.stopping():
                    raise NarrationStopped(f"stopped during part {part} of {self.book.id[:8]}")
                spoken = self._say(part, chunk.text)
                buffer.write(silence(chunk.pause, self.rate))
                buffer.write(spoken)
                speech += len(spoken)
        except BaseException:
            buffer.close()
            raise
        words = sum(len(chunk.text.split()) for chunk in chunks)
        expected = words * parts.seconds_per_word(self.book)
        return _Take(buffer, self.rate, speech / self.rate / expected)

    def _say(self, part: int, text: str) -> array[float]:
        """``text`` spoken, trimmed and faded, asked for twice before silence fails the part."""
        for _attempt in range(2):
            spoken, rate = self.engine.synthesise(text)
            if not self.rate:
                self.rate = rate
            elif rate != self.rate:
                raise NarrationError(
                    f"part {part}: the engine changed rate from {self.rate} to {rate} Hz"
                )
            trimmed = trim(spoken, rate)
            if len(trimmed):
                return fade(trimmed, rate)
            logger.warning("%s: part %d: no audio for %r", self.book.id[:8], part, text[:60])
        raise NarrationError(f"part {part}: the engine said nothing for {text[:60]!r}")


def _book_tag(path: Path) -> str | None:
    from deadwax.narrate.listing import tag

    return tag(path, BOOK_TAG)


def _part_hash_tag(path: Path) -> str | None:
    from deadwax.narrate.listing import part_hash_tag

    return part_hash_tag(path)


def _seconds(path: Path) -> float | None:
    import mutagen

    # mutagen ships incomplete annotations; nothing leaves here but a float or None.
    try:
        audio = mutagen.File(path)  # pyright: ignore[reportUnknownMemberType]
    except Exception:  # mutagen raises a different type per format
        return None
    length: object = getattr(getattr(audio, "info", None), "length", None)
    if not isinstance(length, int | float) or length <= 0:
        return None
    return round(float(length), 3)


def _within(ratio: float) -> bool:
    low, high = DURATION_RATIO
    return low <= ratio <= high


def _tags(book: Book, planned: PlannedPart, total: int, digest: str) -> dict[str, str]:
    author = book.author or layout.UNKNOWN_AUTHOR
    return {
        "album": book.title or layout.unstamped(book.source.name),
        "album_artist": author,
        "artist": author,
        "title": planned.title or f"Part {planned.n}",
        "track": f"{planned.n}/{total}",
        "genre": GENRE,
        "language": book.language,
        BOOK_TAG: book.id,
        PART_HASH_TAG: digest,
    }
