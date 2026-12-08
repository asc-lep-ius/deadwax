"""Finding and swapping the performance cuts already in the library (#51).

AcoustID's answers are the real ones under fixtures/acoustid; oEmbed's answer
for the Wannabe upload under fixtures/oembed is a real one's shape with an
invented video, show and channel; and 400 is what YouTube really answered for
an id it does not know.
"""

from __future__ import annotations

import json
import logging
import shutil
import sqlite3
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from conftest import SILENT_OPUS, YTDLP_FIXTURES, AcquireRun, FakeClock, tool_output

from deadwax.acquire import pacing, versions
from deadwax.acquire.overrides import Override
from deadwax.acquire.pacing import Pacer
from deadwax.acquire.versions import Verdict
from deadwax.command import EXIT_FAILURE, EXIT_OK
from deadwax.library import acoustid, layout, tagging
from deadwax.resolve.musicbrainz import RateLimiter
from deadwax.snapshot import manifest
from deadwax.snapshot import transport as transport_module
from deadwax.snapshot.jsonread import as_object
from deadwax.snapshot.manifest import Manifest, Track
from deadwax.snapshot.transport import SpotifyError, SpotifyHTTPError

if TYPE_CHECKING:
    from collections.abc import Mapping

    from deadwax.snapshot.jsonread import JsonObject

FIXTURES = Path(__file__).parent / "fixtures"

WANNABE_ISRC = "GBAAA9600008"
WANNABE_MBID = "5ea9b1c8-f786-474a-897b-544573e87a7c"
PERFORMANCE_VIDEO = "PerfWannabe"
TOPIC_VIDEO = "TopicWannab"
BILLY_BOY_ISRC = "QZ8LD1955670"
BILLY_BOY_MBID = "96265f22-98a5-4742-86e9-0436d8aac4ef"

BREAKFAST_IN_HELL_ISRC = "USASN1102377"

#: Fingerprints are opaque to this module; these only have to differ.
WANNABE_PRINT = "AQADwannabe"
BILLY_BOY_PRINT = "AQADbillyboy"
BREAKFAST_IN_HELL_PRINT = "AQADbreakfast"


def acoustid_recorded(name: str) -> JsonObject:
    path = FIXTURES / "acoustid" / f"{name}.json"
    return as_object(json.loads(path.read_text(encoding="utf-8")))


def oembed_recorded(video_id: str) -> JsonObject:
    path = FIXTURES / "oembed" / f"{video_id}.json"
    return as_object(json.loads(path.read_text(encoding="utf-8")))


class Upstreams:
    """AcoustID and oEmbed behind one transport, answering from recordings."""

    def __init__(self) -> None:
        self.by_print: dict[str, JsonObject] = {
            WANNABE_PRINT: acoustid_recorded("lookup_wannabe_performance"),
            BILLY_BOY_PRINT: acoustid_recorded("lookup_billy_boy"),
            BREAKFAST_IN_HELL_PRINT: acoustid_recorded("lookup_breakfast_in_hell"),
        }
        self.titles: dict[str, JsonObject | SpotifyError] = {
            PERFORMANCE_VIDEO: oembed_recorded(PERFORMANCE_VIDEO),
        }
        self.looked_up: list[str] = []
        self.oembed: list[str] = []

    def request(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        form: Mapping[str, str] | None = None,
    ) -> JsonObject:
        if url == acoustid.API_URL:
            printed = (form or {})["fingerprint"]
            self.looked_up.append(printed)
            return self.by_print.get(printed, acoustid_recorded("lookup_wannabe_performance"))
        video_id = url.rpartition("=")[2]
        self.oembed.append(video_id)
        answer = self.titles.get(video_id, SpotifyHTTPError(400, url, "Bad Request"))
        if isinstance(answer, SpotifyError):
            raise answer
        return answer


def studio(track: Track | None = None, **changes: object) -> Track:
    base = track or Track(
        position=0,
        isrc=WANNABE_ISRC,
        spotify_id="1Je1IMUlBXcx1Fz0WE7oPT",
        title="Wannabe",
        artists=("Spice Girls",),
        album="Spice",
        album_artist="Spice Girls",
        duration_ms=173_026,
        added_at="2023-12-23T12:59:27Z",
    )
    return replace(base, **changes)  # type: ignore[arg-type]


def billy_boy() -> Track:
    return studio(
        isrc=BILLY_BOY_ISRC,
        spotify_id="2Je1IMUlBXcx1Fz0WE7oPT",
        title="Billy Boy",
        artists=("$NOT",),
        album="Billy Boy",
        duration_ms=136_000,
    )


def breakfast_in_hell(album: str = "Sorrow & Smoke") -> Track:
    return studio(
        isrc=BREAKFAST_IN_HELL_ISRC,
        spotify_id="3Je1IMUlBXcx1Fz0WE7oPT",
        title="Breakfast in Hell",
        artists=("Slaid Cleaves",),
        album=album,
        duration_ms=447_000,
    )


def given_manifest(directory: Path, *tracks: Track, stem: str = "bangers") -> Path:
    path = directory / f"{stem}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    manifest.write(path, Manifest(stem, "spotify-id", "listener", "snap", tracks))
    return path


def given_file(library: Path, relative: str, **fields: str) -> Path:
    """Real audio, tagged the way the library's files are."""
    path = library / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(SILENT_OPUS, path)
    tagging.write_fields(path, dict(fields))
    return path


def given_wannabe(library: Path) -> Path:
    return given_file(
        library,
        f"Spice Girls/Spice/Wannabe [{WANNABE_ISRC}].opus",
        deadwax_fingerprint=WANNABE_PRINT,
        musicbrainz_trackid=WANNABE_MBID,
        comment=f"https://music.youtube.com/watch?v={PERFORMANCE_VIDEO}",
    )


def given_billy_boy(library: Path) -> Path:
    return given_file(
        library,
        f"$NOT/Billy Boy/Billy Boy [{BILLY_BOY_ISRC}].opus",
        deadwax_fingerprint=BILLY_BOY_PRINT,
        musicbrainz_trackid=BILLY_BOY_MBID,
        comment="https://music.youtube.com/watch?v=BillyBoyVid",
    )


def given_breakfast_in_hell(library: Path) -> Path:
    return given_file(
        library,
        f"Slaid Cleaves/Sorrow & Smoke/Breakfast in Hell [{BREAKFAST_IN_HELL_ISRC}].opus",
        deadwax_fingerprint=BREAKFAST_IN_HELL_PRINT,
        comment="https://music.youtube.com/watch?v=Bxl4ELxBxNo",
    )


def check(
    tmp_path: Path,
    upstreams: Upstreams,
    *,
    download: bool,
    limit: int = 0,
    pinned: Mapping[str, Override] | None = None,
) -> versions.Report:
    found, failed = versions.subjects(
        sorted((tmp_path / "manifests").glob("*.json")), tmp_path / "library", pinned or {}
    )
    assert failed == []
    clock = FakeClock()
    titles = (
        versions.TitleLookup(
            upstreams,
            Pacer(versions.SECONDS_BETWEEN_TITLE_LOOKUPS, sleep=clock.sleep, clock=clock),
        )
        if download
        else None
    )
    client = acoustid.Client(
        "the-key", upstreams, limiter=RateLimiter(0, sleep=clock.sleep, clock=clock)
    )
    with versions.Cache(tmp_path / "cache" / "versions.sqlite") as cache:
        return versions.Check(client=client, cache=cache, titles=titles, limit=limit).run(found)


def verdict_of(report: versions.Report, key: str) -> versions.Row:
    [row] = [row for row in report.rows if row.key == key]
    return row


# --- the check ----------------------------------------------------------------


def test_a_file_acoustid_confirms_is_settled_without_asking_youtube(tmp_path: Path) -> None:
    """Scenario: The check confirms a studio file and leaves it alone."""
    given_manifest(tmp_path / "manifests", billy_boy())
    given_billy_boy(tmp_path / "library")
    upstreams = Upstreams()

    report = check(tmp_path, upstreams, download=True)

    assert verdict_of(report, BILLY_BOY_ISRC).verdict is Verdict.CONFIRMED
    assert upstreams.oembed == []


def test_an_unknown_file_is_settled_by_its_title(tmp_path: Path) -> None:
    """Scenario: An unknown file is settled by its title, slowly."""
    given_manifest(tmp_path / "manifests", studio())
    given_wannabe(tmp_path / "library")
    upstreams = Upstreams()

    report = check(tmp_path, upstreams, download=True)

    row = verdict_of(report, WANNABE_ISRC)
    assert row.verdict is Verdict.PERFORMANCE
    assert "Full Performance from LATE SET" in row.evidence
    assert row.video_id == PERFORMANCE_VIDEO
    assert upstreams.oembed == [PERFORMANCE_VIDEO]


def test_a_second_check_asks_nobody_anything(tmp_path: Path) -> None:
    given_manifest(tmp_path / "manifests", studio(), billy_boy())
    given_wannabe(tmp_path / "library")
    given_billy_boy(tmp_path / "library")
    first = Upstreams()
    check(tmp_path, first, download=True)

    again = Upstreams()
    report = check(tmp_path, again, download=True)

    assert again.looked_up == []
    assert again.oembed == []
    assert verdict_of(report, WANNABE_ISRC).verdict is Verdict.PERFORMANCE


def test_a_dry_check_never_asks_youtube(tmp_path: Path) -> None:
    given_manifest(tmp_path / "manifests", studio())
    given_wannabe(tmp_path / "library")
    upstreams = Upstreams()

    report = check(tmp_path, upstreams, download=False)

    assert upstreams.oembed == []
    assert verdict_of(report, WANNABE_ISRC).verdict is Verdict.UNKNOWN
    assert report.awaiting_title == 1


def test_the_limit_caps_title_lookups(tmp_path: Path) -> None:
    second = studio(isrc="GBAAA9600009", title="Wannabe 2")
    given_manifest(tmp_path / "manifests", studio(), second)
    given_wannabe(tmp_path / "library")
    given_file(
        tmp_path / "library",
        "Spice Girls/Spice/Wannabe 2 [GBAAA9600009].opus",
        deadwax_fingerprint="AQADother",
        comment="https://music.youtube.com/watch?v=OtherVideo1",
    )
    upstreams = Upstreams()

    report = check(tmp_path, upstreams, download=True, limit=1)

    assert len(upstreams.oembed) == 1
    assert report.awaiting_title == 1


def test_a_refusal_stops_the_check_and_keeps_what_it_had(tmp_path: Path) -> None:
    given_manifest(tmp_path / "manifests", studio())
    given_wannabe(tmp_path / "library")
    upstreams = Upstreams()
    upstreams.titles[PERFORMANCE_VIDEO] = SpotifyHTTPError(429, "oembed", "Too Many Requests")

    report = check(tmp_path, upstreams, download=True)

    assert report.stopped is not None
    assert "429" in report.stopped
    assert report.rows == ()


def test_a_403_stops_the_run_once_and_the_next_walks_past_the_video(tmp_path: Path) -> None:
    """Some videos answer 403 for good. One must not freeze every later check at itself."""
    given_manifest(tmp_path / "manifests", studio(), billy_boy())
    given_wannabe(tmp_path / "library")
    given_billy_boy(tmp_path / "library")
    first = Upstreams()
    first.titles[PERFORMANCE_VIDEO] = SpotifyHTTPError(403, "oembed", "Forbidden")
    first.by_print[BILLY_BOY_PRINT] = acoustid_recorded("lookup_wannabe_performance")

    stopped = check(tmp_path, first, download=True)

    assert stopped.stopped is not None
    assert "403" in stopped.stopped

    again = Upstreams()
    again.titles[PERFORMANCE_VIDEO] = SpotifyHTTPError(403, "oembed", "Forbidden")
    again.by_print[BILLY_BOY_PRINT] = acoustid_recorded("lookup_wannabe_performance")
    report = check(tmp_path, again, download=True)

    assert report.stopped is None
    assert PERFORMANCE_VIDEO not in again.oembed
    row = verdict_of(report, WANNABE_ISRC)
    assert row.verdict is Verdict.UNKNOWN
    assert "refused to describe" in row.evidence
    # The file after it is reached at last, which is the point.
    assert again.oembed == ["BillyBoyVid"]


def test_a_429_remembers_nothing_about_the_video(tmp_path: Path) -> None:
    given_manifest(tmp_path / "manifests", studio())
    given_wannabe(tmp_path / "library")
    refused = Upstreams()
    refused.titles[PERFORMANCE_VIDEO] = SpotifyHTTPError(429, "oembed", "Too Many Requests")
    check(tmp_path, refused, download=True)

    again = Upstreams()
    report = check(tmp_path, again, download=True)

    assert again.oembed == [PERFORMANCE_VIDEO]
    assert verdict_of(report, WANNABE_ISRC).verdict is Verdict.PERFORMANCE


class Timed(Upstreams):
    """:class:`Upstreams`, noting the clock at every title lookup."""

    def __init__(self, clock: FakeClock) -> None:
        super().__init__()
        self._clock = clock
        self.asked_at: list[float] = []

    def request(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        form: Mapping[str, str] | None = None,
    ) -> JsonObject:
        if url != acoustid.API_URL:
            self.asked_at.append(self._clock())
        return super().request(method, url, headers=headers, form=form)


def test_title_lookups_are_paced_well_apart(tmp_path: Path) -> None:
    """The owner asked for YouTube to be asked slowly. This is the number that holds it."""
    assert versions.SECONDS_BETWEEN_TITLE_LOOKUPS >= 15
    second = studio(isrc="GBAAA9600009", title="Wannabe 2")
    given_manifest(tmp_path / "manifests", studio(), second)
    given_wannabe(tmp_path / "library")
    given_file(
        tmp_path / "library",
        "Spice Girls/Spice/Wannabe 2 [GBAAA9600009].opus",
        deadwax_fingerprint="AQADother",
        comment="https://music.youtube.com/watch?v=OtherVideo1",
    )
    clock = FakeClock()
    upstreams = Timed(clock)
    found, _ = versions.subjects(
        sorted((tmp_path / "manifests").glob("*.json")), tmp_path / "library", {}
    )
    titles = versions.TitleLookup(
        upstreams, versions.default_title_pacer(sleep=clock.sleep, clock=clock)
    )
    client = acoustid.Client("k", upstreams, limiter=RateLimiter(0, sleep=clock.sleep, clock=clock))
    with versions.Cache(tmp_path / "versions.sqlite") as cache:
        versions.Check(client=client, cache=cache, titles=titles, limit=0).run(found)

    first, then = upstreams.asked_at
    assert then - first >= versions.SECONDS_BETWEEN_TITLE_LOOKUPS


def test_a_video_youtube_no_longer_describes_stays_unknown(tmp_path: Path) -> None:
    given_manifest(tmp_path / "manifests", studio())
    given_wannabe(tmp_path / "library")
    upstreams = Upstreams()
    del upstreams.titles[PERFORMANCE_VIDEO]

    report = check(tmp_path, upstreams, download=True)

    row = verdict_of(report, WANNABE_ISRC)
    assert row.verdict is Verdict.UNKNOWN
    assert "no longer describes" in row.evidence


def test_audio_acoustid_knows_only_as_live_is_flagged(tmp_path: Path) -> None:
    """Scenario: The check finds a live cut from its audio without asking YouTube."""
    given_manifest(tmp_path / "manifests", studio())
    given_wannabe(tmp_path / "library")
    upstreams = Upstreams()
    upstreams.by_print[WANNABE_PRINT] = {
        "status": "ok",
        "results": [
            {
                "score": 0.97,
                "recordings": [
                    {
                        "id": "aaaaaaaa-0000-0000-0000-000000000001",
                        "title": "Wannabe",
                        "releasegroups": [{"type": "Album", "secondarytypes": ["Live"]}],
                    }
                ],
            }
        ],
    }

    report = check(tmp_path, upstreams, download=True)

    row = verdict_of(report, WANNABE_ISRC)
    assert row.verdict is Verdict.LIVE
    assert "live albums" in row.evidence
    assert upstreams.oembed == []


def test_a_live_album_the_manifest_names_is_not_the_wrong_cut(tmp_path: Path) -> None:
    """Scenario: The manifest's album is the live release AcoustID found (#57)."""
    given_manifest(tmp_path / "manifests", breakfast_in_hell())
    given_breakfast_in_hell(tmp_path / "library")
    upstreams = Upstreams()

    report = check(tmp_path, upstreams, download=True)

    row = verdict_of(report, BREAKFAST_IN_HELL_ISRC)
    assert row.verdict is Verdict.CONFIRMED
    assert not row.flagged
    assert upstreams.oembed == []


def test_the_same_audio_under_a_studio_album_is_still_flagged(tmp_path: Path) -> None:
    """Scenario: A studio album's file that matches only a live album is still flagged."""
    given_manifest(tmp_path / "manifests", breakfast_in_hell(album="Wishbones"))
    given_breakfast_in_hell(tmp_path / "library")

    report = check(tmp_path, Upstreams(), download=True)

    assert verdict_of(report, BREAKFAST_IN_HELL_ISRC).verdict is Verdict.LIVE


def given_cached_before_57(tmp_path: Path, printed: str, types: list[str]) -> None:
    """A cache row as #51 wrote it: each release group only as its secondary types."""
    stored = [
        {
            "recording_id": "4dc42fb1-0836-4d53-ad01-06c6dc5cf952",
            "title": "Breakfast in Hell",
            "score": 0.99,
            "release_groups": [types],
        }
    ]
    with versions.Cache(tmp_path / "cache" / "versions.sqlite") as cache:
        cache.keep_matches(printed, ())
    with sqlite3.connect(tmp_path / "cache" / "versions.sqlite") as db:
        db.execute("UPDATE acoustid SET matches = ?", (json.dumps(stored),))


def test_a_cached_answer_keeps_its_release_groups_titled_or_not(tmp_path: Path) -> None:
    matches = (
        acoustid.Match(
            "4dc42fb1-0836-4d53-ad01-06c6dc5cf952",
            None,
            0.99,
            (
                acoustid.ReleaseGroup("Sorrow and Smoke", ("Live",)),
                acoustid.ReleaseGroup(None, ("Live",)),
                acoustid.ReleaseGroup("Wishbones"),
            ),
        ),
    )

    with versions.Cache(tmp_path / "versions.sqlite") as cache:
        cache.keep_matches(BREAKFAST_IN_HELL_PRINT, matches)
    with versions.Cache(tmp_path / "versions.sqlite") as cache:
        assert cache.matches(BREAKFAST_IN_HELL_PRINT) == matches


def test_a_cached_live_answer_without_album_titles_is_asked_again(tmp_path: Path) -> None:
    """The titles decide a live verdict now, and #51's cache never kept them."""
    given_manifest(tmp_path / "manifests", breakfast_in_hell())
    given_breakfast_in_hell(tmp_path / "library")
    given_cached_before_57(tmp_path, BREAKFAST_IN_HELL_PRINT, ["Live"])
    upstreams = Upstreams()

    report = check(tmp_path, upstreams, download=False)

    assert upstreams.looked_up == [BREAKFAST_IN_HELL_PRINT]
    assert verdict_of(report, BREAKFAST_IN_HELL_ISRC).verdict is Verdict.CONFIRMED
    again = Upstreams()
    check(tmp_path, again, download=False)
    assert again.looked_up == []


def test_a_cached_answer_with_no_live_album_is_still_used(tmp_path: Path) -> None:
    given_manifest(tmp_path / "manifests", breakfast_in_hell(album="Wishbones"))
    given_breakfast_in_hell(tmp_path / "library")
    given_cached_before_57(tmp_path, BREAKFAST_IN_HELL_PRINT, [])
    upstreams = Upstreams()

    report = check(tmp_path, upstreams, download=False)

    assert upstreams.looked_up == []
    assert verdict_of(report, BREAKFAST_IN_HELL_ISRC).verdict is Verdict.CONFIRMED


@pytest.mark.parametrize(
    ("track", "pinned", "reason"),
    [
        (studio(youtube_id=PERFORMANCE_VIDEO, spotify_id=None), {}, "the playlist named video"),
        (studio(), {WANNABE_ISRC: Override(WANNABE_ISRC, TOPIC_VIDEO)}, "pinned to"),
        (studio(title="Wannabe - Live at Wembley"), {}, "names a live"),
        (studio(album="Live at Wembley"), {}, "names a live"),
    ],
    ids=["playlist-named", "pinned", "live-title", "live-album"],
)
def test_a_video_somebody_chose_is_not_second_guessed(
    tmp_path: Path, track: Track, pinned: Mapping[str, Override], reason: str
) -> None:
    """Scenario: A video chosen by a person or a playlist is not second-guessed."""
    given_manifest(tmp_path / "manifests", track)
    given_wannabe(tmp_path / "library")
    upstreams = Upstreams()

    report = check(tmp_path, upstreams, download=True, pinned=pinned)

    row = verdict_of(report, WANNABE_ISRC)
    assert row.verdict is Verdict.EXEMPT
    assert reason in row.evidence
    assert upstreams.looked_up == []
    assert upstreams.oembed == []


def test_a_row_naming_the_video_in_another_playlist_exempts_the_recording(
    tmp_path: Path,
) -> None:
    given_manifest(tmp_path / "manifests", studio(), stem="a")
    given_manifest(
        tmp_path / "manifests", studio(youtube_id=PERFORMANCE_VIDEO, spotify_id=None), stem="b"
    )
    given_wannabe(tmp_path / "library")

    report = check(tmp_path, Upstreams(), download=True)

    assert verdict_of(report, WANNABE_ISRC).verdict is Verdict.EXEMPT


def test_a_recording_two_playlists_share_is_checked_once(tmp_path: Path) -> None:
    given_manifest(tmp_path / "manifests", studio(), stem="a")
    given_manifest(tmp_path / "manifests", studio(), stem="b")
    given_wannabe(tmp_path / "library")
    upstreams = Upstreams()

    report = check(tmp_path, upstreams, download=True)

    assert len(report.rows) == 1
    assert upstreams.oembed == [PERFORMANCE_VIDEO]


def test_the_report_puts_flagged_rows_first_and_reads_back_only_those(tmp_path: Path) -> None:
    given_manifest(tmp_path / "manifests", billy_boy(), studio())
    given_wannabe(tmp_path / "library")
    given_billy_boy(tmp_path / "library")
    report = check(tmp_path, Upstreams(), download=True)
    path = tmp_path / "versions.csv"

    versions.save(path, report.rows)

    lines = path.read_text(encoding="utf-8").splitlines()
    assert lines[0].split(",")[:2] == ["key", "verdict"]
    assert lines[1].startswith(f"{WANNABE_ISRC},performance,")
    [flagged] = versions.flagged(path)
    assert flagged.key == WANNABE_ISRC
    assert flagged.video_id == PERFORMANCE_VIDEO


# --- the swap -----------------------------------------------------------------


def test_swapping_into_the_same_container_keeps_the_path(tmp_path: Path) -> None:
    library = tmp_path / "library"
    old = given_file(library, "Spice Girls/Spice/Wannabe [GBAAA9600008].opus", note="old")
    staged = given_file(layout.staging_root(library), "Spice Girls/Spice/Wannabe.opus", note="new")

    landed = layout.swap(library, staged, WANNABE_ISRC, old)

    assert landed == old
    assert tagging.read_field(old, "note") == "new"
    assert not staged.exists()


def test_swapping_into_another_container_lands_before_the_old_file_goes(tmp_path: Path) -> None:
    library = tmp_path / "library"
    old = given_file(library, "Spice Girls/Spice/Wannabe [GBAAA9600008].ogg", note="old")
    staged = given_file(layout.staging_root(library), "Spice Girls/Spice/Wannabe.opus", note="new")

    landed = layout.swap(library, staged, WANNABE_ISRC, old)

    assert landed == library / "Spice Girls/Spice/Wannabe [GBAAA9600008].opus"
    assert tagging.read_field(landed, "note") == "new"
    assert not old.exists()


def given_flagged_wannabe(
    run: AcquireRun, *, verdict: Verdict = Verdict.PERFORMANCE, video_id: str = PERFORMANCE_VIDEO
) -> tuple[Path, Path]:
    """The library's Wannabe, and a versions.csv flagging it. Returns both paths."""
    given_manifest(run.manifests, studio())
    old = given_wannabe(run.library)
    tagging.write_fields(old, {"note": "the performance"})
    report = run.manifests.parent / "versions.csv"
    versions.save(
        report,
        [
            versions.Row(
                key=WANNABE_ISRC,
                verdict=verdict,
                evidence="the upload is a performance",
                video_id=video_id,
                path=str(old),
                title="Spice Girls - Wannabe",
                manifest=str(run.manifests / "bangers.json"),
            )
        ],
    )
    return old, report


def test_a_swap_keeps_the_path_and_refuses_the_old_upload(acquire_run: AcquireRun) -> None:
    """Scenario: A swap keeps the path."""
    old, report = given_flagged_wannabe(acquire_run)
    manifest_bytes = (acquire_run.manifests / "bangers.json").read_bytes()
    acquire_run.tools.answers_search_with(tool_output(YTDLP_FIXTURES, "search_wannabe.jsonl"))
    acquire_run.tools.serves(TOPIC_VIDEO, WANNABE_ISRC)

    status = acquire_run("--replace-versions", "--versions", str(report), "--download")

    assert status == EXIT_OK
    assert acquire_run.tools.attempted == [TOPIC_VIDEO]
    assert tagging.read_field(old, "note") is None
    assert tagging.read_isrc(old) == WANNABE_ISRC
    assert layout.index(acquire_run.library) == {WANNABE_ISRC: old}
    assert layout.staged(acquire_run.library) == []
    assert (acquire_run.manifests / "bangers.json").read_bytes() == manifest_bytes


def test_the_upload_the_wrong_file_came_from_is_never_chosen_again(
    acquire_run: AcquireRun,
) -> None:
    """A live cut AcoustID caught can have a clean title, and pass every other check."""
    _, report = given_flagged_wannabe(acquire_run, verdict=Verdict.LIVE, video_id=TOPIC_VIDEO)
    acquire_run.tools.answers_search_with(tool_output(YTDLP_FIXTURES, "search_wannabe.jsonl"))
    acquire_run.tools.serves("VideoWannab", WANNABE_ISRC)

    status = acquire_run("--replace-versions", "--versions", str(report), "--download")

    assert status == EXIT_OK
    assert acquire_run.tools.attempted == ["VideoWannab"]


def test_a_dry_swap_fetches_and_changes_nothing_and_names_each_swap(
    acquire_run: AcquireRun, caplog: pytest.LogCaptureFixture
) -> None:
    old, report = given_flagged_wannabe(acquire_run)

    status = acquire_run("--replace-versions", "--versions", str(report))

    assert status == EXIT_OK
    assert acquire_run.tools.calls == []
    assert tagging.read_field(old, "note") == "the performance"
    assert f"Wannabe — Spice Girls — over {old}" in caplog.text


def test_a_replacement_that_is_the_same_audio_is_not_a_swap(
    acquire_run: AcquireRun, caplog: pytest.LogCaptureFixture
) -> None:
    """Another upload of the live cut, under a clean title: kept, and said so."""
    old, report = given_flagged_wannabe(acquire_run, verdict=Verdict.LIVE, video_id="")
    # fpcalc on, answering every file with the fingerprint the old file carries.
    acquire_run.tools.fingerprints = {}
    tagging.write_fields(old, {tagging.FINGERPRINT_FIELD: "AQADtGENERIC"})
    acquire_run.tools.answers_search_with(tool_output(YTDLP_FIXTURES, "search_wannabe.jsonl"))
    acquire_run.tools.serves(TOPIC_VIDEO, WANNABE_ISRC)

    status = acquire_run("--replace-versions", "--versions", str(report), "--download")

    assert status == EXIT_OK
    assert acquire_run.tools.attempted == [TOPIC_VIDEO]
    assert tagging.read_field(old, "note") == "the performance"
    assert layout.staged(acquire_run.library) == []
    assert "same audio" in caplog.text


def test_no_acceptable_replacement_keeps_the_file(
    acquire_run: AcquireRun, caplog: pytest.LogCaptureFixture
) -> None:
    """Scenario: No acceptable replacement."""
    old, report = given_flagged_wannabe(acquire_run)
    performance = tool_output(YTDLP_FIXTURES, "search_wannabe.jsonl").splitlines()[0]
    acquire_run.tools.answers_search_with(performance + "\n")

    status = acquire_run("--replace-versions", "--versions", str(report), "--download")

    assert status == EXIT_OK
    assert acquire_run.tools.attempted == []
    assert tagging.read_field(old, "note") == "the performance"
    assert "were left as they are" in caplog.text


def test_a_row_deleted_from_the_report_is_kept(acquire_run: AcquireRun) -> None:
    _, report = given_flagged_wannabe(acquire_run)
    versions.save(report, [])

    assert acquire_run("--replace-versions", "--versions", str(report), "--download") == EXIT_OK

    assert acquire_run.tools.calls == []


# --- one client at a time -----------------------------------------------------


def test_a_second_youtube_client_is_refused_and_sends_nothing(
    acquire_run: AcquireRun, caplog: pytest.LogCaptureFixture
) -> None:
    """Scenario: Two YouTube clients at once."""
    given_manifest(acquire_run.manifests, studio())

    with pacing.one_client(acquire_run.library):
        status = acquire_run("--download")

    assert status == EXIT_FAILURE
    assert acquire_run.tools.calls == []
    assert pacing.LOCK_SUFFIX in caplog.text


def test_two_spellings_of_one_library_are_one_lock(tmp_path: Path) -> None:
    real = tmp_path / "library"
    real.mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(real)

    with pacing.one_client(real), pytest.raises(pacing.ClientBusy):  # noqa: SIM117
        with pacing.one_client(alias):
            pass


def test_a_lock_that_cannot_be_written_is_a_clear_error(tmp_path: Path) -> None:
    blocked = tmp_path / "not-a-directory"
    blocked.write_text("a file where the library's parent should be", encoding="utf-8")

    with pytest.raises(pacing.ClientBusy, match="cannot take the YouTube lock"):  # noqa: SIM117
        with pacing.one_client(blocked / "library"):
            pass


def test_a_dry_run_needs_no_lock(acquire_run: AcquireRun) -> None:
    given_manifest(acquire_run.manifests, studio())

    with pacing.one_client(acquire_run.library):
        assert acquire_run() == EXIT_OK


def test_the_lock_is_released_when_a_run_ends(acquire_run: AcquireRun) -> None:
    given_manifest(acquire_run.manifests, studio())
    acquire_run.tools.answers_search_with(tool_output(YTDLP_FIXTURES, "search_wannabe.jsonl"))
    acquire_run.tools.serves(TOPIC_VIDEO, WANNABE_ISRC)
    assert acquire_run("--download") == EXIT_OK

    with pacing.one_client(acquire_run.library):
        pass


# --- the check, end to end ----------------------------------------------------


@pytest.fixture
def upstreams(monkeypatch: pytest.MonkeyPatch) -> Upstreams:
    """Every transport the check builds answers from the recordings, and no pacer waits."""
    recorded = Upstreams()
    clock = FakeClock()

    def transport(**_: object) -> Upstreams:
        return recorded

    monkeypatch.setattr(transport_module, "UrllibTransport", transport)
    monkeypatch.setattr(
        versions,
        "default_title_pacer",
        lambda: Pacer(versions.SECONDS_BETWEEN_TITLE_LOOKUPS, sleep=clock.sleep, clock=clock),
    )
    return recorded


def with_acoustid_key(run: AcquireRun) -> None:
    with run.env_file.open("a", encoding="utf-8") as handle:
        handle.write(f"{acoustid.KEY_VARIABLE}=the-key\n")


def test_the_check_writes_the_report_and_says_what_to_do_next(
    acquire_run: AcquireRun, upstreams: Upstreams, caplog: pytest.LogCaptureFixture, tmp_path: Path
) -> None:
    with_acoustid_key(acquire_run)
    given_manifest(acquire_run.manifests, studio(), billy_boy())
    given_wannabe(acquire_run.library)
    given_billy_boy(acquire_run.library)
    report = tmp_path / "versions.csv"
    caplog.set_level(logging.INFO)

    status = acquire_run(
        "--check-versions",
        "--download",
        "--versions",
        str(report),
        "--versions-cache",
        str(tmp_path / "versions.sqlite"),
    )

    assert status == EXIT_OK
    assert [row.key for row in versions.flagged(report)] == [WANNABE_ISRC]
    assert upstreams.oembed == [PERFORMANCE_VIDEO]
    assert acquire_run.tools.calls == []
    assert "--replace-versions" in caplog.text


def test_the_check_without_a_key_says_where_to_get_one(
    acquire_run: AcquireRun, upstreams: Upstreams, caplog: pytest.LogCaptureFixture
) -> None:
    given_manifest(acquire_run.manifests, studio())

    assert acquire_run("--check-versions") == EXIT_FAILURE

    assert "acoustid.org/new-application" in caplog.text
    assert upstreams.looked_up == []


def test_the_modes_are_separate_runs(acquire_run: AcquireRun) -> None:
    given_manifest(acquire_run.manifests, studio())

    assert acquire_run("--check-versions", "--replace-versions") == EXIT_FAILURE
