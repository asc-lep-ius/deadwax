"""Every uv call the gates, CI and the contributor docs run skips the lock check (#275).

A plain ``uv run``, ``uv sync``, ``--locked`` call or ``uv lock --check`` checks
uv.lock against its sources, and the narrate extra's CUDA wheels are URL sources
on HuggingFace that uv re-downloads, about 1.3 GB, whenever its cached response
is stale: master's CI jobs went from seconds to half an hour each. ``--frozen``
skips the check, and ``uv lock --check --offline`` is the lock-freshness check
instead, asking the network nothing.

A file missing here is skipped, not failed: the public export carries neither
``.claude/``, ``CLAUDE.md``, ``.gitlab-ci.yml`` nor ``tools/``.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[1]

#: Where a uv command is run rather than mentioned: a gate assignment, a CI
#: script line, a script's command, or a line of a fenced shell block in the docs.
RUN_SITES = (
    ".claude/gates.sh",
    ".gitlab-ci.yml",
    ".github/workflows/ci.yml",
    "tools/publish-public.sh",
    "CONTRIBUTING.md",
    "CLAUDE.md",
)

#: One uv invocation up to the next shell separator: uv's own options, the
#: subcommand, and the rest.
UV_CALL = re.compile(
    r"\buv\s+(?P<global>(?:--?\S+(?:\s+[^-\s]\S*)?\s+)*)"
    r"(?P<sub>run|sync|lock|export|tree)\b(?P<rest>[^&|;\"\n]*)"
)

#: The flags that skip uv's lock check, by subcommand. ``lock``, ``export`` and
#: ``tree`` resolve as a lock check does, so only ``--offline`` keeps them off
#: the network.
NO_CHECK = {
    "run": ("--frozen", "--no-sync"),
    "sync": ("--frozen",),
    "lock": ("--offline",),
    "export": ("--frozen", "--offline"),
    "tree": ("--frozen", "--offline"),
}

#: A fence opening or closing a block, indented or not, with ``` or ~~~.
FENCE = re.compile(r"^\s*(```|~~~)\s*(\w*)")
SHELL_LANGUAGES = frozenset({"bash", "sh", "shell", "console"})


def _command_lines(path: Path) -> list[tuple[int, str]]:
    """The lines of ``path`` that run commands, as (line number, text)."""
    lines = path.read_text(encoding="utf-8").splitlines()
    if path.suffix == ".md":
        return _fenced_shell_lines(lines)
    return [
        (number, line)
        for number, line in enumerate(lines, start=1)
        if not line.lstrip().startswith("#")
    ]


def _fenced_shell_lines(lines: list[str]) -> list[tuple[int, str]]:
    found: list[tuple[int, str]] = []
    in_block = in_shell = False
    for number, line in enumerate(lines, start=1):
        fence = FENCE.match(line)
        if fence:
            in_block = not in_block
            in_shell = in_block and fence.group(2) in SHELL_LANGUAGES
            continue
        if in_shell:
            found.append((number, line))
    return found


def _uv_flags(call: re.Match[str]) -> list[str]:
    """uv's own flags in ``call``: those before the subcommand, and the
    subcommand's up to the first word that is not a flag, where ``uv run``'s
    command begins, so that command's own ``--frozen`` is not counted."""
    flags = call.group("global").split()
    for word in call.group("rest").split():
        if not word.startswith("-"):
            break
        flags.append(word)
    return flags


def unfrozen_calls(path: Path) -> list[str]:
    """Each uv call in ``path`` that would check the lock, as ``file:line: call``."""
    return [
        f"{path.name}:{number}: {call.group(0).strip()}"
        for number, line in _command_lines(path)
        for call in UV_CALL.finditer(line)
        if not set(_uv_flags(call)) & set(NO_CHECK[call.group("sub")])
    ]


@pytest.mark.parametrize("site", RUN_SITES)
def test_every_uv_call_skips_the_lock_check(site: str) -> None:
    path = ROOT / site
    if not path.exists():
        pytest.skip(f"{site} is not in this tree")
    assert unfrozen_calls(path) == []


@pytest.mark.parametrize(
    "site",
    [".claude/gates.sh", ".gitlab-ci.yml", ".github/workflows/ci.yml", "tools/publish-public.sh"],
)
def test_the_lock_is_still_checked_offline(site: str) -> None:
    path = ROOT / site
    if not path.exists():
        pytest.skip(f"{site} is not in this tree")
    assert "uv lock --check --offline" in path.read_text(encoding="utf-8")


def test_a_plain_call_is_found(tmp_path: Path) -> None:
    gates = tmp_path / "gates.sh"
    gates.write_text(
        'LINT_CMD="uv run --frozen ruff check . && uv run pyright"\n'
        "# uv run in a comment is not run\n"
        'TEST_CMD="uv sync --locked"\n'
        'LOCK_CMD="uv lock --check && uv lock --check --offline"\n'
        'OTHER_CMD="uv --project . run pytest && uv  run --frozen ruff"\n',
        encoding="utf-8",
    )
    assert unfrozen_calls(gates) == [
        "gates.sh:1: uv run pyright",
        "gates.sh:3: uv sync --locked",
        "gates.sh:4: uv lock --check",
        "gates.sh:5: uv --project . run pytest",
    ]


def test_a_frozen_flag_after_the_command_is_the_commands_own(tmp_path: Path) -> None:
    gates = tmp_path / "gates.sh"
    gates.write_text('TEST_CMD="uv run pytest -k --frozen"\n', encoding="utf-8")
    assert unfrozen_calls(gates) == ["gates.sh:1: uv run pytest -k --frozen"]


def test_a_docs_call_outside_a_shell_block_is_prose(tmp_path: Path) -> None:
    doc = tmp_path / "doc.md"
    doc.write_text(
        "Run `uv run pytest` to test.\n\n"
        "```bash\nuv run --frozen pytest\nuv sync\n```\n\n"
        "```text\nuv run anything\n```\n\n"
        "  ~~~shell\n  uv run pyright\n  ~~~\n",
        encoding="utf-8",
    )
    assert unfrozen_calls(doc) == ["doc.md:5: uv sync", "doc.md:13: uv run pyright"]


def test_cis_python_image_runs_the_dockerfiles_uv() -> None:
    """A floating uv tag sat on an old uv under the runner's if-not-present pull
    policy, and that uv's offline lock check needs the CUDA wheels cached."""
    ci = ROOT / ".gitlab-ci.yml"
    if not ci.exists():
        pytest.skip(".gitlab-ci.yml is not in this tree")
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    pinned = re.search(r"^FROM ghcr\.io/astral-sh/uv:(\d+\.\d+\.\d+) ", dockerfile, re.MULTILINE)
    assert pinned, "the Dockerfile names no uv version"
    images = re.findall(r"image: ghcr\.io/astral-sh/uv:(\S+)", ci.read_text(encoding="utf-8"))
    assert images, ".gitlab-ci.yml runs no uv image"
    assert all(tag.startswith(pinned.group(1) + "-") for tag in images), images
