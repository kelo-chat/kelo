"""FollowRunner: executes due checks, compares readings, and notifies on changes."""

from __future__ import annotations

import asyncio
import hashlib
import json
from dataclasses import replace
from datetime import date, datetime
import logging
import random
import re
import time
from collections.abc import Callable, Iterable
from typing import Any
from zoneinfo import ZoneInfo

from ..home import NOTIFY_PREFS
from ..i18n import N_, t
from .sources.parcel import parcel_status_name
from ..notify_block import has_rules
from .checks import Reading, Source
from zoneinfo import ZoneInfoNotFoundError

from .flight_rules import FLIGHT_FACTS, FlightTells, FlightWatchState, parse_iso
from .sources.flight_page import NOT_ON_PAGE, display_host
from ..mail_plans import mail_title
from .items import LOOK_AHEAD_DAYS, ItemFinder, UpcomingItem, item_when, match_title, own_when, same_own_day
from .plan import FLIGHT_TAIL, FollowPlan, MAX_WINDOW_SECONDS, MIN_EVERY, Planner, lead_seconds, parse_offset, plan_leads
from .store import FollowStore

log = logging.getLogger(__name__)

# source: owner 2026-11-30 item 36 (kept at this value; asked again after his 2026-11-29 drop decision because nothing else bounds a run that makes a new call each step)
PARALLEL = 4
MAX_ERRORS = 5   # source: owner 2026-11-29 item 36 Q-C11 (kept as the owner's value; the give-up is told: follow_problem)
FAILED_READS_TOLD = 3   # flight-tracking skill notes SKILL.md:51: "After three consecutive expected failures from one source, add one activity saying that source's coverage is degraded"
FIND_EVERY_SECONDS = 30 * 60   # how often the calendars are read for new items (checks still run every minute)
NOW_WINDOW = 3 * 3600  # 3 hours before start time: notify regardless of quiet hours
FOLLOW_SOURCE = "follow"   # the ledger source of follow-through
SERIES_OFF = N_("I took {label} ({when}) off the list, with its other dates: it repeats, and I will not look after it again.")
WITHDRAWN = N_("I no longer keep these calendar entries on the list of what I look after, as they need nothing from me: {items}")
REPLANNED_CUT_FLAG = "follow:replanned_cut"   # set once the items spoiled by a cut plan answer were planned again


def ahead_key(title: str, starts_at: float, days: int, tz: Any, day: str | None = None) -> str:
    """The ledger key of one lead notice of one event: the key the big-event lead notices use (proactive.ahead_candidates). `day`: the
    event's own first day (an all-day event's, from its refs), which the hourly look hashes too; without it, the day of `starts_at`."""
    day = day or datetime.fromtimestamp(starts_at, tz).date().isoformat()
    ident = hashlib.sha256(f"{title.strip().casefold()}|{day}".encode()).hexdigest()[:12]
    return f"ahead:{ident}:{days}"


# What the weather source's codes are called when told (the source stores codes; the words come from here, in the owner's language)
WEATHER_WORDS = {"rain": N_("rain"), "snow": N_("snow"), "sleet": N_("sleet"), "thunder": N_("thunderstorm"), "fog": N_("fog"),
                 "cloudy": N_("cloudy"), "partly": N_("partly cloudy"), "clear": N_("clear"),
                 "wind": N_("strong wind"), "heat": N_("heat"), "cold": N_("severe cold")}


def weather_words(codes: str) -> str:
    """"wind,heat" -> "strong wind, heat" in the owner's language; "" -> "none"."""
    parts = [c.strip() for c in str(codes).split(",") if c.strip()]
    return ", ".join(t(WEATHER_WORDS[c]) if c in WEATHER_WORDS else c for c in parts) or t("none")


def format_change_line(field: str, old: str, new: str) -> str:
    """Template line per field: e.g. Gate A11 -> A6."""
    f = field.lower().strip()
    if f == "gate":
        return t("Gate {old} -> {new}", old=old, new=new)
    if f in ("departure_time", "time", "departure"):
        return t("Departure {old} -> {new}", old=old, new=new)
    if f == "status":
        return t("Status: {status}", status=new)
    if f == "parcel":
        return t("Status: {status}", status=parcel_status_name(new))
    if f == "rain_chance":
        return t("Chance of rain {old}% -> {new}%", old=old, new=new)
    if f == "temperature":
        return t("Temperature {old}° -> {new}°", old=old, new=new)
    if f == "condition":
        return t("Weather: {old} -> {new}", old=weather_words(old), new=weather_words(new))
    if f == "warning":
        return t("Weather warning: {new}", new=weather_words(new))
    return t("{field}: {old} -> {new}", field=field, old=old, new=new)


def format_reminder(title: str, time_str: str, place: str = "") -> str:
    """Template line for lead reminders."""
    if place:
        return t("{title} at {time} ({place})", title=title, time=time_str, place=place)
    return t("{title} at {time}", title=title, time=time_str)


def item_end_time(item: dict[str, Any]) -> float:
    ends_at = item.get("ends_at")
    if ends_at is not None:
        if item.get("kind") == "flight":   # the watch closes FLIGHT_TAIL after the end, as its planned window does (plan.py)
            return float(ends_at) + parse_offset(FLIGHT_TAIL)
        return float(ends_at)
    if item.get("kind") == "flight":   # no arrival known: the longest window (plan.py), a landed reading ends it sooner
        return float(item["starts_at"]) + MAX_WINDOW_SECONDS
    return float(item["starts_at"]) + 2 * 3600


def flight_next_at(starts_at: float, now: float, end_known: bool = True) -> float:
    """Next check time for flight_status by band: >48h daily, 48h..6h hourly, <6h uniform 10-15 min. After the booked departure with no
    end known (no arrival on the item, none in a reading), the hourly band is kept: a flight with no arrival is read at most ~72 times
    over the 3-day window, not every 10-15 minutes (review Revision 3, S-f)."""
    to_dep = starts_at - now
    if to_dep > 48 * 3600:
        return now + 24 * 3600
    if to_dep >= 6 * 3600:
        return now + 3600
    if to_dep <= 0 and not end_known:
        return now + 3600
    return now + random.uniform(10 * 60, 15 * 60)


def start_zone(refs: dict[str, str]) -> ZoneInfo | None:
    """The item's departure zone (refs start_zone, an IANA name); None when it has none or the name is not a zone."""
    name = str(refs.get("start_zone") or "").strip()
    if not name:
        return None
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        return None


def arrival_of(fields: dict[str, Any], departs_at: float) -> float | None:
    """The arrival a reading gives with its zone (estimated, else scheduled), as epoch seconds; None when it gives none. An arrival no later
    than the booked departure is not one (a page's other day): it would end the watch before the flight. Nor is one later than the
    longest watch (MAX_WINDOW_SECONDS after departure): only the clock time of an arrival is checked against the page, so a wrong year
    would keep the watch reading for years."""
    for name in ("estimated_arrival", "scheduled_arrival"):
        when = parse_iso(fields.get(name))
        if when is not None and when.tzinfo is not None and departs_at < when.timestamp() <= departs_at + MAX_WINDOW_SECONDS:
            return when.timestamp()
    return None


def leads_to_mark(leads: list[str], starts_at: float, now: float, *, catch_up: bool, told: Iterable[str] = ()) -> list[str]:
    """The leads to store as reminded when a plan is saved at `now`: the passed ones and the ones already told. With `catch_up`,
    the latest passed lead not yet told stays unmarked (sent once at the next tick), only when no lead is still ahead."""
    pairs = plan_leads(leads)
    told_set = set(told)
    past = [(spelling, sec) for spelling, sec in pairs if starts_at + sec <= now]
    marked = {spelling for spelling, _ in past} | {spelling for spelling, _ in pairs if spelling in told_set}
    ahead = any(starts_at + sec > now for _, sec in pairs)
    if catch_up and past and not ahead:
        latest = max(past, key=lambda p: p[1])[0]
        if latest not in told_set:
            marked.discard(latest)
    return sorted(marked)


def item_from_dict(it: dict[str, Any]) -> UpcomingItem:
    """The stored item as the UpcomingItem the planner takes."""
    return UpcomingItem(key=it["key"], kind=it["kind"], title=it["title"], starts_at=float(it["starts_at"]),
                        ends_at=it.get("ends_at"), place=it.get("place") or "", refs=it.get("refs") or {},
                        source=it.get("source") or "", outside_title=it.get("outside_title") or "",
                        outside_place=it.get("outside_place") or "", series=tuple(it.get("series") or ()))


def shown_title(it: dict[str, Any]) -> str:
    """The title the owner is told: the booking's or invitation's own name as its writer gave it (he reads it; no model reads a
    notification), else the item's title. A model never gets this string: it gets `title` (the label) and the words only inside a fence."""
    return str(it.get("outside_title") or it.get("title") or "")


def shown_place(it: dict[str, Any]) -> str:
    return str(it.get("place") or it.get("outside_place") or "")


class FollowRunner:
    def __init__(self, store: FollowStore,
                 finder: ItemFinder,
                 planner: Planner,
                 sources: list[Source],
                 activity: Any = None,
                 home: Any = None,
                 proactive: Any = None,
                 workers: Any = None,
                 tz: ZoneInfo | None = None,
                 jitter: bool = True,
                 clock: Callable[[], float] = time.time,
                 secret_requests: Any = None,
                 vault: Any = None) -> None:
        self.store = store
        self.notify_block: Any = None   # notify_block.NotifyBlock (server.py); None: the rules cannot be read
        self.outage: Any = None         # outages.LookOutage (server.py): a look whose judgement of the calendar failed is told through it
        self.finder = finder
        self.planner = planner
        self.finder.known = self._has_item   # the finder counts only the mail plans that are new items against its per-pass batch
        self.sources = list(sources)
        self.proactive: Any = proactive   # the owner's proactive ledger: the lead notices are written to it under the shared key
        self._repaired: set[str] = set()   # items put back to "later" by the cut-plan repair; their next plan keeps the latest lead unsent
        self.activity = activity
        self.home = home
        self.proactive = proactive
        self.workers = workers
        self._tz: ZoneInfo | Callable[[], ZoneInfo] = tz or ZoneInfo("UTC")   # a function is read when used: the owner's zone moves
        self.jitter = jitter
        self.clock = clock
        self.secret_requests = secret_requests
        if self.secret_requests is None:
            if hasattr(self.store, "secret_requests"):
                self.secret_requests = self.store.secret_requests
            elif hasattr(self.store, "_store") and hasattr(self.store._store, "secret_requests"):
                self.secret_requests = self.store._store.secret_requests
        self.vault = vault
        self._flight_tells = FlightTells()
        self._sem = asyncio.Semaphore(PARALLEL)
        self._running_task: asyncio.Task[None] | None = None
        self._stopped = False
        self._found_at: float | None = None
        self.chat: Callable[[str], Any] | None = None   # server.py: a message from Kelo in the chat, also pushed

    @property
    def tz(self) -> ZoneInfo:
        return self._tz() if callable(self._tz) else self._tz

    @tz.setter
    def tz(self, value: ZoneInfo | Callable[[], ZoneInfo]) -> None:
        self._tz = value

    def start(self) -> asyncio.Task[None]:
        """Start the background check loop."""
        self._stopped = False
        loop = asyncio.get_running_loop()
        self._running_task = loop.create_task(self.run())
        return self._running_task

    async def stop(self) -> None:
        """Cancel background loop."""
        self._stopped = True
        if self._running_task and not self._running_task.done():
            self._running_task.cancel()
            try:
                await self._running_task
            except asyncio.CancelledError:
                pass

    async def run(self) -> None:
        while not self._stopped:
            try:
                await self.tick()
            except asyncio.CancelledError:
                break
            except Exception:
                log.exception("FollowRunner tick failed")
            try:
                await asyncio.sleep(60)
            except asyncio.CancelledError:
                break

    def _has_item(self, key: str) -> bool:
        """Is this key (or an alias of it) already a stored item?"""
        return self.store.get_item(key) is not None or any(key in (it.get("aliases") or []) for it in self.store.list_items())

    def _refresh(self, stored: dict[str, Any], found: UpcomingItem) -> None:
        """A stored item whose label or whose own words differ from what the finder makes now (a row stored before the words were kept
        apart, or in another language) takes the new ones, without planning again. The work item Kelo made from it, when it still bears
        the old title (the owner did not rename it), takes the new title too."""
        have = set(stored.get("series") or ())
        if set(found.series) - have:   # a copy of the same repeating event joined: its series id is kept with the row
            self.store.update_item(stored["key"], series=json.dumps(sorted(have | set(found.series))))
        refs = stored.get("refs") or {}
        new_refs = dict(refs)
        if found.refs.get("booking") and not refs.get("booking") and stored.get("source") == "calendar":   # a mail copy joined: its reference, for later claims
            new_refs["booking"] = found.refs["booking"]
        if found.refs.get("all_day") and not refs.get("all_day") and refs.get("date") == found.refs.get("date"):
            new_refs["all_day"] = found.refs["all_day"]   # a row made before its day was known as a whole day
        if new_refs != refs:
            self.store.update_item(stored["key"], refs=new_refs)
        if (stored.get("source") == "calendar" and not stored.get("outside_title") and found.outside_title and found.copy_own is None
                and found.outside_title.strip() == (stored.get("title") or "").strip()
                and (found.outside_place or "").strip() == (stored.get("place") or "").strip()):
            return   # stored as the owner's own, found as a label only because no copy proved it at this look (a reader that was not read):
            #          the words are the ones proven before, letter for letter, so nothing flips back and forth
        fields = {f: getattr(found, f) for f in ("title", "place", "outside_title", "outside_place")
                  if (found.outside_title or stored.get("outside_title")) and (stored.get(f) or "") != getattr(found, f)}
        if not fields:
            return
        self.store.update_item(stored["key"], **fields)
        links = getattr(self, "links", None)
        if "title" in fields and links is not None:
            links.retitle(stored["key"], stored["title"], fields["title"])

    def _meet(self, stored: dict[str, Any], found: UpcomingItem) -> bool:
        """A calendar event and a mail plan that are the same thing, decided from the STORED row (so it holds after a restart): the calendar
        item always wins, being the owner's own source. A calendar event that finds a mail item takes its fields (name, start, end, place,
        its own words if any) and keeps its plan and checks: nothing new is told. A mail plan that finds a calendar item adds only its alias
        and its booking reference; its words are not copied. True when this was the case (nothing more to do with `found`)."""
        if {stored.get("source"), found.source} != {"calendar", "mail"}:
            return False
        if found.source == "calendar":
            fields = {"title": found.title, "kind": found.kind, "starts_at": found.starts_at, "ends_at": found.ends_at, "place": found.place,
                      "source": "calendar", "outside_title": found.outside_title, "outside_place": found.outside_place,
                      "refs": {**found.refs, **({"booking": stored["refs"]["booking"]} if (stored.get("refs") or {}).get("booking") else {})}}
            self.store.update_item(stored["key"], **fields)
            self.store.add_aliases(stored["key"], [found.key, *found.aliases])
            links = getattr(self, "links", None)
            if links is not None and stored["title"] != found.title:
                links.retitle(stored["key"], stored["title"], found.title)
            return True
        refs = dict(stored.get("refs") or {})
        if found.refs.get("booking") and not refs.get("booking"):
            refs["booking"] = found.refs["booking"]
            self.store.update_item(stored["key"], refs=refs)
        self.store.add_aliases(stored["key"], [found.key, *found.aliases])
        return True

    def remove(self, key: str, *, tell: bool) -> dict[str, Any] | None:
        """The owner takes an item off the list for good. A repeating event takes its whole series off: every stored date goes, the series is
        remembered (the judge is no longer shown it), and the owner is told once (`tell`; the agent's tool tells by itself). None: no such item."""
        it = self.store.get_item(key)
        if it is None:
            return None
        ids = list(it.get("series") or [])
        same = [o for o in self.store.list_items() if o["key"] != key and set(o.get("series") or []) & set(ids)] if ids else []
        links = getattr(self, "links", None)
        for target in [it, *same]:
            if links is not None:
                links.drop_work(target["key"])   # first: it needs the row
            self.store.remove_item(target["key"])
        self.store.set_series_off(ids)
        if ids and tell:
            self.say(t(SERIES_OFF, label=it["title"], when=item_when(it, self.tz)))
        return {"removed": [it["key"], *(o["key"] for o in same)], "series": bool(ids)}

    def look_again(self) -> None:
        """The next tick reads the sources again, not after the usual wait (the owner just allowed a change to a booking)."""
        self._found_at = None

    def say(self, text: str) -> None:
        """A message from Kelo in the chat (set by the server: also pushed). Without a chat it is a notification."""
        if self.chat is not None:
            self.chat(text)
        else:
            self.notify("follow_changed", text, text)

    def notify(self, note_type: str, title: str, detail: str) -> None:
        if self.activity is not None and hasattr(self.activity, "notify"):
            self.activity.notify(note_type, title, detail, push=True)
        else:
            log.info("follow notification [%s] %s: %s", note_type, title, detail)

    def is_awake(self, ts: float) -> bool:
        if self.proactive is not None and hasattr(self.proactive, "awake"):
            return bool(self.proactive.awake(ts))
        return True

    def _tell_now(self, starts_at: float, now: float) -> bool:
        """A follow notice goes out in the owner's waking hours, or at any hour once the event is within NOW_WINDOW of its start."""
        return now >= starts_at - NOW_WINDOW or self.is_awake(now)

    def _held_until(self, starts_at: float, now: float) -> float:
        """When a notice held now may go out: the next start of the waking hours, or NOW_WINDOW before the start, whichever is first."""
        until = starts_at - NOW_WINDOW
        nxt = getattr(self.proactive, "next_awake", None)
        if callable(nxt):
            try:
                until = min(until, float(nxt(now)))
            except Exception:
                pass
        return max(now, until)

    def _get_notify_prefs_text(self) -> str:
        """The owner's notification rules: their saved copy (owner_copies.py), never the file the agent may have written."""
        if self.home is not None and hasattr(self.home, "policy"):
            return self.home.policy(NOTIFY_PREFS)
        return ""

    async def _is_suppressed(self, item: UpcomingItem) -> bool | None:
        """On the owner's do-not-tell list (read by the main model, notify_block.py)? None: not known now (no reader or no answer)."""
        text = self._get_notify_prefs_text()
        if not has_rules(text):
            return False
        nb = self.notify_block
        # an owner rule may name a word of the item's own name: those words go to the judge too, inside its fence (notify_block.py)
        words = f"{item.kind} {item.title} {item.outside_title} {item.place} {item.outside_place}"
        return await nb.one(text, words) if nb is not None else None

    def _notify_done(self, it_dict: dict[str, Any], entry: dict[str, Any]) -> None:
        title = shown_title(it_dict)
        what = entry.get("what") or ""
        self.notify("follow_done", title, t("{title}: {what} done ahead", title=title, what=what))

    async def _run_preps(self, it_dict: dict[str, Any], cur_now: float) -> None:
        prep_entries = it_dict.get("prep") or []
        if not prep_entries:
            return

        changed = False

        for entry in prep_entries:
            state = entry.get("state", "later")
            job_id = entry.get("job_id")

            # A done notice held for the waking hours: told when the owner may hear it (an entry without the flag was told)
            if state == "done" and entry.get("told") is False:
                if self._tell_now(float(it_dict["starts_at"]), cur_now):
                    entry["told"] = True
                    changed = True
                    self._notify_done(it_dict, entry)
                continue

            # Check status of running jobs
            if state == "running" and job_id and self.workers is not None:
                worker = self.workers.get(job_id) if hasattr(self.workers, "get") else None
                if worker:
                    w_status = worker.get("status")
                    if w_status in ("done", "closed"):
                        # the state is the read: shown at once. The notice is owed (told False) until it is really sent,
                        # so a held one is found again at the waking hours, also after a restart.
                        entry["state"] = "done"
                        changed = True
                        if self._tell_now(float(it_dict["starts_at"]), cur_now):
                            entry["told"] = True
                            self._notify_done(it_dict, entry)
                        else:
                            entry["told"] = False
                    elif w_status in ("failed", "stopped"):
                        entry["state"] = "failed"
                        changed = True
                        title = shown_title(it_dict)
                        what = entry.get("what") or ""
                        detail = t("{title}: {what} preparation failed", title=title, what=what)
                        self.notify("follow_problem", title, detail)
                continue

        if changed:
            self.store.update_item(it_dict["key"], prep=prep_entries)

    async def _plan_new(self, it: UpcomingItem, cur_now: float, *, catch_up: bool = False, told: Iterable[str] = ()) -> None:
        """Plans one item (a new one, or a chat item whose look-ahead window has come): its checks, lead reminders and preparations.
        `catch_up` (a replan, or a repaired item) sends the latest passed lead once; `told` are the leads already sent before."""
        repaired = it.key in self._repaired
        self._repaired.discard(it.key)
        plan = await self.planner.plan(it, self._get_notify_prefs_text())
        if plan.is_empty():
            self.store.save_item(it, plan=plan.to_dict(), state="done")
        else:
            p_dict = plan.to_dict()
            tell = dict(p_dict.get("tell") or {})
            leads = [spelling for spelling, _ in plan_leads(tell.get("lead"))]
            marked = leads_to_mark(leads, it.starts_at, cur_now, catch_up=catch_up or repaired, told=told)
            if marked:
                tell["reminded"] = marked
                p_dict["tell"] = tell
            prep_list = [{"state": "later", **p} if "state" not in p else p for p in plan.prep]
            self.store.save_item(it, plan=p_dict, state="watching", prep=prep_list)
            for ch in plan.checks:
                next_at = max(cur_now, ch["window_start"])
                self.store.save_check(
                    item_key=it.key,
                    kind=ch["kind"],
                    refs=ch["refs"],
                    fields=ch["fields"],
                    from_offset=ch["from"],
                    until_offset=ch["until"],
                    window_start=ch["window_start"],
                    window_end=ch["window_end"],
                    every_minutes=ch["every_minutes"],
                    next_at=next_at,
                    state="active",
                )

    async def replan(self, key: str) -> str | None:
        """Plans a stored item again (POST /api/follow/{key}/replan): its checks are replaced, the leads already told stay told, and the
        latest passed lead not told yet is sent once. Returns the item's state, None when there is no such item."""
        it = self.store.get_item(key)
        if it is None:
            return None
        old_tell = (it.get("plan") or {}).get("tell") or {}
        self.store.delete_checks_for_item(key)
        await self._plan_new(item_from_dict(it), self.clock(), catch_up=True, told=old_tell.get("reminded") or [])
        links = getattr(self, "links", None)
        if links is not None and self.store.get_item(key)["state"] == "watching":
            links.match_follow(key)   # a plan that now does something puts the item on the list (idempotent)
        if old_tell.get("recommended"):
            # the recommendation went out with the first lead notice: a replan does not repeat it
            new = self.store.get_item(key)
            new_tell = (new.get("plan") or {}).get("tell") or {}
            if new_tell.get("recommend") and not new_tell.get("recommended"):
                self.store.update_item(key, plan={**(new.get("plan") or {}), "tell": {**new_tell, "recommended": True}})
        return self.store.get_item(key)["state"]

    def _candidates(self, kind: str, refs: dict[str, str]) -> list[Source]:
        """The sources of a kind that can read this check now, in order: the first that answers is used, the next ones are the fallback.
        A source stopped for the month (`paused`) is left out."""
        return [s for s in self.sources if s.kind == kind and s.available() and s.covers(refs) and not s.paused(refs)]

    def _paused_reason(self, kind: str, refs: dict[str, str]) -> str:
        """Why no source can read this check right now when one would cover it but is stopped for the month, else ""."""
        for s in self.sources:
            if s.kind == kind and s.available() and s.covers(refs):
                reason = s.paused(refs)
                if reason:
                    return reason
        return ""

    def usage(self) -> list[dict[str, Any]]:
        """This month's calls per counted source, for GET /api/follow."""
        return [u for u in (s.usage() for s in self.sources) if u]

    def _lead_key(self, title: str, starts_at: float, fire_at: float, day: str | None = None) -> str | None:
        """The shared key of a follow lead notice, from its moment: only when its local day is one of the owner's lead days before the
        event's first day (the same key the hourly look makes at that lead). None otherwise."""
        if self.proactive is None:
            return None
        try:
            owner = {int(n) for n in self.proactive.config()["ahead_days"]}
        except Exception:
            return None
        tz = self.tz
        try:
            first = date.fromisoformat(day) if day else datetime.fromtimestamp(starts_at, tz).date()
        except ValueError:
            first, day = datetime.fromtimestamp(starts_at, tz).date(), None
        days = (first - datetime.fromtimestamp(fire_at, tz).date()).days
        return ahead_key(title, starts_at, days, tz, day) if days in owner else None

    def _told_ahead(self, key: str, now: float) -> bool:
        """Was this lead already told: by the hourly look (a told help item or a live ledger row), or by an earlier follow-through row
        of another spelling? One reader for both sides (Proactive.lead_told); follow-through's own rows are left out."""
        if self.proactive is None:
            return False
        try:
            return bool(self.proactive.lead_told(key, now, skip_source=FOLLOW_SOURCE))
        except Exception:
            return False

    def _record_ahead(self, key: str, title: str) -> None:
        """Writes a really sent lead to the proactive ledger under the shared key, so the hourly look does not tell it again."""
        if self.proactive is None:
            return
        from ..proactive import SENT_KEEP, Candidate
        self.proactive._record(Candidate(key, FOLLOW_SOURCE, title), "sent", "follow-through lead reminder", keep=SENT_KEEP)

    def _repair_cut_plans(self, cur_now: float) -> None:
        """Once per store: items spoiled by a cut or unparseable plan answer (done, still ahead, the empty default plan) are planned again."""
        if self.store.has_flag(REPLANNED_CUT_FLAG):
            return
        for it_dict in self.store.list_items(state="done"):
            if float(it_dict["starts_at"]) <= cur_now:
                continue
            plan = it_dict.get("plan") or {}
            tell = plan.get("tell") or {}
            if plan.get("checks") or plan.get("prep") or tell.get("lead"):
                continue
            self.store.update_item_state(it_dict["key"], "later")
            self._repaired.add(it_dict["key"])
        self.store.set_flag(REPLANNED_CUT_FLAG)

    async def _remind(self, cur_now: float) -> None:
        """Lead reminders and preparations of the watching items, one item at a time; one item's failure is logged and skipped. A stopped
        mail item that has ended is removed like a watching one."""
        for it_dict in self.store.list_items(state="stopped"):
            if it_dict.get("source") == "mail" and cur_now >= item_end_time(it_dict):
                links = getattr(self, "links", None)
                if links is not None:
                    links.drop_work(it_dict["key"])
                self.store.delete_item(it_dict["key"])
        for it_dict in self.store.list_items(state="watching"):
            try:
                await self._remind_one(it_dict, cur_now)
            except Exception:
                log.exception("follow: item %s skipped this tick", it_dict.get("key"))

    async def _remind_one(self, it_dict: dict[str, Any], cur_now: float) -> None:
        end_time = item_end_time(it_dict)
        if cur_now >= end_time:
            for ch in self.store.list_checks(item_key=it_dict["key"], state="active"):
                self.store.update_check(ch["id"], state="done")
            if it_dict.get("source") == "mail":   # a mail item that has ended is gone, with the work item made from it (a calendar item stays done)
                links = getattr(self, "links", None)
                if links is not None:
                    links.drop_work(it_dict["key"])
                self.store.delete_item(it_dict["key"])
                return
            self.store.update_item_state(it_dict["key"], "done")
            return

        plan = it_dict.get("plan") if isinstance(it_dict.get("plan"), dict) else {}
        tell = plan.get("tell") if isinstance(plan.get("tell"), dict) else {}
        raw_lead = tell.get("lead")
        raw_leads = [raw_lead] if isinstance(raw_lead, str) else raw_lead if isinstance(raw_lead, list) else []
        raw_rem = tell.get("reminded")
        reminded = {r for r in raw_rem if isinstance(r, str)} if isinstance(raw_rem, list) else set()
        done_at = {sec for sec in (lead_seconds(r) for r in reminded) if sec is not None}
        recommended = bool(tell.get("recommended"))
        starts_at = float(it_dict["starts_at"])
        title = it_dict["title"]          # what a model may read (the label): the ledger row below
        told_as = shown_title(it_dict)    # what the owner is told
        changed = False
        for spelling in raw_leads:
            sec = lead_seconds(spelling)
            if sec is None or spelling in reminded:
                continue
            if sec in done_at:   # another spelling of a moment already handled: one notice per moment
                reminded.add(spelling)
                changed = True
                continue
            fire_at = starts_at + sec
            if cur_now < fire_at:
                continue
            refs_lead = it_dict.get("refs") or {}
            own_day = refs_lead.get("date") if it_dict.get("source") == "calendar" else None   # a calendar item's own first day, as the hourly look hashes it
            key = self._lead_key(match_title(it_dict), starts_at, fire_at, day=own_day)   # the hash of the item's own name: the key the hourly look makes
            if key is not None and self._told_ahead(key, cur_now):
                reminded.add(spelling)   # the hourly look told this lead: one notice per lead
                done_at.add(sec)
                changed = True
                continue
            if not self._tell_now(starts_at, cur_now):
                continue   # held for the owner's waking hours: still due then, also after a restart
            now_dt = datetime.fromtimestamp(cur_now, self.tz)
            dt = datetime.fromtimestamp(starts_at, self.tz)
            refs_now = it_dict.get("refs") or {}
            if refs_now.get("all_day") or refs_now.get("time_as_written"):   # a day only, or a time of an unknown zone: said as the app says it
                time_str = item_when(it_dict, self.tz)
            else:
                time_str = dt.strftime("%H:%M") if dt.date() == now_dt.date() else dt.strftime("%Y-%m-%d %H:%M")
            detail = format_reminder(told_as, time_str, shown_place(it_dict))
            if it_dict.get("outside_title"):   # the name is the booking's own words: the kind word says what it is
                detail = f"{mail_title(str(it_dict.get('kind') or ''), {})} · {detail}"
            rec = tell.get("recommend")
            if isinstance(rec, str) and rec and not recommended:
                detail = f"{detail}\n{rec}"   # the model's recommendation, words only, with the first lead notice
                recommended = True
            self.notify("follow_reminder", told_as, detail)
            reminded.add(spelling)
            done_at.add(sec)
            changed = True
            if key is not None:
                self._record_ahead(key, title)
        if changed:
            tell = dict(tell)
            tell["reminded"] = sorted(reminded)
            if recommended:
                tell["recommended"] = True
            plan = dict(plan)
            plan["tell"] = tell
            self.store.update_item(it_dict["key"], plan=plan)

        # Preparations: only a running job is followed (follow-through starts none)
        await self._run_preps(it_dict, cur_now)

    async def tick(self, now: float | None = None) -> list[int]:
        """One check pass: find new items, plan them, run due checks, report changes."""
        cur_now = self.clock() if now is None else now
        self._repair_cut_plans(cur_now)
        await self._remind(cur_now)   # due reminders first: not held behind planning
        self._close_over(cur_now)

        # 1. Discover items and plan new ones: the calendar is read at most every FIND_EVERY_SECONDS (the checks below run every
        #    minute; reading the calendars each minute would cost a calendar API call per minute for nothing)
        looked = False
        if self._found_at is not None and cur_now - self._found_at < FIND_EVERY_SECONDS:
            new_items = []
        else:
            looked = True
            self._found_at = cur_now
            new_items = await self.finder.find(cur_now)
            self._judgement_looked(cur_now)
        for c in getattr(self.finder, "cancelled", ()):
            same = self.store.find_same(c) or self.store.get_item(c.key)
            if same is not None and same.get("state") != "stopped":
                self.store.update_item_state(same["key"], "stopped")
        for it in new_items:
            try:
                if any(self.store.is_removed(k, it.starts_at, own_when(it.refs)) for k in [it.key, *it.aliases]) or self.store.series_off(it.series):
                    continue   # the owner took it off the list (or its whole series): the calendar still shows it, but it is not put back
                same = self.store.find_same(it)   # the same real-world thing, found through another source or under another key
                if same is not None and self._meet(same, it):
                    continue
                if same is not None and same["key"] != it.key:
                    self.store.add_aliases(same["key"], [it.key, *it.aliases])
                    it = replace(it, key=same["key"], aliases=())   # the first key wins
                elif same is not None and it.aliases:
                    self.store.add_aliases(same["key"], list(it.aliases))
                existing = self.store.get_item(it.key)
                if existing is not None:
                    # Same key and same start time: keep existing plan. An all-day event read in another zone starts at another instant
                    # on the same day: not a move.
                    if existing.get("starts_at") == it.starts_at or same_own_day(existing.get("refs") or {}, it.refs):
                        self._refresh(existing, it)
                        continue
                stop = await self._is_suppressed(it)
                if stop is None:
                    continue   # the rules could not be read: the item is found again at the next look
                if stop:
                    self.store.save_item(it, state="stopped")
                    self._judged_care(it)
                    continue
                await self._plan_new(it, cur_now)
                self._judged_care(it)

            except Exception:
                log.exception("follow: planning %s failed", it.key)
        # 1a. An event gone from every calendar source it came from is no longer something to follow (only when the calendar read
        #     worked: a failed read looks like an empty calendar)
        if looked and getattr(self.finder, "calendar_ok", False):
            seen = getattr(self.finder, "seen_keys", set())
            for it_dict in self.store.list_items():
                keys = [it_dict["key"], *it_dict.get("aliases", [])]
                if (all(k.startswith("cal:") for k in keys) and not (set(keys) & seen)
                        and cur_now < float(it_dict["starts_at"]) <= cur_now + LOOK_AHEAD_DAYS * 86400):
                    self.store.delete_item(it_dict["key"])

        # 1c. Rows made before the judge (judged ""): judged again at the first looks (the judgement of this look, never shape)
        if looked and getattr(self.finder, "calendar_ok", False):
            self._rejudge_old_rows()

        # 1b. Things said in chat (kept "later" by upcoming.py) are planned once they enter the look-ahead window
        for it_dict in self.store.list_items(state="later"):
            try:
                if cur_now >= item_end_time(it_dict):
                    self.store.update_item_state(it_dict["key"], "done")
                    continue
                if float(it_dict["starts_at"]) - cur_now > LOOK_AHEAD_DAYS * 86400:
                    continue
                item = item_from_dict(it_dict)
                stop = await self._is_suppressed(item)
                if stop is None:
                    continue
                if stop:
                    self.store.update_item_state(item.key, "stopped")
                    continue
                await self._plan_new(item, cur_now)

            except Exception:
                log.exception("follow: planning %s failed", it_dict.get("key"))
        await self._remind(self.clock() if now is None else cur_now)   # the leads of items just planned, and those due while planning

        # 2. Quietly complete expired checks
        for exp in self.store.expired_checks(cur_now):
            self.store.update_check(exp["id"], state="done")

        # 4. Run due checks; one failing check is logged, the others still run
        due = self.store.due_checks(cur_now)
        results = await asyncio.gather(*(self._run_one_check(ch, cur_now) for ch in due), return_exceptions=True)
        out: list[int] = []
        for ch, r in zip(due, results):
            if isinstance(r, BaseException):
                log.warning("follow check %s failed: %s", ch.get("id"), r)
            elif isinstance(r, int):
                out.append(r)
        return out

    def _judgement_looked(self, now: float) -> None:
        """The failed-look path (outages.py): a look whose judgement of the calendar failed is told once at its start and counted until
        it works again; a look whose request got a usable answer ends the failure. A look with no request proves neither."""
        if self.outage is None:
            return
        try:
            failure = getattr(self.finder, "judge_failure", None)
            if failure is not None:
                self.outage.failed(failure, now)
            elif getattr(self.finder, "judge_answered", False):
                self.outage.answered()
                self.outage.got_through(now)
        except Exception:  # noqa: BLE001 - a notice problem never breaks the look
            log.exception("follow: telling about the judgement failed did not work")

    def _judged_care(self, it: UpcomingItem) -> None:
        if it.source == "calendar":
            self.store.update_item(it.key, judged="care")   # the judge said this event needs Kelo

    def _rejudge_old_rows(self) -> None:
        """Calendar rows made before the judge are read against this look's judgement. Judged to need care: marked so (a planner-empty one
        loses the work item Kelo made from it). Judged to need nothing: removed with its work item and told in one line, unless the owner
        worked on the work item (then kept and marked). A row the judge did not answer for waits for the next look. A row marked care
        is never removed by a later answer."""
        judged = getattr(self.finder, "judged", {})
        links = getattr(self, "links", None)
        told: list[dict[str, Any]] = []
        for row in self.store.list_items():
            if row.get("source") != "calendar" or row.get("judged"):
                continue
            vals = [judged[k] for k in (row["key"], *row.get("aliases", [])) if k in judged]
            if not vals:
                continue
            key = row["key"]
            if any(vals):
                self.store.update_item(key, judged="care")
                plan = row.get("plan") or {}
                empty = FollowPlan(checks=plan.get("checks") or [], prep=plan.get("prep") or [], tell=plan.get("tell") or {}).is_empty()
                if empty and not self.store.list_checks(item_key=key) and links is not None and not links.owner_touched(key):
                    links.drop_work(key)
                    told.append(row)
            elif links is not None and links.owner_touched(key):
                self.store.update_item(key, judged="kept")
            else:
                if links is not None:
                    links.drop_work(key)
                self.store.delete_item(key)
                told.append(row)
        if told:
            self.say(t(WITHDRAWN, items=", ".join(f"{r['title']} ({item_when(r, self.tz)})" for r in told)))

    def _close_over(self, now: float) -> None:
        """The work item Kelo made from a follow item closes once every follow item of it is over (its date has passed, or a reading ended
        it), unless a step is open; once only."""
        links = getattr(self, "links", None)
        if links is None:
            return

        def over(it: dict[str, Any]) -> bool:
            return now >= item_end_time(it) or (it["state"] == "done" and bool(self.store.list_checks(item_key=it["key"])))
        for it in self.store.list_items():
            try:
                links.finish_work(it["key"], over)
            except Exception:
                log.exception("follow: closing the work item of %s failed", it.get("key"))

    async def _run_one_check(self, ch: dict[str, Any], now: float) -> int | None:
        async with self._sem:
            cid = ch["id"]
            is_flight = ch["kind"] == "flight_status"
            item = self.store.get_item(ch["item_key"])
            title = shown_title(item) if item else ch["kind"]
            starts_at = float(item["starts_at"]) if item else now
            if is_flight and item is not None:
                end_known = item.get("ends_at") is not None or (ch.get("told") or {}).get("arrival_at") is not None
                next_at = flight_next_at(starts_at, now, end_known=end_known)
            else:
                jitter = random.uniform(0.8, 1.2) if self.jitter else 1.0
                # source: owner 2026-11-30 item 36 (kept at this value; asked again after his 2026-11-29 drop decision because nothing else bounds a run that makes a new call each step)
                every_sec = max(MIN_EVERY * 60, ch["every_minutes"] * 60)
                next_at = now + every_sec * jitter
            try:
                return await self._evaluate_check(ch, now, next_at, item, title, starts_at, is_flight)
            except Exception:
                # one check's fault must not keep its next read in the past (every tick would retry it): it is a failed read
                log.exception("follow check %s could not be evaluated", cid)
                return self._record_failure(ch, now, next_at, title, "could not evaluate", {}, is_flight)

    async def _evaluate_check(self, ch: dict[str, Any], now: float, next_at: float, item: dict[str, Any] | None, title: str,
                              starts_at: float, is_flight: bool) -> int | None:
        cid = ch["id"]
        refs = ch["refs"]
        cancel_reads = int((ch.get("told") or {}).get("cancel_reads") or 0)
        if is_flight and item is not None and item.get("status_page"):
            refs = {**refs, "status_page": item["status_page"]}   # the kept status page address (flight_page.py read)
        if is_flight:
            # a search for the page runs at the first read and at every third failure in a row (flight_page.py read), not at each read;
            # the booked departure is the item's start (a page's dated times are checked against it)
            refs = {**refs, "may_find": "yes" if ch["consecutive_errors"] % FAILED_READS_TOLD == 0 else "", "departs_at": str(starts_at),
                    "cancel_quote": str((ch.get("told") or {}).get("cancel_quote") or "")}   # the words told for a page's cancellation: is the row still holding them?

        # The first source of the kind that answers is used; a source that fails hands over to the next one that covers the check
        source: Source | None = None
        reading: Reading | None = None
        failed: Reading | None = None
        for candidate in self._candidates(ch["kind"], refs):
            tried = await candidate.read(refs)
            if tried.ok:
                source, reading = candidate, tried
                break
            failed = tried

        if reading is None and failed is None:
            paused = self._paused_reason(ch["kind"], refs)
            if paused:   # a monthly allowance is used up and no other source covers this: wait, nothing is an error
                self.store.update_check(cid, next_at=next_at, consecutive_errors=0, last_error=paused, last_at=now)
                return cid
            return self._record_failure(ch, now, next_at, title, f"no source available for {ch['kind']}", {}, is_flight)

        if reading is None or source is None:
            failure = failed or Reading(ok=False)
            return self._record_failure(ch, now, next_at, title, failure.detail, failure.fields, is_flight)

        found_page = ""
        if is_flight:
            reading, found_page = await self._confirm_cancel(ch["kind"], refs, source, reading, cancel_reads)

        # Successful reading. The read is what the apps show at once (follow_readings). The told values are what a change is compared
        # with: each one is written only when its notice is really sent, so a change held for the waking hours is found again at the
        # first read then, also after a restart, and told once with the newest value.
        last_good = self.store.last_reading(cid, ok_only=True)
        told: dict[str, Any] = dict(ch.get("told") or {})
        changes: list[str] = []
        confirmed_cancel = False
        window_end: float | None = None
        if is_flight:
            prev = FlightWatchState.from_told(told, booked_departure=starts_at)
            if last_good is not None and not told:
                # a check whose told values are lost (a database from before the told column): the last read is the last known state
                prev.known.update({k: v for k, v in last_good["fields"].items() if k in FLIGHT_FACTS and v not in (None, "")})
            can_end = getattr(source, "ends_item_on_cancel", True)   # a status page only tells: only the tracker or the board can end the item
            outcome = self._flight_tells.evaluate(prev, reading.fields, now=now, departure=starts_at, tz=self.tz,
                                                  zone=start_zone(refs), from_page=not can_end)
            changes = [msg for _, msg in outcome.tells]
            held = bool(changes) and not self._tell_now(starts_at, now)
            new_state = outcome.told_state if (changes and not held) else outcome.quiet_state
            new_state.problem_told = False
            confirmed_cancel = outcome.cancel_confirmed and can_end
            new_state.cancel_reads = cancel_reads + 1 if (reading.fields.get("cancelled") is True and not outcome.cancel_confirmed) else 0
            arrival = arrival_of(reading.fields, starts_at)
            if arrival is not None:
                new_state.arrival_at = arrival   # a flight with no end known: the arrival the latest reading gives ends the watch
                if item is not None and item.get("ends_at") is None:
                    window_end = arrival + parse_offset(FLIGHT_TAIL)
            told = new_state.to_told()
            if changes and not held and reading.page:
                changes.append(t("As shown on the status page at {host}", host=display_host(reading.page)))
        else:
            watch_fields = ch["fields"] or list(reading.fields.keys())
            sent: dict[str, Any] = {}   # field -> its newest value, for each change worth telling
            if last_good is not None:
                for f in watch_fields:
                    new_v = reading.fields.get(f)
                    if new_v is None:
                        continue
                    base = told[f] if f in told else last_good["fields"].get(f)   # a check from before the told values: the last read
                    if base is None:
                        told[f] = new_v
                        continue
                    if str(base).strip() == str(new_v).strip():
                        told[f] = base
                        continue
                    if not source.significant(f, base, new_v):
                        told[f] = base   # a small move (a forecast) is neither told nor moved: drift adds up against the told value
                        continue
                    changes.append(format_change_line(f, str(base).strip(), str(new_v).strip()))
                    sent[f] = new_v
            else:
                for f in watch_fields:
                    if reading.fields.get(f) is not None:
                        told[f] = reading.fields[f]
            held = bool(changes) and not self._tell_now(starts_at, now)
            if changes and not held:
                told.update(sent)

        if held:
            next_at = min(next_at, self._held_until(starts_at, now))
        self.store.save_reading(cid, now, True, dict(reading.fields), detail=reading.detail, page=str(getattr(reading, "page", "") or ""))
        self.store.update_check(cid, next_at=next_at, consecutive_errors=0, last_error="", last_at=now, told=told,
                                **({"window_end": window_end} if window_end is not None else {}))
        if is_flight and found_page:
            self.store.set_status_page(ch["item_key"], found_page)   # found to check a tracker's cancelled flag: kept, as a missing page's find is
        elif is_flight and reading.found and reading.page:
            self.store.set_status_page(ch["item_key"], reading.page)

        # TODO(p-trip-mail-bookings Revision 1): a confirmed cancellation or new time read by this watch, for a flight that came from a
        # mail plan, calls MailPlans.confirm on the PLAN's own flight and date (never a claim's values) and tells the owner what was
        # read and from where. Not in main yet: MailPlans does not exist. Test: test_flight_watch.py (skipped, names this card).
        if reading.done or confirmed_cancel:
            # the source says the item is over (a parcel delivered or confirmed cancellation): show at once; close checks when told
            self.store.update_item_state(ch["item_key"], "cancelled" if confirmed_cancel else "done")
            if not held:
                for other in self.store.list_checks(item_key=ch["item_key"], state="active"):
                    self.store.update_check(other["id"], state="done")

        if changes and not held:
            self.notify("follow_change", title, "\n".join(changes))

        # If status is cancelled, update item (at once, also when held: no lead is sent for a cancelled item meanwhile)
        if not is_flight and changes and reading.fields.get("cancelled") is True:   # the source says so in structure (a boolean it set from its API's own field)
            self.store.update_item_state(ch["item_key"], "cancelled")

        return cid

    async def _confirm_cancel(self, kind: str, refs: dict[str, str], source: Source, reading: Reading,
                              cancel_reads: int) -> tuple[Reading, str]:
        """A tracker's cancelled flag alone does not confirm it (CONNECTOR.md:32): the next covering flight source is read once, in this
        run, and its confirmation (the status page's quoted words) counts. Unconfirmed, the flag is read again at the next band.
        The page is searched for as a missing page is: at the first unconfirmed flag and at every third (`cancel_reads`, the count
        before this read). Returns the reading and the address of a page this read found ("" when none), which is kept with the item."""
        if reading.fields.get("cancelled") is not True or reading.fields.get("cancel_confirmed") is True:
            return reading, ""
        cands = self._candidates(kind, refs)
        if source not in cands:
            return reading, ""
        after = cands[cands.index(source) + 1:]
        if not after:
            return reading, ""
        may_find = "yes" if cancel_reads % FAILED_READS_TOLD == 0 else ""
        second = await after[0].read({**refs, "may_find": may_find})
        if not second.ok:
            return reading, ""
        found = second.page if second.found and second.page else ""
        if second.fields.get("cancel_confirmed") is True:
            return replace(reading, fields={**reading.fields, "cancel_confirmed": True}), found
        return reading, found

    def _departed(self, item_key: str, now: float) -> bool:
        item = self.store.get_item(item_key)
        return item is not None and float(item["starts_at"]) <= now

    def _record_failure(self, ch: dict[str, Any], now: float, next_at: float, title: str, detail: str,
                        fields: dict[str, Any], is_flight: bool) -> int:
        cid = ch["id"]
        err_count = ch["consecutive_errors"] + 1
        self.store.save_reading(cid, now, False, fields, detail=detail)
        if is_flight:
            told = dict(ch.get("told") or {})
            if err_count % FAILED_READS_TOLD == 0:
                self.store.clear_status_page(ch["item_key"])   # three failures in a row: the kept page is found again at the next read
            # the not-on-page reads in a row (any other failure, or a read, starts the count again: a read's told state has no count)
            told["off_page"] = int(told.get("off_page") or 0) + 1 if detail == NOT_ON_PAGE else 0
            if told["off_page"] >= FAILED_READS_TOLD and self._departed(ch["item_key"], now):
                # after the departure, three reads in a row whose page no longer shows the flight: the watch is over (a board drops a
                # flight once it has left); no problem notice
                self.store.update_check(cid, state="done", consecutive_errors=err_count, last_error=detail, last_at=now, told=told)
                self.store.update_item_state(ch["item_key"], "done")
                return cid
            if err_count >= FAILED_READS_TOLD and not told.get("problem_told"):
                told["problem_told"] = True
                self.notify("follow_problem", title, t("I can't read the flight's status right now; I keep trying"))
            self.store.update_check(cid, next_at=next_at, consecutive_errors=err_count, last_error=detail, last_at=now, told=told)
            return cid
        if err_count >= MAX_ERRORS:
            self.store.update_check(cid, state="error", consecutive_errors=err_count, last_error=detail, last_at=now)
            self.notify("follow_problem", title, t("Stopped checking after repeated errors: {detail}", detail=detail))
        else:
            self.store.update_check(cid, next_at=next_at, consecutive_errors=err_count, last_error=detail, last_at=now)
        return cid
