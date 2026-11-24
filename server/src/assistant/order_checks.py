"""Later checks of an order whose outcome is unknown (docs/payments-v2.md rule 7).

A press of a pay control whose result nobody could read leaves its attempt (pay_terms.AttemptJournal) `unknown`, and the journal keeps
one check about FIRST_CHECK_SECONDS later. When it is due, the chat gets a hidden reminder (led by RECHECK_MARK, answered by the main
agent like a job's report): it names the browser task, the shop, the approved total and when the order was submitted, and asks the main
agent to continue that task (the job that pressed) so it looks for the order and records it with purchase_result. The first check also
sets the final one, FINAL_CHECK_SECONDS later (once its reminder is in the chat); an order found meanwhile (placed or not placed) skips it. After the final check there are
no more: the job's report tells the owner where to look. Nothing here presses, pays or decides an outcome; while the attempt is unknown
the tab's blocks (tools/purchase.py) refuse a new approval and a new press.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import datetime
from typing import Any
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from .pay_terms import FINAL_CHECK_SECONDS, PayLedger, money_minor
from .recheck import RECHECK_MARK

log = logging.getLogger(__name__)

REMINDER_NOTE = {
    "head": ("Order check, {which}: an order was submitted and its shop had not confirmed it. Browser task: {task}. Shop: {shop}. "
             "Total: {total}. Submitted: {pressed}."),
    "job": ("Continue that browser task now: tell it with worker_message (id {job}) that this is the {which} of that order, that it must "
            "look for the order on the shop's own pages (the confirmation page, the order list of the shop account) and record what it "
            "finds with purchase_result, and that it must not press, pay or order anything."),
    "no_job": ("That browser task cannot be continued, and a look-only job cannot record what it finds. If a report in this chat already "
               "showed this order on the shop's own page, start nothing and answer NO_REPLY. Otherwise start a background job of kind "
               "browser (it cannot pay; never kind checkout) on the shop's home page to look for this order on the shop's own pages and "
               "report what it sees (the order number and the total the shop shows)."),
    "rest": ("Never submit this order again and never start another purchase of it while its outcome is unknown. Say nothing to the "
             "owner now (answer NO_REPLY): the report comes back by itself, and then you tell the owner what was found."),
    "first": ("If it is still not confirmed then, tell the owner what was seen and that one final check comes in about {final} minutes; "
              "Kelo makes it by itself, so set up nothing."),
    "final": ("This is the final check. If it is still not confirmed then, Kelo checks no more: tell the owner what was seen and that "
              "they can look for the shop's confirmation in their email or in their account on the shop's site."),
}


def job_of(tab: str) -> str:
    """The background job whose own tab this is ("task:<job id>"), "" for any other tab."""
    return tab[len("task:"):] if tab.startswith("task:w") else ""


def local_time(ts: Any, zone: str) -> str:
    try:
        tz = ZoneInfo(zone or "UTC")
    except Exception:  # noqa: BLE001 - an unknown zone name: UTC
        tz = ZoneInfo("UTC")
    return f"{datetime.fromtimestamp(float(ts or 0), tz).strftime('%Y-%m-%d %H:%M')} ({tz.key})"


class OrderChecks:
    """`remind(text, key, stored)` hands the hidden reminder to the chat (server.py: worker_handoff, quiet and self-started) and calls
    `stored()` once it is in the conversation; `job_exists(job_id)`: that background job can still be continued; `timezone()`: the owner's
    zone for the time the reminder names; `stored_key(key)`: a reminder with that key is in the conversation already (an earlier try)."""

    def __init__(self, ledger: PayLedger, remind: Callable[[str, str, Callable[[], None]], None], *,
                 job_exists: Callable[[str], bool] = lambda job: False, timezone: Callable[[], str] = lambda: "UTC",
                 stored_key: Callable[[str], bool] = lambda key: False):
        self.ledger, self.remind, self.job_exists, self.timezone, self.stored_key = ledger, remind, job_exists, timezone, stored_key
        self.handing: set[str] = set()   # check ids whose reminder is on its way to the chat (memory only: a restart forgets it)

    async def tick(self) -> int:
        """Hand every due later check to the chat that is not on its way already; returns how many were handed. A check is done only once
        its reminder is stored (`handed`); one stored before a restart is done without a second reminder (its turn goes on by itself)."""
        n = 0
        for attempt, job in self.ledger.attempts.due_jobs():
            aid, jid = attempt["id"], job["id"]
            if jid in self.handing or (self.ledger.attempts.get(aid) or {}).get("state") != "unknown":
                continue
            key = f"order-check:{jid}"
            if self.stored_key(key):
                self.handed(aid, job)
                continue
            self.handing.add(jid)
            n += 1
            try:
                self.remind(self.reminder(attempt, final=job["kind"] != "first"), key, lambda a=aid, j=job: self.handed(a, j))
            except Exception:  # noqa: BLE001 - one reminder that could not be handed never stops the others; the next tick tries again
                self.handing.discard(jid)
                log.warning("order check %s could not be handed to the chat", jid, exc_info=True)
        return n

    def handed(self, aid: str, job: dict[str, Any]) -> None:
        """The reminder of `job` is in the chat: the check is done, and the first one sets the final one (once)."""
        self.handing.discard(job["id"])
        row = self.ledger.attempts.get(aid)
        if row is None or any(j["id"] == job["id"] and j["done"] for j in row["check_jobs"]):
            return
        self.ledger.attempts.finish_job(aid, job["id"])
        if job["kind"] == "first":
            self.ledger.attempts.add_job(aid, "final", self.ledger.clock() + FINAL_CHECK_SECONDS)

    def release(self, key: str) -> None:
        """The hand-off ended without storing its reminder (no model set, an error): the next tick hands it again."""
        self.handing.discard(key.removeprefix("order-check:"))

    def reminder(self, attempt: dict[str, Any], *, final: bool) -> str:
        facts = self.ledger.attempts.facts(attempt["id"])
        job = job_of(str(attempt.get("owner") or ""))
        live = bool(job) and self.job_exists(job)
        which = "the final check" if final else "the first check"
        origin = str(attempt.get("merchant_origin") or "")
        host = urlsplit(origin).hostname or origin
        shop = f"{facts['merchant_name']} ({host})" if facts.get("merchant_name") else host
        total = (money_minor(int(facts["total_minor"]), str(facts.get("currency") or "")) if facts.get("total_minor") is not None
                 else "not recorded")
        lines = [RECHECK_MARK,
                 REMINDER_NOTE["head"].format(which=which, task=f"background job {job}" if job else "a buying run that has ended",
                                              shop=shop, total=total,
                                              pressed=local_time(attempt.get("pressed_at") or attempt.get("created_at"), self.timezone())),
                 REMINDER_NOTE["job"].format(job=job, which=which) if live else REMINDER_NOTE["no_job"],
                 REMINDER_NOTE["rest"],
                 REMINDER_NOTE["final"] if final else REMINDER_NOTE["first"].format(final=FINAL_CHECK_SECONDS // 60)]
        return "\n".join(lines)
