"""The on-disk layout, and the index that answers "do I already have this?"."""

from __future__ import annotations

from pathlib import Path

from deadwax.library import layout

SMOKESTACK = "USMC15746289"
TOMORROW = "GBAYE0601498"


def given_file(root: Path, relative: str) -> Path:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"not really audio")
    return path


def test_the_output_template_points_beside_the_library_not_into_it() -> None:
    """A download with no identity must not be visible to anything scanning the library.

    Beside rather than inside, and with no leading dot: spotDL strips one, so a
    hidden ".staging" inside the library silently became a visible "staging" that
    a media server would have indexed as albums (#12).
    """
    template = layout.output_template(Path("/mnt/storage/MusicLibrary"))

    assert template.startswith("/mnt/storage/MusicLibrary-staging/")
    assert template.endswith(".{output-ext}")


def test_the_template_does_not_ask_the_downloader_for_the_isrc() -> None:
    """spotDL renders {isrc} empty, which is where "[]" in every filename came from.

    deadwax writes it on the way out of staging instead, so asking for it here
    would only produce the bracket pair again (#12).
    """
    assert "{isrc}" not in layout.output_template(Path("/mnt/storage/MusicLibrary"))


def test_a_staged_file_is_not_part_of_the_library_yet(tmp_path: Path) -> None:
    """It has no identity, so nothing that reads the library may see it."""
    staged = layout.staging_root(tmp_path) / "Howlin' Wolf/Moanin'/Track.opus"
    staged.parent.mkdir(parents=True)
    staged.write_bytes(b"opus, allegedly")

    assert layout.index(tmp_path) == {}
    assert layout.find(tmp_path, SMOKESTACK) is None
    assert layout.staged(tmp_path) == [staged]


def test_adopting_puts_the_identity_in_the_name(tmp_path: Path) -> None:
    staged = layout.staging_root(tmp_path) / "Howlin' Wolf/Moanin'/Track.opus"
    staged.parent.mkdir(parents=True)
    staged.write_bytes(b"opus, allegedly")

    landed = layout.adopt(tmp_path, staged, SMOKESTACK)

    assert landed == tmp_path / f"Howlin' Wolf/Moanin'/Track [{SMOKESTACK}].opus"
    assert layout.find(tmp_path, SMOKESTACK) == landed
    assert layout.staged(tmp_path) == []
    assert not staged.exists()


def test_an_indexed_file_is_found_by_its_isrc(tmp_path: Path) -> None:
    path = given_file(tmp_path, f"Howlin' Wolf/Moanin'/Smokestack Lightning [{SMOKESTACK}].opus")

    assert layout.index(tmp_path) == {SMOKESTACK: path}


def test_a_missing_library_is_an_empty_one(tmp_path: Path) -> None:
    """A fresh install has no library yet, and that is not a failure."""
    assert layout.index(tmp_path / "never-created") == {}


def test_a_file_without_an_isrc_is_not_indexed(tmp_path: Path) -> None:
    """Whatever else is in the library is somebody else's file, not an acquisition."""
    given_file(tmp_path, "Various/Mixtape/track01.mp3")

    assert layout.index(tmp_path) == {}


def test_artwork_beside_a_track_is_not_mistaken_for_the_track(tmp_path: Path) -> None:
    given_file(tmp_path, f"Beatles/Revolver/Tomorrow Never Knows [{TOMORROW}].jpg")

    assert layout.index(tmp_path) == {}


def test_a_hyphenated_isrc_in_a_filename_still_matches(tmp_path: Path) -> None:
    """ISO 3901 prints the separators; a hand-renamed file may well keep them."""
    path = given_file(tmp_path, "Beatles/Revolver/Tomorrow Never Knows [GB-AYE-06-01498].flac")

    assert layout.index(tmp_path) == {TOMORROW: path}


def test_two_files_claiming_one_isrc_resolve_the_same_way_every_run(tmp_path: Path) -> None:
    """A re-download under a changed title leaves both behind. Pick deterministically."""
    given_file(tmp_path, f"Wolf/Moanin'/Smokestack Lightnin' [{SMOKESTACK}].opus")
    given_file(tmp_path, f"Wolf/Moanin'/Smokestack Lightning [{SMOKESTACK}].opus")

    assert layout.index(tmp_path) == layout.index(tmp_path)
    assert len(layout.index(tmp_path)) == 1


def test_every_suffix_the_index_accepts_is_lowercase() -> None:
    """The suffix check lowercases what it is given; the set has to agree."""
    assert all(suffix == suffix.lower() for suffix in layout.AUDIO_SUFFIXES)


def test_an_uppercase_extension_is_still_audio(tmp_path: Path) -> None:
    path = given_file(tmp_path, f"Wolf/Moanin'/Smokestack Lightning [{SMOKESTACK}].OPUS")

    assert layout.index(tmp_path) == {SMOKESTACK: path}


def test_find_answers_no_for_something_that_is_not_an_isrc(tmp_path: Path) -> None:
    """A non-ISRC must not match a filename whose brackets are also not an ISRC."""
    given_file(tmp_path, "A/B/Some Track [2024-REMASTER-1].opus")

    assert layout.find(tmp_path, "not-an-isrc") is None
    assert layout.index(tmp_path) == {}


def test_find_and_index_agree_on_what_is_present(tmp_path: Path) -> None:
    path = given_file(tmp_path, f"Wolf/Moanin'/Smokestack Lightning [{SMOKESTACK}].opus")

    assert layout.find(tmp_path, SMOKESTACK) == path
    assert layout.index(tmp_path)[SMOKESTACK] == path


def test_playlists_live_inside_the_library_rather_than_beside_it() -> None:
    """Navidrome resolves an .m3u entry against the playlist's own directory.

    A playlists directory outside the library tree makes that path unwritable,
    and the resulting import is empty rather than broken — which is why this is
    a layout decision rather than a render one.
    """
    root = Path("/mnt/storage/MusicLibrary")

    assert layout.playlists_root(root).parent == root
    assert layout.playlist_path(root, "late-night") == root / "Playlists/late-night.m3u8"


def test_a_rendered_playlist_is_not_mistaken_for_audio(tmp_path: Path) -> None:
    """The index walks the whole tree, and the playlists are inside it."""
    given_file(tmp_path, "Playlists/late-night.m3u8")

    assert layout.index(tmp_path) == {}
