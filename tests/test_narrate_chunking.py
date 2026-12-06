"""The sentence splitter and packing (#66 step 3, sliced as #90): whole sentences, never cut."""

from __future__ import annotations

import pytest

from deadwax.narrate import chunking
from deadwax.narrate.parts import Piece
from deadwax.narrate.textcache import Paragraph

LIMIT = chunking.CHUNK_CHARACTERS["kokoro"]
#: 900 characters, one sentence, no full stop until the end.
LONG_SENTENCE = ", ".join(f"and then the {n}th walker crossed the bridge" for n in range(21)) + "."


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (
            "Mr. Smith met Dr. Jones at St. Paul's. They spoke for an hour.",
            ["Mr. Smith met Dr. Jones at St. Paul's.", "They spoke for an hour."],
        ),
        (
            "Das ist z. B. ein Hund, d. h. ein Tier. Er bellt laut.",
            ["Das ist z. B. ein Hund, d. h. ein Tier.", "Er bellt laut."],
        ),
        (
            "Es gab Äpfel, Birnen usw. und Pflaumen. Dann kam der Winter.",
            ["Es gab Äpfel, Birnen usw. und Pflaumen.", "Dann kam der Winter."],
        ),
        (
            "J. R. R. Tolkien wrote it slowly. Nobody minded at all.",
            ["J. R. R. Tolkien wrote it slowly.", "Nobody minded at all."],
        ),
        (
            "Er kam um ca. acht Uhr an. Wir aßen sofort.",
            ["Er kam um ca. acht Uhr an.", "Wir aßen sofort."],
        ),
    ],
)
def test_abbreviations_do_not_end_a_sentence(text: str, expected: list[str]) -> None:
    assert chunking.sentences(text) == expected


def test_dialogue_ends_a_sentence_only_where_the_next_one_starts() -> None:
    text = '"Wait here!" she said. "I will be back soon." He nodded slowly.'

    assert chunking.sentences(text) == [
        '"Wait here!" she said.',
        '"I will be back soon."',
        "He nodded slowly.",
    ]


def test_a_final_abbreviation_followed_by_a_capital_ends_its_sentence() -> None:
    text = "They sold apples, pears etc. Then the market closed."

    assert chunking.sentences(text) == [
        "They sold apples, pears etc.",
        "Then the market closed.",
    ]


def test_a_long_sentence_is_never_cut_and_splits_at_commas_first() -> None:
    assert len(LONG_SENTENCE) >= 900

    pieces = chunking.split_long(LONG_SENTENCE, LIMIT)

    assert " ".join(pieces) == LONG_SENTENCE
    assert len(pieces) > 1
    assert all(len(piece) <= LIMIT for piece in pieces)
    assert all(piece.endswith((",", ".")) for piece in pieces)


def test_a_clause_over_the_limit_splits_at_words() -> None:
    clause = " ".join(f"word{n}" for n in range(120)) + "."

    pieces = chunking.split_long(clause, LIMIT)

    assert " ".join(pieces) == clause
    assert all(len(piece) <= LIMIT for piece in pieces)


def test_a_word_over_the_limit_is_sent_whole() -> None:
    word = "x" * (LIMIT + 10)
    sentence = f"Say this {word} twice, now, please."

    pieces = chunking.split_long(sentence, LIMIT)

    assert " ".join(pieces) == sentence
    assert any(word in piece for piece in pieces)


@pytest.mark.parametrize(
    ("sentences", "merged"),
    [
        (["He waited by the door.", "Huh!"], ["He waited by the door. Huh!"]),
        (["Huh!", "He waited by the door."], ["Huh! He waited by the door."]),
        (
            ["One long sentence here.", "Oh no.", "Another long one here."],
            ["One long sentence here. Oh no.", "Another long one here."],
        ),
        (["Chapter One."], ["Chapter One."]),
    ],
)
def test_one_and_two_word_sentences_merge_into_a_neighbour(
    sentences: list[str], merged: list[str]
) -> None:
    assert chunking.merge_short(sentences) == merged


def test_every_word_of_a_block_reaches_a_chunk() -> None:
    text = f"Huh! {LONG_SENTENCE} She sat. The river ran on past the town."
    texts = {1: (Paragraph(text),)}

    spoken = [chunk.text for chunk in chunking.chunks([Piece(1, 0, 1, 0.0)], texts, "kokoro")]

    assert " ".join(spoken).split() == text.split()
    assert all(len(chunk.split()) > chunking.SHORT_SENTENCE_WORDS for chunk in spoken)
