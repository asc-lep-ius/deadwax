#!/usr/bin/env bash
# Refuse a release tag that does not name pyproject.toml's version (#136), or
# a tree whose deadwax.__version__, which `deadwax --version` and the
# MusicBrainz User-Agent report, says anything else.
#
#   .github/scripts/check-tag-version.sh v0.1.0
#
# Both sides are compared in PEP 440's normal form, so the tag v0.0.1-rc1 names
# the version 0.0.1rc1. A final release also needs its own `## [X.Y.Z]` section
# in CHANGELOG.md, which becomes the release notes; a pre-release does not.
#
# On success it prints, as key=value lines for $GITHUB_OUTPUT:
#   version     the normalised version, 0.1.0 or 0.0.1rc1
#   prerelease  true or false
#   minor       X.Y, the major.minor image tag

set -euo pipefail

root=$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)
pyproject="${DEADWAX_PYPROJECT:-$root/pyproject.toml}"
changelog="${DEADWAX_CHANGELOG:-$root/CHANGELOG.md}"
package_init="${DEADWAX_PACKAGE_INIT:-$(dirname "$pyproject")/src/deadwax/__init__.py}"

[[ $# -eq 1 ]] || {
	echo "usage: $0 <tag>, such as v0.1.0" >&2
	exit 2
}

python3 -I - "$1" "$pyproject" "$changelog" "$package_init" <<'PY'
import re
import sys
import tomllib
from pathlib import Path

# X.Y.Z, then an optional a/b/rc pre-release, written as PEP 440 or semver does.
SHAPE = re.compile(r"(\d+)\.(\d+)\.(\d+)(?:[-.]?(a|alpha|b|beta|rc|c)[-.]?(\d+))?", re.IGNORECASE)
PHASE = {"a": "a", "alpha": "a", "b": "b", "beta": "b", "rc": "rc", "c": "rc"}


def normalise(text: str) -> tuple[str, bool, str] | None:
    match = SHAPE.fullmatch(text)
    if match is None:
        return None
    major, minor, patch, phase, number = match.groups()
    release = f"{int(major)}.{int(minor)}.{int(patch)}"
    if phase is None:
        return release, False, f"{int(major)}.{int(minor)}"
    return f"{release}{PHASE[phase.lower()]}{int(number)}", True, f"{int(major)}.{int(minor)}"


tag, pyproject, changelog, package_init = sys.argv[1], *map(Path, sys.argv[2:5])
declared = tomllib.loads(pyproject.read_text(encoding="utf-8"))["project"]["version"]
wanted = normalise(declared)
if wanted is None:
    sys.exit(f"pyproject.toml's version {declared} is not X.Y.Z or X.Y.Z with an a, b or rc suffix")
if not package_init.is_file():
    sys.exit(f"no {package_init} to read deadwax.__version__ from")
assigned = re.search(r'^__version__ = "([^"]*)"$', package_init.read_text(encoding="utf-8"), re.MULTILINE)
if assigned is None:
    sys.exit(f"{package_init} assigns no __version__")
if normalise(assigned[1]) != wanted:
    sys.exit(f"deadwax.__version__ is {assigned[1]}, but pyproject.toml says {declared}")
got = normalise(tag[1:]) if tag.startswith("v") else None
if got is None:
    sys.exit(f"tag {tag} is not vX.Y.Z or vX.Y.Z-rcN; pyproject.toml says {declared}")
if got[0] != wanted[0]:
    sys.exit(f"tag {tag} names version {got[0]}, but pyproject.toml says {declared}")

version, prerelease, minor = got
if not prerelease:
    heading = re.compile(rf"^## \[?v?{re.escape(version)}\]?(\s|$)", re.MULTILINE)
    if not changelog.is_file() or heading.search(changelog.read_text(encoding="utf-8")) is None:
        sys.exit(f"CHANGELOG.md has no `## [{version}]` section for tag {tag}")

print(f"version={version}")
print(f"prerelease={'true' if prerelease else 'false'}")
print(f"minor={minor}")
PY
