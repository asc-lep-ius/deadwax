"""Which of the songs Navidrome serves are audiobook parts (#298).

Navidrome serves the narrated books as a second library, and its songs come
back in the same answers as music. A part is never mapped to a deadwax
identity, whatever its file carries — a publisher's audiobook can hold an ISRC
(#300) — so a playlist holding one is refused as any song the sync cannot
identify refuses it, and the report names the part as an audiobook part.

Navidrome 0.64.2 says nothing in a song's answer about which library it is in,
so the parts are found by listing the audiobook library: ``search3`` scoped by
its ``musicFolderId``. The ids are held in memory for one pass, never written,
and listed with the music library, before any song is identified. A listing
that fails fails the pass, since no song could then be told not to be a part.

The library is named by ``DEADWAX_AUDIOBOOK_LIBRARY``, ``Audiobooks`` by default,
as ``narrate`` names it. A name Navidrome does not list makes nothing an audiobook
part, and the music side goes on exactly as before; the reason travels with the
refused round's outcome, so the report a person reads says it, and ``--watch``
says it again only when its report changes.

A name that does list a library can still be the wrong one (#299). Named for the
music library, it would make every song a part, and ``--watch`` would skip every
new playlist the owner makes as a playlist of audiobook parts. So the watch
starts only once :func:`check_not_music` has passed on a listing that worked:
the library may hold at most half of the songs in the synced playlists or,
with none synced, at most half of its own songs may carry a deadwax identity,
which no part does.

Once a part is never mapped (#300), the wrong name would make every music song
one in ``sync --once`` and ``--push-all`` too, which make no such check before
they start. So a round about to name a part, or to find a row not in Navidrome,
first asks :func:`check_named`: at most half of the library's songs may have a
key in their file name, as deadwax names every music file and no narrated part
or shared book. An ISRC is no help there, since a publisher's book can carry one.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Mapping

    from deadwax.sync.runner import Outcome
    from deadwax.sync.subsonic import Subsonic

LIBRARY_VARIABLE = "DEADWAX_AUDIOBOOK_LIBRARY"
DEFAULT_LIBRARY = "Audiobooks"


@dataclass(frozen=True)
class Parts:
    """The song ids of the audiobook library's parts, as one pass listed them."""

    ids: frozenset[str] = frozenset()
    #: Why no part could be recognised, or ``None`` when the library was listed.
    unknown: str | None = None
    #: Whether Navidrome failed to answer, as opposed to listing no such library.
    failed: bool = False


class WrongLibrary(Exception):
    """The library named for audiobooks is almost certainly the music library."""


class AudiobookLibrary:
    """The audiobook library, by name, listed afresh whenever asked."""

    def __init__(self, name: str = DEFAULT_LIBRARY) -> None:
        self.name = name

    @classmethod
    def named_in(cls, values: Mapping[str, str]) -> AudiobookLibrary:
        """The library ``DEADWAX_AUDIOBOOK_LIBRARY`` names in ``values``, else the default."""
        return cls(values.get(LIBRARY_VARIABLE, "").strip() or DEFAULT_LIBRARY)

    def parts(self, server: Subsonic) -> Parts:
        """Every part's song id, or none and why."""
        from deadwax.sync.subsonic import NavidromeError

        try:
            folders = server.music_folders()
            folder = folders.get(self.name)
            if folder is None:
                listed = ", ".join(repr(each) for each in sorted(folders)) or "none"
                why = (
                    f"Navidrome lists no library named {self.name!r} to {server.user} "
                    f"(it lists {listed}), so no song is recognised as an audiobook part; "
                    f"set {LIBRARY_VARIABLE} to the audiobook library's name"
                )
                return Parts(unknown=why)
            return Parts(server.library_song_ids(folder))
        except NavidromeError as exc:
            why = (
                f"the audiobook library {self.name!r} could not be listed ({exc}), "
                "so no song is recognised as an audiobook part this round"
            )
            return Parts(unknown=why, failed=True)


def check_not_music(
    name: str, parts: Parts, synced: Collection[str], identified: Callable[[str], bool]
) -> str:
    """Refuse a library holding more than half of ``synced``'s songs. Returns what it measured.

    ``synced`` is the song ids in the synced playlists. With none, the measure
    is the library's own songs that ``identified`` says carry a deadwax
    identity, since a part carries none and a music library's songs do.
    """
    if synced:
        inside = sum(1 for song_id in synced if song_id in parts.ids)
        total = len(synced)
        measured = f"{inside} of the {total} song(s) in the synced playlists"
    else:
        inside = sum(1 for song_id in parts.ids if identified(song_id))
        total = len(parts.ids)
        measured = f"{inside} of its {total} song(s) carry a deadwax identity"
    if inside * 2 > total:
        raise _wrong(name, measured, "start the watch again")
    return f"the audiobook library {name!r}: {measured}"


def check_named(name: str, parts: Parts, named: Callable[[str], bool]) -> None:
    """Refuse a library more than half of whose songs ``named`` says deadwax named."""
    inside = sum(1 for song_id in parts.ids if named(song_id))
    if inside * 2 > len(parts.ids):
        measured = (
            f"{inside} of its {len(parts.ids)} song(s) have a key in their file name, "
            "as deadwax names a music file"
        )
        raise _wrong(name, measured, "sync again")


def _wrong(name: str, measured: str, then: str) -> WrongLibrary:
    return WrongLibrary(
        f"the audiobook library {name!r} is almost certainly the music library: {measured}, "
        f"more than half. Nothing was synced. Set {LIBRARY_VARIABLE} to the name of the "
        f"library the narrated books are in, and {then}."
    )


def classify(outcome: Outcome, parts: Parts) -> Outcome:
    """``outcome`` with each unmapped song that is an audiobook part marked as one."""
    return replace(
        outcome,
        unmapped=tuple(
            replace(entry, audiobook=entry.song.id in parts.ids) for entry in outcome.unmapped
        ),
        audiobooks_unknown=parts.unknown,
    )
