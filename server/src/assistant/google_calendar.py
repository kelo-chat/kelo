"""Google Calendar with a Google sign-in (the same operator-registered Google client as Gmail, see google_web.py).

Connecting asks Google only for the calendar scopes (calendar.readonly + calendar.events) with include_granted_scopes, so an account that
already gave Gmail access keeps it and the same account can hold both. Each connected account is one vault item ("google-calendar",
"google-calendar-2", ...) holding {"u": address, "scopes": [granted scopes], "oauth": {access_token, refresh_token, expires_at}};
nothing of it ever reaches the model. Tokens are renewed like Gmail's: here when this server holds the client secret, otherwise through
the operator's broker (POST /broker/google/refresh).

The assistant's tools: gcal_calendars, gcal_events (read, free) and gcal_create_event / gcal_update_event / gcal_delete_event (each one
asks the user on an approval card that says what will change, in words).
"""

from __future__ import annotations

import json
import time
from collections.abc import Awaitable, Callable
from datetime import date, datetime, timedelta, timezone
from typing import Any
from urllib.parse import quote, urlencode
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .agent import Ours, Tool
from .agent.fence import data, fits, marked
from .calendar_marks import CalendarMarks
from .calendars import ACCOUNT_TIMEOUT, OutOfTime, PartialRead, account_time, out_of_time, within_time
from .event_search import matches, no_match_line, query_terms
from .google_web import CALENDAR_SCOPES, GoogleWeb, GoogleWebError
from .i18n import t
from .netguard import NetGuardError, Reply, fetch
from .tools.connect_tools import owner_request
from .store import Store
from .tool_error import ToolError

Fetcher = Callable[..., Awaitable[Reply]]
# Google's event types the owner makes themself (the API's enum). "fromGmail" events are made from mail and "birthday" ones from contacts:
# their text came from somewhere else, so they are read as others' text.
OWN_EVENT_TYPES = ("default", "focusTime", "outOfOffice", "workingLocation")
API = "https://www.googleapis.com/calendar/v3"
HOST = "www.googleapis.com"
ITEM = "google-calendar"
READ_SCOPES = {*CALENDAR_SCOPES, "https://www.googleapis.com/auth/calendar"}
WRITE_SCOPES = {"https://www.googleapis.com/auth/calendar.events", "https://www.googleapis.com/auth/calendar"}
# every page of every list is followed to its end (nextPageToken); the page size is Google's documented default
PAGE_EVENTS = 250     # source: provider Google Calendar API events.list maxResults, "By default the value is 250 events" (the size asked for
                      # when none is given: the same size is asked here, so a page is what the provider calls a page)
SHOWN = 150           # not from the provider: a page size chosen by Kelo, how many events one answer lists; the events past it are shown on the
                      # next call, from offset (the answer says so)
CALENDAR_PAGE = 100   # not from the provider: the size Kelo asks for each page of the calendar list; every nextPageToken of the list is followed


class CalendarError(Exception):
    """Shown to the user (connecting) or the model (tools) as it is."""


class AnswerTooLarge(CalendarError):
    """Google's answer passed the reader's byte limit (the page is asked again smaller, see GoogleCalendar.events)."""


class AnswerUnreadable(CalendarError):
    """Google answered a read with something that is not JSON: the list read so far is kept and told as incomplete (see events)."""


EVENT_NAMES = "items(id,summary),nextPageToken"   # the fields asked for one event alone that is too large: its title and the next token


def _zone(name: str | None) -> ZoneInfo | timezone:
    try:
        return ZoneInfo(name) if name else timezone.utc
    except (ZoneInfoNotFoundError, ValueError):
        return timezone.utc


def parse_when(text: str, tz: Any, *, end_of_day: bool = False) -> tuple[datetime, bool]:
    """(an aware datetime, whether only a date was given). Accepts 2026-11-08, 2026-11-08T15:00, 2026-11-08 15:00, with or without an
    offset (a time without one is in the user's time zone)."""
    s = str(text or "").strip().replace(" ", "T", 1)
    if not s:
        raise CalendarError("a date or time is missing")
    if len(s) == 10:
        try:
            d = date.fromisoformat(s)
        except ValueError:
            raise CalendarError(f"{text!r} is not a date like 2026-11-08") from None
        day = datetime(d.year, d.month, d.day, tzinfo=tz)
        return (day + timedelta(days=1) if end_of_day else day), True
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        raise CalendarError(f"{text!r} is not a time like 2026-11-08T15:00") from None
    return (dt if dt.tzinfo else dt.replace(tzinfo=tz)), False


def _event_times(ev: dict[str, Any], tz: Any) -> tuple[datetime | None, datetime | None, bool]:
    s, e = ev.get("start") or {}, ev.get("end") or {}
    if s.get("date"):
        try:
            a, b = date.fromisoformat(s["date"]), date.fromisoformat(e.get("date") or s["date"])
        except ValueError:
            return None, None, True
        return datetime(a.year, a.month, a.day, tzinfo=tz), datetime(b.year, b.month, b.day, tzinfo=tz), True
    try:
        a = datetime.fromisoformat(str(s.get("dateTime", "")).replace("Z", "+00:00")).astimezone(tz)
        b = datetime.fromisoformat(str(e.get("dateTime", "")).replace("Z", "+00:00")).astimezone(tz) if e.get("dateTime") else a
    except ValueError:
        return None, None, False
    return a, b, False


def when_text(start: datetime | None, end: datetime | None, all_day: bool) -> str:
    """A short readable span for cards and lists: "2026-11-08 15:00–16:00", "2026-11-08, all day"."""
    if start is None:
        return "?"
    if all_day:
        last = (end - timedelta(days=1)) if end and end > start else start
        if last.date() > start.date():
            return t("{start} – {end}, all day", start=start.strftime("%Y-%m-%d"), end=last.strftime("%Y-%m-%d"))
        return t("{date}, all day", date=start.strftime("%Y-%m-%d"))
    if end is None or end <= start:
        return start.strftime("%Y-%m-%d %H:%M")
    if end.date() == start.date():
        return f"{start.strftime('%Y-%m-%d %H:%M')}–{end.strftime('%H:%M')}"
    return f"{start.strftime('%Y-%m-%d %H:%M')} – {end.strftime('%Y-%m-%d %H:%M')}"


class GoogleCalendar:
    def __init__(self, store: Store, google: GoogleWeb, *, fetcher: Fetcher = fetch, timezone_name: Callable[[], str | None] | None = None):
        self.store, self.google, self.fetcher = store, google, fetcher
        self.timezone_name = timezone_name or (lambda: store.profile().get("timezone"))
        self.marks = CalendarMarks(store)   # the version of each event Kelo itself wrote (calendar_marks.py)

    def mark(self, account: str, event_id: str, version: str, op: str, ev: dict[str, Any] | None = None) -> None:
        """Record what Kelo just wrote: the event id and the etag Google answered (never the event's content)."""
        if not event_id:
            return
        end = _event_times(ev, self.tz())[1] if ev else None
        self.marks.wrote("google", self._pick(account)["address"].lower(), event_id, version, op, end.timestamp() if end else 0.0)

    def tz(self) -> Any:
        return _zone(self.timezone_name())

    # ---- accounts
    def accounts(self) -> list[dict[str, Any]]:
        out = []
        for c in self.store.credentials():
            if (c["name"] == ITEM or c["name"].startswith(ITEM + "-")) and c["has_secret"] and c["placement"].get("type") == "google_oauth":
                full = self.store.credential(c["name"]) or {}
                try:
                    data = json.loads(full.get("secret") or "{}")
                except ValueError:
                    data = {}
                scopes = [s for s in data.get("scopes", []) if isinstance(s, str)]
                out.append({"name": c["name"], "address": str(data.get("u") or ""), "scopes": scopes,
                            "can_write": bool(WRITE_SCOPES & set(scopes)), "problem": c["last_result"] == "rejected"})
        return out

    def _item_for(self, address: str) -> str:
        names = {a["name"]: a["address"] for a in self.accounts()}
        for name, addr in names.items():
            if addr.lower() == address.lower():
                return name
        taken = {c["name"] for c in self.store.credentials()}
        if ITEM not in taken:
            return ITEM
        n = 2
        while f"{ITEM}-{n}" in taken:
            n += 1
        return f"{ITEM}-{n}"

    async def connect(self, address: str, tok: dict[str, Any]) -> dict[str, Any]:
        """A Google account signed in on Google's page. The calendar list is read once before anything is saved."""
        granted = [s for s in str(tok.get("scope") or "").split() if s]
        if not tok.get("access_token") or not tok.get("refresh_token") or not address:
            raise CalendarError(t("Google did not give calendar access. Please connect again and allow the calendar."))
        if granted and not READ_SCOPES & set(granted):
            raise CalendarError(t("The calendar box was not ticked on Google's page. Please connect again and allow the calendar."))
        r = await self._request("GET", f"{API}/users/me/calendarList?maxResults=1", str(tok["access_token"]))
        if r.status in (401, 403):
            raise CalendarError(self._refusal(r) + " " + t("Nothing was saved."))
        if r.status >= 400:
            raise CalendarError(t("Google Calendar did not answer properly (HTTP {status}). Nothing was saved.", status=r.status))
        name = self._item_for(address)
        label = f"Google Calendar · {address}"
        self.store.delete_credential(name)
        self.store.save_credential(name, label, [HOST], {"type": "google_oauth", "via": "oauth", "service": "calendar"}, "", kind="api")
        self.store.set_credential_secret(name, json.dumps({"u": address, "scopes": granted or list(CALENDAR_SCOPES), "oauth": {
            "access_token": str(tok["access_token"]), "refresh_token": str(tok["refresh_token"]),
            "expires_at": time.time() + float(tok.get("expires_in") or 3600)}}))
        self.store.set_credential_result(name, "ok", "calendar list read when it was added")
        self.store.add_vault_log(name, "saved", "Google Calendar, Google sign-in, checked")
        return {"name": name, "address": address, "label": label}

    @staticmethod
    def _refusal(r: Reply) -> str:
        try:
            err = json.loads(r.body).get("error") or {}
        except (ValueError, AttributeError):
            err = {}
        reason = " ".join(str(x.get("reason", "")) for x in (err.get("errors") or []) if isinstance(x, dict)) if isinstance(err, dict) else ""
        msg = str(err.get("message", "")) if isinstance(err, dict) else ""
        if "accessNotConfigured" in reason or "has not been used" in msg or "SERVICE_DISABLED" in json.dumps(err):
            return t("The Google Calendar API is not turned on in the operator's Google project yet.")
        if "insufficient" in (reason + msg).lower():
            return t("This Google account did not allow the calendar. Please connect again and allow the calendar.")
        return t("Google did not allow calendar access (HTTP {status}).", status=r.status)

    # ---- calls
    async def _request(self, method: str, url: str, access: str, body: dict[str, Any] | None = None) -> Reply:
        headers = {"Authorization": f"Bearer {access}", "Accept": "application/json"}
        if body is not None:
            headers["Content-Type"] = "application/json"
        try:
            return await within_time(self.fetcher(method, url, allowed_hosts=[HOST], headers=headers,
                                                  content=json.dumps(body).encode() if body is not None else None))
        except NetGuardError as e:
            raise CalendarError(f"could not reach Google Calendar: {e}") from None

    def _pick(self, account: str) -> dict[str, Any]:
        """The connected account the call means (its name, address, scopes); the same errors whichever tool asks."""
        mine = self.accounts()
        if not mine:
            raise CalendarError("no Google Calendar is connected. Ask the user to connect it with connect_service(service='google_calendar').")
        a = account.strip().lower()
        pick = next((x for x in mine if a and (x["name"] == a or x["address"].lower() == a)), None) if a else (mine[0] if len(mine) == 1 else None)
        if pick is None:
            raise CalendarError("say which Google account with account: " + ", ".join(x["address"] for x in mine))
        return pick

    def _open(self, account: str, tool: str) -> tuple[str, dict[str, Any]]:
        from .vault import use_credential
        pick = self._pick(account)
        cred = use_credential(self.store, pick["name"], tool=tool)
        return pick["name"], json.loads(cred["secret"])

    async def _fresh(self, name: str, data: dict[str, Any], force: bool = False) -> str:
        o = data["oauth"]
        if not force and time.time() < float(o.get("expires_at") or 0) - 60:
            return str(o["access_token"])
        try:
            tok = await within_time(self.google.refresh(str(o["refresh_token"])))
        except GoogleWebError as e:
            self.store.set_credential_result(name, "rejected", "Google did not renew the sign-in")
            raise CalendarError(f"Google did not renew the sign-in ({str(e)[:80]}); ask the user to connect Google Calendar again in the Connectors tab") from None
        if not tok.get("access_token"):
            self.store.set_credential_result(name, "rejected", "Google did not renew the sign-in")
            raise CalendarError("Google did not renew the sign-in; ask the user to connect Google Calendar again in the Connectors tab")
        o = {**o, "access_token": str(tok["access_token"]), "expires_at": time.time() + float(tok.get("expires_in") or 3600),
             **({"refresh_token": str(tok["refresh_token"])} if tok.get("refresh_token") else {})}
        scopes = str(tok.get("scope") or "").split() or data.get("scopes", [])
        self.store.set_credential_secret(name, json.dumps({**data, "scopes": scopes, "oauth": o}))
        data.update({"scopes": scopes, "oauth": o})
        return str(o["access_token"])

    async def call(self, account: str, tool: str, method: str, path: str, params: dict[str, Any] | None = None,
                   body: dict[str, Any] | None = None, *, write: bool = False) -> Any:
        name, data = self._open(account, tool)
        if write and not WRITE_SCOPES & set(data.get("scopes") or []):
            raise CalendarError("this Google account allowed reading the calendar only; ask the user to connect Google Calendar again "
                                "and allow changing events")
        url = API + path + ("?" + urlencode({k: v for k, v in (params or {}).items() if v not in (None, "")}) if params else "")
        r = await self._request(method, url, await self._fresh(name, data), body)
        if r.status == 401:   # revoked early or the clock is off: renew once
            r = await self._request(method, url, await self._fresh(name, data, force=True), body)
        if r.status in (204, 205) or (method == "DELETE" and r.status in (200, 410)):
            return {}
        if r.truncated:   # the answer passed the reader's byte limit: never read as an empty answer
            raise AnswerTooLarge("Google Calendar's answer was larger than Kelo reads at once; ask for a shorter span"
                                 + (" (check the event before trying a change again)" if method != "GET" else ""))
        try:
            answer = json.loads(r.body) if r.body else {}
        except ValueError:
            if method == "GET":   # a read never passes for an empty answer
                raise AnswerUnreadable("could not read Google's answer; the list may be incomplete") from None
            answer = {}
        if r.status >= 400:
            if r.status in (401, 403):
                raise CalendarError(self._refusal(r))
            msg = str((answer.get("error") or {}).get("message", "")) if isinstance(answer, dict) and isinstance(answer.get("error"), dict) else ""
            raise CalendarError(f"Google Calendar refused (HTTP {r.status}){': ' + msg if msg else ''}")
        self.store.set_credential_result(name, "ok", "")
        return answer

    async def calendars(self, account: str = "", tool: str = "gcal_calendars") -> list[dict[str, Any]]:
        """Every calendar of the list, page by page. A page token that comes back again ends the list as partial (PartialRead with
        the calendars before it); a page that fails after the first one does the same."""
        out: list[dict[str, Any]] = []
        page, sent = "", {""}
        async with account_time(ACCOUNT_TIMEOUT):   # a list whose token never ends is cut at the account's time, the calendars read are kept (review M4)
            while True:
                if out_of_time():
                    raise PartialRead(f"the calendar list did not answer within {int(ACCOUNT_TIMEOUT)} seconds, so the calendars after it are not listed",
                                      out)
                try:
                    r = await self.call(account, tool, "GET", "/users/me/calendarList", {"maxResults": CALENDAR_PAGE, "pageToken": page})
                except OutOfTime:   # the account's time is up while a page is in flight: the calendars read are kept
                    raise PartialRead(f"the calendar list did not answer within {int(ACCOUNT_TIMEOUT)} seconds, so the calendars after it are not listed",
                                      out) from None
                except CalendarError as e:
                    if not out:
                        raise
                    raise PartialRead(f"the calendar list could not be read in full ({e}); the calendars before it are read", out) from None
                out += [c for c in r.get("items", []) if isinstance(c, dict)]
                nxt = str(r.get("nextPageToken") or "")
                if not nxt:
                    return out
                if nxt in sent:
                    raise PartialRead("Google repeated a page token for the calendar list, so the calendars after it are not listed", out)
                sent.add(nxt)
                page = nxt

    async def events(self, account: str, start: datetime, end: datetime, query: Any = "", calendar: str = "",
                     tool: str = "gcal_events", *, limit: int | None = None, keep: Callable[[dict[str, Any]], bool] | None = None,
                     capped: list[str] | None = None) -> list[dict[str, Any]]:
        """See _events. The account's whole read (the list and every page) has one time limit: past it the events read are kept."""
        async with account_time(ACCOUNT_TIMEOUT):
            return await self._events(account, start, end, query, calendar, tool, limit=limit, keep=keep, capped=capped)

    async def _events(self, account: str, start: datetime, end: datetime, query: Any, calendar: str, tool: str, *, limit: int | None,
                      keep: Callable[[dict[str, Any]], bool] | None, capped: list[str] | None) -> list[dict[str, Any]]:
        """Events overlapping [start, end) of every selected calendar. Each calendar's pages are followed to the end, unless `limit` is
        given: then a calendar's pages stop once it has `limit` kept events (the first `limit` by start are what the caller needs; the
        calendar's name is appended to `capped`). `keep` (a row's predicate) or `query` (words) decides which events are kept. A repeated
        page token ends that calendar as partial; a calendar that fails stops there; both raise PartialRead with the events read."""
        tz = self.tz()
        terms = query_terms(query)
        if terms and keep is None:
            keep = lambda r: matches(terms, r["title"], r["location"], r["notes"], r["people"])  # noqa: E731
        address = self._pick(account)["address"]
        problems: list[str] = []
        try:   # the calendar list once, in every case: each calendar's access role says whose events these are (own data, see gcal_events)
            listed = await self.calendars(account, tool)
        except PartialRead as e:
            listed = e.events
            problems.append(str(e))
        except (CalendarError, NetGuardError):
            if not calendar:
                raise
            listed = []   # a given calendar still reads; its events are then all read as others' text
        roles = {str(c.get("id", "")): str(c.get("accessRole") or "") for c in listed}
        if calendar:
            cals = [{"id": calendar, "summary": calendar}]
        else:
            seen_ids: set[str] = set()
            cals = []
            for c in listed:
                if (c.get("primary") or c.get("selected", False)) and str(c.get("id", "")) not in seen_ids:
                    seen_ids.add(str(c.get("id", "")))
                    cals.append(c)
            cals = cals or [{"id": "primary", "summary": "primary"}]
        rows: list[dict[str, Any]] = []
        too_large: list[str] = []   # the titles of events too large to read (told below)
        unreadable: list[str] = []  # the calendars whose answer could not be read (told below)
        failed: list[tuple[str, CalendarError]] = []
        timed_out = False
        for c in cals:   # the account's time limit (see events): past it no more pages are asked, and the events read are kept
            if out_of_time():
                timed_out = True
                break
            name = str(c.get("summary") or c["id"])
            calendar_own = roles.get(str(c["id"]), "") == "owner"
            kept: list[dict[str, Any]] = []
            sent, token = {""}, ""
            path = f"/calendars/{quote(str(c['id']), safe='')}/events"
            base = {"timeMin": start.astimezone(timezone.utc).isoformat().replace("+00:00", "Z"),
                    "timeMax": end.astimezone(timezone.utc).isoformat().replace("+00:00", "Z"),
                    "singleEvents": "true", "orderBy": "startTime", "timeZone": getattr(tz, "key", "UTC")}
            try:
                while True:
                    if out_of_time():
                        timed_out = True
                        break
                    page, nxt = await self._event_page(account, tool, path, base, token, too_large)
                    for ev in page:
                        row = self._row(ev, c, calendar_own, address, tz)
                        if row is not None and (keep is None or keep(row)):
                            kept.append(row)
                    if not nxt:
                        break
                    if nxt in sent:
                        problems.append(f"{name}: Google repeated a page token, so the rest of this calendar is not read")
                        break
                    if limit is not None and len(kept) >= limit:
                        if capped is not None:
                            capped.append(name)
                        break
                    sent.add(nxt)
                    token = nxt
            except OutOfTime:   # the account's time is up while a request is in flight: the events read are kept, the rest is not asked
                timed_out = True
            except AnswerUnreadable:   # the events read before this answer are kept; the calendar is told as incomplete
                unreadable.append(name)
            except CalendarError as e:   # a refusal or a rate limit: the events read before it are kept, the calendar is told
                failed.append((name, e))
            rows += kept
        if timed_out:
            problems.append(f"the calendar did not answer within {int(ACCOUNT_TIMEOUT)} seconds; the events read before that are kept")
        if failed and not rows and len(failed) == len(cals):
            raise failed[0][1]   # nothing at all was read: that is an error, not a partial list
        problems += [f"{name}: the read stopped ({e}); the events read before that are kept" for name, e in failed]
        rows.sort(key=lambda x: x["start"] or datetime.max.replace(tzinfo=timezone.utc))
        if too_large:   # told by title; the other events are in `rows`
            problems.append(f"event too large to read: {'; '.join(too_large)}; the other events are read")
        if unreadable:
            problems.append(f"could not read Google's answer; the list may be incomplete ({'; '.join(unreadable)})")
        if problems:
            raise PartialRead("; ".join(problems), rows)
        return rows

    def _row(self, ev: Any, c: dict[str, Any], calendar_own: bool, address: str, tz: Any) -> dict[str, Any] | None:
        """One event of a calendar as a row (None: cancelled, or declined by the owner)."""
        if not isinstance(ev, dict) or ev.get("status") == "cancelled":
            return None
        me = next((a for a in ev.get("attendees") or [] if isinstance(a, dict) and a.get("self")), None)
        if me and me.get("responseStatus") == "declined":
            return None
        a, b, all_day = _event_times(ev, tz)
        own_zone = str((ev.get("start") or {}).get("timeZone") or "")   # the zone a timed event was written in (Events resource: start.timeZone)
        try:
            ZoneInfo(own_zone)
        except Exception:  # noqa: BLE001 - not a zone name: left out
            own_zone = ""
        people = " ".join(f"{x.get('displayName', '')} {x.get('email', '')}" for x in ev.get("attendees") or [] if isinstance(x, dict))
        return {"id": str(ev.get("id", "")), "calendar_id": str(c["id"]), "calendar": str(c.get("summaryOverride") or c.get("summary") or ""),
                "title": str(ev.get("summary") or t("(no title)")), "start": a, "end": b, "all_day": all_day,
                "location": str(ev.get("location") or ""), "attendees": len(ev.get("attendees") or []),
                "recurring": bool(ev.get("recurringEventId")), "series": str(ev.get("recurringEventId") or ""), "notes": str(ev.get("description") or ""),
                "people": people, "account": address,
                "own": calendar_own and _own_event(ev), "calendar_own": calendar_own, "version": str(ev.get("etag") or ""),
                **({"zone": own_zone} if own_zone and not all_day else {})}

    async def _event_page(self, account: str, tool: str, path: str, base: dict[str, Any], token: str,
                          too_large: list[str]) -> tuple[list[Any], str]:
        """One page of a calendar's events. An answer past the reader's byte limit is asked again for half as many events (from
        PAGE_EVENTS) until it fits; one event alone that does not fit is named (its title) and skipped, the list goes on after it."""
        n = PAGE_EVENTS
        while True:
            try:
                r = await self.call(account, tool, "GET", path, {**base, "maxResults": n, "pageToken": token})
            except AnswerTooLarge:
                if n > 1:
                    n //= 2   # the same page again, in half as many events
                    continue
                trimmed = await self.call(account, tool, "GET", path, {**base, "maxResults": 1, "pageToken": token, "fields": EVENT_NAMES})
                for it in trimmed.get("items") or []:
                    too_large.append(str(it.get("summary") or "(no title)") if isinstance(it, dict) else "(no title)")
                return [], str(trimmed.get("nextPageToken") or "")
            return (r.get("items", []) if isinstance(r.get("items"), list) else []), str(r.get("nextPageToken") or "")

    async def event(self, account: str, calendar: str, event_id: str, tool: str) -> dict[str, Any]:
        return await self.call(account, tool, "GET", f"/calendars/{quote(calendar or 'primary', safe='')}/events/{quote(event_id, safe='')}")

    async def upcoming(self, hours: float = 24) -> list[dict[str, Any]]:
        """Events in the next `hours` of every connected account, for the proactive pass: [{"id", "title", "start": unix, "where"}]."""
        now = datetime.now(timezone.utc)
        out = []
        for acct in self.accounts():   # every connected account (no cut)
            try:
                evs = await self.events(acct["name"], now, now + timedelta(hours=hours), tool="proactive")
            except PartialRead as e:   # the events read are kept; the pass runs on them
                evs = e.events
            for ev in evs:
                if ev["start"] is not None and not ev["all_day"]:
                    out.append({"id": f"gcal:{ev['id']}", "title": ev["title"], "start": ev["start"].timestamp(), "where": ev["location"]})
        return out


def _own_event(ev: dict[str, Any]) -> bool:
    """An event the owner made themself, on positive proof only: the owner is its organizer and its creator, and no other guest can
    change its words (guests who may edit it could write its title). An event without an organizer or creator is not proof."""
    organizer, creator = ev.get("organizer"), ev.get("creator")
    if not (isinstance(organizer, dict) and organizer.get("self") is True and isinstance(creator, dict) and creator.get("self") is True):
        return False
    if ev.get("guestsCanModify") and (ev.get("attendeesOmitted") or any(isinstance(a, dict) and a.get("self") is not True
                                                                      for a in ev.get("attendees") or [])):
        return False   # guests may edit it, and the guest list is missing or has other people on it
    return ev.get("eventType", "default") in OWN_EVENT_TYPES


# ---------------------------------------------------------------------------------------------------------------- the tools
def _event_body(args: dict[str, Any], tz: Any, *, partial: bool) -> dict[str, Any]:
    body: dict[str, Any] = {}
    if "title" in args or not partial:
        title = str(args.get("title") or "").strip()
        if not title and not partial:
            raise CalendarError("title is required")
        if title:
            body["summary"] = title[:300]
    for k, g in (("location", "location"), ("description", "description")):
        if k in args and args[k] is not None:
            body[g] = str(args[k])[:2000]
    if args.get("start") or not partial:
        start, date_only = parse_when(str(args.get("start", "")), tz)
        all_day = bool(args.get("all_day")) or date_only
        zone = getattr(tz, "key", "UTC")
        if all_day:
            if args.get("end"):
                end, _ = parse_when(str(args["end"]), tz)
                stop = end.date() + timedelta(days=1)   # the end date the user names is included; Google's end date is not
            else:
                stop = start.date() + timedelta(days=1)
            if stop <= start.date():
                raise CalendarError("the end is before the start")
            body["start"], body["end"] = {"date": start.date().isoformat()}, {"date": stop.isoformat()}
        else:
            end = parse_when(str(args["end"]), tz)[0] if args.get("end") else start + timedelta(minutes=int(args.get("minutes") or 60))
            if end <= start:
                raise CalendarError("the end is before the start")
            body["start"] = {"dateTime": start.isoformat(), "timeZone": zone}
            body["end"] = {"dateTime": end.isoformat(), "timeZone": zone}
    elif args.get("end"):
        raise CalendarError("give start together with end when moving an event")
    return body


def _span_of(body_or_event: dict[str, Any], tz: Any) -> str:
    a, b, all_day = _event_times(body_or_event, tz)
    return when_text(a, b, all_day)


def _gcal_line(r: dict[str, Any]) -> str:
    """One listed event: the owner's own events are the app's words; an event others wrote has its title, place and calendar marked as data."""
    title = r["title"] if r["own"] else data(r["title"])
    place = r["location"] if r["own"] or not r["location"] else data(r["location"])
    calendar = r["calendar"] if r["calendar_own"] else data(r["calendar"])
    extra = "".join([f" · at {place}" if r["location"] else "", f" · {r['attendees']} people" if r["attendees"] else "",
                     " · repeats" if r["recurring"] else ""])
    return (f"- {when_text(r['start'], r['end'], r['all_day'])} · {title}{extra} · {calendar} "
            f"(event_id: {r['id']}, calendar: {r['calendar_id']})")


def calendar_tools(cal: GoogleCalendar) -> list[Tool]:
    account = {"type": "string", "description": "which connected Google account, when there are several"}
    when = "YYYY-MM-DD or YYYY-MM-DDTHH:MM, the user's time zone"

    def err(e: Exception) -> str:
        return ToolError(f"error: {e}")

    async def gcal_calendars(args: dict[str, Any]) -> str:
        partial = ""
        try:
            rows = await cal.calendars(str(args.get("account", "")))
        except PartialRead as e:
            rows, partial = e.events, str(e)
        except (CalendarError, NetGuardError) as e:
            return err(e)
        if not rows:
            return "No calendars." + ("\nNot read in full: " + data(partial) if partial else "")
        lines = []
        for c in rows:
            name = str(c.get('summaryOverride') or c.get('summary') or '?')
            if c.get("accessRole") != "owner":   # a calendar someone else owns: its name is others' text
                name = data(name)
            lines.append(f"- {name} (calendar: {c.get('id')}"
                         f"{', primary' if c.get('primary') else ''}{', read-only' if c.get('accessRole') in ('reader', 'freeBusyReader') else ''})")
        if partial:
            lines.append("Not read in full: " + data(partial))
        text = "\n".join(lines)
        return text if marked(text) else Ours(text)

    async def gcal_events(args: dict[str, Any]) -> str:
        tz = cal.tz()
        terms = query_terms(args.get("query"))
        try:
            offset = int(args.get("offset") or 0)
        except (TypeError, ValueError):
            return ToolError("error: offset must be a whole number, the one the last answer gave for the next events")
        if offset < 0:
            return ToolError("error: offset must be a whole number, the one the last answer gave for the next events")
        partial = ""   # what could not be read in full (told under the list)
        capped: list[str] = []
        keep = (lambda r: matches(terms, r["title"], r["location"], r["notes"], r["people"])) if terms else None  # noqa: E731
        try:
            start = parse_when(str(args["start"]), tz)[0] if args.get("start") else datetime.now(tz)
            end = parse_when(str(args["end"]), tz, end_of_day=True)[0] if args.get("end") else start + timedelta(days=7)
            if end <= start:
                return ToolError("error: end is before start")
            # a search reads the span once, whole (the count of the span comes from that read); a plain list reads the pages for the shown part
            # (offset + SHOWN) and one more, to know whether more follow
            rows = await cal.events(str(args.get("account", "")), start, end, "", str(args.get("calendar") or ""),
                                    limit=None if terms else offset + SHOWN + 1, keep=None, capped=capped)
        except PartialRead as e:
            rows, partial = e.events, str(e)
        except (CalendarError, NetGuardError) as e:
            return err(e)
        spanned = len(rows)   # the events of the span without the search (when it was read whole)
        if terms:
            rows = [r for r in rows if keep(r)]
        zone = getattr(tz, "key", "UTC")
        span = f"between {start.strftime('%Y-%m-%d %H:%M')} and {end.strftime('%Y-%m-%d %H:%M')} ({zone})"
        told = ("\nNot read in full: " + data(partial)) if partial else ""
        if not rows:
            total = spanned if terms and not partial else None   # a search that kept nothing: the count of the span, from the same read
            return Ours((no_match_line(terms, span, total) if terms else f"No events {span}.") + told)
        if offset >= len(rows):
            return Ours(f"Events ({zone}), {len(rows)} in all; there is nothing from offset {offset} on.{told}")
        complete = not capped   # a calendar that stopped at its limit: the count is a least one
        shown = rows[offset:offset + SHOWN]
        event_lines = [_gcal_line(r) for r in shown]
        shown_n = max(1, fits(event_lines, "calendar", reserved=len(partial) + 300)) if event_lines else 0
        last = offset + shown_n
        more = f"; call again with offset={last} for more" if (last < len(rows) or not complete) else ""
        head = f"Events ({zone}), {'' if complete else 'at least '}{len(rows)} in all, showing {offset + 1}-{last}{more}:"
        text = "\n".join([head] + event_lines[:shown_n]) + told
        return text if marked(text) else Ours(text)

    async def gcal_create_event(args: dict[str, Any]) -> str:
        try:
            body = _event_body(args, cal.tz(), partial=False)
            ev = await cal.call(str(args.get("account", "")), "gcal_create_event", "POST",
                                f"/calendars/{quote(str(args.get('calendar') or 'primary'), safe='')}/events", None, body, write=True)
            cal.mark(str(args.get("account", "")), str(ev.get("id", "")), str(ev.get("etag") or ""), "add", ev)
        except (CalendarError, NetGuardError) as e:
            return err(e)
        return f"Added: {ev.get('summary', body.get('summary'))} · {_span_of(ev or body, cal.tz())} (event_id: {ev.get('id', '')})"

    async def gcal_update_event(args: dict[str, Any]) -> str:
        try:
            body = _event_body(args, cal.tz(), partial=True)
            if not body:
                return ToolError("error: nothing to change (give title, start/end, location or description)")
            ev = await cal.call(str(args.get("account", "")), "gcal_update_event", "PATCH",
                                f"/calendars/{quote(str(args.get('calendar') or 'primary'), safe='')}/events/{quote(str(args.get('event_id', '')), safe='')}",
                                None, body, write=True)
            cal.mark(str(args.get("account", "")), str(args["event_id"]), str(ev.get("etag") or ""), "change", ev)
        except (CalendarError, NetGuardError) as e:
            return err(e)
        return f"Changed: {ev.get('summary', '')} · {_span_of(ev, cal.tz())}"

    async def gcal_delete_event(args: dict[str, Any]) -> str:
        try:
            await cal.call(str(args.get("account", "")), "gcal_delete_event", "DELETE",
                           f"/calendars/{quote(str(args.get('calendar') or 'primary'), safe='')}/events/{quote(str(args.get('event_id', '')), safe='')}",
                           write=True)
            cal.mark(str(args.get("account", "")), str(args.get("event_id", "")), "", "delete")
        except (CalendarError, NetGuardError) as e:
            return err(e)
        return "Deleted."

    # ---- the approval card's line: what will change, in words (never the raw arguments)
    async def describe_create(args: dict[str, Any]) -> str:
        tz = cal.tz()
        body = _event_body(args, tz, partial=False)
        line = t("Add to Google Calendar: {title} · {when}", title=body.get("summary", ""), when=_span_of(body, tz))
        return line + (" · " + t("Place: {place}", place=body["location"]) if body.get("location") else "")

    async def _current(args: dict[str, Any], tool: str) -> tuple[str, str]:
        tz = cal.tz()
        try:
            ev = await cal.event(str(args.get("account", "")), str(args.get("calendar") or "primary"), str(args.get("event_id", "")), tool)
            return str(ev.get("summary") or t("(no title)")), _span_of(ev, tz)
        except (CalendarError, NetGuardError):
            return t("an event"), ""

    async def describe_update(args: dict[str, Any]) -> str:
        tz = cal.tz()
        title, span = await _current(args, "gcal_update_event")
        body = _event_body(args, tz, partial=True)
        changes = []
        if body.get("summary"):
            changes.append(t("title: {title}", title=body["summary"]))
        if body.get("start"):
            changes.append(t("time: {when}", when=_span_of(body, tz)))
        if "location" in body:
            changes.append(t("place: {place}", place=body["location"] or "-"))
        if "description" in body:
            changes.append(t("note changed"))
        head = t("Change in Google Calendar: {title}", title=title) + (f" ({span})" if span else "")
        return head + (" → " + ", ".join(changes) if changes else "")

    async def describe_delete(args: dict[str, Any]) -> str:
        title, span = await _current(args, "gcal_delete_event")
        return t("Delete from Google Calendar: {title}", title=title) + (f" ({span})" if span else "")

    def check_body(partial: bool) -> Callable[[dict[str, Any]], str | None]:
        def validate(args: dict[str, Any]) -> str | None:
            if partial and not str(args.get("event_id") or "").strip():
                return "event_id is required (from gcal_events)"
            try:
                _event_body(args, cal.tz(), partial=partial)
            except CalendarError as e:
                return str(e)
            return None
        return validate

    def need_id(args: dict[str, Any]) -> str | None:
        return None if str(args.get("event_id") or "").strip() else "event_id is required (from gcal_events)"

    fields = {"title": {"type": "string"}, "start": {"type": "string", "description": when},
              "end": {"type": "string", "description": when + "; all-day: the last day, included"},
              "all_day": {"type": "boolean"}, "location": {"type": "string"},
              "description": {"type": "string", "description": "notes, only when the user asked for them"},
              "calendar": {"type": "string", "description": "calendar id (default: primary)"}, "account": account}
    target = {"event_id": {"type": "string", "description": "from gcal_events"},
              "calendar": {"type": "string", "description": "the event's calendar id from gcal_events"}, "account": account}
    return [
        Tool("gcal_calendars", "List the calendars of the user's Google Calendar (ids, primary, read-only).",
             {"type": "object", "properties": {"account": account}}, gcal_calendars, read_only=True, untrusted=True, source="calendar", trail="calendar"),
        Tool("gcal_events", "List or search events in the user's Google Calendar only (default: the next 7 days), each occurrence of a "
             "repeating event apart, with the ids needed to change one. For what is on across all calendars use calendar_events.",
             {"type": "object", "properties": {"start": {"type": "string", "description": when}, "end": {"type": "string", "description": when},
                                               "offset": {"type": "integer", "minimum": 0,
                                                          "description": "the offset the last answer gave, to read the next events (default 0)"},
                                               "query": {"type": "array", "items": {"type": "string"},
                                                         "description": "words to look for; an event whose title, place, notes or guests contain "
                                                                        "any one of them is shown (any case)"},
                                               "calendar": {"type": "string", "description": "only this calendar id"},
                                               "account": account}},
             gcal_events, read_only=True, untrusted=True, source="calendar", trail="calendar", fetches=True),
        Tool("gcal_create_event", "Add an event to the user's Google Calendar. When the user asked for it in the chat it runs at once; otherwise "
             "the user approves it on a card. A date-only start is all-day; a timed event without end lasts an hour. For several changes of "
             "one request, call them together in one step: the user then sees one card.",
             {"type": "object", "properties": fields, "required": ["title", "start"]},
             gcal_create_event, requires_approval=True, describe=describe_create, validate=check_body(False),
             auto_approve=lambda a: owner_request(), shares_card=True),
        Tool("gcal_update_event", "Change an event in the user's Google Calendar, giving only what changes. When the user asked for it in the "
             "chat it runs at once; otherwise the user approves it on a card. For several changes of one request, call them together in one step.",
             {"type": "object", "properties": {**fields, **target}, "required": ["event_id"]},
             gcal_update_event, requires_approval=True, describe=describe_update, validate=check_body(True),
             auto_approve=lambda a: owner_request(), shares_card=True),
        Tool("gcal_delete_event", "Delete an event (one occurrence of a repeating one) from the user's Google Calendar. When the user asked for it "
             "in the chat it runs at once; otherwise the user approves it on a card. For several deletions of one request, call them together in one step.",
             {"type": "object", "properties": target, "required": ["event_id"]},
             gcal_delete_event, requires_approval=True, describe=describe_delete, validate=need_id,
             auto_approve=lambda a: owner_request(), shares_card=True),
    ]
