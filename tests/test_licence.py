"""The packaging facts that carry the licence.

Read from the files that carry them, not from a recorded copy: a dependency,
a tool named by a module's executable constant, or a pinned model added
without a NOTICE entry, or a licence declaration that drifts back to a table,
fails here. The tools no module names are listed by hand below.
"""

from __future__ import annotations

import re
import tomllib
from pathlib import Path
from typing import TYPE_CHECKING

from deadwax.acquire import spotdl, ytdlp
from deadwax.library import fingerprint, loudness
from deadwax.narrate import audio, convert, models, ocr

if TYPE_CHECKING:
    from typing import Any

ROOT = Path(__file__).parents[1]
PYPROJECT = ROOT / "pyproject.toml"
LICENSE = ROOT / "LICENSE"
NOTICE = ROOT / "NOTICE"
TOOLS_LOCK = ROOT / "docker" / "tools.lock"

#: The copyleft (GPL, LGPL or MPL) packages the entrypoint installs from
#: docker/tools.lock, read from their distributions at the pinned versions.
LOCKED_COPYLEFT = {"certifi", "mutagen", "pykakasi", "spotapi", "text-unidecode", "unidecode"}

#: The tools themselves, whose pinned versions NOTICE's prose and table name.
LOCKED_TOOLS = {"yt-dlp", "yt-dlp-ejs", "spotdl", "deno"}

#: pdfplumber's own requirements, plus their transitive ones, which its
#: licence does not name in pyproject.toml but which a distribution carries.
PDF_DEPENDENCIES = {
    "pdfminer.six",
    "pillow",
    "pypdfium2",
    "charset-normalizer",
    "cryptography",
    "cffi",
    "pycparser",
}

#: Every tool a module runs, read from the constant it runs it by, plus the
#: ones no module names: git, qrencode, tailscale and uv.
EXTERNAL_TOOLS = {
    ytdlp.EXECUTABLE,
    ytdlp.JS_RUNTIME,
    spotdl.EXECUTABLE,
    fingerprint.EXECUTABLE,
    loudness.EXECUTABLE,
    audio.FFMPEG,
    convert.PANDOC,
    convert.EBOOK_CONVERT,
    ocr.OCRMYPDF,
    ocr.TESSERACT,
    "git",
    "qrencode",
    "tailscale",
    "uv",
}


def _pyproject() -> Any:
    return tomllib.loads(PYPROJECT.read_text())


def _names(requirements: list[str]) -> set[str]:
    return {
        re.split(r"[<>=!~;\[ ]", requirement, maxsplit=1)[0].lower() for requirement in requirements
    }


def test_license_is_a_pep_639_spdx_expression() -> None:
    project = _pyproject()["project"]
    assert project["license"] == "GPL-3.0-or-later"
    assert project["license-files"] == ["LICENSE", "NOTICE"]


def test_build_requirement_supports_pep_639() -> None:
    assert "hatchling>=1.27" in _pyproject()["build-system"]["requires"]


def test_license_file_is_the_gpl_3_text() -> None:
    text = LICENSE.read_text()
    assert "GNU GENERAL PUBLIC LICENSE" in text
    assert "Version 3, 29 June 2007" in text
    assert "END OF TERMS AND CONDITIONS" in text


def test_notice_names_every_python_dependency() -> None:
    notice = NOTICE.read_text().lower()
    project = _pyproject()["project"]
    requirements = list(project["dependencies"]) + list(project["optional-dependencies"]["narrate"])
    missing = sorted(name for name in _names(requirements) | PDF_DEPENDENCIES if name not in notice)
    assert not missing


def _external_tool_cells() -> list[str]:
    section = NOTICE.read_text().split("External tools\n", 1)[1].split("\n\n## ", 1)[0]
    section = re.split(r"\n[^\n]+\n-{3,}\n", section, maxsplit=1)[0]
    rows = [line for line in section.splitlines() if line.startswith("| ")]
    return [row.split("|")[1].strip().lower() for row in rows[1:]]


def test_notice_names_every_external_tool() -> None:
    cells = _external_tool_cells()
    missing = sorted(tool for tool in EXTERNAL_TOOLS if not any(tool in cell for cell in cells))
    assert not missing


def test_notice_names_every_fetched_model_with_its_pinned_hash() -> None:
    notice = NOTICE.read_text()
    for model in models.MODELS:
        assert model.archive in notice
        assert model.sha256 in notice


def test_notice_quotes_the_supertonic_use_restrictions() -> None:
    notice = NOTICE.read_text()
    assert "BigScience Open RAIL-M License" in notice
    assert "Use Restrictions" in notice
    assert "You agree not to use the Model or Derivatives of the Model" in notice


def test_notice_flags_the_gpl_data_the_kokoro_archive_ships() -> None:
    notice = NOTICE.read_text()
    assert "espeak-ng-data" in notice
    assert "GPL-3.0-or-later" in notice


def _lock_pins() -> dict[str, dict[str, str]]:
    """Each ``docker/tools.lock`` section, as its packages' pinned versions by name."""
    sections: dict[str, dict[str, str]] = {}
    pins: dict[str, str] = {}
    for line in TOOLS_LOCK.read_text().splitlines():
        if heading := re.fullmatch(r"\[([^\]]+)\]", line):
            pins = sections.setdefault(heading[1], {})
        elif python := re.match(r"([A-Za-z0-9._-]+)==([^\s;\\]+)", line):
            pins[python[1].lower()] = python[2]
        elif deno := re.match(r"\S+ (\S+) [0-9a-f]{64} ", line):
            pins["deno"] = deno[1]
    return sections


def _notice_rows() -> list[list[str]]:
    return [
        [cell.strip() for cell in line.split("|")[1:-1]]
        for line in NOTICE.read_text().splitlines()
        if line.startswith("| ")
    ]


def test_notice_names_the_lock_and_says_the_images_carry_no_downloader() -> None:
    notice = " ".join(NOTICE.read_text().split())
    assert "`docker/tools.lock`" in notice
    assert "No image carries yt-dlp, yt-dlp-ejs, deno or spotDL" in notice
    assert "neither pinned nor hash-checked" in notice
    assert not re.search(r"#\d+", notice)


def test_notice_has_a_row_for_every_tool_the_lock_installs() -> None:
    cells = _external_tool_cells()
    missing = sorted(tool for tool in _lock_pins() if not any(tool in cell for cell in cells))
    assert not missing, f"docker/tools.lock installs {missing}, which NOTICE's table does not name"


def test_notice_gives_each_locked_tool_its_pinned_version() -> None:
    notice = NOTICE.read_text()
    for section, pins in _lock_pins().items():
        for tool in LOCKED_TOOLS & pins.keys():
            assert f"{pins[tool]} under `[{section}]`" in notice or (
                tool == "yt-dlp-ejs" and f"yt-dlp-ejs {pins[tool]}" in notice
            ), f"NOTICE does not give {tool} {pins[tool]} under [{section}]"


def test_notice_lists_each_locked_copyleft_package_at_its_pin() -> None:
    rows = {(row[0], row[1].lower(), row[2]) for row in _notice_rows() if len(row) == 4}
    missing = sorted(
        f"[{section}] {name} {version}"
        for section, pins in _lock_pins().items()
        for name, version in pins.items()
        if name in LOCKED_COPYLEFT and (f"`[{section}]`", name, version) not in rows
    )
    assert not missing, f"NOTICE has no row for {missing}"
