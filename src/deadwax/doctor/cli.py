"""``deadwax doctor``: the shell's entry into :mod:`deadwax.doctor`.

Module imports stay inside :func:`run`: the shell imports every ``cli.py``
eagerly to build ``--help``.
"""

from __future__ import annotations

import json
import logging
import sys
import urllib.request
from typing import TYPE_CHECKING

from deadwax.command import EXIT_FAILURE, EXIT_OK, Command

if TYPE_CHECKING:
    import argparse
    from collections.abc import Mapping, Sequence
    from pathlib import Path

    from deadwax.doctor.checks import Finding, Probe
    from deadwax.features import Features

#: ``request --serve``'s default port, repeated rather than imported so
#: ``--help`` stays light; a test holds the two equal.
DEFAULT_REQUEST_PORT = 8790
NAVIDROME_TIMEOUT_SECONDS = 10.0
LOOPBACK_TIMEOUT_SECONDS = 10.0

logger = logging.getLogger(__name__)


def configure(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--json",
        action="store_true",
        help="print the results as JSON, for scripts and 'deadwax init'",
    )
    parser.add_argument(
        "--request-port",
        type=int,
        default=DEFAULT_REQUEST_PORT,
        metavar="PORT",
        help=f"the loopback port request --serve listens on (default: {DEFAULT_REQUEST_PORT})",
    )


def run(args: argparse.Namespace) -> int:
    from deadwax import features, home
    from deadwax.doctor import checks

    try:
        switches = features.load(features.config_path())
    except features.FeatureError as exc:
        logger.error("%s", exc)
        return EXIT_FAILURE
    findings = checks.run(_probe(args, switches, home.env_file()))
    sys.stdout.write(render_json(findings) if args.json else render(findings))
    return EXIT_FAILURE if any(f.level == checks.Level.FAIL for f in findings) else EXIT_OK


def _probe(args: argparse.Namespace, switches: Features, env_file: Path) -> Probe:
    import os
    import shutil
    from datetime import UTC, datetime

    from deadwax import container, home
    from deadwax.acquire.processes import Subprocess
    from deadwax.doctor.checks import Probe
    from deadwax.snapshot.transport import UrllibTransport

    environ = dict(os.environ)
    try:
        values = home.settings(env_file, environ)
    except (OSError, ValueError):
        # The env file check says why it does not read; the rest go on without it.
        values = environ
    return Probe(
        home=home.home(environ),
        env_file=env_file,
        environ=environ,
        values=values,
        switches=switches,
        runner=Subprocess(),
        which=shutil.which,
        navidrome=UrllibTransport(timeout=NAVIDROME_TIMEOUT_SECONDS, max_retries=0),
        loopback=loopback,
        cuda=_cuda,
        now=datetime.now(UTC),
        request_port=args.request_port,
        in_container=container.detected(environ),
    )


def loopback(url: str, headers: Mapping[str, str]) -> int:
    """GET ``url`` past any proxy; its status. ``ConnectionRefusedError`` when nothing listens."""
    import urllib.error
    import urllib.request

    # No redirect is followed: the token goes to this one loopback port and nowhere else.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
    request = urllib.request.Request(url, headers=dict(headers), method="GET")
    try:
        with opener.open(request, timeout=LOOPBACK_TIMEOUT_SECONDS) as response:
            return int(response.status)
    except urllib.error.HTTPError as exc:
        return exc.code
    except urllib.error.URLError as exc:
        if isinstance(exc.reason, OSError):
            raise exc.reason from exc
        raise OSError(str(exc.reason)) from exc


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A 3xx is the answer, reported as its status, never a request somewhere else."""

    def redirect_request(self, *args: object, **kwargs: object) -> None:
        return None


def _cuda() -> Mapping[Path, str] | None:
    from deadwax.narrate import cuda

    roots = cuda.wheel_roots()
    return cuda.preload(roots) if roots else None


def render(findings: Sequence[Finding]) -> str:
    """One line per check; what could not be checked here, again at the end with where to."""
    from deadwax.doctor.checks import Level

    lines = [_line(finding) for finding in findings]
    skipped = [finding for finding in findings if finding.level == Level.SKIPPED]
    if skipped:
        lines.append("")
        lines.append("Not verified here, so this report does not cover it:")
        lines.extend(f"  {f.feature}: {f.check}: {f.fix}" for f in skipped)
    counts = ", ".join(f"{sum(1 for f in findings if f.level == level)} {level}" for level in Level)
    lines.append("")
    lines.append(counts)
    return "\n".join(lines) + "\n"


def _line(finding: Finding) -> str:
    text = f"{finding.level:<7} {finding.feature:<11} {finding.check}: {finding.detail}"
    if not finding.fix:
        return text
    return f"{text.rstrip('.')}. Fix: {finding.fix}"


def render_json(findings: Sequence[Finding]) -> str:
    from deadwax.doctor.checks import Level

    document = {
        "failed": any(finding.level == Level.FAIL for finding in findings),
        "checks": [
            {
                "feature": finding.feature,
                "check": finding.check,
                "level": str(finding.level),
                "detail": finding.detail,
                "fix": finding.fix,
            }
            for finding in findings
        ],
    }
    return json.dumps(document, indent=2) + "\n"


COMMAND = Command(
    name="doctor",
    help=(
        "check every enabled feature's prerequisites, and say how to fix each; writes "
        "nothing but, in the image, the cache/tools/ a service's first start would make"
    ),
    configure=configure,
    run=run,
)
