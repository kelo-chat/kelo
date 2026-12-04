"""What Kelo tells the owner, and what it hands on, is never cut silently: a scheduled run's text, the promise check's input, a mail
notice, a proactive message and its reason, a prepared help text and its handoff, a stop report, a job's words, a task record and the
briefing's model text reach their reader whole. Fake models and real stores only."""

import asyncio
import json
import re
import sqlite3
from types import SimpleNamespace

import httpx

from situation_fake import Rig, label_of, ts

from assistant import briefing as briefing_mod
from assistant import scheduled_runs
from assistant.activity import Activity
from assistant.channels.manager import ChannelManager
from assistant.channels.telegram import Telegram
from assistant.deliveries import Deliveries
from assistant.proactive import mail_notice
from assistant.scheduled_runs import CLOSE_SYSTEM, Closer, PromiseJudge, RunEvidence, from_report, parse_decision
from assistant.stop_reports import StopReports
from assistant.server import deliver_proactive_item
from assistant.store import Store
from assistant.workers import Limits, WorkerHost, Workers, _Live, current_worker

from test_briefing import Model, day_with_everything
from test_big_events import calendar
from test_proactive import Judge, setup
from test_proactive import ts as pts
from test_channels_telegram import TG_TOKEN, FakeTG
from test_agent_profile import app_settings
from test_server import AUTH, Running, follow
from test_workers import Brain, call, delegating, say, until
from assistant.agent import Tool
from assistant.providers import Done, TextDelta, ToolCall
from assistant.server import create_app
from assistant import turn_engine


def _flight(t):
    return {"id": "flight", "title": "Flight KE893 ICN-PVG", "start": t, "end": t + 7200, "where": "", "all_day": False}


# ------------------------------------------------------------------------------------------------ a scheduled run's text
def test_a_scheduled_runs_text_is_not_cut_when_the_owner_is_told():
    long_text = "가" * 2990 + " END"
    assert parse_decision({"outcome": "tell", "text": long_text}).text == long_text
    assert parse_decision({"outcome": "blocked", "reason": "connect_missing", "on": "gmail", "text": long_text}).text == long_text
    report = "r" * 10000 + " END"
    assert from_report(report).text == report


async def test_a_closing_answer_and_a_failed_closer_both_hand_the_whole_text_to_the_owner():
    long_text = "t" * 3000 + " END"

    async def answers(system, user):
        return {"outcome": "tell", "text": long_text}
    assert (await Closer(answers).close("n", "p", "r", RunEvidence())).text == long_text

    report = "w" * 10000 + " END"

    async def fails(system, user):
        raise RuntimeError("no model")
    decision = await Closer(fails).close("n", "p", report, RunEvidence())
    assert decision.text == report and decision.by == "report"


async def test_the_closing_request_holds_the_schedules_instructions_and_the_whole_report():
    sent = []
    prompt, report = "p" * 3000 + " END", "r" * 6000 + " END"

    async def ask(system, user):
        sent.append((system, json.loads(user)))
        return {"outcome": "nothing"}
    await Closer(ask).close("n", prompt, report, RunEvidence())
    system, user = sent[0]
    assert system == CLOSE_SYSTEM and user["job_instructions"] == prompt and user["report"] == report


async def test_the_promise_check_reads_the_whole_reply_and_the_whole_user_message(monkeypatch):
    monkeypatch.setattr(scheduled_runs, "PROMISE_CHECK", True)
    asked = []
    reply = "a" * 5000 + " I will send it tomorrow."
    message = "b" * 2000 + " send it"

    async def ask(system, user):
        asked.append(json.loads(user))
        return {"promises_later": False, "offer": False, "in_conversation": False, "quote": ""}
    await PromiseJudge(ask).judge(reply, message)
    assert asked[0]["reply"] == reply and asked[0]["user_message"] == message


# ------------------------------------------------------------------------------------------------------- a mail notice
def test_a_mail_notice_keeps_the_whole_subject():
    subject = "Quarterly planning follow-up: " + "agenda item number twelve " * 6
    got = mail_notice("Kim <kim@example.org>", subject)
    assert got == " ".join(f"New mail · Kim · {subject}".split())


# ------------------------------------------------------------------------------------ a proactive message and its reason
async def test_a_proactive_message_and_its_reason_reach_the_owner_and_the_log_whole(tmp_path):
    long_message = "메시지 " * 300 + "끝"
    long_reason = "reason " * 60 + "END"
    judge = Judge(lambda items: [{"n": n, "urgency": "오늘", "reason": long_reason, "message": long_message} for n, _ in items])
    store, home, clock, p, sent = setup(tmp_path, judge, t=pts(2026, 11, 9, 12), calendar=calendar([_flight(pts(2026, 11, 10, 8))]))
    assert (await p.run())["sent"] == 1
    assert sent[0]["message"] == long_message
    row = [r for r in p.log() if r["status"] == "sent"][0]
    assert row["reason"] == long_reason and row["message"] == long_message


# --------------------------------------------------------------------------------- a prepared help text and its handoff
async def test_a_prepared_help_text_and_its_handoff_are_stored_whole(tmp_path):
    r = Rig(tmp_path, ts(2026, 11, 17, 10, 9))
    prepared, handoff = "p" * 10000 + " END", "h" * 10000 + " END"
    r.say("user", "회의 자료랑 택배 챙겨야 해", r.clock.t - 600)

    async def research(tools, user):
        await tools["propose_help"].handler({"key": "a", "title": "a", "prepared": prepared, "evidence": [label_of(user, "택배")],
                                             "useful_until": "2026-11-19"})

    async def select(tools, user):
        await tools["select_help"].handler({"items": ["a"], "priority": "today", "handoff": handoff})
    r.agent.on("situation", research)
    r.agent.on("situation_select", select)
    r.agent.on("situation_write", lambda tools, user: "메시지")
    r.p.update(daily_regular=1, daily_total=1)
    await r.p.run()
    row = r.store._all("SELECT prepared, handoff FROM help_items WHERE key = ?", ("a",))[0]
    assert row["prepared"] == prepared and row["handoff"] == handoff


# ------------------------------------------------------------------------------------------------------ a stop report
async def test_a_stop_report_text_is_saved_whole(tmp_path):
    store = Store(str(tmp_path / "a.db"))
    tid = Activity(store).start_task("Shop", "chat")
    report = "중지 보고 " * 500 + " END"

    async def ask(system, user, **_):
        return {"report": report}
    sr = StopReports(store, Deliveries(store), None, ask=ask)
    key = sr.put(tid, "Why text")
    assert await sr.write_text(key) is True
    payload = json.loads(store._all("SELECT payload FROM deliveries WHERE once_key = ?", (key,))[0]["payload"])
    assert payload["text"] == report


# ------------------------------------------------------------------------------------------------------------ a task record
def test_a_task_record_keeps_its_answer_error_and_steps_whole(tmp_path):
    act = Activity(Store(tmp_path / "a.db"))
    tid = act.start_task("long one")
    answer, error = "답" * 30000 + " END", "e" * 1000 + " END"
    act.finish_task(tid, "failed", answer=answer, error=error)
    row = act.task(tid, full=True)
    assert row["answer"] == answer and row["error"] == error
    steps = "s" * 6000 + " END"
    act.set_steps(tid, steps)
    assert act.steps_json(tid) == steps


# --------------------------------------------------------------------------------------- the briefing's model text
def test_the_briefing_card_keeps_the_models_text_whole():
    long_head = "H" * 400
    got = briefing_mod.parse_result({"headline": long_head, "connections": [{"text": "c" * 300, "refs": []}],
                                     "suggestions": [{"text": "s" * 300, "refs": []}]}, set(), 0)
    assert got["headline"] == long_head
    assert got["connections"][0]["text"] == "c" * 300 and got["suggestions"][0]["text"] == "s" * 300


async def test_the_briefings_model_reply_is_read_to_its_end(tmp_path):
    reply = {"line": "L" * 25000}
    store, clock, p, b, sent, m, fake = day_with_everything(tmp_path, Model(reply))
    got = await b._run("p", "m", "system", "body")
    assert got == json.dumps(reply)


# ------------------------------------------------------------------------------------------ a job's words and its chat
def test_a_jobs_owner_words_and_the_chats_own_words_are_kept_whole():
    from assistant.workers import already_said
    ws = Workers(Store(), WorkerHost(start_turn=lambda *a: None, cancel_turn=lambda t: None, handoff=None, emit=None, tools=lambda: []),
                 Limits())
    words = "말 " * 1500 + " END"
    ws.owner_said("w1", words)
    assert ws.owner_words("w1")[1] == words
    said = "x" * 3000
    assert already_said([{"role": "assistant", "content": said, "created_at": 100}], 99) == said



# ------------------------------------------------- the owner's notice, through the real deliver (deliver_proactive_item)
class _Offers:
    def post(self, text, replies, offer_item, **kw):   # the real OfferBook.post also takes once_key, trip, trip_cards
        pass


async def _no_wait():
    return None


async def _deliver(store, act, item):
    return await deliver_proactive_item(item, store=store, activity=act, delivery_log=None, offer_book=_Offers(), wait_for_reply=_no_wait)


def _note_row(store, tid):
    return store._all("SELECT id, title, body FROM notifications WHERE task_id = ? ORDER BY id DESC", (tid,))[0]


async def test_a_mail_notice_title_reaches_the_notification_whole_or_with_a_visible_mark(tmp_path):
    store = Store(str(tmp_path / "a.db"))
    act = Activity(store)
    long_subject = "Quarterly planning follow-up: " + "agenda item number twelve " * 6
    long_notice = mail_notice("Kim <kim@example.org>", long_subject)
    tid = await _deliver(store, act, {"message": "메일이 왔어요", "title": long_subject, "notice": long_notice})
    row = _note_row(store, tid)
    assert len(long_notice) > 120
    assert row["title"].endswith("…") and len(row["title"]) <= 120
    assert long_notice.startswith(row["title"][:-1].rstrip())   # the cut is told with the mark, never silent
    short_notice = mail_notice("Kim <kim@example.org>", "Lunch?")
    tid = await _deliver(store, act, {"message": "점심", "title": "Lunch?", "notice": short_notice})
    assert _note_row(store, tid)["title"] == short_notice


async def test_a_mail_notices_once_delivery_holds_its_title_and_task_title_whole(tmp_path):
    store = Store(str(tmp_path / "a.db"))
    dl = Deliveries(store)
    got = []

    async def chat(t):
        got.append(t.payload)
    dl.on("chat", chat)
    long_subject = "Quarterly planning follow-up: " + "agenda item number twelve " * 6
    notice = mail_notice("Kim <kim@example.org>", long_subject)
    await deliver_proactive_item({"message": "메일", "title": long_subject, "notice": notice, "once_key": "mail-once:1"},
                                 store=store, activity=Activity(store), delivery_log=dl, offer_book=_Offers(), wait_for_reply=_no_wait)
    assert got[0]["notify"]["title"] == notice and got[0]["task"]["title"] == long_subject


async def test_a_proactive_message_reaches_the_notification_and_the_messenger_whole(tmp_path):
    store = Store(str(tmp_path / "a.db"))
    act = Activity(store)
    message = "".join(f"[{i:05d}]" for i in range(1500)) + " END"   # about 12,000 characters: several messenger messages
    tid = await _deliver(store, act, {"message": message, "title": "Heads-up", "notice": "Kelo"})
    row = _note_row(store, tid)
    assert row["body"] == message                       # the in-app row keeps the whole text too
    fake = FakeTG()
    tg = Telegram(lambda: TG_TOKEN, fetch=fake.fetch)
    mgr = SimpleNamespace(activity=act, pending_approvals={}, broker=SimpleNamespace(pending={}), _cards=set())
    mgr._send = ChannelManager._send.__get__(mgr)       # the manager's real sending path, with the real Telegram splitter
    await ChannelManager._send_note(mgr, "cid", tg, "7", row["id"])
    sent = [body["text"] for name, body in fake.calls if name == "sendMessage"]
    assert len(sent) > 1
    joined = "".join(sent)
    assert re.findall(r"\[(\d{5})\]", joined) == [f"{i:05d}" for i in range(1500)] and "END" in joined


async def test_a_stop_reports_reason_is_delivered_whole_to_the_notification(tmp_path):
    store = Store(str(tmp_path / "a.db"))
    tid = Activity(store).start_task("Shop", "chat")
    why = "이유 " * 400 + " END"

    async def ask(system, user, **_):
        return {"report": "중지 보고"}
    sr = StopReports(store, Deliveries(store), None, ask=ask)
    key = sr.put(tid, why)
    payload = json.loads(store._all("SELECT payload FROM deliveries WHERE once_key = ?", (key,))[0]["payload"])
    assert payload["notify"]["body"] == why


# ------------------------------------------------------------------------------------- a job's report and its status
def _bare_workers():
    from assistant.workers import WorkerHost
    host = WorkerHost(start_turn=lambda *a: None, cancel_turn=lambda t: None, handoff=None, emit=None, tools=lambda: [])
    return Workers(Store(), host, Limits())


def test_a_jobs_report_summary_and_details_are_kept_whole_by_the_report_tool():
    ws = _bare_workers()
    summary, details = "요약 " * 1500 + " END", "상세 " * 3000 + " END"
    ws._live["w-long"] = _Live()
    token = current_worker.set("w-long")
    try:
        asyncio.run(ws.report_tool().handler({"status": "done", "summary": summary, "details": details}))
    finally:
        current_worker.reset(token)
    assert ws._live["w-long"].report["summary"] == summary and ws._live["w-long"].report["details"] == details


def test_worker_status_shows_a_jobs_whole_report_details():
    ws = _bare_workers()
    details = "d" * 5000 + " END"
    ws.get = lambda wid: {"id": wid, "status": "done", "kind": "general", "title": "shop", "steps": 3, "updated_at": 0,
                          "question_id": None, "report": {"status": "done", "summary": "ok", "details": details}, "reason": None,
                          "lines": []}
    tool = next(t for t in ws.main_tools() if t.name == "worker_status")
    assert details in asyncio.run(tool.handler({"id": "w-long"}))


def test_a_jobs_end_stores_its_whole_summary_and_details_in_the_report(monkeypatch):
    ws = _bare_workers()
    summary, details = "요약 " * 1500 + " END", "상세 " * 3000 + " END"
    row = {"id": "w-end", "tab": "", "login": "", "retries": 0, "wake_at": 0}
    saved = {}

    async def nothing(*a, **k):
        return None
    monkeypatch.setattr(ws, "_row", lambda wid: row)
    monkeypatch.setattr(ws, "_update", lambda wid, **kw: saved.update(kw))
    monkeypatch.setattr(ws, "_over", lambda wid: None)
    monkeypatch.setattr(ws, "_emit", lambda wid: None)
    monkeypatch.setattr(ws, "_retire", nothing)
    monkeypatch.setattr(ws, "hand_report", nothing)
    asyncio.run(ws._settle("w-end", ("done", summary, details, False), None))
    stored = json.loads(saved["report"])
    assert stored["summary"] == summary and stored["details"] == details


# ------------------------------------------- the hand-offs and rerun prompts, through the real app (fake model, real stores)
def _db(tmp_path):
    return sqlite3.connect(app_settings(tmp_path).db_path)


def _resume_specs(tmp_path):
    rows = _db(tmp_path).execute("SELECT resume FROM tasks WHERE resume IS NOT NULL AND resume != ''").fetchall()
    return [json.loads(r[0]) for r in rows if r[0].lstrip().startswith("{")]


def _worker_req_text(req):
    return "\n".join(str(m.get("content")) for m in req.messages)


async def test_a_jobs_rerun_prompt_holds_the_whole_report(tmp_path, monkeypatch):
    brief = "B" * 12000 + " END"
    registry = {}
    real_init = turn_engine.TurnRegistry.__init__

    def capture(self, *a, **kw):
        real_init(self, *a, **kw)
        registry["r"] = self
    monkeypatch.setattr(turn_engine.TurnRegistry, "__init__", capture)

    details = "상세 " * 3000 + " END"   # the report's details go into the hand-off text the chat's rerun repeats

    async def worker(req, n):
        return call("report", {"status": "done", "summary": "끝", "details": details})
    brain = Brain(chat=delegating({"task": brief, "kind": "general"}), worker=worker)
    app = create_app(app_settings(tmp_path), tools=[], stream_fn=brain, with_worker_tools=True)
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        await follow(c, (await c.post("/api/turns", json={"text": "맡겨줘"})).json()["id"])
        await until(lambda: any(t.rerun for t in registry["r"].turns.values()))
    rerun = next(t.rerun for t in registry["r"].turns.values() if t.rerun)
    assert details in rerun["prompt"]


async def test_a_background_run_started_again_keeps_its_whole_prompt(monkeypatch):
    prompt = "P" * 12000 + " END"
    made = {}

    def start_turn(provider, model, tail, observe, **kw):
        made["turn"] = SimpleNamespace(id="t", task_id=1, defer_report=False, rerun=None, note_head="")
        return made["turn"]
    store = SimpleNamespace(profile=lambda: {"timezone": "UTC"})
    ctx = SimpleNamespace(TurnContext=lambda tz, msgs, _x: SimpleNamespace(tail=msgs), keep_resume=lambda turn, spec, *a: made.update(spec=spec),
                          pending_links={}, resolve_model=lambda a, b: ("p", "m"), start_turn=start_turn, store=store,
                          activity=SimpleNamespace())   # the app context holds the activity log (start_background takes it before ctx is rebound)
    turn_engine.start_background(ctx, prompt, title="check", source="background", owner="task:background", note="note", saved_as="[x]")
    assert made["spec"]["prompt"] == prompt


# ---------------------------------------------------------------- a job that ends without a report: its last words
async def test_a_job_that_stops_without_a_report_keeps_its_last_words_whole(tmp_path):
    last = "마지막 말 " * 600 + " END"

    async def worker(req, n):
        return say("먼저 한 말 " * 300) if n == 0 else say(last)
    brain = Brain(chat=delegating({"task": "확인해줘", "kind": "general"}), worker=worker)
    app = create_app(app_settings(tmp_path), tools=[], stream_fn=brain, with_worker_tools=True)
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        await follow(c, (await c.post("/api/turns", json={"text": "확인해줘"})).json()["id"])
        done = await until(lambda: _first_done(c))
        detail = (await c.get(f"/api/workers/{done['id']}")).json()
    assert detail["report"]["summary"] == last


async def _first_done(c):
    items = (await c.get("/api/workers")).json()["items"]
    return items[0] if items and items[0]["status"] == "done" else None


# ----------------------------------------------- a job's status to the chat: the whole details, and the loop's own cut
async def test_worker_status_gives_a_short_jobs_details_whole_and_marks_the_loops_cut_on_a_long_one(tmp_path):
    long_details, short_details = "L" * 25000 + " END", "S" * 5000 + " END"

    async def worker(req, n):
        text = _worker_req_text(req)
        details = long_details if "LONG" in text else short_details
        return call("report", {"status": "done", "summary": "끝", "details": details})

    def chat(req, n):
        last = next(m["content"] for m in reversed(req.messages) if m.get("role") == "user")
        if req.messages[-1].get("role") == "tool":
            return say("확인했어요.")
        if last.startswith("STATUS "):
            return call("worker_status", {"id": last.split()[1]})
        return call("delegate", {"task": last, "kind": "general"})
    brain = Brain(chat=chat, worker=worker)
    app = create_app(app_settings(tmp_path), tools=[], stream_fn=brain, with_worker_tools=True)
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        for text in ("LONG 긴 작업", "SHORT 짧은 작업"):
            await follow(c, (await c.post("/api/turns", json={"text": text})).json()["id"])
        await until(lambda: _all_done(c, 2))
        items = (await c.get("/api/workers")).json()["items"]
        ids = {(await c.get(f"/api/workers/{w['id']}")).json()["task"][:3]: w["id"] for w in items}
        long_id, short_id = ids["LON"], ids["SHO"]
        await follow(c, (await c.post("/api/turns", json={"text": f"STATUS {short_id}"})).json()["id"])
        short_result = _tool_result(brain)
        await follow(c, (await c.post("/api/turns", json={"text": f"STATUS {long_id}"})).json()["id"])
        long_result = _tool_result(brain)
    assert short_details in short_result
    assert "[Cut" in long_result


async def _all_done(c, n):
    items = (await c.get("/api/workers")).json()["items"]
    return len(items) >= n and all(w["status"] == "done" for w in items)


def _tool_result(brain):
    req = brain.calls["chat"][-1]
    return next(str(m["content"]) for m in reversed(req.messages) if m.get("role") == "tool")


# ------------------------------------- a reply that hands its rest on: the asked text and the reply's words, whole
def _chat_steps(asked_said):
    """Two results that work, then new calls that fail (a failed call makes no progress): the stretch of steps gets nowhere, so the
    reply hits its step limit with progress 2 (the job hand-off path). The reply's words come first, in the first step."""
    asked, said = asked_said

    def chat(req, n):
        if n == 0:
            return [TextDelta(said), ToolCall("c0", "look", json.dumps({"i": 0})), Done("tool_calls")]
        return call("look", {"i": n}, cid=f"c{n}")
    return chat


def _look_tool():
    async def look(args):
        if args["i"] >= 2:
            raise ValueError("nothing new")
        return "ok"
    return Tool("look", "look at one thing", {"type": "object", "properties": {"i": {"type": "integer"}}}, look)


async def test_a_reply_whose_reader_left_hands_its_asked_text_and_its_words_whole_to_a_job(tmp_path, monkeypatch):
    asked, said = "질문 " * 1500 + " END", "답 " * 1000 + " END"
    registry = {}
    real_init = turn_engine.TurnRegistry.__init__

    def capture(self, *a, **kw):
        real_init(self, *a, **kw)
        registry["r"] = self
    monkeypatch.setattr(turn_engine.TurnRegistry, "__init__", capture)
    base = _chat_steps((asked, said))

    def chat(req, n):
        if n == 5:   # the reader goes away: every reply in the registry is idle for longer than the idle limit, then the sweep runs
            for t in registry["r"].turns.values():
                t.touched -= 100000
            registry["r"].sweep()
        return base(req, n)
    brain = Brain(chat=chat, worker=lambda req, n: call("report", {"status": "done", "summary": "끝", "details": ""}))
    app = create_app(app_settings(tmp_path), tools=[_look_tool()], stream_fn=brain, with_worker_tools=True)
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        await follow(c, (await c.post("/api/turns", json={"text": asked})).json()["id"], wait=30)
    jobs = [_worker_req_text(r) for r in brain.calls["worker"]]
    assert any(asked in j and said in j for j in jobs)
