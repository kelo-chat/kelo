"""No output cap Kelo made up (p-caps-provider-output; owner decision item 36, 2026-11-29, Q-C1..Q-C3).

Q-C1: a model with no known output limit sends the room left; one narrow resend is allowed when the provider's own output-limit
refusal names exactly the value sent and the maximum; nothing is learned or stored. Q-C2: no fixed default cap for NVIDIA, OpenRouter
or Qwen; OpenRouter (which holds credit for max_tokens) gets min(own, room); a 402 that names what the balance can pay is tried once
at exactly that number. Q-C3: a reply cut by the output limit goes on while each continuation adds text; the owner is told once when
the last one is still cut. S29: the judging, import and probe requests carry no fixed max_tokens.

Every test goes through the real path (stream_chat -> output_cap -> transport) with an httpx MockTransport; no model is called.
"""

import asyncio
import json
import logging
import re
from pathlib import Path

import httpx
import pytest

from assistant import windows
from assistant.compaction import MESSAGE_OVERHEAD, NEXT_TURN_MARGIN, request_tokens
from assistant.providers import ProviderError, TextDelta
from assistant.providers import client as provider_client
from assistant.providers.client import affordable, output_cap, stream_chat
from assistant.providers.registry import get_provider
from assistant.providers.types import ChatRequest

USER = [{"role": "user", "content": "hi"}]
SRC = Path(__file__).resolve().parents[1] / "src" / "assistant"
PROVIDERS_JSON = SRC / "providers" / "providers.json"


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


def oa_ok(text="ok"):
    body = (f'data: {json.dumps({"choices": [{"delta": {"content": text}, "finish_reason": "stop"}]})}\n\ndata: [DONE]\n\n').encode()
    return httpx.Response(200, content=body, headers={"content-type": "text/event-stream"})


def sized(tokens):
    """A one-message request whose compaction estimate is `tokens` (content sized at 3 bytes a token)."""
    content = "x" * (3 * (tokens - MESSAGE_OVERHEAD))
    msgs = [{"role": "user", "content": content}]
    assert abs(request_tokens(msgs) - tokens) <= 1
    return msgs


# ---------- Q-C1: unknown model -> the room; one narrow resend ----------

async def test_unknown_model_sends_the_room_not_4096():
    seen = []

    def handler(request):
        seen.append(json.loads(request.content)["max_tokens"])
        return anth_ok()

    await collect("anthropic", ChatRequest(model="zz-unknown-cap-1", messages=USER), api_key="k", client=client_for(handler))
    room = output_cap(get_provider("anthropic"), ChatRequest(model="zz-unknown-cap-1", messages=USER)).max_tokens
    assert seen == [room] and room > 4096 and room > NEXT_TURN_MARGIN


async def test_unknown_model_room_is_bounded_by_the_window_left():
    msgs = sized(150000)
    req = output_cap(get_provider("anthropic"), ChatRequest(model="zz-unknown-cap-2", messages=msgs), window_of=lambda p, m: 200000)
    assert req.max_tokens == 200000 - request_tokens(msgs)


def test_a_known_model_keeps_its_own_limit():
    req = output_cap(get_provider("anthropic"), ChatRequest(model="claude-fable-5-2", messages=USER))
    assert req.max_tokens == 128000


def test_the_refusal_resend_is_only_for_a_room_cap(monkeypatch):
    """A known limit is never resent: a refusal of it is the error as before."""
    seen = []

    def handler(request):
        seen.append(json.loads(request.content)["max_tokens"])
        return anth_400("max_tokens: 200000 > 128000, which is the maximum allowed for this model")

    async def go():
        with pytest.raises(ProviderError) as e:
            await collect("anthropic", ChatRequest(model="claude-fable-5-2", messages=USER), api_key="k", client=client_for(handler))
        return e.value

    err = asyncio.run(go())
    assert err.status == 400 and seen == [128000]


async def test_refusal_with_the_stated_maximum_is_resent_once_with_it_and_nothing_is_stored():
    seen = []
    room_holder = {}

    def handler(request):
        body = json.loads(request.content)
        seen.append(body["max_tokens"])
        if len(seen) == 1:
            room_holder["room"] = body["max_tokens"]
            return anth_400(f"max_tokens: {body['max_tokens']} > 65536, which is the maximum allowed for this model")
        return anth_ok()

    await collect("anthropic", ChatRequest(model="zz-unknown-cap-3", messages=USER), api_key="k", client=client_for(handler))
    assert len(seen) == 2 and seen[1] == 65536 and seen[0] == room_holder["room"]

    seen.clear()
    await collect("anthropic", ChatRequest(model="zz-unknown-cap-3", messages=USER), api_key="k", client=client_for(
        lambda r: (seen.append(json.loads(r.content)["max_tokens"]), anth_ok())[1]))
    assert seen == [room_holder["room"]]   # the next request starts again at the room


async def test_refusal_naming_several_numbers_is_not_resent_and_is_told():
    seen = []

    def handler(request):
        seen.append(json.loads(request.content)["max_tokens"])
        return anth_400("max_tokens: 200000 > 65536 (see 5, 7000, 3000, 9999), which is the maximum allowed for this model")

    with pytest.raises(ProviderError) as e:
        await collect("anthropic", ChatRequest(model="zz-unknown-cap-4", messages=USER), api_key="k", client=client_for(handler))
    assert e.value.status == 400 and len(seen) == 1


async def test_context_limit_body_is_not_an_output_refusal_and_takes_no_resend():
    seen = []

    def handler(request):
        seen.append(json.loads(request.content)["max_tokens"])
        return anth_400("prompt is too long: 30000 + 64000 > 94000")

    with pytest.raises(ProviderError):
        await collect("anthropic", ChatRequest(model="zz-unknown-cap-5", messages=USER), api_key="k", client=client_for(handler))
    assert len(seen) == 1


async def test_unrelated_400_that_mentions_output_is_raised_without_a_resend():
    seen = []

    def handler(request):
        seen.append(json.loads(request.content)["max_tokens"])
        return anth_400("output_format must be one of text, json; got 300 for output")

    with pytest.raises(ProviderError):
        await collect("anthropic", ChatRequest(model="zz-unknown-cap-6", messages=USER), api_key="k", client=client_for(handler))
    assert len(seen) == 1


async def test_a_second_refusal_after_the_resend_is_told_not_retried():
    seen = []

    def handler(request):
        seen.append(json.loads(request.content)["max_tokens"])
        if len(seen) == 1:
            return anth_400(f"max_tokens: {seen[0]} > 65536, which is the maximum allowed for this model")
        return anth_400("max_tokens: 65536 > 32768, which is the maximum allowed for this model")

    with pytest.raises(ProviderError) as e:
        await collect("anthropic", ChatRequest(model="zz-unknown-cap-7", messages=USER), api_key="k", client=client_for(handler))
    assert e.value.status == 400 and len(seen) == 2


async def test_unknown_model_log_line_names_the_model(caplog):
    with caplog.at_level(logging.INFO, logger="assistant.providers.client"):
        output_cap(get_provider("anthropic"), ChatRequest(model="zz-unknown-cap-8", messages=USER))
    assert any("zz-unknown-cap-8" in r.getMessage() for r in caplog.records)


# ---------- Q-C2: no fixed default for NVIDIA, OpenRouter, Qwen ----------

def test_providers_json_has_no_fixed_default_cap():
    rows = json.loads(PROVIDERS_JSON.read_text(encoding="utf-8"))
    fixed = [r["name"] for r in rows if r.get("default_max_tokens") is not None]
    assert fixed == [], fixed


async def test_nvidia_and_qwen_send_no_cap_when_none_is_asked():
    for name, model in [("nvidia", "some/model"), ("qwen-oauth", "qwen-x")]:
        req = output_cap(get_provider(name), ChatRequest(model=model, messages=USER))
        assert req.max_tokens is None, name


async def test_openrouter_sends_the_lower_of_its_limit_and_the_room():
    windows.remember_provider_windows("openrouter", {"small/model": (32000, 4096)})
    try:
        seen = []
        await collect("openrouter", ChatRequest(model="small/model", messages=USER), api_key="k",
                      client=client_for(lambda r: (seen.append(json.loads(r.content).get("max_tokens")), oa_ok())[1]))
        assert seen == [4096]
        windows.remember_provider_windows("openrouter", {"big/model": (1000000, 131072)})
        seen.clear()
        await collect("openrouter", ChatRequest(model="big/model", messages=sized(100)), api_key="k",
                      client=client_for(lambda r: (seen.append(json.loads(r.content).get("max_tokens")), oa_ok())[1]))
        assert seen == [131072]
    finally:
        windows._provider.pop("openrouter", None)


async def test_openrouter_402_naming_what_it_can_afford_is_tried_once_at_exactly_that():
    seen = []

    def handler(request):
        seen.append(json.loads(request.content).get("max_tokens"))
        if len(seen) == 1:
            return httpx.Response(402, json={"error": {"message": "This request requires more credits, or fewer max_tokens. "
                                                       "You requested up to 16384 tokens, but can only afford 9882."}})
        return oa_ok()

    await collect("openrouter", ChatRequest(model="zz-or-1", messages=USER), api_key="k", client=client_for(handler))
    assert seen[1] == 9882 and len(seen) == 2


def test_affordable_is_the_providers_number_and_zero_is_the_balance():
    assert affordable("can only afford 9882") == 9882
    assert affordable("can only afford 500") == 500
    assert affordable("can only afford 0") is None
    assert affordable("nothing") is None


async def test_openrouter_402_with_zero_affordable_is_not_retried():
    calls = []

    def handler(request):
        calls.append(1)
        return httpx.Response(402, json={"error": {"message": "requires more credits, or fewer max_tokens. can only afford 0."}})

    with pytest.raises(ProviderError) as e:
        await collect("openrouter", ChatRequest(model="zz-or-2", messages=USER), api_key="k", client=client_for(handler))
    assert e.value.status == 402 and len(calls) == 1


# ---------- S29: no fixed max_tokens in judging, import and probe requests ----------

def test_forget_import_and_probe_requests_carry_no_fixed_cap():
    from assistant import forget
    assert not hasattr(forget, "JUDGE_TOKENS") and not hasattr(forget.Forget, "_ask_long")
    src_import = (SRC / "data_import.py").read_text(encoding="utf-8")
    src_resume = (SRC / "turn_resume.py").read_text(encoding="utf-8")
    assert "max_tokens=4000" not in src_import
    assert "max_tokens=16" not in src_resume


def test_forget_judging_sends_no_fixed_cap():
    text = (SRC / "forget.py").read_text(encoding="utf-8")
    judge = text.split("async def _judge")[1].split("\n    async def ", 1)[0]
    assert "max_tokens" not in judge and "self.ask(" in judge


# ---------- pins: the removed numbers and names ----------

REQ_ID_BODY = ('{"type":"error","error":{"type":"invalid_request_error","message":"max_tokens: %d > %d, which is the maximum allowed '
               'for this model claude-3-5-sonnet-20241022 (version 20241022)"},"request_id":"req_011CUabc1234567890"}')


async def test_realistic_body_with_request_id_and_model_digits_is_resent_once_at_the_stated_maximum():
    seen = []

    def handler(request):
        seen.append(json.loads(request.content)["max_tokens"])
        if len(seen) == 1:
            return anth_400(REQ_ID_BODY % (seen[0], 65536))
        return anth_ok()

    await collect("anthropic", ChatRequest(model="zz-real-body-1", messages=USER), api_key="k", client=client_for(handler))
    assert len(seen) == 2 and seen[1] == 65536


async def test_realistic_openrouter_body_for_an_unknown_model_gets_the_same_one_resend():
    seen = []

    def handler(request):
        seen.append(json.loads(request.content).get("max_tokens"))
        if len(seen) == 1:
            return httpx.Response(400, json={"error": {"message": "max_tokens: %d > 32768 for model vendor/zz-9b-2026" % seen[0]}})
        return oa_ok()

    await collect("openrouter", ChatRequest(model="vendor/zz-9b-2026", messages=USER), api_key="k", client=client_for(handler))
    assert len(seen) == 2 and seen[1] == 32768


async def test_two_occurrences_are_told_as_a_refused_length_and_not_resent():
    seen = []

    def handler(request):
        seen.append(json.loads(request.content)["max_tokens"])
        return anth_400("max_tokens: 200000 > 65536 and max_tokens: 200000 > 32768, which is the maximum allowed")

    with pytest.raises(provider_client.OutputLimitRefused) as e:
        await collect("anthropic", ChatRequest(model="zz-real-body-2", messages=USER), api_key="k", client=client_for(handler))
    assert e.value.status == 400 and e.value.code == provider_client.OUTPUT_LIMIT_CODE and len(seen) == 1


async def test_a_refused_length_is_never_a_context_overflow_even_near_the_window():
    from assistant.compaction import is_context_error

    def handler(request):
        return anth_400(REQ_ID_BODY % (200000, 65536))

    with pytest.raises(provider_client.OutputLimitRefused) as e:
        await collect("anthropic", ChatRequest(model="zz-real-body-3", messages=sized(190000)), api_key="k", client=client_for(handler),
                      window_of=lambda p, m: 200000)
    assert not is_context_error(e.value, 190000, 200000)


def test_the_owner_sees_plain_words_for_a_refused_length_not_the_raw_body():
    from assistant.server import chat_error_text
    from assistant.i18n import t
    text = chat_error_text(provider_client.OutputLimitRefused("max_tokens: 200000 > 65536"))
    assert text == t("The AI model refused the reply length this request asked for, so the reply could not be made.") and "max_tokens" not in text and "HTTP" not in text


def test_a_9_882_with_a_thousands_separator_is_not_parsed_as_9():
    assert affordable("can only afford 9,882") is None
    assert affordable("can only afford 9882.") == 9882
    assert affordable("can only afford 9882") == 9882


def test_the_transport_default_of_4096_is_gone():
    from assistant.providers.transports import anthropic_messages
    assert not hasattr(anthropic_messages, "DEFAULT_MAX_TOKENS")


def test_the_agy_prompt_change_is_not_in_this_card():
    from assistant.providers import agy_pool
    from assistant.providers.vendor.antigravity import prompt
    assert not hasattr(prompt, "AGY_INPUT_CLIFF_BYTES")
    assert agy_pool.SESSION_MAX_CHARS == 300_000


def test_every_locale_has_the_new_owner_lines():
    keys = ["The reply reached the AI model's length limit and may be cut off here.",
            "The AI model refused the reply length this request asked for, so the reply could not be made."]
    for f in sorted((SRC / "locales").glob("*.json")):
        data = json.loads(f.read_text(encoding="utf-8"))
        for k in keys:
            assert k in data, (f.name, k)


def test_removed_names_do_not_exist():
    text = "".join(p.read_text(encoding="utf-8") for p in SRC.rglob("*.py"))
    for name in ("ADAPTER_DEFAULT_MAX_TOKENS", "JUDGE_TOKENS", "_ask_long", "MIN_AFFORDABLE", "MAX_CUT_RESUMES"):
        assert not re.search(rf"\b{name}\b", text), name
    assert not hasattr(provider_client, "ADAPTER_DEFAULT_MAX_TOKENS") and not hasattr(provider_client, "MIN_AFFORDABLE")
