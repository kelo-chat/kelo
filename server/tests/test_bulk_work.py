"""Long work the user asked for never just dies at a step budget, and a reply never shows an exception's text.

- a chat reply that runs out of steps while it gets somewhere hands the rest to a background job, which goes on in stretches (each
  with a fresh budget) until the whole 150-item job is done, with no action from the user;
- a run going in circles (the same failing step again) stops with a plain line, in the chat and in a job;
- a model that ran tools but never wrote an answer ends with a translated line and a Continue button; a crash shows the user's words.
Fake model only."""

import asyncio
import time

import httpx
import pytest

import json

from assistant import i18n
from assistant.agent import Tool
from assistant.payment_pins import ApprovedPayment
from assistant.providers import Done, TextDelta
from assistant.server import LEFT_BACKGROUND, NO_ANSWER_LINE, STEP_LIMIT_BACKGROUND, STEP_LIMIT_STOPPED, create_app
from assistant.tools.browser import browser_owner
from assistant.workers import NO_PROGRESS, current_turn

from test_agent_profile import app_settings
from test_server import AUTH, Running, follow
from test_turn_receipt import HOST, NOTE_START, WARNING, note_seen
from test_workers import Brain, call, delegating, one_worker, say, until, worker_list

ITEMS = 150


def no_tools(req):
    return not req.tools


async def _budgeted(app, request, lang="ko"):
    """A chat turn with its own step budget (6), started directly in the owner's language: the chat's events are collected and the
    turn is waited for."""
    events: list[dict] = []
    ctx = app.state.appctx
    msgs = [{"role": "system", "content": "x"}, {"role": "user", "content": request}]
    tok = i18n.use(lang)
    try:
        turn = ctx.start_turn("p", "m", msgs, lambda item: events.append(item) if item else None, source="chat", title="t",
                              unattended=False, tools_=ctx.tools, max_steps=6)
    finally:
        i18n.reset(tok)
    await asyncio.wait_for(turn.ended.wait(), 60)
    return events


async def test_a_150_item_job_runs_to_the_end_across_stretches_with_no_user_action(tmp_path):
    handled: list[int] = []

    async def handle(args):
        i = int(args["item"])
        if i not in handled:
            handled.append(i)
        return f"item {i} done"

    def worker(req, n):
        if len(handled) >= ITEMS:
            return call("report", {"status": "done", "summary": f"{ITEMS}개 모두 했어요."}, cid=f"r{n}")
        return call("handle_item", {"item": len(handled)}, cid=f"w{n}")

    brain = Brain(chat=delegating({"task": "150개 전부 처리해줘", "kind": "general"}), worker=worker,
                  handoff=lambda r, n: say("모두 끝났어요."))
    tools = [Tool("handle_item", "x", {"type": "object"}, handle)]
    app = create_app(app_settings(tmp_path, worker_steps=40), tools=tools, stream_fn=brain, with_worker_tools=True)
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers={**AUTH, "Accept-Language": "ko"}) as c:
        events = await follow(c, (await c.post("/api/turns", json={"text": "150개 전부 처리해줘"})).json()["id"])
        assert not [e for e in events if e["type"] == "step_limit"]
        assert not [e for e in events if e["type"] == "error"] and events[-1]["type"] == "done"
        assert not [e for e in events if e["type"] == "replies"]          # nothing to press: it goes on by itself
        w = await one_worker(c)
        done = await until(lambda: one_worker(c, "done"), tries=3000)
        assert sorted(handled) == list(range(ITEMS))
        detail = (await c.get(f"/api/workers/{done['id']}")).json()
        assert detail["segments"] > 3                                     # several stretches, each with a fresh budget
        assert detail["report"]["summary"] == f"{ITEMS}개 모두 했어요."
        assert not (await c.get("/api/approvals/pending")).json().get("items")


async def test_a_long_chat_reply_goes_past_thirty_steps_without_a_job(tmp_path):
    handled: list[int] = []

    async def handle(args):
        handled.append(int(args["item"]))
        return f"item {args['item']} done"

    def chat(req, n):
        if no_tools(req) or len(handled) >= 45:
            return say("다 했어요.")
        return call("handle_item", {"item": len(handled)}, cid=f"c{n}")

    tools = [Tool("handle_item", "x", {"type": "object"}, handle)]
    app = create_app(app_settings(tmp_path), tools=tools, stream_fn=Brain(chat=chat), with_worker_tools=True)
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers={**AUTH, "Accept-Language": "ko"}) as c:
        events = await follow(c, (await c.post("/api/turns", json={"text": "45개 처리해줘"})).json()["id"])
        assert not [e for e in events if e["type"] == "step_limit"]
        assert (await c.get("/api/workers")).json()["items"] == []
        assert handled == list(range(45))
        assert "".join(e["text"] for e in events if e["type"] == "text") == "다 했어요."
        assert events[-1]["type"] == "done"


async def test_a_reply_going_in_circles_stops_with_a_plain_line_and_continue(tmp_path):
    async def broken(args):
        raise RuntimeError("the button is not there")

    def chat(req, n):
        return say("같은 버튼이 계속 안 눌려요.") if no_tools(req) else call("press", {"what": "same"}, cid=f"c{n}")

    tools = [Tool("press", "x", {"type": "object"}, broken)]
    app = create_app(app_settings(tmp_path, worker_steps=40), tools=tools, stream_fn=Brain(chat=chat), with_worker_tools=True)
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers={**AUTH, "Accept-Language": "ko"}) as c:
        events = await follow(c, (await c.post("/api/turns", json={"text": "눌러줘"})).json()["id"])
        limit = next(e for e in events if e["type"] == "step_limit")
        assert limit["next"] == "stopped" and limit["progress"] == 0 and "job_id" not in limit
        text = "".join(e["text"] for e in events if e["type"] == "text")
        assert i18n.t(STEP_LIMIT_STOPPED, lang="ko") in text
        assert [e for e in events if e["type"] == "replies"][0]["questions"][0]["options"] == [i18n.t("Continue", lang="ko")]
        assert not [e for e in events if e["type"] == "error"]
        assert (await c.get("/api/workers")).json()["items"] == []


async def test_a_job_going_in_circles_stops_with_a_clear_message(tmp_path):
    async def broken(args):
        raise RuntimeError("the button is not there")

    def chat(req, n):
        return say("맡겼어요.") if req.messages[-1].get("role") == "tool" else call("delegate", {"task": "버튼을 눌러줘", "kind": "general"})

    def worker(req, n):
        return call("press", {"what": "same"}, cid=f"w{n}")

    tools = [Tool("press", "x", {"type": "object"}, broken)]
    app = create_app(app_settings(tmp_path, worker_steps=40), tools=tools, stream_fn=Brain(chat=chat, worker=worker), with_worker_tools=True)
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        await follow(c, (await c.post("/api/turns", json={"text": "눌러줘"})).json()["id"])
        w = await until(lambda: one_worker(c, "blocked"), tries=1500)
        assert w["reason"] == i18n.t(NO_PROGRESS)
        assert (await c.get(f"/api/workers/{w['id']}")).json()["segments"] == 1     # no fresh budget for a loop


async def test_tools_but_no_answer_ends_with_a_plain_line_and_a_crash_shows_no_exception_text(tmp_path):
    async def look(args):
        return "ok"

    def chat(req, n):
        return call("look", {"n": n}, cid=f"c{n}") if n == 0 else [Done("stop")]

    app = create_app(app_settings(tmp_path), tools=[Tool("look", "x", {"type": "object"}, look)], stream_fn=Brain(chat=chat))
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers={**AUTH, "Accept-Language": "ko"}) as c:
        events = await follow(c, (await c.post("/api/turns", json={"text": "봐줘"})).json()["id"])
        text = "".join(e["text"] for e in events if e["type"] == "text")
        assert text == i18n.t(NO_ANSWER_LINE, lang="ko")
        assert [e for e in events if e["type"] == "replies"] and events[-1]["type"] == "done"
        assert not any("RuntimeError" in str(e) or "gave no answer" in str(e) for e in events)

    async def crash(provider, request, **kw):
        raise RuntimeError("internal detail 42")
        yield  # pragma: no cover

    app = create_app(app_settings(tmp_path / "b"), tools=[], stream_fn=crash)
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers={**AUTH, "Accept-Language": "ko"}) as c:
        events = await follow(c, (await c.post("/api/turns", json={"text": "안녕"})).json()["id"])
        err = next(e for e in events if e["type"] == "error")
        assert "RuntimeError" not in err["message"] and "42" not in err["message"] and err["message"].strip()
        assert err["message"] != "Something went wrong on the server, so I stopped. Please try again in a moment."   # translated



# ---------------------------------------------------------------------------------------- one request never becomes two jobs
def long_chat(first_call=None):
    """A chat that (optionally) hands a job over first, then works step after step with distinct calls until its budget is gone."""
    def chat(req, n):
        if no_tools(req):
            return say("여기까지 했어요.")
        if n == 0 and first_call is not None:
            return call(*first_call)
        return call("handle_item", {"item": n}, cid=f"c{n}")
    return chat


async def _handle(args):
    return f"item {args['item']} done"


def _jobs_app(tmp_path, chat, **kw):
    gate_worker = lambda req, n: call("press_nothing", {}, cid=f"w{n}") if False else say("")   # noqa: E731 - never reached
    brain = Brain(chat=chat, worker=kw.pop("worker", gate_worker))
    tools = [Tool("handle_item", "x", {"type": "object"}, _handle)]
    return create_app(app_settings(tmp_path), tools=tools, stream_fn=brain, with_worker_tools=True), brain


async def _hold(req, n):
    await asyncio.sleep(30)   # the job stays open for the whole test
    return say("")


async def test_a_turn_that_delegated_and_hits_the_step_limit_starts_no_second_job(tmp_path):
    app, _ = _jobs_app(tmp_path, long_chat(("delegate", {"task": "log in to the shop app", "kind": "general"})), worker=_hold)
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers={**AUTH, "Accept-Language": "ko"}) as c:
        events = await _budgeted(app, "쇼핑 앱에 로그인해줘")
        limit = next(e for e in events if e["type"] == "step_limit")
        jobs = await worker_list(c)
        assert len(jobs) == 1 and limit["next"] == "background" and limit["job_id"] == jobs[0]["id"]
        assert i18n.t(STEP_LIMIT_BACKGROUND, lang="ko") in "".join(e["text"] for e in events if e["type"] == "text")
        await app.state.workers.stop(jobs[0]["id"])


async def test_an_open_job_on_the_phone_blocks_the_continuation(tmp_path):
    app, _ = _jobs_app(tmp_path, long_chat(), worker=_hold)
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers={**AUTH, "Accept-Language": "ko"}) as c:
        out = await app.state.workers.delegate({"task": "hold the phone", "kind": "general"})
        wid = out.split("(job ")[1].split(":")[0]
        app.state.workers.store._run("UPDATE workers SET status = 'needs_input', wait_on = ? WHERE id = ?", ('{"kind": "device"}', wid))
        events = await _budgeted(app, "계속 해줘")
        limit = next(e for e in events if e["type"] == "step_limit")
        assert limit["next"] == "background" and limit["job_id"] == wid and len(await worker_list(c)) == 1
        await app.state.workers.stop(wid)


async def test_an_open_job_in_the_replys_own_tab_blocks_the_continuation(tmp_path):
    app, _ = _jobs_app(tmp_path, long_chat(), worker=_hold)
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers={**AUTH, "Accept-Language": "ko"}) as c:
        out = await app.state.workers.delegate({"task": "work in that tab", "kind": "general"})
        wid = out.split("(job ")[1].split(":")[0]
        app.state.workers.store._run("UPDATE workers SET tab = 'owner' WHERE id = ?", (wid,))   # a chat reply's tab key
        events = await _budgeted(app, "계속 해줘")
        limit = next(e for e in events if e["type"] == "step_limit")
        assert limit["job_id"] == wid and len(await worker_list(c)) == 1
        await app.state.workers.stop(wid)


async def test_without_an_open_job_the_continuation_is_created_with_a_title_in_the_owners_language(tmp_path):
    for lang, expect in (("ko", "이어서 진행: "), ("en", "Carrying on: ")):
        (tmp_path / lang).mkdir()
        app, _ = _jobs_app(tmp_path / lang, long_chat(), worker=_hold)
        async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers={**AUTH, "Accept-Language": lang}) as c:
            asked = "아주 긴 요청입니다 " * 10 if lang == "ko" else "a very long request about many things " * 5
            events = await _budgeted(app, asked, lang)
            limit = next(e for e in events if e["type"] == "step_limit")
            jobs = await worker_list(c)
            assert len(jobs) == 1 and limit["job_id"] == jobs[0]["id"]
            title = jobs[0]["title"]
            assert title.startswith(expect) and len(title) <= len(expect) + 45
            assert "Carry on with the user's request" not in title and "chat reply ran out" not in title
            await app.state.workers.stop(jobs[0]["id"])


# ---------------------------------------------------- a chat reply whose reader left hands its work to a background job (owner Q-R3 c)
MAILS = 30


def _mail(i):
    return {"to": f"p{i}@example.com", "subject": "s", "body": "b"}


def _left_app(tmp_path, sent, worker, **settings):
    """A chat reply that sends MAILS mails one per step; the 4th waits until the test lets it go (after the sweep)."""
    held = asyncio.Event()

    async def send(args):
        if len(sent) == 3 and not held.is_set():
            await held.wait()
        sent.append(args["to"])
        return f"sent to {args['to']}"

    def chat(req, n):
        if no_tools(req) or len(sent) >= MAILS:
            return say("다 보냈어요.")
        return call("email_send", _mail(len(sent)), cid=f"c{n}")

    brain = Brain(chat=chat, worker=worker, handoff=lambda r, n: say("모두 보냈어요."))
    tools = [Tool("email_send", "send a mail", {"type": "object"}, send)]
    return create_app(app_settings(tmp_path, **settings), tools=tools, stream_fn=brain, with_worker_tools=True), brain, held


async def _reader_leaves(app, c, sent, held, monkeypatch, *, back=False, ready=None):
    """The reply starts; nobody asks about it for longer than TURN_IDLE_SECONDS; the sweep runs (as when any next turn starts)."""
    import assistant.server as server_module
    monkeypatch.setattr(server_module, "TURN_IDLE_SECONDS", 0.2)
    tid = (await c.post("/api/turns", json={"text": "30명에게 메일 보내줘"})).json()["id"]
    await until(ready or (lambda: len(sent) >= 3))
    await asyncio.sleep(0.3)
    app.state.appctx.sweep()
    if back:
        await c.get(f"/api/turns/{tid}", params={"after": 0, "wait": 0})   # the phone is back before the reply's next step
    held.set()
    if not back:
        await asyncio.wait_for(app.state.appctx.turns[tid].ended.wait(), 10)
    return tid


async def test_a_chat_reply_whose_reader_left_with_work_left_goes_on_in_a_background_job(tmp_path, monkeypatch):
    sent: list[str] = []

    def worker(req, n):
        if len(sent) >= MAILS:
            return call("report", {"status": "done", "summary": "30명 모두 보냈어요."}, cid=f"r{n}")
        return call("email_send", _mail(len(sent)), cid=f"w{n}")

    app, _, held = _left_app(tmp_path, sent, worker)
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers={**AUTH, "Accept-Language": "ko"}) as c:
        tid = await _reader_leaves(app, c, sent, held, monkeypatch)
        events = await follow(c, tid)
        limits = [e for e in events if e["type"] == "step_limit"]
        assert limits and limits[0]["next"] == "background" and limits[0]["job_id"] and limits[0]["reason"] == "left"
        assert i18n.t(LEFT_BACKGROUND, lang="ko") in "".join(e["text"] for e in events if e["type"] == "text")
        assert not [e for e in events if e["type"] == "replies"]
        done = await until(lambda: one_worker(c, "done"), tries=3000)
        assert done["id"] == limits[0]["job_id"]
        assert sorted(sent) == sorted(f"p{i}@example.com" for i in range(MAILS))


async def test_the_job_that_takes_over_a_left_reply_does_not_redo_its_steps(tmp_path, monkeypatch):
    sent: list[str] = []
    tries = {"n": 0}

    def worker(req, n):
        tries["n"] += 1
        if tries["n"] > MAILS:
            return call("report", {"status": "done", "summary": "30명 모두 보냈어요."}, cid=f"r{n}")
        return call("email_send", _mail(tries["n"] - 1), cid=f"w{n}")

    app, brain, held = _left_app(tmp_path, sent, worker)
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers={**AUTH, "Accept-Language": "ko"}) as c:
        await _reader_leaves(app, c, sent, held, monkeypatch)
        await until(lambda: one_worker(c, "done"), tries=3000)
        assert len(sent) == MAILS and len(set(sent)) == MAILS   # every mail once: done_once refused the job's repeats
        assert any("p0@example.com" in str(m.get("content")) for m in brain.calls["worker"][0].messages)


async def test_a_left_reply_whose_reader_comes_back_before_its_next_step_goes_on_in_the_chat(tmp_path, monkeypatch):
    sent: list[str] = []
    app, _, held = _left_app(tmp_path, sent, lambda r, n: say("x"))
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers={**AUTH, "Accept-Language": "ko"}) as c:
        tid = await _reader_leaves(app, c, sent, held, monkeypatch, back=True)
        events = await follow(c, tid)
        assert not [e for e in events if e["type"] == "step_limit"]
        assert len(sent) == MAILS
        assert await worker_list(c) == []


async def test_a_left_reply_in_a_copy_without_background_jobs_stops_with_one_line(tmp_path, monkeypatch):
    from assistant.server import LEFT_STOPPED   # imported here: the guard tests above must run before LEFT_STOPPED exists
    sent: list[str] = []
    app, _, held = _left_app(tmp_path, sent, lambda r, n: say("x"), workers_on=False)
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers={**AUTH, "Accept-Language": "ko"}) as c:
        tid = await _reader_leaves(app, c, sent, held, monkeypatch)
        events = await follow(c, tid)
        text = "".join(e["text"] for e in events if e["type"] == "text")
        assert len(sent) == 4   # the step under way finished and no new step began: the hand-off path ran
        assert i18n.t(LEFT_STOPPED, lang="ko") in text
        assert not [e for e in events if e["type"] in ("step_limit", "replies")]
        assert await worker_list(c) == []
        assert app.state.appctx.turns[tid].final_status == "stopped"


async def test_a_left_reply_whose_job_could_not_start_stops_with_one_line(tmp_path, monkeypatch):
    from assistant.server import LEFT_STOPPED
    sent: list[str] = []
    app, _, held = _left_app(tmp_path, sent, lambda r, n: say("x"))
    assert app.state.workers is app.state.appctx.workers

    async def boom(args, **kw):
        raise RuntimeError("no room")
    monkeypatch.setattr(app.state.workers, "start_job", boom)
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers={**AUTH, "Accept-Language": "ko"}) as c:
        tid = await _reader_leaves(app, c, sent, held, monkeypatch)
        events = await follow(c, tid)
        text = "".join(e["text"] for e in events if e["type"] == "text")
        assert len(sent) == 4
        assert i18n.t(LEFT_STOPPED, lang="ko") in text
        assert not [e for e in events if e["type"] in ("step_limit", "replies")]
        assert await worker_list(c) == []
        assert app.state.appctx.turns[tid].final_status == "stopped"


async def test_a_left_reply_that_ran_no_tool_still_just_stops(tmp_path, monkeypatch):
    import assistant.server as server_module
    monkeypatch.setattr(server_module, "TURN_IDLE_SECONDS", 0.2)
    state = {"cancelled": False}

    async def forever(provider, request, **kw):
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            state["cancelled"] = True
            raise
        yield Done("stop")

    app = create_app(app_settings(tmp_path), tools=[], stream_fn=forever, with_worker_tools=True)
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers={**AUTH, "Accept-Language": "ko"}) as c:
        first = (await c.post("/api/turns", json={"text": "one"})).json()["id"]
        await asyncio.sleep(0.4)
        app.state.appctx.sweep()
        await asyncio.sleep(0.2)
        assert state["cancelled"]
        events = await follow(c, first)
        assert not [e for e in events if e["type"] == "step_limit"] and await worker_list(c) == []


# ---------------------------------------------------- a reply that paid checks its receipt itself, before any hand-off (step A)
def _paying_tools(box, held, counts, sent):
    """confirm_purchase records an approved payment of this task as the real tool does (its first call waits for `held` when given);
    purchase_result closes the check; email_send sends one mail."""
    async def pay(args):
        counts["pay"] += 1
        if counts["pay"] == 1 and held is not None and not held.is_set():
            await held.wait()   # the sweep lands inside the paying step
        box["app"].state.appctx.payment_ledger.record(ApprovedPayment(
            owner=browser_owner.get(), host=HOST, summary="weekly lotto", amount_text="5,000원", items=[], pay_with="card",
            at=time.time(), amount=5000, currency="KRW", task_id=(current_turn.get() or {}).get("task_id")))
        return "approved"

    async def check(args):
        counts["check"] += 1
        for p in box["app"].state.appctx.payment_ledger.every():
            p.state = "closed"
        return "Checked: matches what was approved."

    async def send(args):
        sent.append(args["to"])
        return f"sent to {args['to']}"
    return [Tool("confirm_purchase", "pay", {"type": "object"}, pay),
            Tool("purchase_result", "check the receipt", {"type": "object"}, check),
            Tool("email_send", "send a mail", {"type": "object"}, send)]


def _receipt_or(rest):
    """A chat script: in the receipt round (its note is in the request) check the receipt once, then say so; otherwise `rest`."""
    def chat(req, n):
        if note_seen(req):
            if req.messages[-1].get("role") == "tool":
                return say("주문 번호 A-1을 확인했어요.")
            return call("purchase_result", {"order_no": "A-1"}, cid=f"r{n}")
        return rest(req, n)
    return chat


def _paying_left_app(tmp_path, counts, sent, worker):
    """A chat reply that sends mail 0, pays (held until the test lets it go, after the sweep), then would send the other mails."""
    held, box = asyncio.Event(), {}

    def rest(req, n):
        if no_tools(req) or len(sent) >= MAILS:
            return say("다 보냈어요.")
        if len(sent) == 1 and not counts["pay"]:
            return call("confirm_purchase", {}, cid=f"p{n}")
        return call("email_send", _mail(len(sent)), cid=f"c{n}")

    brain = Brain(chat=_receipt_or(rest), worker=worker, handoff=lambda r, n: say("모두 끝났어요."))
    app = create_app(app_settings(tmp_path, payment_specialist=False), tools=_paying_tools(box, held, counts, sent), stream_fn=brain,
                     with_worker_tools=True)   # payment split off: the chat pays itself (as test_turn_receipt.py)
    box["app"] = app
    return app, brain, held


def _tool_names(events, lo=0, hi=None):
    return [e["name"] for e in events[lo:hi] if e["type"] == "tool_result"]


async def test_a_left_reply_that_paid_checks_its_receipt_before_the_job_takes_over(tmp_path, monkeypatch):
    counts, sent = {"pay": 0, "check": 0}, []
    app, brain, held = _paying_left_app(tmp_path, counts, sent, lambda r, n: call("report", {"status": "done", "summary": "끝났어요."},
                                                                                     cid=f"w{n}"))
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers={**AUTH, "Accept-Language": "ko"}) as c:
        tid = await _reader_leaves(app, c, sent, held, monkeypatch, ready=lambda: counts["pay"] >= 1)
        events = await follow(c, tid)
        lim = next(i for i, e in enumerate(events) if e["type"] == "step_limit")
        assert events[lim]["reason"] == "left" and events[lim]["next"] == "background"
        assert _tool_names(events, 0, lim) == ["email_send", "confirm_purchase", "purchase_result"]
        assert not [e for e in events[lim:] if e["type"] in ("tool_started", "tool_result")]   # nothing of the reply runs after the hand-off
        await until(lambda: one_worker(c, "done"), tries=3000)
        assert counts == {"pay": 1, "check": 1}
        assert not any(note_seen(r) for r in brain.calls["worker"])
        assert all(p.state == "closed" for p in app.state.appctx.payment_ledger.every())
        assert WARNING not in "".join(e["text"] for e in events if e["type"] == "text")


async def test_the_job_that_takes_over_a_left_reply_that_paid_is_told_and_does_not_pay_again(tmp_path, monkeypatch):
    counts, sent = {"pay": 0, "check": 0}, []

    def worker(req, n):
        told = any(HOST in str(m.get("content")) for m in req.messages)
        if not told and counts["pay"] < 2:
            return call("confirm_purchase", {}, cid=f"wp{n}")
        return call("report", {"status": "done", "summary": "끝났어요."}, cid=f"wr{n}")

    app, brain, held = _paying_left_app(tmp_path, counts, sent, worker)
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers={**AUTH, "Accept-Language": "ko"}) as c:
        await _reader_leaves(app, c, sent, held, monkeypatch, ready=lambda: counts["pay"] >= 1)
        await until(lambda: one_worker(c, "done"), tries=3000)
        assert counts["pay"] == 1
        first = brain.calls["worker"][0].messages
        assert any(HOST in str(m.get("content")) and "5,000원" in str(m.get("content")) for m in first)


async def test_a_reply_that_paid_and_ran_out_of_steps_checks_its_receipt_before_the_rest_goes_to_a_job(tmp_path):
    counts, sent, box = {"pay": 0, "check": 0}, [], {}

    def rest(req, n):
        if no_tools(req):
            return say("여기까지 했어요.")
        if not counts["pay"]:
            return call("confirm_purchase", {}, cid=f"p{n}")
        return call("email_send", _mail(len(sent)), cid=f"c{n}")

    brain = Brain(chat=_receipt_or(rest), worker=_hold)
    app = create_app(app_settings(tmp_path, payment_specialist=False), tools=_paying_tools(box, None, counts, sent), stream_fn=brain,
                     with_worker_tools=True)
    box["app"] = app
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers={**AUTH, "Accept-Language": "ko"}) as c:
        events = await _budgeted(app, "복권 사고 메일 보내줘")
        lim = next(i for i, e in enumerate(events) if e["type"] == "step_limit")
        assert events[lim]["next"] == "background"
        assert "purchase_result" in _tool_names(events, 0, lim)
        assert not [e for e in events[lim:] if e["type"] in ("tool_started", "tool_result")]
        assert counts == {"pay": 1, "check": 1}
        jobs = await worker_list(c)
        assert len(jobs) == 1
        await app.state.workers.stop(jobs[0]["id"])


def _paying_twice_left_app(tmp_path, counts, sent, worker):
    """A chat reply that sends mail 0, pays 1,000원 and then 5,000원 in its tab (the second payment waits for `held`, after the sweep),
    then would send the other mails. purchase_result closes the payment of this task whose amount it is given."""
    held, box = asyncio.Event(), {}
    amounts = [("1,000원", 1000, "first ticket"), ("5,000원", 5000, "second ticket")]

    async def pay(args):
        text, value, what = amounts[counts["pay"]]
        counts["pay"] += 1
        if counts["pay"] == 2 and not held.is_set():
            await held.wait()
        box["app"].state.appctx.payment_ledger.record(ApprovedPayment(
            owner=browser_owner.get(), host=HOST, summary=what, amount_text=text, items=[], pay_with="card", at=time.time(),
            amount=value, currency="KRW", task_id=(current_turn.get() or {}).get("task_id")))
        return "approved"

    async def check(args):
        counts["check"] += 1
        for p in box["app"].state.appctx.payment_ledger.of_task((current_turn.get() or {}).get("task_id")):
            if p.amount_text == args.get("charged_total"):
                p.state = "closed"
        return "Checked: matches what was approved."

    async def send(args):
        sent.append(args["to"])
        return f"sent to {args['to']}"

    def chat(req, n):
        if note_seen(req):   # a receipt round: check the payment its note names
            if req.messages[-1].get("role") == "tool":
                return say("확인했어요.")
            note = next(str(m["content"]) for m in reversed(req.messages) if m.get("role") == "system" and str(m.get("content", "")).startswith(NOTE_START))
            return call("purchase_result", {"charged_total": "1,000원" if "1,000원" in note else "5,000원"}, cid=f"r{n}")
        if no_tools(req) or len(sent) >= MAILS:
            return say("다 보냈어요.")
        if len(sent) == 1 and counts["pay"] < 2:
            return call("confirm_purchase", {}, cid=f"p{n}")
        return call("email_send", _mail(len(sent)), cid=f"c{n}")

    brain = Brain(chat=chat, worker=worker, handoff=lambda r, n: say("모두 끝났어요."))
    tools = [Tool("confirm_purchase", "pay", {"type": "object"}, pay), Tool("purchase_result", "check the receipt", {"type": "object"}, check),
             Tool("email_send", "send a mail", {"type": "object"}, send)]
    app = create_app(app_settings(tmp_path, payment_specialist=False), tools=tools, stream_fn=brain, with_worker_tools=True)
    box["app"] = app
    return app, brain, held


async def test_a_left_reply_that_paid_twice_in_one_tab_checks_each_payment_and_names_both_to_the_job(tmp_path, monkeypatch):
    counts, sent = {"pay": 0, "check": 0}, []
    app, brain, held = _paying_twice_left_app(tmp_path, counts, sent, lambda r, n: call("report", {"status": "done", "summary": "끝났어요."},
                                                                                         cid=f"w{n}"))
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers={**AUTH, "Accept-Language": "ko"}) as c:
        tid = await _reader_leaves(app, c, sent, held, monkeypatch, ready=lambda: counts["pay"] >= 2)
        events = await follow(c, tid)
        lim = next(i for i, e in enumerate(events) if e["type"] == "step_limit")
        assert events[lim]["reason"] == "left"
        assert _tool_names(events, 0, lim) == ["email_send", "confirm_purchase", "confirm_purchase",
                                               "purchase_result", "purchase_result"]
        await until(lambda: one_worker(c, "done"), tries=3000)
        assert counts == {"pay": 2, "check": 2}
        task = app.state.appctx.turns[tid].task_id
        assert [(p.amount_text, p.state) for p in app.state.appctx.payment_ledger.of_task(task)] == [
            ("1,000원", "closed"), ("5,000원", "closed")]
        first = brain.calls["worker"][0].messages
        assert any("1,000원" in str(m.get("content")) and "5,000원" in str(m.get("content")) for m in first)


async def test_an_open_job_that_carries_on_after_the_step_budget_is_told_what_the_reply_paid(tmp_path):
    counts, sent, box = {"pay": 0, "check": 0}, [], {}

    def rest(req, n):
        if no_tools(req):
            return say("여기까지 했어요.")
        if not counts["pay"]:
            return call("confirm_purchase", {}, cid=f"p{n}")
        return call("email_send", _mail(len(sent)), cid=f"c{n}")

    brain = Brain(chat=_receipt_or(rest), worker=_hold)
    app = create_app(app_settings(tmp_path, payment_specialist=False), tools=_paying_tools(box, None, counts, sent),
                     stream_fn=brain, with_worker_tools=True)
    box["app"] = app
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers={**AUTH, "Accept-Language": "ko"}) as c:
        out = await app.state.workers.delegate({"task": "work in that tab", "kind": "general"})
        wid = out.split("(job ")[1].split(":")[0]
        app.state.workers.store._run("UPDATE workers SET tab = 'owner' WHERE id = ?", (wid,))
        await until(lambda: len(brain.calls["worker"]) >= 1)
        events = await _budgeted(app, "복권 사고 메일 보내줘")
        lim = next(i for i, e in enumerate(events) if e["type"] == "step_limit")
        assert events[lim]["job_id"] == wid
        assert len(await worker_list(c)) == 1
        assert any(HOST in str(m.get("content")) and "5,000원" in str(m.get("content")) for m in app.state.workers._live[wid].inbox)
        await app.state.workers.stop(wid)


async def test_an_open_job_waiting_for_the_owner_is_not_woken_by_the_budget_hand_off(tmp_path):
    counts, sent, box = {"pay": 0, "check": 0}, [], {}

    def rest(req, n):
        if no_tools(req):
            return say("여기까지 했어요.")
        if not counts["pay"]:
            return call("confirm_purchase", {}, cid=f"p{n}")
        return call("email_send", _mail(len(sent)), cid=f"c{n}")

    brain = Brain(chat=_receipt_or(rest), worker=_hold)
    app = create_app(app_settings(tmp_path, payment_specialist=False), tools=_paying_tools(box, None, counts, sent),
                     stream_fn=brain, with_worker_tools=True)
    box["app"] = app
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers={**AUTH, "Accept-Language": "ko"}) as c:
        out = await app.state.workers.delegate({"task": "work in that tab", "kind": "general"})
        wid = out.split("(job ")[1].split(":")[0]
        app.state.workers.store._run("UPDATE workers SET tab = 'owner' WHERE id = ?", (wid,))
        await app.state.workers.stop(wid)
        app.state.workers.store._run("UPDATE workers SET status = 'needs_input' WHERE id = ?", (wid,))
        events = await _budgeted(app, "복권 사고 메일 보내줘")
        lim = next(i for i, e in enumerate(events) if e["type"] == "step_limit")
        assert events[lim]["job_id"] == wid
        assert app.state.workers._row(wid)["status"] == "needs_input"
        assert not (app.state.workers._live.get(wid) and app.state.workers._live[wid].task and not app.state.workers._live[wid].task.done())
        assert len(await worker_list(c)) == 1


# ---------------------------------------------------- guards: when the reader leaves, only the apps' chat reply is handed on (step D)
async def _left_direct(app, sent, held, monkeypatch, *, after_start=None, **turn_kw):
    """A reply started directly (ctx.start_turn) with `turn_kw` (source, unattended, max_steps); nobody asks about it; the sweep runs
    while its 4th mail waits. Returns (the turn, whether the sweep marked it to hand on)."""
    import assistant.server as server_module
    monkeypatch.setattr(server_module, "TURN_IDLE_SECONDS", 0.2)
    ctx = app.state.appctx
    turn = ctx.start_turn("p", "m", [{"role": "system", "content": "x"}, {"role": "user", "content": "30명에게 메일 보내줘"}], None,
                          title="t", **turn_kw)
    if after_start is not None:
        after_start(turn)
    await until(lambda: len(sent) >= 3)
    await asyncio.sleep(0.3)
    ctx.sweep()
    marked = turn.leaving
    held.set()
    await asyncio.wait_for(turn.ended.wait(), 20)
    return turn, marked


def _limits(turn):
    return [e for e in turn.events if e.get("type") == "step_limit"]


@pytest.mark.parametrize("source,unattended,goes_on", [
    ("api", False, False), ("handoff", False, False), ("schedule:1", False, False),
    ("handoff", True, True), ("schedule:1", True, True)])
async def test_only_the_apps_chat_reply_is_handed_on_when_its_reader_leaves(tmp_path, monkeypatch, source, unattended, goes_on):
    sent: list[str] = []
    app, _, held = _left_app(tmp_path, sent, lambda r, n: say("x"))
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers={**AUTH, "Accept-Language": "ko"}) as c:
        turn, marked = await _left_direct(app, sent, held, monkeypatch, source=source, unattended=unattended)
        assert turn.on_leave is None and not marked and _limits(turn) == [] and await worker_list(c) == []
        if goes_on:
            assert len(sent) == MAILS and turn.final_status == "done"
        else:
            assert len(sent) == 3 and turn.final_status == "stopped"


async def test_a_reply_with_its_own_step_budget_still_just_stops_when_its_reader_leaves(tmp_path, monkeypatch):
    sent: list[str] = []
    app, _, held = _left_app(tmp_path, sent, lambda r, n: say("x"))
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers={**AUTH, "Accept-Language": "ko"}) as c:
        turn, marked = await _left_direct(app, sent, held, monkeypatch, source="chat", unattended=False, max_steps=50)
        assert turn.on_leave is None and not marked and turn.final_status == "stopped" and len(sent) == 3
        assert _limits(turn) == [] and await worker_list(c) == []


async def test_a_messenger_reply_is_never_swept_or_handed_on(tmp_path, monkeypatch):
    sent: list[str] = []
    app, _, held = _left_app(tmp_path, sent, lambda r, n: say("x"))
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers={**AUTH, "Accept-Language": "ko"}) as c:
        turn, marked = await _left_direct(app, sent, held, monkeypatch, source="chat", unattended=False,
                                          after_start=lambda t: setattr(t, "handing", t.handing + 1))
        assert not marked and turn.final_status == "done" and len(sent) == MAILS
        assert _limits(turn) == [] and await worker_list(c) == []


async def test_a_reply_on_a_tab_the_owner_holds_or_watches_is_never_swept_or_handed_on(tmp_path, monkeypatch):
    sent: list[str] = []
    app, _, held = _left_app(tmp_path, sent, lambda r, n: say("x"))
    monkeypatch.setattr(app.state.appctx.registry, "looked_after", lambda owner: True)
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers={**AUTH, "Accept-Language": "ko"}) as c:
        turn, marked = await _left_direct(app, sent, held, monkeypatch, source="chat", unattended=False)
        assert not marked and turn.final_status == "done" and len(sent) == MAILS
        assert _limits(turn) == [] and await worker_list(c) == []


async def test_a_left_reply_with_an_open_job_gives_the_rest_to_that_job(tmp_path, monkeypatch):
    sent: list[str] = []
    app, _, held = _left_app(tmp_path, sent, _hold)
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers={**AUTH, "Accept-Language": "ko"}) as c:
        out = await app.state.workers.delegate({"task": "work in that tab", "kind": "general"})
        wid = out.split("(job ")[1].split(":")[0]
        app.state.workers.store._run("UPDATE workers SET tab = 'owner' WHERE id = ?", (wid,))
        tid = await _reader_leaves(app, c, sent, held, monkeypatch)
        events = await follow(c, tid)
        limits = [e for e in events if e["type"] == "step_limit"]
        assert limits[0]["job_id"] == wid and limits[0]["reason"] == "left"
        assert i18n.t(LEFT_BACKGROUND, lang="ko") in "".join(e["text"] for e in events if e["type"] == "text")
        assert len(await worker_list(c)) == 1   # no second job
        assert any("The user left the chat" in str(m.get("content")) for m in app.state.workers._live[wid].inbox)
        await app.state.workers.stop(wid)


def _showing_fails_once(monkeypatch):
    """The first 'job started' display fails, after the job was launched (as a broken chat view or event sink would)."""
    import assistant.workers as workers_module
    real, state = workers_module.emit_ui, {"failed": False}

    async def flaky(item):
        if item.get("type") == "worker" and item.get("status") == "running" and not state["failed"]:
            state["failed"] = True
            raise RuntimeError("no chat view")
        return await real(item)
    monkeypatch.setattr(workers_module, "emit_ui", flaky)
    return state


async def test_a_left_reply_whose_job_started_but_could_not_be_shown_still_hands_off(tmp_path, monkeypatch):
    sent = []
    app, _, held = _left_app(tmp_path, sent, _hold)
    state = _showing_fails_once(monkeypatch)
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers={**AUTH, "Accept-Language": "ko"}) as c:
        tid = await _reader_leaves(app, c, sent, held, monkeypatch)
        events = await follow(c, tid)
        jobs = await worker_list(c)
        limits = [e for e in events if e["type"] == "step_limit"]
        text = "".join(e["text"] for e in events if e["type"] == "text")
        assert state["failed"]
        assert len(jobs) == 1
        assert limits and limits[0]["job_id"] == jobs[0]["id"] and limits[0]["reason"] == "left"
        assert i18n.t(LEFT_BACKGROUND, lang="ko") in text
        from assistant.server import LEFT_STOPPED
        assert i18n.t(LEFT_STOPPED, lang="ko") not in text
        await app.state.workers.stop(jobs[0]["id"])


async def test_a_reply_out_of_steps_whose_job_started_but_could_not_be_shown_hands_off_once(tmp_path, monkeypatch):
    app, _ = _jobs_app(tmp_path, long_chat(), worker=_hold)
    _showing_fails_once(monkeypatch)
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers={**AUTH, "Accept-Language": "ko"}) as c:
        events = await _budgeted(app, "계속 해줘")
        jobs = await worker_list(c)
        assert len(jobs) == 1
        limits = [e for e in events if e["type"] == "step_limit"]
        assert limits and limits[0]["next"] == "background" and limits[0]["job_id"] == jobs[0]["id"]
        assert not [e for e in events if e["type"] == "replies"]
        await app.state.workers.stop(jobs[0]["id"])


async def test_the_hand_off_reads_the_started_jobs_id_not_the_words_of_the_answer(tmp_path, monkeypatch):
    import dataclasses
    sent = []
    app, _, held = _left_app(tmp_path, sent, _hold)
    real = app.state.workers.start_job

    async def worded(args, **kw):
        return dataclasses.replace(await real(args, **kw), text="Started.")

    monkeypatch.setattr(app.state.workers, "start_job", worded)
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers={**AUTH, "Accept-Language": "ko"}) as c:
        tid = await _reader_leaves(app, c, sent, held, monkeypatch)
        events = await follow(c, tid)
        limits = [e for e in events if e["type"] == "step_limit"]
        jobs = await worker_list(c)
        assert limits and limits[0]["job_id"] == jobs[0]["id"] and limits[0]["reason"] == "left"
        await app.state.workers.stop(jobs[0]["id"])


async def test_start_job_gives_the_job_id_or_the_reason(tmp_path):
    import re
    app, _ = _jobs_app(tmp_path, long_chat(), worker=_hold)
    async with Running(app):
        got = await app.state.workers.start_job({"task": "x", "kind": "general"})
        assert re.fullmatch(r"w[0-9a-f]+", got.wid)
        assert f"(job {got.wid}:" in got.text
        assert app.state.workers.get(got.wid) is not None
        bad = await app.state.workers.start_job({"task": ""})
        assert bad.wid == "" and bad.text.startswith("Error:")
        delegated = await app.state.workers.delegate({"task": "y", "kind": "general"})
        assert "(job w" in delegated
        await app.state.workers.stop(got.wid)
        wid_y = delegated.split("(job ")[1].split(":")[0]
        await app.state.workers.stop(wid_y)


async def test_a_job_without_a_list_crosses_a_stretch_boundary_with_a_user_note_and_no_answer_line(tmp_path):
    """The 2026-11-30 incident: a job with no list used a whole stretch of steps, its transcript ended with the chat's "could not put it in
    words" line as an assistant message, and the next stretch's request ended with an assistant message (HTTP 400 on a model without prefill).
    Now the boundary always adds a user note (the Brain of test_workers refuses a request that ends with an assistant message) and a job's
    step-limit end writes no chat line into its transcript."""
    handled: list[int] = []

    async def handle(args):
        i = int(args["item"])
        if i not in handled:
            handled.append(i)
        return f"step {i} done"

    def worker(req, n):
        if len(handled) >= 45:
            return call("report", {"status": "done", "summary": "끝났어요."}, cid=f"r{n}")
        return call("handle_item", {"item": len(handled)}, cid=f"w{n}")

    brain = Brain(chat=delegating({"task": "여러 단계를 차례로 해줘", "kind": "general"}), worker=worker, handoff=lambda r, n: say("모두 끝났어요."))
    tools = [Tool("handle_item", "x", {"type": "object"}, handle)]
    app = create_app(app_settings(tmp_path, worker_steps=20), tools=tools, stream_fn=brain, with_worker_tools=True)
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers={**AUTH, "Accept-Language": "ko"}) as c:
        await follow(c, (await c.post("/api/turns", json={"text": "여러 단계를 차례로 해줘"})).json()["id"])
        await until(lambda: one_worker(c, "done"), tries=3000)
    assert len(brain.calls["worker"]) > 21                       # it crossed at least one stretch boundary
    text = json.dumps([m for r in brain.calls["worker"] for m in r.messages], ensure_ascii=False)
    assert "Continue from the steps above" in text              # the note the boundary added (no list to record)
    assert NO_ANSWER_LINE not in text and i18n.t(NO_ANSWER_LINE, "ko") not in text
