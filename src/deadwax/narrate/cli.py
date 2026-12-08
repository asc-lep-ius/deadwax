"""CLI wiring for the ``narrate`` module.

Module imports stay inside :func:`run`: the shell imports every ``cli.py``
eagerly to build ``--help``, and narrate's own code paths end in the optional
``narrate`` extra -- sherpa-onnx, the CUDA wheels, the PDF readers. A core
install that lacks them still has to list ``narrate`` and exit 0.

The modes are ``--extract``, ``--apply``, ``--retry``, ``--redo``,
``--list``, ``--book``, ``--watch``, ``--check`` and ``--fetch-models``;
without one the subcommand reports itself as not implemented rather than
pretending to have run.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import TYPE_CHECKING

from deadwax import home
from deadwax.command import Command

if TYPE_CHECKING:
    import argparse
    from collections.abc import Callable

    from deadwax.narrate.manifest import Book
    from deadwax.narrate.paths import BookPaths
    from deadwax.narrate.protocols import Engine

logger = logging.getLogger(__name__)

EXIT_OK = 0
EXIT_FAILURE = 1
#: The watch's poll of the inbox; kept here so ``--help`` needs no narrate import.
DEFAULT_INTERVAL_SECONDS = 10.0
#: The watch's free-space stop, as ``watch.DEFAULT_MIN_FREE_GB``; here for the same reason.
DEFAULT_MIN_FREE_GB = 5.0


def configure(parser: argparse.ArgumentParser) -> None:
    """Declare this subcommand's arguments."""
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument(
        "--check",
        action="store_true",
        help="load each engine as a book would and report its sherpa-onnx version, the "
        "device it really runs on, the canary and its realtime factor; exits 1 if any is "
        "unusable",
    )
    modes.add_argument(
        "--fetch-models",
        action="store_true",
        help=f"fetch the narration models into {home.path(home.TTS_CACHE)} and verify their "
        "pinned hashes (otherwise fetched on first use)",
    )
    modes.add_argument(
        "--extract",
        metavar="FILE",
        type=Path,
        help="keep FILE byte-identical among the sources, extract it into the text cache "
        "and commit its new manifest under manifests/books/",
    )
    modes.add_argument(
        "--apply",
        metavar="SLUG",
        help="validate and commit the owner's edit to manifests/books/SLUG.json or its "
        "edited/ text, marking the parts it makes stale",
    )
    modes.add_argument(
        "--retry",
        metavar="SLUG",
        help="extract a held book again from its kept source, keeping the owner's include "
        "choices, and commit it",
    )
    modes.add_argument(
        "--redo",
        metavar="SLUG",
        help="extract a book again with today's extractor, voice and engine and send it back "
        "to the watch to be narrated again; the only way a version bump reaches an old book",
    )
    modes.add_argument(
        "--list",
        action="store_true",
        help="print one line per book: its state, its parts done, and why it is held",
    )
    modes.add_argument(
        "--book",
        metavar="SLUG",
        help="narrate manifests/books/SLUG.json into parts in the audiobook library, in the "
        "voice the manifest records, and commit the parts once the book is done",
    )
    modes.add_argument(
        "--watch",
        action="store_true",
        help="run until stopped: take in what lands in the inbox, narrate extracted books "
        "oldest upload first, and ask Navidrome to scan each part's folder as it lands",
    )
    parser.add_argument(
        "--interval",
        type=float,
        default=DEFAULT_INTERVAL_SECONDS,
        metavar="SECONDS",
        help=f"--watch: how often the inbox is looked at (default: {DEFAULT_INTERVAL_SECONDS:g})",
    )
    parser.add_argument(
        "--min-free",
        type=float,
        default=DEFAULT_MIN_FREE_GB,
        metavar="GB",
        help="--watch: stop, rather than write another file, once the audiobook disk has "
        f"less than this free (default: {DEFAULT_MIN_FREE_GB:g})",
    )
    parser.add_argument(
        "--env-file",
        type=Path,
        default=home.env_file(),
        metavar="FILE",
        help="the roots, DEADWAX_AUDIOBOOK_ROOT and DEADWAX_AUDIOBOOK_INBOX; --watch: "
        "Navidrome credentials and DEADWAX_AUDIOBOOK_LIBRARY; --watch and --check: the "
        "voices, NARRATE_VOICE_EN and NARRATE_VOICE_DE (default: %(default)s)",
    )
    parser.add_argument(
        "--book-dir",
        type=Path,
        default=home.path(home.BOOK_MANIFESTS),
        help="where the book manifests live (default: %(default)s)",
    )


def run(args: argparse.Namespace) -> int:
    """Execute the subcommand, returning a process exit code."""
    from deadwax.narrate.paths import BookPaths

    if args.check:
        return _check(args.env_file)
    if args.fetch_models:
        return _fetch_models()
    try:
        paths = BookPaths.from_settings(home.settings(args.env_file), args.env_file)
    except home.MissingSettingError as exc:
        logger.error("narrate cannot start: %s", exc)
        return EXIT_FAILURE
    if args.extract is not None:
        return _extract(args.extract, args.book_dir, paths)
    if args.book is not None:
        return _book(args.book, args.book_dir, paths)
    if args.watch:
        from deadwax.narrate import watch

        return watch.run(args, _engine_loader)
    if args.retry is not None:
        return _again("retry", args.retry, args, paths)
    if args.redo is not None:
        return _again("redo", args.redo, args, paths)
    if args.list:
        return _list(args.book_dir, paths)
    if args.apply is None:
        raise NotImplementedError(
            "deadwax narrate needs a mode: --extract, --apply, --retry, --redo, --list, "
            f"--book or --watch; nothing is read from {paths.inbox} or written to {paths.root}"
        )
    return _apply(args.apply, args.book_dir, paths)


def _extract(upload: Path, book_dir: Path, paths: BookPaths) -> int:
    from deadwax.narrate import lifecycle
    from deadwax.narrate.commits import BookStore
    from deadwax.narrate.epub import EpubError
    from deadwax.narrate.extract import ExtractError, extract_file
    from deadwax.narrate.manifest import BookManifestError
    from deadwax.narrate.paths import TEXT_CACHE_DIR
    from deadwax.narrate.pdf import PdfError
    from deadwax.narrate.textcache import TextCache, TextCacheError
    from deadwax.sync.repository import RefusedError, Repository

    try:
        repository = Repository.for_home(home.home(), book_dir)
        store = BookStore(book_dir, paths, repository)
        cache = TextCache(repository.root / TEXT_CACHE_DIR)
        slug = extract_file(upload, store, cache, engine=lifecycle.installed_engine())
        book = store.read(slug)
    except (
        BookManifestError,
        EpubError,
        ExtractError,
        lifecycle.LifecycleError,
        PdfError,
        RefusedError,
        TextCacheError,
        OSError,
    ) as exc:
        logger.error("narrate --extract %s: %s", upload, exc)
        return EXIT_FAILURE
    if book.state == "held":
        logger.warning("%s: %d sections, held: %s", slug, len(book.sections), book.held_reason)
    else:
        logger.info("%s: %d sections extracted", slug, len(book.sections))
    return EXIT_OK


def _check(env_file: Path) -> int:
    from deadwax.narrate import engines
    from deadwax.narrate.check import check

    # The voices the watch narrates with, so the check hears those and no others.
    environ = home.settings(env_file)
    models = home.path(home.TTS_CACHE)
    reports = check(lambda language: engines.open_engine(language, models, environ=environ))
    for report in reports:
        for line in report.lines():
            logger.info("%s", line)
    if all(report.usable for report in reports):
        return EXIT_OK
    logger.error("narrate --check: an engine is unusable; books in its language are not narrated")
    return EXIT_FAILURE


def _fetch_models() -> int:
    from deadwax.narrate import models

    try:
        for model in models.MODELS:
            directory = models.ensure(model, home.path(home.TTS_CACHE))
            logger.info("%s: %s, sha256 %s", model.name, directory, model.sha256)
    except models.ModelError as exc:
        logger.error("narrate --fetch-models: %s", exc)
        return EXIT_FAILURE
    return EXIT_OK


def _apply(slug: str, book_dir: Path, paths: BookPaths) -> int:
    from deadwax.narrate import lifecycle
    from deadwax.narrate.commits import BookStore
    from deadwax.narrate.manifest import BookManifestError
    from deadwax.narrate.paths import TEXT_CACHE_DIR
    from deadwax.narrate.textcache import TextCache, TextCacheError
    from deadwax.sync.repository import RefusedError, Repository

    try:
        repository = Repository.for_home(home.home(), book_dir)
        store = BookStore(book_dir, paths, repository)
        cache = TextCache(repository.root / TEXT_CACHE_DIR)
        commit = lifecycle.apply(store, cache, slug, engine=lifecycle.installed_engine())
    except (
        BookManifestError,
        lifecycle.LifecycleError,
        RefusedError,
        TextCacheError,
        OSError,
    ) as exc:
        logger.error("narrate --apply %s: %s", slug, exc)
        return EXIT_FAILURE
    if commit is None:
        logger.info("%s: nothing to apply", slug)
    else:
        logger.info("%s: applied in %s", slug, commit)
    return EXIT_OK


def _again(mode: str, slug: str, args: argparse.Namespace, paths: BookPaths) -> int:
    """``--retry`` or ``--redo``: extract a book again with the extractor for its format.

    A scanned PDF is OCR'd here as the watch would (#97), and a stop signal
    cancels the OCR with nothing recorded.
    """
    import threading

    from deadwax.narrate import lifecycle, ocr
    from deadwax.narrate.commits import BookStore
    from deadwax.narrate.epub import EpubError
    from deadwax.narrate.extract import ExtractError, extractor_for, lexicon_for
    from deadwax.narrate.manifest import BookManifestError
    from deadwax.narrate.paths import TEXT_CACHE_DIR
    from deadwax.narrate.pdf import PdfError
    from deadwax.narrate.textcache import TextCache, TextCacheError
    from deadwax.narrate.watch import stopped_by_signals
    from deadwax.sync.repository import RefusedError, Repository

    step = lifecycle.retry if mode == "retry" else lifecycle.redo
    book_dir: Path = args.book_dir
    stop = threading.Event()
    limit = _ocr_hours(args.env_file, f"narrate --{mode} {slug}")
    if limit is None:
        return EXIT_FAILURE
    try:
        repository = Repository.for_home(home.home(), book_dir)
        store = BookStore(book_dir, paths, repository)
        cache = TextCache(repository.root / TEXT_CACHE_DIR)
        reader = ocr.Ocr(cache.directory, stop=stop, time_limit=limit)
        extractor = extractor_for(store.read(slug).source.format, lexicon_for(store), reader)
        with stopped_by_signals(stop):
            commit = step(store, cache, extractor, slug, engine=lifecycle.installed_engine())
        book = store.read(slug)
    except ocr.OcrCancelled:
        logger.error("narrate --%s %s: stopped during OCR; nothing changed", mode, slug)
        return EXIT_FAILURE
    except (
        BookManifestError,
        EpubError,
        ExtractError,
        lifecycle.LifecycleError,
        PdfError,
        RefusedError,
        TextCacheError,
        OSError,
    ) as exc:
        logger.error("narrate --%s %s: %s", mode, slug, exc)
        return EXIT_FAILURE
    done = "nothing changed" if commit is None else f"committed in {commit}"
    if book.state == "held":
        logger.warning("%s: %s; still held: %s", slug, done, book.held_reason)
    else:
        logger.info("%s: %s; %s, for the watch or narrate --book", slug, done, book.state)
    return EXIT_OK


def _ocr_hours(env_file: Path, doing: str) -> float | None:
    """OCR's per-book limit in seconds, as the watch reads it; None, said, when it is not hours."""
    from deadwax.narrate import ocr

    try:
        return ocr.time_limit(home.settings(env_file))
    except ValueError as exc:
        logger.error("%s: %s", doing, exc)
        return None


def _list(book_dir: Path, paths: BookPaths) -> int:
    import sys

    from deadwax.narrate import listing
    from deadwax.narrate.commits import BookStore
    from deadwax.narrate.paths import TEXT_CACHE_DIR
    from deadwax.narrate.textcache import TextCache
    from deadwax.sync.repository import RefusedError, Repository

    try:
        repository = Repository.for_home(home.home(), book_dir)
    except (RefusedError, OSError) as exc:
        logger.error("narrate --list: %s", exc)
        return EXIT_FAILURE
    store = BookStore(book_dir, paths, repository)
    cache = TextCache(repository.root / TEXT_CACHE_DIR)
    for line in listing.lines(store, cache, listing.part_hash_tag):
        sys.stdout.write(line.render() + "\n")
    return EXIT_OK


def _book(slug: str, book_dir: Path, paths: BookPaths) -> int:
    from deadwax.narrate import cover, lifecycle
    from deadwax.narrate.audio import EncodeError, FfmpegEncoder
    from deadwax.narrate.commits import BookStore
    from deadwax.narrate.layout import LayoutError
    from deadwax.narrate.locks import BookBusyError
    from deadwax.narrate.manifest import BookManifestError
    from deadwax.narrate.narrator import BookNarrator, NarrationError
    from deadwax.narrate.parts import PlanError
    from deadwax.narrate.paths import TEXT_CACHE_DIR, TTS_CACHE_DIR
    from deadwax.narrate.protocols import EngineError
    from deadwax.narrate.textcache import TextCache, TextCacheError
    from deadwax.sync.repository import RefusedError, Repository

    try:
        repository = Repository.for_home(home.home(), book_dir)
        store = BookStore(book_dir, paths, repository)
        cache = TextCache(repository.root / TEXT_CACHE_DIR)
        narrator = BookNarrator(
            paths.root,
            engine_for=_engine_loader(repository.root / TTS_CACHE_DIR),
            encoder=FfmpegEncoder(),
            cover_of=lambda book: cover.of_book(book, paths),
        )
        commit = lifecycle.narrate(
            store, cache, narrator, slug, engine=lifecycle.installed_engine()
        )
    except (
        BookBusyError,
        BookManifestError,
        EncodeError,
        EngineError,
        LayoutError,
        lifecycle.LifecycleError,
        NarrationError,
        PlanError,
        RefusedError,
        TextCacheError,
        OSError,
    ) as exc:
        logger.error("narrate --book %s: %s", slug, exc)
        return EXIT_FAILURE
    logger.info("%s: narrated%s", slug, "" if commit is None else f" in {commit}")
    return EXIT_OK


def _engine_loader(cache_dir: Path) -> Callable[[Book], Engine]:
    """Builds a book's engine in the voice its manifest records, not today's configuration.

    The engines are #63's ``deadwax.narrate.engines``, looked up when a book is
    narrated so a build without them still lists ``narrate``; it reads the
    voice from the environment, so the recorded one is handed over in its place.
    """
    import importlib

    from deadwax.narrate.lifecycle import VOICE_VARIABLES
    from deadwax.narrate.protocols import EngineError

    def load(book: Book) -> Engine:
        if book.voice is None or book.language not in VOICE_VARIABLES:
            raise EngineError(f"book {book.id} records no voice to load")
        try:
            engines = importlib.import_module("deadwax.narrate.engines")
        except ModuleNotFoundError as exc:
            raise EngineError(f"this build has no narration engines ({exc})") from exc
        environ = {**os.environ, VOICE_VARIABLES[book.language]: book.voice.voice}
        engine: Engine = engines.load(book.language, cache_dir, environ=environ)
        return engine

    return load


COMMAND = Command(
    name="narrate",
    help="narrate a book from the inbox into the audiobook library",
    configure=configure,
    run=run,
    features=lambda _: frozenset({"books"}),
)
