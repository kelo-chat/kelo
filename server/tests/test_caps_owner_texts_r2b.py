"""Revision 2b of the owner-texts card: one test per call site whose cut was removed, through the real caller. Each caller runs for real;
a spy only records what it hands to Activity.notify (the real notify still runs). Each test fails when its cut is put back (the
mutation list is in the card's progress file). Also the chat reply's task_done path through create_app."""

import asyncio
import json
import time
from types import SimpleNamespace

import httpx

import assistant.server as S
from assistant.activity import Activity
from assistant.deliveries import Deliveries
from assistant.event_reminders import EventReminders
from assistant.follow.runner import FollowRunner
from assistant.hold_asks import ASK_TITLE, HoldAsker
from assistant.stop_reports import StopReports
from assistant.store import Store
from assistant.turn_resume import limit_notices, model_wait_tick
from assistant.turn_workers import worker_limit_notice

from test_server import AUTH, Running, follow
from test_watching import model, say, settings, until

LONG = "x" * 600 + " END"   # longer than every cut the card removed (120, 160, 200, 300, 400)


class Spy:
    """Records what the caller hands to notify; the real Activity.notify still runs when `activity` is given."""

    def __init__(self):
        self.calls: list[tuple[str, str, str]] = []

    def notify(self, type_, title, body="", **kw):
        self.calls.append((type_, title, body))
        return 1


def _spied(activity):
    """A real Activity whose notify also records (the real row is still written)."""
    real = activity.notify
    seen: list[tuple[str, str, str]] = []

    def notify(type_, title, body="", **kw):
        seen.append((type_, title, body))
        return real(type_, title, body, **kw)
    activity.notify = notify
    return seen


# ---- hold_asks: "Still controlling it yourself?" names the screen the owner took over (line over 400 characters)
def test_a_hold_question_body_names_the_whole_screen(tmp_path):
    spy = Spy()
    asker = HoldAsker(SimpleNamespace(), Store(str(tmp_path / "a.db")), spy, SimpleNamespace(attach_replies=lambda *a, **k: None),
                      agent_name=lambda: "Kelo")
    source = SimpleNamespace(where=lambda key: LONG, holds=SimpleNamespace(asked=lambda key: None))
    asker._ask(source, "android", SimpleNamespace(gone=False))
    (type_, title, body), = spy.calls
    assert type_ == "hold_idle" and title == ASK_TITLE
    assert LONG in body, "the body keeps the whole screen name"


# ---- event_reminders: a reminder of an event, title and body
def test_an_event_reminders_title_is_whole(tmp_path):
    spy = Spy()
    r = EventReminders(Store(str(tmp_path / "a.db")), None, notify=spy.notify, linked=lambda: set(), tz=lambda: None)
    now = time.time()
    r._tell({"note": "", "leads": [], "words": []}, {"start": now + 3600, "title": LONG, "where": ""}, now)
    (kind, title, body), = spy.calls
    assert kind == "follow_reminder" and title.endswith("END"), "the reminder's title is whole"


# ---- follow runner: a message from Kelo with no chat is a notification (title and body)
def test_a_follow_message_without_a_chat_is_whole_in_title_and_body(tmp_path):
    spy = Spy()
    runner = FollowRunner.__new__(FollowRunner)
    runner.chat = None
    runner.activity = spy
    runner.say(LONG)
    (kind, title, body), = spy.calls
    assert kind == "follow_changed" and title.endswith("END") and body.endswith("END")


# ---- stop reports: the reason of a stop is the notice's body (deliveries payload), 400+ characters
def test_a_stop_reports_reason_is_the_whole_notice_body(tmp_path):
    store = Store(str(tmp_path / "a.db"))
    a = Activity(store)
    tid = a.start_task("Shop order", "chat")
    key = StopReports(store, Deliveries(store), None).put(tid, LONG)
    payload = json.loads(store._all("SELECT payload FROM deliveries WHERE once_key = ?", (key,))[0]["payload"])
    assert payload["notify"]["body"].endswith("END"), "the stop's reason is whole in the notification"


# ---- turn_workers: a job waiting for or stopped by the provider's balance (the job's title is in the notice title)
def _limit_ctx(spy, balance_out):
    return SimpleNamespace(journal_model=lambda: [("p", "m")], limit_guard=SimpleNamespace(balance_out=lambda p: balance_out),
                           proactive=SimpleNamespace(awake=lambda: True), worker_limit_text=lambda until: "when it runs",
                           activity=spy)


def test_a_jobs_balance_notice_keeps_its_whole_title(tmp_path):
    spy = Spy()
    worker_limit_notice(_limit_ctx(spy, True), {"title": LONG, "parent_task_id": None}, time.time() + 60)
    (kind, title, body), = spy.calls
    assert kind == "task_failed" and title.endswith("END")


def test_a_jobs_waiting_notice_keeps_its_whole_title(tmp_path):
    spy = Spy()
    worker_limit_notice(_limit_ctx(spy, False), {"title": LONG, "parent_task_id": None}, time.time() + 60)
    (kind, title, body), = spy.calls
    assert kind == "task_waiting" and title.endswith("END")


# ---- turn_resume: a task held by the usage limit, told once when it will run (title from the task row)
async def test_a_limit_held_tasks_notice_keeps_its_whole_title(tmp_path):
    store = Store(str(tmp_path / "a.db"))
    a = Activity(store)
    tid = a.start_task("Mail", "background", turn_id="t1")
    store._run("UPDATE tasks SET title = ? WHERE id = ?", (LONG, tid))
    row = a.resume_row(tid)
    row["spec"] = {"kind": "background"}
    seen = _spied(a)
    limit_notices(SimpleNamespace(activity=a, journal_model=lambda: [("p", "m")],
                                  limit_guard=SimpleNamespace(balance_out=lambda p: False, reset_of=lambda p: None,
                                                              state=lambda p: {}, busy_now=lambda p: False),
                                  limit_urgent=lambda r: True, limit_wait=lambda r: True,
                                  proactive=SimpleNamespace(awake=lambda now=None: True),
                                  store=SimpleNamespace(profile=lambda: {"timezone": "UTC"})),
                  [row], time.time())
    (kind, title, body), = [c for c in seen if c[0] == "task_waiting"]
    assert title.endswith("END"), "the title of the held task is whole"


# ---- turn_resume: the model is down for hours; the owner is told once (title from the task row)
async def test_a_model_wait_notice_keeps_its_whole_title(tmp_path, monkeypatch):
    monkeypatch.setattr(S, "MODEL_WAIT_NOTIFY_AFTER", 60.0)
    store = Store(str(tmp_path / "a.db"))
    a = Activity(store)
    tid = a.start_task("Mail", "background", turn_id="t1")
    store._run("UPDATE tasks SET title = ? WHERE id = ?", (LONG, tid))
    a.set_resume(tid, {"kind": "background", "prompt": "x", "title": "Mail", "source": "background"})
    a.wait_for_model(tid, time.time() - 1)
    store._run("UPDATE tasks SET wait_since = ? WHERE id = ?", (time.time() - 3600, tid))
    seen = _spied(a)

    async def down():
        return False
    ctx = SimpleNamespace(activity=a, journal_model=lambda: None, limit_guard=SimpleNamespace(until=lambda p: None),
                          limit_notices=lambda w, n: None, limit_wait=lambda r: False, model_reachable=down,
                          resume_task=lambda r, why: "resumed", stop_reports=None)
    await model_wait_tick(ctx, time.time())
    titles = [c[1] for c in seen if c[0] == "task_waiting"]
    assert titles and titles[0].endswith("END"), "the title of the waiting task is whole"


# ---- the chat reply's end, when nobody was watching: the notification keeps the whole answer (not its first sentence)
async def test_a_chat_reply_nobody_watched_is_notified_with_its_whole_answer(tmp_path, monkeypatch):
    monkeypatch.setattr(S, "WATCHED_SECONDS", -1.0)   # the reader is never "in the chat" for this reply
    text = " ".join(f"Sentence number {i} says something useful." for i in range(1, 60)) + " END"
    fn = model(lambda req, n: say(text))
    app = S.create_app(settings(tmp_path), tools=[], stream_fn=fn)
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        turn = (await c.post("/api/turns", json={"text": "tell me"})).json()
        await follow(c, turn["id"])
        await asyncio.sleep(0.3)
        notes = [n for n in (await c.get("/api/notifications")).json()["items"] if n["type"] == "task_done"]
    assert notes, "the owner is notified: nobody was watching the reply"
    assert notes[0]["body"] == text, "the notification keeps the whole answer"
