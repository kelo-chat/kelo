"""The cut flag of the OpenAI chat, Responses and Bedrock adapters (card p-chat-output-cap-loop, part B; the anthropic adapter is in
test_cut_calls.py). A tool call is cut when the reply reached the output limit while that call's arguments were being written: the
adapter marks it, so the loop never runs it. Wires are constructed from the events each API sends; no model, no network."""

from __future__ import annotations

import json

import httpx
import pytest

from assistant.providers import Done, ToolCall
from assistant.providers.transports import bedrock_converse as br
from assistant.providers.transports import openai_chat as oc
from assistant.providers.transports import responses as rs
from assistant.providers.types import ChatRequest

REQ = ChatRequest(model="m", messages=[{"role": "user", "content": "mail me the doc"}])
PARTIAL = '{"to": ["x@example.com"], "subject": "doc", "body": "lorem ipsum'      # no closing quote or brace: cut
WHOLE = '{"to": ["a@b.c"], "subject": "s", "body": "x"}'


def cut_flags(events) -> list[bool]:
    return [e.cut for e in events if isinstance(e, ToolCall)]


def done_reason(events):
    return next(e for e in events if isinstance(e, Done)).finish_reason


def client_for(body: bytes) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(
        200, content=body, headers={"content-type": "text/event-stream"})))


# ------------------------------------------------------------------------------------------------ OpenAI chat completions

def chat_sse(*chunks: dict) -> bytes:
    return ("".join(f"data: {json.dumps(c)}\n\n" for c in chunks) + "data: [DONE]\n\n").encode()


def chat_call(index: int, ident: str, args: str, name: str = "email_send") -> dict:
    return {"index": index, "id": ident, "type": "function", "function": {"name": name, "arguments": args}}


def chat_choice(delta: dict, finish: str | None = None) -> dict:
    return {"choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}


async def chat_events(*chunks: dict):
    return [e async for e in oc.stream(client_for(chat_sse(*chunks)), "https://x", {}, REQ)]


async def test_chat_length_while_a_call_is_open_marks_it_cut():
    evs = await chat_events(
        chat_choice({"tool_calls": [chat_call(0, "c1", PARTIAL[:20])]}),
        chat_choice({"tool_calls": [{"index": 0, "function": {"arguments": PARTIAL[20:]}}]}),
        chat_choice({}, "length"),
    )
    assert cut_flags(evs) == [True] and done_reason(evs) == "length"


async def test_chat_normal_tool_call_finish_is_not_cut():
    evs = await chat_events(
        chat_choice({"tool_calls": [chat_call(0, "c1", WHOLE)]}),
        chat_choice({}, "tool_calls"),
    )
    assert cut_flags(evs) == [False] and done_reason(evs) == "tool_calls"


async def test_chat_only_the_call_being_written_at_length_is_cut():
    evs = await chat_events(
        chat_choice({"tool_calls": [chat_call(0, "c1", WHOLE)]}),
        chat_choice({"tool_calls": [chat_call(1, "c2", PARTIAL)]}),
        chat_choice({}, "length"),
    )
    assert cut_flags(evs) == [False, True] and done_reason(evs) == "length"


async def test_chat_stop_without_tool_calls_yields_no_call():
    evs = await chat_events(chat_choice({"content": "hi"}, "stop"))
    assert cut_flags(evs) == [] and done_reason(evs) == "stop"


# ------------------------------------------------------------------------------------------------ Responses API

def resp_sse(*events: tuple[str, dict]) -> bytes:
    return "".join(f"event: {name}\ndata: {json.dumps({'type': name, **body})}\n\n" for name, body in events).encode()


def fn_added(item_id: str = "i1", call_id: str = "c1", name: str = "email_send") -> tuple[str, dict]:
    return ("response.output_item.added", {"item": {"type": "function_call", "id": item_id, "call_id": call_id, "name": name}})


def fn_delta(delta: str, item_id: str = "i1") -> tuple[str, dict]:
    return ("response.function_call_arguments.delta", {"item_id": item_id, "delta": delta})


def fn_done(args: str, item_id: str = "i1", call_id: str = "c1", name: str = "email_send") -> tuple[str, dict]:
    return ("response.output_item.done", {"item": {"type": "function_call", "id": item_id, "call_id": call_id, "name": name, "arguments": args}})


def max_output(name: str) -> dict:
    return {"response": {"incomplete_details": {"reason": "max_output_tokens"}, "usage": {"input_tokens": 9, "output_tokens": 4096}}}


async def resp_events(body: bytes):
    return [e async for e in rs.stream(client_for(body), "https://x", {}, REQ)]


@pytest.mark.parametrize("terminal", ["response.incomplete", "response.completed"])
async def test_responses_max_output_tokens_while_a_call_is_open_marks_it_cut(terminal):
    # the call never got its output_item.done: it was still being written when the output limit stopped the reply
    evs = await resp_events(resp_sse(fn_added(), fn_delta(PARTIAL[:30]), fn_delta(PARTIAL[30:]), (terminal, max_output("email_send"))))
    assert cut_flags(evs) == [True] and done_reason(evs) == "length"


async def test_responses_normal_finish_is_not_cut():
    evs = await resp_events(resp_sse(fn_added(), fn_delta(WHOLE), fn_done(WHOLE), ("response.completed", {"response": {}})))
    assert cut_flags(evs) == [False] and done_reason(evs) == "tool_calls"


async def test_responses_call_that_never_got_its_done_on_a_normal_finish_is_not_cut():
    # no output_item.done, but the reply completed normally: the arguments are whole, so the call is not marked cut
    evs = await resp_events(resp_sse(fn_added(), fn_delta(WHOLE), ("response.completed", {"response": {}})))
    assert cut_flags(evs) == [False] and done_reason(evs) == "tool_calls"


async def test_responses_only_the_call_being_written_at_length_is_cut():
    evs = await resp_events(resp_sse(
        fn_added("i1", "c1"), fn_delta(WHOLE, "i1"), fn_done(WHOLE, "i1", "c1"),
        fn_added("i2", "c2"), fn_delta(PARTIAL, "i2"),
        ("response.incomplete", max_output("email_send")),
    ))
    assert cut_flags(evs) == [False, True] and done_reason(evs) == "length"


# ------------------------------------------------------------------------------------------------ Bedrock Converse

class FakeBedrock:
    def __init__(self, events):
        self.events = events

    def converse_stream(self, **kwargs):
        return {"stream": iter(self.events)}


def bedrock_tool_start(index: int, ident: str = "t1", name: str = "email_send") -> dict:
    return {"contentBlockStart": {"contentBlockIndex": index, "start": {"toolUse": {"toolUseId": ident, "name": name}}}}


def bedrock_tool_delta(index: int, partial: str) -> dict:
    return {"contentBlockDelta": {"contentBlockIndex": index, "delta": {"toolUse": {"input": partial}}}}


def bedrock_block_stop(index: int) -> dict:
    return {"contentBlockStop": {"contentBlockIndex": index}}


async def bedrock_events(*events: dict):
    return [e async for e in br.stream(REQ, client=FakeBedrock(list(events)))]


async def test_bedrock_max_tokens_while_a_call_is_open_marks_it_cut():
    # no contentBlockStop for the tool block: the wire never reports it closed
    evs = await bedrock_events(bedrock_tool_start(0), bedrock_tool_delta(0, PARTIAL[:30]), bedrock_tool_delta(0, PARTIAL[30:]),
                               {"messageStop": {"stopReason": "max_tokens"}}, {"metadata": {"usage": {"inputTokens": 9, "outputTokens": 4096}}})
    assert cut_flags(evs) == [True] and done_reason(evs) == "length"


async def test_bedrock_normal_tool_use_finish_is_not_cut():
    evs = await bedrock_events(bedrock_tool_start(0), bedrock_tool_delta(0, WHOLE), bedrock_block_stop(0),
                               {"messageStop": {"stopReason": "tool_use"}})
    assert cut_flags(evs) == [False] and done_reason(evs) == "tool_calls"


async def test_bedrock_only_the_call_being_written_at_max_tokens_is_cut():
    evs = await bedrock_events(
        bedrock_tool_start(1, "t1"), bedrock_tool_delta(1, WHOLE), bedrock_block_stop(1),
        bedrock_tool_start(2, "t2"), bedrock_tool_delta(2, PARTIAL),
        {"messageStop": {"stopReason": "max_tokens"}},
    )
    assert cut_flags(evs) == [False, True] and done_reason(evs) == "length"


# ------------------------------------------------------------------------------------------------ a closed last call is not cut (card p-cut-calls-followups item 5)

async def test_responses_a_closed_last_call_followed_by_text_then_length_is_not_cut():
    evs = await resp_events(resp_sse(
        fn_added(), fn_delta(WHOLE), fn_done(WHOLE),
        ("response.output_text.delta", {"delta": "and then some words"}),
        ("response.incomplete", max_output("email_send")),
    ))
    assert cut_flags(evs) == [False] and done_reason(evs) == "length"


async def test_responses_a_closed_call_with_empty_arguments_then_length_is_not_cut():
    evs = await resp_events(resp_sse(fn_added(), fn_done(""), ("response.incomplete", max_output("email_send"))))
    assert cut_flags(evs) == [False]


async def test_bedrock_a_closed_last_call_followed_by_text_then_max_tokens_is_not_cut():
    evs = await bedrock_events(
        bedrock_tool_start(0), bedrock_tool_delta(0, WHOLE), bedrock_block_stop(0),
        {"contentBlockDelta": {"contentBlockIndex": 1, "delta": {"text": "and then some words"}}},
        {"messageStop": {"stopReason": "max_tokens"}},
    )
    assert cut_flags(evs) == [False] and done_reason(evs) == "length"
