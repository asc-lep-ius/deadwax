"""A forgiving HTML tree, read with the standard library's ``html.parser``.

Split from :mod:`deadwax.narrate.epub`, which walks it for an EPUB's content
documents and for the one document pandoc writes on the heading path. Nothing
is fetched and no entity is expanded but the HTML ones ``html.parser`` knows.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from html.parser import HTMLParser

from deadwax.narrate.epub_container import EpubError

#: Deeper than any real book nests, and shallow enough that the walk never recurses out.
MAX_DEPTH = 200
VOID = frozenset(
    {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source"}
    | {"track", "wbr"}
)


@dataclass
class Element:
    tag: str
    attrs: dict[str, str]
    children: list[Element | str] = field(default_factory=list["Element | str"])

    def elements(self, tag: str) -> list[Element]:
        return [each for each in self.children if isinstance(each, Element) and each.tag == tag]

    def find_all(self, tag: str) -> list[Element]:
        found: list[Element] = []
        pending: list[Element] = [self]
        while pending:
            element = pending.pop()
            if element.tag == tag:
                found.append(element)
            pending.extend(
                reversed([each for each in element.children if isinstance(each, Element)])
            )
        return found

    def text(self) -> str:
        return "".join(
            each if isinstance(each, str) else f" {each.text()} " for each in self.children
        )


class TreeBuilder(HTMLParser):
    """A forgiving tree: a stray end tag is ignored, an unclosed element closed by its parent."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.root = Element("#document", {})
        self.open: list[Element] = [self.root]

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        element = self._add(tag, attrs)
        if tag not in VOID:
            if len(self.open) > MAX_DEPTH:
                raise EpubError(f"a content document nests deeper than {MAX_DEPTH} elements")
            self.open.append(element)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._add(tag, attrs)

    def handle_endtag(self, tag: str) -> None:
        for depth in range(len(self.open) - 1, 0, -1):
            if self.open[depth].tag == tag:
                del self.open[depth:]
                return

    def handle_data(self, data: str) -> None:
        self.open[-1].children.append(data)

    def _add(self, tag: str, attrs: list[tuple[str, str | None]]) -> Element:
        element = Element(tag, {name: value or "" for name, value in attrs})
        self.open[-1].children.append(element)
        return element


def parse_html(data: bytes) -> Element:
    builder = TreeBuilder()
    builder.feed(data.decode("utf-8", errors="replace"))
    builder.close()
    return builder.root
