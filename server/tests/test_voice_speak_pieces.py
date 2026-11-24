"""Unit tests for voice_speak.speech_pieces: splitting long text into container-sized chunks."""

import pytest
from assistant.voice_speak import speech_pieces


def test_short_text_is_one_piece():
    assert speech_pieces("Hello world.", 100) == ["Hello world."]
    assert speech_pieces("   ", 100) == []
    assert speech_pieces("", 100) == []


def test_pieces_end_after_a_sentence_when_one_is_in_reach():
    text = "First sentence. Second sentence! Third sentence? Fourth sentence."
    # With a max_bytes limit that cuts in the middle of second sentence:
    # "First sentence. " is 16 bytes UTF-8.
    pieces = speech_pieces(text, 25)
    assert len(pieces) > 1
    assert pieces[0] == "First sentence."
    assert pieces[1] == "Second sentence!"


def test_no_piece_is_over_the_byte_size():
    # Korean, Japanese, and emoji text over 3x the max_bytes size
    kor = "안녕하세요! 반갑습니다. 오늘도 좋은 하루 되세요. " * 30
    jpn = "こんにちは！お元気ですか？今日も良い一日を。 " * 30
    emoji = "🌟🎉🚀✨ 안녕하세요 こんにちは Hello world! 🌍🔥 " * 30

    for sample in (kor, jpn, emoji):
        max_bytes = 200
        pieces = speech_pieces(sample, max_bytes)
        assert len(pieces) >= 2
        for piece in pieces:
            encoded = piece.encode("utf-8")
            assert len(encoded) <= max_bytes
            assert encoded.decode("utf-8") == piece


def test_a_text_without_spaces_is_cut_at_character_boundaries():
    text = "가나다라마바사아자차카타파하" * 10
    max_bytes = 20  # In UTF-8, Korean char is 3 bytes, 20 bytes fits 6 chars (18 bytes)
    pieces = speech_pieces(text, max_bytes)
    assert len(pieces) > 1
    for piece in pieces:
        encoded = piece.encode("utf-8")
        assert len(encoded) <= max_bytes
        assert encoded.decode("utf-8") == piece
    assert "".join(pieces) == text


def test_joined_pieces_keep_every_word():
    text = ("Kelo is an assistant that runs locally on your machine. "
            "It respects privacy and has no telemetry. "
            "All voice recognition runs on device without cloud dependencies. ") * 10
    pieces = speech_pieces(text, 120)
    assert len(pieces) > 1
    # Every word is preserved
    assert " ".join(pieces).split() == text.split()
