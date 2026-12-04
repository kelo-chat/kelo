"""p-all-day-zone, Part A: an event's days are its own days, whatever zone the phone, the profile or the server is in.

Every test asserts days (first_day, last_day, days), ids, keys, merges and shown dates. None asserts that kind() returns "days" or a
follow outcome that relies on the span rule (p-follow-only-what-needs-care replaces it): the one allowed form is `kind(...) != "days"`.
Where an item must exist, a fake `kinds` says "trip" for every event it is given.

The Graph (Outlook) all-day shape used in test 5 is the shape the repository's own tests use (a hand-written row, no recorded payload
exists in the repository): it is UNVERIFIED against a live Graph answer (OPEN in the brief, section 13).
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import sqlite3
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from assistant import big_events
from assistant.calendars import CalAccount, Calendars, expand, title_digest
from assistant.event_kinds import EventKinds
from assistant.follow import items as follow_items
from assistant.follow.api import item_view
from assistant.follow.items import ItemFinder, item_when
from assistant.follow.plan import Planner
from assistant.follow.runner import FollowRunner
from assistant.follow.store import FollowStore
from assistant.microsoft_calendar import events_from
from assistant.notify_block import NotifyBlock
from assistant.nest_sources import NestCalendars
from assistant.phone_calendar import PhoneCalendars
from assistant.prompt import follow_line
from assistant.providers.types import Done, TextDelta
from assistant.store import Store

from test_follow_outside_titles import Activity, Home, Ledger
from test_follow_runner import FakeClock
from test_proactive import ts
from test_situation import rig

SEOUL, SHANGHAI, TOKYO = ZoneInfo("Asia/Seoul"), ZoneInfo("Asia/Shanghai"), ZoneInfo("Asia/Tokyo")
LONDON, NEW_YORK = ZoneInfo("Europe/London"), ZoneInfo("America/New_York")
NOW = datetime(2026, 12, 1, 9, 0, tzinfo=SEOUL).timestamp()
DAY = "2026-12-03"
FIXTURES = Path(__file__).parent / "fixtures" / "app_requests"


def midnight(day: str, zone: str | ZoneInfo) -> float:
    y, m, d = (int(x) for x in day.split("-"))
    return datetime(y, m, d, tzinfo=ZoneInfo(zone) if isinstance(zone, str) else zone).timestamp()


def after(day: str) -> str:
    return (date.fromisoformat(day) + timedelta(days=1)).isoformat()


def ndays(ev: dict[str, Any], tz: ZoneInfo) -> int:
    return (big_events.last_day(ev, tz) - big_events.first_day(ev, tz)).days + 1


def android_body(phone_zone: str, events: list[dict[str, Any]]) -> dict[str, Any]:
    """The PUT /api/phone-calendar body the Android app makes (PhoneCalendarRules.clean + snapshot): an all-day event has its own `day` and
    `last_day` (the UTC dates CalendarContract stores) and start/end at the phone's current-zone midnights."""
    out = []
    for i, e in enumerate(events):
        row = {"id": 100 + i, "title": e["title"], "location": "", "calendar": "c", "attendees": 0}
        if e.get("all_day"):
            row.update({"all_day": True, "day": e["day"], "last_day": e["last_day"], "start": midnight(e["day"], phone_zone),
                        "end": midnight(after(e["last_day"]), phone_zone)})
        else:
            row.update({"all_day": False, "start": e["start"], "end": e["end"], **({"zone": e["zone"]} if e.get("zone") else {})})
        out.append(row)
    return {"device_name": "Pixel", "timezone": phone_zone, "window_start": NOW - 7 * 86400, "window_end": NOW + 60 * 86400, "events": out}


def all_day(title: str, day: str = DAY, last_day: str | None = None) -> dict[str, Any]:
    return {"title": title, "all_day": True, "day": day, "last_day": last_day or day}


def hub_over(phones: PhoneCalendars, profile: list[str], **kw: Any) -> Calendars:
    return Calendars(None, None, phones, kw.get("google"), None, timezone_name=lambda: profile[0], clock=lambda: NOW)


async def read_phone(body: dict[str, Any], profile_zone: str, *, all_day_events: bool = True) -> list[dict[str, Any]]:
    """The real phone path: PhoneCalendars.put -> Calendars phone branch (the profile zone is the reader's zone)."""
    phones = PhoneCalendars(Store(":memory:"), clock=lambda: NOW)
    phones.put("owner", body)
    hub = hub_over(phones, [profile_zone])
    start = datetime.fromtimestamp(body["window_start"], timezone.utc)
    end = datetime.fromtimestamp(body["window_end"], timezone.utc)
    return await hub._events_of(CalAccount("phone", "phone", "Phone"), start, end, all_day=all_day_events, tool="test", limit=None, keep=None,
                                capped=[])


class AllTrip:
    """A fake kinds: the model says "trip" for everything it is asked about (no kind() outcome is asserted)."""
    async def classify(self, events: list[dict[str, Any]], tz: Any, **_kw: Any) -> dict[str, str]:
        return {big_events.event_key(e): "trip" for e in events}


async def find(events: list[dict[str, Any]], tz: Any = SEOUL, now: float = NOW):
    async def calendar() -> list[dict[str, Any]]:
        return [dict(e) for e in events]
    return await ItemFinder(calendar=calendar, tz=tz, kinds=AllTrip()).find(now)


# ------------------------------------------------------------------------------------------------------------- 1-3 days
async def test_a_one_day_all_day_event_reported_at_shanghai_midnight_is_one_day_in_seoul():
    ev = (await read_phone(android_body("Asia/Shanghai", [all_day("출근")]), "Asia/Seoul"))[0]
    assert ev["all_day"] and ev["day"] == ev["last_day"] == DAY
    assert big_events.first_day(ev, SEOUL) == big_events.last_day(ev, SEOUL) and big_events.days(ev, SEOUL) == 1
    assert big_events.kind(ev, SEOUL) != "days"
    got = big_events.ahead([ev], NOW, SEOUL, model={big_events.event_key(ev): "trip"})
    assert len(got) == 1 and got[0]["first"] == got[0]["last"]


async def test_the_same_event_at_home_is_one_day():
    ev = (await read_phone(android_body("Asia/Seoul", [all_day("출근")]), "Asia/Seoul"))[0]
    assert ev["day"] == ev["last_day"] == DAY and ndays(ev, SEOUL) == 1 and big_events.kind(ev, SEOUL) != "days"
    got = big_events.ahead([ev], NOW, SEOUL, model={big_events.event_key(ev): "trip"})
    assert len(got) == 1 and got[0]["first"] == got[0]["last"]


@pytest.mark.parametrize("phone_zone", ["Asia/Shanghai", "Asia/Seoul"])
async def test_a_real_two_day_all_day_event_is_two_days_from_any_zone(phone_zone):
    ev = (await read_phone(android_body(phone_zone, [all_day("Busan", DAY, "2026-12-04")]), "Asia/Seoul"))[0]
    assert ndays(ev, SEOUL) == 2 and big_events.last_day(ev, SEOUL) == date(2026, 12, 4)
    assert big_events.days(ev, SEOUL) == 2


# ------------------------------------------------------------------------------------------------------------- 4 timed
async def test_a_timed_overnight_event_keeps_its_true_length_across_zones():
    # (a) 23:00 -> 20:00 next day, written in Shanghai
    a = {"title": "night", "start": datetime(2026, 12, 3, 23, 0, tzinfo=SHANGHAI).timestamp(), "end": datetime(2026, 12, 4, 20, 0, tzinfo=SHANGHAI).timestamp(),
         "zone": "Asia/Shanghai"}
    ev = (await read_phone(android_body("Asia/Shanghai", [a]), "Asia/Seoul"))[0]
    assert ev["end"] - ev["start"] == 21 * 3600 and ev.get("zone") == "Asia/Shanghai"
    assert (big_events.first_day(ev, SEOUL), big_events.last_day(ev, SEOUL)) == (date(2026, 12, 3), date(2026, 12, 4))
    # (b) a 00:00 -> 00:00 block written in Shanghai, with its zone: one day (counted in Shanghai), finder in Seoul
    b = {"title": "block", "start": midnight(DAY, SHANGHAI), "end": midnight(after(DAY), SHANGHAI), "zone": "Asia/Shanghai"}
    ev = (await read_phone(android_body("Asia/Shanghai", [b]), "Asia/Seoul"))[0]
    assert ndays(ev, SEOUL) == 1 and big_events.first_day(ev, SEOUL) == date(2026, 12, 3)
    # (c) the same block from an old app (no zone): counted in the finder's zone, the documented fallback
    c = {k: v for k, v in b.items() if k != "zone"}
    ev = (await read_phone(android_body("Asia/Shanghai", [c]), "Asia/Seoul"))[0]
    assert "zone" not in ev and (big_events.first_day(ev, SEOUL), big_events.last_day(ev, SEOUL)) == (date(2026, 12, 3), date(2026, 12, 4))


# ------------------------------------------------------------------------------------------------------------- 5 Outlook
@pytest.mark.parametrize("zone", [SEOUL, LONDON, NEW_YORK])
def test_an_outlook_one_day_all_day_event_is_one_day_in_every_zone(zone):
    """UNVERIFIED shape: Graph's all-day row as the repository's tests write it (UTC midnights under Prefer outlook.timezone="UTC"); no
    recorded payload exists. OPEN (brief 13)."""
    row = {"id": "a", "subject": "H", "isAllDay": True, "start": {"dateTime": "2026-12-03T00:00:00.0000000"},
           "end": {"dateTime": "2026-12-04T00:00:00.0000000"}}
    ev = events_from([row], all_day=True)[0]
    assert ev["day"] == ev["last_day"] == DAY and ndays(ev, zone) == 1 and big_events.days(ev, zone) == 1


# ------------------------------------------------------------------------------------------------------------- 6 Google, CalDAV, zone at each pass
ICS = ("BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:x\r\nBEGIN:VEVENT\r\nUID:holiday@test\r\nDTSTART;VALUE=DATE:20261203\r\n"
       "DTEND;VALUE=DATE:20261204\r\nSUMMARY:Holiday\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n")


def test_google_and_caldav_all_day_events_keep_their_days_when_the_profile_zone_moves():
    acct = CalAccount("google:g", "google", "Google", address="me@gmail.test")
    row = {"id": "e1", "title": "H", "start": datetime(2026, 12, 3, tzinfo=SHANGHAI), "end": datetime(2026, 12, 4, tzinfo=SHANGHAI),
           "all_day": True, "location": ""}
    g = Calendars._google_shaped(acct, [row], True)[0]
    assert g["day"] == g["last_day"] == DAY and ndays(g, SEOUL) == 1
    a, b = datetime(2026, 12, 1, tzinfo=timezone.utc), datetime(2026, 12, 20, tzinfo=timezone.utc)
    c = expand([ICS], a, b, SHANGHAI)[0]
    assert c["day"] == c["last_day"] == DAY and ndays(c, SEOUL) == 1


async def test_the_finder_and_the_runner_read_the_zone_at_every_pass():
    zone = [SEOUL]
    # 00:30 in Seoul on 12-04 is 23:30 in Shanghai on 12-03
    ev = {"id": "g1", "title": "late call", "start": datetime(2026, 12, 4, 0, 30, tzinfo=SEOUL).timestamp(),
          "end": datetime(2026, 12, 4, 1, 30, tzinfo=SEOUL).timestamp(), "all_day": False}

    async def calendar() -> list[dict[str, Any]]:
        return [dict(ev)]
    finder = ItemFinder(calendar=calendar, tz=lambda: zone[0], kinds=AllTrip())
    assert (await finder.find(NOW))[0].refs["date"] == "2026-12-04"
    zone[0] = SHANGHAI
    assert (await finder.find(NOW))[0].refs["date"] == "2026-12-03"
    runner = adz_runner(lambda: [], FakeClock(NOW), lambda: zone[0])[0]
    assert runner.tz.key == "Asia/Shanghai"
    zone[0] = TOKYO
    assert runner.tz.key == "Asia/Tokyo"
    runner.tz = ZoneInfo("Europe/London")
    assert runner.tz.key == "Europe/London"
    finder.tz = ZoneInfo("America/New_York")
    assert finder.tz.key == "America/New_York"


# ------------------------------------------------------------------------------------------------------------- 7 ids
async def test_phone_all_day_ids_do_not_change_with_the_zone():
    digest = title_digest("출근"[:40])
    ids, legacy = set(), []
    for zone in ("Asia/Seoul", "Asia/Shanghai"):
        ev = (await read_phone(android_body(zone, [all_day("출근")]), "Asia/Seoul"))[0]
        ids.add(ev["id"])
        legacy.append(ev.get("legacy_id"))
        assert ev["legacy_id"] == f"phone:{int(midnight(DAY, zone))}:{digest}"   # main's id, the alias for stored rows
    assert ids == {f"phone:{DAY}:{digest}"} and legacy[0] != legacy[1]


async def test_caldav_all_day_ids_do_not_change_with_the_zone(tmp_path):
    from caldav_fake import FakeCalDav
    from test_calendars import NOW as CAL_NOW, NoGoogle, NoOutlook, NoPhone
    from assistant.mail import Mail
    store = Store(tmp_path / "s.db")
    got = []
    with FakeCalDav(host="dav.fastmail.com", prefix="/dav/") as fake:
        for zone in ("Asia/Seoul", "Asia/Shanghai"):
            cal = Calendars(store, Mail(store), NoPhone(), NoGoogle(), NoOutlook(), fetcher=fake.fetcher, timezone_name=lambda z=zone: z,
                            clock=lambda: CAL_NOW)
            if not cal.accounts():
                await cal.connect("https://dav.fastmail.com/dav/", "me@example.com", "app-pass-123")
            a = datetime.fromtimestamp(CAL_NOW - 86400, timezone.utc)
            evs = await cal.events_of(cal.accounts()[0], a, a + timedelta(days=5), all_day=True)
            got.append((zone, next(e for e in evs if e["title"] == "Holiday")))
    (_, s), (_, h) = got
    assert s["id"] == h["id"] and s["id"].endswith(":2026-11-09") and s["day"] == s["last_day"] == "2026-11-09"
    for zone, ev in got:
        assert ev["legacy_id"] == ev["id"].rsplit(":", 1)[0] + f":{int(midnight('2026-11-09', zone))}"


class NestStub:
    class P:
        id = "nx"
        provides = {"calendar": {"events": {"select": "", "fields": {"title": "title", "start": "start", "end": "end"}}}}

    def providing(self, _kind: str) -> list[Any]:
        return [self.P]

    async def provide(self, *_a: Any) -> Any:
        return [{"title": "Holiday", "start": DAY, "end": after(DAY)}]


async def test_a_nest_all_day_event_with_no_id_is_keyed_by_its_day():
    out = []
    a = datetime.fromtimestamp(NOW, timezone.utc)
    for zone in (SEOUL, SHANGHAI):
        ev = (await NestCalendars(NestStub()).events("nx", a, a + timedelta(days=30), all_day=True, tz=zone))[0]
        out.append((zone, ev))
    from assistant.nest_sources import nest_event_id
    assert out[0][1]["id"] == out[1][1]["id"] == nest_event_id("nx", DAY)   # the id is the package and the digest of the day (p-nest-id-key)
    for zone, ev in out:
        assert ev["day"] == ev["last_day"] == DAY and ev["legacy_id"] == nest_event_id("nx", str(int(midnight(DAY, zone))))


# ------------------------------------------------------------------------------------------------------------- runner rig
def adz_runner(get_events, clock, tz, store: FollowStore | None = None, requests: list[str] | None = None):
    requests = requests if requests is not None else []

    async def stream(_provider: Any, req: Any, **_kw: Any):
        requests.append("planned")
        yield TextDelta(text='{"checks": [], "tell": {"lead": ["-1d"], "on_change": true}}')
        yield Done(finish_reason="stop")

    async def calendar() -> list[dict[str, Any]]:
        return [dict(e) for e in get_events()]

    async def ask(_system: str, user: str) -> dict | None:   # the owner's do-not-tell rules are read: nothing is blocked (so a new item IS planned)
        return {"blocked": [False]} if "rules" in user else None

    store = store or FollowStore(sqlite3.connect(":memory:", check_same_thread=False), clock=clock)
    runner = FollowRunner(store=store, finder=ItemFinder(calendar=calendar, kinds=AllTrip(), tz=tz),
                          planner=Planner(stream_fn=stream, model=lambda: ("agy", "m"), sources=[], clock=clock), sources=[],
                          activity=Activity(), proactive=Ledger(), home=Home(), jitter=False, clock=clock, tz=tz)
    runner.notify_block = NotifyBlock(ask)
    return runner, store


def old_row(raw: Any, key: str, title: str, starts_at: float, refs: dict[str, str], aliases: list[str] | None = None,
            ends_at: float | None = None) -> None:
    raw.execute("INSERT INTO follow_items(key, kind, title, starts_at, ends_at, place, refs, source, state, created_at, updated_at, aliases, "
                "outside_title, outside_place) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (key, "trip", f"trip {refs['date']}", starts_at, ends_at, "", json.dumps(refs), "calendar", "planned", NOW, NOW,
                 json.dumps(aliases or []), title, ""))


# ------------------------------------------------------------------------------------------------------------- 8 stored rows
async def test_a_stored_row_keyed_by_the_old_id_is_kept_and_not_planned_again():
    title = "출근"
    digest = title_digest(title)
    shanghai_start = midnight(DAY, SHANGHAI)
    old_key = f"cal:phone:{int(shanghai_start)}:{digest}"
    phone = ["Asia/Shanghai"]
    clock = FakeClock(NOW)
    planned: list[str] = []

    async def events() -> list[dict[str, Any]]:
        return await read_phone(android_body(phone[0], [all_day(title)]), "Asia/Seoul")

    cache: list[dict[str, Any]] = []
    runner, store = adz_runner(lambda: cache, clock, SEOUL, requests=planned)
    old_row(store._db, old_key, title, shanghai_start, {"date": DAY})   # the row main made (11-29): trip, a date, no all_day
    store._db.commit()
    cache[:] = await events()
    await runner.tick()
    keys = [i["key"] for i in store.list_items()]
    assert keys == [old_key], keys                                      # matched through the alias, not deleted, not duplicated
    assert planned == []
    assert f"cal:phone:{DAY}:{digest}" in store.get_item(old_key)["aliases"]
    phone[0] = "Asia/Seoul"
    cache[:] = await events()
    clock.advance(2000)
    await runner.tick()
    row = store.get_item(old_key)
    assert [i["key"] for i in store.list_items()] == [old_key] and row["starts_at"] == shanghai_start and planned == []


# ------------------------------------------------------------------------------------------------------------- 9 copies
async def test_phone_and_google_copies_of_one_all_day_event_are_one_item_across_zones():
    base = {"title": "출근", "all_day": True, "day": DAY, "last_day": DAY, "where": "", "own": True}
    phone = {**base, "id": f"phone:{DAY}:abc", "start": midnight(DAY, SHANGHAI), "end": midnight(after(DAY), SHANGHAI)}
    google = {**base, "id": "gcal:g1", "start": midnight(DAY, SEOUL), "end": midnight(after(DAY), SEOUL)}
    items = await find([phone, google])
    assert len(items) == 1
    other = ({"cal:phone:" + DAY + ":abc", "cal:gcal:g1"} - {items[0].key}).pop()
    assert other in items[0].aliases


# ------------------------------------------------------------------------------------------------------------- 10, 11 shown days
def tokyo_phone_event() -> dict[str, Any]:
    """A phone in Tokyo, the profile in Shanghai: the all-day event's start is 12-02 23:00 in Shanghai."""
    return {"id": f"phone:{DAY}:abc", "title": "출근", "where": "", "all_day": True, "day": DAY, "last_day": DAY, "own": True,
            "start": midnight(DAY, TOKYO), "end": midnight(after(DAY), TOKYO)}


async def test_every_shown_day_of_an_all_day_event_is_its_own_day(tmp_path):
    ev = tokyo_phone_event()
    item = (await find([ev], tz=SHANGHAI))[0]
    assert item.refs["date"] == DAY and item.refs.get("all_day")
    row = {"key": item.key, "title": item.title, "starts_at": item.starts_at, "refs": item.refs, "source": "calendar", "kind": "trip"}
    assert item_when(row, SHANGHAI) == DAY
    line = follow_line([{**row, "all_day": True, "day": DAY}], "Asia/Shanghai")
    assert f"{DAY} " in line and "2026-12-02" not in line
    r = rig(tmp_path, t=ts(2026, 12, 1, 9, 0), events=[ev])
    r.store.set_profile(timezone="Asia/Shanghai")
    r.agent.on("situation", lambda tools, user: "")
    text = (await r.sit.build_pack(r.clock.t, 0, 1)).render()
    assert f"{DAY} 출근" in text and "2026-12-02 출근" not in text
    r.p._events = [ev]
    block = r.p._calendar_block(SHANGHAI)   # (the lines sit inside the calendar fence)
    assert f"- {DAY} 출근" in block and "2026-12-02" not in block
    seen: list[str] = []

    async def ask(_system: str, user: str) -> dict | None:
        seen.append(user)
        return {"kinds": {"0": "trip"}}
    await EventKinds(ask).classify([ev], SHANGHAI)
    rows = json.loads(seen[0][seen[0].index("[{"): seen[0].rindex("}]") + 2])
    assert rows[0]["start"] == rows[0]["end"] == DAY
    store = FollowStore(sqlite3.connect(":memory:", check_same_thread=False), clock=lambda: NOW)
    store.save_item(item, state="planned")
    assert item_view(store, store.get_item(item.key))["day"] == DAY


async def test_the_follow_lead_key_is_the_proactive_key_for_an_all_day_event_from_another_zone(tmp_path):
    ev = tokyo_phone_event()
    now = datetime(2026, 12, 1, 9, 0, tzinfo=SHANGHAI).timestamp()
    big = big_events.ahead([ev], now, SHANGHAI, model={big_events.event_key(ev): "trip"})
    r = rig(tmp_path, t=now)
    cand = r.p.ahead_candidates(big, [2])[0]
    runner, _ = adz_runner(lambda: [], FakeClock(now), SHANGHAI)
    fire_at = datetime(2026, 12, 1, 10, 0, tzinfo=SHANGHAI).timestamp()
    assert runner._lead_key("출근", ev["start"], fire_at, day=DAY) == cand.key


# ------------------------------------------------------------------------------------------------------------- 12 lists
async def test_lists_show_one_copy_of_an_all_day_event_read_in_two_zones(tmp_path):
    phones = PhoneCalendars(Store(":memory:"), clock=lambda: NOW)
    phones.put("a", android_body("Asia/Seoul", [all_day("출근")]))
    phones.put("b", android_body("Asia/Shanghai", [all_day("출근")]))
    rows, _ = phones.events(NOW - 86400, NOW + 30 * 86400)
    assert len(rows) == 1

    from test_briefing_sources import FakeOutlook, build
    store = Store(tmp_path / "s.db")
    outlook = FakeOutlook([{"title": "출근", "all_day": True, "day": DAY, "at": midnight(DAY, SEOUL)}])
    src, cal, _ = build(store, outlook=outlook, phone=None)
    cal.phone.put("owner", android_body("Asia/Shanghai", [all_day("출근")]))
    ch = await src.events_and_total(datetime.fromtimestamp(NOW, timezone.utc), datetime.fromtimestamp(NOW + 30 * 86400, timezone.utc))
    assert len([e for e in ch.events if e["title"] == "출근"]) == 1


# ------------------------------------------------------------------------------------------------------------- 13 situation
async def test_the_situation_look_does_not_report_all_day_events_as_changed_after_a_zone_change(tmp_path):
    seoul = await read_phone(android_body("Asia/Seoul", [all_day("출근")]), "Asia/Seoul")
    shanghai = await read_phone(android_body("Asia/Shanghai", [all_day("출근")]), "Asia/Seoul")
    # the look before the deploy kept the main-shaped entry: the old id, no own days
    before = [{k: v for k, v in {**e, "id": e.get("legacy_id", e["id"])}.items() if k not in ("day", "last_day", "legacy_id")} for e in seoul]
    r = rig(tmp_path, t=ts(2026, 12, 1, 9, 0), events=before)
    r.agent.on("situation", lambda tools, user: "")
    await r.p.run()
    r.events[:] = seoul                                                      # the first look after the deploy: the old entry is carried over
    text = (await r.sit.build_pack(r.clock.t, 0, 1)).render()
    assert "NEW or CHANGED" not in text and "no longer on the calendar" not in text, text
    await r.p.run()
    r.events[:] = shanghai                                                   # then the phone changes zone: the same entry
    text = (await r.sit.build_pack(r.clock.t, 0, 1)).render()
    assert "NEW or CHANGED" not in text and "no longer on the calendar" not in text, text
    await r.p.run()
    r.events[:] = seoul
    text = (await r.sit.build_pack(r.clock.t, 0, 1)).render()
    assert "NEW or CHANGED" not in text and "no longer on the calendar" not in text, text


# ------------------------------------------------------------------------------------------------------------- 14 released apps
@pytest.mark.parametrize("name", ["android-0.10.9", "ios-0.10.7", "ios-0.10.8", "ios-0.10.9"])
async def test_a_released_app_snapshot_keeps_its_days(name):
    spec = json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8"))
    body = next(r["body"] for r in spec["requests"] if r["path"] == "/api/phone-calendar" and r["method"] == "PUT")
    events = []
    for e in body["events"]:
        if e.get("all_day"):
            events.append({**e, "start": midnight(e["day"], SHANGHAI), "end": midnight(after(e["last_day"]), SHANGHAI)})
        else:
            events.append(e)
    shanghai = {**body, "timezone": "Asia/Shanghai", "events": events}
    got = await read_phone(shanghai, "Asia/Seoul")
    for src in body["events"]:
        ev = next(g for g in got if g["title"] == src["title"])
        assert "zone" not in ev                                             # old app: no zone
        if src.get("all_day"):
            want = (date.fromisoformat(src["last_day"]) - date.fromisoformat(src["day"])).days + 1
            assert ndays(ev, SEOUL) == want
        else:
            assert (ev["start"], ev["end"]) == (src["start"], src["end"])


# ------------------------------------------------------------------------------------------------------------- the order of the two key changes
def _seed(db: Store, flag: bool) -> tuple[Any, dict[str, str]]:
    """Rows built by SQL: the item the 11-29 code made (a title-bearing phone key), a removed mark, a check and a work link."""
    FollowStore(db, clock=lambda: NOW)
    raw = db._db
    from assistant.carried import CarriedLinks
    CarriedLinks(db, None)
    start, start2 = midnight(DAY, SHANGHAI), midnight("2026-12-04", SHANGHAI)
    k = {"keep": f"cal:phone:{int(start)}:출근", "gone": f"cal:phone:{int(start2)}:재택",
         "keep_new": f"cal:phone:{int(start)}:{title_digest('출근')}", "gone_new": f"cal:phone:{int(start2)}:{title_digest('재택')}",
         "stable": f"cal:phone:{DAY}:{title_digest('출근')}", "stable_gone": f"cal:phone:2026-12-04:{title_digest('재택')}"}
    old_row(raw, k["keep"], "출근", start, {"date": DAY})
    raw.execute("INSERT INTO follow_removed(key, starts_at, removed_at) VALUES(?,?,?)", (k["gone"], start2, NOW))
    raw.execute("INSERT INTO follow_checks(item_key, kind, refs, window_start, window_end, next_at, created_at) VALUES(?,?,?,?,?,?,?)",
                (k["keep"], "weather", "{}", start, start + 3600, start, NOW))
    raw.execute("INSERT INTO work_follow(work_id, follow_key, how, created_at) VALUES(7, ?, 'agent', ?)", (k["keep"], NOW))
    if flag is False:
        raw.execute("DELETE FROM meta WHERE key = 'event_keys'")
    raw.commit()
    return raw, k


def _state(raw: Any) -> dict[str, Any]:
    return {"items": [r[0] for r in raw.execute("SELECT key FROM follow_items ORDER BY key")],
            "removed": sorted(r[0] for r in raw.execute("SELECT key FROM follow_removed")),
            "links": sorted(r[0] for r in raw.execute("SELECT follow_key FROM work_follow")),
            "checks": sorted(r[0] for r in raw.execute("SELECT item_key FROM follow_checks"))}


async def test_order_one_the_key_migration_runs_first_then_the_all_day_look(tmp_path):
    """The real deploy order: FollowStore migrates the title-bearing keys when the server opens the database (before any look); the
    first look with the all-day ids comes after. The item, its removed mark and its work link survive, with no second item."""
    db = Store(tmp_path / "o1.db")
    raw, k = _seed(db, flag=False)
    clock = FakeClock(NOW)
    planned: list[str] = []
    store = FollowStore(db, clock=clock)                                    # opening = the migration
    assert _state(raw) == {"items": [k["keep_new"]], "removed": [k["gone_new"]], "links": [k["keep_new"]], "checks": [k["keep_new"]]}
    evs = await read_phone(android_body("Asia/Shanghai", [all_day("출근"), all_day("재택", "2026-12-04")]), "Asia/Seoul")
    runner, _ = adz_runner(lambda: evs, clock, SEOUL, store=store, requests=planned)
    await runner.tick()
    assert _state(raw) == {"items": [k["keep_new"]], "removed": [k["gone_new"]], "links": [k["keep_new"]], "checks": [k["keep_new"]]}, _state(raw)
    assert planned == [] and k["stable"] in store.get_item(k["keep_new"])["aliases"]


async def test_order_two_the_all_day_rows_exist_first_then_the_key_migration_runs(tmp_path):
    """The other order: rows the all-day code wrote (day-form keys, legacy aliases, marks) meet the migration (flag absent, as on a restored
    database) next to a title-bearing row. Nothing the all-day code wrote is changed, the old row is migrated, and the item, its removed
    mark and its work link survive."""
    db = Store(tmp_path / "o2.db")
    raw, k = _seed(db, flag=True)
    # what a look of the all-day code writes for a second event: a day-form key whose alias is main's digest-form id, a mark under the
    # stable key and one under the alias, a check and a work link
    start2 = midnight("2026-12-04", SHANGHAI)
    old_row(raw, k["stable_gone"], "재택", start2, {"date": "2026-12-04", "all_day": "true"}, aliases=[k["gone_new"]])
    raw.execute("INSERT INTO follow_removed(key, starts_at, removed_at) VALUES(?,?,?)", (k["stable_gone"], start2, NOW))
    raw.execute("INSERT INTO follow_checks(item_key, kind, refs, window_start, window_end, next_at, created_at) VALUES(?,?,?,?,?,?,?)",
                (k["stable_gone"], "weather", "{}", start2, start2 + 3600, start2, NOW))
    raw.execute("INSERT INTO work_follow(work_id, follow_key, how, created_at) VALUES(8, ?, 'agent', ?)", (k["stable_gone"], NOW))
    raw.execute("DELETE FROM meta WHERE key = 'event_keys'")
    raw.commit()
    FollowStore(db, clock=lambda: NOW)                                      # the migration runs now
    got = _state(raw)
    assert got["items"] == sorted([k["keep_new"], k["stable_gone"]]), got
    assert sorted(got["removed"]) == sorted([k["gone_new"], k["stable_gone"]]) and got["links"] == sorted([k["keep_new"], k["stable_gone"]])
    assert got["checks"] == sorted([k["keep_new"], k["stable_gone"]])
    assert json.loads(raw.execute("SELECT aliases FROM follow_items WHERE key = ?", (k["stable_gone"],)).fetchone()[0]) == [k["gone_new"]]
    # a second open changes nothing
    FollowStore(db, clock=lambda: NOW)
    assert _state(raw) == got


# ------------------------------------------------------------------------------------------------------------- R1 B1: rows made in another zone
async def _tick_over(raw_store: FollowStore, title: str, zone: str, now: float = NOW) -> tuple[list[str], list[str]]:
    evs = await read_phone(android_body(zone, [all_day(title)]), "Asia/Seoul")
    planned: list[str] = []
    runner, _ = adz_runner(lambda: evs, FakeClock(now), SEOUL, store=raw_store, requests=planned)
    await runner.tick()
    return [i["key"] for i in raw_store.list_items()], planned


def _owner_rows(db: Store, title: str, form: str) -> tuple[Any, str]:
    """The owner's present state: his item was keyed while the phone was +08:00 (the zone int is Shanghai's midnight), with a check and
    a work link; the phone is +09:00 now."""
    FollowStore(db, clock=lambda: NOW)
    raw = db._db
    from assistant.carried import CarriedLinks
    CarriedLinks(db, None)
    start = midnight(DAY, SHANGHAI)
    key = f"cal:phone:{int(start)}:{title_digest(title[:40]) if form == 'digest' else title[:40]}"
    old_row(raw, key, title, start, {"date": DAY})
    raw.execute("INSERT INTO follow_checks(item_key, kind, refs, window_start, window_end, next_at, created_at) VALUES(?,?,?,?,?,?,?)",
                (key, "weather", "{}", start, start + 3600, start, NOW))
    raw.execute("INSERT INTO work_follow(work_id, follow_key, how, created_at) VALUES(7, ?, 'agent', ?)", (key, NOW))
    raw.commit()
    return raw, key


def _after_state(raw: Any) -> tuple[list[str], list[str], list[str]]:
    return ([r[0] for r in raw.execute("SELECT key FROM follow_items")], [r[0] for r in raw.execute("SELECT item_key FROM follow_checks")],
            [r[0] for r in raw.execute("SELECT follow_key FROM work_follow")])


@pytest.mark.parametrize("order", ["migration_first", "tick_first"])
@pytest.mark.parametrize("form", ["digest", "title"])
@pytest.mark.parametrize("title", ["출근", "abcdef0123"])   # the second is a title of exactly 10 hex characters
async def test_r1_b1_a_row_made_in_another_zone_is_the_same_item_after_the_phone_changed_zone(tmp_path, title, form, order):
    db = Store(tmp_path / "b1.db")
    raw, key = _owner_rows(db, title, form)
    if order == "migration_first":
        raw.execute("DELETE FROM meta WHERE key = 'event_keys'")
        raw.commit()
        store = FollowStore(db, clock=lambda: NOW)                              # the server opens the database: the key migration runs
        keys, planned = await _tick_over(store, title, "Asia/Seoul")
    else:
        store = FollowStore(db, clock=lambda: NOW)
        keys, planned = await _tick_over(store, title, "Asia/Seoul")            # the all-day look comes first ...
        raw.execute("DELETE FROM meta WHERE key = 'event_keys'")
        raw.commit()
        FollowStore(db, clock=lambda: NOW)                                      # ... and the migration after
    items, checks, links = _after_state(raw)
    assert len(items) == 1 and planned == [], (items, planned)                 # one item, never planned again
    assert checks == items and links == items, (items, checks, links)          # its check and its work link are still on it
    assert items[0].startswith("cal:phone:") and ":" + DAY not in items[0]     # it kept its own row (not the remade one)


# ------------------------------------------------------------------------------------------------------------- R1 M1: the chat list's span
@pytest.mark.parametrize("profile", [ZoneInfo("UTC"), ZoneInfo("America/Los_Angeles"), SEOUL])
def test_r1_m1_the_chat_list_shows_the_events_own_last_day_whatever_the_profile_zone(profile):
    from assistant.briefing_sources import _event_line
    ev = {"title": "trip", "own": True, "all_day": True, "day": "2026-12-03", "last_day": "2026-12-05", "start": midnight("2026-12-03", SEOUL),
          "end": midnight("2026-12-06", SEOUL), "source_id": "phone"}
    assert "2026-12-03 – 2026-12-05" in _event_line(ev, profile, False)


# ------------------------------------------------------------------------------------------------------------- R1 M3b: inputs where day != last_day
async def test_r1_m3_every_reader_carries_a_several_day_event_s_own_last_day():
    acct = CalAccount("google:g", "google", "Google", address="me@gmail.test")
    g = Calendars._google_shaped(acct, [{"id": "e", "title": "H", "start": datetime(2026, 12, 3, tzinfo=SHANGHAI), "end": datetime(2026, 12, 6, tzinfo=SHANGHAI),
                                         "all_day": True, "location": ""}], True)[0]
    ics = ICS.replace("DTEND;VALUE=DATE:20261204", "DTEND;VALUE=DATE:20261206")
    c = expand([ics], datetime(2026, 12, 1, tzinfo=timezone.utc), datetime(2026, 12, 20, tzinfo=timezone.utc), SHANGHAI)[0]
    o = events_from([{"id": "a", "subject": "H", "isAllDay": True, "start": {"dateTime": "2026-12-03T00:00:00.0000000"},
                      "end": {"dateTime": "2026-12-06T00:00:00.0000000"}}], all_day=True)[0]
    for ev in (g, c, o):
        assert (ev["day"], ev["last_day"]) == (DAY, "2026-12-05") and ndays(ev, SEOUL) == 3 and big_events.days(ev, LONDON) == 3
    a = datetime.fromtimestamp(NOW, timezone.utc)

    class Multi(NestStub):
        async def provide(self, *_a: Any) -> Any:
            return [{"title": "Holiday", "start": DAY, "end": "2026-12-06"}]
    n = (await NestCalendars(Multi()).events("nx", a, a + timedelta(days=30), all_day=True, tz=SHANGHAI))[0]
    assert (n["day"], n["last_day"]) == (DAY, "2026-12-05")


async def test_r1_m3_the_situation_look_sees_a_change_of_the_last_day_alone(tmp_path):
    two = await read_phone(android_body("Asia/Seoul", [all_day("trip", DAY, "2026-12-04")]), "Asia/Seoul")
    three = await read_phone(android_body("Asia/Seoul", [all_day("trip", DAY, "2026-12-05")]), "Asia/Seoul")
    assert two[0]["id"] == three[0]["id"]
    r = rig(tmp_path, t=ts(2026, 12, 1, 9, 0), events=two)
    r.agent.on("situation", lambda tools, user: "")
    await r.p.run()
    r.events[:] = three
    assert "NEW or CHANGED" in (await r.sit.build_pack(r.clock.t, 0, 1)).render()


async def test_r1_m3_the_finder_keeps_every_key_of_an_event_for_the_gone_rule():
    ev = (await read_phone(android_body("Asia/Shanghai", [all_day("출근")]), "Asia/Seoul"))[0]

    async def calendar() -> list[dict[str, Any]]:
        return [dict(ev)]
    finder = ItemFinder(calendar=calendar, tz=SEOUL, kinds=AllTrip())
    await finder.find(NOW)
    assert {follow_items.event_key(ev), "cal:" + ev["legacy_id"]} <= finder.seen_keys and follow_items.event_key(ev) != "cal:" + ev["legacy_id"]


async def test_r1_m3_a_row_found_only_under_its_legacy_key_is_not_gone():
    """The gone rule reads seen_keys: a row stored under main's key of this very event is kept when the event is still there."""
    title = "출근"
    start = midnight(DAY, SHANGHAI)
    old_key = f"cal:phone:{int(start)}:{title_digest(title)}"
    clock = FakeClock(NOW)
    evs = await read_phone(android_body("Asia/Shanghai", [all_day(title)]), "Asia/Seoul")
    runner, store = adz_runner(lambda: evs, clock, SEOUL)
    old_row(store._db, old_key, title, start, {"date": DAY, "all_day": "true"})
    store._db.commit()
    runner.finder.known = None
    await runner.finder.find(NOW)                  # a look that sees the event
    assert old_key in runner.finder.seen_keys
    await runner.tick()
    assert [i["key"] for i in store.list_items()] == [old_key]


# ------------------------------------------------------------------------------------------------------------- R1: the Outlook OPEN
def test_r1_outlook_an_all_day_event_that_does_not_start_at_midnight_is_logged_once_without_its_title(caplog):
    import logging
    from assistant import microsoft_calendar as ms
    ms._ALL_DAY_TIME_LOGGED.clear()
    rows = [{"id": f"a{i}", "subject": f"SECRET-TITLE-{i}", "isAllDay": True, "start": {"dateTime": "2026-12-02T15:00:00.0000000"},
             "end": {"dateTime": "2026-12-03T15:00:00.0000000"}} for i in range(3)]
    with caplog.at_level(logging.INFO):
        got = events_from(rows, all_day=True, item="work-calendar")
    assert len(got) == 3 and got[0]["day"] == "2026-12-02"                      # nothing is guessed: the day is the one it always was
    said = [r.getMessage() for r in caplog.records if "all-day" in r.getMessage()]
    assert len(said) == 1 and "work-calendar" in said[0] and "SECRET-TITLE" not in said[0]
    with caplog.at_level(logging.INFO):
        events_from(rows, all_day=True, item="work-calendar")
    assert len([r for r in caplog.records if "all-day" in r.getMessage()]) == 1   # once


def test_r1_outlook_a_midnight_all_day_event_logs_nothing(caplog):
    import logging
    from assistant import microsoft_calendar as ms
    ms._ALL_DAY_TIME_LOGGED.clear()
    row = {"id": "a", "subject": "H", "isAllDay": True, "start": {"dateTime": "2026-12-03T00:00:00.0000000"}, "end": {"dateTime": "2026-12-04T00:00:00.0000000"}}
    with caplog.at_level(logging.INFO):
        events_from([row], all_day=True)
    assert not [r for r in caplog.records if "all-day" in r.getMessage()]


def test_r1_a_title_of_ten_hex_characters_is_migrated_like_any_other(tmp_path):
    """The migration skips a phone key whose tail is 10 hex characters (it is a digest already), unless the row's own words are exactly those."""
    title = "abcdef0123"
    db = Store(tmp_path / "hex.db")
    raw, key = _owner_rows(db, title, "title")
    assert key.endswith(":" + title)
    raw.execute("DELETE FROM meta WHERE key = 'event_keys'")
    raw.commit()
    FollowStore(db, clock=lambda: NOW)
    items, checks, links = _after_state(raw)
    new = f"cal:phone:{int(midnight(DAY, SHANGHAI))}:{title_digest(title)}"
    assert items == [new] and checks == [new] and links == [new]


# ------------------------------------------------------------------------------------------------------------- R2 N-A: only two all-day events are one by their day
def _timed(title: str, h1: int, h2: int, zone: ZoneInfo = SEOUL) -> dict[str, Any]:
    return {"title": title, "start": datetime(2026, 12, 3, h1, tzinfo=zone).timestamp(), "end": datetime(2026, 12, 3, h2, tzinfo=zone).timestamp()}


async def test_r2_na_an_all_day_event_and_two_timed_meetings_of_one_title_are_three_items():
    evs = await read_phone(android_body("Asia/Seoul", [all_day("회의"), _timed("회의", 14, 15), _timed("회의", 16, 17)]), "Asia/Seoul")
    assert len(evs) == 3
    planned: list[str] = []
    runner, store = adz_runner(lambda: evs, FakeClock(NOW), SEOUL, requests=planned)
    await runner.tick()
    assert len(store.list_items()) == 3 and len(planned) == 3                   # as on main: three items, the planner three times


async def test_r2_na_a_stored_timed_meeting_is_not_the_all_day_event_of_the_same_title():
    title = "회의"
    meeting = datetime(2026, 12, 3, 14, tzinfo=SEOUL).timestamp()
    evs = await read_phone(android_body("Asia/Seoul", [all_day(title), _timed(title, 14, 15)]), "Asia/Seoul")   # the meeting is still on the calendar
    planned: list[str] = []
    runner, store = adz_runner(lambda: evs, FakeClock(NOW), SEOUL, requests=planned)
    old_row(store._db, f"cal:phone:{int(meeting)}:{title_digest(title)}", title, meeting, {"date": DAY}, ends_at=meeting + 3600)
    store._db.commit()
    await runner.tick()
    assert len(store.list_items()) == 2 and len(planned) == 1                   # the meeting stays; the all-day event is its own item


# ------------------------------------------------------------------------------------------------------------- R2 N-C: one test for each survivor
async def _stored_all_day_then_event(stored_title: str, stored_day: str, event: dict[str, Any]) -> tuple[int, int]:
    start = midnight(stored_day, SHANGHAI)
    mine = all_day(stored_title, stored_day)                    # the stored event is still on the calendar, so its row stays
    evs = await read_phone(android_body("Asia/Seoul", [mine] if event == mine else [mine, event]), "Asia/Seoul")
    planned: list[str] = []
    runner, store = adz_runner(lambda: evs, FakeClock(NOW), SEOUL, requests=planned)
    old_row(store._db, f"cal:phone:{int(start)}:{title_digest(stored_title)}", stored_title, start, {"date": stored_day, "all_day": "true"},
            ends_at=start + 86400)
    store._db.commit()
    await runner.tick()
    return len(store.list_items()), len(planned)


async def test_r2_nc_an_all_day_phone_event_of_another_day_is_not_the_stored_one():
    assert await _stored_all_day_then_event("출근", DAY, all_day("출근", "2026-12-04")) == (2, 1)      # same words, another own day: its own item


async def test_r2_nc_an_all_day_phone_event_with_other_words_is_not_the_stored_one():
    assert await _stored_all_day_then_event("출근", DAY, all_day("재택")) == (2, 1)                    # same day, other words: its own item


async def test_r2_nc_the_same_words_on_the_same_day_are_the_stored_item():
    assert await _stored_all_day_then_event("출근", DAY, all_day("출근")) == (1, 0)                    # (the guard of the two above)


async def test_r2_nc_the_phone_branch_carries_the_own_last_day_and_the_days_follow_it_when_the_end_disagrees():
    ev = (await read_phone(android_body("Asia/Shanghai", [all_day("trip", DAY, "2026-12-04")]), "Asia/Seoul"))[0]
    assert (ev["day"], ev["last_day"]) == (DAY, "2026-12-04")                                    # day != last_day, read straight off the event
    odd = {**ev, "last_day": "2026-12-05"}                                                       # an end instant that says one day, the dates say three
    odd["end"] = odd["start"] + 86400
    assert big_events.days(odd, SEOUL) == 3 and big_events.last_day(odd, LONDON) == date(2026, 12, 5)
