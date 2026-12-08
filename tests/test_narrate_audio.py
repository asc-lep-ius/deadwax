"""Edge trims, fades and buffering (#66 step 4, sliced as #90): no first word clipped."""

from __future__ import annotations

from array import array

from fake_engines import FakeStream

from deadwax.narrate.audio import EDGE_PAD, EDGE_THRESHOLD, FADE, Buffer, fade, trim

RATE = 24000


def chunk(lead: float, speech: float, tail: float, *, level: float = 0.5) -> array[float]:
    """Silence, a steady ``level`` of speech, silence: seconds of each."""
    return (
        array("f", bytes(4 * round(lead * RATE)))
        + array("f", [level]) * round(speech * RATE)
        + array("f", bytes(4 * round(tail * RATE)))
    )


def test_a_trim_keeps_the_pad_around_the_speech() -> None:
    trimmed = trim(chunk(0.4, 1.0, 0.6), RATE)

    assert len(trimmed) == round((1.0 + 2 * EDGE_PAD) * RATE)


def test_the_edge_trim_never_clips_the_first_word() -> None:
    pad = round(EDGE_PAD * RATE)
    # A soft first consonant below the threshold, just before the loud vowel.
    onset = array("f", [EDGE_THRESHOLD / 2]) * (pad // 2)
    samples = chunk(0.3, 0.0, 0.0) + onset + chunk(0.0, 0.5, 0.3)

    spoken = fade(trim(samples, RATE), RATE)

    first_loud = next(i for i, value in enumerate(spoken) if value >= EDGE_THRESHOLD)
    assert first_loud == pad
    assert list(spoken[first_loud - len(onset) : first_loud]) == list(onset)
    assert all(value == 0.5 for value in spoken[first_loud : first_loud + RATE // 10])


def test_speech_right_at_the_edge_is_kept_whole() -> None:
    samples = chunk(0.0, 0.5, 0.0)

    assert trim(samples, RATE) == samples


def test_a_silent_chunk_trims_to_nothing() -> None:
    assert len(trim(chunk(0.5, 0.0, 0.5), RATE)) == 0
    assert len(trim(array("f"), RATE)) == 0


def test_fades_rise_and_fall_within_the_edges() -> None:
    samples = chunk(0.0, 0.5, 0.0)
    length = round(FADE * RATE)

    faded = fade(samples, RATE)

    assert faded[0] == 0.0
    assert faded[-1] == 0.0
    assert all(a <= b for a, b in zip(faded[:length], faded[1 : length + 1], strict=True))
    assert faded[length : len(faded) - length] == samples[length : len(samples) - length]
    assert samples[0] == 0.5


def test_a_buffer_replays_what_was_written_in_order() -> None:
    stream = FakeStream(target=None, rate=RATE, bitrate_kbps=64, tags={})  # type: ignore[arg-type]
    first, second = chunk(0.0, 0.1, 0.0, level=0.25), chunk(0.2, 3.0, 0.0)
    buffer = Buffer()
    try:
        buffer.write(first)
        buffer.write(second)
        buffer.replay(stream)
    finally:
        buffer.close()

    assert buffer.samples == len(first) + len(second)
    assert stream.audio == first + second
