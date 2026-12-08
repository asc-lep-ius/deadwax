"""Reading a YouTube playlist: the parts worth testing one at a time.

The acceptance file drives the whole import through the CLI. This one pins the
two judgements it rests on -- what counts as a playlist URL, and how much of a
video title may be believed -- because both are decisions about somebody else's
text and both are wrong in ways that are invisible downstream.
"""

from __future__ import annotations

import pytest
from conftest import UPLOADS_PLAYLIST_ID, YTDLP_FIXTURES, tool_output

from deadwax.snapshot import youtube

PLAYLIST_URL = f"https://www.youtube.com/playlist?list={UPLOADS_PLAYLIST_ID}"


# --- What counts as a playlist ----------------------------------------------


@pytest.mark.parametrize(
    "raw",
    [
        UPLOADS_PLAYLIST_ID,
        PLAYLIST_URL,
        f"https://youtube.com/playlist?list={UPLOADS_PLAYLIST_ID}",
        # The address bar while a playlist is actually playing.
        f"https://www.youtube.com/watch?v=PlaylistVd2&list={UPLOADS_PLAYLIST_ID}",
        f"https://music.youtube.com/playlist?list={UPLOADS_PLAYLIST_ID}",
        f"  {PLAYLIST_URL}  ",
    ],
)
def test_a_playlist_id_is_read_from_every_shape_a_person_pastes(raw: str) -> None:
    assert youtube.parse_playlist_id(raw) == UPLOADS_PLAYLIST_ID


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "not a playlist",
        # A video id, not a playlist id.
        "PlaylistVd2",
        # A suffix check, not a substring one.
        f"https://notyoutube.com/playlist?list={UPLOADS_PLAYLIST_ID}",
        "https://www.youtube.com/playlist?list=../../etc/passwd",
        "file:///etc/passwd",
    ],
)
def test_anything_that_is_not_a_playlist_is_refused(raw: str) -> None:
    """The value ends up in an argv, so it is checked rather than trusted."""
    assert youtube.parse_playlist_id(raw) is None


def test_the_read_asks_for_no_credentials_and_downloads_nothing() -> None:
    argv = youtube.dump_argv(UPLOADS_PLAYLIST_ID)

    assert "--flat-playlist" in argv
    assert "--dump-json" in argv
    assert "--ignore-config" in argv
    assert "--cookies" not in argv
    assert argv[-1] == PLAYLIST_URL


# --- How much of a video title may be believed ------------------------------


def test_a_splittable_title_yields_an_artist_and_a_title() -> None:
    naming = youtube.split_title("Artist - Track (Official Video)", "Some Channel")

    assert naming.artists == ("Artist",)
    assert naming.title == "Track"
    assert naming.confident


def test_an_unsplittable_title_keeps_the_whole_string() -> None:
    """The issue's own example, and the reason this does not try harder."""
    naming = youtube.split_title("MOONLIGHT SONATA PHONK REMIX [FREE DL]", "phonk uploads")

    assert naming.title == "MOONLIGHT SONATA PHONK REMIX [FREE DL]"
    assert naming.artists == ("phonk uploads",)
    assert not naming.confident


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("Artist – Track", "Track"),
        ("Artist — Track", "Track"),
        ("Artist - Track (Official Music Video)", "Track"),
        ("Artist - Track (Official Audio) [HD]", "Track"),
        ("Artist - Track (Lyrics)", "Track"),
        ("Artist - Track (Visualizer)", "Track"),
    ],
)
def test_a_marker_describing_the_upload_is_not_part_of_the_recording(
    raw: str, expected: str
) -> None:
    """Two uploads of one recording must not become two identities."""
    assert youtube.split_title(raw, None).title == expected


@pytest.mark.parametrize(
    "suffix",
    ["(Remix)", "(Live)", "(Radio Edit)", "(Extended Mix)", "(feat. Someone)", "[FREE DL]"],
)
def test_a_marker_that_says_which_recording_this_is_survives(suffix: str) -> None:
    """Dropping one of these would merge two different tracks into one identity."""
    naming = youtube.split_title(f"Artist - Track {suffix}", None)

    assert naming.title == f"Track {suffix}"


def test_a_hyphen_inside_a_name_is_not_a_separator() -> None:
    """Splitting on a bare hyphen invents an artist out of half a word."""
    naming = youtube.split_title("Jay-Z", "Some Channel")

    assert naming.title == "Jay-Z"
    assert not naming.confident


def test_youtubes_topic_suffix_is_removed_from_a_channel_name() -> None:
    """YouTube's own convention for its auto-generated per-artist channels."""
    naming = youtube.split_title("some caption", "Howlin' Wolf - Topic")

    assert naming.artists == ("Howlin' Wolf",)


@pytest.mark.parametrize("raw", ["- Track", "Artist - ", "-", ""])
def test_a_separator_with_nothing_either_side_is_not_a_split(raw: str) -> None:
    assert not youtube.split_title(raw, None).confident


def test_a_title_that_is_only_a_marker_keeps_its_marker() -> None:
    """Stripping it would leave the track with no name at all."""
    naming = youtube.split_title("Artist - (Official Video)", None)

    assert naming.title


def test_an_unknown_uploader_leaves_the_artist_empty_rather_than_invented() -> None:
    naming = youtube.split_title("some caption", None)

    assert naming.artists == ()


# --- Reading the dump -------------------------------------------------------


def recorded(name: str) -> youtube.Playlist:
    return youtube.parse_dump(tool_output(YTDLP_FIXTURES, f"{name}.jsonl"), UPLOADS_PLAYLIST_ID)


def test_the_playlist_name_comes_from_the_read() -> None:
    playlist = recorded("playlist_public")

    assert playlist.title == "Uploads from Quiet Fixture"
    assert playlist.uploader == "Quiet Fixture"
    assert len(playlist.entries) == 5


def test_an_unavailable_entry_is_kept_rather_than_skipped() -> None:
    playlist = recorded("playlist_with_unavailable")

    assert len(playlist.entries) == 6
    assert [entry.unavailable for entry in playlist.entries] == [
        False,
        False,
        True,
        False,
        False,
        False,
    ]


def test_availability_is_judged_by_the_missing_duration_not_the_placeholder_text() -> None:
    """YouTube's placeholder wording is localised and it drifts. The duration does not."""
    assert youtube.Entry(video_id="x", title="A Real Song", duration_seconds=None).unavailable
    assert not youtube.Entry(
        video_id="x", title="[Deleted video]", duration_seconds=200
    ).unavailable


def test_a_line_that_is_not_json_does_not_stop_the_read() -> None:
    """yt-dlp interleaves the occasional banner with its JSON."""
    playlist = youtube.parse_dump(
        '[youtube:tab] Downloading playlist\n{"id": "PlaylistVd2", "title": "A - B", '
        '"duration": 100}\nnot json at all\n',
        UPLOADS_PLAYLIST_ID,
    )

    assert len(playlist.entries) == 1


def test_a_playlist_with_no_title_still_has_a_name_that_slugifies() -> None:
    playlist = youtube.Playlist(UPLOADS_PLAYLIST_ID, None, None, ())

    assert UPLOADS_PLAYLIST_ID in playlist.name


# --- Into a manifest --------------------------------------------------------


def test_an_imported_track_carries_provenance_and_no_invented_identity() -> None:
    imported = youtube.to_manifest(recorded("playlist_public"))
    track = imported.manifest.tracks[1]

    assert track.isrc is None
    assert track.spotify_id is None
    assert track.youtube_id == "PlaylistVd2"
    assert track.album is None
    assert imported.manifest.source == "youtube"


def test_the_tracks_needing_a_person_are_named_rather_than_counted() -> None:
    imported = youtube.to_manifest(recorded("playlist_with_unavailable"))

    assert [track.position for track in imported.unavailable] == [2]
    assert [track.position for track in imported.needs_naming] == [0, 2]


# --- A channel's branding is not part of the recording ----------------------
#
# Every title below is real, taken from the 292-track playlist that surfaced
# this. Two faults that turn out to be the same fault: a channel signing its
# uploads, and a channel titling as "Track - Series" so the split reads
# backwards.


def test_a_trailing_segment_naming_the_uploader_is_stripped() -> None:
    naming = youtube.split_title(
        "Pete & Bas - Pint and a Fag [Music Video] | GRM Daily", "GRM Daily"
    )

    assert naming.artists == ("Pete & Bas",)
    assert naming.title == "Pint and a Fag"


def test_a_track_series_title_is_not_read_as_artist_track() -> None:
    """The channel's name sat where the split expects the artist."""
    naming = youtube.split_title(
        "VB Longneck (PSY Mix) - SiIvaGunner: King for Another Day Tournament", "SiIvaGunner"
    )

    assert naming.artists == ("SiIvaGunner",)
    assert naming.title == "VB Longneck (PSY Mix)"


def test_a_trailing_segment_that_is_not_the_uploader_is_kept() -> None:
    """Why the rule is gated on the uploader and never on the delimiter.

    A bare pipe rule would eat this "Vol. 1", which is real information about
    which compilation this is.
    """
    naming = youtube.split_title(
        "Fantasy Bard/Tavern Music Compilation || Vol. 1", "Celestial Draconis"
    )

    assert "Vol. 1" in naming.title


def test_a_production_marker_after_a_pipe_is_stripped() -> None:
    assert youtube.split_title("Artist - Track | Official Audio", "Some Channel").title == "Track"


def test_the_uploader_being_the_artist_is_not_mistaken_for_branding() -> None:
    """An artist's own channel is the common case and must not lose its title."""
    naming = youtube.split_title("Pete & Bas - Pint and a Fag", "Pete & Bas")

    assert naming.artists == ("Pete & Bas",)
    assert naming.title == "Pint and a Fag"


def test_a_title_beginning_with_the_channel_name_is_not_branding() -> None:
    """ "Eminem Freestyle" on Eminem's channel is a track, not a signature.

    Matching the channel as a bare prefix would strip the half that says which
    track this is, so the match requires punctuation that starts a subtitle.
    """
    naming = youtube.split_title("Eminem - Eminem Freestyle", "Eminem")

    assert naming.title == "Eminem Freestyle"


def test_a_strip_that_would_empty_the_title_is_refused() -> None:
    """A title that is only the channel's name is all the name there is."""
    naming = youtube.split_title("GRM Daily", "GRM Daily")

    assert naming.title == "GRM Daily"


@pytest.mark.parametrize(
    ("title", "uploader"),
    [
        ("MOONLIGHT SONATA PHONK REMIX [FREE DL]", "phonk uploads"),
        ("Artist - Track (Official Video)", "Some Channel"),
        ("Jay-Z", "Some Channel"),
    ],
)
def test_titles_that_must_be_unaffected(title: str, uploader: str) -> None:
    """The rule only ever removes a segment that names the channel."""
    assert youtube.without_channel_branding(title, uploader) == title
