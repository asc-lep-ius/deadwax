"""``deadwax lyrics --write``: the kept lyrics put into files that hold none.

Every title, artist and lyric line here is invented; nothing asks LRCLIB, and
every library is a temporary directory of copies of one second of silence.
"""

# mutagen ships incomplete annotations; the tests read its comments directly.
# pyright: reportUnknownMemberType=false, reportUnknownVariableType=false
# pyright: reportUnknownArgumentType=false
from __future__ import annotations

import hashlib
import shutil
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from typing import TYPE_CHECKING, cast

import mutagen
import pytest
from conftest import SILENT_M4A, SILENT_OPUS
from fake_navidrome import OWNER, PASSWORD, URL, FakeNavidrome
from lrclib_double import fixture
from test_lyrics_acceptance import SILENT_LENGTH, SONGS, Library, wire_shell
from test_lyrics_lrclib import held_elsewhere

from deadwax.acquire import pacing
from deadwax.cli import main
from deadwax.command import EXIT_FAILURE, EXIT_OK
from deadwax.features import NAVIDROME
from deadwax.library import fingerprint_index, tagging
from deadwax.lyrics import lrclib, pace, runner, writer
from deadwax.lyrics.cache import Kept, LyricsCache
from deadwax.lyrics.lrclib import Answer, Kind
from deadwax.snapshot import transport as transport_module
from deadwax.sync import subsonic

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence
    from pathlib import Path

    from lrclib_double import FakeLrclib

T0 = datetime(2026, 11, 30, 12, 0, tzinfo=UTC)
TIMED = fixture("timed")["syncedLyrics"]
PLAIN = fixture("plain")["plainLyrics"]

PAPER, GLASS, INTERLUDE, UNKNOWN = (
    "QZAAA2600001",
    "QZAAA2600002",
    "QZAAA2600003",
    "QZAAA2600004",
)

#: :data:`SONGS`, and one LRCLIB knows nothing about.
FOUR = {**SONGS, UNKNOWN: ("Unmapped Shoals", ("Mira Vantablue",), "Seasons Under Glass", 120.0)}


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def comment(path: Path, field: str) -> list[str] | None:
    audio = mutagen.File(path)
    assert audio is not None
    return audio.get(field)


@pytest.fixture
def four(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Library, FakeLrclib]:
    world = Library(tmp_path, FOUR)
    return world, wire_shell(world, monkeypatch)


def test_timed_lyrics_are_written_with_their_hash(four: tuple[Library, FakeLrclib]) -> None:
    world, _ = four

    assert main(["lyrics", "--write"]) == EXIT_OK

    path = world.paths[PAPER]
    assert comment(path, "lyrics") == [TIMED]
    assert comment(path, "deadwax_lyrics") == [hashlib.sha256(TIMED.encode()).hexdigest()]


def test_plain_lyrics_are_written_with_their_hash(four: tuple[Library, FakeLrclib]) -> None:
    world, _ = four

    assert main(["lyrics", "--write"]) == EXIT_OK

    path = world.paths[GLASS]
    assert comment(path, "lyrics") == [PLAIN]
    assert comment(path, "deadwax_lyrics") == [hashlib.sha256(PLAIN.encode()).hexdigest()]


def test_an_instrumental_and_a_song_with_no_answer_are_left_alone(
    four: tuple[Library, FakeLrclib],
) -> None:
    world, _ = four
    before = {key: sha256(world.paths[key]) for key in (INTERLUDE, UNKNOWN)}

    assert main(["lyrics", "--write"]) == EXIT_OK

    instrumental = world.kept(INTERLUDE)
    assert instrumental is not None and instrumental.answer.kind is Kind.INSTRUMENTAL
    kept = world.kept(UNKNOWN)
    assert kept is not None and kept.answer.kind is Kind.NOTHING
    assert {key: sha256(world.paths[key]) for key in (INTERLUDE, UNKNOWN)} == before


def test_each_file_written_has_a_log_line_and_the_summary_counts_them(
    four: tuple[Library, FakeLrclib], caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("INFO")

    assert main(["lyrics", "--write"]) == EXIT_OK

    assert "2 file(s) to write lyrics into" in caplog.text
    assert "Paper Lanterns [QZAAA2600001].opus: written timed" in caplog.text
    assert "Glass Orchard [QZAAA2600002].opus: written plain" in caplog.text
    assert "2 file(s) written: 1 timed, 1 plain" in caplog.text


THIRTY = {
    f"QZAAA26001{n:02d}": (f"Tidewater Song {n}", ("The Quiet Engines",), "Harbour Lights", 150.0)
    for n in range(30)
}


def test_without_write_nothing_is_written_and_the_count_is_said(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("INFO")
    world = Library(tmp_path, THIRTY)
    fake = wire_shell(world, monkeypatch)
    fake.answers = {
        title: {**fixture("plain"), "trackName": title, "duration": SILENT_LENGTH}
        for title, *_ in THIRTY.values()
    }
    before = world.snapshot()

    assert main(["lyrics"]) == EXIT_OK

    assert "30 file(s) would be written; --write writes them" in caplog.text
    assert world.snapshot() == before
    assert all(world.kept(key) is not None for key in THIRTY)


def test_a_second_run_writes_nothing(
    four: tuple[Library, FakeLrclib], caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("INFO")
    world, _ = four
    assert main(["lyrics", "--write"]) == EXIT_OK
    before = world.snapshot()
    caplog.clear()

    assert main(["lyrics", "--write"]) == EXIT_OK

    assert world.snapshot() == before
    assert ": written " not in caplog.text and "replaced by" not in caplog.text


def test_a_plain_lyric_deadwax_wrote_is_replaced_by_a_timed_one(
    four: tuple[Library, FakeLrclib],
) -> None:
    world, _ = four
    assert main(["lyrics", "--write"]) == EXIT_OK
    path = world.paths[GLASS]
    assert comment(path, "deadwax_lyrics") == [tagging.lyrics_digest(PLAIN)]
    with LyricsCache.open(world.cache_path) as cache:
        cache.put(GLASS, Answer(Kind.TIMED, TIMED, 4242001), round(SILENT_LENGTH), T0)

    assert main(["lyrics", "--write"]) == EXIT_OK

    assert comment(path, "lyrics") == [TIMED]
    assert comment(path, "deadwax_lyrics") == [tagging.lyrics_digest(TIMED)]


def test_removing_both_fields_has_the_kept_answer_written_again(
    four: tuple[Library, FakeLrclib],
) -> None:
    world, fake = four
    assert main(["lyrics", "--write"]) == EXIT_OK
    path = world.paths[PAPER]
    audio = mutagen.File(path)
    assert audio is not None
    del audio["lyrics"]
    del audio["deadwax_lyrics"]
    audio.save()
    asked = len(fake.asked)

    assert main(["lyrics", "--write"]) == EXIT_OK

    assert comment(path, "lyrics") == [TIMED]
    assert comment(path, "deadwax_lyrics") == [tagging.lyrics_digest(TIMED)]
    assert len(fake.asked) == asked


def test_a_redownloaded_file_gets_its_lyrics_again_without_asking(
    four: tuple[Library, FakeLrclib],
) -> None:
    world, fake = four
    assert main(["lyrics", "--write"]) == EXIT_OK
    path = world.paths[PAPER]
    path.unlink()
    shutil.copy(SILENT_OPUS, path)
    assert comment(path, "lyrics") is None and comment(path, "deadwax_lyrics") is None
    asked = len(fake.asked)

    assert main(["lyrics", "--write"]) == EXIT_OK

    assert comment(path, "lyrics") == [TIMED]
    assert comment(path, "deadwax_lyrics") == [tagging.lyrics_digest(TIMED)]
    assert len(fake.asked) == asked


def test_the_limit_caps_the_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("INFO")
    world = Library(tmp_path, THIRTY)
    fake = wire_shell(world, monkeypatch)
    fake.answers = {
        title: {**fixture("plain"), "trackName": title, "duration": SILENT_LENGTH}
        for title, *_ in THIRTY.values()
    }
    assert main(["lyrics"]) == EXIT_OK

    assert main(["lyrics", "--write", "--limit", "5"]) == EXIT_OK

    written = [key for key, path in world.paths.items() if comment(path, "lyrics")]
    assert len(written) == 5


# --- What a write touches (#206) -----------------------------------------------


def audio_of(path: Path) -> tuple[bytes, list[bytes], int]:
    """The Opus header, every audio packet and the last granule position.

    The same three decode to the same samples, so comparing them is comparing
    what any player plays, without a decoder in the test.
    """
    from mutagen.ogg import OggPage

    pages: list[OggPage] = []
    with path.open("rb") as stream:
        while True:
            try:
                pages.append(OggPage(stream))
            except EOFError:
                break
    head, _tags, *audio = OggPage.to_packets(pages)
    return head, audio, pages[-1].position


def every_comment_but_the_lyrics(path: Path) -> list[tuple[str, str]]:
    audio = mutagen.File(path)
    assert audio is not None and audio.tags is not None
    # A Vorbis comment iterates as (name, value) pairs; mutagen's stubs do not say so.
    pairs = cast("Iterable[tuple[str, str]]", audio.tags)
    return sorted(
        (name.lower(), value)
        for name, value in pairs
        if name.lower() not in {tagging.LYRICS_FIELD, tagging.LYRICS_HASH_FIELD}
    )


def test_only_the_two_fields_change(four: tuple[Library, FakeLrclib]) -> None:
    world, _ = four
    path = world.paths[PAPER]
    tagging.write_artwork(path, b"\x89PNG invented cover", mime="image/png", source="release")
    tagging.write_fields(
        path,
        {
            tagging.VORBIS_FIELD: PAPER,
            tagging.FINGERPRINT_FIELD: "AQADtInventedFingerprint",
            tagging.GAIN_FIELD: "-6.20 dB",
            tagging.PEAK_FIELD: "0.891251",
        },
        genres=("dream pop", "shoegaze"),
    )
    fields, audio = every_comment_but_the_lyrics(path), audio_of(path)

    assert main(["lyrics", "--write"]) == EXIT_OK

    assert comment(path, "lyrics") == [TIMED]
    assert every_comment_but_the_lyrics(path) == fields
    assert tagging.has_artwork(path)
    assert tagging.read_genres(path) == ("dream pop", "shoegaze")
    assert audio_of(path) == audio


def test_a_file_that_takes_no_vorbis_comment_is_left_and_named(
    four: tuple[Library, FakeLrclib], caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("INFO")
    world, _ = four
    opus_file = world.paths[PAPER]
    path = opus_file.with_suffix(".m4a")
    opus_file.unlink()
    shutil.copy(SILENT_M4A, path)
    before = sha256(path)

    assert main(["lyrics", "--write"]) == EXIT_OK

    assert sha256(path) == before
    assert world.kept(PAPER) is not None
    assert f"{path.name}: left, a .m4a file; lyrics are written only to Vorbis" in caplog.text
    assert "1 file(s) written: 0 timed, 1 plain; 1 left in a format" in caplog.text


# --- What the file already holds ------------------------------------------------


def opus(tmp_path: Path, **fields: str) -> Path:
    path = tmp_path / "song.opus"
    shutil.copy(SILENT_OPUS, path)
    if fields:
        audio = mutagen.File(path)
        assert audio is not None
        for name, value in fields.items():
            audio[name.replace("_colon_", ":")] = [value]
        audio.save()
    return path


def plain_kept(length: int = 1) -> Kept:
    return Kept(Answer(Kind.PLAIN, PLAIN + "\n\n", 4242002), length, T0)


@pytest.mark.parametrize(
    "fields",
    [
        pytest.param({"lyrics": "Words the owner typed"}, id="lyrics"),
        pytest.param({"unsyncedlyrics": "Words another tool wrote"}, id="unsyncedlyrics"),
        pytest.param({"lyrics_colon_eng": "Words in English"}, id="lyrics-eng"),
        pytest.param({"deadwax_lyrics": "0" * 64}, id="hash-alone"),
        pytest.param(
            {"lyrics": "Words the owner typed", "deadwax_lyrics": "0" * 64}, id="hash-differs"
        ),
    ],
)
def test_a_file_holding_any_lyric_field_is_not_written(
    tmp_path: Path, fields: dict[str, str]
) -> None:
    path = opus(tmp_path, **fields)
    before = sha256(path)

    planned = writer.plan([(path, 1, plain_kept())])
    writer.write(planned.owed)

    assert planned.owed == []
    assert sha256(path) == before


def test_a_blank_lyric_counts_as_none(tmp_path: Path) -> None:
    path = opus(tmp_path, lyrics="  \n")

    assert [w.path for w in writer.plan([(path, 1, plain_kept())]).owed] == [path]


def test_an_answer_kept_for_another_length_is_not_written(tmp_path: Path) -> None:
    path = opus(tmp_path)

    assert writer.plan([(path, 1, plain_kept(length=200))]).owed == []


def test_the_text_is_stripped_before_it_is_written_and_hashed(tmp_path: Path) -> None:
    path = opus(tmp_path, title="Glass Orchard")

    writer.write(writer.plan([(path, 1, plain_kept())]).owed)

    assert comment(path, "lyrics") == [PLAIN]
    assert comment(path, "deadwax_lyrics") == [tagging.lyrics_digest(PLAIN)]
    assert comment(path, "title") == ["Glass Orchard"]
    fields = tagging.read_lyric_fields(path)
    assert fields is not None
    assert fields.digest == tagging.lyrics_digest(fields.lyric or "")


def test_a_file_that_takes_no_vorbis_comment_is_not_written(tmp_path: Path) -> None:
    path = tmp_path / "song.m4a"
    shutil.copy(SILENT_M4A, path)
    before = sha256(path)

    assert writer.plan([(path, 1, plain_kept())]) == writer.Plan(foreign=[path])
    with pytest.raises(tagging.TaggingError):
        tagging.write_lyrics(path, PLAIN)
    assert sha256(path) == before


def test_the_runner_writes_only_when_told(tmp_path: Path) -> None:
    world = Library(tmp_path)
    with LyricsCache.open(world.cache_path) as cache:
        for key, (*_, length) in SONGS.items():
            cache.put(key, Answer(Kind.PLAIN, PLAIN), round(length), T0)
    before = world.snapshot()

    counted = world.run(_silent(), at=T0)
    assert counted.owed == 3
    assert counted.written.total() == 0
    assert world.snapshot() == before

    written = world.run(_silent(), at=T0, write=True)
    assert written.written == {Kind.PLAIN: 3}
    assert all(comment(path, "lyrics") == [PLAIN] for path in world.paths.values())


# --- Whose lyric it is (#204) ---------------------------------------------------


def keep(world: Library, kind: Kind, text: str) -> None:
    with LyricsCache.open(world.cache_path) as cache:
        for key, (*_, length) in SONGS.items():
            cache.put(key, Answer(kind, text), round(length), T0)


def test_a_lyric_that_ended_in_a_newline_is_still_deadwaxs_own(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("INFO")
    world = Library(tmp_path)
    keep(world, Kind.PLAIN, PLAIN + "\n\n")
    world.run(_silent(), at=T0, write=True)
    before = world.snapshot()

    again = world.run(_silent(), at=T0, write=True)

    assert again.owed == 0 and again.written.total() == 0
    assert world.snapshot() == before
    assert "left as" not in caplog.text

    keep(world, Kind.TIMED, TIMED)
    upgraded = world.run(_silent(), at=T0, write=True)

    assert upgraded.written == {Kind.TIMED: 3}
    for path in world.paths.values():
        assert comment(path, "lyrics") == [TIMED]
        assert comment(path, "deadwax_lyrics") == [tagging.lyrics_digest(TIMED)]
    assert "Glass Orchard [QZAAA2600002].opus: replaced by timed" in caplog.text


def test_deadwaxs_own_timed_lyric_is_not_replaced(tmp_path: Path) -> None:
    path = opus(tmp_path, lyrics=TIMED, deadwax_lyrics=tagging.lyrics_digest(TIMED))
    other = "[00:01.00] A line the cache learned later"
    kept = Kept(Answer(Kind.TIMED, other, 4242001), 1, T0)

    assert writer.plan([(path, 1, kept)]) == writer.Plan()


def test_a_lyric_the_owner_edited_is_never_touched(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("INFO")
    world = Library(tmp_path)
    keep(world, Kind.PLAIN, PLAIN)
    world.run(_silent(), at=T0, write=True)
    edited = world.paths[GLASS]
    audio = mutagen.File(edited)
    assert audio is not None
    audio["lyrics"] = [PLAIN + "\nA line the owner added"]
    audio.save()
    before = sha256(edited)
    keep(world, Kind.TIMED, TIMED)

    world.run(_silent(), at=T0, write=True)

    assert sha256(edited) == before
    assert "Glass Orchard [QZAAA2600002].opus: left as the owner's" in caplog.text


@pytest.mark.parametrize(
    "fields",
    [
        pytest.param({"lyrics": "Words another tool wrote"}, id="lyrics"),
        pytest.param({"unsyncedlyrics": "Words another tool wrote"}, id="unsyncedlyrics"),
        pytest.param({"lyrics_colon_eng": "Words in English"}, id="lyrics-eng"),
        pytest.param(
            {
                "lyrics": PLAIN,
                "deadwax_lyrics": tagging.lyrics_digest(PLAIN),
                "unsyncedlyrics": "x",
            },
            id="deadwaxs-beside-another",
        ),
    ],
)
def test_a_lyric_from_another_tool_is_never_touched(
    tmp_path: Path, fields: dict[str, str], caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("INFO")
    path = opus(tmp_path, **fields)
    before = sha256(path)
    timed = Kept(Answer(Kind.TIMED, TIMED, 4242001), 1, T0)

    planned = writer.plan([(path, 1, timed)])
    writer.write(planned.owed)
    writer.log_left(planned)

    assert planned.owed == []
    assert sha256(path) == before
    assert "song.opus: left as the owner's" in caplog.text


def test_a_lyric_the_owner_removed_is_not_restored(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("INFO")
    world = Library(tmp_path)
    keep(world, Kind.PLAIN, PLAIN)
    world.run(_silent(), at=T0, write=True)
    removed = world.paths[GLASS]
    audio = mutagen.File(removed)
    assert audio is not None
    del audio["lyrics"]
    audio.save()
    before = sha256(removed)

    world.run(_silent(), at=T0, write=True)
    keep(world, Kind.TIMED, TIMED)
    world.run(_silent(), at=T0, write=True)

    assert sha256(removed) == before
    assert "Glass Orchard [QZAAA2600002].opus: left as removed" in caplog.text


@pytest.mark.parametrize(
    ("fields", "whose"),
    [
        pytest.param({}, tagging.Whose.NOBODY, id="nothing"),
        pytest.param({"lyrics": " "}, tagging.Whose.NOBODY, id="blank"),
        pytest.param(
            {"lyrics": PLAIN + "\n", "deadwax_lyrics": tagging.lyrics_digest(PLAIN)},
            tagging.Whose.DEADWAX,
            id="deadwaxs-with-newline",
        ),
        pytest.param({"lyrics": PLAIN}, tagging.Whose.OWNER, id="no-hash"),
        pytest.param(
            {"lyrics": PLAIN, "deadwax_lyrics": "0" * 64}, tagging.Whose.OWNER, id="hash-differs"
        ),
        pytest.param({"deadwax_lyrics": "0" * 64}, tagging.Whose.REMOVED, id="hash-alone"),
        pytest.param(
            {"lyrics": "", "deadwax_lyrics": "0" * 64}, tagging.Whose.REMOVED, id="blank-and-hash"
        ),
    ],
)
def test_whose_lyric_is_read_from_the_file_alone(
    tmp_path: Path, fields: dict[str, str], whose: tagging.Whose
) -> None:
    path = opus(tmp_path, **fields)

    read = tagging.read_lyric_fields(path)

    assert read is not None and read.whose is whose


def _silent() -> FakeLrclib:
    from lrclib_double import FakeLrclib

    return FakeLrclib({})


def test_a_written_file_keeps_its_fingerprint_row_and_is_not_read_again(
    four: tuple[Library, FakeLrclib], monkeypatch: pytest.MonkeyPatch
) -> None:
    world, _ = four
    path = world.paths[PAPER]
    tagging.write_fields(path, {tagging.FINGERPRINT_FIELD: "AQADpaper"})
    index = world.home / "cache" / "fingerprints.sqlite"
    files = sorted(world.paths.values())
    fingerprint_index.known(files, index)
    before = path.stat()

    assert main(["lyrics", "--write"]) == EXIT_OK

    after = path.stat()
    assert comment(path, "lyrics") == [TIMED]
    assert (after.st_size, after.st_mtime_ns) != (before.st_size, before.st_mtime_ns)
    with closing(sqlite3.connect(index)) as db:
        row = db.execute(
            "SELECT size, mtime_ns, fingerprint FROM fingerprints WHERE path = ?", (str(path),)
        ).fetchone()
    assert row == (after.st_size, after.st_mtime_ns, "AQADpaper")
    opened: list[Path] = []
    original = tagging.read_fields

    def read_fields(one: Path, fields: Sequence[str]) -> dict[str, str] | None:
        opened.append(one)
        return original(one, fields)

    monkeypatch.setattr(tagging, "read_fields", read_fields)
    assert fingerprint_index.known(files, index) == {"AQADpaper": path}
    assert opened == []


TWELVE = {
    f"QZAAA26002{n:02d}": (f"Harbour Bell {n}", ("The Quiet Engines",), "Harbour Lights", 150.0)
    for n in range(12)
}


@pytest.fixture
def navidrome(monkeypatch: pytest.MonkeyPatch) -> FakeNavidrome:
    """The fake in place of Navidrome's transport, polled without waiting."""
    server = FakeNavidrome()
    monkeypatch.setattr(transport_module, "UrllibTransport", lambda: server)
    monkeypatch.setattr(subsonic, "SCAN_POLL_SECONDS", 0.0)
    return server


def twelve(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Library:
    """Twelve songs with a plain answer each, and the variables naming the fake."""
    world = Library(tmp_path, TWELVE)
    fake = wire_shell(world, monkeypatch)
    # After wire_shell, which clears whatever the ambient shell holds.
    for variable, value in zip(NAVIDROME, (URL, OWNER, PASSWORD), strict=True):
        monkeypatch.setenv(variable, value)
    fake.answers = {
        title: {**fixture("plain"), "trackName": title, "duration": SILENT_LENGTH}
        for title, *_ in TWELVE.values()
    }
    return world


def test_one_scan_is_asked_after_the_last_write_and_none_when_nothing_is_written(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, navidrome: FakeNavidrome
) -> None:
    world = twelve(tmp_path, monkeypatch)
    written_at_scan: list[int] = []
    navidrome.before["startScan"] = lambda: written_at_scan.append(
        sum(comment(path, "lyrics") is not None for path in world.paths.values())
    )

    assert main(["lyrics", "--write"]) == EXIT_OK

    assert navidrome.scans_started == 1
    assert navidrome.calls.count("startScan") == 1
    assert written_at_scan == [12]

    navidrome.calls.clear()
    assert main(["lyrics", "--write"]) == EXIT_OK

    assert navidrome.calls == []
    assert navidrome.scans_started == 1


def test_a_scan_already_running_is_waited_out_and_the_owed_one_asked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, navidrome: FakeNavidrome
) -> None:
    twelve(tmp_path, monkeypatch)
    navidrome.scanning = True
    navidrome.scan_polls_left = 2

    assert main(["lyrics", "--write"]) == EXIT_OK

    # A startScan sent while the first ran would have started nothing.
    assert navidrome.scans_started == 1
    assert navidrome.calls == ["getScanStatus"] * 3 + ["startScan"]


def test_without_the_navidrome_variables_the_summary_says_a_scan_is_needed(
    four: tuple[Library, FakeLrclib], caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("INFO")

    assert main(["lyrics", "--write"]) == EXIT_OK

    assert "a Navidrome scan is needed before the lyrics written show" in caplog.text
    assert "NAVIDROME_URL" in caplog.text


def test_a_download_run_and_the_write_never_overlap(
    four: tuple[Library, FakeLrclib], caplog: pytest.LogCaptureFixture
) -> None:
    world, fake = four
    before = world.snapshot()

    with pacing.one_client(world.library):
        assert main(["lyrics", "--write"]) == EXIT_FAILURE

    assert "a download is running, so no file was written" in caplog.text
    assert world.snapshot() == before
    kept = world.kept(PAPER)
    assert kept is not None and kept.answer.kind is Kind.TIMED
    asked = len(fake.asked)

    # Once the download ends, the kept answers are written without asking again,
    # and the lock is let go after the write.
    assert main(["lyrics", "--write"]) == EXIT_OK
    assert comment(world.paths[PAPER], "lyrics") == [TIMED]
    assert len(fake.asked) == asked
    with pacing.one_client(world.library):
        pass


def test_a_lock_that_cannot_be_taken_writes_nothing_and_says_why(
    four: tuple[Library, FakeLrclib],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    world, _ = four
    before = world.snapshot()

    def unwritable(library_root: Path) -> object:
        raise pacing.ClientBusy("cannot take the YouTube lock at /nowhere: denied")

    monkeypatch.setattr(pacing, "one_client", unwritable)

    assert main(["lyrics", "--write"]) == EXIT_FAILURE

    assert "no file was written; the answers asked are kept: cannot take" in caplog.text
    assert "a download is running" not in caplog.text
    assert world.snapshot() == before


def test_a_song_landed_while_another_run_held_the_turn_is_caught_up_and_scanned(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, navidrome: FakeNavidrome
) -> None:
    """#279: the watch's step gave up on the turn; the next ``--write`` writes it and scans."""
    world = twelve(tmp_path, monkeypatch)
    key, (title, artists, album, _) = next(iter(TWELVE.items()))
    asked = cast("FakeLrclib", lrclib.transport())
    with held_elsewhere(pace.beside(world.cache_path)), LyricsCache.open(world.cache_path) as cache:
        said = runner.land(
            world.paths[key],
            key,
            Library.track(0, key, title, artists, album),
            cache=cache,
            client=lrclib.client(world.cache_path),
            within=0.2,
        )

    assert "another lyrics run held LRCLIB's turn past 0.2 s; owed" in said
    assert asked.asked == []
    assert world.kept(key) is None
    assert comment(world.paths[key], "lyrics") is None
    assert navidrome.scans_started == 0

    assert main(["lyrics", "--write"]) == EXIT_OK

    assert comment(world.paths[key], "lyrics") is not None
    assert navidrome.scans_started == 1
