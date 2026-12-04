"""A repeat of a client id whose message is stored but never got a turn builds the turn from what the FIRST attempt decided before the store
(review G2, p-app-resume-notice): nothing decided before the store is decided again, and nothing is counted twice. Each case runs a control
(no failure) and a run whose first attempt fails after the store and is sent again, and compares what the model was given."""

from __future__ import annotations

import asyncio
import json

import httpx

from assistant.agent import Tool
from assistant.providers import Done, TextDelta, ToolCall

from test_offer_on_yes import probe_tool, probing, users
from test_server import AUTH, Running, follow
from test_talk_once import failing_second_screen
from test_tapped_not_owner import make_app, seed_question

CID = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"


class Recorder:
    """A scripted model that answers "ok" and keeps every request it was given (the last user message is what the turn was built from)."""

    def __init__(self):
        self.seen = []

    async def __call__(self, provider, request, **kw):
        self.seen.append(request)
        yield TextDelta("ok")
        yield Done("stop")

    def tail(self):
        return next(m["content"] for m in reversed(self.seen[0].messages) if m.get("role") == "user")


async def send(c, body, *, fail, boom=None):
    """The send: once when `fail` is false, else a first attempt that fails after the store and a repeat. Returns the turn's id."""
    if not fail:
        return (await c.post("/api/turns", json=body)).json()["id"]
    try:
        assert (await c.post("/api/turns", json=body)).status_code >= 500
    except httpx.HTTPError:
        pass
    boom["on"] = False
    got = (await c.post("/api/turns", json=body)).json()
    assert "again" not in got and got["id"]
    return got["id"]


# ---- a plain typed message ----------------------------------------------------------------------------------------------------------
async def typed(tmp_path, monkeypatch, fail):
    model = Recorder()
    app = make_app(tmp_path, model)
    boom = await failing_second_screen(monkeypatch) if fail else None
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        await follow(c, await send(c, {"text": "hello there", "client_message_id": CID, "secrets": "allow"}, fail=fail, boom=boom))
        count = app.state.store.meta("first_chat_owner_messages")
        row = users(app)[-1]
    return model.tail(), count, row["author"]


async def test_a_typed_message_repeated_is_the_same_turn_and_counts_once(tmp_path, monkeypatch):
    (tmp_path / "a").mkdir(); (tmp_path / "b").mkdir()
    assert await typed(tmp_path / "b", monkeypatch, True) == await typed(tmp_path / "a", monkeypatch, False)


# ---- a quick reply tapped after a question whose run had read outside text -----------------------------------------------------------
async def tapped_after_outside(tmp_path, monkeypatch, fail):
    seen, calls = [], []
    app = make_app(tmp_path, probing(seen, calls), [probe_tool(seen)])
    seed_question(app, owner_msg=0, extra={"asker": {"runs": ["r1"], "outside": True}})
    boom = await failing_second_screen(monkeypatch) if fail else None
    body = {"text": "Work", "answers": [{"question": 0, "value": "Work"}], "client_message_id": CID, "secrets": "allow"}
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        await follow(c, await send(c, body, fail=fail, boom=boom))
    return (seen[0]["owner_request"], seen[0]["asked_in_chat"], seen[0]["turn"].get("owner_message"), users(app)[-1]["author"])


async def test_a_tap_after_outside_text_repeated_asks_as_the_first_attempt_would_have(tmp_path, monkeypatch):
    (tmp_path / "a").mkdir(); (tmp_path / "b").mkdir()
    control = await tapped_after_outside(tmp_path / "a", monkeypatch, False)
    again = await tapped_after_outside(tmp_path / "b", monkeypatch, True)
    assert control == again and control[0] is False and control[3] == "tapped"      # Kelo's wording, outside text read: the card still asks


# ---- the owner's answer to the idle question about a held screen ---------------------------------------------------------------------
async def hold_answer(tmp_path, monkeypatch, fail):
    import assistant.server as server_mod
    from assistant.hold_asks import HoldAsker
    made = []

    class Capturing(HoldAsker):
        def __init__(self, *a, **k):
            super().__init__(*a, **k)
            made.append(self)
    monkeypatch.setattr(server_mod, "HoldAsker", Capturing)

    class Holds:
        def keep(self, key):
            pass

        def asked(self, key):
            pass

    class Source:
        kind, holds = "browser", Holds()

        def __init__(self):
            self.released = []

        async def release(self, key):
            self.released.append(key)

        def where(self, key):
            return "the browser tab"
    model = Recorder()
    app = make_app(tmp_path, model, [])
    asker, source = made[-1], Source()
    mid = app.state.store.add_message("assistant", "Still using the screen?")
    labels = ["Hand it back", "Keep it"]
    app.state.goal_book.attach_replies(mid, [{"question": "", "options": labels}], None)
    asker.open["tab-1"] = (mid, source)
    boom = await failing_second_screen(monkeypatch) if fail else None
    body = {"text": labels[0], "answers": [{"question": 0, "value": labels[0]}], "client_message_id": CID, "secrets": "allow"}
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        await follow(c, await send(c, body, fail=fail, boom=boom))
    return source.released, "tab-1" in asker.open, model.tail()


async def test_a_hold_answer_repeated_still_hands_the_screen_back_once(tmp_path, monkeypatch):
    (tmp_path / "a").mkdir(); (tmp_path / "b").mkdir()
    control = await hold_answer(tmp_path / "a", monkeypatch, False)
    again = await hold_answer(tmp_path / "b", monkeypatch, True)
    assert control[0] == ["tab-1"] and control[1] is False
    assert again == control                                                          # released once, closed, and the model told the same


# ---- the Continue button after a restart ---------------------------------------------------------------------------------------------
async def continue_tap(tmp_path, monkeypatch, fail):
    from test_resume import Model, RESTARTED, _last_with_replies, app_for, last_user, tasks, until
    m1 = Model("block")
    async with Running(app_for(tmp_path, m1)) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        await c.post("/api/turns", json={"text": "항공권 세 곳 비교해줘"})
        await until(lambda: m1.started.is_set())
        old_id = (await tasks(c))[0]["id"]
    m2 = Model("ok", reply="이어서 할게요.")
    boom = await failing_second_screen(monkeypatch) if fail else None
    async with Running(app_for(tmp_path, m2)) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        msgs = await until(lambda: _last_with_replies(c))
        label = msgs[-1]["replies"]["questions"][0]["options"][0]
        body = {"text": label, "client_message_id": CID, "secrets": "allow"}
        await follow(c, await send(c, body, fail=fail, boom=boom))
        items = await tasks(c)
        old = next(t for t in items if t["id"] == old_id)
        note = last_user(m2.seen[0])
    return RESTARTED in note, note.replace(label, "<label>"), old["status"], bool(old["resumed_as"])


async def test_a_continue_tap_repeated_goes_on_with_the_cut_off_turn(tmp_path, monkeypatch):
    (tmp_path / "a").mkdir(); (tmp_path / "b").mkdir()
    control = await continue_tap(tmp_path / "a", monkeypatch, False)
    again = await continue_tap(tmp_path / "b", monkeypatch, True)
    assert control[0] is True and again == control


async def typed_with_probe(tmp_path, monkeypatch, fail):
    seen, calls = [], []
    app = make_app(tmp_path, probing(seen, calls), [probe_tool(seen)])
    boom = await failing_second_screen(monkeypatch) if fail else None
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        await follow(c, await send(c, {"text": "please look", "client_message_id": CID, "secrets": "allow"}, fail=fail, boom=boom))
    t = seen[0]["turn"]
    return seen[0]["owner_request"], seen[0]["asked_in_chat"], t.get("owner_message"), t.get("source")


async def test_a_typed_message_repeated_is_still_the_owners_own_words(tmp_path, monkeypatch):
    (tmp_path / "a").mkdir(); (tmp_path / "b").mkdir()
    control = await typed_with_probe(tmp_path / "a", monkeypatch, False)
    again = await typed_with_probe(tmp_path / "b", monkeypatch, True)
    assert control == again and control[2]                 # the owner's own message is this turn's owner message (not 0)
