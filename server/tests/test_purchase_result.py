"""purchase_result: after a payment, the confirmation page is checked against what was approved; a charge that differs is recorded and
reported, never cancelled by Kelo (owner 2026-11-23). Neutral fake shop."""

import json
import time

from assistant.agent import ToolResult, run_agent
from assistant.payment_pins import ApprovedPayment, PaymentLedger
from assistant.providers import Done, ToolCall
from assistant.receipt import cancel_terms, compare, parse_money
from assistant.tools.browser import browser_owner, browser_tools
from assistant.tools.purchase import RESULT_CHECKED, clean_items, purchase_tools
from assistant.workers import current_turn

from test_purchase import END, ORDER, PAY, by_name, shop
from test_server import scripted

ITEMS = [{"name": "Blue mug", "quantity": 2}]
PAY2 = [ToolCall("c2", "confirm_purchase", json.dumps({**ORDER, "items": ITEMS})), Done("tool_calls")]
GOOD = {"order_no": "A-1", "charged_total": "24,000원", "items": [{"name": "Blue mug", "quantity": 2}]}
FREE = {"free_until": "2999-01-01T00:00:00Z", "how": "Cancel order"}
CANCEL_CLICK = [ToolCall("c5", "browser_click", '{"selector": "text=Cancel order"}'), Done("tool_calls")]


def result_call(args, cid="c4"):
    return [ToolCall(cid, "purchase_result", json.dumps(args)), Done("tool_calls")]


async def paid(task_id=7, window=False, approve_actions=True):
    """`window`: the purchase's own click window stays real (else it is stubbed off, as if browser_open had ended it);
    `approve_actions`: every click asks (False: only committing clicks ask, the default of a real server)."""
    session, page = shop()
    ledger, notes = PaymentLedger(), []
    current_turn.set({"task_id": task_id})
    tools = [*browser_tools(session, approve_actions=approve_actions),
             *purchase_tools(session, ledger=ledger, notify=lambda *a: notes.append(a))]
    await session.page()
    if not window:
        session.use_purchase_action = lambda: False
    return session, page, ledger, tools, notes


async def drive(tools, script, answers):
    asked, taps = [], iter(answers)

    async def approve(req):
        asked.append(req)
        return next(taps, False)
    results = [ev async for ev in run_agent("p", "m", [{"role": "user", "content": "buy"}], tools, approve=approve,
                                            stream_fn=scripted(*script)) if isinstance(ev, ToolResult)]
    return results, asked


def only(ledger):
    return ledger.every()[0]


async def test_matching_receipt_closes_the_check():
    _, _, ledger, tools, _ = await paid()
    res, asked = await drive(tools, [PAY2, result_call(GOOD), END], [True])
    assert RESULT_CHECKED in res[-1].output and "A-1" in res[-1].output
    assert [a.name for a in asked] == ["confirm_purchase"]          # no card for a matching receipt
    assert only(ledger).state == "closed" and not ledger.unchecked(7)


async def test_a_lower_total_is_fine_and_said():
    _, _, _, tools, _ = await paid()
    res, _ = await drive(tools, [PAY2, result_call({**GOOD, "charged_total": "20,000원"}), END], [True])
    assert "lower" in res[-1].output and "fine" in res[-1].output


async def test_a_cancel_click_after_a_matching_receipt_asks_as_usual():
    s, _, _, tools, _ = await paid()
    res, asked = await drive(tools, [PAY2, result_call(GOOD), CANCEL_CLICK, END], [True, False])
    assert [a.name for a in asked] == ["confirm_purchase", "browser_click"]   # the cancel click asks as usual


def test_quantity_item_and_total_checks():
    chk = compare(24000, "KRW", ITEMS, "24,000원", [{"name": "Blue mug", "quantity": 3}])
    assert chk.status == "mismatch" and "quantity" in chk.problems[0]
    assert compare(24000, "KRW", ITEMS, "24,000원", [{"name": "Red lamp", "quantity": 2}]).status == "mismatch"
    assert compare(24000, "KRW", ITEMS, "24,000원", [{"name": "Blue mug", "quantity": 2}]).status == "match"
    assert compare(24000, "KRW", ITEMS, "24,001원", [{"name": "Blue mug", "quantity": 2}]).status == "mismatch"


def test_money_and_terms_parsing():
    assert parse_money("$12.99")[0] == 12.99 and parse_money("1.234,56 €")[0] == 1234.56 and parse_money("24,000원")[0] == 24000
    now = time.time()
    # (a free-cancel phrase in words used to count; now only an ISO deadline ahead or a fee that is the number 0 does)
    assert cancel_terms({"free_until": "2999-01-01T00:00:00Z"}, now).free_now
    assert not cancel_terms({"free_until": "2000-01-01"}, now).free_now
    assert not cancel_terms({"free_until": "전액 환불 가능"}, now).free_now
    assert not cancel_terms({"free_until": "free cancellation"}, now).free_now
    assert cancel_terms({"fee": 0}, now).free_now
    assert cancel_terms({"fee": "0원"}, now).free_now
    assert not cancel_terms({"fee": "수수료 없음"}, now).free_now
    assert not cancel_terms({"fee": "no fee"}, now).free_now
    assert not cancel_terms({"fee": "3,000원"}, now).free_now
    assert not cancel_terms({"fee": 0, "free_until": "soon"}, now).free_now
    assert not cancel_terms(None, now).free_now


async def test_without_a_payment_it_is_an_error():
    _, _, _, tools, _ = await paid()
    assert "no approved payment" in by_name(tools)["purchase_result"].validate(GOOD)


async def test_a_payment_never_checked_is_found_at_the_end_of_its_task():
    _, _, ledger, tools, _ = await paid(task_id=9)
    await drive(tools, [PAY, END], [True])
    assert len(ledger.unchecked(9)) == 1 and not ledger.unchecked(8) and not ledger.unchecked(None)


async def test_a_payment_records_its_numbers_for_the_check_whoever_paid():
    _, _, ledger, tools, _ = await paid(task_id=11)       # a grant (unattended) payment records the same ApprovedPayment
    await drive(tools, [PAY2, END], [True])
    p = ledger.unchecked(11)[0]
    assert p.amount == 24000 and p.currency == "KRW" and p.state == "open"


def test_confirm_purchase_loads_purchase_result_into_the_running_box():
    from assistant.agent import ToolBox, current_box
    from assistant.agent.loop import Tool

    async def noop(_a):
        return ""
    tools = [Tool(n, n, {"type": "object"}, noop) for n in ("confirm_purchase", "purchase_result")]
    box = ToolBox(["confirm_purchase"])
    token = current_box.set((box, tools))
    try:
        assert not box.is_shown("purchase_result")
        box.activate(["purchase_result"], [t.name for t in tools])   # what confirm() does after confirm_inner
        assert box.is_shown("purchase_result")
    finally:
        current_box.reset(token)


def payment(amount, what, items, task_id=7, at=None, owner="owner"):
    return ApprovedPayment(owner=owner, host="shop.example.com", summary=what, amount_text=f"{amount:,}원", items=clean_items(items),
                           pay_with="site balance", at=time.time() if at is None else at, amount=amount, currency="KRW", task_id=task_id)


def test_a_tab_keeps_every_payment_of_its_task():
    ledger = PaymentLedger()
    a = payment(24000, "Blue mug x2", ITEMS, at=time.time() - 5)
    b = payment(9000, "Red cup", [{"name": "Red cup", "quantity": 1}])
    ledger.record(a)
    ledger.record(b)
    assert ledger.unchecked(7) == [a, b]
    assert ledger.of_task(7) == [a, b]
    assert ledger.paying("owner") is b


def test_a_new_task_in_the_tab_drops_only_the_settled_payments_of_earlier_tasks():
    ledger = PaymentLedger()
    done = payment(10000, "Done", ITEMS, task_id=5, at=100.0)
    done.state = "closed"
    told = payment(12000, "Told", ITEMS, task_id=5, at=101.0)
    told.warned = True
    open_ = payment(15000, "Open", ITEMS, task_id=5, at=102.0)
    ledger.record(done)
    ledger.record(told)
    ledger.record(open_)
    new = payment(20000, "New", ITEMS, task_id=7, at=103.0)
    ledger.record(new)
    assert ledger.every() == [open_, new]


async def test_purchase_result_checks_each_payment_of_the_tab():
    _, _, ledger, tools, _ = await paid()
    a = payment(24000, "Blue mug x2", ITEMS, at=time.time() - 5)
    b = payment(9000, "Red cup", [{"name": "Red cup", "quantity": 1}])
    ledger.record(a)
    ledger.record(b)
    res, asked = await drive(tools, [
        result_call({"order_no": "B-2", "charged_total": "9,000원", "items": [{"name": "Red cup", "quantity": 1}]}),
        result_call(GOOD, "c5"),
        END,
    ], [])
    assert asked == []
    assert all(RESULT_CHECKED in r.output for r in res)
    assert a.state == b.state == "closed"
    assert not ledger.unchecked(7)


# ---- revision 2026-11-23: a receipt is matched by what identifies its payment; a card cancel leaves nothing approved
RED_CUP = {"order_no": "B-2", "charged_total": "9,000원", "items": [{"name": "Red cup", "quantity": 1}]}


def test_a_payment_whose_check_is_settled_approves_no_payment_step():
    ledger = PaymentLedger()
    a = payment(24000, "Blue mug x2", ITEMS, at=time.time() - 5)
    ledger.record(a)
    assert ledger.paying("owner", "shop.example.com") is a
    a.state = "closed"
    assert ledger.paying("owner", "shop.example.com") is None


async def test_a_receipt_is_compared_with_the_payment_it_belongs_to_in_either_order():
    s, _, ledger, tools, notes = await paid()
    a = payment(24000, "Blue mug x2", ITEMS, at=time.time() - 5)
    b = payment(9000, "Red cup", [{"name": "Red cup", "quantity": 1}])
    ledger.record(a)
    ledger.record(b)
    res, asked = await drive(tools, [result_call(GOOD), result_call(RED_CUP, "c5"), END], [])
    assert asked == []
    assert RESULT_CHECKED in res[0].output and RESULT_CHECKED in res[1].output
    assert a.state == b.state == "closed"
    assert notes == []


async def test_two_payments_a_receipt_cannot_tell_apart_are_not_compared():
    s, _, ledger, tools, _ = await paid()
    a = payment(24000, "Blue mug x2", ITEMS, at=time.time() - 5)
    b = payment(24000, "Blue mug x2", ITEMS)
    ledger.record(a)
    ledger.record(b)
    t = by_name(tools)["purchase_result"]
    assert "more than one payment" in t.validate({**GOOD, "charged_total": "30,000원"})
    assert a.state == b.state == "open"


async def test_a_tasks_check_never_takes_an_earlier_tasks_payment():
    _, _, ledger, tools, _ = await paid(task_id=8)
    old = payment(24000, "Blue mug x2", ITEMS, task_id=7, at=time.time() - 60)
    new = payment(9000, "Red cup", [{"name": "Red cup", "quantity": 1}], task_id=8)
    new.state = "closed"
    ledger.record(old)
    ledger.record(new)
    t = by_name(tools)["purchase_result"]
    assert "no approved payment" in t.validate(GOOD)
    assert old.state == "open"
    _, _, ledger, tools, _ = await paid(task_id=9)
    ledger.record(old)
    assert "no approved payment" in by_name(tools)["purchase_result"].validate(GOOD)


def test_a_payment_without_a_task_is_kept_only_until_the_next_payment_of_its_tab():
    ledger = PaymentLedger()
    x = payment(1000, "x", ITEMS, task_id=None, at=100.0)
    y = payment(2000, "y", ITEMS, task_id=7, at=101.0)
    ledger.record(x)
    ledger.record(y)
    assert ledger.every() == [y]


def test_a_reapproved_order_keeps_its_payment_record():
    ledger = PaymentLedger()
    a = payment(24000, "Blue mug x2", ITEMS, at=time.time() - 5)
    a.review_id = "pa_1"
    ledger.record(a)
    ledger.link("owner", "pa_2", replaces="pa_1")
    assert a.review_id == "pa_2"
    b = payment(24000, "Blue mug x2", ITEMS)
    b.review_id = "pa_2"
    ledger.record(b)
    ledger.link("owner", "pa_3")
    assert b.review_id == "pa_2"


def test_a_payment_cancelled_on_its_card_is_dropped_and_nothing_earlier_is_approved_here():
    ledger = PaymentLedger()
    a = payment(1000, "First", ITEMS, at=time.time() - 5)
    b = payment(2000, "Second", ITEMS)
    ledger.record(a)
    ledger.record(b)
    ledger.cancelled_on_card(b)
    assert ledger.every() == [a]
    assert ledger.paying("owner") is None


# ---- revision 2 2026-11-23 (review 2): an approval is a payment only from its press; an order number matches on its own site
def test_a_reapproved_order_leaves_no_stale_payment_to_check():
    ledger = PaymentLedger()
    a = payment(20000, "Blue mug x2", ITEMS, at=time.time() - 30)
    ledger.record(a)
    ledger.link("owner", "pa_1")
    b = payment(24000, "Blue mug x2", ITEMS)
    ledger.record(b)
    ledger.link("owner", "pa_2")
    ledger.pressed("owner", "pa_2")
    b.state, b.order_no = "closed", "4711"
    assert a not in ledger.every()
    assert ledger.unchecked(7) == []
    assert ledger.of_task(7) == [b]
    assert ledger.receipt_of("owner", 7, order_no="9999", host="shop.example.com", fits=lambda p: True) == (None, "none")


async def test_an_order_number_counts_only_on_its_own_site():
    s, _, ledger, tools, _ = await paid()
    a = payment(5000, "Blue mug", ITEMS, at=time.time() - 5)
    a.host, a.state, a.order_no = "other.example.net", "closed", "A-1"
    b = payment(9000, "Red cup", [{"name": "Red cup", "quantity": 1}])
    ledger.record(a)
    ledger.record(b)
    res, asked = await drive(tools, [
        result_call({"order_no": "A-1", "charged_total": "9,000원", "items": [{"name": "Red cup", "quantity": 1}]}), END,
    ], [])
    assert asked == []
    assert RESULT_CHECKED in res[0].output
    assert "does NOT match" not in res[0].output
    assert b.state == "closed" and a.state == "closed"


async def test_a_second_look_at_a_checked_order_in_another_spelling_says_it_was_checked():
    _, _, ledger, tools, _ = await paid()
    a = payment(24000, "Blue mug x2", ITEMS)
    a.state, a.order_no = "closed", "A-1"
    ledger.record(a)
    res, asked = await drive(tools, [result_call({**GOOD, "order_no": "#a1"}), END], [])
    assert "already checked" in res[0].output


# ---- owner 2026-11-23: a charge that differs after payment is reported, never cancelled by Kelo; cancelling is the owner's later ask
FEE = {"free_until": "2000-01-01", "fee": "3,000원", "how": "Cancel order"}


async def test_a_free_cancel_mismatch_is_not_cancelled_and_reports_both_amounts():
    s, page, ledger, tools, notes = await paid()
    res, asked = await drive(tools, [PAY2, result_call({**GOOD, "charged_total": "48,000원", "cancel": FREE}), END], [True])
    out = res[1].output
    assert "does NOT match" in out and "48,000" in out and "24,000" in out and "A-1" in out
    assert "Cancel this order at once" not in out and "Do not cancel" in out and "offer to cancel" in out
    assert "free until 2999-01-01" in out and "Cancel only when the owner asks" in out
    assert [a.name for a in asked] == ["confirm_purchase"]                      # no card: nothing acts on the shop
    assert only(ledger).state == "closed" and not ledger.unchecked(7)           # checked: no receipt round, no "did not check" line
    assert len(notes) == 1 and "48,000" in notes[0][0] and "24,000" in notes[0][0] and "cancelling" not in notes[0][0]
    assert "A-1" in notes[0][1] and "+24,000" in notes[0][1]


async def test_a_fee_mismatch_asks_no_card_and_reports_the_fee():
    s, page, ledger, tools, notes = await paid()
    t = by_name(tools)["purchase_result"]
    assert not t.requires_approval and t.approval_extra is None and t.auto_approve is None
    res, asked = await drive(tools, [PAY2, result_call({**GOOD, "charged_total": "48,000원", "cancel": FEE}), END], [True, True])
    out = res[1].output
    assert [a.name for a in asked] == ["confirm_purchase"]                      # the cancel/keep card is gone
    assert "does NOT match" in out and "fee 3,000원" in out and "offer to cancel" in out and "The owner chose" not in out
    assert only(ledger).state == "closed" and not ledger.unchecked(7) and len(notes) == 1
    res, _ = await drive(tools, [result_call({**GOOD, "charged_total": "48,000원"}), END], [])
    assert "already checked" in res[0].output and len(notes) == 1            # a second look sends no second notice


async def test_the_owners_later_cancel_goes_through_the_usual_card():
    s, page, ledger, tools, notes = await paid(window=True, approve_actions=False)   # the real purchase window, the real card rules
    bad = {**GOOD, "charged_total": "48,000원", "cancel": FREE}
    res, asked = await drive(tools, [PAY2, result_call(bad), CANCEL_CLICK, END], [True, True])
    assert [a.name for a in asked] == ["confirm_purchase", "browser_click"]     # the cancel click asks; no window lets it through
    assert ("click", "text=Cancel order") in page.calls                        # allowed on its card: it is clicked
    assert only(ledger).state == "closed"


# ---- revision 2026-11-23: recording the outcome ends the purchase's own click window
async def test_a_matching_receipt_also_ends_the_purchase_window():
    s, page, ledger, tools, notes = await paid(window=True, approve_actions=False)
    res, asked = await drive(tools, [PAY2, result_call(GOOD), CANCEL_CLICK, END], [True, False])
    assert RESULT_CHECKED in res[1].output and not s.purchase_active()
    assert [a.name for a in asked] == ["confirm_purchase", "browser_click"] and ("click", "text=Cancel order") not in page.calls


async def test_the_window_of_a_newer_open_payment_is_kept_until_its_own_receipt():
    s, page, ledger, tools, notes = await paid(window=True)
    a = payment(24000, "Blue mug x2", ITEMS, at=time.time() - 5)
    b = payment(9000, "Red cup", [{"name": "Red cup", "quantity": 1}])
    ledger.record(a)
    ledger.record(b)
    s.allow_purchase("shop.example.com")                       # b's approval opened it: b's own finishing clicks
    res, _ = await drive(tools, [result_call(GOOD), END], [])
    assert RESULT_CHECKED in res[0].output and a.state == "closed" and b.state == "open" and s.purchase_active()
    res, _ = await drive(tools, [result_call(RED_CUP), END], [])
    assert RESULT_CHECKED in res[0].output and not s.purchase_active()
