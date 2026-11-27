"""Whether a finished run is worth keeping as a skill (skill_worth.py): the server judges it once, on the first read of the run's page,
and keeps the verdict on its row; the apps only read `reusable` / `reusable_pending` and show "Save as skill" on a run judged worth it.

Pinned (owner 2026-11-25, item 20): a one-step check gets no button; a run that went through several steps is judged; a run with no
tool step and a run that did not finish well are never offered and ask no model; a finished job and its task show the job's verdict;
a judgment that could not be asked is asked again on the next read; the judging prompt is one principle in English with no numbers;
"save as skill" in the chat still works for a run judged not worth it. No model is called: the streams are scripted."""

from __future__ import annotations

import asyncio
import json
import re
import threading
import time
from pathlib import Path

import pytest

from fastapi.testclient import TestClient

from assistant.agent import run_agent
from assistant.custom_skills import run_outline, skill_tools
from assistant.providers import Done, TextDelta, ToolCall
from assistant.server import Settings, create_app
from assistant.skill_worth import WORTH_PROMPT
from assistant.skill_lessons import run_steps
from assistant import skill_worth as skill_worth_module
from assistant.store import Store
from assistant.turn_engine import Turn
from assistant.workers import Limits, WorkerHost, Workers

UNKNOWN = {"reusable": None, "reusable_pending": False}
PENDING = {"reusable": False, "reusable_pending": True}

CONTENT = Path(__file__).resolve().parents[1] / "content"
TOKEN = "t" * 32
AUTH = {"Authorization": "Bearer " + TOKEN}
BODY = "## When to use\nRenewing a library book.\n\n## Steps\n1. Sign in.\n2. Press renew.\n\n## Pitfalls\n- Fines block it.\n\n## How to check it worked\n- The new due date shows."
DRAFT = {"id": "check-parcel", "description": "Track a parcel.", "when_to_use": "A parcel is late.",
         "steps": ["Open the carrier's tracking page.", "Enter the tracking number."], "pitfalls": [], "check": ["The latest scan shows."]}


def app_with(tmp_path: Path, verdicts: list, release: threading.Event | None = None):
    """(app, client, asked): the judging requests are answered with the next verdict: a bool as {"reusable": v}, an Exception is
    raised, a str is the model's whole text ("" = an empty stream). With `release`, every judging request waits until it is set.
    The same `tmp_path` again is the same server data after a restart."""
    state = tmp_path / "state"
    asked: list = []

    async def stream(provider, request, **kw):
        assert provider != "openai"
        asked.append(request)
        if request.messages[0]["content"] == WORTH_PROMPT:
            while release is not None and not release.is_set():
                await asyncio.sleep(0.01)
            verdict = verdicts.pop(0)
            if isinstance(verdict, Exception):
                raise verdict
            if isinstance(verdict, str):
                if verdict:
                    yield TextDelta(verdict)
            else:
                yield TextDelta(json.dumps({"reusable": verdict}))
        else:
            yield TextDelta(json.dumps(DRAFT))
        yield Done("stop")

    app = create_app(Settings(token=TOKEN, db_path=str(state / "assistant.db"), cdp_host=None, content_dir=str(CONTENT),
                              home_dir=str(state / "home"), provider="anthropic", model="x"), tools=[], stream_fn=stream)
    return app, TestClient(app), asked


def finished_task(app, request: str, tools: list[str], status: str = "done") -> int:
    """A chat task whose turn is gone from memory: its tool names are kept on the row (tasks.steps), as after a finished run."""
    app.state.store.add_message("user", request)
    act = app.state.activity
    tid = act.start_task(request, "chat", "")
    events: list[dict] = []
    for i, name in enumerate(tools):
        events.append({"type": "tool_started", "id": f"c{i}", "name": name, "arguments": "{}"})
        events.append({"type": "tool_result", "id": f"c{i}", "output": "ok", "is_error": False})
    steps = run_steps(events)
    if steps:
        act.set_steps(tid, steps)
    act.finish_task(tid, status, answer="It is done.")
    return tid


def done_job(app, wid: str, tools: list[str]) -> str:
    """A finished background job with these tool steps in its transcript (none: a job whose transcript is gone)."""
    now = time.time()
    report = json.dumps({"status": "done", "summary": "Renewed.", "at": now})
    app.state.store._run("INSERT INTO workers(id, kind, title, task, status, tab, created_at, updated_at, finished_at, report, "
                         "deadline_at, minutes, max_steps, token_cap) VALUES(?, 'browser', 'Renew book', 'Renew my book', 'done', ?, ?, ?, "
                         "?, ?, ?, 60, 200, 1000000)", (wid, f"task:{wid}", now, now, now, report, now + 3600))
    for i, name in enumerate(tools):
        app.state.workers._append(wid, i, {"role": "assistant", "tool_calls": [{"function": {"name": name, "arguments": "{}"}}]})
    return wid


async def settle(sw) -> None:
    """Until no judgment is running."""
    while sw._running:
        await asyncio.gather(*list(sw._running), return_exceptions=True)


def fields(got: dict) -> dict:
    return {"reusable": got.get("reusable"), "reusable_pending": got.get("reusable_pending")}


def judged(client: TestClient, path: str) -> dict:
    """GET the page until the judgment is no longer pending (the judgment runs in the background)."""
    got: dict = {}
    for _ in range(100):
        got = client.get(path, headers=AUTH).json()
        if not got.get("reusable_pending"):
            return got
        time.sleep(0.05)
    return got


def test_a_one_step_check_gets_no_save_as_skill_button(tmp_path):
    app, c, asked = app_with(tmp_path, [False])
    tid = finished_task(app, "check whether the parcel page is up", ["web_fetch"])
    got = judged(c, f"/api/tasks/{tid}")
    assert got["reusable"] is False and got["reusable_pending"] is False
    assert len(asked) == 1
    assert asked[0].messages[0]["content"] == WORTH_PROMPT
    assert "Steps taken:\n- web_fetch(" in asked[0].messages[1]["content"]
    assert "check whether the parcel page is up" in asked[0].messages[1]["content"]
    again = c.get(f"/api/tasks/{tid}", headers=AUTH).json()
    assert again["reusable"] is False and len(asked) == 1   # stored: a second read asks nothing


def test_a_multi_step_task_worth_reusing_gets_the_button(tmp_path):
    app, c, asked = app_with(tmp_path, [True])
    tid = finished_task(app, "renew my library book online", ["web_search", "web_fetch", "web_fetch"])
    first = c.get(f"/api/tasks/{tid}", headers=AUTH).json()
    assert first["reusable"] is False   # the verdict is never shown before it is judged
    got = judged(c, f"/api/tasks/{tid}")
    assert got["reusable"] is True and got["reusable_pending"] is False
    assert len(asked) == 1
    c.get(f"/api/tasks/{tid}", headers=AUTH)
    assert len(asked) == 1


def test_a_run_without_a_tool_step_is_not_worth_a_skill_and_asks_no_model(tmp_path):
    app, c, asked = app_with(tmp_path, [])
    tid = finished_task(app, "what is the capital of France", [])
    turn = Turn()   # its turn is still kept in memory: Kelo saw every step of the run, and there was none
    turn.task_id, turn.done, turn.events = tid, True, [{"type": "text", "text": "Paris."}]
    app.state.skill_worth.reader.turns[turn.id] = turn
    got = c.get(f"/api/tasks/{tid}", headers=AUTH).json()
    assert got["reusable"] is False and got["reusable_pending"] is False
    assert asked == []
    assert app.state.activity.reusable(tid) is False


def test_a_run_that_did_not_finish_well_is_never_offered(tmp_path):
    app, c, asked = app_with(tmp_path, [])
    failed = finished_task(app, "renew my library book", ["web_fetch", "web_fetch"], status="failed")
    got = c.get(f"/api/tasks/{failed}", headers=AUTH).json()
    assert got["reusable"] is False and got["reusable_pending"] is False
    act = app.state.activity
    running = act.start_task("still going", "chat", "")
    got = c.get(f"/api/tasks/{running}", headers=AUTH).json()
    assert got["reusable"] is False and got["reusable_pending"] is False
    assert asked == []


def test_a_finished_job_and_its_task_show_the_jobs_judgment(tmp_path):
    app, c, asked = app_with(tmp_path, [True])
    store: Store = app.state.store
    workers: Workers = app.state.workers
    wid = "w0001"
    now = time.time()
    report = json.dumps({"status": "done", "summary": "Renewed.", "at": now})
    store._run("INSERT INTO workers(id, kind, title, task, status, tab, created_at, updated_at, finished_at, report, deadline_at, "
               "minutes, max_steps, token_cap) VALUES(?, 'browser', 'Renew book', 'Renew my book', 'done', 'task:w0001', ?, ?, ?, ?, ?, "
               "60, 200, 1000000)", (wid, now, now, now, report, now + 3600))
    workers._append(wid, 0, {"role": "assistant", "tool_calls": [{"function": {"name": "web_search", "arguments": "{}"}}]})
    workers._append(wid, 1, {"role": "assistant", "tool_calls": [{"function": {"name": "web_fetch", "arguments": "{}"}}]})
    got = judged(c, f"/api/workers/{wid}")
    assert got["reusable"] is True and got["reusable_pending"] is False
    assert len(asked) == 1 and "Steps taken:\n- web_search(" in asked[0].messages[1]["content"]

    tid = app.state.activity.start_task("Renew my book", "chat", "")
    app.state.activity.link_task(tid, None, wid)
    app.state.activity.finish_task(tid, "done", answer="Renewed.")
    task = c.get(f"/api/tasks/{tid}", headers=AUTH).json()
    assert task["reusable"] is True and task["reusable_pending"] is False
    assert len(asked) == 1   # the task shows the job's verdict; no second request


def test_a_judgment_that_failed_is_tried_once_per_server_start(tmp_path):
    """N reads -> 1 request: a model that could not be asked ends the judgment for this server process (unknown: the button as
    before, no more polling); the next server start asks again."""
    app, c, asked = app_with(tmp_path, [RuntimeError("down")])
    tid = finished_task(app, "renew my library book online", ["web_search", "web_fetch"])
    assert fields(c.get(f"/api/tasks/{tid}", headers=AUTH).json()) == PENDING
    reads = [fields(judged(c, f"/api/tasks/{tid}")) for _ in range(6)]   # the app's 3-second reads, and later opens
    assert reads == [UNKNOWN] * 6
    assert len(asked) == 1
    assert app.state.activity.reusable(tid) is None   # nothing kept as a verdict

    app2, c2, asked2 = app_with(tmp_path, [True])   # the server started again: asked once more
    got = judged(c2, f"/api/tasks/{tid}")
    assert fields(got) == {"reusable": True, "reusable_pending": False}
    assert len(asked2) == 1


@pytest.mark.parametrize("answer", ["I would keep it.", ""], ids=["unparseable", "empty-stream"])
def test_an_answer_that_says_nothing_is_not_a_no(tmp_path, answer):
    app, c, asked = app_with(tmp_path, [answer])
    tid = finished_task(app, "renew my library book online", ["web_search", "web_fetch"])
    reads = [fields(judged(c, f"/api/tasks/{tid}")) for _ in range(4)]
    assert reads == [UNKNOWN] * 4
    assert len(asked) == 1
    assert app.state.activity.reusable(tid) is None


def test_a_run_whose_steps_were_never_kept_is_not_judged(tmp_path):
    """An old chat task (finished before tasks.steps was kept, its turn long gone) and a job whose transcript is gone: Kelo cannot
    know, so nothing is kept and no model is asked; the button stays as before."""
    app, c, asked = app_with(tmp_path, [])
    tid = finished_task(app, "renew my library book online", [])
    assert fields(c.get(f"/api/tasks/{tid}", headers=AUTH).json()) == UNKNOWN
    assert app.state.activity.reusable(tid) is None
    wid = done_job(app, "w0004", [])
    assert fields(c.get(f"/api/workers/{wid}", headers=AUTH).json()) == UNKNOWN
    assert app.state.workers.reusable(wid) is None
    assert asked == []


def test_a_server_that_cannot_judge_leaves_the_button_as_before(tmp_path, monkeypatch):
    """No model chosen, or the check off: unknown (the button as before), no request, nothing kept. Custom skills off: no button
    (the draft route answers 404 on such a server)."""
    app, c, asked = app_with(tmp_path, [])
    tid = finished_task(app, "renew my library book online", ["web_search", "web_fetch"])
    sw = app.state.skill_worth
    monkeypatch.setattr(sw, "model", lambda: None)
    assert fields(c.get(f"/api/tasks/{tid}", headers=AUTH).json()) == UNKNOWN
    monkeypatch.undo()
    monkeypatch.setattr(skill_worth_module, "WORTH_CHECK", False)
    assert fields(c.get(f"/api/tasks/{tid}", headers=AUTH).json()) == UNKNOWN
    monkeypatch.undo()
    monkeypatch.setattr(sw, "enabled", lambda: False)
    assert fields(c.get(f"/api/tasks/{tid}", headers=AUTH).json()) == {"reusable": False, "reusable_pending": False}
    assert asked == [] and app.state.activity.reusable(tid) is None


def test_two_devices_opening_a_run_at_once_make_one_request(tmp_path):
    """Two devices open the page at the same time and keep reading it while the judgment runs and after it failed: one request."""
    release = threading.Event()
    app, c, asked = app_with(tmp_path, [RuntimeError("down")], release=release)
    tid = finished_task(app, "renew my library book online", ["web_search", "web_fetch"])
    sw, act = app.state.skill_worth, app.state.activity

    async def go():
        task = act.task(tid, full=True)
        a, b = sw.for_task(task), sw.for_task(task)
        await asyncio.sleep(0.05)
        while_judging = [sw.for_task(task) for _ in range(4)]
        release.set()
        await settle(sw)
        after = []
        for _ in range(6):
            after.append(sw.for_task(act.task(tid, full=True)))
            await settle(sw)
        return a, b, while_judging, after

    a, b, while_judging, after = asyncio.run(go())
    assert a == b == PENDING and while_judging == [PENDING] * 4
    assert after == [UNKNOWN] * 6
    assert len(asked) == 1


def test_a_jobs_verdict_belongs_to_the_run_it_was_made_for(tmp_path):
    """The job is resumed while its judgment runs: the old verdict does not land on the new run; the new finish is judged again."""
    release = threading.Event()
    app, c, asked = app_with(tmp_path, [True, False], release=release)
    workers, sw = app.state.workers, app.state.skill_worth
    wid = done_job(app, "w0003", ["web_search"])

    async def go():
        first = sw.for_job(workers.get(wid))
        await asyncio.sleep(0.05)   # the request waits for its answer
        resumed = await asyncio.to_thread(workers.resume, wid, "", why="test")
        workers._append(wid, 1, {"role": "assistant", "tool_calls": [{"function": {"name": "web_fetch", "arguments": "{}"}}]})
        workers._update(wid, status="done", finished_at=time.time() + 1)   # the resumed run finished again
        release.set()
        await settle(sw)
        between = workers.reusable(wid)
        again = sw.for_job(workers.get(wid))
        await settle(sw)
        return first, resumed, between, again

    first, resumed, between, again = asyncio.run(go())
    assert first == PENDING and resumed == (True, "resumed")
    assert between is None   # the verdict for the earlier finish was not kept
    assert again == PENDING and len(asked) == 2
    assert workers.reusable(wid) is False


def test_a_tasks_verdict_belongs_to_the_finish_it_was_made_for(tmp_path):
    release = threading.Event()
    app, c, asked = app_with(tmp_path, [True, False], release=release)
    act, sw = app.state.activity, app.state.skill_worth
    tid = finished_task(app, "renew my library book online", ["web_search", "web_fetch"])

    async def go():
        first = sw.for_task(act.task(tid, full=True))
        await asyncio.sleep(0.05)
        act.finish_task(tid, "done", answer="Renewed, with the new date.")   # the row closed again meanwhile
        release.set()
        await settle(sw)
        between = act.reusable(tid)
        again = sw.for_task(act.task(tid, full=True))
        await settle(sw)
        return first, between, again

    first, between, again = asyncio.run(go())
    assert first == PENDING and between is None
    assert again == PENDING and len(asked) == 2
    assert act.reusable(tid) is False


def test_the_worth_prompt_is_one_principle_in_english_without_numbers():
    assert not re.search("[가-힣]", WORTH_PROMPT)
    assert not re.search(r"\d", WORTH_PROMPT)
    assert "not by how many" in WORTH_PROMPT


def test_saying_save_as_skill_in_chat_works_for_a_run_judged_not_worth_it(tmp_path):
    app, c, asked = app_with(tmp_path, [False])
    request = "check whether the parcel page is up"
    tid = finished_task(app, request, ["web_fetch"])
    assert judged(c, f"/api/tasks/{tid}")["reusable"] is False

    # (a) the button's route is unchanged: a judgment of "not worth it" blocks neither the draft nor the chat
    assert c.post(f"/api/tasks/{tid}/skill-draft", headers=AUTH).status_code == 202
    for _ in range(100):
        if not app.state.skill_proposals.drafting:
            break
        time.sleep(0.05)

    # (b) the chat path: the model loads propose_skill and the owner's Allow saves the skill
    props = app.state.skill_proposals
    body = json.dumps({"id": "parcel-page-check", "name": "Parcel page check", "description": "Check a parcel page.", "body": BODY})
    scripts = [[ToolCall("c1", "propose_skill", body), Done("tool_calls")], [TextDelta("ok"), Done("stop")]]

    async def fn(provider, request_, **kw):
        for ev in scripts.pop(0):
            yield ev

    async def allow(request_):
        return True

    async def run():
        return [e async for e in run_agent("p", "m", [{"role": "user", "content": request},
                                                       {"role": "assistant", "content": "It is done."},
                                                       {"role": "user", "content": "save that as a skill"}],
                                           skill_tools(props), stream_fn=fn, approve=allow)]

    events = asyncio.run(run())
    result = next(e for e in events if getattr(e, "name", "") == "propose_skill" and hasattr(e, "output"))
    assert "in use from now on" in result.output
    assert props.registry.get("parcel-page-check") is not None


def test_a_job_that_goes_on_after_it_finished_is_judged_again(tmp_path):
    store = Store(str(tmp_path / "kelo.db"))
    clock_now = time.time()

    async def handoff(row, msg, head, once_key=""):
        return None

    host = WorkerHost(start_turn=lambda *a: None, cancel_turn=lambda t: None, handoff=handoff, emit=lambda *a: asyncio.sleep(0),
                      tools=lambda: [])
    workers = Workers(store, host, Limits(), clock=lambda: clock_now)
    wid = "w0002"
    report = json.dumps({"status": "done", "summary": "Renewed.", "at": clock_now})
    store._run("INSERT INTO workers(id, kind, title, task, status, tab, created_at, updated_at, finished_at, report, deadline_at, "
               "minutes, max_steps, token_cap) VALUES(?, 'browser', 'Renew book', 'Renew my book', 'done', 'task:w0002', ?, ?, ?, ?, ?, "
               "60, 200, 1000000)", (wid, clock_now, clock_now, clock_now, report, clock_now + 3600))
    assert workers.set_reusable(wid, True, clock_now) is True
    assert workers.reusable(wid) is True
    assert workers.resume(wid, "", why="test") == (True, "resumed")
    assert workers.reusable(wid) is None
