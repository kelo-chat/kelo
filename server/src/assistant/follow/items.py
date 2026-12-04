"""Upcoming items for follow-through: items coming up in the owner's life from calendar and mail."""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from datetime import date, datetime, timezone
from typing import Any
from zoneinfo import ZoneInfo

from .. import big_events
from ..calendars import PartialRead, merged_own, title_digest
from ..event_kinds import MAX_BATCH
from ..button_text import button_text
from ..i18n import t
from ..mail_plans import KIND_WORDS, clean_refs, mail_title


def event_label(kind: str, refs: dict[str, str]) -> str:
    """The title of a follow item for an event someone else wrote: built by code from the kind and the validated designator and day."""
    return mail_title(kind, refs)

def event_key(ev: dict[str, Any]) -> str:
    """The item's key for a calendar event: no title words in it (a key is printed). An event without an id is keyed by its title's
    digest and its start; the proactive pass uses the same key for its own rows."""
    ev_id = ev.get("id")
    if not ev_id:
        return f"cal:n:{title_digest(str(ev.get('title') or '').strip())}:{int(float(ev.get('start') or 0))}"
    return f"cal:{ev_id}"


def event_keys(ev: dict[str, Any]) -> tuple[str, ...]:
    """Every key the item of this calendar event is known by: its key, and the key main made for it from its start time (an all-day
    event's own id no longer holds the start, which moves with a zone), so rows stored under the old key still match."""
    legacy = ev.get("legacy_id")
    return (event_key(ev), f"cal:{legacy}") if legacy else (event_key(ev),)


LOOK_AHEAD_DAYS = 14
TITLE_MAX = 120         # characters of an item's own name kept for the owner (the same bound a chat item's title has, upcoming.py)
PARCEL_DAYS = 14        # a parcel is watched this long after its shipping mail

# Flight number: 2-character IATA airline designator followed by 1-4 digits (KE123, 7C101, AA1234)
FLIGHT_RE = re.compile(r"\b([A-Z]{2}|[A-Z][0-9]|[0-9][A-Z])\s*(\d{1,4})\b")


@dataclass(frozen=True, slots=True)
class UpcomingItem:
    key: str                 # stable: "cal:<event id>", "mail:<message id>", "order:<order id>", "goal:<id>"
    kind: str                # flight | train | stay | dining | appointment | parcel | trip | deadline | other
    title: str
    starts_at: float         # epoch seconds (UTC)
    ends_at: float | None
    place: str               # free text as found (airport, address, shop)
    refs: dict[str, str]     # what identifies it outside: {"flight": "KE123", "date": "2026-11-20"}, {"tracking": "..."}, {"booking": "..."}
    source: str              # calendar | mail | order | goal | chat
    aliases: tuple[str, ...] = ()
    # What someone else wrote on an event or in a mail (the booking's own name, a place): never the title or place of the item (those are
    # the code-built label and ""), only these two, shown to the owner as they are and to a model only inside a fence.
    outside_title: str = ""
    outside_place: str = ""
    # What the calendar copies said (calendars.merged_own over every copy): True = a copy proved it the owner's own, False = a copy proved
    # it is not, None = nothing proved it. None too for anything not read from a calendar. Never stored.
    copy_own: bool | None = None
    # the calendar series this event belongs to, one id per calendar copy (no title words): the owner's no to one date is a no to them all
    series: tuple[str, ...] = ()


def _calendar_copies(base: UpcomingItem, extra: UpcomingItem, aliases: tuple[str, ...]) -> UpcomingItem:
    """Two calendar copies of one event become one item. The owner's own when at least one copy proves it and no copy proves it is not
    (calendars.merged_own); its title, place, kind, time and refs then come only from a proving copy and nothing of the other copy's words is kept.
    Otherwise a label, with the words of every copy kept apart."""
    refs = {**extra.refs, **base.refs}
    own = merged_own(base.copy_own, extra.copy_own)
    if own is True:
        mine = base if base.copy_own is True else extra
        # the time and what identifies it (start, end, all-day, refs) are the proving copy's too: another copy can only be absorbed
        return UpcomingItem(key=base.key, kind=mine.kind, title=mine.title, starts_at=mine.starts_at, ends_at=mine.ends_at,
                            place=mine.place, refs=dict(mine.refs), source="calendar", aliases=aliases, copy_own=True)
    mine_base, mine_extra = base.copy_own is True, extra.copy_own is True   # (a denying copy vetoes, so these are False unless one proved it)
    return UpcomingItem(
        key=base.key, kind=base.kind, title=event_label(base.kind, clean_refs(refs)), starts_at=base.starts_at,
        ends_at=base.ends_at or extra.ends_at, place="", refs=refs, source="calendar", aliases=aliases,
        outside_title=base.outside_title or extra.outside_title or (base.title if mine_base else "") or (extra.title if mine_extra else ""),
        outside_place=base.outside_place or extra.outside_place or (base.place if mine_base else "") or (extra.place if mine_extra else ""),
        copy_own=own)


def match_title(it: Any) -> str:
    """The title two copies of one event are compared by: the event's own words when someone else wrote them (the label is the same for
    two different bookings), else the title. An UpcomingItem or a stored row."""
    get = it.get if isinstance(it, dict) else (lambda k, d="": getattr(it, k, d))
    return str(get("outside_title", "") or get("title", "") or "")


def item_when(it: dict[str, Any], tz: Any) -> str:
    """The item's day (and time, when it has one) in the owner's zone. A time whose zone is not known is said as written."""
    refs = it.get("refs") or {}
    local = datetime.fromtimestamp(float(it.get("starts_at") or 0), tz)
    own = _own_day(refs)
    if own and not refs.get("time_as_written"):
        return own   # an all-day event's own day, whatever zone its midnight was built in
    if refs.get("time_as_written"):
        return f"{local.strftime('%Y-%m-%d')} {refs['time_as_written']} ({t('time zone not known')})"
    return local.strftime("%Y-%m-%d") if refs.get("all_day") else local.strftime("%Y-%m-%d %H:%M")


def _own_day(refs: dict[str, Any]) -> str:
    """The event's own date when the item is all-day and its date is a real one, else ""."""
    if not refs.get("all_day"):
        return ""
    try:
        return date.fromisoformat(str(refs.get("date") or "")).isoformat()
    except ValueError:
        return ""


def own_when(refs: dict[str, Any]) -> str:
    """What a removed item is recognised by when its time is written without a zone (it moves with the owner's zone): an all-day item's
    own day ("YYYY-MM-DD"), or the day and the time the owner said in chat ("YYYY-MM-DD HH:MM"). "" for an instant with a zone, which
    is recognised by its start (store.is_removed)."""
    own = _own_day(refs)
    if own:
        return own
    said = re.fullmatch(r"(\d{1,2}):(\d{2})", str(refs.get("time") or ""))
    if not said:
        return ""
    try:
        day = date.fromisoformat(str(refs.get("date") or "")).isoformat()
    except ValueError:
        return ""
    return f"{day} {int(said.group(1)):02d}:{said.group(2)}"


def same_own_day(stored: dict[str, Any], found: dict[str, Any]) -> bool:
    """Identity, not a decision: the found event's own whole day is the stored item's date (the same event read in another zone)."""
    return bool(_own_day(found)) and _own_day(found) == str(stored.get("date") or "")


def _whole_days(it: UpcomingItem) -> bool:
    """An all-day phone event: its refs say so, or (a row stored before they did) it runs whole days (or has no end stored). A timed
    event, whose length is hours, is not."""
    if _own_day(it.refs):
        return True
    return not it.refs.get("all_day") and (it.ends_at is None or (it.ends_at > it.starts_at and (it.ends_at - it.starts_at) % 86400 == 0))


def _same_phone_event_day(a: UpcomingItem, b: UpcomingItem) -> bool:
    """One all-day phone event whose key was made in another zone: a phone key holds the start time as it was in the zone the phone was in
    then, so it differs after a zone change. Both are all-day phone events of the same words (the 40 characters the phone key digests) on
    the same own day. Identity from the day, never a tolerance of time; a timed event keeps the identity it has (its key)."""
    day = str(a.refs.get("date") or "")
    if not (a.key.startswith("cal:phone:") and b.key.startswith("cal:phone:") and (_own_day(a.refs) or _own_day(b.refs)) and day):
        return False
    return (_whole_days(a) and _whole_days(b) and day == str(b.refs.get("date") or "")
            and title_digest(match_title(a)[:40]) == title_digest(match_title(b)[:40]))


def normalize_title(title: str) -> str:
    """Normalize title for comparison: case and space insensitive."""
    return re.sub(r"\s+", " ", str(title or "").strip().lower())


def origin(key: str) -> str:
    """Where a key comes from: 'cal:phone' / 'cal:gcal' for a calendar source named in the event id, else the key's first part."""
    parts = str(key).split(":")
    return ":".join(parts[:2]) if parts[0] == "cal" and len(parts) > 2 else parts[0]


def different_bookings(a: UpcomingItem, b: UpcomingItem) -> bool:
    """Two mail plans with different non-empty booking references are two bookings, whatever else they share (flight, day, start, title)."""
    if a.source != "mail" or b.source != "mail":
        return False
    x = str(a.refs.get("booking") or "").upper().replace(" ", "")
    y = str(b.refs.get("booking") or "").upper().replace(" ", "")
    return bool(x) and bool(y) and x != y


def same_thing(a: UpcomingItem, b: UpcomingItem) -> bool:
    """One real-world thing, seen twice. Structure only: same key; the same flight designator and date; the same tracking number;
    or (different origins) the same start time and the same title once case and spacing are ignored."""
    if a.key == b.key:
        return True
    if different_bookings(a, b):
        return False
    if _same_phone_event_day(a, b):
        return True
    for ref in ("flight", "tracking"):
        x = str(a.refs.get(ref) or "").upper().replace(" ", "")
        y = str(b.refs.get(ref) or "").upper().replace(" ", "")
        if x and y:
            if x != y:
                return False
            if ref == "tracking" or a.refs.get("date") == b.refs.get("date"):
                return True
    if origin(a.key) != origin(b.key) and _mail_and_calendar_event(a, b) and not (a.refs.get("flight") or b.refs.get("flight")):
        # a stay, a train or an event in mail and in the calendar (Google adds them from Gmail by itself): the same start within the same
        # ten minutes, or both written for the whole of the same local day
        if abs(a.starts_at - b.starts_at) <= 600 or (a.refs.get("all_day") and b.refs.get("all_day") and a.refs.get("date") == b.refs.get("date")):
            return True
    if (origin(a.key) != origin(b.key) and _own_day(a.refs) and _own_day(a.refs) == _own_day(b.refs)
            and normalize_title(match_title(a)) == normalize_title(match_title(b))):
        return True   # two copies of one all-day event read in different zones (a phone abroad, the profile at home) are an hour or more apart; their own day is the same
    return (origin(a.key) != origin(b.key) and normalize_title(match_title(a)) == normalize_title(match_title(b))
            and abs(a.starts_at - b.starts_at) <= 600)


def _mail_and_calendar_event(a: UpcomingItem, b: UpcomingItem) -> bool:
    return {a.source, b.source} == {"mail", "calendar"}


def from_row(it: dict[str, Any]) -> UpcomingItem:
    """The stored item (a follow_items row as a dict) as an UpcomingItem."""
    return UpcomingItem(key=it["key"], kind=it["kind"], title=it["title"], starts_at=float(it["starts_at"]),
                        ends_at=it.get("ends_at"), place=it.get("place") or "", refs=it.get("refs") or {},
                        source=it.get("source") or "", aliases=tuple(it.get("aliases") or ()),
                        outside_title=it.get("outside_title") or "", outside_place=it.get("outside_place") or "",
                        series=tuple(it.get("series") or ()))


def make_chat_item(title: str, date: str, time_str: str | None = None, place: str = "",
                   what: str = "", quote: str = "", tz: ZoneInfo | None = None) -> UpcomingItem:
    """Create an upcoming item from chat look-back."""
    zone = tz or ZoneInfo("UTC")
    timed = bool(time_str and re.match(r"^\d{1,2}:\d{2}$", time_str.strip()))
    dt = datetime.strptime(f"{date} {time_str.strip()}" if timed else date, "%Y-%m-%d %H:%M" if timed else "%Y-%m-%d").replace(tzinfo=zone)
    starts_at = dt.timestamp()   # no time given: the start of the day, shown as a whole day (refs["all_day"]), never an invented hour
    slug = re.sub(r"[\W_]+", "-", title.lower()).strip("-")[:40]
    key = f"chat:{date}:{slug}" if slug else f"chat:{date}:{int(starts_at)}"
    refs = {"date": date, "what": what, "quote": quote}
    if timed:
        refs["time"] = time_str.strip()
    else:
        refs["all_day"] = "true"
    return UpcomingItem(
        key=key,
        kind="other",
        title=title.strip(),
        starts_at=starts_at,
        ends_at=None,
        place=place.strip(),
        refs=refs,
        source="chat",
    )


def extract_flight_ref(text: str) -> str | None:
    """Extract flight identifier from text (e.g. 'Flight KE 123 to Tokyo' -> 'KE123')."""
    m = FLIGHT_RE.search(text.upper())
    if m:
        return f"{m.group(1)}{m.group(2)}"
    return None


class ItemFinder:
    def __init__(self, calendar: Callable[[], Awaitable[list[dict[str, Any]]]] | None = None,
                 mail: Callable[[], Awaitable[list[dict[str, Any]]]] | None = None,
                 tz: ZoneInfo | Callable[[], ZoneInfo] | None = None, kinds: Any = None, bookings: Any = None) -> None:
        self.calendar = calendar
        self.mail = mail
        self.kinds = kinds          # event_kinds.EventKinds: the main model's judgement of the calendar events (None: nothing is judged, none followed)
        self.bookings = bookings    # event_kinds.MailBookings: the model's read of mail (kind and booking reference; None: flight numbers only)
        self._kind_map: dict[str, str] = {}
        self.judged: dict[str, str] = {}   # item key of each event of the last read the judge answered for -> its kind ("" = needs nothing)
        self.judge_failure: BaseException | None = None   # the last look's judgement failed (runner.tick tells the owner when it lasts)
        self.judge_answered = False                       # the last look's request got a usable answer
        self._mail_read: dict[str, dict[str, str]] = {}
        self.known: Callable[[str], bool] | None = None   # runner.py: is this key (or an alias of it) already a stored item?
        self._tz: ZoneInfo | Callable[[], ZoneInfo] = tz or ZoneInfo("UTC")   # a function is read at every pass: the owner's zone moves
        self._zone: ZoneInfo | None = None   # the zone of the pass that is running (find)
        self.aliases: dict[str, str] = {}
        self._seen: list[UpcomingItem] = []
        self.cancelled: list[UpcomingItem] = []
        self.seen_keys: set[str] = set()   # every calendar key the last look saw (merged or not, classified or not)
        self.calendar_ok = False           # the calendar was read without an error at the last look

    def _z(self) -> ZoneInfo:
        return self._zone or self.tz

    @property
    def tz(self) -> ZoneInfo:
        return self._tz() if callable(self._tz) else self._tz

    @tz.setter
    def tz(self, value: ZoneInfo | Callable[[], ZoneInfo]) -> None:
        self._tz = value

    def _is_duplicate(self, a: UpcomingItem, b: UpcomingItem) -> bool:
        if different_bookings(a, b):
            return False
        if same_thing(a, b):
            return True
        return normalize_title(match_title(a)) == normalize_title(match_title(b)) and abs(a.starts_at - b.starts_at) <= 600

    async def find(self, now: float) -> list[UpcomingItem]:
        """Find upcoming items starting between now and now + LOOK_AHEAD_DAYS."""
        max_start = now + LOOK_AHEAD_DAYS * 86400
        zone = self._zone = self.tz   # the owner's zone as it is now, read once for the whole pass
        raw_items: list[UpcomingItem] = []
        events_seen: list[dict[str, Any]] = []
        self.cancelled = []
        self.seen_keys = set()
        self.calendar_ok = False
        self.judged, self._kind_map, self.judge_failure, self.judge_answered = {}, {}, None, False

        # 1. Calendar events
        if self.calendar is not None:
            try:
                res = self.calendar()
                events = await res if hasattr(res, "__await__") else res
                self.calendar_ok = True
            except PartialRead as e:   # the events read are used; a partial read never says that the events it lacks are gone
                events = e.events
            except Exception:
                events = []
            events_seen = list(events)
            for ev in events:
                if now - 300 <= float(ev.get("start") or 0) <= max_start:
                    self.seen_keys.update(event_keys(ev))
            await self._judge(list(events), now)
            for ev in events:
                item = self._item_from_event(ev, now, max_start)
                if item is not None:
                    raw_items.append(item)

        # 2. Mail items (booking confirmations)
        if self.mail is not None:
            try:
                res = self.mail()
                messages = await res if hasattr(res, "__await__") else res
            except Exception:
                messages = []
            need_read = [m for m in messages if not m.get("refs")]
            if self.bookings is not None and need_read:
                try:
                    self._mail_read = await self.bookings.read([(self._mail_id(m), str(m.get("subject") or m.get("title") or ""),
                                                                 str(m.get("body") or m.get("detail") or "")) for m in need_read])
                except Exception:  # noqa: BLE001 - flight numbers only
                    self._mail_read = {}
            made = 0
            # The plans seen first are made first, and only items that are new in this pass count against the batch (a plan that already
            # is an item costs nothing: a flood of later plans with nearer dates can never keep an older one out for good).
            for msg in sorted(messages, key=lambda m: float(m.get("read_at") or 0)):
                new = self.known is None or not self.known(f"mail:{msg.get('id') or msg.get('message_key') or ''}")
                if new and made >= MAX_BATCH:
                    continue
                item = self._item_from_mail(msg, now, max_start)
                if item is not None:
                    made += 1 if new else 0
                    if msg.get("changes") == "cancels":
                        self.cancelled.append(item)
                    else:
                        raw_items.append(item)

        # Merge duplicates across sources: same normalised title (case/space-insensitive) and start within 10 min
        self._seen = [it for it in self._seen if it.starts_at >= now - 86400]
        items: list[UpcomingItem] = []
        late: list[UpcomingItem] = []   # calendar copies of an item that an earlier look already knew under another key

        for it in raw_items:
            # If this key is already an alias for another item, do not re-add (a calendar copy still adds what it proves: see `late`)
            if it.key in self.aliases:
                if it.source == "calendar":
                    late.append(it)
                continue

            # Check if it matches an item already in this batch
            match_idx = -1
            for idx, existing in enumerate(items):
                if self._is_duplicate(it, existing):
                    match_idx = idx
                    break

            if match_idx >= 0:
                first = items[match_idx]
                # A calendar event and a copy of it from elsewhere (a booking mail): the CALENDAR item is the item, whichever was seen
                # first (it is the owner's own source). The copy adds an alias and its booking reference, nothing else: its words are never
                # copied onto the calendar item.
                calendar_wins = {it.source, first.source} == {"calendar", "mail"}
                base, extra = (it, first) if calendar_wins and it.source == "calendar" else (first, it)
                if extra.key != base.key:
                    self.aliases[extra.key] = base.key
                new_aliases = (*base.aliases, extra.key, *extra.aliases)
                if calendar_wins:
                    booking = base.refs.get("booking") or extra.refs.get("booking")
                    merged = replace(base, aliases=new_aliases, refs={**base.refs, **({"booking": booking} if booking else {})})
                else:
                    merged_refs = {**extra.refs, **base.refs}
                    if base.source == "calendar" and extra.source == "calendar":
                        merged = _calendar_copies(base, extra, new_aliases)
                    else:
                        merged = UpcomingItem(
                            key=base.key,
                            kind=base.kind,
                            title=base.title,
                            starts_at=base.starts_at,
                            ends_at=base.ends_at or extra.ends_at,
                            place=base.place or extra.place,
                            refs=merged_refs,
                            source=base.source,
                            aliases=new_aliases,
                            outside_title=base.outside_title or extra.outside_title,
                            outside_place=base.outside_place or extra.outside_place,
                        )
                items[match_idx] = merged
                for s_idx, s in enumerate(self._seen):
                    if s.key == first.key:
                        self._seen[s_idx] = merged
                        break
                continue

            # Check if it matches an earlier seen primary item
            matched_seen: UpcomingItem | None = None
            for s in self._seen:
                if self._is_duplicate(it, s):
                    matched_seen = s
                    break

            if matched_seen is not None and it.key != matched_seen.key and not (it.source == "calendar" and matched_seen.source == "mail"):
                self.aliases[it.key] = matched_seen.key
                if it.source == "calendar":
                    late.append(it)
                continue
            # (a calendar event that meets a mail item seen earlier goes on: the runner decides from the stored rows, which the calendar wins)

            items.append(it)
            if not any(s.key == it.key for s in self._seen):
                self._seen.append(it)

        for copy in late:   # a copy that was skipped as already known still gives its proof (or its denial) to the item of this look
            target = self.aliases.get(copy.key)
            idx = next((i for i, x in enumerate(items) if x.source == "calendar" and (x.key == target or copy.key in x.aliases or target in x.aliases)), -1)
            if idx >= 0:
                first = items[idx]
                aliases = tuple(dict.fromkeys((*first.aliases, copy.key, *copy.aliases)))
                merged = _calendar_copies(first, copy, aliases)
                items[idx] = merged
                for s_idx, s in enumerate(self._seen):
                    if s.key == first.key:
                        self._seen[s_idx] = merged
                        break
        ser = {event_key(ev): ev["series"] for ev in events_seen if ev.get("series")}
        return [replace(it, series=tuple(sorted({ser[k] for k in (it.key, *it.aliases) if k in ser}))) for it in items]

    async def _judge(self, events: list[dict[str, Any]], now: float) -> None:
        """The judge answers for every event of the read window (shape only picks which are shown: big_events.to_judge). `judged` holds its
        answer by item key; an event it did not answer for is not judged."""
        if self.kinds is None:
            return
        try:
            self._kind_map = await self.kinds.classify(big_events.to_judge(events, now, self._z(), LOOK_AHEAD_DAYS, from_today=True), self._z(), around=events)
            self.judge_failure = getattr(self.kinds, "failure", None)
            self.judge_answered = bool(getattr(self.kinds, "answered", False))
        except Exception as e:  # noqa: BLE001 - nothing is judged
            self._kind_map, self.judge_failure = {}, e
        self.judged = {event_key(ev): self._kind_map[big_events.event_key(ev)] for ev in events if big_events.event_key(ev) in self._kind_map}

    def _item_from_event(self, ev: dict[str, Any], now: float, max_start: float) -> UpcomingItem | None:
        start = float(ev.get("start") or 0)
        if not (now - 300 <= start <= max_start):
            return None

        title = str(ev.get("title") or "").strip()
        where = str(ev.get("where") or "").strip()
        text = f"{title} {where}"
        ev_kind = big_events.kind(ev, self._z(), self._kind_map)
        if ev_kind is None:
            return None   # the judge did not say this event needs care (or was not asked): nothing is followed by shape

        flight_no = extract_flight_ref(text)
        kind = ev_kind
        refs: dict[str, str] = {"date": big_events.first_day(ev, self._z()).isoformat()}   # an all-day event's own day
        if kind == "flight" and flight_no:
            refs["flight"] = flight_no

        key = self._event_key(ev)
        aliases = tuple(k for k in event_keys(ev) if k != key)   # main's key of an all-day event: stored rows still match
        ends_at = float(ev["end"]) if ev.get("end") else None
        if ev.get("all_day") and kind != "flight":
            refs["all_day"] = "true"   # the whole day (never an invented hour): two whole-day entries of one local day are one thing (same_thing)

        proof = ev.get("own") if ev.get("own") in (True, False) else None   # only the booleans count; anything else is "not known"
        if proof is True:   # a copy proved these the owner's own words (Google: organizer and creator, on a calendar he owns; Outlook; a phone that proved it)
            return UpcomingItem(key=key, kind=kind, title=title, starts_at=start, ends_at=ends_at, place=where, refs=refs, source="calendar",
                                aliases=aliases, copy_own=True)
        # anything else (an invitation, another person's entry, an event made from mail, any calendar that does not say "own") is
        # someone else's wording: the item's title is built here, the words are kept apart
        refs = clean_refs(refs)
        return UpcomingItem(key=key, kind=kind, title=event_label(kind, refs), starts_at=start, ends_at=ends_at, place="", refs=refs,
                            source="calendar", aliases=aliases, outside_title=title, outside_place=where, copy_own=proof)

    @staticmethod
    def _event_key(ev: dict[str, Any]) -> str:
        return event_key(ev)

    @staticmethod
    def _mail_id(msg: dict[str, Any]) -> str:
        return str(msg.get("id") or msg.get("message_id") or f"{msg.get('subject') or ''}:{int(float(msg.get('starts_at') or msg.get('start') or 0))}")

    def _item_from_mail(self, msg: dict[str, Any], now: float, max_start: float) -> UpcomingItem | None:
        subject = str(msg.get("subject") or msg.get("title") or "").strip()
        body = str(msg.get("body") or msg.get("detail") or "").strip()
        text = f"{subject} {body}"

        row_refs = msg.get("refs")
        if isinstance(row_refs, dict) and row_refs:
            start = float(msg.get("starts_at") or msg.get("start") or 0)
            if not (now - 300 <= start <= max_start):
                return None
            dt = datetime.fromtimestamp(start, self._z())
            refs = clean_refs(row_refs)   # only values with their own shape: the mail's words are never a ref
            refs.setdefault("date", dt.strftime("%Y-%m-%d"))
            kind = str(msg.get("kind") or ("flight" if refs.get("flight") else "other"))
            if kind not in KIND_WORDS:
                kind = "other"
            ends_at = float(msg["ends_at"]) if msg.get("ends_at") else None
            mid = str(msg.get("id") or msg.get("message_key") or f"{subject}:{int(start)}")
            return UpcomingItem(
                key=f"mail:{mid}",
                kind=kind,
                title=mail_title(kind, refs),   # built here, never the mail's subject or the model's words
                starts_at=start,
                ends_at=ends_at,
                place="",                       # the mail's place stays in mail_plans (shown fenced, or on a card)
                refs=refs,
                source="mail",
                outside_title=button_text(subject)[:TITLE_MAX],   # the booking's own name, for the owner; a model reads it only in a fence
            )

        # Check for flight or booking information
        start = float(msg.get("starts_at") or msg.get("start") or msg.get("date") or 0)
        if start <= 0:
            # Try to use message timestamp if no starts_at provided
            start = float(msg.get("created_at") or msg.get("ts") or now)

        read = self._mail_read.get(self._mail_id(msg)) or {}   # the model's read of this mail (event_kinds.MailBookings), if any
        # a flight-number-like code in the text is a cue only (handed to the model with the mail): it makes a flight item when the
        # model's read says this mail is a flight, and never overrides its reading of a parcel
        flight_no = extract_flight_ref(text) if read.get("kind") == "flight" else None
        parcel = read.get("kind") == "parcel" and bool(read.get("tracking")) and bool(read.get("url"))
        if parcel:   # the order may be days old when it ships: its window is the parcel's own
            if not (now - PARCEL_DAYS * 86400 <= start <= max_start):
                return None
        elif not (now - 300 <= start <= max_start):
            return None

        refs: dict[str, str] = {}
        ends_at = float(msg["ends_at"]) if msg.get("ends_at") else None
        dt = datetime.fromtimestamp(start, self._z())
        date_str = dt.strftime("%Y-%m-%d")

        if flight_no:
            refs["flight"] = flight_no
            refs["date"] = date_str
            kind = "flight"
        elif parcel:
            refs.update({"tracking": read["tracking"], "carrier": read.get("carrier", ""), "url": read["url"], "date": date_str})
            kind = "parcel"
            ends_at = start + PARCEL_DAYS * 86400
        else:
            if read.get("flight"):
                refs["flight"], refs["date"], kind = read["flight"], date_str, "flight"
            elif read.get("booking") and read.get("kind") != "other":
                refs["booking"], refs["date"] = read["booking"], date_str
                kind = read["kind"] if read["kind"] in ("stay", "trip") else "other"
            else:
                return None

        mid = str(msg.get("id") or msg.get("message_id") or f"{subject}:{int(start)}")
        if kind != "parcel":
            refs = clean_refs(refs)
        else:
            refs = {**clean_refs(refs), "carrier": re.sub(r"[^\w .-]", "", str(refs.get("carrier") or ""))[:30],
                    "url": str(refs.get("url") or "") if re.fullmatch(r"https://\S{1,300}", str(refs.get("url") or "")) else ""}
        return UpcomingItem(
            key=f"mail:{mid}",
            kind=kind,
            title=mail_title(kind, refs),
            starts_at=start,
            ends_at=ends_at,
            place="",
            refs=refs,
            source="mail",
        )
