"""Tests for assistant.room_parts: splitting large background inputs to fit the model's context room."""

from __future__ import annotations

from assistant.compaction import NEXT_TURN_MARGIN, est_tokens
from assistant.room_parts import parts, room_budget
from assistant.windows import Window


def test_parts_splits_items_at_room_boundary_and_keeps_order():
    # Each item is ~30 tokens ("a" * 90 -> 30 tokens). Room = 34 tokens -> 1 item per part, 3 parts total.
    items = ["a" * 90, "b" * 90, "c" * 90]
    got = parts(items, lambda chunk: "\n".join(chunk), room=34)
    assert len(got) == 3
    assert [x for part in got for x in part] == items
    assert all(len(part) == 1 for part in got)


def test_parts_packs_multiple_items_into_one_part_when_they_fit():
    items = [f"item-{i}-" + "x" * 30 for i in range(6)]
    # Each item is ~13 tokens. Room = 45 tokens -> 3 items per part -> 2 parts.
    got = parts(items, lambda chunk: "\n".join(chunk), room=45)
    assert len(got) == 2
    assert [x for part in got for x in part] == items


def test_parts_splits_single_oversized_item_at_line_boundaries_without_loss():
    lines = [f"line-{i:02d}-" + "z" * 60 for i in range(6)]
    big = "\n".join(lines)
    # big is ~140+ tokens; room = 80 tokens -> must split at line boundaries into >= 2 parts, nothing lost.
    got = parts([big], lambda chunk: "\n".join(chunk), room=80)
    assert len(got) >= 2
    rebuilt = "\n".join(item for part in got for item in part)
    for ln in lines:
        assert ln in rebuilt
    for part in got:
        assert est_tokens("\n".join(part)) <= 80


def test_parts_supports_message_list_render_and_window_budget():
    win = Window(context=4_000, max_output=1_000, source="test")
    budget = room_budget(win, fixed_tokens=500)
    assert budget == 4_000 - 1_000 - 500

    win_no_out = Window(context=4_000, max_output=None, source="test")
    assert room_budget(win_no_out, fixed_tokens=500) == 4_000 - NEXT_TURN_MARGIN - 500

    items = ["m" * 300 for _ in range(4)]
    got = parts(items, lambda chunk: [{"role": "user", "content": "\n".join(chunk)}], room=150)
    assert len(got) >= 2
    assert [x for part in got for x in part] == items


# ---------------------------------------------------------------------------------------------------------- R3 (MF1, R7)
import pytest  # noqa: E402

from assistant.room_parts import _split_by_sep, reply_room, split_text_pieces  # noqa: E402


def test_no_room_refuses_and_tells_how_much_is_missing():
    from assistant.room_parts import NoRoom
    # The fixed prompt alone is about 1,500 tokens; the window leaves about 1,000 for the input: no part fits. Refuse, never send
    # thousands of one-character requests.
    win = Window(context=2_000, max_output=None, source="test")
    prompt = "p" * 4_500
    with pytest.raises(NoRoom) as err:
        parts(["a" * 9_000], lambda chunk: [{"role": "system", "content": prompt}, {"role": "user", "content": "\n".join(chunk)}], room=win)
    assert err.value.context == 2_000
    assert err.value.missing > 0


def test_room_budget_refuses_when_the_fixed_part_takes_the_whole_room():
    from assistant.room_parts import NoRoom
    with pytest.raises(NoRoom):
        room_budget(Window(context=2_000, max_output=None, source="test"), fixed_tokens=1_500)


def test_split_pieces_lose_no_character_at_piece_boundaries():
    # R7: kills a mutant of _split_chars that drops a boundary character.
    text = "abcdefghijklmnopqrstuvwxyz0123456789" * 3
    pieces = split_text_pieces(text, lambda s: len(s) <= 7)
    assert all(len(p) <= 7 for p in pieces) and len(pieces) > 1
    assert "".join(pieces) == text


def test_split_by_sep_keeps_a_unit_too_big_to_fit():
    # R7: kills a mutant of _split_by_sep that drops a unit larger than the room.
    big = "b" * 24
    out = _split_by_sep("aa\n" + big + "\ncc", "\n", lambda s: len(s) <= 5)
    assert big in out
    assert all(u in out for u in ("aa", "cc"))


def test_reply_room_is_the_model_output_when_it_is_known():
    assert reply_room(Window(context=4_000, max_output=600, source="test")) == 600
