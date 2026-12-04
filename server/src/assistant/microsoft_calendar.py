"""Outlook calendar events for the proactive pass and the morning briefing (Microsoft Graph, the same sign-in as the Outlook connector).

Reads `GET /v1.0/me/calendarView` for a window with the connection the owner made in the Connectors tab: one calendar per connected
Microsoft account (vault item "microsoft-api" for the first, "microsoft-api-2" and so on: microsoft_accounts.py), each read with its own
access token, renewed first when it has run out. Read only; the Graph scopes of the connection decide whether it works ("Mail,
calendar and contacts" and "Read only" both include calendar reads). Events come back in the same shape as GoogleCalendar.upcoming:
[{"id", "title", "start": unix, "where"}], all-day events left out.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from datetime import date, datetime, timedelta, timezone
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from .calendars import ACCOUNT_TIMEOUT, OutOfTime, PartialRead, account_time, out_of_time, within_time
from .mcp_oauth import open_token
from .microsoft_accounts import FIRST_ITEM, HOST, MicrosoftAccounts, fill_identity
from .netguard import NetGuardError, Reply, fetch
from .store import Store
from .vault import VaultError, use_credential

log = logging.getLogger(__name__)

ITEM = FIRST_ITEM   # the first account's vault item (the event ids of the first account keep their old form, see events_from)
PAGE_EVENTS = 250     # source: bookkeeping page size; every @odata.nextLink is followed to the end


SELECT_FIELDS = "id,subject,start,end,location,isAllDay,isCancelled,isOrganizer,seriesMasterId,body"   # seriesMasterId: an occurrence's series


class MicrosoftCalendarError(Exception):
    """The Outlook calendar could not be read (not connected, signed out, refused). The message is safe to show."""


class MicrosoftCalendar:
    def __init__(self, store: Store, *, fetcher: Callable[..., Any] = fetch):
        self.store, self.fetcher = store, fetcher

    def connected(self) -> bool:
        return bool(MicrosoftAccounts(self.store).all())

    def accounts(self) -> list[dict[str, str]]:
        """The connected Outlook accounts: [{"item", "address"}], the first first."""
        return [{"item": a.item, "address": a.address} for a in MicrosoftAccounts(self.store).all()]

    async def upcoming(self, hours: float = 24, *, item: str) -> list[dict[str, Any]]:
        now = datetime.now(timezone.utc)
        return await self.between(now, now + timedelta(hours=hours), item=item)

    async def between(self, start: datetime, end: datetime, *, item: str, all_day: bool = False, tool: str = "proactive",
                       limit: int | None = None, keep: Callable[[dict[str, Any]], bool] | None = None,
                       capped: list[str] | None = None) -> list[dict[str, Any]]:
        """Events of the account `item` overlapping [start, end) (all-day ones only with `all_day`), in the shape of upcoming() plus "end"
        and "all_day". Every page is followed (Graph's @odata.nextLink) unless `limit` is given: the pages stop once `limit` events are
        kept (`keep` decides which: a predicate on the event's title, where and notes); `capped` gets the item when they stopped so.
        A next link to another address is not followed, and a repeated one ends the list: both are partial (PartialRead)."""
        if MicrosoftAccounts(self.store).find(item) is None:
            return []
        query = urlencode({
            "startDateTime": start.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "endDateTime": end.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "$select": SELECT_FIELDS,
            "$orderby": "start/dateTime",
            "$top": str(PAGE_EVENTS),
        })
        base = f"https://{HOST}/v1.0/me/calendarView?{query}"
        rows: list[Any] = []
        too_large: list[str] = []
        problems: list[str] = []
        seen = {base}
        url: str | None = base
        pages = 0
        async with account_time(ACCOUNT_TIMEOUT):   # the account's whole read has the time limit: past it the events read are kept (a list whose link never ends)
            while url:
                if out_of_time():
                    problems.append(f"the list did not answer within {int(ACCOUNT_TIMEOUT)} seconds; the events read before that are kept")
                    break
                try:
                    answer = await self._fitting_page(item, tool, url, all_day, rows, too_large)
                except MicrosoftCalendarError as e:   # a page refused after others were read: those are kept and the list says so
                    if pages == 0:
                        raise
                    problems.append(f"the list may be incomplete: {e}; the events read before that are kept")
                    break
                except OutOfTime:   # the time is up while a page is in flight: the events read before it are kept
                    problems.append(f"the list did not answer within {int(ACCOUNT_TIMEOUT)} seconds; the events read before that are kept")
                    break
                pages += 1
                rows += answer.get("value", []) if isinstance(answer.get("value"), list) else []
                nxt = str(answer.get("@odata.nextLink") or "")
                if not nxt:
                    break
                if limit is not None and sum(1 for e in events_from(rows, all_day=all_day, item=item) if keep is None or keep(e)) >= limit:
                    if capped is not None:
                        capped.append(item)
                    break
                if not nxt.startswith(f"https://{HOST}/"):   # not this host: not followed (the token stays with Graph)
                    problems.append("the list may be incomplete: the next page is on another address, which Kelo does not follow")
                    break
                if nxt in seen:
                    problems.append("the list may be incomplete: Outlook repeated a page link, so the rest of the list is not read")
                    break
                seen.add(nxt)
                url = nxt
        events = events_from(rows, all_day=all_day, item=item)
        if keep is not None:
            events = [e for e in events if keep(e)]
        if too_large:   # told by title; every other event of the list is in `events`
            problems.append(f"event too large to read: {'; '.join(too_large)}; the other events are read")
        if problems:
            raise PartialRead("; ".join(problems), events)
        return events

    async def _get(self, item: str, tool: str, url: str) -> Reply:
        try:
            cred = await within_time(open_token(self.store, use_credential(self.store, item, tool=tool, kind="api", detail="calendar events"),
                                                self.fetcher))
            reply = await within_time(self.fetcher("GET", url, allowed_hosts=[HOST],   # body as text: the event's own text, whole (Graph's Prefer header)
                                                   headers={"Authorization": f"Bearer {cred['secret']}",
                                                            "Prefer": 'outlook.timezone="UTC", outlook.body-content-type="text"',
                                                            "Accept": "application/json"}))
            if reply.status == 200 and not MicrosoftAccounts(self.store).identity(item).get("id"):
                await within_time(fill_identity(self.store, item, self.fetcher, cred["secret"]))   # connected before ids were kept: asked once
        except (VaultError, NetGuardError) as e:
            raise MicrosoftCalendarError(str(e)) from None
        return reply

    async def _fitting_page(self, item: str, tool: str, url: str, all_day: bool, rows: list[Any], too_large: list[str]) -> dict[str, Any]:
        """One page of the list. An answer past the reader's byte limit is asked again for half as many events (from PAGE_EVENTS) until
        it fits; one event alone that does not fit is skipped and named (see _skip_one)."""
        n = PAGE_EVENTS
        while True:
            reply = await self._get(item, tool, _with_top(url, n))
            if not reply.truncated:
                break
            if n > 1:
                n //= 2   # the same page again, in half as many events
                continue
            return await self._skip_one(item, tool, url, all_day, rows, too_large)
        if reply.status == 429:
            raise MicrosoftCalendarError(f"Outlook asked Kelo to wait before the next page (HTTP {reply.status})")
        if reply.status != 200:
            raise MicrosoftCalendarError(f"Outlook calendar answered HTTP {reply.status}")
        try:
            answer = json.loads(reply.body)
        except ValueError:
            answer = None
        if not isinstance(answer, dict):   # a page Kelo cannot read: the events before it are kept and the list says it may be short
            raise PartialRead("the list may be incomplete: a later page of the Outlook calendar could not be read",
                              events_from(rows, all_day=all_day, item=item))
        return answer

    async def _skip_one(self, item: str, tool: str, url: str, all_day: bool, rows: list[Any], too_large: list[str]) -> dict[str, Any]:
        """One event alone is too large to read: its title is asked for without its body, and the list goes on after it."""
        reply = await self._get(item, tool, _without_body(_with_top(url, 1)))
        try:
            answer = json.loads(reply.body) if reply.status == 200 and not reply.truncated else None
        except ValueError:
            answer = None
        if not isinstance(answer, dict):
            raise PartialRead("the list may be incomplete: an event too large to read could not be named",
                              events_from(rows, all_day=all_day, item=item))
        value = answer.get("value") if isinstance(answer.get("value"), list) else []
        first = value[0] if value and isinstance(value[0], dict) else {}
        too_large.append(str(first.get("subject") or "(no title)"))
        return {"@odata.nextLink": answer.get("@odata.nextLink")}


def _with_top(url: str, n: int) -> str:
    """The same page address asking for `n` events."""
    parts = urlsplit(url)
    query = [(k, str(n) if k == "$top" else v) for k, v in parse_qsl(parts.query, keep_blank_values=True)]
    if not any(k == "$top" for k, _ in query):
        query.append(("$top", str(n)))
    return urlunsplit(parts._replace(query=urlencode(query)))


def _without_body(url: str) -> str:
    """The same page address with the body left out of what is asked for."""
    parts = urlsplit(url)
    query = [(k, ",".join(x for x in v.split(",") if x != "body") if k == "$select" else v) for k, v in parse_qsl(parts.query, keep_blank_values=True)]
    return urlunsplit(parts._replace(query=urlencode(query)))


_ALL_DAY_TIME_LOGGED: set[str] = set()   # calendars already named in the log for an all-day event that does not start at midnight


def _note_all_day_time(when: datetime, item: str) -> None:
    """OPEN (brief 13): an all-day event is read as the date of its start. If Graph's time part is not midnight (a zone converted to UTC),
    that date may be one day off; nothing is guessed, but the first such read says so once, naming the calendar and never a title."""
    if (when.hour or when.minute or when.second) and item not in _ALL_DAY_TIME_LOGGED:
        _ALL_DAY_TIME_LOGGED.add(item)
        log.info("outlook: an all-day event of calendar %s starts at %s, not at midnight; its day is read as the date written (may be a day off)",
                 item, when.strftime("%H:%M"))


def _last_day(start: str, end: str) -> dict[str, str]:
    """An all-day event's own last date: the day before its (exclusive) end date, or its first day. Left out when a date cannot be read."""
    try:
        first, stop = date.fromisoformat(start[:10]), date.fromisoformat(end[:10])
    except ValueError:
        return {}
    return {"last_day": (stop - timedelta(days=1) if stop > first else first).isoformat()}


def events_from(rows: list[dict[str, Any]], *, all_day: bool = False, item: str = FIRST_ITEM) -> list[dict[str, Any]]:
    """Graph rows as [{"id", "title", "start", "end"?, "where", "all_day", "day"? and "last_day"? (an all-day event's own first and last date)}]. The id is "outlook:<id>" for
    the first account (the situation calendar keeps its snapshots under that id, situation.py) and "outlook:<item>:<id>" for the others,
    so one event id never names two accounts' events."""
    out: list[dict[str, Any]] = []
    for r in rows:
        if r.get("isCancelled") or (r.get("isAllDay") and not all_day):
            continue
        start = str((r.get("start") or {}).get("dateTime") or "")
        try:
            when = datetime.fromisoformat(start.split(".")[0]).replace(tzinfo=timezone.utc)   # asked for UTC (Prefer header)
        except ValueError:
            continue
        try:
            stop = datetime.fromisoformat(str((r.get("end") or {}).get("dateTime") or "").split(".")[0]).replace(tzinfo=timezone.utc)
        except ValueError:
            stop = None
        if r.get("isAllDay"):
            _note_all_day_time(when, item)
        place = (r.get("location") or {}).get("displayName") or ""
        eid = f"outlook:{r.get('id', '')}" if item == FIRST_ITEM else f"outlook:{item}:{r.get('id', '')}"
        body = r.get("body") if isinstance(r.get("body"), dict) else {}
        out.append({"id": eid, "title": str(r.get("subject") or ""), "start": when.timestamp(), "where": str(place),
                    "all_day": bool(r.get("isAllDay")), "notes": str(body.get("content") or r.get("bodyPreview") or ""),
                    "own": r.get("isOrganizer") is True,   # Graph: the owner organized it (positive proof; an invitation says False)
                    **({"end": stop.timestamp()} if stop and stop >= when else {}),
                    **({"series": f"outlook:s:{r['seriesMasterId']}" if item == FIRST_ITEM else f"outlook:{item}:s:{r['seriesMasterId']}"}
                       if r.get("seriesMasterId") else {}),
                    **({"day": start[:10], **_last_day(start, str((r.get("end") or {}).get("dateTime") or ""))} if r.get("isAllDay") else {})})
    return out
