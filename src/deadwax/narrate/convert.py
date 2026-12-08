"""Read the formats deadwax has no reader for by converting them to one it has (#99, from #70).

Each converter runs as an external process, never imported, so its licence
stays outside deadwax:

- MOBI and AZW3 go through Calibre's ``ebook-convert`` (GPL-3.0) into an EPUB,
  which :class:`~deadwax.narrate.epub.EpubExtractor` reads as it would any
  other: the same table of contents, ladder, skips, checks and language.
- DOCX, ODT, HTML and Markdown go through pandoc (GPL-2.0) into one standalone
  HTML5 document, which :func:`deadwax.narrate.epub.extract_html` cuts by the
  EPUB's heading path.

The book's id stays the SHA-256 of the *uploaded* bytes, and the manifest's
source the upload: the converted file is a temporary one and is never kept.
``versions.converter`` and ``versions.converter_version`` name the tool that
made it, so the manifest plus the kept upload rebuild the book given the same
converter.

**Holds.** A converter that is not installed holds the book on that tool with
the reason ``install calibre`` or ``install pandoc``, and the watch retries it
once the tool is on ``PATH``. A Kindle book Calibre refuses for its DRM is held,
"DRM: cannot be narrated", exactly as a DRM-locked EPUB is. Any other failure,
and a conversion over its time limit, holds the book on the conversion with
what the tool last said.

**Abuse.** A converter parses an untrusted file, and Calibre's attack surface
is large. Each runs as the watch's user, in a temporary directory that is its
working directory and its ``TMPDIR``, with its own process group killed past
:data:`TIME_LIMIT_SECONDS`. pandoc runs ``--sandbox``, so it reads no file but
its input and fetches nothing; Calibre runs with ``QT_QPA_PLATFORM=offscreen``.
Unprivileged ``unshare -n`` is not relied on: Ubuntu 24.04's AppArmor
user-namespace restriction blocks it.
"""

from __future__ import annotations

import logging
import os
import re
import shutil
import signal
import subprocess
import tempfile
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING

from deadwax.narrate import epub
from deadwax.narrate.manifest import HeldOn, Versions
from deadwax.narrate.protocols import Extraction

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

CALIBRE = "calibre"
EBOOK_CONVERT = "ebook-convert"
PANDOC = "pandoc"
#: The formats each converter reads, by the upload's lower-case suffix.
CALIBRE_FORMATS = ("mobi", "azw3")
#: pandoc's reader for each format it converts.
PANDOC_READERS: Mapping[str, str] = {
    "docx": "docx",
    "odt": "odt",
    "html": "html",
    "htm": "html",
    "md": "markdown",
}
#: Recorded as ``versions.extractor``: bumped with the path the converted file takes.
CALIBRE_EXTRACTOR_VERSION = f"{CALIBRE}+{epub.EXTRACTOR_VERSION}"
PANDOC_EXTRACTOR_VERSION = f"{PANDOC}+heading-{epub.EXTRACTOR_VERSION}"

TIME_LIMIT_SECONDS = 15 * 60.0
VERSION_SECONDS = 30.0
#: How long a killed converter is given to go before it is killed outright.
GRACE_SECONDS = 10.0
#: Kept from what a failing converter said, to name why.
TAIL_CHARACTERS = 300

DRM_REASON = epub.DRM_REASON
DRM_HOLD = epub.DRM_HOLD
FAILED_HOLD = HeldOn(kind="check", value="convert")
TIME_HOLD = HeldOn(kind="check", value="time")
UNREAD_REASON = "pandoc is not asked to read this format"

#: What Calibre says of a Kindle book it will not open: ``calibre.ebooks.DRMError``.
_DRM = re.compile(r"\bDRMError\b|\bDRM\b")
_VERSION = re.compile(r"\d+(?:\.\d+)+")

logger = logging.getLogger(__name__)


class ConversionFailed(Exception):
    """A converter could not make its output: ``reason`` and ``held_on`` hold the book."""

    def __init__(self, reason: str, held_on: HeldOn) -> None:
        super().__init__(reason)
        self.reason = reason
        self.held_on = held_on


@dataclass(frozen=True)
class Converter:
    """One external converter: how it is started, and the package that installs it."""

    #: Recorded as ``versions.converter``; the package the hold says to install.
    name: str
    #: The executable on ``PATH``, which a missing-tool hold names and the retry looks for.
    tool: str
    #: How it is started; a test runs a fake through the interpreter.
    command: tuple[str, ...]
    #: The extra environment it runs under.
    environment: Mapping[str, str] = field(default_factory=dict[str, str])
    time_limit: float = TIME_LIMIT_SECONDS
    #: Whether a failure that mentions DRM is a locked book: Calibre's ``DRMError``.
    reports_drm: bool = False
    #: A factory, not a default: a function stored on the class would bind as a method.
    which: Callable[[str], str | None] = field(default_factory=lambda: shutil.which)

    @property
    def missing(self) -> tuple[str, HeldOn] | None:
        """The hold for a converter not on the box, or ``None`` when it is."""
        if self.which(self.command[0]) is not None:
            return None
        return f"install {self.name}", HeldOn(kind="tool", value=self.tool)

    def version(self) -> str:
        """The installed version, ``unknown`` where it cannot be read."""
        try:
            done = subprocess.run(  # noqa: S603 -- a fixed command
                [*self.command, "--version"],
                capture_output=True,
                text=True,
                errors="replace",
                timeout=VERSION_SECONDS,
                check=False,
                env=self._environment(None),
            )
        except (OSError, subprocess.TimeoutExpired):
            return "unknown"
        found = _VERSION.search(done.stdout or done.stderr)
        return found.group(0) if found else "unknown"

    def run(self, arguments: list[str], work: Path) -> None:
        """Run the converter in ``work``; raises :class:`ConversionFailed` to hold the book."""
        try:
            process = subprocess.Popen(  # noqa: S603 -- a fixed command; the paths are ours
                [*self.command, *arguments],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                cwd=work,
                env=self._environment(work),
                text=True,
                errors="replace",
                start_new_session=True,
            )
        except OSError as exc:
            raise ConversionFailed(f"{self.name} could not be started: {exc}", FAILED_HOLD) from exc
        try:
            said, _ = process.communicate(timeout=self.time_limit)
        except subprocess.TimeoutExpired:
            minutes = self.time_limit / 60
            raise ConversionFailed(
                f"{self.name} took over {minutes:g} min to convert the book", TIME_HOLD
            ) from None
        finally:
            # Always, so no worker it started outlives the temporary directory.
            _kill(process)
        if process.returncode == 0:
            return
        if self.reports_drm and _DRM.search(said):
            raise ConversionFailed(DRM_REASON, DRM_HOLD)
        tail = " ".join(said.split())[-TAIL_CHARACTERS:] or "nothing"
        raise ConversionFailed(
            f"{self.name} failed with exit {process.returncode}: {tail}", FAILED_HOLD
        )

    def _environment(self, work: Path | None) -> dict[str, str]:
        found = {**os.environ, **self.environment}
        if work is not None:
            found["TMPDIR"] = str(work)
        return found


def calibre() -> Converter:
    offscreen = {"QT_QPA_PLATFORM": "offscreen"}
    return Converter(
        CALIBRE, EBOOK_CONVERT, (EBOOK_CONVERT,), environment=offscreen, reports_drm=True
    )


def pandoc() -> Converter:
    return Converter(PANDOC, PANDOC, (PANDOC,))


@dataclass(frozen=True)
class CalibreExtractor:
    """MOBI and AZW3, converted to an EPUB and read by the EPUB path."""

    #: Looked up when made, so a test's fake replaces it everywhere at once.
    converter: Converter = field(default_factory=lambda: calibre())

    def extract(self, source: Path) -> Extraction:
        held = _held(self.converter, CALIBRE_EXTRACTOR_VERSION)
        if held is not None:
            return held
        version = self.converter.version()
        with tempfile.TemporaryDirectory(prefix="deadwax-convert-") as directory:
            work = Path(directory)
            output = work / "book.epub"
            try:
                self.converter.run([str(source), str(output)], work)
                _written(output, self.converter)
            except ConversionFailed as exc:
                return _failed(exc, CALIBRE_EXTRACTOR_VERSION, self.converter, version)
            found = epub.EpubExtractor().extract(output)
        return _converted(found, CALIBRE_EXTRACTOR_VERSION, self.converter, version)


@dataclass(frozen=True)
class PandocExtractor:
    """DOCX, ODT, HTML and Markdown, converted to HTML5 and cut by the heading path."""

    converter: Converter = field(default_factory=lambda: pandoc())

    def extract(self, source: Path) -> Extraction:
        reader = PANDOC_READERS.get(source.suffix.lower().removeprefix("."))
        if reader is None:
            versions = _versions(PANDOC_EXTRACTOR_VERSION, self.converter, None)
            return _nothing(
                versions,
                (UNREAD_REASON, HeldOn(kind="format", value=source.suffix.removeprefix("."))),
            )
        held = _held(self.converter, PANDOC_EXTRACTOR_VERSION)
        if held is not None:
            return held
        version = self.converter.version()
        with tempfile.TemporaryDirectory(prefix="deadwax-convert-") as directory:
            work = Path(directory)
            output = work / "book.html"
            arguments = ["--sandbox", "--from", reader, "--to", "html5", "--standalone"]
            try:
                self.converter.run([*arguments, "--output", str(output), str(source)], work)
                _written(output, self.converter)
            except ConversionFailed as exc:
                return _failed(exc, PANDOC_EXTRACTOR_VERSION, self.converter, version)
            found = epub.extract_html(output.read_bytes())
        return _converted(found, PANDOC_EXTRACTOR_VERSION, self.converter, version)


def _written(output: Path, converter: Converter) -> None:
    if not output.is_file():
        reason = f"{converter.name} succeeded without writing its output"
        raise ConversionFailed(reason, FAILED_HOLD)


def _versions(extractor: str, converter: Converter, version: str | None) -> Versions:
    return Versions(
        extractor=extractor,
        normaliser=epub.UNNORMALISED,
        engine=None,
        converter=converter.name,
        converter_version=version,
    )


def _held(converter: Converter, extractor: str) -> Extraction | None:
    missing = converter.missing
    if missing is None:
        return None
    return _nothing(_versions(extractor, converter, None), missing)


def _failed(
    exc: ConversionFailed, extractor: str, converter: Converter, version: str
) -> Extraction:
    return _nothing(_versions(extractor, converter, version), (exc.reason, exc.held_on))


def _nothing(versions: Versions, held: tuple[str, HeldOn]) -> Extraction:
    return Extraction(
        title=None, author=None, language=epub.UNSURE, versions=versions, sections=(), held=held
    )


def _converted(found: Extraction, extractor: str, converter: Converter, version: str) -> Extraction:
    """What the reader made of the converted file, recorded as the converter's."""
    versions = replace(
        found.versions, extractor=extractor, converter=converter.name, converter_version=version
    )
    return replace(found, versions=versions)


def _kill(process: subprocess.Popen[str]) -> None:
    """End the converter and every worker it started, as :mod:`deadwax.narrate.ocr` does."""
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        return
    try:
        process.wait(GRACE_SECONDS)
    except subprocess.TimeoutExpired:
        logger.warning("%s did not end within %gs of SIGKILL", process.args, GRACE_SECONDS)
