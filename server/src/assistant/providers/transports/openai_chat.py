"""OpenAI-compatible /chat/completions (OpenRouter, DeepSeek, Ollama, vLLM, Gemini-compat, ...)."""

from __future__ import annotations

from collections.abc import AsyncIterator

import httpx

from ..types import CUT_SHORT, ChatRequest, Done, Event, ProviderError, Reasoning, TextDelta, Thinking, ToolCall, Usage
from ._sse import parse_json, raise_for_status, sse_events

_FINISH = {"stop": "stop", "tool_calls": "tool_calls", "length": "length"}


def reasoning_tokens(usage: dict) -> int:
    """Output tokens spent on reasoning: `completion_tokens_details.reasoning_tokens` (OpenAI and most compatible servers) or a
    top-level `reasoning_tokens` (some servers); 0 when not reported."""
    details = usage.get("completion_tokens_details") or {}
    n = (details.get("reasoning_tokens") if isinstance(details, dict) else None) or usage.get("reasoning_tokens") or 0
    try:
        return max(0, int(n))
    except (TypeError, ValueError):
        return 0


async def stream(
    client: httpx.AsyncClient, base_url: str, headers: dict[str, str], req: ChatRequest
) -> AsyncIterator[Event]:
    body: dict = {
        "model": req.model,
        "messages": req.messages,
        "stream": True,
        "stream_options": {"include_usage": True},
    }
    if req.tools:
        body["tools"] = req.tools
    if req.max_tokens is not None:
        body["max_tokens"] = req.max_tokens
    if req.temperature is not None:
        body["temperature"] = req.temperature
    body.update(req.extra)

    calls: dict[int, dict[str, str]] = {}
    finish = "stop"
    ended = said = False   # the wire's own end (`[DONE]` or a finish reason); text arrived
    thinking = False
    why: list[str] = []   # the reasoning text of the run in progress
    async with client.stream("POST", f"{base_url}/chat/completions", json=body, headers=headers) as r:
        await raise_for_status(r)
        async for _, data in sse_events(r):
            if data.strip() == "[DONE]":
                ended = True
                break
            chunk = parse_json(data)
            if not chunk:
                continue
            if usage := chunk.get("usage"):
                cached = (usage.get("prompt_tokens_details") or {}).get("cached_tokens") or 0   # implicit caching, where reported
                yield Usage(usage.get("prompt_tokens", 0), usage.get("completion_tokens", 0), cached,
                            reasoning_tokens=reasoning_tokens(usage))
            for choice in chunk.get("choices") or []:
                delta = choice.get("delta") or {}
                # reasoning (DeepSeek, EXAONE, vLLM `reasoning_content`; OpenRouter `reasoning`) is a status signal only: its text is
                # never passed on, so it can never end up in the answer
                if (said := delta.get("reasoning_content") or delta.get("reasoning")) and not thinking:
                    thinking = True
                    yield Thinking()
                if said and isinstance(said, str):
                    why.append(said)   # the run's reasoning text: a private record, yielded whole when the run ends
                if (text := delta.get("content")) and isinstance(text, str):
                    thinking = False
                    if why:
                        yield Reasoning("".join(why))
                        why.clear()
                    said = True
                    yield TextDelta(text)
                for tc in delta.get("tool_calls") or []:
                    if why:
                        yield Reasoning("".join(why))
                        why.clear()
                    slot = calls.setdefault(tc.get("index", 0), {"id": "", "name": "", "arguments": ""})
                    if tc.get("id"):
                        slot["id"] = tc["id"]
                    fn = tc.get("function") or {}
                    if fn.get("name"):
                        slot["name"] += fn["name"]
                    if fn.get("arguments"):
                        slot["arguments"] += fn["arguments"]
                if choice.get("finish_reason"):
                    finish = _FINISH.get(choice["finish_reason"], "other")
                    ended = True

    if not ended:   # the body ended without the provider's last word: nothing arrived = a failed request, else a cut reply
        if not said and not calls:
            raise ProviderError("provider stream ended before anything arrived")
        finish = "dropped"
    if why:
        yield Reasoning("".join(why))
    for index in sorted(calls):
        c = calls[index]
        # a reply that stopped at the output limit was cut in the last call it was writing
        yield ToolCall(c["id"] or f"call_{index}", c["name"], c["arguments"] or "{}", finish in CUT_SHORT and index == max(calls))
    if calls and finish == "stop":
        finish = "tool_calls"
    yield Done(finish)  # type: ignore[arg-type]
