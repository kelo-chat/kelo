"""A reply that ends without the model's own end (stopped by the owner, a provider error or stall, the output limit) never loses what
the secret masker was holding back, and never lets a key, or any start of one, through (agent/found_secrets.py `Masker`, agent/loop.py).

The masker holds the unfinished last word of the streamed text when more letters could make it a key (`_could_grow`). At the end of a
step or at a tool call it passes that word on after `secret_guard.find` (`Masker.finish`); a stopped reply never asked it, so the word
was lost ("Rooms left: 1" showed "Rooms left: "). On a stop the word may be cut in the middle: it is passed on only through the masker's
stop rule (`Masker.stop`): a key `find` sees is hidden as always, and a held word that could still grow into a key is "[hidden]" too.
A reply cut by the output limit goes on in the next step: the masker carries its held word over, so a key split by the cut is found
whole. The shown text and the stored text agree. Every server here has a home folder (Settings.home_dir), as every real server has:
reply_paths then holds text that looks like the start of a link, so the order masker -> reply_paths -> repeat guard is under test too.
Fake model, no network; synthetic fake keys only."""

import asyncio
import json
import logging

import httpx
import pytest

from assistant.agent import Tool, run_agent
from assistant.agent.loop import AssistantText
from assistant.providers import Done, TextDelta, ToolCall
from assistant.providers.types import ProviderStalled
from assistant.server import create_app

from test_server import AUTH, Running, follow, settings

HIDDEN = "[hidden]"
KEY = "sk-proj-Zq81LmN0pQrStUvWxYz4567AbCdEfGh"   # synthetic, the shape of test_found_secrets.KEY
SHORT = "sk-proj-Zq81LmN0"                        # its first 16 characters: too short for secret_guard.find on its own
PIECES = ("Zq81L", "mN0pQ", "RStUv", "pQrSt", "AbCdEf")   # no part of the key may be shown or stored


def shown(events):
    return "".join(str(e.get("text", "")) for e in events if e.get("type") == "text")


def leaks(text):
    return [p for p in (KEY, SHORT, *PIECES) if p in text]


def chat_passes(*passes, stop_after=None, server=True):
    """The model's chat passes in order (each a list of events; an exception in it is raised there); through the server, its own side
    calls (purpose not "chat") get nothing (`server`: False for run_agent called directly, whose requests carry no purpose).
    `stop_after`: an asyncio.Event set when the last pass has written, which then waits for ever (still writing when it is stopped)."""
    it, calls = iter(passes), []

    async def fn(provider, request, **kw):
        if server and request.purpose != "chat":
            yield Done("stop")
            return
        calls.append(request)
        step = next(it)
        for ev in step:
            if isinstance(ev, BaseException):
                raise ev
            yield ev
        if stop_after is not None and len(calls) == len(passes):
            stop_after.set()
            await asyncio.Event().wait()
    fn.calls = calls
    return fn


async def stored_reply(c):
    return [m["content"] for m in (await c.get("/api/messages")).json() if m["role"] == "assistant"]


async def stopped_turn(tmp_path, *passes, tools=()):
    """Start a reply, wait until its last pass has written, stop it (DELETE, the owner's stop button), return (events, stored)."""
    written = asyncio.Event()
    fn = chat_passes(*passes, stop_after=written)
    app = create_app(settings(db_path=str(tmp_path / "a.db"), browser_worker=False, home_dir=str(tmp_path / "home")), tools=list(tools), stream_fn=fn)
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        tid = (await c.post("/api/turns", json={"text": "how many rooms are left?"})).json()["id"]
        await asyncio.wait_for(written.wait(), 10)
        await c.delete(f"/api/turns/{tid}")
        events = await follow(c, tid)
        stored = await stored_reply(c)
    return events, stored


async def ended_turn(tmp_path, *passes):
    """A reply that ends by itself (done, an error, a stall)."""
    fn = chat_passes(*passes)
    app = create_app(settings(db_path=str(tmp_path / "a.db"), browser_worker=False, home_dir=str(tmp_path / "home")), tools=[], stream_fn=fn)
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        tid = (await c.post("/api/turns", json={"text": "how many rooms are left?"})).json()["id"]
        events = await follow(c, tid)
        stored = await stored_reply(c)
    return events, stored


# ------------------------------------------------------------------------------------------- the owner stops the reply (DELETE)
async def test_a_stopped_reply_does_not_lose_the_word_the_masker_held(tmp_path):
    events, stored = await stopped_turn(tmp_path, [TextDelta("Rooms left: 1")])
    text = shown(events)
    after = text.rsplit("Rooms left:", 1)[-1]
    assert after.strip(), f"the last word was lost on the stop: the reply shows {text!r}"
    assert after.strip() == HIDDEN          # "1" could still grow into a key (a digit, masker _could_grow): masked, never shown bare
    assert stored and stored[-1].strip() == text.strip()                      # stored as shown


async def test_a_stop_after_a_tool_step_does_not_lose_the_held_word_either(tmp_path):
    async def lookup(args):
        return "found"
    events, stored = await stopped_turn(
        tmp_path, [TextDelta("Rooms left: 12 tonight."), ToolCall("c1", "lookup", "{}"), Done("tool_calls")],
        [TextDelta("Rooms left: 1")], tools=[Tool("lookup", "lookup", {"type": "object"}, lookup)])
    text = shown(events)
    assert text.rstrip().endswith("Rooms left: " + HIDDEN), text
    assert stored and stored[-1].strip().endswith("Rooms left: " + HIDDEN)


async def test_a_stop_in_the_middle_of_a_key_never_shows_its_start(tmp_path):
    events, stored = await stopped_turn(tmp_path, [TextDelta("Your key is "), TextDelta(SHORT)])
    text, saved = shown(events), json.dumps(stored)
    assert not leaks(text) and not leaks(json.dumps(events)) and not leaks(saved)
    assert text.rstrip().endswith("Your key is " + HIDDEN), text              # not silently gone: masked
    assert stored[-1].strip() == text.strip()


async def test_a_key_split_over_the_last_pieces_before_a_stop_is_hidden_whole(tmp_path):
    events, stored = await stopped_turn(tmp_path, [TextDelta("Your key is sk-proj-Zq81L"), TextDelta("mN0pQrStUvWxYz4567AbCd")])
    text = shown(events)
    assert not leaks(text) and not leaks(json.dumps(stored))
    assert text.rstrip().endswith("Your key is " + HIDDEN), text
    assert stored[-1].strip() == text.strip()


async def test_a_stop_right_after_a_key_hides_the_key_and_keeps_what_follows_it(tmp_path):
    events, stored = await stopped_turn(tmp_path, [TextDelta(f"Your key is {KEY}.")])
    text = shown(events)
    assert not leaks(text) and not leaks(json.dumps(stored))
    assert text.rstrip().endswith("Your key is " + HIDDEN + "."), text      # the full stop is no part of a key: passed on
    assert stored[-1].strip() == text.strip()


async def test_a_stop_after_a_finished_word_changes_nothing(tmp_path):
    events, stored = await stopped_turn(tmp_path, [TextDelta(f"Your key is {KEY} and rooms left: 1 ")])
    text = shown(events)
    assert not leaks(text) and HIDDEN not in text.rsplit("rooms left:", 1)[-1]
    assert text.rstrip().endswith("Your key is " + HIDDEN + " and rooms left: 1"), text
    assert stored[-1].strip() == text.strip()


# ------------------------------------------------------------------------------------------- the provider fails or stalls mid-reply
async def test_a_provider_error_mid_reply_passes_on_the_held_word_before_the_error(tmp_path):
    events, stored = await ended_turn(tmp_path, [TextDelta("Rooms left: 1"), RuntimeError("connection dropped")])
    kinds = [e["type"] for e in events]
    assert "error" in kinds
    before = shown(events[:kinds.index("error")])
    assert before.rstrip().endswith("Rooms left: " + HIDDEN), before          # in its place, before the error line
    assert stored and stored[-1].strip().startswith(before.strip())


async def test_a_provider_stall_mid_key_never_shows_the_start_of_the_key(tmp_path):
    events, stored = await ended_turn(tmp_path, [TextDelta("Your key is "), TextDelta(SHORT), ProviderStalled(90)])
    text = shown(events)
    assert not leaks(text) and not leaks(json.dumps(events)) and not leaks(json.dumps(stored))
    assert text.rstrip().endswith("Your key is " + HIDDEN), text


# ------------------------------------------------------------------------------------------- the output limit cuts the reply
async def test_a_key_split_by_the_output_limit_is_hidden_whole(tmp_path):
    events, stored = await ended_turn(tmp_path, [TextDelta("Your key is " + SHORT), Done("length")],
                                      [TextDelta("pQrStUvWxYz4567AbCdEfGh and that is all."), Done("stop")])
    text = shown(events)
    assert not leaks(text) and not leaks(json.dumps(events)) and not leaks(json.dumps(stored)), text
    assert "Your key is " + HIDDEN + " and that is all." in text, text
    assert stored[-1].strip() == text.strip()


async def test_a_word_split_by_the_output_limit_stays_one_word():
    passes = chat_passes([TextDelta("Rooms left: 1"), Done("length")], [TextDelta("2 tonight."), Done("stop")], server=False)
    events = [ev async for ev in run_agent("p", "m", [{"role": "user", "content": "rooms?"}], [], stream_fn=passes, max_steps=4)]
    assert "".join(ev.text for ev in events if isinstance(ev, AssistantText)) == "Rooms left: 12 tonight."
    second = passes.calls[1].messages                                         # the model is asked to go on from its own last word
    assert any(m.get("role") == "assistant" and str(m.get("content") or "").endswith("Rooms left: 1") for m in second)


async def test_a_reply_that_ends_on_the_output_limit_never_shows_the_start_of_a_key():
    # max_steps=1: the cut first step goes on in the closing pass, which is cut too and ends the run (no third step)
    passes = chat_passes([TextDelta("Rooms left: 1"), Done("length")], [TextDelta("2. Your key is " + SHORT), Done("length")],
                         server=False)
    events = [ev async for ev in run_agent("p", "m", [{"role": "user", "content": "rooms?"}], [], stream_fn=passes, max_steps=1)]
    text = "".join(ev.text for ev in events if isinstance(ev, AssistantText))
    assert not leaks(text), text
    assert "Rooms left: 12. Your key is " + HIDDEN in text, text


# ------------------------------------------------------------------------------------------- the loop is closed at a yield
async def test_a_pass_closed_while_a_word_is_held_gives_the_word_back_once():
    from assistant.agent.loop import Unshown                                   # new (this card): main has none
    unshown = Unshown()
    passes = chat_passes([TextDelta("Rooms left: 1")], stop_after=asyncio.Event(), server=False)
    agen = run_agent("p", "m", [{"role": "user", "content": "rooms?"}], [], stream_fn=passes, max_steps=4, unshown=unshown)
    first = await agen.__anext__()
    assert isinstance(first, AssistantText) and first.text == "Rooms left: "
    await agen.aclose()                                                       # the turn stops while its reader takes this event
    assert unshown.take() == HIDDEN
    assert unshown.take() == ""                                               # once


async def test_a_pass_that_ended_by_itself_has_nothing_left_to_give():
    from assistant.agent.loop import Unshown
    unshown = Unshown()
    passes = chat_passes([TextDelta("Rooms left: 1"), Done("stop")], server=False)
    events = [ev async for ev in run_agent("p", "m", [{"role": "user", "content": "rooms?"}], [], stream_fn=passes, max_steps=4,
                                           unshown=unshown)]
    assert "".join(ev.text for ev in events if isinstance(ev, AssistantText)) == "Rooms left: 1"   # the model's own end: finish()
    assert unshown.take() == ""


# ------------------------------------------------------------------------------------------- a fallback replaces the failed attempt
async def test_a_fallback_after_a_held_word_shows_only_the_fallback(monkeypatch, tmp_path):
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    from assistant.server import Settings
    from test_server import TOKEN

    async def fn(provider, request, **kw):
        if request.purpose != "chat":
            yield Done("stop")
            return
        if provider == "openrouter":
            yield TextDelta(SHORT)                                            # held, nothing shown yet: the attempt is not committed
            raise RuntimeError("HTTP 500")
        yield TextDelta("Two rooms."); yield Done("stop")

    app = create_app(Settings(token=TOKEN, cdp_host=None, db_path=str(tmp_path / "a.db"), home_dir=str(tmp_path / "home")), tools=[], stream_fn=fn)
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        await c.put("/api/profile", json={"provider": "openrouter", "model": "big/model",
                                          "fallback_provider": "deepseek", "fallback_model": "small"})
        await c.put("/api/providers/deepseek/key", json={"api_key": "fake-deepseek-0000"})
        tid = (await c.post("/api/turns", json={"text": "rooms?"})).json()["id"]
        events = await follow(c, tid)
        stored = await stored_reply(c)
    assert "fallback" in [e["type"] for e in events]
    assert shown(events) == "Two rooms." and stored[-1] == "Two rooms."       # nothing of the replaced attempt, not even "[hidden]"
    assert not leaks(json.dumps(events))


async def test_a_fallback_that_fails_before_it_writes_says_nothing_of_the_replaced_attempt(monkeypatch, tmp_path):
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    import assistant.server as server_module
    from assistant.server import Settings
    from test_server import TOKEN

    real, made = server_module.run_agent, []

    def run_agent_once(*a, **kw):   # the fallback's pass breaks before its first step (a stand-in for any failure there)
        made.append(a[0])
        if len(made) > 1:
            raise RuntimeError("could not start")
        return real(*a, **kw)
    monkeypatch.setattr(server_module, "run_agent", run_agent_once)

    async def held_only(provider, request, **kw):
        if request.purpose != "chat":
            yield Done("stop")
            return
        yield TextDelta(SHORT)                                               # held, nothing shown: the attempt is not committed
        raise RuntimeError("HTTP 500")

    app = create_app(Settings(token=TOKEN, cdp_host=None, db_path=str(tmp_path / "a.db"), home_dir=str(tmp_path / "home")), tools=[], stream_fn=held_only)
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        await c.put("/api/profile", json={"provider": "openrouter", "model": "big/model",
                                          "fallback_provider": "deepseek", "fallback_model": "small"})
        await c.put("/api/providers/deepseek/key", json={"api_key": "fake-deepseek-0000"})
        tid = (await c.post("/api/turns", json={"text": "rooms?"})).json()["id"]
        events = await follow(c, tid)
        stored = await stored_reply(c)
    assert len(made) == 2 and "fallback" in [e["type"] for e in events] and "error" in [e["type"] for e in events]
    assert HIDDEN not in shown(events) and not leaks(json.dumps(events)) and not leaks(json.dumps(stored))


async def test_a_cut_reply_whose_reader_left_never_shows_the_start_of_a_key():
    # the step is cut by the output limit; before the next step the reader has left (run_agent `leave`): the run stops there
    passes = chat_passes([TextDelta("Your key is " + SHORT), Done("length")], server=False)
    events = [ev async for ev in run_agent("p", "m", [{"role": "user", "content": "key?"}], [], stream_fn=passes, max_steps=4,
                                           leave=lambda: True)]
    text = "".join(ev.text for ev in events if isinstance(ev, AssistantText))
    assert len(passes.calls) == 1 and not leaks(text), text
    assert text == "Your key is " + HIDDEN


async def test_a_cut_job_step_at_the_end_of_its_budget_never_shows_the_start_of_a_key():
    # a job's run (no wrap-up pass): the cut step was its last one, so it ends there
    passes = chat_passes([TextDelta("Your key is " + SHORT), Done("length")], server=False)
    events = [ev async for ev in run_agent("p", "m", [{"role": "user", "content": "key?"}], [], stream_fn=passes, max_steps=1,
                                           wrap_up=False)]
    text = "".join(ev.text for ev in events if isinstance(ev, AssistantText))
    assert len(passes.calls) == 1 and not leaks(text), text
    assert text == "Your key is " + HIDDEN


# ------------------------------------------------------------------------------------------- the cut prefix goes nowhere but the same provider
def everywhere(tmp_path):
    """Every byte the run left in its database (the conversation, the tasks and notifications, the activity log), WAL included."""
    return b"".join(p.read_bytes() for p in sorted(tmp_path.glob("a.db*")))


async def test_the_prefix_of_a_cut_key_is_never_shown_stored_logged_or_sent_to_another_provider(monkeypatch, tmp_path, caplog):
    import logging
    caplog.set_level(logging.DEBUG)
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    from assistant.server import Settings
    from test_server import TOKEN

    sent_to_fallback = []

    async def fn(provider, request, **kw):
        if request.purpose != "chat":
            yield Done("stop")
            return
        if provider == "openrouter":
            if not any(m.get("role") == "assistant" for m in request.messages):
                yield TextDelta(SHORT)                                         # the whole first step is the start of a key: cut by the limit
                yield Done("length")
                return
            raise RuntimeError("HTTP 500")                                      # the step that goes on fails: the fallback answers instead
        sent_to_fallback.append(json.dumps([m for m in request.messages], default=str))
        yield TextDelta("Two rooms."); yield Done("stop")

    app = create_app(Settings(token=TOKEN, cdp_host=None, db_path=str(tmp_path / "a.db"), home_dir=str(tmp_path / "home")), tools=[], stream_fn=fn)
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        await c.put("/api/profile", json={"provider": "openrouter", "model": "big/model",
                                          "fallback_provider": "deepseek", "fallback_model": "small"})
        await c.put("/api/providers/deepseek/key", json={"api_key": "fake-deepseek-0000"})
        tid = (await c.post("/api/turns", json={"text": "rooms?"})).json()["id"]
        events = await follow(c, tid)
        stored = await stored_reply(c)
    assert "fallback" in [e["type"] for e in events]
    assert sent_to_fallback and not any(leaks(s) for s in sent_to_fallback)       # never to another provider
    assert not leaks(shown(events)) and not leaks(json.dumps(events))             # never shown
    assert not leaks(json.dumps(stored))                                          # never stored
    assert not any(p.encode() in everywhere(tmp_path) for p in (SHORT, *PIECES))  # not in the activity log, tasks, notifications
    assert not leaks(caplog.text)                                                 # never logged


# ------------------------------------------------------------------------------------------- with the repeat guard (repeats.py)
async def test_a_stopped_reply_whose_last_word_was_held_reaches_shown_and_stored_text_once_through_the_repeat_guard(tmp_path):
    # the second step starts as the first one did (the repeat guard holds its text while it may be the earlier run again) and ends on a
    # word the masker holds: the stop passes the masker's text through the guard, then reply_paths, then the guard's own stop
    async def lookup(args):
        return "found"
    events, stored = await stopped_turn(
        tmp_path, [TextDelta("Rooms left: 12"), ToolCall("c1", "lookup", "{}"), Done("tool_calls")],
        [TextDelta("Rooms left: 12")], tools=[Tool("lookup", "lookup", {"type": "object"}, lookup)])
    text = shown(events)
    assert text.count(HIDDEN) == 1, text                                  # not doubled
    assert text.rstrip().endswith(HIDDEN) and "12" in text.split(HIDDEN)[0]   # not lost: the first step's words and the masked word
    # stored once: the record keeps the answer being written, not the line that led into the tool step (ReplyText), as it does today
    assert stored and stored[-1].strip() == "Rooms left: " + HIDDEN and json.dumps(stored).count(HIDDEN) == 1, stored


# ------------------------------------------------------------------------------------------- R1: the word a cut step carries
FAMILIES = {   # synthetic keys of every shape secret_guard knows (none is real); the sweep cuts each at every position
    "aws": "AKIA" + "ZQ81LMN0PQRSTUVW",
    "github": "ghp_" + "Zq81LmN0pQrStUvWxYz4567AbCdEfGhIjK",
    "google": "AIza" + "Zq81LmN0pQrStUvWxYz4567AbCdEfGhIjKl",
    "jwt": "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ6cTgxIn0.Zq81LmN0pQrStUv",
    "generic": "Zq81LmN0pQrStUvWxYz4567AbCdEfGhIjKlMnOpQrSt",
    "openai": KEY,
    "anthropic": "sk-ant-api03-Zq81LmN0pQrStUvWxYz4567AbCdEfGh",
    "stripe": "sk_live_Zq81LmN0pQrStUvWxYz4567",
    "slack": "xoxb-1234567890-Zq81LmN0pQrStUv",
}
CALL = '<tool_call>{"name":"lookup","arguments":{}}</tool_call>'


def leak_of(key, text, upto=None):
    """Whether the text shows the key's start (`upto` characters) or any six characters of it."""
    head = key[:upto] if upto else key
    return (len(head) >= 4 and head in text) or any(key[i:i + 6] in text for i in range(len(key) - 5))


def assert_no_key_anywhere(key, upto, text, events):
    """The key is in no part of what the turn produced: not in the shown text, not in the stored messages, not in the event log."""
    stored = " ".join(str(m.get("content") or "") for m in events[-1].new_messages)
    for where, blob in (("shown text", text), ("stored messages", stored), ("event log", " ".join(repr(e) for e in events))):
        assert not leak_of(key, blob, upto), (where, blob)


def assert_left_out_logged_once(caplog, key):
    """Q-A (b): the words agy wrote after a call were left out, noted once with provider and model only, never their content."""
    rows = [r.getMessage() for r in caplog.records if "left out" in r.getMessage()]
    assert len(rows) == 1 and AGY in rows[0] and "(m)" in rows[0], rows
    assert not leak_of(key, rows[0]) and "Value" not in rows[0] and "Key" not in rows[0], rows


def _held_by_masker(word):
    from assistant.agent.found_secrets import _could_grow
    return _could_grow(word)


AGY = "antigravity-oauth"   # the one provider whose tool calls are read out of its text (p-textcall-example)


async def agent_text(*passes, max_steps=6, provider="p", events_out=None, **kw):
    """`provider` "p" (an unknown name: its text is only text) as on main; AGY only for the cases that hold a text-call block."""
    async def lookup(args):
        return "found"
    fn = chat_passes(*passes, server=False)
    events = [ev async for ev in run_agent(provider, "m", [{"role": "user", "content": "key?"}], [Tool("lookup", "lookup", {"type": "object"}, lookup)],
                                           stream_fn=fn, max_steps=max_steps, **kw)]
    if events_out is not None:
        events_out[:] = events
    return "".join(ev.text for ev in events if isinstance(ev, AssistantText)), fn


async def test_a_cut_key_prefix_is_hidden_when_the_next_step_adds_no_text_or_calls_or_cuts_again_at_every_position(caplog):
    caplog.set_level(logging.INFO, logger="assistant.agent")
    bad, runs = [], 0
    for family, key in FAMILIES.items():
        for c in range(1, len(key)):
            lead = "Value: "
            scripts = {
                "empty continuation": [[TextDelta(lead + key[:c]), Done("length")], [Done("stop")]],
                "tool call right after": [[TextDelta(lead + key[:c]), Done("length")], [ToolCall("c1", "lookup", "{}"), Done("tool_calls")],
                                          [TextDelta("ok."), Done("stop")]],
                "text after a call, cut": [[ToolCall("c0", "lookup", "{}"), TextDelta(lead + key[:c]), Done("length")],
                                           [TextDelta("ok."), Done("stop")]],
                "text-call block then the prefix, cut": [[TextDelta(CALL + " " + lead + key[:c]), Done("length")],
                                                         [TextDelta("ok."), Done("stop")]],
                "the rest follows": [[TextDelta(lead + key[:c]), Done("length")], [TextDelta(key[c:] + " done."), Done("stop")]],
            }
            for name, passes in scripts.items():
                for provider in ((AGY,) if name == "text-call block then the prefix, cut" else ("p", AGY)):
                    runs += 1
                    caplog.clear()
                    events: list = []
                    text, _ = await agent_text(*passes, provider=provider, events_out=events)
                    if name == "text-call block then the prefix, cut":   # agy: strict, and the dropped words are noted once
                        assert_no_key_anywhere(key, c, text, events)
                        assert_left_out_logged_once(caplog, key)
                    # a one-to-three letter fragment of a token with no key prefix is no key start and goes out as written (_could_grow holds a
                    # word only when it could grow into a key); nothing longer, and nothing a key shape could grow from, may show
                    kept = c < 4 and key[:c] in text and not _held_by_masker(key[:c])
                    # the words an agy reply writes after a call are not shown (p-textcall-example, Q-A b): that run only has to show no key
                    lost = HIDDEN not in text and not kept and name != "text-call block then the prefix, cut"
                    if leak_of(key, text, c if name != "the rest follows" else None) or lost:
                        bad.append((family, c, name, provider, text))
    assert runs > 1000 and not bad, f"{len(bad)} of {runs} runs show a key or lose its place: {bad[:3]}"


@pytest.mark.parametrize("provider", ["p", AGY])
async def test_a_key_cut_twice_in_a_row_does_not_end_the_reply_early(provider):
    passes = [[TextDelta("Key: " + KEY[:30]), Done("length")], [TextDelta(KEY[30:35]), Done("length")],
              [TextDelta(KEY[35:] + " and the rest of the reply."), Done("stop")]]
    text, fn = await agent_text(*passes, provider=provider)
    assert len(fn.calls) == 3, text                                           # the second cut is no repeat of the first: the reply goes on
    assert text == "Key: " + HIDDEN + " and the rest of the reply.", text
    assert not leak_of(KEY, text)


# ------------------------------------------------------------------------------------------- R1: survivors of the first review
async def test_a_retry_after_too_long_a_request_that_cannot_start_says_nothing_of_the_first_try(monkeypatch, tmp_path):
    import assistant.server as server_module
    class TooLong(Exception):
        status = 413                                                          # the provider's own answer: the request is too large

    real, made = server_module.run_agent, []

    def run_agent_once(*a, **kw):   # the second pass (the retry) breaks before its first step
        made.append(a[0])
        if len(made) > 1:
            raise RuntimeError("could not start")
        return real(*a, **kw)
    monkeypatch.setattr(server_module, "run_agent", run_agent_once)

    async def too_long(provider, request, **kw):
        if request.purpose != "chat":
            yield Done("stop")
            return
        yield TextDelta(SHORT)                                                # held, nothing shown: the attempt is not committed
        raise TooLong("request too large")

    app = create_app(settings(db_path=str(tmp_path / "a.db"), browser_worker=False, home_dir=str(tmp_path / "home")), tools=[], stream_fn=too_long)
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        tid = (await c.post("/api/turns", json={"text": "rooms?"})).json()["id"]
        events = await follow(c, tid)
        stored = await stored_reply(c)
    assert len(made) == 2 and "retry" in [e["type"] for e in events] and "error" in [e["type"] for e in events], [e["type"] for e in events]
    assert HIDDEN not in shown(events) and not leaks(json.dumps(events)) and not leaks(json.dumps(stored))


async def test_a_stop_hands_on_what_the_call_markup_filter_held_under_the_masker(tmp_path):
    # a fenced block the call filter holds (it may be a written tool call) is let go at the stop, through the masker like any text
    events, stored = await stopped_turn(tmp_path, [TextDelta('Here: ```json\n{"api_key": "' + SHORT)])
    text = shown(events)
    assert "api_key" in text, text                                            # not lost
    assert not leaks(text) and not leaks(json.dumps(events)) and not leaks(json.dumps(stored)), text
    assert stored[-1].strip() == text.strip()


# ------------------------------------------------------------------------------------------- R1 F4b: a key can start inside a word
async def test_a_key_that_starts_after_a_quote_or_an_equals_sign_is_held_like_one_that_starts_a_word():
    for lead, tail, rest in (('Config: key="', "AKIAZQ", "81LMN0PQRSTUVW"), ("Config: key=", "AKIA", "ZQ81LMN0PQRSTUVW"),
                             ('Config: {"api_key": "', "AKIAZQ", "81LMN0PQRSTUVW")):   # AKIA + 16 characters: the AWS shape
        # split over two pieces: the first ends inside the key's first letters
        text, _ = await agent_text([TextDelta(lead + tail), TextDelta(rest + "\" done."), Done("stop")])
        assert "AKIA" not in text and HIDDEN in text and text.endswith("done."), (lead, text)
    # a stop right after the first letters
    events, stored = await stopped_turn(__import__("pathlib").Path(__import__("tempfile").mkdtemp()), [TextDelta('Config: key="AKIAZQ')])
    assert "AKIA" not in shown(events) and "AKIA" not in json.dumps(stored) and shown(events).rstrip().endswith(HIDDEN), shown(events)


# ------------------------------------------------------------------------------------------- R1: what a carried word does not change
@pytest.mark.parametrize("provider", ["p", AGY])
async def test_a_word_that_got_its_end_in_the_next_step_does_not_make_that_step_s_last_word_a_stopped_one(provider):
    # the carried "1" is finished by the next step ("12 tonight."): the step's own last word "5" is the model's, passed on as written
    text, fn = await agent_text([TextDelta("Rooms left: 1"), Done("length")], [TextDelta("2 tonight. Total 5"), Done("stop")],
                                 provider=provider)
    assert text == "Rooms left: 12 tonight. Total 5", text
    assert len(fn.calls) == 2


async def test_a_cut_step_that_is_a_repeat_keeps_the_words_it_showed_in_the_models_history_and_hides_its_last_word():
    # step 2 is the text of step 1 again (a repeat is no new text): no third step; its shown words stay in its message, its cut word is hidden
    fn = chat_passes([TextDelta("Rooms 5 left 1"), Done("length")], [TextDelta("Rooms 5 left 1"), Done("length")], server=False)
    events = [ev async for ev in run_agent("p", "m", [{"role": "user", "content": "rooms?"}], [], stream_fn=fn, max_steps=4)]
    text = "".join(ev.text for ev in events if isinstance(ev, AssistantText))
    done = [ev for ev in events if not isinstance(ev, AssistantText)][-1]
    last = [m for m in done.new_messages if m.get("role") == "assistant"][-1]["content"]
    assert len(fn.calls) == 2 and HIDDEN in text, text
    assert "Rooms 5 left" in last and last.rstrip().endswith(HIDDEN), last


# ------------------------------------------------------------------------------------------- R2: a word a cut completes is the model's word
async def test_a_word_the_next_step_completes_is_shown_whole_not_hidden():                      # script A
    text, fn = await agent_text([TextDelta("Rooms left: 1"), Done("length")], [TextDelta("2"), Done("stop")])
    assert text == "Rooms left: 12" and len(fn.calls) == 2, text


async def test_a_word_the_next_step_completes_before_a_tool_call_is_shown_whole_not_hidden():  # script B
    text, fn = await agent_text([TextDelta("Rooms left: 1"), Done("length")],
                                [TextDelta("2"), ToolCall("c1", "lookup", "{}"), Done("tool_calls")], [TextDelta("ok"), Done("stop")])
    assert text == "Rooms left: 12\n\nok", text


async def test_a_held_first_word_that_is_cut_keeps_the_break_after_a_tool_step():
    text, _ = await agent_text([TextDelta("Checking."), ToolCall("c1", "lookup", "{}"), Done("tool_calls")],
                               [TextDelta("12"), Done("length")], [TextDelta("3 rooms"), Done("stop")])
    assert text == "Checking.\n\n123 rooms", text


# the same replies as the loop gave before a cut was carried over: a masker that holds nothing is the reference (it shows every word as
# it comes, and the loop's own joining of steps is the same)
class _PassThrough:
    carrying = False

    def feed(self, text):
        return text

    def finish(self):
        return ""

    stop = peek = finish

    def carry(self):
        pass


_WORDS = ["Rooms", "left:", "1", "12", "ai", "2026-12-02", "a1", "x-y", "user's", '"', "sk", "tonight.", "Checking.", "J'ai", "(", "OK",
          "Total", "5", "hello", "and", "\n\n", "?", "??", "'"]   # held words (digits, a dash, "sk"), marks, quotes: no key among them


def _replies(seed):
    """A random reply of one to four steps with no key in it: each step ends in a tool call, a cut or (the last) its own end; the text is
    cut at any character and arrives in pieces cut at any character; a step that goes on from a cut always adds text; no two steps are alike."""
    import random
    rng, steps, used, prev, n = random.Random(seed), [], set(), "", 0
    n = rng.randint(1, 4)
    for i in range(n):
        text = " ".join(rng.choice(_WORDS) for _ in range(rng.randint(0, 4)))
        if text and rng.random() < 0.5:
            text = text[:rng.randint(1, len(text))]
        if i and prev == "length" and not text:
            text = rng.choice(_WORDS)
        while text in used and text:
            text += " " + rng.choice(_WORDS)
        used.add(text)
        end = "stop" if i == n - 1 else rng.choice(["length", "length", "tool", "tool"])
        pieces, k = [], 0
        while k < len(text):
            j = rng.randint(k + 1, len(text))
            pieces.append(text[k:j])
            k = j
        evs = [TextDelta(p) for p in pieces]
        evs += [ToolCall(f"c{i}", "lookup", "{}"), Done("tool_calls")] if end == "tool" else [Done(end)]
        steps.append(evs)
        prev = end
    return steps + [[TextDelta("ok."), Done("stop")]] * 2   # spare steps: a nudge or a retry may ask for more


async def _shown_by_loop(steps):
    try:
        return (await agent_text(*steps, max_steps=8))[0]
    except Exception as e:   # noqa: BLE001 - the same failure on both sides counts as the same
        return "ERR " + type(e).__name__


async def test_a_cut_reply_without_a_key_shows_what_a_masker_that_holds_nothing_shows(monkeypatch):
    import assistant.agent.loop as loop_module
    seeds = range(2000)
    got = {s: await _shown_by_loop(_replies(s)) for s in seeds}
    monkeypatch.setattr(loop_module.found_secrets, "Masker", _PassThrough)
    ref = {s: await _shown_by_loop(_replies(s)) for s in seeds}
    differ = [(s, ref[s], got[s]) for s in seeds if got[s] != ref[s]]
    assert not differ, f"{len(differ)} of {len(seeds)} replies differ from the reference: {differ[:3]}"


# ------------------------------------------------------------------------------------------- R2: what the survivors of the second review pin
async def test_an_unknown_call_block_before_a_cut_key_start_keeps_the_hidden_word_and_the_order(caplog):
    caplog.set_level(logging.INFO, logger="assistant.agent")
    block = '<tool_call>{"name":"nope","arguments":{}}</tool_call>'
    events: list = []
    text, _ = await agent_text([TextDelta(block + " Key " + SHORT), Done("length")], [TextDelta("ok."), Done("stop")], provider=AGY,
                               events_out=events)
    # the words an agy reply writes after a call (here "Key ...") are not shown (p-textcall-example, Q-A b): no key anywhere (shown, stored,
    # event log), the dropped words are noted once with provider and model only, and the retry still answers
    assert_no_key_anywhere(KEY, len(SHORT), text, events)
    assert_left_out_logged_once(caplog, KEY)
    assert "ok." in text, text
    text, _ = await agent_text([ToolCall("c0", "lookup", "{}"), TextDelta("Rooms left: 1"), Done("length")], [TextDelta("ok."), Done("stop")])
    assert text.index("Rooms left: " + HIDDEN) < text.index("too long"), text              # the word first, then the note about the call


async def test_a_stop_passes_the_masker_before_reply_paths_before_the_repeat_guard(tmp_path):
    # the second step begins as the first one did (the guard holds it while it may be the first again) and ends on a held word: the
    # masker's text goes in first, so the guard sees the whole second run, which is no repeat of the first
    async def lookup(args):
        return "found"
    events, stored = await stopped_turn(
        tmp_path, [TextDelta("Rooms left: 12 tonight."), ToolCall("c1", "lookup", "{}"), Done("tool_calls")],
        [TextDelta("Rooms left: 12 tonight. 5")], tools=[Tool("lookup", "lookup", {"type": "object"}, lookup)])
    text = shown(events)
    assert text.rstrip().endswith("Rooms left: 12 tonight. " + HIDDEN) and text.count(HIDDEN) == 1, text   # the guard saw one run: the masker's word is its end
    assert stored and stored[-1].strip() == HIDDEN and json.dumps(stored).count(HIDDEN) == 1, stored   # the guard left out the run it had seen


# ------------------------------------------------------------------------------------------- R5: a key can start after any mark
async def test_a_key_after_any_mark_that_secret_guard_lets_a_key_start_after_is_held():
    for lead in ("**", "/", "#", "$", "%", "&", "*", "+", ".", "@", "\\", "^", "|", "~", "(", '"', "=", "'"):
        text, _ = await agent_text([TextDelta("Config: " + lead + "AKIAZQ"), TextDelta("81LMN0PQRSTUVW done."), Done("stop")])
        assert "AKIA" not in text and HIDDEN in text and text.endswith("done."), (lead, text)
        events, stored = await stopped_turn(__import__("pathlib").Path(__import__("tempfile").mkdtemp()), [TextDelta("Config: " + lead + "AKIAZQ")])
        assert "AKIA" not in shown(events) and "AKIA" not in json.dumps(stored), (lead, shown(events))
