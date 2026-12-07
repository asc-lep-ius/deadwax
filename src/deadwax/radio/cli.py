"""CLI wiring for the ``radio`` module.

Module imports stay inside :func:`run`: the shell imports every ``cli.py``
eagerly to build ``--help``.
"""

from __future__ import annotations

import logging
import re
import sys
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING

from deadwax import home
from deadwax.command import EXIT_FAILURE, EXIT_OK, Command

if TYPE_CHECKING:
    import argparse
    import threading
    from collections.abc import Collection, Mapping, Sequence

    from deadwax.library.recordings import Credits
    from deadwax.radio.picks import Build, Catalogue, Pick
    from deadwax.radio.push import Pushed, Wanted
    from deadwax.radio.rediscover import Turn
    from deadwax.radio.vibes import Names, Slot, Vibe, Vibes
    from deadwax.resolve.cache import Cache
    from deadwax.sync.listening import Play
    from deadwax.sync.subsonic import Credentials

#: Where ``sync --watch`` keeps the plays it hears, under the home.
PLAYS = f"{home.SYNC_STATE}/plays/listening.json"

#: The ``deadwax.toml`` switch the command needs.
FEATURE = "radio"

#: What every "no vibe can be named" for want of genres ends with.
RESOLVE_FIRST = "Run 'deadwax resolve --genres' first."

#: What every refused build ends with.
LEFT_AS_THEY_WERE = "Nothing was changed on the server: every radio playlist was left as it was."

#: The hour a radio day starts at, local time: a build before it belongs to
#: the day before.
HOUR_VARIABLE = "RADIO_HOUR"
DEFAULT_HOUR = 5

#: Whether the owner's radio playlists are public, each named with the owner's
#: login as a suffix (#282): ``yes`` or ``no``, and nothing else; unset is ``no``.
PUBLIC_VARIABLE = "RADIO_PUBLIC"
PUBLIC_VALUES = {"yes": True, "no": False}

logger = logging.getLogger(__name__)


def configure(parser: argparse.ArgumentParser) -> None:
    """Declare this subcommand's arguments."""
    parser.add_argument(
        "--manifest-dir",
        type=Path,
        default=home.path(home.MANIFESTS),
        metavar="DIR",
        help="where the live manifests are read from (default: %(default)s)",
    )
    parser.add_argument(
        "--library",
        type=Path,
        metavar="DIR",
        help="the library the songs are picked from, read and never written "
        f"(default: ${home.LIBRARY_ROOT_VARIABLE} from {home.env_file()} or the environment)",
    )
    parser.add_argument(
        "--cache",
        type=Path,
        default=home.path(home.MB_CACHE),
        metavar="FILE",
        help="the genre cache 'deadwax resolve --genres' fills, read and never written "
        "(default: %(default)s)",
    )
    parser.add_argument(
        "--plays",
        type=Path,
        default=home.path(PLAYS),
        metavar="FILE",
        help="the record of plays 'deadwax sync --watch' keeps, read and never written "
        "(default: %(default)s)",
    )
    parser.add_argument(
        "--banned",
        type=Path,
        default=home.path(home.BANNED),
        metavar="FILE",
        help="the recordings deleted from the phone, whose plays count for nothing "
        "(default: %(default)s)",
    )
    build = parser.add_mutually_exclusive_group()
    build.add_argument(
        "--once",
        action="store_true",
        help="build the radio playlists in Navidrome, each slot's found by the marker in its "
        f"comment; without it nothing is asked or written (needs ${HOUR_VARIABLE}, default "
        f"{DEFAULT_HOUR}, and the Navidrome settings in {home.env_file()} or the environment)",
    )
    build.add_argument(
        "--watch",
        action="store_true",
        help="stay up and build as --once does once a radio day: at start when the day has "
        f"no build, then each day at ${HOUR_VARIABLE} local time, trying a build that did "
        "not finish again every 30 minutes, until a stop signal",
    )
    parser.add_argument(
        "--state",
        type=Path,
        default=home.path(home.RADIO_STATE),
        metavar="FILE",
        help="each slot's playlist ID, written by --once and --watch alone (default: %(default)s)",
    )


class Refused(Exception):
    """A setting --once needs is missing or wrong; nothing was asked."""


def radio_hour(values: dict[str, str]) -> int:
    """``RADIO_HOUR``, a whole hour from 0 to 23; empty or unset is the default.

    :raises Refused: it is anything else.
    """
    raw = values.get(HOUR_VARIABLE, "").strip()
    if not raw:
        return DEFAULT_HOUR
    # ASCII digits only: str.isdecimal() would take "٣" for 3.
    if re.fullmatch(r"[0-9]{1,2}", raw) is None or int(raw) > 23:
        raise Refused(f"{HOUR_VARIABLE}={raw!r} is not an hour from 0 to 23")
    return int(raw)


def radio_public(values: Mapping[str, str], env_file: Path | None = None) -> bool:
    """``RADIO_PUBLIC``: ``yes`` or ``no``, exactly; empty or unset is ``no``.

    :raises Refused: it is anything else, such as ``true``, ``1`` or ``Yes``,
        which would otherwise be read as one or the other by a guess.
    """
    raw = values.get(PUBLIC_VARIABLE, "").strip()
    if not raw:
        return False
    if raw not in PUBLIC_VALUES:
        raise Refused(
            f"{PUBLIC_VARIABLE}={raw!r} is neither yes nor no: set it to yes or no, "
            f"in lower case, in {env_file or home.env_file()} or the environment"
        )
    return PUBLIC_VALUES[raw]


def said_public(public: bool, owner: str) -> str:
    """What a build applies to the radio playlists it keeps, logged at start and at each build.

    Of the kept lists only: a duplicate a build leaves untouched is named on its own.
    """
    from deadwax.radio.push import shown_name

    if public:
        return (
            f"{PUBLIC_VARIABLE}=yes: the radio playlists a build keeps are made public, each "
            f"named like {shown_name('radio-rediscover', owner, public=True)!r}, so every "
            f"account on the server can see and play them. Set {PUBLIC_VARIABLE}=no to stop."
        )
    return (
        f"{PUBLIC_VARIABLE}=no: the radio playlists a build keeps are made not public, "
        f"with their plain names, so only {owner} sees them."
    )


def radio_day(moment: datetime, hour: int) -> date:
    """The radio day ``moment`` belongs to: its date, less ``hour`` hours.

    So with the hour at 5, a build at 02:00 belongs to the day before.
    """
    return (moment - timedelta(hours=hour)).date()


def clock() -> datetime:
    """Now, in the process's local time zone."""
    return datetime.now()


def checked() -> Credentials:
    """Every setting --once needs, before any request.

    :raises Refused: one is missing or wrong, named.
    """
    from deadwax.sync.subsonic import NavidromeError, load_credentials

    env_file = home.env_file()
    radio_hour(home.settings(env_file))
    radio_public(home.settings(env_file))
    try:
        return load_credentials(env_file)
    except NavidromeError as exc:
        raise Refused(f"{exc} The radio playlists are built in Navidrome.") from exc


def run(args: argparse.Namespace) -> int:
    """Print the vibes of recent listening and their songs, returning a process exit code."""
    try:
        library = home.library_root(args.library, home.env_file())
    except home.MissingSettingError as exc:
        logger.error("%s. The songs are picked from the library.", exc)
        return EXIT_FAILURE
    if not (args.once or args.watch):
        return worked_out(args, library, None)
    try:
        credentials = checked()
        settings = home.settings(home.env_file())
        hour = radio_hour(settings)
        public = radio_public(settings)
    except Refused as exc:
        logger.error("%s. Nothing was asked or built.", exc)
        return EXIT_FAILURE
    if args.watch:
        from deadwax.radio import watch

        logger.info("%s", said_public(public, credentials.user))
        return watch.watch(
            lambda stop: once(args, library, credentials, hour, watched=True, stop=stop),
            args.state,
            hour,
        )
    return once(args, library, credentials, hour)


def once(
    args: argparse.Namespace,
    library: Path,
    credentials: Credentials,
    hour: int,
    *,
    watched: bool = False,
    stop: threading.Event | None = None,
) -> int:
    """One build under the build lock, its radio day by ``hour``, returning an exit code.

    ``watched``: the watch's build, after which a radio day with nothing to go
    by is written as built, with no keys, so the watch does not try it again (#261).
    It logs one line per slot and prints no song (#262). ``stop``: set by a stop
    signal, which ends the build once the slot in hand is pushed, its day unfinished.
    """
    from deadwax.radio import state

    try:
        # Read afresh at each build, so a watch takes a change without a restart.
        public = radio_public(home.settings(home.env_file()))
    except Refused as exc:
        logger.error("%s. This build asked nothing and built nothing. %s", exc, LEFT_AS_THEY_WERE)
        return EXIT_FAILURE
    logger.info("%s", said_public(public, credentials.user))
    try:
        with state.building(args.state):
            # One reading of the clock dates the push and the settle alike: two,
            # either side of the hour, would settle a day the push never wrote.
            today = radio_day(clock(), hour)
            code = worked_out(
                args, library, credentials, today, watched=watched, stop=stop, public=public
            )
            if watched and code == EXIT_OK and not (stop is not None and stop.is_set()):
                return settled(args.state, today)
            return code
    except state.Busy as exc:
        logger.error("%s. This one asked nothing and built nothing.", exc)
        return EXIT_FAILURE
    except state.Unlockable as exc:
        logger.error("The radio build failed: %s. %s", exc, LEFT_AS_THEY_WERE)
        return EXIT_FAILURE


def settled(state_path: Path, today: date) -> int:
    """Count ``today`` as built: a build that ended well and pushed nothing finished no entry.

    A day that already has a finished build keeps it, keys and all.
    """
    from deadwax.radio import state

    try:
        kept = state.load(state_path)
        if not any(day.day == today and day.finished for day in kept.days):
            state.save(state_path, kept.began(today).finished())
    except (state.StateError, OSError) as exc:
        logger.error("The radio day %s could not be counted as built: %s", today, exc)
        return EXIT_FAILURE
    return EXIT_OK


def worked_out(
    args: argparse.Namespace,
    library: Path,
    credentials: Credentials | None,
    today: date | None = None,
    *,
    watched: bool = False,
    stop: threading.Event | None = None,
    public: bool = False,
) -> int:
    """Work out the vibes and their lists, print them, and build them under ``--once``.

    ``today`` is the radio day a build is dated by; the dry run reads ``RADIO_HOUR`` here.
    A ``watched`` build prints no list: its songs' titles and artists stay out of the log.
    ``public`` is ``RADIO_PUBLIC``, applied even by a build with nothing to go by.
    """
    from deadwax.library import banned, layout
    from deadwax.radio import vibes
    from deadwax.radio.state import StateError
    from deadwax.resolve.cache import Cache, CacheError
    from deadwax.sync import listening

    def nothing(text: str) -> int:
        if credentials is None:
            say(text)
            return EXIT_OK
        return nothing_to_go_by_switched(args, credentials, text, public=public)

    try:
        bans = banned.load(args.banned)
    except banned.BannedError as exc:
        logger.error("%s. No vibe was worked out: a ban that cannot be read is no ban.", exc)
        return EXIT_FAILURE
    try:
        plays = listening.read(args.plays).plays
    except listening.Unreadable as exc:
        if isinstance(exc.__cause__, FileNotFoundError):
            return nothing(
                f"No listening to go by: there is no record of plays at {args.plays} yet."
            )
        logger.error("%s; it was left as it is", exc)
        return EXIT_FAILURE
    if not plays:
        return nothing(
            f"No listening to go by: the record of plays at {args.plays} holds no plays."
        )
    if not args.cache.is_file():
        # Never opened, so never created: a dry run leaves the home as it found it.
        return nothing(
            f"No vibe can be named: there is no genre cache at {args.cache}. {RESOLVE_FIRST}"
        )
    try:
        with Cache.open_read_only(args.cache) as cache:
            if not cache.holds_genre_tables():
                return nothing(
                    f"No vibe can be named: the genre cache at {args.cache} holds no genre "
                    f"names yet. {RESOLVE_FIRST}"
                )
            index = song_credits(args.manifest_dir)
            names = song_names(index, cache)
    except CacheError as exc:
        logger.error("%s", exc)
        return EXIT_FAILURE
    kept = vibes.heard(plays, names, bans.keys)
    found = vibes.find(kept, names)
    if not found.named:
        return nothing(report(found, kept, [], index))
    try:
        today, builds = past_builds(args.state, today)
    except (Refused, StateError) as exc:
        logger.error("%s. Nothing was asked or built.", exc)
        return EXIT_FAILURE
    held = layout.index(library)
    catalogue = catalogued(names, index, held, bans.keys, kept, found.newest)
    lists = listed(found, catalogue, builds)
    if not watched:
        say(report(found, kept, lists, index))
    if credentials is None:
        return EXIT_OK
    if not held:
        # A missing mount reads as an empty library, which would empty every slot.
        logger.error(
            "The radio build failed: the library at %s holds no songs. %s",
            library,
            LEFT_AS_THEY_WERE,
        )
        return EXIT_FAILURE
    return pushed(
        args,
        credentials,
        lists,
        index,
        found.newest,
        today,
        watched=watched,
        stop=stop,
        public=public,
    )


def past_builds(state_path: Path, today: date | None = None) -> tuple[date, tuple[Build, ...]]:
    """This radio day, and the builds of the days before it the state keeps.

    The dry run reads them too, so that it prints the lists ``--once`` would push.
    ``today`` None is worked out from ``RADIO_HOUR`` and the clock; a build passes its own.

    :raises Refused: ``RADIO_HOUR`` is not an hour.
    :raises StateError: the state cannot be read.
    """
    from deadwax.radio import state

    if today is None:
        today = radio_day(clock(), radio_hour(home.settings(home.env_file())))
    return today, state.load(state_path).builds(today)


def nothing_to_go_by_switched(
    args: argparse.Namespace, credentials: Credentials, text: str, *, public: bool
) -> int:
    """Say why there is nothing to build from, and apply ``RADIO_PUBLIC`` to the kept lists.

    Slots are emptied only by a build that named a vibe: plays that name none
    say nothing about what the radio should hold, so the last build's lists
    stand, songs and all. Whether they are public is the owner's switch, not
    the plays', so it is applied to the marked playlists the state names (#282);
    with none named, as on a new install, the server is never asked.
    """
    from deadwax.radio import push, state
    from deadwax.snapshot.transport import UrllibTransport
    from deadwax.sync.subsonic import NavidromeError, Subsonic

    say(text)
    try:
        kept = state.load(args.state).playlists
        changed = push.switched(Subsonic(credentials, UrllibTransport()), kept, public=public)
    except (NavidromeError, state.StateError, OSError) as exc:
        logger.error(
            "The radio build could not make its playlists %s: %s",
            "public" if public else "not public",
            exc,
        )
        return EXIT_FAILURE
    if not changed:
        say(LEFT_AS_THEY_WERE)
        return EXIT_OK
    say(f"Every radio playlist's songs were left as they were; {PUBLIC_VARIABLE} changed these:")
    for playlist in changed:
        made = "made public" if playlist.public else "made not public"
        say(f"  {playlist.was}: {made}, named {playlist.name}.")
    return EXIT_OK


def pushed(
    args: argparse.Namespace,
    credentials: Credentials,
    lists: Sequence[Listed],
    index: Credits,
    newest: int,
    today: date,
    *,
    watched: bool = False,
    stop: threading.Event | None = None,
    public: bool = False,
) -> int:
    """Build every made list's playlist in Navidrome, in ``today``'s entry, saying what each is.

    One line per slot, printed, or under the watch logged; a stop ends it between slots.
    """
    from deadwax.radio import push, state
    from deadwax.snapshot.transport import UrllibTransport
    from deadwax.sync.identify import Catalogue
    from deadwax.sync.subsonic import NativePaths, NavidromeError, Subsonic

    wanted = [listing.wanted for listing in lists]
    transport = UrllibTransport()
    # Not handed what it hears: the plays record is the sync's to write, never radio's.
    server = Subsonic(credentials, transport)
    try:
        songs = Catalogue(
            server.songs(),
            by_mbid=push.by_mbid(index),
            native=NativePaths(credentials, transport),
        )
        built = push.build(
            server,
            songs,
            wanted,
            newest=datetime.fromtimestamp(newest).date(),
            day=today,
            state_path=args.state,
            stop=stop,
            public=public,
        )
    except push.Stopped as exc:
        told(exc.done, lists, watched)
        logger.info(
            "The radio build stopped after %d of its %d slots: the rest were left as they "
            "were, and the radio day %s is not counted as built.",
            len(exc.done),
            len(lists),
            today.isoformat(),
        )
        return EXIT_OK
    except push.Refused as exc:
        logger.error("The radio build failed: %s. %s", exc, LEFT_AS_THEY_WERE)
        return EXIT_FAILURE
    except (NavidromeError, state.StateError, OSError) as exc:
        logger.error("The radio build failed: %s", exc)
        return EXIT_FAILURE
    told(built, lists, watched)
    return EXIT_OK


def told(built: Sequence[Pushed], lists: Sequence[Listed], watched: bool) -> None:
    """One line for each slot ``built`` holds: printed, or logged under the watch."""
    for playlist, listing in zip(built, lists, strict=False):
        line = built_line(playlist, listing)
        if watched:
            logger.info("%s", line)
        else:
            say(line)


def built_line(playlist: Pushed, listing: Listed) -> str:
    """What a build says of one slot, naming the keys the server lists no song for.

    Its name and counts alone: never a song's title, artist or key (#262).
    """
    from deadwax.radio.picks import MIN_SIZE

    if playlist.done in ("created", "refilled"):
        tail = (
            f", {playlist.dropped} the server lists no song for left out"
            if playlist.dropped
            else ""
        )
        return (
            f"{playlist.name}: {playlist.done} in Navidrome with {playlist.songs} songs{tail}. "
            f"{pooled(playlist, listing)}."
        )
    asked = len(listing.songs)
    if listing.slot is not None and listing.slot.vibe is None:
        why = "no vibe fills it"
    elif playlist.dropped:
        why = (
            f"the server lists only {asked - playlist.dropped} of its {asked} songs, "
            f"{playlist.dropped} left out, and a playlist needs at least {MIN_SIZE}"
        )
    else:
        why = f"{qualifying(asked)}, and a playlist needs at least {MIN_SIZE}"
    if playlist.done == "deleted":
        return f"{playlist.name}: deleted in Navidrome, the {playlist.slot} slot is empty: {why}."
    if playlist.done == "left":
        return (
            f"{playlist.name} ({playlist.playlist_id}): left on the server, unmarked, and no "
            f"longer the {playlist.slot} slot's, which is empty: {why}. "
            "Delete it in Navidrome if you do not want it."
        )
    return f"The {playlist.slot} slot is empty: {why}."


def pooled(playlist: Pushed, listing: Listed) -> str:
    """How many of the songs ``playlist`` was given came from each pool."""
    from collections import Counter

    from deadwax.radio.picks import Pick, Pool

    given = set(playlist.keys)
    if listing.slot is None:
        return f"From each named vibe in turn: {len(given)} unplayed"
    counts = Counter(
        pick.pool for pick in listing.songs if isinstance(pick, Pick) and pick.key in given
    )
    return "From each pool: " + ", ".join(f"{counts[pool]} {pool.value}" for pool in Pool)


def song_credits(manifest_dir: Path) -> Credits:
    """Every song the live manifests name, with its credits."""
    from deadwax.library.recordings import credits

    return credits(sorted(manifest_dir.glob("*.json")))


def song_names(index: Credits, cache: Cache) -> Names:
    """Every genre name of every song in ``index``.

    :raises CacheError: the cache could not be read.
    """
    from deadwax.resolve.genres import ArtistSongs, every_name

    others = ArtistSongs(index)
    return {
        key: every_name(cache, song.recording_mbid, song.isrc, others=others, key=key)
        for key, song in index.songs.items()
    }


def catalogued(
    names: Names,
    index: Credits,
    held: Mapping[str, Path],
    banned: Collection[str],
    plays: Sequence[Play],
    newest: int,
) -> Catalogue:
    """What every vibe's songs are picked from: the library's files, read and never written."""
    from deadwax.radio import picks
    from deadwax.radio.vibes import weights

    return picks.Catalogue(
        names=names,
        weights=weights(names),
        artists=picks.folded({key: song.artists for key, song in index.songs.items()}),
        candidates=picks.candidates(names, held, banned, plays, newest),
        played=frozenset(play.key for play in plays),
    )


@dataclass(frozen=True)
class Listed:
    """One slot's list: its slot, the vibe filling it, and its songs in play order."""

    slot: Slot | None
    songs: tuple[Pick | Turn, ...]

    @property
    def wanted(self) -> Wanted:
        """The list as its playlist is pushed; no keys for a slot no vibe fills."""
        from deadwax.radio.push import Wanted, playlist_name
        from deadwax.radio.rediscover import PLAYLIST, SLOT

        keys = tuple(pick.key for pick in self.songs)
        if self.slot is None:
            return Wanted(SLOT, PLAYLIST, keys)
        vibe = self.slot.vibe.name if self.slot.vibe else ""
        return Wanted(self.slot.slot, playlist_name(self.slot.slot, vibe), keys)


def listed(found: Vibes, catalogue: Catalogue, builds: Sequence[Build] = ()) -> list[Listed]:
    """Each slot's list in slot order, then rediscover's (``slot`` None); none with no vibe.

    A song ``builds``, the last radio days', gave comes only where the rest fall short.
    """
    from deadwax.radio.picks import made, ordered, playlist
    from deadwax.radio.rediscover import rediscover
    from deadwax.radio.vibes import slots

    if not found.named:
        return []
    lists: list[Listed] = []
    # Songs an earlier slot of this build gave, which no later one gives again.
    taken: set[str] = set()
    for slot in slots(found):
        if slot.vibe is None:
            lists.append(Listed(slot, ()))
            continue
        chosen = playlist(slot.vibe, catalogue, found.newest, builds=builds, taken=taken)
        if made(chosen):
            taken.update(pick.key for pick in chosen)
        lists.append(Listed(slot, ordered(chosen, catalogue.artists)))
    lists.append(Listed(None, rediscover(found.named, catalogue, builds=builds, taken=taken)))
    return lists


def report(found: Vibes, plays: Sequence[Play], lists: Sequence[Listed], index: Credits) -> str:
    """What the command prints: each slot and its songs, the other named vibes, then the tail."""
    from deadwax.radio.rediscover import PLAYLIST
    from deadwax.radio.vibes import WINDOW_DAYS

    unnamed = f"{found.unnamed / found.plays:.0%}" if found.plays else "0%"
    tail = (
        f"Of the {found.plays} plays in the {WINDOW_DAYS} days up to the newest of "
        f"{len(plays)}: {found.mixed} in mixed vibes, {unnamed} of songs with no genre name."
    )
    if not found.named:
        return f"No vibe could be named.{unnamed_line(found)} {tail}"
    lines: list[str] = []
    shown: set[str] = set()
    for listing in lists:
        if listing.slot is None:
            lines.append(f"{PLAYLIST}: songs with no play in the record, each named vibe in turn")
        else:
            lines.append(slot_line(listing.slot, found))
            if listing.slot.vibe is None:
                continue
            shown.add(listing.slot.vibe.name)
        lines.extend(pick_lines(listing.songs, index))
    lines.extend(
        f"Another vibe, {vibe.name}: {vibe_line(vibe, found)}"
        for vibe in found.named
        if vibe.name not in shown
    )
    return "\n".join([*lines, tail])


def unnamed_line(found: Vibes) -> str:
    """How many plays had no genre name, and what names them; nothing when none."""
    if not found.unnamed:
        return ""
    return (
        f" {found.unnamed} of the {found.plays} plays are of songs with no genre name. "
        f"{RESOLVE_FIRST}"
    )


def slot_line(slot: Slot, found: Vibes) -> str:
    """One slot: its playlist's name and its vibe, or that no vibe fills it."""
    from deadwax.radio.push import playlist_name
    from deadwax.radio.vibes import NOW

    if slot.vibe is None:
        return f"{slot.slot}: no vibe to fill it."
    line = f"{playlist_name(slot.slot, slot.vibe.name)}: {vibe_line(slot.vibe, found)}"
    if slot.slot != NOW:
        return line
    # Said, so that a now slot filled by the fallback explains itself (#245's pre-mortem).
    head, carried = line.split("; ", 1)
    return f"{head}, {slot.vibe.recent} of the last day's {found.recent} plays; {carried}"


def pick_lines(picks: Sequence[Pick | Turn], index: Credits) -> list[str]:
    """A slot's songs, one line each: its place, its pool or vibe, its artists and its title.

    A playlist too short to make is one line saying so instead.
    """
    from deadwax.radio.picks import MIN_SIZE, made
    from deadwax.radio.rediscover import Turn

    if not made(picks):
        return [
            f"  no playlist: {qualifying(len(picks))}, and a playlist needs at least {MIN_SIZE}."
        ]
    lines: list[str] = []
    for place, pick in enumerate(picks, start=1):
        song = index.songs[pick.key]
        artists = ", ".join(song.artists) or "unknown artist"
        source = pick.vibe if isinstance(pick, Turn) else pick.pool
        lines.append(f"  {place:>2}. {source}: {artists} - {song.title or pick.key}")
    return lines


def qualifying(count: int) -> str:
    """How many songs qualify for a list too short to make."""
    if not count:
        return "no song qualifies"
    return f"only {count} {'song qualifies' if count == 1 else 'songs qualify'}"


def vibe_line(vibe: Vibe, found: Vibes) -> str:
    """A vibe's plays, sessions, days since its last play and its most-carried names."""
    from deadwax.sync.listening import DAY_SECONDS

    days = (found.newest - vibe.last) // DAY_SECONDS
    return (
        f"{vibe.plays} plays in {vibe.sessions} "
        f"{'session' if vibe.sessions == 1 else 'sessions'}, last played "
        f"{days} {'day' if days == 1 else 'days'} before the newest play; "
        + ", ".join(f"{name} {share:.0%}" for name, share in vibe.carried)
    )


def say(text: str) -> None:
    sys.stdout.write(f"{text}\n")


COMMAND = Command(
    name="radio",
    help="print the radio slots the vibes of recent listening fill, and each slot's songs, "
    "worked out from the plays the sync records",
    configure=configure,
    run=run,
    features=lambda _: frozenset({FEATURE}),
)
