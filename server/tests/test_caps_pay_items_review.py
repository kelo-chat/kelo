"""Coordinator review of p-caps-pay-items (Revision 1): the cases the reviewer ran on the real checkout_review, as asserts.

M1: the approval card's detail (ApprovalRequest.detail, which is also the push body and the approval log) is whole.
M2: a scheduled purchase that the owner allowed stays covered when the merchant name is long (no card).
Old-shape grant rows (lotto `what`, a `what` at the old 80 characters) still cover the same purchase.
"""
import json

import pytest

from test_checkout import (ctx, on, ready, draft, ORDER, submit, fake_check, STORES, ledger_of, the_owners_request)  # noqa: F401 - fixtures and helpers
from test_schedule_grants import world, in_run
from assistant.tools.purchase import purchase_tools, _confirm_args
from assistant.schedule_grants import template_ok, task_allow_tools, _site

LOTTO = "로또6/45 자동 5게임"


def big(n_items=300, name=5000, variants=50, ship=300, merchant=3000):
    items = [{"name": ("N%d-" % i) + "x" * (name if i == 0 else 20), "qty": 1, "unit_price": "1",
              "variants": [f"v{j}" + "y" * 30 for j in range(variants)], "obligations": ["o" * 200]} for i in range(n_items)]
    return dict(items=items, total=24000, ship_to="S" * ship, merchant="M" * merchant)


async def test_long_values_reach_the_card_and_the_terms_whole(ctx):
    session, _page = await on(ctx, "https://shop.example.com/co")
    over = big()
    ask = fake_check()
    out = await draft(session, ask, **over)
    assert json.loads(out.splitlines()[0])["verdict"] == "confirm"
    _system, user = ask.calls[0]
    assert "x" * 5000 in user and user.count("N299-") == 1 and "S" * 300 in user and "M" * 3000 in user
    rid, out, asked = await ready(session, ask=ask, **over)
    assert rid, out
    card = asked[0]
    assert "N299-" in card.detail and "x" * 5000 in card.detail
    row = ledger_of(session).approval(rid)
    terms = ledger_of(session).terms(row["terms_id"])
    assert len(terms["items"]) == 300 and len(terms["items"][0]["name"]) >= 5000 and len(terms["items"][0]["variants"]) == 50
    # one changed character at the end of the 5000-character name needs a new order check
    o2 = json.loads(json.dumps(over))
    o2["items"][0]["name"] = o2["items"][0]["name"][:-1] + "Z"
    rid2, out2, _ = await ready(session, ask=ask, **o2)
    assert rid2 is None and "order check has not passed" in out2
    done = await submit(session, rid)
    assert "Pressed" in done


async def test_detail_line_keeps_the_ship_to_tail_and_the_whole_describe(ctx):
    session, _page = await on(ctx, "https://shop.example.com/co")
    over = dict(summary="S" * 250, ship_to="A" * 280, payment_method="site balance")
    ask = fake_check()
    await draft(session, ask, **over)
    rid, out, asked = await ready(session, ask=ask, **over)
    assert rid, out
    detail = asked[0].detail
    assert "A" * 280 in detail, "the ship-to tail must not be cut from the approval card"
    assert "Total" in detail
    # the approval card's detail is the describe() text whole (M1: it was cut to 300 characters)
    rv, led = STORES[session]
    tool = {t.name: t for t in purchase_tools(session, reviews=rv, pay_ledger=led)}["checkout_review"]
    full = await tool.describe({**ORDER, "status": "ready", **over})
    assert full in detail


def test_long_merchant_keeps_the_lotto_grant_covering_the_purchase(tmp_path):
    store, wallet, schedules, grants, weekly, daily, used = world(tmp_path)
    grants._insert(f"schedule:{weekly['id']}", weekly["id"], "purchase", {}, site="dhlottery.co.kr", what=LOTTO,
                   max_amount=5000.0, currency="KRW", monthly_cap=100000.0, card_id="")
    for merchant in ("동행복권", "M" * 500):
        a = _confirm_args({"merchant": merchant, "items": [{"name": LOTTO, "qty": 1, "unit_price": "5000"}],
                           "total": 5000, "currency": "KRW", "site": "dhlottery.co.kr"})
        with in_run(weekly["id"]):
            r = grants.purchase_check("dhlottery.co.kr", 5000, "KRW", a["summary"])
        assert r.grant is not None, (len(merchant), r.reason)


@pytest.mark.parametrize("what", [
    "로또6/45 자동 5게임",
    ("coffee beans " * 10)[:80],                                   # exactly the old clip length
    ("fresh roasted coffee beans sold weekly " * 5)[:80],          # a longer what, cut at 80 (mid-word)
])
def test_old_shape_purchase_rows_still_cover(tmp_path, what):
    store, wallet, schedules, grants, weekly, daily, used = world(tmp_path)
    grants._insert(f"schedule:{weekly['id']}", weekly["id"], "purchase", {}, site="dhlottery.co.kr", what=what,
                   max_amount=5000.0, currency="KRW", monthly_cap=100000.0, card_id="")
    summary = f"동행복권: {LOTTO} x1" if what == LOTTO else f"Shop: {what.split()[0]} x1"
    with in_run(weekly["id"]):
        r = grants.purchase_check("dhlottery.co.kr", 5000, "KRW", summary)
    assert r.grant is not None, r.reason
    assert len(what) <= 80


def test_old_shape_send_row_with_clipped_template_still_matches(tmp_path):
    store, wallet, schedules, grants, weekly, daily, used = world(tmp_path)
    template = ("Hello {name}, your order is ready. " * 40)[:600]    # clipped at 600 mid-sentence
    grants._insert(f"schedule:{weekly['id']}", weekly["id"], "send", {}, what="send note " * 20,
                   targets=json.dumps(["mailto:a@x.org"]), template=template, varies="name", max_count=3)
    assert template_ok(template, "Hello Bob, your order is ready. " * 18 + "Hello Bob, your order is ready.")


@pytest.mark.parametrize("n,name", [(5000, 20), (3, 5_000_000)])
async def test_hostile_sizes_are_whole_or_told(ctx, n, name):
    session, _page = await on(ctx, "https://shop.example.com/co")
    over = big(n_items=n, name=name, variants=2, ship=300, merchant=300)
    ask = fake_check()
    await draft(session, ask, **over)
    rid, out, asked = await ready(session, ask=ask, **over)
    assert rid, out
    row = ledger_of(session).approval(rid)
    terms = ledger_of(session).terms(row["terms_id"])
    assert len(terms["items"]) == n
    assert len(terms["items"][0]["name"]) >= name
    assert ("N0-" + "x" * name) in asked[0].detail or ("x" * name) in asked[0].detail


# ---- should-fix restores and guards: each one fails if its cut is put back
class TooBig(Exception):
    status = 413


def test_a_quantity_above_the_apps_int_is_refused_and_a_big_one_is_kept_whole():
    from assistant.tools.purchase import quantity_problem, clean_items
    assert quantity_problem([{"name": "a", "quantity": 3_000_000_000}]) is not None
    assert quantity_problem([{"name": "a", "quantity": "9" * 5000}]) is not None        # too long for int(): a huge number, not a 1
    assert quantity_problem([{"name": "a", "quantity": 12000}]) is None
    assert clean_items([{"name": "a", "quantity": 12000}])[0]["quantity"] == 12000


async def test_a_huge_quantity_is_a_told_refusal_through_checkout_review(ctx):
    session, _page = await on(ctx, "https://shop.example.com/co")
    over = {"items": [{"name": "Blue mug", "qty": 3_000_000_000, "unit_price": "1"}]}
    out = await draft(session, fake_check(), **over)
    assert "larger" in out and "confirm" not in out


async def test_the_order_check_says_an_order_too_large_for_its_model_is_too_large():
    from assistant.order_check import run as order_run
    from assistant.pay_terms import terms_from_args
    terms, why = terms_from_args(ORDER, "https://shop.example.com")
    assert terms is not None, why

    async def refuse(system, user):
        raise TooBig("the request is larger than the model's window")
    verdict = await order_run(refuse, "buy two blue mugs", terms)
    assert verdict["verdict"] == "open_choice" and "too large" in verdict["reason"]


def test_a_handover_brief_fences_the_page_text_as_outside_text():
    from assistant.tools.checkout import Probe
    from assistant.tools.checkout_handover import CheckoutHandover
    hand = CheckoutHandover(None, start=None, open_job=lambda host: None)
    page = "cart line " * 1500     # 15,000 characters: over the old 1,500, inside the page budget (fence.py BUDGETS["page"])
    probe = Probe(url="https://shop.example.com/co", text=page, payment_inputs=0, totals=[], frames=[], controls=[], marked=False)
    brief = hand.brief(probe, "shop.example.com", "buy two blue mugs")
    assert "[UNTRUSTED CONTENT" in brief
    fenced = brief[brief.index("[UNTRUSTED CONTENT"):brief.index("[END UNTRUSTED CONTENT")]
    assert page.strip() in fenced


def test_the_vault_log_keeps_every_recipient_of_a_send_permission(tmp_path):
    store, wallet, schedules, grants, weekly, daily, used = world(tmp_path)
    targets = [f"mailto:person{i:02d}@example.org" for i in range(10)]
    grants.add_action(f"schedule:{weekly['id']}", "send", "a note", targets, max_count=3)
    assert any(targets[-1] in (row.get("detail") or "") for row in store.vault_log())


def test_the_schedule_card_keeps_every_send_address_on_its_send_to_line(tmp_path):
    store, wallet, schedules, grants, weekly, daily, used = world(tmp_path)
    addresses = [f"person{i:02d}@example.org" for i in range(9)]
    tool = {t.name: t for t in task_allow_tools(grants, wallet)}["task_allow"]
    card = tool.approval_extra("a1", {"schedule_id": weekly["id"], "trigger": "every Monday", "action": "send the note",
                                      "send": {"to": addresses, "what": "the note", "max_count": 2}})
    line = next(x for x in card["lines"] if x["label"] == "Send to")
    assert all(a in line["value"] for a in addresses)


async def test_a_merchant_and_an_order_number_are_kept_whole(ctx):
    from assistant.tools.purchase import _confirm_args
    merchant = "Shop " + "B" * 200
    assert merchant in _confirm_args({"merchant": merchant, "items": [], "total": 1})["summary"]
    from test_pay_attempts import pressed, result_of, only_attempt, PAYMENTS
    session, page, ledger, rid = await pressed(ctx)
    order_no = "4711-" + "7" * 95
    await result_of(session, {"order_no": order_no, "charged_total": "24,000 KRW", "items": [{"name": "Blue mug", "quantity": 2}],
                              "evidence": "Thank you. Order 4711 confirmed"})
    assert only_attempt(ledger)["state"] == "placed"
    assert any(p.order_no == order_no for p in PAYMENTS[session].every())


# ---- Revision 2 (coordinator, 2026-12-01): the grant's item rule compares the ITEM LINES whole, never the merchant's name
REVIEW_ITEM = "연금복권720+ 1매"


async def review_in_schedule(session, grants, sid, status, ask, **over):
    """checkout_review in a scheduled run of `sid` with the schedule's standing permissions (the real checkout path)."""
    from test_checkout import call, END, results, run
    from assistant.workers import current_turn
    tok = current_turn.set({"task_id": 3, "turn_id": "t1", "source": f"schedule:{sid}", "unattended": True, "request": "buy two blue mugs"})
    try:
        agen, asked = run(session, [call("checkout_review", {**ORDER, "status": status, **over}), END], [True], ask=ask, grants=grants)
        out = (await results(agen))[0].output
    finally:
        current_turn.reset(tok)
    return out, asked


def lotto_grant(tmp_path, what=LOTTO, max_amount=24000.0):
    store, wallet, schedules, grants, weekly, daily, used = world(tmp_path)
    grants._insert(f"schedule:{weekly['id']}", weekly["id"], "purchase", {}, site=_site("shop.example.com"), what=what,
                   max_amount=max_amount, currency="KRW", monthly_cap=100000.0, card_id="")
    return grants, weekly


async def test_r2_a_merchant_word_does_not_cover_a_different_item(ctx, tmp_path):
    """The reviewer's case (9dc3e703 covered it, main asks): the grant's word is only in the merchant's name, the item is another product."""
    session, _page = await on(ctx, "https://shop.example.com/co")
    grants, weekly = lotto_grant(tmp_path, what="로또6/45", max_amount=24000.0)
    over = dict(merchant="X" * 100 + " 로또6/45", items=[{"name": REVIEW_ITEM, "qty": 5, "unit_price": "4,800"}], total=24000)
    ask = fake_check()
    await review_in_schedule(session, grants, weekly["id"], "draft", ask, **over)
    out, asked = await review_in_schedule(session, grants, weekly["id"], "ready", ask, **over)
    assert len(asked) == 1, out     # a card is asked: no grant covers this order


async def test_r2_the_lotto_grant_covers_its_order_on_the_item_lines_in_both_shapes(ctx, tmp_path):
    """Monday's purchase: the grant's words are in the item lines; the merchant part may be there or not. No card."""
    session, _page = await on(ctx, "https://shop.example.com/co")
    grants, weekly = lotto_grant(tmp_path, what=LOTTO, max_amount=5000.0)
    items = [{"name": LOTTO, "qty": 1, "unit_price": "5,000"}]
    for merchant in ("동행복권", ""):     # the summary shape with a merchant part, and the older one without
        over = dict(merchant=merchant, items=items, total=5000)
        ask = fake_check()
        await review_in_schedule(session, grants, weekly["id"], "draft", ask, **over)
        out, asked = await review_in_schedule(session, grants, weekly["id"], "ready", ask, **over)
        assert asked == [], (merchant, out)


async def test_r2_a_word_in_a_late_item_line_still_covers(ctx, tmp_path):
    session, _page = await on(ctx, "https://shop.example.com/co")
    grants, weekly = lotto_grant(tmp_path, what=LOTTO, max_amount=24000.0)
    items = [{"name": REVIEW_ITEM, "qty": 1, "unit_price": "4,800"}, {"name": LOTTO, "qty": 1, "unit_price": "4,800"},
             {"name": "Blue mug", "qty": 3, "unit_price": "4,800"}]
    over = dict(merchant="Shop", items=items, total=24000)
    ask = fake_check()
    await review_in_schedule(session, grants, weekly["id"], "draft", ask, **over)
    out, asked = await review_in_schedule(session, grants, weekly["id"], "ready", ask, **over)
    assert asked == [], out


async def test_r2_a_500_character_merchant_and_the_right_item_are_covered(ctx, tmp_path):
    """M2 at the checkout path: the long merchant name pushes nothing out of the item check (the 'earlier M2 test' shape)."""
    session, _page = await on(ctx, "https://shop.example.com/co")
    grants, weekly = lotto_grant(tmp_path, what=LOTTO, max_amount=5000.0)
    over = dict(merchant="M" * 500, items=[{"name": LOTTO, "qty": 1, "unit_price": "5,000"}], total=5000)
    ask = fake_check()
    await review_in_schedule(session, grants, weekly["id"], "draft", ask, **over)
    out, asked = await review_in_schedule(session, grants, weekly["id"], "ready", ask, **over)
    assert asked == [], out


# ---- Revision 2 should-fix: the mutants that survived (each one fails if its cut is put back)
async def test_r2_the_privacy_card_line_stays_whole_in_the_precheck_detail():
    """agent/loop.py:1087: the privacy guard's card line is put in front of the describe() text whole."""
    from types import SimpleNamespace
    from assistant.agent.loop import Tool, ToolCall, _precheck
    card, desc = "C" * 700, "D" * 400

    class Gate:
        async def check(self, tool, args):
            return SimpleNamespace(action="ask", message="", card=card, trail=[], connector="", kind="")

    async def describe(args):
        return desc
    tool = Tool(name="send_note", description="", parameters={}, handler=None, requires_approval=True, describe=describe)
    _, pre = await _precheck(ToolCall("c1", "send_note", "{}"), tool, {"x": 1}, Gate())
    assert pre is not None and pre.detail == f"{card}\n{desc}", len(pre.detail)


async def test_r2_the_privacy_card_line_stays_whole_after_an_edit():
    """agent/loop.py:1205: after the owner edits the message, the NEW privacy card line is shown whole in the second card."""
    from types import SimpleNamespace
    from assistant.agent.loop import Tool, ToolCall, _execute_inner
    old_card, new_card, desc = "", "N" * 700, "D" * 300
    calls = []

    class Gate:
        async def check(self, tool, args):
            calls.append(args)
            if len(calls) == 1:
                return SimpleNamespace(action="ask", message="", card=old_card, trail=[], connector="", kind="")
            return SimpleNamespace(action="ask", message="", card=new_card, trail=[], connector="", kind="")

    async def describe(args):
        return desc

    async def handler(args):
        return "sent"
    tool = Tool(name="send_note", description="", parameters={}, handler=handler, requires_approval=True, describe=describe)
    shown = []

    async def approve(req):
        shown.append(req)
        if len(shown) == 1:
            req.edited = True
        return True
    out = await _execute_inner(ToolCall("c1", "send_note", "{}"), {"send_note": tool}, approve, None, Gate())
    assert len(shown) == 2, out
    assert shown[1].detail == f"{new_card}\n{desc}", len(shown[1].detail)


def test_r2_the_approval_log_keeps_detail_and_target_whole():
    from assistant.activity import Activity
    from assistant.store import Store
    act = Activity(Store())
    detail, target = "D" * 1000 + " the address tail", "T" * 500
    act.log_approval("r2-approval", task_id=None, tool="send_note", label="Send", site="mail.example.com", detail=detail, target=target)
    row = act.store._all("SELECT detail, target FROM approval_log WHERE id = ?", ("r2-approval",))[0]
    assert row["detail"] == detail and row["target"] == target


def test_r2_a_long_send_template_and_what_are_stored_whole(tmp_path):
    store, wallet, schedules, grants, weekly, daily, used = world(tmp_path)
    scope = f"schedule:{weekly['id']}"
    what = "send the weekly note " * 60                                   # 1,320 characters
    template = "Hello {name}, " + "your order is ready for pick up at the desk. " * 40     # 1,800 characters
    grants.add_action(scope, "send", what, ["mailto:a@x.org"], max_count=3, template=template, varies="name")
    row = grants._rows("send", [scope])[0]
    assert row["what"] == " ".join(what.split()) and len(row["what"]) > 1000
    assert row["template"] == " ".join(template.split()) and len(row["template"]) > 1500
