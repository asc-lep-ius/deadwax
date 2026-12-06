"""CLI wiring for the ``library`` module.

Module imports stay inside :func:`run`, as they do for every other subcommand:
the shell imports every ``cli.py`` eagerly to build ``--help``, so anything
imported at module scope here is imported even when the user asked about a
different subcommand entirely.

The default is the safe one, for the same reason ``acquire``'s is. A bare
``deadwax library`` reads every file and writes to none of them; the expensive
mistake here is not a missed tag, it is ``--write`` pointed at a directory full
of somebody else's music.
"""

from __future__ import annotations

import logging
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING

from deadwax import home
from deadwax.command import EXIT_FAILURE, EXIT_OK, Command

if TYPE_CHECKING:
    import argparse
    from collections.abc import Generator

    from deadwax.acquire.processes import Runner
    from deadwax.library.audit import GenreLookup, OldRule, Outcome, Summary
    from deadwax.library.recordings import Recordings
    from deadwax.resolve.cache import Cache
    from deadwax.resolve.families import Tree
    from deadwax.resolve.genres import Choice

logger = logging.getLogger(__name__)


def configure(parser: argparse.ArgumentParser) -> None:
    """Declare this subcommand's arguments."""
    parser.add_argument(
        "--library",
        type=Path,
        metavar="DIR",
        help=f"the library to audit (default: ${home.LIBRARY_ROOT_VARIABLE} from "
        f"{home.env_file()} or the environment)",
    )
    parser.add_argument(
        "--manifest-dir",
        type=Path,
        default=home.path(home.MANIFESTS),
        metavar="DIR",
        help="where the manifests whose recording MBIDs are copied into files are read "
        "from (default: %(default)s)",
    )
    parser.add_argument(
        "--cache",
        type=Path,
        default=home.path(home.MB_CACHE),
        metavar="FILE",
        help="the MusicBrainz cache 'deadwax resolve --genres' filled, whose genres are "
        "copied into files that carry none (default: %(default)s)",
    )
    parser.add_argument(
        "--write",
        action="store_true",
        help="actually write the missing tags. Without it nothing is modified: the run "
        "reports what it would fill in and touches no file",
    )
    parser.add_argument(
        "--refresh-genres",
        action="store_true",
        help="rewrite each genre tag deadwax recorded writing whose values today's family "
        "and names change -- and, with no record, one that is exactly what deadwax's rule "
        "before deadwax_genres wrote for the recording, which also gains deadwax_genres "
        "where its values stay. A tag set by anyone else, changed by hand since, or that "
        "rule cannot judge for want of a recording MBID or its cached genres, is kept. "
        f"Each file's old values are logged and appended to {home.GENRE_REFRESHES} "
        "before it is rewritten. A tag today's choice is empty for is kept, and nothing "
        "is rewritten from a cache holding no export's genres. Without --write it lists "
        "each file a refresh would change, old values and new, and writes nothing",
    )
    parser.add_argument(
        "--no-fingerprint",
        action="store_true",
        help=(
            "skip the audio fingerprint, which is the slow half. Keys are still "
            "backfilled, and the library is then no worse at dedupe than it already was"
        ),
    )
    parser.add_argument(
        "--no-loudness",
        action="store_true",
        help=(
            "skip measuring loudness, the other slow half, which decodes every file "
            "without a ReplayGain gain -- on a dry run too, so the report can name the "
            "gain it would write"
        ),
    )


def fingerprinter(process: Runner, args: argparse.Namespace) -> Runner | None:
    """The runner fpcalc will be driven through, or ``None``.

    The same check ``acquire`` makes, and for the same reason: a machine without
    fpcalc runs degraded rather than wrong. Here that means keys are backfilled
    and fingerprints are not.
    """
    from deadwax.library import fingerprint

    if args.no_fingerprint:
        return None
    if not fingerprint.available(process):
        logger.warning(
            "%s is not installed, so fingerprints cannot be computed and dedupe will keep "
            "comparing against nothing. Install it with 'apt install libchromaprint-tools'. "
            "Keys are still backfilled.",
            fingerprint.EXECUTABLE,
        )
        return None
    return process


def meter(process: Runner, args: argparse.Namespace) -> Runner | None:
    """The runner ffmpeg will measure loudness through, or ``None``.

    Degraded rather than wrong, as a missing fpcalc is: every other tag is
    still backfilled, and a file without a gain plays at its own level.
    """
    from deadwax.library import loudness

    if args.no_loudness:
        return None
    if not loudness.available(process):
        logger.warning(
            "%s is not installed, so loudness cannot be measured and no ReplayGain tag is "
            "written. Install it with 'apt install ffmpeg'. Every other tag is still "
            "backfilled.",
            loudness.EXECUTABLE,
        )
        return None
    return process


def run(args: argparse.Namespace) -> int:
    """Execute the subcommand, returning a process exit code."""
    from deadwax.acquire.processes import Subprocess
    from deadwax.library.audit import Audit
    from deadwax.resolve.cache import CacheError
    from deadwax.resolve.families import CorrectionsError, corrected
    from deadwax.snapshot.manifest import ManifestError

    try:
        library = home.library_root(args.library, home.env_file())
    except home.MissingSettingError as exc:
        logger.error("%s", exc)
        return EXIT_FAILURE
    if not library.is_dir():
        logger.error(
            "%s is not a directory. Name the library with --library, or run "
            "'deadwax acquire --download' to create it.",
            library,
        )
        return EXIT_FAILURE
    try:
        recordings = read_recordings(args.manifest_dir)
    except ManifestError as exc:
        # Before any file is touched: a manifest left out could be the one
        # that disagrees, and its MBID would then be written unopposed.
        logger.error("%s. No file was read or modified.", exc)
        return EXIT_FAILURE
    try:
        tree = corrected(home.path(home.GENRE_CORRECTIONS))
    except (CorrectionsError, OSError) as exc:
        # Before any file: a family silently missing would be written as such.
        logger.error("%s. No file was read or modified.", exc)
        return EXIT_FAILURE
    process = Subprocess()
    logger.info("auditing %s", library)
    try:
        with genre_cache(args.cache) as cache:
            summary = Audit(
                write=args.write,
                fingerprinter=fingerprinter(process, args),
                recordings=recordings,
                genres=None if cache is None else genre_lookup(cache, args.manifest_dir, tree),
                meter=meter(process, args),
                refresh=args.refresh_genres,
                journal=home.path(home.GENRE_REFRESHES),
                old_rule=None if cache is None else old_rule(cache),
                held=held(cache) if args.refresh_genres else "",
            ).run(library)
    except CacheError as exc:
        logger.error("%s", exc)
        return EXIT_FAILURE
    return report(summary, write=args.write, recordings=recordings, refresh=args.refresh_genres)


class Tagger:
    """``library --write`` for one file: what ``acquire --watch`` runs on each song (#75).

    The same :class:`~deadwax.library.audit.Audit` the whole-library walk runs,
    asked about one path, so a song landing in a library of twelve thousand
    opens one file. Which tools are installed is asked once, when the watch
    starts, rather than once a song.
    """

    def __init__(
        self,
        process: Runner,
        *,
        manifest_dir: Path,
        cache_path: Path,
        corrections: Path | None = None,
    ) -> None:
        import argparse

        everything = argparse.Namespace(no_fingerprint=False, no_loudness=False)
        self._fingerprinter = fingerprinter(process, everything)
        self._meter = meter(process, everything)
        self._manifest_dir = manifest_dir
        self._cache_path = cache_path
        self._corrections = corrections

    def __call__(self, path: Path) -> tuple[str, ...]:
        """Write what ``path`` lacks. Returns what could not be written, and why."""
        from deadwax.library.audit import Audit
        from deadwax.resolve.cache import CacheError
        from deadwax.resolve.families import CorrectionsError, corrected
        from deadwax.snapshot.manifest import ManifestError

        problems: list[str] = []
        corrections = self._corrections or home.path(home.GENRE_CORRECTIONS)
        try:
            # Read per song, so an edit counts from the next landing on.
            tree: Tree | None = corrected(corrections)
        except (CorrectionsError, OSError) as exc:
            # The song still lands with every other tag; its genres wait.
            problems.append(f"no genre written: {exc}")
            tree = None
        try:
            recordings = read_recordings(self._manifest_dir)
        except ManifestError as exc:
            # The download path wrote the row's own MBID already; only a copy
            # from another manifest is lost, and every other tag still goes in.
            problems.append(f"no recording MBID copied: {exc}")
            recordings = None
        try:
            with genre_cache(self._cache_path) as cache:
                summary = Audit(
                    write=True,
                    fingerprinter=self._fingerprinter,
                    recordings=recordings,
                    genres=None
                    if cache is None or tree is None
                    else genre_lookup(cache, self._manifest_dir, tree),
                    meter=self._meter,
                ).file(path)
        except CacheError as exc:
            return (*problems, str(exc))
        return (*problems, *_problems(summary))


def _problems(summary: Summary) -> tuple[str, ...]:
    """What one file's audit could not write, one phrase each."""
    from deadwax.library.audit import Gain, Mbid, Status

    problems: list[str] = []
    for outcome in summary.outcomes:
        if outcome.status in (Status.FAILED, Status.UNIDENTIFIED):
            problems.append(outcome.reason)
        if outcome.mbid is Mbid.DISPUTED:
            problems.append("no recording MBID, because the manifests disagree about it")
        if outcome.gain is Gain.UNMEASURED:
            problems.append(f"loudness not measured: {outcome.unmeasured}")
    if summary.without_fingerprints is not None:
        problems.append(f"no fingerprint: {summary.without_fingerprints}")
    if summary.without_loudness is not None:
        problems.append(f"loudness not measured: {summary.without_loudness}")
    return tuple(problems)


@contextmanager
def genre_cache(path: Path) -> Generator[Cache | None]:
    """The cache genres are read from, or ``None`` when there is none to read.

    Never created here: a library run that made an empty cache would report
    every file's genres as unfetched rather than say there is no cache at all.
    """
    from deadwax.resolve.cache import Cache

    if not path.is_file():
        logger.warning(
            "no MusicBrainz cache at %s, so no genre is written. Run "
            "'deadwax resolve --genres' first, or name the cache with --cache.",
            path,
        )
        yield None
        return
    with Cache.open(path) as cache:
        yield cache


def genre_lookup(cache: Cache, manifest_dir: Path, tree: Tree) -> GenreLookup:
    """:func:`~deadwax.resolve.genres.choose` over ``cache``, its artist rung included,
    as the values a genre tag holds: the family in ``tree`` first (#238).

    The manifests' credits are indexed once, here, so build one per run -- or,
    for ``acquire --watch``, one per landed song, which sees the manifests as
    they are now (#229). The rung asks nobody and writes nothing.
    """
    from deadwax.library.recordings import credits
    from deadwax.resolve.families import tag_values
    from deadwax.resolve.genres import ArtistSongs, choose

    others = ArtistSongs(credits(sorted(manifest_dir.glob("*.json"))))

    def lookup(recording_mbid: str | None, isrc: str | None, key: str) -> Choice | None:
        choice = choose(cache, recording_mbid, isrc, others=others, key=key)
        if choice is None:
            return None
        return replace(choice, names=tag_values(choice.names, tree))

    return lookup


def old_rule(cache: Cache) -> OldRule:
    """:func:`~deadwax.resolve.genres.choose_old_rule` over ``cache``, as the names
    a genre tag deadwax wrote before ``deadwax_genres`` existed held (#240)."""
    from deadwax.resolve.genres import choose_old_rule

    def yields(recording_mbid: str) -> tuple[str, ...] | None:
        choice = choose_old_rule(cache, recording_mbid)
        return None if choice is None else choice.names

    return yields


def held(cache: Cache | None) -> str:
    """Why a refresh may rewrite no tag this run, or ``""`` if it may.

    A cache with no export's names is one ``resolve --genres`` filled without
    the kept exports: every tag written from Spotify's names would be
    rewritten with MusicBrainz's, a lower rung, and nothing would say so (#241).
    """
    if cache is None or cache.holds_export_genres():
        return ""
    return (
        "the genre cache holds no Spotify export's genres, so a refresh would replace "
        "the names deadwax wrote from them with MusicBrainz's. Run 'deadwax resolve "
        "--genres' with the kept exports first"
    )


def read_recordings(manifest_dir: Path) -> Recordings:
    """The recording MBIDs every manifest in ``manifest_dir`` resolved."""
    from deadwax.library.recordings import collect

    paths = sorted(manifest_dir.glob("*.json"))
    if not paths:
        logger.warning(
            "no manifests in %s, so there is no recording MBID to copy into any file. "
            "Name the manifests with --manifest-dir.",
            manifest_dir,
        )
    return collect(paths)


def report(summary: Summary, *, write: bool, recordings: Recordings, refresh: bool = False) -> int:
    """Log what the run found and changed. Returns the exit code."""
    from deadwax.library import tagging
    from deadwax.library.audit import Status

    counted = {status: len(summary.of(status)) for status in Status}
    logger.info(
        "%d file(s): %d already complete, %d %s, %d unidentifiable, %d unreadable",
        len(summary.outcomes),
        counted[Status.COMPLETE],
        counted[Status.BACKFILLED] if write else counted[Status.PLANNED],
        "backfilled" if write else "would be backfilled",
        counted[Status.UNIDENTIFIED],
        counted[Status.FAILED],
    )
    if summary.without_fingerprints is not None:
        logger.warning(
            "fingerprints were skipped for the rest of the run: %s", summary.without_fingerprints
        )
    lacking = summary.lacking_source
    if lacking:
        # Counted rather than filled in: nothing in a file says what fetched it.
        logger.info(
            "%d file(s) have no %s tag. Nothing in a file says which downloader wrote it, "
            "so it is left alone rather than guessed at.",
            len(lacking),
            tagging.SOURCE_FIELD,
        )
    _report_mbids(summary, recordings, write=write)
    _report_genres(summary, write=write, refresh=refresh)
    _report_gains(summary, write=write)
    _report_problems(summary)
    if not write:
        logger.info(
            "read-only: nothing was modified. Pass --write to fill in the %d file(s) above.",
            counted[Status.PLANNED],
        )
    return EXIT_FAILURE if counted[Status.FAILED] else EXIT_OK


def _report_mbids(summary: Summary, recordings: Recordings, *, write: bool) -> None:
    from deadwax.library import layout, tagging
    from deadwax.library.audit import Mbid

    resolved = summary.of_mbid(Mbid.RESOLVED)
    if write:
        # A write that failed is reported with the failures, not counted here.
        resolved = tuple(o for o in resolved if tagging.MBID_FIELD in o.written)
    logger.info(
        "recording MBID: %d file(s) %s it, %d already carry one, %d have none resolved in "
        "any manifest and nothing to write",
        len(resolved),
        "gained" if write else "would gain",
        len(summary.of_mbid(Mbid.TAGGED)),
        len(summary.of_mbid(Mbid.UNRESOLVED)),
    )
    disputed = summary.of_mbid(Mbid.DISPUTED)
    if not disputed:
        return
    lines: list[str] = []
    for outcome in disputed:
        claims = recordings.disputed.get(layout.key_of(outcome.path) or "", {})
        named = "; ".join(f"{mbid} in {', '.join(names)}" for mbid, names in claims.items())
        lines.append(f"  {outcome.path}: {named}")
    logger.warning(
        "%d file(s) left without a recording MBID, because the manifests disagree about "
        "it. Correct the manifests and run again:\n%s",
        len(disputed),
        "\n".join(lines),
    )


def _report_genres(summary: Summary, *, write: bool, refresh: bool) -> None:
    from deadwax.library import tagging
    from deadwax.library.audit import Genre

    def gaining(genre: Genre) -> int:
        outcomes = summary.of_genre(genre)
        if write:
            # A write that failed is reported with the failures, not counted here.
            outcomes = tuple(o for o in outcomes if tagging.GENRE_FIELD in o.written)
        return len(outcomes)

    if not any(outcome.genre for outcome in summary.outcomes):
        return
    logger.info(
        "genres: %d file(s) %s their recording's, %d their artists', %d the Spotify "
        "export's; %d have no recording MBID and an ISRC no export lists, %d neither "
        "an ISRC nor a recording MBID, %d no genre listed for the recording or its artists, "
        "%d an MBID whose genres 'deadwax resolve --genres' has not fetched yet, and "
        "%d an MBID no manifest names, which it never fetches",
        gaining(Genre.RECORDING),
        "gained" if write else "would gain",
        gaining(Genre.ARTIST),
        gaining(Genre.EXPORT),
        len(summary.of_genre(Genre.UNEXPORTED)),
        len(summary.of_genre(Genre.NO_MBID)),
        len(summary.of_genre(Genre.NONE_QUALIFIED)),
        len(summary.of_genre(Genre.UNFETCHED)),
        len(summary.of_genre(Genre.UNLISTED)),
    )
    tagged = summary.of_genre(Genre.TAGGED)
    if tagged:
        logger.info(
            "%d file(s) already carry a genre deadwax did not record writing, or one changed "
            "since it did, and are left as they are, whoever set it",
            len(tagged),
        )
    _report_refresh(summary, write=write, refresh=refresh)


def _report_refresh(summary: Summary, *, write: bool, refresh: bool) -> None:
    from deadwax.library import tagging
    from deadwax.library.audit import Genre

    stale = summary.of_genre(Genre.STALE)
    if refresh and not write:
        _list_refresh(summary)
    elif refresh and write:
        refreshed = tuple(o for o in stale if tagging.GENRE_FIELD in o.written)
        logger.info(
            "%d genre tag(s) deadwax wrote were refreshed to today's family and names; "
            "their old values are in %s",
            len(refreshed),
            home.path(home.GENRE_REFRESHES),
        )
    elif stale and not refresh:
        logger.info(
            "%d file(s) carry a genre deadwax wrote that a refresh would change. Run "
            "'deadwax library --write --refresh-genres' to rewrite them.",
            len(stale),
        )
    held = summary.of_genre(Genre.HELD)
    if held:
        logger.warning(
            "%d genre tag(s) deadwax wrote that today's family and names would change are kept: %s",
            len(held),
            summary.held,
        )
    _report_unrecorded(summary, write=write, refresh=refresh)
    current = summary.of_genre(Genre.CURRENT)
    if current:
        logger.info(
            "%d file(s) carry a genre deadwax wrote that a refresh would leave", len(current)
        )
    unchosen = summary.of_genre(Genre.UNCHOSEN)
    if unchosen:
        logger.info(
            "%d file(s) carry a genre deadwax wrote for which nothing is chosen today, and "
            "keep it, since a refresh never blanks a tag%s",
            len(unchosen),
            ":\n" + _listed(unchosen, kept=True) if refresh and not write else "",
        )


def _list_refresh(summary: Summary) -> None:
    """The dry run's list: each file a refresh would change, old values and new (#241)."""
    from deadwax.library.audit import Genre

    stale = summary.of_genre(Genre.STALE)
    if stale:
        logger.info(
            "%d genre tag(s) deadwax wrote a refresh would change:\n%s",
            len(stale),
            _listed(stale),
        )
    claimed = summary.of_genre(Genre.CLAIMED)
    if claimed:
        logger.info(
            "%d genre tag(s) deadwax wrote before it recorded writing them a refresh "
            "would record, their values unchanged:\n%s",
            len(claimed),
            _listed(claimed, kept=True),
        )


def _listed(outcomes: tuple[Outcome, ...], *, kept: bool = False) -> str:
    """One line a file: its genre values, and what a refresh makes them unless ``kept``."""

    def values(names: tuple[str, ...]) -> str:
        return "; ".join(names)

    if kept:
        return "\n".join(f"  {o.path}: {values(o.previous or o.today)}" for o in outcomes)
    return "\n".join(f"  {o.path}: {values(o.previous)} -> {values(o.today)}" for o in outcomes)


def _report_unrecorded(summary: Summary, *, write: bool, refresh: bool) -> None:
    """The tags with no ``deadwax_genres`` the old rule claimed, or could not judge."""
    from deadwax.library import tagging
    from deadwax.library.audit import Genre

    claimed = summary.of_genre(Genre.CLAIMED)
    if refresh and write:
        done = tuple(o for o in claimed if tagging.GENRES_WRITTEN_FIELD in o.written)
        if done:
            logger.info(
                "%d genre tag(s) deadwax wrote before it recorded writing them are "
                "already today's, and now record it",
                len(done),
            )
    elif claimed:
        logger.info(
            "%d file(s) carry a genre deadwax wrote before it recorded writing them, "
            "already today's; a refresh would record it",
            len(claimed),
        )
    untold = summary.of_genre(Genre.CANNOT_TELL)
    if untold:
        logger.info(
            "%d file(s) carry a genre with no record of who wrote it that the old rule "
            "cannot judge, for want of a recording MBID or its cached genres: cannot "
            "tell, and left as they are",
            len(untold),
        )


def _report_gains(summary: Summary, *, write: bool) -> None:
    from deadwax.library import tagging
    from deadwax.library.audit import Gain

    if summary.without_loudness is not None:
        logger.warning(
            "loudness was not measured for the rest of the run: %s", summary.without_loudness
        )
    if not any(outcome.gain for outcome in summary.outcomes):
        return
    measured = summary.of_gain(Gain.MEASURED)
    if write:
        # A write that failed is reported with the failures, not counted here.
        measured = tuple(o for o in measured if tagging.GAIN_FIELD in o.written)
    logger.info(
        "ReplayGain: %d file(s) %s a track gain, %d already carry one and are not measured again",
        len(measured),
        "gained" if write else "would gain",
        len(summary.of_gain(Gain.TAGGED)),
    )
    silent = summary.of_gain(Gain.SILENT)
    if silent:
        logger.warning(
            "%d file(s) measured as silence, so no gain is written:\n%s",
            len(silent),
            "\n".join(f"  {outcome.path}" for outcome in silent),
        )
    unmeasured = summary.of_gain(Gain.UNMEASURED)
    if unmeasured:
        logger.warning(
            "%d file(s) could not be measured and are left without a gain:\n%s",
            len(unmeasured),
            "\n".join(f"  {outcome.path}: {outcome.unmeasured}" for outcome in unmeasured),
        )


def _report_problems(summary: Summary) -> None:
    from deadwax.library.audit import Status

    for status, level in ((Status.UNIDENTIFIED, logger.warning), (Status.FAILED, logger.error)):
        outcomes = summary.of(status)
        if not outcomes:
            continue
        level(
            "%d file(s) %s:\n%s",
            len(outcomes),
            "carry no identity in their name" if status is Status.UNIDENTIFIED else "failed",
            "\n".join(f"  {outcome.path}: {outcome.reason}" for outcome in outcomes),
        )


COMMAND = Command(
    name="library",
    help="inspect and verify the on-disk media library",
    configure=configure,
    run=run,
)
