"""An EPUB's container: its members read by name under caps, and its package document.

Members are read by name into memory and never extracted, so a ``../`` member
name is only a name. Each member read is capped, and so is the total read from
one book, so neither a zip bomb nor a 200 MB XHTML file costs more than the cap.
The package documents are XML and refused if they declare an entity. A book
whose ``META-INF/encryption.xml`` names its content is DRM-locked: obfuscated
fonts are named there too, and are not DRM.

Split from :mod:`deadwax.narrate.epub`, which reads the content documents.
"""

from __future__ import annotations

import posixpath
import zipfile
from dataclasses import dataclass
from urllib.parse import unquote
from xml.etree import ElementTree

from deadwax.narrate import language

MEMBER_CAP = 32 * 1024 * 1024
TOTAL_CAP = 256 * 1024 * 1024

CONTAINER = "META-INF/container.xml"
ENCRYPTION = "META-INF/encryption.xml"
CONTENT_TYPES = frozenset({"application/xhtml+xml", "text/html"})


class EpubError(Exception):
    """The file cannot be read as an EPUB within the caps."""


def collapse(text: str) -> str:
    return " ".join(text.split())


@dataclass(frozen=True)
class Landmark:
    kind: str
    name: str
    fragment: str | None


class Container:
    """Members read by name, each under :data:`MEMBER_CAP` and all under :data:`TOTAL_CAP`."""

    def __init__(self, archive: zipfile.ZipFile) -> None:
        self.archive = archive
        self.names = frozenset(archive.namelist())
        self.read_so_far = 0

    def read(self, name: str) -> bytes:
        try:
            info = self.archive.getinfo(name)
        except KeyError as exc:
            raise EpubError(f"{name} is not in the EPUB") from exc
        if info.file_size > MEMBER_CAP:
            raise EpubError(f"{name} is {info.file_size} bytes, over the {MEMBER_CAP} cap")
        try:
            with self.archive.open(info) as stream:
                # Read one byte past the cap, so a size the header lies about is caught.
                data = stream.read(MEMBER_CAP + 1)
        except (RuntimeError, NotImplementedError, zipfile.BadZipFile) as exc:
            raise EpubError(f"{name} cannot be read: {exc}") from exc
        if len(data) > MEMBER_CAP:
            raise EpubError(f"{name} is over the {MEMBER_CAP} byte cap")
        self.read_so_far += len(data)
        if self.read_so_far > TOTAL_CAP:
            raise EpubError(f"the EPUB holds more than {TOTAL_CAP} bytes of text")
        return data

    def xml(self, name: str) -> ElementTree.Element:
        data = self.read(name)
        # Expat expands internal entities; a package document never needs one.
        if b"<!ENTITY" in data:
            raise EpubError(f"{name} declares an entity, which no EPUB package document needs")
        try:
            return ElementTree.fromstring(data)
        except ElementTree.ParseError as exc:
            raise EpubError(f"{name} is not well-formed XML: {exc}") from exc


def local(tag: str) -> str:
    return tag.rpartition("}")[2]


def named(element: ElementTree.Element, name: str) -> list[ElementTree.Element]:
    return [each for each in element.iter() if local(each.tag) == name]


def children(element: ElementTree.Element, name: str) -> list[ElementTree.Element]:
    return [each for each in element if local(each.tag) == name]


def resolve(base: str, href: str) -> tuple[str, str | None] | None:
    """A member name and fragment for ``href`` relative to ``base``; ``None`` if outside."""
    path, _, fragment = href.partition("#")
    joined = posixpath.normpath(posixpath.join(posixpath.dirname(base), unquote(path)))
    if joined.startswith("../") or joined in ("..", "."):
        return None
    return joined.lstrip("/"), unquote(fragment) or None


@dataclass(frozen=True)
class SpineItem:
    name: str
    linear: bool


@dataclass(frozen=True)
class Package:
    path: str
    title: str | None
    author: str | None
    spine: tuple[SpineItem, ...]
    nav: str | None
    ncx: str | None
    #: ``dc:language`` as :func:`deadwax.narrate.language.declared` reads it.
    language: str | None
    #: The EPUB 2 ``<guide>``: a type, and the member and fragment it points at.
    guide: tuple[Landmark, ...]


def read_package(container: Container) -> Package:
    rootfiles = named(container.xml(CONTAINER), "rootfile")
    path = next((each.get("full-path") for each in rootfiles if each.get("full-path")), None)
    if path is None:
        raise EpubError(f"{CONTAINER} names no package document")
    opf = container.xml(path)
    items: dict[str, tuple[str, str, str]] = {}
    for item in named(opf, "item"):
        resolved = resolve(path, item.get("href", ""))
        if item.get("id") and resolved is not None:
            items[item.get("id", "")] = (
                resolved[0],
                item.get("media-type", ""),
                item.get("properties", ""),
            )
    spine = next(iter(named(opf, "spine")), None)
    if spine is None:
        raise EpubError(f"{path} has no spine")
    reading = tuple(
        SpineItem(name=items[ref][0], linear=itemref.get("linear", "yes") != "no")
        for itemref in children(spine, "itemref")
        if (ref := itemref.get("idref", "")) in items and items[ref][1] in CONTENT_TYPES
    )
    nav = next((name for name, _, props in items.values() if "nav" in props.split()), None)
    ncx_item = items.get(spine.get("toc", ""))
    return Package(
        path=path,
        title=metadata(opf, "title"),
        author=metadata(opf, "creator"),
        spine=reading,
        nav=nav,
        ncx=None if ncx_item is None else ncx_item[0],
        language=language.declared(metadata(opf, "language")),
        guide=tuple(
            Landmark(reference.get("type", ""), *target)
            for reference in named(opf, "reference")
            if (target := resolve(path, reference.get("href", ""))) is not None
        ),
    )


def metadata(opf: ElementTree.Element, name: str) -> str | None:
    for element in named(opf, name):
        text = collapse("".join(element.itertext()))
        if text:
            return text
    return None


def locked(container: Container, package: Package) -> bool:
    """Whether ``encryption.xml`` names a content document, which a font never is."""
    if ENCRYPTION not in container.names:
        return False
    content = {item.name for item in package.spine} | {package.path}
    content |= {name for name in (package.nav, package.ncx) if name is not None}
    for reference in named(container.xml(ENCRYPTION), "CipherReference"):
        resolved = resolve("", reference.get("URI", ""))
        if resolved is not None and resolved[0] in content:
            return True
    return False
