"""p-zone-meta-first-start: at the first start with no ZONE_META, a schedule with no zone of its own that was set in another zone
(the profile zone moved while nothing recorded it) has its FUTURE next_run set again for the current profile zone."""

from __future__ import annotations

from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from assistant.schedule_grants import ConditionalGrants
from assistant.schedules import Schedules
from assistant.store import Store

SEOUL = ZoneInfo("Asia/Seoul")
MON_12 = "0 12 * * 1"


def kst(day: int, h: int, m: int = 0) -> float:
    return datetime(2026, 12, day, h, m, tzinfo=SEOUL).timestamp()


def _state(clock_t: float, meta: str = "") -> tuple[Store, int, int, int]:
    store = Store(":memory:")
    store.set_profile(timezone="Asia/Seoul")
    sch = Schedules(store, clock=lambda: clock_t)
    weekly = sch.create("lotto", "buy the ticket", cron=MON_12)["id"]
    own = sch.create("own zone", "x", cron=MON_12, timezone="Europe/London")["id"]
    once = sch.create("once", "y", run_at=kst(20, 15))["id"]
    ConditionalGrants(store, sch).add_purchase(weekly, "lotto.example", "lottery ticket", 5000, "KRW", max_count=0)
    store.set_meta(Schedules.ZONE_META, meta)                    # "": before the zone was ever recorded; "Asia/Seoul": the deployed state
    store._run("UPDATE schedules SET next_run = ? WHERE id = ?", (kst(7, 13), weekly))   # computed while the zone was Asia/Shanghai
    return store, weekly, own, once


def _next(store: Store, sid: int) -> float:
    return store._all("SELECT next_run FROM schedules WHERE id = ?", (sid,))[0]["next_run"]


def _rows(store: Store) -> list[Any]:
    cols = "id, name, prompt, cron, timezone, enabled, run_at, last_run_at"
    return [tuple(r) for r in store._db.execute(f"SELECT {cols} FROM schedules ORDER BY id").fetchall()]


def _grants(store: Store) -> list[Any]:
    return [tuple(r) for r in store._db.execute("SELECT * FROM schedule_grants ORDER BY id").fetchall()]


@pytest.mark.parametrize("meta", ["", "Asia/Seoul"], ids=["no zone record", "zone already recorded (deployed state)"])
def test_a_start_sets_a_future_run_to_the_local_time_in_the_profile_zone(meta):
    now = kst(3, 10)
    store, weekly, *_ = _state(now, meta)
    Schedules(store, clock=lambda: now)
    assert _next(store, weekly) == kst(7, 12)
    assert store.meta(Schedules.ZONE_META) == "Asia/Seoul"


def test_a_run_already_due_is_left_alone():
    now = kst(7, 12, 5)
    store, weekly, *_ = _state(now)
    store._run("UPDATE schedules SET next_run = ? WHERE id = ?", (kst(7, 12), weekly))
    sch = Schedules(store, clock=lambda: now)
    assert _next(store, weekly) == kst(7, 12)
    assert [r["id"] for r in sch.due(now)] == [weekly]


def test_own_zone_and_one_time_schedules_are_untouched():
    now = kst(3, 10)
    store, _, own, once = _state(now)
    before = (_next(store, own), _next(store, once))
    Schedules(store, clock=lambda: now)
    assert (_next(store, own), _next(store, once)) == before


def test_a_second_start_changes_nothing():
    now = kst(3, 10)
    store, weekly, own, once = _state(now)
    Schedules(store, clock=lambda: now)
    after = [_next(store, i) for i in (weekly, own, once)]
    Schedules(store, clock=lambda: now)
    assert [_next(store, i) for i in (weekly, own, once)] == after


def test_grants_and_rows_are_byte_identical_except_next_run():
    now = kst(3, 10)
    store, *_ = _state(now)
    rows, grants = _rows(store), _grants(store)
    Schedules(store, clock=lambda: now)
    assert _rows(store) == rows and _grants(store) == grants and grants


def test_a_start_while_a_run_of_the_schedule_is_open_changes_nothing_for_it():
    now = kst(3, 10)
    store, weekly, *_ = _state(now, "Asia/Seoul")
    sch = Schedules(store, clock=lambda: now)
    store._run("UPDATE schedules SET next_run = ? WHERE id = ?", (kst(7, 13), weekly))
    rid = sch.add_run(weekly, "running")
    store._run("UPDATE schedule_runs SET held_result = '{}' WHERE id = ?", (rid,))   # a run still open after a start
    rows, grants = _rows(store), _grants(store)
    Schedules(store, clock=lambda: now)
    assert _next(store, weekly) == kst(7, 13) and _rows(store) == rows and _grants(store) == grants


def test_a_start_with_the_zone_unchanged_does_not_cost_a_due_daily_run_its_next_day():
    now = kst(3, 11)
    store = Store(":memory:")
    store.set_profile(timezone="Asia/Seoul")
    sch = Schedules(store, clock=lambda: now)
    sid = sch.create("daily", "x", cron="0 12 * * *")["id"]
    store._run("UPDATE schedules SET next_run = ? WHERE id = ?", (kst(2, 12), sid))   # yesterday's 12:00 was missed
    store.set_meta(Schedules.ZONE_META, "Asia/Seoul")
    sch = Schedules(store, clock=lambda: now)
    due = sch.due(now)
    assert [r["id"] for r in due] == [sid]
    sch.advance(due[0], now)
    assert _next(store, sid) == kst(3, 12)                       # today's 12:00 still comes
