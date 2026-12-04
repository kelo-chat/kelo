"""The trip card under a message (card p-trip-card): the trip the agent is telling, set out as one card. The model only NAMES the stored
bookings the trip consists of (the id its entry shows, a booking reference, or a flight and its day) and writes one note line; the
server builds every leg from what is stored: the mail plan as it stands (a confirmed change folded in, an open claim only a flag), the
follow item made from it, and the last good reading of its flight check. Nothing on the card is a model's copy of a fact.

Who reads what: the card is for the human. A leg's `name` is the booking's own name (the follow item's outside_title, or the plan's own
words cleaned the same way); a model never gets it: the tool's answer, the errors and the writer's list hold the code-built `label`
(kind word, a flight's designator, the day). The card is kept in message_trips and read only by GET /api/messages.

GET /api/messages adds "trip" to the agent message: {"legs": [leg], "note": str}; a leg is
{"name", "label", "kind", "flight", "from", "to", "from_code", "to_code", "depart_local", "depart_zone", "depart_zone_label",
 "arrive_local", "arrive_zone", "arrive_zone_label", "date_only": bool, "day_shift": int, "duration_min": int|null, "reference",
 "cancelled": bool, "unconfirmed": bool, "status": {...}|null, "from_mail": {"sender", "mail_at"}|null}."""

from __future__ import annotations

import json
import re
import time
from datetime import datetime
from email.utils import parseaddr
from typing import Any, Callable
from zoneinfo import ZoneInfo

from .button_text import button_text
from .comparison import NOTE_MAX, _clip
from .follow.flight_rules import STATUS_CODES, clean_value, parse_iso
from .follow.items import TITLE_MAX
from .follow.sources.flight_page import display_host
from .i18n import t
from .mail_plans import address_of, clean_refs, mail_title, norm_ref
from .tool_error import ToolError

SCHEMA = """
CREATE TABLE IF NOT EXISTS message_trips (
    message_id INTEGER PRIMARY KEY, card TEXT NOT NULL, created_at REAL NOT NULL);
"""
SENDER_MAX = 60


class TripCardError(ValueError):
    """Shown to the agent as it is: it never holds a word of a mail or an invitation."""


def _zone(name: str) -> ZoneInfo | None:
    try:
        return ZoneInfo(name) if name else None
    except Exception:  # noqa: BLE001 - an unknown zone is no zone
        return None


def _label_of(kind: str, flight: str, day: str) -> str:
    return mail_title(kind, {"flight": flight, "date": day})


def _day_shift(start_local: str, end_local: str) -> int:
    try:
        a = datetime.strptime(start_local[:10], "%Y-%m-%d").date()
        b = datetime.strptime(end_local[:10], "%Y-%m-%d").date()
    except ValueError:
        return 0
    return max(0, (b - a).days)


class TripCards:
    def __init__(self, store: Any, plans: Any = None, follow: Any = None, tz: Callable[[], Any] | None = None,
                 clock: Callable[[], float] = time.time) -> None:
        self.store, self.plans, self.follow, self.tz, self.clock = store, plans, follow, tz or (lambda: ZoneInfo("UTC")), clock
        store._db.executescript(SCHEMA)

    # ------------------------------------------------------------------------------------------------ kept cards
    def attach(self, message_id: int, card: dict[str, Any]) -> None:
        self.store._run("INSERT OR REPLACE INTO message_trips(message_id, card, created_at) VALUES(?,?,?)",
                        (message_id, json.dumps(card, ensure_ascii=False), self.clock()))

    def attach_in(self, db: Any, message_id: int, card: dict[str, Any]) -> None:
        """The same, in a write that is already open (Store.add_message `also`): no commit here."""
        db.execute("INSERT OR REPLACE INTO message_trips(message_id, card, created_at) VALUES(?,?,?)",
                   (int(message_id), json.dumps(card, ensure_ascii=False), self.clock()))

    def for_messages(self, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """GET /api/messages rows with "trip" on the agent messages that have a card."""
        ids = [m["id"] for m in rows if m.get("role") == "assistant"]
        if not ids:
            return rows
        found = {r["message_id"]: r for r in self.store._all(
            f"SELECT * FROM message_trips WHERE message_id IN ({','.join('?' * len(ids))})", tuple(ids))}
        if not found:
            return rows
        out = []
        for m in rows:
            r = found.get(m["id"])
            if r:
                try:
                    m = {**m, "trip": json.loads(r["card"])}
                except ValueError:
                    pass
            out.append(m)
        return out

    # ------------------------------------------------------------------------------------------------ resolving a selector
    def _plan_keys(self) -> list[str]:
        if self.plans is None:
            return []
        return [r["message_key"] for r in self.plans.store._all("SELECT message_key FROM mail_plans WHERE status = 'plan' ORDER BY rowid")]

    def _plan(self, key: str) -> dict[str, Any] | None:
        return self.plans.plan_now(key) if self.plans is not None else None

    def _resolve(self, sel: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        """("plan", the plan as it stands) or ("item", the follow item) for exactly one stored booking, by the rule MailPlans uses (a
        reference; or the same flight AND the same local day; an id as an entry shows it). Never a title, never the flight alone."""
        item = str(sel.get("item") or "").strip()
        reference = norm_ref(sel.get("reference"))
        flight = norm_ref(sel.get("flight"))
        date = str(sel.get("date") or "").strip()
        if item:
            if self.follow is not None and ":" in item:
                row = self.follow.get_item(item)
                if row is not None:
                    key = self.plans.plan_key_of([row["key"], *(row.get("aliases") or [])]) if self.plans is not None else ""
                    if key and self._plan(key):
                        return "plan", self._plan(key)  # type: ignore[return-value]
                    return "item", row
            hits = [k for k in self._plan_keys() if k == item or k.rsplit(":", 1)[-1] == item]
            if len(hits) == 1:
                return "plan", self._plan(hits[0])  # type: ignore[return-value]
            if len(hits) > 1:
                raise TripCardError("two stored bookings match that id; give its reference, or its flight and day")
            raise TripCardError("no stored booking matches that id; a trip card shows only stored bookings")
        if reference:
            hits = [k for k in self._plan_keys() if norm_ref((self._plan(k) or {}).get("refs", {}).get("booking")) == reference]
        elif flight and re.fullmatch(r"\d{4}-\d{2}-\d{2}", date):
            hits = [k for k in self._plan_keys() if norm_ref((self._plan(k) or {}).get("refs", {}).get("flight")) == flight
                    and str((self._plan(k) or {}).get("start_local") or "")[:10] == date]
        else:
            raise TripCardError("name each booking by its id, its reference, or its flight and day (a flight alone is not enough)")
        if len(hits) == 1:
            return "plan", self._plan(hits[0])  # type: ignore[return-value]
        if len(hits) > 1:
            raise TripCardError("two stored bookings match; give the id its entry shows")
        raise TripCardError("no stored booking matches; a trip card shows only stored bookings")

    # ------------------------------------------------------------------------------------------------ one leg
    def _follow_item_of(self, plan_key: str) -> dict[str, Any] | None:
        if self.follow is None:
            return None
        want = f"mail:{plan_key}"
        for it in self.follow.list_items():
            if it["key"] == want or want in (it.get("aliases") or []):
                return it
        return None

    def _status(self, item: dict[str, Any] | None, depart_zone: str) -> dict[str, Any] | None:
        """The flight's status from the last good reading of its check, each value re-passed through its shape; the host only from the page
        that reading came from (a tracker or a board reading has none)."""
        if item is None or self.follow is None:
            return None
        for ch in self.follow.list_checks(item_key=item["key"]):
            if ch["kind"] != "flight_status":
                continue
            r = self.follow.last_reading(ch["id"], ok_only=True)
            if not r:
                continue
            f = r["fields"]
            code = clean_value("status", f.get("status"))
            out: dict[str, Any] = {"code": code if code in STATUS_CODES and code != "unknown" else "",
                                   "gate": clean_value("gate", f.get("gate")) or "", "terminal": clean_value("terminal", f.get("terminal")) or "",
                                   "time": "", "time_kind": "", "host": display_host(r.get("page") or "") if r.get("page") else "",
                                   "checked_at": float(r["at"])}
            for kind, name in (("actual", "actual_departure"), ("expected", "estimated_departure")):
                raw = clean_value(name, f.get(name))
                if not raw:
                    continue
                when = parse_iso(raw)
                if when is not None and when.tzinfo is not None:
                    zone = _zone(depart_zone)
                    if zone is None:
                        continue   # no zone of the departure: an instant is not shown as a local time
                    out["time"] = when.astimezone(zone).strftime("%Y-%m-%d %H:%M")
                else:
                    out["time"] = raw.replace("T", " ")[:16]
                out["time_kind"] = kind
                break
            if out["code"] or out["gate"] or out["terminal"] or out["time"]:
                return out
        return None

    def _leg_of_plan(self, plan: dict[str, Any]) -> dict[str, Any]:
        refs = plan.get("refs") or {}
        clean = clean_refs(refs)
        kind = str(plan.get("kind") or "")
        start_local, end_local = str(plan.get("start_local") or ""), str(plan.get("end_local") or "")
        sz, ez = str(plan.get("start_zone") or ""), str(plan.get("end_zone") or "")
        flight = clean.get("flight", "") if kind == "flight" else ""
        row = self._follow_item_of(plan["id"])
        calendar_owned = row is not None and str(row.get("source") or "") == "calendar"
        if calendar_owned:   # the calendar's item: not the mail's name (the calendar's own words are shown as its label here)
            name = _label_of(kind, flight, start_local[:10])
        else:
            name = str((row or {}).get("outside_title") or "") or button_text(plan.get("subject") or "")[:TITLE_MAX] or _label_of(kind, flight, start_local[:10])
        duration = None
        if sz and ez and plan.get("ends_at") is not None and float(plan["ends_at"]) > float(plan["starts_at"]):
            duration = int((float(plan["ends_at"]) - float(plan["starts_at"])) // 60)

        def label_of_zone(zone: str, stamp: float | None) -> str:
            z = _zone(zone)
            return datetime.fromtimestamp(float(stamp), z).strftime("%Z") if z is not None and stamp is not None else ""
        sender = str(plan.get("sender") or "")
        shown = parseaddr(sender)[0].strip() or address_of(sender)
        return {"name": name, "label": _label_of(kind, flight, start_local[:10]), "kind": kind, "flight": flight,
                "from": clean.get("from", ""), "to": clean.get("to", ""), "from_code": "", "to_code": "",
                "depart_local": start_local, "depart_zone": sz, "depart_zone_label": label_of_zone(sz, plan.get("starts_at")),
                "arrive_local": end_local, "arrive_zone": ez, "arrive_zone_label": label_of_zone(ez, plan.get("ends_at")),
                "date_only": bool(start_local) and len(start_local) <= 10, "day_shift": _day_shift(start_local, end_local) if end_local else 0,
                "duration_min": duration, "reference": clean.get("booking", ""),
                "cancelled": plan.get("changes") == "cancels" or str((row or {}).get("state") or "") == "cancelled",
                "unconfirmed": bool(self.plans.open_claims_of(plan["id"])) if self.plans is not None else False,
                "status": self._status(row, sz),
                "from_mail": {"sender": button_text(shown)[:SENDER_MAX], "mail_at": float(plan.get("mail_at") or 0)}}

    def _leg_of_item(self, it: dict[str, Any]) -> dict[str, Any]:
        zone = self.tz()
        key = getattr(zone, "key", "") or ""
        refs = clean_refs(it.get("refs") or {})
        kind = str(it.get("kind") or "")
        day = datetime.fromtimestamp(float(it["starts_at"]), zone).strftime("%Y-%m-%d")
        all_day = bool((it.get("refs") or {}).get("all_day"))
        own = str(it.get("source") or "") == "chat"   # what the owner told in chat is his own words; an invitation or a mail is not
        flight = refs.get("flight", "") if kind == "flight" else ""
        label = _label_of(kind, flight, day)
        name = str(it.get("outside_title") or "") or (button_text(it.get("title") or "")[:TITLE_MAX] if own else label)

        def local(stamp: float | None) -> str:
            return "" if stamp is None else datetime.fromtimestamp(float(stamp), zone).strftime("%Y-%m-%d" if all_day else "%Y-%m-%d %H:%M")
        end = it.get("ends_at")
        return {"name": name, "label": label, "kind": kind, "flight": flight, "from": "", "to": "", "from_code": "", "to_code": "",
                "depart_local": local(it["starts_at"]), "depart_zone": key, "depart_zone_label": datetime.fromtimestamp(float(it["starts_at"]), zone).strftime("%Z"),
                "arrive_local": local(end), "arrive_zone": key if end is not None else "",
                "arrive_zone_label": datetime.fromtimestamp(float(end), zone).strftime("%Z") if end is not None else "",
                "date_only": all_day, "day_shift": _day_shift(local(it["starts_at"]), local(end)) if end is not None else 0,
                "duration_min": int((float(end) - float(it["starts_at"])) // 60) if end is not None and not all_day and float(end) > float(it["starts_at"]) else None,
                "reference": refs.get("booking", ""), "cancelled": str(it.get("state") or "") == "cancelled", "unconfirmed": False,
                "status": self._status(it, key), "from_mail": None}

    # ------------------------------------------------------------------------------------------------ the card
    def build(self, legs: Any, note: Any) -> dict[str, Any]:
        """The card for the named stored bookings; TripCardError (text for the agent, no word of a mail) when one cannot be named."""
        if not isinstance(legs, list) or not [x for x in legs if isinstance(x, dict)]:
            raise TripCardError("legs: name each stored booking of the trip (its id, its reference, or its flight and day)")
        out = []
        for sel in [x for x in legs if isinstance(x, dict)]:
            what, row = self._resolve(sel)
            leg = self._leg_of_plan(row) if what == "plan" else self._leg_of_item(row)
            if leg["label"] not in [x["label"] for x in out] or leg["depart_local"] not in [x["depart_local"] for x in out]:
                out.append(leg)
        return {"legs": out, "note": _clip(note, NOTE_MAX)}


def _labels(card: dict[str, Any]) -> str:
    return "; ".join(f"{x['label']}" for x in card["legs"])


def trip_tools(cards: TripCards, pending: dict[str, dict[str, Any]], current_turn: Callable[[], Any],
               emit_ui: Callable[[dict[str, Any]], Any]) -> list[Any]:
    """show_trip for the chat agent: the card goes under the message the turn ends with (turn_engine)."""
    from .agent import Tool

    async def show_trip(args: dict[str, Any]) -> str:
        turn = current_turn() or {}
        if not turn.get("turn_id"):
            return ToolError("Error: a trip card can only go with a chat reply.")
        try:
            card = cards.build(args.get("legs"), args.get("note"))
        except TripCardError as e:
            return ToolError(f"Error: {e}")
        pending[str(turn["turn_id"])] = card
        await emit_ui({"type": "trip"})
        return (f"The card goes under the message you are writing, with: {_labels(card)}. Say the trip in words too, briefly; do not repeat "
                "every time and place of the card.")

    return [Tool("show_trip", SHOW_TRIP_TEXT, SHOW_TRIP_SCHEMA, show_trip)]


def writer_trip_tool(cards: TripCards, slot: dict[str, Any]) -> Any:
    """show_trip for the writer of a notice: the card is kept in `slot` and goes with the message (situation.py)."""
    from .agent import Tool

    async def show_trip(args: dict[str, Any]) -> str:
        try:
            slot["trip"] = cards.build(args.get("legs"), args.get("note"))
        except TripCardError as e:
            return ToolError(f"Error: {e}")
        return f"The card goes under your message, with: {_labels(slot['trip'])}. Say the trip in words too, briefly."

    return Tool("show_trip", SHOW_TRIP_TEXT, SHOW_TRIP_SCHEMA, show_trip)


SHOW_TRIP_TEXT = ("Put the trip you are telling under your message as one card. Name each stored booking it consists of (the id its entry "
                  "shows, its reference, or its flight and date). The card shows only the stored facts; you write one note line.")
SHOW_TRIP_SCHEMA = {"type": "object", "properties": {
    "legs": {"type": "array", "description": "the stored bookings of the trip, in order", "items": {"type": "object", "properties": {
        "item": {"type": "string", "description": "the id a booking entry or the follow list shows"},
        "reference": {"type": "string", "description": "the booking reference"},
        "flight": {"type": "string", "description": "the flight number (with date)"},
        "date": {"type": "string", "description": "YYYY-MM-DD, the local day of the flight"}}}},
    "note": {"type": "string", "description": "one line: what to check or remember"}}, "required": ["legs"]}
