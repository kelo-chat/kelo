"""calendar_marks.py: a mark of each calendar event Kelo itself added, changed or deleted (its id and version, never its content), so that a
later change by someone else can be told apart. Google's answer (the etag) and the phone's snapshot fingerprint. Nothing decides on it yet."""

import asyncio
import json
from datetime import datetime
from zoneinfo import ZoneInfo

from assistant.calendar_marks import CalendarMarks
from assistant.google_calendar import GoogleCalendar, calendar_tools
from assistant.google_web import GoogleWeb
from assistant.phone_calendar import PhoneCalendars, fingerprint
from assistant.phone_data import PhoneData
from assistant.store import Store

from test_google_calendar import CAL_SCOPE, FakeCalendarGoogle
from test_google_web import ADDRESS, CLIENT, RELAY, SECRET, j
from test_phone_data import phone_does, tools_by_name, ts

READ_ONLY = "openid email https://www.googleapis.com/auth/calendar.readonly"
SEOUL = ZoneInfo("Asia/Seoul")
KEY = ADDRESS.lower()
DENTIST = {"id": 41, "title": "치과", "start": ts("2026-11-09T15:00"), "end": ts("2026-11-09T16:00"), "calendar": "개인"}


class EtagCalendar(FakeCalendarGoogle):
    """Google's Calendar where every write gives the event a new etag, as Google does."""

    def __init__(self, scope=CAL_SCOPE):
        super().__init__(scope)
        self.n = 0
        for items in self.events.values():
            for ev in items:
                ev.setdefault("etag", '"0"')

    async def fetch(self, method, url, *, allowed_hosts, headers=None, content=None):
        r = await super().fetch(method, url, allowed_hosts=allowed_hosts, headers=headers, content=content)
        if method in ("POST", "PATCH") and url.startswith("https://www.googleapis.com/calendar/v3/") and r.status < 300:
            self.n += 1
            body = json.loads(r.body)
            body["etag"] = f'"{self.n}"'
            for items in self.events.values():
                for ev in items:
                    if ev.get("id") == body.get("id"):
                        ev["etag"] = body["etag"]
            return j(body)
        return r


async def connected(folder, scope=CAL_SCOPE):
    g = EtagCalendar(scope)
    st = Store(folder / "s.db")
    st.set_profile(timezone="Asia/Seoul")
    gw = GoogleWeb(st, relay=RELAY, fetcher=g.fetch)
    gw.set_app(CLIENT, SECRET)
    cal = GoogleCalendar(st, gw, fetcher=g.fetch)
    await cal.connect(ADDRESS, {"access_token": "ya29.cal", "refresh_token": "1//cal", "expires_in": 3599, "scope": scope})
    return g, st, cal, {t.name: t for t in calendar_tools(cal)}


def phone_setup(folder):
    st = Store(folder / "s.db")
    cals, data = PhoneCalendars(st), PhoneData(st)
    cals.put("1", {"device_name": "Pixel", "events": [DENTIST], "can_write": True, "write_calendar": {"id": 3, "name": "개인"}})
    tools = tools_by_name(data, cals)
    return st, cals, data, tools


def snapshot_event(cals, event_id):
    return next(e for e in cals.snapshots()[0]["events"] if e.get("id") == event_id)


# ---- Google Calendar

async def test_a_google_event_kelo_adds_or_changes_is_marked_with_the_version_google_answered(tmp_path):
    g, st, cal, tools = await connected(tmp_path)
    marks = CalendarMarks(st)
    await tools["gcal_create_event"].handler({"title": "팀 점심", "start": "2026-11-12T12:00", "end": "2026-11-12T13:00"})
    created = marks.get("google", KEY, "new1")
    assert created["op"] == "add" and created["version"] == '"1"'
    assert marks.by_kelo("google", KEY, "new1", '"1"')
    await tools["gcal_update_event"].handler({"event_id": "e1", "start": "2026-11-09T17:00", "end": "2026-11-09T18:00"})
    assert marks.by_kelo("google", KEY, "e1", '"2"')
    assert not marks.by_kelo("google", KEY, "e1", '"0"')


async def test_a_google_event_changed_after_kelos_write_is_not_kelos(tmp_path):
    g, st, cal, tools = await connected(tmp_path)
    marks = CalendarMarks(st)
    await tools["gcal_update_event"].handler({"event_id": "e1", "start": "2026-11-09T17:00", "end": "2026-11-09T18:00"})
    e1 = next(e for e in g.events["primary"] if e["id"] == "e1")
    e1.update(summary="치과 (변경)", etag='"7"')                       # the owner changed it in Google's own app
    rows = await cal.events(ADDRESS, datetime(2026, 11, 9, tzinfo=SEOUL), datetime(2026, 11, 10, tzinfo=SEOUL))
    row = next(r for r in rows if r["id"] == "e1")
    assert row["version"] == '"7"'
    assert not marks.by_kelo("google", KEY, "e1", row["version"])
    assert marks.get("google", KEY, "e1")["version"] == '"1"'


async def test_an_event_kelo_never_wrote_has_no_mark(tmp_path):
    g, st, cal, tools = await connected(tmp_path)
    marks = CalendarMarks(st)
    assert marks.get("google", KEY, "f1") is None
    assert not marks.by_kelo("google", KEY, "f1", '"0"')


async def test_a_refused_google_write_leaves_no_mark(tmp_path):
    g, st, cal, tools = await connected(tmp_path)
    marks = CalendarMarks(st)
    out = await tools["gcal_update_event"].handler({"event_id": "nope", "start": "2026-11-09T17:00", "end": "2026-11-09T18:00"})
    assert "refused" in out
    assert marks.get("google", KEY, "nope") is None
    (tmp_path / "ro").mkdir()
    _, st2, _, tools2 = await connected(tmp_path / "ro", scope=READ_ONLY)
    out = await tools2["gcal_create_event"].handler({"title": "x", "start": "2026-11-12T12:00"})
    assert "reading the calendar only" in out
    assert st2._all("SELECT COUNT(*) AS n FROM calendar_marks")[0]["n"] == 0


async def test_a_google_delete_by_kelo_is_marked_as_a_delete(tmp_path):
    g, st, cal, tools = await connected(tmp_path)
    marks = CalendarMarks(st)
    assert await tools["gcal_delete_event"].handler({"event_id": "e1"}) == "Deleted."
    row = marks.get("google", KEY, "e1")
    assert row["op"] == "delete" and row["version"] == ""
    assert not marks.by_kelo("google", KEY, "e1", "")


# ---- phone calendar

async def test_a_phone_add_is_bound_to_its_event_id_by_the_next_snapshot(tmp_path):
    st, cals, data, tools = phone_setup(tmp_path)
    marks = CalendarMarks(st)
    out, _ = await asyncio.gather(tools["phone_calendar_add"].handler({"title": "팀 회의", "start": "2026-11-10T10:00"}),
                                  phone_does(data, "1", outcome="done"))
    assert out.startswith("Done on the phone")
    rows = st._all("SELECT event_id, op FROM calendar_marks WHERE connector = 'phone' AND account = '1'")
    assert len(rows) == 1 and rows[0]["event_id"].startswith("add:") and rows[0]["op"] == "add"
    new = {"id": 77, "title": "팀 회의", "start": ts("2026-11-10T10:00"), "end": ts("2026-11-10T11:00"), "all_day": False, "calendar": "개인"}
    cals.put("1", {"device_name": "Pixel", "events": [DENTIST, new], "can_write": True, "write_calendar": {"id": 3, "name": "개인"}})
    assert marks.get("phone", "1", "77")["op"] == "add"
    assert marks.by_kelo("phone", "1", "77", fingerprint(snapshot_event(cals, 77)))


async def test_a_phone_all_day_add_matches_by_its_days(tmp_path):
    st, cals, data, tools = phone_setup(tmp_path)
    marks = CalendarMarks(st)
    out, _ = await asyncio.gather(tools["phone_calendar_add"].handler({"title": "제주", "start": "2026-11-20", "end": "2026-11-22"}),
                                  phone_does(data, "1", outcome="done"))
    assert out.startswith("Done on the phone")
    all_day = {"id": 78, "title": "제주", "start": ts("2026-11-20"), "end": ts("2026-11-23"), "all_day": True,
               "day": "2026-11-20", "last_day": "2026-11-22", "calendar": "개인"}
    cals.put("1", {"device_name": "Pixel", "events": [DENTIST, all_day], "can_write": True, "write_calendar": {"id": 3, "name": "개인"}})
    assert marks.get("phone", "1", "78") is not None
    assert marks.by_kelo("phone", "1", "78", fingerprint(snapshot_event(cals, 78)))


async def test_a_phone_event_edited_on_the_phone_is_not_kelos(tmp_path):
    st, cals, data, tools = phone_setup(tmp_path)
    marks = CalendarMarks(st)
    out, _ = await asyncio.gather(tools["phone_calendar_update"].handler({"event_id": 41, "start": "2026-11-09T17:00"}),
                                  phone_does(data, "1", outcome="done"))
    assert out.startswith("Done on the phone")
    moved = {"id": 41, "title": "치과", "start": ts("2026-11-09T17:00"), "end": ts("2026-11-09T18:00"), "calendar": "개인"}
    cals.put("1", {"device_name": "Pixel", "events": [moved], "can_write": True, "write_calendar": {"id": 3, "name": "개인"}})
    assert marks.by_kelo("phone", "1", "41", fingerprint(snapshot_event(cals, 41)))
    cals.put("1", {"device_name": "Pixel", "events": [{**moved, "title": "치과 (변경)"}], "can_write": True,
                   "write_calendar": {"id": 3, "name": "개인"}})
    assert not marks.by_kelo("phone", "1", "41", fingerprint(snapshot_event(cals, 41)))
    assert marks.get("phone", "1", "41") is not None      # the earlier row stays: it is what Kelo wrote


async def test_a_phone_change_the_phone_refused_puts_the_earlier_mark_back(tmp_path):
    st, cals, data, tools = phone_setup(tmp_path)
    marks = CalendarMarks(st)
    await asyncio.gather(tools["phone_calendar_update"].handler({"event_id": 41, "start": "2026-11-09T17:00"}),
                         phone_does(data, "1", outcome="done"))
    first = marks.get("phone", "1", "41")
    out, _ = await asyncio.gather(tools["phone_calendar_update"].handler({"event_id": 41, "title": "다른 제목"}),
                                  phone_does(data, "1", ok=False, outcome="", error="read-only calendar"))
    assert "could not do it" in out
    assert marks.get("phone", "1", "41") == first
    out, _ = await asyncio.gather(tools["phone_calendar_add"].handler({"title": "회의", "start": "2026-11-12T10:00"}),
                                  phone_does(data, "1", ok=False, outcome="", error="read-only calendar"))
    assert "could not do it" in out
    assert st._all("SELECT COUNT(*) AS n FROM calendar_marks WHERE connector = 'phone' AND event_id LIKE 'add:%'")[0]["n"] == 0


async def test_an_offline_phone_keeps_the_mark_until_it_syncs(tmp_path, monkeypatch):
    st, cals, data, tools = phone_setup(tmp_path)
    marks = CalendarMarks(st)

    async def quick_wait(task_id, timeout=0.05):
        return await PhoneData.wait(data, task_id, 0.05)
    monkeypatch.setattr(data, "wait", quick_wait)
    out = await tools["phone_calendar_add"].handler({"title": "팀 회의", "start": "2026-11-10T10:00"})
    assert "seems offline" in out
    rows = st._all("SELECT event_id, op FROM calendar_marks WHERE connector = 'phone' AND account = '1'")
    assert len(rows) == 1 and rows[0]["event_id"].startswith("add:") and rows[0]["op"] == "add"


async def test_turning_phone_calendar_sharing_off_drops_its_marks(tmp_path):
    st, cals, data, tools = phone_setup(tmp_path)
    marks = CalendarMarks(st)
    await asyncio.gather(tools["phone_calendar_update"].handler({"event_id": 41, "start": "2026-11-09T17:00"}),
                         phone_does(data, "1", outcome="done"))
    assert marks.get("phone", "1", "41") is not None
    marks.wrote("phone", "2", "9", "x", "change")          # another phone's mark stays
    assert cals.delete("1")
    assert marks.get("phone", "1", "41") is None
    assert marks.get("phone", "2", "9") is not None
