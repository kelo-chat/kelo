"""The second reading of the amount (assistant/amount_reading.py) for confirm_purchase, the older payment path (owner decision item 27,
card p-second-amount-reading-confirm). confirm_purchase gets only the amount the model states and its press is a plain click with no
check of the page's total, so every payment it would cover with no card (a task's permission: task_grant; the owner's auto-pay rule:
auto_rule) is read again from the tab's page first. Disagreement or no total: the owner is asked on the payment card, which shows both
amounts.

Kelo's real tools in a real Chromium on the made-up ticket shop of test_purchase_path_gaps.py (no total element; it charges 15,000);
the model, the order check and the second reading are scripted. No real model, no real payment."""

from __future__ import annotations

from fixtures.order_harness import reads
from test_purchase_path_gaps import DUE, HOST, OPEN, charges, ctx, make_env, run, sched_turn, shop_server  # noqa: F401
from test_wallet import auto_card


def buy(amount, quantity=3):
    return ("confirm_purchase", {"summary": f"Ticket shop: weekly ticket x{quantity}", "amount": amount, "currency": "KRW", "site": HOST,
                                 "items": [{"name": "weekly ticket", "quantity": quantity, "price": "5,000"}]})


def readings(ask) -> list[str]:
    from assistant import order_check
    return [user for system, user in ask.asked if not system.startswith(order_check.SYSTEM)]


async def by_permission(c, tmp_path, ask, amount, *, cap=DUE):
    """A scheduled run whose task may buy the weekly ticket up to `cap` (task_grant)."""
    env, s, _, _ = await make_env(c, tmp_path, cap=cap, ask=ask)
    return await run(env, [*OPEN, buy(amount)], turn=sched_turn(s))


async def by_auto_pay(c, tmp_path, ask, amount):
    """A chat whose wallet card has auto-pay on, on a site paid at before (auto_rule)."""
    env, s, _, _ = await make_env(c, tmp_path, cap=1, ask=ask)                      # the schedule's permission does not cover it here
    card = auto_card(env.wallet)
    env.wallet.mark_site(HOST)
    chat = {"task_id": 31, "turn_id": "t31", "source": "chat", "unattended": False, "request": "buy the weekly ticket"}
    name, args = buy(amount)
    return await run(env, [*OPEN, (name, {**args, "card": card["label"]})], turn=chat)


# ================================================================ a task's permission (task_grant)
async def test_task_grant_agreeing_readings_need_no_card(ctx, tmp_path):
    c, _ = ctx
    ask = reads(DUE)
    cards, results = await by_permission(c, tmp_path, ask, DUE)
    assert cards == [] and "APPROVED by the standing permission" in dict(results)["confirm_purchase"], results
    (user,) = readings(ask)
    lines = user.split("The page's text (data):")[0]
    assert "weekly ticket" in lines and "5,000" not in lines and "15000" not in lines and "15,000" not in lines


async def test_task_grant_a_misreading_asks_with_both_amounts(ctx, tmp_path):
    c, shop = ctx
    cards, results = await by_permission(c, tmp_path, reads(DUE), 5000, cap=5000)
    assert [n for n, _ in cards] == ["confirm_purchase"]
    assert "5,000" in cards[0][1] and "15,000" in cards[0][1] and "second reading" in cards[0][1]
    said = dict(results)["confirm_purchase"]
    assert "did NOT approve" in said and "[amount_reading]" in said and await charges(shop) == []


async def test_task_grant_an_unreadable_second_reading_asks(ctx, tmp_path):
    c, _ = ctx
    cards, results = await by_permission(c, tmp_path, reads(None), DUE)
    assert [n for n, _ in cards] == ["confirm_purchase"] and "no total" in cards[0][1]


# ================================================================ the owner's auto-pay rule (auto_rule)
async def test_auto_rule_agreeing_readings_need_no_card(ctx, tmp_path):
    c, _ = ctx
    ask = reads(DUE)
    cards, results = await by_auto_pay(c, tmp_path, ask, DUE)
    assert cards == [] and "APPROVED automatically by the user's auto-pay rules" in dict(results)["confirm_purchase"], results
    assert len(readings(ask)) == 1


async def test_auto_rule_a_misreading_asks_with_both_amounts(ctx, tmp_path):
    c, _ = ctx
    cards, results = await by_auto_pay(c, tmp_path, reads(DUE), 5000)
    assert [n for n, _ in cards] == ["confirm_purchase"]
    assert "5,000" in cards[0][1] and "15,000" in cards[0][1]
    assert "did NOT approve" in dict(results)["confirm_purchase"]


async def test_auto_rule_an_unreadable_second_reading_asks(ctx, tmp_path):
    c, _ = ctx
    cards, _ = await by_auto_pay(c, tmp_path, reads(None), DUE)
    assert [n for n, _ in cards] == ["confirm_purchase"] and "no total" in cards[0][1]


# ================================================================ the card's total, and a payment that asks anyway
async def test_the_card_total_shows_both_amounts(ctx, tmp_path):
    """What the apps draw: approval_extra's amount_text (the card's total) and reason, read while the card is up."""
    from assistant.agent import current_approval, run_agent, ui_sink
    from assistant.tools.browser import browser_owner
    from assistant.workers import current_turn
    from test_purchase_path_gaps import scripted
    c, _ = ctx
    env, s, _, _ = await make_env(c, tmp_path, cap=5000, ask=reads(DUE))
    extras = []

    async def approve(req):
        current_approval.set((req.id, "ap1"))
        extras.append(env.by_name[req.name].approval_extra("ap1", req.arguments))
        return False

    async def sink(item):
        pass
    t1, t2 = current_turn.set(sched_turn(s)), browser_owner.set("chat")
    ui_sink.set(sink)
    try:
        async for _ in run_agent("p", "m", [{"role": "user", "content": "buy it"}], env.tools, approve=approve, max_steps=10,
                                 stream_fn=scripted([*OPEN, buy(5000)])):
            pass
    finally:
        current_turn.reset(t1)
        browser_owner.reset(t2)
    text = extras[0]["payment"]["amount_text"]
    assert "5,000" in text and "15,000" in text and extras[0]["reason"] == "amount_reading", extras


async def test_a_confirm_purchase_that_asks_anyway_gets_no_second_reading(ctx, tmp_path):
    c, _ = ctx
    ask = reads(DUE)
    cards, _ = await by_permission(c, tmp_path, ask, DUE, cap=1000)                # over the cap: the card asks anyway
    assert [n for n, _ in cards] == ["confirm_purchase"] and readings(ask) == []
