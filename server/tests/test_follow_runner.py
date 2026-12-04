"""Tests for FollowRunner: execution loop, field comparison, quiet hours, and cutoff rules."""

from __future__ import annotations

import sqlite3
from typing import Any

import pytest
from zoneinfo import ZoneInfo

from assistant.event_kinds import EventKinds
from assistant.follow.checks import Reading, Source
from assistant.follow.items import ItemFinder, UpcomingItem
from assistant.follow.plan import FollowPlan, Planner
from assistant.follow.runner import FollowRunner, ahead_key, format_change_line
from assistant.follow.store import FollowStore
from care_judge import FactsJudge
from notify_fake import FakeRules
from assistant.providers.types import Done, TextDelta


def flights() -> EventKinds:
    """The main model's judgement, scripted: every calendar event of these tests is a flight that needs care."""
    return EventKinds(FactsJudge(always=True, default_kind="flight"))


FLIGHT_CHECK_ANSWER = ('{"checks": [{"kind": "flight_status", "refs": {"flight": "KE123"}, "from": "-3h", "until": "+30m", '
                       '"every_minutes": 10}], "tell": {"lead": ["-1d", "-3h"], "on_change": true}}')


def flight_answer_planner(sources: list, clock: Any) -> Planner:
    async def fake_stream(_provider, _req, **_kw):
        yield TextDelta(text=FLIGHT_CHECK_ANSWER)
        yield Done(finish_reason="stop")

    return Planner(stream_fn=fake_stream, model=lambda: ("agy", "m"), sources=sources, clock=clock)


class ScriptedFlightSource(Source):
    kind = "flight_status"

    def __init__(self, readings: list[dict[str, str]] | None = None):
        self._readings = list(readings or [])
        self._idx = 0
        self.call_count = 0

    def available(self) -> bool:
        return True

    def covers(self, refs: dict[str, str]) -> bool:
        return "flight" in refs

    def set_next(self, fields: dict[str, str]) -> None:
        self._readings.append(fields)

    async def read(self, refs: dict[str, str]) -> Reading:
        self.call_count += 1
        if self._idx < len(self._readings):
            fields = self._readings[self._idx]
            self._idx += 1
            return Reading(fields=fields, ok=True)
        if self._readings:
            return Reading(fields=self._readings[-1], ok=True)
        return Reading(fields={}, ok=False, detail="no readings configured")


class FailingSource(Source):
    kind = "flight_status"

    def __init__(self):
        self.call_count = 0

    def available(self) -> bool:
        return True

    def covers(self, refs: dict[str, str]) -> bool:
        return True

    async def read(self, refs: dict[str, str]) -> Reading:
        self.call_count += 1
        return Reading(fields={}, ok=False, detail="network connection timeout")


class FakeActivity:
    def __init__(self):
        self.notifications: list[tuple[str, str, str]] = []

    def notify(self, note_type: str, title: str, detail: str, push: bool = False):
        self.notifications.append((note_type, title, detail))


class FakeClock:
    def __init__(self, start: float = 1763500000.0):
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> float:
        self.now += seconds
        return self.now


@pytest.mark.asyncio
async def test_whole_loop_gate_change_notification():
    clock = FakeClock(1763500000.0)
    db = sqlite3.connect(":memory:", check_same_thread=False)
    store = FollowStore(db, clock=clock)
    activity = FakeActivity()

    # Flight item starts in 2 hours
    flight_item = UpcomingItem(
        key="cal:flight-ke123",
        kind="flight",
        title="Flight KE123 to Tokyo",
        starts_at=clock.now + 7200,
        ends_at=clock.now + 14400,
        place="Incheon Airport T2",
        refs={"flight": "KE123", "date": "2026-11-20"},
        source="calendar",
    )

    finder = ItemFinder(calendar=lambda: [{
        "id": "flight-ke123",
        "title": "Flight KE123 to Tokyo",
        "start": flight_item.starts_at,
        "end": flight_item.ends_at,
        "where": flight_item.place,
    }], tz=ZoneInfo("UTC"), kinds=flights())

    # Initial reading: gate A11, departure 14:05, on_time
    flight_source = ScriptedFlightSource([
        {"gate": "A11", "departure_time": "14:05", "status": "on_time"},
    ])

    planner = flight_answer_planner([flight_source], clock)
    runner = FollowRunner(
        store=store,
        finder=finder,
        planner=planner,
        sources=[flight_source],
        activity=activity,
        jitter=False,
        clock=clock,
    )

    # Tick 1: item planned, check created, initial reading fetched (gate A11)
    await runner.tick()
    assert len(activity.notifications) == 0
    item = store.get_item("cal:flight-ke123")
    assert item is not None
    assert item["state"] == "watching"
    checks = store.list_checks(item_key="cal:flight-ke123")
    assert len(checks) == 1
    assert checks[0]["state"] == "active"

    # Advance clock by 10 minutes (next check interval)
    clock.advance(900)
    # Next reading has gate changed: A11 -> A6!
    flight_source.set_next({"gate": "A6", "departure_time": "14:05", "status": "on_time"})

    # Tick 2: gate change detected!
    await runner.tick()
    assert len(activity.notifications) == 1
    note_type, title, detail = activity.notifications[0]
    assert note_type == "follow_change"
    assert title == "Flight KE123 to Tokyo"
    assert "A6" in detail

    # Advance clock by 10 minutes again
    clock.advance(900)
    # Next reading is the SAME: gate A6 again
    flight_source.set_next({"gate": "A6", "departure_time": "14:05", "status": "on_time"})

    # Tick 3: same reading again -> nothing told!
    await runner.tick()
    assert len(activity.notifications) == 1  # Still exactly 1 notification!


@pytest.mark.asyncio
async def test_flight_failures_tell_once_and_are_not_stopped():
    clock = FakeClock(1763500000.0)
    db = sqlite3.connect(":memory:", check_same_thread=False)
    store = FollowStore(db, clock=clock)
    activity = FakeActivity()

    flight_item = UpcomingItem(
        key="cal:failing-flight",
        kind="flight",
        title="Flight OZ101",
        starts_at=clock.now + 7200,
        ends_at=clock.now + 14400,
        place="Incheon",
        refs={"flight": "OZ101"},
        source="calendar",
    )

    finder = ItemFinder(calendar=lambda: [{
        "id": "failing-flight",
        "title": "Flight OZ101",
        "start": flight_item.starts_at,
        "end": flight_item.ends_at,
    }], kinds=flights())

    failing_source = FailingSource()
    planner = flight_answer_planner([failing_source], clock)
    runner = FollowRunner(
        store=store,
        finder=finder,
        planner=planner,
        sources=[failing_source],
        activity=activity,
        jitter=False,
        clock=clock,
    )

    # Tick 1: planned and 1st error
    await runner.tick()
    check = store.list_checks(item_key="cal:failing-flight")[0]
    assert check["consecutive_errors"] == 1
    assert check["state"] == "active"
    assert len(activity.notifications) == 0

    # Error 2: nothing told yet
    clock.advance(900)
    await runner.tick()
    assert len(activity.notifications) == 0

    # 3rd failed read in a row: told once, and the check is NOT stopped (a flight is watched until its window ends)
    clock.advance(900)
    await runner.tick()
    assert len(activity.notifications) == 1
    note_type, title, detail = activity.notifications[0]
    assert note_type == "follow_problem"
    assert title == "Flight OZ101"
    assert "keep trying" in detail.lower()
    check = store.list_checks(item_key="cal:failing-flight")[0]
    assert check["state"] == "active"

    # 4th and 5th failures: still watched, still only one notice
    for _ in range(2):
        clock.advance(900)
        await runner.tick()
    assert store.list_checks(item_key="cal:failing-flight")[0]["state"] == "active"
    assert len(activity.notifications) == 1

    # later ticks: no second notice
    clock.advance(900)
    await runner.tick()
    assert len(activity.notifications) == 1


@pytest.mark.asyncio
async def test_window_end_stops_quietly():
    clock = FakeClock(1763500000.0)
    db = sqlite3.connect(":memory:", check_same_thread=False)
    store = FollowStore(db, clock=clock)
    activity = FakeActivity()

    # Event starts at now + 1800, window ends at now + 3600
    flight_item = UpcomingItem(
        key="cal:expiring-flight",
        kind="flight",
        title="Flight KE999",
        starts_at=clock.now + 1800,
        ends_at=clock.now + 3600,
        place="Incheon",
        refs={"flight": "KE999"},
        source="calendar",
    )

    finder = ItemFinder(calendar=lambda: [{
        "id": "expiring-flight",
        "title": "Flight KE999",
        "start": flight_item.starts_at,
        "end": flight_item.ends_at,
    }], kinds=flights())

    flight_source = ScriptedFlightSource([{"gate": "B2", "status": "on_time"}])
    planner = flight_answer_planner([flight_source], clock)
    runner = FollowRunner(
        store=store,
        finder=finder,
        planner=planner,
        sources=[flight_source],
        activity=activity,
        jitter=False,
        clock=clock,
    )

    await runner.tick()
    check = store.list_checks(item_key="cal:expiring-flight")[0]
    assert check["state"] == "active"

    # Fast forward past window_end
    clock.advance(7200)
    await runner.tick()

    # Check is stopped quietly: state becomes done, no notification sent
    check = store.list_checks(item_key="cal:expiring-flight")[0]
    assert check["state"] == "done"
    item = store.get_item("cal:expiring-flight")
    assert item["state"] == "done"
    assert len(activity.notifications) == 0


@pytest.mark.asyncio
async def test_quiet_hours_holds_changes_except_near_start():
    clock = FakeClock(1763500000.0)
    db = sqlite3.connect(":memory:", check_same_thread=False)
    store = FollowStore(db, clock=clock)
    activity = FakeActivity()

    # Flight starts 4 hours from now (farther than NOW_WINDOW = 3h)
    flight_item = UpcomingItem(
        key="cal:quiet-flight",
        kind="flight",
        title="Flight KE777 to Osaka",
        starts_at=clock.now + 4 * 3600,
        ends_at=clock.now + 8 * 3600,
        place="Incheon",
        refs={"flight": "KE777"},
        source="calendar",
    )

    finder = ItemFinder(calendar=lambda: [{
        "id": "quiet-flight",
        "title": "Flight KE777 to Osaka",
        "start": flight_item.starts_at,
        "end": flight_item.ends_at,
    }], kinds=flights())

    flight_source = ScriptedFlightSource([
        {"gate": "C1", "departure_time": "08:00", "status": "on_time"},
    ])

    class FakeProactive:
        def __init__(self):
            self.awake_state = False

        def awake(self, _ts: float) -> bool:
            return self.awake_state

    proactive = FakeProactive()
    planner = flight_answer_planner([flight_source], clock)

    async def custom_plan(item, _prefs=""):
        return planner.validate({
            "checks": [{
                "kind": "flight_status",
                "refs": dict(item.refs),
                "fields": ["gate", "departure_time", "status"],
                "from": "-5h",
                "until": "+30m",
                "every_minutes": 10,
            }],
        }, item)

    planner.plan = custom_plan
    runner = FollowRunner(
        store=store,
        finder=finder,
        planner=planner,
        sources=[flight_source],
        activity=activity,
        proactive=proactive,
        jitter=False,
        clock=clock,
    )

    # 1. Baseline reading
    await runner.tick()

    # 2. Gate changes during quiet hours (awake=False) and > 3h before flight
    clock.advance(900)
    flight_source.set_next({"gate": "C9", "departure_time": "08:00", "status": "on_time"})
    await runner.tick()

    # Notification should be held because it's quiet hours and > 3h away
    assert len(activity.notifications) == 0

    # 3. User wakes up (awake becomes True)
    proactive.awake_state = True
    clock.advance(900)
    await runner.tick()

    # Notification delivered!
    assert len(activity.notifications) == 1
    assert "C9" in activity.notifications[0][2]


@pytest.mark.asyncio
async def test_lead_reminders_fire_once_each_and_done_after_end():
    start_ts = 1763500000.0
    clock = FakeClock(start_ts)
    db = sqlite3.connect(":memory:", check_same_thread=False)
    db.executescript("CREATE TABLE IF NOT EXISTS messages (id INTEGER PRIMARY KEY, role TEXT);")
    store = FollowStore(db, clock=clock)
    activity = FakeActivity()

    # Event starts in 2 days, ends 2 hours after start
    item_start = start_ts + 2 * 86400
    item_end = item_start + 7200
    item = UpcomingItem(
        key="cal:trip-tokyo",
        kind="trip",
        title="Flight ICN-HND",
        starts_at=item_start,
        ends_at=item_end,
        place="Haneda",
        refs={"dest": "Tokyo"},
        source="calendar",
    )

    finder = ItemFinder(calendar=lambda: [{
        "id": "trip-tokyo",
        "title": "Flight ICN-HND",
        "start": item_start,
        "end": item_end,
        "where": "Haneda",
    }], tz=ZoneInfo("UTC"), kinds=flights())

    planner = Planner(sources=[], clock=clock)

    async def custom_plan(_item, _prefs=""):
        return FollowPlan(
            checks=[],
            prep=[],
            tell={"lead": ["-1d", "-3h"], "on_change": True},
        )

    planner.plan = custom_plan
    runner = FollowRunner(
        store=store,
        finder=finder,
        planner=planner,
        sources=[],
        activity=activity,
        jitter=False,
        clock=clock,
    )

    # 1. Initial tick at start_ts (2 days before)
    await runner.tick()
    saved = store.get_item("cal:trip-tokyo")
    assert saved is not None
    assert saved["state"] == "watching"
    assert len(activity.notifications) == 0

    # 2. Advance to 1 day before (-1d)
    clock.advance(86400 + 60)  # now is start - 1d + 60s
    await runner.tick()
    assert len(activity.notifications) == 1
    n1_type, n1_title, n1_detail = activity.notifications[0]
    assert n1_type == "follow_reminder"
    assert n1_title == "Flight ICN-HND"
    assert "Flight ICN-HND" in n1_detail
    assert "Haneda" in n1_detail

    # Tick again: first lead does NOT fire again
    clock.advance(600)
    await runner.tick()
    assert len(activity.notifications) == 1

    # 3. Advance to 3 hours before (-3h)
    # Total elapsed so far: 86460 + 600 = 87060s. Need to reach 2*86400 - 3*3600 = 162000s.
    clock.advance(162000 - 87060 + 60)
    await runner.tick()
    assert len(activity.notifications) == 2
    n2_type, n2_title, n2_detail = activity.notifications[1]
    assert n2_type == "follow_reminder"
    assert n2_title == "Flight ICN-HND"
    assert "Flight ICN-HND" in n2_detail

    # Still watching
    saved = store.get_item("cal:trip-tokyo")
    assert saved["state"] == "watching"

    # 4. Advance past ends_at and the 30-minute tail (a flight's watch closes FLIGHT_TAIL after its end, Revision 3 S-e)
    # Total elapsed so far: 162060s. item_end is 2*86400 + 7200 = 180000s, the watch closes at 181800s.
    clock.advance(181800 - 162060 + 100)
    await runner.tick()

    # Item is now done! No extra notifications after the end
    saved = store.get_item("cal:trip-tokyo")
    assert saved["state"] == "done"
    assert len(activity.notifications) == 2


class FakeWorkers:
    def __init__(self):
        self.delegated: list[dict[str, Any]] = []
        self._jobs: dict[str, dict[str, Any]] = {}
        self._counter = 0

    async def delegate(self, args: dict[str, Any]) -> str:
        self._counter += 1
        wid = f"w{self._counter:03d}"
        self.delegated.append(dict(args))
        self._jobs[wid] = {"id": wid, "status": "running", "task": args.get("task"), "kind": args.get("kind")}
        return f"Handed off; you will hear back when it is done. (job {wid}: {args.get('kind', 'general')}, up to 10 steps / 5 min)"

    def get(self, wid: str) -> dict[str, Any] | None:
        return self._jobs.get(wid)

    def finish_job(self, wid: str, status: str = "done") -> None:
        if wid in self._jobs:
            self._jobs[wid]["status"] = status


@pytest.mark.asyncio
async def test_prep_completion_notices_done_and_failed():
    start_ts = 1763500000.0
    clock = FakeClock(start_ts)
    db = sqlite3.connect(":memory:", check_same_thread=False)
    db.executescript("CREATE TABLE IF NOT EXISTS messages (id INTEGER PRIMARY KEY, role TEXT);")
    store = FollowStore(db, clock=clock)
    activity = FakeActivity()
    workers = FakeWorkers()

    item_start = start_ts + 2 * 86400
    item = UpcomingItem(
        key="cal:flight-notice-test",
        kind="flight",
        title="Flight KE123",
        starts_at=item_start,
        ends_at=item_start + 7200,
        place="Incheon",
        refs={"flight": "KE123"},
        source="calendar",
    )

    store.save_item(
        item,
        plan={"checks": [], "prep": [{"what": "online check-in", "when": "-24h"}], "tell": {}},
        state="watching",
        prep=[{"what": "online check-in", "when": "-24h", "state": "later", "needs": ["browser"]}],
    )

    runner = FollowRunner(
        store=store,
        finder=ItemFinder(tz=ZoneInfo("UTC")),
        planner=Planner(sources=[], clock=clock),
        sources=[],
        activity=activity,
        workers=workers,
        jitter=False,
        clock=clock,
    )

    # 1. a job started before (state running): the runner only follows it
    await workers.delegate({"task": "check in", "kind": "browser"})
    job_id = list(workers._jobs)[-1]
    store.update_item("cal:flight-notice-test", prep=[{"what": "online check-in", "when": "-24h", "state": "running", "job_id": job_id,
                                                       "started_at": clock.now}])
    clock.advance(86400 + 60)
    await runner.tick()
    assert len(activity.notifications) == 0
    saved = store.get_item("cal:flight-notice-test")
    assert saved["prep"][0]["state"] == "running"

    # 2. Worker finishes as done -> send ONE follow_done notice
    workers.finish_job(job_id, "done")
    clock.advance(60)
    await runner.tick()

    saved = store.get_item("cal:flight-notice-test")
    assert saved["prep"][0]["state"] == "done"
    assert len(activity.notifications) == 1
    n_type, n_title, n_detail = activity.notifications[0]
    assert n_type == "follow_done"
    assert n_title == "Flight KE123"
    assert "Flight KE123: online check-in done ahead" in n_detail or "미리 해 뒀어요" in n_detail

    # 3. Next tick: no double notice!
    clock.advance(600)
    await runner.tick()
    assert len(activity.notifications) == 1

    # 4. Failed prep job sends follow_problem notice
    item2 = UpcomingItem(
        key="cal:hotel-fail-test",
        kind="stay",
        title="Hotel Booking",
        starts_at=item_start,
        ends_at=item_start + 7200,
        place="Tokyo",
        refs={},
        source="calendar",
    )
    store.save_item(
        item2,
        plan={"checks": [], "prep": [{"what": "confirm booking", "when": "-24h"}], "tell": {}},
        state="watching",
        prep=[{"what": "confirm booking", "when": "-24h", "state": "later", "needs": []}],
    )

    # the second job was started before (state running)
    await workers.delegate({"task": "confirm booking", "kind": "general"})
    job2_id = list(workers._jobs)[-1]
    store.update_item("cal:hotel-fail-test", prep=[{"what": "confirm booking", "when": "-24h", "state": "running", "job_id": job2_id,
                                                    "started_at": clock.now}])
    await runner.tick()
    saved2 = store.get_item("cal:hotel-fail-test")
    assert saved2["prep"][0]["state"] == "running"

    # Finish worker with failure
    workers.finish_job(job2_id, "failed")
    clock.advance(60)
    await runner.tick()

    saved2 = store.get_item("cal:hotel-fail-test")
    assert saved2["prep"][0]["state"] == "failed"
    assert len(activity.notifications) == 2
    n2_type, n2_title, n2_detail = activity.notifications[1]
    assert n2_type == "follow_problem"
    assert n2_title == "Hotel Booking"
    assert "preparation failed" in n2_detail or "준비에 실패했어요" in n2_detail

    # 5. Next tick: no double notice for failed prep either
    clock.advance(600)
    await runner.tick()
    assert len(activity.notifications) == 2


@pytest.mark.asyncio
async def test_prep_done_quiet_hours():
    start_ts = 1763500000.0
    clock = FakeClock(start_ts)
    db = sqlite3.connect(":memory:", check_same_thread=False)
    db.executescript("CREATE TABLE IF NOT EXISTS messages (id INTEGER PRIMARY KEY, role TEXT);")
    store = FollowStore(db, clock=clock)
    activity = FakeActivity()
    workers = FakeWorkers()

    # Event starts in 2 days (outside 3h NOW_WINDOW)
    item_start = start_ts + 2 * 86400
    item = UpcomingItem(
        key="cal:quiet-flight",
        kind="flight",
        title="Flight KE123",
        starts_at=item_start,
        ends_at=item_start + 7200,
        place="Incheon",
        refs={"flight": "KE123"},
        source="calendar",
    )
    store.save_item(
        item,
        plan={"checks": [], "prep": [{"what": "online check-in", "when": "-24h"}], "tell": {}},
        state="watching",
        prep=[{"what": "online check-in", "when": "-24h", "state": "later", "needs": ["browser"]}],
    )

    runner = FollowRunner(
        store=store,
        finder=ItemFinder(tz=ZoneInfo("UTC")),
        planner=Planner(sources=[], clock=clock),
        sources=[],
        activity=activity,
        workers=workers,
        jitter=False,
        clock=clock,
    )

    # User is asleep
    awake = False
    runner.is_awake = lambda _ts: awake

    # a job started before (state running)
    await workers.delegate({"task": "check in", "kind": "browser"})
    job_id = list(workers._jobs)[-1]
    store.update_item("cal:quiet-flight", prep=[{"what": "online check-in", "when": "-24h", "state": "running", "job_id": job_id,
                                                 "started_at": clock.now}])
    clock.advance(86400 + 60)
    await runner.tick()
    saved = store.get_item("cal:quiet-flight")

    # Worker finishes while user is asleep
    workers.finish_job(job_id, "done")
    clock.advance(60)
    await runner.tick()

    # Notice is held due to quiet hours!
    assert len(activity.notifications) == 0
    assert store.get_item("cal:quiet-flight")["prep"][0]["state"] == "done"   # the read is shown at once
    assert store.get_item("cal:quiet-flight")["prep"][0]["told"] is False      # the notice is still owed

    # User wakes up -> notice delivered
    awake = True
    clock.advance(60)
    await runner.tick()
    assert len(activity.notifications) == 1
    assert activity.notifications[0][0] == "follow_done"


@pytest.mark.asyncio
async def test_a_calendar_item_the_owner_removed_is_not_planned_again_but_a_moved_one_is():
    clock = FakeClock(1763500000.0)
    db = sqlite3.connect(":memory:", check_same_thread=False)
    store = FollowStore(db, clock=clock)
    event = {"id": "flight-ke123", "title": "Flight KE123 to Tokyo", "start": clock.now + 7200, "end": clock.now + 14400,
             "where": "Incheon Airport T2"}
    finder = ItemFinder(calendar=lambda: [dict(event)], tz=ZoneInfo("UTC"), kinds=flights())
    flight_source = ScriptedFlightSource([{"gate": "A11", "status": "on_time"}])
    runner = FollowRunner(store=store, finder=finder, planner=flight_answer_planner([flight_source], clock),
                          sources=[flight_source], activity=FakeActivity(), jitter=False, clock=clock)
    await runner.tick()
    assert store.get_item("cal:flight-ke123") is not None

    store.remove_item("cal:flight-ke123")
    clock.advance(3600)
    finder.calendar = lambda: [dict(event)]
    await runner.tick()
    assert store.get_item("cal:flight-ke123") is None   # the calendar still shows it: not put back

    event["start"] = event["start"] + 86400                # the event is moved to another day: it is a new thing to follow
    clock.advance(3600)
    await runner.tick()
    assert store.get_item("cal:flight-ke123") is not None


EMPTY_DEFAULT_PLAN = {"checks": [], "prep": [], "tell": {"on_change": True}}
GOOD_LEADS_ANSWER = '{"checks": [], "prep": [], "tell": {"lead": ["-1d", "-3h"], "on_change": true}}'


def _spoiled_flight(starts_at: float) -> UpcomingItem:
    return UpcomingItem(key="chat:flight-ke123", kind="flight", title="Flight KE123", starts_at=starts_at, ends_at=starts_at + 7200,
                        place="", refs={"flight": "KE123"}, source="chat")


def _leads_planner(calls: list) -> Planner:
    async def fake_stream(provider, req, **kwargs):
        calls.append(req)
        yield TextDelta(text=GOOD_LEADS_ANSWER)
        yield Done(finish_reason="stop")

    return Planner(stream_fn=fake_stream, model=lambda: ("agy", "m"), sources=[])


def _runner_for(store: FollowStore, planner: Planner, activity: FakeActivity, clock: FakeClock) -> FollowRunner:
    return FollowRunner(store=store, finder=ItemFinder(calendar=lambda: [], tz=ZoneInfo("UTC")), planner=planner, sources=[],
                        activity=activity, jitter=False, clock=clock, tz=ZoneInfo("UTC"))



def _cut_stream(calls: list):
    async def fake_stream(_provider, req, **_kw):
        calls.append(req)
        yield TextDelta(text='{"checks": [], "tell": {"lead": ["-1d"')
        yield Done(finish_reason="length")
    return fake_stream


class NoJobWorkers:
    def __init__(self):
        self.delegated: list = []

    async def delegate(self, args):
        self.delegated.append(args)
        return "(job j1: started)"

    def get(self, _job_id):
        return None


class FakeSecrets:
    def __init__(self):
        self.created: list = []

    def find_open_matching(self, *_a, **_kw):
        return None

    def create(self, *a, **kw):
        self.created.append((a, kw))


@pytest.mark.asyncio
async def test_items_spoiled_by_a_cut_plan_are_planned_again_once():
    clock = FakeClock(1763500000.0)
    store = FollowStore(sqlite3.connect(":memory:", check_same_thread=False), clock=clock)
    store.save_item(_spoiled_flight(clock.now + 30 * 3600), plan=dict(EMPTY_DEFAULT_PLAN), state="done")
    calls: list = []
    planner = Planner(stream_fn=_cut_stream(calls), model=lambda: ("agy", "m"), sources=[], lead_days=lambda: [7, 1])
    runner = _runner_for(store, planner, FakeActivity(), clock)

    await runner.tick(clock.now)
    row = store.get_item("chat:flight-ke123")
    assert row["state"] == "watching"
    assert row["plan"]["tell"]["lead"] == ["-7d", "-1d"]
    assert len(calls) == 2   # the cut answer, asked once more

    await runner.tick(clock.now + 60)
    assert len(calls) == 2


@pytest.mark.asyncio
async def test_the_last_passed_lead_is_sent_once_when_no_lead_is_left():
    clock = FakeClock(1763500000.0)
    store = FollowStore(sqlite3.connect(":memory:", check_same_thread=False), clock=clock)
    store.save_item(_spoiled_flight(clock.now + 20 * 3600), plan=dict(EMPTY_DEFAULT_PLAN), state="done")
    activity = FakeActivity()
    runner = _runner_for(store, Planner(model=lambda: None, sources=[], lead_days=lambda: [7, 1]), activity, clock)

    def reminders() -> list:
        return [n for n in activity.notifications if n[0] == "follow_reminder"]

    await runner.tick(clock.now)
    assert len(reminders()) == 1
    await runner.tick(clock.now + 60)
    assert len(reminders()) == 1


@pytest.mark.asyncio
async def test_a_passed_lead_is_not_caught_up_when_a_later_lead_is_still_ahead():
    clock = FakeClock(1763500000.0)
    store = FollowStore(sqlite3.connect(":memory:", check_same_thread=False), clock=clock)
    starts = clock.now + 30 * 3600   # -7d has passed, -1d is still ahead
    store.save_item(_spoiled_flight(starts), plan=dict(EMPTY_DEFAULT_PLAN), state="done")
    activity = FakeActivity()
    runner = _runner_for(store, Planner(model=lambda: None, sources=[], lead_days=lambda: [7, 1]), activity, clock)

    await runner.tick(clock.now)
    assert [n for n in activity.notifications if n[0] == "follow_reminder"] == []

    clock.now = starts - 86400 + 60
    await runner.tick(clock.now)
    assert len([n for n in activity.notifications if n[0] == "follow_reminder"]) == 1


@pytest.mark.asyncio
async def test_follow_through_never_starts_a_preparation_itself():
    clock = FakeClock(1763500000.0)
    store = FollowStore(sqlite3.connect(":memory:", check_same_thread=False), clock=clock)
    starts = clock.now + 1800
    store.save_item(_spoiled_flight(starts), plan=dict(EMPTY_DEFAULT_PLAN), state="watching",
                    prep=[{"what": "x", "when": "-1h", "state": "later", "needs": ["browser", "login:example.com"]}])
    activity, workers, secrets = FakeActivity(), NoJobWorkers(), FakeSecrets()
    runner = FollowRunner(store=store, finder=ItemFinder(calendar=lambda: [], tz=ZoneInfo("UTC")),
                          planner=Planner(model=lambda: None, sources=[]), sources=[], activity=activity, jitter=False,
                          clock=clock, tz=ZoneInfo("UTC"), workers=workers, secret_requests=secrets)

    await runner.tick(clock.now)
    assert workers.delegated == []
    assert secrets.created == []
    assert activity.notifications == []
    assert store.get_item("chat:flight-ke123")["prep"][0]["state"] == "later"


@pytest.mark.asyncio
async def test_the_recommendation_goes_with_the_first_lead_notice_only():
    clock = FakeClock(1763500000.0)
    store = FollowStore(sqlite3.connect(":memory:", check_same_thread=False), clock=clock)
    starts = clock.now + 20 * 3600
    plan = {"checks": [], "prep": [], "tell": {"lead": ["-1d", "-3h"], "on_change": True, "recommend": "R"}}
    store.save_item(_spoiled_flight(starts), plan=plan, state="watching")
    activity = FakeActivity()
    runner = _runner_for(store, Planner(model=lambda: None, sources=[]), activity, clock)

    await runner.tick(clock.now)
    clock.now = starts - 3 * 3600 + 60
    await runner.tick(clock.now)
    details = [n[2] for n in activity.notifications if n[0] == "follow_reminder"]
    assert len(details) == 2
    assert details[0].endswith("\nR")
    assert "R" not in details[1]


@pytest.mark.asyncio
async def test_a_follow_lead_reminder_writes_the_shared_key_and_respects_a_told_one(tmp_path):
    from assistant import situation
    from assistant.home import Home
    from assistant.proactive import Proactive
    from assistant.store import Store

    async def no_stream(*_a, **_kw):
        if False:
            yield None

    clock = FakeClock(1763500000.0)
    main = Store()
    main._db.executescript(situation.SCHEMA)
    proactive = Proactive(main, Home(tmp_path / "home"), stream_fn=no_stream, model=lambda: None, deliver=lambda _i: None, clock=clock)
    store = FollowStore(main, clock=clock)
    starts = clock.now + 20 * 3600
    store.save_item(_spoiled_flight(starts), plan={"checks": [], "prep": [], "tell": {"lead": ["-1d"], "on_change": True}}, state="watching")
    key = ahead_key("Flight KE123", starts, 1, ZoneInfo("UTC"))
    activity = FakeActivity()
    runner = FollowRunner(store=store, finder=ItemFinder(calendar=lambda: [], tz=ZoneInfo("UTC")),
                          planner=Planner(model=lambda: None, sources=[]), sources=[], activity=activity, jitter=False,
                          clock=clock, tz=ZoneInfo("UTC"), proactive=proactive)

    # (a) the lead is sent and written to the shared ledger key
    await runner.tick(clock.now)
    assert len([n for n in activity.notifications if n[0] == "follow_reminder"]) == 1
    assert [r["key"] for r in main._all("SELECT key FROM proactive_log")] == [key]

    # (b) a told row for the same lead: marked reminded, not sent again
    tmp = FollowStore(Store(), clock=clock)
    starts2 = clock.now + 20 * 3600
    tmp.save_item(_spoiled_flight(starts2), plan={"checks": [], "prep": [], "tell": {"lead": ["-1d"], "on_change": True}}, state="watching")
    key2 = ahead_key("Flight KE123", starts2, 1, ZoneInfo("UTC"))
    main2 = tmp._store
    main2._db.executescript(situation.SCHEMA)
    main2._run("INSERT INTO help_items(key, title, status, expires_at, created_at, updated_at, pass_at) VALUES(?,?,?,?,?,?,?)",
               (key2, "Flight KE123", "told", clock.now + 9e9, clock.now, clock.now, clock.now))
    activity2 = FakeActivity()
    runner2 = FollowRunner(store=tmp, finder=ItemFinder(calendar=lambda: [], tz=ZoneInfo("UTC")),
                           planner=Planner(model=lambda: None, sources=[]), sources=[], activity=activity2, jitter=False,
                           clock=clock, tz=ZoneInfo("UTC"), proactive=Proactive(main2, Home(tmp_path / "home2"), stream_fn=no_stream,
                                                                               model=lambda: None, deliver=lambda _i: None, clock=clock))
    await runner2.tick(clock.now)
    assert [n for n in activity2.notifications if n[0] == "follow_reminder"] == []
    assert "-1d" in (tmp.get_item("chat:flight-ke123")["plan"]["tell"].get("reminded") or [])


class _RulesHome:
    def __init__(self, text):
        self.text = text

    def policy(self, rel):
        return self.text


async def test_the_do_not_tell_rules_are_read_by_the_main_model_and_unknown_means_not_planned():
    from notify_fake import FakeRules
    item = UpcomingItem(key="cal:x", kind="dining", title="Dinner at the sushi bar", starts_at=1.0, ends_at=2.0, place="Seoul", refs={}, source="calendar")
    prefs = "# NOTIFY_PREFS.md\n\n## Do not tell me\n- anything about sushi\n"
    clock = FakeClock(1763500000.0)

    def runner(text, rules):
        r = FollowRunner(FollowStore(sqlite3.connect(":memory:", check_same_thread=False), clock=clock), ItemFinder(tz=ZoneInfo("UTC")),
                         Planner(stream_fn=None, model=lambda: None, key_args=lambda p: {}, sources=[]), [], home=_RulesHome(text), tz=ZoneInfo("UTC"))
        r.notify_block = rules.block if rules else None
        return r
    assert await runner(prefs, FakeRules("sushi"))._is_suppressed(item) is True
    assert await runner(prefs, FakeRules("pizza"))._is_suppressed(item) is False
    assert await runner(prefs, FakeRules(down=True))._is_suppressed(item) is None       # unknown: the item is not planned or stopped now
    assert await runner(prefs, None)._is_suppressed(item) is None
    assert await runner("# NOTIFY_PREFS.md\n\n## Do not tell me\n\n## Tell me\n", FakeRules("sushi"))._is_suppressed(item) is False   # no rules written


def _item(key: str, starts: float, title: str = "Flight KE123") -> UpcomingItem:
    return UpcomingItem(key=key, kind="flight", title=title, starts_at=starts, ends_at=starts + 7200, place="", refs={"flight": "KE123"},
                        source="chat")


def _watching(store: FollowStore, key: str, starts: float, tell: Any, title: str = "Flight KE123") -> None:
    store.save_item(_item(key, starts, title), plan={"checks": [], "prep": [], "tell": tell}, state="watching")


def _real_proactive(tmp_path, clock: FakeClock, main: Any = None):
    from assistant import situation
    from assistant.home import Home
    from assistant.proactive import Proactive
    from assistant.store import Store

    async def no_stream(*_a, **_kw):
        if False:
            yield None

    main = main or Store()
    main._db.executescript(situation.SCHEMA)
    proactive = Proactive(main, Home(tmp_path / "home"), stream_fn=no_stream, model=lambda: None, deliver=lambda _i: None, clock=clock)
    proactive.awake = lambda ts=None: True   # the owner is awake unless a test says otherwise (quiet hours are the held-lead tests' subject)
    return main, proactive


class RaisingPlanner(Planner):
    async def plan(self, item, notify_prefs=""):
        if item.key == "chat:p1":
            raise RuntimeError("boom")
        return await super().plan(item, notify_prefs)


class BoomSource(Source):
    kind = "flight_status"

    def available(self) -> bool:
        return True

    def covers(self, refs: dict[str, str]) -> bool:
        return "flight" in refs

    async def read(self, refs: dict[str, str]) -> Reading:
        if refs.get("flight") == "BAD":
            raise RuntimeError("source down")
        return Reading(fields={"gate": "A2"}, ok=True)


# ---- revision 2, point 1: one bad plan does not stop the others; spellings; per-character; per-item isolation
@pytest.mark.asyncio
async def test_a_bad_stored_plan_never_stops_the_tick_for_the_others():
    clock = FakeClock(1763500000.0)
    store = FollowStore(sqlite3.connect(":memory:", check_same_thread=False), clock=clock)
    _watching(store, "chat:a", clock.now + 30 * 3600, {"lead": [{"a": 1}], "reminded": "x"}, "A")
    store.save_item(_item("chat:c", clock.now + 30 * 3600, "C"), plan={"tell": "garbage"}, state="watching")
    _watching(store, "chat:b", clock.now + 20 * 3600, {"lead": ["-1d"], "on_change": True}, "B")
    activity = FakeActivity()
    runner = _runner_for(store, Planner(model=lambda: None, sources=[]), activity, clock)

    await runner.tick(clock.now)
    await runner.tick(clock.now + 60)
    reminders = [n for n in activity.notifications if n[0] == "follow_reminder"]
    assert [n[1] for n in reminders] == ["B"]


@pytest.mark.asyncio
async def test_one_moment_in_three_spellings_gives_one_notice():
    clock = FakeClock(1763500000.0)
    store = FollowStore(sqlite3.connect(":memory:", check_same_thread=False), clock=clock)
    _watching(store, "chat:m", clock.now + 20 * 3600, {"lead": ["-1d", "-24h", "-1440m"], "on_change": True})
    activity = FakeActivity()
    runner = _runner_for(store, Planner(model=lambda: None, sources=[]), activity, clock)

    for k in range(3):
        await runner.tick(clock.now + 60 * k)
    assert len([n for n in activity.notifications if n[0] == "follow_reminder"]) == 1
    assert set(store.get_item("chat:m")["plan"]["tell"]["reminded"]) == {"-1d", "-24h", "-1440m"}


@pytest.mark.asyncio
async def test_a_bare_lead_string_is_not_read_per_character():
    clock = FakeClock(1763500000.0)
    store = FollowStore(sqlite3.connect(":memory:", check_same_thread=False), clock=clock)
    starts = clock.now + 20 * 3600
    _watching(store, "chat:s", starts, {"lead": "-1d", "on_change": True})
    activity = FakeActivity()
    runner = _runner_for(store, Planner(model=lambda: None, sources=[]), activity, clock)

    def count() -> int:
        return len([n for n in activity.notifications if n[0] == "follow_reminder"])

    await runner.tick(clock.now)
    assert count() == 1
    clock.now = starts - 1800
    await runner.tick(clock.now)
    clock.now = starts + 60
    await runner.tick(clock.now)
    assert count() == 1


@pytest.mark.asyncio
async def test_one_item_whose_planning_raises_does_not_stop_the_others():
    clock = FakeClock(1763500000.0)
    store = FollowStore(sqlite3.connect(":memory:", check_same_thread=False), clock=clock)
    for key in ("chat:p1", "chat:p2"):
        store.save_item(_item(key, clock.now + 5 * 3600), plan=None, state="later")
    runner = _runner_for(store, RaisingPlanner(model=lambda: None, sources=[], lead_days=lambda: [1]), FakeActivity(), clock)

    await runner.tick(clock.now)
    assert store.get_item("chat:p2")["state"] == "watching"


@pytest.mark.asyncio
async def test_a_check_that_raises_does_not_stop_the_tick():
    clock = FakeClock(1763500000.0)
    store = FollowStore(sqlite3.connect(":memory:", check_same_thread=False), clock=clock)
    ids = []
    for key, flight in (("chat:bad", "BAD"), ("chat:good", "GOOD")):
        store.save_item(_item(key, clock.now + 5 * 3600), plan={"checks": [], "tell": {}}, state="watching")
        cid = store.save_check(item_key=key, kind="flight_status", refs={"flight": flight}, fields=["status"], from_offset="-3h",
                               until_offset="+30m", window_start=clock.now - 60, window_end=clock.now + 3600, every_minutes=10,
                               next_at=clock.now, state="active")
        store.save_reading(cid, clock.now - 600, True, {"gate": "A1"})
        ids.append(cid)
    activity = FakeActivity()
    runner = FollowRunner(store=store, finder=ItemFinder(calendar=lambda: [], tz=ZoneInfo("UTC")), planner=Planner(model=lambda: None),
                          sources=[BoomSource()], activity=activity, jitter=False, clock=clock, tz=ZoneInfo("UTC"))

    result = await runner.tick(clock.now)
    # the raising check is a failed read (its next read moved, runner.py _run_one_check), so it is in the list too
    assert ids[1] in result
    assert store.get_check(ids[0])["next_at"] > clock.now
    assert [n[0] for n in activity.notifications] == ["follow_change"]   # the good check's gate change is still told
    assert "A2" in activity.notifications[0][2]


# ---- revision 2, point 2: due reminders go out before planning
@pytest.mark.asyncio
async def test_due_reminders_go_out_before_planning():
    import asyncio
    clock = FakeClock(1763500000.0)
    store = FollowStore(sqlite3.connect(":memory:", check_same_thread=False), clock=clock)
    _watching(store, "chat:due", clock.now + 20 * 3600, {"lead": ["-1d"], "on_change": True})
    store.save_item(_item("chat:later", clock.now + 5 * 3600), plan=None, state="later")
    gate = asyncio.Event()

    async def gated(_provider, _req, **_kw):
        await gate.wait()
        yield TextDelta(text='{"checks": [], "tell": {}}')
        yield Done(finish_reason="stop")

    activity = FakeActivity()
    runner = _runner_for(store, Planner(stream_fn=gated, model=lambda: ("agy", "m"), sources=[]), activity, clock)
    task = asyncio.create_task(runner.tick(clock.now))
    for _ in range(5):
        await asyncio.sleep(0)
    assert [n[0] for n in activity.notifications] == ["follow_reminder"]
    gate.set()
    await task


# ---- revision 2, point 3: the same ledger as the hourly look
@pytest.mark.asyncio
async def test_a_lead_the_ledger_already_has_is_not_told_again_by_follow_through(tmp_path):
    from assistant.proactive import SENT_KEEP, Candidate
    clock = FakeClock(1763500000.0)
    main, proactive = _real_proactive(tmp_path, clock)
    store = FollowStore(main, clock=clock)
    starts = clock.now + 20 * 3600
    _watching(store, "chat:f", starts, {"lead": ["-1d"], "on_change": True})
    proactive._record(Candidate(ahead_key("Flight KE123", starts, 1, ZoneInfo("UTC")), "calendar", "Flight KE123"), "sent", "old pass",
                      keep=SENT_KEEP)
    activity = FakeActivity()
    runner = _runner_for(store, Planner(model=lambda: None, sources=[]), activity, clock)
    runner.proactive = proactive

    await runner.tick(clock.now)
    assert [n for n in activity.notifications if n[0] == "follow_reminder"] == []
    assert "-1d" in store.get_item("chat:f")["plan"]["tell"]["reminded"]


@pytest.mark.asyncio
async def test_follow_throughs_own_row_does_not_stop_its_next_lead_the_same_day(tmp_path):
    clock = FakeClock(1763500000.0)
    main, proactive = _real_proactive(tmp_path, clock)
    store = FollowStore(main, clock=clock)
    starts = clock.now + 30 * 3600
    _watching(store, "chat:own", starts, {"lead": ["-1d", "-20h"], "on_change": True})
    activity = FakeActivity()
    runner = _runner_for(store, Planner(model=lambda: None, sources=[]), activity, clock)
    runner.proactive = proactive

    clock.now = starts - 86400 + 60
    await runner.tick(clock.now)
    assert len([n for n in activity.notifications if n[0] == "follow_reminder"]) == 1
    clock.now = starts - 20 * 3600 + 60
    await runner.tick(clock.now)
    assert len([n for n in activity.notifications if n[0] == "follow_reminder"]) == 2


# ---- revision 2, point 4 (runner side): the key comes from the moment
@pytest.mark.asyncio
async def test_the_lead_key_comes_from_the_moment_not_the_spelling(tmp_path):
    clock = FakeClock(1763500000.0)
    main, proactive = _real_proactive(tmp_path, clock)
    store = FollowStore(main, clock=clock)
    starts = clock.now + 20 * 3600
    _watching(store, "chat:k", starts, {"lead": ["-24h"], "on_change": True})
    runner = _runner_for(store, Planner(model=lambda: None, sources=[]), FakeActivity(), clock)
    runner.proactive = proactive

    await runner.tick(clock.now)
    assert [r["key"] for r in main._all("SELECT key FROM proactive_log")] == [ahead_key("Flight KE123", starts, 1, ZoneInfo("UTC"))]


@pytest.mark.asyncio
async def test_an_hour_lead_on_the_day_is_sent_even_when_the_day_before_was_told(tmp_path):
    from datetime import datetime as dt
    seoul = ZoneInfo("Asia/Seoul")
    starts = dt(2026, 11, 17, 23, 40, tzinfo=seoul).timestamp()
    clock = FakeClock(dt(2026, 11, 17, 20, 40, tzinfo=seoul).timestamp())
    main, proactive = _real_proactive(tmp_path, clock)
    main._run("INSERT INTO help_items(key, title, status, expires_at, created_at, updated_at, pass_at) VALUES(?,?,?,?,?,?,?)",
              (ahead_key("Flight KE901", starts, 1, seoul), "Flight KE901", "told", clock.now + 9e9, clock.now, clock.now, clock.now))
    store = FollowStore(main, clock=clock)
    _watching(store, "chat:h", starts, {"lead": ["-3h"], "on_change": True}, "Flight KE901")
    activity = FakeActivity()
    runner = FollowRunner(store=store, finder=ItemFinder(calendar=lambda: [], tz=seoul), planner=Planner(model=lambda: None, sources=[]),
                          sources=[], activity=activity, jitter=False, clock=clock, tz=seoul, proactive=proactive)

    await runner.tick(clock.now)
    assert [n[0] for n in activity.notifications] == ["follow_reminder"]
    assert main._all("SELECT key FROM proactive_log") == []


# ---- revision 2, point 5: a held lead survives a restart; the ledger is written when it is really sent
@pytest.mark.asyncio
async def test_a_lead_held_for_the_waking_hours_survives_a_restart(tmp_path):
    clock = FakeClock(1763500000.0)
    main, proactive = _real_proactive(tmp_path, clock)
    awake = {"flag": False}
    proactive.awake = lambda ts=None: awake["flag"]
    store = FollowStore(main, clock=clock)
    starts = clock.now + 20 * 3600
    _watching(store, "chat:held", starts, {"lead": ["-1d"], "on_change": True})
    activity = FakeActivity()
    runner = _runner_for(store, Planner(model=lambda: None, sources=[]), activity, clock)
    runner.proactive = proactive

    await runner.tick(clock.now)
    assert activity.notifications == []
    assert "-1d" not in (store.get_item("chat:held")["plan"]["tell"].get("reminded") or [])

    awake["flag"] = True
    activity2 = FakeActivity()
    restarted = _runner_for(store, Planner(model=lambda: None, sources=[]), activity2, clock)
    restarted.proactive = proactive
    await restarted.tick(clock.now + 60)
    assert [n[0] for n in activity2.notifications] == ["follow_reminder"]
    assert "-1d" in store.get_item("chat:held")["plan"]["tell"]["reminded"]


@pytest.mark.asyncio
async def test_the_ledger_row_is_written_when_the_lead_is_really_sent(tmp_path):
    clock = FakeClock(1763500000.0)
    main, proactive = _real_proactive(tmp_path, clock)
    awake = {"flag": False}
    proactive.awake = lambda ts=None: awake["flag"]
    store = FollowStore(main, clock=clock)
    starts = clock.now + 20 * 3600
    _watching(store, "chat:row", starts, {"lead": ["-1d"], "on_change": True})
    runner = _runner_for(store, Planner(model=lambda: None, sources=[]), FakeActivity(), clock)
    runner.proactive = proactive

    await runner.tick(clock.now)
    assert main._all("SELECT key FROM proactive_log") == []
    awake["flag"] = True
    await runner.tick(clock.now + 60)
    assert [r["key"] for r in main._all("SELECT key FROM proactive_log")] == [ahead_key("Flight KE123", starts, 1, ZoneInfo("UTC"))]


# ---- revision 2, point 6: the tick-level do-not-tell test (pin)
@pytest.mark.asyncio
async def test_an_item_on_the_do_not_tell_list_is_stopped_and_an_unknown_answer_plans_nothing():
    clock = FakeClock(1763500000.0)
    prefs = "# NOTIFY_PREFS.md\n\n## Do not tell me\n- anything about sushi\n"
    calendar = [{"id": "flight-sushi-1", "title": "Flight KE123 sushi dinner", "start": clock.now + 7200, "end": clock.now + 9000, "where": "Seoul"}]
    calls: list = []

    async def stream(_provider, req, **_kw):
        calls.append(req)
        yield TextDelta(text='{"checks": [], "tell": {}}')
        yield Done(finish_reason="stop")

    def runner_for_store(store, rules):
        r = FollowRunner(store, ItemFinder(calendar=lambda: calendar, tz=ZoneInfo("UTC"), kinds=flights()),
                         Planner(stream_fn=stream, model=lambda: ("agy", "m"), sources=[]), [], home=_RulesHome(prefs), tz=ZoneInfo("UTC"),
                         jitter=False, clock=clock)
        r.notify_block = rules.block if rules else None
        return r

    store = FollowStore(sqlite3.connect(":memory:", check_same_thread=False), clock=clock)
    await runner_for_store(store, FakeRules("sushi")).tick(clock.now)
    assert [i["state"] for i in store.list_items()] == ["stopped"] and calls == []

    store2 = FollowStore(sqlite3.connect(":memory:", check_same_thread=False), clock=clock)
    await runner_for_store(store2, FakeRules(down=True)).tick(clock.now)
    assert store2.list_items() == [] and calls == []

    await runner_for_store(store2, FakeRules("pizza")).tick(clock.now + 30 * 60 + 1)
    assert len(calls) == 1 and [i["state"] for i in store2.list_items()] != ["stopped"]


def test_leads_to_mark_is_one_rule():
    from assistant.follow.runner import leads_to_mark

    start = 10 * 86400.0
    now_20h_before = start - 20 * 3600   # -7d, -3d, -1d have passed; -1h is still ahead
    all_passed = ["-7d", "-3d", "-1d"]

    # (a) all passed, none ahead: catch-up leaves the latest one unmarked
    assert sorted(leads_to_mark(all_passed, start, now_20h_before, catch_up=True)) == ["-3d", "-7d"]
    # (b) one still ahead: nothing is caught up, every passed lead is marked
    assert sorted(leads_to_mark(all_passed + ["-1h"], start, now_20h_before, catch_up=True)) == ["-1d", "-3d", "-7d"]
    # (c) catch-up off: every passed lead is marked
    assert sorted(leads_to_mark(all_passed, start, now_20h_before, catch_up=False)) == ["-1d", "-3d", "-7d"]
    # (d) the latest passed lead was already told: all passed are marked, nothing is caught up
    assert sorted(leads_to_mark(all_passed, start, now_20h_before, catch_up=True, told=["-1d"])) == ["-1d", "-3d", "-7d"]
    # (e) a told lead that is not in the plan is not returned
    assert sorted(leads_to_mark(all_passed, start, now_20h_before, catch_up=False, told=["-2d"])) == ["-1d", "-3d", "-7d"]


# ---- held notices survive a restart: the apps show the newest read at once, the notice compares with the last value TOLD
class _SleepyProactive:
    def __init__(self, flag: bool = False, wake_after: float = 7200.0):
        self.flag = flag
        self.wake_after = wake_after

    def awake(self, _ts: float) -> bool:
        return self.flag

    def next_awake(self, ts: float) -> float:
        return ts + self.wake_after


class _ReadingsSource(Source):
    kind = "flight_status"

    def __init__(self, readings: list[Reading]):
        self._readings = list(readings)
        self._idx = 0

    def available(self) -> bool:
        return True

    def covers(self, refs: dict[str, str]) -> bool:
        return True

    def set_next(self, reading: Reading) -> None:
        self._readings.append(reading)

    async def read(self, refs: dict[str, str]) -> Reading:
        if self._idx < len(self._readings):
            self._idx += 1
            return self._readings[self._idx - 1]
        return self._readings[-1]


def _held_runner(store: FollowStore, sources: list, clock: FakeClock, proactive: Any, activity: FakeActivity,
                 workers: Any = None) -> FollowRunner:
    return FollowRunner(store=store, finder=ItemFinder(tz=ZoneInfo("UTC")), planner=Planner(model=lambda: None, sources=[]),
                        sources=sources, activity=activity, workers=workers, proactive=proactive, jitter=False, clock=clock,
                        tz=ZoneInfo("UTC"))


def _gate_rig(clock: FakeClock, every_minutes: int = 10) -> tuple[FollowStore, int, float]:
    store = FollowStore(sqlite3.connect(":memory:", check_same_thread=False), clock=clock)
    starts = clock.now + 20 * 3600
    _watching(store, "chat:gate", starts, {"on_change": True})
    cid = store.save_check(item_key="chat:gate", kind="flight_status", refs={"flight": "KE123"}, fields=["gate"],
                           from_offset="-1d", until_offset="+30m", window_start=clock.now - 60, window_end=starts + 1800,
                           every_minutes=every_minutes, next_at=clock.now)
    return store, cid, starts


def _due(clock: FakeClock, store: FollowStore, cid: int) -> None:
    clock.now = store.get_check(cid)["next_at"] + 1


@pytest.mark.asyncio
async def test_a_change_read_at_night_shows_at_once_is_not_told_and_survives_a_restart(tmp_path):
    from assistant.follow.api import item_view
    clock = FakeClock(1763500000.0)
    source = ScriptedFlightSource([{"gate": "C1"}])
    store, cid, _starts = _gate_rig(clock)
    proactive = _SleepyProactive(flag=False)
    first = FakeActivity()
    runner = _held_runner(store, [source], clock, proactive, first)
    await runner.tick()                       # C1 is read: the baseline
    source.set_next({"gate": "C9"})
    _due(clock, store, cid)
    await runner.tick()                       # C9 is read at night

    assert first.notifications == []
    view = item_view(store, store.get_item("chat:gate"))
    assert view["checks"][0]["last"]["gate"] == "C9"                  # the apps show the newest read at once
    assert store.get_check(cid)["told"]["known"]["gate"] == "C1"                  # the last value told is still C1

    # restart in the night, then the owner wakes: exactly one notice, with the newest value
    proactive.flag = True
    second = FakeActivity()
    restarted = _held_runner(store, [source], clock, proactive, second)
    _due(clock, store, cid)
    await restarted.tick()
    assert [n[0] for n in second.notifications] == ["follow_change"]
    assert "C9" in second.notifications[0][2]
    assert store.get_check(cid)["told"]["known"]["gate"] == "C9"
    for _ in range(2):
        _due(clock, store, cid)
        await restarted.tick()
    assert len(second.notifications) == 1


@pytest.mark.asyncio
async def test_a_change_held_at_night_survives_a_restart_and_is_sent_once_on_waking():
    clock = FakeClock(1763500000.0)
    source = ScriptedFlightSource([{"gate": "C1"}])
    store, cid, _starts = _gate_rig(clock)
    proactive = _SleepyProactive(flag=False)
    first = FakeActivity()
    runner = _held_runner(store, [source], clock, proactive, first)
    await runner.tick()
    source.set_next({"gate": "C9"})
    _due(clock, store, cid)
    await runner.tick()
    assert first.notifications == []

    proactive.flag = True
    second = FakeActivity()
    restarted = _held_runner(store, [source], clock, proactive, second)
    _due(clock, store, cid)
    await restarted.tick()
    assert len(second.notifications) == 1 and second.notifications[0][0] == "follow_change"
    assert "C9" in second.notifications[0][2]
    for _ in range(2):
        _due(clock, store, cid)
        await restarted.tick()
    assert len(second.notifications) == 1


@pytest.mark.asyncio
async def test_a_change_held_at_night_is_sent_once_without_a_restart():
    clock = FakeClock(1763500000.0)
    source = ScriptedFlightSource([{"gate": "C1"}, {"gate": "C9"}])
    store, cid, _starts = _gate_rig(clock)
    proactive = _SleepyProactive(flag=False)
    activity = FakeActivity()
    runner = _held_runner(store, [source], clock, proactive, activity)
    await runner.tick()
    for _ in range(3):                         # three night reads of C9
        _due(clock, store, cid)
        await runner.tick()
    assert activity.notifications == []

    proactive.flag = True
    _due(clock, store, cid)
    await runner.tick()
    assert len(activity.notifications) == 1
    for _ in range(2):
        _due(clock, store, cid)
        await runner.tick()
    assert len(activity.notifications) == 1


@pytest.mark.asyncio
async def test_two_changes_in_one_night_are_told_once_as_they_stand_with_the_newest_value():
    clock = FakeClock(1763500000.0)
    source = ScriptedFlightSource([{"gate": "C1"}, {"gate": "C9"}, {"gate": "C12"}])
    store, cid, _starts = _gate_rig(clock)
    proactive = _SleepyProactive(flag=False)
    activity = FakeActivity()
    runner = _held_runner(store, [source], clock, proactive, activity)
    await runner.tick()
    for _ in range(2):
        _due(clock, store, cid)
        await runner.tick()
    assert activity.notifications == []

    proactive.flag = True
    _due(clock, store, cid)
    await runner.tick()
    assert len(activity.notifications) == 1
    assert "C12" in activity.notifications[0][2]
    assert "C9" not in activity.notifications[0][2]
    _due(clock, store, cid)
    await runner.tick()
    assert len(activity.notifications) == 1


@pytest.mark.asyncio
async def test_a_change_undone_during_the_night_is_not_told():
    clock = FakeClock(1763500000.0)
    source = ScriptedFlightSource([{"gate": "C1"}, {"gate": "C9"}, {"gate": "C1"}])
    store, cid, _starts = _gate_rig(clock)
    proactive = _SleepyProactive(flag=False)
    activity = FakeActivity()
    runner = _held_runner(store, [source], clock, proactive, activity)
    await runner.tick()
    for _ in range(2):
        _due(clock, store, cid)
        await runner.tick()

    proactive.flag = True
    for _ in range(2):
        _due(clock, store, cid)
        await runner.tick()
    assert activity.notifications == []


@pytest.mark.asyncio
async def test_a_held_change_is_read_again_at_the_start_of_the_waking_hours():
    clock = FakeClock(1763500000.0)
    source = ScriptedFlightSource([{"gate": "C1"}, {"gate": "C9"}])
    store, cid, _starts = _gate_rig(clock, every_minutes=360)
    proactive = _SleepyProactive(flag=False, wake_after=1800.0)
    runner = _held_runner(store, [source], clock, proactive, FakeActivity())
    await runner.tick()
    _due(clock, store, cid)
    await runner.tick()
    assert store.get_check(cid)["next_at"] == clock.now + 1800.0


class _ParcelReadings(_ReadingsSource):
    kind = "parcel"   # a non-flight check keeps the field diff (the parcel case of the base revision)


@pytest.mark.asyncio
async def test_a_change_found_by_a_read_that_ends_the_item_is_shown_done_and_its_check_is_kept_until_told():
    clock = FakeClock(1763500000.0)
    source = _ParcelReadings([Reading(fields={"status": "in_transit"}, ok=True)])
    store, cid, _starts = _gate_rig(clock)
    store.delete_checks_for_item("chat:gate")
    cid = store.save_check(item_key="chat:gate", kind="parcel", refs={"tracking": "T1"}, fields=["status"], from_offset="-1d",
                           until_offset="+30m", window_start=clock.now - 60, window_end=clock.now + 20 * 3600, every_minutes=60,
                           next_at=clock.now)
    proactive = _SleepyProactive(flag=False)
    first = FakeActivity()
    runner = _held_runner(store, [source], clock, proactive, first)
    await runner.tick()
    source.set_next(Reading(fields={"status": "delivered"}, ok=True, done=True))
    _due(clock, store, cid)
    await runner.tick()
    assert first.notifications == []
    assert store.get_item("chat:gate")["state"] == "done"      # the read is shown at once
    assert store.get_check(cid)["state"] == "active"           # the held change is still read and told at the waking hours

    proactive.flag = True
    second = FakeActivity()
    restarted = _held_runner(store, [source], clock, proactive, second)
    _due(clock, store, cid)
    await restarted.tick()
    assert [n[0] for n in second.notifications] == ["follow_change"]
    assert "Status: delivered" in second.notifications[0][2]
    assert store.get_item("chat:gate")["state"] == "done"
    assert store.get_check(cid)["state"] == "done"


@pytest.mark.asyncio
async def test_a_landed_reading_ends_the_flight_watch_after_its_held_tell():
    clock = FakeClock(1763500000.0)
    source = _ReadingsSource([Reading(fields={"gate": "C1"}, ok=True)])
    store, cid, _starts = _gate_rig(clock)
    proactive = _SleepyProactive(flag=False)
    first = FakeActivity()
    runner = _held_runner(store, [source], clock, proactive, first)
    await runner.tick()
    source.set_next(Reading(fields={"gate": "C9"}, ok=True, done=True))
    _due(clock, store, cid)
    await runner.tick()
    assert first.notifications == []
    assert store.get_item("chat:gate")["state"] == "done"      # the read is shown at once
    assert store.get_check(cid)["state"] == "active"           # the held change is still read and told at the waking hours

    proactive.flag = True
    second = FakeActivity()
    restarted = _held_runner(store, [source], clock, proactive, second)
    _due(clock, store, cid)
    await restarted.tick()
    assert [n[0] for n in second.notifications] == ["follow_change"]
    assert store.get_item("chat:gate")["state"] == "done"
    assert store.get_check(cid)["state"] == "done"


@pytest.mark.asyncio
async def test_a_done_notice_held_at_night_is_shown_done_at_once_and_told_once_after_a_restart():
    from assistant.follow.api import item_view
    start_ts = 1763500000.0
    clock = FakeClock(start_ts)
    store = FollowStore(sqlite3.connect(":memory:", check_same_thread=False), clock=clock)
    workers = FakeWorkers()
    item_start = start_ts + 2 * 86400
    item = UpcomingItem(key="chat:held-done", kind="flight", title="Flight KE123", starts_at=item_start, ends_at=item_start + 7200,
                        place="Incheon", refs={"flight": "KE123"}, source="chat")
    store.save_item(item, plan={"checks": [], "prep": [{"what": "online check-in", "when": "-24h"}], "tell": {}}, state="watching",
                    prep=[{"what": "online check-in", "when": "-24h", "state": "running", "job_id": None}])
    await workers.delegate({"task": "check in", "kind": "browser"})
    job_id = list(workers._jobs)[-1]
    store.update_item("chat:held-done", prep=[{"what": "online check-in", "when": "-24h", "state": "running", "job_id": job_id,
                                               "started_at": clock.now}])
    proactive = _SleepyProactive(flag=False)
    first = FakeActivity()
    runner = _held_runner(store, [], clock, proactive, first, workers=workers)
    workers.finish_job(job_id, "done")
    await runner.tick()
    assert first.notifications == []
    assert item_view(store, store.get_item("chat:held-done"))["prep"][0]["state"] == "done"

    proactive.flag = True
    second = FakeActivity()
    restarted = _held_runner(store, [], clock, proactive, second, workers=workers)
    await restarted.tick()
    assert [n[0] for n in second.notifications] == ["follow_done"]
    assert store.get_item("chat:held-done")["prep"][0]["told"] is True
    clock.advance(60)
    await restarted.tick()
    assert len(second.notifications) == 1


@pytest.mark.asyncio
async def test_an_old_database_without_the_told_column_gets_it_and_its_checks_keep_working():
    clock = FakeClock(1763500000.0)
    db = sqlite3.connect(":memory:", check_same_thread=False)
    store = FollowStore(db, clock=clock)
    source = ScriptedFlightSource([{"gate": "C1"}])
    _watching(store, "chat:gate", clock.now + 20 * 3600, {"on_change": True})
    cid = store.save_check(item_key="chat:gate", kind="flight_status", refs={"flight": "KE123"}, fields=["gate"],
                           from_offset="-1d", until_offset="+30m", window_start=clock.now - 60,
                           window_end=clock.now + 20 * 3600 + 1800, every_minutes=10, next_at=clock.now)
    await _held_runner(store, [source], clock, None, FakeActivity()).tick()   # the old row has a reading, no told value
    db.execute("ALTER TABLE follow_checks DROP COLUMN told")                  # a database from before the told column
    store = FollowStore(db, clock=clock)                                       # the migration adds it back
    assert store.get_check(cid)["told"] == {}

    source.set_next({"gate": "C9"})
    activity = FakeActivity()
    _due(clock, store, cid)
    await _held_runner(store, [source], clock, None, activity).tick()          # awake (no proactive): told once
    assert [n[0] for n in activity.notifications] == ["follow_change"]
    assert "C9" in activity.notifications[0][2]
