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
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import urlencode

from .mcp_oauth import open_token
from .microsoft_accounts import FIRST_ITEM, HOST, MicrosoftAccounts, fill_identity
from .netguard import NetGuardError, fetch
from .store import Store
from .vault import VaultError, use_credential

log = logging.getLogger(__name__)

ITEM = FIRST_ITEM   # the first account's vault item (the event ids of the first account keep their old form, see events_from)
MAX_EVENTS = 50
PAGE_EVENTS = 250     # per page when a long span is searched (calendar_events with query)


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
                      pages: int = 1) -> list[dict[str, Any]]:
        """Events of the account `item` overlapping [start, end) (all-day ones only with `all_day`), in the shape of upcoming() plus "end"
        and "all_day"; `pages` > 1 follows Graph's next pages (a long search span), PAGE_EVENTS each."""
        if MicrosoftAccounts(self.store).find(item) is None:
            return []
        query = urlencode({
            "startDateTime": start.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "endDateTime": end.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "$select": "id,subject,start,end,location,isAllDay,isCancelled,bodyPreview",
            "$orderby": "start/dateTime",
            "$top": str(MAX_EVENTS if pages <= 1 else PAGE_EVENTS),
        })
        url = f"https://{HOST}/v1.0/me/calendarView?{query}"
        rows: list[Any] = []
        for _ in range(max(1, pages)):
            try:
                cred = await open_token(self.store, use_credential(self.store, item, tool=tool, kind="api", detail="calendar events"), self.fetcher)
                reply = await self.fetcher("GET", url, allowed_hosts=[HOST],
                                           headers={"Authorization": f"Bearer {cred['secret']}", "Prefer": 'outlook.timezone="UTC"',
                                                    "Accept": "application/json"})
                if reply.status == 200 and not MicrosoftAccounts(self.store).identity(item).get("id"):
                    await fill_identity(self.store, item, self.fetcher, cred["secret"])   # connected before ids were kept: asked once
            except (VaultError, NetGuardError) as e:
                raise MicrosoftCalendarError(str(e)) from None
            if reply.status != 200:
                raise MicrosoftCalendarError(f"Outlook calendar answered HTTP {reply.status}")
            try:
                answer = json.loads(reply.body)
            except ValueError:
                break
            rows += answer.get("value", []) if isinstance(answer.get("value"), list) else []
            nxt = str(answer.get("@odata.nextLink") or "")
            if not nxt.startswith(f"https://{HOST}/"):
                break
            url = nxt
        return events_from(rows, all_day=all_day, item=item)


def events_from(rows: list[dict[str, Any]], *, all_day: bool = False, item: str = FIRST_ITEM) -> list[dict[str, Any]]:
    """Graph rows as [{"id", "title", "start", "end"?, "where", "all_day", "day"? (an all-day event's date)}]. The id is "outlook:<id>" for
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
        place = (r.get("location") or {}).get("displayName") or ""
        eid = f"outlook:{r.get('id', '')}" if item == FIRST_ITEM else f"outlook:{item}:{r.get('id', '')}"
        out.append({"id": eid, "title": str(r.get("subject") or "")[:200], "start": when.timestamp(), "where": str(place)[:200],
                    "all_day": bool(r.get("isAllDay")), "notes": str(r.get("bodyPreview") or "")[:500],
                    **({"end": stop.timestamp()} if stop and stop >= when else {}),
                    **({"day": start[:10]} if r.get("isAllDay") else {})})
    return out
