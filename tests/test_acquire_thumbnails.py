"""Walking the thumbnail ladder, and knowing a refusal from an absence.

Nothing here opens a socket. The fetcher's whole job is deciding which of
several answers counts as a picture, so every answer is supplied directly.
"""

from __future__ import annotations

import pytest
from conftest import PLACEHOLDER_JPEG, RecordedImages, a_jpeg

from deadwax.acquire import thumbnails

VIDEO = "SHfNb6P4vBw"

#: An HTML error page served with a 200, which is what a CDN does when it is
#: unhappy in a way it has not thought about.
NOT_AN_IMAGE = b"<!DOCTYPE html><title>error</title>" + b" " * 4000


def fetcher(images: RecordedImages) -> thumbnails.Fetcher:
    return thumbnails.Fetcher(fetch=images.fetch)


def url(name: str) -> str:
    return thumbnails.THUMBNAIL_URL.format(video_id=VIDEO, name=name)


# --- which picture comes back -----------------------------------------------


def test_the_best_available_size_is_the_one_taken() -> None:
    images = RecordedImages()
    images.serves(VIDEO, "maxresdefault", a_jpeg(9000))
    images.serves(VIDEO, "hqdefault", a_jpeg(3000))

    picture = fetcher(images).fetch(VIDEO)

    assert picture is not None
    assert picture.name == "maxresdefault"
    assert picture.mime == "image/jpeg"
    # The ladder stopped at the top rather than fetching everything and sorting.
    assert images.asked == [url("maxresdefault")]


def test_an_absent_size_falls_through_to_the_next() -> None:
    """maxresdefault exists only above 720p, so absence is the common case."""
    images = RecordedImages()
    images.serves(VIDEO, "hqdefault", a_jpeg())

    picture = fetcher(images).fetch(VIDEO)

    assert picture is not None
    assert picture.name == "hqdefault"
    assert images.asked == [url("maxresdefault"), url("sddefault"), url("hqdefault")]


def test_a_video_with_nothing_usable_is_an_answer_not_a_failure() -> None:
    """A clean run over a video with no art must not look broken."""
    assert fetcher(RecordedImages()).fetch(VIDEO) is None


# --- what does not count as a picture ---------------------------------------


def test_the_grey_placeholder_is_not_art() -> None:
    """Served with a 200, so only its size gives it away."""
    images = RecordedImages()
    images.serves(VIDEO, "maxresdefault", PLACEHOLDER_JPEG)
    images.serves(VIDEO, "hqdefault", a_jpeg())

    picture = fetcher(images).fetch(VIDEO)

    assert picture is not None
    assert picture.name == "hqdefault"


def test_a_response_that_is_not_a_jpeg_is_never_embedded() -> None:
    """Otherwise an error page ends up inside an audio file as cover art."""
    images = RecordedImages()
    images.serves(VIDEO, "maxresdefault", NOT_AN_IMAGE)

    assert fetcher(images).fetch(VIDEO) is None


def test_one_size_failing_at_the_transport_does_not_condemn_the_next() -> None:
    images = RecordedImages()
    images.refuses(VIDEO, "maxresdefault", thumbnails.ThumbnailError("connection reset"))
    images.serves(VIDEO, "sddefault", a_jpeg())

    picture = fetcher(images).fetch(VIDEO)

    assert picture is not None
    assert picture.name == "sddefault"


# --- a refusal is not an absence --------------------------------------------


def test_a_refusal_stops_rather_than_walking_the_rest_of_the_ladder() -> None:
    """The bug this pins: Blocked is a ThumbnailError, and the catch-all below
    it would have turned one refusal into three requests to an address that had
    just said stop."""
    images = RecordedImages()
    images.refuses_everything(thumbnails.Blocked("429"))

    with pytest.raises(thumbnails.Blocked):
        fetcher(images).fetch(VIDEO)

    assert images.asked == [url("maxresdefault")]


# --- translating urllib into this module's vocabulary -----------------------


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (429, thumbnails.Blocked),
        (403, thumbnails.Blocked),
        (404, thumbnails.Missing),
        (500, thumbnails.ThumbnailError),
    ],
)
def test_a_status_is_read_as_the_thing_it_means(
    monkeypatch: pytest.MonkeyPatch, status: int, expected: type[Exception]
) -> None:
    import urllib.error

    def raising(request: object, timeout: float) -> None:
        raise urllib.error.HTTPError(url("hqdefault"), status, "no", {}, None)  # type: ignore[arg-type]

    monkeypatch.setattr("urllib.request.urlopen", raising)
    with pytest.raises(expected):
        thumbnails.fetch_bytes(url("hqdefault"), timeout=1.0)


def test_an_implausibly_large_body_is_not_art() -> None:
    """It would be read whole into memory and base64-encoded (+33%) into the
    comment header of a real library file. MIN_BYTES guarded one end only."""
    images = RecordedImages()
    images.serves(VIDEO, "maxresdefault", a_jpeg(thumbnails.MAX_BYTES + 1))
    images.serves(VIDEO, "hqdefault", a_jpeg())

    picture = fetcher(images).fetch(VIDEO)

    assert picture is not None
    assert picture.name == "hqdefault"


def test_the_read_itself_is_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    """Bounded at the socket, not merely judged afterwards."""
    asked: list[int | None] = []

    class Response:
        def __enter__(self) -> Response:
            return self

        def __exit__(self, *exc: object) -> None:
            return None

        def read(self, amount: int | None = None) -> bytes:
            asked.append(amount)
            return a_jpeg()

    def opening(request: object, *, timeout: float) -> Response:
        return Response()

    monkeypatch.setattr("urllib.request.urlopen", opening)
    thumbnails.fetch_bytes(url("hqdefault"), timeout=1.0)

    assert asked == [thumbnails.MAX_BYTES + 1]
