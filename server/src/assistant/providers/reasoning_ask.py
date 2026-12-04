"""Which models think without being asked and hide the text, remembered per endpoint address and model.

On the Anthropic wire a model that thinks by default may return its thinking blocks with EMPTY text (display "omitted"). A response like
that, to a request that did not mention thinking, proves it: the model thinks, only the text is hidden. From then on the client asks for the
readable summary (`thinking: {type: adaptive, display: summarized}`) for that address and model. The setting only changes what is shown:
thinking happens either way; that the setting changes only what is returned is what the provider's documentation says (the claude-api skill
table, "thinking" and "display"), NOT checked by a live call: OPEN. A model that does not think unasked never produces the note, so it is never
sent the field. No model list is kept in code. The first reply of a model after its note is set has no reason record: the first call is the
observation and carries no field. Whether the cache is rebuilt by the field change is per the provider's prompt-caching notes, not measured: OPEN.

The server keeps the notes in its database: `on_change` is called with every change, `restore` loads them at start-up (same shape as refused.py).
"""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import Any

FIELD = "thinking"
ASKED: dict[str, Any] = {"type": "adaptive", "display": "summarized"}

_seen: dict[str, float] = {}   # "base_url|model" -> when it was noted (epoch seconds)
on_change: Callable[[dict[str, float]], None] | None = None


def _key(base_url: str, model: str) -> str:
    return f"{(base_url or '').rstrip('/')}|{model}"


def _changed() -> None:
    if on_change is not None:
        try:
            on_change(dict(_seen))
        except Exception:  # noqa: BLE001 - saving the note must never break a reply
            pass


def note(base_url: str, model: str) -> None:
    if _key(base_url, model) not in _seen:
        _seen[_key(base_url, model)] = time.time()
        _changed()


def noted(base_url: str, model: str) -> bool:
    return _key(base_url, model) in _seen


def forget(base_url: str | None = None) -> None:
    """Drop the notes for one address (it was changed or set again), or all of them."""
    if base_url is None:
        _seen.clear()
    else:
        prefix = (base_url or "").rstrip("/")
        for k in [k for k in _seen if k.split("|", 1)[0] == prefix]:
            _seen.pop(k, None)
    _changed()


def restore(saved: Any) -> None:
    if isinstance(saved, dict):
        for k, v in saved.items():
            if isinstance(k, str) and "|" in k and isinstance(v, (int, float)):
                _seen.setdefault(k, float(v))


def mentions(body: str) -> bool:
    """The error text names the field."""
    low = (body or "").lower()
    return FIELD in low
