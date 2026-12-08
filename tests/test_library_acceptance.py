"""The scenarios #16 was specified in, exercised end to end through the CLI.

Every file below is a real Ogg Opus and every tag is really written and read
back, because the bug this exists to fix was a library full of files whose tags
were not what anyone assumed. A fixture that stood in for the tagging would have
agreed with the code and missed it.
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

from conftest import Tools

from deadwax.command import EXIT_FAILURE, EXIT_OK
from deadwax.library import tagging
from deadwax.library.cli import Tagger

if TYPE_CHECKING:
    import pytest
    from conftest import LibraryRun

ISRC = "USMC15746289"
OTHER_ISRC = "GBAYE0601498"
LOCAL_KEY = "DW4A8D62A2D69F60"


def a_pre_identity_file(run: LibraryRun, isrc: str = ISRC) -> Path:
    """What passes 1-3 left on disk: an ISRC tag, and none of deadwax's own."""
    path = run.given_file(f"Howlin' Wolf/Moanin'/Smokestack [{isrc}].opus")
    tagging.write_isrc(path, isrc)
    return path


# --- Scenario: the audit changes nothing ------------------------------------


def test_the_audit_reports_without_touching_a_file(
    library_run: LibraryRun, caplog: pytest.LogCaptureFixture
) -> None:
    path = a_pre_identity_file(library_run)
    before = path.read_bytes()

    assert library_run() == EXIT_OK

    assert path.read_bytes() == before
    assert library_run.fpcalc.fingerprinted == []
    assert "read-only: nothing was modified" in caplog.text


# --- Scenario: a missing key is taken from the filename ---------------------


def test_a_missing_key_is_copied_out_of_the_filename(library_run: LibraryRun) -> None:
    path = a_pre_identity_file(library_run)
    assert library_run.tags(path).get(tagging.KEY_FIELD) is None

    assert library_run("--write") == EXIT_OK

    assert library_run.tags(path)[tagging.KEY_FIELD] == ISRC


def test_a_locally_minted_key_is_backfilled_the_same_way(library_run: LibraryRun) -> None:
    """Both tiers live in the same brackets, so both come back out of them."""
    path = library_run.given_file(f"potsu/Singles/bossa uh [{LOCAL_KEY}].opus")

    assert library_run("--write") == EXIT_OK

    assert library_run.tags(path)[tagging.KEY_FIELD] == LOCAL_KEY
    # A local key is not an ISRC and must never be written into that field.
    assert tagging.read_isrc(path) is None


def test_the_audio_is_not_touched(library_run: LibraryRun) -> None:
    """Tags are edited in place; re-muxing to add a field is how cover art is lost."""
    path = a_pre_identity_file(library_run)
    before = path.read_bytes()

    library_run("--write")

    after = path.read_bytes()
    assert after != before
    # The Ogg Opus header survives, so this was an edit rather than a rewrite.
    assert after.startswith(b"OggS")


# --- Scenario: a missing fingerprint is computed ----------------------------


def test_a_missing_fingerprint_is_computed_from_the_audio(library_run: LibraryRun) -> None:
    path = a_pre_identity_file(library_run)

    assert library_run("--write") == EXIT_OK

    assert library_run.tags(path)[tagging.FINGERPRINT_FIELD]
    assert library_run.fpcalc.fingerprinted == [str(path)]


def test_a_backfilled_fingerprint_is_what_acquire_dedupes_on(library_run: LibraryRun) -> None:
    """The point of the whole exercise, asserted where it actually pays off."""
    from deadwax.library import layout

    path = a_pre_identity_file(library_run)
    library_run("--write")

    known = {
        value: p
        for p in layout.audio_files(library_run.library)
        if (value := tagging.read_field(p, tagging.FINGERPRINT_FIELD))
    }

    assert known and list(known.values()) == [path]


# --- Scenario: a second run costs nothing -----------------------------------


def test_a_second_run_decodes_nothing_and_writes_nothing(library_run: LibraryRun) -> None:
    path = a_pre_identity_file(library_run)
    assert library_run("--write") == EXIT_OK
    after_first = path.read_bytes()
    decoded_once = len(library_run.fpcalc.fingerprinted)

    assert library_run("--write") == EXIT_OK

    assert path.read_bytes() == after_first
    assert len(library_run.fpcalc.fingerprinted) == decoded_once


# --- Scenario: provenance is not invented -----------------------------------


def test_provenance_is_counted_rather_than_guessed_at(
    library_run: LibraryRun, caplog: pytest.LogCaptureFixture
) -> None:
    path = a_pre_identity_file(library_run)

    assert library_run("--write") == EXIT_OK

    assert tagging.SOURCE_FIELD not in library_run.tags(path)
    assert f"no {tagging.SOURCE_FIELD} tag" in caplog.text
    assert "guessed at" in caplog.text


def test_a_file_that_already_has_provenance_is_left_complete(library_run: LibraryRun) -> None:
    path = a_pre_identity_file(library_run)
    tagging.write_identity(path, ISRC, source="spotify")
    tagging.write_fields(path, {tagging.FINGERPRINT_FIELD: "AQADalready"})

    assert library_run("--write") == EXIT_OK

    assert library_run.fpcalc.fingerprinted == []
    assert library_run.tags(path)[tagging.SOURCE_FIELD] == "spotify"


# --- Scenario: nothing in the name says what it is --------------------------


def test_a_filename_with_no_identity_is_reported_not_guessed_at(
    library_run: LibraryRun, caplog: pytest.LogCaptureFixture
) -> None:
    path = library_run.given_file("Loose/Some Track.opus")

    assert library_run("--write") == EXIT_OK

    assert library_run.tags(path) == {}
    assert library_run.fpcalc.fingerprinted == []
    assert "carry no identity in their name" in caplog.text


def test_brackets_holding_something_that_is_not_a_key_are_not_an_identity(
    library_run: LibraryRun,
) -> None:
    path = library_run.given_file("Loose/Remaster [2024-REMASTER-1].opus")

    library_run("--write")

    assert library_run.tags(path) == {}


# --- Scenario: without fpcalc the run is degraded, not wrong ----------------


def test_without_fpcalc_keys_are_still_backfilled(
    library_run: LibraryRun, caplog: pytest.LogCaptureFixture
) -> None:
    library_run.fpcalc.installed = False
    path = a_pre_identity_file(library_run)

    assert library_run("--write") == EXIT_OK

    assert library_run.tags(path)[tagging.KEY_FIELD] == ISRC
    assert tagging.FINGERPRINT_FIELD not in library_run.tags(path)
    assert "not installed" in caplog.text


def test_fingerprinting_can_be_skipped_deliberately(library_run: LibraryRun) -> None:
    path = a_pre_identity_file(library_run)

    assert library_run("--write", "--no-fingerprint") == EXIT_OK

    assert library_run.tags(path)[tagging.KEY_FIELD] == ISRC
    assert library_run.fpcalc.fingerprinted == []


# --- Scenario: one bad file does not end the run ----------------------------


def test_an_unreadable_file_is_reported_and_the_rest_still_run(
    library_run: LibraryRun, caplog: pytest.LogCaptureFixture
) -> None:
    broken = library_run.given_file(f"Broken/Not Audio [{OTHER_ISRC}].opus")
    broken.write_bytes(b"this is not an ogg stream")
    good = a_pre_identity_file(library_run)

    assert library_run("--write") == EXIT_FAILURE

    assert library_run.tags(good)[tagging.KEY_FIELD] == ISRC
    assert "unreadable" in caplog.text or "failed" in caplog.text


def test_a_missing_library_is_reported_rather_than_walked(
    library_run: LibraryRun, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    assert library_run("--library", str(tmp_path / "nope")) == EXIT_FAILURE
    assert "is not a directory" in caplog.text


# --- One file at a time, for acquire --watch (#75) ----------------------------


def tagger(run: LibraryRun) -> Tagger:
    return Tagger(Tools(run.fpcalc, run.ffmpeg), manifest_dir=run.manifests, cache_path=run.cache)


def test_one_file_is_tagged_and_no_other_is_opened(library_run: LibraryRun) -> None:
    landed = a_pre_identity_file(library_run)
    other = a_pre_identity_file(library_run, OTHER_ISRC)
    untouched = other.read_bytes()

    assert tagger(library_run)(landed) == ()

    tags = library_run.tags(landed)
    assert tags[tagging.KEY_FIELD] == ISRC
    assert tagging.FINGERPRINT_FIELD in tags
    assert tagging.GAIN_FIELD in tags
    assert other.read_bytes() == untouched
    assert [Path(p).name for p in library_run.fpcalc.fingerprinted] == [landed.name]
    assert library_run.ffmpeg.measured == [landed.name]


def test_a_failed_measurement_is_named_and_the_rest_still_written(library_run: LibraryRun) -> None:
    landed = a_pre_identity_file(library_run)
    library_run.ffmpeg.answers[landed.name] = "broken"

    [problem] = tagger(library_run)(landed)

    assert problem.startswith("loudness not measured")
    tags = library_run.tags(landed)
    assert tagging.FINGERPRINT_FIELD in tags
    assert tagging.GAIN_FIELD not in tags
