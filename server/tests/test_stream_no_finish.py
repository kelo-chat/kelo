"""A stream that ends without its protocol's end event is a cut reply, never a complete one (card p-stream-no-finish).

Both sides, on every adapter: a drop before anything arrived (no text, no call) is a failed request and raises the provider error, so the
existing retry/fallback takes it; once text or a call had begun the reply is Done("dropped"), and an open call is marked cut. Scripted
wires, no model, no network."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace as NS

import httpx
import pytest

from assistant import i18n
from assistant.agent import AgentDone, AssistantText, run_agent
from assistant.providers import Done, ProviderError, TextDelta, ToolCall, Usage
from assistant.providers import cli_agents, cli_manage, cli_remote
from assistant.providers.transports import anthropic_messages as am
from assistant.providers.transports import bedrock_converse as br
from assistant.providers.transports import openai_chat as oc
from assistant.providers.transports import responses as rs
from assistant.providers.types import ChatRequest
from test_cli_agents import FakeClient, chunk
from test_cut_calls import CUT_ARGS, Rig, sse, tool_block
from test_cut_calls_adapters import (PARTIAL, REQ, FakeBedrock, bedrock_tool_delta, bedrock_tool_start, chat_call, chat_choice, client_for,
                                     cut_flags, done_reason, fn_added, fn_delta, resp_sse)

LOCALES = Path(__file__).resolve().parents[1] / "src" / "assistant" / "locales"


def chat_body(*chunks: dict, done: bool = False) -> bytes:
    """A chat completions body written chunk by chunk, with no `[DONE]` unless asked."""
    return ("".join(f"data: {json.dumps(c)}\n\n" for c in chunks) + ("data: [DONE]\n\n" if done else "")).encode()


async def chat_events(body: bytes):
    return [e async for e in oc.stream(client_for(body), "https://x", {}, REQ)]


# ------------------------------------------------------------------------------------------------ OpenAI chat

async def test_chat_text_then_eof_is_dropped():
    evs = await chat_events(chat_body(chat_choice({"content": "Hello wor"})))
    assert done_reason(evs) == "dropped"


async def test_chat_open_call_then_eof_is_cut_and_dropped():
    evs = await chat_events(chat_body(chat_choice({"tool_calls": [chat_call(0, "c1", PARTIAL)]})))
    assert cut_flags(evs) == [True] and done_reason(evs) == "dropped"


async def test_chat_nothing_arrived_then_eof_raises():
    with pytest.raises(ProviderError):
        await chat_events(chat_body())
    with pytest.raises(ProviderError):
        await chat_events(chat_body(chat_choice({"role": "assistant"})))


async def test_chat_done_marker_without_finish_reason_is_a_stop():
    evs = await chat_events(chat_body(chat_choice({"content": "hi"}), done=True))
    assert done_reason(evs) == "stop"


async def test_chat_finish_reason_without_done_marker_is_a_stop():
    evs = await chat_events(chat_body(chat_choice({"content": "hi"}, "stop")))
    assert done_reason(evs) == "stop"


# ------------------------------------------------------------------------------------------------ Anthropic Messages

START = {"type": "message_start", "message": {"usage": {"input_tokens": 10}}}
TEXT_BLOCK = [{"type": "content_block_start", "index": 0, "content_block": {"type": "text"}},
              {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "Hello wor"}}]


async def anthropic_events(*events: dict):
    def handler(request):
        return httpx.Response(200, content=sse(*events), headers={"content-type": "text/event-stream"})
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
        return [e async for e in am.stream(c, "https://x", {}, ChatRequest(model="claude-fable-5-2", messages=[{"role": "user", "content": "hi"}]))]


async def test_anthropic_text_then_eof_is_dropped():
    evs = await anthropic_events(START, *TEXT_BLOCK)
    assert done_reason(evs) == "dropped"


async def test_anthropic_open_tool_block_then_eof_is_cut_and_dropped():
    evs = await anthropic_events(START, *tool_block(0, "t1", CUT_ARGS))
    assert cut_flags(evs) == [True] and done_reason(evs) == "dropped"


async def test_anthropic_nothing_arrived_then_eof_raises():
    with pytest.raises(ProviderError):
        await anthropic_events(START)
    with pytest.raises(ProviderError):
        await anthropic_events()


async def test_anthropic_stop_reason_without_message_stop_is_a_stop():
    evs = await anthropic_events(START, *TEXT_BLOCK, {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 3}})
    assert done_reason(evs) == "stop"


async def test_anthropic_message_stop_alone_ends_the_reply():
    evs = await anthropic_events(START, *TEXT_BLOCK, {"type": "message_stop"})
    assert done_reason(evs) == "stop"


# ------------------------------------------------------------------------------------------------ Bedrock Converse

def bedrock_text(text: str) -> dict:
    return {"contentBlockDelta": {"contentBlockIndex": 0, "delta": {"text": text}}}


async def bedrock_events(*events: dict):
    return [e async for e in br.stream(REQ, client=FakeBedrock(list(events)))]


async def test_bedrock_text_without_message_stop_is_dropped():
    evs = await bedrock_events(bedrock_text("Hello wor"))
    assert done_reason(evs) == "dropped"


async def test_bedrock_open_tool_without_message_stop_is_cut_and_dropped():
    evs = await bedrock_events(bedrock_tool_start(0), bedrock_tool_delta(0, PARTIAL))
    assert cut_flags(evs) == [True] and done_reason(evs) == "dropped"


async def test_bedrock_nothing_arrived_raises():
    with pytest.raises(ProviderError):
        await bedrock_events()
    with pytest.raises(ProviderError):
        await bedrock_events({"messageStart": {"role": "assistant"}})


async def test_bedrock_message_stop_is_a_stop():
    evs = await bedrock_events(bedrock_text("hi"), {"messageStop": {"stopReason": "end_turn"}})
    assert done_reason(evs) == "stop"


# ------------------------------------------------------------------------------------------------ Responses

async def resp_events(body: bytes):
    return [e async for e in rs.stream(client_for(body), "https://x", {}, REQ)]


async def test_responses_text_without_completed_is_dropped_not_raised():
    evs = await resp_events(resp_sse(("response.output_text.delta", {"delta": "Hello wor"})))
    assert done_reason(evs) == "dropped"


async def test_responses_open_call_without_completed_is_cut_and_dropped():
    evs = await resp_events(resp_sse(fn_added(), fn_delta(PARTIAL)))
    assert cut_flags(evs) == [True] and done_reason(evs) == "dropped"


async def test_responses_nothing_arrived_still_raises():
    with pytest.raises(ProviderError):
        await resp_events(resp_sse())
    with pytest.raises(ProviderError):
        await resp_events(resp_sse(("response.created", {"response": {}})))


async def test_responses_completed_is_a_stop():
    evs = await resp_events(resp_sse(("response.output_text.delta", {"delta": "hi"}), ("response.completed", {"response": {}})))
    assert done_reason(evs) == "stop"


# ------------------------------------------------------------------------------------------------ the CLI through the sidecar

CLI_REQ = ChatRequest(model="sonnet", messages=[{"role": "user", "content": "hi"}])


@pytest.fixture
def remote_env(monkeypatch):
    monkeypatch.setenv("ASSISTANT_CLI_CLAUDE_URL", "http://runner")
    monkeypatch.setenv("CLI_RUNNER_TOKEN", "r" * 32)


async def remote_events(lines: list[dict]):
    body = "".join(f"data: {json.dumps(e)}\n\n" for e in lines).encode()
    transport = httpx.MockTransport(lambda request: httpx.Response(200, content=body, headers={"content-type": "text/event-stream"}))
    async with httpx.AsyncClient(transport=transport) as c:
        return [e async for e in cli_remote.stream(cli_manage.CLAUDE, CLI_REQ, client=c)]


async def test_remote_text_without_done_ends_dropped(remote_env):
    evs = await remote_events([{"type": "text", "text": "he"}])
    assert evs[-1] == Done("dropped") and evs[0] == TextDelta("he")


async def test_remote_nothing_arrived_without_done_raises(remote_env):
    with pytest.raises(ProviderError):
        await remote_events([])


async def test_remote_body_that_ends_with_done_is_unchanged(remote_env):
    evs = await remote_events([{"type": "text", "text": "he"}, {"type": "done", "finish_reason": "stop"}])
    assert evs[-1] == Done("stop") and sum(isinstance(e, Done) for e in evs) == 1


# ------------------------------------------------------------------------------------------------ the CLI in this process

@pytest.fixture
def agy(monkeypatch):
    def install(client):
        monkeypatch.setitem(cli_agents._clients, cli_agents.CLAUDE, client)
    return install


async def cli_events(client):
    return [e async for e in cli_agents.stream(cli_agents.CLAUDE, ChatRequest(model="m", messages=[{"role": "user", "content": "hi"}]))]


async def test_cli_text_with_no_finish_chunk_is_dropped(agy):
    agy(FakeClient([chunk({"content": "Hello wor"})]))
    evs = await cli_events(None)
    assert evs[-1] == Done("dropped")


async def test_cli_tool_chunk_with_no_finish_stays_tool_calls(agy):
    agy(FakeClient([chunk({"tool_calls": [NS_call()]})]))
    evs = await cli_events(None)
    assert evs[-1] == Done("tool_calls")


async def test_cli_nothing_arrived_with_no_finish_chunk_raises(agy):
    agy(FakeClient([]))
    with pytest.raises(ProviderError):
        await cli_events(None)


def NS_call():
    return NS(index=0, id="c1", function=NS(name="email_send", arguments="{}"))


# ------------------------------------------------------------------------------------------------ the loop

def scripted(*turns):
    seen = []
    it = iter(turns)

    async def fn(provider, request, **kw):
        seen.append([dict(m) for m in request.messages])
        for ev in next(it):
            yield ev
    fn.seen = seen
    return fn


def shown(events) -> str:
    return "".join(e.text for e in events if isinstance(e, AssistantText))


async def test_a_dropped_part_goes_on_where_it_stopped_with_no_owner_line():
    from assistant.agent.loop import DROPPED_NOTE
    fn = scripted([TextDelta("first part "), Done("dropped")], [TextDelta("and the rest."), Done("stop")])
    events = [e async for e in run_agent("p", "m", [{"role": "user", "content": "go"}], [], stream_fn=fn)]
    assert shown(events) == "first part and the rest."
    assert any(m.get("content") == DROPPED_NOTE for m in fn.seen[1])
    assert isinstance(events[-1], AgentDone) and events[-1].steps == 2


async def test_the_owner_line_through_a_real_adapter_shows_once_when_the_reply_ends_cut():
    body = b'data: {"choices":[{"index":0,"delta":{"content":"Hello wor"},"finish_reason":null}]}\n\n'
    client = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200, content=body, headers={"content-type": "text/event-stream"})))
    calls = {"n": 0}

    async def fn(provider, request, **kw):
        calls["n"] += 1
        async for ev in oc.stream(client, "https://x", {}, request):
            yield ev
    tok = i18n.use("ko")
    try:
        events = [e async for e in run_agent("p", "m", [{"role": "user", "content": "go"}], [], stream_fn=fn)]
    finally:
        i18n.reset(tok)
    text = shown(events)
    assert text.startswith("Hello wor") and text.count("AI 모델 연결이 끊겨 멈췄어요") == 1 and text.endswith("AI 모델 연결이 끊겨 멈췄어요")
    assert calls["n"] == 2


async def test_a_dropped_open_call_is_never_run_and_is_told_once():
    from assistant.agent.loop import DROPPED_CALL_NOTE
    async def script(n, request):
        if n == 1:
            yield ToolCall("s1", "email_send", CUT_ARGS, True)
            yield Done("dropped")
        else:
            yield TextDelta("I did not send it.")
            yield Done("stop")
    rig = Rig(script)
    events = await rig.run()
    rig.nothing_ran(events, "s1")
    call = next(m for m in rig.seen[1] if m.get("tool_calls"))["tool_calls"][0]
    assert call["function"]["arguments"] == "{}"
    note = next(m for m in rig.seen[1] if m.get("role") == "tool" and m["tool_call_id"] == "s1")["content"]
    assert note == DROPPED_CALL_NOTE
    text = shown(events)
    assert text.count("connection dropped while it was preparing a step") == 1 and "too long" not in text


async def test_two_dropped_cuts_of_the_same_tool_do_not_end_the_tool_use():
    from assistant.agent.loop import CUT_AGAIN_NOTE
    async def script(n, request):
        if n <= 2:
            yield ToolCall(f"s{n}", "email_send", CUT_ARGS, True)
            yield Done("dropped")
        else:
            yield TextDelta("ok")
            yield Done("stop")
    rig = Rig(script)
    events = await rig.run()
    assert rig.calls == 3 and rig.sent == []
    assert not any(m.get("content") == CUT_AGAIN_NOTE for seen in rig.seen for m in seen)


async def test_model_json_rejects_a_dropped_answer():
    from assistant.model_json import ModelJson

    async def fn(provider, req, **kw):
        yield TextDelta('{"a": 1}')
        yield Done("dropped")
    assert await ModelJson(fn, lambda: ("p", "m")).ask("s", "u") is None


# ------------------------------------------------------------------------------------------------ catalogs

def test_every_locale_has_the_dropped_step_line():
    key = "The AI model connection dropped while it was preparing a step ({step}), so that step was not done."
    files = sorted(LOCALES.glob("*.json"))
    assert len(files) == 19
    for f in files:
        data = json.loads(f.read_text(encoding="utf-8"))
        assert key in data and "{step}" in data[key], f.name
    assert json.loads((LOCALES / "ko.json").read_text(encoding="utf-8"))[key] == \
        "AI 모델 연결이 끊겨서 ({step}) 단계를 준비하다가 멈췄어요. 그래서 그 단계는 실행하지 않았어요."
