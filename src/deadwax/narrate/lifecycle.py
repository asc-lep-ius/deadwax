"""A book's life in commits: extracted, narrated, and the owner's edits applied.

Each step is one commit through :class:`~deadwax.narrate.commits.BookStore`:
one for extraction, one when the book's narration ends -- every part at once,
never one per part -- and one per ``--apply``. Nothing here extracts or speaks;
an :class:`~deadwax.narrate.protocols.Extractor` and a
:class:`~deadwax.narrate.protocols.Narrator` do, and are faked in the tests.

**Staleness is derived, never stored.** A part's ``hash`` covers what it speaks
(#66): the recorded voice, the recorded engine version, and the ordered
``text_sha256`` of the included sections in its span. A part whose hash no
longer matches the manifest is stale, and so is every part after it, because
re-narrating one part moves the boundaries of all that follow. An applied edit
that makes any part stale sets ``state: extracted``, so the watch narrates the
book again; nothing needs a ``stale`` field the schema does not have.
"""

from __future__ import annotations

import dataclasses
import hashlib
import importlib.metadata
import json
import logging
import os
from dataclasses import replace
from typing import TYPE_CHECKING

from deadwax.narrate import checks, layout, locks, manifest, textcache
from deadwax.narrate.manifest import (
    CLASH_ID_LENGTH,
    OWNER,
    Book,
    BookManifestError,
    HeldOn,
    Section,
    Voice,
)
from deadwax.narrate.paths import OutsideRootError, inside

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

    from deadwax.narrate.commits import BookStore
    from deadwax.narrate.manifest import Part, Source, Span
    from deadwax.narrate.protocols import ExtractedSection, Extraction, Extractor, Narrator
    from deadwax.narrate.textcache import Block, TextCache

#: The distribution whose version is a book's ``versions.engine``.
ENGINE_DISTRIBUTION = "sherpa-onnx"

VOICE_VARIABLES = {"en": "NARRATE_VOICE_EN", "de": "NARRATE_VOICE_DE"}
#: One engine per language (#63): Kokoro reads English, Supertonic 3 German.
ENGINES = {"en": "kokoro", "de": "supertonic"}
DEFAULT_VOICES = {"en": "af_bella", "de": "0"}
DEFAULT_SPEED = 1.0

UNSURE = "und"
UNSURE_REASON = "the book's main language is unsure; set language to en or de"
PREVIEW_CHARACTERS = 80
#: A dropped audiobook's extractor and normaliser: nothing read its text.
NOT_EXTRACTED = "none"

logger = logging.getLogger(__name__)


class LifecycleError(Exception):
    """A step refused, naming what the owner or the caller has to change."""


# --- voice and engine --------------------------------------------------------


def installed_engine() -> str | None:
    """The installed sherpa-onnx, read without importing it; ``None`` without the extra."""
    try:
        return importlib.metadata.version(ENGINE_DISTRIBUTION)
    except importlib.metadata.PackageNotFoundError:
        return None


def voice_for(language: str, environ: Mapping[str, str] | None = None) -> Voice | None:
    """The configured voice for a book in ``language``; ``None`` while it is unsure."""
    if language not in ENGINES:
        return None
    values = os.environ if environ is None else environ
    name = values.get(VOICE_VARIABLES[language]) or DEFAULT_VOICES[language]
    return Voice(engine=ENGINES[language], voice=name, speed=DEFAULT_SPEED)


# --- parts -------------------------------------------------------------------


def part_hash(book: Book, span: Span) -> str:
    """What a part speaks, as #66 defines its hash. Current configuration never enters it."""
    if book.voice is None:
        raise LifecycleError(f"book {book.id} has no voice, so no part of it can be planned")
    spoken = [
        [section.n, section.text_sha256]
        for section in book.sections
        if section.include and span.first.section <= section.n <= span.last.section
    ]
    document = {
        "voice": dataclasses.asdict(book.voice),
        "engine": book.versions.engine,
        "first": [span.first.section, span.first.paragraph],
        "last": [span.last.section, span.last.paragraph],
        "spoken": spoken,
    }
    encoded = json.dumps(document, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()


def uncovered(book: Book) -> tuple[Section, ...]:
    """Included sections no part's span reaches: read by nobody until narrated again.

    Empty for a book with no parts yet, whose every section is still to be read.
    """
    if not book.parts:
        return ()
    spans = [(part.span.first.section, part.span.last.section) for part in book.parts]
    return tuple(
        section
        for section in book.sections
        if section.include and not any(first <= section.n <= last for first, last in spans)
    )


def stale_parts(book: Book) -> tuple[Part, ...]:
    """The first part that no longer speaks what the manifest says, and every part after it.

    A part is out of date when its hash no longer matches, or when an included
    section no part reaches lies before it: narrating that section moves the
    boundaries of every part that follows.
    """
    ordered = sorted(book.parts, key=lambda part: part.n)
    missing = uncovered(book)
    for index, part in enumerate(ordered):
        mismatched = book.voice is None or part.hash != part_hash(book, part.span)
        if mismatched or (missing and part.span.first.section > missing[0].n):
            return tuple(ordered[index:])
    return ()


# --- extraction --------------------------------------------------------------


def extract(
    store: BookStore,
    cache: TextCache,
    extractor: Extractor,
    *,
    book_id: str,
    received_at: str,
    source: Source,
    engine: str | None,
    environ: Mapping[str, str] | None = None,
) -> str:
    """Extract a kept source into the text cache and a new manifest, in one commit.

    Returns the book's slug.
    """
    try:
        kept = inside(store.paths.sources, source.kept_as)
    except OutsideRootError as exc:
        raise LifecycleError(f"source.kept_as {exc}") from exc
    extraction = extractor.extract(kept)
    sections = tuple(
        _section(cache, book_id, n, found) for n, found in enumerate(extraction.sections, 1)
    )
    held = extraction.held
    if held is None and extraction.language == UNSURE:
        held = (UNSURE_REASON, HeldOn(kind="language", value=UNSURE))
    book = Book(
        id=book_id,
        kind="text",
        received_at=received_at,
        source=source,
        title=extraction.title,
        author=extraction.author,
        language=extraction.language,
        state="extracted" if held is None else "held",
        held_reason=None if held is None else held[0],
        held_on=None if held is None else held[1],
        versions=replace(extraction.versions, engine=engine),
        voice=voice_for(extraction.language, environ),
        sections=sections,
    )
    slug = manifest.choose_slug(
        store.directory, extraction.title or layout.unstamped(source.name), book_id
    )
    body = f"{len(sections)} sections from {source.name}"
    if held is not None:
        body += f"; held: {held[0]}"

    def new_book(current: Book | None) -> Book:
        if current is not None:
            raise LifecycleError(
                f"{slug} already holds book {current.id[:CLASH_ID_LENGTH]}; a book is "
                "extracted once, and extracted again only by narrate --retry or --redo"
            )
        return book

    store.save(slug, new_book, "extracted", body)
    return slug


def dropped(
    store: BookStore,
    *,
    book_id: str,
    received_at: str,
    source: Source,
    title: str | None,
    author: str | None,
) -> str:
    """Record a dropped audiobook, in one commit; returns its slug.

    It is ``narrated`` from the start, so the narration lane never reads it:
    the upload is the audio, with no sections, no voice and no parts. An owner's
    ``--apply`` to it changes the manifest only; the placed file stays where it is.
    """
    book = Book(
        id=book_id,
        kind="audio",
        received_at=received_at,
        source=source,
        title=title,
        author=author,
        language=UNSURE,
        state="narrated",
        held_reason=None,
        held_on=None,
        versions=manifest.Versions(extractor=NOT_EXTRACTED, normaliser=NOT_EXTRACTED, engine=None),
        voice=None,
    )
    slug = manifest.choose_slug(store.directory, title or layout.unstamped(source.name), book_id)

    def new_book(current: Book | None) -> Book:
        if current is not None:
            raise LifecycleError(
                f"{slug} already holds book {current.id[:CLASH_ID_LENGTH]}; a dropped "
                "audiobook is recorded once"
            )
        return book

    store.save(slug, new_book, "kept", f"dropped audio, {source.name}")
    return slug


def _section(cache: TextCache, book_id: str, n: int, found: ExtractedSection) -> Section:
    cache.write(book_id, n, found.blocks)
    return Section(
        n=n,
        title=found.title,
        words=_words(found.blocks),
        language=found.language,
        include=found.include,
        include_reason=found.include_reason,
        text_sha256=textcache.digest(found.blocks),
        preview=_preview(found.blocks),
        unknown_word_rate=found.unknown_word_rate,
        warnings=found.warnings,
    )


def _words(blocks: Sequence[Block]) -> int:
    return sum(len(text.split()) for text in _spoken(blocks))


def _preview(blocks: Sequence[Block]) -> str:
    return " ".join(_spoken(blocks))[:PREVIEW_CHARACTERS]


def _spoken(blocks: Sequence[Block]) -> list[str]:
    return [block.text for block in blocks if not isinstance(block, textcache.SceneBreak)]


# --- narration ---------------------------------------------------------------


def narrate(
    store: BookStore, cache: TextCache, narrator: Narrator, slug: str, *, engine: str | None
) -> str | None:
    """Narrate a book's included sections and record every part in one commit.

    The installed engine fills ``versions.engine`` when extraction left it
    empty; the narration itself happens outside the checkout's lock, and the
    commit refuses if the manifest changed meanwhile. The book's own lock
    (:mod:`~deadwax.narrate.locks`) is held from before the manifest is read
    until the commit, so a second narration of it is refused rather than run.
    """
    book_id = store.read(slug).id
    with locks.book_lock(store.paths.root, book_id):
        return _narrate(store, cache, narrator, slug, book_id, engine=engine)


def _narrate(
    store: BookStore,
    cache: TextCache,
    narrator: Narrator,
    slug: str,
    book_id: str,
    *,
    engine: str | None,
) -> str | None:
    started = store.read(slug)
    book = started
    if book.id != book_id:
        raise LifecycleError(f"{slug} became another book while its lock was being taken")
    if book.state == "held" or book.voice is None:
        raise LifecycleError(f"{slug} is held ({book.held_reason}); it is not narrated")
    if book.versions.engine is None:
        book = replace(book, versions=replace(book.versions, engine=engine))
    texts = {section.n: _text(cache, book, section) for section in book.sections if section.include}
    narration = narrator.narrate(book, texts)
    parts = narration.parts
    for part in parts:
        if part.hash != part_hash(book, part.span):
            raise LifecycleError(f"part {part.n} of {slug} carries a hash that is not its span's")
    sections = tuple(
        replace(section, warnings=_merged(section.warnings, narration.warnings.get(section.n, ())))
        for section in book.sections
    )
    narrated = replace(book, sections=sections, parts=parts, state="narrated")

    def record(current: Book | None) -> Book | None:
        if current != started:
            raise LifecycleError(f"{slug} changed while it was being narrated; narrate it again")
        return None if narrated == current else narrated

    return store.save(slug, record, "narrated", f"{len(parts)} parts")


def _merged(old: tuple[str, ...], new: Sequence[str]) -> tuple[str, ...]:
    return (*old, *(warning for warning in new if warning not in old))


def _text(cache: TextCache, book: Book, section: Section) -> tuple[Block, ...]:
    blocks = cache.read(book.id, section.n)
    if textcache.digest(blocks) != section.text_sha256:
        raise LifecycleError(
            f"section {section.n}'s text is not what the manifest records; "
            "an edit is applied with narrate --apply before it is read"
        )
    return blocks


# --- the owner's edits -------------------------------------------------------

#: What an owner may not change by hand, at book and at section level.
_FIXED_BOOK_FIELDS = ("id", "kind", "received_at", "source", "versions", "voice", "parts")
_FIXED_SECTION_FIELDS = ("words", "language", "unknown_word_rate", "warnings")


def apply(
    store: BookStore,
    cache: TextCache,
    slug: str,
    *,
    engine: str | None,
    environ: Mapping[str, str] | None = None,
) -> str | None:
    """Validate and commit the owner's edit to a manifest, or to an ``edited/NN.txt``.

    Returns the commit's short hash, or ``None`` when there was nothing to apply.
    """
    changes: list[str] = []

    def applied(working: Book | None) -> Book:
        committed = store.committed(slug)
        if working is None or committed is None:
            raise LifecycleError(f"{slug} has no committed manifest to apply an edit against")
        _check_fixed(committed, working)
        book = replace(working, sections=_sections(cache, committed, working, changes))
        book = _language(committed, book, changes, engine, environ)
        book = _state(committed, book, changes)
        changes[:0] = _book_changes(committed, working)
        return book

    try:
        return store.save(slug, applied, "applied", lambda: _body(changes), owner_edit=True)
    except BookManifestError as exc:
        raise LifecycleError(f"{slug}: {exc}") from exc


def _check_fixed(committed: Book, working: Book) -> None:
    for name in _FIXED_BOOK_FIELDS:
        if getattr(working, name) != getattr(committed, name):
            raise LifecycleError(f"{name} is narrate's to set, not the owner's; put it back")
    for name in ("held_reason", "held_on"):
        if getattr(working, name) not in (getattr(committed, name), None):
            raise LifecycleError(f"{name} is narrate's to set; leave it or clear it")
    if [section.n for section in working.sections] != [s.n for s in committed.sections]:
        raise LifecycleError("sections may be included or excluded, never added, removed or moved")
    for before, after in zip(committed.sections, working.sections, strict=True):
        for name in _FIXED_SECTION_FIELDS:
            if getattr(after, name) != getattr(before, name):
                raise LifecycleError(f"section {after.n}'s {name} is narrate's to set")


def _sections(
    cache: TextCache, committed: Book, working: Book, changes: list[str]
) -> tuple[Section, ...]:
    """The owner's include choices, marked as theirs, and the text as the cache holds it now."""
    sections: list[Section] = []
    for before, after in zip(committed.sections, working.sections, strict=True):
        section = replace(after, text_sha256=before.text_sha256, preview=before.preview)
        if after.include != before.include:
            section = replace(section, include_reason=OWNER)
            changes.append(f"section {after.n}: include {str(after.include).lower()} (owner)")
        elif after.include_reason != before.include_reason:
            section = replace(section, include_reason=before.include_reason)
        if after.title != before.title:
            changes.append(f"section {after.n}: title {after.title!r}")
        sections.append(_with_cached_text(cache, working.id, section, changes))
    return tuple(sections)


def _with_cached_text(
    cache: TextCache, book_id: str, section: Section, changes: list[str]
) -> Section:
    if not (
        cache.is_edited(book_id, section.n) or cache.extracted_path(book_id, section.n).exists()
    ):
        return section
    blocks = cache.read(book_id, section.n)
    sha = textcache.digest(blocks)
    if sha == section.text_sha256:
        return section
    changes.append(f"section {section.n}: text edited")
    return replace(section, text_sha256=sha, preview=_preview(blocks), words=_words(blocks))


def _language(
    committed: Book,
    book: Book,
    changes: list[str],
    engine: str | None,
    environ: Mapping[str, str] | None,
) -> Book:
    if book.language == committed.language:
        return book
    voice = voice_for(book.language, environ)
    spoken = "none" if voice is None else f"{voice.engine} {voice.voice}"
    changes.append(f"language {committed.language} -> {book.language}; voice {spoken}")
    return replace(book, voice=voice, versions=replace(book.versions, engine=engine))


def _state(committed: Book, book: Book, changes: list[str]) -> Book:
    if book.state != committed.state:
        _check_owner_state(committed, book)
        changes.append(f"state {committed.state} -> {book.state}")
    if book.state != "held":
        book = replace(book, held_reason=None, held_on=None)
    elif book.held_on is None or book.held_reason is None:
        book = replace(book, held_reason=committed.held_reason, held_on=committed.held_on)
    # A dropped audiobook is never narrated, so no voice hangs on its language.
    if book.kind == "text" and book.language == UNSURE and book.state != "held":
        raise LifecycleError("a book whose language is und stays held; set language to en or de")
    stale = stale_parts(book)
    missing = uncovered(book)
    if stale:
        changes.append(f"{len(stale)} of {len(book.parts)} parts stale from part {stale[0].n}")
    changes.extend(f"section {section.n}: not in any part" for section in missing)
    if (stale or missing) and book.state == "narrated":
        changes.append("state narrated -> extracted")
        book = replace(book, state="extracted")
    return book


def _check_owner_state(committed: Book, book: Book) -> None:
    if book.state == "narrated":
        raise LifecycleError("state narrated is narrate's to set, when the narration ends")
    if book.state == "held":
        raise LifecycleError("a hold is narrate's to set; exclude sections instead")
    held_on = committed.held_on
    if committed.state == "held" and (held_on is None or held_on.kind != "language"):
        named = "nothing" if held_on is None else f"{held_on.kind} {held_on.value}"
        raise LifecycleError(f"the book is held on {named}, which narrate --retry clears")


def _book_changes(committed: Book, working: Book) -> list[str]:
    return [
        f"{name} {getattr(working, name)!r}"
        for name in ("title", "author")
        if getattr(working, name) != getattr(committed, name)
    ]


def _body(changes: Sequence[str]) -> str:
    return "\n".join(["The owner's edit, applied with narrate --apply.", "", *changes])


# --- extracting again: --retry and --redo -----------------------------------


def retry_due(
    book: Book, extractors: Mapping[str, str], installed: Callable[[str], bool]
) -> str | None:
    """Why a held book is worth extracting again now, or ``None`` while nothing moved.

    ``extractors`` maps each format an extractor is registered for to that
    extractor's version, and ``installed`` says whether a tool is on the box.
    A hold clears when the tool it names is installed, when an extractor for
    its format now exists, or when the extractor that read it has moved on.
    """
    if book.state != "held" or book.held_on is None:
        return None
    held_on = book.held_on
    current = extractors.get(book.source.format)
    if current is None:
        return None
    if held_on.kind == "tool" and installed(held_on.value):
        return f"{held_on.value} is now installed"
    if held_on.kind == "format" and held_on.value == book.source.format:
        return f"an extractor for {held_on.value} is now registered"
    if current != book.versions.extractor:
        recorded = book.versions.extractor
        return f"the {book.source.format} extractor moved from {recorded} to {current}"
    return None


def retry(
    store: BookStore,
    cache: TextCache,
    extractor: Extractor,
    slug: str,
    *,
    engine: str | None,
    environ: Mapping[str, str] | None = None,
) -> str | None:
    """Extract a held book again from its kept source, keeping the owner's include choices.

    The recorded voice and engine stay as they were for a language the book
    already had: only ``--redo`` refreshes them.
    """
    started = store.read(slug)
    if started.state != "held":
        raise LifecycleError(
            f"{slug} is {started.state}, not held; narrate --redo {slug} extracts it again"
        )

    def again(book: Book, language: str) -> tuple[Voice | None, str | None]:
        voice = book.voice if language == book.language and book.voice else None
        return voice or voice_for(language, environ), book.versions.engine or engine

    return _reextract(store, cache, extractor, slug, started, "retried", again)


def redo(
    store: BookStore,
    cache: TextCache,
    extractor: Extractor,
    slug: str,
    *,
    engine: str | None,
    environ: Mapping[str, str] | None = None,
) -> str | None:
    """Extract a book again with today's extractor, voice and engine, and send it back to the watch.

    The only way a version bump reaches a book already narrated (owner,
    2026-11-13). Its recorded parts stay, so every one the new voice, engine or
    text no longer matches is derived stale, and ``state: extracted`` has the
    watch narrate it again.
    """
    started = store.read(slug)

    def again(book: Book, language: str) -> tuple[Voice | None, str | None]:
        del book
        return voice_for(language, environ), engine

    return _reextract(store, cache, extractor, slug, started, "redone", again)


def _reextract(
    store: BookStore,
    cache: TextCache,
    extractor: Extractor,
    slug: str,
    started: Book,
    verb: str,
    voicing: Callable[[Book, str], tuple[Voice | None, str | None]],
) -> str | None:
    extraction = extractor.extract(manifest.kept_source(started, store.paths))
    _check_edits(cache, started, extraction)
    said: list[str] = []
    found = [
        _effective(cache, started.id, n, each, said)
        for n, each in enumerate(extraction.sections, 1)
    ]
    sections = _keep_overrides(started.sections, found, said)
    held = _read_held(cache, started.id, extraction, said)
    language, held = _language_kept(started, extraction, held, said)
    said.extend(_replaced(started, extraction, sections, language))
    voice, engine = voicing(started, language)
    book = replace(
        started,
        title=extraction.title,
        author=extraction.author,
        language=language,
        state="extracted" if held is None else "held",
        held_reason=None if held is None else held[0],
        held_on=None if held is None else held[1],
        versions=replace(extraction.versions, engine=engine),
        voice=voice,
        sections=sections,
    )
    notes = [f"{len(sections)} sections from {started.source.kept_as}"]
    if held is not None:
        notes.append(f"held: {held[0]}")
    notes.extend(said)
    stale = stale_parts(book)
    if stale:
        notes.append(f"{len(stale)} of {len(book.parts)} parts stale from part {stale[0].n}")

    def record(current: Book | None) -> Book | None:
        if current != started:
            raise LifecycleError(f"{slug} changed while it was being extracted again; run it again")
        for n, (blocks, _) in enumerate(found, 1):
            cache.write(started.id, n, blocks)
        return book

    for note in said:
        logger.warning("%s: %s", slug, note)
    return store.save(slug, record, verb, "\n".join(notes))


def _check_edits(cache: TextCache, started: Book, extraction: Extraction) -> None:
    """Refuse when an owner's ``edited/NN.txt`` no longer stands where its section now is.

    An edit is named by its section's number alone, so it is carried over only
    while that number still holds the same section: the same extracted text, or
    the same title. Anything else would read the owner's words in another
    chapter's place, and carry their include choice with them.
    """
    found = extraction.sections
    for n in range(1, max(len(started.sections), len(found)) + 1):
        if not cache.is_edited(started.id, n):
            continue
        before = started.sections[n - 1] if n <= len(started.sections) else None
        after = found[n - 1] if n <= len(found) else None
        if (
            before is not None
            and after is not None
            and _same_section(cache, started, before, after)
        ):
            continue
        made_for = "no section" if before is None else f"section {n} ({before.title!r})"
        now = "no section" if after is None else f"{after.title!r}"
        raise LifecycleError(
            f"{cache.edited_path(started.id, n)} was made for {made_for}, but section {n} is "
            f"now {now}; move it to the number its section has now, or remove it, and run "
            "this again"
        )


def _same_section(cache: TextCache, book: Book, before: Section, after: ExtractedSection) -> bool:
    if before.title is not None and before.title == after.title:
        return True
    try:
        extracted = cache.extracted_path(book.id, before.n).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return False
    return textcache.digest(textcache.parse(extracted)) == textcache.digest(after.blocks)


def _replaced(
    started: Book, extraction: Extraction, sections: Sequence[Section], language: str
) -> list[str]:
    """What the extractor's reading puts in place of the manifest's, said rather than silent.

    Only include choices are the owner's to keep across an extraction (#62);
    a title, an author or a language read again is the extractor's, and the
    owner sets it again with ``narrate --apply``.
    """
    replaced = [
        f"{name} {getattr(started, name)!r} -> {new!r} (the extractor's reading; "
        "set it again with narrate --apply)"
        for name, new in (
            ("title", extraction.title),
            ("author", extraction.author),
            ("language", language),
        )
        if getattr(started, name) != new
    ]
    titles = {section.text_sha256: section for section in sections}
    for before in started.sections:
        after = titles.get(before.text_sha256)
        if after is not None and after.title != before.title:
            replaced.append(
                f"section {before.n} title {before.title!r} -> section {after.n} "
                f"{after.title!r} (the extractor's reading)"
            )
    return replaced


def _effective(
    cache: TextCache, book_id: str, n: int, found: ExtractedSection, notes: list[str]
) -> tuple[tuple[Block, ...], Section]:
    """A re-extracted section, read as the owner's ``edited/`` text where one stands for it."""
    if not cache.is_edited(book_id, n):
        return found.blocks, _described(n, found, found.blocks)
    notes.append(f"section {n}: the owner's edited text is read in place of the extraction")
    return found.blocks, _described(n, found, cache.read(book_id, n))


def _described(n: int, found: ExtractedSection, blocks: Sequence[Block]) -> Section:
    return Section(
        n=n,
        title=found.title,
        words=_words(blocks),
        language=found.language,
        include=found.include,
        include_reason=found.include_reason,
        text_sha256=textcache.digest(blocks),
        preview=_preview(blocks),
        unknown_word_rate=found.unknown_word_rate,
        warnings=found.warnings,
    )


def _keep_overrides(
    before: Sequence[Section],
    found: Sequence[tuple[tuple[Block, ...], Section]],
    notes: list[str],
) -> tuple[Section, ...]:
    """The owner's include choices carried onto the sections they were made about.

    A choice follows its section's text, and its title where the text moved;
    never its position alone, since a new extractor may find more or fewer
    sections ahead of it. A choice whose section is gone is said, not guessed at.
    """
    sections = [section for _, section in found]
    taken: set[int] = set()
    for owned in (section for section in before if section.include_reason == OWNER):
        index = _match(owned, sections, taken)
        if index is None:
            shown = owned.title or owned.preview[:40]
            notes.append(
                f"override lost: section {owned.n} ({shown!r}, include "
                f"{str(owned.include).lower()}) matches no section any more; set it again"
            )
            continue
        taken.add(index)
        sections[index] = replace(sections[index], include=owned.include, include_reason=OWNER)
        if sections[index].n != owned.n:
            notes.append(f"override moved: section {owned.n} is now section {sections[index].n}")
    return tuple(sections)


def _match(owned: Section, sections: Sequence[Section], taken: set[int]) -> int | None:
    free = [i for i in range(len(sections)) if i not in taken]
    by_text = [i for i in free if sections[i].text_sha256 == owned.text_sha256]
    if by_text:
        return min(by_text, key=lambda i: abs(sections[i].n - owned.n))
    if owned.title is None:
        return None
    by_title = [i for i in free if sections[i].title == owned.title]
    return by_title[0] if len(by_title) == 1 else None


def _read_held(
    cache: TextCache, book_id: str, extraction: Extraction, notes: list[str]
) -> tuple[str, HeldOn] | None:
    """The extraction's hold, its checks on what is read measured over the owner's edits (#120).

    Duplicates, no text and an OCR'd book's garbage and stopwords are measured
    again over the text that will be read: ``edited/NN.txt`` where one stands,
    the extraction elsewhere. Any other hold, coverage first, stays the
    extractor's: an owner deleting a page header is not the extractor losing it.
    A hold the edits clear may have hidden an OCR'd English book's unknown-word
    share, which needs the text as it was before the lexicon and is not measured.
    """
    held = extraction.held
    edited = [n for n in range(1, len(extraction.sections) + 1) if cache.is_edited(book_id, n)]
    if not edited or (held is not None and not checks.measures_read(held)):
        return held
    effective = [
        replace(each, blocks=cache.read(book_id, n)) if n in edited else each
        for n, each in enumerate(extraction.sections, 1)
    ]
    ocrd = extraction.versions.ocr_version is not None
    measured = checks.read_hold(effective, extraction.language, ocrd=ocrd)
    if measured != held:
        named = ", ".join(str(n) for n in edited)
        before = "no hold" if held is None else held[0]
        after = "no hold" if measured is None else measured[0]
        notes.append(f"over the edited text of sections {named}: {before} -> {after}")
    return measured


def _language_kept(
    book: Book,
    extraction: Extraction,
    held: tuple[str, HeldOn] | None,
    notes: list[str],
) -> tuple[str, tuple[str, HeldOn] | None]:
    """The book's language, kept when the extractor is now unsure of one the book already had.

    The owner releases a language hold by naming the language; extracting the
    book again must not take that back and hold it once more.
    """
    if held is None and extraction.language == UNSURE:
        held = (UNSURE_REASON, HeldOn(kind="language", value=UNSURE))
    if extraction.language != UNSURE or book.language == UNSURE:
        return extraction.language, held
    notes.append(f"language {book.language} kept; the extractor is unsure of it")
    if held is not None and held[1].kind == "language":
        held = None
    return book.language, held
