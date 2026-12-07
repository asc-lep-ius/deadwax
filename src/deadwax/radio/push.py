"""The radio lists as playlists in Navidrome: views, never manifests (#195, slice #254).

A radio playlist exists on the server and in ``cache/radio/`` only. No manifest
is written for it, nothing is committed and no ``.m3u8`` rendered; the sync
leaves it alone by the marker in its comment and by its ``radio-`` name.

*Finding a slot's playlist.* By the marker ``deadwax-radio:<slot>`` in its
comment, on a playlist the configured user owns; never by its name, so a
re-encoded ID or a lost state file costs nothing (#255). Of several carrying
one slot's marker, the one the state names is used, else the smallest ID, and
the others are left untouched and logged. A slot with no marked playlist takes
back the one the state names when that one was created and never marked: it
still exists, is the configured user's, is named ``radio-…`` and has an empty
comment. Nothing else is ever refilled, renamed or emptied.

*A build, slot by slot.* Each list's keys are mapped to the server's songs
through :class:`~deadwax.sync.identify.Catalogue`, and a key the server lists
no song for is left out and counted. A slot's marked playlist is named,
described, made public or not as ``RADIO_PUBLIC`` says and refilled, so an
edit the owner made in it lasts until the next build (#256); a slot with none
gets one created empty, its ID noted in the state, then marked and made public
or not, and only then filled: the server makes a new playlist public, and a
list of the owner's listening must show to a guest only when the owner chose
to share it. A slot no vibe fills, or whose list is left with
fewer than :data:`~deadwax.radio.picks.MIN_SIZE` songs the server lists, is
empty: the slot is forgotten in the state, and its marked playlist deleted.
Only a marked one is ever deleted (#270): the unmarked leftover the state
names is left on the server as it is, named with its ID so the owner can
remove it by hand, since Navidrome cannot bring a deleted playlist back. The
state is written after each slot, so a build that fails partway leaves the
slots before it finished and the rest as they were.

*Stopping* (#262). A stop signal is looked for before each slot: one that
came while a slot was pushed lets that slot finish, its playlist complete and
noted in the day's entry, and starts no other; the day is left unfinished.

*The radio day* (#259). A build begins its day's entry afresh, replacing any
an earlier build of the day left, and notes in it the keys each slot's
playlist was given, the ones the server listed, as it notes the playlist; a
build that ends notes the day finished.

*Public or not* (#282). ``RADIO_PUBLIC`` says whether the playlists a build
keeps are public: then each is named with the owner's login as a suffix, as
``radio-rediscover (listener)``, and its comment names the owner; otherwise it
is not public and has its plain name. The suffix is presentation, never used to
find anything. A build with nothing to go by still applies the switch to the
marked playlists the state names, and to nothing else, so a switch turned off
never leaves the lists public; a duplicate is left untouched as ever, and its
log line says whether it is public.

*When a build refuses* (#257). Before anything on the server is changed, with
every playlist left as it was: when the server lists no songs at all, as it
does mid-restore, or lists a song for fewer than half of all the keys the
build picked, as a scan that hides most of the library would. Either would
otherwise empty every slot and delete its playlist. An empty library is
refused before the server is asked, by the command.
"""

from __future__ import annotations

import logging
import re
import unicodedata
from dataclasses import dataclass
from datetime import date
from typing import TYPE_CHECKING, Literal

from deadwax.radio import state
from deadwax.radio.picks import MIN_SIZE
from deadwax.radio.vibes import NOW, PREFIX
from deadwax.sync.runner import RADIO_MARKER_PREFIX

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping, Sequence
    from pathlib import Path
    from threading import Event

    from deadwax.library.recordings import Credits
    from deadwax.sync.identify import Catalogue
    from deadwax.sync.subsonic import PlaylistSummary, Subsonic

#: The most characters of a genre name a playlist's name carries.
NAME_LIMIT = 60

#: The characters taken out of a genre name besides control characters.
SLASHES = "/\\"

#: The date :func:`comment_for` writes, read back to rewrite a comment with no build.
NEWEST = re.compile(r"plays up to (\d{4}-\d{2}-\d{2});")

logger = logging.getLogger(__name__)


class Refused(Exception):
    """The server lists too little to build from; nothing on it was changed."""


class Stopped(Exception):
    """A stop signal ended the build between two slots; ``done`` holds the slots it pushed."""

    def __init__(self, done: Sequence[Pushed]) -> None:
        super().__init__(f"stopped after {len(done)} slots")
        self.done = list(done)


@dataclass(frozen=True)
class Wanted:
    """One slot's list, as the build wants its playlist; no keys for a slot no vibe fills."""

    slot: str
    name: str
    #: Identity keys, in play order.
    keys: tuple[str, ...]


#: What a build did to a slot's playlist; ``left``, an unmarked leftover left on the server.
Done = Literal["created", "refilled", "deleted", "left", "none"]


@dataclass(frozen=True)
class Pushed:
    """One slot's playlist as the build left it."""

    slot: str
    #: The playlist's name, or the deleted or left one's as the server had it.
    name: str
    #: None for an empty slot that had no playlist to delete.
    playlist_id: str | None
    #: Songs it holds; none once deleted.
    songs: int
    #: Keys the server lists no song for, left out.
    dropped: int
    done: Done
    #: The keys it was given, the ones the server lists, in play order.
    keys: tuple[str, ...] = ()


def playlist_name(slot: str, vibe: str) -> str:
    """``radio-now-<name>`` or ``radio-<name>``, the vibe's name :func:`cleaned`.

    A name nothing is left of gives the slot's own name instead.
    """
    name = cleaned(vibe)
    if not name:
        return f"{PREFIX}{slot}"
    return f"{PREFIX}{NOW}-{name}" if slot == NOW else f"{PREFIX}{name}"


def shown_name(plain: str, owner: str, *, public: bool) -> str:
    """The name a playlist is given: ``plain``, or while public with the owner's login after it.

    So a guest whose own radio has the same names tells the owner's apart (#282),
    in a player that shows names alone.
    """
    return f"{plain} ({owner})" if public else plain


def plain_name(name: str, owner: str) -> str:
    """``name`` without the suffix :func:`shown_name` gives a public playlist."""
    return name.removesuffix(f" ({owner})")


def marker(slot: str) -> str:
    return f"{RADIO_MARKER_PREFIX}{slot}"


def carries(playlist: PlaylistSummary, slot: str) -> bool:
    """Whether ``playlist``'s comment holds ``slot``'s marker as a word of its own."""
    return marker(slot) in (playlist.comment or "").split()


def comment_for(slot: str, newest: date, owner: str | None = None) -> str:
    """The comment a build writes, whole: one sentence, then the slot's marker.

    The sentence dates the newest play the list was made from, so a playlist
    rebuilt from a record that stopped growing says how old its listening is.
    ``owner``, given while the playlist is public, is named as whose plays they
    are, since a guest reads it too. No word of it begins ``deadwax:``, which
    the sync reads as its own marker.
    """
    whose = (
        f"{owner}'s radio, rebuilt daily by deadwax from {owner}'s"
        if owner
        else "Rebuilt daily by deadwax radio from your"
    )
    return (
        f"{whose} plays up to {newest.isoformat()}; "
        f"changes made here are overwritten at the next build. {marker(slot)}"
    )


def cleaned(name: str) -> str:
    """A genre name fit for a playlist's name: no control character or slash, trimmed, cut."""
    kept = "".join(
        char for char in name if char not in SLASHES and unicodedata.category(char) != "Cc"
    )
    return kept.strip()[:NAME_LIMIT].strip()


def by_mbid(index: Credits) -> dict[str, str]:
    """MusicBrainz recording ID to identity, as the sync maps one; two claimants answer nothing."""
    claims: dict[str, set[str]] = {}
    for key, song in index.songs.items():
        if song.recording_mbid:
            claims.setdefault(song.recording_mbid.lower(), set()).add(key)
    return {mbid: next(iter(keys)) for mbid, keys in claims.items() if len(keys) == 1}


def owned(playlist: PlaylistSummary, owner: str) -> bool:
    return (playlist.owner or "").casefold() == owner.casefold()


def marked(
    playlists: Iterable[PlaylistSummary], owner: str, slot: str, named: str | None = None
) -> tuple[PlaylistSummary | None, list[PlaylistSummary]]:
    """The owner's playlist carrying ``slot``'s marker, and the others that carry it too.

    Of several, the one ``named`` (the state's ID for the slot), else the smallest ID.
    """
    found = sorted(
        (playlist for playlist in playlists if owned(playlist, owner) and carries(playlist, slot)),
        key=lambda playlist: playlist.id,
    )
    chosen = next((p for p in found if p.id == named), found[0] if found else None)
    return chosen, [playlist for playlist in found if playlist is not chosen]


def unmarked_leftover(
    playlists: Iterable[PlaylistSummary], owner: str, named: str | None
) -> PlaylistSummary | None:
    """The playlist the state names, when a build created it and never marked it.

    It must still exist, be ``owner``'s, have a name beginning ``radio-`` and
    an empty comment: anything else may be the owner's own, and is not touched.
    """
    if named is None:
        return None
    return next(
        (
            playlist
            for playlist in playlists
            if playlist.id == named
            and owned(playlist, owner)
            and (playlist.name or "").startswith(PREFIX)
            and not (playlist.comment or "").strip()
        ),
        None,
    )


def slot_playlist(
    playlists: Sequence[PlaylistSummary], owner: str, slot: str, named: str | None
) -> PlaylistSummary | None:
    """The playlist a build may refill for ``slot``, logging any duplicate it leaves."""
    found, others = marked(playlists, owner, slot, named)
    if found is None:
        return unmarked_leftover(playlists, owner, named)
    for other in others:
        logger.warning(
            "%s (%s) also carries %s and was left untouched, %s: %s (%s) is the slot's",
            other.name,
            other.id,
            marker(slot),
            "public, so every account on the server sees it" if other.public else "not public",
            found.name,
            found.id,
        )
    return found


def build(
    server: Subsonic,
    catalogue: Catalogue,
    wanted: Sequence[Wanted],
    *,
    newest: date,
    day: date,
    state_path: Path,
    stop: Event | None = None,
    public: bool = False,
) -> list[Pushed]:
    """Push every list in ``wanted`` to its slot's playlist, noting each in ``day``'s entry.

    ``public``: ``RADIO_PUBLIC``, which each kept playlist is made, with its name to match.

    :raises Refused: the server lists too little; nothing was changed.
    :raises Stopped: ``stop`` was set; the slots before it are done, the day unfinished.
    :raises NavidromeError: the server failed a call; the slots before it are done.
    :raises StateError: the state file cannot be read or written.
    """
    refuse_thin(catalogue, wanted)
    kept = state.load(state_path).began(day)
    playlists = server.playlists()
    pushed: list[Pushed] = []
    #: A playlist one slot took, which no later slot may take as its leftover.
    taken: set[str] = set()
    for want in wanted:
        if stop is not None and stop.is_set():
            raise Stopped(pushed)
        listed = [(key, song) for key in want.keys if (song := catalogue.song_for(key)) is not None]
        song_ids = [song for _, song in listed]
        dropped = len(want.keys) - len(song_ids)
        found = slot_playlist(
            [p for p in playlists if p.id not in taken],
            server.user,
            want.slot,
            kept.playlists.get(want.slot),
        )
        if len(song_ids) < MIN_SIZE:
            if found is not None:
                taken.add(found.id)
            kept, emptied_slot = emptied(server, want, found, kept, state_path, dropped)
            pushed.append(emptied_slot)
            continue
        name = shown_name(want.name, server.user, public=public)
        comment = comment_for(want.slot, newest, server.user if public else None)
        if found is None:
            playlist_id = server.create_playlist(name, [])
            kept = kept.seen(want.slot, playlist_id)
            state.save(state_path, kept)
        else:
            playlist_id = found.id
        taken.add(playlist_id)
        server.describe_playlist(playlist_id, name=name, comment=comment, public=public)
        server.replace_songs(playlist_id, song_ids)
        keys = tuple(key for key, _ in listed)
        kept = kept.seen(want.slot, playlist_id).gave(want.slot, keys)
        state.save(state_path, kept)
        done: Done = "created" if found is None else "refilled"
        pushed.append(Pushed(want.slot, name, playlist_id, len(song_ids), dropped, done, keys))
    state.save(state_path, kept.finished())
    return pushed


def refuse_thin(catalogue: Catalogue, wanted: Sequence[Wanted]) -> None:
    """Refuse a listing with no songs, or with one for under half the keys picked.

    :raises Refused: naming which, and that every playlist was left as it was.
    """
    if not len(catalogue):
        raise Refused("Navidrome listed no songs at all")
    picked = {key for want in wanted for key in want.keys}
    listed = sum(1 for key in picked if catalogue.song_for(key) is not None)
    if listed * 2 < len(picked):
        raise Refused(
            f"the server lists a song for only {listed} of the {len(picked)} songs "
            "the build picked, fewer than half"
        )


def emptied(
    server: Subsonic,
    want: Wanted,
    found: PlaylistSummary | None,
    kept: state.State,
    state_path: Path,
    dropped: int,
) -> tuple[state.State, Pushed]:
    """An empty slot, forgotten, and its playlist, as :func:`slot_playlist` found it, deleted.

    Only a playlist carrying the slot's marker is deleted: an unmarked leftover
    is left on the server untouched, for the owner to remove by hand.
    """
    done: Done = "none"
    if found is not None and carries(found, want.slot):
        server.delete_playlist(found.id)
        done = "deleted"
    elif found is not None:
        done = "left"
    if want.slot in kept.playlists:
        kept = kept.forgot(want.slot)
        state.save(state_path, kept)
    if found is None:
        return kept, Pushed(want.slot, want.name, None, 0, dropped, done)
    return kept, Pushed(want.slot, found.name or want.name, found.id, 0, dropped, done)


@dataclass(frozen=True)
class Switched:
    """A kept playlist a build with nothing to go by made public or not, and renamed to match."""

    slot: str
    #: Its name before, and after.
    was: str
    name: str
    public: bool


def switched(server: Subsonic, kept: Mapping[str, str], *, public: bool) -> list[Switched]:
    """Apply ``RADIO_PUBLIC`` to the marked playlist of each slot ``kept`` names; nothing else.

    For a build with nothing to go by, which changes no songs: without it a switch
    turned off would leave the lists public until a vibe is named again. A
    playlist already as the switch wants it is not written to, and with no slot
    kept the server is never asked.
    """
    if not kept:
        return []
    playlists = server.playlists()
    owner = server.user
    done: list[Switched] = []
    for slot, named in kept.items():
        found = slot_playlist(playlists, owner, slot, named)
        if found is None or not carries(found, slot):
            continue
        was = found.name or ""
        name = shown_name(plain_name(was, owner), owner, public=public)
        comment = rewritten(found.comment or "", slot, owner if public else None)
        if bool(found.public) == public and name == was and comment == found.comment:
            continue
        server.describe_playlist(found.id, name=name, comment=comment, public=public)
        done.append(Switched(slot, was, name, public))
    return done


def rewritten(comment: str, slot: str, owner: str | None) -> str:
    """``comment`` as :func:`comment_for` writes it for ``owner``, dated as it was.

    A comment carrying no date a build wrote is kept as it is.
    """
    found = NEWEST.search(comment)
    if found is None:
        return comment
    return comment_for(slot, date.fromisoformat(found[1]), owner)
