"""Every docs URL in the tree is a page built from ``DOCS_URL``, and none says "see the README"."""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

import pytest

from deadwax import links

ROOT = Path(__file__).resolve().parent.parent
#: The non-Python files whose comments send a reader to the docs.
COMMENTED = ("compose.yaml", "secrets/.env.example", "shortcuts/deadwax-request.js")


def _tracked(*pathspecs: str) -> list[Path]:
    listed = subprocess.run(
        ["git", "ls-files", "--", *pathspecs],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split()
    return [ROOT / name for name in listed]


def _docs_urls(text: str) -> list[str]:
    return re.findall(re.escape(links.DOCS_URL) + r"[\w/.#-]*", text)


def test_every_page_is_under_the_base() -> None:
    assert links.DOCS_URL.endswith("/")
    for url in links.PAGES:
        assert url.startswith(links.DOCS_URL)
        assert url != links.DOCS_URL


def test_python_names_the_base_only_in_links() -> None:
    for path in _tracked("src/*.py"):
        if path.name == "links.py":
            continue
        assert links.DOCS_URL not in path.read_text(), f"{path}: build the URL from DOCS_URL"


@pytest.mark.parametrize("name", COMMENTED)
def test_comments_name_pages_the_site_serves(name: str) -> None:
    text = (ROOT / name).read_text()
    assert "README" not in text
    found = _docs_urls(text)
    assert found, f"{name} names no docs page"
    assert set(found) <= set(links.PAGES)


def test_the_readme_links_the_docs_by_its_base() -> None:
    found = _docs_urls((ROOT / "README.md").read_text())
    assert links.DOCS_URL in found
    assert set(found) <= {links.DOCS_URL, *links.PAGES}


def _help(capsys: pytest.CaptureFixture[str], *argv: str) -> str:
    from deadwax import cli

    with pytest.raises(SystemExit):
        cli.main([*argv, "--help"])
    out = " ".join(capsys.readouterr().out.split())
    # argparse wraps at a hyphen too, which would split the placeholder base.
    return re.sub(r"(?<=\w)- (?=\w)", "-", out)


def test_no_help_string_sends_the_reader_to_the_readme(
    capsys: pytest.CaptureFixture[str],
) -> None:
    from deadwax.cli import COMMANDS

    helps: list[str] = []
    for command in COMMANDS:
        out = _help(capsys, command.name)
        helps.append(out)
        assert "README" not in out, command.name
        assert set(_docs_urls(out)) <= set(links.PAGES), command.name
    assert {links.PHONE, links.SETUP} <= set(_docs_urls(" ".join(helps)))


def test_request_serve_names_the_phone_page(capsys: pytest.CaptureFixture[str]) -> None:
    out = _help(capsys, "request")
    assert f"Loopback only, by design: see {links.PHONE}" in out
