"""The identity chain: MBID, then ISRC, then the key in the file name.

0 of the library's 10,679 files carry an MBID today, and a derived-key track
reaches Subsonic only through its path — so the last link is the one doing the
work for every track that never had an ISRC, and the one most worth pinning.
"""

from __future__ import annotations

from fake_navidrome import (
    BLUE_IN_GREEN,
    BOSSA,
    BOSSA_KEY,
    LAYLA,
    LAYLA_KEY,
    LAYLA_MBID,
    MIDNIGHT,
    MIDNIGHT_KEY,
    OWNER,
    PASSWORD,
    SMOKESTACK,
    SMOKESTACK_KEY,
    SPOONFUL_KEY,
    URL,
    VOICE_MEMO,
    FakeNavidrome,
)

from deadwax.sync.identify import Catalogue
from deadwax.sync.subsonic import Credentials, NativePaths, Song, Subsonic

CREDENTIALS = Credentials(URL, OWNER, PASSWORD)


def song(
    song_id: str, *, isrcs: tuple[str, ...] = (), mbid: str | None = None, path: str | None = None
) -> Song:
    return Song(
        id=song_id,
        title="t",
        artists=("a",),
        album=None,
        album_artist=None,
        duration_seconds=1,
        isrcs=isrcs,
        musicbrainz_id=mbid,
        path=path,
    )


def catalogue(server: FakeNavidrome, *, by_mbid: dict[str, str] | None = None) -> Catalogue:
    return Catalogue(
        Subsonic(CREDENTIALS, server).songs(),
        by_mbid=by_mbid or {},
        native=NativePaths(CREDENTIALS, server),
    )


def test_an_mbid_a_manifest_carries_names_the_song() -> None:
    server = FakeNavidrome()

    found = catalogue(server, by_mbid={LAYLA_MBID: LAYLA_KEY})

    assert found.identity_of(LAYLA) == LAYLA_KEY
    assert not any(call.startswith("api/") for call in server.calls)


def test_the_mbid_outranks_the_isrc() -> None:
    other = "GBAAA0000001"
    found = Catalogue(
        [song("s", isrcs=(other,), mbid=LAYLA_MBID.upper())], by_mbid={LAYLA_MBID: LAYLA_KEY}
    )

    assert found.identity_of("s") == LAYLA_KEY
    assert found.song_for(other) == "s"


def test_an_isrc_names_the_song_without_asking_the_native_api() -> None:
    server = FakeNavidrome()

    found = catalogue(server)

    assert found.identity_of(SMOKESTACK) == SMOKESTACK_KEY
    assert found.song_for(SMOKESTACK_KEY) == SMOKESTACK
    assert server.calls == ["search3"]


def test_a_malformed_isrc_is_not_an_identity() -> None:
    found = Catalogue([song("s", isrcs=("not an isrc", "us-mc1-57-46289"))], by_mbid={})

    assert found.identity_of("s") == SMOKESTACK_KEY


def test_a_real_path_from_subsonic_names_a_derived_key_song() -> None:
    """With Report Real Path on for the deadwax player, the native API is never asked."""
    server = FakeNavidrome(report_real_path=True)

    found = catalogue(server)

    assert found.song_for(MIDNIGHT_KEY) == MIDNIGHT
    assert found.identity_of(BOSSA) == BOSSA_KEY
    assert not any(call.startswith(("auth/", "api/")) for call in server.calls)


def test_with_real_paths_a_pending_row_does_not_reach_for_the_native_api() -> None:
    """A track not downloaded yet has no song anywhere; asking again cannot find one."""
    server = FakeNavidrome(report_real_path=True)

    found = catalogue(server)

    assert found.song_for(SPOONFUL_KEY) is None
    assert found.identity_of(VOICE_MEMO) is None
    assert server.calls == ["search3"]


def test_without_real_paths_a_pending_row_does_reach_for_the_native_api() -> None:
    server = FakeNavidrome()

    found = catalogue(server)

    assert found.song_for(SPOONFUL_KEY) is None
    assert server.calls == ["search3", "auth/login", "api/song 0-500"]


def test_a_made_up_path_falls_back_to_the_native_api_once() -> None:
    server = FakeNavidrome()
    found = catalogue(server)

    assert found.song_for(BOSSA_KEY) == BOSSA
    assert found.identity_of(BOSSA) == BOSSA_KEY
    assert found.song_for("USZZZ9999999") is None

    assert server.calls.count("auth/login") == 1


def test_a_song_nothing_identifies_has_no_identity() -> None:
    found = catalogue(FakeNavidrome())

    assert found.identity_of(VOICE_MEMO) is None


def test_a_song_is_found_under_every_identity_it_carries() -> None:
    """An ISRC tag and a different key in the name: a row naming either finds it."""
    found = Catalogue(
        [song("s", isrcs=(SMOKESTACK_KEY,), path=f"A/B/x [{BOSSA_KEY}].opus")], by_mbid={}
    )

    assert found.song_for(SMOKESTACK_KEY) == "s"
    assert found.song_for(BOSSA_KEY) == "s"
    assert found.identity_of("s") == SMOKESTACK_KEY


def test_of_two_songs_holding_one_identity_the_one_in_the_playlist_wins() -> None:
    found = Catalogue(
        [song("b", isrcs=(SMOKESTACK_KEY,)), song("a", isrcs=(SMOKESTACK_KEY,))], by_mbid={}
    )

    assert found.song_for(SMOKESTACK_KEY) == "a"
    assert found.song_for(SMOKESTACK_KEY, prefer={"b"}) == "b"


def test_the_catalogue_knows_which_songs_it_listed() -> None:
    found = catalogue(FakeNavidrome())

    assert BLUE_IN_GREEN in found
    assert "not-a-song" not in found
    assert len(found) == 8
