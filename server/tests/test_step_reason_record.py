"""The model's reason for each step (card p-step-reason-record): the text a provider returns for a step is kept in the turn record, masked, and
goes nowhere else (never into a request, a history, a transcript). Scripted streams only; no real model."""

import json

import httpx

from assistant.agent import AgentDone, AgentReasoning, AgentThinking, AssistantText, Tool, ToolResult, ToolStarted, run_agent
from assistant.providers import ChatRequest, Done, Reasoning, TextDelta, Thinking, ToolCall, Usage, stream_chat
from assistant.server import serialize

from test_providers import client_for, sse

KEY = "sk-ant-api03-" + "Zq7xW2mK9pL4vN8rT1yB6cD3fG5hJ0sA"
REQ = ChatRequest(model="m", messages=[{"role": "user", "content": "hi"}])


def block(i, kind):
    return ("content_block_start", {"type": "content_block_start", "index": i, "content_block": {"type": kind}})


def delta(i, d):
    return ("content_block_delta", {"type": "content_block_delta", "index": i, "delta": d})


def stop(i):
    return ("content_block_stop", {"type": "content_block_stop", "index": i})


def tail(*extra):
    return (*extra, ("message_delta", {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 2}}))


async def run_stream(*events):
    def handler(request):
        return httpx.Response(200, content=sse(("message_start", {"type": "message_start", "message": {"usage": {"input_tokens": 1}}}), *events))
    return [e async for e in stream_chat("anthropic", REQ, api_key="k", client=client_for(handler))]


# ---- the anthropic wire --------------------------------------------------------------------------------------------------------------
async def test_a_thinking_block_gives_its_text_once_at_its_end_after_the_status():
    ev = await run_stream(block(0, "thinking"), delta(0, {"type": "thinking_delta", "thinking": "I need the "}),
                          delta(0, {"type": "thinking_delta", "thinking": "history link"}), delta(0, {"type": "signature_delta", "signature": "sig"}), stop(0),
                          block(1, "text"), delta(1, {"type": "text_delta", "text": "Yo"}), stop(1), *tail())
    assert [type(e).__name__ for e in ev if not isinstance(e, (Usage, Done))] == ["Thinking", "Reasoning", "TextDelta"]
    assert Reasoning("I need the history link") in ev and Thinking() in ev


async def test_an_empty_or_redacted_thinking_block_is_no_text_and_two_blocks_are_two_records_in_order():
    ev = await run_stream(block(0, "thinking"), delta(0, {"type": "thinking_delta", "thinking": ""}), stop(0),
                          block(1, "redacted_thinking"), stop(1),
                          block(2, "thinking"), delta(2, {"type": "thinking_delta", "thinking": "first"}), stop(2),
                          block(3, "thinking"), delta(3, {"type": "thinking_delta", "thinking": "second"}), stop(3), *tail())
    assert [e.text for e in ev if isinstance(e, Reasoning) and e.text] == ["first", "second"]
    assert all(e.text.strip() for e in ev if isinstance(e, Reasoning) and e.text) and not any("sig" in repr(e) for e in ev)


# ---- the loop: a private record, never part of the conversation ---------------------------------------------------------------------------
def scripted(*turns):
    seen = []
    it = iter(turns)

    async def fn(provider, request, **kw):
        seen.append(json.dumps(request.messages))
        for ev in next(it):
            yield ev
    fn.seen = seen
    return fn


def echo():
    async def handler(args):
        return "echo"
    return Tool("echo", "echo", {"type": "object", "properties": {}}, handler)


async def test_the_reason_is_recorded_masked_and_never_reaches_a_request_or_the_history():
    fn = scripted([Thinking(), Reasoning(f"I will read the page, then use {KEY} to sign in"), ToolCall("c1", "echo", "{}"), Done("tool_calls")],
                  [TextDelta("done"), Done("stop")])
    events = [e async for e in run_agent("p", "m", [{"role": "user", "content": "go"}], [echo()], stream_fn=fn)]
    reasons = [e for e in events if isinstance(e, AgentReasoning)]
    assert len(reasons) == 1 and "[hidden]" in reasons[0].text and KEY not in reasons[0].text and "I will read the page" in reasons[0].text
    order = [type(e).__name__ for e in events]
    assert order.index("AgentThinking") < order.index("AgentReasoning") < order.index("ToolStarted")       # the reason comes before the step's call
    assert all("I will read the page" not in r for r in fn.seen)                                              # never in a later request
    done = events[-1]
    assert isinstance(done, AgentDone) and "I will read the page" not in json.dumps(done.new_messages)
    assert serialize(reasons[0]) == {"type": "reasoning", "text": reasons[0].text}
    assert serialize(AgentThinking()) == {"type": "thinking"}


async def test_an_empty_reason_is_never_recorded_and_a_pass_that_only_reasoned_says_nothing_else():
    fn = scripted([Reasoning(""), Reasoning("  "), TextDelta("hi"), Done("stop")])
    events = [e async for e in run_agent("p", "m", [{"role": "user", "content": "go"}], [], stream_fn=fn)]
    assert not [e for e in events if isinstance(e, AgentReasoning)]
    assert [e.text for e in events if isinstance(e, AssistantText)] == ["hi"]


# ---- asking for the text: observe, then ask (providers/reasoning_ask.py) ----------------------------------------------------------------
import pytest

from assistant.providers import reasoning_ask, refused

ASKED = {"type": "adaptive", "display": "summarized"}


@pytest.fixture(autouse=True)
def clean_notes():
    reasoning_ask.on_change = refused.on_change = None
    reasoning_ask.forget()
    refused.forget()
    yield
    reasoning_ask.on_change = refused.on_change = None
    reasoning_ask.forget()
    refused.forget()


def message(*events):
    return sse(("message_start", {"type": "message_start", "message": {"usage": {"input_tokens": 1}}}), *events, *tail())


HIDDEN = (block(0, "thinking"), delta(0, {"type": "thinking_delta", "thinking": ""}), delta(0, {"type": "signature_delta", "signature": "s"}), stop(0),
          block(1, "text"), delta(1, {"type": "text_delta", "text": "hi"}), stop(1))
SHOWN = (block(0, "thinking"), delta(0, {"type": "thinking_delta", "thinking": "because"}), stop(0),
         block(1, "text"), delta(1, {"type": "text_delta", "text": "hi"}), stop(1))
PLAIN = (block(0, "text"), delta(0, {"type": "text_delta", "text": "hi"}), stop(0))


async def ask(model="m", extra=None, answer=HIDDEN, status=200):
    bodies = []

    def handler(request):
        bodies.append(json.loads(request.content))
        if status != 200 and "thinking" in bodies[-1]:
            return httpx.Response(status, json={"error": {"type": "invalid_request_error", "message": "thinking.display: not supported"}})
        return httpx.Response(200, content=message(*answer))
    req = ChatRequest(model=model, messages=[{"role": "user", "content": "hi"}], extra=extra or {})
    events = [e async for e in stream_chat("anthropic", req, api_key="k", client=client_for(handler))]
    return bodies, events


async def test_a_model_that_thinks_and_hides_it_is_asked_for_the_summary_from_its_next_request_on():
    bodies, events = await ask()
    assert "thinking" not in bodies[0] and not [e for e in events if isinstance(e, Reasoning)]       # the empty signal never leaves the client
    bodies, events = await ask()
    assert bodies[0]["thinking"] == ASKED
    bodies, _ = await ask(model="other")
    assert "thinking" not in bodies[0]                                                                  # another model: not asked


async def test_a_model_that_gives_text_or_does_not_think_is_never_asked():
    for answer in (SHOWN, PLAIN):
        await ask(model="x", answer=answer)
        bodies, _ = await ask(model="x", answer=answer)
        assert "thinking" not in bodies[0]
        reasoning_ask.forget()


async def test_a_request_with_its_own_thinking_field_is_left_alone():
    await ask()
    bodies, _ = await ask(extra={"thinking": {"type": "adaptive"}})
    assert bodies[0]["thinking"] == {"type": "adaptive"}


async def test_a_400_about_the_field_is_retried_once_without_it_and_it_is_never_sent_again():
    await ask()
    bodies, events = await ask(status=400)
    assert "thinking" in bodies[0] and "thinking" not in bodies[1] and len(bodies) == 2 and any(isinstance(e, TextDelta) for e in events)
    bodies, _ = await ask(status=400)
    assert len(bodies) == 1 and "thinking" not in bodies[0]


async def test_the_note_is_kept_across_a_restart_and_forgotten_with_the_address():
    saved = []
    reasoning_ask.on_change = saved.append
    await ask()
    assert saved and saved[-1]
    kept = saved[-1]
    reasoning_ask.forget()
    reasoning_ask.restore(kept)
    bodies, _ = await ask()
    assert bodies[0]["thinking"] == ASKED
    reasoning_ask.forget("https://api.anthropic.com")
    bodies, _ = await ask()
    assert "thinking" not in bodies[0]


# ---- other providers: only what arrives is read (no request change) -----------------------------------------------------------------------
async def test_openai_compatible_reasoning_deltas_become_one_record_per_run():
    def oa(request):
        return httpx.Response(200, content=sse(
            (None, {"choices": [{"delta": {"reasoning_content": "hmm "}}]}), (None, {"choices": [{"delta": {"reasoning": "more"}}]}),
            (None, {"choices": [{"delta": {"content": "Hi"}}]}),
            (None, {"choices": [{"delta": {"reasoning": "again"}}]}),
            (None, {"choices": [{"delta": {}, "finish_reason": "stop"}]}), (None, "[DONE]")))
    ev = [e async for e in stream_chat("deepseek", REQ, api_key="k", client=client_for(oa))]
    kinds = [type(e).__name__ for e in ev if not isinstance(e, (Usage, Done))]
    assert kinds == ["Thinking", "Reasoning", "TextDelta", "Thinking", "Reasoning"]
    assert [e.text for e in ev if isinstance(e, Reasoning)] == ["hmm more", "again"]


async def test_responses_summary_text_becomes_a_record_at_its_end():
    from assistant.providers.transports import responses

    def resp(request):
        return httpx.Response(200, content=sse(
            ("response.output_item.added", {"type": "response.output_item.added", "item": {"type": "reasoning", "id": "r1"}}),
            ("response.reasoning_summary_text.delta", {"type": "response.reasoning_summary_text.delta", "delta": "x "}),
            ("response.reasoning_summary_text.delta", {"type": "response.reasoning_summary_text.delta", "delta": "y"}),
            ("response.reasoning_summary_text.done", {"type": "response.reasoning_summary_text.done", "text": "x y"}),
            ("response.output_text.delta", {"type": "response.output_text.delta", "delta": "ok"}),
            ("response.completed", {"type": "response.completed", "response": {}})))
    out = [e async for e in responses.stream(client_for(resp), "https://x.test", {}, REQ)]
    assert [type(e).__name__ for e in out[:3]] == ["Thinking", "Reasoning", "TextDelta"] and out[1].text == "x y"


async def test_bedrock_reasoning_text_becomes_a_record_at_its_block_end():
    from assistant.providers.transports import bedrock_converse as br

    class Fake:
        def converse_stream(self, **kw):
            return {"stream": iter([
                {"contentBlockDelta": {"contentBlockIndex": 0, "delta": {"reasoningContent": {"text": "a "}}}},
                {"contentBlockDelta": {"contentBlockIndex": 0, "delta": {"reasoningContent": {"text": "b"}}}},
                {"contentBlockStop": {"contentBlockIndex": 0}},
                {"contentBlockDelta": {"contentBlockIndex": 1, "delta": {"text": "ok"}}},
                {"messageStop": {"stopReason": "end_turn"}}])}
    out = [e async for e in br.stream(REQ, client=Fake())]
    assert [e.text for e in out if isinstance(e, Reasoning)] == ["a b"] and any(isinstance(e, TextDelta) for e in out)


def test_the_sidecar_wire_carries_the_text_and_an_older_reader_still_sees_a_status():
    from assistant.providers.cli_remote import decode_event, encode_event
    assert encode_event(Reasoning("why")) == {"type": "thinking", "text": "why"}
    assert decode_event({"type": "thinking", "text": "why"}) == Reasoning("why")
    assert decode_event({"type": "thinking"}) == Thinking() and decode_event({"type": "thinking", "text": ""}) == Thinking()


async def test_cli_plugin_reasoning_chunks_become_one_record_per_run():
    from types import SimpleNamespace as NS

    from assistant.providers import cli_agents
    from test_cli_agents import FakeClient, chunk

    class Fake(FakeClient):
        pass
    c = Fake([chunk({"reasoning_content": "think "}), chunk({"reasoning_content": "hard"}), chunk({"content": "ok"}, finish="stop")])
    cli_agents._clients[cli_agents.AGY] = c
    try:
        ev = [e async for e in stream_chat("agy", REQ)]
    finally:
        cli_agents._clients.pop(cli_agents.AGY, None)
    assert [type(e).__name__ for e in ev if not isinstance(e, (Usage, Done))] == ["Thinking", "Reasoning", "TextDelta"]
    assert [e.text for e in ev if isinstance(e, Reasoning)] == ["think hard"]


# ---- proof: the text is stored with the turn and is in no later request (a chat turn on the anthropic wire; a job across a restart) ------------
WHY = "I should press the history link first because " + "the ledger is there"


async def test_a_chat_turn_on_the_anthropic_wire_keeps_the_reason_in_the_record_and_out_of_the_next_request(tmp_path):
    from assistant.server import Settings, create_app
    from test_server import AUTH, Running, follow
    bodies: list[str] = []

    def handler(request):
        bodies.append(request.content.decode())
        return httpx.Response(200, content=message(block(0, "thinking"), delta(0, {"type": "thinking_delta", "thinking": WHY}), stop(0),
                                                   block(1, "text"), delta(1, {"type": "text_delta", "text": "Done."}), stop(1)))

    async def wire(provider, request, **kw):
        async for ev in stream_chat("anthropic", request, api_key="k", client=client_for(handler)):
            yield ev
    app = create_app(Settings(token="t" * 32, provider="anthropic", model="m", cdp_host=None, db_path=str(tmp_path / "s.db"), home_dir=str(tmp_path / "h")),
                     tools=[], stream_fn=wire)
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH, timeout=60) as c:
        first = (await c.post("/api/turns", json={"text": "one"})).json()["id"]
        events = await follow(c, first)
        assert [e["text"] for e in events if e["type"] == "reasoning"] == [WHY]
        stored = (await c.get(f"/api/turns/{first}")).json()["events"]
        assert [e["text"] for e in stored if e["type"] == "reasoning"] == [WHY]
        await follow(c, (await c.post("/api/turns", json={"text": "two"})).json()["id"])
    assert len(bodies) == 2 and all(WHY not in b and "ledger is there" not in b for b in bodies)        # the second request carries the first reply, not its reason
    assert "thinking" not in json.loads(bodies[0])                                                         # nothing was asked for: the text came as the wire gave it


async def test_a_job_across_a_restart_keeps_its_reasons_in_the_record_and_the_resumed_request_has_none(tmp_path):
    import asyncio

    from assistant.agent import Tool
    from assistant.store import Store
    from test_agent_profile import app_settings
    from test_server import AUTH, Running, follow
    from test_workers import Brain, call, delegating
    from assistant.server import create_app
    from test_workers import one_worker, until
    settings = app_settings(tmp_path)
    stuck = asyncio.Event()

    async def read(args):
        return "first page read"
    tool = Tool("browser_read", "read", {"type": "object"}, read, read_only=True)

    async def worker1(req, n):
        if n == 0:
            return [Reasoning(WHY), *call("browser_read", {}, cid="c-first")]
        stuck.set()
        await asyncio.Event().wait()
        return []
    brain1 = Brain(chat=delegating({"task": "read the pages", "kind": "general"}), worker=worker1)
    async with Running(create_app(settings, tools=[tool], stream_fn=brain1, with_worker_tools=True)) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        await follow(c, (await c.post("/api/turns", json={"text": "go"})).json()["id"])
        await until(lambda: stuck.is_set())
    rows = Store(settings.db_path)._all("SELECT ev FROM turn_events", ())
    assert [json.loads(r["ev"])["text"] for r in rows if json.loads(r["ev"]).get("type") == "reasoning"] == [WHY]

    seen = []

    def worker2(req, n):
        seen.append(json.dumps(req.messages, ensure_ascii=False))
        return call("report", {"status": "done", "summary": "ok"}, cid="c-end")
    brain2 = Brain(worker=worker2)
    async with Running(create_app(settings, tools=[tool], stream_fn=brain2, with_worker_tools=True)) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        await one_worker(c, "done")
    assert seen and all(WHY not in s and "ledger is there" not in s for s in seen) and "first page read" in seen[0]


# ---- the readers of turn events ignore the record; it is read by nothing that talks to a model -----------------------------------------------
REASON_EVENT = {"type": "reasoning", "text": WHY}


def test_the_readers_of_turn_events_do_not_change_with_a_reason_in_the_stream():
    from assistant.reply_text import ReplyText as SaidText
    from assistant.scheduled_runs import RunEvidence
    from assistant.skill_lessons import run_steps
    events = [{"type": "thinking"}, {"type": "tool_started", "id": "c1", "name": "browser_read", "arguments": {}},
              {"type": "tool_result", "id": "c1", "name": "browser_read", "output": "page", "is_error": False}, {"type": "text", "text": "Done."}]
    with_reason = [events[0], REASON_EVENT, *events[1:]]
    assert run_steps(with_reason) == run_steps(events)
    a, b = SaidText(), SaidText()
    for e in events:
        a.feed(e)
    for e in with_reason:
        b.feed(e)
    assert a.steps_text() == b.steps_text() and "".join(a.streamed) == "".join(b.streamed) and WHY not in repr(vars(b))
    x, y = RunEvidence(), RunEvidence()
    for e in events:
        x.feed(e)
    for e in with_reason:
        y.feed(e)
    assert vars(x) == vars(y)


def test_the_eval_export_and_the_lock_screen_state_never_carry_the_reason(tmp_path):
    from types import SimpleNamespace

    from assistant.eval_export import threads
    from assistant.live_activity import state_of, steps_of
    from assistant.store import Store
    from assistant.turn_log import TurnLog
    store = Store()
    TurnLog(store)
    store._run("INSERT INTO turn_log(turn_id, status, started_at, ended_at) VALUES ('t1', 'done', 1.0, 2.0)")
    for seq, ev in enumerate([{"type": "thinking"}, REASON_EVENT, {"type": "text", "text": "Done."}]):
        store._run("INSERT INTO turn_events(turn_id, seq, ev) VALUES ('t1', ?, ?)", (seq, json.dumps(ev)))
    assert WHY not in json.dumps(threads(store, 1000, 3.0))
    turn = SimpleNamespace(status_text="Thinking", events=[REASON_EVENT], ended=SimpleNamespace(is_set=lambda: False), waiting=False, final_status="")
    assert WHY not in json.dumps(state_of(turn)) and steps_of(turn) == 0


async def test_the_reason_is_never_logged(caplog):
    import logging
    caplog.set_level(logging.DEBUG)
    fn = scripted([Thinking(), Reasoning(WHY), TextDelta("ok"), Done("stop")])
    _ = [e async for e in run_agent("p", "m", [{"role": "user", "content": "go"}], [], stream_fn=fn)]
    _ = await run_stream(block(0, "thinking"), delta(0, {"type": "thinking_delta", "thinking": WHY}), stop(0), *tail())
    assert "ledger is there" not in caplog.text


def test_no_code_path_reads_the_reason_text_into_a_prompt_a_notice_a_push_or_a_log():
    """A source scan (card decision 2): the reasoning kind is named only where it is made, serialized, stored by the generic record and
    judged out of forget; no module that builds a request, a notice, a push or a log line mentions it."""
    import pathlib
    import re
    root = pathlib.Path(__file__).resolve().parents[1] / "src" / "assistant"
    allowed = {"agent/loop.py", "agent/__init__.py", "server.py", "forget.py", "providers/types.py", "providers/__init__.py", "providers/client.py",
               "providers/cli_remote.py", "providers/cli_agents.py", "providers/reasoning_ask.py",
               "providers/transports/anthropic_messages.py", "providers/transports/openai_chat.py", "providers/transports/responses.py",
               "providers/transports/bedrock_converse.py"}
    pat = re.compile(r"AgentReasoning|\bReasoning\(|\bimport\b[^\n]*\bReasoning\b|[\"']type[\"']: [\"']reasoning[\"']|== [\"']reasoning[\"']")
    found = {p.relative_to(root).as_posix() for p in root.rglob("*.py") if pat.search(p.read_text(encoding="utf-8"))
             and "vendor/" not in p.relative_to(root).as_posix()}
    assert found <= allowed, sorted(found - allowed)
    for rel in ("agent/loop.py", "server.py"):   # where it is made and serialized: it is never put in a log call, a history or a message
        for n, line in enumerate((root / rel).read_text(encoding="utf-8").splitlines(), 1):
            if "Reasoning" in line or '"reasoning"' in line:
                assert not re.search(r"log\.|history\.append|new_messages|messages\.append|notify|push", line), (rel, n, line.strip())
