"""Events ahead that the main model judged to need the assistant's care. Shape (how many local days an event covers, whether it is all
day, an airport-like code in its title) is never a decision here: it only picks the events shown to the judge and is handed to it as
facts and cues (event_kinds.py). Nothing is followed or announced without that judgement, and nothing is dropped by shape.

The proactive pass (proactive.py) reads the chosen calendars AHEAD_DAYS ahead at its usual pace and mentions each judged event once at
each lead time the owner set (proactive setting "ahead_days", default 7 days before and the day before); only then does the model write
the message. The morning briefing (briefing.py) adds a short "coming up" line for the judged events this week.

kind(ev, tz, model) -> "flight" | "stay" | "trip" | "appointment" | "other" | None. `model` is the judge's answer
(event_kinds.EventKinds.classify): event_key -> its kind when it needs care, "" when it needs nothing. No answer for the event (no model,
a failure, not asked yet) is None: it is followed and announced by no one, and is asked again at the next look.
"""

from __future__ import annotations

import re
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .calendars import merged_own

AHEAD_DAYS = 14          # how far ahead the proactive pass looks for big events
WEEK_DAYS = 7            # the briefing's "coming up": big events in the next this many days (today's are in its event list)

# An airport pair is a code pattern (IATA: three capitals, a separator, three capitals), not a word of a language. It is a cue for the
# judge, never a decision.
AIRPORT_PAIR = re.compile(r"\b[A-Z]{3}\s*(?:-|–|—|→|->|>|/)\s*[A-Z]{3}\b")
def event_zone(ev: dict[str, Any], tz: ZoneInfo) -> ZoneInfo:
    """The zone a timed event's days are counted in: its own `zone` when the source gave a valid IANA name, else `tz` (the owner's)."""
    name = ev.get("zone")
    if ev.get("all_day") or not name:
        return tz
    try:
        return ZoneInfo(str(name))
    except (ZoneInfoNotFoundError, ValueError):
        return tz


def _own_date(ev: dict[str, Any], key: str) -> date | None:
    try:
        return date.fromisoformat(str(ev[key])[:10]) if ev.get(key) else None
    except ValueError:
        return None


def first_day(ev: dict[str, Any], tz: ZoneInfo) -> date:
    """The date the event starts on. An all-day event's is the date the source wrote (no zone is involved)."""
    if ev.get("all_day"):
        own = _own_date(ev, "day")
        if own is not None:
            return own
    return datetime.fromtimestamp(float(ev.get("start") or 0), event_zone(ev, tz)).date()


def last_day(ev: dict[str, Any], tz: ZoneInfo) -> date:
    """The date the event ends on (an all-day event's end is the start of the day after: that day is not part of it). An all-day event
    carries its own last date; without one its length is counted in whole days: each is 24 hours give or take a daylight-saving hour of
    its zone, so rounding recovers the count with no zone (86400 is the length of a day, not a threshold)."""
    a = first_day(ev, tz)
    end = float(ev.get("end") or 0)
    start = float(ev.get("start") or 0)
    if ev.get("all_day") and _own_date(ev, "day") is not None:
        own = _own_date(ev, "last_day")
        if own is not None:
            return max(a, own)
        n = max(1, round((end - start) / 86400)) if end > start else 1
        return a + timedelta(days=n - 1)
    if end <= start:
        return a
    b = datetime.fromtimestamp(end - 1, event_zone(ev, tz)).date()
    return max(a, b)


def days(ev: dict[str, Any], tz: ZoneInfo) -> int:
    """How many dates the event covers (a fact handed to the judge)."""
    return (last_day(ev, tz) - first_day(ev, tz)).days + 1


def event_key(ev: dict[str, Any]) -> str:
    """One calendar event as the classifier caches it: its id (else title and start) and its updated time, so an edited event is judged again."""
    ident = str(ev.get("id") or f"{ev.get('title') or ''}:{int(float(ev.get('start') or 0))}")
    return f"{ident}|{ev.get('updated') or ''}"


JUDGED_KINDS = ("flight", "stay", "trip", "appointment", "other")   # the labels the judge may give an event it says needs care


def in_window(ev: dict[str, Any], now: float, tz: ZoneInfo, days: int, from_today: bool) -> bool:
    """Whether the event's first day is within `days` local days after today. `from_today` (the send pass's lead times, owner's
    11-27 rule) also takes today's events, while they have not started: a lead notice the day of a flight is still due."""
    today = datetime.fromtimestamp(now, tz).date()
    left = (first_day(ev, tz) - today).days
    if from_today and left == 0:
        return float(ev.get("start") or 0) > now
    return 1 <= left <= days


def to_judge(events: list[dict[str, Any]], now: float, tz: ZoneInfo, days: int = AHEAD_DAYS, from_today: bool = False) -> list[dict[str, Any]]:
    """The events starting after today within `days` days: what the judge is shown. The window is the read range, not a decision."""
    return [ev for ev in events if in_window(ev, now, tz, days, from_today)]


def kind(ev: dict[str, Any], tz: ZoneInfo, model: dict[str, str] | None = None) -> str | None:
    """The judge's kind of an event it said needs care; None for an event it said needs nothing or did not judge. `tz` stays for callers."""
    named = (model or {}).get(event_key(ev))
    return named if named in JUDGED_KINDS else None


def ahead(events: list[dict[str, Any]], now: float, tz: ZoneInfo, days: int = AHEAD_DAYS,
          model: dict[str, str] | None = None, from_today: bool = False) -> list[dict[str, Any]]:
    """Big events starting after today and within `days` local days, one per title and first day, by start:
    [{**event, "kind", "first": date, "last": date, "days_left": int}]. `from_today`: today's events not yet started count too (days_left 0)."""
    today = datetime.fromtimestamp(now, tz).date()
    out: list[dict[str, Any]] = []
    seen: set[tuple[str, date]] = set()
    proofs: dict[tuple[str, date], bool | None] = {}   # what the copies of each kept event said together (calendars.merged_own)
    for ev in sorted(events, key=lambda e: float(e.get("start") or 0)):
        k = kind(ev, tz, model)
        if k is None or not in_window(ev, now, tz, days, from_today):
            continue
        a = first_day(ev, tz)
        left = (a - today).days
        key = (str(ev.get("title") or "").strip().casefold(), a)
        if key in seen:
            for kept in out:   # the owner's own when one copy proves it and none denies it (calendars.merged_own); then its words are the proving copy's
                if (str(kept.get("title") or "").strip().casefold(), kept["first"]) == key:
                    own = merged_own(proofs[key], ev.get("own"))
                    if own is True and proofs[key] is not True:
                        kept.update({f: ev[f] for f in ("title", "where", "notes", "people") if f in ev})
                    proofs[key], kept["own"] = own, own is True
            continue
        seen.add(key)
        out.append({**ev, "kind": k, "first": a, "last": last_day(ev, tz), "days_left": left, "own": ev.get("own") is True})
        proofs[key] = ev.get("own") if ev.get("own") in (True, False) else None
    return out


def lead_for(days_left: int, leads: list[int]) -> int | None:
    """The lead time an event `days_left` days away is at: the smallest lead it is within (7 for 5 days away with leads 7 and 1; 1 for
    tomorrow). None when it is farther than every lead."""
    within = [n for n in leads if days_left <= n]
    return min(within) if within else None


def span_text(ev: dict[str, Any]) -> str:
    a, b = ev["first"], ev["last"]
    return a.isoformat() if a == b else f"{a.isoformat()} to {b.isoformat()}"


def week_end(now: float, tz: ZoneInfo) -> float:
    d = datetime.fromtimestamp(now, tz).replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=WEEK_DAYS + 1)
    return d.timestamp()
