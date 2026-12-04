"""A tool call cut by the output limit is never run (card p-chat-output-cap-loop, part B): no gate, no card, no done_once, no handler, no
tool events for it. The owner is told once, in one plain line that says why; the model's next request shows the call with empty arguments
and a note; the second cut of the same tool ends the tool use and the turn closes with a tool-less answer."""

from __future__ import annotations

import json

import httpx

from assistant.agent import AgentDone, AssistantText, StepLimit, Tool, ToolResult, ToolStarted, run_agent
from assistant.done_once import ActionLedger, DoneOnce
from assistant.providers import Done, TextDelta, ToolCall, Usage
from assistant.providers.transports import anthropic_messages as am
from assistant.providers.types import ChatRequest
from assistant.store import Store

CUT_ARGS = '{"to": ["x@example.com"], "subject": "doc", "body": "' + "lorem " * 50     # no closing quote or brace: cut
WHOLE_ARGS = '{"to": ["a@b.c"], "subject": "s", "body": "x"}'                      # parses: the guard keys on the cut, not on the parse


class Rig:
    def __init__(self, script):
        self.sent: list[dict] = []
        self.asked: list[str] = []
        self.checked: list[str] = []
        self.store = Store()
        self.once = DoneOnce(ActionLedger(self.store), effect=lambda tool, args: None)
        self.seen: list[list[dict]] = []
        self.calls = 0
        self.script = script

        async def send(args):
            self.sent.append(args)
            return "sent"

        async def read(args):
            return "the document text"
        self.tools = [Tool("read_file", "read", {"type": "object"}, read, read_only=True),
                      Tool("email_send", "send", {"type": "object"}, send, requires_approval=True)]

        class Gate:
            def hidden_key(inner):   # noqa: N805
                return ()

            def hides(inner, tool):   # noqa: N805
                return False

            async def check(inner, tool, args):   # noqa: N805
                self.checked.append(tool.name)
                return None
        self.gate = Gate()

    async def fn(self, provider, request, **kw):
        self.calls += 1
        self.seen.append([dict(m) for m in request.messages])
        async for ev in self.script(self.calls, request):
            yield ev

    async def run(self, max_steps: int = 0):
        async def approve(req):
            self.asked.append(req.name)
            return True
        return [e async for e in run_agent("anthropic", "claude-fable-5-2", [{"role": "user", "content": "mail me the doc"}], self.tools,
                                           stream_fn=self.fn, approve=approve, gate=self.gate, done_once=self.once, max_steps=max_steps, stretch=60)]

    def nothing_ran(self, events, call_id: str) -> None:
        assert self.sent == [] and self.asked == [] and "email_send" not in self.checked
        assert self.store._all("SELECT COUNT(*) AS n FROM actions")[0]["n"] == 0
        assert not [e for e in events if isinstance(e, (ToolStarted, ToolResult)) and e.id == call_id]


def owner_lines(events) -> list[str]:
    return [e.text for e in events if isinstance(e, AssistantText) and "too long" in e.text]


async def cut_once_then_answer(args: str):
    async def script(n, request):
        if n == 1:
            yield ToolCall("s1", "email_send", args)
            yield Usage(1000, 4096)
            yield Done("length")
        else:
            yield TextDelta("I could not send it in one piece; shall I send it as a file?")
            yield Done("stop")
    rig = Rig(script)
    return rig, await rig.run()


async def test_a_cut_call_is_never_run_and_the_model_is_told_in_the_next_request():
    rig, events = await cut_once_then_answer(CUT_ARGS)
    rig.nothing_ran(events, "s1")
    assert len(owner_lines(events)) == 1 and "Sending mail" in owner_lines(events)[0]                 # one plain line: what was cut, and why
    second = rig.seen[1]
    call = next(m for m in second if m.get("tool_calls"))["tool_calls"][0]
    assert call["function"]["arguments"] == "{}"                                         # partial JSON is never sent again
    note = next(m for m in second if m.get("role") == "tool" and m["tool_call_id"] == "s1")["content"]
    assert note.startswith("[Not run") and "output limit" in note
    assert isinstance(events[-1], AgentDone) and rig.calls == 2


async def test_a_cut_call_whose_json_parses_is_not_run_either():
    rig, events = await cut_once_then_answer(WHOLE_ARGS)
    rig.nothing_ran(events, "s1")
    assert len(owner_lines(events)) == 1


async def test_a_whole_call_of_the_same_step_runs_and_the_cut_one_does_not():
    async def script(n, request):
        if n == 1:
            yield ToolCall("r1", "read_file", '{"path": "files/doc.md"}')
            yield ToolCall("s1", "email_send", CUT_ARGS)
            yield Done("length")
        else:
            yield TextDelta("done")
            yield Done("stop")
    rig = Rig(script)
    events = await rig.run()
    rig.nothing_ran(events, "s1")
    assert [e.output for e in events if isinstance(e, ToolResult) and e.id == "r1"] == ["the document text"]


async def test_a_provider_that_always_cuts_ends_after_three_model_calls_with_one_owner_line():
    async def script(n, request):
        if request.tools:
            yield ToolCall(f"s{n}", "email_send", CUT_ARGS)
            yield Usage(1000, 4096)
            yield Done("length")
        else:
            yield TextDelta("I could not do that step; here is what is possible instead.")
            yield Done("stop")
    rig = Rig(script)
    events = await rig.run()
    assert rig.calls == 3 and rig.sent == [] and rig.asked == []                      # was 121
    assert len(owner_lines(events)) == 1
    assert not [e for e in events if isinstance(e, StepLimit)]                          # not a budget
    assert isinstance(events[-1], AgentDone)
    assert "possible instead" in "".join(e.text for e in events if isinstance(e, AssistantText))
    assert rig.seen[2][-1]["role"] == "system" and rig.seen[2][-1]["content"]           # the closing note is the last message


async def test_the_second_cut_of_another_tool_does_not_end_the_tool_use():
    async def script(n, request):
        if n == 1:
            yield ToolCall("s1", "email_send", CUT_ARGS)
            yield Done("length")
        elif n == 2:
            yield ToolCall("r1", "read_file", CUT_ARGS)   # another tool cut: told once more only if a different tool, not ended
            yield Done("length")
        else:
            yield TextDelta("ok")
            yield Done("stop")
    rig = Rig(script)
    events = await rig.run()
    assert rig.calls == 3 and rig.sent == []


# ------------------------------------------------------------------------------------------------ the transport

def sse(*events):
    return "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events).encode()


async def anthropic_events(blocks: list[dict], stop: str):
    def handler(request):
        return httpx.Response(200, content=sse(
            {"type": "message_start", "message": {"usage": {"input_tokens": 10}}}, *blocks,
            {"type": "message_delta", "delta": {"stop_reason": stop}, "usage": {"output_tokens": 4096}}, {"type": "message_stop"}),
            headers={"content-type": "text/event-stream"})
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
        return [e async for e in am.stream(c, "https://x", {}, ChatRequest(model="claude-fable-5-2", messages=[{"role": "user", "content": "hi"}]))]


def tool_block(index: int, ident: str, partial: str) -> list[dict]:
    return [{"type": "content_block_start", "index": index, "content_block": {"type": "tool_use", "id": ident, "name": "email_send"}},
            {"type": "content_block_delta", "index": index, "delta": {"type": "input_json_delta", "partial_json": partial}}]


async def test_the_anthropic_transport_marks_the_tool_call_the_cut_fell_in():
    evs = await anthropic_events(tool_block(1, "t1", CUT_ARGS), "max_tokens")
    assert [e.cut for e in evs if isinstance(e, ToolCall)] == [True]


async def test_a_whole_tool_block_followed_by_a_cut_text_block_is_not_cut():
    blocks = [*tool_block(0, "t1", WHOLE_ARGS), {"type": "content_block_stop", "index": 0},
              {"type": "content_block_start", "index": 1, "content_block": {"type": "text"}},
              {"type": "content_block_delta", "index": 1, "delta": {"type": "text_delta", "text": "and then"}}]
    evs = await anthropic_events(blocks, "max_tokens")
    assert [e.cut for e in evs if isinstance(e, ToolCall)] == [False]


async def test_a_tool_call_in_a_reply_that_ended_normally_is_never_cut():
    evs = await anthropic_events(tool_block(0, "t1", WHOLE_ARGS), "tool_use")
    assert [e.cut for e in evs if isinstance(e, ToolCall)] == [False]


# ------------------------------------------------------------------------------------------------ the real chat path

async def test_a_chat_turn_with_a_cut_email_send_shows_no_tool_step_and_one_plain_line(tmp_path):
    from test_server import AUTH, Running, read_events, settings
    from assistant.server import create_app
    ran: list[dict] = []

    async def send(args):
        ran.append(args)
        return "sent"
    calls = {"n": 0}

    async def fn(provider, request, **kw):
        calls["n"] += 1
        if calls["n"] <= 2:
            yield ToolCall(f"s{calls['n']}", "email_send", CUT_ARGS)
            yield Done("length")
        else:
            yield TextDelta("That mail was too long to write out; I did not send it.")
            yield Done("stop")
    tool = Tool("email_send", "send", {"type": "object"}, send, requires_approval=True)
    app = create_app(settings(db_path=str(tmp_path / "c.db")), tools=[tool], stream_fn=fn)
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        async with c.stream("POST", "/api/talk", json={"text": "mail me the document"}) as r:
            events = await read_events(r)
    assert ran == [] and calls["n"] == 3
    assert not [e for e in events if e.get("type") in ("tool_started", "tool_result") and e.get("name") == "email_send"]
    said = "".join(e.get("text", "") for e in events if e.get("type") == "text")
    assert said.count("too long while it was preparing a step") == 1 and "I did not send it" in said


async def test_the_owners_line_is_stored_apart_from_the_words_before_it_as_it_is_shown():
    # card p-cut-calls-followups item 4: words, then a call that is cut: the line the owner sees is not glued to the words
    async def script(n, request):
        if n == 1:
            yield TextDelta("I will send it now.")
            yield ToolCall("s1", "email_send", CUT_ARGS, True)
            yield Done("length")
        else:
            yield TextDelta("I did not send it.")
            yield Done("stop")
    rig = Rig(script)
    events = await rig.run()
    shown = "".join(e.text for e in events if isinstance(e, AssistantText))
    line = owner_lines(events)[0]
    stored = next(m for m in rig.seen[1] if m.get("tool_calls"))["content"]
    assert "now.The AI" not in shown and "now.The AI" not in stored
    assert stored.startswith("I will send it now.\n") and stored.endswith("The AI model's reply got too long while it was preparing a step (Sending mail), so that step was not done.")
    assert line in stored and "\n" in line                           # the line carries its own break, shown and stored alike
    assert shown.startswith(stored)                                   # what is stored is what the owner saw
