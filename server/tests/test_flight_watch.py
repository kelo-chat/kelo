"""Flight watch (card p-trip-flight-watch, Revision 1): the status page is found by search per flight and kept with the follow item,
cadence by bands, the tells follow the booked baseline and the last told facts, and only validated fields reach the owner.

Everything is faked: made-up hosts (status.example.test), made-up flights (ZZ123), no real page, search or model."""

from __future__ import annotations

import json
import logging
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest
from zoneinfo import ZoneInfo

from assistant.follow.checks import Reading, Source
from assistant.follow.items import ItemFinder, UpcomingItem
from assistant.follow.plan import MAX_WINDOW_SECONDS, Planner
from assistant.follow.runner import FollowRunner, item_end_time
from assistant.follow.sources.flight_icn import IncheonFlights
from assistant.follow.sources.flight_page import FlightStatusPage
from assistant.follow.store import FollowStore
from assistant.netguard import Reply
from assistant.watchers import Page
from test_follow_sources import icn_departures_payload

UTC = ZoneInfo("UTC")
FLIGHT = "ZZ123"
DATE = "2026-11-30"
BOOKED = datetime(2026, 11, 30, 10, 0, tzinfo=UTC).timestamp()
TEMPLATE = "https://status.example.test/flight/{flight}?d={date}"
PAGE_URL = "https://status.example.test/flight/ZZ123?d=2026-11-30"


def at_hm(hm: str, day: str = DATE, offset: str = "+00:00") -> str:
    """A made-up page time, 'HH:MM' on the booked day, as ISO 8601 with an offset."""
    return f"{day}T{hm}:00{offset}"


class FakeClock:
    def __init__(self, now: float) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> float:
        self.now += seconds
        return self.now


class FakeActivity:
    def __init__(self) -> None:
        self.notifications: list[tuple[str, str, str]] = []

    def notify(self, kind: str, title: str, detail: str, **_kw: Any) -> None:
        self.notifications.append((kind, title, detail))

    def changes(self) -> list[str]:
        return [d for k, _t, d in self.notifications if k == "follow_change"]

    def problems(self) -> list[str]:
        return [d for k, _t, d in self.notifications if k == "follow_problem"]


class Scripted(Source):
    """A flight source that answers its readings in order (the last one again when they run out)."""

    def __init__(self, kind: str, readings: list[Reading]) -> None:
        self.kind = kind
        self._readings = list(readings)
        self.calls = 0

    def available(self) -> bool:
        return True

    def covers(self, refs: dict[str, str]) -> bool:
        return True

    async def read(self, refs: dict[str, str]) -> Reading:
        self.calls += 1
        return self._readings[min(self.calls - 1, len(self._readings) - 1)]


class Failing(Source):
    kind = "flight_status"

    def __init__(self) -> None:
        self.calls = 0

    def available(self) -> bool:
        return True

    def covers(self, refs: dict[str, str]) -> bool:
        return True

    async def read(self, refs: dict[str, str]) -> Reading:
        self.calls += 1
        return Reading(fields={}, ok=False, detail="could not read")


class FakeWatchers:
    """Light reads and browser loads of made-up pages; a URL not listed answers 404 (light) or an empty page (browser)."""

    def __init__(self, pages: dict[str, str] | None = None, browser_pages: dict[str, str] | None = None) -> None:
        self.pages = dict(pages or {})
        self.browser_pages = dict(browser_pages or {})
        self.fetched: list[str] = []
        self.browsed: list[str] = []

    async def fetch(self, url: str, **_kw: Any) -> Page:
        self.fetched.append(url)
        if url in self.pages:
            return Page(url=url, status=200, content_type="text/html", body=f"<html><body><p>{self.pages[url]}</p></body></html>")
        return Page(url=url, status=404, content_type="text/html", body="")

    async def browser_fetch(self, url: str, _label: str) -> Page:
        self.browsed.append(url)
        body = self.browser_pages.get(url, "")
        return Page(url=url, status=200, content_type="text/html", body=f"<html><body><p>{body}</p></body></html>")


class FakeAsk:
    """The page reader's model: one answer per call (the last again when they run out)."""

    def __init__(self, *answers: dict[str, Any]) -> None:
        self.answers = list(answers)
        self.calls: list[str] = []

    async def __call__(self, _system: str, user: str) -> dict[str, Any] | None:
        self.calls.append(user)
        return dict(self.answers[min(len(self.calls) - 1, len(self.answers) - 1)])


class FakeSearch:
    def __init__(self, *urls: str) -> None:
        self.results = [{"title": "t", "url": u, "snippet": ""} for u in urls]
        self.queries: list[str] = []

    async def __call__(self, query: str, count: int = 8) -> tuple[str, list[dict[str, str]]]:
        self.queries.append(query)
        return "fake-engine", list(self.results[:count])


class FakeProactive:
    """Waking hours 07:00 to 23:00 UTC (the owner's clock in these tests)."""

    def awake(self, ts: float) -> bool:
        return 7 <= datetime.fromtimestamp(ts, UTC).hour < 23

    def next_awake(self, now: float) -> float:
        d = datetime.fromtimestamp(now, UTC)
        start = d.replace(hour=7, minute=0, second=0, microsecond=0)
        return start.timestamp() if start.timestamp() > now else start.timestamp() + 86400


def flight_fields(sched: str | None = "10:00", est: str | None = "10:00", status: str = "scheduled", gate: str | None = None,
                  terminal: str | None = None, day: str = DATE, offset: str = "+00:00", **more: Any) -> dict[str, Any]:
    f: dict[str, Any] = {"status": status, "cancelled": False, "diverted": False}
    if sched is not None:
        f["scheduled_departure"] = at_hm(sched, day, offset)
    if est is not None:
        f["estimated_departure"] = at_hm(est, day, offset)
    if gate is not None:
        f["gate"] = gate
    if terminal is not None:
        f["terminal"] = terminal
    f.update(more)
    return f


def reading(**fields: Any) -> Reading:
    return Reading(fields=fields, ok=True)


def setup(store: FollowStore, clock: FakeClock, *, ends: float | None = None, starts: float = BOOKED,
          refs: dict[str, str] | None = None) -> tuple[UpcomingItem, int]:
    refs = refs or {"flight": FLIGHT, "date": DATE}
    item = UpcomingItem(key=f"cal:{FLIGHT}", kind="flight", title=f"Flight {FLIGHT}", starts_at=starts, ends_at=ends, place="",
                        refs=refs, source="calendar")
    store.save_item(item, plan={"checks": [], "tell": {"on_change": True}}, state="watching")
    cid = store.save_check(item_key=item.key, kind="flight_status", refs=refs, fields=["gate", "scheduled_departure", "status"],
                           from_offset="-3d", until_offset="+30m", window_start=clock.now - 60,
                           window_end=starts + 2 * 86400, every_minutes=60, next_at=clock.now)
    return item, cid


def make_runner(store: FollowStore, clock: FakeClock, sources: list[Source], *, activity: FakeActivity | None = None,
                proactive: Any = None, tz: ZoneInfo = UTC) -> tuple[FollowRunner, FakeActivity]:
    act = activity or FakeActivity()
    runner = FollowRunner(store=store, finder=ItemFinder(tz=UTC), planner=Planner(model=lambda: None, sources=sources, clock=clock),
                          sources=sources, activity=act, jitter=False, clock=clock, tz=tz, proactive=proactive)
    return runner, act


async def at(runner: FollowRunner, store: FollowStore, cid: int, clock: FakeClock, t: float) -> None:
    clock.now = t
    store.update_check(cid, next_at=t)
    await runner.tick()


def store_for(clock: FakeClock) -> FollowStore:
    return FollowStore(sqlite3.connect(":memory:", check_same_thread=False), clock=clock)


H = 3600.0


# ---------------------------------------------------------------- 1. a first gate or terminal is kept; later changes are told

@pytest.mark.asyncio
async def test_a_gate_first_seen_after_the_first_read_is_kept_and_later_changes_are_told():
    clock = FakeClock(BOOKED - 10 * H)
    store = store_for(clock)
    _item, cid = setup(store, clock)
    src = Scripted("flight_status", [
        reading(**flight_fields()),
        reading(**flight_fields(gate="G1")),
        reading(**flight_fields(gate="G2")),
        reading(**flight_fields(gate="G3")),
        reading(**flight_fields(gate="G4")),
    ])
    runner, act = make_runner(store, clock, [src])
    await at(runner, store, cid, clock, BOOKED - 10 * H)
    assert act.changes() == []                                   # no gate yet
    await at(runner, store, cid, clock, BOOKED - 9 * H)
    assert act.changes() == []                                   # first gate assignment is silent
    await at(runner, store, cid, clock, BOOKED - 5 * H)
    assert len(act.changes()) == 1 and "G2" in act.changes()[0]  # a change after it is told
    await at(runner, store, cid, clock, BOOKED - 4 * H)
    assert len(act.changes()) == 2 and "G3" in act.changes()[1]  # an hour after the last told gate
    await at(runner, store, cid, clock, BOOKED - 30 * 60)
    assert len(act.changes()) == 3 and "G4" in act.changes()[2]  # within 90 minutes: each change


@pytest.mark.asyncio
async def test_a_terminal_first_seen_later_is_kept_and_a_change_is_told():
    clock = FakeClock(BOOKED - 10 * H)
    store = store_for(clock)
    _item, cid = setup(store, clock)
    src = Scripted("flight_status", [reading(**flight_fields()), reading(**flight_fields(terminal="1")),
                                     reading(**flight_fields(terminal="2"))])
    runner, act = make_runner(store, clock, [src])
    await runner.tick()
    await at(runner, store, cid, clock, BOOKED - 9 * H)
    assert act.changes() == []
    await at(runner, store, cid, clock, BOOKED - 8 * H)
    assert len(act.changes()) == 1 and "2" in act.changes()[0]


@pytest.mark.asyncio
async def test_a_silent_first_gate_seen_at_night_is_kept_while_a_held_tell_is_not():
    dep = datetime(2026, 11, 30, 18, 0, tzinfo=UTC).timestamp()   # departure 18:00 UTC; the owner's waking hours are 07:00 to 23:00
    clock = FakeClock(dep - 16 * H)                               # 02:00 UTC
    store = store_for(clock)
    _item, cid = setup(store, clock, starts=dep)
    f = lambda **k: reading(**flight_fields(sched="18:00", est="18:00", **k))  # noqa: E731
    src = Scripted("flight_status", [f(), f(gate="G1"), f(gate="G2"), f(gate="G2"), f(gate="G2")])
    runner, act = make_runner(store, clock, [src], proactive=FakeProactive())
    await at(runner, store, cid, clock, dep - 16 * H)             # 02:00, no gate yet
    await at(runner, store, cid, clock, dep - 15 * H)             # 03:00, first gate: kept silently
    assert act.changes() == []
    await at(runner, store, cid, clock, dep - 14 * H)             # 04:00, a change at night: held, not told
    assert act.changes() == []
    await at(runner, store, cid, clock, dep - 10.5 * H)           # 07:30, waking hours: told once, against the kept G1
    assert len(act.changes()) == 1 and "G2" in act.changes()[0]
    await at(runner, store, cid, clock, dep - 10.25 * H)          # 07:45
    assert len(act.changes()) == 1


# ---------------------------------------------------------------- 2. the booked departure is the baseline

@pytest.mark.asyncio
async def test_a_retimed_flight_is_told_against_the_booked_departure():
    clock = FakeClock(BOOKED - 10 * H)
    store = store_for(clock)
    _item, cid = setup(store, clock)
    src = Scripted("flight_status", [reading(**flight_fields(sched="10:00", est="10:00")),
                                     reading(**flight_fields(sched="12:00", est="12:00"))])
    runner, act = make_runner(store, clock, [src])
    await runner.tick()
    await at(runner, store, cid, clock, BOOKED - 9 * H)
    assert len(act.changes()) == 1
    assert "12:00" in act.changes()[0] and "Flight delayed" not in act.changes()[0]


@pytest.mark.asyncio
async def test_a_delay_is_measured_from_the_booked_departure_when_the_page_has_no_schedule():
    clock = FakeClock(BOOKED - 10 * H)
    store = store_for(clock)
    _item, cid = setup(store, clock)
    src = Scripted("flight_status", [reading(status="scheduled", estimated_departure=at_hm("10:45"))])
    runner, act = make_runner(store, clock, [src])
    await runner.tick()
    assert len(act.changes()) == 1 and "45" in act.changes()[0]


@pytest.mark.asyncio
async def test_a_retime_with_zoneless_times_is_measured_from_the_first_read():
    clock = FakeClock(BOOKED - 10 * H)
    store = store_for(clock)
    _item, cid = setup(store, clock)
    naive = lambda hm: f"{DATE}T{hm}:00"  # noqa: E731 - a made-up page clock without an offset
    src = Scripted("flight_status", [
        reading(status="scheduled", scheduled_departure=naive("10:00"), estimated_departure=naive("10:00")),
        reading(status="scheduled", scheduled_departure=naive("12:00"), estimated_departure=naive("12:00")),
    ])
    runner, act = make_runner(store, clock, [src])
    await runner.tick()
    await at(runner, store, cid, clock, BOOKED - 9 * H)
    assert len(act.changes()) == 1 and "12:00" in act.changes()[0]
    assert "Flight delayed" not in act.changes()[0]


@pytest.mark.asyncio
async def test_the_tracker_and_board_readings_use_the_shared_time_fields():
    from assistant.follow.flight_rules import FLIGHT_FACTS
    from assistant.follow.sources.flight_aeroapi import AeroApiFlights

    async def tracker_fetch(method: str, url: str, **_kw: Any) -> Reply:
        body = {"flights": [{"scheduled_out": "2026-11-30T10:00:00Z", "estimated_out": "2026-11-30T10:30:00Z",
                             "gate_origin": "A1", "status": "Scheduled", "cancelled": False}]}
        return Reply(200, {}, json.dumps(body).encode(), False)

    async def board_fetch(method: str, url: str, **_kw: Any) -> Reply:
        body = icn_departures_payload(flightId=FLIGHT, scheduleDateTime="1000", estimatedDateTime="1030", gatenumber="A1",
                                      remark="Scheduled")
        return Reply(200, {}, json.dumps(body).encode(), False)

    tracker = await AeroApiFlights(key="k", fetcher=tracker_fetch).read({"flight": FLIGHT})
    board = await IncheonFlights(key="k", fetcher=board_fetch).read({"flight": FLIGHT, "date": "2026-11-30"})
    assert tracker.ok and board.ok
    for got in (tracker.fields, board.fields):
        assert "scheduled_departure" in got and "estimated_departure" in got
        assert set(got) <= set(FLIGHT_FACTS) | {"departure_time", "cancelled", "cancel_confirmed"}
    assert board.fields["cancel_confirmed"] is False


# ---------------------------------------------------------------- 3. a mixed or failing reading never stops the check

@pytest.mark.asyncio
async def test_a_reading_with_one_zoned_and_one_zoneless_time_does_not_raise():
    clock = FakeClock(BOOKED - 10 * H)
    store = store_for(clock)
    _item, cid = setup(store, clock)
    src = Scripted("flight_status", [reading(status="scheduled", scheduled_departure=at_hm("10:00"),
                                             estimated_departure=f"{DATE}T10:20:00"),
                                     reading(status="scheduled", scheduled_departure=at_hm("10:00"),
                                             estimated_departure=f"{DATE}T10:20:00")])
    runner, act = make_runner(store, clock, [src])
    await runner.tick()
    await at(runner, store, cid, clock, BOOKED - 9 * H)
    last = store.last_reading(cid, ok_only=True)
    assert last is not None and store.get_check(cid)["next_at"] > clock.now


@pytest.mark.asyncio
async def test_a_check_whose_evaluation_raises_still_moves_its_next_read(monkeypatch):
    clock = FakeClock(BOOKED - 10 * H)
    store = store_for(clock)
    _item, cid = setup(store, clock)
    weather_item = UpcomingItem(key="cal:w9", kind="event", title="Picnic", starts_at=clock.now + 7200, ends_at=clock.now + 40000,
                                place="Seoul", refs={}, source="calendar")
    store.save_item(weather_item, plan={"checks": [], "tell": {"on_change": True}}, state="watching")
    wid = store.save_check(item_key=weather_item.key, kind="weather", refs={"place": "Seoul"}, fields=["rain_chance"],
                           from_offset="-3h", until_offset="+30m", window_start=clock.now - 60, window_end=clock.now + 39000,
                           every_minutes=60, next_at=clock.now)
    flight_src = Scripted("flight_status", [reading(**flight_fields())])
    weather_src = Scripted("weather", [Reading(fields={"rain_chance": 10}, ok=True)])
    runner, _act = make_runner(store, clock, [flight_src, weather_src])

    def boom(*_a: Any, **_k: Any) -> None:
        raise RuntimeError("a fault in the rules")

    monkeypatch.setattr(runner._flight_tells, "evaluate", boom)
    await runner.tick()
    assert store.get_check(cid)["next_at"] > clock.now
    assert store.last_reading(cid, ok_only=False) is not None
    assert store.last_reading(wid, ok_only=True) is not None   # the other due check still ran


# ---------------------------------------------------------------- 4. the same change is told again when it really repeats

@pytest.mark.asyncio
async def test_a_delay_that_clears_and_comes_back_is_told_again():
    clock = FakeClock(BOOKED - 10 * H)
    store = store_for(clock)
    _item, cid = setup(store, clock)
    src = Scripted("flight_status", [reading(**flight_fields(est="10:40")), reading(**flight_fields(est="10:00")),
                                     reading(**flight_fields(est="10:40"))])
    runner, act = make_runner(store, clock, [src])
    await runner.tick()
    await at(runner, store, cid, clock, BOOKED - 9 * H)
    await at(runner, store, cid, clock, BOOKED - 8 * H)
    await at(runner, store, cid, clock, BOOKED - 7 * H)
    assert len(act.changes()) == 3
    assert "cleared" in act.changes()[1]


@pytest.mark.asyncio
async def test_a_gate_that_goes_back_and_forth_is_told_each_time_it_qualifies():
    clock = FakeClock(BOOKED - 10 * H)
    store = store_for(clock)
    _item, cid = setup(store, clock)
    src = Scripted("flight_status", [reading(**flight_fields(gate="G1")), reading(**flight_fields(gate="G2")),
                                     reading(**flight_fields(gate="G1")), reading(**flight_fields(gate="G2"))])
    runner, act = make_runner(store, clock, [src])
    await runner.tick()                                         # first gate, silent
    await at(runner, store, cid, clock, BOOKED - 60 * 60)
    await at(runner, store, cid, clock, BOOKED - 50 * 60)
    await at(runner, store, cid, clock, BOOKED - 40 * 60)
    assert len(act.changes()) == 3


@pytest.mark.asyncio
async def test_a_gate_back_to_the_last_told_one_is_silent():
    clock = FakeClock(BOOKED - 10 * H)
    store = store_for(clock)
    _item, cid = setup(store, clock)
    src = Scripted("flight_status", [reading(**flight_fields(gate="G1")),      # first gate, silent
                                     reading(**flight_fields(gate="G2")),      # told
                                     reading(**flight_fields(gate="G3")),      # inside the hour: kept pending, silent
                                     reading(**flight_fields(gate="G2"))])     # back to the last told one: silent
    runner, act = make_runner(store, clock, [src])
    await runner.tick()
    await at(runner, store, cid, clock, BOOKED - 9 * H)
    assert len(act.changes()) == 1
    await at(runner, store, cid, clock, BOOKED - 8.5 * H)
    assert len(act.changes()) == 1
    await at(runner, store, cid, clock, BOOKED - 8 * H)
    assert len(act.changes()) == 1


@pytest.mark.asyncio
async def test_a_retried_evaluation_does_not_send_the_same_fingerprint_twice():
    clock = FakeClock(BOOKED - 10 * H)
    store = store_for(clock)
    _item, cid = setup(store, clock)
    src = Scripted("flight_status", [reading(**flight_fields(est="10:40")), reading(**flight_fields(est="10:40"))])
    runner, act = make_runner(store, clock, [src])
    await runner.tick()
    await at(runner, store, cid, clock, BOOKED - 9 * H)
    await at(runner, store, cid, clock, BOOKED - 9 * H + 60)     # the same reading again, from the saved state
    assert len(act.changes()) == 1


def test_delay_fingerprints_leave_out_the_minutes():
    from assistant.follow.flight_rules import FlightTells, FlightWatchState

    state = FlightWatchState.from_told({}, booked_departure=BOOKED)
    out = FlightTells().evaluate(state, reading(**flight_fields(est="10:35")).fields, now=BOOKED - 9 * H, departure=BOOKED,
                                 tz=UTC)
    assert len(out.tells) == 1
    fp, _msg = out.tells[0]
    assert "35" not in fp and "30" in fp   # the band, not the minutes


# ---------------------------------------------------------------- 5. cancellation is confirmed by structure, in any language

@pytest.mark.asyncio
async def test_a_cancellation_written_in_another_language_is_confirmed_by_its_quote():
    clock = FakeClock(BOOKED - 10 * H)
    store = store_for(clock)
    _item, cid = setup(store, clock)
    text = "El vuelo ZZ123 del 2026-11-30 a las 10:00 ha sido cancelado."
    ask = FakeAsk({"status": "cancelled", "cancelled": True, "cancelled_quote": "ha sido cancelado", "page_owner": "airline",
                   "scheduled_departure": at_hm("10:00"), "evidence": {"status": text, "cancelled": text, "scheduled_departure": "a las 10:00"}})
    page = FlightStatusPage(url_template=TEMPLATE, watchers=FakeWatchers({PAGE_URL: text}), ask=ask, clock=clock)
    runner, act = make_runner(store, clock, [page])
    await runner.tick()
    assert any("Flight cancelled" in m or "cancel" in m.lower() for m in act.changes())
    assert store.get_item(f"cal:{FLIGHT}")["state"] == "watching"        # Revision 5: a status page only tells, it never changes the item


@pytest.mark.asyncio
async def test_a_cancelled_flag_whose_quote_is_not_on_the_page_stays_silent():
    clock = FakeClock(BOOKED - 10 * H)
    store = store_for(clock)
    _item, cid = setup(store, clock)
    text = "Flight ZZ123 on 2026-11-30 is on time."
    ask = FakeAsk({"status": "cancelled", "cancelled": True, "cancelled_quote": "was cancelled", "page_owner": "airline",
                   "evidence": {"status": text, "cancelled": text}})
    page = FlightStatusPage(url_template=TEMPLATE, watchers=FakeWatchers({PAGE_URL: text}), ask=ask, clock=clock)
    runner, act = make_runner(store, clock, [page])
    await runner.tick()
    assert act.changes() == [] and store.get_item(f"cal:{FLIGHT}")["state"] == "watching"


@pytest.mark.asyncio
async def test_a_tracker_cancellation_is_confirmed_by_the_status_page_in_the_same_run():
    clock = FakeClock(BOOKED - 10 * H)
    store = store_for(clock)
    _item, cid = setup(store, clock)
    tracker = Scripted("flight_status", [reading(status="cancelled", cancelled=True, cancel_confirmed=False)])
    page = Scripted("flight_status", [reading(status="cancelled", cancelled=True, cancel_confirmed=True)])
    runner, act = make_runner(store, clock, [tracker, page])
    await runner.tick()
    assert tracker.calls == 1 and page.calls == 1
    assert len(act.changes()) == 1 and store.get_item(f"cal:{FLIGHT}")["state"] == "cancelled"   # the tracker's flag, confirmed by a page: main's rule


@pytest.mark.asyncio
async def test_a_tracker_cancellation_without_a_confirming_page_stays_silent_and_is_read_again():
    clock = FakeClock(BOOKED - 10 * H)
    store = store_for(clock)
    _item, cid = setup(store, clock)
    tracker = Scripted("flight_status", [reading(status="cancelled", cancelled=True, cancel_confirmed=False)])
    page = Scripted("flight_status", [reading(status="scheduled", cancelled=False, cancel_confirmed=False)])
    runner, act = make_runner(store, clock, [tracker, page])
    await runner.tick()
    assert act.changes() == [] and store.get_item(f"cal:{FLIGHT}")["state"] == "watching"
    assert store.get_check(cid)["state"] == "active" and store.get_check(cid)["next_at"] > clock.now


# ---------------------------------------------------------------- 6. the first reading is evaluated too

@pytest.mark.asyncio
async def test_a_flight_already_cancelled_at_the_first_read_is_told_at_once():
    clock = FakeClock(BOOKED - 10 * H)
    store = store_for(clock)
    _item, cid = setup(store, clock)
    runner, act = make_runner(store, clock, [Scripted("flight_status", [reading(status="cancelled", cancelled=True,
                                                                                 cancel_confirmed=True)])])
    await runner.tick()
    assert len(act.changes()) == 1


@pytest.mark.asyncio
async def test_a_flight_already_late_at_the_first_read_is_told_at_once():
    clock = FakeClock(BOOKED - 10 * H)
    store = store_for(clock)
    _item, cid = setup(store, clock)
    runner, act = make_runner(store, clock, [Scripted("flight_status", [reading(**flight_fields(est="10:45"))])])
    await runner.tick()
    assert len(act.changes()) == 1 and "45" in act.changes()[0]


@pytest.mark.asyncio
async def test_a_first_read_on_time_is_silent():
    clock = FakeClock(BOOKED - 10 * H)
    store = store_for(clock)
    _item, cid = setup(store, clock)
    runner, act = make_runner(store, clock, [Scripted("flight_status", [reading(**flight_fields(gate="A1", terminal="2"))])])
    await runner.tick()
    assert act.changes() == []


# ---------------------------------------------------------------- 7. only validated, structured fields reach the owner (SECURITY)

def test_control_and_direction_characters_are_removed_before_the_shape_check():
    from assistant.follow.sources.flight_page import validated_facts

    text = "Gate A1 is shown for ZZ123."
    got = validated_facts({"gate": "A​1‮", "evidence": {"gate": text}}, text)
    assert got.get("gate") == "A1"
    got = validated_facts({"gate": "A\x071", "evidence": {"gate": text}}, text)
    assert got.get("gate") == "A1"


def test_only_validated_fields_reach_the_notice_and_the_saved_reading_model_side():
    from assistant.follow.sources.flight_page import validated_facts

    text = "Gate A1 Terminal 2 ZZ123 status page."
    raw = {
        "gate": "call 010 1234 5678 or https://status.example.test/pay",    # a phone number and a link: not a gate
        "terminal": "2‮marketing link",                                 # direction character; the passage is not on the page
        "departure_airport": "Zetland International Harbour",                # a long name, not three letters
        "aircraft_type": "Big wide plane model",                             # a sentence
        "status": "Heavily delayed by weather",                              # free words: only a code is kept
        "evidence": {"gate": text, "terminal": text, "departure_airport": text, "aircraft_type": text, "status": text},
    }
    got = validated_facts(raw, text)
    assert "gate" not in got and "terminal" not in got
    assert "departure_airport" not in got and "aircraft_type" not in got
    assert got.get("status") == "unknown"


def test_a_one_letter_gate_needs_a_passage_on_the_page():
    from assistant.follow.sources.flight_page import validated_facts

    text = "Gate B is open. ZZ123."
    assert "gate" not in validated_facts({"gate": "B"}, text)                      # no passage
    assert validated_facts({"gate": "B", "evidence": {"gate": text}}, text).get("gate") == "B"
    assert "gate" not in validated_facts({"gate": "B", "evidence": {"gate": "Terminal 2"}}, text)   # the passage lacks the value


def test_a_value_whose_passage_is_not_on_the_page_is_dropped():
    from assistant.follow.sources.flight_page import validated_facts

    text = "Gate A1 is shown."
    got = validated_facts({"gate": "A1", "evidence": {"gate": "Gate A1 is shown on another page"}}, text)
    assert "gate" not in got


def test_the_page_status_is_saved_as_a_code_only():
    from assistant.follow.sources.flight_page import validated_facts

    text = "ZZ123 is Delayed on the board: scheduled 10:00, estimated 10:45."
    times = {"scheduled_departure": at_hm("10:00"), "estimated_departure": at_hm("10:45"),
             "evidence": {"scheduled_departure": "scheduled 10:00", "estimated_departure": "estimated 10:45"}}
    assert validated_facts({"status": "delayed", **times}, text).get("status") == "delayed"
    assert validated_facts({"status": "Delayed on the board", **times}, text).get("status") == "unknown"


@pytest.mark.asyncio
async def test_a_notice_from_a_page_names_its_host_in_ascii():
    clock = FakeClock(BOOKED - 10 * H)
    store = store_for(clock)
    _item, cid = setup(store, clock)
    url = "https://stаtus.example.test/flight/ZZ123?d=2026-11-30"          # a look-alike (Cyrillic a) host
    tmpl = "https://stаtus.example.test/flight/{flight}?d={date}"
    text1 = "ZZ123 2026-11-30 Scheduled 10:00 Gate A1"
    text2 = "ZZ123 2026-11-30 Scheduled 10:00 Gate B2"
    watchers = FakeWatchers({url: text1})
    ask = FakeAsk(page_answer(gate="A1"), page_answer(gate="B2"))
    page = FlightStatusPage(url_template=tmpl, watchers=watchers, ask=ask, clock=clock)
    runner, act = make_runner(store, clock, [page])
    await runner.tick()
    watchers.pages[url] = text2
    await at(runner, store, cid, clock, BOOKED - 8 * H)
    assert len(act.changes()) == 1
    assert "xn--" in act.changes()[0] and "а" not in act.changes()[0]


# ---------------------------------------------------------------- 8. a flight without an arrival is watched until a reading says so

@pytest.mark.asyncio
async def test_a_flight_without_an_arrival_is_watched_until_a_reading_says_it_landed():
    clock = FakeClock(BOOKED - 10 * H)
    store = store_for(clock)
    item, cid = setup(store, clock, ends=None)
    src = Scripted("flight_status", [reading(**flight_fields())])
    runner, _act = make_runner(store, clock, [src])
    await runner.tick()
    await at(runner, store, cid, clock, BOOKED + 5 * H)
    assert store.get_item(item.key)["state"] == "watching"
    landed = Reading(fields={"status": "landed", "actual_arrival": at_hm("14:00")}, ok=True, done=True)
    src._readings = [landed]
    await at(runner, store, cid, clock, BOOKED + 6 * H)
    assert store.get_item(item.key)["state"] == "done"


def test_a_flight_window_without_an_arrival_ends_at_the_longest_window():
    clock = FakeClock(BOOKED - 10 * H)
    src = Scripted("flight_status", [reading(**flight_fields())])
    plan = Planner(model=lambda: None, sources=[src], clock=clock).validate(
        {"checks": [{"kind": "flight_status", "refs": {"flight": FLIGHT, "date": DATE}}]},
        UpcomingItem(key="cal:x", kind="flight", title="Flight", starts_at=BOOKED, ends_at=None, place="",
                     refs={"flight": FLIGHT, "date": DATE}, source="calendar"))
    assert plan.checks[0]["window_end"] == pytest.approx(BOOKED + MAX_WINDOW_SECONDS)
    assert item_end_time({"starts_at": BOOKED, "ends_at": None, "kind": "flight"}) == pytest.approx(BOOKED + MAX_WINDOW_SECONDS)


# ---------------------------------------------------------------- 9. a second outage is told again

@pytest.mark.asyncio
async def test_a_second_outage_after_a_good_read_is_told_again():
    clock = FakeClock(BOOKED - 10 * H)
    store = store_for(clock)
    _item, cid = setup(store, clock)
    failing = Failing()
    good = Scripted("flight_status", [reading(**flight_fields())])
    runner, act = make_runner(store, clock, [failing])
    for i in range(3):
        await at(runner, store, cid, clock, BOOKED - 10 * H + i * H)
    assert len(act.problems()) == 1
    failing_src_sources = [good]
    runner.sources = failing_src_sources
    runner._candidates = lambda kind, refs: [s for s in runner.sources if s.kind == kind]  # the outage ends
    await at(runner, store, cid, clock, BOOKED - 7 * H)
    runner.sources = [failing]
    for i in range(3):
        await at(runner, store, cid, clock, BOOKED - 6 * H + i * H)
    assert len(act.problems()) == 2


# ---------------------------------------------------------------- 10. the real server wiring

@pytest.mark.asyncio
async def test_the_page_is_read_without_the_browser_when_the_plain_read_has_text():
    clock = FakeClock(BOOKED - 10 * H)
    text = "ZZ123 2026-11-30 Scheduled 10:00 Gate A1"
    watchers = FakeWatchers({PAGE_URL: text})
    ask = FakeAsk(page_answer(gate="A1"))
    page = FlightStatusPage(url_template=TEMPLATE, watchers=watchers, ask=ask, clock=clock)
    r = await page.read({"flight": FLIGHT, "date": DATE})
    assert r.ok and r.fields.get("gate") == "A1"
    assert watchers.fetched == [PAGE_URL] and watchers.browsed == []


def test_the_flight_page_source_is_built_without_the_credentialed_fetcher(tmp_path, monkeypatch):
    from test_agent_profile import app_settings
    from assistant.server import create_app

    app = create_app(app_settings(tmp_path, scheduler=False), tools=[])
    page = next(s for s in app.state.follow_runner.sources if isinstance(s, FlightStatusPage))
    assert getattr(page, "fetcher", None) is None            # not netguard.fetch, which needs allowed_hosts and raises here
    assert page.search is not None
    kinds = [type(s).__name__ for s in app.state.follow_runner.sources if s.kind == "flight_status"]
    assert kinds.index("AeroApiFlights") < kinds.index("FlightStatusPage")   # the owner's own key first, the page next (brief A6)


# ---------------------------------------------------------------- M1. the board's HHMM times are dated and zoned (the real fixture)

BOARD_CLOCK = timezone(timedelta(hours=9))   # the board's documented local clock (+09:00)
BOARD_DAY = "2026-11-20"


def board_source(payload: dict[str, Any]) -> IncheonFlights:
    async def fetch(method: str, url: str, **_kw: Any) -> Reply:
        return Reply(200, {}, json.dumps(payload).encode(), False)

    return IncheonFlights(key="k", fetcher=fetch)


def board_start(hm: str, day: str = BOARD_DAY) -> float:
    h, m = int(hm[:2]), int(hm[2:])
    return datetime(*map(int, day.split("-")), h, m, tzinfo=BOARD_CLOCK).timestamp()


@pytest.mark.asyncio
async def test_the_board_source_gives_its_hhmm_times_as_dated_zoned_times():
    payload = icn_departures_payload()
    flight = payload["response"]["body"]["items"][0]["flightId"]     # the fixture's own flight
    got = await board_source(payload).read({"flight": flight, "date": BOARD_DAY})
    assert got.ok
    assert got.fields["scheduled_departure"] == "2026-11-20T14:05:00+09:00"
    assert "estimated_departure" not in got.fields                  # the fixture has no estimate: left out, never ""
    assert got.fields["departure_time"] == "1405"                   # the display value stays raw


@pytest.mark.asyncio
async def test_the_board_source_tells_a_delay_through_the_runner():
    clock = FakeClock(board_start("1405") - 3 * H)
    store = store_for(clock)
    _item, cid = setup(store, clock, starts=board_start("1405"), refs={"flight": FLIGHT, "date": BOARD_DAY})
    src = board_source(icn_departures_payload(flightId=FLIGHT, estimatedDateTime="1500"))
    runner, act = make_runner(store, clock, [src], tz=BOARD_CLOCK)
    await runner.tick()
    assert act.changes() == ["Flight delayed 55 min"]


@pytest.mark.asyncio
async def test_the_board_source_tells_a_retime_against_the_booking():
    clock = FakeClock(board_start("1300") - 3 * H)
    store = store_for(clock)
    _item, cid = setup(store, clock, starts=board_start("1300"), refs={"flight": FLIGHT, "date": BOARD_DAY})
    src = board_source(icn_departures_payload(flightId=FLIGHT))                  # scheduled 14:05 against a 13:00 booking
    runner, act = make_runner(store, clock, [src], tz=BOARD_CLOCK)
    await runner.tick()
    assert len(act.changes()) == 1 and "Departure 13:00 -> 14:05" in act.changes()[0]


@pytest.mark.asyncio
async def test_a_board_estimate_after_midnight_lands_on_the_next_day():
    clock = FakeClock(board_start("2350") - 3 * H)
    store = store_for(clock)
    _item, cid = setup(store, clock, starts=board_start("2350"), refs={"flight": FLIGHT, "date": BOARD_DAY})
    src = board_source(icn_departures_payload(flightId=FLIGHT, scheduleDateTime="2350", estimatedDateTime="0030"))
    runner, act = make_runner(store, clock, [src], tz=BOARD_CLOCK)
    await runner.tick()
    assert act.changes() == ["Flight delayed 40 min"]


# ---------------------------------------------------------------- M2. a flight with no findable page searches at most once per three failed reads

@pytest.mark.asyncio
async def test_a_flight_page_without_the_find_flag_makes_no_request():
    clock = FakeClock(BOOKED - 10 * H)
    search = search_for(PAGE_URL)
    watchers = FakeWatchers({PAGE_URL: "ZZ123 2026-11-30 Scheduled 10:00"})
    page = FlightStatusPage(watchers=watchers, ask=FakeAsk({"status": "scheduled"}), search=search, clock=clock)
    r = await page.read({"flight": FLIGHT, "date": DATE})
    assert r.ok is False and r.detail == "no status page yet"
    assert search.queries == [] and watchers.fetched == []


@pytest.mark.asyncio
async def test_twenty_failed_reads_of_a_flight_without_a_page_search_at_most_seven_times():
    clock = FakeClock(BOOKED - 10 * H)
    store = store_for(clock)
    _item, cid = setup(store, clock)
    url_a = "https://status.example.test/a?f=ZZ123"
    url_b = "https://status.example.test/b?f=ZZ123"
    text_a = "ZZ123 2026-11-30 Scheduled 10:00 Gate A1"
    text_b = "ZZ123 2026-11-30 Scheduled 10:00 Gate B2"
    search = search_for(url_a, url_b)
    watchers = FakeWatchers({url_a: text_a, url_b: text_b})
    ask = FakeAsk({"status": "scheduled", "scheduled_departure": "10:00", "page_owner": "other",
                   "evidence": {"status": text_a, "scheduled_departure": text_a}},
                  {"status": "scheduled", "scheduled_departure": "10:00", "page_owner": "other",
                   "evidence": {"status": text_b, "scheduled_departure": text_b}})
    page = FlightStatusPage(watchers=watchers, ask=ask, search=search, clock=clock)
    runner, act = make_runner(store, clock, [page])
    for i in range(20):
        await at(runner, store, cid, clock, BOOKED - 10 * H + i * 600)
    assert len(search.queries) <= 7                 # ceil(20 / FAILED_READS_TOLD): one find at the first read, then every third failure
    assert len(watchers.fetched) <= 14              # two candidates per find
    assert len(ask.calls) == 2                      # both texts are unchanged after the first find: answered from the cache
    assert len(act.problems()) == 1                 # the three-failure notice, once


@pytest.mark.asyncio
async def test_a_find_caches_each_candidate_by_its_address():
    clock = FakeClock(BOOKED - 10 * H)
    url_a = "https://status.example.test/a?f=ZZ123"
    url_b = "https://status.example.test/b?f=ZZ123"
    text_a = "ZZ123 2026-11-30 Scheduled 10:00 Gate A1"
    text_b = "ZZ123 2026-11-30 Scheduled 10:00 Gate B2"
    watchers = FakeWatchers({url_a: text_a, url_b: text_b})
    ask = FakeAsk({"status": "scheduled", "page_owner": "other", "evidence": {}},
                  {"status": "scheduled", "page_owner": "other", "evidence": {}})
    page = FlightStatusPage(watchers=watchers, ask=ask, search=search_for(url_a, url_b), clock=clock)
    refs = {"flight": FLIGHT, "date": DATE, "may_find": "yes"}
    await page.read(refs)
    assert len(ask.calls) == 2
    await page.read(refs)                           # the second find: each candidate answers from its own entry, no model call
    assert len(ask.calls) == 2


# ---------------------------------------------------------------- S6. every read, the kept page, a template page and a cache hit: the page shows the flight and its date

def page_answer(hm: str = "10:00", day: str = DATE, gate: str | None = None, page_owner: str = "airline") -> dict[str, Any]:
    """A model answer for a made-up page that shows the flight at `hm` on `day` (each value with its passage)."""
    ans: dict[str, Any] = {"status": "scheduled", "scheduled_departure": at_hm(hm, day), "page_owner": page_owner,
                           "evidence": {"status": hm, "scheduled_departure": hm}}
    if gate is not None:
        ans["gate"] = gate
        ans["evidence"]["gate"] = gate
    return ans


@pytest.mark.asyncio
async def test_a_kept_page_that_no_longer_shows_the_flight_is_a_failed_read():
    clock = FakeClock(BOOKED - 10 * H)
    text1 = "ZZ123 2026-11-30 Scheduled 10:00 Gate A1"
    text2 = "AB999 2026-11-30 Scheduled 10:00 Gate A1"
    watchers = FakeWatchers({PAGE_URL: text1})
    page = FlightStatusPage(watchers=watchers, ask=FakeAsk(page_answer(gate="A1"), page_answer(gate="A1")), clock=clock)
    first = await page.read({"flight": FLIGHT, "date": DATE, "status_page": PAGE_URL})
    assert first.ok
    watchers.pages[PAGE_URL] = text2
    second = await page.read({"flight": FLIGHT, "date": DATE, "status_page": PAGE_URL})
    assert second.ok is False and second.detail == "flight not on the page"


@pytest.mark.asyncio
async def test_a_kept_page_showing_another_date_is_a_failed_read():
    clock = FakeClock(BOOKED - 10 * H)
    text = "ZZ123 2026-12-01 Scheduled 10:00 Gate A1"
    page = FlightStatusPage(watchers=FakeWatchers({PAGE_URL: text}), ask=FakeAsk(page_answer(day="2026-12-01", gate="A1")),
                            clock=clock)
    r = await page.read({"flight": FLIGHT, "date": DATE, "status_page": PAGE_URL})
    assert r.ok is False and r.detail == "flight not on the page"


# ---------------------------------------------------------------- S8. a status is kept only when the facts in the same reading support it

def test_a_status_without_grounded_support_is_unknown():
    from assistant.follow.sources.flight_page import validated_facts

    text = "ZZ123 2026-11-30 landed cancelled departed diverted delayed scheduled"
    for code in ("landed", "cancelled", "departed", "diverted", "delayed", "scheduled"):
        assert validated_facts({"status": code}, text).get("status") == "unknown", code


def test_a_delayed_status_on_a_non_english_page_is_kept_from_its_times():
    from assistant.follow.sources.flight_page import validated_facts

    text = "Vuelo ZZ123 2026-11-30 salida prevista 10:00 estimada 10:45"
    raw = {"status": "delayed", "scheduled_departure": at_hm("10:00"), "estimated_departure": at_hm("10:45"),
           "evidence": {"scheduled_departure": "salida prevista 10:00", "estimated_departure": "estimada 10:45"}}
    assert validated_facts(raw, text)["status"] == "delayed"
    assert validated_facts({"status": "delayed"}, text)["status"] == "unknown"


# ---------------------------------------------------------------- S9. a flight with no end: the arrival the page gives ends the watch

@pytest.mark.asyncio
async def test_a_flight_without_an_end_stops_after_the_arrival_the_page_gives():
    clock = FakeClock(BOOKED - 10 * H)
    store = store_for(clock)
    _item, cid = setup(store, clock, ends=None)
    arrival = BOOKED + 4 * H
    src = Scripted("flight_status", [reading(**flight_fields(), estimated_arrival=at_hm("14:00"))])
    runner, _act = make_runner(store, clock, [src])
    await runner.tick()
    assert store.get_check(cid)["window_end"] == pytest.approx(arrival + 1800)
    await at(runner, store, cid, clock, arrival + 1000)
    assert store.get_check(cid)["state"] == "active"
    await at(runner, store, cid, clock, arrival + 1801)
    assert store.get_check(cid)["state"] == "done"


@pytest.mark.asyncio
async def test_a_flight_the_page_no_longer_shows_after_departure_ends_without_a_problem_notice():
    clock = FakeClock(BOOKED - 2 * H)
    store = store_for(clock)
    item, cid = setup(store, clock, ends=None)
    text1 = "ZZ123 2026-11-30 Scheduled 10:00 Gate A1"
    text2 = "AB999 2026-11-30 Scheduled 10:00 Gate A1"
    watchers = FakeWatchers({PAGE_URL: text1})
    ask = FakeAsk(page_answer(gate="A1"), page_answer(gate="A1"))
    page = FlightStatusPage(watchers=watchers, ask=ask, search=search_for(PAGE_URL), clock=clock)
    runner, act = make_runner(store, clock, [page])
    await runner.tick()                                            # the page is found and kept before departure
    assert store.get_item(item.key)["status_page"] == PAGE_URL
    watchers.pages[PAGE_URL] = text2
    for i in range(3):
        await at(runner, store, cid, clock, BOOKED + H + i * 600)  # after departure: three reads in a row without the flight
    assert store.get_check(cid)["state"] == "done"
    assert store.get_item(item.key)["state"] == "done"
    assert act.problems() == []


# ---------------------------------------------------------------- S10. a zoneless time takes the item's zone or the offset of its zoned side

@pytest.mark.asyncio
async def test_a_zoneless_estimate_takes_the_offset_of_the_zoned_schedule():
    clock = FakeClock(BOOKED - 10 * H)
    store = store_for(clock)
    _item, cid = setup(store, clock)
    src = Scripted("flight_status", [reading(status="scheduled", scheduled_departure=at_hm("10:00"),
                                             estimated_departure=f"{DATE}T10:45:00")])
    runner, act = make_runner(store, clock, [src])
    await runner.tick()
    assert act.changes() == ["Flight delayed 45 min"]


@pytest.mark.asyncio
async def test_a_zoneless_time_with_no_zone_anywhere_is_never_told():
    clock = FakeClock(BOOKED - 10 * H)
    store = store_for(clock)
    _item, cid = setup(store, clock)
    src = Scripted("flight_status", [reading(status="scheduled", estimated_departure=f"{DATE}T10:45:00")])
    runner, act = make_runner(store, clock, [src])
    await runner.tick()
    await at(runner, store, cid, clock, BOOKED - 9 * H)
    assert act.changes() == []


@pytest.mark.asyncio
async def test_a_zoneless_time_takes_the_departure_zone_of_the_item():
    clock = FakeClock(BOOKED - 10 * H)
    store = store_for(clock)
    _item, cid = setup(store, clock, refs={"flight": FLIGHT, "date": DATE, "start_zone": "Europe/London"})
    src = Scripted("flight_status", [reading(status="scheduled", scheduled_departure=f"{DATE}T12:00:00",
                                             estimated_departure=f"{DATE}T12:00:00")])
    runner, act = make_runner(store, clock, [src])
    await runner.tick()
    assert len(act.changes()) == 1 and "Departure 10:00 -> 12:00" in act.changes()[0]


# ---------------------------------------------------------------- S7. one test per guard (each goes RED when its guard line is removed)

def test_a_designator_whose_passage_does_not_carry_it_is_dropped():
    from assistant.follow.sources.flight_page import validated_facts

    text = "Gate A1 is shown. ZZ123 is on the board."
    assert "flight_number" not in validated_facts({"flight_number": "ZZ123", "evidence": {"flight_number": "Gate A1 is shown"}}, text)
    assert validated_facts({"flight_number": "ZZ123", "evidence": {"flight_number": "ZZ123 is on the board"}}, text)["flight_number"] == "ZZ123"


def test_a_cancelled_or_diverted_flag_whose_evidence_is_not_on_the_page_is_dropped():
    from assistant.follow.sources.flight_page import validated_facts

    text = "ZZ123 2026-11-30 Scheduled 10:00"
    got = validated_facts({"cancelled": True, "cancelled_quote": "was cancelled", "evidence": {"cancelled": "was cancelled"}}, text)
    assert "cancelled" not in got and got["cancel_confirmed"] is False
    assert "diverted" not in validated_facts({"diverted": True, "evidence": {"diverted": "diverted to another airport"}}, text)


@pytest.mark.asyncio
async def test_a_found_candidate_that_does_not_show_the_flight_is_skipped():
    clock = FakeClock(BOOKED - 10 * H)
    other = "https://status.example.test/other"
    watchers = FakeWatchers({other: "AB999 2026-11-30 Scheduled 10:00 Gate B2",
                             PAGE_URL: "ZZ123 2026-11-30 Scheduled 10:00 Gate A1"})
    ask = FakeAsk(page_answer(gate="B2"), page_answer(gate="A1"))
    page = FlightStatusPage(watchers=watchers, ask=ask, search=search_for(other, PAGE_URL), clock=clock)
    r = await page.read({"flight": FLIGHT, "date": DATE, "may_find": "yes"})
    assert r.ok and r.page == PAGE_URL
    assert page.skips["flight not on the page"] == 1


@pytest.mark.asyncio
async def test_a_found_candidate_with_only_the_flight_is_skipped():
    clock = FakeClock(BOOKED - 10 * H)
    ask = FakeAsk({"flight_number": "ZZ123", "page_owner": "airline", "evidence": {"flight_number": "ZZ123"}})
    page = FlightStatusPage(watchers=FakeWatchers({PAGE_URL: "ZZ123 2026-11-30 Gate A1"}), ask=ask,
                            search=search_for(PAGE_URL), clock=clock)
    r = await page.read({"flight": FLIGHT, "date": DATE, "may_find": "yes"})
    assert r.ok is False and page.skips["no fact besides the flight"] == 1


@pytest.mark.asyncio
async def test_the_app_reads_the_flight_page_through_public_get(tmp_path, monkeypatch):
    from test_agent_profile import app_settings
    from assistant import watchers as watchers_module
    from assistant.server import create_app

    app = create_app(app_settings(tmp_path, scheduler=False), tools=[])
    page = next(s for s in app.state.follow_runner.sources if isinstance(s, FlightStatusPage))
    text = "ZZ123 2026-11-30 Scheduled 10:00 Gate A1"
    plain: list[str] = []
    browsed: list[str] = []

    async def fake_public_get(url: str, **_kw: Any) -> Page:
        plain.append(url)
        return Page(url=url, status=200, content_type="text/html", body=f"<html><body><p>{text}</p></body></html>")

    async def fake_browser(url: str, _label: str) -> Page:
        browsed.append(url)
        return Page(url=url, status=200, content_type="text/html", body="")

    monkeypatch.setattr(watchers_module, "public_get", fake_public_get)
    monkeypatch.setattr(page.watchers, "browser_fetch", fake_browser)
    page.ask = FakeAsk(page_answer(gate="A1"))
    page.search = search_for()
    r = await page.read({"flight": FLIGHT, "date": DATE, "status_page": PAGE_URL})
    assert r.ok and r.fields.get("gate") == "A1"
    assert plain == [PAGE_URL] and browsed == []


# ---------------------------------------------------------------- low: the search takes the query only; an invalid template is warned once

@pytest.mark.asyncio
async def test_the_search_is_called_with_the_query_only():
    clock = FakeClock(BOOKED - 10 * H)
    calls: list[tuple[Any, ...]] = []
    text = "ZZ123 2026-11-30 Scheduled 10:00 Gate A1"

    async def search(query: str) -> tuple[str, list[dict[str, str]]]:   # one argument: no count is passed
        calls.append((query,))
        return "fake-engine", [{"title": "t", "url": PAGE_URL, "snippet": ""}]

    page = FlightStatusPage(watchers=FakeWatchers({PAGE_URL: text}), ask=FakeAsk(page_answer(gate="A1")), search=search, clock=clock)
    r = await page.read({"flight": FLIGHT, "date": DATE, "may_find": "yes"})
    assert r.ok and len(calls) == 1 and page.skips["search failed"] == 0


@pytest.mark.asyncio
async def test_an_invalid_template_is_warned_once(caplog):
    clock = FakeClock(BOOKED - 10 * H)
    text = "ZZ123 2026-11-30 Scheduled 10:00 Gate A1"
    url = "https://status.example.test/flight/ZZ123"
    page = FlightStatusPage(url_template="http://status.example.test/flight/{flight}", watchers=FakeWatchers({url: text}),
                            ask=FakeAsk(page_answer(gate="A1")), search=search_for(url), clock=clock)
    with caplog.at_level(logging.WARNING):
        await page.read({"flight": FLIGHT, "date": DATE, "may_find": "yes"})
        await page.read({"flight": FLIGHT, "date": DATE, "may_find": "yes"})
    warned = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING and "template" in r.getMessage()]
    assert len(warned) == 1 and "status.example.test" not in warned[0]


# ---------------------------------------------------------------- S10 display: a time whose zone is not known says so

@pytest.mark.asyncio
async def test_a_retime_with_zoneless_times_says_the_zone_is_not_known():
    clock = FakeClock(BOOKED - 10 * H)
    store = store_for(clock)
    _item, cid = setup(store, clock)
    naive = lambda hm: f"{DATE}T{hm}:00"  # noqa: E731
    src = Scripted("flight_status", [reading(status="scheduled", scheduled_departure=naive("10:00"), estimated_departure=naive("10:00")),
                                     reading(status="scheduled", scheduled_departure=naive("12:00"), estimated_departure=naive("12:00"))])
    runner, act = make_runner(store, clock, [src])
    await runner.tick()
    await at(runner, store, cid, clock, BOOKED - 9 * H)
    assert len(act.changes()) == 1 and "12:00 (time zone not known)" in act.changes()[0]


# ---------------------------------------------------------------- finding and keeping the status page

def search_for(*urls: str) -> FakeSearch:
    return FakeSearch(*urls)


@pytest.mark.asyncio
async def test_a_status_page_is_found_by_search_and_kept_with_the_item():
    clock = FakeClock(BOOKED - 10 * H)
    store = store_for(clock)
    item, cid = setup(store, clock)
    text = "ZZ123 2026-11-30 Scheduled 10:00 Gate A1"
    search = search_for(PAGE_URL)
    ask = FakeAsk(page_answer(gate="A1", page_owner="airline"))
    page = FlightStatusPage(watchers=FakeWatchers({PAGE_URL: text}), ask=ask, search=search, clock=clock)
    runner, _act = make_runner(store, clock, [page])
    await runner.tick()
    assert len(search.queries) == 1 and FLIGHT in search.queries[0]
    assert store.get_item(item.key)["status_page"] == PAGE_URL


@pytest.mark.asyncio
async def test_a_kept_page_is_read_without_a_new_search():
    clock = FakeClock(BOOKED - 10 * H)
    store = store_for(clock)
    item, cid = setup(store, clock)
    text = "ZZ123 2026-11-30 Scheduled 10:00 Gate A1"
    search = search_for(PAGE_URL)
    ask = FakeAsk(page_answer(gate="A1", page_owner="airline"))
    page = FlightStatusPage(watchers=FakeWatchers({PAGE_URL: text}), ask=ask, search=search, clock=clock)
    runner, _act = make_runner(store, clock, [page])
    await runner.tick()
    await at(runner, store, cid, clock, BOOKED - 9 * H)
    assert len(search.queries) == 1


@pytest.mark.asyncio
async def test_a_page_that_fails_three_times_in_a_row_is_found_again():
    clock = FakeClock(BOOKED - 10 * H)
    store = store_for(clock)
    item, cid = setup(store, clock)
    text = "ZZ123 2026-11-30 Scheduled 10:00 Gate A1"
    search = search_for(PAGE_URL)
    watchers = FakeWatchers({PAGE_URL: text})
    ask = FakeAsk(page_answer(gate="A1", page_owner="airline"))
    page = FlightStatusPage(watchers=watchers, ask=ask, search=search, clock=clock)
    runner, act = make_runner(store, clock, [page])
    await runner.tick()
    watchers.pages.pop(PAGE_URL)                                  # the kept page stops answering
    for i in range(3):
        await at(runner, store, cid, clock, BOOKED - 9 * H + i * H)
    assert store.get_item(item.key)["status_page"] == ""
    watchers.pages[PAGE_URL] = text
    await at(runner, store, cid, clock, BOOKED - 5 * H)
    assert len(search.queries) == 2 and store.get_item(item.key)["status_page"] == PAGE_URL


@pytest.mark.asyncio
async def test_a_find_reads_at_most_two_candidates():
    clock = FakeClock(BOOKED - 10 * H)
    urls = [f"https://status.example.test/c{i}?f=ZZ123" for i in range(4)]
    watchers = FakeWatchers({u: "nothing here" for u in urls})
    ask = FakeAsk({"status": "scheduled", "page_owner": "other", "evidence": {}})
    page = FlightStatusPage(watchers=watchers, ask=ask, search=search_for(*urls), clock=clock)
    r = await page.read({"flight": FLIGHT, "date": DATE, "may_find": "yes"})
    assert r.ok is False
    assert len(watchers.fetched) <= 2


@pytest.mark.asyncio
async def test_a_candidate_must_be_https_and_show_the_dated_flight():
    clock = FakeClock(BOOKED - 10 * H)
    good = "https://status.example.test/flight/ZZ123"
    text = "ZZ123 2026-11-30 Scheduled 10:00 Gate A1"
    watchers = FakeWatchers({good: text, "http://status.example.test/flight/ZZ123": text,
                             "https://status.example.test/other": "AB999 2026-11-30 Scheduled"})
    ask = FakeAsk(page_answer(gate="A1", page_owner="airline"))
    page = FlightStatusPage(watchers=watchers, ask=ask,
                            search=search_for("http://status.example.test/flight/ZZ123", "https://status.example.test/other", good),
                            clock=clock)
    r = await page.read({"flight": FLIGHT, "date": DATE, "may_find": "yes"})
    assert r.ok and r.page == good and r.found is True
    assert "http://status.example.test/flight/ZZ123" not in watchers.fetched
    assert watchers.fetched == ["https://status.example.test/other", good] or watchers.fetched == [good]


@pytest.mark.asyncio
async def test_a_candidate_that_is_neither_the_airline_nor_the_airport_page_is_not_kept():
    clock = FakeClock(BOOKED - 10 * H)
    text = "ZZ123 2026-11-30 Scheduled 10:00 Gate A1"
    url = "https://status.example.test/flight/ZZ123"
    ask = FakeAsk(page_answer(gate="A1", page_owner="other"))
    page = FlightStatusPage(watchers=FakeWatchers({url: text}), ask=ask, search=search_for(url), clock=clock)
    r = await page.read({"flight": FLIGHT, "date": DATE, "may_find": "yes"})
    assert r.ok is False


@pytest.mark.asyncio
async def test_an_invalid_operator_template_is_ignored_and_the_page_is_found():
    clock = FakeClock(BOOKED - 10 * H)
    text = "ZZ123 2026-11-30 Scheduled 10:00 Gate A1"
    url = "https://status.example.test/flight/ZZ123"
    search = search_for(url)
    ask = FakeAsk(page_answer(gate="A1", page_owner="airport"))
    page = FlightStatusPage(url_template="http://status.example.test/flight/{flight}", watchers=FakeWatchers({url: text}),
                            ask=ask, search=search, clock=clock)
    r = await page.read({"flight": FLIGHT, "date": DATE, "may_find": "yes"})
    assert r.ok and len(search.queries) == 1


@pytest.mark.asyncio
async def test_a_valid_operator_template_is_read_without_a_search():
    clock = FakeClock(BOOKED - 10 * H)
    text = "ZZ123 2026-11-30 Scheduled 10:00 Gate A1"
    search = search_for()
    ask = FakeAsk(page_answer(gate="A1"))
    page = FlightStatusPage(url_template=TEMPLATE, watchers=FakeWatchers({PAGE_URL: text}), ask=ask, search=search, clock=clock)
    r = await page.read({"flight": FLIGHT, "date": DATE})
    assert r.ok and search.queries == []


@pytest.mark.asyncio
async def test_a_rescan_keeps_the_found_page_and_a_new_flight_or_date_clears_it():
    clock = FakeClock(BOOKED - 10 * H)
    store = store_for(clock)
    item, _cid = setup(store, clock)
    store.set_status_page(item.key, PAGE_URL)
    store.save_item(item)                                         # the calendar looks again, same flight
    assert store.get_item(item.key)["status_page"] == PAGE_URL
    moved = UpcomingItem(key=item.key, kind="flight", title="Flight", starts_at=BOOKED, ends_at=None, place="",
                         refs={"flight": "ZZ124", "date": DATE}, source="calendar")
    store.save_item(moved)
    assert store.get_item(item.key)["status_page"] == ""


def test_an_old_database_gets_the_status_page_column():
    clock = FakeClock(BOOKED)
    db = sqlite3.connect(":memory:", check_same_thread=False)
    FollowStore(db, clock=clock)
    db.execute("ALTER TABLE follow_items DROP COLUMN status_page")
    FollowStore(db, clock=clock)
    cols = [r[1] for r in db.execute("PRAGMA table_info(follow_items)").fetchall()]
    assert "status_page" in cols


@pytest.mark.asyncio
async def test_the_page_cache_keeps_one_entry_per_flight():
    clock = FakeClock(BOOKED - 10 * H)
    text_a = "ZZ123 2026-11-30 Scheduled 10:00 Gate A1"
    text_b = "ZZ999 2026-11-30 Scheduled Gate C3"
    url_a = PAGE_URL
    url_b = "https://status.example.test/flight/ZZ999?d=2026-11-30"
    watchers = FakeWatchers({url_a: text_a, url_b: text_b})
    ask = FakeAsk({"status": "scheduled", "gate": "A1", "evidence": {"gate": text_a, "status": text_a}},
                  {"status": "scheduled", "gate": "C3", "evidence": {"gate": text_b, "status": text_b}})
    page = FlightStatusPage(url_template=TEMPLATE, watchers=watchers, ask=ask, clock=clock)
    await page.read({"flight": FLIGHT, "date": DATE})
    await page.read({"flight": "ZZ999", "date": DATE})
    await page.read({"flight": FLIGHT, "date": DATE})
    assert len(ask.calls) == 2


# ---------------------------------------------------------------- cadence bands and the failure notice (kept from Revision 0)

@pytest.mark.asyncio
async def test_bands_choose_the_next_read():
    clock = FakeClock(BOOKED - 72 * H)
    arr = BOOKED + 4 * H
    store = store_for(clock)
    item = UpcomingItem(key="cal:fl1", kind="flight", title="Flight ZZ123", starts_at=BOOKED, ends_at=arr, place="",
                        refs={"flight": FLIGHT, "date": DATE}, source="calendar")
    store.save_item(item, plan={"checks": [], "tell": {"on_change": True}}, state="watching")
    src = Scripted("flight_status", [reading(status="scheduled")])
    planner = Planner(model=lambda: None, sources=[src], clock=clock)
    plan = planner.validate({"checks": [{"kind": "flight_status", "refs": {"flight": FLIGHT, "date": DATE}}]}, item)
    ch_plan = plan.checks[0]
    assert ch_plan["window_start"] == pytest.approx(BOOKED - MAX_WINDOW_SECONDS)
    assert ch_plan["window_end"] == pytest.approx(arr + 1800)
    cid = store.save_check(item_key=item.key, kind="flight_status", refs=ch_plan["refs"], fields=ch_plan["fields"],
                           from_offset=ch_plan["from"], until_offset=ch_plan["until"], window_start=clock.now - 60,
                           window_end=ch_plan["window_end"], every_minutes=60, next_at=clock.now)
    runner = FollowRunner(store=store, finder=ItemFinder(tz=UTC), planner=planner, sources=[src], activity=FakeActivity(),
                          jitter=True, clock=clock, tz=UTC)
    await runner.tick()
    assert store.get_check(cid)["next_at"] == pytest.approx(clock.now + 24 * H)
    await at(runner, store, cid, clock, BOOKED - 30 * H)
    assert store.get_check(cid)["next_at"] == pytest.approx(clock.now + H)
    await at(runner, store, cid, clock, BOOKED - 3 * H)
    assert 600 <= store.get_check(cid)["next_at"] - clock.now <= 900
    await at(runner, store, cid, clock, arr + 1800 + 1)
    assert store.get_check(cid)["state"] == "done"


@pytest.mark.asyncio
async def test_three_failed_reads_tell_once_and_keep_watching():
    clock = FakeClock(BOOKED - 20 * H)
    store = store_for(clock)
    _item, cid = setup(store, clock, ends=BOOKED + 7200)
    runner, act = make_runner(store, clock, [Failing()])
    for _ in range(2):
        await runner.tick()
        assert act.problems() == []
        clock.advance(3601)
    await runner.tick()
    assert len(act.problems()) == 1
    assert store.get_check(cid)["state"] == "active"
    for _ in range(3):
        clock.advance(3601)
        await runner.tick()
        assert len(act.problems()) == 1
        assert store.get_check(cid)["state"] == "active"


@pytest.mark.asyncio
async def test_weather_and_page_checks_keep_field_diff_and_max_errors():
    clock = FakeClock(1763500000.0)
    store = store_for(clock)
    item = UpcomingItem(key="cal:w1", kind="event", title="Picnic", starts_at=clock.now + 7200, ends_at=clock.now + 40000,
                        place="Seoul", refs={}, source="calendar")
    store.save_item(item, plan={"checks": [], "tell": {"on_change": True}}, state="watching")
    cid = store.save_check(item_key=item.key, kind="weather", refs={"place": "Seoul"}, fields=["rain_chance"],
                           from_offset="-3h", until_offset="+30m", window_start=clock.now - 60, window_end=clock.now + 39000,
                           every_minutes=60, next_at=clock.now)
    runner, act = make_runner(store, clock, [Failing()])
    for _ in range(4):
        await runner.tick()
        assert store.get_check(cid)["state"] == "active"
        clock.advance(3601)
    await runner.tick()
    assert store.get_check(cid)["state"] == "error"
    assert len(act.notifications) == 1


# ---------------------------------------------------------------- MailPlans.confirm: Claude 2's part (TODO kept as on the base commit)
@pytest.mark.skip(reason="needs p-trip-mail-bookings Revision 1 (MailPlans.confirm) in main; not there yet")
@pytest.mark.asyncio
async def test_a_status_reading_confirms_the_mail_plan_only_for_its_own_flight_and_date():
    """p-trip-mail-bookings Revision 1: flight-watch calls MailPlans.confirm only on its own status reading of the plan's own flight
    and date, when that reading shows a cancellation or a new time. The earlier facts stay in the record; a reading that disagrees
    with a claim leaves the claim as a claim; the owner is told what was read and from where."""
    from assistant.mail_plans import MailPlans  # noqa: F401  (p-trip-mail-bookings Revision 1)
    raise AssertionError("TODO: write when p-trip-mail-bookings Revision 1 is merged")


# ---------------------------------------------------------------- Revision 2, security part: S3, S4, S5

HIT = "https://search.example.test/hit"
FINAL = "https://status.example-air.test/zz123"


class RedirectingWatchers(FakeWatchers):
    """Pages served after a redirect: a request for one address answers a page that says it was reached at another."""

    def __init__(self, redirects: dict[str, str], pages: dict[str, str]) -> None:
        super().__init__(pages)
        self.redirects = redirects

    async def fetch(self, url: str, **_kw: Any) -> Page:
        self.fetched.append(url)
        final = self.redirects.get(url, url)
        text = self.pages.get(url) or self.pages.get(final)
        if text is None:
            return Page(url=final, status=404, content_type="text/html", body="")
        return Page(url=final, status=200, content_type="text/html", body=f"<html><body><p>{text}</p></body></html>")


TEXT = "ZZ123 2026-11-30 Scheduled 10:00 Gate A1"


@pytest.mark.asyncio
async def test_the_model_is_given_the_host_the_page_came_from():
    clock = FakeClock(BOOKED - 10 * H)
    ask = FakeAsk(page_answer(gate="A1"))
    watchers = RedirectingWatchers({HIT: FINAL}, {HIT: TEXT})
    page = FlightStatusPage(watchers=watchers, ask=ask, search=search_for(HIT), clock=clock)
    await page.read({"flight": FLIGHT, "date": DATE, "may_find": "yes"})
    sent = json.loads(ask.calls[0])
    assert sent["page_host"] == "status.example-air.test"          # the final host, not search.example.test
    from assistant.follow.sources.flight_page import SYSTEM
    assert "page_host" in SYSTEM


@pytest.mark.asyncio
async def test_the_final_address_after_a_redirect_is_kept_shown_and_read_next_time():
    clock = FakeClock(BOOKED - 10 * H)
    store = store_for(clock)
    item, cid = setup(store, clock)
    watchers = RedirectingWatchers({HIT: FINAL}, {HIT: TEXT, FINAL: TEXT})
    ask = FakeAsk(page_answer(gate="A1"), page_answer(gate="B2"))
    page = FlightStatusPage(watchers=watchers, ask=ask, search=search_for(HIT), clock=clock)
    runner, act = make_runner(store, clock, [page])
    await runner.tick()
    assert store.get_item(item.key)["status_page"] == FINAL         # the address reached, never the requested one
    watchers.pages[FINAL] = "ZZ123 2026-11-30 Scheduled 10:00 Gate B2"
    await at(runner, store, cid, clock, BOOKED - 8 * H)
    assert watchers.fetched[-1] == FINAL                              # the next read goes to the final address
    assert len(act.changes()) == 1
    assert "status.example-air.test" in act.changes()[0] and "search.example.test" not in act.changes()[0]


@pytest.mark.asyncio
async def test_a_redirect_to_plain_http_is_a_failed_read():
    clock = FakeClock(BOOKED - 10 * H)
    plain = "http://status.example-air.test/zz123"
    watchers = RedirectingWatchers({HIT: plain}, {HIT: TEXT})
    ask = FakeAsk(page_answer(gate="A1"))
    page = FlightStatusPage(watchers=watchers, ask=ask, search=search_for(HIT), clock=clock)
    r = await page.read({"flight": FLIGHT, "date": DATE, "may_find": "yes"})
    assert r.ok is False and ask.calls == [] and page.skips["redirected off https"] == 1
    kept = await page.read({"flight": FLIGHT, "date": DATE, "status_page": HIT})
    assert kept.ok is False and kept.detail == "redirected off https"


def test_a_gate_or_terminal_that_could_hold_a_phone_number_or_a_word_is_dropped():
    from assistant.follow.flight_rules import clean_value
    for bad in ("CALL-0101234567", "0101234567", "A" * 60, "Intl", "AB12", "12345", "A1B2", "1-2"):
        assert clean_value("gate", bad) is None and clean_value("terminal", bad) is None, bad
    for good, shown in (("A11", "A11"), ("T2", "T2"), ("233", "233"), ("B12A", "B12A"), ("E-7", "E-7"), ("S", "S"), ("a 11", "A11")):
        assert clean_value("gate", good) == shown, good
        assert clean_value("terminal", good) == shown, good


@pytest.mark.asyncio
async def test_a_gate_that_is_not_a_gate_shape_is_never_told_from_any_source():
    clock = FakeClock(BOOKED - 3 * H)
    store = store_for(clock)
    _item, cid = setup(store, clock)
    src = Scripted("flight_status", [reading(**flight_fields(gate="A11")), reading(**flight_fields(gate="CALL-0101234567")),
                                     reading(**flight_fields(gate="B12"))])
    runner, act = make_runner(store, clock, [src])
    await runner.tick()
    await at(runner, store, cid, clock, BOOKED - 2 * H)
    assert act.changes() == []                                         # the phone-number-shaped value is dropped, never cut or told
    await at(runner, store, cid, clock, BOOKED - 1 * H)
    assert len(act.changes()) == 1 and "B12" in act.changes()[0]


@pytest.mark.asyncio
async def test_another_flight_number_on_the_page_is_a_failed_read_and_never_told():
    clock = FakeClock(BOOKED - 10 * H)
    text = "YY999 2026-11-30 Scheduled 10:00 ZZ123 Gate A1"
    ans = page_answer(gate="A1")
    ans["flight_number"] = "YY999"
    ans["evidence"]["flight_number"] = "YY999 2026-11-30"
    page = FlightStatusPage(watchers=FakeWatchers({PAGE_URL: text}), ask=FakeAsk(ans), clock=clock)
    r = await page.read({"flight": FLIGHT, "date": DATE, "status_page": PAGE_URL})
    assert r.ok is False and r.detail == "another flight" and page.skips["another flight"] == 1
    found = FlightStatusPage(watchers=FakeWatchers({PAGE_URL: text}), ask=FakeAsk(ans), search=search_for(PAGE_URL), clock=clock)
    assert (await found.read({"flight": FLIGHT, "date": DATE, "may_find": "yes"})).ok is False
    assert found.skips["another flight"] == 1


BOARD = "ZZ123 2026-11-30 10:00 Gate A1 YY999 2026-11-30 11:00 Gate B2 CANCELADO"


@pytest.mark.asyncio
async def test_a_cancelled_quote_from_another_flights_row_does_not_confirm():
    from assistant.follow.sources.flight_page import validated_facts
    raw = {"cancelled": True, "cancelled_quote": "CANCELADO", "scheduled_departure": at_hm("10:00"),
           "evidence": {"cancelled": "CANCELADO", "scheduled_departure": "10:00"}}
    got = validated_facts(raw, BOARD, flight="ZZ123")
    assert got["cancel_confirmed"] is False and "cancelled" not in got
    assert validated_facts({"diverted": True, "evidence": {"diverted": "CANCELADO"}}, BOARD, flight="ZZ123").get("diverted") is None
    # the same words in this flight's own row confirm
    mine = "YY999 2026-11-30 11:00 Gate B2 ZZ123 2026-11-30 10:00 Gate A1 CANCELADO"
    assert validated_facts(raw, mine, flight="ZZ123")["cancel_confirmed"] is True


@pytest.mark.asyncio
async def test_a_cancelled_quote_in_this_flights_passage_confirms_in_any_language():
    from assistant.follow.sources.flight_page import in_flight_passage
    page = "ZZ 123 2026-11-30 10:00 항공편이 결항되었습니다 YY999 11:00 Gate B2"
    assert in_flight_passage("결항되었습니다", page.casefold(), "ZZ123")
    assert in_flight_passage("ZZ 123 2026-11-30 10:00 항공편이 결항되었습니다", page.casefold(), "ZZ123")   # the quote holds the designator
    assert not in_flight_passage("Gate B2", page.casefold(), "ZZ123")                                       # another row
    assert not in_flight_passage("결항되었습니다 " * 40, ("ZZ123 " + "결항되었습니다 " * 40).casefold(), "ZZ123")   # longer than SAYS_MAX
    clock = FakeClock(BOOKED - 10 * H)
    store = store_for(clock)
    _item, cid = setup(store, clock)
    text = "ZZ123 2026-11-30 10:00 항공편이 결항되었습니다"
    ask = FakeAsk({"status": "cancelled", "cancelled": True, "cancelled_quote": "결항되었습니다", "page_owner": "airline",
                   "scheduled_departure": at_hm("10:00"), "evidence": {"cancelled": "결항되었습니다", "scheduled_departure": "10:00"}})
    page_src = FlightStatusPage(url_template=TEMPLATE, watchers=FakeWatchers({PAGE_URL: text}), ask=ask, clock=clock)
    runner, act = make_runner(store, clock, [page_src])
    await runner.tick()
    assert any("cancel" in m.lower() for m in act.changes()) and store.get_item(f"cal:{FLIGHT}")["state"] == "watching"


# ---------------------------------------------------------------- Revision 3 (non-security): the operating carrier is not a fact

def test_the_operating_carrier_is_not_a_fact_and_is_never_told():
    from assistant.follow.flight_rules import FLIGHT_FACTS, FlightTells, FlightWatchState

    assert "operating_carrier" not in FLIGHT_FACTS
    state = FlightWatchState.from_told({"known": {"operating_carrier": "ZZ123"}}, booked_departure=BOOKED)
    out = FlightTells().evaluate(state, {"operating_carrier": "YY999"}, now=BOOKED - 9 * H, departure=BOOKED, tz=UTC)
    assert out.tells == []


def test_the_operating_carrier_is_not_in_the_reader_prompt_or_any_locale():
    import json
    from pathlib import Path

    from assistant.follow.sources.flight_page import SYSTEM, validated_facts

    assert "operating_carrier" not in SYSTEM and "operating carrier" not in SYSTEM.casefold()   # the page owner phrase stays
    got = validated_facts({"operating_carrier": "ZZ123", "evidence": {"operating_carrier": "ZZ123"}}, "ZZ123 2026-11-30 Scheduled",
                          flight="ZZ123")
    assert "operating_carrier" not in got
    locales = Path(__file__).resolve().parents[1] / "src" / "assistant" / "locales"
    for path in sorted(locales.glob("*.json")):
        assert "Operating carrier" not in json.loads(path.read_text(encoding="utf-8")), path.name


# ---------------------------------------------------------------- Revision 3: a tracker's cancelled flag searches as a missing page does

@pytest.mark.asyncio
async def test_an_unconfirmed_tracker_cancellation_searches_no_more_often_than_a_missing_page():
    clock = FakeClock(BOOKED - 10 * H)
    store = store_for(clock)
    item, cid = setup(store, clock)
    tracker = Scripted("flight_status", [reading(status="cancelled", cancelled=True, cancel_confirmed=False)])
    search = search_for("https://status.example.test/none?f=ZZ123")
    page = FlightStatusPage(watchers=FakeWatchers({}), ask=FakeAsk({"status": "scheduled"}), search=search, clock=clock)
    runner, act = make_runner(store, clock, [tracker, page])
    for i in range(20):
        await at(runner, store, cid, clock, BOOKED - 10 * H + i * 600)
    assert 1 <= len(search.queries) <= 7          # the first read, then every third read: as a missing page is searched
    assert act.changes() == [] and store.get_item(item.key)["state"] == "watching"


@pytest.mark.asyncio
async def test_a_status_page_found_to_check_a_tracker_cancellation_is_kept_with_the_item():
    clock = FakeClock(BOOKED - 10 * H)
    store = store_for(clock)
    item, cid = setup(store, clock)
    url_a = "https://status.example.test/a?f=ZZ123"
    text = "ZZ123 2026-11-30 Scheduled 10:00 Gate A1"
    tracker = Scripted("flight_status", [reading(status="cancelled", cancelled=True, cancel_confirmed=False)])
    page = FlightStatusPage(watchers=FakeWatchers({url_a: text}), ask=FakeAsk(page_answer(gate="A1")), search=search_for(url_a),
                            clock=clock)
    runner, _act = make_runner(store, clock, [tracker, page])
    await runner.tick()
    assert store.get_item(item.key)["status_page"] == url_a


# ---------------------------------------------------------------- Revision 3 (S-b): an arrival before the booked departure is not accepted

@pytest.mark.asyncio
async def test_an_arrival_before_the_booked_departure_does_not_end_the_watch():
    clock = FakeClock(BOOKED - 10 * H)
    store = store_for(clock)
    _item, cid = setup(store, clock, ends=None)
    src = Scripted("flight_status", [reading(**flight_fields(), estimated_arrival=at_hm("08:00"))])
    runner, _act = make_runner(store, clock, [src])
    await runner.tick()
    assert store.get_check(cid)["window_end"] == pytest.approx(BOOKED + 2 * 86400)   # the setup's end, not 08:30 plus the tail


@pytest.mark.asyncio
async def test_a_landed_page_with_an_arrival_before_the_booked_departure_does_not_end_the_watch():
    clock = FakeClock(BOOKED - 10 * H)
    store = store_for(clock)
    item, _cid = setup(store, clock)
    text = "ZZ123 2026-11-30 Landed 08:00 10:00"
    ans = {"status": "landed", "scheduled_departure": at_hm("10:00"), "actual_arrival": at_hm("08:00"), "page_owner": "airline",
           "evidence": {"status": "Landed", "scheduled_departure": "10:00", "actual_arrival": "08:00"}}
    page = FlightStatusPage(url_template=TEMPLATE, watchers=FakeWatchers({PAGE_URL: text}), ask=FakeAsk(ans), clock=clock)
    runner, _act = make_runner(store, clock, [page])
    await runner.tick()
    assert store.get_item(item.key)["state"] == "watching"


# ---------------------------------------------------------------- Revision 3 (S-e): the watch closes at its end plus the tail

def test_a_flight_with_an_end_closes_its_watch_thirty_minutes_after_the_end():
    assert item_end_time({"starts_at": BOOKED, "ends_at": BOOKED + 4 * H, "kind": "flight"}) == pytest.approx(BOOKED + 4 * H + 1800)


@pytest.mark.asyncio
async def test_a_flight_with_an_end_is_still_watched_inside_the_tail():
    clock = FakeClock(BOOKED - 10 * H)
    store = store_for(clock)
    item, cid = setup(store, clock, ends=BOOKED + 4 * H)
    runner, _act = make_runner(store, clock, [Scripted("flight_status", [reading(**flight_fields())])])
    await runner.tick()
    await at(runner, store, cid, clock, BOOKED + 4 * H + 1000)
    assert store.get_item(item.key)["state"] == "watching"
    await at(runner, store, cid, clock, BOOKED + 4 * H + 1801)
    assert store.get_item(item.key)["state"] == "done"


# ---------------------------------------------------------------- Revision 3 (S-f): after the departure with no end known, hourly

def test_after_the_departure_with_no_end_known_a_flight_is_read_hourly():
    from assistant.follow.runner import flight_next_at

    now = BOOKED + 2 * H
    assert flight_next_at(BOOKED, now, end_known=False) == pytest.approx(now + 3600)
    assert flight_next_at(BOOKED, now, end_known=True) == pytest.approx(now + 600, abs=300)   # the 10-15 minute band, as before


@pytest.mark.asyncio
async def test_a_flight_with_no_end_known_is_read_hourly_after_the_departure():
    clock = FakeClock(BOOKED - 2 * H)
    store = store_for(clock)
    _item, cid = setup(store, clock, ends=None)
    runner, _act = make_runner(store, clock, [Scripted("flight_status", [reading(**flight_fields())])])
    await runner.tick()
    await at(runner, store, cid, clock, BOOKED + H)
    assert store.get_check(cid)["next_at"] == pytest.approx(BOOKED + 2 * H)


# ---------------------------------------------------------------- Revision 3 (low): not-on-page reads must be three in a row

@pytest.mark.asyncio
async def test_a_not_on_page_read_after_two_network_failures_is_not_one_of_three_in_a_row():
    from assistant.follow.sources.flight_page import NOT_ON_PAGE

    clock = FakeClock(BOOKED - 2 * H)
    store = store_for(clock)
    item, cid = setup(store, clock, ends=None)
    fail = Reading(fields={}, ok=False, detail="could not read")
    off = Reading(fields={}, ok=False, detail=NOT_ON_PAGE)
    runner, _act = make_runner(store, clock, [Scripted("flight_status", [fail, fail, off, off, off])])
    times = [BOOKED + H + i * 600 for i in range(5)]
    for t in times[:4]:
        await at(runner, store, cid, clock, t)
        assert store.get_item(item.key)["state"] == "watching"
    await at(runner, store, cid, clock, times[4])
    assert store.get_item(item.key)["state"] == "done"


# ---------------------------------------------------------------- Revision 3 (low): the mutants the review found, each killed by a test

def test_https_addresses_with_a_user_name_or_another_port_are_not_read():
    from assistant.follow.sources.flight_page import https_host

    assert https_host("https://status.example.test/a") == "status.example.test"
    assert https_host("https://status.example.test:443/a") == "status.example.test"
    for bad in ("https://user@status.example.test/a", "https://user:pw@status.example.test/a",
                "https://status.example.test:8443/a", "http://status.example.test/a", "https:///a"):
        assert https_host(bad) is None, bad


@pytest.mark.asyncio
async def test_a_kept_page_is_shown_at_the_address_it_was_reached_at():
    clock = FakeClock(BOOKED - 10 * H)
    final = "https://search.example.test/zz123-final"
    watchers = RedirectingWatchers({HIT: final}, {HIT: TEXT, final: TEXT})
    page = FlightStatusPage(watchers=watchers, ask=FakeAsk(page_answer(gate="A1")), clock=clock)
    r = await page.read({"flight": FLIGHT, "date": DATE, "status_page": HIT})
    assert r.ok is True and r.page == final


@pytest.mark.asyncio
async def test_the_same_text_served_from_another_host_is_read_again():
    clock = FakeClock(BOOKED - 10 * H)
    ask = FakeAsk({"status": "scheduled"}, {"status": "scheduled"})
    page = FlightStatusPage(ask=ask, clock=clock)
    await page._extract(FLIGHT, DATE, TEXT, PAGE_URL, BOOKED, served_from="https://status.example.test/a")
    await page._extract(FLIGHT, DATE, TEXT, PAGE_URL, BOOKED, served_from="https://status.example.test/a")
    assert len(ask.calls) == 1                                   # the same host: answered from the cache
    await page._extract(FLIGHT, DATE, TEXT, PAGE_URL, BOOKED, served_from="https://other.example.test/a")
    assert len(ask.calls) == 2                                   # another host: the model reads it again


@pytest.mark.asyncio
async def test_a_find_drops_the_answers_of_other_addresses_and_keeps_the_kept_one():
    clock = FakeClock(BOOKED - 10 * H)
    url_new = "https://status.example.test/new?f=ZZ123"
    url_keep = "https://status.example.test/keep?f=ZZ123"
    url_old = "https://status.example.test/old?f=ZZ123"
    page = FlightStatusPage(watchers=FakeWatchers({}), ask=FakeAsk({"status": "scheduled"}), search=search_for(url_new), clock=clock)
    page._last[(FLIGHT, DATE)] = {url_old: ("d", {"fields": {}, "owner": "other"}), url_keep: ("d", {"fields": {}, "owner": "other"})}
    await page._find(FLIGHT, DATE, clock.now, keep=url_keep)
    assert set(page._last[(FLIGHT, DATE)]) == {url_keep}


def test_an_arrival_years_after_departure_is_not_an_arrival():
    """Only the clock time of an arrival is grounded on the page: a wrong year must not stretch the watch past its longest window."""
    from datetime import datetime, timezone
    from assistant.follow.plan import MAX_WINDOW_SECONDS
    from assistant.follow.runner import arrival_of
    departs = datetime(2026, 11, 30, 1, 0, tzinfo=timezone.utc).timestamp()
    assert arrival_of({"scheduled_arrival": "2030-01-01T12:00:00+00:00"}, departs) is None
    assert arrival_of({"estimated_arrival": "2030-01-01T12:00:00+00:00", "scheduled_arrival": "2026-11-30T03:00:00+00:00"}, departs) \
        == datetime(2026, 11, 30, 3, 0, tzinfo=timezone.utc).timestamp()
    assert arrival_of({"scheduled_arrival": "2026-11-30T03:00:00+00:00"}, departs) == departs + 7200
    assert arrival_of({"scheduled_arrival": "2026-11-30T03:00:00+00:00"}, departs + MAX_WINDOW_SECONDS) is None
