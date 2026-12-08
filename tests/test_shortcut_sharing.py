"""Sharing a YouTube link to the shortcut from Android's Share menu (#151).

HTTP Shortcuts hands a share's text to every global variable flagged
``isShareText``, and lists a Scripting Shortcut under Share only when its code
names such a variable as ``getVariable("<key>")``. Both facts are read from the
app's source (Waboodoo/HTTP-Shortcuts, ``develop`` at 4b12b2b, 2026-11-16):
``import_export/models/ImportExportVariable.kt`` for the fields,
``utils/ShareUtil.kt`` and ``variables/Variables.kt`` for which shortcuts are
offered. The tests that run the script do so under node, with
``tests/shortcut_host.js`` standing in for the app's scripting host and the real
``request --serve`` of the phone fixture answering it.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import pytest
from conftest import UPLOADS_PLAYLIST_ID, YTDLP_FIXTURES, tool_output
from request_phone import OWNER_LOGIN, TOKEN

from deadwax.home import PAIRING
from deadwax.request import pairing

if TYPE_CHECKING:
    from pathlib import Path

    from request_phone import Phone

SHARED_VARIABLE = "deadwax_shared"
HOST = pairing.shortcuts_dir().parent / "tests" / "shortcut_host.js"
NODE = shutil.which("node")
MUSIC_VIDEO = "MusicVideo1"
#: What the YouTube app's Share puts in the shared text: the short link alone.
SHARED_VIDEO = f"https://youtu.be/{MUSIC_VIDEO}?si=Hx2a9QZ0pQ"
PLAYLIST_PROMPT = (
    "Which playlist? A letter or two of its name, nothing for all, or a YouTube playlist link."
)
#: Every field ImportExportVariable.kt reads; anything else the app ignores.
APP_VARIABLE_FIELDS = {
    "id",
    "key",
    "type",
    "value",
    "data",
    "rememberValue",
    "urlEncode",
    "jsonEncode",
    "title",
    "message",
    "isShareText",
    "isShareTitle",
    "isMultiline",
    "isExcludeValueFromExport",
    "isSecret",
}
#: Variables.kt's JS_PLACEHOLDER_REGEX2, the pattern ShareUtil finds a script's variables by.
APP_SCRIPT_VARIABLE = re.compile(r"""getVariable\(["']([A-Za-z0-9_]{1,30})["']\)""")

needs_node = pytest.mark.skipif(NODE is None, reason="node runs the shortcut's script")


def shared_variable(document: Any) -> Any:
    (found,) = [entry for entry in document["variables"] if entry["key"] == SHARED_VARIABLE]
    return found


# --- The import file and the script -------------------------------------------------


def test_the_import_file_declares_a_variable_the_share_dialog_fills() -> None:
    shortcut = pairing.Shortcut.load(pairing.shortcuts_dir())

    built = pairing.import_file(shortcut, base="https://example.ts.net", token=TOKEN)

    variable = shared_variable(built)
    assert variable["isShareText"] is True
    assert not variable.get("isShareTitle")
    # A constant resolves to its value without a dialog, so the home screen asks nothing more.
    assert variable["type"] == "constant"
    assert variable["value"] == ""
    assert set(variable) <= APP_VARIABLE_FIELDS


def test_the_served_import_file_declares_it(phone: Phone) -> None:
    code = pairing.create(phone.root / PAIRING, now=datetime.now(UTC))

    answer = phone.call(
        "GET",
        f"/pair/{code}",
        token=None,
        headers={"Host": "deadwax.example-tailnet.ts.net:8443", "X-Forwarded-Proto": "https"},
    )

    assert answer.status == 200
    assert shared_variable(answer.body)["isShareText"] is True


def test_the_script_names_the_variable_as_the_app_looks_for_it() -> None:
    script = (pairing.shortcuts_dir() / pairing.SCRIPT_NAME).read_text(encoding="utf-8")

    assert SHARED_VARIABLE in APP_SCRIPT_VARIABLE.findall(script)


# --- Running the script --------------------------------------------------------------


def run(phone: Phone, tmp_path: Path, **plan: object) -> Any:
    """The script run once on the phone, answering as ``plan`` says; its transcript."""
    host, port = phone.server.server_address[:2]
    plan_file = tmp_path / "plan.json"
    plan_file.write_text(json.dumps({"token": TOKEN, "shared": None, **plan}))
    script = pairing.shortcuts_dir() / pairing.SCRIPT_NAME
    assert NODE is not None
    done = subprocess.run(
        [NODE, str(HOST), str(script), f"http://{host}:{port}", OWNER_LOGIN, str(plan_file)],
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
    )
    return json.loads(done.stdout)


@pytest.fixture
def music_video(phone: Phone) -> Phone:
    phone.youtube.answer(MUSIC_VIDEO, stdout=tool_output(YTDLP_FIXTURES, "video_music_video.jsonl"))
    return phone


@needs_node
@pytest.mark.parametrize("shared", [SHARED_VIDEO, f"Paper Lanterns {SHARED_VIDEO}"])
def test_a_shared_video_asks_only_which_playlist(
    music_video: Phone, tmp_path: Path, shared: str
) -> None:
    """Scenario 1: one share, one playlist choice, one pinned row committed."""
    before = music_video.commits()

    transcript = run(music_video, tmp_path, shared=shared, prompts=["chill"])

    assert transcript["ended"] == "finished"
    assert transcript["prompts"] == [PLAYLIST_PROMPT]
    assert transcript["selections"] == []
    row = music_video.tracks("chill")[-1]
    assert row.youtube_id == MUSIC_VIDEO
    assert music_video.commits() == ["chore(manifests): chill +1 requested", *before]


@needs_node
def test_a_shared_link_that_is_refused_asks_nothing_and_writes_nothing(
    phone: Phone, tmp_path: Path
) -> None:
    before = phone.commits()

    transcript = run(phone, tmp_path, shared="https://www.youtube.com/@InventedBandYT")

    assert transcript["ended"] == "aborted"
    assert transcript["prompts"] == []
    assert len(transcript["dialogs"]) == 1
    assert phone.commits() == before


@needs_node
def test_a_shared_playlist_link_is_offered_for_import(phone: Phone, tmp_path: Path) -> None:
    phone.youtube.answer(
        UPLOADS_PLAYLIST_ID, stdout=tool_output(YTDLP_FIXTURES, "playlist_public.jsonl")
    )
    shared = f"https://www.youtube.com/playlist?list={UPLOADS_PLAYLIST_ID}&si=abc"

    transcript = run(phone, tmp_path, shared=shared, confirms=[False])

    assert transcript["ended"] == "aborted"
    assert transcript["prompts"] == []
    assert len(transcript["confirms"]) == 1
    (request,) = transcript["requests"]
    assert request.startswith("GET /playlists?q=")


@needs_node
@pytest.mark.parametrize("shared", [None, ""], ids=["no-variable", "not-shared"])
def test_from_the_home_screen_it_still_prompts(
    music_video: Phone, tmp_path: Path, shared: str | None
) -> None:
    """Scenario 2: the playlist, then songs until a blank answer, the video picked from a list."""
    transcript = run(
        music_video,
        tmp_path,
        shared=shared,
        prompts=["chill", SHARED_VIDEO, ""],
        selections=[f"youtube:{MUSIC_VIDEO}"],
    )

    assert transcript["ended"] == "finished"
    assert transcript["prompts"] == [
        PLAYLIST_PROMPT,
        "Which song for chill? Its title and its artist.",
        "Which song for chill? Its title and its artist.",
    ]
    assert len(transcript["selections"]) == 1
    assert music_video.tracks("chill")[-1].youtube_id == MUSIC_VIDEO
