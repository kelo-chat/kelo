"""p-caps-calendar: every event of the asked range is read from every calendar of every account, and what is shown says what follows.

Google answers a page at a time and the list of calendars too; Outlook follows its next link; CalDAV reads every calendar and every
event of a REPORT (an answer larger than the reader takes at once is reported, not cut); calendar_events and phone_calendar_events
answer any span and show the events in pages that say how to get the next one."""

import json
from datetime import datetime
from urllib.parse import parse_qs, unquote, urlsplit
from zoneinfo import ZoneInfo

import pytest

from assistant.event_search import query_terms
from assistant.google_calendar import CalendarError, GoogleCalendar
from assistant.google_web import GoogleWeb
from assistant.microsoft_calendar import MicrosoftCalendar, MicrosoftCalendarError
from assistant.netguard import Reply
from assistant.phone_calendar import phone_calendar_tools
from assistant.store import Store

from caldav_fake import FakeCalDav
from test_briefing_sources import FakeGoogle, FakeOutlook, build, full_store, read, ts
from test_google_calendar import CAL_SCOPE, FakeCalendarGoogle
from test_google_web import CLIENT, RELAY, SECRET, j

SEOUL = ZoneInfo("Asia/Seoul")
ADDRESS = "me@gmail.test"
START, END = datetime(2026, 11, 9, tzinfo=SEOUL), datetime(2026, 11, 16, tzinfo=SEOUL)


def ev(i: int, title: str = "Event") -> dict:
    return {"id": f"e{i}", "summary": f"{title} {i}", "start": {"dateTime": "2026-11-10T09:00:00+09:00"},
            "end": {"dateTime": "2026-11-10T10:00:00+09:00"}}


class PagedGoogle(FakeCalendarGoogle):
    """Google as it pages: events.list answers at most `page` events and a nextPageToken while more are left; the calendar list answers
    `list_page` calendars a page, with a nextPageToken the same way."""

    def __init__(self, cals: dict[str, list[dict]], *, calendars: list[dict] | None = None, page: int = 250, list_page: int = 100,
                 too_large: bool = False):
        super().__init__()
        self.cals = cals
        self.calendars = calendars if calendars is not None else [
            {"id": ADDRESS, "summary": ADDRESS, "primary": True, "selected": True, "accessRole": "owner"}]
        self.page, self.list_page, self.too_large = page, list_page, too_large
        self.event_pages: list[tuple[str, str, int]] = []   # (calendar, pageToken, maxResults) of each events.list call

    async def fetch(self, method, url, *, allowed_hosts, headers=None, content=None):
        u = urlsplit(url)
        if u.hostname == "www.googleapis.com" and u.path == "/calendar/v3/users/me/calendarList":
            i = int(parse_qs(u.query).get("pageToken", ["0"])[0] or 0)
            chunk = self.calendars[i * self.list_page:(i + 1) * self.list_page]
            more = (i + 1) * self.list_page < len(self.calendars)
            return j({"items": chunk, **({"nextPageToken": str(i + 1)} if more else {})})
        if u.hostname == "www.googleapis.com" and method == "GET" and u.path.endswith("/events"):
            cal = unquote(u.path.split("/")[4])
            q = parse_qs(u.query)
            token = q.get("pageToken", [""])[0]
            self.event_pages.append((cal, token, int(q["maxResults"][0])))
            if self.too_large:   # the reader's byte limit passed: the answer is marked truncated
                return Reply(200, {}, b'{"items": [', True)
            n, size = int(token or 0), min(int(q["maxResults"][0]), self.page)
            rows = self.cals.get(cal, [])
            more = (n + 1) * size < len(rows)
            return j({"items": rows[n * size:(n + 1) * size], **({"nextPageToken": str(n + 1)} if more else {})})
        return await super().fetch(method, url, allowed_hosts=allowed_hosts, headers=headers, content=content)


async def google_cal(tmp_path, g: PagedGoogle) -> GoogleCalendar:
    st = Store(tmp_path / "s.db")
    st.set_profile(timezone="Asia/Seoul")
    gw = GoogleWeb(st, relay=RELAY, fetcher=g.fetch)
    gw.set_app(CLIENT, SECRET)
    cal = GoogleCalendar(st, gw, fetcher=g.fetch)
    await cal.connect(ADDRESS, {"access_token": "ya29.cal", "refresh_token": "1//cal", "expires_in": 3599, "scope": CAL_SCOPE})
    return cal


# ---------------------------------------------------------------------------------------------------------------- Google
async def test_google_reads_every_page_of_a_long_calendar(tmp_path):
    g = PagedGoogle({ADDRESS: [ev(i) for i in range(620)]})
    cal = await google_cal(tmp_path, g)
    rows = await cal.events(ADDRESS, START, END)
    assert len(rows) == 620
    assert [token for _, token, _ in g.event_pages] == ["", "1", "2"]   # each answer's nextPageToken is asked for, in order


async def test_google_reads_every_selected_calendar(tmp_path):
    cals = [{"id": f"cal{i}@x.test", "summary": f"C{i}", "selected": True, "accessRole": "owner"} for i in range(14)]
    g = PagedGoogle({f"cal{i}@x.test": [ev(i)] for i in range(14)}, calendars=cals)
    cal = await google_cal(tmp_path, g)
    assert len(await cal.events(ADDRESS, START, END)) == 14


async def test_google_lists_every_page_of_calendars(tmp_path):
    cals = [{"id": f"cal{i}@x.test", "summary": f"C{i}", "selected": True, "accessRole": "owner"} for i in range(6)]
    g = PagedGoogle({f"cal{i}@x.test": [ev(i)] for i in range(6)}, calendars=cals, list_page=1)   # one calendar a page
    cal = await google_cal(tmp_path, g)
    assert len(await cal.events(ADDRESS, START, END)) == 6


async def test_google_search_follows_every_page_to_the_end(tmp_path):
    rows = [ev(i, "Dentist" if i >= 2050 else "Other") for i in range(2100)]   # the matches are after the ninth page of 250
    g = PagedGoogle({ADDRESS: rows})
    cal = await google_cal(tmp_path, g)
    found = await cal.events(ADDRESS, START, END, query="dentist")
    assert len(found) == 50 and found[0]["title"] == "Dentist 2050"


async def test_google_answer_too_large_is_an_error_that_says_so(tmp_path):
    g = PagedGoogle({ADDRESS: [ev(1)]}, too_large=True)
    cal = await google_cal(tmp_path, g)
    with pytest.raises(CalendarError, match="larger"):   # never an empty calendar
        await cal.events(ADDRESS, START, END)


# ---------------------------------------------------------------------------------------------------------------- CalDAV
def ics(uid: str, day: int = 10, hour: int = 9) -> str:
    return (f"BEGIN:VCALENDAR\nVERSION:2.0\nPRODID:-//kelo-test//EN\nBEGIN:VEVENT\nUID:{uid}\n"
            f"DTSTART;TZID=Asia/Seoul:202611{day:02d}T{hour:02d}0000\nDTEND;TZID=Asia/Seoul:202611{day:02d}T{hour + 1:02d}0000\n"
            f"SUMMARY:{uid}\nEND:VEVENT\nEND:VCALENDAR\n")


async def test_caldav_reads_every_calendar_and_every_event(tmp_path):
    store = full_store(tmp_path)
    cals = {f"c{i:02d}": [ics(f"c{i}")] for i in range(13)}
    cals["big"] = [ics(f"big-{i}") for i in range(900)]
    with FakeCalDav(cals, host="caldav.calendar.naver.com") as fake:
        _, cal, _ = build(store, fake=fake)
        got = await cal.read(START, END, wanted=lambda a: a.provider == "naver")
    assert len(got) == 13 + 900


async def test_caldav_answer_too_large_is_reported_and_the_other_calendars_are_read(tmp_path):
    store = full_store(tmp_path)
    with FakeCalDav({"ok": [ics("ok-1")], "huge": [ics("huge-1")]}, host="caldav.calendar.naver.com") as fake:
        inner = fake.fetcher

        async def capped(method, url, **kw):   # the REPORT of "huge" passes the reader's byte limit
            r = await inner(method, url, **kw)
            return Reply(r.status, r.headers, r.body, True) if method == "REPORT" and "huge" in url else r
        _, cal, _ = build(store, fake=fake)
        cal.fetcher = capped
        reports: list[tuple[str, str]] = []
        got = await cal.read(START, END, wanted=lambda a: a.provider == "naver", report=lambda a, c, d: reports.append((c, d)))
    assert [e["title"] for e in got] == ["ok-1"]
    assert len(reports) == 1 and reports[0][0] == "partial" and "larger" in reports[0][1]


# ---------------------------------------------------------------------------------------------------------------- Outlook
async def test_outlook_follows_every_next_page(tmp_path, monkeypatch):
    import json
    import assistant.microsoft_calendar as mc
    store = full_store(tmp_path)
    urls: list[str] = []
    pages = {"": ("First page", "page2"), "page2": ("Second page", "page3"), "page3": ("Third page", "")}

    async def fetcher(method, url, **kw):
        urls.append(url)
        key = "page2" if "page2" in url else "page3" if "page3" in url else ""   # the page's own address, with its $top, keeps its name
        if "calendarView" not in url:
            return Reply(200, {}, b"{}", False)
        title, nxt = pages[key]
        body = {"value": [{"id": title, "subject": title, "start": {"dateTime": "2026-12-01T01:00:00"},
                           "end": {"dateTime": "2026-12-01T02:00:00"}, "isAllDay": False}]}
        if nxt:
            body["@odata.nextLink"] = f"https://graph.microsoft.com/v1.0/me/calendarView?{nxt}"
        return Reply(200, {}, json.dumps(body).encode(), False)

    async def no_renew(store, cred, fetcher):
        return {"secret": "tok"}
    monkeypatch.setattr(mc, "open_token", no_renew)
    ms = MicrosoftCalendar(store, fetcher=fetcher)
    got = await ms.between(START, END, item="microsoft-api")
    assert [e["title"] for e in got] == ["First page", "Second page", "Third page"]
    assert len([u for u in urls if "calendarView" in u]) == 3


async def test_outlook_answer_too_large_at_every_size_is_told_not_read_as_empty(tmp_path, monkeypatch):
    import assistant.microsoft_calendar as mc
    from assistant.calendars import PartialRead
    store = full_store(tmp_path)

    async def fetcher(method, url, **kw):
        return Reply(200, {}, b'{"value": [', True)

    async def no_renew(store, cred, fetcher):
        return {"secret": "tok"}
    monkeypatch.setattr(mc, "open_token", no_renew)
    with pytest.raises(PartialRead, match="could not be named"):   # never an empty list passed off as the whole
        await MicrosoftCalendar(store, fetcher=fetcher).between(START, END, item="microsoft-api")


# ---------------------------------------------------------------------------------------------------------------- the chat tool
async def test_a_list_over_a_long_span_is_answered_whole(tmp_path):
    store = Store(tmp_path / "s.db")
    src, _, _ = build(store, google=FakeGoogle([("google-calendar", "me@gmail.test")], [{"title": "Far one", "at": ts(9, day=10) + 200 * 86400}]))
    out = await read(src.calendar_tool(lambda: "Asia/Seoul"), {"start": "2026-11-09", "end": "2027-06-01"})
    assert not out.startswith("error:") and "Far one" in out


async def test_a_search_over_three_years_is_answered(tmp_path):
    store = Store(tmp_path / "s.db")
    src, _, _ = build(store, google=FakeGoogle([("google-calendar", "me@gmail.test")], [{"title": "Far one", "at": ts(9, day=10) + 200 * 86400}]))
    out = await read(src.calendar_tool(lambda: "Asia/Seoul"), {"start": "2026-11-09", "end": "2029-11-09", "query": ["far"]})
    assert "Far one" in out


async def test_shown_events_page_by_offset(tmp_path):
    store = Store(tmp_path / "s.db")
    rows = [{"title": f"Meeting {i:03d}", "at": ts(9, day=10) + i * 60} for i in range(400)]
    src, _, _ = build(store, outlook=FakeOutlook(rows))
    tool = src.calendar_tool(lambda: "Asia/Seoul")
    args = {"start": "2026-11-10", "end": "2026-11-10"}
    first = await read(tool, args)
    assert "400 in all, showing 1-150; call again with offset=150 for more:" in first
    assert "Meeting 000" in first and "Meeting 149" in first and "Meeting 150" not in first
    second = await read(tool, {**args, "offset": 150})
    assert "showing 151-300; call again with offset=300 for more:" in second and "Meeting 150" in second and "Meeting 149" not in second
    last = await read(tool, {**args, "offset": 300})
    assert "showing 301-400:" in last and "Meeting 399" in last and "for more" not in last
    assert "offset" in tool.parameters["properties"] and "offset" in tool.description
    assert (await read(tool, {**args, "offset": "many"})).startswith("error:")


async def test_phone_events_page_by_offset(tmp_path):
    store = Store(tmp_path / "s.db")
    src, cal, _ = build(store, phone=[{"title": f"Phone {i:03d}", "at": ts(9, day=10) + i * 60} for i in range(400)])
    tool = phone_calendar_tools(cal.phone, lambda: "Asia/Seoul")[0]
    args = {"start": "2026-11-10", "end": "2026-11-10"}
    first = await read(tool, args)
    assert "400 in all, showing 1-150; call again with offset=150 for more:" in first and "Phone 149" in first and "Phone 150" not in first
    second = await read(tool, {**args, "offset": 150})
    assert "Phone 150" in second and "showing 151-300" in second


# ---------------------------------------------------------------------------------------------------------------- search words
def test_every_search_word_is_used_whole_and_none_is_dropped():
    assert query_terms(["a" * 150]) == ["a" * 150]
    words = [f"w{i}" for i in range(25)]
    assert query_terms(words) == words


# ---------------------------------------------------------------------------------------------------------------- event text
# The text of an event arrives whole: a long description, a long guest list, a long title or place (the fence budget of the tool result
# is where long text is handled, and it says when it cut). No calendar reader cuts an event's own text silently.

async def test_google_notes_and_guests_arrive_whole(tmp_path):
    guests = [{"email": f"g{i}@x.test", "displayName": f"Guest Name Number {i:03d} with a long name"} for i in range(80)]
    long_event = {"id": "long", "summary": "Long", "start": {"dateTime": "2026-11-10T09:00:00+09:00"},
                  "end": {"dateTime": "2026-11-10T10:00:00+09:00"}, "description": "n" * 3000, "attendees": guests}
    cal = await google_cal(tmp_path, PagedGoogle({ADDRESS: [long_event]}))
    row = (await cal.events(ADDRESS, START, END))[0]
    assert row["notes"] == "n" * 3000
    assert "Guest Name Number 079" in row["people"] and len(row["people"]) > 1000


def test_caldav_title_place_and_notes_arrive_whole():
    from datetime import datetime as dt
    text = ("BEGIN:VCALENDAR\nVERSION:2.0\nPRODID:-//kelo-test//EN\nBEGIN:VEVENT\nUID:long-1\n"
            "DTSTART;TZID=Asia/Seoul:20261110T090000\nDTEND;TZID=Asia/Seoul:20261110T100000\n"
            f"SUMMARY:{'s' * 300}\nLOCATION:{'l' * 300}\nDESCRIPTION:{'d' * 600}\nEND:VEVENT\nEND:VCALENDAR\n")
    from assistant.calendars import expand
    from zoneinfo import ZoneInfo as Z
    [ev] = expand([text], dt(2026, 11, 9, tzinfo=SEOUL), dt(2026, 11, 16, tzinfo=SEOUL), Z("Asia/Seoul"))
    assert ev["title"] == "s" * 300 and ev["where"] == "l" * 300 and ev["notes"] == "d" * 600


def test_outlook_subject_place_and_body_arrive_whole_and_the_body_is_asked_for():
    from assistant.microsoft_calendar import events_from
    rows = [{"id": "a", "subject": "s" * 300, "start": {"dateTime": "2026-12-01T01:00:00"}, "end": {"dateTime": "2026-12-01T02:00:00"},
             "location": {"displayName": "p" * 300}, "body": {"contentType": "text", "content": "b" * 3000}, "bodyPreview": "short"}]
    [ev] = events_from(rows)
    assert ev["title"] == "s" * 300 and ev["where"] == "p" * 300 and ev["notes"] == "b" * 3000


async def test_outlook_asks_for_the_body_text_of_each_event(tmp_path, monkeypatch):
    from urllib.parse import parse_qs
    import assistant.microsoft_calendar as mc
    store = full_store(tmp_path)
    urls: list[str] = []

    async def fetcher(method, url, **kw):
        urls.append(url)
        return Reply(200, {}, b'{"value": []}', False)

    async def no_renew(store, cred, fetcher):
        return {"secret": "tok"}
    monkeypatch.setattr(mc, "open_token", no_renew)
    await MicrosoftCalendar(store, fetcher=fetcher).between(START, END, item="microsoft-api")
    select = parse_qs(urlsplit([u for u in urls if "calendarView" in u][0]).query)["$select"][0].split(",")
    assert "body" in select


async def test_outlook_unreadable_page_is_told_with_the_events_read_before_it(tmp_path, monkeypatch):
    import json
    import assistant.microsoft_calendar as mc
    store = full_store(tmp_path)

    async def fetcher(method, url, **kw):
        if "page2" in url:
            return Reply(200, {}, b"<html>not json</html>", False)
        return Reply(200, {}, json.dumps({"@odata.nextLink": "https://graph.microsoft.com/v1.0/me/calendarView?page2", "value": [
            {"id": "a", "subject": "First page", "start": {"dateTime": "2026-12-01T01:00:00"}, "end": {"dateTime": "2026-12-01T02:00:00"},
             "isAllDay": False}]}).encode(), False)

    async def no_renew(store, cred, fetcher):
        return {"secret": "tok"}
    monkeypatch.setattr(mc, "open_token", no_renew)
    from assistant.calendars import PartialRead
    with pytest.raises(PartialRead, match="incomplete") as caught:   # never a short list read as the whole of it
        await MicrosoftCalendar(store, fetcher=fetcher).between(START, END, item="microsoft-api")
    assert [e["title"] for e in caught.value.events] == ["First page"]


async def test_an_outlook_partial_read_keeps_its_events_and_reports_why(tmp_path):
    from assistant.calendars import PartialRead
    store = Store(tmp_path / "s.db")

    class PartialOutlook(FakeOutlook):
        async def between(self, start, end, **kw):
            raise PartialRead("the list may be incomplete: a later page could not be read",
                              [{"id": "outlook:a", "title": "Kept", "start": ts(9, day=10), "where": "", "all_day": False}])

    reports: list[tuple[str, str]] = []
    src, cal, _ = build(store, outlook=PartialOutlook([{"title": "x", "at": ts(9, day=10)}]))
    got = await cal.read(datetime(2026, 11, 9, tzinfo=SEOUL), datetime(2026, 11, 16, tzinfo=SEOUL),
                         report=lambda a, c, d: reports.append((c, d)))
    assert [e["title"] for e in got] == ["Kept"]
    assert reports and reports[0][0] == "partial" and "incomplete" in reports[0][1]


# ---------------------------------------------------------------------------------------------------------------- a page too big to read
# A page the reader cannot take at once is asked again with half as many events (from the same page size), until it fits; one event
# alone that does not fit is reported by its title and the rest is read. The fakes below refuse pages over a size (a stand-in for the
# server's answer size) and a page holding the huge event while its text is asked for.

def graph_events(n: int, title=lambda i: f"Event {i:03d}") -> list[dict]:
    return [{"title": title(i), "at": i} for i in range(n)]


class BigPagesOutlook:
    """Graph calendarView with $top and nextLink paging. Pages over `refuse_above` events, and a page that holds `huge` while the body is
    asked for, are answered as too large (truncated)."""

    def __init__(self, n: int, *, refuse_above: int | None = None, huge: str | None = None):
        self.rows = [{"id": f"id{i}", "subject": ("HUGE one" if i == 2 else f"Event {i:03d}") if huge else f"Event {i:03d}",
                      "start": {"dateTime": f"2026-12-01T{i // 60 % 24:02d}:{i % 60:02d}:00"}, "end": {"dateTime": "2026-12-01T23:59:00"},
                      "isAllDay": False} for i in range(n)]
        self.refuse_above, self.huge, self.tops = refuse_above, huge, []

    async def fetcher(self, method, url, **kw):
        from urllib.parse import parse_qs, urlencode, urlsplit as us
        if "calendarView" not in url:
            return Reply(200, {}, b"{}", False)
        q = parse_qs(us(url).query)
        top, off = int(q["$top"][0]), int(q.get("offset", ["0"])[0])
        select = q.get("$select", [""])[0].split(",")
        self.tops.append(top)
        if self.refuse_above and top > self.refuse_above:
            return Reply(200, {}, b'{"value": [', True)
        page = self.rows[off:off + top]
        if "body" in select and self.huge and any(r["subject"] == "HUGE one" for r in page):
            return Reply(200, {}, b'{"value": [', True)
        body = {"value": [{**r, **({"body": {"contentType": "text", "content": "t"}} if "body" in select else {})} for r in page]}
        if off + top < len(self.rows):
            body["@odata.nextLink"] = "https://graph.microsoft.com/v1.0/me/calendarView?" + urlencode(
                {"$top": top, "offset": off + top, "$select": ",".join(select)})
        return Reply(200, {}, json.dumps(body).encode(), False)


async def no_renew(store, cred, fetcher):
    return {"secret": "tok"}


async def test_outlook_pages_too_big_to_read_are_asked_again_in_halves_and_all_events_arrive(tmp_path, monkeypatch):
    import assistant.microsoft_calendar as mc
    monkeypatch.setattr(mc, "open_token", no_renew)
    store = full_store(tmp_path)
    fake = BigPagesOutlook(400, refuse_above=60)
    got = await MicrosoftCalendar(store, fetcher=fake.fetcher).between(START, END, item="microsoft-api")
    assert [e["title"] for e in got] == [f"Event {i:03d}" for i in range(400)]
    assert 250 in fake.tops and 125 in fake.tops and any(t <= 60 for t in fake.tops)   # the same page, asked again smaller


async def test_outlook_one_event_too_big_is_told_by_title_and_the_rest_arrive(tmp_path, monkeypatch):
    import assistant.microsoft_calendar as mc
    from assistant.calendars import PartialRead
    monkeypatch.setattr(mc, "open_token", no_renew)
    store = full_store(tmp_path)
    fake = BigPagesOutlook(5, huge="yes")
    with pytest.raises(PartialRead, match="too large") as caught:
        await MicrosoftCalendar(store, fetcher=fake.fetcher).between(START, END, item="microsoft-api")
    assert "HUGE one" in str(caught.value)
    assert [e["title"] for e in caught.value.events] == ["Event 000", "Event 001", "Event 003", "Event 004"]


def big_google_events(n: int, huge_at: int | None = None) -> list[dict]:
    out = []
    for i in range(n):
        out.append({"id": f"e{i}", "summary": "HUGE one" if i == huge_at else f"Event {i:03d}", "start": {"dateTime": "2026-11-10T09:00:00+09:00"},
                    "end": {"dateTime": "2026-11-10T10:00:00+09:00"}, **({"description": "x" * 5000} if i == huge_at else {})})
    return out


class BigPagesGoogle(PagedGoogle):
    """events.list that refuses a page over `refuse_above` events, and a page holding the huge event unless the answer is trimmed
    (`fields`), the way a too-large event answer is refused."""

    def __init__(self, cals, *, refuse_above=None, huge_at=None):
        super().__init__(cals, page=10**6)
        self.refuse_above, self.huge_at, self.sizes = refuse_above, huge_at, []

    async def fetch(self, method, url, *, allowed_hosts, headers=None, content=None):
        u = urlsplit(url)
        if not (u.hostname == "www.googleapis.com" and method == "GET" and u.path.endswith("/events")):
            return await super().fetch(method, url, allowed_hosts=allowed_hosts, headers=headers, content=content)
        q = parse_qs(u.query)
        cal = unquote(u.path.split("/")[4])
        n = int(q["maxResults"][0])
        token = q.get("pageToken", [""])[0]
        start = int(token or 0)
        rows = self.cals.get(cal, [])
        page = rows[start:start + n]
        self.sizes.append(n)
        if self.refuse_above and n > self.refuse_above:
            return Reply(200, {}, b'{"items": [', True)
        trimmed = "fields" in q
        if not trimmed and any(r["summary"] == "HUGE one" for r in page):
            return Reply(200, {}, b'{"items": [', True)
        items = [{"id": r["id"], "summary": r["summary"]} if trimmed else r for r in page]
        body = {"items": items}
        if start + n < len(rows):
            body["nextPageToken"] = str(start + n)
        return j(body)


async def test_google_pages_too_big_to_read_are_asked_again_in_halves_and_all_events_arrive(tmp_path):
    g = BigPagesGoogle({ADDRESS: big_google_events(400)}, refuse_above=60)
    cal = await google_cal(tmp_path, g)
    rows = await cal.events(ADDRESS, START, END)
    assert [r["title"] for r in rows] == [f"Event {i:03d}" for i in range(400)]
    assert 125 in g.sizes and any(s <= 60 for s in g.sizes)


async def test_google_one_event_too_big_is_told_by_title_and_the_rest_arrive(tmp_path):
    from assistant.calendars import PartialRead
    g = BigPagesGoogle({ADDRESS: big_google_events(5, huge_at=2)})
    cal = await google_cal(tmp_path, g)
    with pytest.raises(PartialRead, match="too large") as caught:
        await cal.events(ADDRESS, START, END)
    assert "HUGE one" in str(caught.value)
    assert [e["title"] for e in caught.value.events] == ["Event 000", "Event 001", "Event 003", "Event 004"]


# ---------------------------------------------------------------------------------------------------------------- unreadable entries
async def test_a_caldav_entry_that_cannot_be_parsed_is_told_and_the_rest_arrive(tmp_path):
    store = full_store(tmp_path)
    broken = "BEGIN:VCALENDAR\nSUMMARY:Broken one\nthis line is not calendar data\nEND:VCALENDAR"
    with FakeCalDav({"work": [ics("ok-1"), broken]}, host="caldav.calendar.naver.com") as fake:
        _, cal, _ = build(store, fake=fake)
        reports: list[tuple[str, str]] = []
        got = await cal.read(START, END, wanted=lambda a: a.provider == "naver", report=lambda a, c, d: reports.append((c, d)))
    assert [e["title"] for e in got] == ["ok-1"]
    assert len(reports) == 1 and reports[0][0] == "partial"
    assert "could not be read" in reports[0][1] and "Broken one" in reports[0][1]


# ---------------------------------------------------------------------------------------------------------------- an unreadable answer
async def test_a_google_page_that_cannot_be_read_is_told_with_the_events_before_it(tmp_path):
    from assistant.calendars import PartialRead

    class GarbledGoogle(PagedGoogle):
        async def fetch(self, method, url, *, allowed_hosts, headers=None, content=None):
            u = urlsplit(url)
            if (u.hostname == "www.googleapis.com" and method == "GET" and u.path.endswith("/events")
                    and parse_qs(u.query).get("pageToken", [""])[0] == "1"):
                return Reply(200, {}, b"<html>not an answer</html>", False)   # a 200 that is not JSON
            return await super().fetch(method, url, allowed_hosts=allowed_hosts, headers=headers, content=content)

    cal = await google_cal(tmp_path, GarbledGoogle({ADDRESS: [ev(i) for i in range(400)]}))
    with pytest.raises(PartialRead, match="could not read Google's answer; the list may be incomplete") as caught:
        await cal.events(ADDRESS, START, END)   # never a short list passed off as the whole
    assert len(caught.value.events) == 250


# ================================================================================================= Revision 1 (Kelo Bot review)
# Every test here goes through a caller: the chat tools (calendar_events, gcal_events) with the fence, the background readers (the
# briefing's calendar, the follow finder), or the Calendars reader they both use. A partial read is told in every caller.

import asyncio
import re
import time

from assistant.agent.loop import _result_text
from assistant.calendars import PartialRead, expand
from assistant.event_kinds import EventKinds
from assistant.follow.items import ItemFinder

from care_judge import FactsJudge, flight_or_trip
from assistant.google_calendar import calendar_tools
import assistant.google_calendar as gc_module
import assistant.calendars as calendars_module

from test_briefing_sources import NOW, briefing


async def google_on(store: Store, g: PagedGoogle) -> GoogleCalendar:
    """A GoogleCalendar on `store` (the same store the Calendars reader and the sources use), connected to the fake."""
    gw = GoogleWeb(store, relay=RELAY, fetcher=g.fetch)
    gw.set_app(CLIENT, SECRET)
    cal = GoogleCalendar(store, gw, fetcher=g.fetch)
    await cal.connect(ADDRESS, {"access_token": "ya29.cal", "refresh_token": "1//cal", "expires_in": 3599, "scope": CAL_SCOPE})
    return cal


def gtool(cal: GoogleCalendar, name: str):
    return next(t for t in calendar_tools(cal) if t.name == name)


def outlook_page(title: str, nxt: str = "") -> bytes:
    body = {"value": [{"id": title, "subject": title, "start": {"dateTime": "2026-12-01T01:00:00"}, "end": {"dateTime": "2026-12-01T02:00:00"},
                       "isAllDay": False}]}
    if nxt:
        body["@odata.nextLink"] = nxt
    return json.dumps(body).encode()


async def no_renew_token(store, cred, fetcher):
    return {"secret": "tok"}


# ---------------------------------------------------------------------------------------------------------------- C1: a partial read is shaped like a full one
async def test_c1_a_partial_google_read_beside_outlook_reaches_the_chat_tool(tmp_path):
    store = Store(tmp_path / "s.db")
    gcal = await google_on(store, BigPagesGoogle({ADDRESS: big_google_events(5, huge_at=2)}))
    src, _, _ = build(store, google=gcal, outlook=FakeOutlook([{"title": "Outlook one", "at": ts(9, day=10)}]))
    out = await read(src.calendar_tool(lambda: "Asia/Seoul"), {"start": "2026-11-10", "end": "2026-11-10"})
    assert not out.startswith("error:") and "Outlook one" in out and "Event 000" in out and "Event 004" in out
    assert "Not read in full" in out and "HUGE one" in out and "the other events are read" in out


async def test_c1_a_partial_google_read_beside_phone_and_outlook_reaches_the_background_readers(tmp_path):
    store = Store(tmp_path / "s.db")
    gcal = await google_on(store, BigPagesGoogle({ADDRESS: big_google_events(5, huge_at=2)}))
    src, _, _ = build(store, google=gcal, outlook=FakeOutlook([{"title": "Outlook one", "at": ts(9, day=10)}]),
                      phone=[{"title": "Phone one", "at": ts(11, day=10)}])
    evs = await src.upcoming_events(24 * 30, all_day=True)                    # the default: a list, never a crash
    starts = [e["start"] for e in evs]
    assert all(isinstance(s, float) for s in starts) and starts == sorted(starts)
    assert {"Outlook one", "Phone one", "Event 000", "Event 003"} <= {e["title"] for e in evs}
    assert all(e.get("source_id") for e in evs)
    with pytest.raises(PartialRead) as caught:                                 # the strict reader (the briefing, the follow finder)
        await src.upcoming_events(24 * 30, all_day=True, strict=True)
    assert "HUGE one" in str(caught.value) and {e["title"] for e in caught.value.events} >= {"Outlook one", "Phone one"}


async def test_c1_the_follow_finder_keeps_a_partial_calendar_and_does_not_drop_its_items(tmp_path):
    store = Store(tmp_path / "s.db")
    gcal = await google_on(store, BigPagesGoogle({ADDRESS: big_google_events(5, huge_at=2)}))
    src, _, _ = build(store, google=gcal, outlook=FakeOutlook([{"title": "Flight KE 123 to Tokyo", "at": ts(9, day=10)}]))

    async def calendar():
        return await src.upcoming_events(24 * 30, all_day=True, strict=True)
    finder = ItemFinder(calendar=calendar, tz=SEOUL, kinds=EventKinds(FactsJudge(always=True, kind_of=flight_or_trip)))   # the judge, scripted
    items = await finder.find(NOW)
    assert "Flight KE 123 to Tokyo" in {it.outside_title for it in items}   # a flight of the Outlook calendar (not the owner's own: no "own" flag): kept while the Google read is partial; its title is the Kelo label, its own words sit in outside_title
    assert finder.calendar_ok is False      # a partial read never says that the events it lacks are gone


async def test_c1_the_briefing_says_the_calendar_is_partly_read(tmp_path):
    store = Store(tmp_path / "s.db")
    gcal = await google_on(store, BigPagesGoogle({ADDRESS: big_google_events(5, huge_at=2)}))
    src, _, _ = build(store, google=gcal, outlook=FakeOutlook([{"title": "Outlook one", "at": ts(11, day=9)}]))
    b = briefing(store, src, tmp_path)
    b.calendar = lambda: src.upcoming_events(24 * 30, all_day=True, strict=True)   # the server's wiring (events_ahead)
    card = await b.build(ts(7, 30), force=True)
    assert "Outlook one" in " ".join(e["title"] for e in card["events"])
    assert "HUGE one" in " ".join(card["calendar_partial"])


# ---------------------------------------------------------------------------------------------------------------- C2: a repeated page token or link ends the read
class LoopingGoogle(PagedGoogle):
    """events.list answers one event and the same nextPageToken for ever."""

    def __init__(self, cals):
        super().__init__(cals)
        self.event_calls = 0

    async def fetch(self, method, url, *, allowed_hosts, headers=None, content=None):
        u = urlsplit(url)
        if u.hostname == "www.googleapis.com" and method == "GET" and u.path.endswith("/events"):
            self.event_calls += 1
            return j({"items": [ev(self.event_calls)], "nextPageToken": "loop"})
        return await super().fetch(method, url, allowed_hosts=allowed_hosts, headers=headers, content=content)


async def test_c2_a_google_page_token_that_repeats_ends_the_read_as_partial(tmp_path):
    g = LoopingGoogle({ADDRESS: []})
    cal = await google_cal(tmp_path, g)
    with pytest.raises(PartialRead, match="repeated") as caught:
        await cal.events(ADDRESS, START, END)
    assert g.event_calls <= 3 and len(caught.value.events) >= 1


async def test_c2_a_repeated_token_is_told_by_the_chat_tool_and_the_events_before_it_are_listed(tmp_path):
    store = Store(tmp_path / "s.db")
    g = LoopingGoogle({ADDRESS: []})
    cal = await google_on(store, g)
    src, _, _ = build(store, google=cal)
    out = await read(src.calendar_tool(lambda: "Asia/Seoul"), {"start": "2026-11-10", "end": "2026-11-10"})
    assert g.event_calls <= 3 and re.search(r"Event 1\b", out) and "repeated" in out and "Not read in full" in out


class LoopingCalendarList(PagedGoogle):
    """The calendar list answers the same page and the same nextPageToken for ever; the events are read as usual."""

    async def fetch(self, method, url, *, allowed_hosts, headers=None, content=None):
        u = urlsplit(url)
        if u.hostname == "www.googleapis.com" and u.path == "/calendar/v3/users/me/calendarList":
            return j({"items": [{"id": ADDRESS, "summary": ADDRESS, "primary": True, "selected": True, "accessRole": "owner"}],
                      "nextPageToken": "same"})
        return await super().fetch(method, url, allowed_hosts=allowed_hosts, headers=headers, content=content)


async def test_c2_a_calendar_list_whose_token_repeats_is_partial_and_the_primary_is_still_read(tmp_path):
    cal = await google_cal(tmp_path, LoopingCalendarList({ADDRESS: [ev(1), ev(2), ev(3)]}))
    with pytest.raises(PartialRead, match="repeated") as caught:
        await cal.events(ADDRESS, START, END)
    assert len(caught.value.events) == 3          # the primary once, not once per page of the list


async def test_c2_b_an_outlook_next_link_that_repeats_ends_the_read_as_partial(tmp_path, monkeypatch):
    import assistant.microsoft_calendar as mc
    monkeypatch.setattr(mc, "open_token", no_renew_token)
    store = full_store(tmp_path)
    calls: list[str] = []
    same = "https://graph.microsoft.com/v1.0/me/calendarView?same=1"

    async def fetcher(method, url, **kw):
        if "calendarView" not in url:
            return Reply(200, {}, b"{}", False)
        calls.append(url)
        return Reply(200, {}, outlook_page(f"Loop {len(calls)}", same), False)
    with pytest.raises(PartialRead, match="repeated") as caught:
        await MicrosoftCalendar(store, fetcher=fetcher).between(START, END, item="microsoft-api")
    assert len(calls) <= 3 and len(caught.value.events) >= 1


async def test_c2_c_gcal_events_gives_up_on_a_read_that_never_ends(tmp_path, monkeypatch):
    monkeypatch.setattr(gc_module, "ACCOUNT_TIMEOUT", 1.0)

    class NeverEnding(PagedGoogle):
        def __init__(self, cals):
            super().__init__(cals)
            self.n = 0

        async def fetch(self, method, url, *, allowed_hosts, headers=None, content=None):
            u = urlsplit(url)
            if u.hostname == "www.googleapis.com" and method == "GET" and u.path.endswith("/events"):
                await asyncio.sleep(0.01)
                self.n += 1   # a fresh token every page, and no event ever kept: the read has no end of its own
                return j({"items": [{"id": f"c{self.n}", "status": "cancelled", "summary": "x", "start": {"dateTime": "2026-11-10T09:00:00+09:00"},
                                     "end": {"dateTime": "2026-11-10T10:00:00+09:00"}}], "nextPageToken": f"t{self.n}"})
            return await super().fetch(method, url, allowed_hosts=allowed_hosts, headers=headers, content=content)
    cal = await google_cal(tmp_path, NeverEnding({ADDRESS: []}))
    started = time.monotonic()
    out = await read(gtool(cal, "gcal_events"), {"start": "2026-11-09", "end": "2026-11-15"})
    assert time.monotonic() - started < 30 and "did not answer" in out


# ---------------------------------------------------------------------------------------------------------------- C3: lazy reading
async def test_c3_a_the_chat_tool_reads_only_the_pages_the_shown_part_needs(tmp_path):
    store = Store(tmp_path / "s.db")
    g = PagedGoogle({ADDRESS: [ev(i) for i in range(3000)]})
    src, _, _ = build(store, google=await google_on(store, g))
    tool = src.calendar_tool(lambda: "Asia/Seoul")
    args = {"start": "2026-11-10", "end": "2026-11-10"}
    first = await read(tool, args)
    assert len(g.event_pages) == 1                       # one page of 250 answers offset 0 .. 149
    assert "showing 1-150; call again with offset=150 for more" in first
    await read(tool, {**args, "offset": 150})
    assert len(g.event_pages) == 3                       # offset 150 needs 301 events: one page more, then the next


async def test_c3_a_gcal_events_reads_only_the_pages_the_shown_part_needs(tmp_path):
    store = Store(tmp_path / "s.db")
    g = PagedGoogle({ADDRESS: [ev(i) for i in range(3000)]})
    cal = await google_on(store, g)
    out = await read(gtool(cal, "gcal_events"), {"start": "2026-11-10", "end": "2026-11-10"})
    assert len(g.event_pages) == 1 and "showing 1-150; call again with offset=150" in out


async def test_c3_b_outlook_pages_stop_once_the_shown_part_is_read(tmp_path, monkeypatch):
    import assistant.microsoft_calendar as mc
    monkeypatch.setattr(mc, "open_token", no_renew_token)
    store = full_store(tmp_path)
    fake = BigPagesOutlook(3000)
    src, _, _ = build(store, outlook=MicrosoftCalendar(store, fetcher=fake.fetcher))
    out = await read(src.calendar_tool(lambda: "Asia/Seoul"), {"start": "2026-11-10", "end": "2026-11-10"})
    assert fake.tops == [250] and "showing 1-150; call again with offset=150" in out


def daily_ics() -> str:
    return ("BEGIN:VCALENDAR\nVERSION:2.0\nPRODID:-//kelo-test//EN\nBEGIN:VEVENT\nUID:daily\n"
            "DTSTART;TZID=Asia/Seoul:20261110T090000\nDTEND;TZID=Asia/Seoul:20261110T100000\nRRULE:FREQ=DAILY\n"
            "SUMMARY:Daily\nEND:VEVENT\nEND:VCALENDAR\n")


def test_c3_c_caldav_expansion_stops_at_the_limit_and_a_repeating_event_is_not_expanded_whole():
    from zoneinfo import ZoneInfo as Z
    t0 = time.monotonic()
    got = expand([daily_ics()], datetime(2026, 11, 9, tzinfo=SEOUL), datetime(2126, 11, 9, tzinfo=SEOUL), Z("Asia/Seoul"), limit=151)
    assert len(got) == 151 and time.monotonic() - t0 < 10


async def test_c3_c_caldav_expansion_runs_off_the_event_loop(tmp_path, monkeypatch):
    store = full_store(tmp_path)
    ran: list[str] = []
    real = asyncio.to_thread

    async def spy(fn, *a, **kw):
        ran.append(getattr(fn, "__name__", ""))
        return await real(fn, *a, **kw)
    monkeypatch.setattr(calendars_module.asyncio, "to_thread", spy)
    with FakeCalDav({"work": [daily_ics()]}, host="caldav.calendar.naver.com") as fake:
        src, _, _ = build(store, fake=fake)
        out = await read(src.calendar_tool(lambda: "Asia/Seoul"), {"start": "2026-11-09", "end": "2126-11-09"})
    assert "expand" in ran and "Daily" in out and "showing 1-150" in out


# ---------------------------------------------------------------------------------------------------------------- C4: the header counts what the fence shows
async def test_c4_the_count_in_the_header_is_what_the_fence_really_shows(tmp_path):
    store = Store(tmp_path / "s.db")
    rows = [{"title": f"Meeting {i:03d} " + "x" * 290, "at": ts(9, day=10) + i * 60} for i in range(400)]
    src, _, _ = build(store, outlook=FakeOutlook(rows))
    tool = src.calendar_tool(lambda: "Asia/Seoul")
    args = {"start": "2026-11-10", "end": "2026-11-10"}
    text = _result_text(tool, await tool.handler(args))
    m = re.search(r"showing 1-(\d+); call again with offset=(\d+)", text)
    assert m, text[:300]
    shown = int(m.group(1))
    assert m.group(2) == str(shown) and "[Cut" not in text and "left out" not in text
    listed = re.findall(r"Meeting (\d{3}) ", text)
    assert len(listed) == shown and listed[-1] == f"{shown - 1:03d}" and shown < 150
    again = _result_text(tool, await tool.handler({**args, "offset": shown}))
    assert f"Meeting {shown:03d} " in again and "Meeting 000 " not in again


async def test_c4_gcal_events_header_counts_what_the_fence_shows(tmp_path):
    store = Store(tmp_path / "s.db")
    g = PagedGoogle({ADDRESS: [{**ev(i), "summary": f"Meeting {i:03d} " + "x" * 290} for i in range(400)]})
    cal = await google_on(store, g)
    tool = gtool(cal, "gcal_events")
    args = {"start": "2026-11-10", "end": "2026-11-10"}
    text = _result_text(tool, await tool.handler(args))
    m = re.search(r"showing 1-(\d+); call again with offset=(\d+)", text)
    assert m and m.group(2) == m.group(1) and "[Cut" not in text
    assert len(re.findall(r"Meeting \d{3} ", text)) == int(m.group(1)) < 150


# ---------------------------------------------------------------------------------------------------------------- C5: a rate limit mid-way
class Google429(PagedGoogle):
    """The second page of events is refused with a rate limit (HTTP 429)."""

    async def fetch(self, method, url, *, allowed_hosts, headers=None, content=None):
        u = urlsplit(url)
        if u.hostname == "www.googleapis.com" and method == "GET" and u.path.endswith("/events") and parse_qs(u.query).get("pageToken", [""])[0] == "1":
            return Reply(429, {}, b'{"error": {"message": "Rate Limit Exceeded"}}', False)
        return await super().fetch(method, url, allowed_hosts=allowed_hosts, headers=headers, content=content)


async def test_c5_a_rate_limit_mid_way_keeps_the_pages_read_and_says_so(tmp_path):
    store = Store(tmp_path / "s.db")
    cal = await google_on(store, Google429({ADDRESS: [ev(i) for i in range(600)]}))
    src, _, _ = build(store, google=cal)
    args = {"start": "2026-11-10", "end": "2026-11-10", "offset": 150}
    out = await read(src.calendar_tool(lambda: "Asia/Seoul"), args)
    assert re.search(r"Event 200\b", out) and not re.search(r"Event 300\b", out)
    assert "Not read in full" in out and "429" in out
    out_g = await read(gtool(cal, "gcal_events"), args)
    assert re.search(r"Event 200\b", out_g) and "Not read in full" in out_g and "429" in out_g


async def test_c5_a_rate_limit_with_nothing_read_is_an_error_not_an_empty_list(tmp_path):
    class Refused(PagedGoogle):
        async def fetch(self, method, url, *, allowed_hosts, headers=None, content=None):
            u = urlsplit(url)
            if u.hostname == "www.googleapis.com" and method == "GET" and u.path.endswith("/events"):
                return Reply(429, {}, b'{"error": {"message": "Rate Limit Exceeded"}}', False)
            return await super().fetch(method, url, allowed_hosts=allowed_hosts, headers=headers, content=content)
    store = Store(tmp_path / "s.db")
    cal = await google_on(store, Refused({ADDRESS: [ev(1)]}))
    out = await read(gtool(cal, "gcal_events"), {"start": "2026-11-10", "end": "2026-11-10"})
    assert out.startswith("error:") and "429" in out


# ---------------------------------------------------------------------------------------------------------------- C6: an off-host next link
async def test_c6_an_outlook_next_link_to_another_host_is_told_as_partial(tmp_path, monkeypatch):
    import assistant.microsoft_calendar as mc
    monkeypatch.setattr(mc, "open_token", no_renew_token)
    store = full_store(tmp_path)
    fetched: list[str] = []
    evil = "https://evil.example.test/v1.0/me/calendarView?x=1"

    async def fetcher(method, url, **kw):
        if "calendarView" not in url:
            return Reply(200, {}, b"{}", False)
        fetched.append(url)
        return Reply(200, {}, outlook_page("First page", evil), False)
    with pytest.raises(PartialRead, match="another address") as caught:
        await MicrosoftCalendar(store, fetcher=fetcher).between(START, END, item="microsoft-api")
    assert [e["title"] for e in caught.value.events] == ["First page"]
    assert len(fetched) == 1 and not any("evil" in u for u in fetched)


async def test_c6_the_chat_tool_says_an_outlook_list_stopped_at_another_address(tmp_path, monkeypatch):
    import assistant.microsoft_calendar as mc
    monkeypatch.setattr(mc, "open_token", no_renew_token)
    store = full_store(tmp_path)

    async def fetcher(method, url, **kw):
        if "calendarView" not in url:
            return Reply(200, {}, b"{}", False)
        return Reply(200, {}, outlook_page("First page", "https://evil.example.test/v1.0/me/calendarView?x=1"), False)
    src, _, _ = build(store, outlook=MicrosoftCalendar(store, fetcher=fetcher))
    out = await read(src.calendar_tool(lambda: "Asia/Seoul"), {"start": "2026-11-10", "end": "2026-11-10"})
    assert "First page" in out and "Not read in full" in out and "another address" in out


# ---------------------------------------------------------------------------------------------------------------- C7: the partial reason is told whole
async def test_c7_a_partial_reason_is_told_whole_with_the_calendar_and_kept_in_the_settings(tmp_path):
    store = Store(tmp_path / "s.db")
    long_reason = "the list may be incomplete: " + "a later page of the Outlook calendar could not be read " * 5

    class PartialOutlook(FakeOutlook):
        async def between(self, start, end, **kw):
            raise PartialRead(long_reason, [{"id": "outlook:a", "title": "Kept", "start": ts(9, day=10), "where": "", "all_day": False}])
    src, _, _ = build(store, outlook=PartialOutlook([{"title": "x", "at": ts(9, day=10)}]))
    out = await read(src.calendar_tool(lambda: "Asia/Seoul"), {"start": "2026-11-10", "end": "2026-11-10"})
    assert "Kept" in out and "Outlook Calendar (work@corp.test)" in out and long_reason in out
    row = next(a for a in src.public()["calendar"]["accounts"] if a["id"] == "outlook:microsoft-api")
    assert long_reason in row["problem"]


async def test_c7_the_briefing_card_names_a_partly_read_calendar_and_why(tmp_path):
    store = Store(tmp_path / "s.db")
    long_reason = "the list may be incomplete: " + "a later page of the Outlook calendar could not be read " * 5

    class PartialOutlook(FakeOutlook):
        async def between(self, start, end, **kw):
            raise PartialRead(long_reason, [{"id": "outlook:a", "title": "Kept", "start": ts(9, day=10), "where": "", "all_day": False}])
    src, _, _ = build(store, outlook=PartialOutlook([{"title": "x", "at": ts(9, day=10)}]))
    b = briefing(store, src, tmp_path)
    b.calendar = lambda: src.upcoming_events(24 * 30, all_day=True, strict=True)
    card = await b.build(ts(7, 30), force=True)
    assert long_reason in " ".join(card["calendar_partial"]) and long_reason in json.dumps(card, ensure_ascii=False)
