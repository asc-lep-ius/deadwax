"""narrate's engines (#63) against fakes: models, CUDA preload, fallback, canary, --check.

Nothing here imports sherpa-onnx, reaches GitHub or touches the GPU: a fake
session stands where the model would, and a fake opener serves archives built
in the test. ``tests/test_narrate_engines_real.py`` runs the real engines, opt-in.
"""

from __future__ import annotations

import hashlib
import io
import logging
import tarfile
from array import array
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from deadwax.cli import main
from deadwax.narrate import canary, check, cuda, engines, models
from deadwax.narrate.canary import CanaryError
from deadwax.narrate.engines import Generation, SherpaEngine
from deadwax.narrate.models import Model, ModelError
from deadwax.narrate.onnxmeta import metadata
from deadwax.narrate.protocols import EngineError

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence
    from typing import BinaryIO

    from deadwax.narrate.protocols import Device

VERSION = "1.12.40+cuda12.cudnn9"
RATE = 24_000

# --- models ------------------------------------------------------------------


def archive_of(files: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:bz2") as tar:
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


def model_for(data: bytes, directory: str = "voice-v1") -> Model:
    return Model(
        name="voice",
        url=f"https://example.invalid/releases/{directory}.tar.bz2",
        sha256=hashlib.sha256(data).hexdigest(),
        directory=directory,
    )


@dataclass
class Opener:
    data: bytes
    opened: list[str] = field(default_factory=list[str])

    def __call__(self, url: str) -> BinaryIO:
        self.opened.append(url)
        return io.BytesIO(self.data)


def test_a_model_is_fetched_verified_unpacked_and_stamped(tmp_path: Path) -> None:
    data = archive_of({"voice-v1/model.onnx": b"weights"})
    model = model_for(data)
    opener = Opener(data)

    directory = models.ensure(model, tmp_path, opener)

    assert (directory / "model.onnx").read_bytes() == b"weights"
    assert models.is_fetched(model, tmp_path)
    assert sorted(path.name for path in tmp_path.iterdir()) == ["voice-v1"]
    models.ensure(model, tmp_path, opener)
    assert opener.opened == [model.url]


def test_a_mismatched_archive_is_refused_naming_the_file(tmp_path: Path) -> None:
    data = archive_of({"voice-v1/model.onnx": b"weights"})
    model = model_for(data)

    with pytest.raises(ModelError, match=r"voice-v1\.tar\.bz2: sha256 .* not the pinned"):
        models.ensure(model, tmp_path, Opener(data + b"tampered"))

    assert list(tmp_path.iterdir()) == []


def test_an_unstamped_directory_is_never_trusted(tmp_path: Path) -> None:
    data = archive_of({"voice-v1/model.onnx": b"weights"})
    model = model_for(data)
    (tmp_path / "voice-v1").mkdir()
    (tmp_path / "voice-v1" / "model.onnx").write_bytes(b"half a download")

    directory = models.ensure(model, tmp_path, Opener(data))

    assert (directory / "model.onnx").read_bytes() == b"weights"


def test_an_archive_reaching_outside_the_cache_is_refused(tmp_path: Path) -> None:
    data = archive_of({"voice-v1/model.onnx": b"weights", "../escaped.txt": b"out"})
    cache = tmp_path / "tts"

    with pytest.raises(ModelError, match="could not be unpacked"):
        models.ensure(model_for(data), cache, Opener(data))

    assert not (tmp_path / "escaped.txt").exists()
    assert list(cache.iterdir()) == []


def test_an_archive_without_its_directory_is_refused(tmp_path: Path) -> None:
    data = archive_of({"elsewhere/model.onnx": b"weights"})

    with pytest.raises(ModelError, match="does not hold voice-v1/"):
        models.ensure(model_for(data), tmp_path, Opener(data))

    assert list(tmp_path.iterdir()) == []


def test_the_pinned_models_are_the_issues_archives() -> None:
    assert {model.archive: model.sha256 for model in models.MODELS} == {
        "kokoro-multi-lang-v1_0.tar.bz2": (
            "60703707bc05ccd48d60e1eb723f38b07d6e474795a0b6a588d7220400e0f7a4"
        ),
        "sherpa-onnx-supertonic-3-tts-int8-2026-05-11.tar.bz2": (
            "82fa96f91c4ef8abaae3a14a3f4153facf88bed821d1f7331cec2700f432c427"
        ),
    }


# --- CUDA preload ------------------------------------------------------------


def test_cuda_libraries_load_in_whatever_order_their_dependencies_allow(tmp_path: Path) -> None:
    for relative in (
        "cudnn/lib/libcudnn_ops.so.9",
        "cuda_runtime/lib/libcudart.so.12",
        "cublas/lib/libcublas.so.12",
        "cublas/lib/libcublasLt.so.12",
    ):
        (tmp_path / relative).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / relative).touch()
    needs = {"libcublas.so.12": "libcublasLt.so.12", "libcudnn_ops.so.9": "libcublas.so.12"}
    loaded: list[str] = []

    def load(path: str) -> object:
        name = Path(path).name
        if name in needs and needs[name] not in loaded:
            raise OSError(f"{needs[name]}: cannot open shared object file")
        loaded.append(name)
        return name

    assert cuda.preload([tmp_path], load) == {}
    assert sorted(loaded) == sorted(
        ["libcudart.so.12", "libcublasLt.so.12", "libcublas.so.12", "libcudnn_ops.so.9"]
    )


def test_a_library_that_never_loads_is_reported(tmp_path: Path) -> None:
    broken = tmp_path / "cudnn" / "lib" / "libcudnn.so.9"
    broken.parent.mkdir(parents=True)
    broken.touch()

    def load(path: str) -> object:
        raise OSError("wrong ELF class")

    assert cuda.preload([tmp_path], load) == {broken: "wrong ELF class"}


# --- Kokoro's voice list -----------------------------------------------------


def varint(value: int) -> bytes:
    out = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        if value:
            out.append(byte | 0x80)
        else:
            out.append(byte)
            return bytes(out)


def length_field(number: int, data: bytes) -> bytes:
    return varint(number << 3 | 2) + varint(len(data)) + data


def onnx_with(props: dict[str, str]) -> bytes:
    """A ModelProto: an ir_version, a graph to seek past, then metadata_props."""
    body = varint(1 << 3) + varint(8) + length_field(7, b"\x00" * 5000)
    for key, value in props.items():
        entry = length_field(1, key.encode()) + length_field(2, value.encode())
        body += length_field(14, entry)
    return body


SPEAKERS = "af_alloy->0,af_aoede->1,af_bella->2,af_heart->3,bf_emma->21"


def test_onnx_metadata_is_read_past_the_graph(tmp_path: Path) -> None:
    model = tmp_path / "model.onnx"
    model.write_bytes(onnx_with({"model_type": "kokoro", "speaker2id": SPEAKERS}))

    assert metadata(model) == {"model_type": "kokoro", "speaker2id": SPEAKERS}


def test_a_kokoro_voice_is_mapped_from_the_models_own_list(tmp_path: Path) -> None:
    (tmp_path / "model.onnx").write_bytes(onnx_with({"speaker2id": SPEAKERS}))

    assert engines.kokoro_sid(tmp_path, "af_bella") == 2
    assert engines.kokoro_sid(tmp_path, "bf_emma") == 21
    with pytest.raises(EngineError, match="no voice 'af_nobody'; it has af_alloy, af_aoede"):
        engines.kokoro_sid(tmp_path, "af_nobody")


def stamped(cache: Path, model: Model, files: dict[str, bytes]) -> None:
    directory = cache / model.directory
    directory.mkdir(parents=True)
    for name, data in files.items():
        (directory / name).write_bytes(data)
    (directory / models.STAMP).write_text(model.sha256)


def test_a_configured_voice_the_model_lacks_is_refused(tmp_path: Path) -> None:
    stamped(tmp_path, models.KOKORO, {"model.onnx": onnx_with({"speaker2id": SPEAKERS})})
    stamped(tmp_path, models.SUPERTONIC, {})

    with pytest.raises(EngineError, match="no voice 'bf_nobody'"):
        engines.open_engine(
            "en", tmp_path, environ={"NARRATE_VOICE_EN": "bf_nobody"}, prefer_gpu=False
        )
    with pytest.raises(EngineError, match="numbered from 0"):
        engines.open_engine("de", tmp_path, environ={"NARRATE_VOICE_DE": "Hans"}, prefer_gpu=False)
    with pytest.raises(EngineError, match="only en and de"):
        engines.open_engine("fr", tmp_path, environ={}, prefer_gpu=False)


# --- device and fallback -----------------------------------------------------


@dataclass
class FakeSession:
    device: str
    speakers: int = 54
    failure: str | None = None
    silent: bool = False
    spoken: list[tuple[str, Generation]] = field(default_factory=list[tuple[str, Generation]])

    @property
    def num_speakers(self) -> int:
        return self.speakers

    def generate(self, text: str, generation: Generation) -> tuple[Sequence[float], int]:
        self.spoken.append((text, generation))
        if self.failure is not None:
            raise RuntimeError(self.failure)
        if self.silent:
            return [], 0
        return [0.0] * (RATE * len(text.split()) // 4), RATE


@dataclass
class Sessions:
    """Opens fake sessions, refusing CUDA when told to."""

    cuda_refusal: str | None = None
    cuda_failure: str | None = None
    opened: list[tuple[str, int]] = field(default_factory=list[tuple[str, int]])
    made: list[FakeSession] = field(default_factory=list[FakeSession])

    def __call__(self, provider: str, threads: int) -> FakeSession:
        self.opened.append((provider, threads))
        if provider == "cuda" and self.cuda_refusal is not None:
            raise RuntimeError(self.cuda_refusal)
        session = FakeSession(provider, failure=self.cuda_failure if provider == "cuda" else None)
        self.made.append(session)
        return session


@dataclass
class Priority:
    lowered: int = 0

    def __call__(self) -> None:
        self.lowered += 1


def engine_on(
    sessions: Sessions, priority: Priority, *, sid: int = 2, **kwargs: bool
) -> SherpaEngine:
    return SherpaEngine(
        name="kokoro",
        language="en",
        voice="af_bella",
        generation=Generation(sid=sid, speed=1.0),
        open_session=sessions,
        version=VERSION,
        lower_priority=priority,
        **kwargs,
    )


def test_the_gpu_is_used_when_it_loads() -> None:
    sessions, priority = Sessions(), Priority()

    engine = engine_on(sessions, priority)
    samples, rate = engine.synthesise("one two three four")

    assert (engine.device, engine.fallback_reason) == ("cuda", None)
    assert sessions.opened == [("cuda", engines.THREADS)]
    assert priority.lowered == 0
    assert isinstance(samples, array) and samples.typecode == "f"
    assert (len(samples), rate) == (RATE, RATE)


def test_a_cuda_session_that_fails_falls_back_to_four_niced_cpu_threads(
    caplog: pytest.LogCaptureFixture,
) -> None:
    sessions = Sessions(cuda_refusal="CUDA failure 2: out of memory ; GPU=0 ; hostname=h")
    priority = Priority()

    with caplog.at_level(logging.WARNING, logger="deadwax.narrate.engines"):
        engine = engine_on(sessions, priority)
        engine.synthesise("one two three four")
        engine.synthesise("five six")

    assert engine.device == "cpu"
    assert engine.fallback_reason == "the CUDA session failed: CUDA failure 2: out of memory"
    assert sessions.opened == [("cuda", 4), ("cpu", 4)]
    assert priority.lowered == 1
    assert [record.getMessage() for record in caplog.records] == [
        "kokoro: on the CPU (4 threads, nice 10) from now on, not the GPU: "
        "the CUDA session failed: CUDA failure 2: out of memory"
    ]


def test_a_cudnn_failure_mid_book_falls_back_once_and_never_retries_the_gpu(
    caplog: pytest.LogCaptureFixture,
) -> None:
    sessions = Sessions(cuda_failure="CUDNN_STATUS_EXECUTION_FAILED_CUDART in Conv")
    priority = Priority()

    with caplog.at_level(logging.WARNING, logger="deadwax.narrate.engines"):
        engine = engine_on(sessions, priority)
        first, _ = engine.synthesise("one two three four")
        engine.synthesise("five six seven eight")
        engine.synthesise("nine ten")

    assert len(first) == RATE
    assert engine.device == "cpu"
    assert (
        engine.fallback_reason == "a call failed on the GPU: CUDNN_STATUS_EXECUTION_FAILED_CUDART"
    )
    assert sessions.opened == [("cuda", 4), ("cpu", 4)]
    gpu, cpu = sessions.made
    assert [text for text, _ in gpu.spoken] == ["one two three four"]
    assert [text for text, _ in cpu.spoken] == [
        "one two three four",
        "five six seven eight",
        "nine ten",
    ]
    assert len(caplog.records) == 1
    assert priority.lowered == 1


def test_a_failure_that_is_not_the_gpus_is_an_error_not_a_fallback() -> None:
    sessions = Sessions(cuda_failure="tokens.txt: no such token 'ŋ'")

    engine = engine_on(sessions, Priority())

    with pytest.raises(EngineError, match="kokoro failed on cuda: tokens.txt"):
        engine.synthesise("one")
    assert engine.device == "cuda"
    assert sessions.opened == [("cuda", 4)]


def test_an_engine_asked_for_the_cpu_never_opens_the_gpu() -> None:
    sessions, priority = Sessions(), Priority()

    engine = engine_on(sessions, priority, prefer_gpu=False)

    assert (engine.device, engine.fallback_reason) == ("cpu", None)
    assert sessions.opened == [("cpu", 4)]
    assert priority.lowered == 1


def test_silence_is_an_error_naming_the_version() -> None:
    sessions = Sessions()
    engine = engine_on(sessions, Priority())
    sessions.made[0].silent = True

    with pytest.raises(EngineError, match=r"sherpa-onnx 1\.12\.40\+cuda12\.cudnn9 kokoro spoke"):
        engine.synthesise("Das Budget beträgt 1969 Dollar.")


def test_a_voice_beyond_the_models_speakers_is_refused() -> None:
    with pytest.raises(EngineError, match="has 54 voices, so voice 'af_bella' is not one"):
        engine_on(Sessions(), Priority(), sid=54)


# --- the canary --------------------------------------------------------------


#: "1969" is spoken as four words, and an unknown word is spelled out.
LONG_WORDS = frozenset({"1969", "Zxqvorth"})
LONG_WORD_SECONDS = 1.0


@dataclass
class FakeEngine:
    """Speaks a quarter second a word, a second for each canary word, minus what it drops."""

    name: str = "kokoro"
    language: str = "en"
    voice: str = "af_bella"
    device: Device = "cuda"
    fallback_reason: str | None = None
    version: str | None = VERSION
    drops: tuple[str, ...] = ()
    seconds_a_word: float = 0.25
    spoken: list[str] = field(default_factory=list[str])

    def synthesise(self, text: str) -> tuple[array[float], int]:
        self.spoken.append(text)
        words = [word.strip(".") for word in text.split()]
        seconds = sum(
            LONG_WORD_SECONDS if word in LONG_WORDS else self.seconds_a_word
            for word in words
            if word not in self.drops
        )
        return array("f", bytes(4 * int(RATE * seconds))), RATE


def test_the_canary_hears_kokoros_digits_and_unknown_words() -> None:
    engine = FakeEngine()

    heard = canary.require(engine)

    assert [item.probe.at_risk for item in heard] == [
        "the digits 1969",
        "the unknown word Zxqvorth",
    ]
    assert "The budget is 1969 dollars." in engine.spoken


@pytest.mark.parametrize(
    ("name", "drops", "named"),
    [
        ("kokoro", ("1969",), "the digits 1969"),
        ("kokoro", ("Zxqvorth",), "the unknown word Zxqvorth"),
        ("supertonic", ("1969",), "the digits 1969"),
    ],
)
def test_an_engine_that_drops_a_word_is_refused_naming_version_and_word(
    name: str, drops: tuple[str, ...], named: str
) -> None:
    engine = FakeEngine(name=name, drops=drops)

    with pytest.raises(CanaryError) as refused:
        canary.require(engine)

    message = str(refused.value)
    assert f"sherpa-onnx {VERSION} {name} drops words: {named}" in message
    assert "refusing to narrate" in message


def test_an_engine_no_canary_listens_for_is_not_trusted() -> None:
    with pytest.raises(CanaryError, match="no canary listens for engine 'piper'"):
        canary.require(FakeEngine(name="piper"))


# --- narrate --check ---------------------------------------------------------


@dataclass
class Clock:
    """Each read moves on by ``step`` seconds."""

    step: float
    now: float = 0.0

    def __call__(self) -> float:
        self.now += self.step
        return self.now


def opener_of(**built: FakeEngine | EngineError) -> Callable[[str], FakeEngine]:
    def open_engine(language: str) -> FakeEngine:
        found = built[language]
        if isinstance(found, EngineError):
            raise found
        return found

    return open_engine


def test_check_reports_version_device_canary_and_speed_per_engine() -> None:
    english = FakeEngine(device="cpu", fallback_reason="the CUDA session failed: out of memory")
    german = FakeEngine(name="supertonic", language="de", voice="0", drops=("1969",))

    reports = check.check(opener_of(en=english, de=german), clock=Clock(step=2.0))

    assert [report.usable for report in reports] == [True, False]
    english_lines = reports[0].lines()
    assert english_lines[0] == f"en: kokoro voice af_bella, sherpa-onnx {VERSION}"
    assert english_lines[1] == "  device: cpu (fell back: the CUDA session failed: out of memory)"
    assert english_lines[2] == (
        "  canary: ok (the digits 1969 2.00x, the unknown word Zxqvorth 2.00x)"
    )
    words = len(check.PARAGRAPHS["en"].split())
    assert english_lines[3] == f"  speed: {words * 0.25 / 2.0:.1f}x realtime, 240 words a minute"
    german_lines = reports[1].lines()
    assert "  canary: DROPPED the digits 1969" in german_lines[2]
    assert german_lines[-1] == "  unusable: the canary heard words dropped"


def test_check_reports_an_engine_that_cannot_load() -> None:
    reports = check.check(
        opener_of(en=EngineError("sherpa-onnx is not installed")), languages=("en",)
    )

    assert reports[0].lines() == ["en: unusable: sherpa-onnx is not installed"]


@pytest.mark.parametrize(("german_drops", "exit_code"), [((), 0), (("1969",), 1)])
def test_narrate_check_exits_non_zero_when_any_engine_is_unusable(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    german_drops: tuple[str, ...],
    exit_code: int,
) -> None:
    built = {
        "en": FakeEngine(),
        "de": FakeEngine(name="supertonic", language="de", voice="0", drops=german_drops),
    }
    asked: list[tuple[str, Path]] = []

    def open_engine(language: str, cache_dir: Path, *, environ: Mapping[str, str]) -> FakeEngine:
        asked.append((language, cache_dir))
        return built[language]

    monkeypatch.setattr(engines, "open_engine", open_engine)

    with caplog.at_level(logging.INFO):
        assert main(["narrate", "--check", "--env-file", "/nonexistent/.env"]) == exit_code

    assert asked == [("en", Path("cache/tts")), ("de", Path("cache/tts"))]
    assert "de: supertonic voice 0, sherpa-onnx 1.12.40+cuda12.cudnn9" in caplog.messages


def test_narrate_check_hears_the_voices_the_env_file_chooses(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text("NARRATE_VOICE_EN=af_heart\n")
    env_file.chmod(0o600)
    monkeypatch.delenv("NARRATE_VOICE_EN", raising=False)
    voices: list[str | None] = []

    def open_engine(language: str, cache_dir: Path, *, environ: Mapping[str, str]) -> FakeEngine:
        voices.append(environ.get("NARRATE_VOICE_EN"))
        return FakeEngine() if language == "en" else FakeEngine(name="supertonic", language="de")

    monkeypatch.setattr(engines, "open_engine", open_engine)

    assert main(["narrate", "--check", "--env-file", str(env_file)]) == 0
    assert voices == ["af_heart", "af_heart"]


def test_fetch_models_fetches_each_pinned_model_into_the_cache(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    data = archive_of({"voice-v1/model.onnx": b"weights"})
    opener = Opener(data)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(models, "MODELS", (model_for(data),))
    monkeypatch.setattr("deadwax.narrate.models._open", opener)

    assert main(["narrate", "--fetch-models"]) == 0
    assert main(["narrate", "--fetch-models"]) == 0

    assert (tmp_path / "cache/tts/voice-v1/model.onnx").read_bytes() == b"weights"
    assert len(opener.opened) == 1


def test_fetch_models_fails_on_a_mismatched_archive(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    data = archive_of({"voice-v1/model.onnx": b"weights"})
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(models, "MODELS", (model_for(data),))
    monkeypatch.setattr("deadwax.narrate.models._open", Opener(b"not it"))

    assert main(["narrate", "--fetch-models"]) == 1
    assert not (tmp_path / "cache/tts/voice-v1").exists()


def test_check_and_apply_are_separate_modes() -> None:
    with pytest.raises(SystemExit):
        main(["narrate", "--check", "--apply", "a-book"])


def test_the_cli_fetches_into_the_cache_the_paths_module_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from deadwax.narrate import paths

    fetched: list[Path] = []

    def ensure(_model: Model, cache: Path) -> Path:
        fetched.append(cache)
        return cache

    monkeypatch.setenv("DEADWAX_HOME", str(tmp_path))
    monkeypatch.setattr(models, "MODELS", (models.MODELS[0],))
    monkeypatch.setattr(models, "ensure", ensure)

    assert main(["narrate", "--fetch-models"]) == 0
    assert fetched == [tmp_path / paths.TTS_CACHE_DIR]
