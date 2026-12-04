"""What a question hands to its tap (one job). A question with buttons carries a stamp of the outside text its run (and the owner's
chat in the last hour) had read; the tapped turn copies that state into its own run before its first model call, so every rule that
reads "outside text reached this run" decides exactly as it did in the asking run (briefs/p-tap-after-outside.md, owner item 32).
Nothing here decides anything about a tool: it only makes the tapped run's state the asking run's."""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from .data_trail import KEEP_DAYS
from .outside_rule import OWNER_SOURCES

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Carried:
    """What a tapped turn carries from the question it answers. `runs`: the runs whose outside state it takes. `outside`: True = read,
    False = nothing read, None = the labels of this very turn decide. `known`: the question's state was recorded (an unknown one counts as read)."""
    runs: tuple[str, ...] = ()
    outside: bool | None = None
    flagged: bool = False
    known: bool = True

    @staticmethod
    def unknown() -> "Carried":
        return Carried((), True, False, False)

    @staticmethod
    def of(askers: list[dict[str, Any] | None]) -> "Carried":
        if not askers or any(a is None for a in askers):
            return Carried.unknown() if not askers else Carried(_runs([a for a in askers if a]), True, any(bool(a.get("flagged")) for a in askers if a), False)
        runs = _runs(askers)
        return Carried(runs, any(bool(a.get("outside")) for a in askers if a), any(bool(a.get("flagged")) for a in askers if a), True)

    @staticmethod
    def of_run(run: str, prior: dict[str, Any] | None) -> "Carried":   # (kept for callers outside this card)
        """A turn that goes on a cut-off run: that run, and what it had carried itself."""
        if not prior:
            return Carried((run,), None, False, True)
        before = Carried.from_dict(prior)
        outside = True if (before.outside or not before.known) else None
        return Carried((run, *[r for r in before.runs if r != run]), outside, before.flagged, True)

    @staticmethod
    def join(a: "Carried | None", b: "Carried | None") -> "Carried":
        """Two carried states of one turn (a Continue tap that is also a resume): runs in order, read if either read, flagged if either
        was, known only when both are."""
        parts = [x for x in (a, b) if x is not None]
        if not parts:
            return Carried.unknown()
        runs = tuple(dict.fromkeys(r for x in parts for r in x.runs))
        outside = True if any(x.outside is True for x in parts) else (None if any(x.outside is None for x in parts) else False)
        return Carried(runs, outside, any(x.flagged for x in parts), all(x.known for x in parts))

    def as_dict(self) -> dict[str, Any]:
        return {"runs": list(self.runs), "outside": self.outside, "flagged": self.flagged, "known": self.known}

    @staticmethod
    def from_dict(d: dict[str, Any]) -> "Carried":
        return Carried(tuple(str(r) for r in d.get("runs") or ()), d.get("outside"), bool(d.get("flagged")), bool(d.get("known", True)))


def _runs(askers: list[dict[str, Any] | None]) -> tuple[str, ...]:
    out: list[str] = []
    for a in askers:
        for r in (a or {}).get("runs") or ():
            if str(r) and str(r) not in out:
                out.append(str(r))
    return tuple(out)


class AskingRuns:
    def __init__(self, store: Any, trail: Any, watch: Any, *, window: float, clock: Callable[[], float] = time.time):
        self.store, self.trail, self.watch, self.window, self.clock = store, trail, watch, window, clock

    def stamp(self, run: str) -> dict[str, Any]:
        """{"runs", "outside", "flagged"} for a question asked by `run` ("" = the server asked): the run itself, then every run of the
        owner's own chat that read outside text in the last `window` seconds. Never raises: on a failure the question counts as read."""
        try:
            runs = [run] if run else []
            marks = ",".join("?" * len(OWNER_SOURCES))
            rows = self.store._all(
                "SELECT DISTINCT l.run_id AS r FROM trail_labels l JOIN tasks t ON CAST(l.run_id AS INTEGER) = t.id "
                f"WHERE l.run_id GLOB '[0-9]*' AND l.outside = 1 AND l.at >= ? AND t.source IN ({marks})", (self.clock() - self.window, *OWNER_SOURCES))
            runs += [str(r["r"]) for r in rows if str(r["r"]) not in runs]
            outside = any(self.trail.has_outside(r) for r in runs)
            return {"runs": runs, "outside": outside, "flagged": bool(self.watch.flagged_any(runs))}
        except Exception:  # noqa: BLE001 - fail closed: the tap counts as outside-read
            log.exception("could not stamp the question's outside state")
            return {"runs": [run] if run else [], "outside": True, "flagged": False}

    def _chain(self, task_id: int) -> list[dict[str, Any]] | None:
        """The task and every task it went on from (tasks.resumed_from), newest first; None when a link has no row (the chain breaks)."""
        out: list[dict[str, Any]] = []
        seen: set[int] = set()
        cur: int | None = task_id
        while cur and cur not in seen:
            seen.add(int(cur))
            rows = self.store._all("SELECT * FROM tasks WHERE id = ?", (cur,))
            if not rows:
                return None
            out.append(dict(rows[0]))
            cur = rows[0]["resumed_from"]
        return out

    def resumed(self, row: dict[str, Any] | None) -> Carried:
        """What a run that goes on from `row` (an earlier part: activity.resume_row) carries: the earlier parts' runs, and unknown when the
        earlier state cannot be found (no row, a broken chain, a part older than the labels are kept, an unknown tap state). A known clean
        first part is never upgraded. Never raises (fail closed)."""
        try:
            if not row or not row.get("id"):
                return Carried.unknown()
            chain = self._chain(int(row["id"]))
            if chain is None:
                return Carried.unknown()
            runs = [str(r["id"]) for r in chain]
            spec = row.get("spec") or {}
            prior = Carried.from_dict(spec["carried"]) if spec.get("carried") else None
            if prior is not None:
                runs += [r for r in prior.runs if r not in runs]
            old = any(float(r.get("started_at") or 0) < self.clock() - KEEP_DAYS * 86400 for r in chain)   # its labels may be pruned
            known = not old and (prior is None or prior.known)
            outside = True if prior is not None and prior.outside else None
            return Carried(tuple(runs), outside, bool(prior and prior.flagged), known)
        except Exception:  # noqa: BLE001 - fail closed
            log.exception("could not find the earlier part's outside state")
            return Carried.unknown()

    def carry(self, c: Carried, to_run: str) -> None:
        """Puts the state of `c` into `to_run`. Never raises: any failure marks the run as read."""
        try:
            if c.known is False:
                self.trail.mark_outside_unknown(to_run)
            elif c.outside is False:   # nothing was read before the question; a flag the judge raised for its run still carries
                if c.flagged or self.watch.flagged_any(c.runs):
                    self.watch.carry_flag(to_run)
                return
            n = self.trail.store.copy(c.runs, to_run)
            if c.outside is True and c.known and n == 0:   # the labels are gone (pruned, deleted, forgotten): counts as read
                self.trail.mark_outside_unknown(to_run)
            if any(r in self.trail.outside_broken for r in c.runs):
                self.trail.mark_outside_unknown(to_run)
            if c.flagged or self.watch.flagged_any(c.runs):
                self.watch.carry_flag(to_run)
        except Exception:  # noqa: BLE001 - fail closed
            log.exception("could not carry the question's outside state")
            self.trail.mark_outside_unknown(to_run)
