"""Pure rules for what flight-status changes Kelo tells, their stable fingerprints, and the shapes of the flight facts.

The thresholds come from the flight tracker connector's notes kept as reference material (CONNECTOR.md, not in the repo)
and are named where they are used. Only structured values reach the state: free page text is cut to a shape here (clean_value)."""

from __future__ import annotations

import copy
import re
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime, timezone, tzinfo
from typing import Any

from ..agent.fence import _INVISIBLE
from ..i18n import N_, t
from .items import FLIGHT_RE

# CONNECTOR.md:66 "Stay silent ... a departure gate change qualifies only within 24 hours of departure" and L72/L78-80: "From 90 minutes
# before departure, send each change on the run that finds it. Earlier than that, send at most one departure gate alert per leg per hour."
GATE_WINDOW_SECONDS = 24 * 3600
GATE_FREQUENT_SECONDS = 90 * 60
GATE_COOLDOWN_SECONDS = 3600
# CONNECTOR.md:72 "The first delay estimate of 30 minutes or more qualifies. ... differs by 60 minutes or more from the last notified estimate."
# The same 30 minutes is the size of a time change (Kelo Bot's decision Q2, 2026-11-27: the connector notes' number, from the booked departure).
DELAY_MIN_THRESHOLD = 30
DELAY_DIFF_THRESHOLD = 60

# The fields a flight source may give (the page, the tracker and the board all map to these names; FlightTells reads only these).
FLIGHT_FACTS = (
    "scheduled_departure", "estimated_departure", "actual_departure",
    "scheduled_arrival", "estimated_arrival", "actual_arrival",
    "status", "cancelled", "cancel_confirmed", "diverted",
    "departure_airport", "arrival_airport", "terminal", "gate",
    "flight_number", "aircraft_type",
)
TIME_FIELDS = frozenset(f for f in FLIGHT_FACTS if f.endswith(("_departure", "_arrival")))
# Kelo's own status codes: the page's words are mapped to one of these by the reader (flight_page.py); anything else is "unknown".
STATUS_CODES = frozenset({"scheduled", "delayed", "departed", "landed", "cancelled", "diverted", "unknown"})

# A gate or terminal: one to four digits with at most one capital letter on each side (a letter names a pier or concourse), or one
# capital letter alone. Four is the digit count of a flight number (items.FLIGHT_RE). It holds no phone number, no word, no long run.
_GATE_SHAPE = re.compile(r"(?:[A-Z]-?)?[0-9]{1,4}(?:-?[A-Z])?|[A-Z]")
_LETTER_DIGIT_GAP = re.compile(r"(?<=[^\W\d_])\s+(?=\d)|(?<=\d)\s+(?=[^\W\d_])")
_AIRPORT_CODE = re.compile(r"[A-Z]{3}")                          # a location code
_AIRCRAFT = re.compile(r"[A-Z0-9]{2,4}")                         # a type designator


def clean_text(raw: str) -> str:
    """NFKC; control characters become spaces, format and direction characters are dropped (fence._INVISIBLE); spaces collapsed."""
    out: list[str] = []
    for ch in unicodedata.normalize("NFKC", raw):
        cat = unicodedata.category(ch)
        if cat == "Cc":
            out.append(" ")
        elif cat != "Cf" and ord(ch) not in _INVISIBLE:
            out.append(ch)
    return " ".join("".join(out).split())


def clean_value(field_name: str, raw: Any) -> str | None:
    """The value of one fact in its shape, or None when it has none. Shapes are formats, not word lists."""
    if raw is None or isinstance(raw, bool):
        return None
    if field_name == "status":
        s = clean_text(str(raw)).casefold()
        return s if s in STATUS_CODES else "unknown"
    s = clean_text(str(raw))
    if not s:
        return None
    if field_name in ("gate", "terminal"):
        s = _LETTER_DIGIT_GAP.sub("", s).upper()
        return s if _GATE_SHAPE.fullmatch(s) else None
    if field_name in ("departure_airport", "arrival_airport"):
        return s if _AIRPORT_CODE.fullmatch(s) else None
    if field_name == "flight_number":
        m = FLIGHT_RE.fullmatch(s.upper())
        return f"{m.group(1)}{m.group(2)}" if m else None
    if field_name == "aircraft_type":
        return s if _AIRCRAFT.fullmatch(s) else None
    if field_name in TIME_FIELDS:
        return s if parse_iso(s) is not None else None
    return None


def parse_iso(val: Any) -> datetime | None:
    if not isinstance(val, str) or not val.strip():
        return None
    try:
        return datetime.fromisoformat(val.strip())
    except ValueError:
        return None


def _delay_band(minutes: int) -> str:
    if minutes < DELAY_MIN_THRESHOLD:
        return "none"
    if minutes < 60:
        return "30"
    if minutes < 120:
        return "60"
    return "120"


_BAND_RANK = {"none": 0, "30": 1, "60": 2, "120": 3}


@dataclass
class FlightWatchState:
    """What Kelo has told and knows about one flight. Stored as the check's `told` JSON (to_told / from_told)."""

    booked_departure: float | None = None    # the item's own start (the booking), epoch seconds
    booked_local: str | None = None          # the first zoneless scheduled departure, when the page gives zoneless times
    known: dict[str, Any] = field(default_factory=dict)       # the last told (or first seen) value of each FLIGHT_FACTS field
    told_count: dict[str, int] = field(default_factory=dict)  # per kind, how many tells were sent (the fingerprint's count)
    last_fp: dict[str, str] = field(default_factory=dict)     # per kind, the last fingerprint sent
    delay_band: str | None = None
    delay_min: int | None = None             # the minutes of the last told delay estimate (never in a fingerprint)
    gate_told_at: float | None = None
    last_gate: str | None = None             # the last gate Kelo told
    cancel_seen: bool = False                # an unconfirmed cancelled flag, read again at the next band
    problem_told: bool = False
    arrival_at: float | None = None          # the arrival the last reading gave (epoch): the end of a flight with no end known
    cancel_reads: int = 0                    # the cancelled flags in a row that no page confirmed (a page is searched at every third)
    cancel_quote: str = ""                   # the words a status page gave for the cancellation told last: the page is asked whether its row still holds them

    @classmethod
    def from_told(cls, told: dict[str, Any] | None, booked_departure: float | None = None) -> FlightWatchState:
        """The state from the stored JSON. The booked departure is the item's start, always. Also reads the shape of the
        earlier revision (facts and delay state at the top level), so a check saved then keeps working."""
        told = dict(told or {})
        known = dict(told.get("known") or {})
        known.update({k: v for k, v in dict(told.get("facts") or {}).items() if k not in known})
        known.update({k: told[k] for k in FLIGHT_FACTS if k in told and k not in known})
        return cls(
            booked_departure=float(booked_departure) if booked_departure is not None else None,
            booked_local=told.get("booked_local") or None,
            known=known,
            told_count={str(k): int(v) for k, v in dict(told.get("told_count") or {}).items()},
            last_fp={str(k): str(v) for k, v in dict(told.get("last_fp") or {}).items()},
            delay_band=told.get("delay_band"),
            delay_min=None if told.get("delay_min") is None else int(told["delay_min"]),
            gate_told_at=None if told.get("gate_told_at") is None else float(told["gate_told_at"]),
            last_gate=told.get("last_gate") or None,
            cancel_seen=bool(told.get("cancel_seen")),
            problem_told=bool(told.get("problem_told")),
            arrival_at=None if told.get("arrival_at") is None else float(told["arrival_at"]),
            cancel_reads=int(told.get("cancel_reads") or 0),
            cancel_quote=str(told.get("cancel_quote") or ""),
        )

    def to_told(self) -> dict[str, Any]:
        return {
            "booked_departure": self.booked_departure, "booked_local": self.booked_local, "known": dict(self.known),
            "told_count": dict(self.told_count), "last_fp": dict(self.last_fp), "delay_band": self.delay_band,
            "delay_min": self.delay_min, "gate_told_at": self.gate_told_at, "last_gate": self.last_gate,
            "cancel_seen": self.cancel_seen, "problem_told": self.problem_told, "arrival_at": self.arrival_at,
            "cancel_reads": self.cancel_reads, "cancel_quote": self.cancel_quote,
        }


@dataclass(frozen=True)
class Outcome:
    tells: list[tuple[str, str]]          # (fingerprint, message line) for each change to tell now
    cancel_confirmed: bool                # the reading confirms a cancellation (the item ends when two readings in a row do)
    told_state: FlightWatchState          # the state once the tells are sent
    quiet_state: FlightWatchState         # the state with only the silent updates (what is kept when nothing is sent)
    operating_again: bool = False         # a cancellation told earlier is withdrawn: the reading shows the flight operating


def _grounded(reading: dict[str, Any]) -> bool:
    """The reading holds at least one fact of the flight's own row besides its flags, status and number."""
    skip = {"flight_number", "status", "cancelled", "cancel_confirmed", "diverted"}
    return any(reading.get(k) not in (None, "") for k in FLIGHT_FACTS if k not in skip)


def shows_operating(reading: dict[str, Any]) -> bool:
    """The reading shows the flight operating: the page says it is not cancelled, or gives a status that only an operating flight has."""
    return reading.get("cancelled") is False or reading.get("status") in ("scheduled", "delayed", "departed", "landed")


class FlightTells:
    """Evaluates one reading against the booked departure and the last told state."""

    def evaluate(self, state: FlightWatchState, reading: dict[str, Any], *, now: float, departure: float,
                 tz: tzinfo = timezone.utc, zone: tzinfo | None = None, from_page: bool = False) -> Outcome:
        """`zone` is the item's departure zone (refs start_zone), when it has one: a zoneless page time is read in it (see clock_of)."""
        s = copy.deepcopy(state)      # the told state
        q = copy.deepcopy(state)      # the silent updates only
        tells: list[tuple[str, str]] = []
        operating_again = False

        def quiet(fn: Any) -> None:
            fn(s)
            fn(q)

        def tell(kind: str, value: str, msg: str) -> None:
            n = s.told_count.get(kind, 0) + 1
            fp = f"{kind}:{n}:{value}"
            s.told_count[kind] = n
            s.last_fp[kind] = fp
            tells.append((fp, msg))

        def fmt(dt: datetime) -> str:
            local = dt.astimezone(tz) if dt.tzinfo is not None else dt
            dep_day = datetime.fromtimestamp(departure, tz).date()
            text = local.strftime("%H:%M") if local.date() == dep_day else local.strftime("%Y-%m-%d %H:%M")
            return text if dt.tzinfo is not None else f"{text} ({t('time zone not known')})"

        def booked_for(dt: datetime) -> datetime | None:
            """The booked departure in the same kind of clock as dt (aware: the epoch; zoneless: the first zoneless read)."""
            if dt.tzinfo is not None:
                return datetime.fromtimestamp(s.booked_departure, timezone.utc) if s.booked_departure is not None else None
            return parse_iso(s.booked_local)

        known = s.known
        side = None   # the offset of a zoned departure-side time in this reading: a zoneless time on that side takes it
        for name in ("scheduled_departure", "estimated_departure", "actual_departure"):
            zoned = parse_iso(reading.get(name))
            if zoned is not None and zoned.tzinfo is not None:
                side = zoned.tzinfo
                break

        def clock_of(raw: Any) -> datetime | None:
            """A page time as an aware time: its own zone, else the item's zone, else the offset of a zoned time on the same side. A zoneless
            time with none of those stays zoneless: it is compared only with a zoneless time, never with the epoch or a zoned one."""
            when = parse_iso(raw)
            if when is None or when.tzinfo is not None:
                return when
            in_zone = zone if zone is not None else side
            return when.replace(tzinfo=in_zone) if in_zone is not None else when

        sched = clock_of(reading.get("scheduled_departure"))
        est = clock_of(reading.get("estimated_departure") or reading.get("actual_departure"))

        # 1. Schedule against the booked departure (CONNECTOR.md:66 "Compare schedule changes with the booked baseline")
        if sched is not None:
            if sched.tzinfo is None and s.booked_local is None:
                quiet(lambda x: setattr(x, "booked_local", sched.isoformat()))
            ref = booked_for(sched)
            if ref is not None:
                sched_text = sched.isoformat()
                if abs((sched - ref).total_seconds()) / 60 >= DELAY_MIN_THRESHOLD and sched_text != known.get("scheduled_departure"):
                    tell("schedule", sched_text, t("Departure {old} -> {new}", old=fmt(ref), new=fmt(sched)))
                    s.known["scheduled_departure"] = sched_text
                elif abs((sched - ref).total_seconds()) / 60 < DELAY_MIN_THRESHOLD:
                    quiet(lambda x: x.known.__setitem__("scheduled_departure", sched_text))

        # 2. Delay bands (CONNECTOR.md:72): the estimate against the schedule, or against the booking when the page gives no schedule
        if est is not None:
            base = sched if sched is not None else booked_for(est)
            if base is not None and (base.tzinfo is None) == (est.tzinfo is None):
                delay_min = round((est - base).total_seconds() / 60)
                band = _delay_band(delay_min)
                prev_band, prev_min = s.delay_band, s.delay_min
                if prev_band is None:
                    qualifies = band != "none"
                elif band == "none":
                    qualifies = prev_band != "none"
                elif _BAND_RANK[band] > _BAND_RANK[prev_band]:
                    qualifies = True
                else:
                    qualifies = prev_min is not None and abs(delay_min - prev_min) >= DELAY_DIFF_THRESHOLD
                if qualifies:
                    if band == "none":
                        msg = t("Flight delay cleared ({minutes} min)", minutes=delay_min)
                    else:
                        msg = t("Flight delayed {minutes} min", minutes=delay_min)
                    tell("delay", band, msg)
                    s.delay_band, s.delay_min = band, delay_min

        # 3. Cancellation: told only when the source confirms it (the flag and its own words agree); otherwise read again
        cancelled = reading.get("cancelled") is True
        confirmed = cancelled and reading.get("cancel_confirmed") is True
        if confirmed:
            if not known.get("cancelled"):
                # a status page's cancellation is told as what the page shows; it never ends the item (runner.py)
                tell("cancel", "cancelled", t("The status page shows the flight as cancelled") if from_page else t("Flight cancelled"))
                s.known["cancelled"] = True
                s.cancel_quote = str(reading.get("cancel_quote") or "")
        elif cancelled:
            quiet(lambda x: setattr(x, "cancel_seen", True))
        elif known.get("cancelled") and shows_operating(reading) and reading.get("cancel_still_shown") is not True and _grounded(reading):
            # the booked-day row is grounded by at least one fact, shows no cancellation and no longer holds the passage told before
            tell("operating", "again", t("The status page now shows the flight operating again"))
            s.known["cancelled"] = False
            s.cancel_quote = ""
            operating_again = True

        # 4. Diversion
        if reading.get("diverted") is True:
            if not known.get("diverted"):
                tell("divert", "diverted", t("Flight diverted"))
                s.known["diverted"] = True

        # 5. Terminal, airports, aircraft: a first assignment is silent (CONNECTOR.md:82), a change is told
        for name, label in (("departure_airport", N_("Departure airport")), ("arrival_airport", N_("Arrival airport")),
                            ("terminal", N_("Terminal")), ("aircraft_type", N_("Aircraft"))):
            new_v = clean_value(name, reading.get(name))
            if new_v is None:
                continue
            old_v = known.get(name)
            if not old_v:
                quiet(lambda x, n=name, v=new_v: x.known.__setitem__(n, v))
            elif new_v != old_v:
                tell(name, new_v, t("{field}: {old} -> {new}", field=t(label), old=old_v, new=new_v))
                s.known[name] = new_v

        # 6. Gate (CONNECTOR.md:66-80): only within 24 hours; from 90 minutes each change; before that one an hour, the newest
        new_gate = clean_value("gate", reading.get("gate"))
        if new_gate is not None:
            known_gate = known.get("gate")
            if not known_gate:
                quiet(lambda x: x.known.__setitem__("gate", new_gate))
            elif new_gate != known_gate:
                to_dep = departure - now
                if to_dep > GATE_WINDOW_SECONDS:
                    quiet(lambda x: x.known.__setitem__("gate", new_gate))        # silent, and kept as the gate now
                elif new_gate == s.last_gate:
                    quiet(lambda x: x.known.__setitem__("gate", new_gate))        # back to the last notified one: silent
                else:
                    frequent = to_dep <= GATE_FREQUENT_SECONDS
                    cooled = s.gate_told_at is None or now - s.gate_told_at >= GATE_COOLDOWN_SECONDS
                    if frequent or cooled:
                        tell("gate", new_gate, t("Gate {gate}", gate=new_gate))
                        s.known["gate"] = new_gate
                        s.last_gate = new_gate
                        s.gate_told_at = now
                    # else: kept pending (the known gate is not moved), so the newest one is told once the hour has passed

        return Outcome(tells=tells, cancel_confirmed=confirmed, told_state=s, quiet_state=q, operating_again=operating_again)
