"""Pairing the phone with a one-time code (#132).

The store is tested directly; the route through the phone fixture, which
serves a real ``request --serve`` on loopback with the pairing store under its
home. The phone reaches it as ``tailscale serve`` delivers it: the Host it
dialled, ``X-Forwarded-Proto: https``, and the owner's login.
"""

from __future__ import annotations

import json
import shutil
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs, urlsplit

import pytest
from request_phone import FRIEND_LOGIN, OWNER_LOGIN, TOKEN

from deadwax.acquire.processes import Result, Subprocess
from deadwax.cli import main
from deadwax.home import PAIRING
from deadwax.request import pairing, tailnet
from deadwax.request.server import PAIRING_SPENT, unpaired

if TYPE_CHECKING:
    from request_phone import Answer, Phone

FIXTURES = Path(__file__).parent / "fixtures" / "http-shortcuts"
TAILNET_HOST = "deadwax.example-tailnet.ts.net:8443"
TAILNET_BASE = f"https://{TAILNET_HOST}"
SERVED = {"Host": TAILNET_HOST, "X-Forwarded-Proto": "https"}


def now() -> datetime:
    return datetime.now(UTC)


def pair(phone: Phone, code: str, *, login: str | None = OWNER_LOGIN, **extra: str) -> Answer:
    """``GET /pair/<code>`` as a QR scan delivers it: no token, a top-level navigation."""
    return phone.call("GET", f"/pair/{code}", login=login, token=None, headers={**SERVED, **extra})


def created(phone: Phone, *, ago: timedelta = timedelta()) -> str:
    return pairing.create(phone.root / PAIRING, now=now() - ago)


def scripted(document: Any) -> Any:
    """The one scripting shortcut an import file holds."""
    categories: list[Any] = document["categories"]
    shortcuts: list[Any] = [entry for category in categories for entry in category["shortcuts"]]
    (found,) = [entry for entry in shortcuts if entry.get("executionType") == "scripting"]
    return found


def token_value(document: Any) -> Any:
    variables: list[Any] = document["variables"]
    (variable,) = [entry for entry in variables if entry["key"] == pairing.TOKEN_VARIABLE]
    return variable["value"]


# The store.


def test_a_new_code_is_consumed_once(tmp_path: Path) -> None:
    store = tmp_path / "pairing.json"
    code = pairing.create(store, now=now())

    assert pairing.consume(store, code, now=now())
    assert not pairing.consume(store, code, now=now())


def test_only_the_codes_hash_is_stored(tmp_path: Path) -> None:
    store = tmp_path / "pairing.json"
    code = pairing.create(store, now=now())

    assert code not in store.read_text()
    assert store.stat().st_mode & 0o777 == 0o600


def test_a_code_older_than_ten_minutes_is_refused_and_spent(tmp_path: Path) -> None:
    store = tmp_path / "pairing.json"
    code = pairing.create(store, now=now() - timedelta(minutes=11))

    assert not pairing.consume(store, code, now=now())
    assert not store.exists()


def test_a_code_inside_ten_minutes_still_works(tmp_path: Path) -> None:
    store = tmp_path / "pairing.json"
    code = pairing.create(store, now=now() - timedelta(minutes=9))

    assert pairing.consume(store, code, now=now())


def test_a_new_code_replaces_the_one_before(tmp_path: Path) -> None:
    store = tmp_path / "pairing.json"
    first = pairing.create(store, now=now())
    second = pairing.create(store, now=now())

    assert not pairing.consume(store, first, now=now())
    assert pairing.consume(store, second, now=now())


@pytest.mark.parametrize("code", ["", "short", "../../etc/passwd", "a" * 65, "é" * 30])
def test_a_wrong_code_is_refused_and_leaves_the_live_one(tmp_path: Path, code: str) -> None:
    store = tmp_path / "pairing.json"
    live = pairing.create(store, now=now())

    assert not pairing.consume(store, code, now=now())
    assert pairing.consume(store, live, now=now())


def test_no_store_and_an_unreadable_one_pair_nothing(tmp_path: Path) -> None:
    store = tmp_path / "pairing.json"
    code = "A" * 22
    assert not pairing.consume(store, code, now=now())

    store.write_text("not json")
    assert not pairing.consume(store, code, now=now())


def test_two_requests_at_once_cannot_both_spend_the_code(tmp_path: Path) -> None:
    store = tmp_path / "pairing.json"
    code = pairing.create(store, now=now())
    barrier = threading.Barrier(8)
    results: list[bool] = []

    def spend() -> None:
        barrier.wait()
        results.append(pairing.consume(store, code, now=now()))

    threads = [threading.Thread(target=spend) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert sorted(results) == [False] * 7 + [True]


# The import file.


def test_the_import_file_is_shaped_as_the_apps_own_export() -> None:
    exported = json.loads((FIXTURES / "shortcuts-v90.json").read_text())
    shortcut = pairing.Shortcut.load(pairing.shortcuts_dir())

    built = pairing.import_file(shortcut, base=TAILNET_BASE, token=TOKEN)

    assert built["compatibilityVersion"] >= exported["compatibilityVersion"]
    assert set(built) <= set(exported)
    assert scripted(built).keys() - scripted(exported).keys() <= {"excludeFromFileSharing"}
    assert scripted(exported)["codeOnPrepare"]


def test_the_import_file_holds_the_script_pointed_at_base_and_the_token() -> None:
    shortcut = pairing.Shortcut.load(pairing.shortcuts_dir())

    built = pairing.import_file(shortcut, base=TAILNET_BASE, token=TOKEN)

    script = scripted(built)["codeOnPrepare"]
    assert isinstance(script, str)
    assert f'const base = "{TAILNET_BASE}";' in script
    assert script.replace(f'const base = "{TAILNET_BASE}";', "") == shortcut.script.replace(
        'const base = "https://deadwax.example-tailnet.ts.net:8443";', ""
    )
    assert token_value(built) == TOKEN
    assert token_value(shortcut.template) == ""


def test_a_script_without_one_base_line_is_refused(tmp_path: Path) -> None:
    (tmp_path / pairing.SCRIPT_NAME).write_text("const where = 1;\n")
    (tmp_path / pairing.TEMPLATE_NAME).write_text("{}")

    with pytest.raises(pairing.PairingError, match="base"):
        pairing.Shortcut.load(tmp_path)


# The route.


def test_the_owner_pairs_the_phone(phone: Phone) -> None:
    code = created(phone)

    answer = pair(phone, code)

    assert answer.status == 200
    assert answer.headers["Cache-Control"] == "no-store"
    assert 'const base = "https://deadwax.example-tailnet.ts.net:8443";' in str(
        scripted(answer.body)["codeOnPrepare"]
    )
    assert token_value(answer.body) == TOKEN
    shortcut = scripted(answer.body)
    assert shortcut["name"] == "Deadwax"
    assert shortcut["description"] == "Add a song to a deadwax playlist"
    assert shortcut["id"] == "3ad5e94a-5ce0-43d7-a728-c7f2acfa5ee5"
    assert answer.body["categories"][0]["id"] == "4d13429a-7aa7-473e-8201-d656ab14c253"


def test_the_paired_shortcuts_token_opens_the_other_routes(phone: Phone) -> None:
    answer = pair(phone, created(phone))

    listed = phone.get("/playlists?q=", token=token_value(answer.body))

    assert listed.status == 200


def test_a_code_works_once(phone: Phone) -> None:
    code = created(phone)
    assert pair(phone, code).status == 200

    again = pair(phone, code)

    assert again.status == 401
    assert again.body == {"error": PAIRING_SPENT}
    assert TOKEN not in json.dumps(again.body)


def test_an_expired_code_is_refused(phone: Phone) -> None:
    code = created(phone, ago=timedelta(minutes=11))

    answer = pair(phone, code)

    assert answer.status == 401
    assert answer.body == {"error": PAIRING_SPENT}
    assert "deadwax request --pair" in PAIRING_SPENT


def test_someone_else_on_the_tailnet_cannot_pair_and_spends_the_code(phone: Phone) -> None:
    code = created(phone)

    answer = pair(phone, code, login=FRIEND_LOGIN)

    assert answer.status == 401
    assert TOKEN not in json.dumps(answer.body)
    assert pair(phone, code).status == 401


def test_a_request_naming_nobody_cannot_pair(phone: Phone) -> None:
    code = created(phone)

    answer = pair(phone, code, login=None)

    assert answer.status == 401
    assert TOKEN not in json.dumps(answer.body)


def test_a_web_page_cannot_pair_and_a_qr_scan_can(phone: Phone) -> None:
    refused = pair(phone, created(phone), Origin="https://evil.example")
    scanned = pair(phone, created(phone), **{"Sec-Fetch-Site": "none"})

    assert refused.status == 403
    assert TOKEN not in json.dumps(refused.body)
    assert scanned.status == 200


def test_pairing_takes_get_alone(phone: Phone) -> None:
    code = created(phone)

    answer = phone.call("POST", f"/pair/{code}", token=None, headers=SERVED)

    assert answer.status == 405


def test_the_other_routes_still_want_the_token(phone: Phone) -> None:
    created(phone)

    assert phone.get("/playlists?q=", token=None).status == 401


def test_the_code_never_reaches_the_log(phone: Phone, caplog: pytest.LogCaptureFixture) -> None:
    code = created(phone)

    with caplog.at_level("INFO", logger="deadwax.request.server"):
        pair(phone, code)

    assert code not in caplog.text
    assert TOKEN not in caplog.text


def test_a_post_spends_the_code_too(phone: Phone) -> None:
    code = created(phone)

    assert phone.call("POST", f"/pair/{code}", token=None, headers=SERVED).status == 405

    assert pair(phone, code).status == 401


@pytest.mark.parametrize(
    "line",
    ["GET /pair/{code} HTTP/1.1", "GET http://example.invalid/pair/{code}?x=1 HTTP/1.1"],
)
def test_no_logged_line_names_a_code(line: str) -> None:
    code = "A" * 22

    assert code not in unpaired(line.format(code=code))
    assert "/pair/…" in unpaired(line.format(code=code))


# ``deadwax request --pair`` (#146): the address, the code, the QR code.
#

TAILSCALE_FIXTURES = Path(__file__).parent / "fixtures" / "tailscale"
RECORDED_URL = "https://box.tail0000.ts.net:8443"
FAKE_QR = "█▀▀▀▀▀█ fake qr █▀▀▀▀▀█"


class Recorded:
    """A runner answering ``tailscale`` reads from the recordings, and counting them."""

    def __init__(self, serve: str | dict[str, Any] = "plain", status: str = "plain") -> None:
        self.serve = serve
        self.status = status
        self.calls: list[tuple[str, ...]] = []

    def run(self, argv: Any, *, timeout: float) -> Result:
        command = tuple(argv)
        self.calls.append(command)
        if command == tailnet.STATUS:
            text = (TAILSCALE_FIXTURES / f"status-{self.status}.json").read_text()
        elif isinstance(self.serve, dict):
            text = json.dumps(self.serve)
        else:
            text = (TAILSCALE_FIXTURES / f"serve-{self.serve}.json").read_text()
        return Result(command, 0, text, "")


def installed(_: str) -> str:
    return "/usr/bin/fake"


def missing(_: str) -> None:
    return None


def discovered(runner: Recorded, *, configured: str = "", port: int = 8790) -> str:
    return tailnet.public_url(configured, port=port, runner=runner, which=installed)


def test_the_url_is_read_from_the_recorded_status_and_serve_config() -> None:
    assert discovered(Recorded()) == RECORDED_URL


def test_the_port_is_the_one_serve_forwards_to_the_request_port() -> None:
    # The recorded 8444 forwards to 8445: made the request port, it is the one shown.
    assert discovered(Recorded(), port=8445) == "https://box.tail0000.ts.net:8444"


def test_the_public_url_wins_and_tailscale_is_never_asked() -> None:
    runner = Recorded()

    url = discovered(runner, configured="https://music.example.ts.net:9443/")

    assert url == "https://music.example.ts.net:9443"
    assert runner.calls == []


@pytest.mark.parametrize(
    "value",
    ["http://box.tail0000.ts.net:8443", "box.tail0000.ts.net", "https://box:x", "https://b/p"],
)
def test_a_public_url_that_is_not_https_and_bare_is_refused(value: str) -> None:
    with pytest.raises(tailnet.UnknownAddressError, match="REQUEST_PUBLIC_URL") as raised:
        discovered(Recorded(), configured=value)

    assert tailnet.EXPECTED_FORM in str(raised.value)


def test_a_plain_http_forward_says_to_turn_on_https_certificates() -> None:
    config = {
        "TCP": {"80": {"HTTP": True}},
        "Web": {"box.tail0000.ts.net:80": {"Handlers": {"/": {"Proxy": "http://127.0.0.1:8790"}}}},
    }

    with pytest.raises(tailnet.UnknownAddressError, match="HTTPS certificates") as raised:
        discovered(Recorded(serve=config))

    assert "admin console" in str(raised.value)


def test_a_raw_tcp_forward_alone_is_not_https() -> None:
    config = {"TCP": {"443": {"TCPForward": "127.0.0.1:8790"}}}

    with pytest.raises(tailnet.UnknownAddressError, match="without HTTPS"):
        discovered(Recorded(serve=config))


def test_nothing_served_names_the_serve_command_and_the_variable() -> None:
    with pytest.raises(tailnet.UnknownAddressError) as raised:
        discovered(Recorded(serve="none"))

    assert "tailscale serve --bg --https=8443 http://127.0.0.1:8790" in str(raised.value)
    assert "REQUEST_PUBLIC_URL" in str(raised.value)


def test_no_tailscale_cli_names_the_variable() -> None:
    runner = Recorded()

    with pytest.raises(tailnet.UnknownAddressError, match="REQUEST_PUBLIC_URL") as raised:
        tailnet.public_url("", port=8790, runner=runner, which=missing)

    assert tailnet.EXPECTED_FORM in str(raised.value)
    assert runner.calls == []


def test_no_qrencode_shows_no_qr_code() -> None:
    assert tailnet.qr_code("https://x", runner=Recorded(), which=missing) is None


class Machine(Recorded):
    """The tools ``--pair`` finds: the recorded ``tailscale``, and a fake ``qrencode``.

    Patched in as ``shutil.which`` and ``Subprocess.run`` rather than put on
    ``PATH`` as scripts: the temp directory is mounted noexec on some machines.
    The real tools on the machine are never reached.
    """

    def __init__(self, home: Path) -> None:
        super().__init__()
        self.home = home
        self.installed = {"tailscale"}

    def which(self, name: str) -> str | None:
        return f"/usr/bin/{name}" if name in self.installed else None

    def run(self, argv: Any, *, timeout: float) -> Result:
        command = tuple(argv)
        assert command[0] in self.installed
        if command[0] == tailnet.QRENCODE:
            assert command[1:3] == ("-t", "ansiutf8")
            return Result(command, 0, f"{FAKE_QR} {command[3]}\n", "")
        return super().run(command, timeout=timeout)

    def pair(self) -> int:
        return main(["request", "--pair", "--env-file", str(self.home.parent / "absent.env")])

    def live_code(self, url: str) -> None:
        """The printed URL names the code live in the home's store."""
        code = url.removeprefix(f"{RECORDED_URL}/pair/")
        assert pairing.consume(self.home / PAIRING, code, now=now())


@pytest.fixture
def machine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Machine:
    """An empty home, and the tools ``--pair`` asks, all of them fakes."""
    home = tmp_path / "home"
    home.mkdir()
    machine = Machine(home)
    monkeypatch.setenv("DEADWAX_HOME", str(home))
    monkeypatch.delenv("REQUEST_PUBLIC_URL", raising=False)
    monkeypatch.setattr(shutil, "which", machine.which)

    def run(_: Subprocess, argv: Any, *, timeout: float) -> Result:
        return machine.run(argv, timeout=timeout)

    monkeypatch.setattr(Subprocess, "run", run)
    return machine


def unwrapped(link: str) -> str:
    """The one URL an HTTP Shortcuts import link names, which the app fetches."""
    parts = urlsplit(link)
    assert f"{parts.scheme}://{parts.netloc}{parts.path}" == pairing.IMPORT_LINK
    query = parse_qs(parts.query, strict_parsing=True)
    assert list(query) == ["url"]
    (url,) = query["url"]
    return url


def test_the_import_link_wraps_the_url_encoded_whole() -> None:
    bare = f"{TAILNET_BASE}/pair/{'A' * 22}"

    link = pairing.import_link(bare)

    assert link == (
        "https://http-shortcuts.rmy.ch/import?url="
        "https%3A%2F%2Fdeadwax.example-tailnet.ts.net%3A8443%2Fpair%2F" + "A" * 22
    )
    assert unwrapped(link) == bare


def test_the_owners_qr_code_is_the_apps_import_link_and_the_bare_link_follows(
    machine: Machine, capsys: pytest.CaptureFixture[str]
) -> None:
    machine.installed.add(tailnet.QRENCODE)

    assert machine.pair() == 0

    lines = capsys.readouterr().out.splitlines()
    link = lines[1]
    assert lines[0] == f"{FAKE_QR} {link}"
    bare = unwrapped(link)
    assert bare.startswith(f"{RECORDED_URL}/pair/")
    assert lines[-1] == bare
    machine.live_code(bare)
    assert "/pair/" not in link
    assert "imports the shortcut in one step" in " ".join(lines)
    assert "delete the file, because it holds the token" in " ".join(lines)
    assert "Install qrencode" not in " ".join(lines)


def test_pair_never_prints_the_token(machine: Machine, capsys: pytest.CaptureFixture[str]) -> None:
    (machine.home.parent / "absent.env").write_text(f"REQUEST_TOKEN={TOKEN}\n")

    assert machine.pair() == 0

    assert TOKEN not in capsys.readouterr().out


def test_no_qrencode_still_prints_both_links_and_says_to_install_it(
    machine: Machine, capsys: pytest.CaptureFixture[str]
) -> None:
    assert machine.pair() == 0

    lines = capsys.readouterr().out.splitlines()
    bare = unwrapped(lines[0])
    assert lines[1] == "Install qrencode to see this link as a QR code."
    assert lines[-1] == bare
    machine.live_code(bare)


def test_no_way_to_know_the_url_refuses_and_makes_no_code(
    machine: Machine, capsys: pytest.CaptureFixture[str], caplog: pytest.LogCaptureFixture
) -> None:
    machine.installed.clear()

    assert machine.pair() != 0

    assert "REQUEST_PUBLIC_URL" in caplog.text
    assert "https://<machine>.<tailnet>.ts.net:<port>" in caplog.text
    assert capsys.readouterr().out == ""
    assert not (machine.home / PAIRING).exists()


def test_the_public_url_from_the_env_file_is_used(
    machine: Machine, capsys: pytest.CaptureFixture[str]
) -> None:
    machine.installed.clear()
    (machine.home.parent / "absent.env").write_text(
        "REQUEST_PUBLIC_URL=https://music.example.ts.net\n"
    )

    assert machine.pair() == 0

    lines = capsys.readouterr().out.splitlines()
    assert unwrapped(lines[0]).startswith("https://music.example.ts.net/pair/")
    assert lines[-1] == unwrapped(lines[0])
    assert machine.calls == []


@pytest.mark.parametrize("other", ["--serve", "--new-token"])
def test_pair_excludes_serve_and_new_token(other: str) -> None:
    with pytest.raises(SystemExit):
        main(["request", "--pair", other])
