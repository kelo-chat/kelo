"""The output cap of a request that sends no max_tokens, on the anthropic wire (p-chat-output-cap-loop, Part A, revision 2).

Rules: min(the model's own output limit (listing, else table), the window minus the input estimate); a room below the compaction's
NEXT_TURN_MARGIN takes the existing context-full path; a model with no listing and no table row sends the room left, with a log line
(owner decision Q-C1, 2026-11-29). Nothing is learned from a 400 and nothing is stored; the only resend is in client.py (refused_max). Every test goes through the real path
(stream_chat -> output_cap -> the transport) with an httpx MockTransport; no model is called.
"""

import json
import logging
import re
from pathlib import Path

import httpx
import pytest

from assistant import windows
from assistant.compaction import MESSAGE_OVERHEAD, NEXT_TURN_MARGIN, request_tokens
from assistant.model_json import ModelJson
from assistant.providers import ProviderError, TextDelta
from assistant.providers import client as provider_client
from assistant.providers.client import output_cap, stream_chat
from assistant.providers.registry import get_provider
from assistant.providers.types import ChatRequest

USER = [{"role": "user", "content": "hi"}]
SRC = Path(__file__).resolve().parents[1] / "src" / "assistant"


def client_for(handler):
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


async def collect(provider, req, **kw):
    return [e async for e in stream_chat(provider, req, **kw)]


def anth_ok(text="ok"):
    events = [
        {"type": "message_start", "message": {"usage": {"input_tokens": 5}}},
        {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": text}},
        {"type": "content_block_stop", "index": 0},
        {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 3}},
        {"type": "message_stop"},
    ]
    body = b"".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n".encode() for e in events)
    return httpx.Response(200, content=body, headers={"content-type": "text/event-stream"})


def anth_400(message):
    return httpx.Response(400, json={"type": "error", "error": {"type": "invalid_request_error", "message": message}})


def sized(tokens):
    """A one-message request whose compaction estimate is `tokens` (content sized at 3 bytes a token)."""
    content = "x" * (3 * (tokens - MESSAGE_OVERHEAD))
    msgs = [{"role": "user", "content": content}]
    assert abs(request_tokens(msgs) - tokens) <= 1
    return msgs


async def test_chat_turn_on_anthropic_asks_for_the_models_own_output_limit():
    seen = []

    def handler(request):
        seen.append(json.loads(request.content))
        return anth_ok()

    events = await collect("anthropic", ChatRequest(model="claude-fable-5-2", messages=USER), api_key="k", client=client_for(handler))
    assert "".join(e.text for e in events if isinstance(e, TextDelta)) == "ok"
    assert seen[0]["max_tokens"] == 128000


async def test_the_providers_own_listing_of_the_output_limit_wins_over_the_table(monkeypatch):
    monkeypatch.setitem(windows._provider, "anthropic", {"claude-fable-5-2": (1000000, 64000)})
    seen = []

    def handler(request):
        seen.append(json.loads(request.content))
        return anth_ok()

    await collect("anthropic", ChatRequest(model="claude-fable-5-2", messages=USER), api_key="k", client=client_for(handler))
    assert seen[0]["max_tokens"] == 64000


async def test_model_json_requests_without_a_cap_get_the_models_limit_on_anthropic():
    seen = []

    def handler(request):
        seen.append(json.loads(request.content))
        return anth_ok('{"a": 1}')

    async def stream_fn(provider, req, **kw):
        async for ev in stream_chat(provider, req, api_key="k", client=client_for(handler)):
            yield ev

    asker = ModelJson(stream_fn, model=lambda: ("anthropic", "claude-fable-5-2"))
    assert await asker.ask("system", "user") == {"a": 1}
    assert seen[0]["max_tokens"] == 128000


@pytest.mark.parametrize("tokens", [100_000, 136_000, 150_000, 199_000])
async def test_sent_value_is_min_of_the_limit_and_the_room_left(monkeypatch, tokens):
    """The review's table on a 200k window with 64000 output: the room left bounds the cap."""
    monkeypatch.setitem(windows._provider, "anthropic", {"zz-room-1": (200000, 64000)})
    messages = sized(tokens)
    room = 200000 - request_tokens(messages)
    seen = []

    def handler(request):
        seen.append(json.loads(request.content)["max_tokens"])
        return anth_ok()

    await collect("anthropic", ChatRequest(model="zz-room-1", messages=messages), api_key="k", client=client_for(handler))
    assert seen == [min(64000, room)]
    assert seen[0] + request_tokens(messages) <= 200000


async def test_a_room_below_the_next_turn_margin_takes_the_context_full_path_without_a_request(monkeypatch):
    """250k estimated input on a 200k window, and 199.5k (room below NEXT_TURN_MARGIN): no tiny cap, no request; the same
    context_length_exceeded 400 the provider gives for size, which the loop already handles (compaction)."""
    monkeypatch.setitem(windows._provider, "anthropic", {"zz-room-2": (200000, 64000)})
    seen = []

    def handler(request):
        seen.append(1)
        return anth_ok()

    for tokens in (250_000, 200_000 - NEXT_TURN_MARGIN + 1):
        with pytest.raises(ProviderError) as e:
            await collect("anthropic", ChatRequest(model="zz-room-2", messages=sized(tokens)), api_key="k", client=client_for(handler))
        assert e.value.status == 400 and e.value.code == "context_length_exceeded"
    assert seen == []


async def test_a_room_at_the_margin_still_sends_a_cap():
    monkeypatch_free = 200_000 - NEXT_TURN_MARGIN
    windows._provider["anthropic"] = {"zz-room-3": (200000, 64000)}
    try:
        req = output_cap(get_provider("anthropic"), ChatRequest(model="zz-room-3", messages=sized(monkeypatch_free)))
        assert req.max_tokens == NEXT_TURN_MARGIN
    finally:
        windows._provider.pop("anthropic", None)


async def test_unknown_model_sends_the_room_and_says_so(caplog):
    """No listing and no table row: the room left is sent (owner decision Q-C1, 2026-11-29), with one log line naming the model."""
    seen = []

    def handler(request):
        seen.append(json.loads(request.content)["max_tokens"])
        return anth_ok()

    with caplog.at_level(logging.INFO, logger="assistant.providers.client"):
        await collect("anthropic", ChatRequest(model="zz-unknown-cap-1", messages=USER), api_key="k", client=client_for(handler))
    assert seen == [output_cap(get_provider("anthropic"), ChatRequest(model="zz-unknown-cap-1", messages=USER)).max_tokens]
    assert seen[0] > 4096
    assert any("zz-unknown-cap-1" in r.getMessage() for r in caplog.records)


def test_minimax_m3_has_a_table_row_with_the_vendor_context_and_no_invented_output():
    """MiniMax's own docs (platform.minimax.io, the models intro and the Anthropic API page) give 1,000,000 context for MiniMax-M3 and
    MiniMax-M3.1-Flash and no maximum output for any model: the row carries the context, the output stays unknown (the room is sent, logged)."""
    assert windows.table_window("MiniMax-M3") == (1000000, None)
    assert windows.table_window("MiniMax-M3.1-Flash") == (1000000, None)
    assert windows.table_window("minimax-m2") is None   # no vendor number on the official pages: no row


async def test_minimax_model_with_no_known_output_sends_the_room_with_a_log_line(caplog):
    seen = []

    def handler(request):
        seen.append(json.loads(request.content)["max_tokens"])
        return anth_ok()

    with caplog.at_level(logging.INFO, logger="assistant.providers.client"):
        await collect("minimax", ChatRequest(model="MiniMax-M3", messages=USER), api_key="k", client=client_for(handler))
    assert seen == [output_cap(get_provider("minimax"), ChatRequest(model="MiniMax-M3", messages=USER)).max_tokens]
    assert any("MiniMax-M3" in r.getMessage() for r in caplog.records)


async def test_no_400_is_retried_on_any_wire_request():
    """Removed (revision 2): a 400 is raised at once. The body is not parsed for a cap, nothing is learned, nothing is retried."""
    for model, provider, body in [
        ("claude-fable-5-2", "anthropic", "max_tokens: 128000 > 64000, which is the maximum allowed for this model"),
        ("zz-unknown-cap-2", "minimax", "max_tokens must be less than or equal to 8192"),
        ("zz-unknown-cap-3", "anthropic", "messages: at least one message is required"),
    ]:
        seen = []

        def handler(request, body=body):
            seen.append(json.loads(request.content)["max_tokens"])
            return anth_400(body)

        with pytest.raises(ProviderError) as e:
            await collect(provider, ChatRequest(model=model, messages=USER), api_key="k", client=client_for(handler))
        assert e.value.status == 400 and len(seen) == 1


def test_nothing_is_learned_or_stored_for_a_cap():
    """Removed (revision 2): no OutputMemory, no learned output, no retry parser and no output-limit store anywhere in the server."""
    text = "".join(p.read_text(encoding="utf-8") for p in SRC.rglob("*.py"))
    for name in ("OutputMemory", "learned_output", "set_output_store", "remember_output", "output_refusal", "named_output"):
        assert not re.search(rf"\b{name}\b", text), name
    assert not hasattr(windows, "OutputMemory") and not hasattr(windows, "learned_output")
    assert not hasattr(provider_client, "Limits")


async def test_openai_style_provider_without_a_default_cap_still_sends_none():
    prov = get_provider("openai")
    assert prov.transport == "chat_completions" and not prov.default_max_tokens
    assert output_cap(prov, ChatRequest(model="gpt-x", messages=USER)).max_tokens is None
    seen = []

    def handler(request):
        seen.append(json.loads(request.content))
        return httpx.Response(200, content=b'data: {"choices":[{"delta":{"content":"ok"},"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n',
                              headers={"content-type": "text/event-stream"})

    await collect("openai", ChatRequest(model="gpt-x", messages=USER), api_key="k", client=client_for(handler))
    assert seen[0].get("max_tokens") is None
