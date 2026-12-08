"""A book shared from the phone into narrate's inbox: ``POST /upload`` (#295, #296).

The acceptance scenarios run against a server of the phone's own on loopback;
the name, type and staging checks run on :mod:`deadwax.request.upload` alone.
"""

from __future__ import annotations

import http.client
import io
import json
import logging
import os
import re
import socket
import struct
import time
import zipfile
from datetime import UTC, datetime, timedelta
from http import HTTPStatus
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from conftest import TEST_CONTACT
from epub_builder import Book, Chapter, paragraphs
from request_phone import FRIEND_LOGIN, OWNER_LOGIN, TOKEN, TOKEN_LINE

from deadwax.cli import main
from deadwax.command import EXIT_FAILURE, EXIT_OK
from deadwax.narrate import dropped
from deadwax.request import server as server_module
from deadwax.request import upload
from deadwax.request.server import AUTHORIZATION_HEADER, LOGIN_HEADER, App, Asked, Server
from deadwax.request.upload import (
    DEFAULT_MAX_BYTES,
    FILENAME_HEADER,
    NAME_BYTES,
    UploadRefused,
)

if TYPE_CHECKING:
    from collections.abc import Iterator

    from request_phone import Phone

STAMPED = re.compile(r"[0-9]{8}T[0-9]{6}Z-(.+)")
MOMENT = datetime(2026, 12, 6, 10, 15, 0, tzinfo=UTC)

#: A cap small enough that no test writes gigabytes to pass it.
SMALL_CAP = 1000


@pytest.fixture
def some_book(tmp_path: Path) -> bytes:
    book = Book(chapters=[Chapter("ch1", paragraphs("one", 3))], title="Some Book")
    return book.write(tmp_path / "Some Book.epub").read_bytes()


def _stamped(name: str) -> str:
    found = STAMPED.fullmatch(name)
    assert found, f"{name} is not stamped"
    return found.group(1)


# --- The acceptance scenarios ------------------------------------------------------


def test_the_owner_shares_an_epub(phone: Phone, some_book: bytes) -> None:
    commits = phone.commits()

    answer = phone.share("Some Book.epub", some_book)

    assert answer.status == 201
    queued = answer.body["queued"]
    assert isinstance(queued, str)
    assert _stamped(queued) == "Some Book.epub"
    assert phone.queued() == {queued: some_book}
    assert phone.commits() == commits


@pytest.mark.parametrize(
    ("login", "token", "headers", "status"),
    [
        (FRIEND_LOGIN, TOKEN, {}, 403),
        (None, TOKEN, {}, 403),
        (OWNER_LOGIN, None, {}, 401),
        (OWNER_LOGIN, "x" * 43, {}, 401),
        (OWNER_LOGIN, TOKEN, {"Origin": "https://evil.example"}, 403),
        (OWNER_LOGIN, TOKEN, {"Sec-Fetch-Site": "cross-site"}, 403),
    ],
    ids=["a friend", "nobody", "no token", "a wrong token", "a page", "a cross-site fetch"],
)
def test_anyone_but_the_owners_shortcut_is_refused_as_an_add_is(
    phone: Phone,
    some_book: bytes,
    login: str | None,
    token: str | None,
    headers: dict[str, str],
    status: int,
) -> None:
    shared = phone.share("Some Book.epub", some_book, login=login, token=token, headers=headers)
    added = phone.call("POST", "/add", login=login, token=token, body=b"{}", headers=headers)

    assert shared.status == status
    assert shared.body == added.body
    assert phone.queued() == {}


def test_an_upload_naming_no_file_is_refused(phone: Phone, some_book: bytes) -> None:
    answer = phone.share(None, some_book)

    assert answer.status == 400
    assert FILENAME_HEADER in answer.body["error"]
    assert phone.queued() == {}


def test_a_crafted_name_stays_in_the_inbox(phone: Phone, some_book: bytes) -> None:
    answer = phone.share("../../etc/passwd.epub", some_book)

    assert answer.status == 201
    (name,) = phone.queued()
    assert _stamped(name) == "passwd.epub"
    assert phone.inbox is not None
    assert (phone.inbox / name).resolve().parent == phone.inbox.resolve()


#: A JPEG's first bytes, as a phone camera writes them: SOI, then an Exif APP1 segment.
JPEG = b"\xff\xd8\xff\xe1\x00\x18Exif\x00\x00" + b"\x00" * 2000

AUDIO_FIXTURES = Path(__file__).parent / "fixtures" / "audio"


def _mobi(*, kf8: bool = False) -> bytes:
    """A 68-byte Palm database header as Calibre writes one: the name, then BOOKMOBI at 60.

    A KF8 book (``.azw3``) carries the same type and creator; only its later
    records differ, which the check never reads.
    """
    name = (b"Some_Book" if not kf8 else b"Some_KF8_Book").ljust(32, b"\x00")
    return name + b"\x00" * 28 + b"BOOKMOBI" + struct.pack(">II", 0, 1)


def _zip(member: str, content: bytes = b"<x/>") -> bytes:
    """A zip as a DOCX or ODT is one, built in the test: no real document."""
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as archive:
        archive.writestr(member, content)
    return data.getvalue()


@pytest.mark.parametrize("chunked", [False, True], ids=["with a length", "chunked"])
def test_a_photo_named_as_an_epub_is_refused_and_nothing_is_written(
    phone: Phone, chunked: bool
) -> None:
    """Scenario 1: the refusal is the phone's toast, so it names what the file should be."""
    if chunked:
        headers = {FILENAME_HEADER: "book.epub", "Transfer-Encoding": "chunked"}
        status, error = _raw(phone, headers, _chunks(JPEG))
    else:
        answer = phone.share("book.epub", JPEG)
        status, error = answer.status, answer.body["error"]

    assert status == 415
    assert error == (
        "book.epub is not an EPUB: its first bytes are another kind of file; nothing was queued"
    )
    assert phone.inbox is not None
    assert list(phone.inbox.iterdir()) == []


@pytest.mark.parametrize("chunked", [False, True], ids=["with a length", "chunked"])
def test_a_mobi_header_posted_as_an_azw3_is_accepted(phone: Phone, chunked: bool) -> None:
    """Scenario 2: BOOKMOBI at offset 60, as a KF8 book carries it too."""
    data = _mobi(kf8=True) + b"\x00" * 200
    if chunked:
        headers = {FILENAME_HEADER: "book.azw3", "Transfer-Encoding": "chunked"}
        with _connect(phone) as connection:
            connection.sendall(_head(phone, headers) + _chunks(data, 10))
            assert connection.recv(65536).startswith(b"HTTP/1.0 201")
    else:
        assert phone.share("book.azw3", data).status == 201

    assert list(phone.queued().values()) == [data]


@pytest.mark.parametrize("upload_max", [16 * 1000**2])
def test_a_large_photo_is_refused_from_its_first_bytes_and_the_phone_hears_it(
    phone: Phone,
) -> None:
    """The refusal comes before the rest is read; the phone still reads it whole."""
    declared = 8 * 1000**2
    headers = {FILENAME_HEADER: "book.pdf", "Content-Length": str(declared)}

    with _connect(phone) as connection:
        connection.sendall(_head(phone, headers) + JPEG)
        for _ in range((declared - len(JPEG)) // upload.CHUNK_BYTES):
            connection.sendall(b"x" * upload.CHUNK_BYTES)
        status, error = _answer(connection)

    assert status == 415
    assert "book.pdf is not a PDF" in error
    assert phone.queued() == {}


# --- The body ------------------------------------------------------------------


def _head(phone: Phone, headers: dict[str, str]) -> bytes:
    host, port = phone.server.server_address[:2]
    lines = [
        "POST /upload HTTP/1.1",
        f"Host: {host}:{port}",
        f"{LOGIN_HEADER}: {OWNER_LOGIN}",
        f"{AUTHORIZATION_HEADER}: Bearer {TOKEN}",
        *(f"{name}: {value}" for name, value in headers.items()),
    ]
    return ("\r\n".join(lines) + "\r\n\r\n").encode()


def _connect(phone: Phone) -> socket.socket:
    host, port = phone.server.server_address[:2]
    return socket.create_connection((str(host), port), timeout=10)


def _answer(connection: socket.socket) -> tuple[int, str]:
    """The answer, read to the end of the connection, which the server closes."""
    received = b""
    while chunk := connection.recv(65536):
        received += chunk
    head, _, payload = received.partition(b"\r\n\r\n")
    return int(head.split()[1]), json.loads(payload)["error"]


def _raw(phone: Phone, headers: dict[str, str], body: bytes = b"") -> tuple[int, str]:
    """A POST written by hand, the socket's sending half closed after ``body``."""
    with _connect(phone) as connection:
        connection.sendall(_head(phone, headers) + body)
        connection.shutdown(socket.SHUT_WR)
        return _answer(connection)


def _chunks(data: bytes, size: int = 100) -> bytes:
    """``data`` framed as a chunked body, terminator included."""
    framed = b"".join(
        b"%x\r\n%s\r\n" % (len(data[at : at + size]), data[at : at + size])
        for at in range(0, len(data), size)
    )
    return framed + b"0\r\n\r\n"


#: A text format: any bytes but a NUL pass its signature check, so a test of the framing
#: can send what it likes.
CHUNKED = {FILENAME_HEADER: "notes.txt", "Transfer-Encoding": "chunked"}


@pytest.mark.parametrize(
    ("length", "status"),
    [(DEFAULT_MAX_BYTES + 1, 413), (0, 400)],
    ids=["over the ceiling", "empty"],
)
def test_a_declared_length_out_of_bounds_is_refused_before_any_read(
    phone: Phone, length: int, status: int
) -> None:
    """No body is sent at all: the answer comes from the headers alone."""
    headers = {FILENAME_HEADER: "Some%20Book.epub", "Content-Length": str(length)}

    assert _raw(phone, headers)[0] == status
    assert phone.queued() == {}


def test_a_body_cut_off_short_of_its_length_is_never_queued(phone: Phone, some_book: bytes) -> None:
    """A truncated book would be narrated as one that stops early."""
    headers = {FILENAME_HEADER: "notes.txt", "Content-Length": str(len(some_book))}

    status, error = _raw(phone, headers, some_book[:-1])

    assert status == 400
    assert f"{len(some_book) - 1} of {len(some_book)} bytes" in error
    assert phone.queued() == {}


def test_a_chunked_upload_is_accepted_like_a_content_length_one(
    phone: Phone, some_book: bytes
) -> None:
    """Scenario 1: http.client sends an iterable body chunked, as a share sheet may."""
    host, port = phone.server.server_address[:2]
    connection = http.client.HTTPConnection(str(host), port, timeout=10)
    headers = {
        LOGIN_HEADER: OWNER_LOGIN,
        AUTHORIZATION_HEADER: f"Bearer {TOKEN}",
        FILENAME_HEADER: "Some%20Book.epub",
    }
    pieces = [some_book[at : at + 1000] for at in range(0, len(some_book), 1000)]
    try:
        connection.request("POST", "/upload", body=iter(pieces), headers=headers)
        response = connection.getresponse()
        status, answer = response.status, json.loads(response.read())
    finally:
        connection.close()

    assert status == 201
    assert phone.queued() == {answer["queued"]: some_book}
    assert _stamped(answer["queued"]) == "Some Book.epub"


def test_a_chunked_body_with_extensions_and_trailers_is_read(phone: Phone) -> None:
    body = b"3;name=value\r\nabc\r\n2\r\nde\r\n0\r\nX-Checksum: 1\r\n\r\n"
    with _connect(phone) as connection:
        connection.sendall(_head(phone, CHUNKED) + body)
        received = connection.recv(65536)

    assert received.startswith(b"HTTP/1.0 201")
    assert list(phone.queued().values()) == [b"abcde"]


def test_both_framings_at_once_are_refused(phone: Phone, some_book: bytes) -> None:
    headers = {**CHUNKED, "Content-Length": str(len(some_book))}

    status, error = _raw(phone, headers, _chunks(some_book))

    assert status == 400
    assert "one or the other" in error
    assert phone.queued() == {}


@pytest.mark.parametrize(
    ("body", "said"),
    [
        (b"zz\r\nab\r\n0\r\n\r\n", "not a hex number"),
        (b"-1\r\n", "not a hex number"),
        (b"\r\n", "not a hex number"),
        (b"1" * 2000 + b"\r\n", "longer than"),
        (b"a\r\nabc", "in a chunk, after 3 bytes"),
        (b"3\r\nabcdef\r\n0\r\n\r\n", "ran on past the size it declared"),
        # A whole chunk and no terminator: the book's tail never came.
        (b"3\r\nabc\r\n", "before its last chunk"),
        (b"3\r\nabc\r\n0\r\n" + b"X: y\r\n" * 40, "trailer never ends"),
        (b"0\r\n\r\n", "empty"),
    ],
    ids=[
        "not hex",
        "negative",
        "no size",
        "an over-long size line",
        "a chunk cut short",
        "a chunk running on",
        "no terminator",
        "endless trailers",
        "empty",
    ],
)
def test_a_malformed_chunked_body_is_refused_and_leaves_nothing(
    phone: Phone, body: bytes, said: str
) -> None:
    status, error = _raw(phone, CHUNKED, body)

    assert status == 400
    assert said in error
    assert phone.queued() == {}


@pytest.mark.parametrize("upload_max", [SMALL_CAP])
def test_the_cap_is_counted_as_a_chunked_body_arrives(phone: Phone) -> None:
    status, error = _raw(phone, CHUNKED, _chunks(b"x" * (SMALL_CAP + 1)))

    assert status == 413
    assert "1 KB" in error
    assert "REQUEST_UPLOAD_MAX_BYTES" in error
    assert phone.queued() == {}


@pytest.mark.parametrize("upload_max", [SMALL_CAP])
def test_a_chunked_body_at_the_cap_is_taken(phone: Phone) -> None:
    with _connect(phone) as connection:
        connection.sendall(_head(phone, CHUNKED) + _chunks(b"x" * SMALL_CAP))
        assert connection.recv(65536).startswith(b"HTTP/1.0 201")

    assert list(phone.queued().values()) == [b"x" * SMALL_CAP]


@pytest.mark.parametrize("upload_max", [SMALL_CAP])
def test_a_declared_length_over_the_cap_is_refused_unread_and_the_connection_closed(
    phone: Phone,
) -> None:
    """The phone is still sending when the answer comes; it reads it whole, not a reset.

    The body is larger than any socket buffer, so a server that closed with it
    unread would reset the connection under the phone's send or its read.
    """
    declared = 8 * 1000**2
    headers = {FILENAME_HEADER: "film.m4b", "Content-Length": str(declared)}

    with _connect(phone) as connection:
        connection.sendall(_head(phone, headers))
        for _ in range(declared // upload.CHUNK_BYTES):
            connection.sendall(b"x" * upload.CHUNK_BYTES)
        status, error = _answer(connection)

    assert status == 413
    assert "the file is 8 MB, more than the 1 KB this server takes" in error
    assert "REQUEST_UPLOAD_MAX_BYTES" in error
    assert phone.queued() == {}


def test_a_declared_three_gigabytes_are_refused_before_a_byte_is_sent(phone: Phone) -> None:
    """Scenario 2, at the default cap: the answer comes from the headers alone."""
    headers = {FILENAME_HEADER: "film.m4b", "Content-Length": str(3 * 1000**3)}

    with _connect(phone) as connection:
        connection.sendall(_head(phone, headers))
        status, error = _answer(connection)

    assert status == 413
    assert "the file is 3 GB, more than the 2 GB this server takes" in error
    assert phone.queued() == {}


@pytest.mark.parametrize("chunked", [False, True], ids=["with a length", "chunked"])
def test_an_upload_the_phone_stops_sending_leaves_nothing(
    phone: Phone, some_book: bytes, monkeypatch: pytest.MonkeyPatch, chunked: bool
) -> None:
    """The connection stays open and goes quiet halfway: the timeout ends it."""
    monkeypatch.setattr(server_module.Handler, "timeout", 0.5)
    half = some_book[: len(some_book) // 2]
    if chunked:
        headers, sent = CHUNKED, _chunks(half).removesuffix(b"0\r\n\r\n")
    else:
        headers = {FILENAME_HEADER: "Some%20Book.epub", "Content-Length": str(len(some_book))}
        sent = half

    with _connect(phone) as connection:
        connection.sendall(_head(phone, headers) + sent)
        status, error = _answer(connection)

    assert status == 400
    assert "the upload stopped" in error
    assert phone.queued() == {}


def test_an_upload_reset_halfway_leaves_nothing(
    phone: Phone, some_book: bytes, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    headers = {FILENAME_HEADER: "Some%20Book.epub", "Content-Length": str(len(some_book))}

    with _connect(phone) as connection:
        connection.sendall(_head(phone, headers) + some_book[: len(some_book) // 2])
        # Linger on, for no time: close() sends a reset rather than an end.
        connection.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
    deadline = time.monotonic() + 10
    while "POST /upload" not in caplog.text and time.monotonic() < deadline:
        time.sleep(0.02)

    assert "POST /upload 400" in caplog.text
    assert phone.queued() == {}


@pytest.mark.parametrize("route", ["/add", "/import"])
def test_the_song_routes_keep_their_cap(phone: Phone, route: str) -> None:
    body = b"{" + b" " * server_module.MAX_BODY_BYTES + b"}"

    answer = phone.call("POST", route, body=body, headers={"Content-Type": "application/json"})

    assert answer.status == 413


@pytest.mark.parametrize("route", ["/add", "/import"])
def test_the_song_routes_still_refuse_a_chunked_body(phone: Phone, route: str) -> None:
    host, port = phone.server.server_address[:2]
    connection = http.client.HTTPConnection(str(host), port, timeout=10)
    headers = {
        LOGIN_HEADER: OWNER_LOGIN,
        AUTHORIZATION_HEADER: f"Bearer {TOKEN}",
        "Content-Type": "application/json",
    }
    try:
        connection.request("POST", route, body=iter([b"{}"]), headers=headers)
        status = connection.getresponse().status
    finally:
        connection.close()

    assert status == 411


def test_an_upload_is_posted(phone: Phone) -> None:
    assert phone.call("GET", "/upload").status == 405


# --- The name ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("header", "kept"),
    [
        ("Some%20Book.epub", "Some Book.epub"),
        ("%C3%9Cber%20B%C3%BCcher.pdf", "Über Bücher.pdf"),
        # Raw UTF-8 as http.server decodes it, as latin-1, reads the same.
        ("Über.txt".encode().decode("latin-1"), "Über.txt"),
        ("..%2F..%2Fetc%2Fpasswd.epub", "passwd.epub"),
        ("C:%5Cbooks%5Cnovel.mobi", "novel.mobi"),
        ("a%00b%1Fc%7F.md", "abc.md"),
        ("Cafe%CC%81.epub", "Café.epub"),
        ("LOUD.EPUB", "LOUD.EPUB"),
        ("Author - Title.m4b", "Author - Title.m4b"),
    ],
)
def test_the_name_is_a_clean_base_name(header: str, kept: str) -> None:
    assert upload.file_name(header) == kept


def test_a_long_name_is_cut_without_splitting_a_character_or_losing_its_type() -> None:
    long = "a" + "é" * 200 + ".epub"

    kept = upload.file_name(long.encode().decode("latin-1"))

    assert len(kept.encode()) <= NAME_BYTES
    assert kept.endswith(".epub")
    assert kept.startswith("aé")
    assert set(kept.removesuffix(".epub")) <= {"a", "é"}


@pytest.mark.parametrize(
    ("header", "status"),
    [
        (None, HTTPStatus.BAD_REQUEST),
        ("%FF%FE.epub", HTTPStatus.BAD_REQUEST),
        ("holiday.jpg", HTTPStatus.UNSUPPORTED_MEDIA_TYPE),
        ("README", HTTPStatus.UNSUPPORTED_MEDIA_TYPE),
        ("..", HTTPStatus.UNSUPPORTED_MEDIA_TYPE),
        ("book.epub%2F", HTTPStatus.UNSUPPORTED_MEDIA_TYPE),
    ],
)
def test_a_name_that_is_not_a_book_is_refused(header: str | None, status: HTTPStatus) -> None:
    with pytest.raises(UploadRefused) as refused:
        upload.file_name(header)

    assert refused.value.status == status


def test_a_refused_type_names_every_type_narrate_takes() -> None:
    with pytest.raises(UploadRefused) as refused:
        upload.file_name("holiday.jpg")

    for format_ in ("epub", "pdf", "txt", "m4b", "flac"):
        assert f".{format_}" in str(refused.value)


def test_a_bad_name_says_what_to_change_in_the_shortcut() -> None:
    with pytest.raises(UploadRefused) as refused:
        upload.file_name("%FF.epub")

    assert "percent-encode the file name" in str(refused.value)
    assert "docs/phone/shortcut.md" in str(refused.value)


@pytest.mark.parametrize(
    ("content_length", "transfer_encoding", "status"),
    [
        ("10", "chunked", HTTPStatus.BAD_REQUEST),
        (None, "gzip, chunked", HTTPStatus.NOT_IMPLEMENTED),
        (None, None, HTTPStatus.LENGTH_REQUIRED),
        ("many", None, HTTPStatus.BAD_REQUEST),
        ("-1", None, HTTPStatus.BAD_REQUEST),
        ("0", None, HTTPStatus.BAD_REQUEST),
        (str(SMALL_CAP + 1), None, HTTPStatus.REQUEST_ENTITY_TOO_LARGE),
    ],
)
def test_a_framing_this_route_does_not_read_is_refused(
    content_length: str | None, transfer_encoding: str | None, status: HTTPStatus
) -> None:
    with pytest.raises(UploadRefused) as refused:
        upload.declared_length(content_length, transfer_encoding, SMALL_CAP)

    assert refused.value.status == status


def test_the_cap_itself_is_read() -> None:
    assert upload.declared_length(str(SMALL_CAP), None, SMALL_CAP) == SMALL_CAP


@pytest.mark.parametrize("encoding", ["chunked", "Chunked "])
def test_a_chunked_body_has_no_declared_length(encoding: str) -> None:
    assert upload.declared_length(None, encoding, SMALL_CAP) is None


@pytest.mark.parametrize(
    ("value", "size"),
    [
        ("2000000000", 2 * 1000**3),
        ("2GB", 2 * 1000**3),
        ("2 gb", 2 * 1000**3),
        ("2G", 2 * 1000**3),
        ("1.5 GiB", 3 * 1024**3 // 2),
        ("500MB", 500 * 1000**2),
        ("64 KiB", 64 * 1024),
        ("1TB", 1000**4),
        ("10 b", 10),
    ],
)
def test_a_size_is_read_with_or_without_a_unit(value: str, size: int) -> None:
    assert upload.parse_size(value) == size


@pytest.mark.parametrize("value", ["two gigs", "2 PB", "0", "-1GB", "2GB extra", "0.0001 KB", ""])
def test_what_is_not_a_size_is_not_read_as_one(value: str) -> None:
    assert upload.parse_size(value) is None


@pytest.mark.parametrize(
    ("size", "said"),
    [(2 * 1000**3, "2 GB"), (1500, "1.5 KB"), (999, "999 bytes"), (3 * 1024**3, "3.2 GB")],
)
def test_a_size_is_said_in_units_a_person_reads(size: int, said: str) -> None:
    assert upload.shown(size) == said


# --- The write -----------------------------------------------------------------


def test_a_book_is_stored_whole_under_its_stamp(tmp_path: Path) -> None:
    data = b"x" * (upload.CHUNK_BYTES * 2 + 7)

    stored = upload.store(tmp_path, "a.txt", _fixed(data), MOMENT)

    assert stored == "20261206T101500Z-a.txt"
    assert {path.name: path.read_bytes() for path in tmp_path.iterdir()} == {stored: data}


def test_a_name_already_in_the_inbox_is_never_replaced(tmp_path: Path) -> None:
    (tmp_path / "20261206T101500Z-a.txt").write_bytes(b"first")

    with pytest.raises(UploadRefused) as refused:
        upload.store(tmp_path, "a.txt", _fixed(b"second"), MOMENT)

    assert refused.value.status == HTTPStatus.CONFLICT
    assert {path.name: path.read_bytes() for path in tmp_path.iterdir()} == {
        "20261206T101500Z-a.txt": b"first"
    }


def test_an_upload_already_staging_is_left_alone(tmp_path: Path) -> None:
    staged = tmp_path / ".20261206T101500Z-a.txt.part"
    staged.write_bytes(b"half")

    with pytest.raises(UploadRefused) as refused:
        upload.store(tmp_path, "a.txt", _fixed(b"other"), MOMENT)

    assert refused.value.status == HTTPStatus.CONFLICT
    assert [path.name for path in tmp_path.iterdir()] == [staged.name]
    assert staged.read_bytes() == b"half"


def test_a_short_body_leaves_nothing_behind(tmp_path: Path) -> None:
    with pytest.raises(UploadRefused):
        upload.store(tmp_path, "a.txt", upload.body(io.BytesIO(b"abc"), 4, SMALL_CAP), MOMENT)

    assert list(tmp_path.iterdir()) == []


def test_a_chunked_body_is_stored_whole(tmp_path: Path) -> None:
    data = bytes(range(1, 256)) * 10
    chunks = upload.body(io.BytesIO(_chunks(data, 333)), None, len(data))

    stored = upload.store(tmp_path, "a.txt", chunks, MOMENT)

    assert (tmp_path / stored).read_bytes() == data


def test_a_chunked_body_over_the_cap_leaves_nothing_behind(tmp_path: Path) -> None:
    chunks = upload.body(io.BytesIO(_chunks(b"x" * 500, 100)), None, 250)

    with pytest.raises(UploadRefused) as refused:
        upload.store(tmp_path, "a.txt", chunks, MOMENT)

    assert refused.value.status == HTTPStatus.REQUEST_ENTITY_TOO_LARGE
    assert list(tmp_path.iterdir()) == []


class _Breaks(io.BytesIO):
    def __init__(self, data: bytes, error: OSError) -> None:
        super().__init__(data)
        self._error = error

    def read(self, size: int | None = -1, /) -> bytes:
        found = super().read(size)
        if not found:
            raise self._error
        return found

    def readline(self, size: int | None = -1, /) -> bytes:
        found = super().readline(size)
        if not found:
            raise self._error
        return found


@pytest.mark.parametrize("error", [TimeoutError("timed out"), ConnectionResetError("reset")])
@pytest.mark.parametrize("chunked", [False, True], ids=["with a length", "chunked"])
def test_a_timeout_or_a_reset_leaves_nothing_behind(
    tmp_path: Path, error: OSError, chunked: bool
) -> None:
    sent = _chunks(b"x" * 300).removesuffix(b"0\r\n\r\n") if chunked else b"x" * 300
    chunks = upload.body(_Breaks(sent, error), None if chunked else 600, SMALL_CAP)

    with pytest.raises(UploadRefused) as refused:
        upload.store(tmp_path, "a.txt", chunks, MOMENT)

    assert refused.value.status == HTTPStatus.BAD_REQUEST
    assert str(error) in str(refused.value)
    assert list(tmp_path.iterdir()) == []


def test_an_inbox_that_is_not_there_is_said(tmp_path: Path) -> None:
    with pytest.raises(UploadRefused) as refused:
        upload.store(tmp_path / "gone", "a.txt", _fixed(b"abc"), MOMENT)

    assert refused.value.status == HTTPStatus.SERVICE_UNAVAILABLE


def _fixed(data: bytes) -> Iterator[bytes]:
    return upload.body(io.BytesIO(data), len(data), len(data))


# --- The signature -------------------------------------------------------------


def _audio(name: str) -> bytes:
    return (AUDIO_FIXTURES / name).read_bytes()


#: Each format with a file whose first bytes are shaped like a real one's.
SIGNED = [
    pytest.param("epub", "zip", id="epub"),
    pytest.param("docx", _zip("word/document.xml"), id="docx"),
    pytest.param("odt", _zip("mimetype", b"application/vnd.oasis.opendocument.text"), id="odt"),
    pytest.param("pdf", b"%PDF-1.7\n%\xe2\xe3\xcf\xd3\n1 0 obj\n", id="pdf"),
    pytest.param("mobi", _mobi(), id="mobi"),
    pytest.param("azw3", _mobi(kf8=True), id="azw3 (KF8)"),
    # ffmpeg's own output, with no ID3 tag: it opens on a bare frame sync.
    pytest.param("mp3", "silence.mp3", id="mp3, a bare frame sync"),
    pytest.param("mp3", b"ID3\x04\x00\x00\x00\x00\x00\x00" + b"\xff\xfb\x90\x00", id="mp3, ID3"),
    pytest.param("m4a", "silence.m4a", id="m4a"),
    # An audiobook encoder's brand: ftyp at offset 4, then M4B.
    pytest.param("m4b", b"\x00\x00\x00\x20ftypM4B \x00\x00\x02\x00M4B isom", id="m4b"),
    pytest.param("opus", "silence.opus", id="opus"),
    pytest.param("ogg", b"OggS\x00\x02" + b"\x00" * 20 + b"\x01\x1e\x01vorbis", id="ogg"),
    pytest.param("flac", b"fLaC\x00\x00\x00\x22" + b"\x00" * 34, id="flac"),
    pytest.param("flac", b"ID3\x03\x00\x00\x00\x00\x00\x00fLaC", id="flac behind ID3"),
    pytest.param("txt", "Ein Buch über Bücher.\n".encode("latin-1") * 10, id="latin-1 text"),
    pytest.param("md", b"# A book\n\nIt begins.\n", id="md"),
    pytest.param("html", b"<!DOCTYPE html><html><body>A book</body></html>", id="html"),
    pytest.param("htm", b"<html>A book</html>", id="htm"),
]


def _content(sample: bytes | str, some_book: bytes) -> bytes:
    if sample == "zip":
        return some_book
    return _audio(sample) if isinstance(sample, str) else sample


@pytest.mark.parametrize(("extension", "sample"), SIGNED)
@pytest.mark.parametrize("chunked", [False, True], ids=["with a length", "chunked"])
def test_each_format_is_taken_by_its_own_first_bytes(
    tmp_path: Path, some_book: bytes, extension: str, sample: bytes | str, chunked: bool
) -> None:
    data = _content(sample, some_book)
    inbox = tmp_path / "inbox"
    inbox.mkdir()

    stored = upload.store(inbox, f"a.{extension}", _sent(data, chunked=chunked), MOMENT)

    assert (inbox / stored).read_bytes() == data


@pytest.mark.parametrize("extension", sorted(upload.SIGNATURES))
@pytest.mark.parametrize("chunked", [False, True], ids=["with a length", "chunked"])
def test_a_photo_under_any_signed_name_is_refused_and_leaves_nothing(
    tmp_path: Path, extension: str, chunked: bool
) -> None:
    with pytest.raises(UploadRefused) as refused:
        upload.store(tmp_path, f"a.{extension}", _sent(JPEG, chunked=chunked), MOMENT)

    expected = upload.SIGNATURES[extension][0]
    assert refused.value.status == HTTPStatus.UNSUPPORTED_MEDIA_TYPE
    assert str(refused.value).startswith(f"a.{extension} is not {expected}:")
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize(
    ("extension", "data"),
    [
        pytest.param("mobi", b"BOOKMOBI" + b"\x00" * 100, id="BOOKMOBI at offset 0"),
        pytest.param("azw3", b"\x00" * 60 + b"BOOKMO", id="shorter than its signature"),
        pytest.param("pdf", b"%PDF", id="a PDF cut inside its signature"),
        pytest.param("epub", b"PK\x05\x06" + b"\x00" * 18, id="an empty zip"),
        pytest.param("m4b", b"ftypM4B \x00\x00", id="ftyp at offset 0"),
        pytest.param("mp3", b"\xff\x00\x00\x00", id="half a frame sync"),
        pytest.param("opus", b"fLaC\x00\x00", id="a FLAC named opus"),
    ],
)
def test_bytes_that_only_look_close_are_refused(
    tmp_path: Path, extension: str, data: bytes
) -> None:
    with pytest.raises(UploadRefused) as refused:
        upload.store(tmp_path, f"a.{extension}", _fixed(data), MOMENT)

    assert refused.value.status == HTTPStatus.UNSUPPORTED_MEDIA_TYPE
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("extension", ["txt", "md", "html", "htm"])
@pytest.mark.parametrize("chunked", [False, True], ids=["with a length", "chunked"])
def test_a_nul_in_a_text_formats_first_64_kb_is_refused(
    tmp_path: Path, extension: str, chunked: bool
) -> None:
    data = b"a" * (upload.TEXT_HEAD_BYTES - 1) + b"\x00" + b"a" * 100

    with pytest.raises(UploadRefused) as refused:
        upload.store(tmp_path, f"a.{extension}", _sent(data, chunked=chunked), MOMENT)

    assert refused.value.status == HTTPStatus.UNSUPPORTED_MEDIA_TYPE
    assert "binary bytes" in str(refused.value)
    assert list(tmp_path.iterdir()) == []


def test_utf16_text_is_refused_as_binary_as_the_issue_says(tmp_path: Path) -> None:
    """Its BOM and every ASCII character carry a NUL: #297 refuses it, naming why."""
    with pytest.raises(UploadRefused) as refused:
        upload.store(tmp_path, "a.txt", _fixed("A book.".encode("utf-16")), MOMENT)

    assert "UTF-16 text" in str(refused.value)


def test_a_nul_past_a_text_formats_first_64_kb_is_its_extractors_concern(tmp_path: Path) -> None:
    data = b"a" * upload.TEXT_HEAD_BYTES + b"\x00"

    stored = upload.store(tmp_path, "a.txt", _sent(data, chunked=True), MOMENT)

    assert (tmp_path / stored).read_bytes() == data


def test_every_type_narrate_takes_is_checked() -> None:
    assert set(upload.ACCEPTED_FORMATS) == set(upload.SIGNATURES) | set(upload.PLAIN_FORMATS)


def _sent(data: bytes, *, chunked: bool) -> Iterator[bytes]:
    """``data`` as ``store`` gets it, chunked in pieces smaller than a signature."""
    if chunked:
        return upload.body(io.BytesIO(_chunks(data, 7)), None, len(data))
    return _fixed(data)


# --- A crash's leftovers -------------------------------------------------------


def _aged(path: Path, age: timedelta) -> Path:
    moment = (MOMENT - age).timestamp()
    os.utime(path, (moment, moment), follow_symlinks=False)
    return path


def test_a_staged_upload_a_day_old_is_swept_and_nothing_else(tmp_path: Path) -> None:
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    day = timedelta(days=1, minutes=1)
    old = inbox / ".20261205T090000Z-Some Book.epub.part"
    old.write_bytes(b"half")
    _aged(old, day)
    young = inbox / ".20261206T100000Z-Other.epub.part"
    young.write_bytes(b"half")
    _aged(young, timedelta(hours=1))
    kept = {".partial.part", ".20261205T090000Z-a.epub.partial", "20261205T090000Z-a.epub.part"}
    for name in kept:
        (inbox / name).write_bytes(b"x")
        _aged(inbox / name, day)
    outside = tmp_path / "precious.epub"
    outside.write_bytes(b"keep")
    _aged(outside, day)
    link = inbox / ".20261205T090000Z-link.epub.part"
    link.symlink_to(outside)
    _aged(link, day)
    folder = inbox / ".20261205T090000Z-folder.epub.part"
    folder.mkdir()
    _aged(folder, day)

    assert upload.sweep(inbox, MOMENT) == [old.name]

    assert {path.name for path in inbox.iterdir()} == {
        young.name,
        *kept,
        link.name,
        folder.name,
    }
    assert outside.read_bytes() == b"keep"


def test_the_server_sweeps_its_inbox_at_start(
    checkout: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Scenario 3's second half: a crash's staged file does not survive the next start."""
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    old = inbox / ".20261101T090000Z-Some Book.epub.part"
    old.write_bytes(b"half")
    then = time.time() - timedelta(days=2).total_seconds()
    os.utime(old, (then, then))
    young = inbox / f".{upload.stamp(datetime.now(UTC))}-Other.epub.part"
    young.write_bytes(b"half")
    caplog.set_level(logging.INFO)

    _started(checkout, _books_env(tmp_path, inbox), monkeypatch)

    assert [path.name for path in inbox.iterdir()] == [young.name]
    assert old.name in caplog.text


# --- The cap, as an install sets it ----------------------------------------------


def _books_env(tmp_path: Path, inbox: Path, extra: str = "") -> Path:
    env_file = tmp_path / "request.env"
    env_file.write_text(
        f"REQUEST_OWNER_LOGIN={OWNER_LOGIN}\nMUSICBRAINZ_CONTACT={TEST_CONTACT}\n"
        + TOKEN_LINE
        + f"DEADWAX_AUDIOBOOK_INBOX={inbox}\n"
        + extra
    )
    env_file.chmod(0o600)
    return env_file


@pytest.mark.parametrize(
    ("line", "cap", "said"),
    [
        ("", DEFAULT_MAX_BYTES, "2 GB"),
        ("REQUEST_UPLOAD_MAX_BYTES=\n", DEFAULT_MAX_BYTES, "2 GB"),
        ("REQUEST_UPLOAD_MAX_BYTES=2GB\n", 2 * 1000**3, "2 GB"),
        ("REQUEST_UPLOAD_MAX_BYTES=1500\n", 1500, "1.5 KB"),
    ],
    ids=["unset", "empty", "with a unit", "in bytes"],
)
def test_the_cap_is_read_from_the_env_file(
    checkout: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    line: str,
    cap: int,
    said: str,
) -> None:
    monkeypatch.delenv("DEADWAX_AUDIOBOOK_INBOX", raising=False)
    monkeypatch.delenv("REQUEST_UPLOAD_MAX_BYTES", raising=False)
    inbox = tmp_path / "inbox"
    inbox.mkdir()

    app = _started(checkout, _books_env(tmp_path, inbox, line), monkeypatch).app
    over = app.handle(_upload("a.txt", str(cap + 1)), stream=io.BytesIO(b""))
    at = app.handle(_upload("a.txt", str(cap)), stream=io.BytesIO(b"abc"))

    assert over.status == 413
    assert f"the {said} this server takes (REQUEST_UPLOAD_MAX_BYTES)" in str(over.body["error"])
    # At the cap the length is taken, and only the short body is refused.
    assert at.status == 400
    assert "stopped after 3" in str(at.body["error"])


@pytest.mark.parametrize("value", ["two gigs", "2 PB", "0"])
def test_a_cap_that_is_not_a_size_stops_the_start(
    checkout: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    value: str,
) -> None:
    monkeypatch.delenv("REQUEST_UPLOAD_MAX_BYTES", raising=False)
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    env_file = _books_env(tmp_path, inbox, f"REQUEST_UPLOAD_MAX_BYTES={value}\n")
    arguments = ["request", "--serve", "--manifest-dir", str(checkout / "manifests")]

    assert main([*arguments, "--env-file", str(env_file)]) == EXIT_FAILURE
    assert f"REQUEST_UPLOAD_MAX_BYTES={value} is not a size" in caplog.text
    assert "2GB" in caplog.text


def test_the_command_and_the_route_name_one_variable() -> None:
    from deadwax.request import cli

    assert cli.UPLOAD_MAX_VARIABLE == upload.MAX_BYTES_VARIABLE


# --- Books off -----------------------------------------------------------------


def _started(checkout: Path, env_file: Path, monkeypatch: pytest.MonkeyPatch) -> Server:
    served: list[Server] = []

    class Stopped(Server):
        def __init__(self, app: App, port: int) -> None:
            super().__init__(app, 0)
            served.append(self)

        def serve_forever(self, poll_interval: float = 0.5) -> None:
            raise KeyboardInterrupt

    monkeypatch.setattr(server_module, "Server", Stopped)
    arguments = ["request", "--serve", "--manifest-dir", str(checkout / "manifests")]
    assert main([*arguments, "--env-file", str(env_file)]) == EXIT_OK
    return served[0]


def _upload(filename: str, content_length: str) -> Asked:
    return Asked(
        "POST",
        "/upload",
        logins=(OWNER_LOGIN,),
        authorizations=(f"Bearer {TOKEN}",),
        filename=filename,
        content_length=content_length,
    )


@pytest.mark.parametrize(
    ("switch", "inbox", "named"),
    [
        ("books = false", True, "books = true"),
        ("", False, "DEADWAX_AUDIOBOOK_INBOX"),
    ],
    ids=["books off", "no inbox"],
)
def test_without_books_the_songs_still_serve_and_an_upload_says_what_to_set(
    checkout: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    switch: str,
    inbox: bool,
    named: str,
) -> None:
    monkeypatch.delenv("DEADWAX_AUDIOBOOK_INBOX", raising=False)
    (tmp_path / "inbox").mkdir()
    env_file = tmp_path / "request.env"
    configured = f"DEADWAX_AUDIOBOOK_INBOX={tmp_path / 'inbox'}\n" if inbox else ""
    env_file.write_text(
        f"REQUEST_OWNER_LOGIN={OWNER_LOGIN}\nMUSICBRAINZ_CONTACT={TEST_CONTACT}\n"
        + TOKEN_LINE
        + configured
    )
    env_file.chmod(0o600)
    (checkout / "deadwax.toml").write_text(f"[features]\n{switch}\n")
    caplog.set_level(logging.INFO)

    app = _started(checkout, env_file, monkeypatch).app

    assert (
        app.handle(
            Asked("GET", "/playlists", logins=(OWNER_LOGIN,), authorizations=(f"Bearer {TOKEN}",))
        ).status
        == 200
    )
    refused = app.handle(_upload("a.epub", "3"), stream=io.BytesIO(b"abc"))
    assert refused.status == 503
    assert named in str(refused.body["error"])
    assert named in caplog.text
    assert list((tmp_path / "inbox").iterdir()) == []


def test_with_books_on_the_command_hands_the_server_the_inbox(
    checkout: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("DEADWAX_AUDIOBOOK_INBOX", raising=False)
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    env_file = tmp_path / "request.env"
    env_file.write_text(
        f"REQUEST_OWNER_LOGIN={OWNER_LOGIN}\nMUSICBRAINZ_CONTACT={TEST_CONTACT}\n"
        + TOKEN_LINE
        + f"DEADWAX_AUDIOBOOK_INBOX={inbox}\n"
    )
    env_file.chmod(0o600)

    app = _started(checkout, env_file, monkeypatch).app
    answer = app.handle(_upload("a.txt", "3"), stream=io.BytesIO(b"abc"))

    assert answer.status == 201
    assert [path.read_bytes() for path in inbox.iterdir()] == [b"abc"]


# --- The stamp stays out of book titles ------------------------------------------


def test_a_dropped_audiobooks_author_is_read_past_requests_stamp() -> None:
    name = f"{upload.stamp(MOMENT)}-Ann Author - A Title.m4b"

    assert dropped._from_name(name) == ("Ann Author", "A Title")  # pyright: ignore[reportPrivateUsage]


@pytest.mark.parametrize(
    "name",
    [
        "2026-12-06 - A Title.m4b",
        "20261206T101500Z Ann Author - A Title.m4b",
        "20261206T1015Z-Ann Author - A Title.m4b",
        "x20261206T101500Z-Ann Author - A Title.m4b",
    ],
)
def test_a_name_that_only_looks_stamped_is_left_alone(name: str) -> None:
    author, title = name.rsplit(".", 1)[0].split(" - ", 1)

    assert dropped._from_name(name) == (author, title)  # pyright: ignore[reportPrivateUsage]
