"""Card p-lotto-replay-fixes: the units behind the scheduled purchase that ends with no card (the whole run:
test_scheduled_purchase_replay.py).

1. A ready checkout_review names its payment way (payment_method or a wallet card); the wallet's default card is never taken as a
   guess there. An owner-present checkout that names nothing gets the same text and goes on after one more call. confirm_purchase
   keeps the default card, except a payment a task's permission covers whose default card is kept on the phone only.
2. A card number is a whole run of 13-19 digits: a longer run (a receipt or ticket number in groups) is not one.
3. The step judge asks once more when a request gives no verdict; a second failure is no verdict ("unknown", the owner is asked).
   Only a real verdict is remembered.
4. The payment specialist's brief quotes what the schedule's permission covers, in the owner's words."""

from __future__ import annotations

import json

import pytest

from assistant.step_judge import FLAGS, StepJudge
from assistant.tools.purchase import CARD_NUMBER, NO_PAY_WAY, NO_PAY_WAY_CONFIRM, purchase_tools
from assistant.wallet import Wallet
from assistant.workers import current_turn, current_worker

from fixtures.order_harness import KR_ITEMS, KR_NEXT, KR_SAVED, KR_SAVED_TEXT, kr_pay, kr_to_checkout, review
from test_conditional_grants import world
from test_order_flow import ctx, e2e_card, env_for, shop  # noqa: F401  (fixtures)


# ================================================================ 2. card numbers
@pytest.mark.parametrize("text", ["4242 4242 4242 4242", "4242-4242-4242-4242", "4242424242424242", "3782 822463 10005",
                                  "4111111111111111 5000", "카드 4111 1111 1111 1111 5000원",            # digits after it (final review 2)
                                  "4111111111111111 4242424242424242", "4111 1111 1111 1111 4242 4242 4242 4242",   # two in a row
                                  "3782-822463-10005 12",
                                  "5555 5555 5555 4444 ", "card 4242424242424242, exp 12/31", "6011 0000 0000 0000 004",
                                  "4242 4242 4242 4242 123"])
def test_a_card_number_with_spaces_or_dashes_is_found(text):
    assert CARD_NUMBER.search(text), text


@pytest.mark.parametrize("text", ["12345 67890 13579 24680 11223 34455",      # the lottery receipt's shape: 30 digits in groups of 5
                                  "제 1300회 12345 67890 13579 24680 11223 34455 *****", "12345678901234567890",
                                  "010-1234-5678", "2026/11/30 12:05:00", "order 2026-1130-0001"])
def test_a_longer_digit_run_or_a_short_number_is_not_a_card_number(text):
    assert not CARD_NUMBER.search(text), text


# ================================================================ 3. one retry of the step judge
NONE = {f: False for f in FLAGS}
PAY = {**NONE, "spends_money": True}
CTRL = {"url": "https://www.lotto.example.co.kr/main", "tag": "button", "text": "Game 6/45"}


def asking(*answers):
    """An `ask` that gives `answers` in order (an Exception is raised); every request is kept."""
    calls = []

    async def ask(system, user):
        calls.append((system, user))
        got = answers[min(len(calls), len(answers)) - 1]
        if isinstance(got, Exception):
            raise got
        return got
    ask.calls = calls
    return ask


@pytest.mark.parametrize("lost", [None, TimeoutError("timed out"), {"spends_money": "yes"}], ids=["no-answer", "error", "not-booleans"])
async def test_a_lost_answer_is_asked_once_more_and_the_verdict_is_remembered(lost):
    ask = asking(lost, PAY)
    judge = StepJudge(ask)
    got = await judge.web(CTRL)
    assert got is not None and got.kind == "pay"
    assert len(ask.calls) == 2 and ask.calls[0] == ask.calls[1]        # the same request, sent once more
    assert (await judge.web(CTRL)).kind == "pay" and len(ask.calls) == 2   # remembered: no third request


async def test_two_lost_answers_are_no_verdict_and_nothing_is_remembered(caplog):
    ask = asking(None, None, NONE)
    judge = StepJudge(ask)
    with caplog.at_level("WARNING", logger="assistant.step_judge"):
        assert await judge.web(CTRL) is None
    assert len(ask.calls) == 2                                          # one retry is the whole policy: no third request
    assert any("after a second request" in r.getMessage() for r in caplog.records)
    got = await judge.web(CTRL)                                         # not remembered: the next step asks again
    assert got is not None and got.kind == "" and len(ask.calls) == 3



async def test_the_step_judge_asks_once_more_after_a_cut_answer():
    """A cut answer (finish "length") is no verdict, even when it still holds one whole object: the step judge asks once more."""
    from assistant.model_json import ModelJson
    from assistant.providers import Done, TextDelta
    answers = [('{"spends_money": true, "sends": false, "deletes": false, "account_security": false, "signs_up": false, '
                '"applies": false, "opts_out": false}', "length"),
               ('{"spends_money": false, "sends": false, "deletes": false, "account_security": false, "signs_up": false, '
                '"applies": false, "opts_out": false}', "stop")]
    seen = []

    async def stream(provider, req, **_k):
        text, finish = answers[min(len(seen), len(answers) - 1)]
        seen.append(1)
        yield TextDelta(text)
        yield Done(finish)
    got = await StepJudge(ModelJson(stream, lambda: ("p", "m")).ask).web(CTRL)
    assert got is not None and got.spends_money is False and len(seen) == 2


# ---- the retry stays inside one request's time (model_json.TIMEOUT): a hang never becomes two
async def test_a_hanging_judge_is_asked_once_and_ends_within_one_requests_time(monkeypatch):
    import asyncio
    import time as _time
    from assistant import model_json
    monkeypatch.setattr(model_json, "TIMEOUT", 0.3)
    calls = []

    async def hang(system, user):
        calls.append(1)
        await asyncio.sleep(3600)
    t0 = _time.monotonic()
    assert await asyncio.wait_for(StepJudge(hang).web(CTRL), 3) is None   # (bounded here: before the fix it hung)
    assert len(calls) == 1 and _time.monotonic() - t0 < 0.6       # no second request: the first used the whole time


async def test_a_slow_failure_leaves_the_retry_only_the_time_that_is_left(monkeypatch):
    import asyncio
    import time as _time
    from assistant import model_json
    monkeypatch.setattr(model_json, "TIMEOUT", 0.4)
    calls = []

    async def slow_then_hang(system, user):
        calls.append(1)
        await asyncio.sleep(0.25 if len(calls) == 1 else 3600)
        return None
    t0 = _time.monotonic()
    assert await asyncio.wait_for(StepJudge(slow_then_hang).web(CTRL), 3) is None
    assert len(calls) == 2 and _time.monotonic() - t0 < 0.7        # retried, but cut at the one request's time


async def test_a_judge_that_hangs_inside_a_clicks_deadline_ends_as_unknown_not_as_a_cut_step(monkeypatch):
    """The step deadline (browser.STEP_SECONDS) is longer than one judge request's time (model_json.TIMEOUT): a judgment made inside a
    click's handler ends with no verdict (the owner's card), never with the step cut for time."""
    from assistant import model_json
    from assistant.tools import browser
    assert model_json.TIMEOUT < browser.STEP_SECONDS


# ================================================================ 1. the payment way is named, never guessed
async def test_an_owner_present_checkout_that_names_no_payment_way_is_told_to_name_it(ctx, shop):  # noqa: F811
    """A chat checkout whose ready review names neither a card nor a payment way: today it would take the default card; now nothing
    is approved and the model is told to name it. Naming the card then asks the owner on the card as before."""
    head = [*kr_to_checkout("after"), KR_SAVED, KR_NEXT, ("browser_read", {})]
    nameless = review("블루 머그 화이트 x2", 24000, "KRW", "www.mugshop.example", ship_to=KR_SAVED_TEXT, items=KR_ITEMS)
    env = await env_for(ctx, signed_in="kim")
    e2e_card(env.wallet)
    run = await env.run([*head, nameless])
    assert run.cards == [] and NO_PAY_WAY in run.result("checkout_review").output   # nothing approved, no card guessed
    accounts = dict(shop.accounts)
    shop.reset()                      # the shop keeps the account's cart: start the second order from an empty one
    shop.accounts.update(accounts)
    env2 = await env_for(ctx, signed_in="kim")
    e2e_card(env2.wallet)
    run2 = await env2.run([*head, nameless, *kr_pay("after", ship_to=KR_SAVED_TEXT)[1:]])   # told, it names the card: one card
    assert run2.card_tools() == ["checkout_review"], [(r.name, r.output[-300:]) for r in run2.results][-5:]
    assert run2.cards[0].extra["card"]["label"] == "생활비 카드"


def _covered(tmp_path, *, phone_only: bool):
    store, wallet, schedules, grants, _ = world(tmp_path)
    s = schedules.create("Weekly ticket", "buy the weekly ticket", cron="0 12 * * 1", created_by="agent")
    grants.add_purchase(s["id"], "kelo-lotto-replay.co.kr", "weekly ticket", 5000, "KRW", max_count=20)
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc)
    card = {"label": "생활비 카드", "exp_month": now.month, "exp_year": now.year + 3, "holder": "HONG GILDONG", "auto_pay": False,
            "last4": "4242", "brand": "visa"}
    card.update({"e2e": {"blob": "QUJDREVGR0hJSktMTU5PUA==", "alg": "AES-256-GCM", "key_id": "k1"}} if phone_only else
                {"number": "4242424242424242", "cvc": "123", "auto_pay": True})
    wallet.add_card(card)
    tools = {t.name: t for t in purchase_tools(None, wallet, grants=grants)}
    return tools["confirm_purchase"], s


@pytest.mark.parametrize("phone_only", [True, False])
def test_confirm_purchase_covered_by_a_permission_names_its_way_only_when_the_guess_is_a_phone_only_card(tmp_path, phone_only):
    confirm, s = _covered(tmp_path, phone_only=phone_only)
    args = {"summary": "weekly ticket x1", "amount": 5000, "currency": "KRW", "site": "el.kelo-lotto-replay.co.kr"}
    a, b = current_turn.set({"task_id": 11, "turn_id": "t11", "source": f"schedule:{s['id']}", "unattended": True}), current_worker.set("")
    try:
        said = confirm.validate(args)
        assert said == (NO_PAY_WAY_CONFIRM if phone_only else None)
        assert confirm.validate({**args, "pay_with": "the site's balance"}) is None     # a named way is never refused
    finally:
        current_turn.reset(a)
        current_worker.reset(b)
    # a chat purchase (nothing covers it): the default card stays the documented choice, shown on the card
    a = current_turn.set({"task_id": 12, "turn_id": "t12", "source": "chat", "unattended": False})
    try:
        assert confirm.validate(args) is None
    finally:
        current_turn.reset(a)


# ================================================================ 4. the brief quotes the permission
def test_the_permission_is_quoted_for_the_specialist_in_the_owners_words(tmp_path):
    store, wallet, schedules, grants, _ = world(tmp_path)
    s = schedules.create("주간 로또 구매", "로또 구매", cron="0 12 * * 1", created_by="agent")
    grants.add_purchase(s["id"], "kelo-lotto-replay.co.kr", "로또6/45 자동 5게임", 5000, "KRW", max_count=20)
    a, b = current_turn.set({"task_id": 3, "turn_id": "t3", "source": "worker", "parent_source": f"schedule:{s['id']}",
                             "unattended": True}), current_worker.set("wabc123")
    try:
        said = grants.purchase_cover("el.kelo-lotto-replay.co.kr")
        assert "covers only: '로또6/45 자동 5게임' on kelo-lotto-replay.co.kr" in said and "never translated" in said
        assert grants.purchase_cover("www.othershop.example.com") == ""
    finally:
        current_turn.reset(a)
        current_worker.reset(b)
    assert json.dumps(said, ensure_ascii=False)
