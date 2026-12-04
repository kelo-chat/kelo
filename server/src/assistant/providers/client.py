"""One entry point for every provider: stream_chat()."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from collections.abc import AsyncIterator, Callable
from dataclasses import replace
from typing import Any
from urllib.parse import urlsplit

import httpx

from . import cli_agents, cli_remote, oauth, reasoning_ask, refused, vertex_auth
from .registry import KEYLESS_OK, USER_ENDPOINT_PREFIX, Provider, get_provider
from .transports import anthropic_messages, bedrock_converse, openai_chat, responses
from .types import (OUTPUT_LIMIT_CODE, ChatRequest, Event, OutputLimitRefused, ProviderError, ProviderStalled, Reasoning, UnsupportedProvider, Usage,
                    late_notes_as_user)

_TRANSPORTS = {
    "chat_completions": openai_chat.stream,
    "anthropic_messages": anthropic_messages.stream,
    "codex_responses": responses.stream,
    "responses": responses.stream,
}
log = logging.getLogger(__name__)

ANTHROPIC_VERSION = "2023-06-01"
# Gemini's own "the tool call you wrote could not be parsed" (MALFORMED_FUNCTION_CALL), as agy reports it: worth one more ask
MALFORMED_CALL = re.compile(r"improperly formatted function call|MALFORMED_FUNCTION_CALL", re.I)
MALFORMED_RETRIES = 2   # source: owner 2026-11-29 item 36 Q-C11 (kept as the owner's value)
# Gemini out of capacity for a moment ("Our servers are experiencing high traffic right now, please try again in a minute",
# UNAVAILABLE 503 "No capacity available for model"): a job of 123 steps failed on one such answer (2026-11-11). Waited out a few times.
BUSY_CALL = re.compile(r"high traffic|No capacity available|UNAVAILABLE \(code 503\)|try again in a minute", re.I)
BUSY_WAITS = (20.0, 40.0, 60.0)   # source: owner 2026-11-29 item 36 Q-C11 (kept as the owner's value)

# The stall guard: a request is given up when NOTHING arrives from the provider for this long (no answer, no reasoning delta, not
# even an SSE keep-alive comment). Streamed reasoning counts, so a model that thinks for many minutes while it streams is never cut;
# the limit is for the silent case (a server that hangs, or reasons without streaming anything). Five minutes leaves room for a
# reasoning model that sends nothing while it thinks (OpenAI's own Chat Completions does that) and for a local model reading a long
# prompt before its first token. ASSISTANT_PROVIDER_STALL_SECONDS changes it.
STALL_SECONDS = 300.0


def stall_seconds() -> float:
    try:
        v = float(os.environ.get("ASSISTANT_PROVIDER_STALL_SECONDS", "") or STALL_SECONDS)
    except ValueError:
        return STALL_SECONDS
    return v if v > 0 else STALL_SECONDS


def build_headers(provider: Provider, api_key: str | None) -> dict[str, str]:
    headers = {"content-type": "application/json", **provider.default_headers}
    if provider.transport == "anthropic_messages":
        headers["anthropic-version"] = ANTHROPIC_VERSION
        if api_key:
            headers["x-api-key"] = api_key
    elif api_key:
        headers["authorization"] = f"Bearer {api_key}"
    return headers


# The output cap (owner decision item 36, 2026-11-29, Q-C1/Q-C2). A cap is only ever the model's own published output limit (provider
# listing, else model_windows.json), bounded by the room the window leaves after the request's input, or the room itself when no limit
# is known (owner decision 2026-11-29 item 36, limits-decisions.md C1). Which wires get a cap:
#   - the anthropic wire: always (it needs a number);
#   - OpenRouter: it holds credit for the reply's max_tokens (OPEN: its source is not yet cited; card p-caps-provider-output), so it
#     gets min(own limit, room);
#   - any other OpenAI-style wire takes no cap and gets none (the provider's own limit applies), unless the provider sets its own
#     default_max_tokens in the registry (a user-added provider; the built-in providers have none; owner decision 2026-11-29 item 36, C2).
# A 402 that names what the balance can still pay for ("can only afford 9882") is tried once more at exactly that number; a number
# followed by a separator and a digit ("9,882") is not read (OPEN: the wording's source is not yet cited; card p-caps-provider-output).
# "can only afford 0" is the balance that ran out (model_limits.py).
CAP_BILLED_BY_MAX = frozenset({"openrouter"})
_AFFORD = re.compile(r"can only afford (\d+)(?![.,]?\d)", re.I)


# The anthropic wire needs a number. Its cap comes from the model: the provider's listing, else the table (model_windows.json), bounded by
# the room the window leaves after the request's input (the compaction estimate). A room below the compaction's next-turn margin is not
# sent with a tiny cap: it takes the context-full path (a 400 with the provider's context code, which the loop handles by compacting).
ANTHROPIC_WIRE = "anthropic_messages"


def known_output_limit(name: str, model: str) -> int | None:
    """The model's own output limit: the provider's listing, else the table row; None when neither names one."""
    from ..windows import provider_windows, table_window
    listed = provider_windows(name).get(model)
    hit = table_window(model)
    return (listed[1] if listed and listed[1] else None) or (hit[1] if hit and hit[1] else None)


def output_cap(prov: Provider, req: ChatRequest, window_of: Callable[[str, str], int] | None = None) -> ChatRequest:
    if req.max_tokens is not None or (not prov.default_max_tokens and prov.transport != ANTHROPIC_WIRE and prov.name not in CAP_BILLED_BY_MAX):
        return req
    from ..windows import lookup, provider_windows, table_window
    from ..compaction import NEXT_TURN_MARGIN, est_tokens, request_tokens
    if prov.default_max_tokens:
        listed = provider_windows(prov.name).get(req.model) or table_window(req.model)
        own = listed[1] if listed and listed[1] else None
        return replace(req, max_tokens=min(int(prov.default_max_tokens), own) if own else int(prov.default_max_tokens))
    own = known_output_limit(prov.name, req.model)
    if own is None:
        log.info("%s/%s: no output limit known (no listing, no table row): sending the room left", prov.name, req.model)
    window = window_of(prov.name, req.model) if window_of is not None else lookup(prov.name, req.model).context
    carried = request_tokens(req.messages, extra=est_tokens(json.dumps(req.tools)) if req.tools else 0)
    room = window - carried
    if room < NEXT_TURN_MARGIN:
        raise ProviderError(f"{prov.name}: the conversation ({carried} tokens) leaves no room in {req.model}'s window ({window})",
                            status=400, code="context_length_exceeded")
    return replace(req, max_tokens=room if own is None else min(own, room))


# A provider's refusal of a reply length that is too large: the sentence "max_tokens: SENT > MAX" (the field name and the order are the
# provider's own). Exactly one such sentence in the body, with SENT the value we sent and 0 < MAX < SENT: one resend at MAX, for that
# request only, nothing stored. Any other count or a different SENT: no resend (the refusal is told, OutputLimitRefused). Other numbers
# in the body (request ids, model ids) do not matter.
_OUTPUT_OVER = re.compile(r"(?<!\w)max_tokens: (\d+) > (\d+)(?!\d)")


def refused_max(error: str, sent: int | None) -> int | None:
    if sent is None:
        return None
    body = (error or "").split("from provider:", 1)[-1]
    found = _OUTPUT_OVER.findall(body)
    if len(found) != 1:
        return None
    said, most = int(found[0][0]), int(found[0][1])
    return most if said == sent and 0 < most < sent else None


def affordable(error: str) -> int | None:
    """The output a 402 says the balance still covers, as the provider states it; None when it says none (or 0)."""
    m = _AFFORD.search(error or "")
    n = int(m.group(1)) if m else 0
    return n if n > 0 else None


def _without(req: ChatRequest, field: str) -> ChatRequest:
    return replace(req, extra={k: v for k, v in req.extra.items() if k != field})


def _codex_request(req: ChatRequest) -> ChatRequest:
    """chatgpt.com/backend-api/codex: needs instructions + store=false, rejects max_output_tokens/temperature."""
    extra = {"store": False, **req.extra}
    if not any(m.get("role") == "system" and m.get("content") for m in req.messages):
        extra.setdefault("instructions", "You are a helpful assistant.")
    return replace(req, max_tokens=None, temperature=None, extra=extra)


def _oauth_base_url(name: str, override: str | None, default_url: str) -> str:
    """Never send an OAuth bearer token to a host other than the provider's own, unless opted in."""
    if not override:
        return default_url
    host = urlsplit(override).hostname
    if host == urlsplit(default_url).hostname or os.environ.get("ASSISTANT_OAUTH_ALLOW_BASE_URL"):
        return override.rstrip("/")
    raise ProviderError(
        f"{name}: refusing to send OAuth token to {host!r}; set ASSISTANT_OAUTH_ALLOW_BASE_URL=1 to allow a custom base_url"
    )


async def stream_chat(
    provider: Provider | str,
    request: ChatRequest,
    *,
    api_key: str | None = None,
    base_url: str | None = None,
    client: httpx.AsyncClient | None = None,
    env: dict[str, str] | None = None,
    aws_client: Any | None = None,
    region: str | None = None,
    vertex_token_source: Callable[[], tuple[str, str | None]] | None = None,
    window_of: Callable[[str, str], int] | None = None,
) -> AsyncIterator[Event]:
    """Stream normalized events from any supported provider.

    `api_key` / `base_url` override registry + environment values.
    Pass your own `client` to share connection pools (and for tests).
    """
    prov = get_provider(provider) if isinstance(provider, str) else provider
    if reason := prov.unsupported_reason():
        raise UnsupportedProvider(f"{prov.name}: {reason}")
    # system text only at the start, on every wire (types.late_notes_as_user): a note added mid-turn goes as tagged user text
    if (fixed := late_notes_as_user(list(request.messages))) != request.messages:
        request = replace(request, messages=fixed)

    if prov.transport in cli_agents.CLI_TRANSPORTS:
        # The CLI owns auth and the wire. In Docker it runs in a sidecar container (cli_remote).
        if prov.name == cli_agents.AGY:   # agy shows the model only the start of a long system prompt: hand it over in two parts
            request = replace(request, messages=cli_agents.fit_agy_rules(list(request.messages)))
        malformed = busy = 0
        while True:
            source = (cli_remote.stream(prov.name, request) if cli_remote.remote_url(prov.name)
                      else cli_agents.stream(prov.name, request))
            shown = False
            try:
                async for event in source:
                    if not isinstance(event, Usage):
                        shown = True
                    yield event
                return
            except ProviderError as e:
                # Gemini (agy) now and then writes a tool call it cannot parse and gives up with "improperly formatted function
                # call ... Retries remaining". Nothing reached the reply yet: the same call is simply asked again (2026-11-11: a job
                # applying to 471 items failed twice on it). Any other error, or one after output, goes on as before.
                if shown:
                    raise
                if MALFORMED_CALL.search(str(e)) and malformed < MALFORMED_RETRIES:
                    malformed += 1
                    log.info("%s: malformed function call, asking again (%d/%d)", prov.name, malformed, MALFORMED_RETRIES)
                    continue
                if BUSY_CALL.search(str(e)) and busy < len(BUSY_WAITS):
                    wait = BUSY_WAITS[busy]
                    busy += 1
                    log.info("%s: the model is busy, asking again in %.0f s (%d/%d)", prov.name, wait, busy, len(BUSY_WAITS))
                    await asyncio.sleep(wait)
                    continue
                raise

    if prov.transport == "bedrock_converse":
        # boto3 handles credentials and signing; no HTTP client involved.
        async for event in bedrock_converse.stream(request, client=aws_client, region=region):
            yield event
        return

    owned = client is None
    stall = stall_seconds()
    http = client or httpx.AsyncClient(timeout=httpx.Timeout(120.0, connect=15.0, read=stall))
    try:
        if prov.auth_type == "vertex":
            url, key = await vertex_auth.resolve(env, vertex_token_source)
            if base_url:
                url = base_url.rstrip("/")
        elif prov.name in oauth.OAUTH_PROVIDERS:
            oauth_url, key, oauth_headers = await oauth.resolve(prov.name, client=http)
            default_url = (oauth_url or prov.resolve_base_url(None, env) or "").rstrip("/")
            url = _oauth_base_url(prov.name, base_url, default_url)
            if prov.name == "openai-codex":
                request = _codex_request(request)
        else:
            key = prov.resolve_api_key(api_key, env)
            if key is None and prov.api_key_envs and prov.name not in KEYLESS_OK and not prov.name.startswith(USER_ENDPOINT_PREFIX):
                raise ProviderError(f"{prov.name}: no API key (set one of {', '.join(prov.api_key_envs)})")
            url = prov.resolve_base_url(base_url, env)
        if not url:
            raise ProviderError(f"{prov.name}: no base URL configured")

        impl = _TRANSPORTS[prov.transport]
        is_oauth = prov.name in oauth.OAUTH_PROVIDERS
        unlisted = (request.max_tokens is None and (prov.transport == ANTHROPIC_WIRE or prov.name in CAP_BILLED_BY_MAX)
                    and known_output_limit(prov.name, request.model) is None)
        request = output_cap(prov, request, window_of)
        afforded = resized = False
        # the thinking level on an OpenAI-compatible wire: left out where this server and model turned it away before (refused.py)
        effort_field = refused.EFFORT_FIELD if prov.transport == "chat_completions" and refused.EFFORT_FIELD in request.extra else ""
        if effort_field and refused.refused(effort_field, url, request.model):
            request, effort_field = _without(request, effort_field), ""
        # the readable summary of the thinking, asked for only where this model was seen thinking and hiding it (reasoning_ask.py)
        on_wire = prov.transport == ANTHROPIC_WIRE and reasoning_ask.FIELD not in request.extra
        asked = False
        if on_wire and reasoning_ask.noted(url, request.model) and not refused.refused(reasoning_ask.FIELD, url, request.model):
            request, asked = replace(request, extra={**request.extra, reasoning_ask.FIELD: dict(reasoning_ask.ASKED)}), True
        retried_without_ask = False
        refreshed = without_effort = False
        while True:
            if is_oauth:
                headers = {**build_headers(prov, None), **oauth_headers, "authorization": f"Bearer {key}"}
            else:
                headers = build_headers(prov, key)
            started = False
            try:
                async for event in impl(http, url, headers, request):
                    if not started and without_effort:   # it answered once the field was gone: this server does not take it
                        refused.mark(effort_field, url, request.model)
                    if not started and retried_without_ask:   # it answered once the thinking field was gone: this model does not take it
                        refused.mark(reasoning_ask.FIELD, url, request.model)
                    started = True
                    if isinstance(event, Reasoning) and not event.text.strip():
                        if on_wire and not asked:   # thinking blocks with no text, asked about nothing: it thinks and hides the text
                            reasoning_ask.note(url, request.model)
                        continue   # only a signal here, never an event
                    yield event
                return
            except httpx.ReadTimeout as e:
                raise ProviderStalled(http.timeout.read or stall) from e
            except ProviderError as e:
                if started:
                    raise
                if is_oauth and not refreshed and e.status == 401:
                    # Token rejected before any output: force one refresh and retry once.
                    refreshed = True
                    _, key, oauth_headers = await oauth.resolve(prov.name, client=http, force_refresh=True)
                    continue
                if e.status == 400 and unlisted and not resized and (most := refused_max(str(e), request.max_tokens)) is not None:
                    # The room sent for a model with no known limit was too large, and the provider names its maximum: once, with it.
                    # Nothing is stored; a second refusal is the error.
                    request, resized = replace(request, max_tokens=most), True
                    continue
                if e.status == 400 and unlisted and _OUTPUT_OVER.search(str(e)):
                    # The provider refused the length of a reply whose limit was the room: told in plain words, never a context overflow.
                    raise OutputLimitRefused(f"{prov.name}/{request.model}: the provider refused the reply length (max_tokens {request.max_tokens})",
                                             status=400) from e
                if e.status == 402 and not afforded and (n := affordable(str(e))) is not None and n < (request.max_tokens or n + 1):
                    request, afforded = replace(request, max_tokens=n), True   # once, under what the balance still covers
                    continue
                if asked and not retried_without_ask and e.status == 400:
                    # A 400 with the thinking field we added: once more without it. Noted at once when the error names the field,
                    # otherwise when the request then works. A refused model is never sent the field again.
                    if reasoning_ask.mentions(str(e)):
                        refused.mark(reasoning_ask.FIELD, url, request.model)
                    request, asked, retried_without_ask = _without(request, reasoning_ask.FIELD), False, True
                    continue
                if effort_field and not without_effort and e.status == 400:
                    # A 400 with the thinking level in the request: once more without it, and the turn goes on. When the error names
                    # the field it is noted at once; otherwise only when the request then works (the field was the only difference).
                    if refused.mentions(str(e), effort_field):
                        refused.mark(effort_field, url, request.model)
                    request, without_effort = _without(request, effort_field), True
                    continue
                raise
    finally:
        if owned:
            await http.aclose()
