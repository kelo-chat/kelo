"""p-schedule-resume-old-job: a new run of a schedule starts its own job; resume only within the same run (or its automatic try again).
The 2026-11-30 runs resumed last week's failed job three times because the model chose to. In code now: a scheduled run's `resume` /
`worker_message` of a job of an earlier run is refused with a code-built text that says to start this run's own job; the owner's own chat
request to continue a job works as before; the handoff text no longer tells every later turn to "use resume"."""

import asyncio
import json
import time

import httpx

from assistant.schedules import Scheduler, Schedules
from assistant.server import create_app
from assistant.store import Store
from assistant.workers import RESUME_OTHER_RUN, current_turn

from test_agent_profile import app_settings
from test_server import AUTH, Running
from test_workers import Brain, call


def seed_run(ctx, sid, *, task_title="the earlier run", try_of=None):
    """An earlier run of the schedule: its task and its schedule_runs row. Returns (run id, task id)."""
    now = time.time() - 7 * 86400
    tid = int(ctx.store._run("INSERT INTO tasks(title, status, result, started_at) VALUES (?, 'done', 'ok', ?)", (task_title, now)).lastrowid)
    rid = int(ctx.store._run("INSERT INTO schedule_runs(schedule_id, started_at, finished_at, status, result, task_id) VALUES (?,?,?,?,?,?)",
                             (sid, now, now + 60, "failed", "", tid)).lastrowid)
    if try_of:
        ctx.store._run("UPDATE schedule_runs SET try_of = ? WHERE id = ?", (try_of, rid))
    return rid, tid


def seed_job(ctx, sid, wid, status, parent_task):
    now = time.time() - 7 * 86400
    ctx.store._run("INSERT INTO workers(id, kind, title, task, url, files, status, parent_task_id, parent_source, parent_cond, "
                   "parent_self_started, tab, created_at, updated_at, max_steps, deadline_at, minutes, token_cap) "
                   "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                   (wid, "checkout", "Pay at the shop", "an older purchase", "https://shop.example.com/", "[]", status, parent_task,
                    f"schedule:{sid}", "", 0, f"task:{wid}", now, now, 100, 0, 0, 0))


def tool_of(app, name):
    return next(t for t in app.state.tools if t.name == name)


def app_for(tmp_path):
    brain = Brain(worker=lambda req, n: call("report", {"status": "done", "summary": "ok"}, cid="c-end"))
    return create_app(app_settings(tmp_path), tools=[], stream_fn=brain, with_worker_tools=True)


def as_run(source, run_id, task_id):
    current_turn.set({"source": source, "schedule_run": run_id, "task_id": task_id, "unattended": source.startswith("schedule:")})


async def test_a_later_scheduled_run_cannot_resume_an_earlier_runs_job(tmp_path):
    app = app_for(tmp_path)
    async with Running(app), httpx.AsyncClient(base_url="http://x", headers=AUTH):
        ctx = app.state.appctx
        s = ctx.schedules.create("Weekly buy", "buy it", cron="0 12 * * 1", created_by="agent")
        for status in ("done", "failed"):
            r1, t1 = seed_run(ctx, s["id"])
            wid = f"w0ld-{status}"
            seed_job(ctx, s["id"], wid, status, t1)
            r2 = ctx.schedules.add_run(s["id"], "running")
            as_run(f"schedule:{s['id']}", r2, 99_000 + len(status))
            out = await tool_of(app, "resume").handler({"worker_id": wid})
            assert out.startswith(RESUME_OTHER_RUN.split("{")[0]) and wid in out and "delegate" in out, out
            assert ctx.workers._row(wid)["status"] == status                       # untouched: it did not go on


async def test_the_automatic_try_again_of_a_run_may_resume_that_runs_failed_job(tmp_path):
    app = app_for(tmp_path)
    async with Running(app), httpx.AsyncClient(base_url="http://x", headers=AUTH):
        ctx = app.state.appctx
        s = ctx.schedules.create("Weekly buy", "buy it", cron="0 12 * * 1", created_by="agent")
        r1, t1 = seed_run(ctx, s["id"])
        seed_job(ctx, s["id"], "w0ld-try", "failed", t1)
        r2 = ctx.schedules.add_run(s["id"], "running", try_of=r1)                   # the automatic try of that run
        as_run(f"schedule:{s['id']}", r2, 99_100)
        out = await tool_of(app, "resume").handler({"worker_id": "w0ld-try"})
        assert "goes on" in out, out


async def test_the_owners_chat_may_resume_an_old_job_as_before(tmp_path):
    app = app_for(tmp_path)
    async with Running(app), httpx.AsyncClient(base_url="http://x", headers=AUTH):
        ctx = app.state.appctx
        s = ctx.schedules.create("Weekly buy", "buy it", cron="0 12 * * 1", created_by="agent")
        r1, t1 = seed_run(ctx, s["id"])
        seed_job(ctx, s["id"], "w0ld-chat", "done", t1)
        as_run("chat", None, 99_200)
        out = await tool_of(app, "resume").handler({"worker_id": "w0ld-chat"})
        assert "goes on" in out, out


async def test_worker_message_that_would_resume_an_old_job_is_refused_the_same_way_and_a_same_run_job_is_not(tmp_path):
    app = app_for(tmp_path)
    async with Running(app), httpx.AsyncClient(base_url="http://x", headers=AUTH):
        ctx = app.state.appctx
        s = ctx.schedules.create("Weekly buy", "buy it", cron="0 12 * * 1", created_by="agent")
        r1, t1 = seed_run(ctx, s["id"])
        seed_job(ctx, s["id"], "w0ld-msg", "stopped", t1)
        r2 = ctx.schedules.add_run(s["id"], "running")
        as_run(f"schedule:{s['id']}", r2, 99_300)
        out = await tool_of(app, "worker_message").handler({"id": "w0ld-msg", "text": "go on"})
        assert out.startswith(RESUME_OTHER_RUN.split("{")[0]), out
        assert ctx.workers._row("w0ld-msg")["status"] == "stopped"
        seed_job(ctx, s["id"], "w-same", "stopped", 99_300)                           # started by THIS run (its parent task is this turn's task)
        out = await tool_of(app, "worker_message").handler({"id": "w-same", "text": "go on"})
        assert out.startswith("The job was not running"), out


def test_the_handoff_says_a_finished_job_is_over_and_an_open_one_takes_more_work():
    from assistant.store import Store as S
    from assistant.workers import Limits, WorkerHost, Workers
    ws = Workers(S(), WorkerHost(start_turn=lambda *a: None, cancel_turn=lambda t: None, handoff=None, emit=None, tools=lambda: []), Limits())
    row = {"id": "wx", "title": "job", "kind": "general", "parent_source": "chat"}
    over = ws._handoff_text(row, {"status": "done", "summary": "bought", "details": ""}, {})
    open_ = ws._handoff_text(row, {"status": "needs_input", "summary": "asks", "details": ""}, {"kind": "user"})
    assert "This job is over" in over and "use resume or worker_message" not in over and "starts its own job" in over
    assert "still open" in open_ and "worker_message" in open_
    for text in (over, open_):
        assert not any(w in text.lower() for w in ("lotto", "lottery", "shop", "ticket", "schedule 3"))


def test_a_regular_run_has_no_occurrence_and_its_automatic_tries_share_one(tmp_path):
    store = Store()
    sch = Schedules(store)
    s = sch.create("Weekly buy", "buy it", cron="0 12 * * 1", created_by="agent")
    started = []

    async def run_fn(sched):
        started.append(sched)
        return {"task_id": None, "status": "failed", "error": "x"}
    sc = Scheduler(sch, run_fn)

    async def go():
        sc.start_run(sch.get(s["id"]))
        await sc.running[s["id"]]
        sc.start_run(sch.get(s["id"]), retry_kind="failed")
        await sc.running[s["id"]]
        sc.start_run(sch.get(s["id"]), retry_kind="blocked")
        await sc.running[s["id"]]
    asyncio.run(go())
    rows = store._all("SELECT id, try_of FROM schedule_runs WHERE schedule_id = ? ORDER BY id", (s["id"],))
    assert rows[0]["try_of"] is None and rows[1]["try_of"] == rows[0]["id"] and rows[2]["try_of"] == rows[0]["id"]
    assert sch.occurrence(rows[2]["id"]) == rows[0]["id"] and sch.occurrence(rows[0]["id"]) == rows[0]["id"]
