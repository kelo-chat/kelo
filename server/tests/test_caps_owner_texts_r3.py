"""Revision 3 of the owner-texts card: a message that cannot reach its messenger is told ONCE (the app's row, one line in the chat),
never fed back into the same messenger; a refused part with a working path tells the messenger one line; any exception from a channel
is told; a rate limit is waited as the provider asks (no cap of ours), and progress resets the tries.

Real wiring, as server.py builds it: an Activity whose on_notify is the ChannelManager's notify, a real Telegram channel whose HTTP
is a fake that fails on demand. Every test caps the number of messenger calls, so a runaway loop fails the test instead of hanging."""

import asyncio
import json
from types import SimpleNamespace

from assistant.activity import Activity
from assistant.channels.manager import ChannelManager
from assistant.channels.telegram import Telegram
from assistant.netguard import NetGuardError, Reply
from assistant.store import Store

from test_channels_telegram import TG_TOKEN, FakeTG

OK = {"ok": True, "result": {"message_id": 9}}
CALL_CAP = 300          # a runaway loop stops here (the test then fails on its counts)


def _body(n):
    para = "Paragraph text with some words in it, and a second sentence to make it longer. "
    out, i = [], 0
    while sum(len(x) + 2 for x in out) < n:
        out.append(f"Part {i}: " + para * 3)
        i += 1
    return "\n\n".join(out)[:n]


class Wired:
    """The app's notification path around a real Telegram channel. `policy(call_no, text)` -> None (sent) | a status tuple
    ("429", retry_after) | ("400",) | ("net",) | ("boom",) for the n-th sendMessage call."""

    def __init__(self, tmp_path, policy):
        self.store = Store(str(tmp_path / "wired.db"))
        self.act = Activity(self.store)
        self.fake = FakeTG()
        self.policy = policy
        self.calls, self.log, self.sleeps = 0, [], []
        inner = self.fake.fetch

        async def fetch(method, url, **kw):
            if not url.endswith("/sendMessage"):
                return await inner(method, url, **kw)
            self.calls += 1
            if self.calls > CALL_CAP:
                raise asyncio.CancelledError()
            text = json.loads(kw.get("content") or b"{}").get("text", "")
            p = self.policy(self.calls, text)
            self.log.append((text, p))
            if p is None:
                return await inner(method, url, **kw)
            if p[0] == "net":
                raise NetGuardError("network")
            if p[0] == "boom":
                raise RuntimeError("the channel broke in an unexpected way")
            if p[0] == "429":
                params = {"parameters": {"retry_after": p[1]}}
                return Reply(429, {}, json.dumps({"ok": False, "error_code": 429, "description": "Too Many Requests", **params}).encode(), False)
            return Reply(400, {}, json.dumps({"ok": False, "error_code": 400, "description": "Bad Request: chat not found"}).encode(), False)

        self.fake.fetch = fetch
        self.ch = Telegram(lambda: TG_TOKEN, fetch=fetch)

        async def sleep(s):
            self.sleeps.append(s)
            await asyncio.sleep(0)

        self.mgr = ChannelManager(self.store, self.act, {}, SimpleNamespace(pending={}), {}, None, None, None, None, None,
                                  make={"telegram": lambda tok: self.ch}, sleep=sleep)
        self.mgr._ch["telegram"] = self.ch
        self.mgr._update("telegram", paired={"chat_id": "7", "user_id": "u", "name": "o", "since": 0}, notify=True)
        self.act.on_notify = self.mgr.notify          # as server.py wires it

    async def send_note(self, body):
        """The owner's notification (task_done) with `body`; waits until every background send is over."""
        nid = self.act.notify("task_done", "Finished: a long answer", body)
        for _ in range(3000):
            await asyncio.sleep(0.005)
            if not self.mgr._bg:
                break
        return nid

    def rows(self):
        return self.store._all("SELECT id, type, title, body FROM notifications ORDER BY id")

    def told(self):
        return [r for r in self.rows() if "did not reach" in r["title"]]

    def sent_texts(self):
        return [t for t, p in self.log if p is None]

    def courtesy_lines(self):
        return [t for t, p in self.log if "rest of the message" in t and p is None]


def _always(status):
    return lambda call, text: status


# ----------------------------------------------------------------------------------------------- A: the told row is not fed back
async def test_a_blocked_bot_gets_one_told_row_and_no_further_sends(tmp_path):
    w = Wired(tmp_path, _always(("400",)))
    await w.send_note(_body(9_000))
    assert w.calls <= 6, "a messenger that refuses every send is called a handful of times, not for ever"
    assert len(w.told()) == 1, "the owner is told once, in the app"
    assert len(w.rows()) == 2, "the task's row and that one row, no more"


async def test_a_network_error_for_ever_gives_one_told_row_and_bounded_waits(tmp_path):
    w = Wired(tmp_path, _always(("net",)))
    await w.send_note(_body(9_000))
    assert w.calls <= 6, "the same bounded number of tries as a rate limit"
    assert len(w.sleeps) <= 3
    assert len(w.told()) == 1
    assert len(w.rows()) == 2


async def test_a_rate_limit_for_ever_is_not_waited_for_an_hour_and_told_once(tmp_path):
    # Revision 4: a Retry-After longer than MAX_BACKOFF is not slept (it was waited as asked in Revision 3): nothing is slept, the
    # sending ends at once and the owner is told once. The intent kept: a messenger that asks for ever is called a bounded number of times.
    w = Wired(tmp_path, _always(("429", 3600)))
    await w.send_note(_body(9_000))
    assert w.calls <= 6
    assert w.sleeps == [], "a wait longer than MAX_BACKOFF is not slept"
    assert len(w.told()) == 1
    assert len(w.rows()) == 2


async def test_a_told_row_is_never_sent_to_the_messenger_that_failed(tmp_path):
    w = Wired(tmp_path, _always(("400",)))
    await w.send_note("short answer")
    assert w.told(), "the owner is told"
    sent = w.sent_texts()
    assert not any("did not reach" in t for t in sent), "the told row is not mirrored back to the messenger"
    assert w.calls <= 3


# ---------------------------------------------------------------------------------------------------- B: tell once, tell all
async def test_b_a_refused_part_with_a_working_path_tells_the_messenger_one_line(tmp_path):
    # part 1 and 2 go out (calls 1, 2); the third part is refused (call 3); the courtesy line (call 4) goes out
    w = Wired(tmp_path, lambda call, text: ("400",) if call == 3 else None)
    await w.send_note(_body(9_000))
    assert len(w.courtesy_lines()) == 1, "the messenger gets the one line that the rest is in the app, once"
    assert len(w.told()) == 1, "the app gets one told row"


async def test_b_a_channel_exception_that_is_not_a_network_error_is_told(tmp_path):
    w = Wired(tmp_path, _always(("boom",)))
    await w.send_note("short answer")
    assert len(w.told()) == 1, "an unexpected channel exception ends the sending, and the owner is told (not silently)"
    assert w.calls <= 3


# ------------------------------------------------------------------------------------------------ progress resets the tries
async def test_progress_resets_the_tries_so_a_long_text_with_many_rate_limits_still_arrives(tmp_path):
    # every part is refused once with a rate limit, then goes out: more rate limits than SENDING_TRIES, all of them progress
    def policy(call, text):
        return None if call % 2 == 1 else ("429", 1)
    w = Wired(tmp_path, policy)
    body = _body(20_000)
    await w.send_note(body)
    assert w.told() == [], "every rate limit moved the text on: nothing is told as failed"
    joined = "".join(w.sent_texts())
    assert "Part " in joined and joined.count("Part ") >= 3
    assert len(w.sleeps) >= 4, "the waits happened (more than the tries)"


# ------------------------------------------------------------------------------------------- C: say what is too long, per cause
import httpx   # noqa: E402

from assistant.providers import ProviderError   # noqa: E402
from assistant.server import create_app   # noqa: E402

from test_agent_profile import app_settings   # noqa: E402
from test_server import AUTH, Running, follow   # noqa: E402
from test_workers import Brain, delegating, say   # noqa: E402

BRIEF_LINE = "The job did not run: its instructions are too long for the model."
CONVERSATION_LINE = "The job stopped: what it has done so far no longer fits the model's window"


def _overflow():
    return ProviderError("anthropic: the request (900000 tokens) leaves no room in the model's window (200000)", status=400,
                         code="context_length_exceeded")


async def _job_summary(tmp_path, task, worker):
    brain = Brain(chat=delegating({"task": task, "kind": "general"}), worker=worker)
    app = create_app(app_settings(tmp_path), tools=[], stream_fn=brain, with_worker_tools=True)
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        await follow(c, (await c.post("/api/turns", json={"text": "job"})).json()["id"])
        for _ in range(600):
            items = (await c.get("/api/workers")).json()["items"]
            if items and items[0]["status"] != "running":
                break
            await asyncio.sleep(0.02)
        detail = (await c.get(f"/api/workers/{items[0]['id']}")).json()
    return detail["status"], detail["report"]["summary"]


async def test_a_brief_that_is_itself_too_long_is_told_as_the_brief(tmp_path):
    def worker(req, n):
        raise _overflow()
    status, summary = await _job_summary(tmp_path, "B" * 3_000_000 + " END", worker)
    assert status == "failed"
    assert summary.startswith(BRIEF_LINE), summary[:200]


async def test_a_conversation_that_grows_past_the_window_is_not_blamed_on_the_brief(tmp_path):
    def worker(req, n):
        if n == 0:
            return say("첫 단계 " * 400_000)      # a huge step: the job's own history, the brief is short
        raise _overflow()
    status, summary = await _job_summary(tmp_path, "짧은 작업", worker)
    assert status == "failed"
    assert summary.startswith(CONVERSATION_LINE), summary[:200]
    assert "instructions" not in summary, "the brief is not blamed for the job's own conversation"


# ------------------------------------------------------------------------- an unwatched reply with two parts: all parts notified
async def test_an_unwatched_reply_in_two_parts_notifies_both_parts(tmp_path, monkeypatch):
    import assistant.server as S
    from assistant.agent import Tool
    from assistant.providers import Done, TextDelta, ToolCall
    from test_watching import model, say, settings
    monkeypatch.setattr(S, "WATCHED_SECONDS", -1.0)     # nobody is watching the reply
    first = "Opener before the lookup: I am checking the schedule now."
    last = "Final answer: the schedule is clear on Monday. END"

    async def look(args):
        return "ok"

    def script(req, n):
        if req.messages[-1].get("role") == "tool":
            return say(last)
        return [TextDelta(first), ToolCall("c-look", "look", "{}"), Done("tool_calls")]
    fn = model(script)
    app = S.create_app(settings(tmp_path), tools=[Tool("look", "look", {"type": "object"}, look)], stream_fn=fn)
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        turn = (await c.post("/api/turns", json={"text": "check"})).json()
        await follow(c, turn["id"])
        await asyncio.sleep(0.3)
        notes = [n for n in (await c.get("/api/notifications")).json()["items"] if n["type"] == "task_done"]
    assert notes, "the owner is notified"
    assert "Final answer" in notes[0]["body"] and "END" in notes[0]["body"], "the last part is there"
    assert "Opener before the lookup" in notes[0]["body"], "every part the chat showed is in the notification, not only the last"


# ------------------------------------------------------------------------------- approval cards: the detail is whole, not cut at 300
async def test_an_approval_card_for_a_long_request_shows_the_whole_detail(tmp_path):
    from test_agent_profile import app_settings, approval_tool
    from assistant.providers import Done, ToolCall
    from assistant.server import create_app
    from test_server import scripted, TextDelta
    long_text = "문장 " * 200 + " END"
    fn = scripted([ToolCall("c1", "send", json.dumps({"to": "bob", "text": long_text})), Done("tool_calls")], [TextDelta("ok"), Done("stop")])
    ran: list = []
    app = create_app(app_settings(tmp_path), tools=[approval_tool("send", ran)], stream_fn=fn)
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        await c.post("/api/turns", json={"text": "send it"})
        items = []
        for _ in range(300):
            items = (await c.get("/api/approvals/pending")).json()["items"]
            if items:
                break
            await asyncio.sleep(0.02)
        assert items, "the card is pending"
        text_lines = " ".join(str(x.get("value", "")) for x in items[0]["lines"])
        assert "END" in text_lines or "END" in str(items[0].get("detail", "")), "the card's text is whole, not cut at 300 characters"
        await c.post(f"/api/approvals/{items[0]['approval_id']}", json={"approve": False})
