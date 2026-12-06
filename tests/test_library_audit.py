"""The pieces the audit rests on, tested one at a time.

The acceptance file drives the whole thing through the CLI. This one pins the
two readings everything else depends on: what a filename says a file is, and
what a file's tags actually say.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from conftest import SILENT_OPUS

from deadwax.library import layout, tagging
from deadwax.library.audit import AUDITED, Audit, Status

if TYPE_CHECKING:
    from pathlib import Path

ISRC = "USMC15746289"
LOCAL_KEY = "DW4A8D62A2D69F60"


def given_audio(root: Path, relative: str) -> Path:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(SILENT_OPUS.read_bytes())
    return path


# --- What a filename says a file is -----------------------------------------


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        (f"Smokestack [{ISRC}].opus", ISRC),
        (f"bossa uh [{LOCAL_KEY}].opus", LOCAL_KEY),
        # ISO 3901 prints separators; a hand-renamed file may keep them.
        ("Smokestack [US-MC1-57-46289].opus", ISRC),
        (f"Smokestack [{ISRC.lower()}].opus", ISRC),
        ("Smokestack.opus", None),
        ("Remaster [2024-REMASTER-1].opus", None),
        ("Smokestack [].opus", None),
    ],
)
def test_the_key_in_a_filename_is_read_once_for_everything(
    tmp_path: Path, name: str, expected: str | None
) -> None:
    """index and the audit must not disagree about what a file is called."""
    assert layout.key_of(tmp_path / name) == expected


def test_only_audio_counts_as_a_file_to_audit(tmp_path: Path) -> None:
    """Cover art beside a track must not be mistaken for the track."""
    given_audio(tmp_path, f"Wolf/Moanin'/Smokestack [{ISRC}].opus")
    (tmp_path / "Wolf/Moanin'/cover.jpg").write_bytes(b"not audio")
    (tmp_path / "Wolf/Moanin'/lyrics.txt").write_text("not audio")

    found = layout.audio_files(tmp_path)

    assert [p.name for p in found] == [f"Smokestack [{ISRC}].opus"]


# --- What a file's tags actually say ----------------------------------------


def test_several_fields_come_back_from_one_open(tmp_path: Path) -> None:
    path = given_audio(tmp_path, "one.opus")
    tagging.write_fields(path, {tagging.KEY_FIELD: ISRC, tagging.SOURCE_FIELD: "spotify"})

    found = tagging.read_fields(path, AUDITED)

    assert found == {tagging.KEY_FIELD: ISRC, tagging.SOURCE_FIELD: "spotify"}


def test_an_absent_field_is_absent_rather_than_none(tmp_path: Path) -> None:
    """A dict of only what is there, so "missing" is a key test rather than a value test."""
    path = given_audio(tmp_path, "one.opus")

    found = tagging.read_fields(path, AUDITED)

    assert found == {}


def test_an_unreadable_file_is_none_rather_than_empty(tmp_path: Path) -> None:
    """The distinction read_field cannot make: corrupt is not the same as untagged."""
    path = tmp_path / "broken.opus"
    path.write_bytes(b"this is not an ogg stream")

    assert tagging.read_fields(path, AUDITED) is None
    assert tagging.read_fields(path, AUDITED) != {}


def test_an_empty_tag_is_an_absent_one(tmp_path: Path) -> None:
    """spotDL writes the field and leaves it empty, which is where "[]" came from."""
    path = given_audio(tmp_path, "one.opus")
    tagging.write_fields(path, {tagging.KEY_FIELD: "   "})

    assert tagging.read_fields(path, AUDITED) == {}


# --- What the audit decides -------------------------------------------------


def audit(root: Path, **kwargs: object) -> list[tuple[str, Status]]:
    summary = Audit(**kwargs).run(root)  # pyright: ignore[reportArgumentType]
    return [(outcome.path.name, outcome.status) for outcome in summary.outcomes]


def test_a_complete_file_is_never_decoded(tmp_path: Path) -> None:
    path = given_audio(tmp_path, f"Smokestack [{ISRC}].opus")
    tagging.write_fields(path, {tagging.KEY_FIELD: ISRC, tagging.FINGERPRINT_FIELD: "AQADalready"})

    # No fingerprinter at all: reaching for one would raise rather than skip.
    assert audit(tmp_path, write=True) == [(path.name, Status.COMPLETE)]


def test_a_file_missing_only_provenance_is_complete(tmp_path: Path) -> None:
    """Provenance is not derivable, so its absence is not work to be done."""
    path = given_audio(tmp_path, f"Smokestack [{ISRC}].opus")
    tagging.write_fields(path, {tagging.KEY_FIELD: ISRC, tagging.FINGERPRINT_FIELD: "AQADalready"})

    summary = Audit().run(tmp_path)

    assert summary.of(Status.COMPLETE)
    assert summary.lacking_source
    assert not summary.changed


def test_a_dry_run_writes_nothing_even_when_something_is_missing(tmp_path: Path) -> None:
    path = given_audio(tmp_path, f"Smokestack [{ISRC}].opus")
    before = path.read_bytes()

    summary = Audit(write=False).run(tmp_path)

    assert [o.status for o in summary.outcomes] == [Status.PLANNED]
    assert not summary.changed
    assert path.read_bytes() == before
