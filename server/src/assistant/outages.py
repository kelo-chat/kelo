"""The owner hears when the hourly look stops working, and once more when it works again (owner decision 2026-12-01).

An outage starts at the first look that fails with the model or the internet unreachable (not a used-up usage limit, not a look the
model answered badly). It is told once, at that look. Later failed looks of the same outage only count (`missed`). It ends at the first
look whose model call got through, and that look tells the owner once, with how many looks were missed. A look that made no model call
proves nothing and does not end it. "Start" and "back" come from the state kept in the `looks_outage` meta, never from a time window.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

from . import i18n, model_limits
from .i18n import N_, t
from .netguard import not_reached
from .resume import is_outage

META = "looks_outage"   # JSON {"since", "kind", "missed", "told"} while an outage is open; "" when it is not
LIMIT_META = "looks_limit"   # JSON {"key", "at"}: the usage-limit episode already told ("" once a call got through again)

LOOK_DOWN_TITLE = N_("Kelo's hourly look did not work")
LOOK_DOWN = {
    "model": N_("The look {time} could not reach the AI model, or the model was overloaded. Kelo could not look at your mail and "
                "connected services. It tries again at each look and tells you when it works again."),
    "network": N_("The look {time} could not reach the internet services it reads. Kelo could not look at your mail and connected "
                  "services. It tries again at each look and tells you when it works again."),
    "failed": N_("The look {time} stopped with an error before it finished. Kelo tries again at each look and tells you when it "
                 "works again."),
}
LOOK_BACK_TITLE = N_("Kelo's hourly look works again")
LOOK_BACK_BODY = N_("The look {time} went through. Looks missed since the first failed one {since}: {n}.")


class LookTurnFailed(RuntimeError):
    """A look's turn ended without its result. `outage`: the model could not be reached or was overloaded (resume.is_outage);
    `limited`: the model's usage limit is used up; `reset`: when it resets, if the provider said so."""

    def __init__(self, text: str, *, outage: bool, limited: bool, reset: float | None = None):
        super().__init__(text)
        self.outage, self.limited, self.reset = outage, limited, reset


def failure_kind(e: BaseException) -> str:
    """"limit" | "model" | "network" | "failed", from the types and fields of the error only."""
    if getattr(e, "limited", False) or model_limits.limit_of(e) is not None:
        return "limit"
    if getattr(e, "outage", False) or is_outage(e):
        return "model"
    if not_reached(e):
        return "network"
    return "failed"


class LookOutage:
    """Whether the hourly looks are failing now (the `looks_outage` meta); tells the owner at the start and at the end.
    A usage-limit episode is kept apart (`looks_limit`): told once while a limit is on."""

    def __init__(self, store: Any, notify: Callable[..., int], *, clock: Callable[[], float], tz: Callable[[], str | None]):
        self.store, self.notify, self.clock, self.tz = store, notify, clock, tz

    def state(self) -> dict[str, Any]:
        raw = self.store.meta(META) or ""
        return json.loads(raw) if raw else {}

    def _save(self, s: dict[str, Any]) -> None:
        self.store.set_meta(META, json.dumps(s) if s else "")

    def failed(self, e: BaseException, at: float) -> None:
        """A look failed. A used-up limit is not an outage; the first failure of an outage is told at once."""
        kind = failure_kind(e)
        if kind == "limit":
            lim = model_limits.limit_of(e)
            reset = getattr(e, "reset", None) or (getattr(lim, "reset_at", None) if lim is not None else None)
            return self._limited(reset, at)
        s = self.state()
        if not s:
            s = {"since": at, "kind": kind, "missed": 1, "told": False}
        else:
            s["missed"] = int(s.get("missed", 0)) + 1
        self._save(s)   # counted before anything is told: a crash after this line is told later, with the same key
        if not s["told"]:
            self._tell_down(s, at)

    def _tell_down(self, s: dict[str, Any], at: float) -> None:
        with i18n.owner_language():
            when = model_limits.when_text(s["since"], self.tz(), at)
            self.notify("look_failed", t(LOOK_DOWN_TITLE), t(LOOK_DOWN[s["kind"]], time=when), once_key=f"look-down:{s['since']:.6f}")
        s["told"] = True
        self._save(s)

    def got_through(self, at: float) -> None:
        """A look's model call got through: an open outage ends. The owner hears it once, and the failure first if a crash left it untold."""
        s = self.state()
        if not s:
            return
        if not s["told"]:   # the crash came between saving the outage and telling it: the owner hears the failure before the end
            self._tell_down(s, at)
        with i18n.owner_language():
            now_text = model_limits.when_text(at, self.tz(), at)
            since = model_limits.when_text(s["since"], self.tz(), at)
            self.notify("look_back", t(LOOK_BACK_TITLE), t(LOOK_BACK_BODY, time=now_text, since=since, n=s["missed"]),
                        once_key=f"look-back:{s['since']:.6f}")
        self._save({})

    def _limited(self, reset: float | None, at: float) -> None:
        """The usage limit stopped the look: told once while a limit is on (until a call gets through), with the limit's own words.
        The reset time is only what the text says: a reset that moves does not tell again."""
        if self._limit_on():
            return
        with i18n.owner_language():
            line = (t(model_limits.LINE_AT, when=model_limits.when_text(reset, self.tz(), at)) if reset
                    else t(model_limits.LINE_LATER))
            self.notify("look_failed", t(model_limits.USED_UP), line, once_key=f"look-limit:{at:.6f}")
        self.store.set_meta(LIMIT_META, json.dumps({"at": at}))

    def _limit_on(self) -> bool:
        return bool(self.store.meta(LIMIT_META))

    def answered(self) -> None:
        """A look's model call got through: no usage limit is on any more (a later limit is told again)."""
        if self._limit_on():
            self.store.set_meta(LIMIT_META, "")
