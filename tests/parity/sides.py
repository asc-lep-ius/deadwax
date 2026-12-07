"""The two sides a parity case runs against, and the client it drives them with."""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Protocol

from fake_navidrome import GUEST, GUEST_PASSWORD, OWNER, PASSWORD, URL, FakeNavidrome
from throwaway_navidrome import ARTIST, SONGS, ThrowawayNavidrome

from deadwax.snapshot.jsonread import read_object
from deadwax.sync.subsonic import Credentials, Http, ScanStatus, Subsonic

if TYPE_CHECKING:
    from deadwax.snapshot.jsonread import JsonObject

#: The audiobook library's id on both sides: the second library made.
AUDIOBOOKS = "2"

PASSWORDS = {OWNER: PASSWORD, GUEST: GUEST_PASSWORD}

#: How long a case waits for a scan to end before calling the server stuck.
SCAN_SECONDS = 60.0


class ParityClient(Subsonic):
    """:class:`Subsonic`, and the calls only a case makes: what a player and an owner do."""

    def scrobble(self, song_id: str, *, submission: bool = True, at_ms: int | None = None) -> None:
        fields = [("id", song_id), ("submission", "true" if submission else "false")]
        if at_ms is not None:
            fields.append(("time", str(at_ms)))
        self._call("scrobble", fields)

    def start_full_scan(self) -> JsonObject:
        return read_object(self._call("startScan", [("fullScan", "true")]), "scanStatus")

    def raw(self, method: str) -> JsonObject:
        """``method``'s answer as the server sent it, for a field the client reads past."""
        return self._call(method)

    def raw_scan_status(self) -> JsonObject:
        return read_object(self._call("getScanStatus"), "scanStatus")


class Backend(Protocol):
    name: str

    def client(self, user: str = OWNER) -> ParityClient: ...

    def place(self, folder: str, title: str) -> None:
        """A part written into ``folder`` of the audiobook library, not yet scanned."""
        ...

    def hold_next_scan(self) -> None:
        """Make the next scan last until :meth:`release_scan`, or long enough to ask during."""
        ...

    def release_scan(self) -> None: ...


def made_up_fake() -> FakeNavidrome:
    """The fake, holding the made-up songs the throwaway server holds as well."""
    server = FakeNavidrome()
    for title, isrc in SONGS:
        server.add_song(isrc, title, ARTIST)
    return server


@dataclass
class FakeSide:
    server: FakeNavidrome = field(default_factory=made_up_fake)
    name: str = "fake"

    def client(self, user: str = OWNER) -> ParityClient:
        return ParityClient(Credentials(URL, user, PASSWORDS[user]), self.server)

    def place(self, folder: str, title: str) -> None:
        self.server.place(f"{AUDIOBOOKS}:{folder}", title)

    def hold_next_scan(self) -> None:
        self.server.holds_scans = True

    def release_scan(self) -> None:
        self.server.holds_scans = False
        self.server.scanning = False


@dataclass
class RealSide:
    server: ThrowawayNavidrome
    http: Http
    name: str = "navidrome"

    def client(self, user: str = OWNER) -> ParityClient:
        return ParityClient(Credentials(self.server.url, user, PASSWORDS[user]), self.http)

    def place(self, folder: str, title: str) -> None:
        self.server.place(folder, title)

    def hold_next_scan(self) -> None:
        """Nothing to do: the filler makes a full scan last about a second."""

    def release_scan(self) -> None:
        """Nothing to do: the scan ends on its own."""


def idle(client: ParityClient) -> ScanStatus:
    """The scan status once no scan is running."""
    deadline = time.monotonic() + SCAN_SECONDS
    while (status := client.scan_status()).scanning:
        if time.monotonic() > deadline:
            raise AssertionError(f"still scanning after {SCAN_SECONDS:g}s")
        time.sleep(0.1)
    return status
