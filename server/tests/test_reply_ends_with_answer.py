"""A reply never ends on a closing call while what it looked up after its last words is untold (card p-reply-ends-without-answer).
The shape of turn 2ddb19f7 (2026-12-01): words, look-ups, a react held, react again. Real anthropic adapter, real loop, scripted SSE."""
import json

import httpx

from assistant.agent import AgentDone, AssistantText, Tool, ToolResult, ToolStarted, run_agent
from assistant.providers import stream_chat

from test_providers import client_for, sse

WORDS = "Let me look that up for you right away."
ANSWER = "It says the value is 42, checked on both services."


def _start():
    return ("message_start", {"type": "message_start", "message": {"usage": {"input_tokens": 100}}})


def _block(i, kind, **extra):
    return ("content_block_start", {"type": "content_block_start", "index": i, "content_block": {"type": kind, **extra}})


def _delta(i, delta):
    return ("content_block_delta", {"type": "content_block_delta", "index": i, "delta": delta})


def _stop(i):
    return ("content_block_stop", {"type": "content_block_stop", "index": i})


def _end(reason, out):
    return ("message_delta", {"type": "message_delta", "delta": {"stop_reason": reason}, "usage": {"output_tokens": out}})


def _call(i, cid, name, args):
    return [_block(i, "tool_use", id=cid, name=name, input={}), _delta(i, {"type": "input_json_delta", "partial_json": json.dumps(args)}), _stop(i)]


def _thinking(i):   # display omitted: a thinking block with no text
    return [_block(i, "thinking", thinking=""), _delta(i, {"type": "signature_delta", "signature": "sig"}), _stop(i)]


def _text(i, text):
    return [_block(i, "text", text=""), _delta(i, {"type": "text_delta", "text": text}), _stop(i)]


STEP1 = [_start(), *_text(0, WORDS), *_call(1, "t1", "memory_search", {"query": "q"}), *_call(2, "t2", "web_fetch", {"url": "https://example.org/a"}),
         *_call(3, "t3", "connector_get", {"id": "x"}), *_call(4, "t4", "connector_get", {"id": "y"}), *_call(5, "t5", "web_search", {"query": "q"}),
         _end("tool_use", 300)]
STEP2 = [_start(), *_call(0, "t6", "web_fetch", {"url": "https://example.org/b"}), *_call(1, "t7", "connector_get", {"id": "z"}),
         *_call(2, "t8", "connector_get", {"id": "w"}), _end("tool_use", 200)]
REACT3 = [_start(), *_thinking(0), *_call(1, "t9", "react", {"emoji": "👍"}), _end("tool_use", 1520)]
REACT4 = [_start(), *_thinking(0), *_call(1, "t10", "react", {"emoji": "👍"}), _end("tool_use", 1631)]
ANSWER5 = [_start(), *_thinking(0), *_text(1, ANSWER), _end("end_turn", 400)]


def _tools(reacted):
    async def fetched(a):
        return "<<<outside>>>\na looked-up fact\n<<<end>>>"

    async def react(a):
        reacted.append(a.get("emoji"))
        return f"{a.get('emoji')} goes on the user's message. If your answer is written, stop here: more text would repeat it."
    return [Tool("memory_search", "d", {"type": "object"}, fetched, read_only=True, fetches=True),
            Tool("web_fetch", "d", {"type": "object"}, fetched, read_only=True, fetches=True, requires_approval=True),
            Tool("connector_get", "d", {"type": "object"}, fetched, read_only=True, fetches=True),
            Tool("web_search", "d", {"type": "object"}, fetched, read_only=True, fetches=True),
            Tool("react", "Put one emoji on the user's message. Call it last, once your answer is written.", {"type": "object"}, react,
                 closes_reply=True)]


async def _replay(steps):
    bodies, reacted = [], []

    def handler(request):
        bodies.append(json.loads(request.content))
        return httpx.Response(200, content=sse(*steps[min(len(bodies) - 1, len(steps) - 1)]))

    async def stream_fn(provider, req, **kw):
        async for e in stream_chat("anthropic", req, api_key="k", client=client_for(handler)):
            yield e

    async def approve(r):
        return True

    events = [e async for e in run_agent("anthropic", "m", [{"role": "system", "content": "sys"}, {"role": "user", "content": "question"}],
                                         _tools(reacted), approve=approve, stream_fn=stream_fn, max_steps=12)]
    return events, bodies, reacted


async def test_words_look_ups_a_held_react_and_react_again_end_with_the_answer():
    events, bodies, reacted = await _replay([STEP1, STEP2, REACT3, REACT4, ANSWER5])
    said = "".join(e.text for e in events if isinstance(e, AssistantText))
    assert ANSWER in said, f"the reply ended without telling what it looked up: {said!r}"
    assert isinstance(events[-1], AgentDone)
    # after the closing call was made with nothing told, the closing tools are not offered until words came
    offered = [{t["name"] for t in bd.get("tools") or []} for bd in bodies]
    assert "react" in offered[2] and all("react" not in o for o in offered[3:])
    # the reaction is not lost: it is applied once, after the words
    last_text = max(i for i, e in enumerate(events) if isinstance(e, AssistantText))
    react_starts = [i for i, e in enumerate(events) if isinstance(e, ToolStarted) and e.name == "react"]
    assert reacted == ["👍"] and len(react_starts) == 1 and react_starts[0] > last_text


async def test_the_model_that_writes_at_once_after_the_held_react_ends_on_its_words():
    events, bodies, reacted = await _replay([STEP1, STEP2, REACT3, ANSWER5])
    said = "".join(e.text for e in events if isinstance(e, AssistantText))
    assert ANSWER in said and len(bodies) == 4 and reacted == ["👍"] and isinstance(events[-1], AgentDone)
