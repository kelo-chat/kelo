"""p-pay-direct-click Revision 1: one approval = one answer. The attempt row records the confirmation the pay press opened being answered, once
(AttemptJournal.answer is atomic), and a database made before the two columns gets them when the store opens (a schema-shaped copy, never real data)."""
import asyncio
import sqlite3

from assistant import pay_terms
from assistant.store import Store


def attempt(ledger):
    approval = {"id": "pa_1", "terms_id": "tm_1", "merchant_origin": "https://shop.example"}
    aid = ledger.attempts.reserve(approval, "task:w1", "7")
    ledger.attempts.pressed(aid)
    return aid


def test_the_first_answer_wins_and_the_second_is_refused():
    ledger = pay_terms.PayLedger(Store())
    aid = attempt(ledger)
    assert ledger.attempts.answer(aid, "#layer > input", 1) is True
    assert ledger.attempts.answer(aid, "#other", 1) is False
    row = ledger.attempts.get(aid)
    assert row["confirmed_at"] and row["confirm_control"] == "#layer > input"      # the first control is the one kept


async def test_two_answers_at_once_give_exactly_one_true():
    ledger = pay_terms.PayLedger(Store())
    aid = attempt(ledger)

    async def one(i):
        await asyncio.sleep(0)
        return ledger.attempts.answer(aid, f"#c{i}", 1)
    got = await asyncio.gather(*(one(i) for i in range(8)))
    assert got.count(True) == 1 and got.count(False) == 7


def test_only_a_pressed_attempt_can_be_answered():
    ledger = pay_terms.PayLedger(Store())
    approval = {"id": "pa_2", "terms_id": "tm_2", "merchant_origin": "https://shop.example"}
    aid = ledger.attempts.reserve(approval, "task:w1", "7")                     # reserved, not pressed
    assert ledger.attempts.answer(aid, "#x", 1) is False
    ledger.attempts.pressed(aid)
    ledger.attempts.settle(aid, "placed", "the shop's confirmation")             # the result is recorded: nothing is answered after it
    assert ledger.attempts.answer(aid, "#x", 1) is False


def test_a_database_made_before_the_two_columns_gets_them(tmp_path):
    path = tmp_path / "old.db"
    db = sqlite3.connect(path)
    db.execute("CREATE TABLE pay_attempts (id TEXT PRIMARY KEY, approval_id TEXT NOT NULL, terms_id TEXT NOT NULL, owner TEXT NOT NULL, "
               "task TEXT NOT NULL DEFAULT '', merchant_origin TEXT NOT NULL, state TEXT NOT NULL, pressed_at REAL, evidence TEXT NOT NULL DEFAULT '', "
               "receipt_digest TEXT NOT NULL DEFAULT '', receipt_text TEXT NOT NULL DEFAULT '', check_jobs TEXT NOT NULL DEFAULT '[]', "
               "created_at REAL NOT NULL, updated_at REAL NOT NULL)")
    db.execute("INSERT INTO pay_attempts(id, approval_id, terms_id, owner, merchant_origin, state, created_at, updated_at) "
               "VALUES('pt_old', 'pa_old', 'tm_old', 'task:w0', 'https://shop.example', 'pressed', 1.0, 1.0)")
    db.commit()
    db.close()
    store = Store(str(path))
    cols = {r[1] for r in store._db.execute("PRAGMA table_info(pay_attempts)")}
    assert {"confirmed_at", "confirm_control"} <= cols
    row = pay_terms.PayLedger(store).attempts.get("pt_old")
    assert row["state"] == "pressed" and row["confirmed_at"] is None and row["confirm_control"] == ""    # the old row is kept as it was
    assert pay_terms.PayLedger(store).attempts.answer("pt_old", "#x", 1) is True


def test_a_long_control_path_is_recorded_whole():
    # the answered control is the evidence of what was pressed: kept whole, never cut to a made-up length
    ledger = pay_terms.PayLedger(Store())
    aid = attempt(ledger)
    long_path = "#layer " + " > ".join(f"div:nth-child({i})" for i in range(1, 80)) + " > button"
    assert len(long_path) > 1000
    assert ledger.attempts.answer(aid, long_path, 1) is True
    assert ledger.attempts.get(aid)["confirm_control"] == long_path
