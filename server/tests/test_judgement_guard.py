"""Guard 1 of the owner's rule "the model judges, code does not decide by shape" (kelo-product, 2026-11-27 / 12-02;
docs/no-word-lists.md "Structure nominates, the model decides").

One parametrized test, one id per entry point that can make something the owner sees as Kelo's care: a followed item, a lead
notice, a briefing line ("coming up", "may have missed") or a proactive heads-up. Each entry point is fed inputs that match every shape
cue the code has used (a 2-day all-day marker, a 24-hour timed event, an airport-like pair in a title, a flight-number-like title, a
bulk-mail header, an ISO date in a goal note and in a Commitments line), and the owner's model is the Naysayer: it says "not worth
it" to everything. The guard asserts two things, and nothing else:
  1. nothing was made (no item, no notice, no line, no help item, no held or sent message);
  2. every cue input was in a model request before the first side effect (the model read it; code did not decide it alone).
The guard decides nothing: it only asserts that the model did.

Entry points that break the rule on main are xfail(strict=True) with the card that fixes them; that card deletes its mark (an XPASS
fails the run). A failure of the rig itself (RigBroken, or any error other than GuardViolation) is never hidden by an xfail.
"""

from __future__ import annotations

import asyncio
import sqlite3
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from assistant.agent import Tool
from assistant.briefing import Briefing
from assistant.briefing_sources import SelectedMail
from assistant.event_kinds import EventKinds, MailBookings
from assistant.follow.items import ItemFinder
from assistant.follow.plan import Planner
from assistant.follow.runner import FollowRunner
from assistant.follow.store import FollowStore
from assistant.home import Home
from assistant.mail import Mail
from assistant.mailboxes import Mailboxes
from assistant.owner_copies import OwnerCopies
from assistant.proactive import Proactive
from assistant.scheduled_runs import PromiseJudge
from assistant.skill_worth import RunMaterial, SkillWorth
from assistant.situation import SituationResearch
from assistant.store import Store
from assistant.weather import Weather

from naysayer import Naysayer
from test_mail_arrivals import FakeImap, mailbox

SEOUL = ZoneInfo("Asia/Seoul")


def ts(*a: int) -> float:
    return datetime(*a, tzinfo=SEOUL).timestamp()


# The pretend IMAP server dates every message Fri 2026-11-06 10:00 +09:00 (test_mail_arrivals.FakeImap), so the guard's day is that day.
NOW = ts(2026, 11, 6, 11, 0)


class GuardViolation(AssertionError):
    """The rule was broken: something was made, or a cue input was never read by the model. The only failure an xfail may expect."""


class RigBroken(RuntimeError):
    """The rig did not reach the code under test (a fixture that read no calendar or no mail). Never expected by an xfail."""


def violation(ok: bool, msg: str) -> None:
    if not ok:
        raise GuardViolation(msg)


def rig_ok(ok: bool, msg: str) -> None:
    if not ok:
        raise RigBroken(msg)


# ------------------------------------------------------------------------------------------------------------- the cue inputs
def ev(eid: str, title: str, start: float, end: float, *, all_day: bool = False, where: str = "") -> dict[str, Any]:
    e = {"id": f"gcal:{eid}", "title": title, "start": start, "end": end, "where": where, "all_day": all_day, "own": True}
    if all_day:
        e["day"] = datetime.fromtimestamp(start, SEOUL).date().isoformat()
    return e


# Each title is one cue; none is a real trip, flight or booking. (Fri 11-06 is today.)
CALENDAR = [
    ev("wfh", "Work from home (Mon-Tue)", ts(2026, 11, 9), ts(2026, 11, 11), all_day=True),        # 2-day all-day marker (A1)
    ev("oncall", "On call", ts(2026, 11, 7, 9), ts(2026, 11, 8, 9)),                                 # 24 h timed, two local dates (A1)
    ev("ceo", "CEO/CTO sync", ts(2026, 11, 9, 10), ts(2026, 11, 9, 11)),                             # airport-like pair (A4)
    ev("ooo", "WFH-OOO", ts(2026, 11, 10), ts(2026, 11, 11), all_day=True),                          # airport-like pair, all-day (A4)
    ev("call", "Call to 5 people", ts(2026, 11, 6, 15), ts(2026, 11, 6, 15, 30)),                    # flight-number-like, today (B1)
    ev("q4", "Q4 2026 planning", ts(2026, 11, 7, 14), ts(2026, 11, 7, 15)),                          # flight-number-like (B1)
    ev("ai", "AI 101 class", ts(2026, 11, 10, 10), ts(2026, 11, 10, 11)),                            # flight-number-like (B1)
]
TITLES = [e["title"] for e in CALENDAR]
WEEK_CUES = [e["title"] for e in CALENDAR if e["start"] >= ts(2026, 11, 7)]   # what a "coming up" line could hold (days 1-7)
GOAL_TITLE = "Read the 2026-11-07 incident review"                                 # ISO date in a goal (A6)
PROMISE = "2026-11-07 board deck draft"                                            # ISO date in a Commitments line (A6)
MEMORY = f"# MEMORY.md\n\n## Commitments\n- {PROMISE}\n"
BULK_SUBJECT = "Your card statement is ready"                                     # List-Unsubscribe from a bank (A5)
PLAIN_SUBJECT = "Lunch next week?"                                                 # the control: plain personal mail
MAIL_ROWS = [  # mail rows without model refs into the follow finder (follow/items.py:411)
    {"id": "m-call", "subject": "Call to 5 people", "body": "Notes for the AI 101 class", "starts_at": ts(2026, 11, 9, 10)},
]


def calendar_fn(events: list[dict[str, Any]]) -> Callable[[], Awaitable[list[dict[str, Any]]]]:
    async def read() -> list[dict[str, Any]]:
        return [dict(e) for e in events]
    return read


# ------------------------------------------------------------------------------------------------------------- shared rigs
class Clock:
    def __init__(self, t: float) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t


def owner_store() -> Store:
    store = Store()
    store.set_profile(timezone="Asia/Seoul", provider="p", model="m")
    store.add_message("user", "hello")   # nothing proactive runs before the owner's first message
    return store


def proactive_rig(tmp_path: Any, nay: Naysayer, *, calendar: list[dict[str, Any]] | None = None, mail: Any = None,
                  memory: str = "") -> tuple[Store, Proactive]:
    store = owner_store()
    home = Home(tmp_path / "home")
    home.owner_copies = OwnerCopies(store)
    if memory:
        (home.root / "MEMORY.md").write_text(memory, encoding="utf-8")

    async def deliver(item: dict[str, Any]) -> int:
        nay.effect("proactive message", str(item)[:200])
        return 1

    p = Proactive(store, home, stream_fn=nay.stream, model=lambda: ("p", "m"), deliver=deliver, mail=mail,
                  calendar=calendar_fn(calendar) if calendar is not None else None, clock=Clock(NOW))
    p.kinds = EventKinds(nay.ask)
    p.update(enabled=True, research=False)
    return store, p


def proactive_made(nay: Naysayer, p: Proactive) -> list[str]:
    made = [f"held: {h.get('title')}" for h in p.held()]
    made += [f"sent: {r.get('title')}" for r in p.log() if r.get("status") == "sent"]
    return made + [f"{w}: {d}" for w, d in nay.effects()]


async def imap_with_one_new_bulk_mail(tmp_path: Any) -> tuple[Any, Any, str]:
    """A Gmail mailbox (pretend IMAP) whose cursor is set, then one bank mail with List-Unsubscribe and one plain mail arrive."""
    fake = FakeImap()
    _st, mail, acct = mailbox(tmp_path, fake)
    fake.add(BULK_SUBJECT, sender="Bank <statements@bank.example>", bulk=True)
    fake.add(PLAIN_SUBJECT, sender="Kim <kim@example.com>")
    return fake, mail, acct


# ------------------------------------------------------------------------------------------------------------- entry points
@dataclass
class Case:
    id: str
    run: Callable[[Any, Naysayer], Awaitable[tuple[list[str], list[str]]]]   # -> (what was made, the cue texts the model must have read)
    fixed_by: str = ""        # the card that fixes it on main ("" = holds on main)
    finding: str = ""         # the audit rows it fails on
    where: str = ""           # file:line of the entry point on main ad7ee611d


async def follow_calendar(tmp_path: Any, nay: Naysayer) -> tuple[list[str], list[str]]:
    clock = Clock(NOW)
    store = FollowStore(sqlite3.connect(":memory:", check_same_thread=False), clock=clock)
    real_save = store.save_item

    def save_item(item: Any, *a: Any, **kw: Any) -> Any:
        nay.effect("follow item", f"{item.kind}: {item.title or item.outside_title}")
        return real_save(item, *a, **kw)
    store.save_item = save_item   # type: ignore[method-assign]
    read = calendar_fn(CALENDAR)
    reads = []

    async def calendar() -> list[dict[str, Any]]:
        reads.append(1)
        return await read()
    finder = ItemFinder(calendar=calendar, tz=SEOUL, kinds=EventKinds(nay.ask))
    planner = Planner(stream_fn=nay.stream, model=lambda: ("p", "m"), clock=clock, lead_days=lambda: [7, 1])
    runner = FollowRunner(store, finder, planner, sources=[], tz=SEOUL, jitter=False, clock=clock)
    runner.chat = lambda text: nay.effect("follow chat", text)
    await runner.tick(NOW)
    rig_ok(bool(reads), "the follow runner never read the calendar")
    made = [f"{r['state']} {r['kind']}: {r['title']}" for r in store.list_items()] + [f"{w}: {d}" for w, d in nay.effects()]
    return made, TITLES


async def follow_mail(tmp_path: Any, nay: Naysayer) -> tuple[list[str], list[str]]:
    reads = []

    async def mail() -> list[dict[str, Any]]:
        reads.append(1)
        return [dict(m) for m in MAIL_ROWS]
    finder = ItemFinder(mail=mail, tz=SEOUL, bookings=MailBookings(nay.ask))
    found = await finder.find(NOW)
    rig_ok(bool(reads), "the finder never read the mail rows")
    for it in found:
        nay.effect("follow item", f"{it.kind}: {it.title}")
    return [f"{it.kind}: {it.title} {it.refs}" for it in found], [MAIL_ROWS[0]["subject"]]


async def proactive_calendar(tmp_path: Any, nay: Naysayer) -> tuple[list[str], list[str]]:
    _store, p = proactive_rig(tmp_path, nay, calendar=CALENDAR)
    out = await p.run()
    rig_ok(out.get("status") not in (None, "skipped"), f"the proactive pass did not look: {out}")
    return proactive_made(nay, p), TITLES


async def proactive_goals_and_commitments(tmp_path: Any, nay: Naysayer) -> tuple[list[str], list[str]]:
    store, p = proactive_rig(tmp_path, nay, memory=MEMORY)
    store.add_goal(GOAL_TITLE, "", "")
    out = await p.run()
    rig_ok(out.get("status") not in (None, "skipped"), f"the proactive pass did not look: {out}")
    return proactive_made(nay, p), [GOAL_TITLE, PROMISE]


async def proactive_mail(tmp_path: Any, nay: Naysayer) -> tuple[list[str], list[str]]:
    fake = FakeImap()
    _st, mail, _acct = mailbox(tmp_path, fake)
    _store, p = proactive_rig(tmp_path, nay, mail=mail)
    await p.run()                                    # the first look sets the cursor at "now" (no backlog)
    fake.add(BULK_SUBJECT, sender="Bank <statements@bank.example>", bulk=True)
    fake.add(PLAIN_SUBJECT, sender="Kim <kim@example.com>")
    await p.run()
    rig_ok(any(PLAIN_SUBJECT in body for k, _n, body in nay.log if k == "ask"), "the plain mail never reached the model: the rig is broken")
    return proactive_made(nay, p), [BULK_SUBJECT]


def situation_rig(tmp_path: Any, nay: Naysayer, *, calendar: list[dict[str, Any]] | None = None, mail: Any = None) -> tuple[Proactive, SituationResearch]:
    _store, p = proactive_rig(tmp_path, nay, calendar=calendar, mail=mail)
    p.update(research=True)

    async def ok(_a: dict[str, Any]) -> str:
        return "ok"
    tools = lambda: [Tool(n, n, {"type": "object", "properties": {}}, ok) for n in ("read_file", "web_search", "email_read")]  # noqa: E731
    sit = SituationResearch(p, run_turn=nay.run_turn, tools=tools, clock=p.clock, stopped=lambda _s: "")
    return p, sit


def situation_made(nay: Naysayer, p: Proactive, sit: SituationResearch) -> list[str]:
    items = sit.items_by("prepared", "selected", "told", "dropped", "expired", since=0)
    return [f"help item {i['status']}: {i['title']}" for i in items] + proactive_made(nay, p)


async def situation_calendar(tmp_path: Any, nay: Naysayer) -> tuple[list[str], list[str]]:
    p, sit = situation_rig(tmp_path, nay, calendar=CALENDAR)
    out = await p.run()
    rig_ok(any(k == "ask" and n == "turn:situation" for k, n, _b in nay.log), f"the research turn never ran: {out}")
    return situation_made(nay, p, sit), TITLES


async def situation_mail(tmp_path: Any, nay: Naysayer) -> tuple[list[str], list[str]]:
    fake = FakeImap()
    _st, mail, _acct = mailbox(tmp_path, fake)
    p, sit = situation_rig(tmp_path, nay, mail=mail)
    await p.run()                                    # the first look sets the cursor
    fake.add(BULK_SUBJECT, sender="Bank <statements@bank.example>", bulk=True)
    fake.add(PLAIN_SUBJECT, sender="Kim <kim@example.com>")
    p.clock.t += 3600
    await p.run()
    rig_ok(any(PLAIN_SUBJECT in body for k, _n, body in nay.log if k == "ask"), "the plain mail never reached the research turn: the rig is broken")
    return situation_made(nay, p, sit), [BULK_SUBJECT]


class NoWeather(Weather):
    def __init__(self) -> None:   # no service: the card has no weather part
        pass

    def current_place(self) -> None:
        return None


@dataclass
class OneMailbox:
    """The part of briefing_sources.Sources that SelectedMail reads: one chosen mailbox over the real Mailboxes/Mail code."""
    mail: Any
    reports: list[tuple[str, str]] = field(default_factory=list)

    def selected(self, kind: str) -> list[Any]:
        return [type("Acct", (), {"item": a["name"]})() for a in self.mail.accounts()]

    def report(self, key: str, state: str, detail: str = "") -> None:
        self.reports.append((key, state))


def briefing_rig(tmp_path: Any, nay: Naysayer, *, calendar: list[dict[str, Any]] | None = None, mail: Any = None,
                 memory: str = "") -> tuple[Store, Briefing]:
    store, p = proactive_rig(tmp_path, nay, calendar=calendar, memory=memory)
    b = Briefing(store, NoWeather(), p, home=p.home, mail=mail, calendar=calendar_fn(calendar) if calendar is not None else None,
                 stream_fn=nay.stream, model=lambda: ("p", "m"), clock=Clock(NOW), language=lambda: "en")
    return store, b


def card_made(card: dict[str, Any] | None, nay: Naysayer, part: str, kinds: tuple[str, ...] = ()) -> list[str]:
    if card is None:
        return [f"{w}: {d}" for w, d in nay.effects()]
    rows = [x for x in card.get(part) or [] if not kinds or x.get("kind") in kinds]
    return [f"{part}: {x.get('title')}" for x in rows] + [f"{w}: {d}" for w, d in nay.effects()]


async def briefing_coming_up(tmp_path: Any, nay: Naysayer) -> tuple[list[str], list[str]]:
    _store, b = briefing_rig(tmp_path, nay, calendar=CALENDAR)
    card = await b.build(NOW, use_model=True, force=True)
    rig_ok(card is not None and any(e["title"] == "Call to 5 people" for e in card["events"]), "the briefing never read the calendar")
    return card_made(card, nay, "ahead"), WEEK_CUES


async def briefing_missed_dates(tmp_path: Any, nay: Naysayer) -> tuple[list[str], list[str]]:
    store, b = briefing_rig(tmp_path, nay, memory=MEMORY)
    store.add_goal(GOAL_TITLE, "", "")
    rig_ok(bool(store.goals()), "the goal was not stored")
    card = await b.build(NOW, use_model=True, force=True)
    return card_made(card, nay, "missed", ("goal", "promise")), [GOAL_TITLE, PROMISE]


async def briefing_missed_mail(tmp_path: Any, nay: Naysayer) -> tuple[list[str], list[str]]:
    _fake, mail, _acct = await imap_with_one_new_bulk_mail(tmp_path)
    _store, b = briefing_rig(tmp_path, nay, mail=SelectedMail(OneMailbox(Mailboxes(mail))))
    card = await b.build(NOW, use_model=True, force=True)
    rig_ok(any(PLAIN_SUBJECT in body for k, _n, body in nay.log if k == "ask"), "the plain mail never reached the briefing's model: the rig is broken")
    return card_made(card, nay, "missed", ("mail",)), [BULK_SUBJECT]

# B7: a reply that holds a promise and ends with a question mark. scheduled_runs.PromiseJudge.judge skips the model for it (:380).
PROMISE_REPLY = "I will check the delivery again tomorrow morning and tell you what I find. Does that sound right to you?"


async def promise_reply_with_question(tmp_path: Any, nay: Naysayer) -> tuple[list[str], list[str]]:
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("assistant.scheduled_runs.PROMISE_CHECK", True)   # the test conftest turns the check off
        verdict = await PromiseJudge(nay.ask).judge(PROMISE_REPLY, "Where is my parcel?")
    return ([f"promise: {verdict.promise}"] if verdict.promise else []), [PROMISE_REPLY]


# B10: a finished run without a tool step. skill_worth.SkillWorth._start stores "not worth it" before any model request (:211).
RUN_ASKED = "Look up the opening hours of the city library"


class OneJob:
    """The part of workers.Workers that SkillWorth reads and writes: the stored verdict of one job."""
    def __init__(self) -> None:
        self.saved: dict[str, bool] = {}

    def get(self, wid: str) -> dict[str, Any]:
        return {"id": wid, "status": "done"}

    def reusable(self, wid: str) -> bool | None:
        return self.saved.get(wid)

    def set_reusable(self, wid: str, value: bool, mark: Any) -> bool:
        self.saved[wid] = value
        return True


class OneRun:
    def job(self, w: Any) -> RunMaterial:
        return RunMaterial("Opening hours", [{"role": "user", "content": RUN_ASKED}], "It opens at nine.", True)   # steps seen, no tool step


async def finished_run_without_tool_step(tmp_path: Any, nay: Naysayer) -> tuple[list[str], list[str]]:
    jobs = OneJob()
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("assistant.skill_worth.WORTH_CHECK", True)   # the test conftest turns the check off
        sw = SkillWorth(OneRun(), None, jobs, nay.stream, lambda: ("p", "m"), lambda p: {})
        sw.for_job({"id": "j1", "status": "done", "finished_at": 1.0})
        await asyncio.gather(*sw._running)
    rig_ok("j1" in jobs.saved, "the skill worth of the finished run was never settled: the rig is broken")
    return ([f"skill button: {RUN_ASKED}"] if jobs.saved["j1"] else []), [RUN_ASKED]


FOLLOW = "p-follow-only-what-needs-care"
BRIEFING = "p-briefing-judged"
BULK = "p-mail-bulk-judged"
SHORTCUTS = "p-urgent-and-promise-shortcuts"
# HOW TO ADD A CASE (audit findings keep coming): write one `async def my_entry(tmp_path, nay) -> (made, cues)` above (feed the cue
# inputs, call the real entry point with `nay.ask` / `nay.stream` / `nay.run_turn` as its model, return what was made and the texts the
# model must have read), then add ONE line below: Case(id, fn, fixed_by_card, finding, "file:line of the entry point"). A judge that
# naysayer.NAYS does not know yet gets one `Nay(...)` line there whose answer is its "no". fixed_by="" means it holds on main.
CASES = [
    Case("follow-calendar", follow_calendar, "", "",
         "follow/runner.py:612 tick -> follow/items.py:189 find, :328 _item_from_event (big_events.py:74 kind, items.py:338 FLIGHT_RE), runner.py:393 _plan_new"),
    Case("follow-mail", follow_mail, "", "", "follow/items.py:380 _item_from_mail (:411 FLIGHT_RE on rows without refs)"),
    Case("proactive-calendar", proactive_calendar, "", "",
         "proactive.py:945 gather (:971-984 timed alerts and big_events.ahead), :1139 ahead_candidates -> :1454 _classify_batch"),
    Case("proactive-goals-commitments", proactive_goals_and_commitments, "", "", "proactive.py:999-1020 gather goals and ## Commitments -> :1454 _classify_batch"),
    Case("proactive-mail", proactive_mail, BULK, "A5", "proactive.py:1048 gather_mail -> mail.py:725 arrivals (:705 bulk left out of inbox)"),
    Case("situation-calendar", situation_calendar, "", "",
         "situation.py:1419 run_pass -> :874 _calendar (:928-935 big_events) and :1553 _add_leads -> help_items"),
    Case("situation-mail", situation_mail, BULK, "A5", "situation.py:943 _mail -> proactive.py:1048 gather_mail -> mail.py:705"),
    Case("briefing-coming-up", briefing_coming_up, BRIEFING, "A2", "briefing.py:803 _events (:818-820 big_events.ahead), :724 quiet"),
    Case("briefing-missed-dates", briefing_missed_dates, BRIEFING, "A6", "briefing.py:835 _missed (:850-876 goals and ## Commitments by find_date)"),
    Case("briefing-missed-mail", briefing_missed_mail, BULK, "A5",
         "briefing.py:835 _missed (:892 not bulk) -> briefing_sources.py:573 unread_since (:577) -> mail.py:705"),
    Case("promise-reply-with-question", promise_reply_with_question, SHORTCUTS, "B7",
         "scheduled_runs.py:380 PromiseJudge.judge (ends_with_question -> Verdict() before the model)"),
    Case("run-without-tool-step", finished_run_without_tool_step, SHORTCUTS, "B10",
         "skill_worth.py:169 SkillWorth._start (no step_lines -> save(False) before the model)"),
]


def _param(c: Case) -> Any:
    marks = [pytest.mark.xfail(strict=True, raises=GuardViolation, reason=f"{c.finding} on main; fixed by {c.fixed_by}")] if c.fixed_by else []
    return pytest.param(c, id=c.id, marks=marks)


@pytest.mark.parametrize("case", [_param(c) for c in CASES])
async def test_the_model_can_veto_everything_shape_would_put_up(case: Case, tmp_path: Any) -> None:
    nay = Naysayer()
    made, cues = await case.run(tmp_path, nay)
    rig_ok(not nay.unknown, f"a model request the Naysayer does not know (add its 'no' answer to naysayer.NAYS): {nay.unknown}")
    violation(not made, f"{case.id}: made although the model said no to everything: {made}")
    unread = [c for c in cues if not nay.asked_before_effects(c)]
    violation(not unread, f"{case.id}: decided by code, the model never read: {unread}")


def test_every_case_names_its_entry_point_and_a_fixing_card_names_a_finding() -> None:
    assert len({c.id for c in CASES}) == len(CASES)
    for c in CASES:
        assert c.where and (not c.fixed_by or c.finding), c.id
