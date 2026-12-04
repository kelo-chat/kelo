"""Run the claude/agy CLI in a sidecar container instead of in this process.

The sidecar (``assistant.cli_runner``) executes the same ``cli_agents.stream`` and relays its events over
a private network. Configure with ``ASSISTANT_CLI_CLAUDE_URL`` / ``ASSISTANT_CLI_AGY_URL`` (+ the shared
``CLI_RUNNER_TOKEN``). Unset = run the CLI locally.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from collections.abc import AsyncIterator, Callable
from dataclasses import asdict
from typing import Any

import httpx

from ..i18n import N_, t
from .cli_update import BUSY as UPDATE_BUSY
from .types import ChatRequest, Done, Event, ListUnavailable, ProviderError, Reasoning, TextDelta, Thinking, ToolCall, Usage

_URL_ENV = {
    "claude-subscription-directsdk-experimental": "ASSISTANT_CLI_CLAUDE_URL",
    "antigravity-oauth": "ASSISTANT_CLI_AGY_URL",
}
_PROFILE = {"claude-subscription-directsdk-experimental": "claude", "antigravity-oauth": "agy"}
_NAME = {"claude-subscription-directsdk-experimental": "Claude", "antigravity-oauth": "Antigravity"}
log = logging.getLogger(__name__)

# What the apps say about Claude and Antigravity on the Kelo server: ONE set of sentences for the server's answers, the provider
# list's hints and the chat line; the three apps show them as the server sends them (brief, revision "card 2 review 2"). Plain words
# only (no container, sidecar, CLI, docker or terminal command; the server computer is "the computer the Kelo server is installed
# on"); the technical reason of a failure goes to the server log, never into these sentences.
NOT_DOWNLOADED = N_("{name} is not on your Kelo server yet. Download it first in My -> Model (in the newest Kelo app).")
NOT_HERE = N_("{name} can't be downloaded in the app on this Kelo server. It is added on the computer the Kelo server is installed on.")
NOT_ANSWERING = N_("{name} is on your Kelo server but is not answering right now. Try again later.")
SIGN_IN_BELOW = N_("Sign in below to use {name}.")
NO_APP_UPDATE = N_("{name} can't be updated from the app here.")
TOO_OLD = N_("{name} on your Kelo server is too old for this. Delete it in My -> Model and download it again.")
TOO_OLD_ON_COMPUTER = N_("{name} on your Kelo server is too old for this. It is updated on the computer the Kelo server is installed on.")
# Without {name}: these are made inside the runner (cli_login, cli_manage) and reach the app through the server's t(detail), which
# translates only a sentence without fields. Shown next to the provider's own row, so the name is already there.
NOT_INSTALLED = N_("It is not installed on your Kelo server.")
SIGN_IN_NOT_STARTED = N_("The sign-in did not start. Try again in a moment.")
DID_NOT_ANSWER = N_("It did not answer. Try again later.")
MODELS_NEED_SIGN_IN = N_("Could not get the model list. Check that you are signed in.")
# The "a newer version is out" notice (api/providers.py check_cli_updates): one whole sentence per situation, no command.
NEWER_IN_APP = N_("{name} {installed} is on your Kelo server and {latest} is out. Update it in My -> Model.")
NEWER_DOWNLOAD_AGAIN = N_("{name} {installed} is on your Kelo server and {latest} is out. Delete it in My -> Model and download it again.")
NEWER_ON_COMPUTER = N_("{name} {installed} is on your Kelo server and {latest} is out. It is updated on the computer the Kelo server is "
                       "installed on.")


# Review 6: a copy the app cannot download on (an extra copy, or an updater without /cli) says where the runner is updated instead of
# "download it again". server.py gives the check (CliDownloads.can_download_now); nothing set means the app can download.
_copy_can_download: list[Callable[[], bool] | None] = [None]


def set_copy_check(fn: Callable[[], bool] | None) -> None:
    _copy_can_download[0] = fn


def too_old_text(provider: str) -> str:
    """The sentence for a runner too old for sign-in, sign-out or update, on this copy."""
    can = _copy_can_download[0]
    return say(TOO_OLD if can is None or can() else TOO_OLD_ON_COMPUTER, provider)

# What a runner image built before these sentences still sends as its `detail` (the image stays until it is downloaded again; card 2
# reviews 3 and 4 changed them in the runner): the sentence that replaced it. `runner_text` maps them wherever a detail is relayed.
OLD_RUNNER_TEXTS = {
    "The CLI is not installed": NOT_INSTALLED,
    "agy is not installed": NOT_INSTALLED,
    "agy models timed out": DID_NOT_ANSWER,
    "Could not get the model list. Check that you are signed in to agy": MODELS_NEED_SIGN_IN,
    "The CLI did not show its sign-in screen. Try again in a moment": SIGN_IN_NOT_STARTED,
    "The CLI did not give a sign-in address. Try again in a moment": SIGN_IN_NOT_STARTED,
    "The CLI is answering a chat right now. Try again when it finishes": UPDATE_BUSY,
}
OLD_RUNNER_STARTS = {"Could not run the CLI (": DID_NOT_ANSWER, "Could not run agy (": DID_NOT_ANSWER}   # "... ({error})", filled in


def display_name(provider: str) -> str:
    return _NAME.get(provider, provider)


def is_cli(provider: str) -> bool:
    """Claude or Antigravity (aliases included): a CLI on the Kelo server, in a runner or run by the server itself."""
    from .registry import get_provider
    try:
        return get_provider(provider).name in _NAME
    except (KeyError, ValueError):
        return False


def runner_text(detail: Any) -> str:
    """A runner's `detail` in the request's language: its sentence is one of this module's set (made field-less inside the runner);
    the words of an older runner are mapped to the sentence that replaced them (OLD_RUNNER_TEXTS) first."""
    text = str(detail)
    text = OLD_RUNNER_TEXTS.get(text) or next((v for k, v in OLD_RUNNER_STARTS.items() if text.startswith(k)), text)
    return t(text)


def say(template: str, provider: str) -> str:
    """One of the sentences above for this provider, in the request's language."""
    return t(template, name=display_name(provider))


# One client for every sidecar call made on this event loop. Making a client loads the CA certificates: 0.05 s on an idle machine,
# seconds on a busy one. It is made once, on a worker thread, so the event loop (every other request) never waits for it. Calls
# pass their own timeout.
_shared_http: tuple[Any, httpx.AsyncClient] | None = None
_open_streams: dict[str, int] = {}   # provider -> streams open now (see active())


def new_client(timeout: httpx.Timeout) -> Any:
    """An httpx.AsyncClient made on a worker thread (await it)."""
    return asyncio.to_thread(httpx.AsyncClient, timeout=timeout)


async def _shared() -> httpx.AsyncClient:
    global _shared_http
    loop = asyncio.get_running_loop()
    if _shared_http is None or _shared_http[0] is not loop or _shared_http[1].is_closed:
        made = await new_client(httpx.Timeout(20.0, connect=3.0))
        if _shared_http is None or _shared_http[0] is not loop or _shared_http[1].is_closed:   # another call may have made one meanwhile
            _shared_http = (loop, made)
        else:
            await made.aclose()
    return _shared_http[1]


def remote_url(provider: str) -> str | None:
    var = _URL_ENV.get(provider)
    return (os.environ.get(var, "").rstrip("/") or None) if var else None


def profile_hint(provider: str) -> str:
    return f"docker compose --profile {_PROFILE.get(provider, provider)} up -d --build"


def runner_token() -> str:
    return os.environ.get("CLI_RUNNER_TOKEN", "")


def encode_event(ev: Event) -> dict[str, Any]:
    match ev:
        case Reasoning():
            return {"type": "thinking", "text": ev.text}   # an older reader of this wire ignores the field and sees the status
        case Thinking():
            return {"type": "thinking"}
        case TextDelta():
            return {"type": "text", "text": ev.text}
        case ToolCall():
            call = {"type": "tool_call", "id": ev.id, "name": ev.name, "arguments": ev.arguments}
            return {**call, "cut": True} if ev.cut else call   # an older reader ignores the field; a call that is not cut is sent as before
        case Usage():
            return {"type": "usage", "input_tokens": ev.input_tokens, "output_tokens": ev.output_tokens,
                    "cache_read_tokens": ev.cache_read_tokens, "cache_write_tokens": ev.cache_write_tokens,
                    "reasoning_tokens": ev.reasoning_tokens, "session": ev.session}
        case Done():
            return {"type": "done", "finish_reason": ev.finish_reason}
    raise TypeError(type(ev))


def decode_event(d: dict[str, Any]) -> Event:
    match d.get("type"):
        case "thinking":
            return Reasoning(d["text"]) if isinstance(d.get("text"), str) and d["text"] else Thinking()
        case "text":
            return TextDelta(str(d["text"]))
        case "tool_call":
            return ToolCall(str(d["id"]), str(d["name"]), str(d["arguments"]), d.get("cut") is True)
        case "usage":
            return Usage(int(d.get("input_tokens", 0)), int(d.get("output_tokens", 0)), int(d.get("cache_read_tokens", 0) or 0),
                         int(d.get("cache_write_tokens", 0) or 0), reasoning_tokens=int(d.get("reasoning_tokens", 0) or 0),
                         session=str(d.get("session") or "")[:120])   # an older sidecar sends no cache or reasoning fields
        case "done":
            return Done(d.get("finish_reason", "stop"))
        case "error":
            raise ProviderError(str(d.get("message", "runner error")), status=d.get("status"), code=str(d.get("code") or ""))
    raise ProviderError(f"unexpected runner event {d.get('type')!r}")


def request_to_json(req: ChatRequest) -> dict[str, Any]:
    return asdict(req)


def request_from_json(d: dict[str, Any]) -> ChatRequest:
    return ChatRequest(
        model=str(d.get("model", "")), messages=list(d.get("messages") or []), tools=list(d.get("tools") or []),
        max_tokens=d.get("max_tokens"), temperature=d.get("temperature"), extra=dict(d.get("extra") or {}),
        purpose=str(d.get("purpose") or ""))


def _auth() -> dict[str, str]:
    return {"authorization": f"Bearer {runner_token()}"}


async def warm(provider: str, req: ChatRequest, *, client: httpx.AsyncClient | None = None) -> bool:
    """Ask the sidecar to start its agy session for this request's system prompt (POST /warm); no model request is made."""
    url = remote_url(provider)
    if not url:
        from . import cli_agents   # no sidecar: the CLI runs in this process
        return await cli_agents.warm(provider, req)
    http = client or await _shared()
    try:
        r = await http.post(f"{url}/warm", headers=_auth(), json={"request": request_to_json(req)}, timeout=httpx.Timeout(60.0, connect=5.0))
    except httpx.HTTPError:
        return False
    return r.status_code == 200 and bool(r.json().get("warm"))


async def stream(provider: str, req: ChatRequest, *, client: httpx.AsyncClient | None = None) -> AsyncIterator[Event]:
    url = remote_url(provider)
    if not url:
        raise ProviderError(f"{provider}: no sidecar URL configured")
    http = client or await _shared()
    from .client import stall_seconds   # lazy: client.py imports this module
    # the read timeout is the owner's no-answer rule (owner 2026-11-29 Q-C12): silence from the runner ends the call, not 600 s
    limit = httpx.Timeout(stall_seconds(), connect=5.0)
    _open_streams[provider] = _open_streams.get(provider, 0) + 1
    try:
        async with http.stream("POST", f"{url}/run", headers=_auth(), json={"request": request_to_json(req)}, timeout=limit) as r:
            if r.status_code == 401:
                raise SidecarUnreachable(provider, "the server and the runner have different CLI_RUNNER_TOKEN values")
            if r.status_code != 200:
                raise SidecarUnreachable(provider, f"HTTP {r.status_code}")
            ended = arrived = False   # the runner's own `done`; text or a call came
            async for line in r.aiter_lines():
                if line.startswith("data: "):
                    ev = decode_event(json.loads(line[6:]))
                    ended = ended or isinstance(ev, Done)
                    arrived = arrived or isinstance(ev, (TextDelta, ToolCall))
                    yield ev
            if not ended:   # the body ended cleanly with no `done` (the runner was cut short): a failed request, or a cut reply
                if not arrived:
                    raise ProviderError(f"{provider}: the runner's reply ended before anything arrived")
                yield Done("dropped")
    except httpx.ConnectError:
        raise SidecarUnreachable(provider, "not reachable") from None
    except httpx.HTTPError as e:
        raise SidecarUnreachable(provider, type(e).__name__) from None
    finally:
        left = _open_streams.get(provider, 1) - 1
        if left > 0:
            _open_streams[provider] = left
        else:
            _open_streams.pop(provider, None)


def active(provider: str) -> int:
    """How many streams to this CLI are open right now (chats and background jobs both use stream()). The delete in
    cli_downloads checks it, so it never depends on a field the updater or an older sidecar may not send."""
    return _open_streams.get(provider, 0)


async def models(provider: str, *, client: httpx.AsyncClient | None = None) -> dict[str, str]:
    url = remote_url(provider)
    http = client or await _shared()
    limit = httpx.Timeout(40.0, connect=3.0)
    try:
        r = await http.get(f"{url}/models", headers=_auth(), timeout=limit)
    except httpx.ConnectError:
        raise ListUnavailable(say(NOT_ANSWERING, provider)) from None
    except httpx.HTTPError as e:
        raise ListUnavailable(say(NOT_ANSWERING, provider)) from None
    if r.status_code == 401:
        raise ProviderError(say(NOT_ANSWERING, provider))
    if r.status_code != 200:
        try:
            detail = r.json().get("detail")
        except ValueError:
            detail = None
        err = ListUnavailable if r.status_code >= 500 or r.status_code == 429 else ProviderError
        raise err(runner_text(detail) if detail else say(NOT_ANSWERING, provider))
    return {str(k): str(v) for k, v in r.json().get("models", {}).items()}


async def usage(provider: str, *, client: httpx.AsyncClient | None = None) -> list[dict[str, Any]]:
    url = remote_url(provider)
    http = client or await _shared()
    limit = httpx.Timeout(60.0, connect=3.0)
    try:
        r = await http.get(f"{url}/usage", headers=_auth(), timeout=limit)
    except httpx.ConnectError:
        raise ProviderError(say(NOT_ANSWERING, provider)) from None
    except httpx.HTTPError as e:
        raise ProviderError(say(NOT_ANSWERING, provider)) from None
    if r.status_code != 200:
        try:
            detail = r.json().get("detail")
        except ValueError:
            detail = None
        raise ProviderError(runner_text(detail) if detail else say(NOT_ANSWERING, provider))
    return list(r.json().get("windows", []))


async def logout(provider: str, *, client: httpx.AsyncClient | None = None) -> dict[str, Any]:
    """Ask the sidecar to sign its CLI out (its login lives in the sidecar's own home volume)."""
    url = remote_url(provider)
    http = client or await _shared()
    limit = httpx.Timeout(40.0, connect=3.0)
    try:
        r = await http.post(f"{url}/logout", headers=_auth(), timeout=limit)
    except httpx.ConnectError:
        raise ProviderError(say(NOT_ANSWERING, provider)) from None
    except httpx.HTTPError as e:
        raise ProviderError(say(NOT_ANSWERING, provider)) from None
    if r.status_code == 401:
        raise ProviderError(say(NOT_ANSWERING, provider))
    if r.status_code in (404, 405):   # a sidecar built before sign-out existed
        raise ProviderError(too_old_text(provider))
    if r.status_code != 200:
        try:
            detail = r.json().get("detail")
        except ValueError:
            detail = None
        raise ProviderError(runner_text(detail) if detail else say(NOT_ANSWERING, provider))
    body = r.json()
    return {"removed": bool(body.get("removed")), "still_signed_in": bool(body.get("still_signed_in"))}


def hints(provider: str, kind: str) -> dict[str, str]:
    """The hint lines of a sidecar status in the user's language. kind: "off" (not reachable), "token" (CLI_RUNNER_TOKEN differs) or
    "ok". The server's status cache (providers/cli_status_cache.py) keeps the status without them and writes them per request; GET
    /api/providers puts the download state's own sentence over "off" (cli_downloads.CliDownloads.unready_text)."""
    if kind == "ok":
        return {"update_hint": say(NO_APP_UPDATE, provider), "hint": say(SIGN_IN_BELOW, provider)}
    return {"hint": say(NOT_ANSWERING, provider)}


async def status(provider: str, *, client: httpx.AsyncClient | None = None) -> dict[str, Any]:
    """The sidecar's view of its CLI, or an 'off' answer with the command that turns it on. "hint_kind" says which hints() the
    answer carries (the status cache writes them again in each request's language)."""
    url = remote_url(provider)
    off = {"installed": False, "installable": False, "logged_in": None, "remote": True, "version": None,
           "hint_kind": "off", **hints(provider, "off")}
    http = client or await _shared()
    limit = httpx.Timeout(4.0, connect=2.0)
    try:
        r = await http.get(f"{url}/status", headers=_auth(), timeout=limit)
    except httpx.HTTPError:
        return off
    if r.status_code == 401:
        log.warning("%s: the server and the runner have different CLI_RUNNER_TOKEN values", provider)
        return {**off, "hint_kind": "token", **hints(provider, "token")}
    if r.status_code != 200:
        return off
    st = r.json()
    st.update(remote=True, installable=False, hint_kind="ok", **hints(provider, "ok"))
    return st


class SidecarUnreachable(ProviderError):
    """Claude or Antigravity on this server does not answer: not reachable, a different runner token, or an HTTP error of the runner.
    Its message is NOT_ANSWERING; a caller that knows the download state (cli_downloads.CliDownloads.unready_text) puts the precise
    sentence over it. `reason`: the technical cause, for the log only (never shown)."""

    def __init__(self, provider: str, reason: str, status: int = 502):
        super().__init__(say(NOT_ANSWERING, provider), status=status)
        self.provider, self.reason = provider, reason
        log.warning("%s does not answer: %s", provider, reason)


class SidecarOff(SidecarUnreachable):
    """Not reachable for a sign-in or an update call (503)."""

    def __init__(self, provider: str, reason: str = "not reachable"):
        super().__init__(provider, reason, status=503)


async def _login_call(provider: str, method: str, path: str, *, json_body: dict[str, Any] | None = None,
                      params: dict[str, str] | None = None, timeout: float = 90.0,
                      client: httpx.AsyncClient | None = None) -> dict[str, Any]:
    """One sign-in call to the sidecar (cli_runner /login/...). Errors keep the sidecar's own (already readable) reason."""
    url = remote_url(provider)
    if not url:
        raise SidecarOff(provider)
    http = client or await _shared()
    limit = httpx.Timeout(timeout, connect=3.0)
    try:
        r = await http.request(method, f"{url}{path}", headers=_auth(), json=json_body, params=params, timeout=limit)
    except httpx.ConnectError:
        raise SidecarOff(provider) from None
    except httpx.HTTPError as e:
        raise ProviderError(say(NOT_ANSWERING, provider), status=502) from None
    if r.status_code == 401:
        raise ProviderError(say(NOT_ANSWERING, provider), status=502)
    if r.status_code in (404, 405) and path == "/login/start":   # a sidecar built before phone sign-in existed
        raise ProviderError(too_old_text(provider), status=503)
    if r.status_code != 200:
        try:
            detail = r.json().get("detail")
        except ValueError:
            detail = None
        raise ProviderError(runner_text(detail) if detail else say(NOT_ANSWERING, provider),
                            status=r.status_code if 400 <= r.status_code < 500 else 502)
    body = r.json()
    return body if isinstance(body, dict) else {}


async def login_start(provider: str, *, client: httpx.AsyncClient | None = None) -> dict[str, Any]:
    return await _login_call(provider, "POST", "/login/start", client=client)


async def login_finish(provider: str, session: str, code: str, *, client: httpx.AsyncClient | None = None) -> dict[str, Any]:
    return await _login_call(provider, "POST", "/login/finish", json_body={"session": session, "code": code}, client=client)


async def login_status(provider: str, session: str, *, client: httpx.AsyncClient | None = None) -> dict[str, Any]:
    return await _login_call(provider, "GET", "/login/status", params={"session": session}, timeout=10.0, client=client)


async def login_cancel(provider: str, session: str, *, client: httpx.AsyncClient | None = None) -> dict[str, Any]:
    return await _login_call(provider, "POST", "/login/cancel", json_body={"session": session}, timeout=10.0, client=client)


# ---- the sidecar updating its own CLI into its home volume (cli_runner POST /update, GET /update/status; providers/cli_update.py)

async def _update_call(provider: str, method: str, path: str, *, json_body: dict[str, Any] | None = None,
                       client: httpx.AsyncClient | None = None) -> dict[str, Any]:
    url = remote_url(provider)
    if not url:
        raise ProviderError(say(NO_APP_UPDATE, provider), status=409)
    http = client or await _shared()
    limit = httpx.Timeout(20.0, connect=3.0)
    try:
        r = await http.request(method, f"{url}{path}", headers=_auth(), json=json_body, timeout=limit)
    except httpx.ConnectError:
        raise SidecarOff(provider) from None
    except httpx.HTTPError as e:
        raise ProviderError(say(NOT_ANSWERING, provider), status=502) from None
    if r.status_code == 401:
        raise ProviderError(say(NOT_ANSWERING, provider), status=502)
    if r.status_code in (404, 405):   # a sidecar built before it could update itself
        raise ProviderError(too_old_text(provider), status=409)
    if r.status_code != 200:
        try:
            detail = r.json().get("detail")
        except ValueError:
            detail = None
        raise ProviderError(runner_text(detail) if detail else say(NOT_ANSWERING, provider),
                            status=r.status_code if 400 <= r.status_code < 500 else 502)
    body = r.json()
    if not isinstance(body, dict):
        return {}
    if body.get("error_key"):   # the runner's reason is an English template: shown in the user's language
        fields = body.get("error_fields") if isinstance(body.get("error_fields"), dict) else {}
        body["error"] = t(str(body["error_key"]), **fields)
    return body


async def update_start(provider: str, version: str | None = None, *, client: httpx.AsyncClient | None = None) -> dict[str, Any]:
    return await _update_call(provider, "POST", "/update", json_body={"version": version} if version else {}, client=client)


async def update_status(provider: str, *, client: httpx.AsyncClient | None = None) -> dict[str, Any]:
    return await _update_call(provider, "GET", "/update/status", client=client)
