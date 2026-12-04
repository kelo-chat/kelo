"""p-all-day-zone, commit A-C (owner 2026-12-02, item 44: "follow at once"): when the same phone reports a zone different from its own
previous snapshot, the profile zone follows it, the owner is told once, a schedule with no zone of its own keeps its local hour, and
the finder and the runner see the change at their next look (no restart).
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from assistant import i18n
from assistant.phone_calendar import PhoneCalendars
from assistant.schedule_grants import ConditionalGrants
from assistant.schedules import Schedules
from assistant.store import Store
from assistant.zone_follow import ZoneFollow

SEOUL, SHANGHAI = ZoneInfo("Asia/Seoul"), ZoneInfo("Asia/Shanghai")
CRON_9 = "0 9 * * *"


def body(zone: str, **kw: Any) -> dict[str, Any]:
    return {"device_name": kw.pop("name", "Pixel"), "timezone": zone, "window_start": 1.0, "window_end": 2.0, "events": [], **kw}


def at(h: int, m: int = 0, day: int = 2, zone: ZoneInfo = SEOUL) -> float:
    return datetime(2026, 12, day, h, m, tzinfo=zone).timestamp()


class Clock:
    def __init__(self, t: float) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t


# ------------------------------------------------------------------------------------------------------------- the phone's own change
def test_a_phone_that_changed_zone_sets_the_owner_zone():
    seen: list[str] = []
    phones = PhoneCalendars(Store(":memory:"), clock=lambda: 1.0, on_zone=seen.append)
    phones.put("a", body("Asia/Seoul"))
    assert seen == []                                            # a first snapshot sets nothing
    phones.put("a", body("Asia/Shanghai"))
    assert seen == ["Asia/Shanghai"]
    phones.put("a", body("Asia/Shanghai"))
    assert seen == ["Asia/Shanghai"]                             # the same zone again sets nothing
    phones.put("a", body("Not/AZone"))
    phones.put("a", body("Asia/Tokyo"))
    assert seen == ["Asia/Shanghai"]                             # an invalid zone sets nothing, and is not a previous zone to change from


def test_two_phones_never_flip_the_owner_zone_back_and_forth():
    """The rule, with no number: only a change of a phone's OWN reported zone, against its own previous snapshot, moves the profile. A
    phone that keeps reporting the same zone never moves it back."""
    seen: list[str] = []
    phones = PhoneCalendars(Store(":memory:"), clock=lambda: 1.0, on_zone=seen.append)
    phones.put("home", body("Asia/Seoul", name="Tablet"))
    phones.put("trip", body("Asia/Seoul"))
    phones.put("trip", body("Asia/Shanghai"))                    # the travelling phone lands: the profile follows
    for _ in range(3):
        phones.put("home", body("Asia/Seoul", name="Tablet"))    # the phone left at home keeps its zone: it never sets it back
        phones.put("trip", body("Asia/Shanghai"))
    assert seen == ["Asia/Shanghai"]
    phones.put("home", body("Asia/Tokyo", name="Tablet"))        # and a phone that itself moves is followed
    assert seen == ["Asia/Shanghai", "Asia/Tokyo"]


# ------------------------------------------------------------------------------------------------------------- the owner is told once
def test_the_owner_is_told_once_through_the_notice_path_and_the_line_is_in_every_locale():
    store = Store(":memory:")
    store.set_profile(timezone="Asia/Seoul")
    told: list[tuple[str, str, str]] = []
    zf = ZoneFollow(store, Schedules(store), lambda kind, title, detail="": told.append((kind, title, detail)))
    zf.moved("Asia/Shanghai")
    zf.moved("Asia/Shanghai")                                    # nothing changed: nothing said
    assert store.profile()["timezone"] == "Asia/Shanghai" and len(told) == 1
    assert "Asia/Shanghai" in told[0][1]
    zf.moved("Asia/Tokyo", notify=False)                         # a chat message's zone: the profile follows, as it always did, quietly
    assert store.profile()["timezone"] == "Asia/Tokyo" and len(told) == 1
    from assistant.zone_follow import ZONE_NOW
    for f in sorted((Path(i18n.__file__).parent / "locales").glob("*.json")):
        assert ZONE_NOW in json.loads(f.read_text(encoding="utf-8")), f.name


# ------------------------------------------------------------------------------------------------------------- schedules
def _daily(clock: Clock) -> tuple[Store, Schedules, int]:
    store = Store(":memory:")
    store.set_profile(timezone="Asia/Seoul")
    sch = Schedules(store, clock=clock)
    s = sch.create("lotto", "buy the ticket", cron=CRON_9)
    return store, sch, s["id"]


def _next(sch: Schedules, sid: int) -> float:
    return sch._row(sid)["next_run"]


def test_a_zone_change_moves_the_next_run_to_the_same_local_hour():
    clock = Clock(at(11))                                        # 09:00 KST already ran today (12-02)
    store, sch, sid = _daily(clock)
    assert _next(sch, sid) == at(9, day=3)
    ZoneFollow(store, sch, lambda *a, **k: None).moved("Asia/Shanghai")
    assert _next(sch, sid) == at(9, day=3, zone=SHANGHAI)        # the same local hour in the new zone


def test_on_the_day_of_the_change_it_neither_runs_twice_nor_skips():
    # (a) not run yet today: the run of today still comes, once, at 09:00 where the owner now is
    clock = Clock(at(7))
    store, sch, sid = _daily(clock)
    ZoneFollow(store, sch, lambda *a, **k: None).moved("Asia/Shanghai")
    assert _next(sch, sid) == at(9, day=2, zone=SHANGHAI)
    clock.t = at(9, 1, zone=SHANGHAI)
    due = sch.due(clock.t)
    assert [r["id"] for r in due] == [sid]
    sch.advance(due[0], clock.t)
    assert _next(sch, sid) == at(9, day=3, zone=SHANGHAI) and sch.due(clock.t) == []        # once
    # (b) already run today: the change brings no second run today
    clock = Clock(at(11))
    store, sch, sid = _daily(clock)
    ZoneFollow(store, sch, lambda *a, **k: None).moved("Asia/Shanghai")
    assert sch.due(at(23)) == [] and _next(sch, sid) > at(23)
    # (c) the run was due at 09:00 in Shanghai (10:00 KST) and the owner lands in Seoul at 09:30 KST: the next run is the next 09:00 in
    #     Seoul after he landed (review R1 M2: the next occurrence in the new zone after now; the 09:00 of today in Seoul had passed)
    clock = Clock(at(9, 30))
    store = Store(":memory:")
    store.set_profile(timezone="Asia/Shanghai")
    sch = Schedules(store, clock=clock)
    sid = sch.create("lotto", "buy the ticket", cron=CRON_9)["id"]
    assert _next(sch, sid) == at(9, day=2, zone=SHANGHAI)
    ZoneFollow(store, sch, lambda *a, **k: None).moved("Asia/Seoul")
    assert sch.due(clock.t) == [] and _next(sch, sid) == at(9, day=3)   # the next 09:00 in Seoul


def test_the_saved_purchase_permission_is_untouched_by_the_zone_change():
    clock = Clock(at(7))
    store, sch, sid = _daily(clock)
    grants = ConditionalGrants(store, sch)
    grants.add_purchase(sid, "lotto.example", "lottery ticket", 5000, "KRW", max_count=0)

    def snapshot() -> tuple[Any, ...]:
        g = [tuple(r) for r in store._db.execute("SELECT * FROM schedule_grants ORDER BY id").fetchall()]
        s = store._db.execute("SELECT id, name, prompt, cron, timezone, enabled FROM schedules").fetchall()
        return tuple(g), tuple(tuple(r) for r in s)
    before = snapshot()
    ZoneFollow(store, sch, lambda *a, **k: None).moved("Asia/Shanghai")
    assert snapshot() == before and before[0]                    # the grant rows and the schedule's own fields are the same
    assert [g["schedule_id"] for g in grants.list(sid)] == [sid]


def test_a_schedule_with_a_zone_of_its_own_and_a_one_time_run_are_not_moved():
    clock = Clock(at(7))
    store = Store(":memory:")
    store.set_profile(timezone="Asia/Seoul")
    sch = Schedules(store, clock=clock)
    own = sch.create("own zone", "x", cron=CRON_9, timezone="Europe/London")["id"]
    once = sch.create("once", "y", run_at=at(15))["id"]
    before = (_next(sch, own), _next(sch, once))
    ZoneFollow(store, sch, lambda *a, **k: None).moved("Asia/Shanghai")
    assert (_next(sch, own), _next(sch, once)) == before


async def test_the_finder_and_the_runner_see_the_change_at_the_next_look_without_a_restart():
    from assistant.follow.items import ItemFinder
    from test_all_day_zone import AllTrip, adz_runner
    store = Store(":memory:")
    store.set_profile(timezone="Asia/Seoul")
    follow_tz = lambda: ZoneInfo(store.profile()["timezone"])    # noqa: E731  (what server.py passes: the function, read at every pass)
    ev = {"id": "g1", "title": "late call", "start": at(0, 30, day=4), "end": at(1, 30, day=4), "all_day": False}   # 23:30 on 12-03 in Shanghai

    async def calendar() -> list[dict[str, Any]]:
        return [dict(ev)]
    finder = ItemFinder(calendar=calendar, tz=follow_tz, kinds=AllTrip())
    runner = adz_runner(lambda: [], lambda: at(9), follow_tz)[0]
    now = at(9, day=1)
    assert (await finder.find(now))[0].refs["date"] == "2026-12-04" and runner.tz.key == "Asia/Seoul"
    ZoneFollow(store, Schedules(store), lambda *a, **k: None).moved("Asia/Shanghai")
    assert (await finder.find(now))[0].refs["date"] == "2026-12-03" and runner.tz.key == "Asia/Shanghai"


# ------------------------------------------------------------------------------------------------------------- R1 M2: the next occurrence in the NEW zone
LA = ZoneInfo("America/Los_Angeles")
KST, CST, LON, HST = SEOUL, SHANGHAI, ZoneInfo("Europe/London"), ZoneInfo("Pacific/Honolulu")


def _grants(store: Store) -> list[tuple[Any, ...]]:
    return [tuple(r) for r in store._db.execute("SELECT * FROM schedule_grants ORDER BY id").fetchall()]


def _ran(sch: Schedules, store: Store, clock: Clock, sid: int, t: float) -> None:
    clock.t = t
    sch.advance(sch._row(sid), t)
    store._run("UPDATE schedules SET last_run_at = ? WHERE id = ?", (t, sid))


def _simulate(sch: Schedules, store: Store, clock: Clock, sid: int, n: int = 5) -> list[float]:
    runs = []
    for _ in range(n):
        row = sch._row(sid)
        t = row["next_run"]
        clock.t = max(clock.t, t)
        assert [r["id"] for r in sch.due(clock.t)] == [sid]
        _ran(sch, store, clock, sid, clock.t)
        runs.append(t)
    return runs


CASES = [  # (name, cron, old zone, new zone, the last run (old zone local), the change moment (old zone local))
    ("daily KST->LA", CRON_9, KST, LA, datetime(2026, 12, 2, 9, 0, tzinfo=KST), datetime(2026, 12, 2, 11, 0, tzinfo=KST)),
    ("daily LA->KST", CRON_9, LA, KST, datetime(2026, 12, 1, 9, 0, tzinfo=LA), datetime(2026, 12, 1, 12, 0, tzinfo=LA)),
    ("daily KST->CST after the run", CRON_9, KST, CST, datetime(2026, 12, 2, 9, 0, tzinfo=KST), datetime(2026, 12, 2, 9, 5, tzinfo=KST)),
    ("daily KST->CST before the run", CRON_9, KST, CST, datetime(2026, 12, 1, 9, 0, tzinfo=KST), datetime(2026, 12, 2, 8, 55, tzinfo=KST)),
    ("daily CST->KST after the run", CRON_9, CST, KST, datetime(2026, 12, 2, 9, 0, tzinfo=CST), datetime(2026, 12, 2, 9, 5, tzinfo=CST)),
    ("daily CST->KST before the run", CRON_9, CST, KST, datetime(2026, 12, 1, 9, 0, tzinfo=CST), datetime(2026, 12, 2, 8, 55, tzinfo=CST)),
    ("daily across midnight, before", CRON_9, KST, LA, datetime(2026, 12, 1, 9, 0, tzinfo=KST), datetime(2026, 12, 1, 23, 58, tzinfo=KST)),
    ("daily across midnight, after", CRON_9, KST, HST, datetime(2026, 12, 2, 9, 0, tzinfo=KST), datetime(2026, 12, 2, 0, 2, tzinfo=KST).replace(day=3)),
    ("weekly KST->LA", "0 9 * * 3", KST, LA, datetime(2026, 12, 2, 9, 0, tzinfo=KST), datetime(2026, 12, 2, 11, 0, tzinfo=KST)),
    ("weekly LA->KST", "0 9 * * 3", LA, KST, datetime(2026, 12, 2, 9, 0, tzinfo=LA), datetime(2026, 12, 2, 12, 0, tzinfo=LA)),
]


@pytest.mark.parametrize("name,cron,old,new,last,change", CASES, ids=[c[0] for c in CASES])
def test_r1_m2_after_a_zone_change_every_local_day_has_one_run_and_none_is_skipped(name, cron, old, new, last, change):
    clock = Clock(last.timestamp() - 3600)
    store = Store(":memory:")
    store.set_profile(timezone=old.key)
    sch = Schedules(store, clock=clock)
    sid = sch.create("lotto", "buy the ticket", cron=cron)["id"]
    ConditionalGrants(store, sch).add_purchase(sid, "lotto.example", "lottery ticket", 5000, "KRW", max_count=0)
    grants = _grants(store)
    _ran(sch, store, clock, sid, last.timestamp())              # the run that already happened
    clock.t = change.timestamp()
    ZoneFollow(store, sch, lambda *a, **k: None).moved(new.key)
    first_next = sch._row(sid)["next_run"]
    runs = _simulate(sch, store, clock, sid, 5)
    local = [datetime.fromtimestamp(t, new) for t in runs]
    step = 7 if cron.endswith("3") else 1
    ran_day = datetime.fromtimestamp(last.timestamp(), new).date()
    assert local[0].date() > ran_day or step == 7, (name, local[0], ran_day)           # the day that was run is not run again
    assert runs[0] >= change.timestamp() and datetime.fromtimestamp(first_next, new) == local[0]
    today = datetime.fromtimestamp(change.timestamp(), new).date()
    assert (local[0].date() - today).days <= (1 if step == 1 else 7), (name, local[0])  # nothing is skipped: the first run is today's or tomorrow's
    assert all((b.date() - a.date()).days == step for a, b in zip(local[1:], local[2:])), (name, local)   # one run per local day (week), no gap
    assert all((x.hour, x.minute) == (9, 0) for x in local[1:]), (name, local)         # the same local hour
    assert _grants(store) == grants                                                    # what was allowed is untouched


def test_r1_m2_a_dst_zone_keeps_its_local_hour_on_the_day_its_offset_changes():
    """America/Los_Angeles starts daylight time at 2027-03-14 02:00. The first run after the change falls ON that day: a run found by
    shifting the old instant by the zones' offsets (or kept 24 h apart) would be at 08:00 or 10:00 there."""
    last = datetime(2027, 3, 14, 9, 0, tzinfo=KST)               # = 2027-03-13 16:00 in Los Angeles (standard time)
    clock = Clock(last.timestamp() - 3600)
    store = Store(":memory:")
    store.set_profile(timezone="Asia/Seoul")
    sch = Schedules(store, clock=clock)
    sid = sch.create("lotto", "buy the ticket", cron=CRON_9)["id"]
    _ran(sch, store, clock, sid, last.timestamp())
    clock.t = datetime(2027, 3, 14, 11, 0, tzinfo=KST).timestamp()
    ZoneFollow(store, sch, lambda *a, **k: None).moved("America/Los_Angeles")
    local = [datetime.fromtimestamp(t, LA) for t in _simulate(sch, store, clock, sid, 3)]
    assert [(x.month, x.day, x.hour, x.minute) for x in local] == [(3, 14, 9, 0), (3, 15, 9, 0), (3, 16, 9, 0)]
    assert local[0].utcoffset() == timedelta(hours=-7) and datetime(2027, 3, 13, 9, tzinfo=LA).utcoffset() == timedelta(hours=-8)


# ------------------------------------------------------------------------------------------------------------- R1 L1, L2, L3
def test_r1_l1_a_zone_follow_that_fails_loses_nothing_the_next_upload_sees_the_change_again():
    seen: list[str] = []
    boom = [True]

    def on_zone(z: str) -> None:
        if boom[0]:
            raise RuntimeError("the profile could not be written")
        seen.append(z)
    phones = PhoneCalendars(Store(":memory:"), clock=lambda: 1.0, on_zone=on_zone)
    phones.put("a", body("Asia/Seoul"))
    try:
        phones.put("a", body("Asia/Shanghai"))
    except RuntimeError:
        pass
    boom[0] = False
    phones.put("a", body("Asia/Shanghai"))                       # the retry
    assert seen == ["Asia/Shanghai"]


def test_r1_l2_a_snapshot_without_a_zone_keeps_the_last_known_zone():
    seen: list[str] = []
    phones = PhoneCalendars(Store(":memory:"), clock=lambda: 1.0, on_zone=seen.append)
    phones.put("a", body("Asia/Seoul"))
    phones.put("a", {k: v for k, v in body("Asia/Seoul").items() if k != "timezone"})
    phones.put("a", body("Asia/Shanghai"))
    assert seen == ["Asia/Shanghai"]


async def test_r1_l3_a_zone_the_model_sets_in_the_first_conversation_goes_through_the_same_path():
    from assistant.first_chat import settings_tool
    clock = Clock(at(11))
    store, sch, sid = _daily(clock)
    told: list[Any] = []
    zf = ZoneFollow(store, sch, lambda *a, **k: told.append(a))
    tools = settings_tool(store, None, None, zf.moved)
    tool = next(t for t in tools if t.name == "set_owner_settings") if isinstance(tools, (list, tuple)) else tools
    out = await tool.handler({"timezone": "Asia/Shanghai"})
    assert "Asia/Shanghai" in out and store.profile()["timezone"] == "Asia/Shanghai"
    assert _next(sch, sid) == at(9, day=3, zone=SHANGHAI)        # the schedules followed it
    assert told == []                                            # the owner said it in this very conversation: quiet, as a chat message's zone is


# ------------------------------------------------------------------------------------------------------------- R2 N-B: a run that is already due is not moved
DUE = [("KST->CST", KST, CST), ("CST->KST", CST, KST), ("LA->KST", LA, KST), ("KST->Kiritimati", KST, ZoneInfo("Pacific/Kiritimati"))]


@pytest.mark.parametrize("name,old,new", DUE, ids=[d[0] for d in DUE])
@pytest.mark.parametrize("cron,day", [("0 12 * * 1", 7), ("0 12 * * *", 1)], ids=["weekly Monday 12:00", "daily 12:00"])
def test_r2_nb_a_run_that_is_due_but_has_not_run_runs_now_once_and_the_grants_stay_the_same(name, old, new, cron, day):
    created = datetime(2026, 11, 30, 10, 0, tzinfo=old)           # a Monday
    clock = Clock(created.timestamp())
    store = Store(":memory:")
    store.set_profile(timezone=old.key)
    sch = Schedules(store, clock=clock)
    sid = sch.create("lotto", "buy the ticket", cron=cron)["id"]
    ConditionalGrants(store, sch).add_purchase(sid, "lotto.example", "lottery ticket", 5000, "KRW", max_count=0)
    grants = _grants(store)
    due_at = sch._row(sid)["next_run"]
    assert due_at == datetime(2026, 11, 30, 12, 0, tzinfo=old).timestamp()
    clock.t = due_at + 300                                         # 12:05: the scheduler was down, the run is due and not run yet
    ZoneFollow(store, sch, lambda *a, **k: None).moved(new.key)
    assert sch._row(sid)["next_run"] == due_at                     # left as it was: it runs now
    assert [r["id"] for r in sch.due(clock.t)] == [sid]
    _ran(sch, store, clock, sid, clock.t)                          # it runs, once
    assert sch.due(clock.t) == []
    nxt = datetime.fromtimestamp(sch._row(sid)["next_run"], new)
    assert (nxt.hour, nxt.minute) == (12, 0) and nxt.timestamp() > clock.t
    assert (nxt.date() - datetime.fromtimestamp(clock.t, new).date()).days <= day                # the next occurrence, not a week lost
    assert _grants(store) == grants


# ------------------------------------------------------------------------------------------------------------- R2 L-A: a rezone that fails once
def test_r2_la_a_rezone_that_fails_leaves_the_zone_and_the_schedules_as_they_were_and_the_retry_moves_both():
    clock = Clock(at(11))
    store, sch, sid = _daily(clock)
    before = _next(sch, sid)
    real, calls = sch.rezone, [0]

    def flaky() -> None:
        calls[0] += 1
        if calls[0] == 1:
            raise RuntimeError("the schedules could not be written")
        real()
    sch.rezone = flaky                                             # type: ignore[method-assign]
    zf = ZoneFollow(store, sch, lambda *a, **k: None)
    with pytest.raises(RuntimeError):
        zf.moved("Asia/Shanghai")
    assert store.profile()["timezone"] == "Asia/Seoul" and _next(sch, sid) == before     # nothing half done
    assert zf.moved("Asia/Shanghai") is True                                              # the retry still sees the change
    assert store.profile()["timezone"] == "Asia/Shanghai" and _next(sch, sid) == at(9, day=3, zone=SHANGHAI)


# ------------------------------------------------------------------------------------------------------------- R2 N-C: the first-chat wiring, through the server
async def test_r2_nc_a_zone_the_model_sets_in_the_first_conversation_moves_the_schedules_through_the_server(tmp_path):
    import httpx
    from assistant.providers import Done, TextDelta, ToolCall
    from assistant.server import Settings, create_app
    from test_first_chat import CONTENT
    from test_server import AUTH, TOKEN, Running, read_events
    steps = iter([[ToolCall("c1", "set_owner_settings", '{"timezone": "Asia/Shanghai"}'), Done("tool_calls")], [TextDelta("done"), Done("stop")]])

    async def fn(provider, request, **k):
        for ev in next(steps, [TextDelta("ok"), Done("stop")]):
            yield ev
    s = Settings(token=TOKEN, provider="p", model="m", cdp_host=None, home_dir=str(tmp_path / "home"), content_dir=str(CONTENT))
    app = create_app(s, stream_fn=fn)
    store = app.state.store
    store.set_profile(timezone="Asia/Seoul")
    sch = Schedules(store)
    sid = sch.create("daily", "do it", cron=CRON_9)["id"]
    before = _next(sch, sid)
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        async with c.stream("POST", "/api/talk", json={"text": "I am in Shanghai"}) as r:
            await read_events(r)
    assert store.profile()["timezone"] == "Asia/Shanghai"
    nxt = datetime.fromtimestamp(_next(sch, sid), SHANGHAI)
    assert (nxt.hour, nxt.minute) == (9, 0) and _next(sch, sid) != before


# ------------------------------------------------------------------------------------------------------------- R3 N-B2: one run per occurrence
KIR = ZoneInfo("Pacific/Kiritimati")
NY = ZoneInfo("America/New_York")


def _due_then_zone(cron: str, old: ZoneInfo, new: ZoneInfo, change: datetime, *, base: datetime, ran_on_time: bool, grant: bool = True,
                   ran_before: bool = False):
    """A schedule made on the Sunday before `base` (a Monday, 12:00 in `old`), the zone changed at `change` (old-zone local), and the
    scheduler going on from there: every instant it ran at, with the table of grants checked untouched."""
    step = timedelta(days=7 if cron.endswith("1") else 1)
    clock = Clock((base - (step if ran_before else timedelta(0)) - timedelta(hours=23, minutes=30)).timestamp())
    store = Store(":memory:")
    store.set_profile(timezone=old.key)
    sch = Schedules(store, clock=clock)
    moved: list[Any] = []
    sch.on_task_changed = moved.append
    sid = sch.create("lotto", "buy the ticket", cron=cron)["id"]
    if ran_before:                                                   # the occurrence before this one ran on time, and the one now is still to run
        clock.t = (base - step).timestamp()
        _ran(sch, store, clock, sid, clock.t)
    if grant:
        ConditionalGrants(store, sch).add_purchase(sid, "lotto.example", "lottery ticket", 5000, "KRW", max_count=0)
    grants = _grants(store)

    def no_update(*_a: Any, **_k: Any) -> None:
        raise AssertionError("a zone change must never go through update()")
    sch.update = no_update                                           # type: ignore[method-assign]
    ran: list[float] = []
    if ran_on_time:
        clock.t = base.timestamp()
        _ran(sch, store, clock, sid, clock.t)
        ran.append(clock.t)
    clock.t = change.timestamp()
    ZoneFollow(store, sch, lambda *a, **k: None).moved(new.key)
    return sch, store, clock, sid, ran, grants, moved


def _go_on(sch: Schedules, store: Store, clock: Clock, sid: int, ran: list[float], n: int = 6) -> list[float]:
    """The scheduler comes back at the change and runs whatever is due, then goes on to each next run."""
    out = list(ran)
    for _ in range(n):
        row = sch._row(sid)
        at = max(clock.t, row["next_run"])
        clock.t = at
        assert [r["id"] for r in sch.due(clock.t)] == [sid], (at,)
        _ran(sch, store, clock, sid, at)
        out.append(at)
    return out


R3_CASES = [  # the reviewer's five: (name, cron, old, new, the zone change at (old-zone local), the Monday run it is due for)
    ("daily Seoul->Shanghai 12:05", CRON_9.replace("0 9", "0 12"), KST, CST),
    ("daily LA->Seoul 12:05", CRON_9.replace("0 9", "0 12"), LA, KST),
    ("daily Kiritimati->Seoul 12:05", CRON_9.replace("0 9", "0 12"), KIR, KST),
    ("weekly Monday Seoul->Shanghai 12:05 with a grant", "0 12 * * 1", KST, CST),
    ("weekly Monday Kiritimati->Seoul 12:05 with a grant", "0 12 * * 1", KIR, KST),
]


@pytest.mark.parametrize("name,cron,old,new", R3_CASES, ids=[c[0] for c in R3_CASES])
def test_r3_a_due_run_that_runs_after_the_zone_change_is_not_run_again_the_same_local_day(name, cron, old, new):
    base = datetime(2026, 11, 30, 12, 0, tzinfo=old)
    sch, store, clock, sid, ran, grants, moved = _due_then_zone(cron, old, new, base + timedelta(minutes=5), base=base, ran_on_time=False)
    runs = _go_on(sch, store, clock, sid, ran, 3)
    first = datetime.fromtimestamp(runs[0], new)
    second = datetime.fromtimestamp(runs[1], new)
    assert runs[0] == base.timestamp() + 300                                         # the due run runs at once (the change moment)
    assert second.date() > first.date() and second.date() > datetime.fromtimestamp(base.timestamp(), new).date()   # not the same local day again
    assert _grants(store) == grants and moved == []


# ------------------------------------------------------------------------------------------------------------- R3: the sweep
ZONE_PAIRS = [("KST->CST", KST, CST), ("CST->KST", CST, KST), ("KST->LA", KST, LA), ("LA->KST", LA, KST), ("KST->Kiritimati", KST, KIR),
              ("Kiritimati->KST", KIR, KST), ("KST->NewYork", KST, NY), ("NewYork->KST", NY, KST)]
CHANGES = [("11:55", 0, 11, 55), ("12:05", 0, 12, 5), ("18:00", 0, 18, 0), ("23:30", 0, 23, 30), ("00:30 next day", 1, 0, 30), ("06:00", 0, 6, 0)]


def _sweep_cases() -> list[Any]:
    out = []
    for pname, old, new in ZONE_PAIRS:
        for cron_name, cron in (("daily", CRON_9.replace("0 9", "0 12")), ("weekly", "0 12 * * 1")):
            for cname, plus, h, m in CHANGES:
                for state in ("unrun", "ran", "prev"):
                    if state == "ran" and (plus == 0 and (h, m) < (12, 0)):
                        continue                                   # it could not have run on time before the change
                    out.append(pytest.param(pname, old, new, cron_name, cron, plus, h, m, state, id=f"{pname}-{cron_name}-{cname}-{state}"))
    return out


SWEEP = _sweep_cases()


def test_r3_the_sweep_has_its_cases():
    assert len(SWEEP) == 8 * 2 * (6 + 4 + 6)                         # 256


@pytest.mark.parametrize("pname,old,new,cron_name,cron,plus,h,m,state", SWEEP)
def test_r3_sweep_one_run_per_occurrence_never_none_never_two_grants_untouched(pname, old, new, cron_name, cron, plus, h, m, state):
    dst = "NewYork" in pname
    base = datetime(2027, 3, 8, 12, 0, tzinfo=old) if dst else datetime(2026, 11, 30, 12, 0, tzinfo=old)   # a Monday; the DST pairs cross 03-14
    change = (base + timedelta(days=plus)).replace(hour=h, minute=m)
    sch, store, clock, sid, ran, grants, moved = _due_then_zone(cron, old, new, change, base=base, ran_on_time=(state == "ran"),
                                                                ran_before=(state == "prev"))
    runs = _go_on(sch, store, clock, sid, ran, 6)
    step = 7 if cron_name == "weekly" else 1
    dates = [datetime.fromtimestamp(t, new).date() for t in runs]                                       # the owner is in the new zone now
    assert len(set(dates)) == len(dates), ("two runs on one local day in", new.key, dates)                # never two for one occurrence
    after = runs[len(ran):]
    local = [datetime.fromtimestamp(t, new) for t in after]
    gaps = [(b.date() - a.date()).days for a, b in zip(local, local[1:])]
    assert all(g == step for g in gaps[1:]) and gaps[0] in ((1, 2) if step == 1 else tuple(range(1, 9))), local   # never none; the first gap spans the change
    assert all((x.hour, x.minute) == (12, 0) for x in local[1:])                                           # the same local hour
    today = datetime.fromtimestamp(change.timestamp(), new).date()
    assert 0 <= (local[0].date() - today).days <= (1 if step == 1 else 7), (local[0], today)               # the first is today's (due) or the next
    if state in ("unrun", "prev"):                                   # nothing has run in this period: the first run is the due one (at the change) or the next local 12:00
        t0 = datetime.fromtimestamp(change.timestamp(), new)
        c = t0.replace(hour=12, minute=0, second=0, microsecond=0)
        while c <= t0 or (step == 7 and c.weekday() != 0):
            c = (c + timedelta(days=1)).replace(hour=12, minute=0)   # (wall-clock days: the local 12:00 of the next day, whatever its offset)
        due_now = runs[0] == change.timestamp()
        assert due_now or runs[0] == c.timestamp(), (local[0], c)
    if ran:
        gap = (local[0].date() - datetime.fromtimestamp(ran[0], new).date()).days
        assert gap in ((1, 2) if step == 1 else tuple(range(1, 9))), gap
    assert _grants(store) == grants and moved == []                                                       # no permission read as changed


# ------------------------------------------------------------------------------------------------------------- R3 W6: the chat turn
async def test_r3_w6_a_zone_move_that_fails_does_not_fail_the_chat_turn_and_is_logged(tmp_path, monkeypatch):
    import logging
    import httpx
    from assistant.providers import Done, TextDelta
    from assistant.server import Settings, create_app
    from test_first_chat import CONTENT
    from test_server import AUTH, TOKEN, Running, read_events

    def boom(self: Schedules) -> None:
        raise RuntimeError("the schedules could not be written")
    monkeypatch.setattr(Schedules, "rezone", boom)

    async def fn(provider, request, **k):
        yield TextDelta("answered")
        yield Done("stop")
    s = Settings(token=TOKEN, provider="p", model="m", cdp_host=None, home_dir=str(tmp_path / "home"), content_dir=str(CONTENT))
    app = create_app(s, stream_fn=fn)
    app.state.store.set_profile(timezone="Asia/Seoul")
    lines: list[logging.LogRecord] = []

    class Grab(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            lines.append(record)
    grab = Grab()
    logger = logging.getLogger("uvicorn.error")
    try:
        async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
            logger.addHandler(grab)                                  # (the server sets its own handlers up when it starts)
            async with c.stream("POST", "/api/talk", json={"text": "hi", "timezone": "Asia/Shanghai"}) as r:
                assert r.status_code == 200
                events = await read_events(r)
    finally:
        logger.removeHandler(grab)
    assert any(e["type"] == "done" or "answered" in json.dumps(e) for e in events)                  # the turn went on and answered
    assert app.state.store.profile()["timezone"] == "Asia/Seoul"                                      # the zone stayed as it was
    assert any("could not move the owner's time zone" in r.getMessage() for r in lines), [r.getMessage() for r in lines]   # and it was logged


def test_r3_a_schedule_that_names_two_times_a_day_keeps_both_after_a_zone_change():
    """Only a schedule that names a single time a day has a local day that a run spends: another time of the same day is its own occurrence."""
    clock = Clock(datetime(2026, 12, 2, 9, 0, tzinfo=KST).timestamp())
    store = Store(":memory:")
    store.set_profile(timezone="Asia/Seoul")
    sch = Schedules(store, clock=clock)
    sid = sch.create("twice", "do it", cron="0 9,15 * * *")["id"]
    _ran(sch, store, clock, sid, clock.t)                              # the 09:00 run
    clock.t += 300
    ZoneFollow(store, sch, lambda *a, **k: None).moved("Asia/Shanghai")
    assert datetime.fromtimestamp(_next(sch, sid), CST) == datetime(2026, 12, 2, 9, 0, tzinfo=CST)      # today's own times are not skipped


@pytest.mark.parametrize("cron,old,new", [("0 12 * * 1", KST, LA), ("0 12 * * *", KST, LA), ("0 12 * * 1", KST, CST)], ids=["weekly KST->LA", "daily KST->LA", "weekly KST->CST"])
def test_r3_the_occurrence_a_due_run_was_due_for_is_not_run_again_under_the_same_date_in_the_new_zone(cron, old, new):
    """Due Monday 12:00 in Seoul, run at 12:05 after the owner moved: Monday 12:00 in the new zone is that same occurrence."""
    base = datetime(2026, 11, 30, 12, 0, tzinfo=old)
    sch, store, clock, sid, ran, grants, moved = _due_then_zone(cron, old, new, base + timedelta(minutes=5), base=base, ran_on_time=False)
    runs = _go_on(sch, store, clock, sid, ran, 3)
    assert datetime(2026, 11, 30, 12, 0, tzinfo=new).timestamp() not in runs
    assert _grants(store) == grants


def test_r3_a_second_zone_change_remembers_the_zone_the_pending_runs_were_set_in():
    """Seoul -> Los Angeles while nothing is due, then Los Angeles -> Seoul when the run is due: the run was due in Los Angeles."""
    clock = Clock(datetime(2026, 12, 2, 8, 0, tzinfo=KST).timestamp())
    store = Store(":memory:")
    store.set_profile(timezone="Asia/Seoul")
    sch = Schedules(store, clock=clock)
    sid = sch.create("lotto", "buy the ticket", cron="0 12 * * *")["id"]
    zf = ZoneFollow(store, sch, lambda *a, **k: None)
    zf.moved("America/Los_Angeles")                                  # nothing is due: the next run is set again in Los Angeles
    due_at = _next(sch, sid)
    clock.t = due_at + 300                                           # 12:05 in Los Angeles: due and not run
    zf.moved("Asia/Seoul")                                           # = Thursday 05:05 in Seoul
    runs = _go_on(sch, store, clock, sid, [], 3)
    assert runs[0] == due_at + 300
    first = datetime.fromtimestamp(runs[0], KST)
    second = datetime.fromtimestamp(runs[1], KST)
    assert (second.date() - first.date()).days == 1 and (second.hour, second.minute) == (12, 0)
