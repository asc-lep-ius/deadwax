"""Record how far each image leg of a release got, and tag the release once all got there (#185).

Every image is pushed by digest and tagged by nothing. Each leg of the release
workflow's ``images`` job records a state file after each stage it passes; the
``tag`` job then reads them all and attaches the tags, or attaches none and
says why.

    release-tags.py record STAGE DIR    write DIR/state.json for this leg
    release-tags.py tag STATES          tag every leg, or fail naming each

``record`` reads ``TARGET``, ``DIGEST``, ``TAGS`` (the ``tags`` step's comma-
separated list) and ``GITHUB_RUN_ATTEMPT``. ``tag`` reads ``IMAGE``,
``VERSION``, ``SOURCES_DIGEST``, ``SOURCES_RESULT`` and ``IMAGES_RESULT`` (the
``sources`` and ``images`` jobs' results), ``LEGS`` (the images matrix's
targets, space-separated) and ``CRANE`` (how to run crane; ``crane`` by default).
STATES holds the downloaded ``state-<target>-<stage>-<attempt>`` artifacts, each
a directory with one ``state.json``; for each leg the latest attempt counts, and
within it the furthest stage.

A tag is attached with ``crane tag``, which points it at the existing manifest
and writes nothing else, so the digest cosign signed is the digest it names.
The source image's ``<version>-sources`` tag goes first, and every tag is read
back afterwards and must resolve to the digest that was signed.
"""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

#: The stages a leg passes, in order; a leg is ready to tag only at the last.
STAGES = ("pushed", "compared", "signed")
SIGNED = STAGES[-1]


@dataclass(frozen=True)
class Leg:
    target: str
    digest: str
    tags: tuple[str, ...]
    stage: str
    attempt: int

    @property
    def rank(self) -> tuple[int, int]:
        return self.attempt, STAGES.index(self.stage)


class Refused(Exception):
    """The release is not tagged; the message says why."""


def record(stage: str, out: Path) -> None:
    if stage not in STAGES:
        raise Refused(f"unknown stage {stage!r}; expected one of {', '.join(STAGES)}")
    digest = os.environ["DIGEST"]
    if not digest.startswith("sha256:"):
        raise Refused(f"no digest to record for {os.environ['TARGET']}: {digest!r}")
    state = {
        "target": os.environ["TARGET"],
        "digest": digest,
        "tags": [tag for tag in os.environ["TAGS"].split(",") if tag],
        "stage": stage,
        "attempt": int(os.environ["GITHUB_RUN_ATTEMPT"]),
    }
    out.mkdir(parents=True, exist_ok=True)
    (out / "state.json").write_text(json.dumps(state) + "\n", encoding="utf-8")


def read_states(states: Path) -> dict[str, Leg]:
    latest: dict[str, Leg] = {}
    for path in sorted(states.glob("state-*/state.json")):
        raw = json.loads(path.read_text(encoding="utf-8"))
        if raw["stage"] not in STAGES:
            raise Refused(f"{path}: unknown stage {raw['stage']!r}")
        leg = Leg(raw["target"], raw["digest"], tuple(raw["tags"]), raw["stage"], raw["attempt"])
        if leg.target not in latest or leg.rank > latest[leg.target].rank:
            latest[leg.target] = leg
    return latest


def report(image: str, legs: list[str], found: dict[str, Leg]) -> list[str]:
    digest = os.environ.get("SOURCES_DIGEST", "")
    lines = [f"sources: {digest or 'no digest'}, job {os.environ.get('SOURCES_RESULT', '?')}"]
    for target in legs:
        leg = found.get(target)
        if leg is None:
            lines.append(f"{target}: no state")
        else:
            lines.append(f"{target}: {leg.digest}, {leg.stage} (attempt {leg.attempt})")
    unsigned = [
        f"{image}@{found[t].digest}" for t in legs if t in found and found[t].stage != SIGNED
    ]
    if digest and os.environ.get("SOURCES_RESULT") != "success":
        unsigned.insert(0, f"{image}@{digest}")
    if unsigned:
        lines.append("pushed but never verified and signed, to delete on GHCR:")
        lines.extend(f"  {ref}" for ref in unsigned)
    return lines


def plan(image: str, version: str, legs: list[str], found: dict[str, Leg]) -> list[tuple[str, str]]:
    """Every (digest, tag) to attach, the source image's first; refused unless all are signed."""
    ready = (
        os.environ.get("SOURCES_RESULT") == "success"
        and os.environ.get("IMAGES_RESULT") == "success"
        and os.environ.get("SOURCES_DIGEST", "").startswith("sha256:")
        and all(t in found and found[t].stage == SIGNED for t in legs)
    )
    if not ready:
        raise Refused(
            "\n".join(["nothing tagged: not every leg was signed", *report(image, legs, found)])
        )
    pairs = [(os.environ["SOURCES_DIGEST"], f"{version}-sources")]
    for target in legs:
        for ref in found[target].tags:
            repository, _, tag = ref.rpartition(":")
            if repository != image or not tag:
                raise Refused(f"nothing tagged: {target}'s tag {ref} is not in {image}")
            pairs.append((found[target].digest, tag))
    return pairs


def crane(*args: str) -> str:
    command = [*shlex.split(os.environ.get("CRANE", "crane")), *args]
    done = subprocess.run(command, capture_output=True, text=True, check=False)
    if done.returncode != 0:
        raise Refused(f"{shlex.join(command)} failed: {done.stderr.strip()}")
    return done.stdout.strip()


def tag(states: Path) -> None:
    image = os.environ["IMAGE"]
    legs = os.environ["LEGS"].split()
    found = read_states(states)
    pairs = plan(image, os.environ["VERSION"], legs, found)
    for digest, name in pairs:
        crane("tag", f"{image}@{digest}", name)
        print(f"tagged {image}:{name} -> {digest}")
    wrong = [
        f"{image}:{name} names {actual}, not the signed {digest}"
        for digest, name in pairs
        if (actual := crane("digest", f"{image}:{name}")) != digest
    ]
    if wrong:
        raise Refused("\n".join(["a tag does not name the digest that was signed:", *wrong]))


def main(argv: list[str]) -> int:
    try:
        match argv:
            case ["record", stage, out]:
                record(stage, Path(out))
            case ["tag", states]:
                tag(Path(states))
            case _:
                print(__doc__, file=sys.stderr)
                return 64
    except Refused as refused:
        print(f"::error::{refused}".replace("\n", "%0A"), file=sys.stderr)
        print(refused, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
