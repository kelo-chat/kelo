"""A background job that works through a list (bulk-job-through): it keeps going by itself until the list is done, with no step, time or
stretch budget told to it; its finished items live in the server's record (job_progress), so a stretch, a resume or a pick-up neither
re-counts nor redoes them; an early report while items are left is refused; a job that stops talking with items left is sent on; the
owner hears the record's numbers and names. Fake model and fake tools only."""

import asyncio
import json
import re

import httpx

from assistant.agent import Tool
from assistant.providers import Done, TextDelta, ToolCall
from assistant.server import Settings, create_app
from assistant.store import Store

from test_agent_profile import app_settings
from test_server import AUTH, Running, follow
from test_workers import JOB_MARK, Brain, call, delegating, one_worker, say, until, worker_list


class ListScript:
    """A fake job model that works through `count` items in order: apply_item(item), then job_progress records it. Options:
    early_every: a report(blocked) with no reason after that many recorded items (the job must not stop on it while items are left);
    failed_once: one report(failed) after the second item; text_after: after that item (recorded) it writes text without a tool, twice;
    skip_first: the first item is recorded as skipped instead of applied; needs_input_at: a needs_input report when that index is next."""

    def __init__(self, count, *, early_every=0, failed_once=False, text_after=None, skip_first=False, needs_input_at=None, from_record=False):
        self.count = count
        self.from_record, self.record_reads = from_record, 0   # from_record: the next item comes from the server's record ("Last finished")
        self.early_every, self.failed_once, self.text_after = early_every, failed_once, text_after
        self.skip_first, self.needs_input_at = skip_first, needs_input_at
        self.next_i = 1 if skip_first else 0
        self.recorded = {0} if skip_first else set()   # indexes whose record the job has written
        self.since = 0
        self.failed_done = self.texted = self.asked = False
        self.texts = 0

    def _record_next(self, req):
        """The item after the newest one the server's record says finished (the stretch and resume notes carry it), or None."""
        for m in reversed(req.messages):
            hit = re.search(r'Last finished: "item (\d+)"', str(m.get("content") or ""))
            if hit:
                return int(hit.group(1)) + 1
        return None

    def __call__(self, req, n):
        last = req.messages[-1]
        if self.from_record and (rec := self._record_next(req)) is not None:
            self.next_i = rec   # the server's record drives the job, not the model's own counter
            self.record_reads += 1
        cid = str(last.get("tool_call_id") or "") if last.get("role") == "tool" else ""
        if n == 0:   # the first step: the list's total, and the first item skipped when it is already done
            items = [{"name": "item 0", "state": "skipped", "note": "already done before"}] if self.skip_first else []
            return call("job_progress", {"total": self.count, "items": items}, cid="p-total")
        if cid.startswith("p") and cid[1:].isdigit() and int(cid[1:]) == self.text_after and not self.texted:
            self.texted, self.texts = True, 2
        if self.texts:
            self.texts -= 1
            return say("I will keep going with the rest.")
        if cid.startswith("a") and cid[1:].isdigit():   # an item was applied: record it
            i = int(cid[1:])
            return call("job_progress", {"items": [{"name": f"item {i}", "state": "done"}]}, cid=f"p{i}")
        if cid.startswith("p") and cid[1:].isdigit():
            self.recorded.add(int(cid[1:]))
            self.since += 1
            if self.early_every and self.since >= self.early_every and self.next_i < self.count:
                self.since = 0
                return call("report", {"status": "blocked", "summary": "only 5 fit; say continue"}, cid="rb")
        missing = [i for i in range(self.next_i) if i not in self.recorded]   # applied, but the record was cut off before it
        if missing:
            return call("job_progress", {"items": [{"name": f"item {missing[0]}", "state": "done"}]}, cid=f"p{missing[0]}")
        if self.next_i >= self.count:
            return call("report", {"status": "done", "summary": f"{self.count} items done."}, cid="rd")
        if self.failed_once and not self.failed_done and self.next_i == 2:
            self.failed_done = True
            return call("report", {"status": "failed", "summary": "something broke"}, cid="rf")
        if self.needs_input_at is not None and not self.asked and self.next_i == self.needs_input_at:
            self.asked = True
            return call("report", {"status": "needs_input", "summary": "Which size?", "reason": "sign_in"}, cid="rn")
        i = self.next_i
        self.next_i += 1
        return call("apply_item", {"item": i}, cid=f"a{i}")


async def wait_for_job(c, status, tries):
    """The job's card, once it has the status (one_worker alone waits only 400 polls)."""
    seen = []

    async def look():
        items = await worker_list(c)
        if items:
            seen.append((items[0]["status"], items[0].get("reason"), items[0]["steps"], items[0]["status_text"]))
        return items[0] if items and items[0]["status"] == status else None
    try:
        return await until(look, tries=tries)
    except AssertionError:
        raise AssertionError(f"job never reached {status}; last cards: {seen[-3:]}") from None


def _apply_tool(applied):
    async def apply_item(args):
        applied.append(int(args["item"]))
        return f"applied item {args['item']}"
    return Tool("apply_item", "apply to one item of the list", {"type": "object", "properties": {"item": {"type": "integer"}}}, apply_item)


async def test_a_list_job_that_tries_to_stop_early_goes_through_the_whole_list_without_the_owner(tmp_path):
    applied: list[int] = []
    script = ListScript(60, early_every=5, failed_once=True, from_record=True)
    brain = Brain(chat=delegating({"task": "apply to all 60 items", "kind": "general"}), worker=script,
                  handoff=lambda r, n: say("다 끝났어요."))
    app = create_app(app_settings(tmp_path, worker_steps=40), tools=[_apply_tool(applied)], stream_fn=brain, with_worker_tools=True)
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        await follow(c, (await c.post("/api/turns", json={"text": "60개 전부 신청해줘"})).json()["id"])
        done = await wait_for_job(c, "done", 3000)
        assert done["status"] == "done"
        assert len(applied) == 60 and sorted(applied) == list(range(60))
        detail = (await c.get(f"/api/workers/{done['id']}")).json()
        assert detail["segments"] > 1
        assert script.record_reads >= 1                         # a stretch started from the record's "Last finished", not the model's counter
        assert done["progress"] == {"done": 60, "total": 60}
        users = [m for m in (await c.get("/api/messages")).json() if m.get("role") == "user"]
        assert len(users) == 1                                  # the owner was not asked to say continue
        handoff = brain.calls["handoff"][0].messages[-1]["content"]
        assert "Items (server record" in handoff and "60 done" in handoff


async def test_a_long_job_has_no_stretch_count_and_no_time_limit(tmp_path):
    applied: list[int] = []
    script = ListScript(150)
    brain = Brain(chat=delegating({"task": "apply to all 150 items", "kind": "general"}), worker=script)
    app = create_app(app_settings(tmp_path, worker_steps=10), tools=[_apply_tool(applied)], stream_fn=brain, with_worker_tools=True)
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        await follow(c, (await c.post("/api/turns", json={"text": "150개 전부 해줘"})).json()["id"])
        done = await wait_for_job(c, "done", 6000)
        assert len(applied) == 150
        detail = (await c.get(f"/api/workers/{done['id']}")).json()
        assert detail["segments"] > 25                          # more stretches than the old MAX_CHUNKS of 25
        assert detail["steps"] > 25 * 10 and detail["steps"] >= 2 * 150   # 25 stretches of worker_steps=10 was the old cap; every item took two steps
        assert done["max_steps"] == 0 and done["deadline_at"] is None
        brief = next(m["content"] for m in brain.calls["worker"][0].messages if JOB_MARK in str(m.get("content")))
        assert "Budget: about" not in brief
        assert not re.search(r"\b\d+\s*(steps?|minutes?|min)\b", brief)


async def test_a_job_that_stops_talking_with_items_left_is_sent_on_and_never_reported_done_from_its_words(tmp_path):
    applied: list[int] = []
    script = ListScript(5, text_after=2)
    brain = Brain(chat=delegating({"task": "apply to all 5 items", "kind": "general"}), worker=script)
    app = create_app(app_settings(tmp_path, worker_steps=40), tools=[_apply_tool(applied)], stream_fn=brain, with_worker_tools=True)
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        await follow(c, (await c.post("/api/turns", json={"text": "5개 해줘"})).json()["id"])
        done = await wait_for_job(c, "done", 1500)
        assert done["status"] == "done" and sorted(applied) == list(range(5))
        sent_on = [req for req in brain.calls["worker"] if "you stopped without report while items of the list are left"
                   in str(req.messages[-1].get("content"))]
        assert sent_on


async def test_an_item_recorded_done_or_a_stop_with_items_left_has_its_record_in_each_stretch_and_resume(tmp_path):
    applied: list[int] = []
    script = ListScript(20, skip_first=True, needs_input_at=6)
    brain = Brain(chat=delegating({"task": "apply to 20 items", "kind": "general"}), worker=script)
    app = create_app(app_settings(tmp_path, worker_steps=10), tools=[_apply_tool(applied)], stream_fn=brain, with_worker_tools=True)
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        await follow(c, (await c.post("/api/turns", json={"text": "20개 해줘"})).json()["id"])
        waiting = await wait_for_job(c, "needs_input", 1500)
        await c.post(f"/api/workers/{waiting['id']}/resume", json={"note": ""})
        done = await wait_for_job(c, "done", 3000)
        assert 0 not in applied and sorted(applied) == list(range(1, 20))
        notes = [str(req.messages[-1].get("content")) for req in brain.calls["worker"]
                 if "Server record of this job's list" in str(req.messages[-1].get("content"))]
        assert any('Skipped: "item 0" (already done before)' in note for note in notes)
        assert len(notes) >= 2                                   # one at a stretch boundary, one at the resume
        assert not any(re.search(r"\b\d+\s*(steps?|minutes?|min)\b", note) for note in notes)
        assert done["status"] == "done"


async def test_any_number_of_jobs_run_at_once(tmp_path):
    gate = asyncio.Event()

    def chat(req, n):
        if req.messages[-1].get("role") == "tool":
            return say("세 개 맡겼어요.")
        return [ToolCall("d1", "delegate", '{"task": "첫 번째 일"}'), ToolCall("d2", "delegate", '{"task": "두 번째 일"}'),
                ToolCall("d3", "delegate", '{"task": "세 번째 일"}'), Done("tool_calls")]

    async def worker(req, n):
        await gate.wait()
        return call("report", {"status": "done", "summary": "끝"}, cid="c-end")

    brain = Brain(chat=chat, worker=worker)
    app = create_app(app_settings(tmp_path), tools=[], stream_fn=brain, with_worker_tools=True)
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        await follow(c, (await c.post("/api/turns", json={"text": "세 개 맡겨줘"})).json()["id"])
        await until(lambda: _running_is(c, 3))
        listing = (await c.get("/api/workers")).json()
        assert listing["running"] == 3 and listing["limit"] == 0
        assert len(await worker_list(c)) == 3
        gate.set()
        await until(lambda: _all_done(c))


async def _running_is(c, n):
    return (await c.get("/api/workers")).json()["running"] == n


async def _all_done(c):
    items = await worker_list(c)
    return len(items) == 3 and all(w["status"] == "done" for w in items)


async def test_workers_can_be_switched_off_for_a_copy_and_the_setting_reads_the_old_env(tmp_path):
    s = Settings.from_env({"ASSISTANT_TOKEN": "t" * 20, "ASSISTANT_WORKERS_MAX": "0"})
    assert s.workers_on is False
    assert Settings.from_env({"ASSISTANT_TOKEN": "t" * 20}).workers_on is True
    app = create_app(app_settings(tmp_path, workers_on=False), tools=[], stream_fn=Brain(), with_worker_tools=True)
    out = await app.state.workers.delegate({"task": "x"})
    assert out == "Error: this copy runs no background jobs."


def test_a_job_with_no_list_blocked_without_a_reason_is_recorded_as_before(tmp_path):
    import asyncio as aio
    from assistant.workers import Limits, WorkerHost, Workers, _Live, current_worker

    async def no_emit(*a):
        return None
    host = WorkerHost(start_turn=lambda *a: None, cancel_turn=lambda t: None, handoff=None, emit=no_emit, tools=lambda: [])
    ws = Workers(Store(tmp_path / "nolist.db"), host, Limits())
    wid = "wnolist"
    ws.store._run("INSERT INTO workers(id, kind, title, task, status, tab, created_at, updated_at, max_steps, deadline_at, minutes, token_cap) "
                  "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)", (wid, "general", "t", "task", "running", f"task:{wid}", 0, 0, 10, 0, 0, 0))
    ws._live[wid] = _Live()
    token = current_worker.set(wid)
    try:
        assert not ws.items.kept(wid)                                       # no job_progress call: the job keeps no list
        result = aio.run(ws.report_tool().handler({"status": "blocked", "summary": "the site is down"}))
        assert result.startswith("Report received") and ws._live[wid].report["status"] == "blocked"
    finally:
        current_worker.reset(token)


def test_the_job_item_key_and_the_record_survive_a_restart_and_cannot_be_uncounted(tmp_path):
    from assistant.job_items import JobItems, item_key
    store = Store(tmp_path / "items.db")
    clock = [1000.0]
    items = JobItems(store, lambda: clock[0])
    items.record("wj", [{"name": "A", "state": "done"}], lambda: 7)
    lines = items.record("wj", [{"name": "A", "state": "skipped", "note": "again"}], lambda: None)
    assert "stays done" in lines[0]
    assert items.tally("wj", 10).done == 1
    again = JobItems(store, lambda: clock[0])                # a new process on the same database
    tally = again.tally("wj", 10)
    assert tally.done == 1 and tally.not_reached == 9
    assert again.rows("wj")[0]["action_id"] == 7
    assert item_key("Shop item", "https://shop.example.com/p/1?utm_source=x") == item_key("Shop item", "https://shop.example.com/p/1?utm_source=y")
    assert item_key("Blue  Shirt") == item_key("blue shirt")


def test_the_report_gate_and_the_three_statuses(tmp_path):
    import asyncio as aio
    from assistant.agent.loop import ToolStopped
    from assistant.workers import Limits, WorkerHost, Workers, _Live, current_worker

    async def no_emit(*a):
        return None
    host = WorkerHost(start_turn=lambda *a: None, cancel_turn=lambda t: None, handoff=None, emit=no_emit, tools=lambda: [])
    ws = Workers(Store(tmp_path / "gate.db"), host, Limits())
    wid = "wgate"
    ws.store._run("INSERT INTO workers(id, kind, title, task, status, tab, created_at, updated_at, max_steps, deadline_at, minutes, token_cap) "
                  "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)", (wid, "general", "t", "task", "running", f"task:{wid}", 0, 0, 10, 0, 0, 0))
    ws._live[wid] = _Live()
    token = current_worker.set(wid)
    try:
        report = ws.report_tool().handler
        assert aio.run(report({"status": "failed", "summary": "x"})).startswith("Error: status must be one of done, needs_input, blocked")
        aio.run(ws.progress_tool().handler({"items": [{"name": n, "state": "done"} for n in ("a", "b", "c")], "total": 10}))
        try:
            aio.run(report({"status": "blocked", "summary": "only 3 fit"}))
            raise AssertionError("a blocked report with items left was recorded")
        except ToolStopped as e:
            assert "Not recorded" in str(e)
        assert aio.run(report({"status": "blocked", "summary": "a sign-in", "reason": "sign_in"})).startswith("Report received")
        assert ws._live[wid].report["status"] == "blocked"
        ws._live[wid] = _Live()
        try:
            aio.run(report({"status": "done", "summary": "all"}))
            raise AssertionError("a done report with items left was recorded")
        except ToolStopped as e:
            assert "Not recorded" in str(e)
        aio.run(ws.progress_tool().handler({"total": 3, "items": [{"name": "x", "state": "done"}]}))
        aio.run(report({"status": "done", "summary": "all"}))
        assert ws._live[wid].report["status"] == "done"
    finally:
        current_worker.reset(token)


def test_a_cut_pickup_and_a_resume_note_carry_the_record_with_its_skips_and_no_budget(tmp_path):
    from assistant import job_cuts
    from assistant.workers import Limits, WorkerHost, Workers
    async def no_emit(*a):
        return None
    host = WorkerHost(start_turn=lambda *a: None, cancel_turn=lambda t: None, handoff=None, emit=no_emit, tools=lambda: [])
    ws = Workers(Store(tmp_path / "pickup.db"), host, Limits(), resume_on_start=False)
    wid = "wcut"
    ws.store._run("INSERT INTO workers(id, kind, title, task, status, tab, created_at, updated_at, max_steps, deadline_at, minutes, token_cap) "
                  "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)", (wid, "general", "shop list", "task", "interrupted", f"task:{wid}", 0, 0, 0, 0, 0, 0))
    ws.store._run("UPDATE workers SET items_total = 10 WHERE id = ?", (wid,))
    ws.items.record(wid, [{"name": "Item A", "state": "skipped", "note": "sold out"}, {"name": "Item B", "state": "done"},
                          {"name": "Item C", "state": "later"}], lambda: None)
    launched: list[str] = []
    ws._launch = lambda w, note: launched.append(note)                       # the run itself is not started here: only its note
    cut = job_cuts.Cut(at=1.0, why="restart", step=None, records=(), pay=None, tab="none", url="https://shop.example.com/cart")
    assert ws.resume(wid, why=job_cuts.pickup_note(cut), cut=cut) == (True, "resumed")
    ws.store._run("UPDATE workers SET status = 'interrupted' WHERE id = ?", (wid,))
    assert ws.resume(wid, "", why="You are resumed.") == (True, "resumed")
    assert len(launched) == 2                                                  # the cut pick-up and the plain resume
    for note in launched:
        assert "Server record of this job's list" in note and 'Skipped: "Item A" (sold out)' in note
        assert 'Left for later: "Item C"' in note and 'Last finished: "Item B"' in note
        assert not re.search(r"\b\d+\s*(steps?|minutes?|min)\b", note)


def test_handoff_of_an_unfinished_list_job_lists_every_item_and_never_asks_for_continue(tmp_path):
    from assistant.workers import Limits, WorkerHost, Workers
    host = WorkerHost(start_turn=lambda *a: None, cancel_turn=lambda t: None, handoff=None, emit=None, tools=lambda: [])
    ws = Workers(Store(tmp_path / "handoff.db"), host, Limits())
    wid = "wlist"
    ws.store._run("INSERT INTO workers(id, kind, title, task, status, tab, created_at, updated_at, max_steps, deadline_at, minutes, token_cap, "
                  "lines) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)", (wid, "general", "shop list", "task", "blocked", f"task:{wid}", 0, 0, 10, 0, 0, 0,
                                                              json.dumps([{"at": 1, "text": "Clicked the Apply button"}])))
    ws.store._run("UPDATE workers SET items_total = 10 WHERE id = ?", (wid,))
    ws.items.record(wid, [{"name": "Item A", "state": "done"}, {"name": "Item B", "state": "skipped", "note": "already done before"}],
                    lambda: None)
    row = ws._row(wid)
    rep = {"status": "needs_input", "summary": "Which size?", "details": "", "reason": "owner_decision"}
    text = ws._handoff_text(row, rep, {"kind": "user"})
    assert "Items (server record" in text and '"Item A"' in text
    assert 'Skipped: "Item B" (already done before)' in text
    assert "Never ask them to say a word to continue" in text
    stopped = {"status": "blocked", "summary": "stopped", "details": ws._stop_details(wid, "Apply"), "reason": "no_progress"}
    text = ws._handoff_text(row, stopped, {"kind": "user"})
    assert "It stopped by itself" in text and "Clicked the Apply button" in text


def test_the_chat_is_told_not_to_ask_a_job_for_interim_reports():
    from pathlib import Path
    prompt = (Path(__file__).resolve().parents[1] / "content" / "prompts" / "system.md").read_text(encoding="utf-8")
    assert "do not ask the job to report along the way" in prompt
    websites = (Path(__file__).resolve().parents[1] / "content" / "prompts" / "websites.md").read_text(encoding="utf-8")
    assert "do not ask the job to report along the way" in websites


def test_a_step_that_went_through_after_the_last_record_is_in_each_next_note_until_it_is_recorded(tmp_path):
    import asyncio as aio
    from assistant.activity import Activity
    from assistant.done_once import ActionLedger
    from assistant.workers import Limits, WorkerHost, Workers, _Live, current_worker

    clock = [990.0]

    def now():
        return clock[0]

    async def no_emit(*a):
        return None
    host = WorkerHost(start_turn=lambda *a: None, cancel_turn=lambda t: None, handoff=None, emit=no_emit, tools=lambda: [])
    ws = Workers(Store(tmp_path / "unrecorded.db"), host, Limits(), resume_on_start=False, clock=now)
    activity, ledger = Activity(ws.store, clock=now), ActionLedger(ws.store, clock=now)
    wid = "wunrec"
    ws.store._run("INSERT INTO workers(id, kind, title, task, status, tab, created_at, updated_at, max_steps, deadline_at, minutes, token_cap) "
                  "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)", (wid, "general", "shop list", "task", "running", f"task:{wid}", 0, 0, 10, 0, 0, 0))
    ws.store._run("UPDATE workers SET items_total = 10 WHERE id = ?", (wid,))
    run = activity.start_task("shop list", "worker")
    activity.link_task(run, None, wid)
    other = activity.start_task("another job", "worker")
    activity.link_task(other, None, "wother")

    def step(task, state, site="shop.example.com"):
        return ledger.record(run_id=str(task), task_id=task, turn_id="t", source="worker", tool="browser_click", kind="change",
                             connector=None, targets=[f"site:{site}"], fingerprint=f"fp{clock[0]}", state=state)
    said = "went through after its last job_progress record"
    shop = "a step on a site on shop.example.com"

    first = step(run, "done")              # the first item applied; the stretch ended before job_progress recorded it
    line = ws.items.record_line(wid, 10)
    assert said in line and line.count(shop) == 1          # nothing recorded yet: every step of the job that went through is named
    ws._live[wid] = _Live()
    token = current_worker.set(wid)
    try:
        clock[0] = 1000.0
        out = aio.run(ws.progress_tool().handler({"items": [{"name": "Item A", "state": "done"}]}))
        assert said not in out and said not in ws.items.record_line(wid, 10)     # recorded: the line is gone
        assert ws.items.rows(wid)[0]["action_id"] == first                         # and that step is the item's evidence
        clock[0] = 1010.0
        applied = step(run, "done")        # the next item applied; again cut before job_progress
        clock[0] = 1011.0
        step(run, "failed")                # did not go through: not named
        clock[0] = 1012.0
        step(run, "unknown")               # unknown: the pick-up's action_result check covers it, not named here
        clock[0] = 1013.0
        step(other, "done", "other.example.org")   # another job's step: not named
        line = ws.items.record_line(wid, 10)
        assert said in line and line.count(shop) == 1 and "other.example.org" not in line
        ws._next_stretch(wid, ws._row(wid), ws._live[wid])                     # the next stretch's note
        assert said in ws.transcript(wid)[-1]["content"] and shop in ws.transcript(wid)[-1]["content"]
        launched: list[str] = []
        ws._launch = lambda w, note: launched.append(note)                     # a resume's note (a pick-up and GO_ON_NOTE use the same line)
        ws.store._run("UPDATE workers SET status = 'interrupted' WHERE id = ?", (wid,))
        assert ws.resume(wid, "", why="You are resumed.") == (True, "resumed")
        assert said in launched[0] and shop in launched[0]
        clock[0] = 1020.0
        out = aio.run(ws.progress_tool().handler({"items": [{"name": "Item B", "state": "done"}]}))
        assert said not in out and said not in ws.items.record_line(wid, 10)
        assert [r["action_id"] for r in ws.items.rows(wid)] == [first, applied]
    finally:
        current_worker.reset(token)


def test_a_job_that_ends_with_steps_after_its_last_record_tells_the_owner_how_many_in_its_report(tmp_path):
    import asyncio as aio
    from assistant import i18n
    from assistant.activity import Activity
    from assistant.done_once import ActionLedger
    from assistant.workers import Limits, WorkerHost, Workers

    clock = [990.0]

    def now():
        return clock[0]

    async def no_emit(*a):
        return None
    handed: list[str] = []

    async def handoff(row, text, head, once_key=""):
        handed.append(text)
    host = WorkerHost(start_turn=lambda *a: None, cancel_turn=lambda t: None, handoff=handoff, emit=no_emit, tools=lambda: [])
    ws = Workers(Store(tmp_path / "report-unrecorded.db"), host, Limits(), resume_on_start=False, clock=now)
    activity, ledger = Activity(ws.store, clock=now), ActionLedger(ws.store, clock=now)

    def job(wid, total):
        ws.store._run("INSERT INTO workers(id, kind, title, task, status, tab, created_at, updated_at, max_steps, deadline_at, minutes, "
                      "token_cap) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)", (wid, "general", "shop list", "task", "running", f"task:{wid}", 0, 0, 10,
                                                                    0, 0, 0))
        ws.store._run("UPDATE workers SET items_total = ? WHERE id = ?", (total, wid))
        run = activity.start_task("shop list", "worker")
        activity.link_task(run, None, wid)
        return run

    def step(task, state):
        clock[0] += 1
        return ledger.record(run_id=str(task), task_id=task, turn_id="t", source="worker", tool="browser_click", kind="change",
                             connector=None, targets=["site:shop.example.com"], fingerprint=f"fp{clock[0]}", state=state)

    def end(wid, status, lang="en"):
        handed.clear()
        tok = i18n.use(lang)
        try:
            aio.run(ws._settle(wid, (status, "summary", "what the job wrote", False), None))
        finally:
            i18n.reset(tok)
        return json.loads(ws._row(wid)["report"])["details"], handed[-1]

    owner_en = "Steps that went through after the list's last record and are not in its counts: 2"
    owner_ko = "목록의 마지막 기록 뒤에 처리되어 집계에 들어가지 않은 단계: 2개"
    model = "Steps of this job that went through after its last list record and are not in these counts (server ledger): 2."

    wid = "wends"
    run = job(wid, 10)
    step(run, "done")
    clock[0] += 1
    ws.items.record(wid, [{"name": "Item A", "state": "done"}], lambda: None)     # recorded after that step: it is in the counts
    step(run, "done")                       # two items applied after the last record; the job ended before job_progress
    step(run, "done")
    step(run, "failed")                     # did not go through: not counted
    step(run, "unknown")                    # not known to have gone through: not counted
    other = job("wother", 5)
    step(other, "done")                     # another job's step: not counted
    for status in ("done", "needs_input", "blocked", "failed"):   # every ending that has a report
        details, text = end(wid, status)
        assert details.startswith("what the job wrote") and details.endswith(owner_en), status   # the job page's report, after the job's words
        assert model in text and "1 done" in text, status                                       # the chat's handoff, next to the counts
    details, text = end(wid, "blocked", "ko")
    assert details.endswith(owner_ko) and model in text                                          # the owner's language in the report

    calm = "wcalm"                          # every step that went through is before its last record: no line
    run = job(calm, 3)
    step(run, "done")
    clock[0] += 1
    ws.items.record(calm, [{"name": "Item A", "state": "done"}], lambda: None)
    details, text = end(calm, "blocked")
    assert details == "what the job wrote" and "not in these counts" not in text

    nolist = "wnolist2"                     # a job that keeps no list has no counts to correct: no line
    run = job(nolist, 0)
    step(run, "done")
    details, text = end(nolist, "done")
    assert details == "what the job wrote" and "not in these counts" not in text and "Items (server record" not in text


def test_the_line_about_steps_after_the_last_record_is_in_every_language():
    from assistant import i18n
    from assistant.job_items import UNRECORDED_LINE
    langs = [lang for lang in i18n.available() if lang != i18n.DEFAULT]
    assert langs
    for lang in langs:
        data = json.loads((i18n.LOCALES / f"{lang}.json").read_text(encoding="utf-8"))
        assert data.get(UNRECORDED_LINE), lang
        assert "{n}" in data[UNRECORDED_LINE] and i18n.t(UNRECORDED_LINE, lang=lang, n=7) != UNRECORDED_LINE.format(n=7), lang


