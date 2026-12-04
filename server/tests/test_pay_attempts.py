"""Payments v2 phase P2 (docs/payments-v2.md rules 6 and 7): the attempt journal, the unknown outcome, the later checks at +10 and +30
minutes, the blocks while an order may exist, and the step judge on point presses. Real Chromium (skipped when not installed)."""

from __future__ import annotations

import json
import weakref

import pytest

from assistant.agent import ToolResult
from assistant.order_checks import OrderChecks
from assistant.payment_pins import ApprovedPayment, PaymentLedger
from assistant.pay_terms import FINAL_CHECK_SECONDS, FIRST_CHECK_SECONDS
from assistant.step_judge import StepVerdict
from assistant.tools.browser import BrowserPolicyError, browser_owner, browser_tools, point_tools
from assistant.tools.checkout import REFUSAL
from assistant.workers import current_turn

import test_checkout as tc
from test_checkout import ORDER, approved, call, END, ctx, ledger_of, on, results, submit, the_owners_request  # noqa: F401

PAGES = tc.PAGES
PAGES["https://shop.example.com/done"] = "<h1>Thank you</h1><p>Order 4711 confirmed</p>"


_orig_run, PAYMENTS = tc.run, weakref.WeakKeyDictionary()


def _run(session, script, answers, ask=None, **kw):
    kw.setdefault("ledger", PAYMENTS.setdefault(session, PaymentLedger()))   # the older payment ledger, shared by one server's tools
    return _orig_run(session, script, answers, ask, **kw)


tc.run = run = _run


async def result_of(session, args):
    out = await results(run(session, [call("purchase_result", args), END], [True])[0])
    return out[0].output


async def pressed(ctx):
    session, page = await on(ctx, "https://shop.example.com/co")
    rid = await approved(session)
    await submit(session, rid)
    return session, page, ledger_of(session), rid


def only_attempt(ledger):
    return ledger.store._all("SELECT * FROM pay_attempts")[0]


JOB_TAB = "task:wjob1"


@pytest.fixture
def job_tab():
    tok = browser_owner.set(JOB_TAB)      # a checkout job's own tab: every run of the job is one checkout (purchase._job_tab)
    yield
    browser_owner.reset(tok)


def handing(told):
    """A chat that stores each reminder at once (worker_handoff calls `stored` right after the hidden message)."""
    def remind(text, key, stored):
        told.append(text)
        stored()
    return remind


def next_run(task_id=9):
    """A later run of the same job (resumed by worker_message for a later check): a new task id, the same tab."""
    return current_turn.set({"task_id": task_id, "request": "buy two blue mugs", "unattended": True})


async def test_the_journal_row_is_reserved_before_the_press_and_pressed_after(ctx):
    session, page = await on(ctx, "https://shop.example.com/co")
    rid = await approved(session)
    ledger, seen = ledger_of(session), []
    real = session.click

    async def spy(sel):
        seen.append(only_attempt(ledger)["state"])   # the row exists while the control is being pressed
        return await real(sel)
    session.click = spy
    await submit(session, rid)
    assert seen == ["reserved"]
    row = only_attempt(ledger)
    assert row["state"] == "pressed" and row["pressed_at"] and row["approval_id"] == rid and row["id"].startswith("pt_")


async def test_two_approvals_in_one_task_an_open_attempt_blocks_the_other_ones_submit(ctx):
    """Review A is pressed (its attempt is open); review B of the same tab and task, approved before A's press, is refused at validate with
    the order-may-exist text and its own approval is not used (R2-5: the BLOCK_SUBMIT check)."""
    from assistant.tools.checkout import Reviews, read_page
    from assistant.tools.purchase import purchase_tools
    session, page, ledger, rid = await pressed(ctx)
    assert only_attempt(ledger)["state"] in ("pressed", "unknown")
    store = Reviews()
    probe = await read_page(session)
    rv = store.add("owner", "shop.example.com", probe, "button", "Zahlen", 24000, "KRW")
    rv.approved = True
    tool = {t.name: t for t in purchase_tools(session, reviews=store, pay_ledger=ledger)}["checkout_submit"]
    why = tool.validate({"review_id": rv.id})
    assert why is not None and "may already have gone through" in why and "waits for not_placed" in why, why
    assert await page.evaluate("window.bought || 0") == 1


async def test_a_second_submit_a_ready_review_and_a_reload_are_refused_while_the_order_may_exist(ctx):
    session, page, ledger, rid = await pressed(ctx)
    agen, asked = run(session, [call("checkout_review", {**ORDER, "status": "ready"}), END], [True])
    out = (await results(agen))[0].output
    assert "may already have gone through" in out and asked == []
    out = await submit(session, rid)
    assert "may already have gone through" in out or "already submitted" in out
    tools = {t.name: t for t in browser_tools(session)}
    assert "may already have gone through" in (await tools["browser_open"].hold({"url": "https://shop.example.com/done"}))
    assert await page.evaluate("window.bought || 0") == 1


async def unknown_then_first_check(ctx):
    session, page, ledger, rid = await pressed(ctx)
    await result_of(session, {"outcome": "unknown", "evidence": "the page shows a spinner"})
    told = []
    ledger.clock.now += FIRST_CHECK_SECONDS + 1
    assert await OrderChecks(ledger, handing(told)).tick() == 1
    return session, page, ledger, rid, told


async def test_unknown_tells_three_things_and_leaves_no_unchecked_payment(ctx):
    session, page, ledger, rid = await pressed(ctx)
    out = await result_of(session, {"outcome": "unknown", "evidence": "the page shows a spinner"})
    assert "UNKNOWN" in out and "was submitted" in out and "has not confirmed it yet" in out and "check again shortly" in out
    assert f"about {FIRST_CHECK_SECONDS // 60} minutes" in out
    assert PAYMENTS[session].unchecked(7) == []      # no "did not check the order" line and no extra receipt round for it


async def test_still_unknown_at_the_first_check_announces_the_one_final_check(ctx, job_tab):
    session, page, ledger, rid, told = await unknown_then_first_check(ctx)
    tok = next_run()
    try:
        out = await result_of(session, {"outcome": "unknown", "evidence": "no order in the shop's order list"})
    finally:
        current_turn.reset(tok)
    assert "one final check" in out and f"about {FINAL_CHECK_SECONDS // 60} minutes" in out


async def test_still_unknown_at_the_final_check_ends_the_checks_with_the_email_and_account_line(ctx, job_tab):
    session, page, ledger, rid, told = await unknown_then_first_check(ctx)
    ledger.clock.now += FINAL_CHECK_SECONDS + 1
    assert await OrderChecks(ledger, handing(told)).tick() == 1
    tok = next_run(10)
    try:
        out = await result_of(session, {"outcome": "unknown", "evidence": "still no order in the list"})
    finally:
        current_turn.reset(tok)
    assert "checks no more" in out and "email" in out and "account on the shop's site" in out
    ledger.clock.now += 24 * 3600
    assert await OrderChecks(ledger, handing(told)).tick() == 0 and len(told) == 2


async def test_at_a_later_check_the_job_may_open_the_shops_pages_but_nothing_is_paid_again(ctx, job_tab):
    session, page, ledger, rid, told = await unknown_then_first_check(ctx)
    tok = next_run()
    try:
        tools = {t.name: t for t in browser_tools(session)}
        assert await tools["browser_open"].hold({"url": "https://shop.example.com/done"}) is None   # it may look for the order
        out = (await results(run(session, [call("checkout_review", {**ORDER, "status": "ready"}), END], [True])[0]))[0].output
        assert "may already have gone through" in out                                              # no second approval
        assert "already submitted" in await submit(session, rid)                                   # no second press
    finally:
        current_turn.reset(tok)
    assert await page.evaluate("window.bought || 0") == 1


async def test_a_later_check_in_a_new_run_of_the_job_compares_the_found_order(ctx, job_tab):
    session, page, ledger, rid, told = await unknown_then_first_check(ctx)
    tok = next_run()
    try:
        out = await result_of(session, {"order_no": "4711", "charged_total": "24,000 KRW", "items": [{"name": "Blue mug", "quantity": 2}],
                                        "evidence": "Thank you. Order 4711 confirmed"})
    finally:
        current_turn.reset(tok)
    assert "Checked" in out and only_attempt(ledger)["state"] == "placed" and PAYMENTS[session].every()[-1].state == "closed"
    ledger.clock.now += FINAL_CHECK_SECONDS + 1
    assert await OrderChecks(ledger, handing(told)).tick() == 0                 # found: no final check


async def test_a_later_check_after_a_restart_records_placed_without_a_compare(ctx, job_tab):
    session, page, ledger, rid, told = await unknown_then_first_check(ctx)
    PAYMENTS[session]._paid.clear()                                           # the memory-only payment records are gone (a restart)
    PAYMENTS[session]._paying.clear()
    tok = next_run()
    try:
        out = await result_of(session, {"order_no": "4711", "charged_total": "24,000 KRW", "items": [{"name": "Blue mug", "quantity": 2}],
                                        "evidence": "Thank you. Order 4711 confirmed"})
    finally:
        current_turn.reset(tok)
    assert "was not compared" in out and "approved total (24,000 KRW)" in out and only_attempt(ledger)["state"] == "placed"


async def test_a_press_cut_off_is_followed_by_the_later_checks_and_its_found_order_is_compared(ctx, job_tab):
    session, page = await on(ctx, "https://shop.example.com/co")
    rid = await approved(session)
    real = session.click

    async def cut(sel):
        await real(sel)
        raise ConnectionError("the browser went away after the press")
    session.click = cut
    out = await submit(session, rid)
    session.click = real
    ledger = ledger_of(session)
    assert "ConnectionError" in out and only_attempt(ledger)["state"] == "unknown"
    pay = PAYMENTS[session].every()[-1]
    assert pay.later and PAYMENTS[session].unchecked(7) == []          # no "did not check" line for it
    pay.at -= PaymentLedger.KEEP + 60                                    # the check comes after the record's normal keep
    told = []
    ledger.clock.now += FIRST_CHECK_SECONDS + 1
    assert await OrderChecks(ledger, handing(told)).tick() == 1
    tok = next_run()
    try:
        out = await result_of(session, {"order_no": "4711", "charged_total": "24,000 KRW", "items": [{"name": "Blue mug", "quantity": 2}],
                                        "evidence": "Thank you. Order 4711 confirmed"})
    finally:
        current_turn.reset(tok)
    assert "Checked" in out and "was not compared" not in out and only_attempt(ledger)["state"] == "placed"


async def test_a_retry_only_after_not_placed_with_its_evidence_is_recorded(ctx):
    session, page, ledger, rid = await pressed(ctx)
    bad = await result_of(session, {"outcome": "not_placed"})
    assert "evidence is required" in bad and only_attempt(ledger)["state"] == "pressed"
    out = await result_of(session, {"outcome": "not_placed", "evidence": "the cart is still full and an error is shown"})
    assert "NOT placed" in out
    row = only_attempt(ledger)
    assert row["state"] == "not_placed" and "cart is still full" in row["evidence"]
    await tc.draft(session)
    rid2, out, asked = await tc.ready(session)
    assert rid2 is not None and len(asked) == 1                  # a retry asks for a new payment approval
    assert "Pressed" in await submit(session, rid2) and len(ledger.store._all("SELECT * FROM pay_attempts")) == 2


async def test_placed_needs_the_shops_confirmation_words_as_evidence(ctx):
    session, page, ledger, rid = await pressed(ctx)
    args = {"order_no": "4711", "charged_total": "24,000 KRW", "items": [{"name": "Blue mug", "quantity": 2}]}
    assert "evidence is required" in await result_of(session, args)
    assert only_attempt(ledger)["state"] == "pressed"
    await result_of(session, {**args, "evidence": "Thank you. Order 4711 confirmed"})
    row = only_attempt(ledger)
    assert row["state"] == "placed" and "4711" in row["receipt_text"] and len(row["receipt_digest"]) == 64


# ---------------------------------------------------------------- point presses on a page without checkout structure
class FakeJudge:
    def __init__(self, verdict):
        self.verdict, self.calls = verdict, 0

    async def web(self, info, **kw):
        self.calls += 1
        return self.verdict


async def at_button(ctx, url="https://shop.example.com/form"):
    session, page = await on(ctx, url)
    box = await page.locator("button").first.bounding_box()
    owner = browser_owner.get()
    session._shot_scale[owner], session._look_url[owner] = 1.0, page.url
    return session, page, (box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)


async def test_a_point_press_on_a_submit_control_is_judged_and_spends_money_is_refused(ctx):
    session, page, (x, y) = await at_button(ctx)
    judge = session.step_judge = FakeJudge(StepVerdict(True, False, False, False, False))
    tools = {t.name: t for t in point_tools(session)}
    assert (await tc.read_page(session)).is_checkout is False
    assert await tools["browser_click_at"].hold({"x": x, "y": y}) == REFUSAL
    assert await tools["browser_drag"].hold({"path": [{"x": x, "y": y}, {"x": x + 1, "y": y}]}) == REFUSAL
    assert await page.evaluate("window.sent || 0") == 0 and judge.calls == 2


async def test_a_harmless_point_press_goes_ahead_and_the_judge_being_down_makes_it_a_card(ctx):
    session, page, (x, y) = await at_button(ctx)
    session.step_judge = FakeJudge(StepVerdict(False, False, False, False, False))
    tools = {t.name: t for t in point_tools(session)}
    assert await tools["browser_click_at"].hold({"x": x, "y": y}) is None
    assert await tools["browser_click_at"].auto_approve({"x": x, "y": y}) is True
    session.step_judge = FakeJudge(None)
    assert await tools["browser_click_at"].hold({"x": x, "y": y}) is None             # not refused ...
    assert await tools["browser_click_at"].auto_approve({"x": x, "y": y}) is False    # ... but a card


async def test_a_point_press_outside_any_form_or_submit_is_not_judged(ctx):
    session, page, (x, y) = await at_button(ctx, "https://shop.example.com/plain")
    judge = session.step_judge = FakeJudge(StepVerdict(True, False, False, False, False))
    tools = {t.name: t for t in point_tools(session)}
    assert await tools["browser_click_at"].hold({"x": x, "y": y}) is None and judge.calls == 0


async def test_the_pressed_payment_is_checked_by_its_review_even_when_another_waits(ctx):
    session, page, ledger, rid = await pressed(ctx)
    pay = PAYMENTS[session]
    a = pay.every()[-1]
    b = ApprovedPayment(owner=a.owner, host=a.host, summary="another order", amount_text="9,000원", items=[], pay_with=a.pay_with,
                        at=a.at + 1, amount=9000.0, currency=a.currency, task_id=a.task_id)
    pay.record(b)
    out = await result_of(session, {"order_no": "4711", "charged_total": "24,000 KRW", "items": [{"name": "Blue mug", "quantity": 2}],
                                    "evidence": "Thank you. Order 4711 confirmed"})
    assert "Checked" in out
    assert a.state == "closed" and b.state == "open"


async def test_an_approved_review_is_linked_to_its_payment_record(ctx):
    session, page, ledger, rid = await pressed(ctx)
    assert PAYMENTS[session].every()[-1].review_id == rid


async def test_not_placed_drops_the_payment_record(ctx):
    session, page, ledger, rid = await pressed(ctx)
    out = await result_of(session, {"outcome": "not_placed", "evidence": "the cart is still full and an error is shown"})
    assert "NOT placed" in out
    assert PAYMENTS[session].every() == []
    assert PAYMENTS[session].paying(browser_owner.get()) is None


async def test_an_approval_counts_as_a_payment_only_from_its_press(ctx):
    session, page = await on(ctx, "https://shop.example.com/co")
    rid = await approved(session)
    pay = PAYMENTS[session]
    assert pay.unchecked(7) == [] and pay.of_task(7) == []
    await submit(session, rid)
    assert [p.review_id for p in pay.unchecked(7)] == [rid]


# ---- owner 2026-11-23: a differing charge after payment is recorded and reported; Kelo does not cancel it
DIFFERS = {"order_no": "4711", "charged_total": "30,000 KRW", "items": [{"name": "Blue mug", "quantity": 2}],
           "evidence": "Thank you. Order 4711 confirmed", "cancel": {"free_until": "2999-01-01T00:00:00Z", "how": "Cancel order"}}


async def differs_result(session, notes):
    agen, asked = run(session, [call("purchase_result", DIFFERS), END], [], notify=lambda *a: notes.append(a))
    return (await results(agen))[0].output, asked


async def test_a_later_check_that_finds_a_differing_order_records_and_reports_it_without_a_cancel(ctx, job_tab):
    session, page, ledger, rid, told = await unknown_then_first_check(ctx)
    notes = []
    windows = dict(session._purchase)   # the press's own purchase window (before the check); the check must open no other window
    tok = next_run()
    try:
        out, asked = await differs_result(session, notes)
    finally:
        current_turn.reset(tok)
    assert "does NOT match" in out and "30,000" in out and "24,000" in out and "Cancel this order" not in out and asked == []
    row = only_attempt(ledger)
    assert row["state"] == "placed" and "Differs from the approval" in row["receipt_text"] and "30,000" in row["receipt_text"]
    assert PAYMENTS[session].every()[-1].state == "closed" and len(notes) == 1
    assert session._purchase == windows                                       # no cancel window: the check opened no window
    ledger.clock.now += FINAL_CHECK_SECONDS + 1
    assert await OrderChecks(ledger, handing(told)).tick() == 0              # found: no final check


async def test_a_differing_receipt_right_after_the_press_is_recorded_placed_with_the_difference(ctx):
    session, page, ledger, rid = await pressed(ctx)
    notes = []
    out, asked = await differs_result(session, notes)
    assert "does NOT match" in out and asked == [] and len(notes) == 1
    row = only_attempt(ledger)
    assert row["state"] == "placed" and "Differs from the approval" in row["receipt_text"]
    assert PAYMENTS[session].unchecked(7) == []
    out = (await results(run(session, [call("checkout_review", {**ORDER, "status": "ready"}), END], [True])[0]))[0].output
    assert "may already have gone through" not in out                          # settled placed: the press guard is released as before


# ---- revision 2026-11-23: every recorded outcome ends the purchase's own click window (real Chromium)
async def test_every_recorded_outcome_ends_the_purchase_window(ctx):
    for args in ({"outcome": "unknown", "evidence": "the page shows a spinner"},
                 {"outcome": "not_placed", "evidence": "the cart is still full and an error is shown"},
                 {"order_no": "4711", "charged_total": "24,000 KRW", "items": [{"name": "Blue mug", "quantity": 2}],
                  "evidence": "Thank you. Order 4711 confirmed"}):
        session, page, ledger, rid = await pressed(ctx)
        assert session.purchase_active()
        await result_of(session, args)
        assert not session.purchase_active(), args


async def test_t7_after_a_restart_a_pressed_order_is_never_pressed_again_and_its_receipt_can_be_recorded(ctx, job_tab):
    """p-pay-crash-after-press T7. The press went through, then the Kelo server stopped (the memory payments are gone). The start step turns
    the job's pressed row unknown (and tells it); then: the same review_id is refused (no click), a new ready review is refused by the open
    attempt, a plain click on the pay control is not pressed without a card; the shop's charge count stays one. purchase_result placed with
    the shop's order number is recorded (the record-lost branch), and no later check remains."""
    session, page, ledger, rid = await pressed(ctx)
    PAYMENTS[session]._paid.clear()                                  # the memory-only payment records are gone (a restart)
    PAYMENTS[session]._paying.clear()
    told = []
    boot = ledger.clock() + 5
    ledger.clock.now = boot
    ledger.attempts.cut_pressed(boot, [JOB_TAB], told.append)        # the journal's start step
    assert len(told) == 1 and only_attempt(ledger)["state"] == "unknown", told
    out = await submit(session, rid)
    assert "may already have gone through" in out or "already submitted" in out or "refused" in out.lower(), out
    agen, asked = run(session, [call("checkout_review", {**ORDER, "status": "ready"}), END], [True])
    out = (await results(agen))[0].output
    assert "may already have gone through" in out and asked == [], out
    await results(run(session, [call("browser_click", {"selector": "#buy"}), END], [False])[0])   # a plain click: the card is denied
    assert await page.evaluate("window.bought || 0") == 1
    out = await result_of(session, {"order_no": "4711", "charged_total": "24,000 KRW", "items": [{"name": "Blue mug", "quantity": 2}],
                                    "evidence": "Thank you. Order 4711 confirmed"})
    assert "was not compared" in out and only_attempt(ledger)["state"] == "placed", out
    ledger.clock.now += FIRST_CHECK_SECONDS + 1
    assert await OrderChecks(ledger, handing([])).tick() == 0


async def test_a_row_left_pressed_with_an_empty_memory_ledger_records_placed(ctx, job_tab):
    """p-pay-crash-after-press (b). The press went through and the Kelo server restarted before anything else (the memory payment records are
    gone): the journal row is still `pressed`, not unknown. purchase_result placed with the shop's order number is recorded (no approved
    payment is needed: its record is gone). If that exception is narrowed back to unknown rows, this is refused with "no approved payment here"."""
    session, page, ledger, rid = await pressed(ctx)
    assert only_attempt(ledger)["state"] == "pressed"
    PAYMENTS[session]._paid.clear()
    PAYMENTS[session]._paying.clear()
    tok = next_run()
    try:
        out = await result_of(session, {"order_no": "4711", "charged_total": "24,000 KRW", "items": [{"name": "Blue mug", "quantity": 2}],
                                        "evidence": "Thank you. Order 4711 confirmed"})
    finally:
        current_turn.reset(tok)
    assert "was not compared" in out and only_attempt(ledger)["state"] == "placed", out


async def test_submit_and_a_ready_review_are_refused_while_an_earlier_attempt_of_the_occurrence_has_no_recorded_outcome(ctx):
    """p-pay-crash-after-press P1 (b). An older job of this scheduled occurrence pressed pay and no purchase_result looked at it: checkout_submit
    (validate) and checkout_review ready refuse with the words that send the job to settle it (read the shop's own page, purchase_result),
    nothing is pressed, no approval is asked."""
    from assistant.tools.checkout import Reviews, read_page
    from assistant.tools.purchase import purchase_tools
    from assistant.pay_terms import PayLedger
    from assistant.store import Store

    class Occurrence:   # what schedule_grants.ConditionalGrants says about the running occurrence
        def occurrence_unlooked(self, owner):
            return {"state": "pressed", "owner": "task:wold", "site": "shop.example.com", "amount_text": "24,000 KRW", "when": "2026-12-03 12:00"}

        def occurrence_open(self, owner):
            return self.occurrence_unlooked(owner)

        def purchase_check(self, *a, **k):
            raise AssertionError("no card question before an outcome is recorded")

        def grant_card(self, g):
            return None

    session, page = await on(ctx, "https://shop.example.com/co")
    ledger = PayLedger(Store(":memory:"), tc.Clock())
    store = Reviews()
    probe = await read_page(session)
    rv = store.add("owner", "shop.example.com", probe, "button", "Zahlen", 24000, "KRW")
    rv.approved = True
    tools = {t.name: t for t in purchase_tools(session, reviews=store, pay_ledger=ledger, grants=Occurrence())}
    why = tools["checkout_submit"].validate({"review_id": rv.id})
    assert why is not None and why.startswith("An earlier attempt of this same scheduled run") and "purchase_result" in why, why
    assert "shop.example.com" in why and "24,000 KRW" in why
    agen, asked = run(session, [call("checkout_review", {**ORDER, "status": "draft"}), call("checkout_review", {**ORDER, "status": "ready"}), END], [True],
                      grants=Occurrence(), pay_ledger=ledger)
    out = [r.output for r in await results(agen)]
    assert asked == [] and any("An earlier attempt of this same scheduled run" in o for o in out), out
    assert await page.evaluate("window.bought || 0") == 0
