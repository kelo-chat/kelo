"""p-caps-calendar, revision 2 (the review's M1-M4, S1-S6): a partial read is partial everywhere, and no provider loop runs without an end.

Each test goes through the real caller of the case: the reminders' reader and cache, the situation pass, the Calendars reader with the
chat tool, the follow runner's strict read, the Google tools in the loop, and the phone tool's header."""

import asyncio
import json
import pathlib
import re
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

import assistant
import assistant.calendars as calendars_module
import assistant.google_calendar as gc_module
import assistant.microsoft_calendar as mc
import pytest
from assistant.calendars import CalDavError, PartialRead, expand
from assistant.event_reminders import EventReminders
from assistant.microsoft_calendar import MicrosoftCalendar
from assistant.netguard import Reply
from assistant.phone_calendar import phone_calendar_tools
from assistant.store import Store
from caldav_fake import FakeCalDav
from test_briefing_sources import build, full_store, read, ts
from test_caps_calendar import (
    ADDRESS,
    PagedGoogle,
    ev,
    google_on,
    gtool,
    no_renew_token,
    outlook_page,
)
from test_situation import rig, sections_of

SEOUL = ZoneInfo("Asia/Seoul")
GRAPH = "https://graph.microsoft.com/v1.0/me/calendarView"
NEVER = 2000   # a fake that does not end answers an error after this many calls: a red test fails instead of hanging


def _j(obj) -> Reply:
    return Reply(200, {}, json.dumps(obj).encode(), False)


# ---------------------------------------------------------------------------------------------------------------- M1: reminders keep a partly read account
class Toggle(PagedGoogle):
    """Google as it pages; with `refuse` on, the second page of events is refused (a rate limit mid-way)."""
    refuse = False

    async def fetch(self, method, url, *, allowed_hosts, headers=None, content=None):
        u = urlsplit(url)
        if self.refuse and u.hostname == "www.googleapis.com" and method == "GET" and u.path.endswith("/events") \
                and parse_qs(u.query).get("pageToken", [""])[0] == "1":
            return Reply(429, {}, b'{"error": {"message": "Rate Limit Exceeded"}}', False)
        return await super().fetch(method, url, allowed_hosts=allowed_hosts, headers=headers, content=content)


async def test_m1_a_partly_read_account_keeps_its_cached_reminders(tmp_path):
    store = Store(tmp_path / "s.db")
    g = Toggle({ADDRESS: [ev(i) for i in range(600)]})   # 250 a page: e599 is only on the third page
    cal = await google_on(store, g)
    src, _, _ = build(store, google=cal)

    async def reader(start, end):   # the reminders' reader as server.py wires it: the events and the calendars that failed
        evs, _read, _left, failed = await src.events(start, end, tool="event_reminders")
        return evs, [a.id for a in failed]
    reminders = EventReminders(store, reader, notify=lambda *a: None, linked=lambda: set())
    now = datetime(2026, 11, 10, 8, 0, tzinfo=SEOUL).timestamp()
    await reminders._read(now, 7200)
    assert any(e["id"] == "gcal:e599" for e in reminders.cache)
    g.refuse = True
    await reminders._read(now + 60, 7200)   # the read is partial: page two is refused
    assert any(e["id"] == "gcal:e599" for e in reminders.cache), "a partly read account must keep the reminders it had"


# ---------------------------------------------------------------------------------------------------------------- M2: the situation pass keeps a partly read calendar
async def test_m2_a_partly_read_calendar_keeps_its_events_in_the_pass(tmp_path):
    r = rig(tmp_path)
    at = ts(9, 30, 17)   # the rig's clock is 9:09 on the 17th (Seoul): the event is in the days shown

    async def partly_read():   # the strict read of the calendar: what was read, in PartialRead
        raise PartialRead("Google Calendar: the read stopped (HTTP 429)",
                          [{"id": "gcal:x1", "title": "Standup", "start": at, "where": "", "all_day": False}])
    r.p.calendar = partly_read
    seen: list[str] = []

    def script(tools, user):   # what the model is given for this pass
        seen.append(user)
        return "nothing to propose"
    r.agent.on("situation", script)
    await r.p.run()
    assert sections_of(r)["calendar"]["state"] != "failed"
    assert seen and "Standup" in seen[0] and "Some of its events could not be read." in seen[0], seen[:1]


# ---------------------------------------------------------------------------------------------------------------- M3: Outlook and CalDAV keep the pages read
async def test_m3_outlook_rate_limit_mid_way_keeps_the_page_read_and_says_so(tmp_path, monkeypatch):
    monkeypatch.setattr(mc, "open_token", no_renew_token)
    store = full_store(tmp_path)
    nxt = f"{GRAPH}?page=2"

    async def fetcher(method, url, **kw):
        if "calendarView" not in url:
            return Reply(200, {}, b"{}", False)
        if "page=2" in url:
            return Reply(429, {}, b'{"error": {"code": "TooManyRequests"}}', False)
        return Reply(200, {}, outlook_page("Page one event", nxt), False)
    src, _, _ = build(store, outlook=MicrosoftCalendar(store, fetcher=fetcher))
    tool = src.calendar_tool(lambda: "Asia/Seoul")
    out = await read(tool, {"start": "2026-12-01", "end": "2026-12-01"})
    assert "Page one event" in out and "Not read in full" in out and "429" in out


async def test_m3_caldav_second_calendar_refused_keeps_the_first_and_says_so(tmp_path):
    store = full_store(tmp_path)
    with FakeCalDav({"ok": [ics("ok-1")], "huge": [ics("huge-1")]}, host="caldav.calendar.naver.com") as fake:
        inner = fake.fetcher

        async def refused(method, url, **kw):   # the REPORT of "huge" is refused with a rate limit
            if method == "REPORT" and "huge" in url:
                return Reply(429, {}, b"", False)
            return await inner(method, url, **kw)
        _, cal, _ = build(store, fake=fake)
        cal.fetcher = refused
        reports: list[tuple[str, str]] = []
        got = await cal.read(START, END, wanted=lambda a: a.provider == "naver", report=lambda a, c, d: reports.append((c, d)))
    assert [e["title"] for e in got] == ["ok-1"]
    assert len(reports) == 1 and reports[0][0] == "partial" and "429" in reports[0][1]


async def test_m3_caldav_with_nothing_read_is_still_an_error(tmp_path):
    store = full_store(tmp_path)
    with FakeCalDav({"only": [ics("only-1")]}, host="caldav.calendar.naver.com") as fake:
        inner = fake.fetcher

        async def refused(method, url, **kw):
            if method == "REPORT":
                return Reply(429, {}, b"", False)
            return await inner(method, url, **kw)
        _, cal, _ = build(store, fake=fake)
        cal.fetcher = refused
        reports: list[tuple[str, str]] = []
        got = await cal.read(START, END, wanted=lambda a: a.provider == "naver", report=lambda a, c, d: reports.append((c, d)))
    assert got == [] and reports and reports[0][0] == "other"


def ics(uid: str) -> str:
    return (f"BEGIN:VCALENDAR\nVERSION:2.0\nPRODID:-//kelo-test//EN\nBEGIN:VEVENT\nUID:{uid}\n"
            f"DTSTART;TZID=Asia/Seoul:20261110T090000\nDTEND;TZID=Asia/Seoul:20261110T100000\nSUMMARY:{uid}\nEND:VEVENT\nEND:VCALENDAR\n")


START = datetime(2026, 11, 9, tzinfo=SEOUL)
END = datetime(2026, 11, 16, tzinfo=SEOUL)


# ---------------------------------------------------------------------------------------------------------------- M4: every provider loop ends
class SlowAnswers:
    """A fetcher whose every request takes a while (the account's time runs out in the middle of its read)."""

    def __init__(self, inner):
        self.inner = inner

    async def __call__(self, method, url, **kw):
        await asyncio.sleep(0.1)
        return await self.inner(method, url, **kw)


class FreshListToken(PagedGoogle):
    """The calendar list answers a new nextPageToken every page, for ever."""

    def __init__(self):
        super().__init__({ADDRESS: []})
        self.n = 0

    async def fetch(self, method, url, *, allowed_hosts, headers=None, content=None):
        u = urlsplit(url)
        if u.hostname == "www.googleapis.com" and u.path == "/calendar/v3/users/me/calendarList":
            self.n += 1
            if self.n > NEVER:
                return Reply(500, {}, b"", False)
            await asyncio.sleep(0.005)
            return _j({"items": [], "nextPageToken": f"t{self.n}"})
        return await super().fetch(method, url, allowed_hosts=allowed_hosts, headers=headers, content=content)


async def test_m4_gcal_calendars_gives_up_on_a_list_that_never_ends(tmp_path, monkeypatch):
    monkeypatch.setattr(gc_module, "ACCOUNT_TIMEOUT", 1.0)
    store = Store(tmp_path / "s.db")
    cal = await google_on(store, FreshListToken())
    started = time.monotonic()
    out = await read(gtool(cal, "gcal_calendars"), {})
    assert time.monotonic() - started < 30 and "Not read in full" in out


class SearchKeepsNothing(PagedGoogle):
    """The search's read finds one event that does not match and ends; the span read again without the words never ends."""

    def __init__(self):
        super().__init__({ADDRESS: []})
        self.calls = 0

    async def fetch(self, method, url, *, allowed_hosts, headers=None, content=None):
        u = urlsplit(url)
        if u.hostname == "www.googleapis.com" and method == "GET" and u.path.endswith("/events"):
            self.calls += 1
            if self.calls == 1:
                return _j({"items": [{**ev(1), "summary": "Dentist"}]})
            if self.calls > NEVER:
                return Reply(500, {}, b"", False)
            await asyncio.sleep(0.005)
            return _j({"items": [], "nextPageToken": f"t{self.calls}"})
        return await super().fetch(method, url, allowed_hosts=allowed_hosts, headers=headers, content=content)


async def test_m4_the_empty_search_is_one_read_of_the_span(tmp_path, monkeypatch):
    monkeypatch.setattr(gc_module, "ACCOUNT_TIMEOUT", 1.0)
    store = Store(tmp_path / "s.db")
    fake = SearchKeepsNothing()
    cal = await google_on(store, fake)
    started = time.monotonic()
    out = await read(gtool(cal, "gcal_events"), {"start": "2026-11-10", "end": "2026-11-10", "query": ["Yoga"]})
    # review M4 (revision 3): a search reads the span once and counts from that read: one events call, no second (recount) read
    assert time.monotonic() - started < 30 and fake.calls == 1 and "holds 1 event" in out, (fake.calls, out[:200])


class EndlessNextLink:
    """Outlook answers a fresh next link every page, for ever (one event a page)."""

    def __init__(self):
        self.n = 0

    async def __call__(self, method, url, **kw):
        if "calendarView" not in url:
            return Reply(200, {}, b"{}", False)
        self.n += 1
        if self.n > NEVER:
            return Reply(500, {}, b"", False)
        await asyncio.sleep(0.005)
        return Reply(200, {}, outlook_page(f"Event {self.n}", f"{GRAPH}?n={self.n + 1}"), False)


async def test_m4_outlook_gives_up_on_a_list_that_never_ends_and_keeps_what_it_read(tmp_path, monkeypatch):
    monkeypatch.setattr(mc, "open_token", no_renew_token)
    monkeypatch.setattr(mc, "ACCOUNT_TIMEOUT", 1.0)
    store = full_store(tmp_path)
    with pytest.raises(PartialRead, match="did not answer") as caught:
        await MicrosoftCalendar(store, fetcher=EndlessNextLink()).between(START, END, item="microsoft-api")
    assert len(caught.value.events) >= 1


# ---------------------------------------------------------------------------------------------------------------- S2: a timeout is partial to the follow runner
async def test_s2_a_timed_out_google_read_is_partial_for_the_strict_read(tmp_path, monkeypatch):
    monkeypatch.setattr(gc_module, "ACCOUNT_TIMEOUT", 1.0)
    store = Store(tmp_path / "s.db")
    cal = await google_on(store, FreshListToken())
    src, _, _ = build(store, google=cal)
    with pytest.raises(PartialRead, match="did not answer"):   # the follow runner and briefing read strictly: never a short list as the whole
        await src.upcoming_events(24, all_day=True, strict=True)


async def test_s2_a_slow_account_is_partial_for_the_strict_read(tmp_path, monkeypatch):
    monkeypatch.setattr(calendars_module, "ACCOUNT_TIMEOUT", 0.3)
    store = Store(tmp_path / "s.db")
    cal = await google_on(store, FreshListToken())
    src, _, _ = build(store, google=cal)
    cal.fetcher = SlowAnswers(cal.fetcher)   # every request takes a while: the account's read runs out of time
    with pytest.raises(PartialRead, match="did not answer"):
        await src.upcoming_events(24, all_day=True, strict=True)


# ---------------------------------------------------------------------------------------------------------------- S1: an expansion stops at its deadline
def long_rule_ics() -> str:
    # a minute-by-minute rule starting at the span: 300,000 occurrences, none kept by the search (a finite rule, so a red test ends).
    # The expansion takes the span month by month, with the deadline checked between the months (review S1-b).
    return ("BEGIN:VCALENDAR\nBEGIN:VEVENT\nUID:x\nDTSTART:20261101T000000Z\nDTEND:20261101T000100Z\nRRULE:FREQ=MINUTELY;COUNT=300000\n"
            "SUMMARY:Long\nEND:VEVENT\nEND:VCALENDAR\n")


def test_s1_a_search_over_a_long_rule_stops_at_the_deadline():
    start = datetime(2026, 11, 1, tzinfo=timezone.utc)
    t0 = time.monotonic()
    with pytest.raises(CalDavError) as caught:
        expand([long_rule_ics()], start, start + timedelta(days=400), timezone.utc, keep=lambda e: False, deadline=time.monotonic() + 0.5)
    assert caught.value.code == "slow" and time.monotonic() - t0 < 10


# ---------------------------------------------------------------------------------------------------------------- S5: the Google reason is not cut
async def test_s5_a_google_refusal_reason_is_told_whole(tmp_path):
    class Refused(PagedGoogle):
        async def fetch(self, method, url, *, allowed_hosts, headers=None, content=None):
            u = urlsplit(url)
            if u.hostname == "www.googleapis.com" and method == "GET" and u.path.endswith("/events"):
                return Reply(400, {}, json.dumps({"error": {"message": "x" * 200 + " END-MARK"}}).encode(), False)
            return await super().fetch(method, url, allowed_hosts=allowed_hosts, headers=headers, content=content)
    store = Store(tmp_path / "s.db")
    cal = await google_on(store, Refused({ADDRESS: [ev(1)]}))
    out = await read(gtool(cal, "gcal_events"), {"start": "2026-11-10", "end": "2026-11-10"})
    assert "END-MARK" in out


# ---------------------------------------------------------------------------------------------------------------- S4: the new line is in every catalog
def test_s4_the_partial_line_is_in_every_catalog():
    key = "Some of its events could not be read."
    folder = pathlib.Path(assistant.__file__).parent / "locales"
    missing = [f.name for f in sorted(folder.glob("*.json")) if key not in json.loads(f.read_text(encoding="utf-8"))]
    assert missing == [], missing


# ---------------------------------------------------------------------------------------------------------------- S6: the phone header counts what the fence shows
async def test_s6_the_phone_header_counts_what_the_fence_shows(tmp_path):
    store = Store(tmp_path / "s.db")
    _, cal, _ = build(store, phone=[{"title": f"Phone {i:03d} " + "x" * 290, "at": ts(9, day=10) + i * 60} for i in range(400)])
    tool = phone_calendar_tools(cal.phone, lambda: "Asia/Seoul")[0]
    text = await read(tool, {"start": "2026-11-10", "end": "2026-11-10"})
    m = re.search(r"showing 1-(\d+); call again with offset=(\d+)", text)
    assert m and m.group(2) == m.group(1) and "[Cut" not in text
    assert len(re.findall(r"Phone \d{3} ", text)) == int(m.group(1)) < 150
