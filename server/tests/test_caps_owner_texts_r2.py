"""Revision 2 of the owner-texts card: a scheduled result, a messenger's long text, a closing step that cannot read a long report, and
the owner's cut text (told with a visible mark, never silently) reach their readers whole. Real paths: create_app, the notification
row, ChannelManager._send_note / _send with the real Telegram and Discord channels and their fake HTTP."""

import json
import re
from types import SimpleNamespace

import httpx

from assistant.activity import Activity, told
from assistant.channels.discord import Discord
from assistant.channels.manager import ChannelManager
from assistant.channels.telegram import Telegram
from assistant.providers import ProviderError
from assistant.scheduled_runs import CLOSE_SYSTEM
from assistant.server import create_app
from assistant.store import Store

from test_channels_discord import FakeREST
from test_channels_discord import make as make_discord
from test_channels_telegram import TG_TOKEN, FakeTG
from test_scheduled_runs import closing, _idle
from test_server import AUTH, Running, follow
from test_watching import model, say, settings, until

TELEGRAM_OK = {"ok": True, "result": {"message_id": 1}}


def _manager(act):
    """The part of ChannelManager that the sending path reads: its activity, its pending approvals and the sleeps (recorded)."""
    m = SimpleNamespace(activity=act, pending_approvals={}, broker=SimpleNamespace(pending={}), _cards=set(), names={"tg": "Telegram", "dc": "Discord"})
    m.slept = []
    m._locks, m._holder = {}, {}          # the chat lock's bookkeeping (Revision 4: a wait gives the lock up); no chat runs here

    async def sleep(s):
        m.slept.append(s)
    m._sleep = sleep
    for name in ("_send", "_send_note", "_sending_ended", "_wait_unlocked"):
        setattr(m, name, getattr(ChannelManager, name).__get__(m))
    m.state = lambda cid: {"groups": {}}
    return m


def _body(n):
    """A long Markdown body with numbered paragraphs (the last one carries END)."""
    para = "the quick brown fox jumps over the lazy dog, 안녕하세요 and `code` **bold**. " * 3
    out, i = [], 0
    while sum(len(x) + 2 for x in out) < n:
        out.append(f"Paragraph {i}: " + para)
        i += 1
    return ("\n\n".join(out)[:n]).rstrip() + " END"


def _tg_texts(fake):
    return [b["text"] for name, b in fake.calls if name == "sendMessage"]


def _numbers(texts):
    return re.findall(r"Paragraph (\d+):", "".join(re.sub(r"<[^>]+>", "", t) for t in texts))


# ----------------------------------------------------------------------------------------------------------------- M1 scheduled
async def test_a_scheduled_results_whole_text_reaches_the_notification_and_the_messenger(tmp_path):
    text = " ".join(f"Sentence number {i} says something useful." for i in range(1, 60)) + " END"

    def script(req, n):
        if closing(req):
            return say(json.dumps({"outcome": "tell", "text": text}))
        return say("working report")
    fn = model(script)
    app = create_app(settings(tmp_path), tools=[], stream_fn=fn)
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        s = (await c.post("/api/schedules", json={"name": "report", "prompt": "check", "cron": "0 3 * * *"})).json()
        run = (await c.post(f"/api/schedules/{s['id']}/run")).json()
        await follow(c, run["turn_id"])
        await until(lambda: _idle(c, s["id"]))
        notes = (await c.get("/api/notifications")).json()["items"]
    note = next(n for n in notes if n["type"] == "task_done")
    assert note["body"] == text, "the notification row keeps the whole text, not the first sentence"

    fake = FakeTG()
    tg = Telegram(lambda: TG_TOKEN, fetch=fake.fetch)
    await ChannelManager._send_note(_manager(app.state.activity), "tg", tg, "7", note["id"])
    sent = _tg_texts(fake)
    assert sum(map(len, sent)) >= len(text), "the messenger gets the whole text"
    assert any("END" in t for t in sent), "the last sentence reaches the messenger"


# -------------------------------------------------------------------------------------------------------- M2 messenger resume
async def test_a_429_after_three_parts_resumes_at_the_failed_part_without_resending(tmp_path):
    store = Store(str(tmp_path / "a.db"))
    act = Activity(store)
    body = _body(40_000)
    nid = act.notify("task_done", "Finished: long", body)
    fake = FakeTG()
    fake.script["sendMessage"] = [TELEGRAM_OK, TELEGRAM_OK, TELEGRAM_OK, (429, {"ok": False, "error_code": 429,
                                                                                 "parameters": {"retry_after": 3}})]
    tg = Telegram(lambda: TG_TOKEN, fetch=fake.fetch)
    m = _manager(act)
    await ChannelManager._send_note(m, "tg", tg, "7", nid)
    texts = _tg_texts(fake)
    del texts[3]   # the refused attempt of part 4 (the fake records every request)
    numbers = _numbers(texts)
    assert m.slept == [3], "the provider's own Retry-After is waited, once"
    assert len(numbers) == len(set(numbers)), "no part is sent twice"
    assert numbers == sorted(set(numbers), key=int) and numbers[-1] == max(numbers, key=int)
    assert "END" in "".join(texts), "the last part is sent"


async def test_a_long_text_that_keeps_getting_rate_limited_stops_and_tells_the_owner(tmp_path):
    store = Store(str(tmp_path / "a.db"))
    act = Activity(store)
    nid = act.notify("task_done", "Finished: long", _body(40_000))
    fake = FakeTG()
    limited = (429, {"ok": False, "error_code": 429, "parameters": {"retry_after": 3}})
    fake.script["sendMessage"] = [TELEGRAM_OK, TELEGRAM_OK, TELEGRAM_OK] + [limited] * 200
    tg = Telegram(lambda: TG_TOKEN, fetch=fake.fetch)
    m = _manager(act)
    await ChannelManager._send_note(m, "tg", tg, "7", nid)
    assert len(fake.calls) < 50, "without progress the sending gives up after its tries"
    told_rows = store._all("SELECT title, body FROM notifications WHERE id != ?", (nid,))
    assert told_rows, "the owner is told that the sending ended early"
    assert "Kelo app" in told_rows[-1]["body"] or "Kelo" in told_rows[-1]["body"]


async def test_a_400_on_one_part_stops_there_and_tells_the_owner_the_rest_is_in_the_app(tmp_path):
    store = Store(str(tmp_path / "a.db"))
    act = Activity(store)
    nid = act.notify("task_done", "Finished: long", _body(40_000))
    fake = FakeTG()
    refused = (400, {"ok": False, "error_code": 400, "description": "Bad Request: unsupported text"})
    fake.script["sendMessage"] = [TELEGRAM_OK, TELEGRAM_OK, refused]
    tg = Telegram(lambda: TG_TOKEN, fetch=fake.fetch)
    m = _manager(act)
    await ChannelManager._send_note(m, "tg", tg, "7", nid)
    assert len(_tg_texts(fake)) <= 4, "nothing after the refused part is tried again"
    rows = store._all("SELECT body FROM notifications WHERE id != ?", (nid,))
    assert rows and "Kelo" in rows[-1]["body"], "the owner is told, in the app, that the rest did not reach the messenger"


async def test_a_discord_429_mid_text_resumes_at_the_failed_part(tmp_path):
    store = Store(str(tmp_path / "a.db"))
    act = Activity(store)
    nid = act.notify("task_done", "Finished: long", _body(12_000))
    dc, rest, _ = make_discord()
    rest.script[("POST", "/channels/123/messages")] = [{"id": "1"}, {"id": "2"}, (429, {"retry_after": 2})]
    m = _manager(act)
    await ChannelManager._send_note(m, "dc", dc, "123", nid)
    sent = rest.sent()
    del sent[2]   # the refused attempt of part 3 (the fake records every request)
    assert len(sent) == len(set(sent)), "no Discord part is posted twice"
    assert m.slept and m.slept[0] == 2
    joined = "".join(sent)
    assert joined.rstrip().endswith("END")


# ------------------------------------------------------------------------------------------------------- M3 oversize report
async def test_an_oversize_report_whose_closing_request_fails_is_a_line_that_names_the_task_not_the_report(tmp_path):
    # about 500 KB of distinct lines (a repeated text is the repeat guard's own case): the closing request is refused for its size
    report = "".join(f"line {i}: the price of item {i * 7919 % 10007} stayed the same on the page\n" for i in range(12_000))

    def script(req, n):
        if closing(req):
            raise ProviderError("anthropic: the conversation (900000 tokens) leaves no room in model's window (200000)", status=400,
                                code="context_length_exceeded")
        return say(report)
    fn = model(script)
    app = create_app(settings(tmp_path), tools=[], stream_fn=fn)
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        s = (await c.post("/api/schedules", json={"name": "price watch", "prompt": "Tell me only when the price changed.",
                                                 "cron": "0 3 * * *"})).json()
        run = (await c.post(f"/api/schedules/{s['id']}/run")).json()
        await follow(c, run["turn_id"])
        await until(lambda: _idle(c, s["id"]))
        msgs = (await c.get("/api/messages")).json()
    told_text = [m["content"] for m in msgs if m["role"] == "assistant" and "[Automatic run" in m["content"]]
    assert told_text, "the owner is told about the run"
    assert len(told_text[-1]) < 1000, "the report itself is not sent to the chat"
    assert "price watch" in told_text[-1] or "in the task" in told_text[-1].lower()


# ----------------------------------------------------------------------------------------- S2 a cut at a grapheme border
def test_a_told_cut_never_splits_an_emoji_sequence_a_flag_or_a_combining_accent():
    family = "\U0001F468\u200d\U0001F469\u200d\U0001F467\u200d\U0001F466"
    flag = "\U0001F1F0\U0001F1F7"
    for pad in range(110, 124):
        for unit in (family, flag):
            text = "a" * pad + unit * 30
            out = told(text, 120)
            kept = out[:-1]
            assert out.endswith("…") and text.startswith(kept)
            nxt = text[len(kept)]
            assert nxt not in ("\u200d", "\ufe0f") and nxt not in "\U0001F3FB\U0001F3FC\U0001F3FD\U0001F3FE\U0001F3FF", \
                "the cut is at a character border: the emoji sequence stays whole"
            assert nxt not in (chr(c) for c in range(0x1F1E6, 0x1F200)) or len(kept) - pad == 0 or (len(kept) - pad) % 2 == 0, \
                "a flag stays whole"
    accent = "a" * 118 + "e\u0301" * 3      # the cut at 119 would part the e from its accent
    out = told(accent, 120)
    assert not accent[len(out) - 1:].startswith("\u0301"), "a combining accent never starts the next line of the cut"
