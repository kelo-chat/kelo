"""GET /api/notifications pages: newest first by default (the released apps), oldest first with order=asc (p-caps-phone-notify).

The phones page forward with order=asc: a page of 50 from the cursor, the cursor moves to the last id it got. With the newest-first
default, 130 new notes after id 10 would come back as 91..140 and 11..90 would never be read (the skip this test pins down)."""

from __future__ import annotations

from assistant.activity import Activity
from assistant.store import Store


def _activity_with(count: int) -> Activity:
    act = Activity(Store(":memory:"))
    for i in range(1, count + 1):
        act.notify("proactive", f"note {i}", push=False)
    return act


def _ids(items: list[dict]) -> list[int]:
    return [n["id"] for n in items]


def test_default_order_is_newest_first_as_the_released_apps_read_it():
    act = _activity_with(130)
    page = act.notifications(after=10, limit=50)
    assert _ids(page["items"]) == list(range(130, 80, -1))   # 130..81: the newest notes above 10
    assert page["last_id"] == 130


def test_oldest_first_pages_forward_and_reaches_every_note_above_the_cursor():
    act = _activity_with(130)
    got: list[int] = []
    cursor = 10
    while True:
        items = act.notifications(after=cursor, limit=50, order="asc")["items"]
        got += _ids(items)
        if items:
            cursor = items[-1]["id"]
        if len(items) < 50:
            break
    assert got == list(range(11, 131))   # 11..130 in order, none skipped


def test_oldest_first_first_page_starts_just_above_the_cursor():
    act = _activity_with(130)
    page = act.notifications(after=10, limit=50, order="asc")
    assert _ids(page["items"]) == list(range(11, 61))
    assert page["last_id"] == 130
