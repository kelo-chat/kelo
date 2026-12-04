"""One request-size bound for signed-in routes, a chat text that cannot fit the model's window is refused (never cut), and a refused field is
told in one plain sentence (card p-caps-app-fields, review A1 and A5). Through the real routes."""

from __future__ import annotations

import json

import httpx
import pytest

from assistant.api import auth_first
from assistant.server import Settings, create_app

from test_server import AUTH, TOKEN, Running, follow, scripted


def app_of(tmp_path, calls=None, window=None, real_tools=False):
    async def fn(provider, request, **kw):
        if calls is not None:
            calls.append(request)
        from assistant.providers import Done, TextDelta
        yield TextDelta("ok")
        yield Done("stop")
    extra = {"context_overrides": {"m": window}} if window else {}
    return create_app(Settings(token=TOKEN, provider="p", model="m", cdp_host=None, db_path=str(tmp_path / "s.db"), home_dir=str(tmp_path / "home"), **extra),
                      **({} if real_tools else {"tools": []}), stream_fn=fn)


def test_the_bound_is_the_upload_limit():
    from assistant.home import MAX_UPLOAD
    assert auth_first.AUTH_BODY_MAX == MAX_UPLOAD


async def test_a_signed_in_body_over_the_bound_is_refused_before_it_is_read_and_told(tmp_path, monkeypatch):
    monkeypatch.setattr(auth_first, "AUTH_BODY_MAX", 5_000)
    app = app_of(tmp_path)
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        r = await c.post("/api/turns", json={"text": "x" * 20_000})
        assert r.status_code == 413
        body = r.json()
        assert body["code"] == "too_large" and isinstance(body["detail"], dict)
        said = body["detail"]["message"]
        assert "20" in said and "5" in said                                   # the size and the limit are told
        assert (await c.get("/api/messages")).json() == []                    # nothing was stored
        ok = await c.post("/api/turns", json={"text": "short"})
        assert ok.status_code == 200


async def test_a_chunked_body_without_a_length_is_refused_at_the_piece_that_passes_the_bound(tmp_path, monkeypatch):
    monkeypatch.setattr(auth_first, "AUTH_BODY_MAX", 5_000)
    app = app_of(tmp_path)

    async def pieces():
        for _ in range(20):
            yield b'{"text": "' if _ == 0 else b"x" * 1_000
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers={**AUTH, "content-type": "application/json"}) as c:
        r = await c.post("/api/turns", content=pieces())
        assert r.status_code == 413 and r.json()["code"] == "too_large"


async def test_a_stranger_still_gets_401_first(tmp_path, monkeypatch):
    monkeypatch.setattr(auth_first, "AUTH_BODY_MAX", 5_000)
    async with Running(app_of(tmp_path)) as srv, httpx.AsyncClient(base_url=srv.url) as c:
        assert (await c.post("/api/turns", json={"text": "x" * 20_000})).status_code == 401


async def test_the_upload_routes_keep_their_own_limits(tmp_path, monkeypatch):
    monkeypatch.setattr(auth_first, "AUTH_BODY_MAX", 1_000)
    async with Running(app_of(tmp_path)) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        r = await c.put("/api/uploads/notes.pdf", content=b"%PDF-1.4 " + b"y" * 5_000)
        assert r.status_code != 413, r.text                                  # (the upload's own checks may still answer; the request bound does not)


async def test_a_chat_text_that_cannot_fit_the_models_window_is_refused_and_never_cut(tmp_path):
    calls: list = []
    async with Running(app_of(tmp_path, calls)) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH, timeout=60) as c:
        r = await c.post("/api/turns", json={"text": "word " * 2_000_000})        # about 2.5 million tokens
        assert r.status_code == 413 and r.json()["code"] == "message_too_long"
        said = r.json()["detail"]["message"]
        assert "too long for this model" in said and "of" in said
        assert (await c.get("/api/messages")).json() == [] and calls == []        # nothing stored, nothing sent to the provider
        fine = await c.post("/api/turns", json={"text": "word " * 2_000})
        assert fine.status_code == 200


async def test_a_refused_field_is_told_in_one_plain_sentence(tmp_path):
    async with Running(app_of(tmp_path)) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        r = await c.put("/api/credentials/openai/secret", json={"secret": "k" * 5_000})
        assert r.status_code == 422
        body = r.json()
        assert isinstance(body["detail"], str) and body["code"] == "invalid_field"        # a sentence, not a list the apps print as "HTTP 422"
        assert "secret" in body["detail"] and "4096" in body["detail"] and "5000" in body["detail"]
        assert "kkkk" not in r.text                                                       # the value is never echoed
        short = await c.put("/api/credentials/openai/secret", json={"secret": "k"})        # too short
        assert short.status_code == 422 and isinstance(short.json()["detail"], str) and "secret" in short.json()["detail"]


async def test_the_window_check_counts_what_is_really_sent_not_only_the_text(tmp_path):
    """Review M2: a text that alone fits the window (with the margin) still cannot be answered when the system prompt and the tool
    definitions the request carries leave no room: it is refused at send with the same sentence, not sent twice and stored."""
    calls: list = []
    async with Running(app_of(tmp_path, calls, window=3_000)) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH, timeout=60) as c:
        r = await c.post("/api/turns", json={"text": "word " * 800})         # about 1,000 tokens: with the margin alone it would fit 3,000
        assert r.status_code == 413 and r.json()["code"] == "message_too_long"
        assert "too long for this model" in r.json()["detail"]["message"]
        assert (await c.get("/api/messages")).json() == [] and calls == []   # nothing stored, nothing sent
    calls.clear()
    async with Running(app_of(tmp_path / "b", calls)) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH, timeout=60) as c:
        assert (await c.post("/api/turns", json={"text": "word " * 800})).status_code == 200       # the same text in the normal window is fine


async def test_the_body_is_not_read_when_the_announced_length_is_over_the_bound(tmp_path, monkeypatch):
    """Review S8: the answer comes at once from the headers; a client that announces a long body and never sends it gets its 413 and the
    server never waits for the body."""
    import asyncio
    ANSWER_WAIT = 5   # seconds: the answer is in the headers, so it comes at once; a server that waits for the body fails here, not later
    monkeypatch.setattr(auth_first, "AUTH_BODY_MAX", 5_000)
    async with Running(app_of(tmp_path)) as srv:
        host, port = srv.url.split("//")[1].split(":")
        reader, writer = await asyncio.open_connection(host, int(port))
        try:
            writer.write((f"POST /api/turns HTTP/1.1\r\nHost: x\r\nAuthorization: {AUTH['Authorization']}\r\nContent-Type: application/json\r\n"
                          "Content-Length: 100000\r\n\r\n").encode())                   # the body never follows
            await writer.drain()
            head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), ANSWER_WAIT)   # TimeoutError on the bug, the test ends here
        finally:
            writer.close()   # the server's wait for the body ends with this socket, so the app can stop (Running exits) either way
    assert b" 413 " in head.split(b"\r\n")[0] + b" "


# ---- review R1 of revision 3: the window check always measures in full, counts the kept history, and never sends twice ----------------------
def text_of(tokens: int) -> str:
    """A text the app estimates at about `tokens` tokens (its own estimate: assistant.compaction.est_tokens)."""
    from assistant.compaction import est_tokens
    k = max(1, int(tokens * 0.8))
    while est_tokens("word " * k) < tokens:
        k += 1
    while k > 1 and est_tokens("word " * (k - 1)) >= tokens:
        k -= 1
    return "word " * k


async def fixed_of(app):
    """The tokens the app sends before the owner's own text (system prompt, turn lines, tool definitions): the check's own formula."""
    return app.state.fixed_tokens("p", "m", "UTC", [])


async def test_a_text_of_under_half_the_window_that_cannot_fit_with_the_system_prompt_is_refused_at_send(tmp_path):
    """12,000-token window, about 7,300 tokens of system prompt and tools: texts of 4,500-5,000 tokens used to pass the half-window shortcut and
    the provider refused them (stored, sent twice, a try-again line). Now every send is measured in full."""
    calls: list = []
    app = app_of(tmp_path, calls, window=12_000, real_tools=True)
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH, timeout=60) as c:
        fixed = await fixed_of(app)
        room = 12_000 - 1_000 - fixed                                   # what a text may take (NEXT_TURN_MARGIN = 1,000)
        assert 0 < room < 6_000, (fixed, room)                         # the case of the review: the prompt takes most of a small window
        too_big = text_of(room + 400)
        r = await c.post("/api/turns", json={"text": too_big})
        assert r.status_code == 413 and r.json()["code"] == "message_too_long"
        assert (await c.get("/api/messages")).json() == [] and calls == []
        fits = text_of(room - 400)
        assert (await c.post("/api/turns", json={"text": fits})).status_code == 200


async def test_the_history_the_compactor_must_keep_counts(tmp_path):
    """30,000-token window: after four messages the history that stays word for word (the newest two) plus a 20,500-token text did not fit and
    used to pass. The check uses the compactor's own assembly: what it keeps plus the text plus the margin."""
    calls: list = []
    app = app_of(tmp_path, calls, window=30_000, real_tools=True)
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH, timeout=120) as c:
        for i in range(2):
            r = await c.post("/api/turns", json={"text": f"message {i} " + "word " * 2_400})        # about 3,000 tokens each, and each answered
            await follow(c, r.json()["id"])
        fixed = await fixed_of(app)
        text = text_of(30_000 - 1_000 - fixed - 500)                      # alone it fits with the prompt; with the history that stays it does not
        r = await c.post("/api/turns", json={"text": text})
        assert r.status_code == 413 and r.json()["code"] == "message_too_long", r.text[:200]
        small = await c.post("/api/turns", json={"text": "hello"})
        assert small.status_code == 200


async def test_a_context_error_for_a_text_that_cannot_be_made_smaller_is_told_and_never_sent_twice(tmp_path):
    """The provider says "too long" although our estimate fitted (an overstated window): the first answer teaches the window, the second build
    cannot be smaller (the text itself is the size), so the owner is told the too-long sentence and the model is not asked again."""
    from assistant.providers import ProviderError
    calls: list = []

    async def refusing(provider, request, **kw):
        calls.append(request)
        raise ProviderError("p: prompt is too long: 9000 tokens > 5000 maximum", status=400, code="context_length_exceeded")
        yield  # pragma: no cover - makes this a generator
    app = create_app(Settings(token=TOKEN, provider="p", model="m", cdp_host=None, db_path=str(tmp_path / "s.db"), home_dir=str(tmp_path / "home")),
                     tools=[], stream_fn=refusing)
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH, timeout=60) as c:
        r = await c.post("/api/turns", json={"text": "word " * 6_000})
        events = await follow(c, r.json()["id"])
        said = "".join(e.get("text", "") for e in events if e["type"] == "text")
        assert "too long for this model" in said, (said[:300], [(e["type"], str(e)[:120]) for e in events][:8])
        assert len(calls) == 1                                          # never sent twice
        assert not [e for e in events if e["type"] == "error"]


async def test_the_chat_api_refuses_a_conversation_that_cannot_fit_the_window_too(tmp_path):
    calls: list = []
    async with Running(app_of(tmp_path, calls, window=4_000)) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH, timeout=60) as c:
        r = await c.post("/api/chat", json={"messages": [{"role": "user", "content": text_of(5_000)}]})
        assert r.status_code == 413 and r.json()["code"] == "message_too_long" and calls == []
        ok = await c.post("/api/chat", json={"messages": [{"role": "user", "content": "hi"}]})
        assert ok.status_code == 200


async def test_a_refusal_with_the_real_tools_is_told_once_and_never_sent_twice(tmp_path):
    """Review R1 of revision 3, again (card p-caps-app-fields revision 4): the provider's real window is 12,000 and the app's own window is
    larger, so the send check lets a 6,000-token text through. The provider refuses the request, which carries the app's tool definitions;
    the rebuilt request used to be counted without them, fitted the learned window, and was sent a second time. Now the rebuilt request
    counts its tool definitions too: the owner is told the too-long sentence and the model is asked once."""
    from assistant.compaction import est_tokens, request_tokens
    from assistant.providers import Done, ProviderError, TextDelta
    calls: list = []

    def carried(req) -> int:   # the provider's own measure (providers/client.py: the messages and the tool definitions)
        return request_tokens(req.messages, extra=est_tokens(json.dumps(req.tools)) if req.tools else 0)

    async def provider_with_12000(provider, request, **kw):
        calls.append(request)
        if carried(request) > 12_000:
            raise ProviderError("p: prompt is too long for a 12000-token window", status=400, code="context_length_exceeded")
            yield  # pragma: no cover - makes this a generator
        yield TextDelta("ok")
        yield Done("stop")
    app = create_app(Settings(token=TOKEN, provider="p", model="m", cdp_host=None, db_path=str(tmp_path / "s.db"), home_dir=str(tmp_path / "home")),
                     stream_fn=provider_with_12000)   # the app's own tools, its own window (none set: larger than 12,000)
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH, timeout=60) as c:
        r = await c.post("/api/turns", json={"text": text_of(6_000)})
        assert r.status_code == 200, r.text[:200]
        events = await follow(c, r.json()["id"])
        said = "".join(e.get("text", "") for e in events if e["type"] == "text")
        assert "too long for this model" in said, [(e["type"], str(e)[:120]) for e in events][:8]
        assert "takes at most" in said, said                             # the learned limit is said as the model's limit
        assert len(calls) == 1, [carried(x) for x in calls]              # sent once: the refused request, never a rebuilt one
        assert not [e for e in events if e["type"] == "error"]


async def test_the_chat_api_counts_the_tool_definitions_of_the_request(tmp_path):
    """Review R1 (revision 4): /api/chat measured the messages without the app's tool definitions. A conversation that fits the window alone
    but not with the tools it is sent with is refused (413, nothing sent); the same conversation in a smaller one is answered."""
    calls: list = []
    app = app_of(tmp_path, calls, window=12_000, real_tools=True)
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH, timeout=60) as c:
        fixed = await fixed_of(app)
        room = 12_000 - 1_000 - fixed
        r = await c.post("/api/chat", json={"messages": [{"role": "user", "content": text_of(room + 400)}]})
        assert r.status_code == 413 and r.json()["code"] == "message_too_long" and calls == [], r.text[:200]
        ok = await c.post("/api/chat", json={"messages": [{"role": "user", "content": text_of(max(1, room - 400))}]})
        assert ok.status_code == 200, ok.text[:200]


NOT_TEXT = [5, 1.5, True, ["hi"], [{"type": "text", "text": "hi"}], {"text": "hi"}, None]


@pytest.mark.parametrize("content", NOT_TEXT, ids=["int", "float", "bool", "list", "parts", "object", "null"])
@pytest.mark.parametrize("role", ["user", "assistant", "system"])
async def test_the_chat_api_refuses_a_message_content_that_is_not_text(tmp_path, role, content):
    """Card p-chat-nonstring-500: a content that is not a string was a 500 (a number in a user message: turn_engine.run_turn iterated it)
    or went on to the model. Now it is refused before anything runs: 422 invalid_field with one plain sentence that names the field,
    never the value, and nothing is sent to the provider."""
    calls: list = []
    async with Running(app_of(tmp_path, calls)) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH, timeout=60) as c:
        r = await c.post("/api/chat", json={"messages": [{"role": role, "content": content}]})
        assert r.status_code == 422, (r.status_code, r.text[:200])
        assert r.json() == {"detail": "messages.content is not valid.", "code": "invalid_field"}
        assert calls == []                                                                  # nothing went to the model


async def test_the_chat_api_refusal_is_said_in_the_owners_language_and_text_still_passes(tmp_path):
    calls: list = []
    async with Running(app_of(tmp_path, calls)) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH, timeout=60) as c:
        ko = await c.post("/api/chat", json={"messages": [{"role": "user", "content": 5}]}, headers={"Accept-Language": "ko"})
        assert ko.status_code == 422 and ko.json() == {"detail": "messages.content 값이 올바르지 않아요.", "code": "invalid_field"}
        later = {"messages": [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "hello", "name": "kelo"},
                              {"role": "user", "content": "hi again"}]}
        ok = await c.post("/api/chat", json=later)
        assert ok.status_code == 200, ok.text[:200]
        sent = [m for m in calls[0].messages if m.get("role") != "system"]
        assert sent[-3:] == later["messages"]                                               # text and every other key pass as sent


async def test_a_secret_inside_a_list_content_cannot_reach_a_model(tmp_path):
    """A user content sent as a list skipped the secret check (api/chat.py checked str only) and went on to the model. Now the request is
    refused first: no model call (a fake model records them) and nothing stored."""
    key = "ghp_aB3dE5gH7jK9mN1pQ3sT5vX7zA9cE1gI3kM5"
    calls: list = []
    async with Running(app_of(tmp_path, calls)) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH, timeout=60) as c:
        for content in ([{"type": "text", "text": f"my token is {key}"}], [f"my token is {key}"]):
            r = await c.post("/api/chat", json={"messages": [{"role": "user", "content": content}]})
            assert r.status_code == 422, (r.status_code, r.text[:200])
            assert r.json() == {"detail": "messages.content is not valid.", "code": "invalid_field"}
            assert key not in r.text
        assert calls == []                                                                  # no model call
        stored = await c.get("/api/messages")
        assert stored.status_code == 200 and key not in stored.text                        # nothing stored
