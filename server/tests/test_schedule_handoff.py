"""A scheduled run that hands its work to a background job (card p-schedule-handoff-report): the run waits for the job and takes its
outcome (no closing request while the job works, the history row follows the job: working, waiting for the owner, over; a restart keeps
the waiting row); the job a schedule starts gets the schedule's own instructions in its brief and in its hand-off; the delegate text and
the schedule note ask for every instruction the job needs. Fake model, fake clock, no real model calls."""

import asyncio
import json

import httpx

from assistant import server
from assistant.scheduled_runs import CLOSE_SYSTEM
from assistant.server import create_app
from assistant.schedules import Schedules
from test_server import AUTH, Running, follow
from test_job_reports import host_with
from test_watching import make, settings
from test_workers import Brain, call, one_worker, say, until

TASK = "Order the weekly item."
PROMPT = "Order the weekly item. Afterwards write the order number into notes/orders.md and tell me the number."


def closing(req):
    return req.messages[0].get("content") == CLOSE_SYSTEM


def handing_on(task):
    """A scheduled run's working phase that hands the work on and reports that it started; a closing request that would claim the
    work could not be confirmed (it must never be asked)."""
    def chat(req, n):
        if closing(req):
            return say('{"outcome": "tell", "text": "I could not confirm it; please check yourself."}')
        if req.messages[-1].get("role") == "tool":
            return say("Started it.")
        return call("delegate", {"task": task, "kind": "general"})
    return chat


async def scheduled(c, prompt=PROMPT):
    s = (await c.post("/api/schedules", json={"name": "weekly order", "prompt": prompt, "cron": "0 12 * * 1"})).json()
    run = (await c.post(f"/api/schedules/{s['id']}/run")).json()
    await follow(c, run["turn_id"])
    return s


async def runs(c, sid):
    return (await c.get(f"/api/schedules/{sid}/runs")).json()["items"]


async def messages(c):
    return (await c.get("/api/messages")).json()


def first_user_text(req) -> str:
    return next(str(m["content"]) for m in req.messages if m.get("role") == "user")


# ------------------------------------------------------------------------------------------------------------ the whole path
async def test_a_run_that_handed_its_work_on_waits_for_the_job_and_takes_its_report(tmp_path):
    gate = asyncio.Event()

    async def worker(req, n):
        await gate.wait()   # the job is still working when the run's working phase ends
        return call("report", {"status": "done", "summary": "Order 1234 placed."})

    brain = Brain(chat=handing_on(TASK), worker=worker, handoff=lambda r, n: say("Your order 1234 is placed."))
    app = create_app(settings(tmp_path), tools=[], stream_fn=brain, with_worker_tools=True)
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        s = await scheduled(c)
        await one_worker(c, "running")

        async def waiting_row():
            items = await runs(c, s["id"])
            return items and items[0]["status"] == "running" and items[0]["result"] == "Background job"

        await until(waiting_row)
        assert not any(closing(r) for r in brain.calls["chat"])           # no closing request while the job works
        msgs = await messages(c)
        assert not any(m["content"].startswith("[Automatic run") for m in msgs)
        assert not any("could not confirm" in m["content"] for m in msgs)

        gate.set()

        async def finished_row():
            items = await runs(c, s["id"])
            return items and items[0]["status"] == "done" and items[0]["result"] == "Order 1234 placed."

        await until(finished_row)
        assert not any(closing(r) for r in brain.calls["chat"])
        await until(lambda: brain.calls["handoff"])
        msgs = await until(lambda: _with(c, "Your order 1234 is placed."))
        assert sum(m["content"] == "Your order 1234 is placed." for m in msgs) == 1
        assert not any("could not confirm" in m["content"] for m in msgs)


async def _with(c, text):
    msgs = await messages(c)
    return msgs if any(text in m["content"] for m in msgs) else None


async def test_the_hand_off_of_a_scheduled_job_carries_the_schedules_instructions(tmp_path):
    async def worker(req, n):
        return call("report", {"status": "done", "summary": "Order 1234 placed."})

    brain = Brain(chat=handing_on(TASK), worker=worker, handoff=lambda r, n: say("Your order 1234 is placed."))
    app = create_app(settings(tmp_path), tools=[], stream_fn=brain, with_worker_tools=True)
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        await scheduled(c)
        await until(lambda: brain.calls["handoff"])
        handoff = brain.calls["handoff"][0].messages[-1]["content"]
        assert "weekly order" in handoff and PROMPT in handoff
        assert "reply exactly NO_REPLY only when they ask to hear nothing" in handoff
        assert "if nothing here is worth telling them" not in handoff


async def test_a_scheduled_delegate_gives_the_job_the_schedules_instructions(tmp_path):
    seen = {}

    async def worker(req, n):
        if n == 0:
            seen["brief"] = first_user_text(req)
        return call("report", {"status": "done", "summary": "Order 1234 placed."})

    brain = Brain(chat=handing_on(TASK), worker=worker, handoff=lambda r, n: say("Your order 1234 is placed."))
    app = create_app(settings(tmp_path), tools=[], stream_fn=brain, with_worker_tools=True)
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        await scheduled(c)
        await until(lambda: "brief" in seen)
    assert PROMPT in seen["brief"] and 'automatic job "weekly order"' in seen["brief"]
    await _chat_started_job_has_no_schedule_instructions(tmp_path / "chat")


async def _chat_started_job_has_no_schedule_instructions(tmp_path):
    tmp_path.mkdir()
    seen = {}

    async def worker(req, n):
        if n == 0:
            seen["brief"] = first_user_text(req)
        return call("report", {"status": "done", "summary": "Done."})

    def chat(req, n):
        if req.messages[-1].get("role") == "tool":
            return say("Sent it on.")
        return call("delegate", {"task": TASK, "kind": "general"})

    brain = Brain(chat=chat, worker=worker, handoff=lambda r, n: say("Done."))
    app = create_app(settings(tmp_path), tools=[], stream_fn=brain, with_worker_tools=True)
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        await c.post("/api/turns", json={"text": "order the weekly item"})
        await until(lambda: "brief" in seen)
    assert TASK in seen["brief"] and 'automatic job "weekly order"' not in seen["brief"] and PROMPT not in seen["brief"]




async def test_the_delegate_text_asks_for_every_instruction_the_job_needs(tmp_path):
    app = create_app(settings(tmp_path), tools=[], stream_fn=Brain(), with_worker_tools=True)
    tool = next(t for t in app.state.tools if t.name == "delegate")
    assert "every instruction of the request that belongs to the job's part" in tool.description
    assert "as the user gave it" in tool.description and "Add no steps or checks of your own" in tool.description   # the owner-directed wording (2026-11-30): their instruction as given, nothing added
    assert "its report reaches the user by itself" in server.SCHEDULE_NOTE


# ------------------------------------------------------------------------------------------------------------------- the pieces
def _run(schedules, sid):
    return dict(schedules.store._all("SELECT * FROM schedule_runs WHERE schedule_id = ? ORDER BY id DESC", (sid,))[0])


def test_a_job_that_fails_after_the_hand_off_fails_the_run_and_plans_its_one_try_again():
    from assistant.scheduled_runs import HandedRuns
    from assistant.workers import JobStanding

    store, clock, schedules = make()
    sid = schedules.create("weekly order", PROMPT, cron="0 12 * * 1")["id"]
    run_id = schedules.add_run(sid, "running")
    fake = {"w1": JobStanding("working", "running")}
    finished = []
    handed = HandedRuns(schedules, lambda w: fake[w], on_finished=finished.append)
    handed.wait(run_id, {"task_id": 7, "status": "done", "evidence": {}, "retry_kind": ""}, ["w1"])
    row = _run(schedules, sid)
    assert row["status"] == "running" and row["result"] == "Background job"

    fake["w1"] = JobStanding("over", "failed", "Stopped by an error: X")
    handed.job_changed("w1")
    row = _run(schedules, sid)
    assert row["status"] == "failed" and row["error"] == "Stopped by an error: X"
    assert schedules._row(sid)["retry_at"] is not None                     # the one automatic try is planned (D1)
    assert finished == [{"schedule_id": sid, "status": "failed", "off": None, "planned": True}]
    handed.job_changed("w1")                                                # a second call changes nothing
    assert finished == [{"schedule_id": sid, "status": "failed", "off": None, "planned": True}]


def test_a_job_waiting_for_the_owner_keeps_the_run_open_with_its_question_and_a_stopped_job_stops_it():
    from assistant.scheduled_runs import HandedRuns
    from assistant.workers import JobStanding

    store, clock, schedules = make()
    sid = schedules.create("weekly order", PROMPT, cron="0 12 * * 1")["id"]
    run_id = schedules.add_run(sid, "running")
    fake = {"w1": JobStanding("working", "running")}
    finished = []
    handed = HandedRuns(schedules, lambda w: fake[w], on_finished=finished.append)
    handed.wait(run_id, {"task_id": 7, "status": "done", "evidence": {}, "retry_kind": ""}, ["w1"])

    fake["w1"] = JobStanding("waiting", "needs_input", "Which colour?")
    handed.job_changed("w1")
    row = _run(schedules, sid)
    assert row["status"] == "running" and row["result"] == "Which colour?"
    assert schedules._row(sid)["retry_at"] is None and schedules._row(sid)["failure_count"] == 0
    assert finished == []

    fake["w1"] = JobStanding("over", "done", "Done: blue.")
    handed.job_changed("w1")
    row = _run(schedules, sid)
    assert row["status"] == "done" and row["result"] == "Done: blue."
    assert len(finished) == 1 and finished[0]["status"] == "done"

    sid2 = schedules.create("second order", PROMPT, cron="0 13 * * 1")["id"]
    run2 = schedules.add_run(sid2, "running")
    fake["w2"] = JobStanding("working", "running")
    handed.wait(run2, {"task_id": 8, "status": "done", "evidence": {}, "retry_kind": ""}, ["w2"])
    fake["w2"] = JobStanding("over", "stopped", "")
    handed.job_changed("w2")
    row = _run(schedules, sid2)
    assert row["status"] == "stopped" and row["result"] == "Stopped"


def test_a_restart_keeps_a_handed_run_and_the_resumed_job_finishes_it():
    from assistant.scheduled_runs import HandedRuns
    from assistant.workers import JobStanding

    store, clock, schedules = make()
    sid = schedules.create("weekly order", PROMPT, cron="0 12 * * 1")["id"]
    run_id = schedules.add_run(sid, "running")
    fake = {"w1": JobStanding("working", "running")}
    HandedRuns(schedules, lambda w: fake[w]).wait(run_id, {"task_id": 7, "status": "done", "evidence": {}, "retry_kind": ""}, ["w1"])

    schedules = Schedules(store, clock)                                    # a new start on the same store
    assert [r["id"] for r in schedules.held_runs()] == [run_id]            # the start-up cleanup leaves the held row alone
    handed = HandedRuns(schedules, lambda w: fake[w])
    handed.reconcile()
    assert _run(schedules, sid)["status"] == "running"

    fake["w1"] = JobStanding("over", "done", "Done.")                      # the resumed job (same id) ends
    handed.reconcile()
    assert _run(schedules, sid)["status"] == "done"
    assert schedules.held_runs() == []


def test_a_jobs_standing_follows_its_status(tmp_path):
    from assistant.store import Store
    from assistant.workers import Workers

    store = Store()
    now = 1000.0
    workers = Workers(store, host_with([]), clock=lambda: now)

    def job(wid, status, *, parent=None, auto_resume=0, wake_at=0.0, wait_on="{}", report="{}", error=""):
        store._run("INSERT INTO workers(id, kind, title, task, status, tab, created_at, updated_at, max_steps, deadline_at, minutes, "
                   "token_cap, report, wait_on, report_owed_at, parent_task_id, auto_resume, wake_at, error) "
                   "VALUES(?, 'delegate', 'job', 'do it', ?, 'tab', ?, ?, 10, ?, 5, 1000, ?, ?, NULL, ?, ?, ?, ?)",
                   (wid, status, now, now, now + 600, report, wait_on, parent, auto_resume, wake_at, error))

    job("r", "running")
    job("i1", "interrupted", auto_resume=1)
    job("i2", "interrupted", wait_on=json.dumps({"kind": "model_busy"}))
    job("i3", "interrupted")
    job("b1", "blocked", wake_at=now + 60)
    job("b2", "blocked")
    job("n1", "needs_input", report=json.dumps({"summary": "Which colour?"}))
    job("d", "done")
    job("f", "failed", error="broke")
    job("s", "stopped")
    states = {w: workers.standing(w).state for w in ("r", "i1", "i2", "i3", "b1", "b2", "n1", "d", "f", "s")}
    assert states == {"r": "working", "i1": "working", "i2": "working", "i3": "waiting", "b1": "working", "b2": "waiting",
                      "n1": "waiting", "d": "over", "f": "over", "s": "over"}
    assert workers.standing("n1").summary == "Which colour?" and workers.standing("f").summary == "broke"
    assert workers.standing("nope").status == "gone" and workers.standing("nope").state == "over"

    job("c1", "done", parent=42)
    job("c2", "done", parent=42)
    job("other", "done", parent=43)
    assert workers.handed_by(42) == ["c1", "c2"] and workers.handed_by(None) == []


# -------------------------------------------------------------------------------------------- review fixes (revision 2026-11-23)
def _insert_job(store, clock, wid, status, *, parent=None, report="{}", wait_on="{}"):
    now = clock()
    store._run("INSERT INTO workers(id, kind, title, task, status, tab, created_at, updated_at, max_steps, deadline_at, minutes, "
               "token_cap, report, wait_on, report_owed_at, parent_task_id, auto_resume, wake_at, error) "
               "VALUES(?, 'delegate', 'job', 'do it', ?, 'tab', ?, ?, 10, ?, 5, 1000, ?, ?, NULL, ?, 0, 0, '')",
               (wid, status, now, now, now + 600, report, wait_on, parent))


async def test_stopping_a_job_that_waits_for_the_owner_stops_the_run_at_once():
    from assistant.scheduled_runs import HandedRuns
    from assistant.workers import Workers, WorkerHost

    store, clock, schedules = make()
    sid = schedules.create("weekly order", PROMPT, cron="0 12 * * 1")["id"]
    run_id = schedules.add_run(sid, "running")
    handed = HandedRuns(schedules, lambda w: workers.standing(w))

    async def noop_handoff(row, text, head, once_key=""):
        return None

    async def noop_emit(item, a, b):
        return None

    workers = Workers(store, WorkerHost(start_turn=None, cancel_turn=None, handoff=noop_handoff, emit=noop_emit, tools=lambda: [],
                                        on_state=lambda w: handed.job_changed(w)), resume_on_start=False, clock=clock)
    _insert_job(store, clock, "w1", "needs_input", parent=7, report=json.dumps({"status": "needs_input", "summary": "Which colour?"}))
    handed.wait(run_id, {"task_id": 7, "status": "done", "evidence": {}, "retry_kind": ""}, ["w1"])
    row = _run(schedules, sid)
    assert row["status"] == "running" and row["result"] == "Which colour?"

    assert await workers.stop("w1")
    row = _run(schedules, sid)                                      # at once: no reconcile() call
    assert row["status"] == "stopped" and row["result"] == "Stopped"


def test_the_owners_resume_of_a_failed_job_takes_the_place_of_the_runs_try_again():
    from assistant.scheduled_runs import HandedRuns
    from assistant.workers import JobStanding

    store, clock, schedules = make()
    fake = {}
    jobs = {7: ["w1"], 8: ["w2"]}
    handed = HandedRuns(schedules, lambda w: fake[w], jobs_of=lambda t: jobs.get(t, []))

    def wait(task, wid):
        sid = schedules.create(f"order {task}", PROMPT, cron="0 12 * * 1")["id"]
        run_id = schedules.add_run(sid, "running")
        fake[wid] = JobStanding("working", "running", "", task_id=task)
        handed.wait(run_id, {"task_id": task, "status": "done", "evidence": {}, "retry_kind": ""}, [wid])
        return sid, run_id

    # the owner resumes the failed job before the run's one try again starts: the job is that try
    sid, _ = wait(7, "w1")
    fake["w1"] = JobStanding("over", "failed", "Stopped by an error: X", task_id=7)
    handed.job_changed("w1")
    assert _run(schedules, sid)["status"] == "failed"
    assert schedules._row(sid)["retry_at"] is not None and schedules._row(sid)["failure_count"] == 1
    fails = schedules._row(sid)["failure_count"]

    fake["w1"] = JobStanding("working", "running", "", task_id=7)        # the owner's resume
    handed.job_changed("w1")
    assert schedules._row(sid)["retry_at"] is None
    assert schedules.retry_due(clock.t + 3600) == []
    row = _run(schedules, sid)
    assert row["status"] == "running" and row["result"] == "Background job"

    fake["w1"] = JobStanding("over", "done", "Done: blue.", task_id=7)
    handed.job_changed("w1")
    assert _run(schedules, sid)["status"] == "done"
    assert schedules._row(sid)["failure_count"] == 0 and schedules._row(sid)["retry_at"] is None

    # the same, and the job fails again: the run is failed, no second try is planned, the count does not grow
    sid2, _ = wait(8, "w2")
    fake["w2"] = JobStanding("over", "failed", "Broke", task_id=8)
    handed.job_changed("w2")
    fails2 = schedules._row(sid2)["failure_count"]
    assert schedules._row(sid2)["retry_at"] is not None
    fake["w2"] = JobStanding("working", "running", "", task_id=8)
    handed.job_changed("w2")
    fake["w2"] = JobStanding("over", "failed", "Broke again", task_id=8)
    handed.job_changed("w2")
    assert _run(schedules, sid2)["status"] == "failed"
    assert schedules._row(sid2)["retry_at"] is None
    assert schedules._row(sid2)["failure_count"] == fails2 and fails2 == 1 and fails == 1


def test_the_scheduler_tick_looks_at_runs_that_wait_for_jobs(tmp_path):
    from assistant.scheduled_runs import HandedRuns
    from assistant.workers import Workers

    app = create_app(settings(tmp_path), tools=[], with_worker_tools=True)
    assert "handed runs" in [name for name, _period, _job in app.state.scheduler.every]

    store, clock, schedules = make()
    sid = schedules.create("weekly order", PROMPT, cron="0 12 * * 1")["id"]
    run_id = schedules.add_run(sid, "running")
    workers = Workers(store, host_with([]), clock=clock)
    handed = HandedRuns(schedules, workers.standing)
    _insert_job(store, clock, "w1", "running", parent=7)
    handed.wait(run_id, {"task_id": 7, "status": "done", "evidence": {}, "retry_kind": ""}, ["w1"])
    assert _run(schedules, sid)["status"] == "running"
    store._run("DELETE FROM workers WHERE id = 'w1'")                 # the job row is gone: no write hook sees it
    handed.reconcile()
    assert _run(schedules, sid)["status"] == "stopped"


async def test_a_quiet_schedule_stays_quiet_when_its_job_finds_nothing_new(tmp_path):
    quiet = "Check the page every day and tell me only when the price changed."

    async def worker(req, n):
        return call("report", {"status": "done", "summary": "No change."})

    brain = Brain(chat=handing_on(TASK), worker=worker, handoff=lambda r, n: say("NO_REPLY"))
    app = create_app(settings(tmp_path), tools=[], stream_fn=brain, with_worker_tools=True)
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        s = await scheduled(c, quiet)

        async def finished_row():
            items = await runs(c, s["id"])
            return items and items[0]["status"] == "done" and items[0]["result"] == "No change."

        await until(finished_row)
        req = await until(lambda: brain.calls["handoff"])
        last = str(req[0].messages[-1]["content"])
        assert quiet in last and "reply exactly NO_REPLY only when they ask to hear nothing" in last
        msgs = await messages(c)
        assert not any(m["content"].startswith("[Automatic run") for m in msgs)
        assert not any(m.get("role") == "assistant" and "No change" in m["content"] for m in msgs)
        notes = (await c.get("/api/notifications")).json()["items"]
        assert not any(n["type"] == "task_done" for n in notes)
