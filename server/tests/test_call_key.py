"""One call identity for the run's repeat / refusal / progress checks (call_key) and tool errors decided by the flag only (ToolError)
(card p-loop-call-key). Real run_agent with scripted models."""

from __future__ import annotations

import json

from assistant.agent import AgentDone, AssistantText, StepLimit, Tool, ToolResult, run_agent
from assistant.agent.loop import CLOSER_HELD_NOTE, NO_PROGRESS_NOTE, REPEAT_NOTE, OursError, ToolError, call_key
from assistant.providers import Done, TextDelta, ToolCall

from test_agent_loop import echo_tool, look_tool, run, said, scripted


def test_call_key_ignores_key_order_and_spacing():
    assert call_key("t", '{"a":1,"b":[1,2]}') == call_key("t", '{ "b": [1, 2],  "a": 1 }')
    assert call_key("t", "") == call_key("t", "{}")
    assert call_key("t", '{"q":"a b"}') != call_key("t", '{"q":"a  b"}')          # a value is kept exactly
    assert call_key("t", "  x   y ") == ("t", "x y")                               # not JSON: its words
    assert call_key("t", '{"q":"\\u00e9"}') == call_key("t", '{"q":"é"}')
    assert call_key("a", "{}") != call_key("b", "{}")


async def test_a_read_only_call_with_swapped_keys_is_a_repeat():
    ran: list = []

    async def handler(args):
        ran.append(args)
        return "looked"
    fn = scripted([ToolCall("c1", "look", '{"a":1,"b":2}'), Done("tool_calls")],
                  [ToolCall("c2", "look", '{"b": 2, "a": 1}'), Done("tool_calls")], [TextDelta("done"), Done("stop")])
    events = await run([Tool("look", "look", {"type": "object"}, handler, read_only=True)], fn)
    results = {e.id: e for e in events if isinstance(e, ToolResult)}
    assert len(ran) == 1 and REPEAT_NOTE in results["c2"].output and not results["c2"].is_error


async def test_swapped_keys_do_not_count_as_progress_in_stretch_mode():
    import itertools
    orders = list(itertools.permutations("abc"))
    n = {"i": 0}

    async def handler(args):
        n["ran"] = n.get("ran", 0) + 1
        return "ok"
    seen = []

    async def fn(provider, request, **kw):
        seen.append(request)
        if request.tools:
            n["i"] += 1
            order = orders[(n["i"] - 1) // 5 % len(orders)]   # a new key order every window (a window is 5 steps)
            yield ToolCall(f"c{n['i']}", "press", "{" + ",".join(f'"{k}":1' for k in order) + "}")
            yield Done("tool_calls")
        else:
            yield TextDelta("stuck")
            yield Done("stop")
    tools = [Tool("press", "d", {"type": "object"}, handler)]
    events = [e async for e in run_agent("p", "m", [{"role": "user", "content": "press"}], tools, stream_fn=fn, stretch=5)]
    assert seen[-1].tools == [] and NO_PROGRESS_NOTE in seen[-1].messages[-1]["content"]
    limit = next(e for e in events if isinstance(e, StepLimit))
    assert limit.steps == 10                                                       # one distinct call: its window and one more with nothing new


async def test_a_tool_that_answers_with_an_error_text_is_an_error_only_when_marked():
    async def marked(args):
        return ToolError("Error: no such item")

    async def plain(args):
        return "Error: no such item"
    for handler, want in ((marked, True), (plain, False)):
        fn = scripted([ToolCall("c1", "t", "{}"), Done("tool_calls")], [TextDelta("ok"), Done("stop")])
        events = await run([Tool("t", "d", {"type": "object"}, handler)], fn)
        res = next(e for e in events if isinstance(e, ToolResult))
        assert res.is_error is want and "Error: no such item" in res.output

    async def ours(args):
        return OursError("error: x")
    fn = scripted([ToolCall("c1", "t", "{}"), Done("tool_calls")], [TextDelta("ok"), Done("stop")])
    events = await run([Tool("t", "d", {"type": "object"}, ours, untrusted=True)], fn)
    res = next(e for e in events if isinstance(e, ToolResult))
    assert res.is_error and res.output.startswith("error: x")                     # not fenced


async def test_failing_calls_with_new_arguments_are_not_progress():
    n = {"i": 0}

    async def handler(args):
        return ToolError("Error: not found")
    seen = []

    async def fn(provider, request, **kw):
        seen.append(request)
        if request.tools:
            n["i"] += 1
            yield ToolCall(f"c{n['i']}", "find", json.dumps({"q": f"word{n['i']}"}))
            yield Done("tool_calls")
        else:
            yield TextDelta("nothing found")
            yield Done("stop")
    tools = [Tool("find", "d", {"type": "object"}, handler)]
    events = [e async for e in run_agent("p", "m", [{"role": "user", "content": "go"}], tools, stream_fn=fn, stretch=5)]
    assert next(e for e in events if isinstance(e, StepLimit)).progress == 0 and isinstance(events[-1], AgentDone)


async def test_a_closing_tool_that_failed_does_not_close_the_reply():
    async def failing(args):
        return ToolError("Error: buttons can only go with a chat reply.")
    tool = Tool("echo", "echo", {"type": "object"}, failing, closes_reply=True)
    fn = scripted([TextDelta("Q?"), ToolCall("c1", "echo", "{}"), Done("tool_calls")], [TextDelta("Q again"), Done("stop")])
    await run([tool], fn)
    assert len(fn.seen) == 2


async def test_a_fetch_that_failed_does_not_hold_the_closer():
    fn = scripted([TextDelta("I'll check."), ToolCall("c1", "look", "{}"), Done("tool_calls")],
                  [ToolCall("c2", "echo", '{"x":"A"}'), Done("tool_calls")])
    events = await run([echo_tool(closes_reply=True), look_tool(ToolError("error: the service is down"), fetches=True)], fn)
    assert not any(CLOSER_HELD_NOTE.format(name="echo") in str(m.get("content")) for req in fn.seen for m in req.messages)
    res = [e for e in events if isinstance(e, ToolResult) and e.id == "c2"]
    assert res and not res[0].is_error and len(fn.seen) == 2


async def test_a_plain_error_looking_text_is_no_longer_judged_by_its_words():
    """The flag only: a fetch that answers "Error: ..." as a plain str is a success to the loop (the tools mark their failures)."""
    fn = scripted([TextDelta("I'll check."), ToolCall("c1", "look", "{}"), Done("tool_calls")],
                  [ToolCall("c2", "echo", '{"x":"A"}'), Done("tool_calls")],
                  [TextDelta("It shows unmarked."), ToolCall("c3", "echo", '{"x":"B"}'), Done("tool_calls")])
    await run([echo_tool(closes_reply=True), look_tool("Error: unmarked", fetches=True)], fn)
    assert any(CLOSER_HELD_NOTE.format(name="echo") in str(m.get("content")) for req in fn.seen for m in req.messages)


def test_done_once_reads_a_tool_error_like_its_text():
    from assistant.done_once import ResultReader
    a, b = ResultReader().of("email_send", ToolError("Error: HTTP 503")), ResultReader().of("email_send", "Error: HTTP 503")
    assert a == b
