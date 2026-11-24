"""What a restart of this server would cut or start into, so that an update tells the owner and asks first.

Owner decision 2026-11-24: when work is running at update time the update tells what runs and asks every time. A restart is
unchanged (server.py marks running turns and jobs "interrupted"; workers.py and turn_resume.py resume them; an open approval card is
cancelled). This module only lists the work, with the reason for each rule:

1. Running turns (chat, api, automatic runs "schedule:<id>", background turns): a restart cuts every running turn (server.py).
   A job's own step is a turn too, so it is left out here and listed by rule 2.
2. Background jobs with status "running": a restart cuts them. "needs_input" and "blocked" wait in the database for the owner and a
   restart does not touch them (Workers.startup selects only "running" and resumable "interrupted"); "interrupted" jobs are already
   cut. A paused job that goes on by itself is rule 5.
3. Open approval cards: a restart cancels every open card (its future dies with the process). Only the label, the site and the title
   of the run that asked are read; the card's detail, arguments and login code are never read here.
4. A payment press in flight: a reserved or pressed attempt, pressed since this process started. A pressed row from before this
   process is not counted: nobody can settle it any more. An "unknown" outcome is not work by itself: its later checks are kept in
   the database and run after a restart; a check that is running is rule 1; its next check time is rule 5.
5. Work that starts by itself before the window ends (only when within > 0): automatic runs (the next run or the retry), jobs that
   wake by themselves (a blocked job's wake time, an interrupted job that resumes on its own), and a payment's later check.

Every source is read inside its own guard: a failing source is skipped and logged once without any value.
"""
from __future__ import annotations

import json
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

from fastapi import Depends, Query

CHAT_SOURCES = ("chat", "api")   # the same two sources the other busy checks use (server.py)
log = logging.getLogger("uvicorn.error")


@dataclass(frozen=True)
class WorkItem:
    kind: str           # chat | schedule | background | job | approval | payment
    name: str           # the turn's / job's title, the schedule's name, "<card label> · <site>", the shop's host; "" when it has none
    state: str          # running | waiting_owner | starts
    at: float | None    # running / waiting_owner: when it started or was asked; starts: when it starts
    ref: str            # task:<id> | job:<id> | schedule:<id> | approval:<id> | payment:<id>
    of: str = ""        # an approval card: the title of the run that asked it

    def public(self) -> dict[str, Any]:
        return {"kind": self.kind, "name": self.name, "state": self.state, "at": self.at, "ref": self.ref, "of": self.of}


class UpdateWork:
    def __init__(self, store: Any, *, turns: Callable[[], list[Any]], approvals: Callable[[], dict[str, dict[str, Any]]],
                 approval_open: Callable[[str], bool], schedules: Callable[[], list[dict[str, Any]]],
                 schedule_running: Callable[[int], bool], attempts: Any, task_started: Callable[[int], float | None],
                 clock: Callable[[], float] = time.time, since: float | None = None):
        self.store, self.turns, self.approvals, self.approval_open = store, turns, approvals, approval_open
        self.schedules, self.schedule_running, self.attempts, self.task_started = schedules, schedule_running, attempts, task_started
        self.clock = clock
        self.since = clock() if since is None else since   # this process's start: a press made before it was settled at start-up
        self._warned: set[str] = set()

    def items(self, within: float = 0.0) -> list[WorkItem]:
        now = self.clock()
        return [*self._guard("turns", self._turns), *self._guard("jobs", self._jobs), *self._guard("approvals", self._approvals),
                *self._guard("payments", self._payments), *self._guard("starting", lambda: self._starting(now, within))]

    def public(self, within: float = 0.0) -> dict[str, Any]:
        return {"items": [i.public() for i in self.items(within)], "within": within}

    def _guard(self, name: str, fn: Callable[[], list[WorkItem]]) -> list[WorkItem]:
        try:
            return fn()
        except Exception:  # noqa: BLE001 - a failing source is skipped; the update still asks about the rest
            if name not in self._warned:
                self._warned.add(name)
                log.warning("update work: the %s source failed and was left out", name, exc_info=True)
            return []

    def _turns(self) -> list[WorkItem]:
        out = []
        for t in self.turns():
            if t.done or t.worker_id:
                continue
            source = t.source or ""
            kind = "chat" if source in CHAT_SOURCES else "schedule" if source.startswith("schedule:") else "background"
            state = "waiting_owner" if t.waiting else "running"
            out.append(WorkItem(kind, t.title or "", state, self.task_started(t.task_id), f"task:{t.task_id}"))
        return out

    def _jobs(self) -> list[WorkItem]:
        asked = {a["worker_id"] for a in self._open_approvals() if a.get("worker_id")}
        rows = self.store._all("SELECT id, title, created_at FROM workers WHERE status = 'running' ORDER BY created_at")
        return [WorkItem("job", r["title"] or "", "waiting_owner" if r["id"] in asked else "running", r["created_at"], f"job:{r['id']}")
                for r in rows]

    def _open_approvals(self) -> list[dict[str, Any]]:
        out = []
        for aid, a in self.approvals().items():
            if self.approval_open(a.get("approval_id", aid)):
                out.append(a)
        return out

    def _approvals(self) -> list[WorkItem]:
        out = []
        for a in self._open_approvals():   # only these keys are read: never the detail, the arguments or a login code
            name = " · ".join(str(x) for x in (a.get("label"), a.get("site")) if x)
            out.append(WorkItem("approval", name, "waiting_owner", a.get("asked_at"), f"approval:{a['approval_id']}",
                                str(a.get("title") or "")))
        return out

    def _payments(self) -> list[WorkItem]:
        out, inflight = [], sorted(self.attempts.inflight)
        if inflight:   # reserved: the press has not gone through yet, it is work
            marks = ",".join("?" for _ in inflight)
            for r in self.store._all(f"SELECT id, merchant_origin, created_at FROM pay_attempts WHERE id IN ({marks})", tuple(inflight)):
                out.append(self._payment(r, r["created_at"]))
        for r in self.store._all("SELECT id, merchant_origin, pressed_at FROM pay_attempts WHERE state = 'pressed' AND pressed_at >= ?",
                                 (self.since,)):
            out.append(self._payment(r, r["pressed_at"]))
        return out

    @staticmethod
    def _payment(r: dict[str, Any], at: float) -> WorkItem:
        return WorkItem("payment", urlsplit(r["merchant_origin"] or "").hostname or "", "running", at, f"payment:{r['id']}")

    def _starting(self, now: float, within: float) -> list[WorkItem]:
        if within <= 0:
            return []
        limit, out = now + within, []
        for s in self.schedules():
            if not s.get("enabled") or s.get("paused") or self.schedule_running(s["id"]):
                continue
            times = [float(x) for x in (s.get("next_run_ts"), s.get("retry_at")) if x]
            if times and min(times) <= limit:   # a time already passed starts at the next scheduler tick, so it counts too
                out.append(WorkItem("schedule", s.get("name") or "", "starts", min(times), f"schedule:{s['id']}"))
        rows = self.store._all("SELECT id, title, status, wake_at, wait_on, auto_resume FROM workers "
                               "WHERE (status = 'blocked' AND wake_at > 0) OR (status = 'interrupted' AND auto_resume = 1)")
        for r in rows:
            if r["status"] == "blocked":
                at = float(r["wake_at"])
            else:
                wait = json.loads(r["wait_on"] or "{}")
                at = float(wait.get("until") or 0) if wait.get("kind") == "cut" else 0.0
            if at and at <= limit:
                out.append(WorkItem("job", r["title"] or "", "starts", at, f"job:{r['id']}"))
        for attempt, job in self.attempts.due_jobs(limit):
            out.append(WorkItem("payment", urlsplit(attempt["merchant_origin"] or "").hostname or "", "starts", job["at"],
                                f"payment:{attempt['id']}"))
        return out


def routes(app: Any, work: UpdateWork, owner: Callable[..., Any]) -> None:
    """GET /api/server-update/work?within=<seconds, default 0> (owner): {"items": [WorkItem.public()], "within": <seconds>}."""

    @app.get("/api/server-update/work", dependencies=[Depends(owner)])
    async def server_update_work(within: float = Query(0.0, ge=0)) -> dict[str, Any]:
        return work.public(within)
