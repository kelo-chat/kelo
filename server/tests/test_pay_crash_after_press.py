"""A crash after the pay press (card p-pay-crash-after-press). The journal row of a press the Kelo server never saw the end of is `pressed`;
a restart used to leave it so for ever: untold, blocking, and purchase_result refused for it. Now a pressed row of a job the restart cut is
told to the owner ONCE (the press_unconfirmed line), turns unknown (the existing later checks look for the order) and is never pressed
again. No browser in this file (T7 is in test_pay_attempts.py, T9-T12 in test_scheduled_purchase_replay.py); no model, no real site."""

from __future__ import annotations

import sqlite3
import time

import httpx

from assistant import server as server_mod
from assistant.pay_terms import FIRST_CHECK_SECONDS, AttemptJournal, PayLedger, terms_from_args
from assistant.providers import Done, TextDelta
from assistant.server import create_app
from assistant.store import Store

from test_server import AUTH, Running, settings

ORDER = {"merchant": "Example Shop", "items": [{"name": "Blue mug", "qty": 2, "unit_price": "12,000"}], "total": 24000,
         "currency": "KRW", "delivery": "standard", "cancellation": "free until shipped"}
HOST = "shop.example.com"
TAB = "task:wjob1"


async def quiet(provider, request, **kw):
    for ev in (TextDelta("NO_REPLY"), Done("stop")):
        yield ev


def app_on(path, **kw):
    return create_app(settings(db_path=str(path), scheduler=False, worker_resume_on_start=False, task_resume_on_start=False, **kw),
                      stream_fn=quiet)


def make_row(app, state="pressed", tab=TAB, task="7", answers=0, job="running"):
    """An approved order of `tab` whose press is in `state`, written before the (next) start; a job row for the tab in status `job`
    ("" = none). Returns the attempt id."""
    ledger: PayLedger = app.state.order_checks.ledger
    store = app.state.store
    terms, _ = terms_from_args(ORDER, f"https://{HOST}")
    tid = ledger.add_terms(tab, task, terms, "ready", ledger.clock())
    pid = ledger.add_approval(terms, tid, tab, task, "card", None, False, ledger.clock() + 1200)
    aid = ledger.attempts.reserve(ledger.approval(pid), tab, task)
    if state != "reserved":
        ledger.attempts.pressed(aid)
    if answers:
        assert ledger.attempts.answer(aid, "OK", 2)
    if state in ("unknown", "placed", "not_placed"):
        ledger.attempts.settle(aid, state, "seen")
    store._run("UPDATE pay_attempts SET created_at = ? WHERE id = ?", (time.time() - 60, aid))   # made before the next start
    wid = tab.split(":", 1)[1]
    if job and tab.startswith("task:") and not store._all("SELECT 1 FROM workers WHERE id = ?", (wid,)):
        now = time.time() - 60
        store._run("INSERT INTO workers(id, kind, title, task, url, files, status, parent_task_id, parent_source, tab, created_at, updated_at, "
                   "max_steps, deadline_at, minutes, token_cap, auto_resume) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                   (wid, "checkout", "Pay at the shop", "buy", f"https://{HOST}/", "[]", job, None, "chat", tab, now, now, 100, 0, 0, 0,
                    1 if job == "interrupted" else 0))
    return aid


async def start(path, *, keep=None):
    """One start of the Kelo server on `path` (create_app + the lifespan), then what it holds: (notices, ledger, store)."""
    app = app_on(path)
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        notes = (await c.get("/api/notifications")).json()["items"]
        ledger = app.state.order_checks.ledger
        rows = {r["id"]: ledger.attempts.get(r["id"]) for r in ledger.store._all("SELECT id FROM pay_attempts")}
    return [n for n in notes if n["type"] == "purchase_unchecked"], rows, notes


def expected_line() -> str:
    from types import SimpleNamespace
    from assistant import i18n
    from assistant.turn_engine import press_unconfirmed
    with i18n.owner_language():
        return press_unconfirmed(SimpleNamespace(amount_text="24,000 KRW", host=HOST))


async def test_t1_a_crash_after_the_press_is_told_once_and_the_row_turns_unknown(tmp_path):
    """T1. Seeded: approval + attempt reserved -> pressed, the job running (the restart cuts it). One start: exactly one purchase_unchecked
    notice with the press_unconfirmed line (amount from the journal, host from the shop), urgent, for the task; the row is unknown, told,
    with one first check."""
    seed = app_on(tmp_path / "a.db")
    aid = make_row(seed)
    told, rows, _ = await start(tmp_path / "a.db")
    assert len(told) == 1, told
    n = told[0]
    assert n["title"] == f"Check the order at {HOST}" and n["urgent"] and n["task_id"] == 7, n
    assert n["body"] == expected_line() and "24,000 KRW" in n["body"] and HOST in n["body"], n["body"]
    row = rows[aid]
    assert row["state"] == "unknown" and row["told_at"] is not None, row
    assert [j["kind"] for j in row["check_jobs"]] == ["first"], row["check_jobs"]


async def test_t2_two_more_restarts_tell_nothing_again(tmp_path):
    """T2. The second and third start on the same database: still one notice, the check jobs not doubled."""
    seed = app_on(tmp_path / "a.db")
    aid = make_row(seed)
    await start(tmp_path / "a.db")
    for _ in range(2):
        told, rows, _ = await start(tmp_path / "a.db")
        assert len(told) == 1, told
        assert [j["kind"] for j in rows[aid]["check_jobs"]] == ["first"] and rows[aid]["state"] == "unknown"


async def test_t3_a_crash_between_the_notice_and_the_row_gives_back_the_same_notice(tmp_path, monkeypatch):
    """T3. The first start dies after the notice (the settle raises once): the row is still pressed and untold. The next start tells it
    again with the same once_key: one notification row in all; then the row is unknown."""
    seed = app_on(tmp_path / "a.db")
    aid = make_row(seed)
    real, hit = AttemptJournal.settle, []

    def boom(self, *a, **k):
        if not hit:
            hit.append(1)
            raise RuntimeError("the process died here")
        return real(self, *a, **k)
    monkeypatch.setattr(AttemptJournal, "settle", boom)
    told, rows, _ = await start(tmp_path / "a.db")
    assert hit and len(told) == 1 and rows[aid]["state"] == "pressed", (told, rows[aid]["state"])
    told, rows, _ = await start(tmp_path / "a.db")
    assert len(told) == 1 and rows[aid]["state"] == "unknown" and rows[aid]["told_at"] is not None, (told, rows[aid])


async def test_t4_a_reserved_row_keeps_todays_behaviour_unknown_with_later_checks_and_no_notice(tmp_path):
    """T4 (guard). A press cut DURING the press (reserved): unknown with the stopped-during-the-press evidence, one first check, no notice."""
    seed = app_on(tmp_path / "a.db")
    aid = make_row(seed, "reserved")
    told, rows, _ = await start(tmp_path / "a.db")
    assert told == [], told
    assert rows[aid]["state"] == "unknown" and "stopped during the press" in rows[aid]["evidence"], rows[aid]
    assert [j["kind"] for j in rows[aid]["check_jobs"]] == ["first"]


async def test_t5_closed_rows_are_not_told_and_do_not_change(tmp_path):
    """T5 (guard). placed and not_placed rows at a start: no notice, state unchanged, never marked told."""
    seed = app_on(tmp_path / "a.db")
    a, b = make_row(seed, "placed", tab="task:wp1"), make_row(seed, "not_placed", tab="task:wp2")
    told, rows, _ = await start(tmp_path / "a.db")
    assert told == [], told
    assert (rows[a]["state"], rows[b]["state"]) == ("placed", "not_placed") and rows[a].get("told_at") is None and rows[b].get("told_at") is None


async def test_t8_a_restart_while_the_confirmation_was_answered_is_told_the_same_way(tmp_path):
    """T8. The press's confirmation was answered (answer_count 1, confirmed_at set), then the crash: the same one notice and line."""
    seed = app_on(tmp_path / "a.db")
    aid = make_row(seed, answers=1)
    told, rows, _ = await start(tmp_path / "a.db")
    assert len(told) == 1 and told[0]["body"] == expected_line(), told
    assert rows[aid]["state"] == "unknown" and rows[aid]["confirmed_at"] is not None and rows[aid]["answer_count"] == 1


async def test_t14_a_pressed_row_of_a_job_the_restart_did_not_cut_is_not_told(tmp_path):
    """Decision 2(c). Only the rows of jobs CUT at that start are told. A pressed row whose job ended (done) is left as it is: no notice."""
    seed = app_on(tmp_path / "a.db")
    aid = make_row(seed, job="done")
    told, rows, _ = await start(tmp_path / "a.db")
    assert told == [] and rows[aid]["state"] == "pressed" and rows[aid].get("told_at") is None, (told, rows[aid])


async def test_an_interrupted_job_that_goes_on_by_itself_counts_as_cut(tmp_path):
    """Decision 2(c). A job a graceful stop marked interrupted (auto_resume) is cut by the restart as running ones are."""
    seed = app_on(tmp_path / "a.db")
    aid = make_row(seed, job="interrupted")
    told, rows, _ = await start(tmp_path / "a.db")
    assert len(told) == 1 and rows[aid]["state"] == "unknown", (told, rows[aid])


# ------------------------------------------------------------------------------------------------ T13: the migration
OLD_ATTEMPTS = """CREATE TABLE pay_attempts (
    id TEXT PRIMARY KEY, approval_id TEXT NOT NULL, terms_id TEXT NOT NULL, owner TEXT NOT NULL, task TEXT NOT NULL DEFAULT '',
    merchant_origin TEXT NOT NULL, state TEXT NOT NULL, pressed_at REAL, evidence TEXT NOT NULL DEFAULT '',
    receipt_digest TEXT NOT NULL DEFAULT '', receipt_text TEXT NOT NULL DEFAULT '', check_jobs TEXT NOT NULL DEFAULT '[]',
    created_at REAL NOT NULL, updated_at REAL NOT NULL, confirmed_at REAL, confirm_control TEXT NOT NULL DEFAULT '', answer_count INTEGER NOT NULL DEFAULT 0)"""


def old_database(path) -> None:
    """A database as main left it: pay_attempts without told_at, a job table, pressed rows of a running job, an ended job and no job."""
    from assistant import workers
    db = sqlite3.connect(str(path))
    db.executescript(workers.SCHEMA)
    db.execute(OLD_ATTEMPTS)
    now = time.time()
    for wid, status in (("wcut", "running"), ("wdone", "done")):
        db.execute("INSERT INTO workers(id, kind, title, task, status, tab, created_at, updated_at, max_steps, deadline_at, minutes, token_cap, "
                   "auto_resume) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)", (wid, "checkout", "t", "t", status, f"task:{wid}", now, now, 1, 0, 0, 0, 0))
    for aid, owner, state in (("pt_cut", "task:wcut", "pressed"), ("pt_done", "task:wdone", "pressed"), ("pt_none", "chat:x", "pressed"),
                              ("pt_placed", "task:wdone", "placed")):
        db.execute("INSERT INTO pay_attempts(id, approval_id, terms_id, owner, task, merchant_origin, state, created_at, updated_at) "
                   "VALUES(?,?,?,?,?,?,?,?,?)", (aid, "pa", "tm", owner, "1", f"https://{HOST}", state, now - 100, now - 100))
    db.commit()
    db.close()


def test_t13_the_migration_adds_told_at_and_marks_what_a_task_end_already_told(tmp_path):
    """T13 / decision 2(c). A database made with main's pay_attempts opens; told_at exists; pressed rows of jobs NOT cut at that start (ended
    job, no job) are marked told silently; the pressed row of the running (cut) job stays untold so the start tells it; a placed row is not
    touched."""
    old_database(tmp_path / "old.db")
    store = Store(str(tmp_path / "old.db"))
    told = {r["id"]: r["told_at"] for r in store._all("SELECT id, told_at FROM pay_attempts")}
    assert told["pt_cut"] is None, told
    assert told["pt_done"] is not None and told["pt_none"] is not None, told
    assert told["pt_placed"] is None, told
    again = Store(str(tmp_path / "old.db"))   # the second open changes nothing
    assert {r["id"]: r["told_at"] for r in again._all("SELECT id, told_at FROM pay_attempts")} == told


async def test_t13b_the_migrated_database_tells_only_the_cut_job_at_its_first_start(tmp_path):
    """T13 on the whole server: start on the old database: ONE notice (the running job's row), not the others."""
    old_database(tmp_path / "old.db")
    told, rows, _ = await start(tmp_path / "old.db")
    assert len(told) == 1 and rows["pt_cut"]["state"] == "unknown", told
    assert rows["pt_done"]["state"] == "pressed" and rows["pt_none"]["state"] == "pressed", rows
    assert server_mod is not None and FIRST_CHECK_SECONDS > 0


async def test_a_pressed_row_already_told_is_not_told_again_by_a_restart(tmp_path):
    """A pressed row of a job the restart cuts whose end-of-task notice already told it (told_at set): the start stays quiet and leaves it."""
    seed = app_on(tmp_path / "a.db")
    aid = make_row(seed)
    seed.state.order_checks.ledger.attempts.mark_told(aid)
    told, rows, _ = await start(tmp_path / "a.db")
    assert told == [] and rows[aid]["state"] == "pressed", (told, rows[aid])


def test_only_a_pressed_untold_row_of_a_cut_tab_is_told_by_the_journal(tmp_path):
    """AttemptJournal.cut_pressed alone: reserved, unknown, placed and not_placed rows are never told or changed; a pressed row of another tab neither."""
    seed = app_on(tmp_path / "a.db")
    ids = {st: make_row(seed, st, tab=f"task:w{st}") for st in ("reserved", "unknown", "placed", "not_placed", "pressed")}
    other = make_row(seed, "pressed", tab="task:wother")
    told = []
    journal = seed.state.order_checks.ledger.attempts
    assert journal.cut_pressed(time.time() + 5, [f"task:w{st}" for st in ids], told.append) == 1
    assert [r["id"] for r in told] == [ids["pressed"]], told
    for st in ("reserved", "unknown", "placed", "not_placed"):
        assert journal.get(ids[st])["state"] == st and journal.get(ids[st])["told_at"] is None, st
    assert journal.get(other)["state"] == "pressed" and journal.get(other)["told_at"] is None


# ------------------------------------------------------------------------------------------------ P4: which occurrence "run now" joins
def occurrence_rows(app, attempt_state, *, job_status="failed"):
    """A schedule with a first run (failed) whose checkout job's tab has an attempt in `attempt_state`; returns (schedule id, first run id)."""
    ctx, store = app.state.appctx, app.state.store
    s = ctx.schedules.create("weekly buy", "buy it", cron="0 12 * * 1", created_by="agent")
    now = time.time() - 600
    tid = int(store._run("INSERT INTO tasks(title, status, result, started_at) VALUES ('run', 'done', 'ok', ?)", (now,)).lastrowid)
    first = ctx.schedules.add_run(s["id"], "failed", task_id=tid)
    make_row(app, attempt_state, tab="task:wold", job=job_status)
    store._run("UPDATE workers SET parent_task_id = ?, parent_source = ? WHERE id = 'wold'", (tid, f"schedule:{s['id']}"))
    return s["id"], first


def test_p4_run_now_joins_the_latest_occurrence_only_while_it_has_an_open_attempt(tmp_path):
    for state, joins in (("reserved", True), ("pressed", True), ("unknown", True), ("placed", False), ("not_placed", False)):
        app = app_on(tmp_path / f"{state}.db")
        sid, first = occurrence_rows(app, state)
        assert app.state.appctx.scheduler.manual_try_of(sid) == (first if joins else None), state


def test_p4_run_now_with_no_run_or_no_attempt_is_its_own_purchase(tmp_path):
    app = app_on(tmp_path / "a.db")
    s = app.state.appctx.schedules.create("weekly buy", "buy it", cron="0 12 * * 1", created_by="agent")
    assert app.state.appctx.scheduler.manual_try_of(s["id"]) is None
    app.state.appctx.schedules.add_run(s["id"], "failed")
    assert app.state.appctx.scheduler.manual_try_of(s["id"]) is None


# ------------------------------------------------------------------------------------------------ the two "placed" layers, each alone
from assistant.workers import current_turn   # noqa: E402


def grants_with(app, rows):
    """The app's schedule grants with a purchase permission on shop.example.com for 'mug' (24,000 KRW), seeing `rows` as the attempts of the
    running occurrence; returns (grants, schedule id)."""
    ctx = app.state.appctx
    s = ctx.schedules.create("weekly buy", "buy it", cron="0 12 * * 1", created_by="agent")
    ctx.schedule_grants.add_purchase(s["id"], "shop.example.com", "mug", 24000, "KRW", max_count=20, monthly_cap=240000)
    ctx.schedule_grants.occurrence_attempts = lambda: rows
    return ctx.schedule_grants, s["id"]


def row(state, **kw):
    return {"state": state, "owner": "task:wold", "site": HOST, "amount_text": "24,000 KRW", "when": "now", **kw}


def test_layer_occurrence_blocks_alone_a_placed_attempt_is_never_covered_and_an_unsettled_one_asks(tmp_path):
    """purchase_check (the grant's cover), with no help from any other layer: placed -> task_again (the run already bought); open -> the
    unsettled card (task_unsettled); not_placed or none -> covered with no card."""
    app = app_on(tmp_path / "a.db")
    for rows, reason in (([row("placed")], "task_again"), ([row("unknown", looked_at=1.0)], "task_unsettled"), ([row("pressed")], "task_unsettled"),
                         ([row("not_placed")], ""), ([], "")):
        grants, sid = grants_with(app, rows)
        got = grants.purchase_check(HOST, 24000, "KRW", "a mug", schedule_id=sid)
        assert got.reason == reason and (got.grant is None) == bool(reason), (rows, got)


def test_layer_ordered_purchase_alone_a_placed_attempt_is_not_an_ordered_click_an_open_one_is(tmp_path):
    """ordered_purchase (is a pay click this run's ordered purchase?), alone: a placed attempt of the occurrence says no (the order is in);
    an open or not_placed one says yes (the job must start to settle it; nothing was ordered)."""
    app = app_on(tmp_path / "a.db")
    for rows, expect in (([row("placed")], False), ([row("pressed")], True), ([row("unknown", looked_at=1.0)], True), ([row("not_placed")], True), ([], True)):
        grants, sid = grants_with(app, rows)
        tok = current_turn.set({"task_id": 77, "source": f"schedule:{sid}", "unattended": True})
        try:
            assert grants.ordered_purchase(HOST) is expect, rows
        finally:
            current_turn.reset(tok)


def test_the_brief_and_the_refusal_name_an_earlier_unlooked_attempt_only(tmp_path):
    """(a) The cover line a retry's brief carries names the open attempt (site, amount, when) only while no purchase_result looked at it; a
    recorded outcome (looked_at) or a placed / not_placed one adds nothing. The refusal helper (occurrence_unlooked) agrees."""
    app = app_on(tmp_path / "a.db")
    for rows, named in (([row("pressed")], True), ([row("unknown")], True), ([row("unknown", looked_at=1.0)], False),
                        ([row("placed")], False), ([row("not_placed")], False), ([], False)):
        grants, sid = grants_with(app, rows)
        tok = current_turn.set({"task_id": 77, "source": f"schedule:{sid}", "unattended": True})
        try:
            cover = grants.purchase_cover(HOST)
        finally:
            current_turn.reset(tok)
        assert ("An earlier attempt of this same scheduled run" in cover) is named, (rows, cover)
        assert (grants.occurrence_unlooked("task:wnew") is not None) is named, rows
        if named:
            assert HOST in cover and "24,000 KRW" in cover and "purchase_result" in cover


def test_the_owner_card_for_an_unsettled_try_says_what_is_true_in_every_language():
    """(a) The card's line for an earlier try nobody could settle is its own text (not "This run already made the purchase allowed for it")
    and is translated in every locale."""
    import json
    from pathlib import Path
    from assistant import wallet
    english = wallet.REASONS["task_unsettled"]
    assert "could not tell" in english and english != wallet.REASONS["task_again"]
    folder = Path(wallet.__file__).parent / "locales"
    files = sorted(folder.glob("*.json"))
    assert len(files) == 19
    for f in files:
        assert json.loads(f.read_text(encoding="utf-8")).get(english), f.name
