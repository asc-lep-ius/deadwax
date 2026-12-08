"""The compose stack's network policy and the image's build context (#129).

Read from the files as text, since the project has no YAML parser and adds none
for a test: CI's compose job checks the same rules on ``docker compose config``'s
output, with every profile on. These catch the edit before it gets that far.
"""

from __future__ import annotations

import json
import re
import tomllib
from pathlib import Path
from urllib.parse import urlsplit

from deadwax import links

ROOT = Path(__file__).parents[1]
COMPOSE = (ROOT / "compose.yaml").read_text(encoding="utf-8")
DOCKERIGNORE = (ROOT / ".dockerignore").read_text(encoding="utf-8")
SERVE = json.loads((ROOT / "docker" / "serve.json").read_text(encoding="utf-8"))
#: Lines that are YAML, not the comments explaining it.
CONFIG_LINES = [line for line in COMPOSE.splitlines() if not line.lstrip().startswith("#")]


def service(name: str) -> str:
    """The block of ``compose.yaml`` that defines service ``name``."""
    found = re.search(rf"^  {name}:\n((?:    .*\n|\s*\n)*)", COMPOSE, re.MULTILINE)
    assert found, f"no service {name}"
    return found.group(1)


def test_no_service_publishes_a_port() -> None:
    assert not [line for line in CONFIG_LINES if re.match(r"\s+ports:", line)]


def test_no_service_joins_a_vpn_network() -> None:
    config = "\n".join(CONFIG_LINES).lower()
    assert "gluetun" not in config
    assert "mullvad" not in config
    assert not [line for line in CONFIG_LINES if re.match(r"\s+networks:", line)]


def test_the_sidecar_clears_its_exit_node_on_every_start() -> None:
    assert re.search(r"^\s+TS_EXTRA_ARGS: --exit-node=\s*$", service("tailscale"), re.MULTILINE)


def test_the_request_server_lives_in_the_sidecar_and_reads_its_socket_read_only() -> None:
    request = service("request")
    assert "network_mode: service:tailscale" in request
    assert "tailscale-socket:/var/run/tailscale:ro" in request
    assert "TS_SOCKET: /var/run/tailscale/tailscaled.sock" in service("tailscale")


def test_the_request_server_mounts_the_inbox_and_nothing_else_of_the_books() -> None:
    """#295: a book shared from the phone lands in narrate's inbox, and nowhere else."""
    request = [line for line in service("request").splitlines() if not line.strip().startswith("#")]
    books = [line for line in request if "/data/books" in line or "BOOKS_PATH" in line]
    assert [line.strip() for line in books] == [
        "- ${BOOKS_PATH:-./data/books}/inbox:/data/books/inbox",
        "DEADWAX_AUDIOBOOK_INBOX: /data/books/inbox",
    ]
    # A service's environment replaces the anchor's: the home and the zone are repeated.
    assert "      DEADWAX_HOME: /data/home" in request
    assert "      TZ: ${TZ:-UTC}" in request


def test_the_sidecar_serves_navidrome_and_the_request_loopback_and_never_funnels() -> None:
    proxies = {
        address.rsplit(":", 1)[1]: handler["Handlers"]["/"]["Proxy"]
        for address, handler in SERVE["Web"].items()
    }
    assert proxies == {"443": "http://navidrome:4533", "8443": "http://127.0.0.1:8790"}
    assert "AllowFunnel" not in SERVE


def test_deadwax_services_run_read_only_as_the_owner() -> None:
    shared = COMPOSE.split("x-deadwax: &deadwax\n", 1)[1].split("\nx-books", 1)[0]
    assert "read_only: true" in shared
    assert 'user: "${PUID:-1000}:${PGID:-1000}"' in shared
    assert 'user: "${PUID:-1000}:${PGID:-1000}"' in service("navidrome")


def test_navidrome_never_imports_the_rendered_playlists() -> None:
    assert 'ND_AUTOIMPORTPLAYLISTS: "false"' in service("navidrome")


def test_the_build_context_is_an_allowlist_without_data() -> None:
    lines = [line for line in DOCKERIGNORE.splitlines() if line and not line.startswith("#")]
    assert lines[0] == "*"
    allowed = {line[1:].rstrip("/") for line in lines if line.startswith("!")}
    assert not {"secrets", "cookies", "manifests", "cache", "exports", "data"} & allowed


def test_the_env_template_names_the_capability_the_sidecar_forwards() -> None:
    template = (ROOT / "secrets" / ".env.example").read_text(encoding="utf-8")
    named = re.search(r"^REQUEST_OWNER_CAPABILITY=(.*)$", template, re.MULTILINE)
    assert named
    handler = SERVE["Web"]["${TS_CERT_DOMAIN}:8443"]["Handlers"]["/"]
    assert handler["AcceptAppCaps"] == [named.group(1)] == ["example.com/cap/deadwax-request"]


def test_the_radio_service_runs_the_watch_with_what_sync_has() -> None:
    radio = service("radio")
    assert 'command: ["deadwax", "radio", "--watch"]' in radio
    assert "profiles: [radio]" in radio
    assert "<<: *deadwax" in radio
    assert "${DEADWAX_HOME_PATH:-./data/home}:/data/home" in radio
    assert "${MUSIC_PATH:-./data/music}:/data/music:ro" in radio


def test_every_deadwax_service_keeps_its_clock_in_the_zone_compose_reads() -> None:
    """#263: a build by hand through sync is dated as the radio watch dates it."""
    shared = COMPOSE.split("x-deadwax: &deadwax\n", 1)[1].split("\nx-books", 1)[0]
    books = COMPOSE.split("x-books: &books\n", 1)[1].split("\nservices:", 1)[0]
    for block in (shared, books):
        assert re.search(r"^    TZ: \$\{TZ:-UTC\}$", block, re.MULTILINE)


def test_a_new_install_runs_radio_and_is_asked_for_its_zone() -> None:
    template = (ROOT / ".env.example").read_text(encoding="utf-8")
    profiles = re.search(r"^COMPOSE_PROFILES=(.*)$", template, re.MULTILINE)
    assert profiles
    assert "radio" in profiles.group(1).split(",")
    assert re.search(r"^TZ=\S+$", template, re.MULTILINE)


def _prose(name: str) -> str:
    text = (ROOT / name).read_text(encoding="utf-8")
    return " ".join(re.sub(r"(?m)^#", " ", text).split()).lower()


def test_the_setup_guide_says_which_auth_key_to_make_and_how_to_replace_it() -> None:
    """#289's advice, kept in the setup guide alone, read as unwrapped prose."""
    prose = _prose("docs/setup.md")
    for said in (
        "give the key a tag the phone may reach",
        "cannot suggest your login",
        "(phone/index.md#identity)",
        "docker compose rm -sf tailscale",
        "delete the old node in the",
        "put the new key",
        "deadwax-1",
    ):
        assert said.lower() in prose, said


def test_the_quickstart_leaves_the_key_edge_cases_to_the_setup_guide() -> None:
    """The owner, 2026-12-06: a first read walks the common path and links the rest."""
    for name in ("README.md", ".env.example"):
        prose = _prose(name)
        assert links.SETUP in prose, name
        for edge in ("deadwax-1", "docker compose rm -sf tailscale", "delete the old node"):
            assert edge not in prose, (name, edge)


def test_the_phone_page_says_who_sets_the_tagged_phones_capability() -> None:
    """#286, #292: init asks the login, then the capability, and makes the token."""
    page = (ROOT / "docs/phone/index.md").read_text(encoding="utf-8")
    prose = " ".join(page.split())
    assert not re.search(r"`init` sets both", prose)
    for said in (
        "`init` asks for the owner's login, then a tagged phone's capability, and makes the token",
        "leave the login empty, and give the capability where it asks",
        "only if your name is not `example.com/cap/deadwax-request`",
        "local change to a tracked file",
        "the server accepts the login, then the capability",
        "[answers file](../setup.md#answers)",
    ):
        assert said in prose, said
    assert "never asks for it" not in prose
    assert "set the capability yourself" not in prose


def test_every_deadwax_service_runs_this_versions_published_image_or_builds_it() -> None:
    """compose.yaml names the release's own GHCR tags, the ones release.yml's
    images job pushes for each target, and keeps a build to fall back on."""
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    version = pyproject["project"]["version"]
    owner = (urlsplit(links.DOCS_URL).hostname or "").removesuffix(".github.io")
    named = re.findall(r"^\s+image: (ghcr\.io/[^\s]+)$", "\n".join(CONFIG_LINES), re.MULTILINE)

    assert sorted(named) == sorted(
        f"ghcr.io/{owner}/deadwax:{version}{suffix}" for suffix in ("", "-books", "-books-cuda")
    )
    assert not re.search(r"^\s+image: deadwax:", "\n".join(CONFIG_LINES), re.MULTILINE)
    for target in ("base", "books", "books-cuda"):
        assert f"target: {target}" in COMPOSE
