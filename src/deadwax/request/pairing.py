"""Pairing the phone (#132): a one-time code, and the import file it is traded for.

A code is random, lives ten minutes, and works once. Only its SHA-256 is kept,
in ``<home>/cache/request/pairing.json``, so the file on disk opens nothing; it
is compared in constant time. Making a code replaces the one before it, so one
is live at a time. Making one, and showing its URL as a QR code, is
``deadwax request --pair`` (#146); ``request --serve``'s ``GET /pair/<code>``
spends it through :func:`consume`.

Checking a code and spending it happen under one ``flock`` beside the file, so
two requests at once never both get the import file, whichever processes or
threads they arrive on.

The import file is HTTP Shortcuts' own export format, read from the app's
source (``import_export/models/`` on its ``develop`` branch, export version 92,
compatibility version 90): a category holding one Scripting Shortcut, whose
code is ``codeOnPrepare``, a constant global variable ``deadwax_token``, and an
empty constant ``deadwax_shared`` flagged ``isShareText``, which the app fills
from the Share menu (#151).
``shortcuts/import-template.json`` is that file with the script and the token
left empty; :func:`import_file` fills them in, and the script's ``base`` line
with the URL the phone reached the server at.
"""

from __future__ import annotations

import fcntl
import hashlib
import hmac
import json
import os
import re
import secrets
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import quote, urlencode

from deadwax.home import PRIVATE_FILE_MODE

if TYPE_CHECKING:
    from collections.abc import Generator, Mapping
    from datetime import datetime

#: How long a code works for.
LIFETIME = timedelta(minutes=10)
#: 16 random bytes, URL-safe base64: 22 characters, unguessable in ten minutes.
CODE_BYTES = 16
#: What a code in a URL may look like; anything else is never looked up.
CODE_PATTERN = re.compile(r"[A-Za-z0-9_-]{22,64}")
#: How far a code's making may sit in the future before it is taken for a clock gone wrong.
CLOCK_SLACK = timedelta(minutes=1)

#: The global variable the script reads the token from.
TOKEN_VARIABLE = "deadwax_token"
SCRIPT_NAME = "deadwax-request.js"
TEMPLATE_NAME = "import-template.json"
#: The one line of the script that says where the server is.
BASE_LINE = re.compile(r'^const base = "[^"\n]*";$', re.MULTILINE)
#: HTTP Shortcuts' own import link: the app opens it, fetches its ``url`` and imports
#: the file in one step, so nothing holding the token is saved to the phone (#152).
IMPORT_LINK = "https://http-shortcuts.rmy.ch/import"


class PairingError(Exception):
    """The shortcut or its template is missing or not what the builder expects."""


def lock_path(store: Path) -> Path:
    return store.with_name(store.name + ".lock")


@contextmanager
def _locked(store: Path) -> Generator[None]:
    store.parent.mkdir(parents=True, exist_ok=True)
    with lock_path(store).open("a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield


def _digest(code: str) -> str:
    return hashlib.sha256(code.encode()).hexdigest()


def create(store: Path, *, now: datetime) -> str:
    """A new code, replacing any code before it. Only its hash is written."""
    code = secrets.token_urlsafe(CODE_BYTES)
    record = {"sha256": _digest(code), "created": now.timestamp()}
    with _locked(store):
        _write(store, record)
    return code


def consume(store: Path, code: str, *, now: datetime) -> bool:
    """Whether ``code`` is the live code and was made within :data:`LIFETIME`.

    The code is spent by matching, whether or not it is still in time: a used
    or expired code answers ``False`` from then on, and so does every other.
    """
    if not CODE_PATTERN.fullmatch(code):
        return False
    with _locked(store):
        record = _read(store)
        if record is None:
            return False
        digest, created = record
        if not hmac.compare_digest(digest, _digest(code)):
            return False
        store.unlink()
    age = now.timestamp() - created
    return -CLOCK_SLACK.total_seconds() <= age <= LIFETIME.total_seconds()


def _read(store: Path) -> tuple[str, float] | None:
    """The live code's hash and when it was made, or ``None`` for no usable code."""
    try:
        document: Any = json.loads(store.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        # Unreadable or not JSON: no code is live, and the next one replaces it.
        return None
    if not isinstance(document, dict):
        return None
    fields = cast("dict[str, Any]", document)
    digest, created = fields.get("sha256"), fields.get("created")
    if not isinstance(digest, str) or not isinstance(created, int | float):
        return None
    return digest, float(created)


def _write(store: Path, record: Mapping[str, object]) -> None:
    """Replace ``store`` whole, mode 600, so a crash leaves the old code or the new one."""
    descriptor, name = tempfile.mkstemp(dir=store.parent, prefix=f".{store.name}.")
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as written:
            os.fchmod(written.fileno(), PRIVATE_FILE_MODE)
            json.dump(record, written)
            written.flush()
            os.fsync(written.fileno())
        os.replace(name, store)
    except BaseException:
        os.unlink(name)
        raise


def shortcuts_dir() -> Path:
    """Where the script and the template are: the checkout's ``shortcuts/``, or a wheel's copy."""
    package = Path(__file__).resolve().parents[1]
    candidates = (package.parents[1] / "shortcuts", package / "shortcuts")
    return next((path for path in candidates if path.is_dir()), candidates[0])


@dataclass(frozen=True)
class Shortcut:
    """The script and the import template, read from disk."""

    script: str
    template: dict[str, Any]

    @classmethod
    def load(cls, directory: Path) -> Shortcut:
        try:
            script = (directory / SCRIPT_NAME).read_text(encoding="utf-8")
            document: Any = json.loads((directory / TEMPLATE_NAME).read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise PairingError(f"the shortcut to hand the phone cannot be read: {exc}") from exc
        if len(BASE_LINE.findall(script)) != 1:
            raise PairingError(f"{SCRIPT_NAME} has no single 'const base = \"...\";' line")
        if not isinstance(document, dict):
            raise PairingError(f"{TEMPLATE_NAME} is not an HTTP Shortcuts import file")
        return cls(script, cast("dict[str, Any]", document))


def import_file(shortcut: Shortcut, *, base: str, token: str) -> dict[str, Any]:
    """The template with the script, pointed at ``base``, and the token filled in."""
    script = BASE_LINE.sub(lambda _: f"const base = {json.dumps(base)};", shortcut.script)
    document: dict[str, Any] = json.loads(json.dumps(shortcut.template))
    scripts = [
        entry
        for category in _objects(document.get("categories"))
        for entry in _objects(category.get("shortcuts"))
        if entry.get("executionType") == "scripting"
    ]
    variables = [
        entry for entry in _objects(document.get("variables")) if entry.get("key") == TOKEN_VARIABLE
    ]
    if len(scripts) != 1 or len(variables) != 1:
        raise PairingError(
            f"{TEMPLATE_NAME} must hold one scripting shortcut and one {TOKEN_VARIABLE} variable"
        )
    scripts[0]["codeOnPrepare"] = script
    variables[0]["value"] = token
    return document


def import_link(url: str) -> str:
    """HTTP Shortcuts' import link wrapping ``url``, URL-encoded whole."""
    return f"{IMPORT_LINK}?{urlencode({'url': url}, quote_via=quote)}"


def _objects(value: object) -> list[dict[str, Any]]:
    """The JSON objects in a list, or none where ``value`` is not a list."""
    if not isinstance(value, list):
        return []
    items = cast("list[object]", value)
    return [cast("dict[str, Any]", item) for item in items if isinstance(item, dict)]
