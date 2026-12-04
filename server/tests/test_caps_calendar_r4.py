"""p-caps-calendar, revision 4 (Kelo Bot's M4-a and S1-b): tests through the real callers.

M4-a: every provider request and the CalDAV discovery run under the account's time limit. A request that never answers, a body that
trickles forever, and a provider that blocks without any request each end at that limit; the pages read before are kept as partial
(or the account is named as slow when nothing outside a request was in flight).
S1-b: a filtered CalDAV read of a long rule ends at the time limit (the expansion is per calendar month, the deadline between months).
"""

import asyncio
import json
import socket
import time
from datetime import datetime, timezone
from urllib.parse import urlsplit

import httpx
import pytest
from caldav_fake import FakeCalDav
from test_briefing_sources import FakeGoogle, FakeOutlook, build, full_store, read, ts
from test_caps_calendar import ADDRESS, PagedGoogle, daily_ics, ev, google_on, gtool, no_renew_token

import assistant.calendars as calendars_module
import assistant.google_calendar as gc_module
import assistant.microsoft_calendar as mc
from assistant import netguard
from assistant.microsoft_calendar import MicrosoftCalendar
from assistant.netguard import Reply
from assistant.store import Store

GRAPH = "https://graph.microsoft.com/v1.0/me/calendarView"
WINDOW = {"start": "2026-11-09", "end": "2026-11-20"}
PUBLIC_IP = "93.184.216.34"


@pytest.fixture
def short_limit(monkeypatch):
    for m in (calendars_module, gc_module, mc):
        monkeypatch.setattr(m, "ACCOUNT_TIMEOUT", 1.0)


def public_resolver(host, port, family=0, kind=0, *a, **kw):
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (PUBLIC_IP, 443))]


class Trickle(httpx.AsyncByteStream):
    """A body that never ends: a byte every 0.2 s (netguard's 30 s read timeout is reset by every byte)."""

    async def __aiter__(self):
        yield b'{"items": ['
        while True:
            await asyncio.sleep(0.2)
            yield b" "


async def trickle_handler(request):
    return httpx.Response(200, stream=Trickle(), headers={"content-type": "application/json"})


async def hang_handler(request):
    """A request that never gets an answer (headers never come)."""
    await asyncio.Event().wait()


async def never(*a, **kw):
    await asyncio.Event().wait()


def through_netguard(handler):
    """The real netguard.fetch (its checks, its httpx client, its body reading) with the network replaced by `handler`."""
    async def fetcher(method, url, **kw):
        return await netguard.fetch(method, url, resolver=public_resolver, transport=httpx.MockTransport(handler), **kw)
    return fetcher


def is_events(method, url) -> bool:
    u = urlsplit(url)
    return method == "GET" and u.hostname == "www.googleapis.com" and u.path.endswith("/events")


async def google_then(tmp_path, how):
    """A Google account whose first events page answers from the fake (one event and a next token); every later events request goes to `how`."""
    g = PagedGoogle({ADDRESS: [ev(1), ev(2), ev(3)]}, page=1)
    gc = await google_on(Store(tmp_path / "s.db"), g)
    fake, n = gc.fetcher, {"events": 0}

    async def fetcher(method, url, **kw):
        if is_events(method, url):
            n["events"] += 1
            if n["events"] >= 2:
                return await how(method, url, **kw)
        return await fake(method, url, **kw)
    gc.fetcher = fetcher
    return gc


# ---------------------------------------------------------------------------------------------------------------- M4-a: the requests end at the limit
async def test_m4a_a_google_request_that_never_answers_ends_at_the_time_limit_and_keeps_the_page_read(tmp_path, short_limit):
    gc = await google_then(tmp_path, through_netguard(hang_handler))
    t0 = time.monotonic()
    out = await asyncio.wait_for(read(gtool(gc, "gcal_events"), WINDOW), 30)
    assert time.monotonic() - t0 < 10, "the read must end at the account's time limit"
    assert "Event 1" in out and "did not answer" in out, out[:400]


async def test_m4a_a_google_body_that_trickles_forever_ends_at_the_time_limit_and_keeps_the_page_read(tmp_path, short_limit):
    gc = await google_then(tmp_path, through_netguard(trickle_handler))
    t0 = time.monotonic()
    out = await asyncio.wait_for(read(gtool(gc, "gcal_events"), WINDOW), 30)
    assert time.monotonic() - t0 < 10, "a body that trickles must not keep the read going past the time limit"
    assert "Event 1" in out and "did not answer" in out, out[:400]


async def test_m4a_a_google_request_that_never_answers_ends_at_the_limit_through_the_chat_tool(tmp_path, short_limit):
    gc = await google_then(tmp_path, through_netguard(hang_handler))
    src, _, _ = build(gc.store, google=gc, outlook=FakeOutlook([]), phone=[{"title": "Dentist", "at": ts(10)}])
    t0 = time.monotonic()
    out = await asyncio.wait_for(read(src.calendar_tool(lambda: "Asia/Seoul"), WINDOW), 30)
    assert time.monotonic() - t0 < 10
    assert "Event 1" in out and "Dentist" in out and "did not answer" in out, out[:400]


async def test_m4a_a_provider_that_blocks_without_any_request_ends_at_the_limit_and_the_others_still_show(tmp_path, monkeypatch):
    monkeypatch.setattr(calendars_module, "ACCOUNT_TIMEOUT", 0.2)

    class Blocking(FakeGoogle):
        async def events(self, *a, **kw):
            await asyncio.sleep(60)
            return []
    store = Store(tmp_path / "s.db")
    src, _, _ = build(store, google=Blocking([("google-calendar", "me@gmail.test")]), phone=[{"title": "Dentist", "at": ts(10)}])
    t0 = time.monotonic()
    assert [e["title"] for e in await asyncio.wait_for(src.upcoming_events(24), 30)] == ["Dentist"]
    assert time.monotonic() - t0 < 10
    row = next(a for a in src.public()["calendar"]["accounts"] if a["id"] == "google:google-calendar")
    assert "took too long" in row["problem"]


async def test_m4a_an_outlook_request_that_never_answers_ends_at_the_limit_and_keeps_the_page_read(tmp_path, monkeypatch, short_limit):
    monkeypatch.setattr(mc, "open_token", no_renew_token)
    store = full_store(tmp_path)
    n = {"c": 0}

    async def fetcher(method, url, **kw):
        if "calendarView" not in url:
            return Reply(200, {}, b"{}", False)
        n["c"] += 1
        if n["c"] >= 2:
            return await through_netguard(hang_handler)(method, url, **kw)
        body = {"value": [{"id": "o1", "subject": "Outlook 1", "start": {"dateTime": "2026-11-10T01:00:00"},
                           "end": {"dateTime": "2026-11-10T02:00:00"}, "isAllDay": False}],
                "@odata.nextLink": f"{GRAPH}?page=2"}
        return Reply(200, {}, json.dumps(body).encode(), False)
    src, _, _ = build(store, outlook=MicrosoftCalendar(store, fetcher=fetcher), phone=[])
    t0 = time.monotonic()
    out = await asyncio.wait_for(read(src.calendar_tool(lambda: "Asia/Seoul"), WINDOW), 30)
    assert time.monotonic() - t0 < 10
    assert "Outlook 1" in out and "did not answer" in out, out[:400]


async def test_m4a_a_caldav_discovery_that_never_answers_is_slow_at_the_limit(tmp_path, short_limit):
    store = full_store(tmp_path)
    with FakeCalDav({"c": [daily_ics()]}, host="caldav.calendar.naver.com") as fake:
        _, cal, _ = build(store, fake=fake, phone=[])
        cal.fetcher = never   # every CalDAV request (the discovery is the first) never answers
        codes: list[str] = []
        t0 = time.monotonic()
        start, end = datetime(2026, 11, 9, tzinfo=timezone.utc), datetime(2026, 11, 20, tzinfo=timezone.utc)
        await asyncio.wait_for(cal.read(start, end, wanted=lambda a: a.provider == "naver",
                                        report=lambda a, code, detail: codes.append(code)), 30)
        assert time.monotonic() - t0 < 10
    assert codes == ["slow"], codes


# ---------------------------------------------------------------------------------------------------------------- S1-b: a long rule ends at the limit
def long_rule_ics() -> str:
    # a minute-by-minute rule of 300,000 occurrences from the span's first day, none kept by the search
    return ("BEGIN:VCALENDAR\nBEGIN:VEVENT\nUID:x\nDTSTART:20261101T000000Z\nDTEND:20261101T000100Z\nRRULE:FREQ=MINUTELY;COUNT=300000\n"
            "SUMMARY:Long\nEND:VEVENT\nEND:VCALENDAR\n")


async def test_s1b_a_filtered_caldav_read_of_a_long_rule_ends_at_the_limit(tmp_path, monkeypatch):
    monkeypatch.setattr(calendars_module, "ACCOUNT_TIMEOUT", 1.0)
    store = full_store(tmp_path)
    with FakeCalDav({"c": [long_rule_ics()]}, host="caldav.calendar.naver.com") as fake:
        src, _, _ = build(store, fake=fake, phone=[])
        src.set_group("calendar", accounts={"caldav:mail-icloud": False})
        t0 = time.monotonic()
        out = await asyncio.wait_for(read(src.calendar_tool(lambda: "Asia/Seoul"),
                                          {"start": "2026-11-01", "end": "2027-06-30", "query": ["nomatchxyz"]}), 60)
        elapsed = time.monotonic() - t0
    assert elapsed < 5, f"the read took {elapsed:.1f} s with a 1 s limit"
    assert "no answer within" in out, out[:300]
