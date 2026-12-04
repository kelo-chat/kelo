"""The app's own id for a message (client_message_id, talk_once.py): the same id never makes a second message or a second turn, a resend
after a lost answer finds the first one, and GET /api/messages/by-client-id/{id} says what became of it. Through the real routes."""

from __future__ import annotations

import asyncio

import httpx

from assistant.providers import Done, TextDelta, Usage
from assistant.server import create_app

from test_server import AUTH, Running, follow, settings

ID = "3f2a9c1e-5b7d-4e21-9a0c-1d2e3f4a5b6c"


def model(reply: str = "ok", gate: asyncio.Event | None = None, calls: list | None = None):
    async def fn(provider, request, **kw):
        if calls is not None:
            calls.append(1)
        if gate is not None:
            await gate.wait()
        yield TextDelta(reply)
        yield Usage(1, 1)
        yield Done("stop")
    return fn


def app_of(tmp_path, fn):
    return create_app(settings(db_path=str(tmp_path / "t.db")), tools=[], stream_fn=fn)


async def test_the_same_id_after_the_reply_finished_is_answered_again_and_makes_nothing_new(tmp_path):
    calls: list = []
    async with Running(app_of(tmp_path, model(calls=calls))) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        first = (await c.post("/api/turns", json={"text": "hello", "client_message_id": ID})).json()
        assert first["id"] and "again" not in first
        await follow(c, first["id"])
        second = (await c.post("/api/turns", json={"text": "hello", "client_message_id": ID})).json()
        assert second["again"] is True and second["state"] == "done" and second["id"] == "" and second["message_id"]
        rows = (await c.get("/api/messages")).json()
        assert [m["role"] for m in rows] == ["user", "assistant"] and len(calls) == 1


async def test_the_same_id_while_the_reply_runs_gives_the_same_turn(tmp_path):
    gate = asyncio.Event()
    async with Running(app_of(tmp_path, model(gate=gate))) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        first = (await c.post("/api/turns", json={"text": "hello", "client_message_id": ID})).json()
        second = (await c.post("/api/turns", json={"text": "hello", "client_message_id": ID})).json()
        assert second["again"] is True and second["state"] == "running" and second["id"] == first["id"]
        gate.set()
        await follow(c, first["id"])
        assert [m["role"] for m in (await c.get("/api/messages")).json()] == ["user", "assistant"]


async def test_two_posts_at_once_with_one_id_make_one_message_and_one_turn(tmp_path):
    calls: list = []
    async with Running(app_of(tmp_path, model(calls=calls))) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        a, b = await asyncio.gather(c.post("/api/turns", json={"text": "hello", "client_message_id": ID}),
                                    c.post("/api/turns", json={"text": "hello", "client_message_id": ID}))
        ja, jb = a.json(), b.json()
        assert sorted([bool(ja.get("again")), bool(jb.get("again"))]) == [False, True]
        turn = ja["id"] or jb["id"]
        await follow(c, turn)
        assert [m["role"] for m in (await c.get("/api/messages")).json()] == ["user", "assistant"] and len(calls) == 1


async def test_a_lookup_during_the_first_post_says_pending(tmp_path):
    """A slow secret judge holds the first POST; a resend meanwhile waits for it and a lookup says pending."""
    async with Running(app_of(tmp_path, model())) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        talk_once = srv.server.config.app.state.talk_once
        async with talk_once.hold(ID):
            got = (await c.get(f"/api/messages/by-client-id/{ID}")).json()
            assert got == {"stored": False, "pending": True, "message_id": None, "turn_id": "", "state": ""}
        assert (await c.get(f"/api/messages/by-client-id/{ID}")).json()["pending"] is False


async def test_a_resend_waits_for_the_first_post_of_the_same_id_before_it_decides(tmp_path):
    """While the first POST is still being prepared (the secret judge is awaited before the message is stored) a resend waits for it."""
    async with Running(app_of(tmp_path, model())) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        talk_once = srv.server.config.app.state.talk_once
        async with talk_once.hold(ID):
            waiting = asyncio.create_task(c.post("/api/turns", json={"text": "hello", "client_message_id": ID}))
            await asyncio.sleep(0.4)
            assert not waiting.done()                                       # held: it did not go ahead on its own
        got = (await waiting).json()
        assert got["id"]
        await follow(c, got["id"])


async def test_talk_with_a_stored_id_sends_one_already_sent_event_and_does_not_touch_the_first_turn(tmp_path):
    gate = asyncio.Event()
    calls: list = []
    async with Running(app_of(tmp_path, model(gate=gate, calls=calls))) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        first = (await c.post("/api/turns", json={"text": "hello", "client_message_id": ID})).json()
        async with c.stream("POST", "/api/talk", json={"text": "hello", "client_message_id": ID}) as r:
            events = [line async for line in r.aiter_lines() if line.startswith("data: ")]
        assert len(events) == 1 and '"already_sent"' in events[0] and first["id"] in events[0] and '"running"' in events[0]
        gate.set()
        done = await follow(c, first["id"])
        assert any(e.get("type") == "done" for e in done) and len(calls) == 1                  # the first turn was not cancelled


async def test_the_lookup_says_what_became_of_the_message_and_never_404s(tmp_path):
    gate = asyncio.Event()
    async with Running(app_of(tmp_path, model(gate=gate))) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        nothing = await c.get(f"/api/messages/by-client-id/{ID}")
        assert nothing.status_code == 200 and nothing.json() == {"stored": False, "pending": False, "message_id": None, "turn_id": "", "state": ""}
        first = (await c.post("/api/turns", json={"text": "hello", "client_message_id": ID})).json()
        running = (await c.get(f"/api/messages/by-client-id/{ID}")).json()
        assert running["stored"] is True and running["turn_id"] == first["id"] and running["state"] == "running" and running["message_id"]
        gate.set()
        await follow(c, first["id"])
        done = (await c.get(f"/api/messages/by-client-id/{ID}")).json()
        assert done["stored"] is True and done["state"] == "done" and done["turn_id"] == "" and done["message_id"] == running["message_id"]
        assert (await c.get("/api/messages/by-client-id/short")).status_code == 422
        assert (await c.get("/api/messages/by-client-id/bad id with spaces!!")).status_code in (404, 422)
    async with Running(app_of(tmp_path / "x" if False else tmp_path, model())) as srv2, httpx.AsyncClient(base_url=srv2.url) as bare:
        assert (await bare.get(f"/api/messages/by-client-id/{ID}")).status_code == 401


async def test_a_refused_message_stores_nothing_and_the_same_id_goes_through_afterwards(tmp_path):
    key = "sk-ant-api03-" + "a" * 60
    async with Running(app_of(tmp_path, model())) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        refused = await c.post("/api/turns", json={"text": f"my key is {key}", "client_message_id": ID})
        assert refused.status_code == 409
        assert (await c.get(f"/api/messages/by-client-id/{ID}")).json()["stored"] is False
        ok = (await c.post("/api/turns", json={"text": "hello", "client_message_id": ID})).json()
        assert ok["id"] and "again" not in ok
        await follow(c, ok["id"])


async def test_without_an_id_two_posts_make_two_turns_and_a_delivery_key_does_not_collide(tmp_path):
    async with Running(app_of(tmp_path, model())) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        a = (await c.post("/api/turns", json={"text": "one"})).json()
        await follow(c, a["id"])
        b = (await c.post("/api/turns", json={"text": "one"})).json()
        await follow(c, b["id"])
        assert a["id"] != b["id"] and len([m for m in (await c.get("/api/messages")).json() if m["role"] == "user"]) == 2
        store = srv.server.config.app.state.store
        store.add_message("assistant", "a delivery", once_key=ID)                          # a delivery whose key equals an app id
        mine = (await c.post("/api/turns", json={"text": "hello", "client_message_id": ID})).json()
        assert mine["id"] and "again" not in mine                                            # stored as talk:<id>: no collision
        await follow(c, mine["id"])


async def test_after_the_chat_is_cleared_the_same_id_starts_a_new_message(tmp_path):
    async with Running(app_of(tmp_path, model())) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        first = (await c.post("/api/turns", json={"text": "hello", "client_message_id": ID})).json()
        await follow(c, first["id"])
        assert (await c.delete("/api/messages")).status_code == 200
        assert (await c.get(f"/api/messages/by-client-id/{ID}")).json()["stored"] is False
        again = (await c.post("/api/turns", json={"text": "hello", "client_message_id": ID})).json()
        assert again["id"] and "again" not in again
        await follow(c, again["id"])


async def failing_second_screen(monkeypatch):
    from assistant import secret_guard
    real = secret_guard.screen
    boom = {"on": True, "n": 0}

    async def screen(*a, **k):
        boom["n"] += 1
        if boom["on"] and boom["n"] % 2 == 0:   # the second call of a send is the one awaited after the message is stored (the first is the 409 check)
            raise RuntimeError("the judge fell over")
        return await real(*a, **k)
    monkeypatch.setattr(secret_guard, "screen", screen)
    return boom


async def test_a_step_that_raises_after_the_message_is_stored_keeps_it_and_the_repeat_starts_its_turn(tmp_path, monkeypatch):
    """A stored message is never deleted. A send that failed before any turn started leaves the message stored with no turn; the lookup says
    so, and the same id sent again starts the turn for that stored message: one message, one turn."""
    boom = await failing_second_screen(monkeypatch)
    calls: list = []
    async with Running(app_of(tmp_path, model(calls=calls))) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        body = {"text": "hello", "client_message_id": ID, "secrets": "allow"}
        try:
            assert (await c.post("/api/turns", json=body)).status_code >= 500
        except httpx.HTTPError:
            pass
        look = (await c.get(f"/api/messages/by-client-id/{ID}")).json()
        assert look["stored"] is True and look["started"] is False and look["state"] == "not_started" and look["turn_id"] == ""
        rows = (await c.get("/api/messages")).json()
        assert [(m["role"], m["client_message_id"]) for m in rows] == [("user", ID)] and calls == []          # kept; no turn ran
        boom["on"] = False
        again = (await c.post("/api/turns", json=body)).json()
        assert again["id"] and "again" not in again
        await follow(c, again["id"])
        assert [m["role"] for m in (await c.get("/api/messages")).json()] == ["user", "assistant"] and len(calls) == 1
        done = (await c.get(f"/api/messages/by-client-id/{ID}")).json()
        assert done["stored"] is True and done["started"] is True and done["state"] == "done"
        third = (await c.post("/api/turns", json=body)).json()
        assert third["again"] is True and len(calls) == 1


async def test_a_start_that_raises_after_the_turn_exists_never_deletes_the_message(tmp_path, monkeypatch):
    """The review's F1: started() raising after start_turn made the turn used to delete the stored message while the model ran."""
    calls: list = []
    app = app_of(tmp_path, model(calls=calls))
    activity = app.state.appctx.activity
    real = activity.set_resume
    n = {"i": 0}

    def flaky(*a, **k):
        n["i"] += 1
        if n["i"] == 1:
            raise RuntimeError("the resume spec could not be kept")
        return real(*a, **k)
    monkeypatch.setattr(activity, "set_resume", flaky)
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        body = {"text": "hello", "client_message_id": ID}
        try:
            assert (await c.post("/api/turns", json=body)).status_code >= 500
        except httpx.HTTPError:
            pass
        for _ in range(100):
            if calls:
                break
            await asyncio.sleep(0.05)
        assert calls                                                                   # the turn did start: the model runs
        look = (await c.get(f"/api/messages/by-client-id/{ID}")).json()
        assert look["stored"] is True and look["started"] is True                      # kept, and marked as started
        assert [m["role"] for m in (await c.get("/api/messages")).json()][0] == "user"
        again = (await c.post("/api/turns", json=body)).json()
        assert again["again"] is True                                                  # no second message, no second turn
        await asyncio.sleep(0.5)
        users = [m for m in (await c.get("/api/messages")).json() if m["role"] == "user"]
        assert len(users) == 1 and len(calls) == 1


async def test_the_messages_list_carries_the_client_id_of_the_owners_own_messages(tmp_path):
    async with Running(app_of(tmp_path, model())) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        first = (await c.post("/api/turns", json={"text": "hello", "client_message_id": ID})).json()
        await follow(c, first["id"])
        other = (await c.post("/api/turns", json={"text": "hello"})).json()           # the same text, no id (another phone, a typed message)
        await follow(c, other["id"])
        rows = (await c.get("/api/messages")).json()
        users = [m for m in rows if m["role"] == "user"]
        assert [m["client_message_id"] for m in users] == [ID, None]
        assert all(m["client_message_id"] is None for m in rows if m["role"] != "user") and all("once_key" not in m for m in rows)
