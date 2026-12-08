"""The tool checks: each tool a feature lists is on PATH, and what to do when it is not.

In the image, which ships none of :data:`~deadwax.doctor.checks.ENTRYPOINT_TOOLS`,
a missing downloader is one of four states (#178): ``cache/tools`` no service can
write, a start that tried and left its reason in ``cache/tools/failed/``, a first
run no start has reached yet, which is ``skipped``, or anything else, which fails
as it does outside the image.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING

from deadwax.acquire.ytdlp import find_js_runtime
from deadwax.doctor.checks import (
    ENTRYPOINT_TOOLS,
    INSTALL,
    INSTALL_TOOLS_VARIABLE,
    TESSERACT,
    TESSERACT_LANGUAGES,
    TOOL_SERVICES,
    TOOL_TIMEOUT_SECONDS,
    TOOLS_LOCK_VARIABLE,
    YTDLP,
    YTDLP_STALE,
    YTDLP_VERSION,
    Check,
    Finding,
    Level,
    Probe,
)

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

DENO = "deno"
#: Where the entrypoint installs the downloaders, under the home.
TOOLS_DIR = "cache/tools"
#: ``<service>.<tool>``: when a service's start could not install a tool, and why.
FAILED_DIR = "failed"
PINNED_DIR = "pinned"
#: What a service's entrypoint waits for before it installs anything.
SERVICE_WAITS = {
    "acquire": "once init is done and a playlist exists",
    "request": "once init is done",
}


def tools_for(feature: str, names: tuple[str, ...], missing: Level) -> Check:
    """The check that each of ``names`` is on PATH; one that is not is ``missing``."""

    def check(probe: Probe) -> list[Finding]:
        return [_tool(probe, feature, name, missing) for name in names]

    return check


def tool_for(feature: str, name: str, missing: Level) -> Check:
    """The check for one of a feature's tools, as :data:`features.FEATURES` lists them."""
    special: dict[str, Callable[[Probe, str, Level], list[Finding]]] = {
        YTDLP: ytdlp,
        DENO: deno,
        TESSERACT: tesseract,
    }

    def check(probe: Probe) -> list[Finding]:
        if name in special:
            return special[name](probe, feature, missing)
        return [_tool(probe, feature, name, missing)]

    return check


def deno(probe: Probe, feature: str, missing: Level) -> list[Finding]:
    """deno wherever acquire would find one to hand yt-dlp, on PATH or spotDL's copy (#273).

    It asks acquire's own lookup rather than a copy of its candidates, so the two
    never disagree: a copy ``spotdl --download-deno`` left off PATH is what
    acquire runs, and a red doctor over it was a documented install failing.
    """
    found = find_js_runtime(which=probe.which, candidates=probe.deno_candidates)
    if found is not None:
        return [_ok(feature, DENO, found)]
    return [_tool(probe, feature, DENO, missing)]


def _tool(probe: Probe, feature: str, name: str, missing: Level) -> Finding:
    found = probe.which(name)
    if found is not None:
        return _ok(feature, name, found)
    if _in_image(probe, name):
        state = _entrypoint_state(probe, feature, name, missing)
        if state is not None:
            return state
    fix = _entrypoint_installs(probe, feature, name) or INSTALL[name]
    return Finding(feature, name, missing, f"{name} is not on PATH", fix)


def _in_image(probe: Probe, name: str) -> bool:
    """``name`` is one a service's entrypoint installs here, rather than an install by hand."""
    if name not in ENTRYPOINT_TOOLS or not probe.environ.get(TOOLS_LOCK_VARIABLE):
        return False
    return probe.environ.get(INSTALL_TOOLS_VARIABLE, "1") != "0"


def _service(feature: str) -> str:
    return TOOL_SERVICES.get(feature, "acquire")


def _entrypoint_installs(probe: Probe, feature: str, name: str) -> str:
    """In the image, what brings ``name`` in: a service's start, not an install by hand."""
    if not _in_image(probe, name):
        return ""
    service = _service(feature)
    return (
        f"the image ships no {name}: the {service} container's entrypoint installs it into "
        f"cache/tools/ when it starts. Run 'docker compose up -d {service}', then "
        f"'docker compose logs {service}' says what it installed, or why it could not"
    )


def _entrypoint_state(probe: Probe, feature: str, name: str, missing: Level) -> Finding | None:
    """What the entrypoint left for a missing ``name``; ``None`` when nothing explains it."""
    tools = probe.home / TOOLS_DIR
    refused = _unwritable(tools)
    if refused is not None:
        return Finding(
            feature,
            name,
            missing,
            f"cache/tools cannot be written, so no service can install {name}: {tools}: {refused}",
            f"give the user the services run as (PUID and PGID in compose's .env) write "
            f"access to {tools}",
        )
    records = _records(tools / FAILED_DIR, name)
    if records:
        services = " ".join(service for service, _ in records)
        return Finding(
            feature,
            name,
            missing,
            "; ".join(said for _, said in records),
            f"'docker compose logs {services}' says more; a waiting service tries again "
            f"every minute, and the start that installs {name} clears this",
        )
    if not any((tools / PINNED_DIR).glob(f"{name}-*")):
        service = _service(feature)
        wait = SERVICE_WAITS.get(service, SERVICE_WAITS["acquire"])
        return Finding(
            feature,
            name,
            Level.SKIPPED,
            f"not installed yet: {service} installs it {wait}",
            f"'docker compose logs {service}' shows its progress",
        )
    return None


def _unwritable(tools: Path) -> str | None:
    """Why the entrypoint's own test of ``tools`` fails here, or ``None`` when it passes.

    The same two steps the entrypoint takes before it installs anything, so a
    ``cache/tools`` that does not exist yet passes when its parent lets it be made.
    """
    try:
        (tools / "bin").mkdir(parents=True, exist_ok=True)
        (tools / ".lock").touch()
    except OSError as exc:
        return exc.strerror or str(exc)
    return None


def _records(failed: Path, name: str) -> list[tuple[str, str]]:
    """Each service whose start could not install ``name``, with its line, by service."""
    found: list[tuple[str, str]] = []
    for record in sorted(failed.glob(f"*.{name}")):
        service = record.name.removesuffix(f".{name}")
        try:
            lines = record.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError as exc:
            found.append((service, f"{service}'s record {record} does not read: {exc.strerror}"))
            continue
        at = _when(lines[0] if lines else "")
        said = lines[1] if len(lines) > 1 else f"could not install {name}: no reason recorded"
        found.append((service, f"{service}'s start at {at} {said}"))
    return found


def _when(raw: str) -> str:
    try:
        at = datetime.fromisoformat(raw.strip())
    except ValueError:
        return "an unknown time"
    return at.astimezone(UTC).strftime("%Y-%m-%d %H:%M UTC")


def _ok(feature: str, check: str, detail: str) -> Finding:
    # checks._ok, kept here rather than imported across modules as a private name.
    return Finding(feature, check, Level.OK, detail)


def ytdlp(probe: Probe, feature: str, missing: Level) -> list[Finding]:
    """yt-dlp is on PATH and less than a month old. ``--version`` asks nothing of YouTube."""
    if probe.which(YTDLP) is None:
        return [_tool(probe, feature, YTDLP, missing)]
    upgrade = "upgrade it however it was installed: 'uv tool upgrade yt-dlp' or pipx"
    if _in_image(probe, YTDLP):
        upgrade = (
            f"set DEADWAX_UPDATE_YTDLP=1 in compose's .env and run "
            f"'docker compose restart {_service(feature)}': its entrypoint installs the latest"
        )
    result = probe.runner.run([YTDLP, "--version"], timeout=TOOL_TIMEOUT_SECONDS)
    matched = YTDLP_VERSION.search(result.stdout) if result.ok else None
    if matched is None:
        said = result.last_line or "nothing"
        return [Finding(feature, YTDLP, Level.WARN, f"{YTDLP} --version said {said!r}", upgrade)]
    released = datetime(*(int(part) for part in matched.groups()), tzinfo=UTC)
    age = probe.now - released
    version = matched.group(0)
    if age > YTDLP_STALE:
        return [
            Finding(
                feature,
                YTDLP,
                Level.WARN,
                f"{YTDLP} {version} is {age.days} days old, and YouTube changes faster than that",
                upgrade,
            )
        ]
    return [_ok(feature, YTDLP, f"{version}, {max(age.days, 0)} days old")]


def tesseract(probe: Probe, feature: str, missing: Level) -> list[Finding]:
    """Tesseract with the English and German data ``ocrmypdf`` reads a scan with."""
    if probe.which(TESSERACT) is None:
        return [_tool(probe, feature, TESSERACT, missing)]
    result = probe.runner.run([TESSERACT, "--list-langs"], timeout=TOOL_TIMEOUT_SECONDS)
    listed = {line.strip() for line in result.output.splitlines()}
    absent = [language for language in TESSERACT_LANGUAGES if language not in listed]
    if absent:
        packages = " ".join(f"tesseract-ocr-{language}" for language in absent)
        return [
            Finding(
                feature,
                TESSERACT,
                missing,
                f"Tesseract has no {' or '.join(absent)} data",
                f"install {packages}; until then a scanned PDF is held",
            )
        ]
    return [_ok(feature, TESSERACT, f"{' and '.join(TESSERACT_LANGUAGES)} data installed")]
