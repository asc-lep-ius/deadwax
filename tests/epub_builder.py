"""Small synthetic EPUBs, built from strings in the test that reads them.

No copyrighted book enters the repository: each test writes the handful of
files its scenario needs, and this module wraps them in the container, package
document, nav or NCX, and encryption record an EPUB carries.
"""

from __future__ import annotations

import zipfile
from dataclasses import dataclass, field
from html import escape
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pathlib import Path

CONTAINER = """<?xml version="1.0"?>
<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">
  <rootfiles>
    <rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/>
  </rootfiles>
</container>
"""


@dataclass(frozen=True)
class Chapter:
    """One content document: its manifest id, file name under OEBPS/, and body markup."""

    id: str
    body: str
    linear: bool = True

    @property
    def href(self) -> str:
        return f"{self.id}.xhtml"


@dataclass(frozen=True)
class Toc:
    """One table-of-contents entry, its href relative to OEBPS/."""

    title: str
    href: str
    children: tuple[Toc, ...] = ()


@dataclass
class Book:
    chapters: list[Chapter]
    toc: list[Toc] = field(default_factory=list[Toc])
    #: The order the package's manifest lists the chapters in; the spine's by default.
    manifest_order: list[str] | None = None
    toc_kind: str = "nav"
    #: Member names encryption.xml names, such as "OEBPS/ch1.xhtml".
    encrypted: list[str] = field(default_factory=list[str])
    title: str = "A Synthetic Book"
    author: str = "N. Body"
    extra_members: dict[str, bytes] = field(default_factory=dict[str, bytes])
    #: ``dc:language``.
    language: str = "en"
    #: (type, href) pairs: nav landmarks for ``toc_kind="nav"``, the ``<guide>`` otherwise.
    landmarks: list[tuple[str, str]] = field(default_factory=list[tuple[str, str]])
    #: Raw ``<item>`` elements added to the manifest, such as a cover image's.
    extra_items: list[str] = field(default_factory=list[str])
    #: Raw ``<meta>`` elements added to the metadata, such as EPUB 2's ``name="cover"``.
    extra_meta: list[str] = field(default_factory=list[str])

    def write(self, path: Path) -> Path:
        with zipfile.ZipFile(path, "w") as archive:
            archive.writestr("mimetype", "application/epub+zip", zipfile.ZIP_STORED)
            archive.writestr("META-INF/container.xml", CONTAINER)
            archive.writestr("OEBPS/content.opf", self._package())
            if self.toc_kind == "nav":
                archive.writestr("OEBPS/nav.xhtml", self._nav())
            elif self.toc_kind == "ncx":
                archive.writestr("OEBPS/toc.ncx", self._ncx())
            for chapter in self.chapters:
                archive.writestr(f"OEBPS/{chapter.href}", xhtml(chapter.body))
            if self.encrypted:
                archive.writestr("META-INF/encryption.xml", _encryption(self.encrypted))
            for name, data in self.extra_members.items():
                archive.writestr(name, data)
        return path

    def _package(self) -> str:
        by_id = {chapter.id: chapter for chapter in self.chapters}
        order = self.manifest_order or list(by_id)
        items = [
            f'<item id="{name}" href="{by_id[name].href}" media-type="application/xhtml+xml"/>'
            for name in order
        ]
        if self.toc_kind == "nav":
            items.append(
                '<item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" '
                'properties="nav"/>'
            )
        elif self.toc_kind == "ncx":
            items.append('<item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>')
        items.extend(self.extra_items)
        spine = [
            f'<itemref idref="{c.id}"{"" if c.linear else ' linear="no"'}/>' for c in self.chapters
        ]
        toc_attribute = ' toc="ncx"' if self.toc_kind == "ncx" else ""
        guide = ""
        if self.landmarks and self.toc_kind != "nav":
            references = "".join(
                f'<reference type="{kind}" href="{href}" title="{kind}"/>'
                for kind, href in self.landmarks
            )
            guide = f"<guide>{references}</guide>"
        return f"""<?xml version="1.0" encoding="utf-8"?>
<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="id">
  <metadata xmlns:dc="http://purl.org/dc/elements/1.1/">
    <dc:identifier id="id">urn:uuid:synthetic</dc:identifier>
    <dc:title>{escape(self.title)}</dc:title>
    <dc:creator>{escape(self.author)}</dc:creator>
    <dc:language>{escape(self.language)}</dc:language>
    {"".join(self.extra_meta)}
  </metadata>
  <manifest>{"".join(items)}</manifest>
  <spine{toc_attribute}>{"".join(spine)}</spine>
  {guide}
</package>
"""

    def _nav(self) -> str:
        landmarks = ""
        if self.landmarks:
            items = "".join(
                f'<li><a epub:type="{kind}" href="{href}">{kind}</a></li>'
                for kind, href in self.landmarks
            )
            landmarks = f'<nav epub:type="landmarks"><ol>{items}</ol></nav>'
        return xhtml(
            f'<nav epub:type="toc"><h1>Contents</h1>{_nav_list(self.toc)}</nav>{landmarks}'
        )

    def _ncx(self) -> str:
        return f"""<?xml version="1.0" encoding="utf-8"?>
<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1">
  <navMap>{"".join(_nav_point(entry) for entry in self.toc)}</navMap>
</ncx>
"""


def xhtml(body: str) -> str:
    return f"""<?xml version="1.0" encoding="utf-8"?>
<!DOCTYPE html>
<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops">
<head><title>t</title><style>p {{ margin: 0 }}</style></head>
<body>{body}</body>
</html>
"""


def _nav_list(entries: list[Toc] | tuple[Toc, ...]) -> str:
    items = "".join(
        f'<li><a href="{entry.href}">{escape(entry.title)}</a>'
        f"{_nav_list(entry.children) if entry.children else ''}</li>"
        for entry in entries
    )
    return f"<ol>{items}</ol>"


def _nav_point(entry: Toc) -> str:
    children = "".join(_nav_point(child) for child in entry.children)
    return (
        f"<navPoint><navLabel><text>{escape(entry.title)}</text></navLabel>"
        f'<content src="{entry.href}"/>{children}</navPoint>'
    )


def _encryption(names: list[str]) -> str:
    references = "".join(
        '<EncryptedData xmlns="http://www.w3.org/2001/04/xmlenc#">'
        '<EncryptionMethod Algorithm="http://www.w3.org/2001/04/xmlenc#aes128-cbc"/>'
        f'<CipherData><CipherReference URI="{name}"/></CipherData></EncryptedData>'
        for name in names
    )
    return (
        '<?xml version="1.0"?>'
        f'<encryption xmlns="urn:oasis:names:tc:opendocument:xmlns:container">{references}'
        "</encryption>"
    )


def paragraphs(label: str, count: int) -> str:
    """``count`` paragraphs, each naming ``label`` and its own number, so none repeats."""
    return "".join(f"<p>{label} paragraph {n} says something.</p>" for n in range(1, count + 1))


#: Plain sentences in each language, written for these tests, for books whose language matters.
SENTENCES = {
    "en": (
        "The rain had not stopped for three days, and the river was higher than anyone "
        "in the village could remember.",
        "She walked to the end of the pier with her brother, and they watched the boats "
        "come in from the grey water.",
        "When the old man finally spoke, his voice was quiet, but every one of them could "
        "hear what he said.",
    ),
    "de": (
        "Der Regen hatte seit drei Tagen nicht aufgehört, und der Fluss stand höher, als "
        "sich irgendjemand im Dorf erinnern konnte.",
        "Sie ging mit ihrem Bruder bis zum Ende des Stegs, und sie sahen zu, wie die Boote "
        "aus dem grauen Wasser kamen.",
        "Als der alte Mann endlich sprach, war seine Stimme leise, aber jeder von ihnen "
        "konnte hören, was er sagte.",
    ),
    "fr": (
        "La pluie ne s'était pas arrêtée depuis trois jours, et la rivière était plus "
        "haute que dans le souvenir de tous les habitants du village.",
        "Elle marcha avec son frère jusqu'au bout de la jetée, et ils regardèrent les "
        "bateaux revenir de l'eau grise.",
        "Quand le vieil homme parla enfin, sa voix était douce, mais chacun d'eux pouvait "
        "entendre ce qu'il disait.",
    ),
}


def written(language: str, label: str, count: int) -> str:
    """``count`` paragraphs of prose in ``language``, each numbered so none repeats."""
    sentences = " ".join(SENTENCES[language])
    return "".join(f"<p>{label} {n}. {sentences}</p>" for n in range(1, count + 1))
