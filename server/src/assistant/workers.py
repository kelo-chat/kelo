"""Background jobs: the main agent hands a self-contained job to a run of its own with `delegate` and the chat stays free.

A job (a "worker" in the code and the API) is a separate agent run: its own transcript (not the conversation), the user's main model,
the same tools minus the ones that start or steer jobs (one level only: a job cannot start another; signing in uses the vault tools
inside it), its own browser tab (owner key "task:<id>") and a much larger step budget than a chat turn (Limits), renewed in stretches
while it makes progress (STRETCH_NOTE). It has no step, time or token budget (owner 2026-11-22): it keeps going until it calls
`report(status, summary, details?, keep_tab?)`, and report is accepted only when the work is done, the job needs the user, or no
permitted way is left (the report gate, report_tool):
  done         the job is complete (every item of its list done or skipped)
  needs_input  waiting for the user (a login, a choice, a one-time code, a step on the page)
  blocked      a hard stop (the site refuses; a human check the agent could not do is handed to the user while the step waits, see
               BrowserSession.snapshot)
  failed       the server's own outcome: something broke, or the model stayed away (a job never reports it itself)
The list of a job that works through items is kept by the server (job_items.py: job_progress items), so a stretch, a resume or a
pick-up never redoes or recounts a finished item.
The report goes back to the main conversation as a hidden handoff message (stored, never shown as the user's words); the main agent then
decides what to tell the user, or says nothing (NO_REPLY) when a quiet run has nothing worth saying. A paused job (needs_input / blocked /
interrupted) goes on where it stopped, same tab and same transcript, with `resume`: from the main agent, from the app
(POST /api/workers/{id}/resume), or on its own when the login it asked for is saved or the user hands its browser tab back.

Every step of a job is a turn of the server (start_turn): approvals reach the user like any unattended run (card + notification, payments
still only through checkout_review), browser cards and the live view work, and each run of a job is a task in the task log, linked to the
task that started the job (tasks.parent_id / worker_id).

A cut job (a restart or a lost browser, job_cuts.py): the checkpoint is the finished tool call. The one call that was running at the
cut gets a cut result chosen by what it could have done: a read is done again; a step that sends, changes or deletes is checked first
(its ledger record is unknown until action_result); a pay press is never pressed again for the same order (the shop's page decides).
It goes on by itself at once, then after 60 s and 300 s; a fourth cut in a row at the same step stops it as blocked, and the owner
decides (a manual resume starts the count again). A finished tool call after a pick-up resets the count.

State lives in SQLite (tables workers, worker_messages, job_items). The transcript is rebuilt from the turn's events as they happen, so a restart loses
at most the step in flight. On start-up a job that was running is marked interrupted and resumed (in a new tab when its tab is gone, told
to go on from the history above).
"""

from __future__ import annotations

import asyncio
import contextvars
import json
import logging
import re
import secrets
import time
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from typing import Any
from urllib.parse import urlsplit

from fastapi import Depends, FastAPI, HTTPException, Request
from pydantic import BaseModel, Field

from . import tool_labels, tool_roles
from .chat_views import PHONE_KEY
from .activity import TASK_TITLE_CHARS, host_of, told, title_from
from .agent import Tool, emit_ui, inbox
from .agent.loop import ToolStopped
from .agent.found_secrets import scrub
from .agent.loop import digest_tool_results
from .compaction import CONTEXT_REJECT_SHARE, request_tokens
from .i18n import N_, t
from .stop_reports import AT_LINE, DONE_LINE, NOTHING_DONE
from .job_cuts import Cut, cut_result, next_pickup, open_calls, pickup_note
from .job_items import JobItems
from .outside_rule import OWNER_SOURCES
from .shopping import ProductResults, pages_read, verify
from .tools.sites import registrable
from .tool_error import ToolError
from .tool_error import ToolError

log = logging.getLogger("uvicorn.error")

KINDS = ("browser", "research", "general", tool_roles.CHECKOUT_KIND, tool_roles.PHONE_KIND)
REPORT_STATUSES = ("done", "needs_input", "blocked")   # what a job reports; "failed" is the server's own outcome (STATUSES)
REPORT_NEEDS = ("answer", "site_data_reset")       # report(need=...): a typed reason the code may branch on; the summary is never read
REPORT_REASONS = ("site_refused", "sign_in", "human_check", "not_available", "site_error", "site_limit", "owner_decision")
STATUSES = ("running", "needs_input", "blocked", "done", "failed", "stopped", "interrupted")
PAUSED = ("needs_input", "blocked", "interrupted")
# the job fields where it stands (Workers.standing reads them): a write of one of them tells a scheduled run that waits for the job
STANDING_FIELDS = frozenset({"status", "auto_resume", "wake_at", "wait_on"})
MAIN_ONLY = ("delegate", "workers_list", "worker_status", "worker_message", "worker_stop", "resume",
             "await_reply", "followup_snooze", "followup_cancel",   # these three: follow-ups (followups.py) are the main chat's
             "set_owner_settings", "finish_first_chat",   # the first conversation is the main chat's (first_chat.py)
             "set_tone",   # how Kelo talks to the user: changed only when the user asks in the chat
             "browser_forget_site", "browser_profiles", "browser_profile_delete", "browser_try_site_again",   # sign-in data controls and the try-again: the owner asks the chat
             "chat_view")   # the browser or phone shown in the chat is hidden only by the main agent (chat_views.py)
HANDOFF_MARK = "[Handoff from a background job, not from the user]"   # leads the hidden message; GET /api/messages leaves these out
ALREADY_SAID_NOTE = ("Already told the owner in the chat after this job was started or sent on (your own words): {said}\n"
                     "Do not say any of that again. Say only what is new since then: what the job did or found, and what is needed now.")
STARTED_BY_HANDOFF = ("This job was started by the user's automatic job \"{name}\" and was given its instructions (the user's words): "
                      "{prompt}\nTell the owner what those instructions ask to be told; reply exactly NO_REPLY only when they ask to hear "
                      "nothing in a case like this one. Do not do the job's work yourself: when the report shows that a part of the "
                      "instructions was not done, say which part.")


def _is_note(m: dict[str, Any]) -> bool:
    """A text note of the user or the server to a job (a relayed message, a resume note, a nudge): never left out by _fit."""
    return m.get("role") == "user" and isinstance(m.get("content"), str)


def already_said(messages: list[dict[str, Any]], since: float) -> str:
    """The chat's own replies written since `since` (the start of the job's run), oldest first, joined; "" when there are none or the
    start is not known."""
    if since <= 0:
        return ""
    said = [m["content"].strip() for m in messages if m.get("role") == "assistant" and isinstance(m.get("content"), str)
            and float(m.get("created_at") or 0) >= since - 2 and m["content"].strip()]
    return " / ".join(said)
STATUS_HEAD = {"done": N_("Finished"), "needs_input": N_("Needs your help"), "blocked": N_("Got stuck"), "failed": N_("It did not work out")}
RESTART_REASON = N_("Stopped because the server restarted")   # translate with t() where it is saved or shown
LIMIT_RETRY = 1800.0   # a job paused by the usage limit with no reset time known looks again after this long
KEEP_WORKERS = 200          # finished jobs kept (with their transcripts); older ones are forgotten
LINES_KEPT = 40             # activity lines kept per job
PAUSED_TAB_SECONDS = 86400.0   # a paused job keeps its tab this long (the user may take it over and hand it back)
KEPT_TAB_SECONDS = 3600.0      # a finished job that asked to keep its tab keeps it this long
STARTED_BY_BRIEF = ("[Not from the user: this job was started by the user's automatic job \"{name}\". Its instructions, in the user's "
                    "own words, follow. Every one of them that belongs to your part of the work is yours, also when the job text above "
                    "leaves it out: what to record and where, what to report, the rules the user set. A part the job text gives to "
                    "someone else is not yours, and these instructions start no other work.]\n{prompt}")
NEWEST_NOTE = ("Messages that come after this brief (the user's answers and updates passed on to you) are newer than it: on anything they change, "
               "follow the newest; keep the rest of the brief.")
CUT_NOTE = "[This step was cut off (a restart or a stop) before it gave a result. Check the page before you go on.]"
PICKED_UP_LINE = N_("Picked up where it stopped after the Kelo server restarted")
BROWSER_PICKED_UP_LINE = N_("The browser restarted; it went on in a new tab")
CUT_LOOP_LINE = N_("Stopped: the Kelo server restarted {n} times while this job was at the same step. Resume it to try again.")
DRAIN_SECONDS = 25.0   # a stop waits this long for a step that sends, changes or pays to finish before it cuts it (job_cuts.py)
# A job has no step, time or token budget (owner 2026-11-22): it goes on in stretches (Limits.steps is only the loop check's window) as long
# as a stretch got somewhere (new distinct tool calls that succeeded: a new item handled, a new result read). A stretch without any is a
# loop (the same steps again) and stops the job.
# The payment split (docs/browser-workers.md): a job that finds things has no paying tool; a job of kind "checkout" pays and cannot search.
FINDER_NOTE = (" You have no payment tools: you can fill a cart and read a checkout page, but you cannot pay. When the job ends at a purchase, "
               "report done and put a checkout brief in details so a payment specialist can finish it without asking: the shop's address "
               "and the cart or checkout page, each item with its variants and quantity, the quoted total and currency, delivery and contact "
               "choices already made, the limits the user set, and the stage to stop at.")
CHECKOUT_BRIEF = ("You are the payment specialist. You complete one checkout and nothing else: you cannot search the web or start other jobs. "
                  "Start on the shop's home page named above, click to the cart like a person, check the cart against the assignment (items, variants, quantities, total, currency, delivery), "
                  "fill the delivery and contact fields with your page tools, then pay only through checkout_review (draft, then ready) and "
                  "checkout_submit, and read the shop's own confirmation and call purchase_result. When the cart differs from the "
                  "assignment (another item, a higher price, an extra fee, a sign-up) or a choice is missing, do not guess: report "
                  "needs_input and name it. When the offer is gone or the shop refuses, report blocked. Never start a second purchase for "
                  "an order whose outcome is not settled. Put the outcome (placed, not_placed or unknown) and the confirmation in the report. "
                  "A purchase with no cart (a ticket, a booking, a form on the page) has no cart to check: the choices you make on the "
                  "page as the assignment says are the order, and they are not a missing choice.")
# a schedule's ordered purchase goes to the payment specialist from the start (start_job): the assignment's own steps come first
ORDERED_STEPS = ("This is the one purchase the schedule ordered, done by you from start to end. The assignment's own steps are part of "
                 "it and come before paying: first look at the site's own record of what is already bought (its history or order "
                 "page), then make the choices on the page, then pay. When that record shows this purchase is already made, do not "
                 "pay: report done and say what the record shows.")
# an older checkout job of the same schedule that only waited and never paid, closed by the schedule's next run (start_job)
# a scheduled run asked to go on with a job of an earlier run (resume, or worker_message to one that stopped): code decides, not the model
RESUME_OTHER_RUN = ("Not resumed: job {id} belongs to an earlier run{when} and is {status}. This run starts its own job: delegate the schedule's "
                    "task as its instructions say (the earlier job's history is not this run's). Its report is in worker_status if you need "
                    "what it found.")
CLOSED_NOT_PLACED = ("Closed as not placed by the next run of its schedule: it was waiting and nothing was paid (no pay control was "
                     "pressed).")
# the owner's urgent notice when a run nobody watches could not start its purchase for that reason (server.py: activity.notify);
# the job is named as the apps show it (its title), never by its id
OPEN_CHECKOUT_NOTICE = N_("The purchase was not started: the checkout job \"{title}\" on {site} is still open. Please look at that job.")
OPEN_CHECKOUT_NOTICE_UNNAMED = N_("The purchase was not started: a checkout job on {site} is still open. Please look at that job.")


def open_checkout_text(row: dict[str, Any]) -> str:
    """The body of that notice, in the current language: the job by its title (what the apps list), never its id."""
    site = host_of(str(row.get("url") or ""))
    title = " ".join(str(row.get("title") or "").split())
    return t(OPEN_CHECKOUT_NOTICE, title=title, site=site) if title else t(OPEN_CHECKOUT_NOTICE_UNNAMED, site=site)
# a run nobody watches asked for a checkout on a shop whose older checkout job is still open (start_job)
OPEN_CHECKOUT_REPORT = ("Not started: checkout job {job} (\"{title}\") on {host} is still open, and a shop gets one checkout job at a time. "
                        "Nothing was bought or paid now. Do not resume or message that job from this run, and do not try another way: end "
                        "this run and report, in one line, that this purchase was not started because the checkout job \"{title}\" on {host} "
                        "is still open and the owner should look at it. Name that job by its title, not by its id.")
# The phone split (docs/phone-worker.md): only a job of kind "phone" drives the Android device; every other run has no phone tool.
PHONE_NOTE = (" You have no phone tools: when the job needs an app on the Android device, say so in details and put a phone brief there "
              "(the app, the goal in the user's terms, the choices already made, the limits the user set, where to stop), so a phone job "
              "can do it without asking.")
# The browser split (docs/browser-workers.md): the chat does not click or type on websites; the instructions every run reads say so, so a job is told it is the one.
BROWSER_NOTE = (" Your instructions say the chat gives website work to a job: you are that job, so click, type and sign in with your own browser "
                "tools yourself. You have no one to ask but the user: report needs_input with one clear question.")
PHONE_BRIEF = ("You are the phone worker: the one job that drives the Android device, and you do only the assignment above, in the app it "
               "names. You cannot search the web, use a browser or start other jobs. Look at the screen (android_look) before you tap "
               "or type; open the app (android_open) when it is not in front. You cannot see the conversation: do not guess. When the "
               "app shows something the assignment does not cover (a choice, a sign-in you cannot do with a saved login, a permission "
               "dialog you may not answer, an order or a price that differs from the assignment), stop and report needs_input with the "
               "question, the options and your recommendation. A step that needs the user's own hands (a human check, a screen you "
               "cannot read) is theirs: report needs_input saying what they must do on the phone; the agent you report to hands them the phone "
               "and resumes you. A new app's first screens (a permission dialog, an intro, an ad, a rating box, terms) are handled by the tool "
               "results: when one names the controls that get through, use them, and put each \"First-run step\" line a tool result gave "
               "into your report. Stop where the assignment says to stop; never go beyond it. The user may watch "
               "the device on the phone card and take it over: follow what the tool results say.")
CHUNK_PROGRESS = 1
STRETCH_PLAIN = "[Not from the user: the job goes on. Continue from the steps above; do not redo finished steps.]"
STRETCH_NOTE = ("[Not from the user: the job goes on. {record} Go on with the next item that is not finished; do not redo finished "
                "ones.]")
GO_ON_NOTE = ("[Not from the user: you stopped without report while items of the list are left. {record} Go on with the next item; "
              "report only when every item is done or skipped, or something stops you.]")
REPORT_TOO_EARLY_NOTE = ("Not recorded: by the server's record {finished} of {total} items are finished and {left} are not{later}. A long "
                         "list or slow pages are not reasons to stop: the job has no step or time budget and goes on as long as items get "
                         "finished. Go on with the next item now. Report before the list is finished only when something stops you that "
                         "you cannot get past yourself, and name it in reason.")
DONE_TOO_EARLY_NOTE = ("Not recorded: by the server's record {finished} of {total} items are finished and {left} are not{later}. done "
                       "means every item is done or skipped with why. Record what you finished or skipped with job_progress(items=...), "
                       "correct total if the list is shorter than you said, or go on with the next item.")
# the job's list rules (its brief, after the sentence about many items): English, general, no site words
LIST_RULES = (
    "Before the first item, and again whenever you go on after a stop, look at the site's or app's own record of what is already done "
    "(its history, order or application list, or the item's own status) and do not do those again. Keep the job's list with job_progress: "
    "total once you know it, and each item as soon as it is finished: done (only when the site showed that it went through), skipped (with "
    "why, for example already done before) or later (you must come back to it, with why). The server keeps that list for this job across "
    "restarts and resumes, and the user's report counts from it: an item recorded done stays done, so never redo it and never count it "
    "again. Keep to the list you found for the request; do not swap in items that only match later. Work in order and keep going until "
    "every item is done or skipped, or something really stops you (a sign-in, a check you cannot pass, a choice or payment only the user "
    "can make, a limit or refusal from the site). There is no step or time budget: long work may take hours, and that is expected. Never "
    "stop to ask whether to continue, and never ask the user to tell you to continue. If the assignment asks to hear how far you are along "
    "the way, job_progress shows it; report ends the job, so it is only for the end."
)
NO_PROGRESS = N_("Stopped: the last steps went in circles without getting anywhere. Start it again to go on.")
NUDGE = ("[Not from the user: you stopped without calling report. Call report now with the outcome (done, needs_input or blocked) and a "
         "short summary.]")

current_worker: ContextVar[str] = ContextVar("current_worker", default="")      # the job this run belongs to ("" = not a job)
# the turn running now, set by the server in each turn: {"task_id", "turn_id", "source", "unattended"}
current_turn: ContextVar[dict[str, Any] | None] = ContextVar("current_turn", default=None)

SCHEMA = """
CREATE TABLE IF NOT EXISTS workers (
    id TEXT PRIMARY KEY, kind TEXT NOT NULL, title TEXT NOT NULL, task TEXT NOT NULL, url TEXT NOT NULL DEFAULT '',
    files TEXT NOT NULL DEFAULT '[]', status TEXT NOT NULL, parent_task_id INTEGER, parent_source TEXT NOT NULL DEFAULT 'chat',
    task_id INTEGER, turn_id TEXT NOT NULL DEFAULT '', tab TEXT NOT NULL, created_at REAL NOT NULL, updated_at REAL NOT NULL,
    finished_at REAL, steps INTEGER NOT NULL DEFAULT 0, max_steps INTEGER NOT NULL, deadline_at REAL NOT NULL, minutes INTEGER NOT NULL,
    input_tokens INTEGER NOT NULL DEFAULT 0, output_tokens INTEGER NOT NULL DEFAULT 0, token_cap INTEGER NOT NULL,
    report TEXT NOT NULL DEFAULT '', wait_on TEXT NOT NULL DEFAULT '', login TEXT NOT NULL DEFAULT '', last_url TEXT NOT NULL DEFAULT '',
    status_text TEXT NOT NULL DEFAULT '', lines TEXT NOT NULL DEFAULT '[]', error TEXT NOT NULL DEFAULT '', keep_tab INTEGER NOT NULL DEFAULT 0,
    segments INTEGER NOT NULL DEFAULT 0, auto_resume INTEGER NOT NULL DEFAULT 0, wake_at REAL NOT NULL DEFAULT 0, retries INTEGER NOT NULL DEFAULT 0,
    question_id TEXT NOT NULL DEFAULT '', cut TEXT NOT NULL DEFAULT '', cuts INTEGER NOT NULL DEFAULT 0,
    pickups INTEGER NOT NULL DEFAULT 0, picked_up_at REAL NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS worker_messages (
    worker_id TEXT NOT NULL, seq INTEGER NOT NULL, message TEXT NOT NULL, PRIMARY KEY (worker_id, seq));
"""


def new_question_id() -> str:
    """The id of a job's open question: `q_` and 16 hex digits (worker_message's answer_to names it)."""
    return "q_" + secrets.token_hex(8)


BUSY_GIVE_UP = 48 * 3600.0   # a job waiting for a busy / unreachable model gives up after this long in all


BRIEF_TOO_LONG = N_("The job did not run: its instructions are too long for the model. Shorten the request or split it into smaller jobs.")
JOB_TOO_LONG = N_("The job stopped: what it has done so far no longer fits the model's window, so the model refused the next step.")


@dataclass(slots=True)
class Limits:
    """How long one stretch of a job's work may be before the loop check looks at it (no step, time or token budget and no cap on
    jobs at once: owner 2026-11-22). A stretch that got somewhere goes on with the next one; a stretch that did not stops the job."""
    steps: int = 200           # source: owner 2026-11-29 item 36 Q-C15 (kept as the owner's value; research: half, general and the others: under a third)

    def stretch(self, kind: str) -> int:
        share = {"browser": 1.0, "research": 0.5, tool_roles.CHECKOUT_KIND: 0.5, tool_roles.PHONE_KIND: 0.5}.get(kind, 0.3)
        return max(10, int(self.steps * share))


@dataclass
class WorkerHost:
    """What the server lends the jobs."""
    start_turn: Callable[..., Any]                       # (row, messages, max_steps, tools, observe) -> Turn (has .id .task_id .ended .done .final_status)
    cancel_turn: Callable[[Any], None]
    handoff: Callable[[dict[str, Any], str, str], Awaitable[None]]    # (row, hidden message, notification head)
    emit: Callable[[dict[str, Any], list[int], list[str]], Awaitable[None]]   # a turn event to the running turns of these tasks / ids
    tools: Callable[[], list[Tool]]                      # every tool of the app (the jobs' list is made from it)
    browser: bool = False
    pay_split: bool = True                               # only a job of kind "checkout" has the payment tools (tool_roles.py)
    phone_split: bool = True                             # only a job of kind "phone" has the phone tools (tool_roles.py)
    browser_split: bool = True                           # the chat does not click or type on websites; a job does (tool_roles.py)
    tab_open: Callable[[str], bool] = lambda _k: False
    has_picture: Callable[[str], bool] = lambda _k: False
    controlled: Callable[[str], bool] = lambda _k: False
    retire_tab: Callable[[str], Awaitable[Any]] | None = None
    login_saved: Callable[[str], bool] = lambda _n: False
    window: Callable[[], int] = lambda: 150_000
    bind_profile: Callable[[str, str], Any] = lambda _key, _profile: None   # (tab key, named browser profile id): the job's window opens in it
    on_delegate: Callable[[str, str], Any] = lambda _turn_id, _wid: None   # (parent turn id, job id): the job takes on the turn's permissions
    on_end: Callable[[str, str], Any] = lambda _wid, _status: None   # (job id, status) a job ended without a report (stopped)
    on_over: Callable[[str], Any] = lambda _wid: None   # (job id) the job is done, failed or stopped: what was allowed for it ends now
    on_state: Callable[[str], Any] = lambda _wid: None   # (job id) it reported, ended, was stopped or went on: a scheduled run waiting for it updates its record (scheduled_runs.HandedRuns)
    run_occurrence: Callable[[int | None], int | None] = lambda _run: None   # (a schedule run id) the occurrence it belongs to (its first run's id)
    job_run: Callable[[str, int | None], int | None] = lambda _wid, _task: None   # (job id, the task that started it) the schedule run it was started in
    started_by: Callable[[str], dict[str, Any] | None] = lambda _source: None   # (the job's parent_source) the automatic job that started it: {"name", "prompt"}; None for any other starter
    # the model's usage limit (model_limits.py): the paused line, the hold's end now (None = not held), and the one notice
    # (row, until) -> True once it was given (False: not now, e.g. quiet time)
    limit_text: Callable[[float | None], str] = lambda _until: ""
    limit_until: Callable[[], float | None] = lambda: None
    limit_notice: Callable[[dict[str, Any], float], bool] = lambda _row, _until: True
    # how far the job's allowed items are: (done, total) from its task permissions, or None
    progress: Callable[[str], tuple[int, int] | None] = lambda _wid: None
    # is a running turn working with this browser tab / the phone right now? (a hand-back then needs no hidden message: the turn gets the note)
    turn_on: Callable[[str], bool] = lambda _k: False
    # a cut job (job_cuts.py): the unknown records of a task as (id, tool, what it was); the open pay attempt of a tab; the tab book's
    # state of a tab ("kept" | "new" | "held" | "none"); moving records to a picked-up run; is a step that sends or pays in flight?
    cut_records: Callable[[int | None], list[tuple[int, str, str]]] = lambda _task: []
    cut_pay: Callable[[str], str | None] = lambda _tab: None
    tab_state: Callable[[str], str] = lambda _tab: "none"
    adopt_records: Callable[[list[int], int | None], None] = lambda _ids, _task: None
    step_busy: Callable[[], bool] = lambda: False
    # (url) when the running scheduled run's own purchase permission names this site and still has its purchase left
    # (schedule_grants.ordered_purchase): what that permission covers, in the owner's words (purchase_cover); "" otherwise
    ordered_site: Callable[[str], str] = lambda _url: ""
    # (url) the answer that ends a scheduled run when an earlier try of the SAME occurrence already placed its order on this site
    # (schedule_grants.ALREADY_BOUGHT); "" otherwise: nothing is handed over, nobody is asked
    occurrence_done: Callable[[str], str] = lambda _url: ""
    # (tab) the payment journal shows this tab never paid and has nothing in flight (pay_terms.AttemptJournal.settled_unpaid)
    pay_settled: Callable[[str], bool] = lambda _tab: False
    # (job row, schedule name) a run nobody watches could not start its purchase: an older checkout job of the shop is open; the
    # owner's urgent notice (activity.notify), whatever the run's own summary says
    open_checkout_notice: Callable[[dict[str, Any], str], Any] = lambda _row, _name: None


@dataclass
class _Live:
    task: asyncio.Task | None = None
    started_at: float = 0.0                        # when this run of the job began (_launch)
    turn: Any = None
    inbox: list[dict[str, Any]] = field(default_factory=list)
    stop: bool = False
    report: dict[str, Any] | None = None
    product_refused: int = 0
    report_products: list[Any] | None = None
    seen: set[str] = field(default_factory=set)   # distinct tool calls that succeeded in this job (progress)
    chunk_progress: int = 0                        # of them, in the stretch of work going on now
    stretches: int = 0                             # stretches begun since the job was (re)started
    go_on_mark: int = 0                            # the list's finished count when a note last told the job to go on (GO_ON_NOTE)
    progress: str = ""                             # "300 / 1,545 · label" from job_progress: stays on the job card while it works


class _Recorder:
    """The job's transcript, rebuilt from the turn's events as they come and written row by row (a restart keeps every finished step)."""

    def __init__(self, workers: Workers, wid: str, start: int, live: _Live | None = None):
        self.w, self.wid, self.start, self.next = workers, wid, start, start
        self.live = live
        self.text: list[str] = []
        self.open: dict[str, str] = {}
        self.calls: dict[str, str] = {}
        self.started = 0
        self.step_limit = False
        self.done: dict[str, Any] | None = None
        self.error = ""
        self.login = ""
        self.device = False   # the job showed the phone to the owner (a "device" card): it waits on the phone, not on a tab
        self.cleared = False  # the first finished call of this stretch resets the job's cut count (a pick-up that made progress)

    def add(self, msg: dict[str, Any]) -> None:
        self.w._append(self.wid, self.next, msg)
        self.next += 1

    def flush_text(self) -> None:
        t = "".join(self.text)
        self.text.clear()
        if t.strip():
            self.add({"role": "assistant", "content": t})

    def __call__(self, item: dict[str, Any] | None) -> None:
        try:
            self._see(item)
        except Exception:  # noqa: BLE001 - the record never breaks the job
            log.exception("worker %s: could not record a step", self.wid)

    def _see(self, item: dict[str, Any] | None) -> None:
        if item is None:
            self.flush_text()
            for cid in list(self.open):
                self.add({"role": "tool", "tool_call_id": cid, "content": CUT_NOTE})
            self.open.clear()
            return
        kind = item.get("type")
        if kind == "text":
            self.text.append(str(item.get("text", "")))
        elif kind == "tool_started":
            t = "".join(self.text)
            self.text.clear()
            self.add({"role": "assistant", "content": t or None, "tool_calls": [{"id": item["id"], "type": "function", "function": {
                "name": item["name"], "arguments": json.dumps(item.get("arguments") or {}, ensure_ascii=False)}}]})
            self.open[item["id"]] = item["name"]
            self.calls[item["id"]] = item["name"] + " " + json.dumps(item.get("arguments") or {}, ensure_ascii=False, sort_keys=True)
            self.started += 1
            self.w._line(self.wid, item)
        elif kind == "tool_result":
            key = self.calls.pop(str(item.get("id")), "")
            if key and self.live is not None and not item.get("is_error") and key not in self.live.seen:
                self.live.seen.add(key)
                self.live.chunk_progress += 1
            if item.get("id") in self.open:
                self.open.pop(item["id"])
                self.add({"role": "tool", "tool_call_id": item["id"], "content": str(item.get("output", ""))})
            if not item.get("is_error") and not self.cleared:
                self.cleared = True
                self.w._clear_cuts(self.wid)
            out = str(item.get("output", ""))
            if item.get("name") == "request_login" and not item.get("is_error") and (m := re.search(r"browser_login\(name='([^']+)'\)", out)):
                self.login = m.group(1)
                self.w._update(self.wid, login=self.login)
        elif kind in ("retry", "fallback"):   # the turn starts over from the same messages: forget what this pass wrote
            self.w._truncate(self.wid, self.start)
            self.next, self.started = self.start, 0
            self.text.clear()
            self.open.clear()
        elif kind == "step_limit":
            self.step_limit = True
        elif kind == "done":
            self.done = item
        elif kind == "error":
            self.error = str(item.get("message", ""))
        elif kind == "device":
            self.device = True
        elif kind == "browser":
            self.w._update(self.wid, last_url=str(item.get("url") or "")[:500], status_text=self.w._status(self.wid, str(item.get("status") or "")))


# ---- the app's API for jobs (mounted by the server; contracts next to serialize() in server.py) ------------------------------------
class ResumeIn(BaseModel):
    note: str = Field(default="", max_length=4000)


class WorkerMessageIn(BaseModel):
    text: str = Field(min_length=1, max_length=4000)
    secrets: str | None = Field(default=None, pattern="^(allow|mask)$")   # as the chat's TalkIn.secrets (secret_guard.py)


@dataclass(frozen=True, slots=True)
class JobStart:
    """What starting a job did: `wid` the job now running ("" = none started), `text` the delegate tool's answer (an "Error: ..." line when none started)."""
    wid: str
    text: str


@dataclass(frozen=True)
class JobStanding:
    """Where a job stands for whoever waits on it: working (it goes on by itself), waiting (for the owner) or over."""
    state: str          # "working" | "waiting" | "over"
    status: str         # the job's own status (STATUSES), or "gone" when its row no longer exists
    summary: str = ""   # its last report's summary, else its error ("" when neither)
    task_id: int | None = None   # the run's task the job was handed from (its parent task; None for a chat job)


def _task_of(r: dict[str, Any]) -> int | None:
    return int(r["parent_task_id"]) if r.get("parent_task_id") else None


class Workers:
    def __init__(self, store: Any, host: WorkerHost, limits: Limits | None = None, *, resume_on_start: bool = True,
                 clock: Callable[[], float] = time.time, enabled: bool = True):
        self.store, self.host, self.limits, self.resume_on_start, self._clock = store, host, limits or Limits(), resume_on_start, clock
        self.enabled = enabled   # ASSISTANT_WORKERS=0 (settings.workers_on): no job starts in this copy
        self.products = ProductResults(store)
        self.chat_views: Any = None   # the chat's views (chat_views.py), set by server.py
        self._live: dict[str, _Live] = {}
        self._owner_words: dict[str, tuple[str, str]] = {}   # job -> (key, the owner's own message passed to it); done_once uses it once
        self._handing: set[str] = set()   # jobs whose report is being handed to the chat in this process (hand_report)
        self._closing = False
        self._cut_seen: set[str] = set()            # jobs this process already cut at its start (startup may run again after a Keyguard unlock)
        with store._lock:
            store._db.executescript(SCHEMA)
            have = {r[1] for r in store._db.execute("PRAGMA table_info(workers)")}
            if "wake_at" not in have:
                store._db.execute("ALTER TABLE workers ADD COLUMN wake_at REAL NOT NULL DEFAULT 0")
            if "retries" not in have:
                store._db.execute("ALTER TABLE workers ADD COLUMN retries INTEGER NOT NULL DEFAULT 0")
            if "report_owed_at" not in have:   # when a settled job's report became owed to the chat; cleared once the chat has it
                store._db.execute("ALTER TABLE workers ADD COLUMN report_owed_at REAL")
            if "question_id" not in have:   # the id of the open question of a job that reported needs_input ("q_" + 16 hex), "" otherwise
                store._db.execute("ALTER TABLE workers ADD COLUMN question_id TEXT NOT NULL DEFAULT ''")
            if "items_total" not in have:   # the total of the job's list (job_progress total; 0 = not told): job_items.py
                store._db.execute("ALTER TABLE workers ADD COLUMN items_total INTEGER NOT NULL DEFAULT 0")
            if "parent_cond" not in have:   # the conditional task (watcher:N / schedule:N) that handed the job over, "" for a chat
                store._db.execute("ALTER TABLE workers ADD COLUMN parent_cond TEXT NOT NULL DEFAULT ''")
            for col, ddl in (("profile", "TEXT NOT NULL DEFAULT ''"), ("cut", "TEXT NOT NULL DEFAULT ''"), ("cuts", "INTEGER NOT NULL DEFAULT 0"),
                             ("pickups", "INTEGER NOT NULL DEFAULT 0"), ("picked_up_at", "REAL NOT NULL DEFAULT 0")):
                if col not in have:   # job_cuts.py: the last cut, the cuts in a row, the pick-ups, when the last one started
                    store._db.execute(f"ALTER TABLE workers ADD COLUMN {col} {ddl}")
            if "parent_self_started" not in have:   # the run that handed the job over was self-started: so is the job (no cards)
                store._db.execute("ALTER TABLE workers ADD COLUMN parent_self_started INTEGER NOT NULL DEFAULT 0")
            for col in ("parent_kelo_words", "parent_owner_tap"):
                if col not in have:   # whether the run that handed the job over spoke in Kelo's words / was started by his tap (outside_rule.asked_by_owner)
                    store._db.execute(f"ALTER TABLE workers ADD COLUMN {col} INTEGER NOT NULL DEFAULT 0")
            if "reusable" not in have:   # whether the finished job is worth keeping as a skill (skill_worth.py); NULL = not judged yet
                store._db.execute("ALTER TABLE workers ADD COLUMN reusable INTEGER")
            store._db.commit()
        self.items = JobItems(store, clock, self._items_total)   # the list each job keeps (job_items.py)

    def _items_total(self, wid: str) -> int:
        r = self._row(wid)
        return int(r["items_total"] or 0) if r is not None and "items_total" in r.keys() else 0

    def _finished(self, wid: str) -> int:
        """The items of this job's list that are finished (done or skipped) by the server's record; 0 when it keeps no list."""
        return self.items.tally(wid, self._items_total(wid)).finished if self.items.kept(wid) else 0

    # ------------------------------------------------------------------ storage
    def _row(self, wid: str) -> dict[str, Any] | None:
        rows = self.store._all("SELECT * FROM workers WHERE id = ?", (str(wid),))
        return rows[0] if rows else None

    def _update(self, wid: str, **fields: Any) -> None:
        if not fields:
            return
        fields["updated_at"] = self._clock()
        if "finished_at" in fields:   # a new run state (resumed, finished again): its skill verdict is judged again (skill_worth.py)
            fields.setdefault("reusable", None)
        cols = ", ".join(f"{k} = ?" for k in fields)
        self.store._run(f"UPDATE workers SET {cols} WHERE id = ?", (*fields.values(), wid))
        if STANDING_FIELDS & fields.keys():   # where the job stands changed: a scheduled run waiting for it follows (scheduled_runs.HandedRuns)
            self._state_changed(wid)

    def _append(self, wid: str, seq: int, msg: dict[str, Any]) -> None:
        self.store._run("INSERT OR REPLACE INTO worker_messages(worker_id, seq, message) VALUES(?,?,?)",
                        (wid, seq, json.dumps(msg, ensure_ascii=False)))

    def _truncate(self, wid: str, seq: int) -> None:
        self.store._run("DELETE FROM worker_messages WHERE worker_id = ? AND seq >= ?", (wid, seq))

    def _next_seq(self, wid: str) -> int:
        return int(self.store._all("SELECT COALESCE(MAX(seq), -1) + 1 AS n FROM worker_messages WHERE worker_id = ?", (wid,))[0]["n"])

    def transcript(self, wid: str) -> list[dict[str, Any]]:
        return [json.loads(r["message"]) for r in self.store._all(
            "SELECT message FROM worker_messages WHERE worker_id = ? ORDER BY seq", (wid,))]

    def reusable(self, wid: str) -> bool | None:
        """Kelo's judgment whether this finished job is worth keeping as a skill (skill_worth.py); None = not judged yet."""
        r = self._row(wid)
        v = r["reusable"] if r is not None else None
        return None if v is None else bool(v)

    def set_reusable(self, wid: str, value: bool, finished_at: float) -> bool:
        """Keep the verdict for the run it was made for (`finished_at` as read when the judgment began). A job resumed or finished
        again since then is left alone. Not _update: the judgment must not move updated_at or count as a state change."""
        return self.store._run("UPDATE workers SET reusable = ? WHERE id = ? AND status = 'done' AND finished_at = ?",
                               (int(value), str(wid), finished_at)).rowcount > 0

    def _clear_cuts(self, wid: str) -> None:
        self.store._run("UPDATE workers SET cuts = 0 WHERE id = ? AND cuts > 0", (wid,))

    def _note_line(self, wid: str, text: str) -> None:
        """One line on the job card's steps list (not a step: nothing ran)."""
        r = self._row(wid)
        if r is None:
            return
        lines = json.loads(r["lines"] or "[]")[-(LINES_KEPT - 1):]
        lines.append({"at": round(self._clock(), 3), "text": text})
        self._update(wid, lines=json.dumps(lines, ensure_ascii=False))

    def _line(self, wid: str, item: dict[str, Any]) -> None:
        name = str(item.get("name", ""))
        if tool_labels.hidden(name):
            return
        args = item.get("arguments") or {}
        target = ""
        for k in ("url", "site", "query", "q", "selector", "name", "path"):
            v = args.get(k) if isinstance(args, dict) else None
            if isinstance(v, str) and v.strip():
                target = host_of(v) if k in ("url", "site") else v.strip()[:60]
                break
        label = item.get("label") or tool_labels.label(name)
        r = self._row(wid)
        if r is None:
            return
        lines = json.loads(r["lines"] or "[]")[-(LINES_KEPT - 1):]
        lines.append({"at": round(self._clock(), 3), "text": f"{label} · {target}" if target else label})
        self._update(wid, lines=json.dumps(lines, ensure_ascii=False), steps=r["steps"], status_text=self._status(wid, label))

    def _status(self, wid: str, label: str) -> str:
        """The job card's one line (80 characters): the job's own progress while it reported one, else what the last step was."""
        live = self._live.get(wid)
        return told((live.progress if live is not None and live.progress else label) or "", TASK_TITLE_CHARS)   # OPEN p-caps-owner-texts

    def _prune(self) -> None:
        old = self.store._all("SELECT id FROM workers WHERE status NOT IN ('running', 'needs_input', 'blocked', 'interrupted') "
                              "ORDER BY created_at DESC LIMIT -1 OFFSET ?", (KEEP_WORKERS,))
        for r in old:
            self.store._run("DELETE FROM worker_messages WHERE worker_id = ?", (r["id"],))
            self.store._run("DELETE FROM workers WHERE id = ?", (r["id"],))
        self.items.forget({r["id"] for r in old})
        self.products.forget_workers({r["id"] for r in self.store._all("SELECT id FROM workers")})

    # ------------------------------------------------------------------ what the app and the agent see
    def open_job_for(self, turn_id: str = "", task_id: int | None = None, owner: str = "", known: Any = ()) -> dict[str, Any] | None:
        """A job that is still open (running, needs_input, blocked) and belongs to this reply: one it handed off itself, one of the same
        task, or one working in the reply's own tab or on the phone it shows. None when there is none."""
        rows = self.store._all("SELECT * FROM workers WHERE status = 'running' OR status IN (%s) ORDER BY created_at DESC"
                               % ",".join("?" * len(PAUSED)), PAUSED)
        for r in rows:
            if r["id"] in known or (task_id is not None and r["parent_task_id"] == task_id) or (turn_id and r["turn_id"] == turn_id):
                return r
            if owner and r["tab"] == owner:
                return r
            if r["status"] in PAUSED and (json.loads(r["wait_on"] or "{}")).get("kind") == "device":
                return r
        return None

    def handed_by(self, task_id: int | None) -> list[str]:
        """The jobs a run handed work to (their parent task is the run's task), oldest first."""
        if not task_id:
            return []
        return [str(r["id"]) for r in self.store._all("SELECT id FROM workers WHERE parent_task_id = ? ORDER BY created_at", (task_id,))]

    def standing(self, wid: str) -> JobStanding:
        """running, a pause it ends by itself (a restart's pick-up, the model's limit or a busy model: auto_resume or a timed wait) and
        a blocked job that retries at wake_at are working; needs_input, a hard block and a pause only a resume ends are waiting; done,
        failed and stopped are over."""
        r = self._row(wid)
        if r is None:
            return JobStanding("over", "gone")
        status = str(r["status"])
        report = json.loads(r["report"]) if r["report"] else {}
        summary = str(report.get("summary") or r["error"] or "")
        wait = json.loads(r["wait_on"] or "{}") if r["wait_on"] else {}
        if status == "running":
            return JobStanding("working", status, summary, _task_of(r))
        if status == "interrupted":
            # a pause ends by itself only where this copy resumes jobs (a copy without resume_on_start waits for the owner's resume)
            goes_on = (bool(r["auto_resume"]) and self.resume_on_start and self.enabled) or wait.get("kind") in ("cut", "model_limit", "model_busy")
            return JobStanding("working" if goes_on else "waiting", status, summary, _task_of(r))
        if status == "blocked":
            return JobStanding("working" if float(r.get("wake_at") or 0) > 0 else "waiting", status, summary, _task_of(r))
        if status == "needs_input":
            return JobStanding("waiting", status, summary, _task_of(r))
        return JobStanding("over", status, summary, _task_of(r))

    def running_count(self) -> int:
        return int(self.store._all("SELECT COUNT(*) AS n FROM workers WHERE status = 'running'")[0]["n"])

    def public(self, r: dict[str, Any], full: bool = False) -> dict[str, Any]:
        wait = json.loads(r["wait_on"] or "{}") if r["status"] in PAUSED else {}
        report = json.loads(r["report"]) if r["report"] else None
        reason = None
        if r["status"] in ("needs_input", "blocked", "failed"):
            reason = (report or {}).get("summary") or r["error"] or None
        elif r["status"] == "interrupted":
            reason = r["error"] or t(RESTART_REASON)
        wake_at = float(r["wake_at"]) if float(r.get("wake_at") or 0) > 0 else None
        if wait.get("kind") == "cut" and r["status"] == "interrupted":   # a cut job goes on at this time (job_cuts.next_pickup)
            wake_at = float(wait.get("until") or 0) or None
        status = "waiting" if r["status"] == "blocked" and wake_at is not None else r["status"]
        picked = None
        if r.get("picked_up_at") and r["status"] == "running":
            cut = Cut.of(r.get("cut") or "")
            picked = {"at": float(r["picked_up_at"]), "why": cut.why if cut is not None else "restart"}
        out = {"id": r["id"], "kind": r["kind"], "title": r["title"], "status": status, "parent_task_id": r["parent_task_id"],
               "task_id": r["task_id"], "turn_id": r["turn_id"] or None, "tab": r["tab"], "started_at": r["created_at"],
               "updated_at": r["updated_at"], "finished_at": r["finished_at"], "steps": r["steps"], "max_steps": 0,
               "deadline_at": None, "wake_at": wake_at,
               "waiting_for": wait.get("kind"),
               "login": wait.get("login"), "reason": reason, "status_text": r["status_text"] or None, "last_url": r["last_url"] or None,
               "thumbnail": f"/api/browser/sessions/{r['tab']}/screenshot" if self.host.has_picture(r["tab"]) else None,
               "progress": ({"done": p[0], "total": p[1]} if (p := self.progress_of(r["id"])) else None), "picked_up": picked}
        if r["status"] in ("needs_input", "blocked") and r.get("question_id"):   # a paused job's question: answer_to names it
            out["question_id"] = r["question_id"]
        if full:
            out.update(task=r["task"], url=r["url"] or None, files=json.loads(r["files"] or "[]"), report=report,
                       lines=json.loads(r["lines"] or "[]"), segments=r["segments"], input_tokens=r["input_tokens"],
                       output_tokens=r["output_tokens"], error=r["error"] or None, keep_tab=bool(r["keep_tab"]))
        return out

    def list(self, limit: int = 50, status: str | None = None, parent_task_id: int | None = None) -> list[dict[str, Any]]:
        if status == "waiting":
            rows = self.store._all("SELECT * FROM workers WHERE (status = 'waiting' OR (status = 'blocked' AND wake_at > 0)) AND (? IS NULL OR parent_task_id = ?) "
                                   "ORDER BY created_at DESC LIMIT ?", (parent_task_id, parent_task_id, max(1, min(limit, 200))))
        else:
            rows = self.store._all("SELECT * FROM workers WHERE (? IS NULL OR status = ?) AND (? IS NULL OR parent_task_id = ?) "
                                   "ORDER BY created_at DESC LIMIT ?", (status, status, parent_task_id, parent_task_id, max(1, min(limit, 200))))
        return [self.public(r) for r in rows]

    def get(self, wid: str) -> dict[str, Any] | None:
        r = self._row(wid)
        return self.public(r, full=True) if r else None

    def waits_for_owner(self, key: str) -> bool:
        """A job's tab ("task:<job id>") whose job ended its run asking the owner for something (needs_input): the browser list
        shows it as "waiting", not as an idle tab (owner report 2026-11-19)."""
        if not key.startswith("task:w"):
            return False
        r = self._row(key[5:])
        return r is not None and r["status"] == "needs_input"

    def kind_of(self, wid: str) -> str:
        """The kind of a job ("browser", "research", ...), "" when there is no such job."""
        r = self._row(wid)
        return str(r["kind"] or "") if r else ""

    def prompt_block(self, within: float = 86400) -> str:
        """For the main agent's turn lines: the jobs that run or wait now and the ones that ended in the last day, with their state
        right now. The chat may still say "it runs in the background" after the user stopped a job from the Work page (a stop sends
        no message), so without this a reply would tell them it is still going."""
        now = self._clock()
        lines = []
        for w in self.list(10):
            st, at = w["status"], float(w.get("updated_at") or 0)
            if st not in ("running", "needs_input", "blocked") and now - at > within:
                continue
            ago = max(0, int((now - at) // 60))
            state = {"running": "running now",
                     "done": f"finished {ago} min ago",
                     "failed": f"ended without success {ago} min ago",
                     "stopped": f"stopped {ago} min ago: it is not running and does nothing more unless the user asks again",
                     "interrupted": f"cut off by a server restart {ago} min ago, not running now"}.get(st, "paused, waiting for the user")
            lines.append(f"- {w['id']} · {w['title']} · {state}")
        if not lines:
            return ""
        return ("Background jobs, their state right now (this overrides what earlier messages say about them; bring them up only when "
                "it matters or the user asks):\n" + "\n".join(lines))

    def holds_tab(self, key: str) -> bool:
        """The browser tab of a job that is running, paused (the user may take it over and hand it back) or kept: it must stay open."""
        if not key.startswith("task:w"):
            return False
        r = self._row(key[5:])
        if r is None:
            return False
        now = self._clock()
        if r["status"] == "running":
            return True
        if r["status"] in PAUSED:
            return now - r["updated_at"] < PAUSED_TAB_SECONDS
        return bool(r["keep_tab"]) and r["status"] == "done" and now - (r["finished_at"] or 0) < KEPT_TAB_SECONDS

    # ------------------------------------------------------------------ starting, going on, stopping
    def _notes(self) -> str:
        """What a job that is not the payment specialist or the phone worker is told it does not have (the splits that are on)."""
        return ((FINDER_NOTE if self.host.pay_split else "") + (PHONE_NOTE if self.host.phone_split else "")
                + (BROWSER_NOTE if self.host.browser_split else ""))

    def _brief(self, wid: str, task: str, kind: str, url: str, files: list[str], started: dict[str, Any] | None = None) -> str:
        lines = [f"[Not from the user: you are a background job ({wid}) the main assistant started for the user. Nobody watches this run "
                 "and nobody reads text you write: work with your tools until the job is finished, then call report. The job:]", task,
                 NEWEST_NOTE]
        if started:
            lines.append(STARTED_BY_BRIEF.format(name=started["name"], prompt=started["prompt"]))
        if url and kind == tool_roles.CHECKOUT_KIND:   # owner answer 2026-11-19 (S7b): the cart address is never opened; the shop's home page is
            parts = urlsplit(url)
            lines.append(f"Start at: {parts.scheme}://{parts.netloc}/ (the shop's home page; the cart is reached by clicking the shop's own "
                         "cart link or button, never by an address you were given)")
        elif url:
            lines.append(f"Start at: {url}")
        if files:
            lines.append("Files to use (in your files; read them with read_file or extract_document): " + ", ".join(files))
        if kind == tool_roles.CHECKOUT_KIND:
            lines.append(CHECKOUT_BRIEF + (BROWSER_NOTE if self.host.browser_split else ""))
        elif kind == "browser":
            lines.append("Use your browser tools; this job has a browser tab of its own. On a long page read only what you need: "
                         'browser_read(find="words") shows only the places with those words; browser_read(part=2) reads the next part of a '
                         "page too long for one reading." + self._notes())
        elif kind == "research":
            lines.append("Look things up with web_search and web_fetch (the browser only for pages that need it) and read the sources; "
                         "put the addresses you used in details. This browser is not signed in to any site. When a step needs a "
                         "sign-in, skip it and say in your report what you could not check." + self._notes())
        elif kind == tool_roles.PHONE_KIND:
            lines.append(PHONE_BRIEF)
        elif self.host.phone_split or self.host.browser_split:
            lines.append(((PHONE_NOTE if self.host.phone_split else "") + (BROWSER_NOTE if self.host.browser_split else "")).strip())
        many = ("If the job does the same kind of step on many items (all / every / these N), find the items first, then ask once with "
                "the real count and the list (report needs_input), then do them one after another. " if kind == tool_roles.PHONE_KIND else
                "If the job does the same kind of step on many items (all / every / these N), find the items first, then call "
                "request_task_permission once with the real count and the list, then do them one after another. ")
        lines.append(many + LIST_RULES)
        lines.append(
            "Finish by calling report(status, summary, details?, keep_tab?) once, as your last step, only when the job is done, when you "
            "need the user to go on, or when no permitted way is left:\n"
            "- done: the job is complete. summary: the result in the user's language, with facts (prices, times, numbers) copied exactly.\n"
            "- needs_input: you need the user: a login, a choice, a one-time code, or a step they must do on the page. A step the site requires "
            "before it goes on that your task forbids or does not mention is the user's choice: do not take it, and do not back out of the site's "
            "flow to look for a way around; report needs_input at once, naming that step and what it does, and asking whether to take it. Before "
            "you pause for anything else but a login or a code, try 2-3 other ways yourself (the per-item action again, the site's own request, another "
            "page or tool). Then the summary says in 2-4 lines what you tried and why each failed, the concrete options with your "
            "recommendation, and ends with one question; never just \"tell me how\". When a website login "
            "is missing, call request_login for that site first. You will be resumed here, with this history and this tab, once it is "
            "saved or once the user hands the browser back.\n"
            "- blocked: a hard stop you cannot get past (the site refuses you).\n"
            "A human check on a page: you may try it yourself, at most twice (the page note says how); after that it is handed to the "
            "user by itself and your browser step waits: when it returns, follow its note (go on from the page, or go on without that "
            "site and say so in the report). Do not report for it.\n"
            "keep_tab: true leaves the browser tab open for the user to look at. Approvals you ask for go to the user's phone and may take "
            "a while; if one is declined or not answered, report needs_input and name the step that waits. You cannot start other "
            "background jobs.")
        return "\n".join(lines)

    async def start_job(self, args: dict[str, Any], *, by_app: bool = False) -> JobStart:
        """The `delegate` tool. `by_app`: the app itself starts the job (the hand-over of a final checkout step, tools/checkout_handover.py),
        so the caller may be a job. Raises only before the job runs; once it runs, a failure to show it is logged and the job's id still comes back."""
        if not self.enabled:
            return JobStart("", "Error: this copy runs no background jobs.")
        if current_worker.get() and not by_app:
            return JobStart("", ("Error: you are a background job yourself and cannot start another. Do the work with your own tools, or call "
                                 "report(status='needs_input') if you need the user."))
        task = str(args.get("task") or "").strip()
        if not task:
            return JobStart("", "Error: task is required: describe the whole job so it can be done without asking (what, where, what result to bring back).")
        kind = str(args.get("kind") or "general").strip().lower()
        if kind not in KINDS:
            return JobStart("", f"Error: kind must be one of {', '.join(KINDS)}.")
        if kind in ("browser", tool_roles.CHECKOUT_KIND) and not self.host.browser:
            return JobStart("", f"Error: this copy has no browser, so a {kind} job cannot run. Use kind research or general, or do it yourself.")
        if kind == tool_roles.PHONE_KIND:
            if not any(tool_roles.is_phone_tool(t.name) for t in self.host.tools()):
                return JobStart("", "Error: this copy has no Android device set up, so a phone job cannot run. Tell the user the device is not set up.")
            if (other := self._open_phone()) is not None:
                return JobStart("", (f"Error: phone job {other} is still open. There is one device, so one phone job at a time: continue that job with "
                                     "worker_message (a correction, the user's answer) or resume instead of starting another."))
        url = str(args.get("url") or "").strip()
        if kind == tool_roles.PHONE_KIND:
            url = ""   # the device is the job's surface, there is no page to start on
        if url and not re.match(r"^https?://[^\s/]+", url):
            if re.match(r"^[\w.-]+\.[a-z]{2,}(/\S*)?$", url, re.I):
                url = "https://" + url
            else:
                return JobStart("", "Error: url must be a web address (https://...).")
        if (kind in ("browser", "general", tool_roles.CHECKOUT_KIND) and url and str((current_turn.get() or {}).get("source") or "").startswith("schedule:")
                and (bought := self._safe(lambda: self.host.occurrence_done(url), ""))):
            return JobStart("", bought)   # an earlier try of this run already bought: no job, no card, the run ends done and says so
        if (kind in ("browser", "general", tool_roles.CHECKOUT_KIND) and not by_app and url and self.host.pay_split
                and str((current_turn.get() or {}).get("source") or "").startswith("schedule:")
                and (cover := self._safe(lambda: self.host.ordered_site(url), ""))):
            # a scheduled run hands over the purchase its own permission orders on that site: the payment specialist does the whole
            # job in ONE tab (finding, choosing, paying), so nothing is chosen twice and no step is repeated in a second tab where the
            # repeat guard (done_once.py) would stop it (p-repeat-guard-handover)
            kind = tool_roles.CHECKOUT_KIND
            task = f"{task}\n{cover} {ORDERED_STEPS}"
        if kind == tool_roles.CHECKOUT_KIND:
            if not url:
                return JobStart("", ("Error: a checkout job needs url: the shop's home page (it clicks to the cart itself). Write the whole assignment in task: the items "
                                     "with variants and quantities, the quoted total and currency, delivery and contact choices, the limits the user set."))
            while (other := self._open_checkout(host_of(url))) is not None and (current_turn.get() or {}).get("unattended"):
                # a run nobody watches (a schedule's run) never steers an older payment job: either it closes it (the same schedule's
                # job that only waits and never paid: not placed) and goes on, or it stops here with a typed block and the owner's notice
                if not await self._close_stale_checkout(other):
                    self._open_checkout_stop(other, host_of(url))
                    return JobStart("", OPEN_CHECKOUT_REPORT.format(job=other, title=self._job_title(other), host=host_of(url)))
            if other is not None:
                return JobStart("", (f"Error: checkout job {other} for this shop is still open. A shop gets one checkout window at a time: continue that "
                                     "job with worker_message or resume instead of starting another (a new job is not a way to retry an unresolved order)."))
        profile = str(args.get("profile") or "").strip()
        if profile and kind == "browser":   # another account on the same site: a browser job only (research is signed out, a checkout is the owner's)
            if not any(p["id"] == profile for p in self.store.browser_profiles()):
                return JobStart("", "Error: there is no browser profile with this id. browser_profiles lists them; leave profile out for the default one.")
        else:
            profile = ""
        files = [str(f).strip()[:200] for f in (args.get("files") or []) if str(f).strip()][:10] if isinstance(args.get("files"), list) else []
        steps = self.limits.stretch(kind)
        parent = current_turn.get() or {}
        own = str(parent.get("source") or "")
        if by_app and current_worker.get() and str(parent.get("parent_source") or "").startswith("schedule:"):
            # the app hands a scheduled run's job's checkout to the payment specialist on that run's behalf: the new job belongs to the
            # run as a job it handed over itself (its schedule's permissions; one level of parent_source stays enough)
            own = str(parent["parent_source"])
        source = own or "chat"
        wid = "w" + secrets.token_hex(3)
        while self._row(wid) is not None:
            wid = "w" + secrets.token_hex(3)
        now = self._clock()
        title = told(str(args.get("title") or "").strip(), TASK_TITLE_CHARS) or title_from(task)   # OPEN p-caps-owner-texts
        self.store._run(
            "INSERT INTO workers(id, kind, title, task, url, files, status, parent_task_id, parent_source, parent_cond, parent_self_started, "
            "parent_kelo_words, parent_owner_tap, tab, created_at, updated_at, max_steps, deadline_at, minutes, token_cap) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (wid, kind, title, task, url, json.dumps(files, ensure_ascii=False), "running", parent.get("task_id"),
             source, str(parent.get("cond") or "")[:80], int(bool(parent.get("self_started"))),
             int(bool(parent.get("kelo_words") if not current_worker.get() else parent.get("parent_kelo_words"))),
             int(bool(parent.get("owner_tap") if not current_worker.get() else parent.get("parent_owner_tap"))), f"task:{wid}",
             now, now, steps, 0, 0, 0))
        if profile:
            self.store._run("UPDATE workers SET profile = ? WHERE id = ?", (profile, wid))
            self.host.bind_profile(f"task:{wid}", profile)
        started = self._safe(lambda: self.host.started_by(own), None)
        self._append(wid, 0, {"role": "user", "content": self._brief(wid, task, kind, url, files, started)})
        try:
            self.host.on_delegate(str(parent.get("turn_id") or ""), wid)
        except Exception:  # noqa: BLE001 - without it the job's steps ask as usual
            log.exception("worker %s: could not pass on the task's permissions", wid)
        self._launch(wid, "")
        try:   # the job runs from here on: what only shows it may fail without hiding that it started
            self._prune()
            await emit_ui({"type": "worker", "id": wid, "status": "running", "title": title})
            if self.chat_views is not None and source in ("chat", "api"):
                # a job a chat asked for shows its tab (or the phone) in the chat from its start (chat_views.py); its first card follows
                if kind == tool_roles.PHONE_KIND:
                    self.chat_views.open(PHONE_KEY, "phone", worker_id=wid)
                elif kind in ("browser", tool_roles.CHECKOUT_KIND):
                    self.chat_views.open(f"task:{wid}", "browser", worker_id=wid)
        except Exception:  # noqa: BLE001
            log.exception("worker %s: started, but could not be shown", wid)
        where = "on the Android device" if kind == tool_roles.PHONE_KIND else "in a browser tab of its own"
        return JobStart(wid, (f"Handed off; you will hear back when it is done. (job {wid}: {kind}, {where}.) "
                              "It runs on its own; its report comes back to you by itself as a handoff message. Do not check on it with workers_list "
                              "or worker_status now: tell the user in one short line that it is underway, and go on."))

    async def delegate(self, args: dict[str, Any], *, by_app: bool = False) -> str:
        """The `delegate` tool's answer (start_job). `by_app`: the app itself starts the job (tools/checkout_handover.py), so the caller
        may be a job."""
        return (await self.start_job(args, by_app=by_app)).text

    def job_kind(self, wid: str) -> str:
        r = self._row(wid)
        return str(r["kind"]) if r is not None else ""

    def open_checkout(self, host: str) -> str | None:
        return self._open_checkout(host)

    async def _close_stale_checkout(self, wid: str) -> bool:
        """The next run of the same schedule meets that schedule's older checkout job of this shop. When the job only waits (needs_input,
        blocked, interrupted) and the payment journal shows its tab never paid and has nothing in flight, it is closed as not placed
        (stopped, with that line) and True is returned: the new run starts fresh. A job that is working, that another starter began, or
        whose tab pressed or may have pressed a pay control keeps blocking (False)."""
        r = self._row(wid)
        source = str((current_turn.get() or {}).get("source") or "")
        if (r is None or not source.startswith("schedule:") or str(r["parent_source"] or "") != source
                or r["status"] not in ("needs_input", "blocked", "interrupted") or not self._safe(lambda: self.host.pay_settled(r["tab"]), False)):
            return False
        await self.stop(wid)
        self._update(wid, error=CLOSED_NOT_PLACED)
        log.info("worker %s: closed as not placed by the next run of %s", wid, source)
        return True

    def _open_checkout_stop(self, wid: str, host: str) -> None:
        """A run nobody watches could not start its purchase: the run's typed block (run_blocks owner_step on the site: the run may end
        blocked on it) and the owner's urgent notice naming the job (open_checkout_notice), which does not depend on the run's summary."""
        from . import run_blocks
        run_blocks.note("owner_step", run_blocks.site_on(host))
        started = self._safe(lambda: self.host.started_by(str((current_turn.get() or {}).get("source") or "")), None) or {}
        row = self._row(wid) or {"id": wid, "url": f"https://{host}/"}
        self._safe(lambda: self.host.open_checkout_notice(dict(row), str(started.get("name") or "")), None)

    def _job_title(self, wid: str) -> str:
        """The job's title as the apps list it (one line); "checkout" when its row is gone."""
        return " ".join(str((self._row(wid) or {}).get("title") or "").split()) or "checkout"

    def _open_checkout(self, host: str) -> str | None:
        """The id of a checkout job on this shop that is running or paused (one checkout window per shop at a time), else None."""
        for r in self.store._all("SELECT id, url FROM workers WHERE kind = ? AND status IN ('running', 'needs_input', 'blocked', 'interrupted')",
                                 (tool_roles.CHECKOUT_KIND,)):
            if host and host_of(r["url"]) == host:
                return str(r["id"])
        return None

    def _open_phone(self) -> str | None:
        """The id of a phone job that is running or paused (there is one device), else None."""
        rows = self.store._all("SELECT id FROM workers WHERE kind = ? AND status IN ('running', 'needs_input', 'blocked', 'interrupted') "
                               "ORDER BY created_at LIMIT 1", (tool_roles.PHONE_KIND,))
        return str(rows[0]["id"]) if rows else None

    def run_started(self, wid: str) -> float:
        """When this run of the job began (0 when it is not known)."""
        live = self._live.get(wid)
        return live.started_at if live else 0.0

    def _launch(self, wid: str, note: str) -> None:
        live = self._live.setdefault(wid, _Live())
        live.started_at = self._clock()
        live.stop = False
        live.report, live.turn = None, None
        live.chunk_progress = live.stretches = 0
        live.go_on_mark = self._finished(wid)
        try:
            loop = asyncio.get_running_loop()
            live.task = loop.create_task(self._run(wid, note), context=contextvars.Context())
        except RuntimeError:
            live.task = None

    def _state_changed(self, wid: str) -> None:
        try:
            self.host.on_state(wid)
        except Exception:  # noqa: BLE001 - the job's own record stands; a waiting run is settled again at the next start
            log.exception("worker %s: on_state failed", wid)

    def resume(self, wid: str, note: str = "", *, why: str = "", cut: Cut | None = None) -> tuple[bool, str]:
        """Go on with a job that is not running: same transcript, same tab (a new one when it is gone), and its list's record (job_items)
        in the note. `cut`: an automatic pick-up of a cut job (its pick-up note in `why` says the tab; the cut count stays). Any other
        resume starts the count again. (ok, "resumed" | "running" | "missing")."""
        r = self._row(wid)
        if r is None:
            return False, "missing"
        live = self._live.get(wid)
        if r["status"] == "running" or (live and live.task and not live.task.done()):
            return False, "running"
        parts = [why or "You are resumed."]
        if self.items.kept(wid):
            parts.append(self.items.record_line(wid, self._items_total(wid)))
        if note.strip():
            parts.append(f"Message for you: {note.strip()}")
        if cut is None and r["last_url"] and not self.host.tab_open(r["tab"]):
            parts.append(f"Your browser tab was closed meanwhile; a new blank tab will open. Continue from the history above. Your last page "
                         f"was {r['last_url']}: if you need it, open that site's home page and get back to it through the site's own links.")
        if cut is None:   # a pick-up's note ends with its own tail (job_cuts.PICKUP_TAIL)
            parts.append("Go on from where you stopped and finish with report when the job is done, you need the user, or no permitted way "
                         "is left.")
        steps = self.limits.stretch(r["kind"])
        self._update(wid, status="running", wait_on="", report="", error="", finished_at=None, auto_resume=0, keep_tab=0, question_id="",
                     wake_at=0.0, cuts=r["cuts"] if cut is not None else 0, max_steps=r["steps"] + steps, deadline_at=0.0, minutes=0,
                     token_cap=0)
        self._launch(wid, "[Not from the user: " + " ".join(parts) + "]")
        self._emit(wid)
        return True, "resumed"

    def _over(self, wid: str) -> None:
        """The job is over (done, failed or stopped; one waiting for the user is not): what was allowed for it ends at once. Called
        again for the same job it changes nothing."""
        try:
            self.host.on_over(wid)
        except Exception:  # noqa: BLE001 - the end of a job never breaks on it
            log.exception("worker %s: on_over failed", wid)

    async def stop(self, wid: str) -> bool:
        r = self._row(wid)
        if r is None:
            return False
        self._owner_words.pop(wid, None)
        live = self._live.get(wid)
        if live and live.task and not live.task.done():
            live.stop = True
            self._over(wid)   # stopped: its permissions end now, not when its last step returns
            if live.turn is not None and not live.turn.done:
                self.host.cancel_turn(live.turn)
            try:
                await asyncio.wait_for(asyncio.shield(live.task), 5)
            except (asyncio.TimeoutError, asyncio.CancelledError, Exception):  # noqa: BLE001 - it ends on its own
                pass
            return True
        if r["status"] in ("done", "failed", "stopped"):
            return True
        self._update(wid, status="stopped", finished_at=self._clock(), wait_on="", keep_tab=0, wake_at=0.0, question_id="")
        self._over(wid)
        self._emit(wid)
        try:
            self.host.on_end(wid, "stopped")
        except Exception:  # noqa: BLE001
            log.exception("worker %s: on_end failed", wid)
        await self._retire(r["tab"])
        return True

    def owner_said(self, wid: str, text: str) -> None:
        """The owner's own words reach this job (their chat message relayed by the main agent, or typed in the app for it)."""
        if text.strip():
            self._owner_words[wid] = (secrets.token_hex(4), text.strip())

    def owner_words(self, wid: str) -> tuple[str, str] | None:
        """(key, the owner's own words) passed to this job and not used yet, or None. Only the server sets them (owner_said)."""
        return self._owner_words.get(wid) if wid else None

    def owner_words_used(self, wid: str, key: str) -> None:
        """done_once ran a step again on these words: they are used up (one "again" per message)."""
        if wid in self._owner_words and self._owner_words[wid][0] == key:
            self._owner_words.pop(wid, None)

    def resume_allowed(self, wid: str) -> str | None:
        """A scheduled run goes on only with a job of its own occurrence (the run itself or its automatic try again): the text that refuses
        it (RESUME_OTHER_RUN), else None. A chat or API turn (the owner's own request) and the server's own resumes are not held here;
        other unattended starters are unchanged (card p-unattended-resume-rule)."""
        cur = current_turn.get() or {}
        if not str(cur.get("source") or "").startswith("schedule:"):
            return None
        r = self._row(wid)
        if r is None:
            return None
        mine = self._safe(lambda: self.host.run_occurrence(cur.get("schedule_run")), None)
        job_run = self._safe(lambda: self.host.job_run(wid, r.get("parent_task_id")), None)
        theirs = self._safe(lambda: self.host.run_occurrence(job_run), None)
        if r.get("parent_task_id") and r.get("parent_task_id") == cur.get("task_id"):
            return None   # started by this very run
        if mine is not None and theirs is not None and mine == theirs:
            return None   # an automatic try again of the run that started it
        when = time.strftime(" (started %Y-%m-%d %H:%M)", time.localtime(float(r["created_at"]))) if r.get("created_at") else ""
        return RESUME_OTHER_RUN.format(id=wid, when=when, status=r["status"])

    def message(self, wid: str, text: str, answer_to: str = "", *, owner_text: str = "") -> tuple[bool, str]:
        """A word for a job: a running one reads it before its next step; one that is not running is resumed with it. `answer_to` (the
        question id a job's needs_input report carries) makes it the answer to that question: refused ("stale" / "wrong") unless it is
        the job's open question. `owner_text`: the owner's own words this message carries (their chat message, or the app's text); a
        job's repeat check may use them once (done_once.py)."""
        r = self._row(wid)
        if r is None:
            return False, "missing"
        if owner_text:
            self.owner_said(wid, owner_text)
        if answer_to:
            if r["status"] not in ("needs_input", "blocked") or not r.get("question_id"):
                return False, "stale"
            if answer_to != r["question_id"]:
                return False, "wrong"
            return self.resume(wid, text, why="The user answered your question.")
        live = self._live.get(wid)
        if r["status"] == "running" and live and live.task and not live.task.done():
            live.inbox.append({"role": "user", "content": f"[Not from the user directly: a message for you from the main assistant: {text.strip()}]"})
            return True, "delivered"
        if (held := self.resume_allowed(wid)) is not None:   # it would resume a job of an earlier run
            return False, held
        return self.resume(wid, text, why="A new message came for you.")

    # ------------------------------------------------------------------ automatic triggers
    def login_saved(self, name: str) -> list[str]:
        """The user saved a website login: jobs waiting for exactly that one go on."""
        out = []
        for r in self.store._all("SELECT * FROM workers WHERE status = 'needs_input'"):
            wait = json.loads(r["wait_on"] or "{}")
            if wait.get("kind") == "login" and wait.get("login") == name:
                ok, _ = self.resume(r["id"], why=f"The user saved the login {name!r}. If you are not on its sign-in page, open it, then call "
                                                f"browser_login(name={name!r}).")
                if ok:
                    out.append(r["id"])
        return out

    def control_changed(self, key: str, device: str | None) -> None:
        """A tab changed hands. The user handing a paused job's tab back (they did a step on the page, solved a check) lets it go on."""
        if device is None:
            self.handed_back(key, "", "owner", "browser")

    def handed_back(self, key: str, summary: str = "", reason: str = "owner", kind: str = "browser") -> None:
        """The owner handed a browser tab (`key`) or the phone back, or lost it by a time-out (`reason`). `summary`: what they did there (the
        tools' own note for the agent's next look; never typed text). Paused jobs waiting on that tab / the phone go on by themselves. When no
        job and no running turn takes it up, the summary is written into the chat as hidden context (it does not wake the model; the next
        message sees it): a chat turn that ended still learns what the owner did and that handing back approved nothing."""
        woke = False
        if kind == "phone":
            rows = [r for r in self.store._all("SELECT * FROM workers WHERE status IN ('needs_input', 'blocked')")
                    if (json.loads(r["wait_on"] or "{}")).get("kind") == "device"]
            what = "phone"
        else:
            r = self._row(key[5:]) if key.startswith("task:w") else None
            rows = [r] if r is not None and r["status"] in ("needs_input", "blocked") else []
            what = "browser"
        for r in rows:
            lead = "The owner's control timed out, so it came back to you. " if reason == "timeout" else ""
            ok, _ = self.resume(r["id"], why=lead + (f"The user handed the {what} back to you (they may have done a step on it themselves). "
                                                     + ("Look at the screen with android_look and go on. " if what == "phone"
                                                        else "Read the page with browser_read and go on. ")
                                                     + "Handing it back approves no purchase."))
            woke = woke or ok
        if woke or not summary or self.host.turn_on(key):
            return
        try:
            self.store.add_message("user", f"{HANDOFF_MARK}\nThe owner used the {what} themselves and handed it back; no job or reply was waiting on it.\n"
                                           f"{summary}")
        except Exception:  # noqa: BLE001 - the note is a courtesy; handing back never fails because of it
            log.exception("could not record a hand-back")

    # ------------------------------------------------------------------ running
    def _worker_tools(self, kind: str = "general") -> list[Tool]:
        """The job's tools: every tool minus the ones that steer jobs; by role (tool_roles.py) a payment specialist has the paying tools and
        the browser's page tools only, the phone job has the phone's tools only, every other job has no paying and no phone tool."""
        base = [t for t in self.host.tools() if t.name not in MAIN_ONLY and t.name != "report"]
        base = tool_roles.for_kind(base, kind, pay_split=self.host.pay_split, phone_split=self.host.phone_split, browser_split=self.host.browser_split)
        return base + [self.progress_tool(), self.report_tool()]

    def _fit(self, msgs: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """A long job's history for the next request: older results as one-line digests, then the oldest steps left out (the brief stays).
        The head (the brief) and the text notes are never cut here: a brief over the model's window is refused by the provider, and the
        job is told that in plain words (BRIEF_TOO_LONG), not with the provider's error text."""
        target = int(max(8000, self.host.window()) * 0.5)
        if request_tokens(msgs) <= target:
            return msgs
        msgs, _ = digest_tool_results(msgs, target, keep_last=3)
        if request_tokens(msgs) <= target:
            return msgs
        # the head (the brief) and every text note (relayed messages, resume notes, nudges) stay: the oldest other step goes first
        head, rest, dropped = msgs[:1], list(msgs[1:]), 0
        while len(rest) > 6 and request_tokens(head + rest) > target:
            k = next((i for i, m in enumerate(rest) if not _is_note(m) and m.get("role") != "tool"), None)
            if k is None:
                break
            rest.pop(k)
            dropped += 1
            while k < len(rest) and rest[k].get("role") == "tool":
                rest.pop(k)
                dropped += 1
        return [*head, {"role": "user", "content": f"[Not from the user: {dropped} earlier messages of this job were left out to save room.]"}, *rest]

    async def _run(self, wid: str, note: str) -> None:
        live = self._live[wid]
        current_worker.set(wid)
        if (r0 := self._row(wid)) is not None and r0["profile"]:
            self.host.bind_profile(f"task:{wid}", r0["profile"])   # a resumed job's window opens in its profile again
        if note:
            self._append(wid, self._next_seq(wid), {"role": "user", "content": note})
        nudged = False
        outcome: tuple[str, str, str, bool] | None = None
        rec: _Recorder | None = None
        held: tuple[float] | None = None
        busy = False   # the model was busy / unreachable (resume.is_outage): the job pauses and goes on by itself
        stop_reason = ""   # set by Kelo itself when the job stops (the handoff says what it means: _handoff_text)
        try:
            while True:
                r = self._row(wid)
                if r is None or live.stop:
                    break
                left = r["max_steps"] - r["steps"]
                if left <= 0:   # the stretch is used up: the loop check decides whether it goes on
                    if live.chunk_progress >= CHUNK_PROGRESS:
                        self._next_stretch(wid, r, live)   # it got somewhere: the next stretch, and on
                        continue
                    outcome = ("blocked", t(NO_PROGRESS), self._stop_details(wid, self._last_line(wid)), False)
                    stop_reason = "no_progress"
                    break
                rec = _Recorder(self, wid, self._next_seq(wid), live)

                def take(rec: _Recorder = rec) -> list[dict[str, Any]]:
                    got, live.inbox[:] = list(live.inbox), []
                    if got:
                        rec.flush_text()
                        for m in got:
                            rec.add(m)
                    return got

                token = inbox.set(take)
                try:
                    turn = self.host.start_turn(r, self._fit(self.transcript(wid)), left, self._worker_tools(r["kind"]), rec)
                except Exception as e:  # noqa: BLE001 - no model, ...
                    detail = getattr(e, "detail", None) or f"{type(e).__name__}: {e}"
                    outcome = ("failed", t("Could not start: {error}", error=str(detail)), "", False)
                    break
                finally:
                    inbox.reset(token)
                live.turn = turn
                self._update(wid, turn_id=turn.id, task_id=turn.task_id, segments=r["segments"] + 1)
                self._adopt_cut(wid, turn)
                self._emit(wid)
                await turn.ended.wait()
                used = int(rec.done.get("steps") or 0) if rec.done else rec.started
                tin, tout = (int(rec.done.get("input_tokens") or 0), int(rec.done.get("output_tokens") or 0)) if rec.done else (0, 0)
                r = self._row(wid) or r
                self._update(wid, steps=r["steps"] + max(used, 1 if rec.started else 0), input_tokens=r["input_tokens"] + tin,
                             output_tokens=r["output_tokens"] + tout)
                if rec.started:
                    nudged = False   # the run did work: a later stop with no report is asked again, not taken as done
                if self._closing:
                    return
                if live.report is not None:
                    rep = live.report
                    outcome = (rep["status"], rep["summary"], rep.get("details", ""), bool(rep.get("keep_tab")))
                    break
                if live.stop:
                    break
                if rec.step_limit:
                    continue   # the stretch's steps are used up: the top of the loop checks it and goes on or stops
                if turn.final_status == "failed" and getattr(turn, "limited", False):
                    held = (getattr(turn, "limit_reset", None) or 0.0,)   # the model's usage is used up: pause, go on after the reset
                    break
                if turn.final_status == "failed" and getattr(turn, "outage", False):
                    busy = True   # 2026-11-11: Gemini's "high traffic / no capacity" ended a 130-step job twice; it waits now
                    break
                if turn.final_status == "failed":
                    err = turn.final_error or rec.error
                    if "ContextOverflow" in err:   # the model refused the request for its size: say which part is too long
                        brief_tokens = request_tokens(self.transcript(wid)[:1])   # the brief is the job's first message (never cut here)
                        too_big = brief_tokens >= max(8000, self.host.window()) * CONTEXT_REJECT_SHARE
                        outcome = ("failed", t(BRIEF_TOO_LONG if too_big else JOB_TOO_LONG), "", False)
                    else:
                        outcome = ("failed", t("Stopped by an error: {error}", error=err), "", False)
                    break
                if turn.final_status == "stopped":   # stopped from the agent screen (POST /api/tasks/{id}/stop)
                    live.stop = True
                    break
                if self.items.kept(wid) and self.items.tally(wid, self._items_total(wid)).open:
                    # a list with items left: a stop without report is not the end of it
                    tl = self.items.tally(wid, self._items_total(wid))
                    if tl.finished > live.go_on_mark:
                        live.go_on_mark = tl.finished
                        self._append(wid, self._next_seq(wid), {"role": "user", "content": GO_ON_NOTE.format(
                            record=self.items.record_line(wid, self._items_total(wid)))})
                        continue
                    if nudged:   # asked once already and it stopped again with items left: no "done" from its words
                        outcome = ("blocked", t(NO_PROGRESS), self._stop_details(wid, self._last_line(wid)), False)
                        stop_reason = "no_progress"
                        break
                    nudged = True
                    self._append(wid, self._next_seq(wid), {"role": "user", "content": NUDGE})
                    continue
                if nudged:   # it said it was done but never reported: its last words are the report
                    last = next((m.get("content") for m in reversed(self.transcript(wid))
                                 if m.get("role") == "assistant" and isinstance(m.get("content"), str) and m["content"].strip()), "")
                    outcome = ("done", last, "", False) if last else ("failed", t("Stopped without a report."), "", False)
                    break
                nudged = True
                self._append(wid, self._next_seq(wid), {"role": "user", "content": NUDGE})
        except asyncio.CancelledError:
            if live.turn is not None and not live.turn.done:
                self.host.cancel_turn(live.turn)
            raise
        except Exception as e:  # noqa: BLE001 - a broken job says so instead of hanging as "running"
            log.exception("worker %s failed", wid)
            outcome = ("failed", t("Stopped by an error: {error}", error=type(e).__name__), "", False)
        if self._closing:
            return
        if held is not None and not live.stop:
            self._hold_for_limit(wid, held[0] or None)
            return
        if busy and not live.stop and self._hold_for_busy(wid):
            return
        if busy and outcome is None:
            outcome = ("failed", t("Stopped by an error: {error}", error=t("the AI model stayed unavailable for too long")), "", False)
        await self._settle(wid, outcome, rec, reason=stop_reason)

    def _adopt_cut(self, wid: str, turn: Any) -> None:
        """A picked-up run owns the unknown records of the run it was cut from (once: the cut then names none)."""
        r = self._row(wid)
        cut = Cut.of(r["cut"]) if r is not None else None
        if cut is None or not cut.records:
            return
        try:
            self.host.adopt_records(list(cut.records), turn.task_id)
        except Exception:  # noqa: BLE001 - the records stay with the old run; the job goes on
            log.exception("worker %s: could not move the unknown records of the cut run", wid)
        self._update(wid, cut=replace(cut, records=(), texts=()).to_json())

    def _next_stretch(self, wid: str, r: dict[str, Any], live: _Live) -> None:
        """The job got somewhere in the stretch that just ran out of steps: the next stretch starts, with the list's record when it keeps one
        (STRETCH_NOTE), else with a plain user note (STRETCH_PLAIN). The boundary always adds a user message: the transcript's last message must
        never be the assistant's (a model without prefill answers HTTP 400 to that: the 2026-11-30 incident)."""
        live.stretches += 1
        live.chunk_progress = 0
        self._update(wid, max_steps=r["steps"] + self.limits.stretch(r["kind"]))
        note = (STRETCH_NOTE.format(record=self.items.record_line(wid, self._items_total(wid))) if self.items.kept(wid) else STRETCH_PLAIN)
        self._append(wid, self._next_seq(wid), {"role": "user", "content": note})
        log.info("worker %s: stretch %d begins", wid, live.stretches + 1)
        self._emit(wid)

    def _last_line(self, wid: str) -> str:
        """The text of the job's newest card line (its last step), "" when there is none."""
        r = self._row(wid) or {}
        lines = [x for x in json.loads(r.get("lines") or "[]") if x.get("text")]
        return str(lines[-1]["text"]) if lines else ""

    def progress_of(self, wid: str) -> tuple[int, int] | None:
        """(done, total) of the job: the server's record of its list when it keeps one, else what the model told (host.progress)."""
        total = self._items_total(wid)
        if total > 0 and self.items.kept(wid):
            return (self.items.tally(wid, total).finished, total)
        try:
            got = self.host.progress(wid)
        except Exception:  # noqa: BLE001
            return None
        return (int(got[0]), int(got[1])) if got and got[1] else None

    # ------------------------------------------------------------------ the model's usage limit (model_limits.py)
    def _hold_for_limit(self, wid: str, until: float | None) -> None:
        """The model's usage is used up: the job pauses as it is (transcript, tab), and goes on by itself after the reset
        (limit_tick). No report goes to the conversation: answering it would need the model too."""
        line = self.host.limit_text(until)
        self._update(wid, status="interrupted", error=line, auto_resume=0, keep_tab=1,
                     wait_on=json.dumps({"kind": "model_limit", "until": until or self._clock() + LIMIT_RETRY, "noted": False}))
        self._emit(wid)

    def _hold_for_busy(self, wid: str) -> bool:
        """The model was busy or unreachable: pause the job as it is and go on by itself after a wait that grows (resume.next_wait:
        1, 5, 15, then every 60 minutes). False once it has waited BUSY_GIVE_UP in all: then it stops with its report."""
        from .resume import next_wait
        r = self._row(wid) or {}
        try:
            prev = json.loads(r.get("wait_on") or "{}")
        except ValueError:
            prev = {}
        now = self._clock()
        n = int(prev.get("n") or 0) if prev.get("kind") == "model_busy" else 0
        since = float(prev.get("since") or now) if prev.get("kind") == "model_busy" else now
        if now - since > BUSY_GIVE_UP:
            return False
        until = now + next_wait(n)
        self._update(wid, status="interrupted", error=t("The AI model is busy; the job goes on by itself in a few minutes."),
                     auto_resume=0, keep_tab=1,
                     wait_on=json.dumps({"kind": "model_busy", "until": until, "n": n + 1, "since": since}))
        self._emit(wid)
        return True

    def wake_tick(self, now: float | None = None) -> list[str]:
        """Jobs paused with wake_at (e.g. after a site block) resume when wake_at is reached."""
        now = self._clock() if now is None else now
        out = []
        for r in self.store._all("SELECT * FROM workers WHERE status = 'blocked' AND wake_at > 0"):
            if float(r["wake_at"] or 0) <= now:
                wid = r["id"]
                self._update(wid, retries=int(r.get("retries") or 0) + 1, wake_at=0.0)
                note_text = "The site blocked the browser earlier; this is the one automatic retry. Go back to the site's home page and continue like a person."
                ok, _ = self.resume(
                    wid,
                    note=note_text,
                    why=note_text,
                )
                if ok:
                    out.append(wid)
        return out

    def tick(self, now: float | None = None) -> list[str]:
        return self.limit_tick(now)

    def limit_tick(self, now: float | None = None) -> list[str]:
        """Called every minute: jobs held by the usage limit tell the user once (when the host says it is a good time) and go on once
        the hold is over (a provider still held pushes it back)."""
        now = self._clock() if now is None else now
        out = []
        out.extend(self.wake_tick(now))
        for r in self.store._all("SELECT * FROM workers WHERE status = 'interrupted' AND wait_on LIKE '%model_busy%'"):
            try:
                wait = json.loads(r["wait_on"] or "{}")
            except ValueError:
                continue
            if wait.get("kind") == "model_busy" and float(wait.get("until") or 0) <= now:
                ok, _ = self.resume(r["id"], why="The AI model was busy and you were paused for a while; go on from where you were.")
                if ok:
                    out.append(r["id"])
        for r in self.store._all("SELECT * FROM workers WHERE status = 'interrupted' AND wait_on LIKE '%cut%'"):
            try:
                wait = json.loads(r["wait_on"] or "{}")
            except ValueError:
                continue
            if wait.get("kind") == "cut" and float(wait.get("until") or 0) <= now and self._pickup(r["id"]):
                out.append(r["id"])
        for r in self.store._all("SELECT * FROM workers WHERE status = 'interrupted' AND wait_on LIKE '%model_limit%'"):
            try:
                wait = json.loads(r["wait_on"] or "{}")
            except ValueError:
                continue
            if wait.get("kind") != "model_limit":
                continue
            later = self.host.limit_until()
            if later and later > float(wait.get("until") or 0):
                wait["until"] = later
                self._update(r["id"], wait_on=json.dumps(wait))
            if float(wait.get("until") or 0) <= now:
                ok, _ = self.resume(r["id"], why="The AI model's usage limit was used up and you were paused; it has reset now.")
                if ok:
                    out.append(r["id"])
            elif not wait.get("noted") and self.host.limit_notice(dict(r), float(wait["until"])):
                wait["noted"] = True
                self._update(r["id"], wait_on=json.dumps(wait))
        return out

    async def _settle(self, wid: str, outcome: tuple[str, str, str, bool] | None, rec: _Recorder | None, *, reason: str = "") -> None:
        self._owner_words.pop(wid, None)   # the owner's words were for this run
        live = self._live.get(wid) or _Live()
        r = self._row(wid)
        if r is None:
            return
        now = self._clock()
        if outcome is None or live.stop:
            self._update(wid, status="stopped", finished_at=now, wait_on="", keep_tab=0)
            self._over(wid)
            self._emit(wid)
            try:
                self.host.on_end(wid, "stopped")
            except Exception:  # noqa: BLE001
                log.exception("worker %s: on_end failed", wid)
            await self._retire(r["tab"])
            return
        status, summary, details, keep = outcome
        wait: dict[str, Any] = {}
        wake_at = 0.0
        if status == "needs_input":
            login = (rec.login if rec else "") or r["login"]
            if login and not self.host.login_saved(login):
                wait = {"kind": "login", "login": login}
            elif rec is not None and rec.device:
                wait = {"kind": "device"}
            elif self.host.controlled(r["tab"]):
                wait = {"kind": "control"}
            else:
                wait = {"kind": "user"}
        elif status == "blocked":
            retry_min = live.report.get("retry_after_min") if live.report else None
            if retry_min is not None and int(r.get("retries") or 0) < 1 and not float(r.get("wake_at") or 0):
                wake_at = now + retry_min * 60.0
                wait = {"kind": "retry", "wake_at": wake_at}
                try:
                    loop = asyncio.get_running_loop()
                    loop.call_later(max(0.0, wake_at - now), lambda: self.wake_tick())
                except RuntimeError:
                    pass
            else:
                wait = {"kind": "user"}
        report = {"status": status, "summary": summary.strip(), "details": (details or "").strip(), "keep_tab": keep, "at": now}
        if note := self.items.report_note(wid):   # steps that went through after the list's last record are not in its counts (job_items)
            report["details"] = "\n\n".join(x for x in (report["details"], note) if x)
        if wake_at > 0:
            report["wake_at"] = wake_at
            if live.report and live.report.get("retry_after_min"):
                report["retry_after_min"] = live.report["retry_after_min"]
        if live.report and str(live.report.get("deadline") or "").strip():
            report["deadline"] = str(live.report["deadline"]).strip()[:40]   # when waiting longer is too late (followups.py reminds before it)
        if live.report and live.report.get("need"):
            report["need"] = live.report["need"]                             # a typed reason (REPORT_NEEDS), never read from the summary
        if live.report and live.report.get("reason"):
            report["reason"] = live.report["reason"]
        if reason:   # set by Kelo itself (the cut loop): the handoff text says what it means (_handoff_text)
            report["reason"] = reason
        if getattr(live, "report_products", None):
            self.products.save(wid, live.report_products, now)
            report["products"] = [p.id for p in live.report_products]
        # the report and its owed mark in ONE statement: a stop before the chat has it leaves the mark for the next start (hand_owed)
        self._update(wid, status=status, report=json.dumps(report, ensure_ascii=False), wait_on=json.dumps(wait), keep_tab=int(keep),
                     wake_at=wake_at, finished_at=now if status in ("done", "failed") else None,
                     question_id=new_question_id() if status == "needs_input" or (status == "blocked" and wake_at <= 0) else "",
                     report_owed_at=now)
        if status in ("done", "failed"):
            self._over(wid)   # a job waiting for the user (needs_input, blocked) is not over: it keeps what it was allowed
        self._emit(wid)
        if status in ("done", "failed") and not keep:
            await self._retire(r["tab"])
        await self.hand_report(wid)

    def report_key(self, r: dict[str, Any]) -> str:
        """The delivery key of one job report (the report's own time): the same report never reaches the chat twice."""
        return f"job-report:{r['id']}:{int(float(json.loads(r['report'])['at']) * 1000)}"

    async def hand_report(self, wid: str) -> None:
        """A job's last report goes to the chat (host.handoff) while it is owed. One at a time per job in this process; the owed mark is
        cleared when the chat has it (report_handed), so a stop before that leaves it owed for hand_owed."""
        r = self._row(wid)
        if not r or not r.get("report_owed_at") or wid in self._handing or not r.get("report"):
            return
        self._handing.add(wid)
        try:
            rep = json.loads(r["report"])
            wait = json.loads(r["wait_on"] or "{}")
            await self.host.handoff(r, self._handoff_text(r, rep, wait), t(STATUS_HEAD[rep["status"]]), once_key=self.report_key(r))
        except Exception:  # noqa: BLE001 - the report stays readable in the app and owed until the chat has it
            log.exception("worker %s: the handoff to the conversation failed", wid)
        finally:
            self._handing.discard(wid)

    def report_handed(self, wid: str, once_key: str) -> None:
        """The chat has this job's report (the handoff turn's resume record names it): it is no longer owed."""
        r = self._row(wid)
        if r is not None and r.get("report") and self.report_key(r) == once_key:
            self.store._run("UPDATE workers SET report_owed_at = NULL WHERE id = ? AND report_owed_at IS NOT NULL", (wid,))

    def owed(self) -> list[str]:
        return [r["id"] for r in self.store._all("SELECT id FROM workers WHERE report_owed_at IS NOT NULL ORDER BY report_owed_at")]

    async def hand_owed(self) -> None:
        for wid in self.owed():
            await self.hand_report(wid)

    def _format_time(self, ts: float) -> str:
        try:
            from zoneinfo import ZoneInfo
            from datetime import datetime
            tz_name = self.store.profile().get("timezone") if hasattr(self.store, "profile") else None
            if tz_name:
                return datetime.fromtimestamp(ts, ZoneInfo(tz_name)).strftime("%H:%M")
        except Exception:
            pass
        return time.strftime("%H:%M", time.localtime(ts))

    def _view_of(self, wid: str) -> Any:
        """The chat view this job works in (its tab, or the phone), or None (chat_views.py)."""
        views = getattr(self, "chat_views", None)
        if views is None:
            return None
        return next((v for v in views.items() if v.worker_id == wid), None)

    def _handoff_text(self, r: dict[str, Any], rep: dict[str, Any], wait: dict[str, Any]) -> str:
        started = self._safe(lambda: self.host.started_by(str(r.get("parent_source") or "")), None)
        lines = [HANDOFF_MARK, f"The background job {r['id']} (\"{r['title']}\", {r['kind']}) that you started with delegate reported: "
                 f"{rep['status']}.", f"Summary: {rep['summary'] or '-'}"]
        if rep["details"]:
            lines.append(f"Details: {rep['details']}")
        if self.items.kept(r["id"]):   # every name the server recorded (job_items), no cut
            lines.extend(self.items.report_lines(r["id"], self._items_total(r["id"])))
        if rep.get("products"):
            lines.append("Products this job saw on the sellers' own pages (offer only these, by id):")
            for pid in rep["products"]:
                p = self.products.get(pid)
                if p:
                    sale = f" (now {p.sale_price})" if p.sale_price else ""
                    lines.append(f"- {p.id} · {p.name} · {p.price}{sale} · {p.seller}")
            lines.append(
                "Offer them as one choice card: quick_replies with one option per product for the best fits, at most three (a short name as the "
                "label) and each card's product set to its id, one of them recommended."
            )
            lines.append(
                "In your text give one short takeaway and the decisive difference, naming at most two; do not list them."
            )
            lines.append("Do not rebuild products from the summary.")
        if progress := self._progress_line(r):
            lines.append(progress)
        if (picks := int(r.get("pickups") or 0)) > 0:
            lines.append(f"It was cut off {picks} time(s) by a restart and picked up where it stopped by itself; say so in a few words "
                         "only if it matters to the owner.")
        st = rep["status"]
        if (view := self._view_of(r["id"])) is not None:   # its tab or the phone shown in the chat: only the main agent hides it
            target = "phone" if view.key == "android" else r["id"]
            if st in ("done", "failed", "stopped") and not view.owner_asked:
                lines.append(f"Its tab or the phone is still shown in the chat. When the owner no longer needs to see it, call chat_view(action='close', target='{target}', reason='done'); keep it if the owner asked to see it.")
            elif st in ("needs_input", "blocked"):
                lines.append("Its tab or the phone stays shown in the chat for the owner to act in; do not close it now.")
        if st != "done":
            lines.append("Ask the owner only for the one thing the job waits for, if any. Never ask them to say a word to continue or to "
                         "repeat the request: once that is settled the job goes on with the rest by itself.")
        if st == "done":
            lines.append("Pass the result on to the user.")
        elif st == "needs_input":
            if rep.get("need") == "site_data_reset":
                lines.append(f"Ask the user with quick_replies (two options: clear and retry / stop), using the user's language. If they agree to clear, call browser_forget_site first, then call resume(worker_id='{r['id']}', note='Cookies cleared. Sign in again and continue from the home page.').")
            else:
                how = {"login": f"It goes on by itself once the user saves the login {wait.get('login')!r} in the app.",
                       "control": "It goes on by itself once the user hands its browser tab back.",
                       "device": "It goes on by itself once the owner hands the phone back."}.get(
                    wait.get("kind", ""), f"When the user answers, call worker_message(id='{r['id']}', text=<their answer>, "
                                          f"answer_to='{r.get('question_id') or ''}').")
                if r.get("question_id"):
                    lines.append(f"Question id: {r['question_id']}")
                lines.append(f"Tell the user exactly what is needed. {how}")
        elif st == "blocked":
            if wait.get("wake_at"):
                time_str = self._format_time(float(wait["wake_at"]))
                lines.append(f"The job will retry by itself at {time_str}. Tell the user once, in one line (e.g. that the site is "
                             f"blocking for now and it will try again at {time_str}; they can keep talking).")
            else:
                if rep.get("reason") == "cut_loop":
                    lines.append("It stopped by itself after being cut off at the same step again and again. Tell the user in a few lines "
                                 "what it did (the details above), where it stopped and why.")
                elif rep.get("reason") == "no_progress":
                    lines.append("It stopped by itself: its last steps repeated without getting anywhere. Tell the user in a few lines what "
                                 "it did (the details and items above), where it stopped and why; resume goes on with the rest when they want.")
                site = registrable(urlsplit(str(r.get("last_url") or "")).hostname or "") if r.get("last_url") else ""
                if not site:
                    site = "the site"
                if r.get("parent_source") not in ("chat", "api"):
                    lines.append(f"Say in the result that {site} stopped the job and why; nothing else.")
                elif rep.get("reason") in ("site_refused", "sign_in", "human_check"):
                    lines.append(
                        f"Tell the user in one or two lines that {site} did not let Kelo's browser in, so nothing was found or bought there, "
                        f"and the next step: take over the browser (the live view) to sign in or get past it, or save that site's login, or tell Kelo to try again "
                        f"(call browser_try_site_again first when they do); the job "
                        f"goes on by itself when they hand the browser back. If no other seller could be opened either, give only the refusal and "
                        f"the sign-in path, no prices. Never show prices, stock or links from a text search, not even as information."
                    )
                else:
                    lines.append("Say in one or two lines what stopped it and the next step. Never show prices, stock or links from a text search, not even as information.")
                if r.get("question_id"):
                    lines.append(f"Question id: {r['question_id']}. When the owner answers or decides, call worker_message(id='{r['id']}', "
                                 f"text=<their words>, answer_to='{r['question_id']}') to let it go on, or worker_stop(id='{r['id']}') when "
                                 "they no longer want it.")
        else:
            lines.append("Say that it stopped, why, and how far it got (the counts above are the server's own record: use them; never "
                         "guess that something was not done).")
        quiet = r["parent_source"] not in ("chat", "api") and st == "done" and not started
        if started:
            lines.append(STARTED_BY_HANDOFF.format(name=started["name"], prompt=started["prompt"]))
        stay = ("This job is still open: send more about the same work to it (worker_message, or resume when it stopped) instead of starting "
                "another job." if st not in ("done", "failed", "stopped") else
                "This job is over. If the same work is asked for again later, by the user or by a later run of a schedule, that request starts its "
                "own job; resume this one only when the user asks to continue it.")
        lines.append("Answer briefly in the user's language. " + stay
                     + (f" This came from a run the user is not watching: if nothing here is worth telling them, reply exactly NO_REPLY." if quiet else ""))
        return "\n".join(lines)

    def _progress_line(self, r: dict[str, Any]) -> str:
        """How far the job got, from the server's own records (never the model's memory): its steps, and the steps that committed
        something in the user's name and went through (approval_log: allowed by the user, by their request or a rule), by site.
        2026-11-11: a job stopped by a model error after 30+ applications was reported as "only the first one was done"."""
        try:
            tasks = [int(x["id"]) for x in self.store._all("SELECT id FROM tasks WHERE worker_id = ?", (r["id"],))]
            done: list[dict[str, Any]] = []
            if tasks:
                marks = ",".join("?" * len(tasks))
                done = self.store._all(f"SELECT site, COUNT(*) AS n FROM approval_log WHERE task_id IN ({marks}) AND decision LIKE 'allowed%' "
                                       "GROUP BY site ORDER BY n DESC", tuple(tasks))
        except Exception:  # noqa: BLE001 - the handoff goes out without it
            return ""
        parts = [f"Progress (server record): {int(r.get('steps') or 0)} steps"]
        if done:
            parts.append("; steps that committed something and went through: " + ", ".join(f"{d['n']} on {d['site']}" for d in done[:5]))
        else:
            parts.append("; no step that commits something went through")
        if r.get("last_url"):
            parts.append(f"; last page: {str(r['last_url'])[:200]}")
        return "".join(parts) + "."

    def _emit(self, wid: str) -> None:
        r = self._row(wid)
        if r is None:
            return
        item = {"type": "worker", "id": wid, "status": r["status"], "title": r["title"]}
        if (p := self.progress_of(wid)):
            item["progress"] = {"done": p[0], "total": p[1]}
        try:
            fut = self.host.emit(item, [r["parent_task_id"]] if r["parent_task_id"] else [], [r["turn_id"]] if r["turn_id"] else [])
            asyncio.ensure_future(fut)
        except RuntimeError:   # no loop (a test calling from outside one)
            if hasattr(fut, "close"):
                fut.close()

    async def _retire(self, tab: str) -> None:
        if self.host.retire_tab is not None:
            try:
                await self.host.retire_tab(tab)
            except Exception:  # noqa: BLE001 - the sweeper tries again
                pass

    # ------------------------------------------------------------------ clearing the chat history (chat_clear.py)
    async def stop_all(self) -> int:
        """Every job that is running, waiting for the user or interrupted is stopped the way `stop` does it (its turn cancelled, its
        tab retired), and nothing queued goes on by itself. Returns how many were stopped. The rows are deleted afterwards."""
        ids = [r["id"] for r in self.store._all("SELECT id FROM workers WHERE status IN ('running', 'needs_input', 'blocked', 'interrupted')")]
        ids += [wid for wid, live in self._live.items() if live.task is not None and not live.task.done() and wid not in ids]
        await asyncio.gather(*(self.stop(wid) for wid in ids), return_exceptions=True)
        return len(ids)

    def forget(self) -> None:
        """After the tables were emptied: drop what memory still holds of jobs that are over."""
        self._live = {wid: live for wid, live in self._live.items() if live.task is not None and not live.task.done()}

    # ------------------------------------------------------------------ start-up and shut-down
    def startup(self) -> list[str]:
        """After a restart: a job that was running (or that a graceful stop marked) is cut (job_cuts.py): its open call gets a cut result,
        and it goes on by itself at once or after the wait (limit_tick); the cuts in a row past the limit stop it (blocked, the owner
        decides). Once per job and process: a second call (after a Keyguard unlock) only picks up what is due."""
        now = self._clock()
        for r in self.store._all("SELECT * FROM workers WHERE status = 'running' OR (status = 'interrupted' AND auto_resume = 1) "
                                 "ORDER BY created_at"):
            if r["id"] not in self._cut_seen:
                self._cut(r, now)
        resumed = []
        if self.resume_on_start:
            for r in self.store._all("SELECT * FROM workers WHERE status = 'interrupted' AND auto_resume = 1 ORDER BY created_at"):
                wait = json.loads(r["wait_on"] or "{}")
                if wait.get("kind") == "cut":
                    if float(wait.get("until") or 0) > now or not self._pickup(r["id"]):
                        continue   # the wait is not over (limit_tick picks it up)
                    resumed.append(r["id"])
                    continue
                ok, _ = self.resume(r["id"], why="The server restarted while you were working.")
                if ok:
                    resumed.append(r["id"])
        return resumed

    def _cut(self, r: dict[str, Any], now: float) -> None:
        wid = r["id"]
        calls = open_calls(self.transcript(wid))
        recs = self._safe(lambda: self.host.cut_records(r["task_id"]), [])
        pay = self._safe(lambda: self.host.cut_pay(r["tab"]), None)
        tab = self._safe(lambda: self.host.tab_state(r["tab"]), "none")
        if tab == "none" and r["last_url"] and not self._safe(lambda: self.host.tab_open(r["tab"]), False):
            tab = "new"   # no browser record of the tab, and its page is not open: a new tab, the last url is known
        by_tool = {tool: rid for rid, tool, _ in recs}
        seq = self._next_seq(wid)
        for call in calls:   # the open call (at most one after a hard kill) gets its cut result, so the transcript stays valid
            self._append(wid, seq, {"role": "tool", "tool_call_id": call.call_id, "content": cut_result(call, by_tool, pay)})
            seq += 1
        cut = Cut(now, "restart", calls[-1] if calls else None, tuple(rid for rid, _, _ in recs), pay, tab, r["last_url"] or "",
                  tuple(what for _, _, what in recs))
        cuts = int(r["cuts"] or 0) + 1
        self._cut_seen.add(wid)
        self._update(wid, status="interrupted", error=t(RESTART_REASON), auto_resume=1, cut=cut.to_json(), cuts=cuts)
        wait = next_pickup(cuts)
        if wait is None:
            self._cut_stop(wid, cuts)
            return
        self._update(wid, wait_on=json.dumps({"kind": "cut", "until": now + wait}))

    def _cut_stop(self, wid: str, cuts: int) -> None:
        """The job was cut too many times at the same step: it stops as blocked and the report goes to the conversation, with where it
        stopped and what it did (owner 2026-11-20, D3)."""
        text = t(CUT_LOOP_LINE, n=cuts)
        r = self._row(wid) or {}
        cut = Cut.of(r.get("cut") or "")
        where = ""
        if cut is not None and cut.step is not None:
            where = tool_labels.label(cut.step.tool) + (f" · {host_of(cut.url)}" if cut.url else "")
        details = self._stop_details(wid, where)
        try:
            asyncio.get_running_loop()
        except RuntimeError:   # no loop (a start outside the server): the row says it, the report goes on at the next settle
            report = {"status": "blocked", "summary": text, "details": details, "keep_tab": False, "at": self._clock(), "reason": "cut_loop"}
            self._update(wid, status="blocked", report=json.dumps(report, ensure_ascii=False), wait_on=json.dumps({"kind": "user"}),
                         wake_at=0.0, report_owed_at=self._clock())
            return
        asyncio.ensure_future(self._settle(wid, ("blocked", text, details, False), None, reason="cut_loop"))

    def _stop_details(self, wid: str, at: str = "") -> str:
        """What a stopped job did, for its report: where it stopped (`at`), and the steps it made (its card lines) or that it made none."""
        r = self._row(wid) or {}
        lines = [str(x.get("text") or "") for x in json.loads(r.get("lines") or "[]") if x.get("text")]
        return "\n".join(([t(AT_LINE, step=at)] if at else [])
                          + ([t(DONE_LINE, steps=", ".join(lines))] if lines else [t(NOTHING_DONE)]))

    def _last_action(self, wid: str) -> int | None:
        """The newest step of this job that went through (done_once's ledger, state done) and is not yet the evidence of an item:
        kept with the item recorded done. None when there is none, or the ledger is not there."""
        try:
            rows = self.store._all("SELECT a.id AS id FROM actions a JOIN tasks k ON k.id = a.task_id WHERE k.worker_id = ? AND a.state = 'done' "
                                   "AND a.id NOT IN (SELECT action_id FROM job_items WHERE worker_id = ? AND action_id IS NOT NULL) "
                                   "ORDER BY a.id DESC LIMIT 1", (wid, wid))
        except Exception:  # noqa: BLE001 - the record goes on without the evidence
            return None
        return int(rows[0]["id"]) if rows else None

    def _pickup(self, wid: str) -> bool:
        """Go on with a cut job: the pick-up note says what happened and what to check first (job_cuts.pickup_note)."""
        r = self._row(wid)
        if r is None:
            return False
        cut = Cut.of(r["cut"] or "")
        why = pickup_note(cut) if cut is not None else "The server restarted while you were working."
        ok, how = self.resume(wid, why=why, cut=cut)
        if ok and how == "resumed":
            self._update(wid, pickups=int(r["pickups"] or 0) + 1, picked_up_at=self._clock())
            self._note_line(wid, t(BROWSER_PICKED_UP_LINE if cut is not None and cut.why == "browser" else PICKED_UP_LINE))
        return ok

    def _safe(self, fn: Callable[[], Any], default: Any) -> Any:
        try:
            return fn()
        except Exception:  # noqa: BLE001 - a host hook that fails never stops the start
            log.exception("worker host hook failed at a start")
            return default

    def browser_lost(self, key: str) -> None:
        """A browser that restarted or crashed under a running tab: a job's card says it went on in a new tab (job_cuts.py)."""
        if key.startswith("task:w"):
            self._note_line(key[5:], t(BROWSER_PICKED_UP_LINE))

    def step_busy(self) -> bool:
        """A step that sends, changes or pays is in flight, or a payment job runs: the nightly update waits for it (D3)."""
        if self._safe(lambda: self.host.step_busy(), False):
            return True
        return bool(self.store._all("SELECT id FROM workers WHERE kind = ? AND status = 'running' LIMIT 1", (tool_roles.CHECKOUT_KIND,)))

    async def drain_steps(self, seconds: float = DRAIN_SECONDS) -> None:
        """A stop waits up to `seconds` for a step that sends, changes or pays to finish (its result is then in the transcript)."""
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline and self._safe(lambda: self.host.step_busy(), False):
            await asyncio.sleep(0.2)

    async def shutdown(self) -> None:
        self._closing = True
        await self.drain_steps()
        tasks = []
        for wid, live in self._live.items():
            if live.task is not None and not live.task.done():
                self._update(wid, status="interrupted", error=t(RESTART_REASON), auto_resume=1)
                if live.turn is not None and not live.turn.done:
                    self.host.cancel_turn(live.turn)
                live.task.cancel()
                tasks.append(live.task)
        if tasks:
            await asyncio.wait(tasks, timeout=5)

    # ------------------------------------------------------------------ tools
    def progress_tool(self) -> Tool:
        async def job_progress(args: dict[str, Any]) -> str:
            wid = current_worker.get()
            live = self._live.get(wid) if wid else None
            if live is None:
                return ToolError("Error: job_progress is only for background jobs.")
            if args.get("total") is not None:
                try:
                    total = int(args["total"])
                except (TypeError, ValueError):
                    return ToolError("Error: total must be a whole number (0 if unknown).")
                if total < 0:
                    return ToolError("Error: total cannot be negative.")
                self._update(wid, items_total=total)
            items = args.get("items")
            if items is not None and not isinstance(items, list):
                return ToolError("Error: items must be a list.")
            lines = self.items.record(wid, [dict(i) for i in (items or []) if isinstance(i, dict)], lambda: self._last_action(wid))
            if self.items.kept(wid):
                total_now = self._items_total(wid)
                tl = self.items.tally(wid, total_now)
                shown = f"{tl.finished:,} / {total_now:,}" if total_now else f"{tl.finished:,}"
            else:
                try:
                    done = int(args["done"]) if args.get("done") is not None else None
                except (TypeError, ValueError):
                    return ToolError("Error: done must be a whole number.")
                shown = "" if done is None else f"{done:,}"
            label = " ".join(str(args.get("label") or "").split())
            live.progress = told((shown + (f" · {label}" if label and shown else label)) if (shown or label) else "", TASK_TITLE_CHARS)   # OPEN p-caps-owner-texts
            self._update(wid, status_text=live.progress)
            self._emit(wid)
            record = self.items.record_line(wid, self._items_total(wid)) if self.items.kept(wid) else ""
            return " ".join([*lines, *([record] if record else [])]) + " Go on with the next item." if (lines or record) else \
                "Progress shown. Go on with the work."

        return Tool("job_progress", "Keep this job's list and show the user how far it is. total: how many items the whole list has, once you "
                    "know it (0 if unknown); give it again if it turns out different. items: the items you just finished, each with state done "
                    "(only when the site showed that it went through), skipped (with why in note, for example already done before) or later "
                    "(you must come back to it, with why); name each the way the list shows it and give link (its address in your reading) "
                    "when it has one. The server keeps this record for the job across restarts and resumes; an item recorded done stays done. "
                    "label: what is being done, a few words in the user's language.",
                    {"type": "object", "properties": {
                        "total": {"type": "integer", "description": "items in the whole list; 0 if unknown"},
                        "items": {"type": "array", "items": {"type": "object", "properties": {
                            "name": {"type": "string"}, "state": {"type": "string", "enum": ["done", "skipped", "later"]},
                            "note": {"type": "string", "description": "skipped or later: why, in a few words"},
                            "link": {"type": "string", "description": "the item's own address as your reading shows it, if any"}},
                            "required": ["name", "state"]}},
                        "label": {"type": "string", "description": "a few words, in the user's language"},
                        "done": {"type": "integer", "description": "only when you keep no items list: how many are done"}},
                     "required": []}, job_progress)

    def report_tool(self) -> Tool:
        async def report(args: dict[str, Any]) -> str:
            wid = current_worker.get()
            live = self._live.get(wid) if wid else None
            if live is None:
                return ToolError("Error: report is only for background jobs.")
            status = str(args.get("status") or "").strip()
            summary = str(args.get("summary") or "").strip()
            if status not in REPORT_STATUSES:
                return ToolError(f"Error: status must be one of {', '.join(REPORT_STATUSES)}.")
            if not summary:
                return ToolError("Error: summary is required: say in a few sentences what came of the job, in the user's language.")
            if self.items.kept(wid):   # the report gate: a job with items left is not done, and needs a reason to stop short
                tl = self.items.tally(wid, self._items_total(wid))
                if tl.open:
                    later = [r["name"] for r in self.items.rows(wid) if r["state"] == "later"]
                    words = {"finished": tl.finished, "total": tl.total or "?", "left": tl.left,
                             "later": f'; left for later: {", ".join(chr(34) + n + chr(34) for n in later)}' if later else ""}
                    if status == "done":
                        raise ToolStopped(DONE_TOO_EARLY_NOTE.format(**words))
                    if args.get("reason") not in REPORT_REASONS and args.get("need") not in REPORT_NEEDS:
                        raise ToolStopped(REPORT_TOO_EARLY_NOTE.format(**words))
            raw = args.get("products")
            if raw not in (None, []):
                kept, left = verify(raw if isinstance(raw, list) else [], pages_read(self.transcript(wid)), wid)
                if left and live.product_refused == 0:
                    live.product_refused = 1
                    return (ToolError("Error: not recorded. Report only products whose own page you opened in this job, with the price that page shows "
                            "and only when it can be bought now. Left out:\n- " + "\n- ".join(left) +
                            "\nOpen each one's page and report it again as it shows there, or leave it out, then call report again."))
                live.report_products = kept          # second try: what passed is kept, the rest stays out (no loop)
            retry_after_min = None
            if "retry_after_min" in args and args["retry_after_min"] is not None:
                try:
                    retry_after_min = max(5, min(30, int(args["retry_after_min"])))
                except (TypeError, ValueError):
                    pass
            live.report = {"status": status, "summary": scrub(summary), "details": scrub(str(args.get("details") or "")),
                           "keep_tab": bool(args.get("keep_tab")), "deadline": str(args.get("deadline") or "")}
            if args.get("need") in REPORT_NEEDS:
                live.report["need"] = args["need"]
            if args.get("reason") in REPORT_REASONS:
                live.report["reason"] = args["reason"]
            if retry_after_min is not None:
                live.report["retry_after_min"] = retry_after_min
            return "Report received. Stop here."

        return Tool("report", "End this background job and send its outcome to the main assistant, once, as your last step: done (the job is "
                    "complete), needs_input (you need the user to go on), blocked (no permitted way is left).",
                    {"type": "object", "properties": {"status": {"type": "string", "enum": list(REPORT_STATUSES)},
                                                      "summary": {"type": "string", "description": "the outcome in the user's language, facts exact"},
                                                      "details": {"type": "string", "description": "longer findings, optional"},
                                                      "keep_tab": {"type": "boolean", "description": "leave the tab open for the user"},
                                                      "deadline": {"type": "string", "description": "needs_input: local date-time when waiting is "
                                                                   "too late, if the page shows a cutoff"},
                                                      "need": {"type": "string", "enum": list(REPORT_NEEDS),
                                                               "description": "needs_input: what you need from the user. site_data_reset = the site "
                                                                              "keeps refusing you and clearing its cookies and site data, then retrying, may help"},
                                                      "products": {"type": "array", "description": "products found, each from its own page you opened in this job: name, url (that page), price (as the page shows it), sale_price (only a real reduced price the page shows), image_url (a direct https picture address from the page), availability ('in_stock' only when the product page indicates it can be added to the cart or purchased now)", "items": {"type": "object", "properties": {"name": {"type": "string"}, "url": {"type": "string"}, "price": {"type": "string"}, "sale_price": {"type": "string"}, "image_url": {"type": "string"}, "availability": {"type": "string", "enum": ["in_stock"]}}, "required": ["name", "url", "price", "availability"]}},
                                                      "reason": {"type": "string", "enum": list(REPORT_REASONS), "description": "blocked or needs_input: what stopped you. site_refused = a block or access-denied page, or the site says it does not allow assistants; sign_in = the site needs the user's sign-in and no saved login works; human_check = a check you could not pass; not_available = the site does not have or sell it; site_error = the site is down or fails; site_limit = the site limits how many or how often; owner_decision = a choice, answer or payment only the user can decide"},
                                                      "retry_after_min": {"type": "integer", "description": "blocked: minutes to wait before retrying once (5-30), only when a service asked you to slow down; never for a site that refused you"}},
                     "required": ["status", "summary"]}, report, ends_turn=True)

    def main_tools(self) -> list[Tool]:
        async def delegate(args: dict[str, Any]) -> str:
            return await self.delegate(args)

        def line(w: dict[str, Any]) -> str:
            ago = max(0, int((self._clock() - (w["updated_at"] or 0)) // 60))
            wait = f"; waiting for {w['waiting_for']}" + (f" {w['login']!r}" if w.get("login") else "") if w.get("waiting_for") else ""
            return f"- {w['id']} · {w['status']} · {w['kind']} · {w['title']} · {w['steps']} steps · updated {ago} min ago{wait}"

        async def workers_list(args: dict[str, Any]) -> str:
            items = self.list(20)
            if not items:
                return "No background jobs."
            return "Background jobs (newest first):\n" + "\n".join(line(w) for w in items)

        async def worker_status(args: dict[str, Any]) -> str:
            w = self.get(str(args.get("id") or args.get("worker_id") or ""))
            if w is None:
                return ToolError("Error: no such job. workers_list shows them.")
            out = [line(w)]
            if w.get("question_id"):
                out.append(f"Open question id: {w['question_id']} (answer it with worker_message and answer_to)")
            if w["report"]:
                out.append(f"Report: {w['report']['status']}: {w['report']['summary']}")
                if w["report"].get("details"):
                    out.append(f"Details: {w['report']['details']}")
            if w["reason"] and not w["report"]:
                out.append(f"Reason: {w['reason']}")
            if w["lines"]:
                out.append("Last steps: " + "; ".join(x["text"] for x in w["lines"][-10:]))
            return "\n".join(out)

        async def worker_message(args: dict[str, Any]) -> str:
            text = str(args.get("text") or "").strip()
            if not text:
                return ToolError("Error: text is required.")
            wid = str(args.get("id") or args.get("worker_id") or "")
            answer_to = str(args.get("answer_to") or "").strip()
            turn = current_turn.get() or {}   # the owner's own message of this turn (never the model's words, never a page's)
            own = str(turn.get("source") or "") in OWNER_SOURCES and not turn.get("unattended")
            owner_text = str(turn.get("request") or "") if own else ""
            _ok, how = self.message(wid, text, answer_to, owner_text=owner_text)
            if how in ("stale", "wrong"):
                r = self._row(wid)
                open_id = r["question_id"] if r is not None and r["status"] in ("needs_input", "blocked") else ""
                return (ToolError("Error: " + (f"that job has no open question with id {answer_to} (it was answered, or the job went on). "
                        "Send the text without answer_to if it is only an update, or check worker_status." if how == "stale" or not open_id else
                        f"answer_to {answer_to} is not the job's open question; the open question's id is {open_id}. Use that id, "
                        "or leave answer_to out for an update.")))
            return {"delivered": "Sent: the job reads it before its next step. Its report comes back by itself: tell the owner in one short line "
                                 "that you passed it on.",
                    "resumed": "The job was not running; it goes on now with your message. Its report comes back to you by itself: tell the owner "
                               "in one short line that you passed it on, and promise nothing about the result.",
                    "missing": "Error: no such job.", "running": "Error: the job is busy; try again."}.get(how, how)

        async def worker_stop(args: dict[str, Any]) -> str:
            return "Stopped." if await self.stop(str(args.get("id") or args.get("worker_id") or "")) else "Error: no such job."

        async def resume(args: dict[str, Any]) -> str:
            if (held := self.resume_allowed(str(args.get("worker_id") or args.get("id") or ""))) is not None:
                return held
            ok, how = self.resume(str(args.get("worker_id") or args.get("id") or ""), str(args.get("note") or ""), why="The main assistant resumed you.")
            return {"resumed": "The job goes on from where it stopped; its report comes back to you by itself.", "missing": "Error: no such job.",
                    "running": "Error: that job is running already."}[how]

        wid_prop = {"id": {"type": "string", "description": "the job id"}}
        return [
            Tool("delegate", "Hand work to a background job and return at once; tell the user in one line that it started. Kind browser: "
                 "anything done on a website (you do not click or type on websites yourself), research: reading many sources. The job cannot "
                 "read this chat or your memory: put everything it needs in task, as the user gave it: every instruction of the "
                 "request that belongs to the job's part, their choices and saved preferences (sizes, options, address), the limits they set and "
                 "no others. Add no steps or checks of your own and do not widen one they described. Its report "
                 "comes back by itself. Only kind checkout can pay: for a purchase, booking or payment use it with url = the shop's home page "
                 "and a self-contained task (items, variants, quantities, total, delivery, limits). Only kind phone drives "
                 "the Android device (you have no phone tools): task = app, goal, choices made, limits, where to stop; one at a time.",
                 {"type": "object", "properties": {"task": {"type": "string"}, "kind": {"type": "string", "enum": list(KINDS)},
                                                   "url": {"type": "string", "description": "where to start: the site's home page, or the exact address the user gave (the job goes on by clicking)"},
                                                   "files": {"type": "array", "items": {"type": "string"}, "description": "your files to use"},
                                                   "profile": {"type": "string", "description": "a browser_profiles id"}}, "required": ["task"]}, delegate),
            Tool("workers_list", "List your background jobs with their status, when the user asks about them.",
                 {"type": "object", "properties": {}}, workers_list, read_only=True),
            Tool("worker_status", "One background job: its status, report and last steps.", {"type": "object", "properties": wid_prop, "required": ["id"]},
                 worker_status, read_only=True),
            Tool("worker_message", "Tell a background job something: an update or correction (send everything about the same work to the "
                 "same job), or the answer to its question: pass the question's id as answer_to. The job keeps its assignment, history "
                 "and finished items, so never hand it the work again from the start; in an update write only what changed, or what "
                 "comes next: everything else it was told still holds, and it follows the newest. A stopped job goes on with it.",
                 {"type": "object", "properties": {**wid_prop, "text": {"type": "string"},
                                                   "answer_to": {"type": "string", "description": "the id (q_...) of the job's open question this text answers; "
                                                                 "leave out for an update"}}, "required": ["id", "text"]}, worker_message),
            Tool("worker_stop", "Stop a background job.",
                 {"type": "object", "properties": wid_prop, "required": ["id"]}, worker_stop),
            Tool("resume", "Let a stopped background job go on from where it stopped (same tab and history): a job of this conversation's or this run's "
                 "own work; a later run of a schedule starts its own job.",
                 {"type": "object", "properties": {"worker_id": {"type": "string"},
                                                   "note": {"type": "string", "description": "only what changed, or what comes next (everything else the job was told still holds); not the work again from the start (the job keeps its history and finished items); or the user's answer"}},
                  "required": ["worker_id"]}, resume),
        ]


def worker_routes(app: FastAPI, workers: Workers, auth: Callable[..., Any], *,
                  worth: Callable[[dict[str, Any]], dict[str, bool]] | None = None) -> None:
    """GET /api/workers, GET /api/workers/{id}, POST /api/workers/{id}/resume|stop|message (contracts next to serialize()).
    `worth`: the two skill fields of a finished job (skill_worth.py), added to GET /api/workers/{id}."""

    @app.get("/api/workers", dependencies=[Depends(auth)])
    async def list_workers(limit: int = 50, status: str | None = None, parent_task_id: int | None = None) -> dict[str, Any]:
        return {"items": workers.list(limit, status, parent_task_id), "running": workers.running_count(), "limit": 0}   # 0: no cap

    @app.get("/api/workers/{wid}", dependencies=[Depends(auth)])
    async def get_worker(wid: str) -> dict[str, Any]:
        w = workers.get(wid)
        if w is None:
            raise HTTPException(404, "no such job")
        return {**w, **(worth(w) if worth is not None else {})}

    @app.post("/api/workers/{wid}/resume", dependencies=[Depends(auth)])
    async def resume_worker(wid: str, body: ResumeIn | None = None) -> dict[str, Any]:
        ok, how = workers.resume(wid, body.note if body else "", why="The user resumed you from the app.")
        if not ok:
            raise HTTPException({"missing": 404, "running": 409}.get(how, 409), {"missing": "no such job", "running": "this job is running already"}.get(how, how))
        return {"ok": True, "worker": workers.get(wid)}

    @app.post("/api/workers/{wid}/stop", dependencies=[Depends(auth)])
    async def stop_worker(wid: str) -> dict[str, Any]:
        if not await workers.stop(wid):
            raise HTTPException(404, "no such job")
        return {"ok": True, "worker": workers.get(wid)}

    @app.post("/api/workers/{wid}/message", dependencies=[Depends(auth)])
    async def message_worker(wid: str, body: WorkerMessageIn, request: Request) -> dict[str, Any]:
        check = getattr(request.app.state, "secret_check", None)   # a pasted key or password stops here (409), as in chat
        text = await check(body.text, body.secrets) if check is not None else body.text
        ok, how = workers.message(wid, text, owner_text=text)   # the owner typed it: their own words
        if not ok:
            raise HTTPException({"missing": 404, "running": 409}.get(how, 409), how)
        return {"ok": True, "delivered": how, "worker": workers.get(wid)}
