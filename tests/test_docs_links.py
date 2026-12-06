"""Every docs page a help string builds from ``DOCS_URL`` is a page under ``docs/``.

The docs site is built with ``use_directory_urls``, so the path ``phone/`` is
served from ``docs/phone.md`` or ``docs/phone/index.md``. A page renamed under
``docs/`` without its help string, or a help string naming a page nobody wrote,
fails here rather than for a user. ``mkdocs build --strict`` in CI checks the
links between the pages themselves.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from deadwax import features, links

ROOT = Path(__file__).resolve().parent.parent
DOCS = ROOT / "docs"
#: A call to :func:`deadwax.links.page` with a literal path, as every docs URL is built.
PAGE_CALL = re.compile(r"""\bpage\(\s*["']([^"']*)["']\s*\)""")
#: What no public page may name: the private tracker's issue references. The
#: owner's machines and handles are the export's deny-list scan's (#135, tools/tests).
PRIVATE = re.compile(r"\(#[0-9]+\)")
#: Words the wording rules keep off every public surface.
REFUSED_WORDS = re.compile(
    r"\b(downloader|rip|ripper|bypass|circumvent|undetectable|throwaway|free music)\b",
    re.IGNORECASE,
)
#: Where a switch's page lives when it is not ``docs/features/<switch>.md``: the
#: phone's is the page ``links.PHONE`` names, and books are a section of their own.
SWITCH_PAGES = {"phone": "phone/index.md", "books": "books.md"}


def _page_calls() -> list[tuple[str, str]]:
    """Every ``page("…")`` call in ``src/``, as the place it is written and its path."""
    found: list[tuple[str, str]] = []
    for source in sorted((ROOT / "src").rglob("*.py")):
        for number, line in enumerate(source.read_text().splitlines(), start=1):
            for path in PAGE_CALL.findall(line):
                found.append((f"{source.relative_to(ROOT)}:{number}", path))
    return found


def _source_for(path: str) -> Path | None:
    """The Markdown file the site serves ``path`` from, or ``None`` if there is none."""
    page = path.split("#", 1)[0].strip("/")
    candidates = (
        [DOCS / "index.md"] if not page else [DOCS / f"{page}.md", DOCS / page / "index.md"]
    )
    return next((candidate for candidate in candidates if candidate.is_file()), None)


def _docs_pages() -> list[Path]:
    return sorted(DOCS.rglob("*.md"))


def test_src_builds_docs_urls() -> None:
    paths = {path for _, path in _page_calls()}
    assert {url.removeprefix(links.DOCS_URL) for url in links.PAGES} <= paths


@pytest.mark.parametrize(("where", "path"), _page_calls(), ids=lambda value: str(value))
def test_every_page_a_help_string_names_exists(where: str, path: str) -> None:
    assert _source_for(path) is not None, (
        f"{where} builds {links.page(path)}, but docs/ has no page at {path!r}: "
        f"write docs/{path.strip('/')}.md or docs/{path.strip('/')}/index.md"
    )


@pytest.mark.parametrize("url", links.PAGES)
def test_every_listed_page_exists(url: str) -> None:
    path = url.removeprefix(links.DOCS_URL)
    assert _source_for(path) is not None, f"{url}: docs/ has no page at {path!r}"


def test_the_site_is_served_from_docs_url() -> None:
    config = (ROOT / "mkdocs.yml").read_text()
    assert re.search(rf"^site_url: {re.escape(links.DOCS_URL)}$", config, re.MULTILINE)
    assert re.search(r"^use_directory_urls: true$", config, re.MULTILINE)


def test_the_page_request_help_names_leads_to_the_loopback_rule() -> None:
    phone = _source_for(links.PHONE.removeprefix(links.DOCS_URL))
    assert phone is not None
    text = phone.read_text()
    assert "## Loopback only, by design {#loopback}" in text
    assert "../security.md#loopback" in text
    assert "{#loopback}" in (DOCS / "security.md").read_text()


@pytest.mark.parametrize("page", _docs_pages(), ids=lambda page: str(page.relative_to(DOCS)))
def test_the_docs_say_nothing_private(page: Path) -> None:
    found = [
        f"{number}: {line.strip()}"
        for number, line in enumerate(page.read_text().splitlines(), start=1)
        if PRIVATE.search(line)
    ]
    assert not found, f"{page.relative_to(ROOT)} names something private: {found}"


@pytest.mark.parametrize("page", _docs_pages(), ids=lambda page: str(page.relative_to(DOCS)))
def test_the_docs_keep_the_wording_rules(page: Path) -> None:
    found = [
        f"{number}: {line.strip()}"
        for number, line in enumerate(page.read_text().splitlines(), start=1)
        if REFUSED_WORDS.search(line)
    ]
    assert not found, f"{page.relative_to(ROOT)} uses a word the wording rules refuse: {found}"


def test_a_missing_page_is_named(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(f"{__name__}.DOCS", tmp_path)
    (tmp_path / "setup.md").write_text("# Setup\n")
    (tmp_path / "phone").mkdir()
    (tmp_path / "phone" / "index.md").write_text("# Phone\n")
    assert _source_for("setup/") == tmp_path / "setup.md"
    assert _source_for("phone/") == tmp_path / "phone" / "index.md"
    assert _source_for("phone/#loopback") == tmp_path / "phone" / "index.md"
    assert _source_for("sync/deleting/") is None


def _switch_page(name: str) -> str:
    return SWITCH_PAGES.get(name, f"features/{name}.md")


@pytest.mark.parametrize("name", [feature.name for feature in features.FEATURES])
def test_every_switch_has_a_page(name: str) -> None:
    page = _switch_page(name)
    assert (DOCS / page).is_file(), f"the {name!r} switch has no page: write docs/{page}"
    nav = (ROOT / "mkdocs.yml").read_text()
    assert re.search(rf":\s*{re.escape(page)}$", nav, re.MULTILINE), (
        f"the {name!r} switch's page docs/{page} is not in mkdocs.yml's nav"
    )


def test_setup_links_every_switch_page() -> None:
    setup = (DOCS / "setup.md").read_text()
    missing = [
        feature.name
        for feature in features.FEATURES
        if f"]({_switch_page(feature.name)})" not in setup
    ]
    assert not missing, f"docs/setup.md links no page for: {missing}"


def test_a_switch_without_a_page_is_named(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(f"{__name__}.DOCS", tmp_path)
    with pytest.raises(AssertionError, match="'karaoke' switch has no page"):
        test_every_switch_has_a_page("karaoke")
