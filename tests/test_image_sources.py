"""The images' copyleft source bundle (#154), checked without building an image.

``docker/copyleft.py`` runs against a dpkg database and site-packages made here,
read through the real ``dpkg-query``; ``docker/check-sources.sh`` runs under
``sh`` against the rows and index it would be given in CI. The images
themselves are built and checked by the docker-image CI job.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[1]
LISTER = ROOT / "docker" / "copyleft.py"
CHECK = ROOT / "docker" / "check-sources.sh"
BUNDLE = ROOT / "docker" / "source-bundle.sh"
UPSTREAM = ROOT / "docker" / "upstream-sources.tsv"
LOCK = ROOT / "uv.lock"
#: The wheels copyleft.py's EMBEDS_COPYLEFT names, by their uv.lock name.
BUNDLED_WHEELS = {"sherpa-onnx"}
SHERPA_VERSION = "1.13.8+cuda12.cudnn9.onnxruntime1.28.2"
DOCKERFILE = ROOT / "Dockerfile"
DOCKERIGNORE = ROOT / ".dockerignore"
NOTICE = ROOT / "NOTICE"

GPL = "License: GPL-2+\n This program is free software."

#: apt-cache, as it answers for pandoc's closure: real -dev packages, a virtual
#: one GHC provides (in angle brackets), a binNMU and a library built by pandoc.
APT_CACHE_STUB = r"""
virtual='<libghc-base-dev-4.15.1.0-abc12>'
case $1 in
depends)
    printf '%s\n' libghc-pandoc-dev '  Depends: libghc-texmath-dev' libghc-texmath-dev
    printf '%s\n' "  Depends: $virtual" libghc-skylighting-dev "$virtual" ;;
show)
    printf 'Package: %s\n' "$3"
    case $3 in
    libghc-pandoc-dev) printf 'Source: pandoc\nVersion: 2.17.1.1-2~deb12u1\n' ;;
    libghc-texmath-dev) printf 'Source: haskell-texmath (0.12.4-1)\nVersion: 0.12.4-1+b2\n' ;;
    libghc-skylighting-dev) printf 'Source: haskell-skylighting\nVersion: 0.12.3.1-1\n' ;;
    *) exit 100 ;;
    esac ;;
esac
"""
MIT = "License: Expat\n Permission is hereby granted, free of charge."

INDEX = (
    "ffmpeg\t7:5.1.7-0+deb12u1\tffmpeg_5.1.7-0+deb12u1.dsc\t5009\tSHA256:aa\n"
    "ffmpeg\t7:5.1.7-0+deb12u1\tffmpeg_5.1.7.orig.tar.xz\t10\tSHA256:bb\n"
    "git\t1:2.39.5-0+deb12u2\tgit_2.39.5-0+deb12u2.dsc\t3000\tSHA256:cc\n"
)


def _status_entry(
    package: str, version: str, source: str | None = None, extra: str | None = None
) -> str:
    lines = [
        f"Package: {package}",
        "Status: install ok installed",
        "Architecture: amd64",
        f"Version: {version}",
    ]
    if source:
        lines.append(f"Source: {source}")
    if extra:
        lines.append(extra)
    lines.append("Description: a test package")
    return "\n".join(lines) + "\n\n"


def _dpkg_database(
    tmp_path: Path,
    packages: dict[str, tuple[str, str | None, str | None]],
    extra: dict[str, str] | None = None,
) -> Path:
    """packages: name -> (version, Source field, copyright text or None for no file);
    extra: name -> further status lines, such as a Built-Using field."""
    admindir = tmp_path / "dpkg"
    (admindir / "info").mkdir(parents=True)
    (admindir / "updates").mkdir()
    (admindir / "available").write_text("")
    status = "".join(
        _status_entry(name, version, source, (extra or {}).get(name))
        for name, (version, source, _) in packages.items()
    )
    (admindir / "status").write_text(status)
    for name, (_, _, copyright_text) in packages.items():
        if copyright_text is not None:
            doc = tmp_path / "doc" / name
            doc.mkdir(parents=True)
            (doc / "copyright").write_text(copyright_text)
    (tmp_path / "doc").mkdir(exist_ok=True)
    return admindir


def _distribution(
    site: Path,
    name: str,
    licence: str | None,
    files: list[str],
    *,
    write: bool = True,
    version: str = "1.0",
    licence_files: dict[str, str] | None = None,
) -> None:
    info = site / f"{name}-{version}.dist-info"
    (info / "licenses").mkdir(parents=True)
    metadata = f"Metadata-Version: 2.4\nName: {name}\nVersion: {version}\n"
    if licence:
        metadata += f"License-Expression: {licence}\n"
    record = [*files, f"{info.name}/METADATA,,", f"{info.name}/RECORD,,"]
    for file, text in (licence_files or {}).items():
        metadata += f"License-File: {file}\n"
        (info / "licenses" / file).write_bytes(text.encode("latin-1"))
        record.append(f"{info.name}/licenses/{file}")
    (info / "METADATA").write_text(metadata)
    (info / "RECORD").write_text("".join(f"{line.split(',')[0]},,\n" for line in record))
    if write:
        for file in files:
            path = site / file
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("")


def _list(*args: str) -> list[str]:
    result = subprocess.run(
        [sys.executable, "-I", str(LISTER), *args], check=True, capture_output=True, text=True
    )
    return result.stdout.splitlines()


def _check(tmp_path: Path, rows: str, index: str = INDEX) -> subprocess.CompletedProcess[str]:
    rows_file = tmp_path / "rows.tsv"
    index_file = tmp_path / "SOURCES"
    rows_file.write_text(rows)
    index_file.write_text(index)
    return subprocess.run(
        ["sh", str(CHECK), str(rows_file), str(index_file)],
        capture_output=True,
        text=True,
        check=False,
    )


needs_dpkg = pytest.mark.skipif(shutil.which("dpkg-query") is None, reason="needs dpkg-query")


@needs_dpkg
def test_lister_names_each_copyleft_package_by_the_source_it_was_built_from(
    tmp_path: Path,
) -> None:
    admindir = _dpkg_database(
        tmp_path,
        {
            "libavcodec59": ("7:5.1.7-0+deb12u1", "ffmpeg", GPL),
            "git": ("1:2.39.5-0+deb12u2", None, GPL),
            "libexpat1": ("2.5.0-1", "expat", MIT),
            "mystery": ("1.0", None, None),
            "rebuilt": ("1.2-3+b1", "upstream (1.2-3)", "GNU Lesser General Public License"),
        },
    )
    rows = _list("--deb-only", "--admindir", str(admindir), "--doc-root", str(tmp_path / "doc"))
    assert rows == [
        "deb\tgit\t1:2.39.5-0+deb12u2\tgit\t1:2.39.5-0+deb12u2",
        "deb\tlibavcodec59\t7:5.1.7-0+deb12u1\tffmpeg\t7:5.1.7-0+deb12u1",
        "deb\tmystery\t1.0\tmystery\t1.0",
        "deb\trebuilt\t1.2-3+b1\tupstream\t1.2-3",
    ]


@needs_dpkg
def test_lister_says_where_a_copyleft_python_distribution_keeps_its_source(
    tmp_path: Path,
) -> None:
    admindir = _dpkg_database(tmp_path, {})
    site = tmp_path / "site-packages"
    _distribution(site, "puregpl", "GPL-3.0-or-later", ["puregpl/__init__.py"])
    _distribution(site, "compiledgpl", "LGPL-2.1-or-later", ["compiledgpl/_fast.so"])
    _distribution(site, "strippedgpl", "GPL-2.0-only", ["strippedgpl/__init__.py"], write=False)
    _distribution(site, "permissive", "MIT", ["permissive/__init__.py"])
    rows = _list(
        "--admindir",
        str(admindir),
        "--doc-root",
        str(tmp_path / "doc"),
        "--site-packages",
        str(site),
    )
    assert rows == [
        "python\tcompiledgpl\t1.0\t-",
        "python\tpuregpl\t1.0\timage",
        "python\tstrippedgpl\t1.0\t-",
    ]


@needs_dpkg
def test_lister_owes_the_source_a_copyleft_package_was_built_using(tmp_path: Path) -> None:
    admindir = _dpkg_database(
        tmp_path,
        {"libslang2": ("2.3.3-3", "slang2", GPL), "libre2-9": ("20220601+dfsg-1+b1", "re2", MIT)},
        extra={
            "libslang2": "Built-Using: unicode-data (= 15.0.0-1)",
            "libre2-9": "Built-Using: unicode-data (= 15.0.0-1)",
        },
    )
    rows = _list("--deb-only", "--admindir", str(admindir), "--doc-root", str(tmp_path / "doc"))
    assert rows == [
        "deb\tlibslang2\t2.3.3-3\tslang2\t2.3.3-3",
        "deb\tlibslang2 (built using unicode-data)\t2.3.3-3\tunicode-data\t15.0.0-1",
    ]


@needs_dpkg
def test_lister_reads_a_licence_declared_only_as_a_licence_file(tmp_path: Path) -> None:
    admindir = _dpkg_database(tmp_path, {})
    site = tmp_path / "site-packages"
    # Encoded latin-1, so the \xa9 is not UTF-8, as a real licence file in books is not.
    gpl_text = "GNU GENERAL PUBLIC LICENSE\nVersion 3, 29 June 2007\n\xa9 2007 FSF\n"
    _distribution(
        site, "spotapi", None, ["spotapi/__init__.py"], licence_files={"LICENSE": gpl_text}
    )
    notice = (
        "Copyright (C) 2020 A. Person\n\nThis library is free software; you can redistribute it"
    )
    _distribution(site, "noticed", None, ["noticed/__init__.py"], licence_files={"COPYING": notice})
    # Each of these names the GPL past its opening, and none of them is one.
    mpl_text = "Mozilla Public License Version 2.0\n" + "x\n" * 50 + "GNU General Public License"
    _distribution(
        site, "certifi", None, ["certifi/__init__.py"], licence_files={"LICENSE": mpl_text}
    )
    runtime_exception = (
        "GCC RUNTIME LIBRARY EXCEPTION\n\nVersion 3.1, 31 March 2009\n\nCopyright (C) 2009\n"
        "Everyone is permitted to copy\nThis GCC Runtime Library Exception is an additional\n"
        "permission under section 7 of the GNU General Public License, version\n"
    )
    _distribution(
        site,
        "pdfbinding",
        "BSD-3-Clause",
        ["pdfbinding/__init__.py"],
        licence_files={"libgcc.txt": runtime_exception},
    )
    rows = _list(
        "--admindir",
        str(admindir),
        "--doc-root",
        str(tmp_path / "doc"),
        "--site-packages",
        str(site),
    )
    assert rows == ["python\tnoticed\t1.0\timage", "python\tspotapi\t1.0\timage"]


@needs_dpkg
def test_lister_names_a_wheel_that_embeds_copyleft_code_for_the_bundle(tmp_path: Path) -> None:
    admindir = _dpkg_database(tmp_path, {})
    site = tmp_path / "site-packages"
    _distribution(
        site, "sherpa_onnx", "Apache-2.0", ["sherpa_onnx/_sherpa_onnx.so"], version=SHERPA_VERSION
    )
    rows = _list(
        "--admindir",
        str(admindir),
        "--doc-root",
        str(tmp_path / "doc"),
        "--site-packages",
        str(site),
    )
    assert rows == [f"python\tsherpa-onnx\t{SHERPA_VERSION}\tbundle"]


def test_check_passes_a_bundled_wheel_only_at_the_version_the_bundle_holds(
    tmp_path: Path,
) -> None:
    index = INDEX + f"sherpa-onnx\t{SHERPA_VERSION}\tespeak-ng-ed530aa.zip\t1\tSHA256:dd\n"
    held = _check(tmp_path, f"python\tsherpa-onnx\t{SHERPA_VERSION}\tbundle\n", index)
    assert held.returncode == 0, held.stdout
    bumped = _check(tmp_path, "python\tsherpa-onnx\t1.14.0\tbundle\n", index)
    assert bumped.returncode == 1
    assert "no source in the bundle for Python sherpa-onnx 1.14.0" in bumped.stdout


def test_every_bundled_wheel_has_its_source_pinned_at_the_locked_version() -> None:
    lock = tomllib.loads(LOCK.read_text())
    locked = {
        (package["name"], package["version"])
        for package in lock["package"]
        if package["name"] in BUNDLED_WHEELS
    }
    pinned = {
        tuple(line.split("\t")[:2])
        for line in UPSTREAM.read_text().splitlines()
        if line and not line.startswith("#")
    }
    linux = {(name, version) for name, version in locked if "+cuda" in version}
    assert linux
    assert linux <= pinned


def test_static_sources_names_every_haskell_library_pandoc_links(tmp_path: Path) -> None:
    stub = tmp_path / "apt-cache"
    stub.write_text(APT_CACHE_STUB)
    result = subprocess.run(
        ["sh", str(BUNDLE), "static-sources", "pandoc"],
        env={**os.environ, "APT_CACHE": f"sh {stub}"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert sorted(result.stdout.splitlines()) == [
        "haskell-skylighting\t0.12.3.1-1",
        "haskell-texmath\t0.12.4-1",
        "pandoc\t2.17.1.1-2~deb12u1",
    ]


def test_static_sources_refuses_an_executable_it_has_no_map_for() -> None:
    result = subprocess.run(
        ["sh", str(BUNDLE), "static-sources", "shellcheck"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 1
    assert "shellcheck is not in HASKELL_EXECUTABLES" in result.stderr


def test_check_passes_when_every_copyleft_package_has_its_source(tmp_path: Path) -> None:
    result = _check(
        tmp_path,
        "deb\tlibavcodec59\t7:5.1.7-0+deb12u1\tffmpeg\t7:5.1.7-0+deb12u1\n"
        "deb\tgit\t1:2.39.5-0+deb12u2\tgit\t1:2.39.5-0+deb12u2\n"
        "python\tmutagen\t1.48.1\timage\n",
    )
    assert result.returncode == 0, result.stdout
    assert "3 copyleft packages, each with its source" in result.stdout


def test_check_fails_naming_a_package_the_bundle_has_no_source_for(tmp_path: Path) -> None:
    result = _check(
        tmp_path,
        "deb\tgit\t1:2.39.5-0+deb12u2\tgit\t1:2.39.5-0+deb12u2\ndeb\tplanted\t1.0\tplanted\t1.0\n",
    )
    assert result.returncode == 1
    assert "no source in the bundle for planted 1.0 (source package planted 1.0)" in result.stdout


def test_check_fails_when_the_bundle_holds_another_version(tmp_path: Path) -> None:
    result = _check(tmp_path, "deb\tgit\t1:2.39.5-0+deb12u3\tgit\t1:2.39.5-0+deb12u3\n")
    assert result.returncode == 1
    assert "git 1:2.39.5-0+deb12u3" in result.stdout


def test_check_fails_on_a_python_distribution_with_compiled_code(tmp_path: Path) -> None:
    result = _check(tmp_path, "python\tcompiledgpl\t1.0\t-\n")
    assert result.returncode == 1
    assert "no source for Python compiledgpl 1.0" in result.stdout


@pytest.mark.parametrize("rows", ["", "garbage without tabs\n"])
def test_check_never_passes_on_a_listing_it_cannot_read(tmp_path: Path, rows: str) -> None:
    assert _check(tmp_path, rows).returncode == 1


def _stages() -> list[str]:
    return re.findall(r"^FROM \S+ AS (\S+)$", DOCKERFILE.read_text(), flags=re.MULTILINE)


def test_dockerfile_builds_the_source_bundle_and_its_index() -> None:
    stages = _stages()
    assert {"source-index", "sources"} <= set(stages)
    # The last stage is what a build with no --target makes; it stays an image.
    assert stages[-1] == "books-cuda"


def test_every_script_the_dockerfile_copies_is_in_the_build_context() -> None:
    allowed = set(DOCKERIGNORE.read_text().splitlines())
    copied = re.findall(r"^COPY (?!--from)(.+) \S+$", DOCKERFILE.read_text(), flags=re.MULTILINE)
    scripts = {path for line in copied for path in line.split() if path.startswith("docker/")}
    assert scripts
    assert not {path for path in scripts if f"!{path}" not in allowed}


def test_notice_points_the_images_copyleft_tools_at_the_source_bundle() -> None:
    notice = NOTICE.read_text()
    assert "`sources`" in notice
    assert "docker/check-sources.sh" in notice
    for embedded in ("espeak-ng", "libghc-pandoc-dev", "upstream-sources.tsv"):
        assert embedded in notice
