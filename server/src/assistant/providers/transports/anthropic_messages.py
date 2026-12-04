"""Anthropic Messages API (Anthropic, MiniMax, other Anthropic-compatible gateways).

Prompt caching: up to four `cache_control` breakpoints (the API's limit), each on content later requests repeat unchanged. The cache
prefix runs tools → system → messages, so: after the stable leading tools (the core set, `ChatRequest.stable_tools`; only when more
tools follow), at the end of the leading system text (this covers every tool before it as well), on the message before the last (the
history up to this turn: the next turn starts with the same messages) and on the last block (the next step of this turn). System messages that come later in the conversation (an app note in the middle of a turn) are sent as marked user text,
not merged into the system prompt, so they never change the cached start."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from typing import Any

import httpx

from ..types import CUT_SHORT, ChatRequest, Done, Event, Message, ProviderError, Reasoning, TextDelta, Thinking, ToolCall, ToolSpec, Usage
from ..vision import anthropic_blocks
from ._sse import parse_json, raise_for_status, sse_events

_STOP = {"end_turn": "stop", "stop_sequence": "stop", "tool_use": "tool_calls", "max_tokens": "length"}
CACHE = {"type": "ephemeral"}
LATE_SYSTEM = "[Not from the user: a note from the app.]\n"
# A model without assistant prefill (claude-fable-5-2) answers HTTP 400 to a conversation that ends with an assistant message. No request here
# prefills on purpose, so a conversation that would end that way is closed with this user note (only the tail changes: the cached prefix stays).
GO_ON_NOTE = "[Not from the user: go on.]"


def convert_messages(messages: list[Message]) -> tuple[str | None, list[dict[str, Any]]]:
    """OpenAI-shaped messages -> (system, anthropic messages)."""
    system_parts: list[str] = []
    out: list[dict[str, Any]] = []

    def push(role: str, blocks: list[dict[str, Any]]) -> None:
        # Anthropic wants strictly alternating roles; merge consecutive same-role turns.
        if out and out[-1]["role"] == role:
            out[-1]["content"].extend(blocks)
        else:
            out.append({"role": role, "content": blocks})

    for m in messages:
        role, content = m["role"], m.get("content")
        if role == "system" and not out:   # the leading system text: the system prompt
            if content:
                system_parts.append(content if isinstance(content, str) else json.dumps(content))
        elif role == "system":            # later in the conversation: marked text of the user turn, so the system prompt stays as it was
            if content:
                push("user", [{"type": "text", "text": LATE_SYSTEM + (content if isinstance(content, str) else json.dumps(content))}])
        elif role == "user":
            push("user", [{"type": "text", "text": content}] if isinstance(content, str) else anthropic_blocks(list(content or [])))
        elif role == "assistant":
            blocks: list[dict[str, Any]] = []
            if content:
                blocks.append({"type": "text", "text": content})
            for tc in m.get("tool_calls") or []:
                fn = tc["function"]
                try:
                    args = json.loads(fn.get("arguments") or "{}")
                except json.JSONDecodeError:
                    args = {}
                blocks.append({"type": "tool_use", "id": tc["id"], "name": fn["name"], "input": args})
            if blocks:
                push("assistant", blocks)
        elif role == "tool":
            push("user", [{"type": "tool_result", "tool_use_id": m["tool_call_id"], "content": str(content or "")}])
    if out and out[-1]["role"] == "assistant":
        push("user", [{"type": "text", "text": GO_ON_NOTE}])
    return ("\n\n".join(system_parts) or None), out


def convert_tools(tools: list[ToolSpec]) -> list[dict[str, Any]]:
    return [
        {
            "name": t["function"]["name"],
            "description": t["function"].get("description", ""),
            "input_schema": t["function"].get("parameters") or {"type": "object", "properties": {}},
        }
        for t in tools
    ]


def build_body(req: ChatRequest) -> dict[str, Any]:
    """The request body, with the cache breakpoints (see the module text)."""
    system, messages = convert_messages(req.messages)
    body: dict[str, Any] = {   # max_tokens: set by output_cap (the model's limit bounded by the room); none is sent as none (no default here)
        "model": req.model,
        "messages": messages,
        "stream": True,
    }
    if req.max_tokens is not None:
        body["max_tokens"] = req.max_tokens
    if system:
        body["system"] = [{"type": "text", "text": system, "cache_control": dict(CACHE)}]
    if req.tools:
        tools = convert_tools(req.tools)
        if 0 < req.stable_tools < len(tools):
            tools[req.stable_tools - 1]["cache_control"] = dict(CACHE)
        if not system:   # nothing after the tools to mark: the tools' own end
            tools[-1]["cache_control"] = dict(CACHE)
        body["tools"] = tools
    for m in messages[-2:]:
        last = m["content"][-1] if m["content"] else None
        if isinstance(last, dict) and last.get("type") in ("text", "image", "tool_use", "tool_result", "document"):
            last["cache_control"] = dict(CACHE)
    return body


async def stream(
    client: httpx.AsyncClient, base_url: str, headers: dict[str, str], req: ChatRequest
) -> AsyncIterator[Event]:
    body = build_body(req)
    if req.temperature is not None:
        body["temperature"] = req.temperature
    body.update(req.extra)

    blocks: dict[int, dict[str, str]] = {}
    last_index = -1   # the highest content block that started: a cut falls in it
    closed: set[int] = set()
    in_tokens = out_tokens = cache_read = cache_write = 0
    finish = "stop"
    ended = said = False   # the wire's own end (a stop reason or message_stop); text arrived
    thinking = False
    reasoning: dict[int, str] = {}   # content block index -> the text of a thinking block so far (a private record; yielded whole at its end)
    async with client.stream("POST", f"{base_url}/v1/messages", json=body, headers=headers) as r:
        await raise_for_status(r)
        async for name, data in sse_events(r):
            ev = parse_json(data)
            if not ev:
                continue
            kind = name or ev.get("type")
            if kind == "message_start":
                u = ev.get("message", {}).get("usage") or {}
                cache_read, cache_write = u.get("cache_read_input_tokens") or 0, u.get("cache_creation_input_tokens") or 0
                in_tokens = (u.get("input_tokens") or 0) + cache_read + cache_write   # the whole prompt; the cached share apart
            elif kind == "content_block_stop":
                closed.add(ev.get("index", -1))
                if ev.get("index") in reasoning:
                    yield Reasoning(reasoning.pop(ev["index"]))
            elif kind == "content_block_start":
                last_index = max(last_index, ev.get("index", -1))
                cb = ev.get("content_block") or {}
                if cb.get("type") == "tool_use":
                    blocks[ev["index"]] = {"id": cb["id"], "name": cb["name"], "arguments": ""}
                elif cb.get("type") in ("thinking", "redacted_thinking") and not thinking:
                    thinking = True
                    yield Thinking()
                if cb.get("type") == "thinking":
                    reasoning[ev.get("index", -1)] = ""
            elif kind == "content_block_delta":
                d = ev.get("delta") or {}
                if d.get("type") == "thinking_delta" and not thinking:
                    thinking = True
                    yield Thinking()
                if d.get("type") == "thinking_delta" and ev.get("index") in reasoning:
                    reasoning[ev["index"]] += d.get("thinking") or ""
                if d.get("type") == "text_delta" and d.get("text"):
                    thinking = False
                    said = True
                    yield TextDelta(d["text"])
                elif d.get("type") == "input_json_delta" and ev.get("index") in blocks:
                    blocks[ev["index"]]["arguments"] += d.get("partial_json", "")
            elif kind == "message_delta":
                if sr := (ev.get("delta") or {}).get("stop_reason"):
                    finish = _STOP.get(sr, "other")
                    ended = True
                out_tokens = (ev.get("usage") or {}).get("output_tokens", out_tokens)
            elif kind == "message_stop":
                ended = True
            elif kind == "error":
                raise ProviderError(f"provider stream error: {(ev.get('error') or {}).get('message', 'unknown')}",
                                    code=str((ev.get("error") or {}).get("type") or ""))

    if not ended:   # the body ended without the provider's last word: nothing arrived = a failed request, else a cut reply
        if not said and not blocks:
            raise ProviderError("provider stream ended before anything arrived")
        finish = "dropped"
    for index in sorted(blocks):
        b = blocks[index]
        # a reply that stopped at the output limit: the tool block that was still open (the last one that started, or one that never
        # ended) was cut in the middle of its arguments
        cut = finish in CUT_SHORT and (index == last_index or index not in closed)
        yield ToolCall(b["id"], b["name"], b["arguments"] or "{}", cut)
    yield Usage(in_tokens, out_tokens, cache_read, cache_write)
    yield Done(finish)  # type: ignore[arg-type]
