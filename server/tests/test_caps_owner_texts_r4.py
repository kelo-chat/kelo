"""Revision 4 of the owner-texts card.

M1: a messenger's Retry-After is never held under the channel's chat lock, a value that is not a usable wait counts as missing (the
default wait), a longer asked wait than MAX_BACKOFF is not slept: the sending ends and the owner is told once.
Should-fix: told() keeps graphemes whole (stdlib categories, Hangul jamo, keycaps, Thai, Devanagari); the failed-task line goes
through RESULT_CHARS; the grouped approval card shows its whole detail.

Real app path: the Rig of test_channels_telegram (the app on a loopback port, a fake Telegram, the model scripted per turn)."""

import asyncio
import json
import math
import unicodedata

import pytest

from assistant.activity import RESULT_CHARS, Activity, told
from assistant.channels.manager import MAX_BACKOFF
from assistant.providers import Done, TextDelta, ToolCall
from assistant.store import Store

from test_channels_telegram import Rig, err, msg, until

OK = {"ok": True, "result": {"message_id": 5}}
# distinct words: a repeated text would be collapsed by the reply before it is sent
LONG = " ".join(f"w{j}x{j % 97}" for j in range(1300)) + " END-OF-LONG"   # about 10,000 characters, one paragraph: three parts


def steps(*answers):
    return [[TextDelta(a), Done("stop")] for a in answers]


# ----------------------------------------------------------------------------------------------- M1: no wait under the chat lock
async def test_r4_a_rate_limit_wait_does_not_hold_the_chat_for_the_next_message(tmp_path):
    r = Rig(tmp_path, *steps(LONG, "Second answer"))
    async with r:
        await r.pair()
        r.fake.script["sendMessage"] = [OK, err(429, "Too Many Requests", retry_after=60)]
        seen_during_wait: list[bool] = []

        async def wait_and_watch(seconds):
            r.sleeps.append(seconds)
            for _ in range(200):                       # up to about 2 s: the next message's answer is sent meanwhile
                if any("Second answer" in s for s in r.sent()):
                    break
                await asyncio.sleep(0.01)
            seen_during_wait.append(any("Second answer" in s for s in r.sent()))
        r.mgr._sleep = wait_and_watch
        r.fake.push(msg("long please", update_id=3))
        await until(lambda: r.sleeps)
        r.fake.push(msg("and a second one", update_id=4))
        await until(lambda: any("END-OF-LONG" in s for s in r.sent()), tries=500)
        assert r.sleeps == [60], "the provider's 60 seconds are waited once"
        assert seen_during_wait == [True], "the second message was answered while the first reply's parts waited"
        assert sum("w0x0 " in s for s in r.sent()) == 1, "no part is sent twice"
        assert sum("END-OF-LONG" in s for s in r.sent()) == 1


@pytest.mark.parametrize("value", [float("inf"), float("nan"), -5, "soon"])
async def test_r4_a_retry_after_that_is_not_a_wait_counts_as_missing(tmp_path, value):
    """inf, nan, negative and text: the default wait (5 s, the channels' own default), then the text goes on and nothing is told."""
    r = Rig(tmp_path, *steps(LONG))
    async with r:
        await r.pair()
        r.fake.script["sendMessage"] = [OK, err(429, "Too Many Requests", retry_after=value)]
        r.fake.push(msg("long please", update_id=3))
        await until(lambda: any("END-OF-LONG" in s for s in r.sent()), tries=500)
        assert r.sleeps == [5.0], f"Retry-After {value!r} is waited as the default, not as asked"
        assert sum("END-OF-LONG" in s for s in r.sent()) == 1
        told = [row for row in r.store._all("SELECT title FROM notifications") if "did not reach" in row["title"]]
        assert told == []


@pytest.mark.parametrize("value, words", [(10 ** 9, "about 11575 days"), (3600, "about 60 minutes"), (7200, "about 2 hours"),
                                          (600, "about 10 minutes")])
async def test_r4_a_longer_asked_wait_is_not_slept_and_the_owner_is_told_once(tmp_path, value, words):
    r = Rig(tmp_path, *steps(LONG))
    async with r:
        await r.pair()
        r.fake.script["sendMessage"] = [OK, err(429, "Too Many Requests", retry_after=value)]
        r.fake.push(msg("long please", update_id=3))
        await until(lambda: any("rest of the message" in s for s in r.sent()))
        await asyncio.sleep(0.2)
        assert r.sleeps == [], "a wait longer than MAX_BACKOFF is not slept, not even in part"
        assert value > MAX_BACKOFF
        rows = r.store._all("SELECT title, body FROM notifications")
        told = [row for row in rows if "did not reach" in row["title"]]
        assert len(told) == 1, "the owner is told once"
        assert words in told[0]["body"], told[0]["body"]
        assert "the rest is in the Kelo app" in told[0]["body"]
        assert sum("END-OF-LONG" in s for s in r.sent()) == 0, "the rest is not sent, not even later"
        assert len([s for s in r.sent() if "rest of the message" in s]) == 1, "the messenger gets one line"


async def test_r4_a_short_asked_wait_is_waited_and_the_send_resumes_at_the_failed_part(tmp_path):
    r = Rig(tmp_path, *steps(LONG))
    async with r:
        await r.pair()
        r.fake.script["sendMessage"] = [OK, err(429, "Too Many Requests", retry_after=60)]
        r.fake.push(msg("long please", update_id=3))
        await until(lambda: any("END-OF-LONG" in s for s in r.sent()), tries=500)
        assert r.sleeps == [60]
        calls = [s for s in r.sent() if "Kelo" not in s]      # the pairing line and the courtesy line name Kelo; the parts do not
        # the fake records every call: the refused part (429) and its resend carry the same text, one after the other
        resent = [i for i in range(1, len(calls)) if calls[i] == calls[i - 1]]
        parts = [p for i, p in enumerate(calls) if i not in resent]
        assert len(resent) == 1, "the part that was refused is sent again once, after the wait"
        assert "".join("".join(p.split()) for p in parts) == "".join(LONG.split()), "every part arrives once, in order"


async def test_r4_an_edit_with_a_longer_asked_wait_is_not_slept(tmp_path):
    r = Rig(tmp_path, *steps("hi"))
    async with r:
        await r.pair()
        r.fake.script["editMessageText"] = [err(429, "Too Many Requests", retry_after=3600)]
        await r.mgr._edit(r.mgr._ch["telegram"], "7", "5", "a card")
        assert r.sleeps == [], "an edit that is asked to wait an hour is not slept"


async def test_r4_an_edit_with_an_infinite_retry_after_is_waited_as_the_default(tmp_path):
    r = Rig(tmp_path, *steps("hi"))
    async with r:
        await r.pair()
        r.fake.script["editMessageText"] = [err(429, "Too Many Requests", retry_after=float("inf"))]
        await r.mgr._edit(r.mgr._ch["telegram"], "7", "5", "a card")
        assert r.sleeps == [5.0]
        assert len([b for n, b in r.fake.calls if n == "editMessageText"]) == 2, "the edit is tried again after the default wait"


# ----------------------------------------------------------------------------------------- told(): whole graphemes, every cut offset
def _joins(ch: str) -> bool:
    """The stdlib rule for a character that belongs to the one before it (UAX #29 extend): marks, Hangul jamo V/T, keycap, emoji
    modifier and tags, and a joiner (ZWJ) which joins the next character."""
    cp = ord(ch)
    return (unicodedata.category(ch) in ("Mn", "Mc", "Me") or 0x1160 <= cp <= 0x11FF or 0xD7B0 <= cp <= 0xD7FF or cp == 0x20E3
            or cp == 0x0E33 or 0x1F3FB <= cp <= 0x1F3FF or 0xE0020 <= cp <= 0xE007F)


SAMPLES = {
    "hangul-jamo": "각" * 40,                 # decomposed syllables: a leading consonant, vowel, final
    "keycap": "1️⃣ 2️⃣ " * 30,
    "thai": "สวัสดีครับ " + "ก่ำ้ น" * 40,                     # Thai vowel and tone marks (category Mn, ccc 0)
    "devanagari": "नमस्ते " + "हिन्दी" * 40,                   # Devanagari vowel signs (Mc, Mn)
    "accent": "é" * 60,
    "flag-and-family": ("🇰🇷🇯🇵" + "👨‍👩‍👧") * 20,
    "thai-sara-am": "น\u0e33 สำหรับ คำ ค่ำ " * 30,                 # SARA AM after a consonant (Lo, spacing: joins it)
    "hindi-conjunct": "क\u094dष त\u094dर\u093f य " * 30,           # virama + consonant: the conjunct is one unit (GB9c)
}


@pytest.mark.parametrize("name", sorted(SAMPLES))
def test_r4_told_never_cuts_inside_a_grapheme_at_any_offset(name):
    s = SAMPLES[name]
    for n in range(1, len(s)):
        out = told(s, n)
        assert len(out) <= n, (name, n)
        if out == s:
            continue
        kept = out[:-1].rstrip()
        assert s.startswith(kept), (name, n)
        nxt = s[len(kept)]
        assert not _joins(nxt), (name, n, hex(ord(nxt)))
        assert not (len(kept) and kept[-1] == "‍"), (name, n)
        assert not (len(kept) and unicodedata.combining(kept[-1]) == 9), (name, n, "a virama is never the last kept character")


def test_r4_told_keeps_a_short_text_whole():
    assert told("ก่ำ้", 10) == "ก่ำ้"


# ---------------------------------------------------------------------------------------- the failed-task line is told through RESULT_CHARS
def test_r4_a_failed_task_line_is_cut_through_result_chars_with_the_mark(tmp_path):
    act = Activity(Store(tmp_path / "a.db"))
    tid = act.start_task("a long one")
    act.finish_task(tid, "failed", error="E" * 600)
    line = act.task(tid)["result"]
    assert len(line) <= RESULT_CHARS
    assert line.endswith("…"), "a shortened line says so"
    assert line.startswith("Failed: EEE"), "the line starts with the failure words"


# ------------------------------------------------------------------------- a grouped approval card (two requests in one step): whole
async def test_r4_a_grouped_approval_card_shows_every_request_whole(tmp_path):
    import httpx
    from assistant.server import create_app
    from test_agent_profile import app_settings, approval_tool
    from test_server import AUTH, Running, scripted

    first = json.dumps({"to": "bob", "text": "one " * 120 + " END1"})
    second = json.dumps({"to": "ann", "text": "two " * 120 + " END2"})
    fn = scripted([ToolCall("c1", "send", first), ToolCall("c2", "send", second), Done("tool_calls")], [TextDelta("ok"), Done("stop")])
    ran: list = []
    app = create_app(app_settings(tmp_path), tools=[approval_tool("send", ran, shares_card=True)], stream_fn=fn)
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        await c.post("/api/turns", json={"text": "send both"})
        items = []
        for _ in range(300):
            items = (await c.get("/api/approvals/pending")).json()["items"]
            if items:
                break
            await asyncio.sleep(0.02)
        assert items, "the grouped card is pending"
        card = items[0]
        whole = json.dumps(card, ensure_ascii=False)
        assert "END1" in whole and "END2" in whole, "every request of the step is whole on the card, not cut at 300 characters"
        assert "END1" in card["detail"] and "END2" in card["detail"], "the grouped detail lists both requests, whole"
        assert len(card["steps"]) == 2, card["steps"]
        assert card["steps"][0]["detail"].endswith("END1") and card["steps"][1]["detail"].endswith("END2"), "each request's own detail is whole"
        await c.post(f"/api/approvals/{card['approval_id']}", json={"approve": False})


# ------------------------------------------------- a cancel while a wait re-takes the chat lock: the lock is not released by it
def _gated_model(starts, hold):
    """Each owner message's model turn: the text names the message ("first" / "second" / "third"); a "second" turn holds the
    channel's line until `hold` is set (it is the turn that owns the lock while the first reply's wait ends)."""
    from assistant.providers import Done as _Done, TextDelta as _TextDelta

    async def fn(prov, request, **kw):
        last = [m for m in request.messages if m.get("role") == "user"][-1]["content"]
        if "second" in last:
            starts.append("second")
            await hold.wait()
            yield _TextDelta("Second answer")
        elif "third" in last:
            starts.append("third")
            yield _TextDelta("Third answer")
        else:
            starts.append("first")
            yield _TextDelta(LONG)
        yield _Done("stop")
    return fn


def _first_chat_task(mgr):
    holder = mgr._holder.get("telegram")
    return next(t for t in mgr._chats.get("telegram", set()) if t is not holder and not t.done())


async def test_r4_a_cancel_during_the_lock_retake_does_not_free_the_next_turns_lock(tmp_path):
    starts: list[str] = []
    hold = asyncio.Event()
    r = Rig(tmp_path, model=_gated_model(starts, hold))
    async with r:
        await r.pair()
        r.fake.script["sendMessage"] = [OK, err(429, "Too Many Requests", retry_after=60)]
        gate = asyncio.Event()
        slept: list[float] = []

        async def wait_for_the_gate(seconds):
            slept.append(seconds)
            await gate.wait()
        r.mgr._sleep = wait_for_the_gate
        r.fake.push(msg("first please", update_id=3))
        await until(lambda: slept)                                   # the first reply waits: the line is released
        r.fake.push(msg("second please", update_id=4))
        await until(lambda: "second" in starts)                      # the second turn now holds the line
        first = _first_chat_task(r.mgr)
        gate.set()                                                   # the wait ends: the first reply wants the line back
        await asyncio.sleep(0.05)
        first.cancel()                                               # ... and is cancelled while it waits for it
        await until(lambda: first.done())
        assert first.cancelled(), "the cancelled reply ends as cancelled, with no other exception"
        assert r.mgr._locks["telegram"].locked(), "the second turn still holds the line"
        r.fake.push(msg("third please", update_id=5))
        await asyncio.sleep(0.5)
        assert "third" not in starts, "a third turn does not start inside the second turn"
        hold.set()
        await until(lambda: "third" in starts, tries=500)
        await until(lambda: any("Third answer" in s for s in r.sent()), tries=500)
        assert starts == ["first", "second", "third"], starts
        await until(lambda: not r.mgr._locks["telegram"].locked(), tries=500)   # the third turn ends and gives the line back


async def test_r4_a_single_cancel_during_the_wait_ends_cleanly_and_the_next_message_is_answered(tmp_path):
    starts: list[str] = []
    hold = asyncio.Event()
    hold.set()
    r = Rig(tmp_path, model=_gated_model(starts, hold))
    async with r:
        await r.pair()
        r.fake.script["sendMessage"] = [OK, err(429, "Too Many Requests", retry_after=60)]
        never = asyncio.Event()
        slept: list[float] = []

        async def wait_forever(seconds):
            slept.append(seconds)
            await never.wait()
        r.mgr._sleep = wait_forever
        r.fake.push(msg("first please", update_id=3))
        await until(lambda: slept)
        first = _first_chat_task(r.mgr)
        first.cancel()
        await until(lambda: first.done())
        assert first.cancelled()
        assert not r.mgr._locks["telegram"].locked(), "the cancelled wait does not keep the line"
        assert r.mgr._holder.get("telegram") is None
        r.mgr._sleep = lambda seconds: asyncio.sleep(0)
        r.fake.push(msg("third please", update_id=4))
        await until(lambda: "third" in starts, tries=500)
        await until(lambda: any("Third answer" in s for s in r.sent()), tries=500)


# ------------------------------------------------ a card that waits for a 429 must not deadlock with the next message (Revision 5)
async def test_r4_a_card_whose_send_waits_for_a_429_is_sent_and_the_next_message_is_answered_after_the_turn(tmp_path):
    from test_agent_profile import approval_tool
    from assistant.providers import ToolCall

    ran: list = []

    async def model(prov, request, **kw):
        if request.messages[-1].get("role") == "tool":
            yield TextDelta("Card answered")
            yield Done("stop")
            return
        user = [m for m in request.messages if m.get("role") == "user"][-1]["content"]
        if "second" in user:
            yield TextDelta("Second answer")
            yield Done("stop")
            return
        yield ToolCall("c1", "send", json.dumps({"to": "bob", "text": "hi"}))
        yield Done("tool_calls")

    r = Rig(tmp_path, model=model, tools=[approval_tool("send", ran)])
    async with r:
        await r.pair()
        r.fake.script["sendMessage"] = [err(429, "Too Many Requests", retry_after=3)]   # the approval card's send
        gate = asyncio.Event()
        slept: list[float] = []

        async def wait_for_the_gate(seconds):
            slept.append(seconds)
            await gate.wait()
        r.mgr._sleep = wait_for_the_gate
        r.fake.push(msg("first please", update_id=3))
        await until(lambda: slept)                                   # the card is waiting for its send
        r.fake.push(msg("second please", update_id=4))
        await asyncio.sleep(0.3)                                     # the next message is read while the card waits
        gate.set()
        await until(lambda: len([b for b in r.fake.of("sendMessage") if "reply_markup" in b]) >= 2, tries=500)   # the card is sent
        pending = []
        for _ in range(200):
            pending = (await r.c.get("/api/approvals/pending")).json()["items"]
            if pending:
                break
            await asyncio.sleep(0.02)
        assert pending, "the approval is pending"
        await r.c.post(f"/api/approvals/{pending[0]['approval_id']}", json={"approve": True})
        await until(lambda: any("Card answered" in s for s in r.sent()), tries=500)
        await until(lambda: any("Second answer" in s for s in r.sent()), tries=500)
        texts = r.sent()
        card = next(i for i, b in enumerate(r.fake.of("sendMessage")) if "reply_markup" in b)
        assert card >= 0 and ran, "the card was sent and the send ran"
        answered = next(i for i, s in enumerate(texts) if "Card answered" in s)
        second = next(i for i, s in enumerate(texts) if "Second answer" in s)
        assert answered < second, "the next message is answered after the turn that asked the card"


async def test_r4_a_send_that_is_not_the_line_holders_never_releases_a_turns_line(tmp_path):
    """A notice sent by a task that is not the chat turn (a final-parts send from another task) waits for its Retry-After: the
    chat turn keeps the line through that wait. Without the holder check the wait would release a line it does not hold."""
    starts: list[str] = []
    hold = asyncio.Event()
    r = Rig(tmp_path, model=_gated_model(starts, hold))
    async with r:
        await r.pair()
        r.fake.push(msg("second please", update_id=3))
        await until(lambda: "second" in starts)                     # the chat turn is running and holds the line
        chat = r.mgr._holder.get("telegram")
        assert chat is not None
        r.fake.script["sendMessage"] = [err(429, "Too Many Requests", retry_after=3)]
        gate = asyncio.Event()
        slept: list[float] = []

        async def wait_for_the_gate(seconds):
            slept.append(seconds)
            await gate.wait()
        r.mgr._sleep = wait_for_the_gate
        note = asyncio.ensure_future(r.mgr._send(r.mgr._ch["telegram"], "7", "a notice", final=True))
        await until(lambda: slept)
        assert r.mgr._locks["telegram"].locked(), "the notice's wait does not release the chat turn's line"
        assert r.mgr._holder.get("telegram") is chat
        gate.set()
        await asyncio.wait_for(note, 5)
        assert any("a notice" in x for x in r.sent())
        hold.set()
        await until(lambda: any("Second answer" in s for s in r.sent()), tries=500)
