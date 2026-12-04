"""Unit tests of the Revision 1 pieces of p-pay-direct-click (no browser, no model): the order judge's parsing and cache key, the one
answer per approval in the ledger (double answer, two holders of one attempt), the migration of a pay_attempts table of the older shape
(built from the schema here, never from the owner's database), and the owner's notice choice at the end of a reply."""
from __future__ import annotations

import sqlite3

from assistant.pay_terms import AttemptJournal
from assistant.tools.confirm_step import ANSWER_LIMIT
from assistant.step_judge import StepJudge, parse_order
from assistant.store import Store


# ---- the order judge: parsing and the cache key
def test_the_order_answer_is_one_of_three_and_its_reason_is_flattened():
    assert parse_order({"answer": "this_order", "reason": "the approved\n  total"}) == ("this_order", "the approved total")
    assert parse_order({"answer": "result", "reason": ""}) == ("result", "")
    for raw in (None, [], {}, {"answer": "pay"}, {"answer": True}, {"answer": "This_Order"}):
        assert parse_order(raw) is None


ORDER = {"items": [{"name": "lotto", "qty": 5}], "total_minor": 500000, "currency": "KRW"}
INFO = {"url": "https://shop.example.com/pay?x=1", "tag": "input", "type": "button", "text": "OK"}


async def test_the_order_question_is_cached_per_control_question_and_order():
    asked = []

    async def ask(system, user):
        asked.append(user)
        return {"answer": "this_order", "reason": "same order"}
    judge = StepJudge(ask)
    first = await judge.order_step(INFO, ORDER, "total 5,000 KRW, confirm?")
    again = await judge.order_step(INFO, ORDER, "total 5,000 KRW, confirm?")
    assert first == again == ("this_order", "same order") and len(asked) == 1
    await judge.order_step(INFO, {**ORDER, "total_minor": 600000}, "total 5,000 KRW, confirm?")
    assert len(asked) == 2   # the approved order is part of the key
    await judge.order_step(INFO, ORDER, "total 6,000 KRW, confirm?")
    assert len(asked) == 3   # the page part is part of the key
    await judge.order_step(dict(INFO, text="Other"), ORDER, "total 6,000 KRW, confirm?")
    assert len(asked) == 4   # the control's own name is part of the key


async def test_an_empty_page_part_is_never_judged():
    asked = []

    async def ask(system, user):
        asked.append(user)
        return {"answer": "this_order", "reason": "x"}
    assert await StepJudge(ask).order_step(INFO, ORDER, "   ") is None and asked == []


# ---- the ledger: one answer per approval
def _journal(store=None, now=10.0):
    store = store or Store(":memory:")
    return store, AttemptJournal(store, lambda: now)


APPROVAL = {"id": "pa_1", "terms_id": "ot_1", "merchant_origin": "https://shop.example.com"}


def test_one_approval_takes_answers_up_to_the_owners_number_and_no_more():
    """Owner decision item 37: two confirmations of the same order may be answered under one approval; the ledger refuses the third."""
    _, j = _journal()
    aid = j.reserve(APPROVAL, "task:w1", "1")
    assert j.answer(aid, "x", ANSWER_LIMIT) is False      # not pressed yet: nothing to answer
    j.pressed(aid)
    assert ANSWER_LIMIT == 2
    assert j.answer(aid, "first", ANSWER_LIMIT) is True
    assert j.answer(aid, "second", ANSWER_LIMIT) is True
    assert j.answer(aid, "third", ANSWER_LIMIT) is False  # the ledger's count is the stop, not the caller
    got = j.get(aid)
    assert got["confirm_control"] == "second" and got["confirmed_at"] is not None and got["answer_count"] == 2


def test_two_holders_of_one_attempt_cannot_both_answer():
    store, j = _journal()
    aid = j.reserve(APPROVAL, "task:w1", "1")
    j.pressed(aid)
    other = AttemptJournal(store, lambda: 11.0)   # a second holder on the same database
    results = [j.answer(aid, "carry", ANSWER_LIMIT), other.answer(aid, "ref", ANSWER_LIMIT), j.answer(aid, "dialog", ANSWER_LIMIT)]
    assert results == [True, True, False]   # two answers in all, whichever holder makes them
    assert j.get(aid)["answer_count"] == 2


# ---- the migration of an older pay_attempts table (built from the schema)
def test_a_database_of_the_older_shape_gets_the_answer_columns_and_keeps_its_rows(tmp_path):
    path = str(tmp_path / "older.db")
    s1 = Store(path)
    _, j = _journal(s1)
    aid = j.reserve(APPROVAL, "task:w2", "1")
    j.pressed(aid)
    s1._run("ALTER TABLE pay_attempts DROP COLUMN confirmed_at")          # the older shape: the two columns are missing
    s1._run("ALTER TABLE pay_attempts DROP COLUMN confirm_control")
    s1._run("ALTER TABLE pay_attempts DROP COLUMN answer_count")
    cols = [r[1] for r in sqlite3.connect(path).execute("PRAGMA table_info(pay_attempts)")]
    assert "confirmed_at" not in cols and "confirm_control" not in cols and "answer_count" not in cols

    s2 = Store(path)   # the server starts again: the migration runs
    cols = [r[1] for r in sqlite3.connect(path).execute("PRAGMA table_info(pay_attempts)")]
    assert {"confirmed_at", "confirm_control", "answer_count"} <= set(cols)
    _, j2 = _journal(s2, now=12.0)
    row = j2.get(aid)
    assert row["state"] == "pressed" and row["confirmed_at"] is None and row["confirm_control"] == ""
    assert j2.answer(aid, "carry", ANSWER_LIMIT) is True and j2.get(aid)["answer_count"] == 1
    assert j2.answer(aid, "ref", ANSWER_LIMIT) is True and j2.answer(aid, "again", ANSWER_LIMIT) is False


# ---- the owner's notice choice at the end of a task (turn_engine.payment_notice, payment_notices): each card notice maps to its text
def _paid(**k):
    from types import SimpleNamespace
    base = dict(asked_again=False, answered_more=False, unconfirmed=False, warned=False, amount_text="5,000 KRW", host="shop.example.org",
                pressed=True, task_id=7, state="open", later=False, summary="", pop_up="", pop_up_verdict="")   # the ApprovedPayment fields
    base.update(k)
    return SimpleNamespace(**base)


class _PaymentRows:
    """The two reads turn_engine makes of the payment ledger, over plain rows (the same rules as payment_pins.PaymentLedger)."""

    def __init__(self, rows):
        self.rows = rows

    def unchecked(self, task_id):
        return [p for p in self.rows if p.pressed and p.state != "closed" and not p.warned and not p.later and p.task_id == task_id]

    def of_task(self, task_id):
        return [p for p in self.rows if p.pressed and p.task_id == task_id]


def test_each_payment_notice_maps_to_its_text():
    from assistant import turn_engine
    third = turn_engine.payment_notice(_paid(asked_again=True))
    assert "asked to confirm a third time" in third and "Nothing more was pressed" in third and "check the order on the site" in third
    unconfirmed = turn_engine.payment_notice(_paid(unconfirmed=True))
    assert "could not confirm that the order went through" in unconfirmed and "Check the order on the site" in unconfirmed and "not pressed" not in unconfirmed
    assert "did not check the order" in turn_engine.payment_notice(_paid())
    assert turn_engine.payment_notice(_paid(asked_again=True, unconfirmed=True)) == third   # the third confirmation is the owner's first fact
    second = turn_engine.payment_notice(_paid(answered_more=True, state="closed"))   # a second answer: told even when the receipt matched
    assert "second confirmation of the same order" in second and "Check the order on the site" in second
    assert turn_engine.payment_notice(_paid(answered_more=True, asked_again=True)) == third


def test_a_third_confirmation_is_told_even_when_a_later_check_has_begun_and_a_warned_one_is_not_again():
    from assistant import turn_engine
    open_ = _paid()
    later = _paid(asked_again=True, later=True, state="unknown")
    checked = _paid(state="closed")
    warned = _paid(asked_again=True, warned=True)
    assert turn_engine.payment_notices(_PaymentRows([open_, later, checked, warned]), 7) == [open_, later]
    assert turn_engine.payment_notices(_PaymentRows([checked]), 7) == []
    answered = _paid(answered_more=True, state="closed")   # a second answer under the approval is told even though its receipt matched
    assert turn_engine.payment_notices(_PaymentRows([checked, answered]), 7) == [answered]


# ---- R3-5: a payment whose receipt was checked (state closed) is never told as unconfirmed
def test_R3_5_payment_notices_does_not_tell_unconfirmed_once_the_payment_is_closed():
    from assistant import turn_engine
    closed = _paid(unconfirmed=True, state="closed")
    open_ = _paid(unconfirmed=True, state="open", later=True)   # no evidence: still told (the layer of the press was left open)
    assert turn_engine.payment_notices(_PaymentRows([closed]), 7) == []
    assert turn_engine.payment_notices(_PaymentRows([open_]), 7) == [open_]
