"""p-caps-calendar, revision 3 (Kelo Bot's N1, M4, S1 and the mutants n6/n7): tests through the real callers.

N1: the situation pass does not judge an unread event as gone on a partial read, and keeps the unread part of the stored snapshot.
M4: one time limit per account: the events read before it are kept by the chat tool, gcal_events and the Outlook reader.
    A search reads the span once and counts from that read (no second scan).
S1: a filtered CalDAV read expands with between(), not after().
"""

import asyncio
import json
import time
from datetime import datetime
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

import pytest
from caldav_fake import FakeCalDav
from test_briefing_sources import FakeOutlook, build, full_store, read, ts
from test_caps_calendar import (
    ADDRESS,
    PagedGoogle,
    daily_ics,
    ev,
    google_on,
    gtool,
    no_renew_token,
)
from test_google_web import j
from test_situation import rig

import assistant.calendars as calendars_module
import assistant.google_calendar as gc_module
import assistant.microsoft_calendar as mc
from assistant.calendars import PartialRead
from assistant.microsoft_calendar import MicrosoftCalendar
from assistant.netguard import Reply
from assistant.store import Store

GRAPH = "https://graph.microsoft.com/v1.0/me/calendarView"
NEVER = 2000   # a fake that does not end answers an error after this many calls: a red test fails instead of hanging


def slow_google_page(n: int) -> dict:
    return {"items": [{"id": f"s{n}", "summary": f"Slow {n}", "start": {"dateTime": "2026-11-10T09:00:00+09:00"},
                       "end": {"dateTime": "2026-11-10T10:00:00+09:00"}}], "nextPageToken": f"t{n}"}


class SlowGoogle(PagedGoogle):
    """Every events page answers one kept event after a short wait, with a new token: the read only ends at the account's time limit."""

    def __init__(self, cals):
        super().__init__(cals)
        self.n = 0

    async def fetch(self, method, url, *, allowed_hosts, headers=None, content=None):
        u = urlsplit(url)
        if u.hostname == "www.googleapis.com" and method == "GET" and u.path.endswith("/events"):
            await asyncio.sleep(0.02)
            self.n += 1
            if self.n > NEVER:
                return j({"error": {"code": 500, "message": "never ends"}}, 500)
            return j(slow_google_page(self.n))
        return await super().fetch(method, url, allowed_hosts=allowed_hosts, headers=headers, content=content)


@pytest.fixture
def short_limit(monkeypatch):
    for m in (calendars_module, gc_module, mc):
        monkeypatch.setattr(m, "ACCOUNT_TIMEOUT", 1.0)


# ---------------------------------------------------------------------------------------------------------------- N1: a partial read is no gone judgement
def _watch_calls(r) -> list[str]:
    return [c["user"] for c in r.agent.calls]


async def test_n1_a_partial_read_reports_nothing_gone_and_keeps_the_unread_event_in_the_snapshot(tmp_path):
    from assistant.situation import WATCH_CALENDAR
    r = rig(tmp_path)
    x = {"id": "gcal:x1", "title": "Dentist", "start": ts(15, 0, 17), "where": "", "all_day": False}
    y = {"id": "gcal:y1", "title": "Standup", "start": ts(11, 0, 17), "where": "", "all_day": False}
    r.agent.on("situation", lambda tools, user: "")
    r.p.calendar = lambda: _as_async([x, y])
    await r.sit.run_watch()                       # the calendar as it is: both events saved
    assert "gcal:x1" in (r.store.meta(WATCH_CALENDAR) or "")

    async def partial():                          # Dentist was not read (a page was refused); Standup was
        raise PartialRead("Google Calendar: the read stopped (HTTP 429)", [y])
    r.p.calendar = partial
    r.advance(3600)
    await r.sit.run_watch()
    assert not any("no longer on the calendar" in u for u in _watch_calls(r)), _watch_calls(r)[-1:]
    assert "gcal:x1" in (r.store.meta(WATCH_CALENDAR) or ""), "the unread event must stay in the stored snapshot"


async def test_n1_control_a_full_read_without_the_event_still_reports_it_gone(tmp_path):
    r = rig(tmp_path)
    x = {"id": "gcal:x1", "title": "Dentist", "start": ts(15, 0, 17), "where": "", "all_day": False}
    y = {"id": "gcal:y1", "title": "Standup", "start": ts(11, 0, 17), "where": "", "all_day": False}
    r.agent.on("situation", lambda tools, user: "")
    r.p.calendar = lambda: _as_async([x, y])
    await r.sit.run_watch()
    r.p.calendar = lambda: _as_async([y])
    r.advance(3600)
    await r.sit.run_watch()
    assert any("no longer on the calendar" in u for u in _watch_calls(r)), _watch_calls(r)[-1:]


async def _as_async(v):
    return v


# ---------------------------------------------------------------------------------------------------------------- M4: one time limit per account
async def test_m4_chat_tool_keeps_the_google_events_read_before_the_time_limit(tmp_path, short_limit):
    g = SlowGoogle({ADDRESS: []})
    gc = await google_on(Store(tmp_path / "s.db"), g)
    src, _, _ = build(gc.store, google=gc, outlook=FakeOutlook([]), phone=[])
    t0 = time.monotonic()
    out = await read(src.calendar_tool(lambda: "Asia/Seoul"), {"start": "2026-11-09", "end": "2026-11-20"})
    assert time.monotonic() - t0 < 20
    assert "Slow 1" in out and "did not answer" in out, out[:400]


async def test_m4_gcal_events_keeps_what_was_read_when_the_time_runs_out(tmp_path, short_limit):
    g = SlowGoogle({ADDRESS: []})
    gc = await google_on(Store(tmp_path / "s.db"), g)
    t0 = time.monotonic()
    out = await read(gtool(gc, "gcal_events"), {"start": "2026-11-09", "end": "2026-11-20"})
    assert time.monotonic() - t0 < 20
    assert "Slow 1" in out and "did not answer" in out and "no events were read" not in out, out[:400]


async def test_m4_gcal_events_search_keeps_what_was_read_when_the_time_runs_out(tmp_path, short_limit):
    g = SlowGoogle({ADDRESS: []})
    gc = await google_on(Store(tmp_path / "s.db"), g)
    out = await read(gtool(gc, "gcal_events"), {"start": "2026-11-09", "end": "2026-11-20", "query": ["Slow"]})
    assert "Slow 1" in out and "did not answer" in out, out[:400]


async def test_m4_outlook_pages_read_before_the_time_limit_are_kept(tmp_path, monkeypatch, short_limit):
    monkeypatch.setattr(mc, "open_token", no_renew_token)
    store = full_store(tmp_path)
    n = {"c": 0}

    async def fetcher(method, url, **kw):
        if "calendarView" not in url:
            return Reply(200, {}, b"{}", False)
        await asyncio.sleep(0.02)
        n["c"] += 1
        k = n["c"]
        if k > NEVER:
            return Reply(500, {}, b"{}", False)
        body = {"value": [{"id": f"o{k}", "subject": f"Outlook {k}", "start": {"dateTime": "2026-11-10T01:00:00"},
                           "end": {"dateTime": "2026-11-10T02:00:00"}, "isAllDay": False}],
                "@odata.nextLink": f"{GRAPH}?page={k + 1}"}
        return Reply(200, {}, json.dumps(body).encode(), False)
    src, _, _ = build(store, outlook=MicrosoftCalendar(store, fetcher=fetcher), phone=[])
    out = await read(src.calendar_tool(lambda: "Asia/Seoul"), {"start": "2026-11-09", "end": "2026-11-20"})
    assert "Outlook 1" in out and "did not answer" in out, out[:400]


async def test_m4_a_slow_account_keeps_what_it_read_and_the_other_accounts_still_show(tmp_path, short_limit):
    g = SlowGoogle({ADDRESS: []})
    gc = await google_on(Store(tmp_path / "s.db"), g)
    src, _, _ = build(gc.store, google=gc, outlook=FakeOutlook([]), phone=[{"title": "Dentist", "at": ts(10)}])
    out = await read(src.calendar_tool(lambda: "Asia/Seoul"), {"start": "2026-11-09", "end": "2026-11-20"})
    assert "Dentist" in out and "Slow 1" in out and "did not answer" in out, out[:400]


# ---------------------------------------------------------------------------------------------------------------- n6: a search reads the span once
async def test_n6_gcal_events_search_reads_the_span_once_and_counts_it(tmp_path):
    g = PagedGoogle({ADDRESS: [ev(i, "Plain") for i in range(600)]})   # 3 pages of 250
    gc = await google_on(Store(tmp_path / "s.db"), g)
    out = await read(gtool(gc, "gcal_events"), {"start": "2026-11-09", "end": "2026-11-20", "query": ["nomatchxyz"]})
    assert len(g.event_pages) == 3, g.event_pages
    assert "600" in out, out[:300]


async def test_n6_calendar_events_search_reads_the_span_once_and_counts_it(tmp_path):
    g = PagedGoogle({ADDRESS: [ev(i, "Plain") for i in range(600)]})
    gc = await google_on(Store(tmp_path / "s.db"), g)
    src, _, _ = build(gc.store, google=gc, outlook=FakeOutlook([]), phone=[])
    out = await read(src.calendar_tool(lambda: "Asia/Seoul"), {"start": "2026-11-09", "end": "2026-11-20", "query": ["nomatchxyz"]})
    assert len(g.event_pages) == 3, g.event_pages
    assert "600" in out, out[:300]


async def test_a_search_that_matches_lists_the_matches_with_the_exact_count(tmp_path):
    rows = [ev(i, "Plain") for i in range(300)] + [ev(300 + i, "Dentist") for i in range(4)]
    g = PagedGoogle({ADDRESS: rows})
    gc = await google_on(Store(tmp_path / "s.db"), g)
    src, _, _ = build(gc.store, google=gc, outlook=FakeOutlook([]), phone=[])
    out = await read(src.calendar_tool(lambda: "Asia/Seoul"), {"start": "2026-11-09", "end": "2026-11-20", "query": ["dentist"]})
    assert "4 in all" in out and "Dentist 300" in out and "at least" not in out, out[:300]


# ---------------------------------------------------------------------------------------------------------------- S1: filtered CalDAV reads use between()
async def test_s1_a_filtered_caldav_read_expands_with_between_not_after(tmp_path, monkeypatch):
    import recurring_ical_events
    real_of = recurring_ical_events.of
    after_calls: list[str] = []

    class Spy:
        def __init__(self, inner):
            self.inner = inner

        def after(self, *a, **kw):
            after_calls.append("after")
            return self.inner.after(*a, **kw)

        def between(self, *a, **kw):
            return self.inner.between(*a, **kw)

    monkeypatch.setattr(recurring_ical_events, "of", lambda cal: Spy(real_of(cal)))
    store = full_store(tmp_path)
    with FakeCalDav({"c": [daily_ics()]}, host="caldav.calendar.naver.com") as fake:
        src, _, _ = build(store, fake=fake, phone=[])
        src.set_group("calendar", accounts={"caldav:mail-icloud": False})
        out = await read(src.calendar_tool(lambda: "Asia/Seoul"), {"start": "2026-11-09", "end": "2026-11-20", "query": ["nomatchxyz"]})
    assert after_calls == [], "a filtered read must not use after()"
    assert "could not be read" not in out and "No events matching" in out, out[:300]


async def test_s1_a_plain_limited_caldav_read_still_stops_at_its_limit(tmp_path):
    from assistant.calendars import expand
    seoul = ZoneInfo("Asia/Seoul")
    got = expand([daily_ics()], datetime(2026, 11, 9, tzinfo=seoul), datetime(2126, 11, 9, tzinfo=seoul), seoul, limit=151)
    assert len(got) == 151
