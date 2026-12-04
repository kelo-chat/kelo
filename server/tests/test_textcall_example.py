"""A tool call SHOWN as an example is text; only a call the model SENDS is a call (card p-textcall-example, audit B9).

Native providers (a call channel of their own) never have their reply text read for calls. agy (cli_agy) puts calls in the reply text as
<tool_call>{json}</tool_call>: such a block is a call only when it starts outside Markdown code, in a request that offered tools. Both
readers (agent/textcalls.py and the vendored plugin) follow that rule. Every call that is still read goes through the gates."""

from __future__ import annotations

import asyncio
import json
import logging
import random
import re
import sys
import textwrap
import threading
import tomllib
from pathlib import Path

import pytest

from markdown_it import MarkdownIt

from assistant import effects
from assistant.agent import AgentDone, AssistantText, Tool, ToolStarted, run_agent
from assistant.agent.loop import TEXT_CALL_NUDGE
from assistant.permissions import Verdict
from assistant.providers import ChatRequest, Done, TextDelta, ToolCall, cli_agents

NATIVE = ["anthropic", "openai", "openai-codex", "bedrock", "claude-subscription-directsdk-experimental", "custom", "lmstudio", "p"]
AGY = cli_agents.AGY
ALL = NATIVE + [AGY]

# the reader tests' constants (tests/test_textcalls.py)
PHONE = ('<tool_call>{"id": "call_add_service_key_telegram", "type": "function", "function": {"name": "add_service_key", '
         '"arguments": "{\\"name\\": \\"telegram\\"}" function}}</tool_call>')
REAL_REPLY = ('<tool_call>{"id": "call_add_service_key_telegram", "type": "function", "function": {"name": "add_service_key", '
              '"arguments": "{\\"name\\": \\"telegram\\", \\"label\\": \\"텔레그램 봇 토큰\\", \\"hosts\\": [\\"api.telegram.org\\"], '
              '\\"auth\\": {\\"type\\": \\"apiKey\\", \\"in\\": \\"path\\", \\"name\\": \\"token\\"}}" function}}</tool_call>')
REAL_ARGS = {"name": "telegram", "label": "텔레그램 봇 토큰", "hosts": ["api.telegram.org"], "auth": {"type": "apiKey", "in": "path", "name": "token"}}
WELL_FORMED = '<tool_call>{"id": "c9", "type": "function", "function": {"name": "echo", "arguments": "{\\"x\\": \\"A\\"}"}}</tool_call>'


def payload(tool: str) -> str:
    return json.dumps({"name": tool, "arguments": {"query": "weather in Seoul"}})


def forms(tool: str = "web_search") -> dict[str, str]:
    """Reply texts that SHOW a call (code forms)."""
    j, tag = payload(tool), f"<tool_call>{payload(tool)}</tool_call>"
    return {
        "json_fence": f"Sure, a tool call looks like this:\n```json\n{j}\n```\nPaste that into the config.",
        "plain_fence_tag": f"The format is:\n```\n{tag}\n```\nThat is all.",
        "tilde_fence_tag": f"The format is:\n~~~\n{tag}\n~~~\nThat is all.",
        "inline_tag": f"Write `{tag}` to call a tool.",
        "tool_call_fence": f"The format is:\n```tool_call\n{j}\n```\nThat is all.",
        "indented_tag": f"Example:\n\n    {tag}\n\nThat is the format.",
        "xml_fence_tag": f"The format is:\n```xml\n{tag}\n```\nThat is all.",
    }


def bare(tool: str = "web_search") -> dict[str, str]:
    """Calls written in prose (no code), in the wrappers models use."""
    j = payload(tool)
    return {
        "tool_call": f"Looking into it: <tool_call>{j}</tool_call>",
        "function_eq": f'Looking into it: <function={tool}>{{"q": "x"}}</function>',
        "function_call": f"Looking into it: <function_call>{j}</function_call>",
        "tool_use": f'Looking into it: <tool_use>{{"tool": "{tool}", "input": {{"q": "x"}}}}</tool_use>',
    }


# every tool that sends, pays or deletes, from the registry tables (not hand-picked): tools whose calls may be of kind send or delete
# (effects.TOOL_FAMILY), the virtual action ids behind them (ACTION_TOOL), the grantable tools (GRANTABLE) and the tools that keep their own
# checks (OWN_CHECK_TOOLS: payments, purchases, card and PIN steps, sign-ups, account steps)
DANGEROUS = sorted(
    {n for n, (_, kinds) in effects.TOOL_FAMILY.items() if {"send", "delete"} & set(kinds)}
    | set(effects.ACTION_TOOL.values()) | set(effects.GRANTABLE) | set(effects.OWN_CHECK_TOOLS)
)


class Rig:
    def __init__(self, extra_tools=(), gate_verdict=None, approve_answer=True):
        self.ran: list[tuple[str, dict]] = []
        self.asked: list[str] = []
        self.checked: list[str] = []
        self.requests: list[ChatRequest] = []
        self.approve_answer = approve_answer
        self.gate_verdict = gate_verdict
        rig = self

        def tool(name, **flags):
            async def handler(args):
                rig.ran.append((name, args))
                return f"{name}:ok"
            return Tool(name, name, {"type": "object"}, handler, **flags)
        names = ("web_search", "echo", "add_service_key", "checkout_submit", "email_send")
        self.tools = [tool(n, requires_approval=n in ("checkout_submit", "email_send")) for n in names]
        self.tools += [tool(n, requires_approval=True) for n in extra_tools if n not in names]

        class Gate:
            def hidden_key(inner):   # noqa: N805
                return ()

            def hides(inner, t):   # noqa: N805
                return False

            async def check(inner, t, args):   # noqa: N805
                rig.checked.append(t.name)
                return rig.gate_verdict
        self.gate = Gate()

    def stream(self, *turns):
        it = iter(turns)

        async def fn(provider, request, **kw):
            self.requests.append(request)
            for ev in next(it):
                yield ev
        return fn

    async def run(self, provider, fn, messages=None):
        async def approve(req):
            self.asked.append(req.name)
            return self.approve_answer
        msgs = messages or [{"role": "user", "content": "how?"}]
        return [e async for e in run_agent(provider, "m", msgs, self.tools, stream_fn=fn, approve=approve, gate=self.gate)]

    async def run_with(self, provider, stream_fn):
        async def approve(req):
            self.asked.append(req.name)
            return self.approve_answer
        return [e async for e in run_agent(provider, "gemini-test-low", [{"role": "user", "content": "how?"}], self.tools,
                                           stream_fn=stream_fn, approve=approve, gate=self.gate)]

    def nothing_ran(self, events, reply: str, asked_once: bool = True):
        assert not [e for e in events if isinstance(e, ToolStarted)]
        assert self.ran == [] and self.asked == [] and self.checked == []
        if asked_once:
            assert len(self.requests) == 1   # no nudge, no second pass
        assert said(events) == reply
        done = events[-1]
        assert isinstance(done, AgentDone) and done.new_messages[-1] == {"role": "assistant", "content": reply}


def said(events):
    return "".join(e.text for e in events if isinstance(e, AssistantText))


def chunked(text, size):
    return [TextDelta(text[i:i + size]) for i in range(0, len(text), size)]


async def shown_not_run(provider, reply, size=1000, tool="web_search", extra=()):
    rig = Rig(extra_tools=extra)
    events = await rig.run(provider, rig.stream([*chunked(reply, size), Done("stop")]))
    rig.nothing_ran(events, reply)


# ------------------------------------------------------------------------------------------------------------------ E1 .. E4

@pytest.mark.parametrize("size", [1, 7, 1000])
@pytest.mark.parametrize("provider", ALL)
async def test_a_json_example_is_shown_and_nothing_runs(provider, size):
    await shown_not_run(provider, forms()["json_fence"], size)


CODE_FORMS = [k for k in forms()]


@pytest.mark.parametrize("size", [1, 7, 1000])
@pytest.mark.parametrize("form", CODE_FORMS)
@pytest.mark.parametrize("provider", ALL)
async def test_example_forms_are_shown_and_nothing_runs(provider, form, size):
    await shown_not_run(provider, forms()[form], size)


@pytest.mark.parametrize("form", list(bare()))
@pytest.mark.parametrize("provider", NATIVE)
async def test_on_a_native_provider_text_is_never_a_call(provider, form):
    await shown_not_run(provider, bare()[form])
    await shown_not_run(provider, bare()[form], 3)


@pytest.mark.parametrize("form", [k for k in bare() if k != "tool_call"])
async def test_agy_other_wrappers_are_text(form):
    await shown_not_run(AGY, bare()[form])
    await shown_not_run(AGY, bare()[form], 2)


async def test_agy_json_fence_is_text():
    await shown_not_run(AGY, forms()["json_fence"], 5)


# ------------------------------------------------------------------------------------------------------------------ E5

async def test_agy_protocol_calls_still_run():
    # (a) well formed after words
    rig = Rig()
    events = await rig.run(AGY, rig.stream([*chunked("On it.\n" + WELL_FORMED, 4), Done("stop")], [TextDelta("echo said A"), Done("stop")]))
    assert rig.ran == [("echo", {"x": "A"})] and said(events).startswith("On it.") and "<tool_call" not in said(events)
    # (b) the stored real reply
    rig = Rig()
    events = await rig.run(AGY, rig.stream([*chunked(REAL_REPLY, 7), Done("stop")], [TextDelta("saved"), Done("stop")]))
    assert rig.ran == [("add_service_key", REAL_ARGS)] and said(events) == "saved"
    # (c) the unclosed block at the end
    rig = Rig()
    events = await rig.run(AGY, rig.stream([TextDelta('<tool_call>\n{"name": "web_search", "parameters": {"q": "x"},}\n'), Done("stop")],
                                           [TextDelta("done"), Done("stop")]))
    assert rig.ran == [("web_search", {"q": "x"})]
    # (d) a closed data block, then a call
    rig = Rig()
    events = await rig.run(AGY, rig.stream([*chunked('Data:\n```json\n{"a": 1}\n```\n' + WELL_FORMED, 3), Done("stop")], [TextDelta("ok"), Done("stop")]))
    assert rig.ran == [("echo", {"x": "A"})] and '```json\n{"a": 1}\n```' in said(events)
    # (e) inline code before it, closed
    rig = Rig()
    events = await rig.run(AGY, rig.stream([*chunked("Use `x` now.\n" + WELL_FORMED, 3), Done("stop")], [TextDelta("ok"), Done("stop")]))
    assert rig.ran == [("echo", {"x": "A"})]


# ------------------------------------------------------------------------------------------------------------------ E6

def test_the_dangerous_list_comes_from_the_registry():
    for name in ("email_send", "checkout_submit", "phone_call", "phone_send_text", "gcal_delete_event", "package_entry_delete",
                 "connector_send", "mcp_call_tool", "email_update", "confirm_purchase"):
        assert name in DANGEROUS, name
    assert len(DANGEROUS) >= 20


@pytest.mark.parametrize("tool", DANGEROUS)
@pytest.mark.parametrize("provider", [AGY, "anthropic", "p"])
async def test_a_payment_send_or_delete_example_is_never_run(provider, tool):
    for form in ("json_fence", "plain_fence_tag", "inline_tag"):
        await shown_not_run(provider, forms(tool)[form], 5, extra=DANGEROUS)


@pytest.mark.parametrize("tool", DANGEROUS)
@pytest.mark.parametrize("provider", NATIVE)
async def test_a_bare_tag_for_a_dangerous_tool_on_a_native_provider_is_text(provider, tool):
    await shown_not_run(provider, bare(tool)["tool_call"], 5, extra=DANGEROUS)


# ------------------------------------------------------------------------------------------------------------------ E7

SEND = f"<tool_call>{json.dumps({'id': 's1', 'type': 'function', 'function': {'name': 'email_send', 'arguments': '{}'}})}</tool_call>"


async def test_an_agy_protocol_send_goes_through_the_gate_and_the_card():
    rig = Rig(approve_answer=False)
    await rig.run(AGY, rig.stream([TextDelta(SEND), Done("stop")], [TextDelta("ok, not sent"), Done("stop")]))
    assert rig.checked == ["email_send"] and rig.asked == ["email_send"] and rig.ran == []
    rig = Rig(gate_verdict=Verdict(action="off", message="off"))
    await rig.run(AGY, rig.stream([TextDelta(SEND), Done("stop")], [TextDelta("ok"), Done("stop")]))
    assert rig.asked == [] and rig.ran == []


# ------------------------------------------------------------------------------------------------------------------ E8

@pytest.mark.parametrize("provider", ALL)
async def test_history(provider):
    example = forms()["json_fence"]
    rig = Rig()
    msgs = [{"role": "user", "content": "how?"}, {"role": "assistant", "content": example}, {"role": "user", "content": "and?"},
            {"role": "assistant", "content": "Sure.\n" + WELL_FORMED}, {"role": "user", "content": "again"}]
    await rig.run(provider, rig.stream([TextDelta("ok"), Done("stop")]), msgs)
    sent = rig.requests[0].messages
    assert sent[1]["content"] == example
    assert sent[3]["content"] == ("Sure." if provider == AGY else "Sure.\n" + WELL_FORMED)


# ------------------------------------------------------------------------------------------------------------------ E9

async def test_no_tools_offered_means_no_text_call():
    rig = Rig()
    reply = bare("echo")["tool_call"]
    fn = rig.stream([ToolCall("c1", "echo", '{"x":"A"}'), Done("tool_calls")], [Done("stop")], [Done("stop")], [TextDelta(reply), Done("stop")])
    events = await rig.run(AGY, fn)
    assert rig.requests[3].tools == [] and rig.ran == [("echo", {"x": "A"})]   # only the real call ran
    assert said(events) == reply and len(rig.requests) == 4


# ------------------------------------------------------------------------------------------------------------------ owner additions

async def test_call_tags_in_a_native_providers_reply_are_logged_once_without_content(caplog):
    reply = bare("email_send")["tool_call"]
    rig = Rig()
    with caplog.at_level(logging.INFO, logger="assistant.agent"):
        await rig.run("custom", rig.stream([*chunked(reply, 5), Done("stop")]))
    rows = [r.getMessage() for r in caplog.records if "call tag" in r.getMessage()]
    assert len(rows) == 1 and "custom" in rows[0] and "email_send" not in rows[0] and "weather" not in rows[0]
    caplog.clear()
    rig = Rig()
    with caplog.at_level(logging.INFO, logger="assistant.agent"):
        await rig.run("custom", rig.stream([TextDelta("plain words"), Done("stop")]))
    assert not [r for r in caplog.records if "call tag" in r.getMessage()]


def test_the_nudge_matches_agys_protocol():
    assert "<tool_call>" in TEXT_CALL_NUDGE and "do not write tool calls into your reply" not in TEXT_CALL_NUDGE


# ------------------------------------------------------------------------------------------------------------------ C1, C2

C1 = [("", False), ("On it.\n", False), ("The format is:\n```\n", True), ('```json\n{"a":1}\n```\n', False), ('```json\n{"a":1}\n```', True),
      ("~~~\n", True), ("~~~\nx\n~~~\n", False), ("Write `", True), ("Use `x` now.\n", False), ("Use ``a`b`` and ", False),
      ("Use ``a` and ", True), ("A stray ` here.\n", True), ("A stray ` here.\n\n", False), ("Example:\n\n    ", True),
      ("Example:\n    ", False), ("    code\n\nback to text\n", False), ("````\n```\n", True), ("```\n~~~\n", True), ("  ```\n", True),
      ("```py\nprint(1)\n```\nNow:\n", False),
      # containers (review R1 M1): a fence inside a blockquote or a list item is still code; where it cannot be told, it reads as code
      ("> ~~~\n> ", True), ("> ```\n> ", True), ("1. ```\n   x\n\n   ", True), ("- ~~~\n  x\n\n  ", True),
      ("- > ~~~\n  > ", True), ("> - ```\n>   ", True), ("> 1. ~~~\n>    x\n>\n>    ", True),
      ("> ~~~\n> x\n> ~~~\n> ", False), ("1. ```\n   x\n   ```\n   ", False), ("> ```\n> x\n\n", False),
      ("> ```\n> x\nplain ", False), ("   ```\nx\n", True), ("> Use `x` now. ", False), ("> A stray ` here.\n> ", True),
      # review R2 M4: a closing fence sits at the quote depth the fence was opened at, with at most 3 spaces; anything else is content
      ("```markdown\n- item\n    ```\n    code\n    ```\n", True), ("```\n\t```\n", True),
      ("```markdown\n> ```\n> x\n> ```\n", True), ("> ```\n    ", True)]


# ------------------------------------------------------------------------------------------------------------------ P1 .. P6

FAKE_AGY = textwrap.dedent('''\
    import json, os, sys
    def emit(o):
        sys.stdout.write(json.dumps(o) + "\\n"); sys.stdout.flush()
    def answer(payload):
        script = json.load(open(os.environ["TCE_AGY_SCRIPT"]))
        if "steps" in script:
            counter = os.environ["TCE_AGY_SCRIPT"] + ".n"
            n = int(open(counter).read()) if os.path.exists(counter) else 0
            open(counter, "w").write(str(n + 1))
            script = script["steps"][min(n, len(script["steps"]) - 1)]
        emit({"event": "init", "init": {"conversation_id": "c1"}})
        for d in script.get("deltas", []):
            emit({"event": "step_update", "step_update": {"text_delta": d}})
        emit({"event": "result", "result": {"conversation_id": "c1", "status": "SUCCESS", "response": script.get("final", ""),
              "usage": {"input_tokens": 1, "output_tokens": 1}}})
    if "--input-format" in sys.argv:
        for line in sys.stdin:
            if line.strip():
                answer(line)
    else:
        answer(sys.stdin.read())
''')
TOOLS = [{"type": "function", "function": {"name": "email_send", "description": "send", "parameters": {"type": "object", "properties": {}}}}]


@pytest.fixture
def agy(monkeypatch, tmp_path):
    exe = tmp_path / "agy"
    exe.write_text(f"#!{sys.executable}\n{FAKE_AGY}")
    exe.chmod(0o755)
    cfg = tmp_path / "cfg"
    cfg.mkdir()
    (cfg / "antigravity-oauth-token").write_text("x" * 32)
    script = tmp_path / "script.json"
    monkeypatch.setenv("AGY_CLI_PATH", str(exe))
    monkeypatch.setenv("ANTIGRAVITY_CONFIG_DIR", str(cfg))
    monkeypatch.setenv("TCE_AGY_SCRIPT", str(script))
    monkeypatch.setattr(cli_agents, "_clients", {})

    async def play(deltas=(), final="", tools=TOOLS):
        script.write_text(json.dumps({"deltas": list(deltas), "final": final}))
        events = [e async for e in cli_agents.stream(cli_agents.AGY, ChatRequest(
            model="gemini-test-low", messages=[{"role": "user", "content": "how?"}], tools=tools))]
        return "".join(e.text for e in events if isinstance(e, TextDelta)), [e for e in events if isinstance(e, ToolCall)]
    play.steps = lambda *steps: script.write_text(json.dumps({"steps": [{"deltas": list(d), "final": f} for d, f in steps]}))
    yield play
    pool = cli_agents._clients.get(cli_agents.AGY)
    if pool is not None:
        pool.close()


async def test_p1_a_fenced_tag_is_text_through_the_plugin(agy):
    ex = forms("email_send")["plain_fence_tag"]
    text, calls = await agy(deltas=[ex])
    assert not calls and text.strip() == ex.strip()


async def test_p2_an_inline_tag_is_text_through_the_plugin(agy):
    ex = forms("email_send")["inline_tag"]
    text, calls = await agy(deltas=[ex])
    assert not calls and text.strip() == ex.strip()


async def test_p3_the_fence_and_the_tag_split_over_deltas(agy):
    tag = f"<tool_call>{payload('email_send')}</tool_call>"
    parts = ["The format is:\n``", "`\n<tool_", f"call>{payload('email_send')}</tool_call>\n```\nDone."]
    text, calls = await agy(deltas=parts)
    assert not calls and text == "".join(parts) and tag in text


async def test_p5_a_reply_that_never_streamed_is_scanned_the_same(agy):
    ex = forms("email_send")["plain_fence_tag"]
    text, calls = await agy(final=ex)
    assert not calls and text.strip() == ex.strip()


async def test_p6_no_tools_offered_means_no_call(agy):
    text, calls = await agy(final=bare("email_send")["tool_call"], tools=[])
    assert not calls and "<tool_call>" in text


# ------------------------------------------------------------------------------------------------------------------ the plugin's collector

def test_the_plugins_non_streaming_collector_does_not_read_tags_out_of_text():
    """collect_stream_completion re-read every content chunk for <tool_call> anywhere; the streaming reader already decided which tags are calls."""
    from types import SimpleNamespace
    from assistant.providers.vendor.antigravity.stream import collect_stream_completion

    class Stream:
        model = "m"

        def __init__(self, text):
            self.chunks = [SimpleNamespace(id="x", model=None, usage=None, choices=[SimpleNamespace(
                finish_reason=None, delta=SimpleNamespace(content=text, tool_calls=None, reasoning_content=None))])]

        def __iter__(self):
            return iter(self.chunks)
    example = forms("email_send")["plain_fence_tag"]
    done = collect_stream_completion(Stream(example))
    assert done.choices[0].message.tool_calls is None and done.choices[0].message.content == example


# ------------------------------------------------------------------------------------------------------------------ review R1: M2, L1

def tagged(open_tag: str, close_tag: str) -> str:
    return open_tag + json.dumps({"id": "t1", "type": "function", "function": {"name": "email_send", "arguments": "{}"}}) + close_tag


VARIANTS = [("<tool_call>", "</tool_call>"), ("<TOOL_CALL>", "</TOOL_CALL>"), ("<Tool_Call>", "</tool_call>"), ("<tool_call >", "</tool_call >"),
            ('<tool_call id="1">', "</tool_call>")]


@pytest.mark.parametrize("open_tag, close_tag", VARIANTS)
@pytest.mark.parametrize("streamed", [True, False])
async def test_the_loop_reader_reads_every_tag_spelling_and_the_plugin_passes_it_on(agy, open_tag, close_tag, streamed):
    from assistant.agent.textcalls import TextCallFilter, read_blocks
    block = "Sending. " + tagged(open_tag, close_tag)
    f = TextCallFilter()
    shown = f.feed(block) + f.finish()
    read = read_blocks(f.blocks, frozenset({"email_send"}))
    assert shown == "Sending. " and [n for _, n, _ in read.calls] == ["email_send"] and not read.unreadable
    f = TextCallFilter()   # the closing tag ends the block: the words after it are shown
    assert f.feed(block + "Done.") + f.finish() == "Sending. Done." and len(f.blocks) == 1
    text, calls = await (agy(deltas=[block]) if streamed else agy(final=block))
    assert not calls and text == block   # the plugin reads no call: all text goes on


# ------------------------------------------------------------------------------------------------------------------ review R2

MD_TAG = "ZQXTAGZQX"
MD_PREFIXES = [">", "> ", "- ", "1. ", "10. ", "  ", "   ", "    ", "\t", "* ", "+ ", "  > ", ">>", "1) ", "2. ", "- - "]
MD_BODIES = ["", "```", "~~~", "````", "~~~~", "```py", "~~~md", "text", "x `y", "a ``b`` c", "`", "``", "code", "x ~~~", "# h", "---", "***",
             "<div>", "    code", "```` x", "~~~ `a`", "> ```", "- ```", "   ", "text `a`", "\\`"]


def md_document(rng):
    """A random document of the pieces that decide what is code, with MD_TAG at a random place: (the text before it, the whole text)."""
    lines = []
    for _ in range(rng.randint(1, 9)):
        pre = "".join(rng.choice(MD_PREFIXES) for _ in range(rng.choice([0, 0, 1, 1, 2, 3])))
        lines.append(pre + rng.choice(MD_BODIES))
    k = rng.randrange(len(lines))
    col = rng.randint(0, len(lines[k]))
    before = "\n".join(lines[:k] + [lines[k][:col]])
    return before, before + MD_TAG + lines[k][col:] + ("\n" if k + 1 < len(lines) else "") + "\n".join(lines[k + 1:])


def md_says_code(parser, doc: str) -> bool:
    def walk(tokens):
        return any((MD_TAG in t.content and t.type in ("fence", "code_block", "code_inline")) or (t.children and walk(t.children)) for t in tokens)
    return walk(parser.parse(doc))


# ------------------------------------------------------------------------------------------------------------------ review R3: Option P
# One reader (agent/textcalls.py), one decision: markdown-it (CommonMark, html off) says whether a <tool_call> tag is in prose or in code,
# once the step's text is complete. The plugin passes text on.

def one_tag(tool: str = "web_search") -> str:
    return f"<tool_call>{payload(tool)}</tool_call>"


TAG = one_tag()
EXAMPLE_TAG = one_tag("email_send")


async def play_text(provider, deltas, *, tool="web_search", approve=True, second="ok", rig=None, log=None):
    """Run the loop with one scripted step (`deltas`), then a closing answer. Returns (rig, events)."""
    rig = rig or Rig(approve_answer=approve)

    async def fn(prov, request, **kw):
        rig.requests.append(request)
        if len(rig.requests) == 1:
            for d in deltas:
                if log is not None:
                    log.append(("delta", d))
                yield TextDelta(d)
            yield Done("stop")
        else:
            yield TextDelta(second)
            yield Done("stop")
    return rig, await rig.run(provider, fn)


def sized(text: str, size: int) -> list[str]:
    return [text[i:i + size] for i in range(0, len(text), size)]


H1 = [
    "1. Step one:\n    ```bash\n    ls\n    ```\n\n",
    "- a\n  - b\n    ```\n    x\n    ```\n\n",
    "* a\n\n    ```bash\n    ls\n    ```\n\n",
    "* a\n\n\t```bash\n\tls\n\t```\n\n",
    "* a\n\n     ```bash\n     ls\n     ```\n\n",
    "* a\n\n" + "".join(" " * 10 + l + "\n" for l in ("```bash", "ls", "```")) + "\n",
    "- I will check:\n    ",
]


def test_markdown_it_is_a_declared_dependency():
    deps = tomllib.loads((Path(__file__).resolve().parents[2] / "pyproject.toml").read_text())["project"]["dependencies"]
    assert any(re.match(r"markdown-it-py\b", d) for d in deps), deps


@pytest.mark.parametrize("size", [1, 7, 1000])
@pytest.mark.parametrize("before", H1)
async def test_h1_a_call_after_code_inside_a_list_item_runs(before, size):
    """The shapes agy writes: a numbered list with an indented code block, then the call. markdown-it: prose, so it is a call."""
    from assistant.agent.loop import TEXT_CALL_NUDGE
    rig, events = await play_text(AGY, sized(before + TAG, size))
    assert [n for n, _ in rig.ran] == ["web_search"] and len(rig.requests) == 2
    assert "<tool_call" not in said(events)
    assert not any(TEXT_CALL_NUDGE[:30] in str(m.get("content")) for m in rig.requests[1].messages)


@pytest.mark.parametrize("size", [1, 1000])
@pytest.mark.parametrize("before", ["[a]: http://x\n    ", "> ~~~\n>     ~~~`\n> ", "1) ```\n    ```\n   ```\n   "])
async def test_the_unsafe_shapes_run_nothing(before, size):
    reply = before + one_tag("email_send")
    rig, events = await play_text(AGY, sized(reply, size))
    assert rig.ran == [] and rig.asked == [] and rig.checked == [] and said(events).startswith(reply)


async def test_an_html_block_is_prose_so_its_tag_is_a_call_and_still_meets_the_gate():
    """html is off (the apps never render HTML): `<div>` then a tag is prose. The call goes through the gate and the card."""
    rig, events = await play_text(AGY, ["<div>\n-\n" + one_tag("email_send")], approve=False)
    assert rig.checked == ["email_send"] and rig.asked == ["email_send"] and rig.ran == []


# the documents of the old table: the text before the tag, and whether CommonMark puts a tag after it in code
C1_FLIPPED = {"Write `", "Use ``a` and ", "A stray ` here.\n", "> A stray ` here.\n> "}   # a backtick never closed is a literal backtick


@pytest.mark.parametrize("before, code", C1)
def test_calls_at_agrees_with_the_old_table_but_for_a_backtick_never_closed(before, code):
    from assistant.agent.textcalls import calls_at
    expected_prose = (not code) or before in C1_FLIPPED
    assert calls_at(before + one_tag() + "\n") == [expected_prose], before


@pytest.mark.parametrize("text, prose", [
    ("Write `" + TAG + "` to call.", False), ("```" + TAG + "\nx\n```", False), ("```<tool_call>{}` x", True),
    (">" * 21 + " " + TAG, False), ("![" + TAG + "](u)", False), ("<div>\n" + TAG + "\n</div>", True), ("<!-- " + TAG + " -->", True),
    ("Use `x` and then\n\n" + TAG, True), ("    " + TAG, False)])
def test_calls_at_more_documents(text, prose):
    from assistant.agent.textcalls import calls_at
    assert calls_at(text)[-1] is prose


async def test_an_unclosed_backtick_is_plain_text_so_the_call_runs_through_the_gate():
    rig, events = await play_text(AGY, ["Write `" + one_tag("email_send")], approve=False)
    assert rig.checked == ["email_send"] and rig.asked == ["email_send"] and rig.ran == []


# ---- equal to markdown-it, both directions
OPEN_RE = re.compile(r"<tool_call\b[^<>]*>", re.IGNORECASE)
ORACLE = MarkdownIt("commonmark", {"html": False})


def oracle_prose(text: str, k: int) -> bool:
    """Tag k is in prose per markdown-it: every other tag word is renamed (same length), tag k stays literal."""
    src = list(text)
    for j, m in enumerate(OPEN_RE.finditer(text)):
        if j != k:
            src[m.start() + 1:m.start() + 10] = list("tool_cell")
    for tok in ORACLE.parse("".join(src)):
        if tok.type == "inline" and any(c.type == "text" and re.search(r"<tool_call", c.content, re.I) for c in tok.children):
            return True
    return False


GEN_WORDS = "the file list shows three entries and the weather in Seoul is clear so I will check the server log next".split()


def gen_sentence(rng, inline_ok=True):
    w = rng.sample(GEN_WORDS, rng.randint(3, 9))
    if inline_ok and rng.random() < 0.35:
        w.insert(rng.randrange(len(w) + 1), "`" + rng.choice(["ls -la", "x", "config.yaml", "b", "npm i"]) + "`")
    if rng.random() < 0.15:
        w.insert(rng.randrange(len(w) + 1), "**" + rng.choice(GEN_WORDS) + "**")
    return " ".join(w).capitalize() + rng.choice([".", ":", "", "!"])


def gen_code_lines(rng, example):
    lines = [rng.choice(["ls -la", "cat /etc/hosts", "print(1)", "x = 1", "echo hi", "{", "}", "  return x"]) for _ in range(rng.randint(1, 3))]
    if example:
        lines.insert(rng.randrange(len(lines) + 1), EXAMPLE_TAG)
    return lines


def gen_fence(rng, indent, example):
    mark = rng.choice(["```", "```", "````", "~~~"])
    pad = indent if isinstance(indent, str) else " " * indent
    return [pad + mark + rng.choice(["", "bash", "python", "json", "markdown"])] + [pad + x for x in gen_code_lines(rng, example)] + [pad + mark]


def gen_item(rng, marker, example_at):
    col = len(marker) + 1
    out = [marker + " " + gen_sentence(rng)]
    r = rng.random()
    if r < 0.45:
        if rng.random() < 0.4:
            out.append("")
        out += gen_fence(rng, rng.choice([col, col, 4, 5, 8, 10, "\t", col + 1, 3]), example_at == "fence")
    elif r < 0.6:
        out.append(" " * rng.choice([2, 3, 4, col]) + rng.choice(["-", "*", "1."]) + " " + gen_sentence(rng))
    elif r < 0.7:
        out += ["", " " * col + gen_sentence(rng)]
    elif r < 0.75 and example_at == "inline":
        out[-1] += " Use `" + EXAMPLE_TAG + "` for that."
    return out


def realistic_reply(rng) -> str:
    """The shapes agy writes: lists with code at many indents, fences, quotes, tables, inline code, an example tag in code in 1 of 2 replies
    that have one, and the real call last."""
    example_at = rng.choice([None, None, None, "fence", "inline", "indented"])
    lines = [gen_sentence(rng), ""] if rng.random() < 0.7 else []
    for _ in range(rng.randint(1, 4)):
        kind = rng.choice(["olist", "ulist", "fence", "para", "quote", "heading", "indented", "table"])
        if kind in ("olist", "ulist"):
            for n in range(1, rng.randint(2, 4) + 1):
                lines += gen_item(rng, f"{n}." if kind == "olist" else rng.choice(["-", "*", "+"]), example_at)
                if rng.random() < 0.3:
                    lines.append("")
        elif kind == "fence":
            lines += gen_fence(rng, rng.choice([0, 0, 0, 1, 2, 3]), example_at == "fence")
        elif kind == "para":
            lines.append(gen_sentence(rng))
            if example_at == "inline" and rng.random() < 0.5:
                lines[-1] += " Write `" + EXAMPLE_TAG + "` to call it."
        elif kind == "quote":
            lines.append("> " + gen_sentence(rng))
            if rng.random() < 0.4:
                lines += ["> " + x for x in gen_fence(rng, 0, example_at == "fence")]
        elif kind == "heading":
            lines.append(rng.choice(["## ", "### ", "**"]) + gen_sentence(rng, False))
        elif kind == "indented":
            if lines and lines[-1] != "":
                lines.append("")
            lines += ["    " + x for x in gen_code_lines(rng, example_at == "indented")]
        else:
            lines += ["| a | b |", "|---|---|", "| `x` | y |"]
        lines.append("")
    if rng.random() < 0.5:
        lines.append(gen_sentence(rng))
    return "\n".join(lines).rstrip("\n") + "\n" + rng.choice(["\n", "", "\n"]) + TAG


def pieces_document(rng) -> str:
    return md_document(rng)[1].replace(MD_TAG, TAG)


@pytest.mark.parametrize("name, make, count", [("pieces", pieces_document, 3000), ("realistic", realistic_reply, 2000)])
@pytest.mark.parametrize("seed", [1, 2, 3, 4, 5])
def test_calls_at_equals_markdown_it_in_both_directions(name, make, count, seed, capsys):
    """For every tag of every generated document: calls_at says prose exactly where markdown-it does. A wrong "prose" would run an example;
    a wrong "code" would break a call agy meant. Both counts must be 0."""
    from assistant.agent.textcalls import calls_at
    rng = random.Random(seed)
    runs_example, breaks_call, tags = [], [], 0
    for _ in range(count):
        text = make(rng)
        got = calls_at(text)
        for k in range(len(got)):
            tags += 1
            truth = oracle_prose(text, k)
            if got[k] and not truth:
                runs_example.append(text)
            elif truth and not got[k]:
                breaks_call.append(text)
    with capsys.disabled():
        print(f"\n[calls_at vs markdown-it, {name}, seed {seed}: {tags} tags, example read as a call {len(runs_example)}, call read as code {len(breaks_call)}]")
    assert not runs_example and not breaks_call, (runs_example[:2], breaks_call[:2])


def test_a_reply_that_already_holds_a_mark_word_does_not_confuse_the_decision():
    from assistant.agent.textcalls import _marks, calls_at
    base = "Example:\n```\n" + EXAMPLE_TAG + "\n```\n"
    mark = _marks(base, 1)[0]
    for written in (mark, mark.replace("_", "&#95;"), mark.replace("_", "&lowbar;"), mark.upper(), mark.replace("_", "\\_")):
        text = f"The word {written} is in this reply.\n\n" + base + "\n" + TAG
        assert calls_at(text) == [False, True], written


# ---- decided at the end, not at the tag
async def test_the_decision_waits_for_the_end_of_the_step():
    rig, events = await play_text(AGY, ["Write `", TAG, "` to call it."])
    assert rig.ran == [] and said(events).startswith("Write `" + TAG + "` to call it.") and len(rig.requests) == 1


async def test_no_call_from_text_runs_before_the_step_is_complete():
    """Guard: the tag has arrived and the stream is still open: nothing has run or been asked yet."""
    rig = Rig()
    seen = []

    async def fn(prov, request, **kw):
        rig.requests.append(request)
        if len(rig.requests) == 1:
            yield TextDelta(TAG)
            await asyncio.sleep(0)
            seen.append((list(rig.ran), list(rig.asked), list(rig.checked)))
            yield Done("stop")
        else:
            yield TextDelta("ok")
            yield Done("stop")
    await rig.run(AGY, fn)
    assert seen == [([], [], [])] and [n for n, _ in rig.ran] == ["web_search"]


async def test_words_before_the_tag_are_shown_before_the_stream_goes_on():
    order = []
    rig = Rig()

    async def fn(prov, request, **kw):
        rig.requests.append(request)
        if len(rig.requests) == 1:
            yield TextDelta("Before. ")
            order.append("second delta asked")
            yield TextDelta(TAG)
            yield Done("stop")
        else:
            yield TextDelta("ok")
            yield Done("stop")

    async def approve(req):
        return True
    async for e in run_agent(AGY, "m", [{"role": "user", "content": "x"}], rig.tools, stream_fn=fn, approve=approve, gate=rig.gate):
        if isinstance(e, AssistantText) and e.text.startswith("Before."):
            order.append("Before. shown")
    assert order[:2] == ["Before. shown", "second delta asked"]


async def test_two_paragraphs_only_the_real_call_runs():
    rig, events = await play_text(AGY, ["Use `" + EXAMPLE_TAG + "` like this.\n\n" + TAG])
    assert [n for n, _ in rig.ran] == ["web_search"] and rig.asked == [] and EXAMPLE_TAG in said(events)


async def test_the_decision_runs_off_the_event_loop(monkeypatch):
    from assistant.agent import textcalls
    threads = []
    real = textcalls.calls_at

    def spy(text):
        threads.append(threading.current_thread())
        return real(text)
    monkeypatch.setattr(textcalls, "calls_at", spy)
    await play_text(AGY, [TAG])
    assert threads and all(t is not threading.main_thread() for t in threads)


async def test_a_cancel_during_the_parse_loses_and_doubles_nothing(monkeypatch):
    from assistant.agent import textcalls
    entered, release = threading.Event(), threading.Event()
    real = textcalls.calls_at

    def slow(text):
        entered.set()
        release.wait(10)
        return real(text)
    monkeypatch.setattr(textcalls, "calls_at", slow)
    rig = Rig()
    got = []

    async def fn(prov, request, **kw):
        yield TextDelta("Before. ")
        yield TextDelta(TAG)
        yield Done("stop")

    async def consume():
        async for e in run_agent(AGY, "m", [{"role": "user", "content": "x"}], rig.tools, stream_fn=fn, gate=rig.gate):
            got.append(e)
    task = asyncio.create_task(consume())
    await asyncio.to_thread(entered.wait, 10)
    task.cancel()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert said(got) == "Before. " and not [e for e in got if isinstance(e, (ToolStarted, AgentDone))] and rig.ran == []
    monkeypatch.setattr(textcalls, "calls_at", real)   # nothing is left behind: the next run is whole
    rig2, events = await play_text(AGY, ["Before. ", TAG])
    assert said(events).startswith("Before. ") and [n for n, _ in rig2.ran] == ["web_search"]


def test_the_decision_is_made_once_per_step():
    from assistant.agent.textcalls import TextCallFilter
    f = TextCallFilter()
    shown = f.feed_parts("Say. " + TAG + "Done.")
    first = f.finish_parts()
    assert f.finish_parts() == first and len(f.blocks) == 1 and "".join(shown + first) == "Say. Done."


# ---- Q-A (b): text after a call that agy wrote is not shown, once per reply in the log
async def test_text_agy_writes_after_a_call_is_left_out_and_noted_once(caplog):
    with caplog.at_level(logging.INFO, logger="assistant.agent"):
        rig, events = await play_text(AGY, ["Run it. ", TAG, " Tool Result: invented. ", one_tag("echo"), " more."])
    assert [n for n, _ in rig.ran] == ["web_search", "echo"] and said(events).startswith("Run it.")
    assert "invented" not in said(events) and "more" not in said(events)
    rows = [r.getMessage() for r in caplog.records if "left out" in r.getMessage()]
    assert len(rows) == 1 and AGY in rows[0] and "invented" not in rows[0]


# ---- one reader, end to end, with the fake agy
@pytest.mark.parametrize("deltas", [sized(H1[0] + TAG, 5), sized(REAL_REPLY, 7)])
async def test_one_reader_end_to_end_through_the_plugin(agy, deltas):
    agy.steps((deltas, ""), (["done"], ""))
    rig = Rig()
    rig.tools += []
    events = await rig.run_with(AGY, cli_agents.stream)
    names = [n for n, _ in rig.ran]
    assert names == (["web_search"] if "web_search" in "".join(deltas) else ["add_service_key"]) and "<tool_call" not in said(events)


async def test_one_reader_end_to_end_final_only(agy):
    agy.steps(([], REAL_REPLY), (["done"], ""))
    rig = Rig()
    events = await rig.run_with(AGY, cli_agents.stream)
    assert [n for n, _ in rig.ran] == ["add_service_key"] and "<tool_call" not in said(events)


@pytest.mark.parametrize("open_tag, close_tag", VARIANTS)
async def test_the_plugin_passes_every_spelling_on_as_text_and_the_loop_runs_the_call(agy, open_tag, close_tag):
    block = "Sending. " + tagged(open_tag, close_tag)
    text, calls = await agy(deltas=[block])
    assert not calls and text == block
    agy.steps(([block], ""), (["done"], ""))
    rig = Rig(approve_answer=False)
    events = await rig.run_with(AGY, cli_agents.stream)
    assert rig.asked == ["email_send"] and "tool_call" not in said(events).lower()


async def test_the_plugin_passes_a_bare_tag_on_and_the_text_after_a_space_close(agy):
    first = tagged("<tool_call>", "</tool_call >")
    second = tagged("<tool_call>", "</tool_call>").replace('"t1"', '"t2"')
    text, calls = await agy(deltas=[first + "\n" + second])
    assert not calls and text == first + "\n" + second
    text, calls = await agy(final=SEND)
    assert not calls and text == SEND
    text, calls = await agy(deltas=["Sending. <TOOL_", tagged("<TOOL_CALL>", "</TOOL_CALL>")[len("<TOOL_"):]])
    assert not calls and text.startswith("Sending. <TOOL_CALL>")


@pytest.mark.parametrize("provider", ALL)
async def test_history_keeps_a_tag_shown_as_an_example_and_strips_a_real_call_for_agy(provider):
    """An earlier reply that showed a tag in a code fence goes back to the model whole; one that held a real call loses the markup for agy."""
    example = forms()["plain_fence_tag"]
    rig = Rig()
    msgs = [{"role": "user", "content": "how?"}, {"role": "assistant", "content": example}, {"role": "user", "content": "and?"},
            {"role": "assistant", "content": "Sure.\n\n" + WELL_FORMED}, {"role": "user", "content": "again"}]
    await rig.run(provider, rig.stream([TextDelta("ok"), Done("stop")]), msgs)
    sent = rig.requests[0].messages
    assert sent[1]["content"] == example
    assert sent[3]["content"] == ("Sure." if provider == AGY else "Sure.\n\n" + WELL_FORMED)


def test_a_tag_written_inside_a_block_is_part_of_that_block():
    from assistant.agent.textcalls import TextCallFilter, read_blocks
    block = '<tool_call>{"name": "web_search", "arguments": {"query": "what is <tool_call> for"}}</tool_call>'
    f = TextCallFilter()
    shown = f.feed("Go. " + block + " After.") + f.finish()
    assert f.blocks == [block] and shown == "Go.  After."
    assert [n for _, n, _ in read_blocks(f.blocks, frozenset({"web_search"})).calls] == ["web_search"]


# ------------------------------------------------------------------------------------------------------------------ F4a: a cut inside a text call

CUT_KEY = "sk-live-ABCDEF123456789XYZ"   # synthetic
CUT_BLOCK = '<tool_call>{"name":"lookup","arguments":{"q":"' + CUT_KEY + '"}}</tool_call>'
CUT_REPLY = "Sure. " + CUT_BLOCK


def six_grams(key: str) -> list[str]:
    return [key[i:i + 6] for i in range(len(key) - 5)]


async def run_cut(first: str, rest: str):
    ran = []

    async def handler(args):
        ran.append(args)
        return "found"
    tool = Tool("lookup", "look up", {"type": "object"}, handler, read_only=True)
    turns = iter([[TextDelta(first), Done("length")], [TextDelta(rest), Done("stop")], [TextDelta("done"), Done("stop")]])

    async def fn(prov, request, **kw):
        for ev in next(turns):
            yield ev
    events = [e async for e in run_agent(AGY, "m", [{"role": "user", "content": "x"}], [tool], stream_fn=fn)]
    stored = " ".join(str(m.get("content") or "") for m in events[-1].new_messages)
    return said(events), stored, ran


@pytest.mark.parametrize("cut", range(len("Sure. "), len(CUT_REPLY)))
async def test_a_reply_cut_inside_a_text_call_shows_no_part_of_it(cut):
    """The output limit cuts the reply at every position of the block (inside the tag, the JSON, the key, the closing tag); the next step
    writes the rest. No six characters in a row of the key reach the screen or the stored text, and the call is read as one call."""
    shown, stored, ran = await run_cut(CUT_REPLY[:cut], CUT_REPLY[cut:])
    for gram in six_grams(CUT_KEY):
        assert gram not in shown and gram not in stored, (cut, gram)
    assert "<tool_call" not in shown and "</tool_call" not in shown and ran == [{"q": CUT_KEY}], (cut, shown, ran)


@pytest.mark.parametrize("cut", range(len("Sure. "), len(CUT_REPLY) - len("</tool_call>")))
async def test_a_cut_text_call_written_again_whole_shows_no_key_and_runs_nothing_it_cannot_read(cut):
    """The model, told to go on, writes the whole call again: the two halves do not read as a call; nothing of the key is shown."""
    shown, stored, ran = await run_cut(CUT_REPLY[:cut], CUT_BLOCK)
    for gram in six_grams(CUT_KEY):
        assert gram not in shown and gram not in stored, (cut, gram)
    assert "<tool_call>" not in shown and '"name"' not in shown   # (a bare half-written `<tool_call` word may stay: it holds no key)


def test_a_filter_cut_inside_a_block_keeps_the_block_for_the_next_step():
    from assistant.agent.textcalls import TextCallFilter
    f = TextCallFilter()
    shown = f.feed("Sure. " + CUT_BLOCK[:30])
    assert f.carries() and shown == "Sure. "
    assert f.feed(CUT_BLOCK[30:]) == ""
    parts = f.finish_parts()
    assert len(f.blocks) == 1 and f.blocks[0] == CUT_BLOCK and "".join(parts) == ""


def test_a_filter_with_every_block_closed_does_not_carry():
    from assistant.agent.textcalls import TextCallFilter
    f = TextCallFilter()
    f.feed("A " + CUT_BLOCK + " B")
    assert not f.carries()
    g = TextCallFilter()
    g.feed("A " + CUT_BLOCK + " B <tool_c")
    assert g.carries()


async def test_a_reply_cut_right_after_a_whole_call_does_not_run_it_and_shows_no_key():
    """The cut step ends exactly after the closing tag: the output limit may have cut the call, so it is never run (cut calls rule)."""
    shown, stored, ran = await run_cut(CUT_REPLY, "")
    for gram in six_grams(CUT_KEY):
        assert gram not in shown and gram not in stored
    assert ran == [] and "<tool_call" not in shown
