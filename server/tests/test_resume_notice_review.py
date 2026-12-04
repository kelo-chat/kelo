"""Revision 5 review cases (Kelo Bot): a repeat of a stored message whose turn never started is answered from the stored record.

The turn of a known once id is built from what was stored with that message (its text, files, answers, the notes and the open chat step
the first attempt consumed), never from the repeat's body. These run through the real routes with a scripted model."""
from __future__ import annotations

import asyncio

import httpx
from test_server import AUTH, Running, follow
from test_talk_once import app_of, model, failing_second_screen, ID
from test_talk_once_plan import Recorder
from test_tapped_not_owner import make_app


async def first_fails(c, body, boom):
    try:
        r = await c.post("/api/turns", json=body)
        assert r.status_code >= 500
    except httpx.HTTPError:
        pass
    boom["on"] = False


async def test_different_body_on_repeat(tmp_path, monkeypatch):
    rec = Recorder()
    app = make_app(tmp_path, rec)
    boom = await failing_second_screen(monkeypatch)
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        await first_fails(c, {"text": "FIRST words", "client_message_id": ID, "secrets": "allow"}, boom)
        got = (await c.post("/api/turns", json={"text": "SECOND words", "client_message_id": ID, "secrets": "allow"})).json()
        await follow(c, got["id"])
        rows = (await c.get("/api/messages")).json()
        assert [m["content"] for m in rows if m["role"] == "user"] == ["FIRST words"]
        assert "FIRST words" in rec.tail()
        assert "SECOND" not in rec.tail()


async def test_two_repeats_race(tmp_path, monkeypatch):
    calls = []
    app = app_of(tmp_path, model(calls=calls))
    boom = await failing_second_screen(monkeypatch)
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        body = {"text": "hello", "client_message_id": ID, "secrets": "allow"}
        await first_fails(c, body, boom)
        a, b = await asyncio.gather(c.post("/api/turns", json=body), c.post("/api/turns", json=body))
        ja, jb = a.json(), b.json()
        assert sorted([bool(ja.get("again")), bool(jb.get("again"))]) == [False, True]
        await follow(c, ja["id"] or jb["id"])
        assert len(calls) == 1
        assert [m["role"] for m in (await c.get("/api/messages")).json()] == ["user", "assistant"]


async def test_repeat_after_restart_and_other_after_done(tmp_path, monkeypatch):
    calls = []
    boom = await failing_second_screen(monkeypatch)
    body = {"text": "hello", "client_message_id": ID, "secrets": "allow"}
    async with Running(app_of(tmp_path, model(calls=calls))) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        await first_fails(c, body, boom)
    async with Running(app_of(tmp_path, model(calls=calls))) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        got = (await c.post("/api/turns", json=body)).json()
        await follow(c, got["id"])
        assert len(calls) == 1
    async with Running(app_of(tmp_path, model(calls=calls))) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        got = (await c.post("/api/turns", json={**body, "text": "other"})).json()
        assert got["again"] and len(calls) == 1
        assert [m["role"] for m in (await c.get("/api/messages")).json()] == ["user", "assistant"]


async def test_talk_route_repeat_of_stored_no_turn(tmp_path, monkeypatch):
    calls = []
    boom = await failing_second_screen(monkeypatch)
    body = {"text": "hello", "client_message_id": ID, "secrets": "allow"}
    async with Running(app_of(tmp_path, model(calls=calls))) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        await first_fails(c, body, boom)
        async with c.stream("POST", "/api/talk", json=body) as r:
            ev = [line async for line in r.aiter_lines() if line.startswith("data: ")]
        assert ev, "the talk route answered nothing"
        assert len(calls) == 1
        assert [m["role"] for m in (await c.get("/api/messages")).json()] == ["user", "assistant"]


async def test_repeat_with_an_oversized_body_is_answered_from_the_stored_turn(tmp_path, monkeypatch):
    """The repeat's body is not used for a stored id: an oversized body under the same id starts the stored turn with the stored text."""
    calls = []
    boom = await failing_second_screen(monkeypatch)
    async with Running(app_of(tmp_path, model(calls=calls))) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        await first_fails(c, {"text": "hello", "client_message_id": ID, "secrets": "allow"}, boom)
        r = await c.post("/api/turns", json={"text": "word " * 2_000_000, "client_message_id": ID, "secrets": "allow"})
        assert r.status_code == 200, r.status_code
        await follow(c, r.json()["id"])
        rows = (await c.get("/api/messages")).json()
        assert [m["content"] for m in rows if m["role"] == "user"] == ["hello"]
        assert len(calls) == 1


async def test_attachments_on_repeat(tmp_path, monkeypatch):
    from test_chat_attachments import app_for
    boom = await failing_second_screen(monkeypatch)
    async with Running(app_for(tmp_path)) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH, timeout=30) as c:
        a = (await c.put("/api/uploads/a.pdf", content=b"%PDF-1.4\n%%EOF\n")).json()["path"]
        b = (await c.put("/api/uploads/b.pdf", content=b"%PDF-1.4\n%%EOF\n")).json()["path"]
        body = {"text": "hi", "client_message_id": ID, "secrets": "allow", "attachments": [{"path": a}, {"path": b}]}
        await first_fails(c, body, boom)
        rows = (await c.get("/api/messages")).json()
        assert [x["name"] for x in rows[0]["attachments"]] == ["a.pdf", "b.pdf"]
        got = (await c.post("/api/turns", json={**body, "attachments": [{"path": a}]})).json()
        ev = await follow(c, got["id"])
        assert [x["name"] for x in ev[0]["attachments"]] == ["a.pdf", "b.pdf"]
        rows = (await c.get("/api/messages")).json()
        assert [x["name"] for x in rows[0]["attachments"]] == ["a.pdf", "b.pdf"]
        got = (await c.post("/api/turns", json={**body, "attachments": []})).json()
        assert got["again"] is True


async def test_notes_taken_by_a_failed_first_attempt_reach_the_repeat(tmp_path, monkeypatch):
    """The fill-in note the first attempt took before its turn failed to start is kept with the message: the repeat's turn has it, and the
    repeat does not take it again (the note is taken once)."""
    from assistant import server as server_mod
    from assistant.secret_requests import SecretRequests
    taken = {"n": 0}

    def take(self):
        taken["n"] += 1
        return "NOTE-FROM-CARD" if taken["n"] == 1 else ""
    monkeypatch.setattr(SecretRequests, "take_notes", take)
    real_run = server_mod.run_turn
    fail = {"on": True}

    def run(*a, **k):
        if fail["on"]:
            fail["on"] = False
            raise RuntimeError("the turn did not start")
        return real_run(*a, **k)
    monkeypatch.setattr(server_mod, "run_turn", run)
    rec = Recorder()
    app = make_app(tmp_path, rec)
    body = {"text": "hello", "client_message_id": ID, "secrets": "allow"}
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        try:
            r = await c.post("/api/turns", json=body)
            assert r.status_code >= 500
        except httpx.HTTPError:
            pass
        got = (await c.post("/api/turns", json=body)).json()
        await follow(c, got["id"])
    assert taken["n"] == 1
    assert "NOTE-FROM-CARD" in rec.tail()


async def test_an_open_step_of_a_stopped_reply_is_told_to_the_next_reply_once(tmp_path):
    """R6 should-fix (open_step path): a reply stopped while its tool step had no result leaves that step open; the next reply is told
    once (open_steps "chat", kept with the message), and the reply after it is not told again."""
    from assistant.agent import Tool
    from assistant.providers import Done, TextDelta, ToolCall
    from assistant.server import create_app
    from test_server import settings
    started = asyncio.Event()
    never = asyncio.Event()
    seen: list = []

    async def slow(args):
        started.set()
        await never.wait()
        return "late"

    async def fn(provider, request, **kw):
        seen.append(request)
        if len(seen) == 1:
            yield ToolCall("s1", "slow_lookup", "{}")
            yield Done("tool_use")
        else:
            yield TextDelta("ok")
            yield Done("stop")

    def last_user(request) -> str:
        return next(m["content"] for m in reversed(request.messages) if m.get("role") == "user")

    tool = Tool("slow_lookup", "look it up", {"type": "object"}, slow)
    app = create_app(settings(db_path=str(tmp_path / "o.db")), tools=[tool], stream_fn=fn)
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        first = (await c.post("/api/turns", json={"text": "look it up"})).json()
        await asyncio.wait_for(started.wait(), 10)
        await c.delete(f"/api/turns/{first['id']}")
        for _ in range(100):
            if not (await c.get("/api/agent/status")).json().get("running"):
                break
            await asyncio.sleep(0.1)
        second = (await c.post("/api/turns", json={"text": "and now?"})).json()
        await follow(c, second["id"])
        third = (await c.post("/api/turns", json={"text": "one more"})).json()
        await follow(c, third["id"])
    told = last_user(seen[1])
    assert "stopped before" in told and "slow_lookup" in told, told
    assert "stopped before" not in last_user(seen[2]), last_user(seen[2])
