"""What a restart of this server would cut or start into (update_work.py): the list an update shows and asks about."""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from assistant import workers
from assistant.pay_terms import PayLedger
from assistant.store import Store
from assistant.update_work import UpdateWork

NOW = 1_800_000_000.0
MIN = 60.0


class Fixed:
    def __init__(self):
        self.t = NOW

    def __call__(self):
        return self.t


def turn(source, title, task_id, *, worker_id=None, waiting=0, done=False):
    return SimpleNamespace(source=source, title=title, task_id=task_id, worker_id=worker_id, waiting=waiting, done=done)


def make(store, *, turns=(), approvals=None, open_ids=None, schedules=(), busy=(), attempts=None, started=None, clock=None):
    clock = clock or Fixed()
    attempts = attempts or PayLedger(store, clock).attempts
    return UpdateWork(
        store, turns=lambda: list(turns), approvals=lambda: dict(approvals or {}),
        approval_open=lambda aid: aid in (open_ids if open_ids is not None else set(approvals or {})),
        schedules=lambda: list(schedules), schedule_running=lambda sid: sid in busy, attempts=attempts,
        task_started=lambda tid: (started or {}).get(tid, NOW - 5 * MIN), clock=clock, since=NOW - 3600,
    ), attempts


@pytest.fixture
def store():
    s = Store(":memory:")
    s._db.executescript(workers.SCHEMA)
    return s


def add_worker(store, wid, title, status, **extra):
    row = {"id": wid, "kind": "browser", "title": title, "task": "t", "status": status, "tab": "task:" + wid, "created_at": NOW - 60,
           "updated_at": NOW - 60, "deadline_at": NOW + 3600, "minutes": 60, "max_steps": 200, "token_cap": 1000,
           "wake_at": 0, "auto_resume": 0, "wait_on": "", **extra}
    cols = ", ".join(row)
    store._run(f"INSERT INTO workers({cols}) VALUES({', '.join('?' for _ in row)})", tuple(row.values()))


def test_a_running_automatic_run_is_work_and_a_jobs_step_is_listed_as_its_job(store):
    turns = [turn("schedule:3", "Weekly purchase", 1), turn("chat", "Hi", 2), turn("api", "Hi again", 3),
             turn("background", "Digest", 4), turn("background", "Step", 5, worker_id="w1"),
             turn("chat", "Finished", 6, done=True), turn("chat", "Asks", 7, waiting=1)]
    work, _ = make(store, turns=turns)
    got = [(i.kind, i.state, i.ref) for i in work.items()]
    assert ("schedule", "running", "task:1") in got
    assert ("chat", "running", "task:2") in got and ("chat", "running", "task:3") in got
    assert ("background", "running", "task:4") in got
    assert ("chat", "waiting_owner", "task:7") in got
    assert not any(r == "task:5" for _, _, r in got)     # a job's step: the job is listed by its own rule
    assert not any(r == "task:6" for _, _, r in got)     # done
    sched = next(i for i in work.items() if i.ref == "task:1")
    assert sched.name == "Weekly purchase" and sched.at == NOW - 5 * MIN


def test_a_job_is_work_only_while_it_runs(store):
    add_worker(store, "w1", "Buy tickets", "running")
    add_worker(store, "w2", "Asks", "needs_input")
    add_worker(store, "w3", "Blocked", "blocked", wake_at=0)
    add_worker(store, "w4", "Done", "done")
    add_worker(store, "w5", "Failed", "failed")
    add_worker(store, "w6", "Cut", "interrupted", auto_resume=0)
    work, _ = make(store, approvals={"a1": {"approval_id": "a1", "worker_id": "w1", "title": "Buy tickets", "asked_at": NOW - 60}},
                   open_ids={"a1"})
    jobs = [i for i in work.items() if i.kind == "job"]
    assert [(i.ref, i.state) for i in jobs] == [("job:w1", "waiting_owner")]
    add_worker(store, "w7", "Other", "running")
    work, _ = make(store)
    assert sorted((i.ref, i.state) for i in work.items() if i.kind == "job") == [("job:w1", "running"), ("job:w7", "running")]


def test_an_open_approval_is_work_and_never_shows_its_detail_or_code(store):
    approvals = {
        "a1": {"approval_id": "a1", "label": "Enter code", "site": "example.com", "title": "Sign in", "asked_at": NOW - 60,
               "detail": "Enter this code? 123456", "login_code": {"code": "123456"}, "arguments": {"to": "bob"}},
        "a2": {"approval_id": "a2", "label": "Old", "site": "x.example", "title": "", "asked_at": NOW - 60},
    }
    work, _ = make(store, approvals=approvals, open_ids={"a1"})
    apps = [i for i in work.items() if i.kind == "approval"]
    assert [(i.ref, i.name, i.of, i.state) for i in apps] == [("approval:a1", "Enter code · example.com", "Sign in", "waiting_owner")]
    text = json.dumps(work.public())
    assert "123456" not in text and "bob" not in text and "Enter this code" not in text


def test_a_press_in_flight_is_work_but_an_unknown_outcome_is_not(store):
    clock = Fixed()
    ledger = PayLedger(store, clock)
    approval = {"id": "ap1", "terms_id": "t1", "merchant_origin": "https://shop.example.com/x"}
    reserved = ledger.attempts.reserve(approval, "owner", "task")          # in flight: the journal holds it
    work, _ = make(store, attempts=ledger.attempts, clock=clock)
    assert [(i.kind, i.name, i.ref) for i in work.items() if i.kind == "payment"] == [("payment", "shop.example.com", f"payment:{reserved}")]
    ledger.attempts.inflight.clear()
    store._run("INSERT INTO pay_attempts(id, approval_id, terms_id, owner, task, merchant_origin, state, pressed_at, created_at, updated_at, "
               "check_jobs) VALUES('pa_new','ap1','t1','owner','task','https://new.example/','pressed',?,?,?,'[]')",
               (NOW + 1, NOW, NOW))
    store._run("INSERT INTO pay_attempts(id, approval_id, terms_id, owner, task, merchant_origin, state, pressed_at, created_at, updated_at, "
               "check_jobs) VALUES('pa_old','ap1','t1','owner','task','https://old.example/','pressed',?,?,?,'[]')",
               (NOW - 7200, NOW - 7200, NOW - 7200))
    store._run("INSERT INTO pay_attempts(id, approval_id, terms_id, owner, task, merchant_origin, state, pressed_at, created_at, updated_at, "
               "check_jobs) VALUES('pa_unk','ap1','t1','owner','task','https://unk.example/','unknown',?,?,?,?)",
               (NOW - 60, NOW - 60, NOW - 60, json.dumps([{"id": "cj1", "kind": "first", "at": NOW + 3 * 3600, "done": False}])))
    work, _ = make(store, attempts=ledger.attempts, clock=clock)
    refs = {i.ref for i in work.items() if i.kind == "payment"}
    assert "payment:pa_new" in refs
    assert "payment:pa_old" not in refs          # pressed before this process: nobody can settle it, a restart changes nothing
    assert "payment:pa_unk" not in refs          # unknown: its check is kept and runs later; no check is due in the window


def test_work_that_starts_by_itself_counts_only_inside_the_window(store):
    clock = Fixed()
    scheds = [
        {"id": 1, "name": "Due soon", "enabled": 1, "paused": 0, "next_run_ts": NOW + 5 * MIN, "retry_at": None},
        {"id": 2, "name": "Due later", "enabled": 1, "paused": 0, "next_run_ts": NOW + 20 * MIN, "retry_at": None},
        {"id": 3, "name": "Passed", "enabled": 1, "paused": 0, "next_run_ts": NOW - MIN, "retry_at": None},
        {"id": 4, "name": "Disabled", "enabled": 0, "paused": 0, "next_run_ts": NOW + MIN, "retry_at": None},
        {"id": 5, "name": "Paused", "enabled": 1, "paused": 1, "next_run_ts": NOW + MIN, "retry_at": None},
        {"id": 6, "name": "Running", "enabled": 1, "paused": 0, "next_run_ts": NOW + MIN, "retry_at": None},
        {"id": 7, "name": "Retry", "enabled": 1, "paused": 0, "next_run_ts": NOW + 2 * 3600, "retry_at": NOW + 5 * MIN},
    ]
    add_worker(store, "wb", "Blocked later", "blocked", wake_at=NOW + 5 * MIN)
    add_worker(store, "wi", "Cut, goes on", "interrupted", auto_resume=1, wait_on=json.dumps({"kind": "cut", "until": NOW + 5 * MIN}))
    ledger = PayLedger(store, clock)
    approval = {"id": "ap1", "terms_id": "t1", "merchant_origin": "https://shop.example/"}
    aid = ledger.attempts.reserve(approval, "owner", "task")
    ledger.attempts.pressed(aid)
    store._run("UPDATE pay_attempts SET state='unknown', check_jobs=? WHERE id=?",
               (json.dumps([{"id": "cj", "kind": "first", "at": NOW + 5 * MIN, "done": False}]), aid))
    work, _ = make(store, schedules=scheds, busy={6}, attempts=ledger.attempts, clock=clock)

    assert not [i for i in work.items(0) if i.state == "starts"]          # window 0: nothing that starts by itself

    starts = {i.name or i.ref: i for i in work.items(600) if i.state == "starts"}
    assert {"Due soon", "Passed", "Retry"} <= set(starts)
    assert "Due later" not in starts and "Disabled" not in starts and "Paused" not in starts and "Running" not in starts
    assert starts["Due soon"].at == NOW + 5 * MIN and starts["Due soon"].kind == "schedule"
    assert starts["Due soon"].ref == "schedule:1"
    assert {"job:wb", "job:wi"} <= {i.ref for i in work.items(600) if i.kind == "job"}
    assert f"payment:{aid}" in {i.ref for i in work.items(600)}


def test_nothing_running_gives_an_empty_list(store):
    work, _ = make(store)
    assert work.public(600) == {"items": [], "within": 600}


# --- the route (server wiring: test_server.py helpers) ---

from test_server import AUTH, BODY, Running, danger_tool, scripted, settings  # noqa: E402
import httpx  # noqa: E402
from assistant.providers import Done, TextDelta, ToolCall  # noqa: E402
from assistant.server import create_app  # noqa: E402


async def test_the_work_route_is_owner_only_and_is_not_app_use():
    app = create_app(settings(), tools=[], stream_fn=scripted())
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url) as c:
        assert (await c.get("/api/server-update/work")).status_code == 401
        r = await c.get("/api/server-update/work", headers=AUTH)
        assert r.status_code == 200 and r.json() == {"items": [], "within": 0}
        assert app.state.server_updates.last_use() == 0.0          # a work check is not the owner using the app
        assert (await c.get("/api/server-update/work?within=-1", headers=AUTH)).status_code == 422
        assert (await c.get("/api/profile", headers=AUTH)).status_code == 200
        assert app.state.server_updates.last_use() > 0.0


async def test_a_running_job_shows_on_the_work_route():
    app = create_app(settings(), tools=[], stream_fn=scripted())
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url) as c:
        now = __import__("time").time()
        app.state.store._run(
            "INSERT INTO workers(id, kind, title, task, status, tab, created_at, updated_at, deadline_at, minutes, max_steps, token_cap) "
            "VALUES('wr1', 'browser', 'Buy tickets', 'Buy', 'running', 'task:wr1', ?, ?, ?, 60, 200, 1000000)", (now, now, now + 3600))
        items = (await c.get("/api/server-update/work", headers=AUTH)).json()["items"]
        assert {"kind": "job", "name": "Buy tickets", "state": "running"} == {k: items[0][k] for k in ("kind", "name", "state")}
        assert items[0]["ref"] == "job:wr1"


async def test_an_approval_waiting_in_a_chat_reply_shows_on_the_work_route():
    ran = []
    fn = scripted([ToolCall("c1", "send", '{"to":"bob"}'), Done("tool_calls")], [TextDelta("ok"), Done("stop")])
    app = create_app(settings(), tools=[danger_tool(ran)], stream_fn=fn)
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url) as c:
        async with c.stream("POST", "/api/chat", json=BODY, headers=AUTH) as r:
            async for line in r.aiter_lines():
                if not line.startswith("data: "):
                    continue
                ev = json.loads(line[6:])
                if ev["type"] == "approval_request":
                    work = (await c.get("/api/server-update/work", headers=AUTH)).json()["items"]
                    kinds = sorted((i["kind"], i["state"]) for i in work)
                    assert kinds == [("approval", "waiting_owner"), ("chat", "waiting_owner")]
                    assert '"to": "bob"' not in json.dumps(work) and '{"to":"bob"}' not in json.dumps(work)
                    if ev.get("label"):
                        assert next(i for i in work if i["kind"] == "approval")["name"].startswith(ev["label"])
                    await c.post(f"/api/approvals/{ev['approval_id']}", json={"approve": False}, headers=AUTH)
        assert ran == []
