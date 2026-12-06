"""CLI wiring for the ``acquire`` module.

Module imports stay inside :func:`run`, as they do for every other subcommand:
the shell imports every ``cli.py`` eagerly to build ``--help``, and ``deadwax
--help`` has to keep working on a machine where this module's tools are not
installed at all.

The defaults are the safe ones. A bare ``deadwax acquire`` searches for nothing,
downloads nothing and sends no packet anywhere — it reads the manifests, reads
the library and says what a real run would fetch. Downloading takes a flag,
because the expensive mistake in this project is not a missed track, it is
three thousand requests in an afternoon and a connection YouTube stops serving.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import TYPE_CHECKING

from deadwax import home
from deadwax.command import EXIT_FAILURE, EXIT_OK, Command

if TYPE_CHECKING:
    import argparse
    from collections.abc import Callable, Mapping

    from deadwax.acquire import runner
    from deadwax.acquire.artwork import Summary as ArtworkSummary
    from deadwax.acquire.pacing import Pacer
    from deadwax.acquire.processes import Runner
    from deadwax.acquire.runner import Forecast, Summary

#: How many tracks one run may fetch before stopping and saying so. The cap is
#: the difference between a library filling up over a fortnight and a re-sync
#: that gets an address flagged in an afternoon.
DEFAULT_TRACK_LIMIT = 50

#: ``--watch``: how often the checkout is looked at for a new manifest commit,
#: and how long manifests must stay still before a run starts, so that a burst
#: of adds from the phone is one run (#74).
DEFAULT_WATCH_INTERVAL = 60.0
DEFAULT_WATCH_SETTLE = 30.0

#: How many manifests the forecast names on each route before counting the rest.
MIX_NAMED = 3

#: The cookie jar's location, not the cookies. See secrets/.env.example — a jar
#: is optional and the user's own choice; without one a run is anonymous.
COOKIES_VARIABLE = "YOUTUBE_COOKIES_FILE"

logger = logging.getLogger(__name__)


def configure(parser: argparse.ArgumentParser) -> None:
    """Declare this subcommand's arguments."""
    parser.add_argument(
        "manifests",
        nargs="*",
        type=Path,
        metavar="MANIFEST",
        help="manifests to acquire audio for; default: every .json in --manifest-dir",
    )
    parser.add_argument(
        "--manifest-dir",
        type=Path,
        default=home.path(home.MANIFESTS),
        metavar="DIR",
        help="where manifests are read from (default: %(default)s)",
    )
    parser.add_argument(
        "--library",
        type=Path,
        metavar="DIR",
        help=f"where audio is written (default: ${home.LIBRARY_ROOT_VARIABLE} from "
        "--env-file or the environment)",
    )
    parser.add_argument(
        "--selection",
        type=Path,
        default=home.path(home.SELECTION),
        metavar="FILE",
        help=(
            "playlists worth downloading, one name per line (default: %(default)s). "
            "Absent means every manifest. Naming manifests as arguments overrides it, "
            "and so does --all"
        ),
    )
    parser.add_argument(
        "--all",
        dest="take_everything",
        action="store_true",
        help="ignore the selection file and consider every manifest",
    )
    parser.add_argument(
        "--no-fingerprint",
        action="store_true",
        help=(
            "skip the audio fingerprint that recognises a re-upload under a "
            "different name. Identity does not depend on it"
        ),
    )
    parser.add_argument(
        "--artwork",
        action="store_true",
        help="fill in missing cover art instead of fetching audio. Tracks taken straight "
        "from YouTube have no Spotify record to take a release cover from, so they arrive "
        "with none; this embeds the video's thumbnail, tagged as a thumbnail rather than "
        "as a cover. Downloads no audio and creates no files. Needs --download to act",
    )
    parser.add_argument(
        "--check-versions",
        action="store_true",
        help="find files that are a live, acoustic or session cut of a recording the manifest "
        "names as released, and list them in --versions. Asks AcoustID about every file's "
        "fingerprint (no YouTube traffic); with --download also looks up, slowly and capped "
        "by --limit, the title of each upload AcoustID could not identify. Changes no audio "
        "file",
    )
    parser.add_argument(
        "--replace-versions",
        action="store_true",
        help="fetch the released recording for every file --versions flags, and swap it in "
        "over the old file's path so it never leaves a playlist. Delete a row from the report "
        "to keep that file. Needs --download to act",
    )
    parser.add_argument(
        "--versions",
        type=Path,
        default=home.path(home.VERSIONS),
        metavar="FILE",
        help="where --check-versions writes its report and --replace-versions reads it "
        "(default: %(default)s)",
    )
    parser.add_argument(
        "--versions-cache",
        type=Path,
        default=home.path(home.VERSIONS_CACHE),
        metavar="FILE",
        help="what AcoustID and YouTube answered, so no question is asked twice "
        "(default: %(default)s)",
    )
    parser.add_argument(
        "--fingerprint-cache",
        type=Path,
        default=home.path(home.FINGERPRINT_CACHE),
        metavar="FILE",
        help="the library's fingerprints as last read, so a download run opens only the "
        "files that changed since (default: %(default)s)",
    )
    parser.add_argument(
        "--mb-cache",
        type=Path,
        default=home.path(home.MB_CACHE),
        metavar="FILE",
        help="with --watch, the MusicBrainz cache a landed song's genres are fetched into "
        "and tagged from, as 'resolve --genres' fills it (default: %(default)s)",
    )
    parser.add_argument(
        "--download",
        action="store_true",
        help="actually fetch. Without it the run is a dry run: it reports what it "
        "would fetch and makes no request to YouTube at all. Gates --artwork too, so "
        "an artwork run is rehearsed the same way an audio one is",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=DEFAULT_TRACK_LIMIT,
        metavar="N",
        help=f"how many tracks one run may fetch before stopping (default: "
        f"{DEFAULT_TRACK_LIMIT}). 0 lifts this cap; the pacer's own ceiling still "
        "bounds how long the run talks without resting, but a long single-process "
        "run degrades its cookie jar, which only a fresh pass fixes",
    )
    parser.add_argument(
        "--unmatched",
        type=Path,
        default=home.path(home.UNMATCHED),
        metavar="FILE",
        help="where unmatched tracks are reported, and where a hand-picked YouTube id is "
        "read from (default: %(default)s)",
    )
    parser.add_argument(
        "--banned",
        type=Path,
        default=home.path(home.BANNED),
        metavar="FILE",
        help="the recordings deleted from the phone, which are never fetched "
        "(default: %(default)s)",
    )
    parser.add_argument(
        "--overrides",
        type=Path,
        default=home.path(home.OVERRIDES),
        metavar="FILE",
        help="where hand-picked YouTube ids are kept so they survive (default: %(default)s)",
    )
    parser.add_argument(
        "--retry-unmatched",
        action="store_true",
        help="search again for tracks a previous run searched for and did not find. "
        "Normally those are skipped, because the answer is the same every pass and the "
        "run's cap is better spent on tracks it has never tried. Worth passing when "
        "somebody may have uploaded a better copy since",
    )
    parser.add_argument(
        "--cookie-file",
        type=Path,
        default=None,
        metavar="FILE",
        help=f"Netscape cookie jar for YouTube; optional, and your own choice and "
        f"responsibility. Without one the run is anonymous "
        f"(default: ${COOKIES_VARIABLE} from --env-file)",
    )
    parser.add_argument(
        "--env-file",
        type=Path,
        default=home.env_file(),
        metavar="FILE",
        help=f"where ${COOKIES_VARIABLE} and ${home.LIBRARY_ROOT_VARIABLE} are read from "
        "(default: %(default)s)",
    )
    parser.add_argument(
        "--watch",
        action="store_true",
        help="keep running, and download what a new manifest commit asks for: rows never "
        "attempted, anonymously, capped by --limit per run and run after run until none are "
        "left or a run gets no further, each song rendered and a "
        "Navidrome scan asked for as it lands. Pauses on the first refusal from YouTube, "
        "writing cache/acquire/paused.json under the home; no run starts, across restarts "
        "too, and no --download either, until the owner runs --resume",
    )
    parser.add_argument(
        "--resume",
        action="store_true",
        help="lift the pause a refusal left, saying why it was there and recording it in "
        "cache/acquire/resumes.jsonl; a running watch starts its owed run at its next look. "
        "Refuses a pause younger than 6 hours without --force. The owner's judgement that "
        "the block has passed, so never put it in a cron job or an entrypoint",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="--resume: lift a pause younger than 6 hours",
    )
    parser.add_argument(
        "--interval",
        type=float,
        default=DEFAULT_WATCH_INTERVAL,
        metavar="SECONDS",
        help=f"--watch: how often the checkout is looked at (default: {DEFAULT_WATCH_INTERVAL:g})",
    )
    parser.add_argument(
        "--settle",
        type=float,
        default=DEFAULT_WATCH_SETTLE,
        metavar="SECONDS",
        help=f"--watch: how long the manifests must stay still before a run starts "
        f"(default: {DEFAULT_WATCH_SETTLE:g})",
    )


def fingerprinter(process: Runner, args: argparse.Namespace) -> Runner | None:
    """The process runner fpcalc will be driven through, or ``None``.

    Fingerprinting is how the library answers "do I already have this audio"
    when the metadata says two different things about one recording. It is not
    how a track is identified, so a machine without fpcalc runs degraded rather
    than wrong: key dedupe still applies and the run still completes.
    """
    from deadwax.library import fingerprint

    if args.no_fingerprint:
        return None
    if not fingerprint.available(process):
        logger.warning(
            "%s is not installed, so a re-upload under a different name cannot be "
            "recognised as a duplicate. Install it with 'apt install libchromaprint-tools'. "
            "Identity and key-based skipping are unaffected.",
            fingerprint.EXECUTABLE,
        )
        return None
    return process


def js_runtime() -> str | None:
    """The deno binary for yt-dlp's direct downloads, or ``None`` with a warning.

    Allowed to be missing, as fpcalc is, because refusing to start would be worse
    than trying. It is not a cosmetic degradation, though, and says so.
    """
    from deadwax.acquire import ytdlp

    found = ytdlp.find_js_runtime()
    if found is None:
        logger.warning(
            "no %s for yt-dlp, so a track fetched by its own video id goes through the "
            "one deprecated client that needs no JavaScript and carries no proof-of-origin "
            "token, which is the request YouTube refuses first. Run 'spotdl "
            "--download-deno', or put %s on PATH.",
            ytdlp.JS_RUNTIME,
            ytdlp.JS_RUNTIME,
        )
    return found


def report_forecast(forecast: Forecast, *, download: bool) -> None:
    """Say what rate this run will work at, and which manifests make it so (#23).

    Before the first request, because the time to learn that a new playlist
    changed what goes out is not five hours later from a refusal. A dry run
    says it too, for the same reason and at no cost: the forecast asks nobody
    anything, and a dry run is where a row that is now going to be searched
    for on its metadata alone (#30) should first be noticed.
    """
    from deadwax.acquire.pacing import SECONDS_BETWEEN_VIDEO_FETCHES

    if forecast.banned:
        logger.info(
            "%d recording(s) the manifests name are banned in banned.csv, deleted from the "
            "phone, and are not fetched",
            forecast.banned,
        )
    if forecast.fetches == 0:
        return
    per_minute = 60 / SECONDS_BETWEEN_VIDEO_FETCHES
    # A row searched for on its metadata has a search *and* a thumbnail beside
    # its fetch; every other route has one or the other.
    beside_each = 3 if sum(forecast.by_metadata.values()) else 2
    first = (
        f", {forecast.requested} of them requested from the phone and fetched first"
        if forecast.requested
        else ""
    )
    logger.info(
        "%s may fetch %d track(s)%s: %d found by a search first (%s), %d naming no source and "
        "searched for on their own metadata (%s), and %d by a video id already on file (%s). "
        "Video fetches are held to %.1f a minute whatever the mix, and with the search, the "
        "thumbnail or both beside each one that is up to about %g requests a minute. Expect "
        "at least %.0f minutes of work.",
        "this run" if download else "a --download run",
        forecast.fetches,
        first,
        sum(forecast.searched.values()),
        _mix(forecast.searched),
        sum(forecast.by_metadata.values()),
        _mix(forecast.by_metadata),
        sum(forecast.direct.values()),
        _mix(forecast.direct),
        per_minute,
        beside_each * per_minute,
        forecast.fetches * SECONDS_BETWEEN_VIDEO_FETCHES / 60,
    )


def _mix(counts: Mapping[str, int]) -> str:
    """The manifests behind one route, largest first."""
    ranked = sorted(counts.items(), key=lambda item: (-item[1], item[0]))
    named = ", ".join(f"{stem} {count}" for stem, count in ranked[:MIX_NAMED])
    others = len(ranked) - MIX_NAMED
    if others > 0:
        return f"{named} and {others} more"
    return named or "none"


def report_selection(paths: list[Path], missing: list[str], args: argparse.Namespace) -> None:
    """Say what this run covers before it costs anything.

    A selection that quietly matched less than intended is the failure worth
    catching here: it looks exactly like a finished download of a shorter
    library.
    """
    from deadwax.snapshot import manifest

    if missing:
        logger.warning(
            "%d name(s) in %s match no manifest and were skipped: %s",
            len(missing),
            args.selection,
            ", ".join(missing),
        )
    if args.take_everything or not args.selection.is_file():
        return
    tracks = 0
    for path in paths:
        try:
            tracks += len(manifest.read(path).tracks)
        except manifest.ManifestError:
            # Counting is a courtesy; the run reports an unreadable manifest
            # properly when it reaches it.
            continue
    logger.info(
        "%s selects %d playlist(s), %d track rows: %s",
        args.selection,
        len(paths),
        tracks,
        ", ".join(path.stem for path in paths),
    )


def run(args: argparse.Namespace) -> int:
    """Execute the subcommand, returning a process exit code."""
    from deadwax.acquire import pacing

    if args.limit < 0:
        # Silently reading a typo as "no cap" would fail in the one direction
        # that costs something.
        logger.error("--limit cannot be negative; 0 means no cap, any other number is the cap")
        return EXIT_FAILURE
    modes = ("artwork", "check_versions", "replace_versions")
    if sum(bool(getattr(args, mode)) for mode in modes) > 1:
        logger.error("--artwork, --check-versions and --replace-versions are separate runs")
        return EXIT_FAILURE
    if args.resume or args.force:
        from deadwax.acquire import resume_cli

        return resume_cli.run(args)
    try:
        args.library = home.library_root(args.library, args.env_file)
    except home.MissingSettingError as exc:
        logger.error("%s", exc)
        return EXIT_FAILURE
    if args.download and not args.watch:
        from deadwax.acquire import resume_cli

        # The pause guards the address, not one process: a run by hand asks nothing either.
        if resume_cli.refuse_while_paused():
            return EXIT_FAILURE
    if args.watch:
        from deadwax.acquire import watch

        return watch.run(args)
    paths = manifest_paths(args)
    if paths is None or not bans_readable(args.banned):
        return EXIT_FAILURE
    if not args.download:
        return _dispatch(args, paths)
    try:
        # Every run that may talk to YouTube, whatever it is for (#51).
        with pacing.one_client(args.library):
            return _dispatch(args, paths)
    except pacing.ClientBusy as exc:
        logger.error("%s", exc)
        return EXIT_FAILURE


def bans_readable(path: Path) -> bool:
    """Whether ``banned.csv`` reads. A malformed one stops the run before it asks anybody."""
    from deadwax.library import banned

    try:
        banned.load(path)
    except banned.BannedError as exc:
        logger.error("%s. Nothing was fetched: a ban that cannot be read is no ban.", exc)
        return False
    return True


def manifest_paths(args: argparse.Namespace) -> list[Path] | None:
    """The manifests this run covers, or ``None`` having said why there are none."""
    from deadwax.acquire import selection

    paths = args.manifests or sorted(args.manifest_dir.glob("*.json"))
    if not paths:
        logger.error(
            "no manifests in %s. Run 'deadwax snapshot' first, or name a manifest.",
            args.manifest_dir,
        )
        return None
    if args.manifests:
        # Manifests named on the command line are already a selection, and a
        # more specific one than the file.
        return paths
    try:
        paths, unmatched_names = selection.apply(
            paths, args.selection, take_everything=args.take_everything
        )
    except selection.SelectionError as exc:
        logger.error("%s", exc)
        return None
    report_selection(paths, unmatched_names, args)
    return paths


def _dispatch(args: argparse.Namespace, paths: list[Path]) -> int:
    from deadwax.acquire import versions_cli

    if args.artwork:
        # Before the cookie jar and the overrides file: an artwork run reads
        # neither, makes no audio request, and must stay runnable when the
        # audio path is entirely blocked.
        return run_artwork(args, paths)
    if args.check_versions:
        return versions_cli.run_check(args, paths)
    if args.replace_versions:
        return versions_cli.run_replace(args, paths)
    from deadwax.acquire import runner

    acquisition = build_acquisition(args)
    # From the whole manifest directory, not from ``paths``: a request made into
    # a playlist the selection leaves out is still somebody waiting (#53).
    requested = runner.requested_rows(args.manifest_dir)
    report_forecast(acquisition.forecast(paths, requested), download=args.download)
    summary = acquisition.run(paths, requested)
    if args.download:
        save_report(summary, args.unmatched)
    return report(summary, download=args.download, unmatched_path=args.unmatched)


def build_acquisition(
    args: argparse.Namespace,
    *,
    anonymous: bool = False,
    pacer: Pacer | None = None,
    landed: Callable[[runner.Outcome, Mapping[str, Path]], str | None] | None = None,
    artwork: bool = True,
    held: Callable[[], str | None] | None = None,
) -> runner.Acquisition:
    """The run's one :class:`~deadwax.acquire.runner.Acquisition`, from its arguments.

    ``anonymous`` offers YouTube no cookie jar whatever is configured, and
    ``pacer`` is one the caller keeps across runs; ``landed`` is the runner's.
    ``artwork=False`` leaves a directly-fetched file's thumbnail to ``landed``,
    and ``held`` is asked before each track whether the run must stop owing it.
    """
    from deadwax.acquire import overrides, thumbnails
    from deadwax.acquire.processes import Subprocess
    from deadwax.acquire.runner import Acquisition
    from deadwax.acquire.spotdl import Downloader
    from deadwax.acquire.ytdlp import AudioDownloader, Searcher
    from deadwax.library import banned, layout

    cookies = None if anonymous else cookie_file(args)
    # Before anything else: an id somebody wrote into the report by hand is
    # filed where a regenerated report cannot take it away again.
    pinned = overrides.file_annotations(args.unmatched, args.overrides)
    # Read before the report is rewritten: it is the only thing a run reads back
    # out of its own output, and only to avoid re-fetching an id already gone.
    gone = overrides.gone_ids(args.unmatched)
    age_gated = overrides.age_gated_ids(args.unmatched)
    no_match = overrides.no_match_reasons(args.unmatched)
    if args.retry_unmatched and no_match:
        logger.info(
            "--retry-unmatched: searching again for %d track(s) an earlier run did not find",
            len(no_match),
        )
    process = Subprocess()
    return Acquisition(
        library_root=args.library,
        searcher=Searcher(process, cookie_file=cookies),
        downloader=Downloader(
            process,
            output_template=layout.output_template(args.library),
            cookie_file=cookies,
        ),
        # The second download path, for a track with no Spotify record to tag
        # from. Its output template is per track rather than per run, so it is
        # not given one here.
        audio=AudioDownloader(process, cookie_file=cookies, js_runtime=js_runtime()),
        pinned=pinned,
        gone=gone,
        age_gated=age_gated,
        no_match=no_match,
        retry_unmatched=args.retry_unmatched,
        # What decides whether a recorded age-gated id is skipped or asked for
        # again. Read from the jar this run resolved, not from the flag, so a
        # --cookie-file pointing at a file that is not there counts as no jar.
        cookies_configured=cookies is not None,
        limit=args.limit,
        download=args.download,
        fingerprinter=fingerprinter(process, args),
        fingerprint_cache=args.fingerprint_cache,
        # Directly-fetched tracks get the video's thumbnail on the way past.
        # A failure here never costs the audio; see runner._embed_artwork.
        artwork=thumbnails.Fetcher() if artwork else None,
        banned=banned.load(args.banned).keys,
        pacer=pacer,
        landed=landed,
        held=held,
    )


def run_artwork(args: argparse.Namespace, paths: list[Path]) -> int:
    """Fill in cover art for tracks that were never given any.

    A separate entry rather than a mode of the audio run: the two want the same
    manifests and the same library but nothing else, and keeping them apart is
    what lets artwork be fetched on a day the audio path is blocked.
    """
    from deadwax.acquire import artwork, overrides, thumbnails

    # Read here for the same two reasons the audio path reads it: a hand-written
    # id is most easily lost on the run straight after somebody wrote it, and an
    # override outranks the manifest, so it is also the id whose thumbnail this
    # run should be fetching.
    pinned = overrides.file_annotations(args.unmatched, args.overrides)
    backfill = artwork.Backfill(
        library_root=args.library,
        fetcher=thumbnails.Fetcher(),
        limit=args.limit,
        pinned=pinned,
        write=args.download,
    )
    return artwork_report(backfill.run(paths), write=args.download)


def artwork_report(summary: ArtworkSummary, *, write: bool) -> int:
    """Log what the artwork run found and changed. Returns the exit code."""
    from deadwax.acquire.artwork import Status

    counted = {status: len(summary.of(status)) for status in Status}
    logger.info(
        "%d track(s) considered: %d %s, %d already had art, %d have no thumbnail, "
        "%d not in the library yet, %d left for the next run",
        summary.considered,
        counted[Status.FILLED] if write else counted[Status.PLANNED],
        "filled in" if write else "would be filled in",
        counted[Status.PRESENT],
        counted[Status.ABSENT],
        counted[Status.UNHELD],
        counted[Status.CAPPED],
    )
    for path, reason in summary.failed_manifests:
        logger.error("%s could not be read: %s", path, reason)
    failures = summary.of(Status.FAILED)
    if failures:
        logger.warning(
            "%d track(s) could not be given art:\n%s",
            len(failures),
            "\n".join(f"  {outcome.describe()}" for outcome in failures),
        )
    if summary.stopped is not None:
        logger.error(
            "the run stopped early: %s. Everything embedded before this is on disk and will "
            "not be fetched again. Leave it a while and run it again; artwork is resumable "
            "precisely because a file that already has a picture is skipped.",
            summary.stopped,
        )
        return EXIT_FAILURE
    if not write:
        logger.info(
            "read-only: nothing was fetched or modified. Pass --download to fill in the "
            "%d track(s) above.",
            counted[Status.PLANNED],
        )
    return EXIT_FAILURE if failures else EXIT_OK


def cookie_file(args: argparse.Namespace) -> str | None:
    """The cookie jar to hand both tools, or ``None`` with a warning.

    A run without a jar is anonymous, which is the default: a jar is optional
    and the user's own choice. The warning only says which way the run went.
    """
    configured = args.cookie_file or home.setting_path(
        COOKIES_VARIABLE, home.settings(args.env_file)
    )
    if configured is None:
        logger.warning(
            # Worded around the phrase acquire-loop.sh greps for: it reads the
            # whole transcript, and a warning about what *might* happen would be
            # counted as a refusal that did. See deadwax.acquire.pacing.
            "no cookie jar configured (${%s} in %s); the run goes on anonymously. A "
            "cookie jar is optional, and your own choice and responsibility.",
            COOKIES_VARIABLE,
            args.env_file,
        )
        return None
    if not configured.is_file():
        logger.warning("cookie jar %s does not exist; continuing without cookies", configured)
        return None
    return str(configured)


def from_environment(env_file: Path, variable: str) -> str | None:
    """``variable`` from the env file, else the environment; None when empty."""
    return home.settings(env_file).get(variable) or None


def save_report(summary: Summary, path: Path) -> None:
    """Rewrite ``unmatched.csv``: this run's verdicts, plus everything it never reached.

    Only a real run writes it. A dry run evaluates no candidates, so a report
    written from one would say every track is fine — and would take the hand
    annotations waiting in the file with it.
    """
    from deadwax.acquire import overrides, runner

    carried = overrides.keep_annotations(runner.unmatched_rows(summary), path)
    carried = overrides.keep_gone_ids(carried, path)
    carried = overrides.keep_age_gated(carried, path)
    rows = [*carried, *overrides.carried_over(path, summary.evaluated)]
    if not rows and not path.exists():
        return
    overrides.save_unmatched(path, rows)


def report(summary: Summary, *, download: bool, unmatched_path: Path) -> int:
    """Log what the run did and did not do. Returns the exit code."""
    from deadwax.acquire.runner import Status

    counted = {status: len(summary.of(status)) for status in Status}
    logger.info(
        "%d acquired, %d already in the library, %d unmatched, %d left for the next run",
        counted[Status.ACQUIRED],
        counted[Status.PRESENT],
        counted[Status.UNMATCHED],
        counted[Status.DEFERRED],
    )
    if counted[Status.BANNED]:
        banned = {outcome.key for outcome in summary.of(Status.BANNED)}
        logger.info("%d banned recording(s) were not fetched", len(banned))
    if not download:
        # Once per recording, as the forecast counts it: a track in three
        # playlists is one fetch, and the other two find it present.
        planned = {outcome.key for outcome in summary.of(Status.PLANNED)}
        logger.info(
            "dry run: %d track(s) would be fetched and nothing was asked of YouTube. "
            "Pass --download to fetch them.",
            len(planned),
        )
    for path, reason in summary.failed:
        logger.error("%s: %s", path, reason)
    _report_duplicates(summary)
    _report_unmatched(summary, unmatched_path, download=download)
    if summary.stopped is not None:
        logger.error("the run stopped early: %s", summary.stopped)
    return EXIT_FAILURE if summary.stopped is not None or summary.failed else EXIT_OK


def _report_duplicates(summary: Summary) -> None:
    """Say which tracks turned out to be audio the library already held.

    Reported rather than acted on. Two ISRCs for one recording is routine and
    the right outcome is to keep both; a *wrong* match producing the same audio
    under a second identity is not, and only a person can tell which this is.
    """
    duplicated = summary.duplicated
    if not duplicated:
        return
    logger.warning(
        "%d track(s) are audio the library already holds under another key. Both are "
        "filed, because a key with no file is fetched again on every run. Two ISRCs for "
        "one recording is normal; the same audio under two different titles usually "
        "means one of them matched the wrong video:\n%s",
        len(duplicated),
        "\n".join(
            f"  {outcome.track.describe()} — already held as {outcome.duplicate_of}"
            for outcome in duplicated
        ),
    )


def _report_unmatched(summary: Summary, path: Path, *, download: bool) -> None:
    unmatched = summary.unmatched
    if not unmatched:
        return
    logger.warning(
        "%d track(s) could not be acquired:\n%s",
        len(unmatched),
        "\n".join(f"  {outcome.track.describe()} — {outcome.reason}" for outcome in unmatched),
    )
    if not download:
        return
    if any(outcome.key is None for outcome in unmatched):
        # The report is keyed by the recording, so a row with nothing to
        # identify it by -- no ISRC, no title, no artist -- is the one failure
        # it cannot hold.
        logger.warning(
            "some of them have no ISRC, title or artist and so have no row in %s; they need "
            "identifying in the manifest, not a YouTube id",
            path,
        )
    logger.warning(
        "they are listed in %s. Put a YouTube id or watch link in the youtube_id column of "
        "a row and the next run will use it without searching.",
        path,
    )


COMMAND = Command(
    name="acquire",
    help="fetch audio for a manifest's recordings",
    configure=configure,
    run=run,
    features=lambda _: frozenset({"download"}),
)
