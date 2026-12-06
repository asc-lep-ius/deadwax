"""The narration models, fetched once into ``cache/tts/`` and held to pinned hashes.

Each model is one archive on sherpa-onnx's GitHub releases. It is streamed to a
``.part`` file, hashed as it arrives, and refused, naming the file, unless the
whole archive matches its pinned SHA-256; only then is it unpacked, beside the
directory it becomes, and renamed into place with the hash stamped inside. A
directory without that stamp is never trusted, so an interrupted fetch or
unpack is simply fetched again.

Standard library only: this runs before any engine is imported, and
``--fetch-models`` works without the ``narrate`` extra.
"""

from __future__ import annotations

import hashlib
import logging
import shutil
import tarfile
import tempfile
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable
    from typing import BinaryIO

logger = logging.getLogger(__name__)

RELEASES = "https://github.com/k2-fsa/sherpa-onnx/releases/download/tts-models"
#: Written inside a model's directory once its archive verified and unpacked.
STAMP = ".deadwax-sha256"
CHUNK_BYTES = 1 << 20
TIMEOUT_SECONDS = 60
USER_AGENT = "deadwax"


class ModelError(Exception):
    """A model could not be fetched, or what arrived is not the pinned archive."""


@dataclass(frozen=True)
class Model:
    """One pinned archive, and the directory it unpacks into."""

    name: str
    url: str
    sha256: str
    directory: str

    @property
    def archive(self) -> str:
        return self.url.rsplit("/", 1)[-1]


KOKORO = Model(
    name="kokoro",
    url=f"{RELEASES}/kokoro-multi-lang-v1_0.tar.bz2",
    sha256="60703707bc05ccd48d60e1eb723f38b07d6e474795a0b6a588d7220400e0f7a4",
    directory="kokoro-multi-lang-v1_0",
)
#: Archived upstream: pinned by hash, so this means only that no fixes will come.
SUPERTONIC = Model(
    name="supertonic",
    url=f"{RELEASES}/sherpa-onnx-supertonic-3-tts-int8-2026-05-11.tar.bz2",
    sha256="82fa96f91c4ef8abaae3a14a3f4153facf88bed821d1f7331cec2700f432c427",
    directory="sherpa-onnx-supertonic-3-tts-int8-2026-05-11",
)
MODELS = (KOKORO, SUPERTONIC)


def ensure(model: Model, cache_dir: Path, opener: Callable[[str], BinaryIO] | None = None) -> Path:
    """The model's unpacked directory, fetched and verified first if it is not there yet."""
    target = cache_dir / model.directory
    if is_fetched(model, cache_dir):
        return target
    cache_dir.mkdir(parents=True, exist_ok=True)
    logger.info("fetching %s from %s", model.archive, model.url)
    archive = _download(model, cache_dir, opener or _open)
    try:
        _unpack(model, archive, target)
    finally:
        archive.unlink()
    logger.info("%s verified and unpacked into %s", model.archive, target)
    return target


def is_fetched(model: Model, cache_dir: Path) -> bool:
    """Whether the model's directory is there and stamped with its pinned hash."""
    stamp = cache_dir / model.directory / STAMP
    return stamp.is_file() and stamp.read_text().strip() == model.sha256


def _open(url: str) -> BinaryIO:
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    return urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS)


def _download(model: Model, cache_dir: Path, opener: Callable[[str], BinaryIO]) -> Path:
    archive = cache_dir / model.archive
    partial = archive.with_name(f"{archive.name}.part")
    digest = hashlib.sha256()
    try:
        with opener(model.url) as response, partial.open("wb") as out:
            while chunk := response.read(CHUNK_BYTES):
                digest.update(chunk)
                out.write(chunk)
    except OSError as exc:
        partial.unlink(missing_ok=True)
        raise ModelError(f"{model.archive}: could not be fetched from {model.url}: {exc}") from exc
    if digest.hexdigest() != model.sha256:
        partial.unlink()
        raise ModelError(
            f"{model.archive}: sha256 is {digest.hexdigest()}, not the pinned "
            f"{model.sha256}; refused, and nothing was unpacked"
        )
    partial.replace(archive)
    return archive


def _unpack(model: Model, archive: Path, target: Path) -> None:
    """Unpack beside ``target``, stamp it, and only then swap it into place."""
    staging = Path(tempfile.mkdtemp(prefix=f".{model.directory}.", dir=target.parent))
    try:
        with tarfile.open(archive, "r:bz2") as tar:
            tar.extractall(staging, filter="data")
        unpacked = staging / model.directory
        if not unpacked.is_dir():
            raise ModelError(f"{model.archive} does not hold {model.directory}/")
        (unpacked / STAMP).write_text(f"{model.sha256}\n")
        if target.exists():
            shutil.rmtree(target)
        unpacked.rename(target)
    except (tarfile.TarError, OSError) as exc:
        raise ModelError(f"{model.archive}: could not be unpacked: {exc}") from exc
    finally:
        shutil.rmtree(staging, ignore_errors=True)
