"""purchase_result judges the receipt's items with the existing JSON judge (receipt_judge.py), not by word equality: the same order written
two ways is not an alarm (the 2026-11-30 false alarm), a real difference says what differs in the owner's language, a judge with no answer
never turns a correct purchase into an alarm nor hides a real mismatch (the amount is decided by code alone). Neutral fake shop."""

import json

from assistant import i18n
from assistant.agent import ToolResult, run_agent
from assistant.payment_pins import PaymentLedger
from assistant.tools.browser import browser_tools
from assistant.tools.purchase import RESULT_CHECKED, purchase_tools
from assistant.workers import current_turn

from test_purchase import shop
from test_purchase_result import GOOD, ITEMS, PAY2, END, result_call
from test_server import scripted

SAME = {"lines": [{"line": 0, "same": True, "what": "", "receipt_line": 0, "reason": "the same order written two ways"}]}
NOT_SAME = {"lines": [{"line": 0, "same": False, "what": "item", "receipt_line": 0, "reason": "a lamp is not a mug"}]}
LOTTERY = [{"name": "로또6/45 자동 5게임", "quantity": 1}]
LOTTERY_RECEIPT = [{"name": "복권 로또 645 제 1253회", "options": "A~E 자동 5게임", "quantity": 1}]
LOTTERY_PAY = [__import__("assistant.providers", fromlist=["ToolCall"]).ToolCall(
    "c2", "confirm_purchase", json.dumps({**__import__("test_purchase").ORDER, "items": LOTTERY})), __import__("assistant.providers", fromlist=["Done"]).Done("tool_calls")]


class Judge:
    """The owner's main model for one-shot JSON requests: answers what it is told to, records what it was asked."""

    def __init__(self, answer):
        self.answer, self.asked = answer, []

    async def __call__(self, system, user):
        self.asked.append((system, user))
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


async def paid(ask, task_id=7):
    session, page = shop()
    ledger, mismatch, unchecked = PaymentLedger(), [], []
    current_turn.set({"task_id": task_id})
    tools = [*browser_tools(session, approve_actions=True),
             *purchase_tools(session, ledger=ledger, notify=lambda *a: mismatch.append(a), notify_unchecked=lambda *a: unchecked.append(a), ask=ask)]
    await session.page()
    session.use_purchase_action = lambda: False
    return ledger, tools, mismatch, unchecked


async def drive(tools, script):
    async def approve(req):
        return True
    return [ev async for ev in run_agent("p", "m", [{"role": "user", "content": "buy"}], tools, approve=approve,
                                         stream_fn=scripted(*script)) if isinstance(ev, ToolResult)]


async def test_the_same_order_written_two_ways_is_checked_by_the_judge_and_is_no_alarm():
    """The 11-30 shape: the approved lines and the receipt's words differ ("로또6/45" against "로또 645") but it is the same order."""
    judge = Judge(SAME)
    ledger, tools, mismatch, unchecked = await paid(judge)
    res = await drive(tools, [LOTTERY_PAY, result_call({**GOOD, "items": LOTTERY_RECEIPT}), END])
    assert RESULT_CHECKED in res[-1].output and mismatch == [] and unchecked == []
    assert len(judge.asked) == 1 and ledger.every()[0].state == "closed"


async def test_a_receipt_the_word_check_already_matches_makes_no_model_call():
    judge = Judge(SAME)
    _, tools, mismatch, _ = await paid(judge)
    res = await drive(tools, [PAY2, result_call(GOOD), END])
    assert RESULT_CHECKED in res[-1].output and judge.asked == [] and mismatch == []


async def test_a_real_item_difference_says_what_differs_in_the_owners_language():
    judge = Judge(NOT_SAME)
    ledger, tools, mismatch, unchecked = await paid(judge)
    tok = i18n.use("ko")
    try:
        res = await drive(tools, [PAY2, result_call({**GOOD, "items": [{"name": "Red lamp", "quantity": 2}]}), END])
    finally:
        i18n.reset(tok)
    assert "does NOT match" in res[-1].output and "Red lamp" in res[-1].output and "Blue mug" in res[-1].output
    assert len(mismatch) == 1 and unchecked == []
    title, body = mismatch[0][0], mismatch[0][1]
    assert "대신" not in title and "승인" in title                                 # not the "charged X instead of X" sentence
    assert "Blue mug" in body and "Red lamp" in body and "24,000" in body and "A-1" in body
    assert ledger.every()[0].state == "closed"


async def test_a_higher_total_is_a_mismatch_whatever_the_judge_says():
    judge = Judge(SAME)
    _, tools, mismatch, _ = await paid(judge)
    res = await drive(tools, [PAY2, result_call({**GOOD, "charged_total": "48,000원", "items": [{"name": "Red lamp", "quantity": 2}]}), END])
    assert "does NOT match" in res[-1].output and len(mismatch) == 1
    assert "48,000" in mismatch[0][0] and "24,000" in mismatch[0][0]              # the old title with both amounts: it is true here


async def test_a_judge_with_no_answer_is_no_alarm_for_a_correct_total_and_never_hides_a_higher_one():
    for answer in (None, RuntimeError("down"), {"lines": []}, {"nonsense": 1}):
        judge = Judge(answer)
        ledger, tools, mismatch, unchecked = await paid(judge)
        res = await drive(tools, [PAY2, result_call({**GOOD, "items": [{"name": "Red lamp", "quantity": 2}]}), END])
        out = res[-1].output
        assert "could not be compared" in out and "does NOT match" not in out and mismatch == [], (answer, out)
        assert len(unchecked) == 1 and ledger.every()[0].state == "closed"
        _, tools2, mismatch2, unchecked2 = await paid(Judge(answer))
        res2 = await drive(tools2, [PAY2, result_call({**GOOD, "charged_total": "48,000원", "items": [{"name": "Red lamp", "quantity": 2}]}), END])
        assert "does NOT match" in res2[-1].output and len(mismatch2) == 1 and unchecked2 == []


async def test_without_a_judge_an_item_the_word_check_cannot_match_is_unchecked_not_a_mismatch():
    ledger, tools, mismatch, unchecked = await paid(None)
    res = await drive(tools, [PAY2, result_call({**GOOD, "items": [{"name": "Red lamp", "quantity": 2}]}), END])
    assert "could not be compared" in res[-1].output and mismatch == [] and len(unchecked) == 1


def test_the_judge_prompt_and_the_new_texts_name_no_site_or_product():
    from assistant import receipt_judge
    text = receipt_judge.SYSTEM.lower()
    assert not any(w in text for w in ("lotto", "lottery", "ticketshop", "mug", "로또", "coupang", "amazon"))
