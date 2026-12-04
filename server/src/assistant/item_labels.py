"""The label of an item someone else wrote (an invitation, a mail, a booking): built by code from the item's kind and the few values that
have their own shape (a flight's designator, a day), never from the words the item carries. A model reads the label; the words reach
it only inside a fence (`outside_block`). The owner's own items keep their titles (`own_of`). Imports nothing of follow/ or mail_plans."""

from __future__ import annotations

import re
from typing import Any

from .agent.fence import fence
from .calendars import merged_own
from .i18n import N_, t

# The kinds a mail plan may have, and the word each is named by in the owner's language (a catalog entry, through t()). Anything else is "other".
KIND_WORDS = {"flight": N_("flight"), "trip": N_("trip"), "stay": N_("stay"), "train": N_("train"), "parcel": N_("parcel")}
GENERAL_WORD = N_("booking")
# The kinds the briefing and the proactive pass have besides: the judge's appointment and other, a timed event, a mail.
OTHER_WORDS = {"event": N_("event"), "appointment": N_("appointment"), "other": N_("event"), "mail": N_("mail")}

_FLIGHT = re.compile(r"\b([A-Z]{2}|[A-Z][0-9]|[0-9][A-Z])\s*(\d{1,4})\b")
_SHAPE = re.compile(r"[A-Z0-9]{2}[0-9]{1,4}")


def date_text(date: str) -> str:
    """A YYYY-MM-DD day in the owner's language (the catalog holds the order and the signs; the numbers are the day's own)."""
    m = re.fullmatch(r"(\d{4})-(\d{2})-(\d{2})", str(date or ""))
    # numbers, not text: each language's own form pads them or not (the source text pads: 2026-12-01; Korean says 2026년 12월 1일)
    return t("{year}-{month:02d}-{day:02d}", year=int(m.group(1)), month=int(m.group(2)), day=int(m.group(3))) if m else ""


def item_title(kind: str, refs: dict[str, str] | None = None) -> str:
    """The kind's word in the owner's language, a flight's designator (a flight only) and the day: nothing of the item's own words."""
    refs = refs or {}
    word = t(KIND_WORDS.get(str(kind or "")) or OTHER_WORDS.get(str(kind or "")) or GENERAL_WORD)
    flight = refs.get("flight") or "" if kind == "flight" else ""
    return " ".join(part for part in (word, flight, date_text(refs.get("date") or "")) if part)


def designator(title: str) -> str:
    """The flight designator a title holds, only when it has the shape of one ("" otherwise): the one part of a title code may repeat."""
    m = _FLIGHT.search(str(title or "").upper())
    got = f"{m.group(1)}{m.group(2)}" if m else ""
    return got if _SHAPE.fullmatch(got) else ""


def label_of(title: str, kind: str, own: bool) -> str:
    """The text a model reads for an item: its own title when the owner made it, else the code-built label."""
    if own:
        return str(title)
    return item_title(kind, {"flight": designator(title)} if kind == "flight" else {})


def own_of(events: list[dict[str, Any]], key: Any) -> dict[Any, bool]:
    """For each key (`key(event)`), True when one copy of the event proves it the owner's own (`own is True`) and no copy proves it is not
    (`own is False`): calendars.merged_own, the one rule. A copy with no `own` key says nothing."""
    seen: dict[Any, bool | None] = {}
    for ev in events:
        k = key(ev)
        seen[k] = merged_own(seen.get(k), ev.get("own"))
    return {k: v is True for k, v in seen.items()}


def proving_of(events: list[dict[str, Any]], key: Any) -> dict[Any, dict[str, Any]]:
    """For each key, the first copy that proves the event the owner's own: the only copy whose words (title, place) an own event shows."""
    out: dict[Any, dict[str, Any]] = {}
    for ev in events:
        if ev.get("own") is True:
            out.setdefault(key(ev), ev)
    return out


def outside_block(rows: list[str], source: str, head: str) -> str:
    """The words others wrote, in one fence under the app's own `head` ("" when there are none). Nothing is cut: each row is capped where
    it is built."""
    text = "\n".join(rows)
    return fence(text, source=source, head=head, budget=max(len(text), 1)) if rows else ""
