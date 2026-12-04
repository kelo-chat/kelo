"""A scripted owner's model that says "not worth it" to every judge it knows, for the judgement guard (test_judgement_guard.py).

It stands in for the three ways the server asks the owner's model:
- `ask(system, user)`: the JSON judges (model_json.ModelJson.ask shape): event_kinds, mail triage and reads;
- `stream(provider, request)`: the streamed calls (stream_fn shape): the proactive classifier, the briefing's call, the follow planner;
- `run_turn(system, user, tools, ...)`: the unattended agent turns of situation.py (research, selection).
Every request goes into one ordered log next to every side effect the guard records, so a test can say "the model read this input
before anything was made", and "nothing was made".

A request no entry of NAYS knows is recorded in `unknown` and answered with nothing usable. The guard fails on it: a card that adds
or reshapes a judge adds that judge's "no" answer to NAYS in the same commit (and nothing else: a "no" answer never says yes to anything).
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from assistant import briefing, event_kinds, proactive, scheduled_runs, skill_worth
from assistant.follow import plan as follow_plan
from assistant.providers import Done, TextDelta


def _numbers(user: str) -> list[str]:
    """The row numbers of a batched JSON judge: every "n": <int> in the fenced rows, in order, once each."""
    return list(dict.fromkeys(re.findall(r'"n"\s*:\s*(\d+)', user)))


def _items(user: str) -> list[int]:
    """The numbered items of the proactive classifier ("Items:\\n1. ...")."""
    body = user.split("Items:\n", 1)[1] if "Items:\n" in user else ""
    return [int(m.group(1)) for m in re.finditer(r"^(\d+)\. ", body, re.M)]


@dataclass(frozen=True)
class Nay:
    name: str
    match: Callable[[str, str], bool]          # (system, user) -> is this the judge
    answer: Callable[[str, str], Any]          # (system, user) -> the judge's "no", as JSON-able data (or a str for raw text)


def _no_event(system: str, user: str) -> dict[str, Any]:
    ns = _numbers(user)
    # both answer shapes: main's {"kinds"} and the care judge's {"events"} (p-follow-only-what-needs-care 2.4); each reader ignores the other key
    return {"kinds": {n: "other" for n in ns}, "events": {n: {"kind": "other", "care": False} for n in ns}}


def _planner_prompt_head() -> str:
    try:
        return follow_plan.DEFAULT_PROMPT_PATH.read_text(encoding="utf-8").strip()[:60]
    except OSError:
        return "\0"   # matches nothing: a planner request is then unknown, and the guard says so


NAYS: list[Nay] = [
    # --- JSON judges (ask) ---
    Nay("event kinds / care", lambda s, u: s == event_kinds.SYSTEM, _no_event),
    Nay("mail triage", lambda s, u: s == event_kinds.MAIL_SYSTEM, lambda s, u: {"mails": {n: False for n in _numbers(u)}}),
    Nay("mail read", lambda s, u: s == event_kinds.READ_SYSTEM,
        lambda s, u: {"mails": {n: {"kind": "other", "booking": "", "flight": "", "tracking": "", "carrier": "", "url": ""} for n in _numbers(u)}}),
    Nay("promise judge", lambda s, u: s == scheduled_runs.PROMISE_SYSTEM,
        lambda s, u: {"promises_later": False, "offer": False, "in_conversation": False, "quote": ""}),
    # --- streamed calls (stream) ---
    Nay("skill worth", lambda s, u: s == skill_worth.WORTH_PROMPT, lambda s, u: {"reusable": False}),
    Nay("proactive classifier", lambda s, u: s == proactive.PROMPT,
        lambda s, u: {"items": [{"n": n, "urgency": "drop", "reason": "not worth it", "message": ""} for n in _items(u)]}),
    Nay("briefing", lambda s, u: s == briefing.PROMPT, lambda s, u: {"headline": "", "connections": [], "suggestions": [], "important": []}),
    Nay("follow planner", lambda s, u: s == "" and u.strip().startswith(_planner_prompt_head()), lambda s, u: {}),
    # --- agent turns (run_turn), matched by scope in Naysayer.run_turn: propose nothing, select nothing ---
]
TURN_SCOPES = ("situation", "situation_select")


class Naysayer:
    def __init__(self) -> None:
        self.log: list[tuple[str, str, str]] = []      # ("ask", judge, text) | ("effect", what, detail), in the order they happened
        self.unknown: list[str] = []

    # ---------------------------------------------------------------- recording
    def effect(self, what: str, detail: str = "") -> None:
        self.log.append(("effect", what, detail))

    def effects(self) -> list[tuple[str, str]]:
        return [(w, d) for k, w, d in self.log if k == "effect"]

    def asked_before_effects(self, text: str) -> bool:
        """True when `text` appears in a model request logged before the first side effect (any request when there is none)."""
        for kind, _name, body in self.log:
            if kind == "effect":
                return False
            if text in body:
                return True
        return False

    def _answer(self, system: str, user: str) -> Any:
        for nay in NAYS:
            if nay.match(system, user):
                self.log.append(("ask", nay.name, system + "\n" + user))
                return nay.answer(system, user)
        self.log.append(("ask", "unknown", system + "\n" + user))
        self.unknown.append((system or user)[:160])
        return None

    # ---------------------------------------------------------------- the three call shapes
    async def ask(self, system: str, user: str) -> dict[str, Any] | None:
        got = self._answer(system, user)
        return got if isinstance(got, dict) else None

    async def stream(self, provider: str, request: Any, **_kw: Any):
        msgs = list(getattr(request, "messages", []) or [])
        system = next((str(m.get("content") or "") for m in msgs if m.get("role") == "system"), "")
        user = "\n".join(str(m.get("content") or "") for m in msgs if m.get("role") != "system")
        got = self._answer(system, user)
        yield TextDelta(got if isinstance(got, str) else json.dumps(got if got is not None else {}, ensure_ascii=False))
        yield Done("stop")

    async def run_turn(self, system: str, user: str, tools: list[Any], steps: int, seconds: float, title: str, scope: str) -> str:
        if scope in TURN_SCOPES:
            self.log.append(("ask", f"turn:{scope}", system + "\n" + user))
        else:
            self.log.append(("ask", "unknown", system + "\n" + user))
            self.unknown.append(f"turn scope {scope}")
        return ""   # no tool call: nothing proposed, nothing selected
