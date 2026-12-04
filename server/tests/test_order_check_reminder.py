"""Later checks of an order whose outcome is unknown (order_checks.py): about 10 minutes after the unknown outcome a hidden reminder
reaches the chat, naming the browser task, the shop, the approved total and when the order was submitted; the main agent continues that
job to look for the order. One final check about 30 minutes later, then no more. No browser; the last test runs the app."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime
from zoneinfo import ZoneInfo

import httpx

from assistant.order_checks import OrderChecks
from assistant.pay_terms import FINAL_CHECK_SECONDS, FIRST_CHECK_SECONDS, PayLedger, terms_from_args
from assistant.payment_pins import ApprovedPayment, PaymentLedger
from assistant.providers import Done, TextDelta
from assistant.recheck import RECHECK_MARK
from assistant.server import create_app
from assistant.store import Store

from test_server import AUTH, Running, settings

ORDER = {"merchant": "Example Shop", "items": [{"name": "Blue mug", "qty": 2, "unit_price": "12,000"}], "total": 24000,
         "currency": "KRW", "delivery": "standard", "cancellation": "free until shipped"}
TZ = "Asia/Seoul"


class Clock:
    def __init__(self):
        self.now = 1_000_000.0

    def __call__(self):
        return self.now


def unknown_order(ledger, tab="task:wjob1", task="7"):
    """An approved, pressed order of `tab` whose outcome was recorded unknown (as purchase_result does); returns the attempt id."""
    terms, _ = terms_from_args(ORDER, "https://shop.example.com")
    tid = ledger.add_terms(tab, task, terms, "ready", ledger.clock())
    pid = ledger.add_approval(terms, tid, tab, task, "card", None, False, ledger.clock() + 1200)
    aid = ledger.attempts.reserve(ledger.approval(pid), tab, task)
    ledger.attempts.pressed(aid)
    ledger.attempts.settle(aid, "unknown", "the page shows a spinner")
    return aid


def jobs(ledger, aid):
    return [(j["kind"], j["done"]) for j in ledger.attempts.get(aid)["check_jobs"]]


def handing(told):
    """A chat that stores each reminder at once (worker_handoff calls `stored` right after the hidden message)."""
    def remind(text, key, stored):
        told.append(text)
        stored()
    return remind


def checks(ledger, told, live=("wjob1",)):
    return OrderChecks(ledger, handing(told), job_exists=lambda wid: wid in live, timezone=lambda: TZ)


async def test_an_unknown_order_gets_one_check_about_ten_minutes_later_naming_the_job_shop_total_and_time():
    ledger, told = PayLedger(Store(":memory:"), Clock()), []
    aid = unknown_order(ledger)
    ledger.attempts.settle(aid, "unknown", "still a spinner")            # recorded unknown twice: still one check
    first = ledger.attempts.get(aid)["check_jobs"]
    assert [j["kind"] for j in first] == ["first"] and first[0]["at"] == ledger.clock() + FIRST_CHECK_SECONDS
    c = checks(ledger, told)
    assert await c.tick() == 0 and told == []                           # not due yet
    ledger.clock.now += FIRST_CHECK_SECONDS + 1
    assert await c.tick() == 1 and len(told) == 1
    text = told[0]
    pressed = datetime.fromtimestamp(1_000_000.0, ZoneInfo(TZ)).strftime("%Y-%m-%d %H:%M")
    assert text.startswith(RECHECK_MARK)
    for part in ("background job wjob1", "Example Shop", "shop.example.com", "24,000 KRW", pressed, "the first check"):
        assert part in text, part
    assert await c.tick() == 0 and len(told) == 1                       # one reminder per check


async def test_the_reminder_continues_the_same_job_and_never_buys_again():
    ledger, told = PayLedger(Store(":memory:"), Clock()), []
    unknown_order(ledger)
    ledger.clock.now += FIRST_CHECK_SECONDS + 1
    await checks(ledger, told).tick()
    text = told[0]
    assert "worker_message (id wjob1)" in text and "must not press, pay or order anything" in text
    assert "Never submit this order again" in text and "NO_REPLY" in text and "kind browser" not in text


async def test_without_a_job_to_continue_the_reminder_asks_for_a_look_only_job():
    ledger, told = PayLedger(Store(":memory:"), Clock()), []
    unknown_order(ledger, tab="task:wgone")
    ledger.clock.now += FIRST_CHECK_SECONDS + 1
    await checks(ledger, told).tick()
    assert "kind browser" in told[0] and "never kind checkout" in told[0] and "worker_message" not in told[0]
    assert "already showed this order" in told[0] and "NO_REPLY" in told[0] and "the total the shop shows" in told[0]


async def test_the_first_check_sets_one_final_check_and_the_final_check_sets_none():
    from assistant.pay_terms import later_stage
    ledger, told = PayLedger(Store(":memory:"), Clock()), []
    aid = unknown_order(ledger)
    c = checks(ledger, told)
    assert later_stage(ledger.attempts.get(aid)) == "first"
    ledger.clock.now += FIRST_CHECK_SECONDS + 1
    await c.tick()
    final = ledger.attempts.get(aid)["check_jobs"][1]
    assert jobs(ledger, aid) == [("first", True), ("final", False)] and final["at"] == ledger.clock() + FINAL_CHECK_SECONDS
    assert later_stage(ledger.attempts.get(aid)) == "final"
    assert "one final check comes in about 30 minutes" in told[0]
    ledger.clock.now += FINAL_CHECK_SECONDS + 1
    assert await c.tick() == 1 and "This is the final check" in told[1] and "the final check" in told[1]
    assert "email" in told[1] and "account on the shop's site" in told[1]
    assert later_stage(ledger.attempts.get(aid)) == "over" and jobs(ledger, aid) == [("first", True), ("final", True)]
    ledger.clock.now += 24 * 3600
    assert await c.tick() == 0 and len(told) == 2                       # no more checks
    assert ledger.attempts.get(aid)["state"] == "unknown"               # and nothing decided the outcome


async def test_an_order_found_after_the_first_check_skips_the_final_one():
    ledger, told = PayLedger(Store(":memory:"), Clock()), []
    aid = unknown_order(ledger)
    c = checks(ledger, told)
    ledger.clock.now += FIRST_CHECK_SECONDS + 1
    await c.tick()
    ledger.attempts.settle(aid, "placed", "Order 4711 confirmed", receipt="Order 4711 confirmed")   # the job recorded it
    ledger.clock.now += FINAL_CHECK_SECONDS + 1
    assert await c.tick() == 0 and len(told) == 1


def test_a_payment_waiting_for_its_later_checks_is_found_after_the_keep_window():
    now = [100.0]
    pay = PaymentLedger(clock=lambda: now[0])
    p = ApprovedPayment(owner="task:wjob1", host="shop.example.com", summary="Blue mug x2", amount_text="24,000원", items=[],
                        pay_with="card", at=100.0, amount=24000.0, currency="KRW", task_id=7, review_id="pa_1")
    pay.record(p)
    p.later = True
    now[0] += PaymentLedger.KEEP + FIRST_CHECK_SECONDS + FINAL_CHECK_SECONDS
    assert pay.receipt_of("task:wjob1", 9, any_task=True, review_id="pa_1") == (p, "")
    assert pay.unchecked(7) == []                                        # the later checks follow it: no end-of-run line
    p.later = False
    assert pay.receipt_of("task:wjob1", 9, any_task=True, review_id="pa_1") == (None, "none")


async def test_a_check_is_done_only_once_its_reminder_is_stored_and_a_lost_one_is_given_again():
    ledger, told, pending = PayLedger(Store(":memory:"), Clock()), [], []
    aid = unknown_order(ledger)

    def slow(text, key, stored):          # on its way to the chat, not stored yet
        told.append((text, key))
        pending.append(stored)
    c = OrderChecks(ledger, slow, job_exists=lambda w: True, timezone=lambda: TZ)
    ledger.clock.now += FIRST_CHECK_SECONDS + 1
    assert await c.tick() == 1 and jobs(ledger, aid) == [("first", False)]       # not done before it is stored
    assert await c.tick() == 0                                                    # on its way: not handed twice
    c.release(told[0][1])
    assert await c.tick() == 1 and told[1][1] == told[0][1]                       # the hand-off ended unstored: given again
    restarted = OrderChecks(ledger, slow, job_exists=lambda w: True, timezone=lambda: TZ, stored_key=lambda k: False)
    assert await restarted.tick() == 1 and told[2][1] == told[0][1]               # a restart before it was stored: given again, same key
    pending[-1]()
    assert jobs(ledger, aid) == [("first", True), ("final", False)]
    pending[0]()                                                                  # a late duplicate changes nothing
    assert jobs(ledger, aid) == [("first", True), ("final", False)]
    ledger.clock.now += FINAL_CHECK_SECONDS + 1
    after = OrderChecks(ledger, slow, job_exists=lambda w: True, timezone=lambda: TZ, stored_key=lambda k: True)
    assert await after.tick() == 0 and len(told) == 3                             # stored before a restart: done, no second reminder
    assert jobs(ledger, aid) == [("first", True), ("final", True)]


def recording(*steps):
    """A fake model: each request gets the next list of events (the last one repeats); records the requests."""
    seen = []

    async def fn(provider, request, **kw):
        seen.append(request)
        for ev in steps[min(len(seen) - 1, len(steps) - 1)]:
            yield ev
    fn.seen = seen
    return fn


async def until(cond, timeout=15.0):
    loop = asyncio.get_running_loop()
    end = loop.time() + timeout
    while not cond():
        assert loop.time() < end, "timed out"
        await asyncio.sleep(0.05)


async def test_a_due_check_reaches_the_chat_as_a_hidden_reminder():
    fn = recording([TextDelta("NO_REPLY"), Done("stop")])
    app = create_app(settings(), stream_fn=fn)
    checks_ = app.state.order_checks
    ledger, store = checks_.ledger, app.state.store
    aid = unknown_order(ledger, tab="task:wgone")
    row = ledger.attempts.get(aid)
    ledger.store._run("UPDATE pay_attempts SET check_jobs = ? WHERE id = ?",
                      (json.dumps([{**row["check_jobs"][0], "at": 0}]), aid))          # the first check is due now

    def hidden():
        return [r["content"] for r in store._all("SELECT content FROM messages WHERE role = 'user'")
                if str(r["content"]).startswith(RECHECK_MARK)]
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        assert await checks_.tick() == 1
        await until(lambda: len(hidden()) == 1 and len(fn.seen) >= 1)
        assert jobs(ledger, aid) == [("first", True), ("final", False)]
        assert store.message_by_once_key(f"order-check:{row['check_jobs'][0]['id']}") is not None
        assert "Example Shop" in hidden()[0]
        assert any(RECHECK_MARK in str(m.get("content")) for m in fn.seen[0].messages)    # the main agent was given it
        assert RECHECK_MARK not in (await c.get("/api/messages")).text                     # never shown as the owner's words


async def test_a_press_cut_by_a_restart_is_unknown_and_the_check_tells_exactly_once():
    """A crash DURING the press (the row is reserved, never pressed): the next start marks it unknown (AttemptJournal.cut_open, run at boot) and
    the later check reminds once; a second restart changes nothing. (A crash AFTER the press leaves a `pressed` row: cut_open reads only
    `reserved` rows, so a restart check for it lives in tests/test_pay_crash_after_press.py.)"""
    ledger, told = PayLedger(Store(":memory:"), Clock()), []
    terms, _ = terms_from_args(ORDER, "https://shop.example.com")
    tab, task = "task:wjob1", "7"
    tid = ledger.add_terms(tab, task, terms, "ready", ledger.clock())
    pid = ledger.add_approval(terms, tid, tab, task, "card", None, False, ledger.clock() + 1200)
    aid = ledger.attempts.reserve(ledger.approval(pid), tab, task)   # the server stops here
    boot = ledger.clock() + 5
    ledger.clock.now = boot
    assert ledger.attempts.cut_open(boot) == 1 and ledger.attempts.get(aid)["state"] == "unknown"
    assert ledger.attempts.cut_open(boot + 1) == 0                   # a second restart finds nothing to cut
    c = checks(ledger, told)
    assert await c.tick() == 0 and told == []
    ledger.clock.now += FIRST_CHECK_SECONDS + 1
    assert await c.tick() == 1 and len(told) == 1
    assert await c.tick() == 0 and len(told) == 1                    # exactly once
