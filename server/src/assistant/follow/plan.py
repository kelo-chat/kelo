"""Planner: one model call per upcoming item -> checks and preparations."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .. import i18n
from ..big_events import AHEAD_DAYS
from ..model_json import TIMEOUT as ATTEMPT_SECONDS   # one background request answering one JSON object
from ..prompt import LANGUAGE_NAMES
from ..providers.types import CUT_SHORT, ChatRequest, Done, TextDelta
from ..agent.fence import fence
from .checks import Source
from .items import UpcomingItem

log = logging.getLogger(__name__)

MIN_EVERY = 5          # minutes
# source: owner 2026-11-30 item 36 (kept at this value; asked again after his 2026-11-29 drop decision because nothing else bounds a run that makes a new call each step)
MAX_CHECKS = 6         # safety cap against model loops
# source: owner 2026-11-30 item 36 (kept at this value; asked again after his 2026-11-29 drop decision because nothing else bounds a run that makes a new call each step)
MAX_WINDOW_DAYS = 3    # at most 3 days of checks
# source: owner 2026-11-30 item 36 (kept at this value; asked again after his 2026-11-29 drop decision because nothing else bounds a run that makes a new call each step)
MAX_WINDOW_SECONDS = MAX_WINDOW_DAYS * 86400
PARCEL_EVERY = 60       # minutes: a carrier page is not read more often
PARCEL_WINDOW_DAYS = 14
FLIGHT_TAIL = "+30m"    # the watch ends this long after the arrival (the plan's default until, as for any check)
FLIGHT_FIELDS = ("gate", "scheduled_departure", "estimated_departure", "status")

_UNIT_SECONDS = {"s": 1, "sec": 1, "second": 1, "seconds": 1, "m": 60, "min": 60, "minute": 60, "minutes": 60,
                 "h": 3600, "hr": 3600, "hour": 3600, "hours": 3600, "d": 86400, "day": 86400, "days": 86400}


def lead_seconds(val: Any) -> int | None:
    """A lead as whole seconds before the event's start ("-1d" -> -86400); None unless it is a string "-<number><unit>" before the start."""
    if not isinstance(val, str):
        return None
    m = re.fullmatch(r"-\s*(\d+(?:\.\d+)?)\s*([A-Za-z]+)", val.strip())
    if not m or m.group(2).lower() not in _UNIT_SECONDS:
        return None
    sec = round(float(m.group(1)) * _UNIT_SECONDS[m.group(2).lower()])
    return -sec if sec > 0 else None


def plan_leads(raw: Any) -> list[tuple[str, int]]:
    """The leads of a stored or answered plan as (spelling, seconds), in order, one per moment (the first spelling wins). A bare string
    is one lead; anything that is not a lead before the start is left out. Safe on any stored value."""
    items = [raw] if isinstance(raw, str) else raw if isinstance(raw, list) else []
    out: list[tuple[str, int]] = []
    seen: set[int] = set()
    for v in items:
        sec = lead_seconds(v)
        if sec is None or sec in seen:
            continue
        seen.add(sec)
        out.append((v.strip(), sec))
    return out


DEFAULT_PROMPT_PATH = Path(__file__).resolve().parents[3] / "content" / "prompts" / "follow_plan.md"


def parse_offset(val: Any) -> float:
    """Convert an offset string like '-3h', '+30m', '-1d' to seconds."""
    if isinstance(val, (int, float)):
        return float(val)
    s = str(val or "").strip()
    if not s:
        return 0.0
    sign = -1.0 if s.startswith("-") else 1.0
    s = s.lstrip("+-")
    m = re.match(r"^(\d+(?:\.\d+)?)\s*([a-zA-Z]+)?$", s)
    if not m:
        return 0.0
    num = float(m.group(1))
    unit = (m.group(2) or "m").lower()
    mult = 60.0
    if unit in ("s", "sec", "second", "seconds"):
        mult = 1.0
    elif unit in ("m", "min", "minute", "minutes"):
        mult = 60.0
    elif unit in ("h", "hr", "hour", "hours"):
        mult = 3600.0
    elif unit in ("d", "day", "days"):
        mult = 86400.0
    return sign * num * mult


@dataclass(frozen=True, slots=True)
class FollowPlan:
    checks: list[dict[str, Any]] = field(default_factory=list)
    prep: list[dict[str, Any]] = field(default_factory=list)
    tell: dict[str, Any] = field(default_factory=dict)

    def is_empty(self) -> bool:
        if isinstance(self.tell, dict):
            lead = self.tell.get("lead")
            if isinstance(lead, (list, tuple)) and any(lead):
                return False
            if lead and not isinstance(lead, (list, tuple)):
                return False
        return not self.checks and not self.prep

    def to_dict(self) -> dict[str, Any]:
        return {"checks": self.checks, "prep": self.prep, "tell": self.tell}


_FLIGHT_REF = re.compile(r"[A-Z0-9]{2}[0-9]{1,4}")
_DATE_REF = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_AIRPORT_REF = re.compile(r"[A-Z]{3,4}")


def item_flight_refs(refs: dict[str, Any]) -> dict[str, str]:
    """The refs of a flight_status check, from the item's own refs: its flight designator and its day, each only in its own shape (an
    airport too, when it has one); {} when the item has no well-formed flight and day."""
    flight = re.sub(r"\s+", "", str(refs.get("flight") or "")).upper()
    date = str(refs.get("date") or "").strip()
    if not (_FLIGHT_REF.fullmatch(flight) and _DATE_REF.fullmatch(date)):
        return {}
    out = {"flight": flight, "date": date}
    for key in ("airport", "origin"):
        code = str(refs.get(key) or "").strip().upper()
        if _AIRPORT_REF.fullmatch(code):
            out[key] = code
    return out


class Planner:
    def __init__(self, stream_fn: Callable[..., AsyncIterator[Any]] | None = None,
                 model: Callable[[], tuple[str, str] | None] = lambda: None,
                 key_args: Callable[[str], dict[str, Any]] = lambda _p: {},
                 sources: list[Source] | None = None,
                 prompt_path: Path | None = None,
                 clock: Callable[[], float] = time.time,
                 lead_days: Callable[[], list[int]] = lambda: []) -> None:
        self.stream_fn = stream_fn
        self.lead_days = lead_days   # the owner's lead times for big events (days before), for the bare plan
        self.model = model
        self.key_args = key_args
        self.sources = list(sources or [])
        self.prompt_path = prompt_path or DEFAULT_PROMPT_PATH
        self.clock = clock

    def validate(self, raw_plan: dict[str, Any], item: UpcomingItem) -> FollowPlan:
        """Validate and clamp checks and preps according to the design specification."""
        if not isinstance(raw_plan, dict):
            return FollowPlan()

        available_kinds = {s.kind for s in self.sources if s.available()}

        raw_checks = raw_plan.get("checks")
        if not isinstance(raw_checks, list):
            raw_checks = []

        valid_checks: list[dict[str, Any]] = []
        for ch in raw_checks:
            if not isinstance(ch, dict):
                continue
            kind = str(ch.get("kind") or "").strip()
            # Drop check if kind has no available source
            if kind not in available_kinds:
                continue

            # Verify that at least one available source covers these refs
            refs = ch.get("refs") if isinstance(ch.get("refs"), dict) else dict(item.refs)
            if kind == "weather":
                # a forecast is about where and when the item is, unless the plan names another place or hour
                refs = {"place": item.place or item.outside_place, "at": str(int(item.starts_at)), **{str(k): str(v) for k, v in refs.items() if v}}
            if kind == "page" and str(refs.get("url") or "") != str(item.refs.get("url") or ""):
                continue   # a page check watches only an address the code set on the item: a url written in an invitation or a mail is no page to poll
            if kind == "parcel":
                # a parcel is the item's own tracking number and page; the plan cannot point the check elsewhere. Watched for the
                # parcel's two weeks, once an hour at most
                tracking, url = item.refs.get("tracking"), item.refs.get("url")
                if not (tracking and url):
                    continue
                refs = {"tracking": str(tracking), "carrier": str(item.refs.get("carrier") or ""), "url": str(url)}
            if kind == "flight_status":
                # a flight check is the ITEM's own flight and day (shape-checked here), as a parcel is its own tracking number: the planner's
                # answer for refs is a model's text, and refs reach the web search query and the page-judging prompt
                refs = item_flight_refs(item.refs)
                if not refs:
                    continue
            if not any(s.covers(refs) for s in self.sources if s.kind == kind and s.available()):
                continue

            # Clamp intervals: MIN_EVERY = 5 minutes
            try:
                every = int(ch.get("every_minutes", 10))
            except (ValueError, TypeError):
                every = 10
            every = max(PARCEL_EVERY if kind == "parcel" else MIN_EVERY, every)

            # Clamp window to at most 3 days
            from_str = str(ch.get("from") or "-3h")
            until_str = str(ch.get("until") or "+30m")
            from_sec = parse_offset(from_str)
            until_sec = parse_offset(until_str)
            w_start = item.starts_at + from_sec
            w_end = item.starts_at + until_sec

            if kind == "parcel":
                from_str, until_str = "+0m", f"+{PARCEL_WINDOW_DAYS}d"
                w_start, w_end = item.starts_at, item.starts_at + PARCEL_WINDOW_DAYS * 86400
            elif kind == "flight_status":
                # the watch ends 30 minutes after the arrival (the plan's own default tail); with no arrival known, at the longest window
                # (MAX_WINDOW_SECONDS) unless a reading says the flight landed first (flight_page.py done)
                if item.ends_at is not None:
                    w_end = float(item.ends_at) + parse_offset(FLIGHT_TAIL)
                else:
                    w_end = item.starts_at + MAX_WINDOW_SECONDS
                w_start = item.starts_at - MAX_WINDOW_SECONDS   # and starts 3 days before departure (the longest window)

            if w_end < w_start:
                w_start, w_end = w_end, w_start

            if kind != "flight_status" and (w_end - w_start) > (PARCEL_WINDOW_DAYS if kind == "parcel" else MAX_WINDOW_DAYS) * 86400:
                w_start = w_end - (PARCEL_WINDOW_DAYS if kind == "parcel" else MAX_WINDOW_DAYS) * 86400

            fields = ch.get("fields")
            if not isinstance(fields, list):
                fields = list(FLIGHT_FIELDS) if kind == "flight_status" else list(
                    next((s.default_fields for s in self.sources if s.kind == kind), ("value",)))

            valid_checks.append({
                "kind": kind,
                "refs": refs,
                "fields": [str(f) for f in fields],
                "from": from_str,
                "until": until_str,
                "window_start": w_start,
                "window_end": w_end,
                "every_minutes": every,
            })

        # Cap checks per item at 6
        valid_checks = valid_checks[:MAX_CHECKS]

        # a preparation is never kept to run: follow-through only reads and tells (the owner's yes is asked first, item 29)
        raw_tell = raw_plan.get("tell") if isinstance(raw_plan.get("tell"), dict) else None
        if raw_tell is None:
            tell: dict[str, Any] = {"on_change": True}
        else:
            # only the known keys: what the model may say. reminded / recommended are the runner's own state, never the model's
            tell = {}
            if isinstance(raw_tell.get("on_change"), bool):
                tell["on_change"] = raw_tell["on_change"]
            leads = self._bounded_leads(raw_tell.get("lead"))
            if leads:
                tell["lead"] = leads
            rec = raw_tell.get("recommend")
            if isinstance(rec, str) and rec.strip():
                tell["recommend"] = rec.strip()
        return FollowPlan(checks=valid_checks, prep=[], tell=tell)

    def _bounded_leads(self, raw: Any) -> list[str]:
        """Well-formed leads before the start, no farther than the owner's farthest big-event lead (AHEAD_DAYS), at most one more than
        the owner's own lead days (the prompt says "add at most one more"); the owner's own lead times come first."""
        try:
            owner = sorted({int(n) for n in self.lead_days()})
        except Exception:
            owner = []
        farthest = -AHEAD_DAYS * 86400
        got = [(s, sec) for s, sec in plan_leads(raw) if sec >= farthest]
        own = {-n * 86400 for n in owner}
        ranked = sorted(range(len(got)), key=lambda i: (got[i][1] not in own, i))
        keep = sorted(ranked[:len(owner) + 1])
        return [got[i][0] for i in keep]

    async def plan(self, item: UpcomingItem, notify_prefs: str = "") -> FollowPlan:
        """The model's plan for item; asked once more when the answer is cut or has no JSON; else the bare plan (no model, or it failed)."""
        chosen = self.model()
        if not chosen or self.stream_fn is None:
            return self._bare_plan(item)

        provider, model = chosen
        prompt_text = self._build_prompt(item, notify_prefs)
        try:
            for attempt in (1, 2):
                req = ChatRequest(
                    model=model,
                    messages=[{"role": "user", "content": prompt_text}],
                    tools=[],
                    max_tokens=None,   # no cap: reasoning and the answer share one, and a cut answer reads as "nothing to do"
                    extra={},
                )
                raw, finish = await asyncio.wait_for(self._ask(provider, req), ATTEMPT_SECONDS)
                parsed = self._extract_json(raw)
                if finish not in CUT_SHORT and parsed is not None:
                    return self.validate(parsed, item)
                log.warning("follow plan for %s: answer cut or without JSON (finish %s, %d chars), %s", item.key, finish, len(raw),
                            "asking once more" if attempt == 1 else "bare plan")
            return self._bare_plan(item)
        except Exception as e:
            log.warning("follow plan for %s failed (%s), bare plan", item.key, type(e).__name__)
            return self._bare_plan(item)

    async def _ask(self, provider: str, req: ChatRequest) -> tuple[str, str]:
        """One request: the answer text and the finish reason."""
        parts: list[str] = []
        finish = ""
        async for ev in self.stream_fn(provider, req, **self.key_args(provider)):
            if isinstance(ev, TextDelta):
                parts.append(ev.text)
            elif isinstance(ev, Done):
                finish = ev.finish_reason
        return "".join(parts).strip(), finish

    def _bare_plan(self, item: UpcomingItem) -> FollowPlan:
        """Without a usable model plan Kelo tells only the event at the owner's lead times: no check, no preparation."""
        try:
            leads = [f"-{int(n)}d" for n in self.lead_days()]
        except Exception:
            leads = []
        return FollowPlan(tell={"lead": leads}) if leads else FollowPlan()

    def _extract_json(self, text: str) -> dict[str, Any] | None:
        """The JSON object in the answer, or None when there is none (a cut or unparseable answer)."""
        s = text.strip()
        # Remove markdown code block if present
        m = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", s, re.DOTALL)
        if m:
            s = m.group(1).strip()
        elif s.startswith("{") and s.endswith("}"):
            pass
        else:
            m = re.search(r"(\{.*\})", s, re.DOTALL)
            if m:
                s = m.group(1).strip()
        try:
            res = json.loads(s)
        except Exception:
            return None
        return res if isinstance(res, dict) else None

    def _build_prompt(self, item: UpcomingItem, notify_prefs: str) -> str:
        avail = [f"- {s.kind} (source: {type(s).__name__})" for s in self.sources if s.available()]
        avail_str = "\n".join(avail) if avail else "None"
        template = ""
        if self.prompt_path.is_file():
            template = self.prompt_path.read_text(encoding="utf-8")
        if not template:
            template = "Plan checks for {item}. Available: {sources}. Prefs: {notify_prefs}."

        item_str = json.dumps({
            "key": item.key,
            "kind": item.kind,
            "title": item.title,
            "starts_at": item.starts_at,
            "place": item.place,
            "refs": item.refs,
            "source": item.source,
        })
        if item.outside_title or item.outside_place:   # someone else's words about the item: the planner reads them only inside a fence
            item_str += "\n" + fence(json.dumps({"title": item.outside_title, "place": item.outside_place}, ensure_ascii=False), source="follow",
                                      head="The item's own name and place, written by whoever made the booking or the event (not the owner):")
        days = [str(int(n)) for n in self.lead_days()] if callable(self.lead_days) else []
        language = LANGUAGE_NAMES.get(i18n.owner(), i18n.owner())
        return (template.replace("{item}", item_str).replace("{sources}", avail_str).replace("{notify_prefs}", notify_prefs or "(none)")
                .replace("{lead_days}", ", ".join(days) or "none").replace("{language}", language))
