"""The same cases against the fake and against a real Navidrome 0.64.2 (#111).

Each case drives :class:`~deadwax.sync.subsonic.Subsonic`, the client the
code under test uses, and asserts what it must read back. A fake that accepts
what the server refuses, or fills in what the server leaves out, fails its
side. What these cases pin, and what they leave unpinned, is listed by
finding in ``README.md`` beside this file.

The fake side runs in every ``pytest``, so the fake is held to the cases on
every gate run. The real side is marked ``navidrome_parity``, which the
default ``addopts`` deselects, and runs under ``PARITY_CMD``
(``.claude/gates.sh``), which starts the server once for the session.
"""

from __future__ import annotations

import time
from typing import TYPE_CHECKING

import pytest
from fake_navidrome import GUEST, NOT_ADMIN, OWNER
from sides import AUDIOBOOKS, Backend, FakeSide, ParityClient, RealSide, idle
from throwaway_navidrome import SONGS, ThrowawayNavidrome

from deadwax.snapshot.jsonread import read_object, read_objects
from deadwax.sync.subsonic import Refused, Song, epoch_seconds

if TYPE_CHECKING:
    from collections.abc import Iterator

    from deadwax.snapshot.jsonread import JsonObject

#: A time a play is submitted at, in milliseconds: 2026-11-01T09:30:00.250Z.
PLAYED_AT_MS = 1_793_525_400_250

#: The made-up songs both sides hold: one played at once, one played late, one never.
PLAYED, PLAYED_LATE, NEVER_PLAYED = (title for title, _ in SONGS)


@pytest.fixture(scope="session")
def throwaway_navidrome(tmp_path_factory: pytest.TempPathFactory) -> Iterator[ThrowawayNavidrome]:
    server = ThrowawayNavidrome.start(tmp_path_factory.mktemp("navidrome"))
    try:
        yield server
    finally:
        server.stop()


@pytest.fixture(
    params=["fake", pytest.param("navidrome", marks=pytest.mark.navidrome_parity)],
)
def side(request: pytest.FixtureRequest) -> Backend:
    if request.param == "fake":
        return FakeSide()
    from deadwax.snapshot.transport import UrllibTransport

    server: ThrowawayNavidrome = request.getfixturevalue("throwaway_navidrome")
    real = RealSide(server, UrllibTransport(timeout=10, max_retries=0))
    idle(real.client())
    return real


def song_titled(client: ParityClient, title: str) -> Song | None:
    return next((song for song in client.songs() if song.title == title), None)


def made_up(client: ParityClient, title: str) -> Song:
    song = song_titled(client, title)
    assert song is not None, f"{title!r} is not in the library"
    return song


# --- getMusicFolders ----------------------------------------------------------


def test_every_library_is_listed_to_an_admin_by_name_with_its_number(side: Backend) -> None:
    assert side.client().music_folders() == {"Music Library": "1", "Audiobooks": AUDIOBOOKS}


def test_a_new_account_is_listed_only_the_library_new_accounts_are_given(side: Backend) -> None:
    assert side.client(GUEST).music_folders() == {"Music Library": "1"}


# --- search3 scoped by musicFolderId (#298) -----------------------------------


def test_a_librarys_listing_pages_through_its_parts_and_holds_no_music(
    side: Backend, monkeypatch: pytest.MonkeyPatch
) -> None:
    from deadwax.sync import subsonic

    client = side.client()
    idle(client)
    folder = f"Paged Author {side.name}/Long Book [0003]"
    titles = [f"{n:03d} - Long Part {n}" for n in (1, 2, 3)]
    for title in titles:
        side.place(folder, title)
    client.start_scan([f"{AUDIOBOOKS}:{folder}"])
    idle(client)
    by_title = {song.title: song.id for song in client.songs()}
    monkeypatch.setattr(subsonic, "SONG_PAGE_SIZE", 2)

    parts = client.library_song_ids(AUDIOBOOKS)

    assert {by_title[title] for title in titles} <= parts
    assert {by_title[title] for title, _ in SONGS}.isdisjoint(parts)
    assert parts.isdisjoint(client.library_song_ids("1"))


@pytest.mark.parametrize(
    ("account", "library"),
    [
        pytest.param(OWNER, "99", id="no-such-library"),
        pytest.param(GUEST, AUDIOBOOKS, id="not-given-to-the-account"),
    ],
)
def test_a_listing_of_a_library_the_account_cannot_see_is_refused(
    side: Backend, account: str, library: str
) -> None:
    with pytest.raises(Refused) as refused:
        side.client(account).library_song_ids(library)

    assert (refused.value.code, refused.value.reason) == (
        70,
        f"Library {library} not found or not accessible",
    )


# --- startScan with a target ---------------------------------------------------


def test_a_targeted_scan_finds_a_part_in_a_folder_whose_parent_is_new(side: Backend) -> None:
    client = side.client()
    before = idle(client)
    folder = f"Parity Author {side.name}/A Book [0001]"
    side.place(folder, "001 - Chapter One")

    client.start_scan([f"{AUDIOBOOKS}:{folder}"])

    after = idle(client)
    assert after.count == (before.count or 0) + 1
    assert after.last_scan != before.last_scan
    assert song_titled(client, "001 - Chapter One") is not None


def test_a_scan_of_a_folder_with_nothing_in_it_is_accepted_and_finds_nothing(
    side: Backend,
) -> None:
    client = side.client()
    before = idle(client)

    client.start_scan([f"{AUDIOBOOKS}:Nobody/Nothing [0000]"])

    assert idle(client).count == before.count


@pytest.mark.parametrize(
    ("account", "targets", "code", "reason"),
    [
        pytest.param(GUEST, [f"{AUDIOBOOKS}:A/Book [1]"], 50, NOT_ADMIN, id="no-admin-target"),
        pytest.param(GUEST, [], 50, NOT_ADMIN, id="no-admin-whole"),
        pytest.param(
            OWNER,
            ["Some Book"],
            0,
            'Invalid target parameter: invalid target format: "Some Book" '
            "(expected libraryID:folderPath)",
            id="no-colon",
        ),
        pytest.param(
            OWNER,
            ["x:Some Book"],
            0,
            'Invalid target parameter: invalid library ID "x": '
            'strconv.Atoi: parsing "x": invalid syntax',
            id="library-not-a-number",
        ),
        pytest.param(
            OWNER, ["99:Some Book"], 70, "Library with ID 99 not found", id="unknown-library"
        ),
    ],
)
def test_a_scan_the_server_refuses_is_refused_with_its_code_and_words(
    side: Backend, account: str, targets: list[str], code: int, reason: str
) -> None:
    client = side.client(account)
    before = idle(side.client())

    with pytest.raises(Refused) as refused:
        client.start_scan(targets)

    assert (refused.value.code, refused.value.reason, refused.value.user) == (code, reason, account)
    assert idle(side.client()).last_scan == before.last_scan


# --- getScanStatus, and a startScan sent during a scan (#103) -------------------


def test_the_scan_status_says_scanning_and_moves_last_scan_once_the_scan_ends(
    side: Backend,
) -> None:
    client = side.client()
    before = idle(client)
    side.hold_next_scan()

    answer = client.start_full_scan()

    assert answer["scanning"] is True
    during = client.scan_status()
    assert during.scanning, "the scan ended before it could be asked about"
    assert during.last_scan == before.last_scan
    side.release_scan()
    after = idle(client)
    assert after.last_scan != before.last_scan
    assert after.count == before.count


def test_a_scan_asked_for_during_a_scan_is_not_queued(side: Backend) -> None:
    client = side.client()
    idle(client)
    side.hold_next_scan()
    client.start_full_scan()
    assert client.scan_status().scanning, "the scan ended before a second could be sent into it"

    client.start_scan([f"{AUDIOBOOKS}:Queued/Never [0002]"])  # accepted, as a scan would be

    side.release_scan()
    ended = idle(client)
    time.sleep(1.5)  # a queued scan would have started and ended by now
    assert client.scan_status().last_scan == ended.last_scan
    assert client.raw_scan_status()["scanType"] == "full"


# --- played and playCount (#45) -------------------------------------------------


def test_a_song_nobody_played_carries_neither_played_nor_a_count(side: Backend) -> None:
    song = made_up(side.client(), NEVER_PLAYED)

    assert (song.played, song.play_count) == (None, None)


def test_a_submitted_play_moves_played_and_the_count_for_that_account_alone(
    side: Backend,
) -> None:
    owner = side.client()
    song = made_up(owner, PLAYED)

    owner.scrobble(song.id, submission=False)  # "now playing" is no play
    assert next(s for s in owner.songs() if s.id == song.id).play_count is None
    owner.scrobble(song.id, at_ms=PLAYED_AT_MS)

    heard = next(s for s in owner.songs() if s.id == song.id)
    assert (heard.played, heard.play_count) == (PLAYED_AT_MS / 1000, 1)
    playlist = owner.create_playlist(f"parity plays {side.name}", [song.id])
    try:
        (listed,) = owner.playlist(playlist).songs
        assert (listed.played, listed.play_count) == (PLAYED_AT_MS / 1000, 1)
    finally:
        owner.delete_playlist(playlist)
    seen_by_guest = next(s for s in side.client(GUEST).songs() if s.id == song.id)
    assert (seen_by_guest.played, seen_by_guest.play_count) == (None, None)


def test_a_play_submitted_late_counts_and_leaves_played_at_the_latest(side: Backend) -> None:
    owner = side.client()
    song = made_up(owner, PLAYED_LATE)
    owner.scrobble(song.id, at_ms=PLAYED_AT_MS)

    owner.scrobble(song.id, at_ms=PLAYED_AT_MS - 86_400_000)

    heard = next(s for s in owner.songs() if s.id == song.id)
    assert (heard.played, heard.play_count) == (PLAYED_AT_MS / 1000, 2)
    assert heard.played == epoch_seconds("2026-11-01T09:30:00.25Z")


# --- a playlist's changed (#34) -------------------------------------------------


def test_changed_moves_on_each_subsonic_write_and_on_nothing_else(side: Backend) -> None:
    owner = side.client()
    first, second = (made_up(owner, title).id for title in (PLAYED, PLAYED_LATE))
    playlist = owner.create_playlist(f"parity changed {side.name}", [first])
    try:

        def changed() -> str | None:
            return next(p.changed for p in owner.playlists() if p.id == playlist)

        created = changed()
        assert created is not None
        owner.playlist(playlist)
        assert changed() == created

        owner.replace_songs(playlist, [second, first])  # a save in Tempus
        reordered = changed()
        owner.describe_playlist(playlist, comment=f"deadwax:parity-{side.name}")
        described = changed()

        assert len({created, reordered, described}) == 3
    finally:
        owner.delete_playlist(playlist)


# --- a playlist made public, and not public again (#282, #267) -----------------


def raw_listed(client: ParityClient, playlist_id: str) -> JsonObject | None:
    """``playlist_id``'s entry in ``getPlaylists`` as the server sent it, or None if absent."""
    body = read_object(client.raw("getPlaylists"), "playlists")
    return next(
        (entry for entry in read_objects(body, "playlist") if entry.get("id") == playlist_id), None
    )


def test_a_playlist_made_public_is_listed_to_another_account_until_made_not_public(
    side: Backend,
) -> None:
    owner, guest = side.client(), side.client(GUEST)
    song = made_up(owner, PLAYED).id
    plain = f"radio-parity {side.name}"
    playlist = owner.create_playlist(plain, [song])
    try:
        owner.describe_playlist(playlist, comment="private", public=False)
        listed = raw_listed(owner, playlist)
        assert listed is not None and "public" not in listed, "false is left out, not sent"
        assert not next(p for p in owner.playlists() if p.id == playlist).public
        assert playlist not in {p.id for p in guest.playlists()}
        with pytest.raises(Refused) as refused:
            guest.playlist(playlist)
        assert refused.value.code == 70

        shared = f"{plain} ({OWNER})"
        owner.describe_playlist(playlist, comment="shared", public=True, name=shared)

        (seen,) = [p for p in guest.playlists() if p.id == playlist]
        assert (seen.name, seen.owner, seen.public, seen.comment) == (shared, OWNER, True, "shared")
        assert guest.playlist(playlist).song_ids == [song]

        owner.describe_playlist(playlist, comment="private again", public=False, name=plain)

        assert playlist not in {p.id for p in guest.playlists()}
        with pytest.raises(Refused):
            guest.playlist(playlist)
        assert next(p.name for p in owner.playlists() if p.id == playlist) == plain
    finally:
        owner.delete_playlist(playlist)


# --- the throwaway server itself ------------------------------------------------


@pytest.mark.navidrome_parity
def test_the_throwaway_server_called_nothing_outside_its_network(
    throwaway_navidrome: ThrowawayNavidrome,
) -> None:
    """Run last in this file: everything above has had its chance to call out."""
    assert throwaway_navidrome.outbound() == []
