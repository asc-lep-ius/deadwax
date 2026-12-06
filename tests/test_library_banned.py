"""``banned.csv`` and the archive a deleted song's file goes to (#55).

The ban list is a committed decision file: what is written is read back exactly,
and a row that cannot be read stops every reader rather than quietly unbanning
a recording. The archive move keeps every byte, across filesystems too, and is
safe to repeat.
"""

from __future__ import annotations

import errno
import os
from pathlib import Path, PurePosixPath

import pytest

from deadwax.library import archive, banned
from deadwax.library.archive import ArchiveError
from deadwax.library.banned import Ban, BannedError

HEADER = ",".join(banned.FIELDS)
SMOKESTACK = Ban(
    key="USMC15746289",
    isrc="USMC15746289",
    mbid=None,
    title="Smokestack Lightning",
    artists=("Howlin' Wolf",),
    banned_at="2026-10-30T09:00:00Z",
    archived=(PurePosixPath("Howlin' Wolf/Moanin'/Smokestack Lightning [USMC15746289].opus"),),
)
BOSSA = Ban(
    key="DW1C5CAA97850EB2",
    isrc=None,
    mbid="3f5c1e2a-7d4b-4c8e-9a61-2b7d0e9f4c13",
    title="bossa uh, the remix",
    artists=("potsu", "Night Tempo"),
    banned_at="2026-10-30T09:05:00Z",
    archived=(PurePosixPath("potsu/Singles/a [DW1C5CAA97850EB2].opus"), PurePosixPath("b.opus")),
)


def saved(path: Path, *bans: Ban) -> Path:
    for ban in bans:
        banned.write(path, banned.with_ban(path, ban))
    return path


def test_what_is_written_reads_back_exactly(tmp_path: Path) -> None:
    path = saved(tmp_path / "banned.csv", SMOKESTACK, BOSSA)

    read = banned.load(path)

    assert list(read) == [SMOKESTACK, BOSSA]
    assert path.read_text(encoding="utf-8").splitlines()[0] == HEADER


def test_appending_keeps_every_earlier_row_byte_for_byte(tmp_path: Path) -> None:
    path = saved(tmp_path / "banned.csv", SMOKESTACK)
    before = path.read_text(encoding="utf-8")

    saved(path, BOSSA)

    assert path.read_text(encoding="utf-8").startswith(before)


def test_a_missing_file_bans_nothing(tmp_path: Path) -> None:
    assert len(banned.load(tmp_path / "banned.csv")) == 0


def test_a_ban_is_found_by_any_isrc_or_by_its_mbid(tmp_path: Path) -> None:
    read = banned.load(saved(tmp_path / "banned.csv", SMOKESTACK, BOSSA))

    assert read.matching("GBAAA0000001", ["USMC15746289"], None) == SMOKESTACK
    assert read.matching(None, (), BOSSA.mbid and BOSSA.mbid.upper()) == BOSSA
    assert read.matching("GBAAA0000001", (), None) is None


@pytest.mark.parametrize(
    ("text", "said"),
    [
        ("key,isrc,title\n", "not the header"),
        (f"{HEADER}\nnot-a-key,,,t,a,2026-10-30T00:00:00Z,x.opus\n", "is not a deadwax identity"),
        (
            f"{HEADER}\nusmc15746289,,,t,a,2026-10-30T00:00:00Z,x.opus\n",
            "is not a deadwax identity",
        ),
        (f"{HEADER}\nUSMC15746289,nope,,t,a,2026-10-30T00:00:00Z,x.opus\n", "is not an ISRC"),
        (f"{HEADER}\nUSMC15746289,,,t,a,,x.opus\n", "has no banned_at"),
        (f"{HEADER}\nUSMC15746289,,,t,a\n", "has 5 columns"),
        (f"{HEADER}\nUSMC15746289,,,t,a,2026-10-30T00:00:00Z,/etc/passwd\n", "inside the library"),
        (f"{HEADER}\nUSMC15746289,,,t,a,2026-10-30T00:00:00Z,../up.opus\n", "inside the library"),
        (
            f"{HEADER}\nUSMC15746289,,,t,a,2026-10-30T00:00:00Z,x.opus\n"
            "USMC15746289,,,t,a,2026-10-30T00:00:00Z,y.opus\n",
            "banned twice",
        ),
    ],
)
def test_a_malformed_row_is_refused_loudly_never_skipped(
    tmp_path: Path, text: str, said: str
) -> None:
    path = tmp_path / "banned.csv"
    path.write_text(text, encoding="utf-8")

    with pytest.raises(BannedError, match=said):
        banned.load(path)


def test_the_refusal_names_the_line(tmp_path: Path) -> None:
    path = saved(tmp_path / "banned.csv", SMOKESTACK)
    with path.open("a", encoding="utf-8") as stream:
        stream.write("garbage,,,t,a,2026-10-30T00:00:00Z,x.opus\n")

    with pytest.raises(BannedError, match=r"banned\.csv line 3"):
        banned.load(path)


def test_the_undo_names_the_row_and_every_archived_file() -> None:
    said = BOSSA.undo()

    assert "delete the DW1C5CAA97850EB2 row from banned.csv" in said
    assert "potsu/Singles/a [DW1C5CAA97850EB2].opus, b.opus" in said


# --- The archive -----------------------------------------------------------------

RELATIVE = PurePosixPath("Howlin' Wolf/Moanin'/Smokestack [USMC15746289].opus")
AUDIO = b"OggS" + bytes(range(256)) * 64


@pytest.fixture
def library(tmp_path: Path) -> Path:
    root = tmp_path / "MusicLibrary"
    (root / RELATIVE).parent.mkdir(parents=True)
    (root / RELATIVE).write_bytes(AUDIO)
    (root / "Howlin' Wolf" / "Other Album").mkdir()
    return root


def test_the_archive_is_beside_the_library(library: Path) -> None:
    assert archive.default_root(library) == library.parent / "MusicLibrary-archive"


def test_a_move_keeps_the_path_and_every_byte(library: Path) -> None:
    root = archive.default_root(library)

    landed = archive.move(library, root, RELATIVE)

    assert landed == root / RELATIVE
    assert landed.read_bytes() == AUDIO
    assert not (library / RELATIVE).exists()
    # The emptied album goes; the artist, who has another, stays.
    assert not (library / RELATIVE).parent.exists()
    assert (library / "Howlin' Wolf").is_dir()


def test_a_move_across_filesystems_copies_checks_and_only_then_unlinks(
    library: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def across(source: object, target: object) -> None:
        raise OSError(errno.EXDEV, "Invalid cross-device link")

    monkeypatch.setattr(os, "rename", across)
    root = archive.default_root(library)

    landed = archive.move(library, root, RELATIVE)

    assert landed.read_bytes() == AUDIO
    assert not (library / RELATIVE).exists()
    assert [path.name for path in landed.parent.iterdir()] == [landed.name]


def test_a_copy_that_differs_leaves_the_library_as_it_was(
    library: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def across(source: object, target: object) -> None:
        raise OSError(errno.EXDEV, "Invalid cross-device link")

    def damaged(source: Path, target: Path) -> None:
        Path(target).write_bytes(b"not quite")

    monkeypatch.setattr(os, "rename", across)
    monkeypatch.setattr(archive.shutil, "copy2", damaged)
    root = archive.default_root(library)

    with pytest.raises(ArchiveError, match="differs"):
        archive.move(library, root, RELATIVE)

    assert (library / RELATIVE).read_bytes() == AUDIO
    assert list((root / RELATIVE).parent.iterdir()) == []


def test_a_move_already_made_is_done(library: Path) -> None:
    root = archive.default_root(library)
    archive.move(library, root, RELATIVE)

    assert archive.move(library, root, RELATIVE) == root / RELATIVE


def test_a_file_in_neither_place_is_refused(library: Path) -> None:
    with pytest.raises(ArchiveError, match="is not in the library"):
        archive.move(library, archive.default_root(library), PurePosixPath("gone.opus"))


def test_a_path_out_of_the_library_is_refused(library: Path) -> None:
    with pytest.raises(ArchiveError, match="inside the library"):
        archive.move(library, archive.default_root(library), PurePosixPath("../escape.opus"))
