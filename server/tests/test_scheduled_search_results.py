"""A scheduled run and the addresses its own search listed (owner 2026-11-26, item 22: "로또처럼 하라고 명령한거는 알림없이하고 아닌건
읽기만 적용"). Reading one (web_fetch) asks no card; opening one in the browser (browser_open) still asks, with a card and a push, as
before. A job a scheduled run hands work to (`delegate`, source "worker", parent_source "schedule:<id>") is part of that run: the same
rule. Self-started runs, chat replies and owner-started background jobs are unchanged (test_search_result_fetch.py,
test_search_result_open.py)."""

import asyncio
import json

import httpx

from assistant.agent import Tool
from assistant.providers import Done, TextDelta, ToolCall
from assistant.server import Settings, create_app

from test_search_result_fetch import RESULTS, rig, run, web
from test_search_result_open import opener
from test_server import AUTH, TOKEN, Running
from test_workers import Brain, call, say, until

SCHEDULED = {"task_id": 3, "source": "schedule:7", "unattended": True, "self_started": False, "request": "", "picked": []}
SCHEDULED_JOB = {"task_id": 5, "source": "worker", "parent_source": "schedule:7", "unattended": True, "self_started": False,
                 "request": "", "picked": []}
CHAT_JOB = {**SCHEDULED_JOB, "parent_source": "chat"}
SELF_STARTED = {"task_id": 4, "source": "situation", "unattended": True, "self_started": True, "request": "", "picked": []}
SEARCH = ("web_search", {"query": "이번 회차 당첨번호"})


# ---------------------------------------------------------------------------------------------------------------- the rule (loop + gate)
async def test_a_scheduled_run_reads_listed_addresses_with_no_card():
    gate = rig(SCHEDULED)[1]
    out, asked = await run(gate, web(RESULTS), SEARCH, *[("web_fetch", {"url": u}) for u in RESULTS[:3]])
    assert asked == [] and [r.name for r in out] == ["web_search"] + ["web_fetch"] * 3 and not any(r.is_error for r in out)


async def test_a_scheduled_run_still_asks_to_open_a_listed_address_in_the_browser():
    gate = rig(SCHEDULED)[1]
    out, asked = await run(gate, [*web(RESULTS), opener()], SEARCH, ("web_fetch", {"url": RESULTS[0]}), ("browser_open", {"url": RESULTS[1]}))
    assert [(a.name, a.arguments["url"]) for a in asked] == [("browser_open", RESULTS[1])]


async def test_a_job_a_scheduled_run_handed_off_reads_quietly_and_asks_to_open():
    gate = rig(SCHEDULED_JOB)[1]
    out, asked = await run(gate, [*web(RESULTS), opener()], SEARCH, ("web_fetch", {"url": RESULTS[0]}), ("browser_open", {"url": RESULTS[1]}))
    assert [(a.name, a.arguments["url"]) for a in asked] == [("browser_open", RESULTS[1])]


async def test_a_job_the_owner_started_from_the_chat_opens_a_listed_address_with_no_card():
    gate = rig(CHAT_JOB)[1]
    out, asked = await run(gate, [*web(RESULTS), opener()], SEARCH, ("browser_open", {"url": RESULTS[1]}))
    assert asked == []


async def test_a_self_started_run_is_unchanged():
    gate = rig(SELF_STARTED)[1]
    out, asked = await run(gate, [*web(RESULTS), opener()], SEARCH, ("web_fetch", {"url": RESULTS[0]}), ("browser_open", {"url": RESULTS[1]}))
    assert [a.name for a in asked] == ["browser_open"]


async def test_a_scheduled_run_reading_a_link_no_search_listed_still_asks():
    gate = rig(SCHEDULED)[1]
    pages = {RESULTS[0]: " Results also at https://numbers.unseen-site.com/latest?r=1 today."}
    out, asked = await run(gate, web(RESULTS, pages), SEARCH, ("web_fetch", {"url": RESULTS[0]}),
                           ("web_fetch", {"url": "https://numbers.unseen-site.com/latest?r=1"}))
    assert [a.arguments["url"] for a in asked] == ["https://numbers.unseen-site.com/latest?r=1"]


# ---------------------------------------------------------------------------------------------------------------- the real server
def _script(*calls):
    """The run's model: the next call after each tool result. A request without tools (the server's own judges) gets "done"."""
    async def fn(provider, request, **kw):
        n = sum(1 for m in request.messages if m.get("role") == "tool")
        if request.tools and n < len(calls):
            yield ToolCall(f"c{n}", calls[n][0], json.dumps(calls[n][1]))
            yield Done("tool_calls")
            return
        yield TextDelta("done")
        yield Done("stop")
    return fn


async def _cards(c, want, tries=400):
    for _ in range(tries):
        items = (await c.get("/api/approvals/pending", headers=AUTH)).json()["items"]
        if len(items) >= want:
            return items
        await asyncio.sleep(0.02)
    return (await c.get("/api/approvals/pending", headers=AUTH)).json()["items"]


async def test_a_scheduled_run_reads_a_result_with_no_card_and_asks_with_a_push_to_open_one(tmp_path):
    ran = []

    async def opened(args):
        ran.append(args["url"])
        return "opened"
    tools = [*web(RESULTS), Tool("browser_open", "open", {"type": "object"}, opened, untrusted=True, source="page", trail="web")]
    app = create_app(Settings(token=TOKEN, provider="p", model="m", cdp_host=None, db_path=str(tmp_path / "a.db"), scheduler=False,
                              home_dir=str(tmp_path / "home")),
                     stream_fn=_script(SEARCH, ("web_fetch", {"url": RESULTS[0]}), ("browser_open", {"url": RESULTS[1]})), tools=tools)
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        assert (await c.put("/api/ai-consent", json={"accepted": True})).status_code == 200
        ctx = app.state.appctx
        turn = ctx.start_turn("p", "m", [{"role": "system", "content": "x"}, {"role": "user", "content": "y"}], None, source="schedule:7",
                              title="t", unattended=True, tools_=[t for t in ctx.tools if t.name in ("web_search", "web_fetch", "browser_open")],
                              max_steps=6, tool_scope="schedule:7")
        cards = await _cards(c, 1)
        assert [(x["name"], x["site"]) for x in cards] == [("browser_open", "food.blog-b.com")]   # the read asked nothing
        kinds = [(n["type"], n.get("approval_id")) for n in (await c.get("/api/notifications")).json()["items"]]
        assert ("approval_waiting", cards[0]["approval_id"]) in kinds                                    # the open asks with a push
        await c.post(f"/api/approvals/{cards[0]['approval_id']}", json={"approve": False}, headers=AUTH)
        await asyncio.wait_for(turn.ended.wait(), 10)
        assert ran == []
        assert [n["type"] for n in (await c.get("/api/notifications")).json()["items"]].count("approval_waiting") == 1


async def test_a_job_knows_the_run_that_handed_it_its_work(tmp_path):
    """The running job's turn carries its parent's source (current_turn["parent_source"]): the rule above reads it."""
    seen = []

    def chat(req, n):
        if req.messages[-1].get("role") == "tool":
            return say("맡겼어요.")
        return call("delegate", {"task": "이번 회차 당첨번호를 찾아 비교해", "kind": "research"})

    def worker(req, n):
        from assistant.workers import current_turn
        seen.append(dict(current_turn.get() or {}))
        return call("report", {"status": "done", "summary": "done"})

    app = create_app(Settings(token=TOKEN, provider="p", model="m", cdp_host=None, db_path=str(tmp_path / "a.db"), scheduler=False,
                              home_dir=str(tmp_path / "home")), stream_fn=Brain(chat=chat, worker=worker), with_worker_tools=True)
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        assert (await c.put("/api/ai-consent", json={"accepted": True})).status_code == 200
        ctx = app.state.appctx
        turn = ctx.start_turn("p", "m", [{"role": "system", "content": "x"}, {"role": "user", "content": "y"}], None, source="schedule:7",
                              title="t", unattended=True, tools_=[t for t in ctx.tools if t.name == "delegate"], max_steps=4,
                              tool_scope="schedule:7")
        await asyncio.wait_for(turn.ended.wait(), 10)
        assert await until(lambda: seen)
    assert seen[0]["source"] == "worker" and seen[0]["parent_source"] == "schedule:7"


SELF_STARTED_JOB = {"task_id": 6, "source": "worker", "parent_source": "handoff", "unattended": True, "self_started": True,
                    "request": "", "picked": []}


async def test_a_job_a_self_started_run_handed_off_follows_the_self_started_rule():
    """Its turn is self-started (below), so the rule treats it as one: reads pass, the open goes the card path (and is skipped there)."""
    gate = rig(SELF_STARTED_JOB)[1]
    out, asked = await run(gate, [*web(RESULTS), opener()], SEARCH, ("web_fetch", {"url": RESULTS[0]}), ("browser_open", {"url": RESULTS[1]}))
    assert [a.name for a in asked] == ["browser_open"]


async def test_a_job_a_self_started_run_handed_off_is_self_started_and_asks_nothing(tmp_path):
    """A self-started run (here a recheck) delegates: the job's turn is self-started, so a step that needs the owner's OK is skipped,
    with no card and no push (test_self_started.py), whatever started the parent (the flag travels in workers.parent_self_started)."""
    seen, ran = [], []

    async def fetch(args):
        ran.append(args)
        return "page text"

    def chat(req, n):
        if req.messages[-1].get("role") == "tool":
            return say("맡겼어요.")
        return call("delegate", {"task": "이번 회차 당첨번호를 찾아 비교해", "kind": "research"})

    def worker(req, n):
        from assistant.workers import current_turn
        if n == 0:
            seen.append(dict(current_turn.get() or {}))
            return call("web_fetch", {"url": "https://numbers.unseen-site.com/latest"})
        return call("report", {"status": "done", "summary": "done"})

    tools = [Tool("web_fetch", "Read a page", {"type": "object", "properties": {"url": {"type": "string"}}}, fetch, requires_approval=True)]
    app = create_app(Settings(token=TOKEN, provider="p", model="m", cdp_host=None, db_path=str(tmp_path / "a.db"), scheduler=False,
                              home_dir=str(tmp_path / "home")), stream_fn=Brain(chat=chat, worker=worker), tools=tools, with_worker_tools=True)
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        assert (await c.put("/api/ai-consent", json={"accepted": True})).status_code == 200
        ctx = app.state.appctx
        turn = ctx.start_turn("p", "m", [{"role": "system", "content": "x"}, {"role": "user", "content": "y"}], None, source="recheck",
                              title="t", unattended=True, tools_=[t for t in ctx.tools if t.name == "delegate"], max_steps=4,
                              tool_scope="recheck")
        assert turn.self_started is True
        await asyncio.wait_for(turn.ended.wait(), 10)

        async def job_done():
            items = (await c.get("/api/workers")).json()["items"]
            return items and items[0]["status"] not in ("running", "queued")
        for _ in range(400):
            assert (await c.get("/api/approvals/pending", headers=AUTH)).json()["items"] == []
            if seen and await job_done():
                break
            await asyncio.sleep(0.02)
        kinds = [n["type"] for n in (await c.get("/api/notifications")).json()["items"]]
    assert seen and seen[0]["source"] == "worker" and seen[0]["self_started"] is True
    assert ran == [] and "approval_waiting" not in kinds


# ------------------------------------------------------------------------------------- the column on an existing database
def test_an_old_workers_table_gains_parent_self_started_on_start(tmp_path):
    """workers.parent_self_started is added by the existing migration path (Workers.__init__), so a database made before it keeps
    working: the column appears with default 0 (a job of an old row is not self-started, as on main)."""
    import sqlite3

    from assistant.store import Store
    from assistant.workers import WorkerHost, Workers

    path = str(tmp_path / "old.db")
    host = WorkerHost(start_turn=lambda *a: None, cancel_turn=lambda t: None, handoff=None, emit=None, tools=lambda: [])
    Workers(Store(path), host, resume_on_start=False)   # a fresh database, the current schema
    raw = sqlite3.connect(path)
    raw.execute("ALTER TABLE workers DROP COLUMN parent_self_started")   # what an older database looks like
    raw.commit()
    assert "parent_self_started" not in {r[1] for r in raw.execute("PRAGMA table_info(workers)")}
    raw.close()

    Workers(Store(path), host, resume_on_start=False)   # the start that upgrades it
    cols = {r[1]: r for r in sqlite3.connect(path).execute("PRAGMA table_info(workers)")}
    assert "parent_self_started" in cols
    assert str(cols["parent_self_started"][4]) == "0" and cols["parent_self_started"][3] == 1   # NOT NULL DEFAULT 0
