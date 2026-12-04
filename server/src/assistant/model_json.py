"""One short request to the owner's main model that must answer with one JSON object (the order check, the step judge of
docs/no-word-lists.md principle 3). A fresh context: only the text given here is sent, never the conversation. Any failure (no model,
an error, a timeout, an answer that is not one JSON object, or one cut at the output limit) is None: the callers then fail closed (ask the owner / open choice)."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncIterator, Callable
from typing import Any

from .compaction import is_context_error
from .providers import CUT_SHORT, ChatRequest, Done, TextDelta

log = logging.getLogger(__name__)
TIMEOUT = 40.0   # open: kept by the coordinator on the payment path, owner asked again


def parse_object(text: str) -> dict[str, Any] | None:
    """The first JSON object in the answer (a model may fence it); None when there is none."""
    s = (text or "").strip()
    start, end = s.find("{"), s.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        got = json.loads(s[start:end + 1])
    except ValueError:
        return None
    return got if isinstance(got, dict) else None


class ModelJson:
    """`stream_fn`: a metered stream function (server.counted(kind)); `model()` -> (provider, model) | None; `key_args(provider)`."""

    def __init__(self, stream_fn: Callable[..., AsyncIterator[Any]], model: Callable[[], tuple[str, str] | None],
                 key_args: Callable[[str], dict[str, Any]] = lambda _p: {}, timeout: float = TIMEOUT) -> None:
        self.stream_fn, self.model, self.key_args, self.timeout = stream_fn, model, key_args, timeout

    async def ask(self, system: str, user: str, *, max_tokens: int | None = None, context_errors: bool = False) -> dict[str, Any] | None:
        """The model's JSON object, or None. `context_errors`: a request the provider refused for its size is raised (the caller decides
        what to tell), every other failure is None."""
        chosen = self.model()
        if not chosen:
            return None
        provider, model = chosen
        # No cap by default: hidden reasoning and the answer share one output limit on the main model's path, so a fixed number cuts answers.
        req = ChatRequest(model=model, messages=[{"role": "system", "content": system}, {"role": "user", "content": user}], tools=[],
                          max_tokens=max_tokens, extra={})

        async def run() -> tuple[str, str]:
            parts: list[str] = []
            finish = ""
            async for ev in self.stream_fn(provider, req, **self.key_args(provider)):
                if isinstance(ev, TextDelta):
                    parts.append(ev.text)
                elif isinstance(ev, Done):
                    finish = ev.finish_reason
            return "".join(parts), finish
        try:
            text, finish = await asyncio.wait_for(run(), self.timeout)
            if finish in CUT_SHORT:   # cut at the output limit or by a dropped stream: a part of an object is no answer, even when it holds one whole object
                log.warning("model json: the answer was cut (%d chars)", len(text))
                return None
            got = parse_object(text)
            if got is None:   # visible in the log: an answer that is not one JSON object (cut off, or prose only)
                log.warning("model json: no JSON object in the answer (%d chars; ends %r)", len(text), text[-40:])
            return got
        except Exception as e:  # noqa: BLE001 - fail closed
            if is_context_error(e):   # the whole context does not fit the model's window
                log.warning("model json: the request does not fit the model's window (%d + %d characters); no answer unless the caller asks for the error",
                            len(system), len(user))
                if context_errors:
                    raise
            else:
                log.debug("model json request failed: %s: %s", type(e).__name__, str(e)[:160])
            return None
