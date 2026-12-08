"""The narrate extra's CUDA build of sherpa-onnx is locked by hash (#118).

k2-fsa serves that build from HuggingFace, outside PyPI. Named by a branch such
as ``resolve/main``, a wheel replaced upstream would install silently on the
next ``uv sync --extra narrate``; named at a commit and locked with its sha256,
``uv sync --frozen`` refuses any other bytes.
"""

from __future__ import annotations

import re
import tomllib
from pathlib import Path
from typing import Any

ROOT = Path(__file__).parents[1]
LOCK = tomllib.loads((ROOT / "uv.lock").read_text(encoding="utf-8"))
#: A HuggingFace file URL pinned to a full commit id rather than a branch.
COMMIT_PINNED = re.compile(r"^https://huggingface\.co/[^/]+/[^/]+/resolve/[0-9a-f]{40}/")


def _cuda_wheels() -> list[dict[str, Any]]:
    return [
        wheel
        for package in LOCK["package"]
        if package["name"] == "sherpa-onnx" and "+cuda" in package["version"]
        for wheel in package.get("wheels", [])
    ]


def test_every_cuda_sherpa_wheel_for_linux_x86_64_is_locked_by_sha256() -> None:
    wheels = _cuda_wheels()
    tags = {re.search(r"-(cp\d+)-cp\d+-linux_x86_64\.whl$", w["url"]) for w in wheels}

    assert {tag.group(1) for tag in tags if tag} == {"cp312", "cp313", "cp314"}
    assert all(re.fullmatch(r"sha256:[0-9a-f]{64}", w.get("hash", "")) for w in wheels)


def test_every_cuda_sherpa_wheel_is_named_at_a_commit_not_a_branch() -> None:
    urls = [wheel["url"] for wheel in _cuda_wheels()]

    assert urls
    assert all(COMMIT_PINNED.match(url) for url in urls), urls
