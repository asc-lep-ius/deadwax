"""The CUDA libraries the GPU path needs, loaded from the ``nvidia-*`` wheels themselves.

onnxruntime's CUDA provider asks the dynamic loader for ``libcublasLt.so.12``,
``libcudnn.so.9`` and the rest by soname, and the loader looks on the system
path, never inside a wheel. The wheels expect their importer to preload them:
each library is opened once with ``RTLD_GLOBAL``, after which a lookup by
soname finds the copy already in the process. That spares the owner a
hand-set ``LD_LIBRARY_PATH``, and keeps the cuDNN pin the one actually used.

Order does not matter to the caller: a library whose dependency is not loaded
yet fails, and is tried again once the others have gone in.
"""

from __future__ import annotations

import ctypes
import importlib.util
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

#: The ``nvidia/<package>/lib/`` folders the narrate extra installs.
PACKAGES = ("cuda_runtime", "nvjitlink", "cublas", "cufft", "curand", "cuda_nvrtc", "cudnn")


def wheel_roots() -> tuple[Path, ...]:
    """Where the ``nvidia`` namespace package lives; empty without the extra."""
    spec = importlib.util.find_spec("nvidia")
    if spec is None or spec.submodule_search_locations is None:
        return ()
    return tuple(Path(location) for location in spec.submodule_search_locations)


def libraries(roots: Iterable[Path]) -> tuple[Path, ...]:
    """Every shared library in the wheels' ``lib/`` folders, in a stable order."""
    found: list[Path] = []
    for root in roots:
        for package in PACKAGES:
            found.extend(sorted((root / package / "lib").glob("lib*.so*")))
    return tuple(found)


def preload(
    roots: Iterable[Path] | None = None,
    load: Callable[[str], object] | None = None,
) -> dict[Path, str]:
    """Load every CUDA library globally; what could not be loaded, with the loader's reason.

    An empty answer with no wheels installed is not success: the CUDA session
    will then fail on its own, and that failure is the reason the engine logs.
    """
    opener = load or _load_global
    pending = list(libraries(wheel_roots() if roots is None else roots))
    failures: dict[Path, str] = {}
    while pending:
        failures = {}
        for path in pending:
            try:
                opener(str(path))
            except OSError as exc:
                failures[path] = str(exc)
        if len(failures) == len(pending):
            break
        pending = list(failures)
    return failures


def _load_global(path: str) -> object:
    return ctypes.CDLL(path, mode=ctypes.RTLD_GLOBAL)
