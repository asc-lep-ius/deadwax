"""The scenarios #47 was specified in: ReplayGain tags, measured and never rendered.

The parser is tested against what ffmpeg's meter really printed, recorded in
``tests/fixtures/ffmpeg/``. The scenarios run the CLI against a recorded ffmpeg,
as the rest of the library suite runs it against a recorded fpcalc. One test
runs the real ffmpeg, because the promise that matters most -- the audio is not
touched -- is only proven by decoding it.
"""

from __future__ import annotations

import math
import shutil
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from conftest import ebur128

from deadwax.command import EXIT_OK
from deadwax.library import loudness, tagging

if TYPE_CHECKING:
    from conftest import LibraryRun

ISRC = "USMC15746289"
OTHER_ISRC = "GBAYE0601498"
SINE_OPUS = Path(__file__).parent / "fixtures" / "audio" / "sine.opus"


def a_file(run: LibraryRun, isrc: str = ISRC, title: str = "Smokestack") -> Path:
    """A file with everything but a gain, so the gain is all a run could write."""
    path = run.given_file(f"Howlin' Wolf/Moanin'/{title} [{isrc}].opus")
    tagging.write_identity(path, isrc, source="spotify")
    tagging.write_fields(path, {tagging.FINGERPRINT_FIELD: "AQADalready"})
    return path


# --- Reading the meter ------------------------------------------------------


def test_the_summary_gives_integrated_loudness_and_sample_peak() -> None:
    measured = loudness.parse(ebur128("quiet"))

    assert measured == loudness.Loudness(integrated=-41.1, peak=-37.8)
    assert not measured.silent


def test_the_gain_is_the_distance_to_minus_eighteen() -> None:
    assert loudness.Loudness(integrated=-41.1, peak=-37.8).gain == "+23.10 dB"
    assert loudness.Loudness(integrated=-6.3, peak=-0.1).gain == "-11.70 dB"
    assert loudness.Loudness(integrated=-18.0, peak=-3.0).gain == "+0.00 dB"


def test_the_peak_is_written_linear() -> None:
    assert loudness.Loudness(integrated=-21.8, peak=0.0).peak_ratio == "1.000000"
    assert loudness.Loudness(integrated=-21.8, peak=-17.8).peak_ratio == "0.128825"
    assert loudness.Loudness(integrated=-70.0, peak=-math.inf).peak_ratio == "0.000000"


def test_only_the_summary_is_read_not_the_frame_log() -> None:
    """Were the frames logged, every one of them would carry an "I:" of its own."""
    frame = "[Parsed_ebur128_0 @ 0x1] t: 0.1  TARGET:-23 LUFS  M:-120.7 S:-120.7  I: -70.0 LUFS\n"

    assert loudness.parse(frame * 3 + ebur128("loud")).integrated == -21.8


@pytest.mark.parametrize("integrated", ["-70.0", "-inf"])
def test_silence_is_silent(integrated: str) -> None:
    output = ebur128("silence").replace("I:         -70.0 LUFS", f"I:         {integrated} LUFS")

    assert loudness.parse(output).silent


@pytest.mark.parametrize(
    "output",
    [
        "",
        "Error opening input files: Invalid data found when processing input",
        # A summary without the peak: the filter ran without peak=sample.
        "Summary:\n  Integrated loudness:\n    I:         -20.0 LUFS\n",
        "Summary:\n    I:         loud LUFS\n    Peak:      -1.0 dBFS\n",
    ],
)
def test_anything_else_is_a_failure_rather_than_a_zero(output: str) -> None:
    with pytest.raises(loudness.LoudnessError):
        loudness.parse(output)


def test_a_colon_in_a_name_is_never_a_protocol(tmp_path: Path) -> None:
    command = loudness.argv(tmp_path / "Artist: Title [X].opus")

    assert command[command.index("-i") + 1] == f"file:{tmp_path}/Artist: Title [X].opus"


# --- Scenario: an untagged file is measured and tagged ----------------------


def test_an_untagged_file_gains_a_track_gain_and_peak(library_run: LibraryRun) -> None:
    path = a_file(library_run)

    assert library_run("--write") == EXIT_OK

    tags = library_run.tags(path)
    assert tags[tagging.GAIN_FIELD] == "+23.10 dB"
    assert tags[tagging.PEAK_FIELD] == "0.012882"


def test_each_file_gets_its_own_gain(library_run: LibraryRun) -> None:
    quiet = a_file(library_run)
    loud = a_file(library_run, OTHER_ISRC, "Spoonful")
    library_run.ffmpeg.answers[loud.name] = "loud"

    library_run("--write")

    assert library_run.tags(quiet)[tagging.GAIN_FIELD] == "+23.10 dB"
    assert library_run.tags(loud)[tagging.GAIN_FIELD] == "+3.80 dB"


# --- Scenario: the dry run writes nothing -----------------------------------


def test_the_dry_run_names_the_gain_and_writes_nothing(
    library_run: LibraryRun, caplog: pytest.LogCaptureFixture
) -> None:
    path = a_file(library_run)
    before = path.read_bytes()

    assert library_run() == EXIT_OK

    assert path.read_bytes() == before
    assert f"{path}: -41.1 LUFS, peak -37.8 dBFS, gain +23.10 dB" in caplog.text
    assert "1 file(s) would gain a track gain" in caplog.text


def test_no_loudness_measures_nothing(library_run: LibraryRun) -> None:
    path = a_file(library_run)

    library_run("--write", "--no-loudness")

    assert library_run.ffmpeg.measured == []
    assert tagging.GAIN_FIELD not in library_run.tags(path)


# --- Scenario: a tagged file is left alone ----------------------------------


def test_a_file_carrying_a_gain_is_never_measured(library_run: LibraryRun) -> None:
    path = a_file(library_run)
    tagging.write_fields(path, {tagging.GAIN_FIELD: "-1.00 dB", tagging.PEAK_FIELD: "0.5"})
    before = path.read_bytes()

    library_run("--write")

    assert library_run.ffmpeg.measured == []
    assert path.read_bytes() == before


def test_a_second_run_measures_nothing(library_run: LibraryRun) -> None:
    """Which is what makes a backfill of thousands stoppable and resumable."""
    a_file(library_run)
    library_run("--write")
    library_run.ffmpeg.calls.clear()

    library_run("--write")

    assert library_run.ffmpeg.measured == []


# --- Scenario: measurement fails --------------------------------------------


def test_a_file_ffmpeg_cannot_decode_is_reported_and_the_rest_still_tagged(
    library_run: LibraryRun, caplog: pytest.LogCaptureFixture
) -> None:
    broken = a_file(library_run)
    fine = a_file(library_run, OTHER_ISRC, "Spoonful")
    library_run.ffmpeg.answers[broken.name] = "broken"

    assert library_run("--write") == EXIT_OK

    assert tagging.GAIN_FIELD not in library_run.tags(broken)
    assert library_run.tags(fine)[tagging.GAIN_FIELD] == "+23.10 dB"
    assert "1 file(s) could not be measured" in caplog.text
    assert f"{broken}: ffmpeg could not measure it: Error opening input files" in caplog.text


def test_without_ffmpeg_every_other_tag_is_still_written(
    library_run: LibraryRun, caplog: pytest.LogCaptureFixture
) -> None:
    path = library_run.given_file(f"Howlin' Wolf/Moanin'/Smokestack [{ISRC}].opus")
    library_run.ffmpeg.installed = False

    assert library_run("--write") == EXIT_OK

    tags = library_run.tags(path)
    assert tags[tagging.KEY_FIELD] == ISRC
    assert tagging.GAIN_FIELD not in tags
    assert "ffmpeg is not installed" in caplog.text


def test_ffmpeg_vanishing_mid_run_stops_measuring_and_says_so(
    library_run: LibraryRun, caplog: pytest.LogCaptureFixture
) -> None:
    """Every later file would fail the same way, so it is one run-level line, not one per file."""
    first = a_file(library_run, ISRC, "A")
    second = a_file(library_run, OTHER_ISRC, "B")
    library_run.ffmpeg.vanishes_after = 1

    assert library_run("--write") == EXIT_OK

    assert library_run.ffmpeg.measured == [first.name]
    assert library_run.tags(first)[tagging.GAIN_FIELD] == "+23.10 dB"
    assert tagging.GAIN_FIELD not in library_run.tags(second)
    assert "loudness was not measured for the rest of the run" in caplog.text


# --- Scenario: silence ------------------------------------------------------


def test_silence_gets_no_gain_and_is_reported(
    library_run: LibraryRun, caplog: pytest.LogCaptureFixture
) -> None:
    path = a_file(library_run)
    library_run.ffmpeg.answers[path.name] = "silence"
    before = path.read_bytes()

    library_run("--write")

    assert path.read_bytes() == before
    assert "1 file(s) measured as silence, so no gain is written" in caplog.text


# --- The real thing ---------------------------------------------------------


def decoded_md5(path: Path) -> str:
    result = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", f"file:{path}", "-map", "0:a", "-f", "md5", "-"],
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout.strip()


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="needs the real ffmpeg")
def test_a_real_file_is_tagged_and_its_audio_untouched(tmp_path: Path) -> None:
    """A 1 kHz sine at about -38 dBFS (-41.1 LUFS), measured by ffmpeg and tagged by mutagen."""
    from deadwax.acquire.processes import Subprocess
    from deadwax.library.audit import Audit, Gain

    path = tmp_path / f"Sine [{ISRC}].opus"
    shutil.copyfile(SINE_OPUS, path)
    before = decoded_md5(path)

    summary = Audit(write=True, meter=Subprocess()).run(tmp_path)

    (outcome,) = summary.outcomes
    assert outcome.gain is Gain.MEASURED
    assert outcome.measured is not None
    tags = tagging.read_fields(path, (tagging.GAIN_FIELD, tagging.PEAK_FIELD)) or {}
    assert tags[tagging.GAIN_FIELD] == f"{-18.0 - outcome.measured.integrated:+.2f} dB"
    assert float(tags[tagging.GAIN_FIELD].removesuffix(" dB")) == pytest.approx(23.1, abs=0.5)
    assert float(tags[tagging.PEAK_FIELD]) == pytest.approx(
        10 ** (outcome.measured.peak / 20), abs=1e-6
    )
    assert decoded_md5(path) == before
