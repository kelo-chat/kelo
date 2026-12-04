"""Scripted stand-ins for the owner's main model when it judges calendar events (event_kinds.EventKinds): each answers from the facts
of the row it is given (title, repeats, the other dates of the same entry, cues), never from an event id or a position.

FactsJudge answers {"events": {"<n>": {"kind": ..., "care": ...}}} for every row of the fenced JSON it is shown. `kinds` and `care` are
the script, keyed by the title as written; a row with no scripted `care` is answered from its facts: an entry that repeats, or that
stands on other dates too, needs nothing. FailingJudge raises, ShapeJudge answers a wrong shape."""

from __future__ import annotations

import json
import re
from typing import Any

FENCED = re.compile(r"<<<(\w+)\n(.*?)\n\1>>>", re.DOTALL)


def rows_of(user: str) -> list[dict[str, Any]]:
    """The event rows inside the fence of a request's user part."""
    m = FENCED.search(user)
    return json.loads(m.group(2)) if m else []


class FactsJudge:
    def __init__(self, kinds: dict[str, str] | None = None, care: dict[str, bool] | None = None, always: bool = False,
                 default_kind: str = "other", kind_of: Any = None):
        """`always`: every event is answered as needing care (the script of a test about what follows from a judgement of care)."""
        self.kinds, self.care, self.always, self.default_kind = dict(kinds or {}), dict(care or {}), always, default_kind
        self.kind_of = kind_of   # title -> kind, for the titles `kinds` does not name (the script's own reading of a title)
        self.requests: list[tuple[str, str]] = []

    @classmethod
    def caring(cls, events: list[dict[str, Any]], kinds: dict[str, str] | None = None) -> "FactsJudge":
        """A judge that says every one of these events needs care (the script of a test about what follows from that), with these kinds by title."""
        return cls(kinds=kinds, care={str(e.get("title") or ""): True for e in events})

    async def __call__(self, system: str, user: str) -> dict[str, Any]:
        self.requests.append((system, user))
        out: dict[str, Any] = {}
        for row in rows_of(user):
            title = row["title"]
            care = True if self.always else self.care[title] if title in self.care else not (row.get("repeats") or row.get("same_entry_on"))
            out[str(row["n"])] = {"kind": self.kinds.get(title) or (self.kind_of(title) if self.kind_of else self.default_kind), "care": care}
        return {"events": out}

    def rows(self) -> list[dict[str, Any]]:
        """Every row any request showed, in order."""
        return [r for _s, u in self.requests for r in rows_of(u)]

    def asked_titles(self, since: int = 0) -> list[str]:
        return [r["title"] for _s, u in self.requests[since:] for r in rows_of(u)]


class FailingJudge:
    def __init__(self) -> None:
        self.requests: list[tuple[str, str]] = []

    async def __call__(self, system: str, user: str) -> dict[str, Any]:
        self.requests.append((system, user))
        raise RuntimeError("the model is down")


class ShapeJudge:
    def __init__(self) -> None:
        self.requests: list[tuple[str, str]] = []

    async def __call__(self, system: str, user: str) -> dict[str, Any]:
        self.requests.append((system, user))
        return {"events": "not what was asked"}


def flight_or_trip(title: str) -> str:
    """The scripted reading of a title in tests of invitations: a flight number in it makes it a flight, else a trip."""
    return "flight" if re.search(r"\b[A-Z]{2}\s?\d{2,4}\b", title) else "trip"


def stay_or_flight(title: str) -> str:
    """The scripted reading of a title in tests of a mail and a calendar event meeting: a flight number makes it a flight, else a stay."""
    return "flight" if re.search(r"\b[A-Z]{2}\s?\d{2,4}\b", title) else "stay"


def mail_ask(kind: str, **fields: str) -> Any:
    """A scripted `ask` for event_kinds.MailBookings.read: every mail of the request is read as this kind (with these fields, which must
    stand in the mail's text as the real read requires). It stands for the main model's reading of a mail."""
    async def ask(system: str, user: str) -> dict[str, Any]:
        rows = json.loads(user)
        return {"mails": {str(r["n"]): {"kind": kind, "booking": "", "flight": "", "tracking": "", "carrier": "", "url": "", **fields} for r in rows}}
    return ask
