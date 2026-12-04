"""Flight watch Revision 5: a status PAGE never changes the item. A cancellation read from a page is only told (once, naming the host and
saying it is what the page shows) and told again once when the booked-day row no longer shows it; the item stays watching. A landing read
from a page still ends the watch (it must not be in the future). The sources that could cancel an item before (the tracker, the airport
board) still do."""

from __future__ import annotations

import pytest

from assistant.follow.sources.flight_page import FlightStatusPage
from test_flight_watch import (BOOKED, DATE, FLIGHT, H, PAGE_URL, TEMPLATE, FakeAsk, FakeClock, FakeWatchers, Scripted, at, at_hm,
                               flight_fields, make_runner, page_answer, reading, setup, store_for)

CANCELLED_TEXT = "ZZ123 2026-11-30 Cancelled 10:00"
SCHEDULED_TEXT = "ZZ123 2026-11-30 Scheduled 10:00 Gate A1"


def cancelled_answer() -> dict:
    ans = page_answer()
    ans.update({"status": "cancelled", "cancelled": True, "cancelled_quote": "Cancelled"})
    ans["evidence"].update({"cancelled": "Cancelled", "status": "Cancelled"})
    return ans


def operating_answer(gate: str | None = "A1") -> dict:
    ans = page_answer(gate=gate)
    ans["cancelled"] = False
    ans["evidence"]["status"] = "Scheduled"
    return ans


def lacking_answer() -> dict:
    return page_answer()          # no "cancelled" key at all: a reading that merely lacks the flag


def _state(store):
    return store.get_item(f"cal:{FLIGHT}")["state"]


async def _rig(texts_answers):
    """texts_answers: [(page text, model answer)] one per read; the page and the model change together."""
    clock = FakeClock(BOOKED - 10 * H)
    store = store_for(clock)
    _item, cid = setup(store, clock)
    watchers = FakeWatchers({PAGE_URL: texts_answers[0][0]})
    ask = FakeAsk(*[a for _t, a in texts_answers])
    page = FlightStatusPage(url_template=TEMPLATE, watchers=watchers, ask=ask, clock=clock)
    runner, act = make_runner(store, clock, [page])
    return clock, store, cid, runner, act, watchers, texts_answers


async def _read(i, clock, store, cid, runner, watchers, tas):
    watchers.pages[PAGE_URL] = tas[min(i, len(tas) - 1)][0]
    await at(runner, store, cid, clock, clock.now + 4000)


@pytest.mark.asyncio
async def test_a_page_cancellation_is_told_once_with_the_host_and_never_changes_the_item():
    clock, store, cid, runner, act, watchers, tas = await _rig([(CANCELLED_TEXT, cancelled_answer())])
    for i in range(3):
        await _read(i, clock, store, cid, runner, watchers, tas)
    told = [m for m in act.changes() if "cancel" in m.lower()]
    assert len(told) == 1 and "status.example.test" in told[0] and "page" in told[0].lower()   # once; names the host; says it is what the page shows
    assert _state(store) == "watching" and store.get_check(cid)["state"] == "active"          # the item and its checks go on, however often it is read


@pytest.mark.asyncio
async def test_a_later_reading_of_the_booked_day_row_without_the_cancellation_is_told_once():
    clock, store, cid, runner, act, watchers, tas = await _rig([(CANCELLED_TEXT, cancelled_answer()), (SCHEDULED_TEXT, operating_answer())])
    for i in range(4):
        await _read(i, clock, store, cid, runner, watchers, tas)
    texts = [m.lower() for m in act.changes()]
    assert sum("cancel" in m and "again" not in m and "now" not in m for m in texts) == 1
    assert sum("operating again" in m for m in texts) == 1                                   # told once when the row no longer shows it
    assert _state(store) == "watching"


@pytest.mark.asyncio
async def test_a_reading_that_merely_lacks_the_flag_while_the_row_still_holds_the_cancel_passage_is_not_enough():
    both = "ZZ123 2026-11-30 Cancelled Scheduled 10:00"
    clock, store, cid, runner, act, watchers, tas = await _rig([(CANCELLED_TEXT, cancelled_answer()), (both, lacking_answer())])
    for i in range(3):
        await _read(i, clock, store, cid, runner, watchers, tas)
    assert not any("operating again" in m.lower() for m in act.changes())


@pytest.mark.asyncio
async def test_a_reading_without_any_fact_of_the_row_is_not_enough_either():
    clock, store, cid, runner, act, watchers, tas = await _rig([(CANCELLED_TEXT, cancelled_answer()), ("ZZ123 2026-11-30", {"cancelled": False, "page_owner": "airline", "evidence": {}})])
    for i in range(3):
        await _read(i, clock, store, cid, runner, watchers, tas)
    assert not any("operating again" in m.lower() for m in act.changes())


@pytest.mark.asyncio
async def test_a_tracker_or_board_cancellation_still_ends_the_item():
    clock = FakeClock(BOOKED - 10 * H)
    store = store_for(clock)
    _item, cid = setup(store, clock)
    runner, act = make_runner(store, clock, [Scripted("flight_status", [reading(status="cancelled", cancelled=True, cancel_confirmed=True)])])
    await runner.tick()
    assert _state(store) == "cancelled" and store.get_check(cid)["state"] == "done"


@pytest.mark.asyncio
async def test_a_landing_read_from_a_page_still_ends_the_watch_and_a_future_arrival_does_not():
    landed = "ZZ123 2026-11-30 Scheduled 10:00 Landed 12:00"
    ans = page_answer()
    ans["actual_arrival"] = at_hm("12:00")
    ans["evidence"]["actual_arrival"] = "Landed 12:00"
    clock = FakeClock(BOOKED - 10 * H)
    page = FlightStatusPage(watchers=FakeWatchers({PAGE_URL: landed}), ask=FakeAsk(ans), clock=clock)
    refs = {"flight": FLIGHT, "date": DATE, "status_page": PAGE_URL, "departs_at": str(BOOKED)}
    assert (await page.read(refs)).done is False
    clock.now = BOOKED + 4 * H
    page2 = FlightStatusPage(watchers=FakeWatchers({PAGE_URL: landed}), ask=FakeAsk(ans), clock=clock)
    assert (await page2.read(refs)).done is True
