"""The .m3u8 document: where its paths point, and what cannot get into it.

:func:`~deadwax.render.playlist.build` never touches the filesystem — it is
handed an index and answers from it — so everything here is exercised against a
dictionary rather than a tree. That is the point of the seam: the expensive walk
happens once per run, and the path arithmetic is testable without one.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from deadwax.library import identity
from deadwax.render import playlist
from deadwax.snapshot.manifest import Manifest, Track

ISRC = "USMC15746289"
OTHER_ISRC = "GBAYE0601498"

LIBRARY = Path("/mnt/storage/MusicLibrary")
PLAYLIST_DIR = LIBRARY / "Playlists"


def track(position: int = 0, isrc: str | None = ISRC, title: str = "Smokestack Lightning") -> Track:
    return Track(
        position=position,
        isrc=isrc,
        spotify_id="0eGsygTp906u18L0Oimnem",
        title=title,
        artists=("Howlin' Wolf",),
        album="Moanin' in the Moonlight",
        album_artist="Howlin' Wolf",
        duration_ms=191_000,
        added_at="2024-03-01T18:22:41Z",
    )


def given(*tracks: Track, index: dict[str, Path] | None = None) -> playlist.Playlist:
    document = Manifest("Late Night", "spotify-id", "listener", "snap", tracks)
    return playlist.build(
        document,
        {} if index is None else index,
        playlist_dir=PLAYLIST_DIR,
        source="late-night.json",
    )


@pytest.mark.parametrize(
    ("relative", "expected"),
    [
        ("loose.opus", "../loose.opus"),
        ("Wolf/loose.opus", "../Wolf/loose.opus"),
        ("Wolf/Moanin'/Smokestack.opus", "../Wolf/Moanin'/Smokestack.opus"),
        ("Compilations/Blues/1956/Smokestack.opus", "../Compilations/Blues/1956/Smokestack.opus"),
        ("Playlists/beside-the-playlist.opus", "beside-the-playlist.opus"),
    ],
)
def test_a_path_is_written_from_where_the_playlist_is(relative: str, expected: str) -> None:
    """Whatever depth beets or a human leaves a file at, the entry starts at the playlist."""
    assert playlist.relative_path(LIBRARY / relative, PLAYLIST_DIR) == expected


def test_a_rendered_entry_is_never_absolute() -> None:
    built = given(track(), index={ISRC: LIBRARY / "Wolf/Moanin'/Smokestack.opus"})

    assert not Path(built.entries[0].path).is_absolute()
    assert str(LIBRARY) not in playlist.to_text(built)


def test_tracks_keep_their_manifest_order_around_an_omission() -> None:
    """The omitted track leaves; the two either side of it do not change places."""
    built = given(
        track(0, ISRC, "Smokestack Lightning"),
        track(1, OTHER_ISRC, "Tomorrow Never Knows"),
        track(2, ISRC, "Smokestack Lightning (reprise)"),
        index={ISRC: LIBRARY / "Wolf/Moanin'/Smokestack.opus"},
    )

    assert [entry.track.position for entry in built.entries] == [0, 2]
    assert [omission.track.position for omission in built.omitted] == [1]


#: Everything ``str.splitlines`` treats as the end of a line. A reader written
#: in Python — including this suite's own helper — sees a new line after each
#: of them, so each is a way into the playlist for a hand-edited title.
LINE_BREAKERS = ["\n", "\u2028", "\u0085"]


@pytest.mark.parametrize("breaker", LINE_BREAKERS)
def test_a_title_cannot_add_a_line_to_the_playlist(breaker: str) -> None:
    """A manifest is hand-editable, so a title is external input however it got there."""
    built = given(
        track(title=f"Smokestack{breaker}/etc/passwd"),
        index={ISRC: LIBRARY / "Wolf/Moanin'/Smokestack.opus"},
    )
    text = playlist.to_text(built)

    assert [line for line in text.splitlines() if not line.startswith("#")] == [
        "../Wolf/Moanin'/Smokestack.opus"
    ]


@pytest.mark.parametrize("breaker", LINE_BREAKERS)
def test_a_playlist_name_cannot_add_a_line_either(breaker: str) -> None:
    """The name is folded onto its own line, so what it carries stays inert text."""
    document = Manifest(f"Late{breaker}#EXTINF:1,injected", None, None, None, ())

    text = playlist.to_text(
        playlist.build(document, {}, playlist_dir=PLAYLIST_DIR, source="x.json")
    )

    assert not any(line.startswith("#EXTINF") for line in text.splitlines())
    assert "#PLAYLIST:Late #EXTINF:1,injected" in text.splitlines()


@pytest.mark.parametrize(
    "relative",
    [
        "Wolf/Moanin'/Smoke\nstack.opus",
        "Wolf/Moanin'/Smoke\u2028stack.opus",
        "Wolf/Moanin'/Smokestack.opus ",
        # Both of these only bite for audio filed in the Playlists directory
        # itself, where the entry is not prefixed by "../" — which is a layout
        # the relative-path test above deliberately supports.
        "Playlists/ beside-the-playlist.opus",
        "Playlists/#1 Dads Live.opus",
    ],
)
def test_a_path_that_cannot_be_written_on_one_line_is_omitted_not_mangled(relative: str) -> None:
    """A silently wrong entry is worse than a named omission. Both beat a broken file.

    The leading "#" is the quiet one: the playlist parses, the entry is read as
    a comment, and the track count comes back one short with nothing said.
    """
    built = given(track(), index={ISRC: LIBRARY / relative})

    assert built.entries == ()
    assert "Rename the file" in built.omitted[0].reason


def test_a_track_with_no_identity_at_all_never_reaches_the_index() -> None:
    """No ISRC, no title and no artist: there is nothing to look this up by."""
    nameless = replace(track(isrc=None, title=""), artists=())
    built = given(nameless, index={ISRC: LIBRARY / "Wolf/Moanin'/Smokestack.opus"})

    assert built.entries == ()
    assert built.omitted[0].reason == playlist.NO_IDENTITY


def test_a_track_with_no_isrc_is_found_by_its_derived_key() -> None:
    """The failure the second tier exists to end: in the library and unreachable.

    Before this, a recording with no ISRC could be acquired, sit on disk under
    a perfectly good derived key, and be left out of every playlist naming it.
    """
    local = track(isrc=None)
    key = identity.key_for(local)
    assert key is not None
    built = given(local, index={key: LIBRARY / "Wolf/Moanin'/Smokestack.opus"})

    assert [entry.path for entry in built.entries] == ["../Wolf/Moanin'/Smokestack.opus"]
    assert built.omitted == ()


def test_an_isrc_the_library_does_not_have_names_itself_in_the_reason() -> None:
    built = given(track())

    assert ISRC in built.omitted[0].reason


def test_a_hyphenated_isrc_in_a_manifest_still_finds_its_file() -> None:
    """The index is keyed canonically; a hand-edited manifest may not be."""
    built = given(
        track(isrc="US-MC1-57-46289"), index={ISRC: LIBRARY / "Wolf/Moanin'/Smokestack.opus"}
    )

    assert len(built.entries) == 1


def test_an_unknown_duration_is_written_as_unknown() -> None:
    """-1 is what M3U spells "nobody knows"; 0 would be a claim about the track."""
    document = Manifest("Late Night", None, None, None, (_without_duration(),))
    built = playlist.build(
        document,
        {ISRC: LIBRARY / "Wolf/Moanin'/Smokestack.opus"},
        playlist_dir=PLAYLIST_DIR,
        source="late-night.json",
    )

    assert f"#EXTINF:{playlist.UNKNOWN_DURATION}," in playlist.to_text(built)


def test_a_known_duration_is_written_in_whole_seconds() -> None:
    built = given(track(), index={ISRC: LIBRARY / "Wolf/Moanin'/Smokestack.opus"})

    assert "#EXTINF:191,Howlin' Wolf - Smokestack Lightning" in playlist.to_text(built)


def test_the_same_inputs_render_the_same_bytes() -> None:
    """No timestamp, no host, no run counter — idempotency is a property, not a diff."""
    index = {ISRC: LIBRARY / "Wolf/Moanin'/Smokestack.opus"}

    assert playlist.to_text(given(track(), index=index)) == playlist.to_text(
        given(track(), index=index)
    )


def _without_duration() -> Track:
    original = track()
    return Track(
        position=original.position,
        isrc=original.isrc,
        spotify_id=original.spotify_id,
        title=original.title,
        artists=original.artists,
        album=original.album,
        album_artist=original.album_artist,
        duration_ms=None,
        added_at=original.added_at,
    )
