"""Filling in art for the tracks spotDL never saw, driven through the CLI.

Nothing here opens a socket: ``i.ytimg.com`` is answered from
:class:`conftest.RecordedImages`, which is also how a test says "this address
is refused" rather than "this video has no picture". The two must not look the
same, and telling them apart is most of what this module does.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from conftest import SECONDS_BETWEEN_TRACKS, SILENT_OPUS, AcquireRun, a_jpeg

from deadwax.acquire import thumbnails
from deadwax.acquire.pacing import SECONDS_BETWEEN_VIDEO_FETCHES
from deadwax.command import EXIT_FAILURE, EXIT_OK
from deadwax.library import identity, tagging
from deadwax.snapshot import manifest
from deadwax.snapshot.manifest import SOURCE_YOUTUBE, Manifest, Track

if TYPE_CHECKING:
    from pathlib import Path

    import pytest

ANI_KUNI_VIDEO = "SHfNb6P4vBw"
PLASTIC_VIDEO = "QbFneXcjNz8"


def youtube_track(
    position: int = 0,
    *,
    title: str = "Ani Kuni",
    artist: str = "POLO & PAN",
    video_id: str | None = ANI_KUNI_VIDEO,
    duration_ms: int | None = 187_000,
) -> Track:
    """A row as ``snapshot --from-youtube`` writes one: no ISRC, no album."""
    return Track(
        position=position,
        isrc=None,
        spotify_id=None,
        title=title,
        artists=(artist,),
        album=None,
        album_artist=None,
        duration_ms=duration_ms,
        added_at=None,
        youtube_id=video_id,
    )


def spotify_track(position: int = 0) -> Track:
    return Track(
        position=position,
        isrc="USMC15746289",
        spotify_id="4PTG3Z6ehGkBFwjybzWkR8",
        title="Smokestack Lightning",
        artists=("Howlin' Wolf",),
        album="Moanin' in the Moonlight",
        album_artist="Howlin' Wolf",
        duration_ms=191_000,
        added_at=None,
    )


def given_manifest(run: AcquireRun, stem: str, *tracks: Track) -> Path:
    path = run.manifests / f"{stem}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    manifest.write(path, Manifest(stem, None, "listener", None, tracks, source=SOURCE_YOUTUBE))
    return path


def given_library_file(
    run: AcquireRun, track: Track, *, source: str = "youtube", art: bool = False
) -> Path:
    """Real audio filed where ``layout.index`` will find it by key."""
    key = identity.key_for(track)
    assert key is not None
    path = run.library / f"{track.artists[0]}/Singles/{track.title} [{key}].opus"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(SILENT_OPUS.read_bytes())
    tagging.write_identity(path, key, source=source)
    if art:
        tagging.write_artwork(path, a_jpeg(), mime="image/jpeg", source="spotify-cover")
    return path


def serves_a_thumbnail(run: AcquireRun, video_id: str) -> bytes:
    body = a_jpeg(7000)
    run.images.serves(video_id, "maxresdefault", body)
    return body


# --- the thing this exists for ----------------------------------------------


def test_a_youtube_sourced_file_is_given_the_video_thumbnail(acquire_run: AcquireRun) -> None:
    track = youtube_track()
    given_manifest(acquire_run, "synth-finds", track)
    path = given_library_file(acquire_run, track)
    serves_a_thumbnail(acquire_run, ANI_KUNI_VIDEO)

    assert acquire_run("--artwork", "--download") == EXIT_OK

    assert tagging.has_artwork(path)


def test_the_art_records_that_it_is_a_thumbnail_and_not_a_cover(
    acquire_run: AcquireRun,
) -> None:
    """The whole qualification: these files have no album, and the picture is
    not the release's. Nothing downstream should have to guess which it is."""
    track = youtube_track()
    given_manifest(acquire_run, "synth-finds", track)
    path = given_library_file(acquire_run, track)
    serves_a_thumbnail(acquire_run, ANI_KUNI_VIDEO)

    acquire_run("--artwork", "--download")

    assert tagging.read_field(path, tagging.ARTWORK_SOURCE_FIELD) == "youtube-thumbnail"


def test_an_artwork_run_fetches_no_audio(acquire_run: AcquireRun) -> None:
    """The separation that lets art be fetched on a day the audio path is dead."""
    track = youtube_track()
    given_manifest(acquire_run, "synth-finds", track)
    given_library_file(acquire_run, track)
    serves_a_thumbnail(acquire_run, ANI_KUNI_VIDEO)

    acquire_run("--artwork", "--download")

    assert acquire_run.tools.calls == []


# --- what it leaves alone ---------------------------------------------------


def test_a_file_that_already_has_art_is_not_fetched_again(acquire_run: AcquireRun) -> None:
    """Re-running a filled library must cost nothing; it is what makes the
    backfill resumable after a block."""
    track = youtube_track()
    given_manifest(acquire_run, "synth-finds", track)
    given_library_file(acquire_run, track, art=True)

    assert acquire_run("--artwork", "--download") == EXIT_OK

    assert acquire_run.images.asked == []


def test_a_spotify_sourced_file_is_never_touched(acquire_run: AcquireRun) -> None:
    """spotDL's art is the release cover. Nothing here improves on it."""
    track = spotify_track()
    given_manifest(acquire_run, "mixed", track)
    given_library_file(acquire_run, track, source="spotify")

    assert acquire_run("--artwork", "--download") == EXIT_OK

    assert acquire_run.images.asked == []


def a_searched_file(run: AcquireRun, *, recorded: str | None) -> Path:
    """A file a search chose (#30): its row names no video, and an override written
    since names some other upload, whose thumbnail would be the wrong picture."""
    track = youtube_track(video_id=None)
    given_manifest(run, "requests", track)
    path = given_library_file(run, track, source=tagging.SOURCE_FROM_SEARCH)
    if recorded is not None:
        tagging.write_fields(path, {tagging.VIDEO_ID_FIELD: recorded})
    given_override(run, track, PLASTIC_VIDEO)
    serves_a_thumbnail(run, PLASTIC_VIDEO)
    return path


def test_a_file_a_search_chose_is_given_its_own_videos_thumbnail(
    acquire_run: AcquireRun,
) -> None:
    path = a_searched_file(acquire_run, recorded=ANI_KUNI_VIDEO)
    serves_a_thumbnail(acquire_run, ANI_KUNI_VIDEO)

    assert acquire_run("--artwork", "--download") == EXIT_OK

    assert tagging.has_artwork(path)
    assert acquire_run.images.asked
    assert all(ANI_KUNI_VIDEO in url for url in acquire_run.images.asked)


def test_a_file_a_search_chose_that_records_no_video_is_reported_not_guessed(
    acquire_run: AcquireRun, caplog: pytest.LogCaptureFixture
) -> None:
    path = a_searched_file(acquire_run, recorded=None)

    assert acquire_run("--artwork", "--download") == EXIT_FAILURE

    assert acquire_run.images.asked == []
    assert not tagging.has_artwork(path)
    assert "a search chose this file's video" in caplog.text


def test_the_video_a_file_records_outranks_an_override(acquire_run: AcquireRun) -> None:
    """The video the audio was actually taken from, which no later decision changes."""
    track = youtube_track()
    given_manifest(acquire_run, "synth-finds", track)
    path = given_library_file(acquire_run, track)
    tagging.write_fields(path, {tagging.VIDEO_ID_FIELD: ANI_KUNI_VIDEO})
    given_override(acquire_run, track, PLASTIC_VIDEO)
    serves_a_thumbnail(acquire_run, PLASTIC_VIDEO)
    serves_a_thumbnail(acquire_run, ANI_KUNI_VIDEO)

    assert acquire_run("--artwork", "--download") == EXIT_OK

    assert acquire_run.images.asked
    assert all(ANI_KUNI_VIDEO in url for url in acquire_run.images.asked)


def test_a_track_not_yet_in_the_library_is_reported_rather_than_fetched(
    acquire_run: AcquireRun, caplog: pytest.LogCaptureFixture
) -> None:
    """There is no file to embed into, and this run cannot create one."""
    given_manifest(acquire_run, "synth-finds", youtube_track())

    assert acquire_run("--artwork", "--download") == EXIT_OK

    assert acquire_run.images.asked == []
    assert "1 not in the library yet" in caplog.text


def test_a_dry_run_asks_youtube_for_nothing(acquire_run: AcquireRun) -> None:
    """--download gates an artwork run exactly as it gates an audio one."""
    track = youtube_track()
    given_manifest(acquire_run, "synth-finds", track)
    given_library_file(acquire_run, track)
    serves_a_thumbnail(acquire_run, ANI_KUNI_VIDEO)

    assert acquire_run("--artwork") == EXIT_OK

    assert acquire_run.images.asked == []


def test_one_recording_in_two_playlists_is_fetched_once(acquire_run: AcquireRun) -> None:
    """A cap spent twice on one picture is a cap half wasted."""
    track = youtube_track()
    given_manifest(acquire_run, "synth-finds", track)
    given_manifest(acquire_run, "spookysongs", track)
    given_library_file(acquire_run, track)
    serves_a_thumbnail(acquire_run, ANI_KUNI_VIDEO)

    acquire_run("--artwork", "--download")

    assert len(acquire_run.images.asked) == 1


# --- when YouTube says no ---------------------------------------------------


def test_a_refusal_stops_the_run_rather_than_working_through_it(
    acquire_run: AcquireRun, caplog: pytest.LogCaptureFixture
) -> None:
    first = youtube_track(0)
    second = youtube_track(1, title="Plastic Desires", video_id=PLASTIC_VIDEO)
    given_manifest(acquire_run, "synth-finds", first, second)
    given_library_file(acquire_run, first)
    given_library_file(acquire_run, second)
    acquire_run.images.refuses_everything(thumbnails.Blocked("YouTube answered 429"))

    assert acquire_run("--artwork", "--download") == EXIT_FAILURE

    # One ask, not one per track and not three per track.
    assert len(acquire_run.images.asked) == 1
    assert "stopped early" in caplog.text


def test_a_video_with_no_thumbnail_is_not_a_failure(
    acquire_run: AcquireRun, caplog: pytest.LogCaptureFixture
) -> None:
    """A clean run over a video that simply has no art must not look broken."""
    track = youtube_track()
    given_manifest(acquire_run, "synth-finds", track)
    given_library_file(acquire_run, track)

    assert acquire_run("--artwork", "--download") == EXIT_OK

    assert "1 have no thumbnail" in caplog.text


def test_the_cap_bounds_how_many_images_one_run_fetches(acquire_run: AcquireRun) -> None:
    tracks = [
        # 11 characters, because parse_video_id checks: a YouTube id is a
        # fixed shape and the backfill refuses anything that is not one.
        youtube_track(index, title=f"Track {index}", video_id=f"vid{index:08d}")
        for index in range(4)
    ]
    given_manifest(acquire_run, "synth-finds", *tracks)
    for track in tracks:
        given_library_file(acquire_run, track)
        serves_a_thumbnail(acquire_run, track.youtube_id or "")

    acquire_run("--artwork", "--download", "--limit", "2")

    assert len(acquire_run.images.asked) == 2


# --- art on the way past, during an ordinary download ------------------------


def landed(run: AcquireRun, track: Track) -> Path:
    from deadwax.library import layout

    key = identity.key_for(track)
    assert key is not None
    found = layout.index(run.library)
    assert key in found, f"{key} never reached the library"
    return found[key]


def test_a_directly_fetched_track_arrives_with_art_already_on_it(
    acquire_run: AcquireRun,
) -> None:
    """So the backfill is for the seventeen hundred already on disk, not for
    every track fetched from here on."""
    track = youtube_track()
    given_manifest(acquire_run, "synth-finds", track)
    serves_a_thumbnail(acquire_run, ANI_KUNI_VIDEO)

    assert acquire_run("--download") == EXIT_OK

    path = landed(acquire_run, track)
    assert tagging.has_artwork(path)
    assert tagging.read_field(path, tagging.ARTWORK_SOURCE_FIELD) == "youtube-thumbnail"


def test_a_spotify_sourced_download_is_left_to_spotdl(acquire_run: AcquireRun) -> None:
    """spotDL embeds the release cover itself. Asking for a thumbnail as well
    would be a request spent replacing better art with worse."""
    given_manifest(acquire_run, "mixed", spotify_track())
    acquire_run.tools.serves("MusicVideo1", isrc="USMC15746289")

    acquire_run("--download")

    assert acquire_run.images.asked == []


def test_a_thumbnail_that_cannot_be_fetched_never_costs_the_audio(
    acquire_run: AcquireRun,
) -> None:
    """The file is downloaded and identified before the picture is asked for.
    Discarding it over an empty tag would spend a real fetch to avoid one."""
    track = youtube_track()
    given_manifest(acquire_run, "synth-finds", track)
    acquire_run.images.refuses(
        ANI_KUNI_VIDEO, "maxresdefault", thumbnails.ThumbnailError("connection reset")
    )

    assert acquire_run("--download") == EXIT_OK

    path = landed(acquire_run, track)
    assert not tagging.has_artwork(path)
    # The identity still went on, which is what the file is allowed in for.
    assert tagging.read_field(path, tagging.KEY_FIELD) == identity.key_for(track)


def test_a_refusal_turns_artwork_off_without_stopping_the_audio_run(
    acquire_run: AcquireRun, caplog: pytest.LogCaptureFixture
) -> None:
    """A picture is never worth asking twice for after a refusal, and never
    worth abandoning a working audio run over either."""
    first = youtube_track(0)
    second = youtube_track(1, title="Plastic Desires", video_id=PLASTIC_VIDEO)
    given_manifest(acquire_run, "synth-finds", first, second)
    acquire_run.images.refuses_everything(thumbnails.Blocked("YouTube answered 429"))

    assert acquire_run("--download") == EXIT_OK

    # Both tracks downloaded; the image side asked exactly once and gave up.
    assert len(acquire_run.tools.fetched_directly) == 2
    assert len(acquire_run.images.asked) == 1
    assert "artwork is off for the rest of this run" in caplog.text


# --- an override outranks the manifest, here as in the audio path ------------


def given_override(run: AcquireRun, track: Track, video_id: str) -> None:
    """The record a person writes when the video a manifest names is gone."""
    key = identity.key_for(track)
    assert key is not None
    run.overrides.write_text(
        f"isrc,youtube_id,title\n{key},{video_id},{track.title}\n", encoding="utf-8"
    )


def test_a_pinned_video_is_the_one_whose_thumbnail_is_fetched(
    acquire_run: AcquireRun,
) -> None:
    """The manifest's id is what the audio was *not* taken from once somebody
    has pinned another. i.ytimg.com still serves thumbnails for removed videos,
    so taking the manifest's id here writes a real picture of the wrong upload
    onto the file, tagged as though it belonged."""
    track = youtube_track()
    given_manifest(acquire_run, "synth-finds", track)
    given_library_file(acquire_run, track)
    given_override(acquire_run, track, PLASTIC_VIDEO)
    serves_a_thumbnail(acquire_run, PLASTIC_VIDEO)
    serves_a_thumbnail(acquire_run, ANI_KUNI_VIDEO)

    assert acquire_run("--artwork", "--download") == EXIT_OK

    assert all(PLASTIC_VIDEO in url for url in acquire_run.images.asked)
    assert not any(ANI_KUNI_VIDEO in url for url in acquire_run.images.asked)


def test_a_video_id_that_is_not_one_is_reported_rather_than_fetched(
    acquire_run: AcquireRun, caplog: pytest.LogCaptureFixture
) -> None:
    """A manifest is hand-editable, so a pasted watch URL turns up eventually.
    Without parsing it becomes a nonsense CDN path, a 404, and a silent 'no
    thumbnail' that says nothing about the real cause."""
    track = youtube_track(video_id="https://www.youtube.com/watch?v=" + ANI_KUNI_VIDEO)
    given_manifest(acquire_run, "synth-finds", track)
    given_library_file(acquire_run, track)
    serves_a_thumbnail(acquire_run, ANI_KUNI_VIDEO)

    acquire_run("--artwork", "--download")

    # A URL carrying an id is an id: parsed, not refused.
    assert any(ANI_KUNI_VIDEO in url for url in acquire_run.images.asked)


def test_an_unparseable_video_id_fails_loudly(
    acquire_run: AcquireRun, caplog: pytest.LogCaptureFixture
) -> None:
    track = youtube_track(video_id="not a video id at all")
    given_manifest(acquire_run, "synth-finds", track)
    given_library_file(acquire_run, track)

    assert acquire_run("--artwork", "--download") == EXIT_FAILURE

    assert acquire_run.images.asked == []
    assert "is not a YouTube video id" in caplog.text


def test_the_track_a_blocked_run_stopped_on_is_still_counted(
    acquire_run: AcquireRun, caplog: pytest.LogCaptureFixture
) -> None:
    """Otherwise the report's own numbers disagree with each other under a stop
    message, which is the one moment an operator reads them closely."""
    track = youtube_track()
    given_manifest(acquire_run, "synth-finds", track)
    given_library_file(acquire_run, track)
    acquire_run.images.refuses_everything(thumbnails.Blocked("YouTube answered 429"))

    acquire_run("--artwork", "--download")

    assert "1 track(s) considered" in caplog.text
    assert "1 left for the next run" in caplog.text


# --- where in the sequence the art is fetched --------------------------------


def test_art_is_fetched_only_after_the_file_is_in_the_library(
    acquire_run: AcquireRun,
) -> None:
    """Everything between writing the identity and adopting the file is time
    the file spends tagged in staging, and a file left there is left there for
    good: the next run's `before` set contains it, so `appeared` excludes it,
    and nothing drains staging. A pacer wait plus three HTTP timeouts is up to
    fifty seconds of that window, in a loop that runs unattended for hours."""
    from deadwax.library import layout

    track = youtube_track()
    given_manifest(acquire_run, "synth-finds", track)
    staged_when_asked: list[list[str]] = []

    acquire_run.images.observer = lambda _url: staged_when_asked.append(
        [staged.name for staged in layout.staged(acquire_run.library)]
    )
    serves_a_thumbnail(acquire_run, ANI_KUNI_VIDEO)

    assert acquire_run("--download") == EXIT_OK

    # Staging was empty at the moment the image was asked for: the file had
    # already been adopted into the library.
    assert staged_when_asked == [[]]
    assert tagging.has_artwork(landed(acquire_run, track))


def test_a_directly_fetched_track_now_costs_the_same_pacing_as_a_searched_one(
    acquire_run: AcquireRun,
) -> None:
    """A track carrying its own video id is fetched without searching, so it
    used to spend one pacer wait where a Spotify-sourced track spends two --
    the same --limit buying half the pause once five YouTube-sourced playlists
    went in. The thumbnail fetch draws on the same pacer, so both paths now
    cost two waits per track, and the second download also waits out the
    video ceiling (#23)."""
    first = youtube_track(0)
    second = youtube_track(1, title="Plastic Desires", video_id=PLASTIC_VIDEO)
    given_manifest(acquire_run, "synth-finds", first, second)
    serves_a_thumbnail(acquire_run, ANI_KUNI_VIDEO)
    serves_a_thumbnail(acquire_run, PLASTIC_VIDEO)

    acquire_run("--download")

    # Download at 0, thumbnail a gap later, the second download held until the
    # ceiling allows it, and its thumbnail a gap after that.
    assert acquire_run.clock.now == SECONDS_BETWEEN_VIDEO_FETCHES + SECONDS_BETWEEN_TRACKS
