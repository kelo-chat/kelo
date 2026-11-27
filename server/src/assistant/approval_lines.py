"""An approval card's lines as the asking app can draw them. The server never cuts a card's lines: the card shows everything it asks
to allow (the owner's rule: no arbitrary caps; a card shows what is approved).

The apps released up to 0.10.8 (Android 0.10.7 / 0.10.8, desktop 1.0.14 / 1.0.15, iPhone 1.0.5 / 1.0.6) draw only the first four
lines that have a value: Kotlin `ApprovalLine.MAX = 4` and `.take(MAX)` (apps/shared/.../chat/TurnEvents.kt), Swift
`ApprovalLine.max = 4` and `prefix(max)` (apps/ios/KeloCore/.../Chat/TurnEvents.swift). Such an app gets the first three lines as
they are and every other line folded into a fourth one ("label: value" per row, drawn whole as a block), so nothing is left out.

An app that draws every line says so with the request header `X-Kelo-App-Lines: all` and gets the lines as they are. The fold is
made per answer (GET /api/turns/{id}, its WebSocket, GET /api/approvals/pending); what the server keeps (the waiting card, the reply
log, the messenger card) always has every line.
"""

from __future__ import annotations

from typing import Any, Mapping

HEADER = "x-kelo-app-lines"
OLD_APP_LINES = 4   # the released apps' own limit (above), not a server choice


def draws_every_line(headers: Mapping[str, str]) -> bool:
    """The asking app draws every line (it sent X-Kelo-App-Lines: all)."""
    return (headers.get(HEADER) or "").strip().lower() == "all"


def _drawn(line: Any) -> bool:
    """A line a released app draws: an object whose value is text that is not empty (an empty one is left out before the four)."""
    return isinstance(line, dict) and isinstance(line.get("value"), str) and bool(line["value"].strip())


def folded(lines: list[Any]) -> list[Any]:
    """The lines for an app that keeps four: as they are when they fit, else the first three and one block with all the others."""
    kept = [x for x in lines if _drawn(x)]
    if len(kept) <= OLD_APP_LINES:
        return lines
    head, rest = kept[:OLD_APP_LINES - 1], kept[OLD_APP_LINES - 1:]
    rows = [f"{x['label'].strip()}: {x['value'].strip()}" if isinstance(x.get("label"), str) and x["label"].strip() else x["value"].strip()
            for x in rest]
    return [*head, {"label": "", "value": "\n".join(rows), "full": True}]


def for_app(event: Any, every: bool) -> Any:
    """`event` (a turn event or a waiting card) as this app gets it; the stored dict is never changed."""
    if every or not isinstance(event, dict) or event.get("type") != "approval_request" or not isinstance(event.get("lines"), list):
        return event
    lines = folded(event["lines"])
    return event if lines is event["lines"] else {**event, "lines": lines}
