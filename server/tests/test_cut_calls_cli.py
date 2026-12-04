"""A cut call on the CLI providers (Claude CLI, agy), card p-cut-calls-followups items 2 and 3. A reply that stopped at the output limit
while a call was still open keeps its "length" finish, the open call carries the cut flag (as the API adapters do), the flag crosses the
runner wire, and the loop takes the cut path: the call never runs and a second cut of the same tool ends the tool use. No model, no network."""

from __future__ import annotations

import json
from types import SimpleNamespace as NS

import pytest

from assistant.agent import AgentDone, AssistantText, Tool, ToolResult, ToolStarted, run_agent
from assistant.providers import ChatRequest, Done, TextDelta, ToolCall, cli_remote, stream_chat
from assistant.providers import cli_agents

from test_cli_agents import FakeClient, chunk
from test_cut_calls import CUT_ARGS, Rig, owner_lines

REQ = ChatRequest(model="m", messages=[{"role": "user", "content": "mail me the doc"}])
WHOLE = '{"to": ["a@b.c"], "subject": "s", "body": "x"}'


def call_chunk(args: str, finish=None, ident="c1", name="email_send"):
    return chunk({"tool_calls": [NS(index=0, id=ident, function=NS(name=name, arguments=args))]}, finish=finish)


@pytest.fixture(params=[cli_agents.AGY, cli_agents.CLAUDE])
def provider(request):
    return request.param


async def events_of(monkeypatch, provider, chunks):
    monkeypatch.setitem(cli_agents._clients, provider, FakeClient(chunks))
    return [e async for e in stream_chat(provider, REQ)]


# ------------------------------------------------------------------------------------------------ item 2: the stream

async def test_a_cli_reply_cut_at_the_limit_keeps_length_and_marks_the_open_call(monkeypatch, provider):
    evs = await events_of(monkeypatch, provider, [call_chunk(CUT_ARGS, finish="length")])
    assert [e.cut for e in evs if isinstance(e, ToolCall)] == [True]
    assert [e for e in evs if isinstance(e, Done)] == [Done("length")]


async def test_a_cli_reply_that_ended_normally_is_not_cut(monkeypatch, provider):
    evs = await events_of(monkeypatch, provider, [call_chunk(WHOLE, finish="tool_calls")])
    assert [e.cut for e in evs if isinstance(e, ToolCall)] == [False]
    assert [e for e in evs if isinstance(e, Done)] == [Done("tool_calls")]


async def test_a_cli_reply_cut_with_a_closed_call_before_the_open_one_marks_only_the_open_one(monkeypatch, provider):
    second = chunk({"tool_calls": [NS(index=1, id="c2", function=NS(name="email_send", arguments=CUT_ARGS))]}, finish="length")
    evs = await events_of(monkeypatch, provider, [call_chunk(WHOLE, ident="c1", name="read_file"), second])
    assert [e.cut for e in evs if isinstance(e, ToolCall)] == [False, True]


async def test_a_cli_reply_cut_in_text_only_is_still_length_with_no_call(monkeypatch, provider):
    evs = await events_of(monkeypatch, provider, [chunk({"content": "long"}, finish="length")])
    assert [e for e in evs if isinstance(e, Done)] == [Done("length")] and not [e for e in evs if isinstance(e, ToolCall)]


# ------------------------------------------------------------------------------------------------ item 2: the runner wire

def test_the_cut_flag_crosses_the_runner_wire_both_ways():
    cut = cli_remote.decode_event(cli_remote.encode_event(ToolCall("c1", "email_send", "{", True)))
    assert isinstance(cut, ToolCall) and cut.cut is True
    whole = cli_remote.decode_event(cli_remote.encode_event(ToolCall("c1", "email_send", WHOLE)))
    assert isinstance(whole, ToolCall) and whole.cut is False


def test_an_older_runner_that_sends_no_cut_field_reads_as_not_cut():
    old = cli_remote.decode_event({"type": "tool_call", "id": "c1", "name": "f", "arguments": "{}"})
    assert isinstance(old, ToolCall) and old.cut is False
    assert cli_remote.encode_event(ToolCall("c1", "f", "{}")) == {"type": "tool_call", "id": "c1", "name": "f", "arguments": "{}"}


# ------------------------------------------------------------------------------------------------ item 3: the loop on a CLI provider

class CutClient(FakeClient):
    """Every request is a reply cut inside an email_send call, until `after` requests have been made; later ones answer in words."""

    def __init__(self, after: int = 99):
        super().__init__()
        self.requests, self.after = 0, after

    def create(self, **kw):
        self.requests += 1
        self.chunks = [call_chunk(CUT_ARGS, finish="length")] if self.requests <= self.after else [chunk({"content": "I did not send it."}, finish="stop")]
        return super().create(**kw)


def cli_script(client, provider):
    async def script(n, request):
        async for ev in stream_chat(provider, request):
            yield ev
    return script


async def run_cli(monkeypatch, provider, after):
    client = CutClient(after)
    monkeypatch.setitem(cli_agents._clients, provider, client)
    rig = Rig(cli_script(client, provider))

    async def approve(req):
        rig.asked.append(req.name)
        return True
    events = [e async for e in run_agent(provider, "m", [{"role": "user", "content": "mail me the doc"}], rig.tools, stream_fn=rig.fn,
                                         approve=approve, gate=rig.gate, done_once=rig.once, stretch=60)]
    return rig, client, events


async def test_a_cut_call_from_a_cli_provider_takes_the_cut_path_not_invalid_arguments(monkeypatch, provider):
    rig, client, events = await run_cli(monkeypatch, provider, after=1)
    rig.nothing_ran(events, "c1")
    assert len(owner_lines(events)) == 1 and "Sending mail" in owner_lines(events)[0]
    note = next(m for m in rig.seen[1] if m.get("role") == "tool")["content"]
    assert note.startswith("[Not run") and "output limit" in note and "invalid arguments" not in note
    assert isinstance(events[-1], AgentDone) and client.requests == 2


async def test_a_cli_provider_that_always_cuts_the_same_tool_ends_after_three_requests_with_one_owner_line(monkeypatch, provider):
    rig, client, events = await run_cli(monkeypatch, provider, after=99)
    rig.nothing_ran(events, "c1")
    assert len(owner_lines(events)) == 1 and client.requests == 3 and isinstance(events[-1], AgentDone)
