"""The chat: the AI consent (ai_consent.py; App Store guideline 5.1.2(i)), a stateless turn (/api/chat), and a turn of the stored conversation streamed (/api/talk) or started to be followed (/api/turns)."""

from __future__ import annotations

import json
import logging
from typing import Any, TypedDict
from fastapi import Depends, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, with_config
from ..tools.browser import (
    browser_owner,
)
from ..server import AnswerIn, AttachmentIn, TalkIn
from fastapi import APIRouter
from .context import AppContext
from ..store import OnceTaken
from ..talk_once import TalkOnce
from ..i18n import t

log = logging.getLogger("uvicorn.error")


class AiConsentIn(BaseModel):
    accepted: bool


@with_config(ConfigDict(extra="allow"))
class ChatMessageIn(TypedDict, total=False):
    """One message of an API client's own conversation. Its content is text: any other value (a number, a list, an object, null) is
    refused as a field the request got wrong (422 invalid_field, api/errors.py), never handed to the turn. Every other key passes as sent."""
    content: str


class ChatIn(BaseModel):
    messages: list[ChatMessageIn] = Field(min_length=1)
    provider: str | None = None
    model: str | None = None
    effort: str | None = None
    fallback: bool = True   # false: this request goes to the named model only, never to the profile's fallback model
    secrets: str | None = Field(default=None, pattern="^(allow|mask)$")


def router(ctx: AppContext) -> APIRouter:
    router = APIRouter()
    consents = ctx.consents
    prepare_talk = ctx.prepare_talk
    require_auth = ctx.require_auth
    resolve_model = ctx.resolve_model
    secret_check = ctx.secret_check
    settings = ctx.settings
    start_turn = ctx.start_turn
    store = ctx.store
    stream_turn = ctx.stream_turn
    turn_response = ctx.turn_response
    with_system = ctx.with_system

    # ---- asking before chats go to an AI company (ai_consent.py; App Store guideline 5.1.2(i))
    @router.get("/api/ai-consent", dependencies=[Depends(require_auth)])
    async def get_ai_consent() -> dict[str, Any]:
        return consents.status(store.profile(), settings.provider)

    @router.put("/api/ai-consent", dependencies=[Depends(require_auth)])
    async def put_ai_consent(body: AiConsentIn, request: Request) -> dict[str, Any]:
        """The owner agreed on a device: kept once for the server, with that device and the time."""
        if not body.accepted:
            raise HTTPException(422, "accepted must be true (Not now records nothing)")
        st = consents.status(store.profile(), settings.provider)
        device = str(request.state.device_id or "owner")
        consents.accept(device, st["company"])
        log.info("AI data-sharing consent recorded (device %s, service %s)", device, st["company"] or "-")
        return consents.status(store.profile(), settings.provider)

    @router.delete("/api/ai-consent", dependencies=[Depends(require_auth)])
    async def delete_ai_consent() -> dict[str, Any]:
        """Takes the agreement back: the next message asks again."""
        if not consents.withdraw():
            raise HTTPException(404, "no agreement recorded")
        return consents.status(store.profile(), settings.provider)

    @router.post("/api/chat", dependencies=[Depends(require_auth)])
    async def chat(body: ChatIn, request: Request) -> StreamingResponse:
        browser_owner.set(str(request.state.device_id or "owner"))
        provider, model = resolve_model(body.provider, body.model)
        from ..compaction import NEXT_TURN_MARGIN, request_tokens
        window = ctx.window_for(provider, model)   # a conversation that cannot fit the model's window with room for a reply is refused here, never cut
        sized = request_tokens(with_system(body.messages)) + ctx.tools_tokens()   # the request the app sends carries the tool definitions too
        if sized + NEXT_TURN_MARGIN > window.context:
            raise HTTPException(413, {"code": "message_too_long", "tokens": sized, "window": window.context,
                                      "message": t("This message is too long for this model ({n} of {max} tokens).", n=sized, max=window.context - NEXT_TURN_MARGIN)})
        for m in body.messages:   # an API client's own conversation: its user messages are checked like the app's
            if m.get("role") == "user" and isinstance(m.get("content"), str):
                m["content"] = await secret_check(m["content"], body.secrets)
        return turn_response(provider, model, with_system(body.messages), effort=body.effort, fallback=body.fallback, source="api")

    talk_once = ctx.talk_once
    turns = ctx.turns

    def sent_before(client_id: str) -> dict[str, Any] | None:
        """What became of a message the app sent with this id: None when none is stored; else its message id, the reply's turn id while it
        runs ("" when it is over) and its state."""
        kept = store.once_state(TalkOnce.key(client_id))
        if kept is None:
            return None
        mid = kept["id"]
        running = next((t for t in turns.values() if t.reaction_msg == mid and not t.done), None)
        return {"message_id": mid, "turn_id": running.id if running is not None else "", "started": kept["started"],
                "state": "running" if running is not None else ("done" if kept["started"] else "not_started")}

    def stored_repeat(body: TalkIn) -> TalkIn:
        """A repeat of a message stored with this id whose turn never started: the turn is built from what was stored with that message
        (its text, files, answers, timezone, secret choice and call, talk_once.py), never from the repeat's body. The device's can_call stays."""
        rec = store.once_record(TalkOnce.key(body.client_message_id or ""))
        if rec is None:
            return body
        plan = json.loads(rec["note"]) if rec["note"].startswith("{") else {}
        answers = [AnswerIn(**a) for a in plan.get("answers") or []]
        files = [AttachmentIn(path=str(p)) for p in plan.get("attachments") or []]
        return body.model_copy(update={"text": rec["content"], "timezone": plan.get("timezone"), "answers": answers or None,
                                       "secrets": plan.get("secrets"), "auto_text": bool(plan.get("auto_text")),
                                       "attachments": files or None, "call": rec["call"] or None, "amend": False})

    def started_turn(client_id: str, turn: Any) -> Any:
        """The turn exists now: the id's message is marked, so a repeat answers `again` and never starts a second turn for it."""
        store.mark_turn_started(TalkOnce.key(client_id))
        return turn

    @router.post("/api/talk", dependencies=[Depends(require_auth)])
    async def talk(body: TalkIn, request: Request) -> StreamingResponse:
        """The reply as a stream (the page that leaves stops it). Quick tunnels and sleeping phones drop streams: the app uses /api/turns.
        With a client_message_id already stored: one `already_sent` event and the stream ends (the first turn is neither followed nor stopped)."""
        if not body.client_message_id:
            provider, model, tctx, observe, started = await prepare_talk(body, request)
            return stream_turn(started(start_turn(provider, model, tctx.tail, observe, context=tctx, can_call=body.can_call)))
        async with talk_once.hold(body.client_message_id):
            seen = sent_before(body.client_message_id)
            if seen is None or not seen["started"]:   # not stored, or stored and no turn ever started for it: it is made / started now
                try:
                    provider, model, tctx, observe, started = await prepare_talk(stored_repeat(body) if seen is not None else body, request)
                    return stream_turn(started(started_turn(body.client_message_id, start_turn(provider, model, tctx.tail, observe, context=tctx, can_call=body.can_call))))
                except OnceTaken:
                    seen = sent_before(body.client_message_id) or {"message_id": 0, "turn_id": "", "state": "done"}
        return already_sent(seen)

    def already_sent(seen: dict[str, Any]) -> StreamingResponse:
        import json as _json

        async def one():
            yield "data: " + _json.dumps({"type": "already_sent", **seen}) + "\n\n"
        return StreamingResponse(one(), media_type="text/event-stream")

    @router.post("/api/turns", dependencies=[Depends(require_auth)])
    async def begin_turn(body: TalkIn, request: Request) -> dict[str, Any]:
        """Start a reply and return at once; the page follows it with short requests to GET /api/turns/{id}. With a client_message_id
        already stored the answer is {"id": the running turn's id or "", "again": true, "message_id", "state"}: nothing new is made."""
        if not body.client_message_id:
            provider, model, tctx, observe, started = await prepare_talk(body, request)
            return {"id": started(start_turn(provider, model, tctx.tail, observe, context=tctx, can_call=body.can_call)).id}
        async with talk_once.hold(body.client_message_id):
            seen = sent_before(body.client_message_id)
            if seen is None or not seen["started"]:   # not stored, or stored and no turn ever started for it: it is made / started now
                try:
                    provider, model, tctx, observe, started = await prepare_talk(stored_repeat(body) if seen is not None else body, request)
                    return {"id": started(started_turn(body.client_message_id, start_turn(provider, model, tctx.tail, observe, context=tctx, can_call=body.can_call))).id}
                except OnceTaken:
                    seen = sent_before(body.client_message_id) or {"message_id": 0, "turn_id": "", "state": "done"}
        return {"id": seen["turn_id"], "again": True, "message_id": seen["message_id"], "state": seen["state"]}

    @router.get("/api/messages/by-client-id/{client_message_id}", dependencies=[Depends(require_auth)])
    async def by_client_id(client_message_id: str) -> dict[str, Any]:
        """What became of the message the app sent with this id (never 404: an older server has no such route, which is how the app tells).
        `pending`: a POST with this id is being handled now. No content is returned."""
        import re as _re
        if not _re.fullmatch(r"[A-Za-z0-9-]{8,64}", client_message_id):
            raise HTTPException(422, "client_message_id: 8 to 64 letters, digits or dashes")
        seen = sent_before(client_message_id)
        if seen is None:
            return {"stored": False, "pending": talk_once.pending(client_message_id), "message_id": None, "turn_id": "", "state": ""}
        return {"stored": True, "pending": False, **seen}
    return router
