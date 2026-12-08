"""Kokoro and Supertonic 3 through sherpa-onnx: the only module that imports it.

``sherpa_onnx`` comes from the optional ``narrate`` extra, so it is imported
inside :func:`_sherpa` alone and seen everywhere else through the
:class:`Session` protocol; the core install, CI and ``deadwax --help`` never
need it.

**CUDA first, CPU for the rest of the book.** An engine asks for the GPU,
after preloading the CUDA libraries from their wheels. If the session cannot
be created -- the card is shared with Ollama, Jellyfin and sophia-worker, and
Kokoro wants about 1.1 GB of it -- or a call fails with a CUDA or cuDNN error,
the engine logs once why, lowers its priority with ``nice`` and runs on 4 CPU
threads from then on. More threads are slower on the i7-10700K. It never
tries the GPU again: a new engine, for the next book, does.
"""

from __future__ import annotations

import logging
import os
import re
from array import array
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Protocol, cast

from deadwax.narrate import canary, cuda, lifecycle, models
from deadwax.narrate.onnxmeta import OnnxMetadataError, metadata
from deadwax.narrate.protocols import EngineError

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence
    from pathlib import Path
    from typing import BinaryIO

    from deadwax.narrate.protocols import Device

logger = logging.getLogger(__name__)

THREADS = 4
#: The niceness a CPU fallback runs at, so the box's other work comes first.
CPU_NICENESS = 10
SUPERTONIC_STEPS = 8
KOKORO_LEXICON = "lexicon-us-en.txt"
KOKORO_SPEAKERS = "speaker2id"
_GPU_ERROR = re.compile(r"cuda|cudnn|cublas|cufft|curand|nvrtc", re.IGNORECASE)
_NAMED_FAILURE = re.compile(r"CUDA failure \d+: [^;]+|CUDNN_STATUS_\w+|CUBLAS_STATUS_\w+")
REASON_CHARACTERS = 200


@dataclass(frozen=True)
class Generation:
    """How one engine speaks: the voice's sid, its speed, and model-specific extras."""

    sid: int
    speed: float
    num_steps: int = 0
    extra: dict[str, str] = field(default_factory=dict[str, str])


class Session(Protocol):
    """A loaded model on one device."""

    @property
    def num_speakers(self) -> int: ...

    def generate(self, text: str, generation: Generation) -> tuple[Sequence[float], int]: ...


class SherpaEngine:
    """An :class:`~deadwax.narrate.protocols.Engine` over one sherpa-onnx session."""

    def __init__(
        self,
        *,
        name: str,
        language: str,
        voice: str,
        generation: Generation,
        open_session: Callable[[str, int], Session],
        prefer_gpu: bool = True,
        version: str | None = None,
        lower_priority: Callable[[], None] | None = None,
    ) -> None:
        self.name = name
        self.language = language
        self.voice = voice
        self.version = version
        self.fallback_reason: str | None = None
        self._generation = generation
        self._open = open_session
        self._lower_priority = lower_priority or lower_process_priority
        self.device: Device = "cpu"
        if not prefer_gpu:
            self._session = self._open_cpu()
        else:
            try:
                self._session = open_session("cuda", THREADS)
                self.device = "cuda"
            except RuntimeError as exc:
                self._session = self._fall_back(f"the CUDA session failed: {_reason(exc)}")
        speakers = self._session.num_speakers
        if not 0 <= generation.sid < speakers:
            raise EngineError(f"{name} has {speakers} voices, so voice {voice!r} is not one")

    def synthesise(self, text: str) -> tuple[array[float], int]:
        """``text`` spoken, falling back to the CPU once if the GPU fails mid-book."""
        try:
            produced, rate = self._session.generate(text, self._generation)
        except RuntimeError as exc:
            if self.device != "cuda" or not _GPU_ERROR.search(str(exc)):
                raise EngineError(f"{self.name} failed on {self.device}: {exc}") from exc
            self._session = self._fall_back(f"a call failed on the GPU: {_reason(exc)}")
            return self.synthesise(text)
        samples = array("f", produced)
        if not samples or rate <= 0:
            raise EngineError(
                f"sherpa-onnx {self.version or 'unknown'} {self.name} spoke nothing for "
                f"{text[:40]!r}; it logs why on stderr"
            )
        return samples, rate

    def _fall_back(self, reason: str) -> Session:
        logger.warning(
            "%s: on the CPU (%d threads, nice %d) from now on, not the GPU: %s",
            self.name,
            THREADS,
            CPU_NICENESS,
            reason,
        )
        self.fallback_reason = reason
        self.device = "cpu"
        return self._open_cpu()

    def _open_cpu(self) -> Session:
        self._lower_priority()
        try:
            return self._open("cpu", THREADS)
        except RuntimeError as exc:
            raise EngineError(f"{self.name} could not load on the CPU: {exc}") from exc


def lower_process_priority() -> None:
    """Raise this process's niceness to :data:`CPU_NICENESS`, never lower it."""
    if os.getpriority(os.PRIO_PROCESS, 0) < CPU_NICENESS:
        os.setpriority(os.PRIO_PROCESS, 0, CPU_NICENESS)


def _reason(exc: Exception) -> str:
    """The part of an onnxruntime error that names the failure, not its C++ templates."""
    message = str(exc).strip()
    named = _NAMED_FAILURE.search(message)
    if named is not None:
        return named.group(0).strip()
    lines = message.splitlines()
    return lines[0][:REASON_CHARACTERS] if lines else type(exc).__name__


# --- loading -------------------------------------------------------------------


def load(
    language: str,
    cache_dir: Path,
    *,
    environ: Mapping[str, str] | None = None,
    prefer_gpu: bool = True,
    opener: Callable[[str], BinaryIO] | None = None,
) -> SherpaEngine:
    """The engine for a book in ``language``, refused unless the canary hears every word."""
    engine = open_engine(language, cache_dir, environ=environ, prefer_gpu=prefer_gpu, opener=opener)
    canary.require(engine)
    return engine


def open_engine(
    language: str,
    cache_dir: Path,
    *,
    environ: Mapping[str, str] | None = None,
    prefer_gpu: bool = True,
    opener: Callable[[str], BinaryIO] | None = None,
) -> SherpaEngine:
    """The configured engine for ``language``, loaded but not yet heard by the canary."""
    voice = lifecycle.voice_for(language, environ)
    if voice is None:
        raise EngineError(f"no engine reads language {language!r}; only en and de are narrated")
    if prefer_gpu:
        for library, reason in cuda.preload().items():
            logger.debug("could not preload %s: %s", library.name, reason)
    if voice.engine == "kokoro":
        directory = models.ensure(models.KOKORO, cache_dir, opener)
        generation = Generation(sid=kokoro_sid(directory, voice.voice), speed=voice.speed)
        open_session = _kokoro_session(directory)
    else:
        directory = models.ensure(models.SUPERTONIC, cache_dir, opener)
        generation = Generation(
            sid=_numbered_voice(voice.voice),
            speed=voice.speed,
            num_steps=SUPERTONIC_STEPS,
            extra={"lang": language},
        )
        open_session = _supertonic_session(directory)
    return SherpaEngine(
        name=voice.engine,
        language=language,
        voice=voice.voice,
        generation=generation,
        open_session=open_session,
        prefer_gpu=prefer_gpu,
        version=lifecycle.installed_engine(),
    )


def kokoro_lexicon(cache_dir: Path) -> Path:
    """Kokoro's US English lexicon, fetched if it is not in ``cache/tts/`` yet."""
    return models.ensure(models.KOKORO, cache_dir) / KOKORO_LEXICON


def kokoro_sid(directory: Path, voice: str) -> int:
    """The sid of a Kokoro voice, from the voice list the model itself carries."""
    try:
        table = metadata(directory / "model.onnx").get(KOKORO_SPEAKERS, "")
    except (OnnxMetadataError, OSError) as exc:
        raise EngineError(f"Kokoro's voice list could not be read: {exc}") from exc
    speakers = dict(_speaker(entry) for entry in table.split(",") if "->" in entry)
    if voice not in speakers:
        raise EngineError(f"Kokoro has no voice {voice!r}; it has {', '.join(sorted(speakers))}")
    return speakers[voice]


def _speaker(entry: str) -> tuple[str, int]:
    name, sid = entry.split("->", 1)
    return name.strip(), int(sid)


def _numbered_voice(voice: str) -> int:
    if not voice.isdigit():
        raise EngineError(f"Supertonic voices are numbered from 0, so {voice!r} is not one")
    return int(voice)


# --- sherpa-onnx ---------------------------------------------------------------


class _Audio(Protocol):
    @property
    def samples(self) -> Sequence[float]: ...

    @property
    def sample_rate(self) -> int: ...


class _GenerationConfig(Protocol):
    sid: int
    speed: float
    num_steps: int
    extra: dict[str, str]


class _OfflineTts(Protocol):
    @property
    def num_speakers(self) -> int: ...

    def generate(self, text: str, config: _GenerationConfig) -> _Audio: ...


class _SherpaModule(Protocol):
    """The part of ``sherpa_onnx`` deadwax uses, typed, since the package ships no stubs."""

    OfflineTtsKokoroModelConfig: Callable[..., object]
    OfflineTtsSupertonicModelConfig: Callable[..., object]
    OfflineTtsModelConfig: Callable[..., object]
    OfflineTtsConfig: Callable[..., object]
    OfflineTts: Callable[[object], _OfflineTts]
    GenerationConfig: Callable[[], _GenerationConfig]


def _sherpa() -> _SherpaModule:
    try:
        import sherpa_onnx  # pyright: ignore[reportMissingImports, reportMissingTypeStubs]
    except ImportError as exc:
        raise EngineError(
            f"sherpa-onnx is not installed ({exc}); install the extra: uv sync --extra narrate"
        ) from exc
    return cast("_SherpaModule", sherpa_onnx)


class _SherpaSession:
    def __init__(self, module: _SherpaModule, tts: _OfflineTts) -> None:
        self._module = module
        self._tts = tts

    @property
    def num_speakers(self) -> int:
        return self._tts.num_speakers

    def generate(self, text: str, generation: Generation) -> tuple[Sequence[float], int]:
        config = self._module.GenerationConfig()
        config.sid = generation.sid
        config.speed = generation.speed
        if generation.num_steps:
            config.num_steps = generation.num_steps
        if generation.extra:
            config.extra = dict(generation.extra)
        audio = self._tts.generate(text, config)
        return audio.samples, audio.sample_rate


def _session(model: Callable[[_SherpaModule], dict[str, object]]) -> Callable[[str, int], Session]:
    def open_session(provider: str, threads: int) -> Session:
        sherpa = _sherpa()
        config = sherpa.OfflineTtsModelConfig(
            **model(sherpa), num_threads=threads, provider=provider
        )
        tts = sherpa.OfflineTts(sherpa.OfflineTtsConfig(model=config))
        return _SherpaSession(sherpa, tts)

    return open_session


def _kokoro_session(directory: Path) -> Callable[[str, int], Session]:
    def model(sherpa: _SherpaModule) -> dict[str, object]:
        kokoro = sherpa.OfflineTtsKokoroModelConfig(
            model=str(directory / "model.onnx"),
            voices=str(directory / "voices.bin"),
            tokens=str(directory / "tokens.txt"),
            lexicon=str(directory / KOKORO_LEXICON),
            # The espeak-ng fallback that speaks digits and words the lexicon lacks.
            data_dir=str(directory / "espeak-ng-data"),
        )
        return {"kokoro": kokoro}

    return _session(model)


def _supertonic_session(directory: Path) -> Callable[[str, int], Session]:
    def model(sherpa: _SherpaModule) -> dict[str, object]:
        supertonic = sherpa.OfflineTtsSupertonicModelConfig(
            duration_predictor=str(directory / "duration_predictor.int8.onnx"),
            text_encoder=str(directory / "text_encoder.int8.onnx"),
            vector_estimator=str(directory / "vector_estimator.int8.onnx"),
            vocoder=str(directory / "vocoder.int8.onnx"),
            tts_json=str(directory / "tts.json"),
            unicode_indexer=str(directory / "unicode_indexer.bin"),
            voice_style=str(directory / "voice.bin"),
        )
        return {"supertonic": supertonic}

    return _session(model)
