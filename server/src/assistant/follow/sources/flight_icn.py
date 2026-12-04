"""Incheon airport passenger flight status source using data.go.kr."""

from __future__ import annotations

import json
import time
from collections.abc import Awaitable, Callable
from datetime import date, datetime, timedelta, timezone
from typing import Any, ClassVar

from ...keyring_client import PLACEHOLDER
from ...netguard import Reply, fetch
from ..checks import Reading, Source

CANCELLED_REMARK = "결항"   # the value this API documents in its remark field for a cancelled flight (its own enumeration)
BOARD_ZONE = timezone(timedelta(hours=9))   # the API's documented local clock: its times are local, +09:00 with no daylight saving
ICN_HOST = "apis.data.go.kr"
DEPARTURES_URL = f"https://{ICN_HOST}/B551177/StatusOfPassengerFlightsDfl/getPassengerDeparturesDfl"
ARRIVALS_URL = f"https://{ICN_HOST}/B551177/StatusOfPassengerFlightsDfl/getPassengerArrivalsDfl"


class IncheonFlights(Source):
    kind: ClassVar[str] = "flight_status"

    def __init__(self, key: str | None = None,
                 key_fn: Callable[[], str | None] | None = None,
                 store: Any = None,
                 fetcher: Callable[..., Awaitable[Reply]] = fetch,
                 clock: Callable[[], float] = time.time) -> None:
        self._explicit_key = key
        self.key_fn = key_fn
        self.store = store
        self.fetcher = fetcher
        self.clock = clock

    def _key(self) -> str | None:
        if self._explicit_key:
            return self._explicit_key
        if self.key_fn:
            k = self.key_fn()
            if k:
                return k
        if self.store is not None:
            if hasattr(self.store, "credential"):
                c = self.store.credential("data_go_kr")
                if c and c.get("secret") and c["secret"] != PLACEHOLDER:
                    return str(c["secret"])
            if hasattr(self.store, "key"):
                k = self.store.key("data_go_kr")
                if k:
                    return str(k)
        return None

    def available(self) -> bool:
        return bool(self._key())

    def covers(self, refs: dict[str, str]) -> bool:
        if not refs.get("flight"):
            return False
        airport = str(refs.get("airport") or refs.get("origin") or "").strip().upper()
        if airport and airport not in ("ICN", "RKSI"):   # IATA and ICAO codes
            return False
        return True

    async def read(self, refs: dict[str, str]) -> Reading:
        key = self._key()
        if not key:
            return Reading(fields={}, at=self.clock(), ok=False, detail="data.go.kr key not available")

        flight_id = str(refs.get("flight") or "").strip().upper()
        if not flight_id:
            return Reading(fields={}, at=self.clock(), ok=False, detail="no flight identifier in refs")

        url = f"{DEPARTURES_URL}?serviceKey={key}&flight_id={flight_id}&type=json"
        try:
            r = await self.fetcher("GET", url, allowed_hosts=[ICN_HOST], headers={"Accept": "application/json"})
            if r.status != 200:
                return Reading(fields={}, at=self.clock(), ok=False, detail=f"HTTP {r.status} from data.go.kr")
            data = json.loads(r.body)
            fields = self._parse_flight_data(data, flight_id, str(refs.get("date") or ""))
            if fields is None:
                return Reading(fields={}, at=self.clock(), ok=False, detail=f"Flight {flight_id} not found in response")
            return Reading(fields=fields, at=self.clock(), ok=True)
        except Exception as e:
            return Reading(fields={}, at=self.clock(), ok=False, detail=str(e))

    def _parse_flight_data(self, data: Any, flight_id: str, day: str = "") -> dict[str, Any] | None:
        if isinstance(data, list):
            items = data
        elif isinstance(data, dict):
            # Navigate standard data.go.kr JSON structure
            response = data.get("response") or data
            body = response.get("body") if isinstance(response, dict) else data
            items_obj = body.get("items") if isinstance(body, dict) else None
            if isinstance(items_obj, dict):
                items = items_obj.get("item") or []
                if isinstance(items, dict):
                    items = [items]
            elif isinstance(items_obj, list):
                items = items_obj
            elif "flights" in data:
                items = data["flights"]
            else:
                items = [data]
        else:
            return None

        for item in items:
            if not isinstance(item, dict):
                continue
            item_id = str(item.get("flightId") or item.get("flight_id") or item.get("flight") or item.get("ident") or "").upper()
            if not item_id or item_id == flight_id:
                gate = item.get("gatenumber") or item.get("gateNumber") or item.get("gate") or ""
                terminal = item.get("terminalid") or item.get("terminalId") or item.get("terminal") or ""
                dep_time = item.get("estimatedDateTime") or item.get("scheduleDateTime") or item.get("departure_time") or ""
                status = item.get("remark") or item.get("status") or ""
                scheduled = board_time(item.get("scheduleDateTime"), day)
                estimated = board_time(item.get("estimatedDateTime"), day, near=scheduled)
                fields = {
                    "gate": str(gate),
                    "terminal": str(terminal),
                    "departure_time": str(dep_time),   # the display value the apps show
                    "status": str(status),
                    "cancelled": str(status) == CANCELLED_REMARK,
                    "cancel_confirmed": str(status) == CANCELLED_REMARK,   # the airport's own remark is an airport source (CONNECTOR.md:34)
                }
                if scheduled is not None:
                    fields["scheduled_departure"] = scheduled
                if estimated is not None:
                    fields["estimated_departure"] = estimated
                return fields
        return None


def board_time(raw: Any, day: str, near: str | None = None) -> str | None:
    """The board's own time as an aware ISO 8601 time in BOARD_ZONE. "HHMM" takes the day of the booking (`day`, YYYY-MM-DD); "YYYYMMDDHHMM"
    carries its own day. With `near` (the scheduled time), an HHMM estimate lands on the day before, the same or the day after, whichever is
    nearest to it (a delay past midnight). Any other shape, or an empty value, gives None."""
    s = str(raw or "").strip()
    try:
        if len(s) == 4 and s.isdigit():
            base = date.fromisoformat(day) if day else None
            if near is not None:
                anchor = datetime.fromisoformat(near)
                base = anchor.date()
            if base is None:
                return None
            hh, mm = int(s[:2]), int(s[2:])
            candidates = [datetime(d.year, d.month, d.day, hh, mm, tzinfo=BOARD_ZONE)
                          for d in (base - timedelta(days=1), base, base + timedelta(days=1))]
            if near is not None:
                ref = datetime.fromisoformat(near)
                return min(candidates, key=lambda c: abs((c - ref).total_seconds())).isoformat()
            return candidates[1].isoformat()
        if len(s) == 12 and s.isdigit():
            return datetime.strptime(s, "%Y%m%d%H%M").replace(tzinfo=BOARD_ZONE).isoformat()
    except ValueError:
        return None
    return None
