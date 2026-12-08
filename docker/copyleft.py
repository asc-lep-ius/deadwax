"""List the copyleft packages installed in an image, one tab-separated row each.

Run inside the image, which has ``python3`` and ``dpkg-query`` and nothing of
deadwax's needed: ``docker run --rm -i --entrypoint python3 IMAGE -I - < docker/copyleft.py``.
Standard library only, so it runs against any image built from the Dockerfile.

    deb     <package> <version> <source package> <source version>
    python  <name> <version> image | bundle | -

A Debian package counts as copyleft when its copyright file names a GPL, LGPL
or AGPL licence, and also when it has no copyright file at all: a package whose
licence cannot be read is owed its source until shown otherwise. Its source is
what the Dockerfile's ``sources`` target fetches, and ``check-sources.sh``
compares these rows against that bundle's index. A source package one of them
was built using (its ``Built-Using`` and ``Static-Built-Using`` fields) is owed
too, and gets a ``deb`` row of its own, named ``<package> (built using ...)``.

A Python distribution counts when its metadata names one of those licences, or
a licence file it declares opens with one. Its last field is ``image`` when its
source ships in the image itself -- every file it installed is Python source or
data, and every ``.py`` it lists is present -- and ``-`` when it carries a
compiled extension, whose source nothing provides. A wheel whose metadata says
nothing copyleft but whose compiled code embeds copyleft code is named in
``EMBEDS_COPYLEFT`` and listed as ``bundle``, under its normalised name: its
source is pinned in ``docker/upstream-sources.tsv`` and is in the bundle.
"""

from __future__ import annotations

import argparse
import glob
import importlib.metadata
import re
import subprocess
import sys
from pathlib import Path

COPYLEFT = re.compile(r"\b[AL]?GPL|General Public Licen[cs]e")
DOC_ROOT = Path("/usr/share/doc")
#: deadwax's own environment. The downloaders' are not in the image (#159): the
#: entrypoint installs them into a volume at first start.
SITE_PACKAGES = ("/opt/deadwax/lib/python3*/site-packages",)
COMPILED_SUFFIXES = (".so", ".pyd", ".dylib")
QUERY_FORMAT = (
    "${db:Status-Status}\t${Package}\t${Version}\t${source:Package}\t${source:Version}"
    "\t${Built-Using}, ${Static-Built-Using}\n"
)
BUILT_USING = re.compile(r"([^\s,(]+)\s*\(=\s*([^)\s]+)\)")
#: A declared licence file is copyleft when it opens with a GPL text's title,
#: or with the "is free software" notice that puts a file under one. Only the
#: opening is read: the MPL 2.0, the LLVM exception and the GCC Runtime Library
#: Exception all name the GPL further in, and none of them is one.
GPL_TITLE = re.compile(r"\bGNU (?:AFFERO |LESSER |LIBRARY )?GENERAL PUBLIC LICEN[CS]E\b", re.I)
FREE_SOFTWARE_NOTICE = re.compile(r"is free software[;:,]? you can redistribute it", re.I)
TITLE_LINES = 2
NOTICE_LINES = 6
#: Wheels whose metadata declares a permissive licence while their compiled
#: extension links copyleft code, by normalised name, with what it embeds.
EMBEDS_COPYLEFT = {
    "sherpa-onnx": "espeak-ng (GPL-3.0-or-later), linked into _sherpa_onnx",
}


def deb_rows(admindir: str | None, doc_root: Path) -> list[str]:
    command = ["dpkg-query", "-W", "-f", QUERY_FORMAT]
    if admindir:
        command.insert(1, f"--admindir={admindir}")
    listing = subprocess.run(command, check=True, capture_output=True, text=True).stdout
    rows: list[str] = []
    for line in listing.splitlines():
        status, package, version, source, source_version, built_using = line.split("\t")
        if status != "installed" or not _deb_is_copyleft(doc_root / package / "copyright"):
            continue
        rows.append(f"deb\t{package}\t{version}\t{source}\t{source_version}")
        for used, used_version in BUILT_USING.findall(built_using):
            rows.append(f"deb\t{package} (built using {used})\t{version}\t{used}\t{used_version}")
    return rows


def _deb_is_copyleft(copyright_file: Path) -> bool:
    try:
        text = copyright_file.read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        return True
    return COPYLEFT.search(text) is not None


def python_rows(site_packages: list[str]) -> list[str]:
    rows: list[str] = []
    for dist in importlib.metadata.distributions(path=site_packages):
        name = re.sub(r"[-_.]+", "-", dist.metadata["Name"]).lower()
        if name in EMBEDS_COPYLEFT:
            rows.append(f"python\t{name}\t{dist.version}\tbundle")
        elif _python_is_copyleft(dist):
            where = "image" if _source_in_image(dist) else "-"
            rows.append(f"python\t{dist.metadata['Name']}\t{dist.version}\t{where}")
    return rows


def _python_is_copyleft(dist: importlib.metadata.Distribution) -> bool:
    metadata = dist.metadata
    declared = [
        metadata.get("License-Expression") or "",
        metadata.get("License") or "",
        *(metadata.get_all("Classifier") or []),
    ]
    for name in metadata.get_all("License-File") or []:
        if _licence_file_is_copyleft(_read_licence_file(dist, name)):
            return True
    return any(COPYLEFT.search(text) for text in declared)


def _read_licence_file(dist: importlib.metadata.Distribution, name: str) -> str:
    """The licence file as RECORD lists it, read leniently: some are not UTF-8."""
    for path in dist.files or []:
        if str(path).endswith((f".dist-info/licenses/{name}", f".dist-info/{name}")):
            located = Path(str(dist.locate_file(path)))
            if located.is_file():
                return located.read_text(encoding="utf-8", errors="replace")
    return ""


def _licence_file_is_copyleft(text: str) -> bool:
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return bool(
        GPL_TITLE.search(" ".join(lines[:TITLE_LINES]))
        or FREE_SOFTWARE_NOTICE.search(" ".join(lines[:NOTICE_LINES]))
    )


def _source_in_image(dist: importlib.metadata.Distribution) -> bool:
    files = dist.files
    if not files:
        return False
    if any(str(path).endswith(COMPILED_SUFFIXES) for path in files):
        return False
    sources = [path for path in files if path.suffix == ".py"]
    return bool(sources) and all(Path(str(dist.locate_file(path))).is_file() for path in sources)


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        description="List the copyleft packages installed in an image."
    )
    parser.add_argument("--admindir", help="the dpkg database to read (dpkg-query's default)")
    parser.add_argument("--doc-root", type=Path, default=DOC_ROOT)
    parser.add_argument(
        "--site-packages",
        action="append",
        help="a site-packages directory to read; repeatable (the image's venvs by default)",
    )
    parser.add_argument("--deb-only", action="store_true", help="list no Python distributions")
    args = parser.parse_args(argv)
    rows = deb_rows(args.admindir, args.doc_root)
    if not args.deb_only:
        site_packages: list[str] = args.site_packages or [
            path for pattern in SITE_PACKAGES for path in sorted(glob.glob(pattern))
        ]
        rows += python_rows(site_packages)
    sys.stdout.write("".join(f"{row}\n" for row in sorted(set(rows))))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
