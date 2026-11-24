"""KE2E wired in front of the app, end to end: a real server (uvicorn), a recording TCP proxy in the middle (standing in for
Cloudflare or anyone on the path) and the reference client (server/tests/e2e_client.py). The proxy's record must never hold a token, a
pairing code, a request body or an answer. Also: pairing with the key in the link, e2e-only devices, the top-level error code,
sealed clock and replay errors, streamed answers (SSE), streamed uploads (0x02), and the WebSocket gateway."""

import asyncio
import base64
import json
import time
from urllib.parse import urlsplit

import httpx
import pytest
from fastapi import FastAPI, WebSocket
from fastapi.testclient import TestClient

from assistant import e2e
from assistant.api.e2e_gate import E2EGateway
from assistant.providers import Done, TextDelta
from assistant.server import Settings, create_app

from e2e_client import E2EClient
from test_server import AUTH, TOKEN, Running

SECRET_TEXT = "what should I cook with the green apples tonight"
SECRET_REPLY = "bake them into a crumble with cinnamon"
SECRET_FILE = b"%PDF-1.4\n% file-secret-c4e2\n" + b"x" * 200_000


class Recorder:
    """A TCP proxy that keeps every byte it passes, both ways."""

    def __init__(self, upstream_port: int):
        self.upstream_port = upstream_port
        self.seen = bytearray()

    async def __aenter__(self):
        self.server = await asyncio.start_server(self._conn, "127.0.0.1", 0)
        self.port = self.server.sockets[0].getsockname()[1]
        self.url = f"http://127.0.0.1:{self.port}"
        return self

    async def __aexit__(self, *exc):
        self.server.close()
        await self.server.wait_closed()

    async def _conn(self, reader, writer):
        up_r, up_w = await asyncio.open_connection("127.0.0.1", self.upstream_port)

        async def pipe(src, dst):
            try:
                while data := await src.read(65536):
                    self.seen += data
                    dst.write(data)
                    await dst.drain()
            except (ConnectionError, asyncio.CancelledError):
                pass
            finally:
                dst.close()

        await asyncio.gather(pipe(reader, up_w), pipe(up_r, writer))

    def holds(self, text: str | bytes) -> bool:
        b = text.encode() if isinstance(text, str) else text
        return b in self.seen


def app_for(tmp_path, stream_fn=None, **kw):
    async def reply(provider, request, **kw):
        yield TextDelta(SECRET_REPLY)
        yield Done("stop")
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    return create_app(Settings(token=TOKEN, provider="p", model="m", cdp_host=None, db_path=str(tmp_path / "state" / "s.db"),
                               home_dir=str(home)), tools=[], stream_fn=stream_fn or reply, **kw)


async def call(http, client: E2EClient, method, path, headers=None, body=b"", **kw):
    """One KE2E call over httpx, the answer read as it streams. Returns (head, body, frames)."""
    sealed = client.seal(method, path, headers, body, **kw)
    async with http.stream("POST", "/e2e", content=sealed.envelope, headers={"content-type": e2e.CONTENT_TYPE}) as r:
        if r.status_code != 200:
            return {"s": r.status_code, "plain": True, "h": dict(r.headers)}, await r.aread(), []
        assert r.headers["content-type"] == e2e.CONTENT_TYPE and r.headers["cache-control"] == "no-store"
        frames = []
        async for chunk in r.aiter_raw():
            frames += sealed.opener.feed(chunk)
        sealed.opener.close()
    return sealed.opener.head, b"".join(frames[1:]), frames


async def test_pairing_and_calls_cross_the_path_only_as_ciphertext(tmp_path):
    app = app_for(tmp_path)
    async with Running(app) as srv, Recorder(srv.port) as proxy, httpx.AsyncClient(base_url=proxy.url, timeout=30) as http:
        info = (await http.get("/api/e2e/info")).json()           # plaintext on purpose (1.5)
        pk = base64.urlsafe_b64decode(info["pk"] + "=" * (-len(info["pk"]) % 4))
        client = E2EClient(pk)
        assert info["kid"] == client.kid.hex() and info["fingerprint"] == client.fingerprint

        # the owner's tool asks for a pairing link through KE2E; the link carries the key in its fragment
        head, body, _ = await call(http, client, "POST", "/api/devices/pair", {"authorization": f"Bearer {TOKEN}",
                                                                               "content-type": "application/json"},
                                   json.dumps({"origin": "https://kelo.example"}).encode())
        out = json.loads(body)
        assert head["s"] == 200 and out["fingerprint"] == info["fingerprint"]
        frag = dict(p.split("=", 1) for p in urlsplit(out["link"]).fragment.split("&"))
        assert frag["pair"] == out["code"] and frag["k"] == info["pk"]

        # the phone pairs through KE2E with the pinned key, then signs in with its own token
        head, body, _ = await call(http, client, "POST", "/api/pair", {"content-type": "application/json"},
                                   json.dumps({"code": out["code"], "name": "Pixel"}).encode())
        token = json.loads(body)["token"]
        head, body, _ = await call(http, client, "GET", "/api/profile", {"authorization": f"Bearer {token}"})
        assert head["s"] == 200 and "agent_name" in json.loads(body)
        assert head["h"]["x-kelo-server"] and head["h"]["content-type"].startswith("application/json")

        # a streamed reply: the answer arrives frame by frame and never in the clear
        head, body, frames = await call(http, client, "POST", "/api/talk", {"authorization": f"Bearer {token}",
                                                                            "content-type": "application/json"},
                                        json.dumps({"text": SECRET_TEXT}).encode())
        assert head["s"] == 200 and head["h"]["content-type"].startswith("text/event-stream"), body
        assert SECRET_REPLY.encode() in body and len(frames) > 2

        # the device is e2e-only now: its token is refused in plaintext, with the code at the top level (5.10)
        async with httpx.AsyncClient(base_url=srv.url) as direct:   # not through the proxy: this one is plaintext on purpose
            r = await direct.get("/api/profile", headers={"Authorization": f"Bearer {token}"})
            assert r.status_code == 403 and r.json()["code"] == "e2e_required" and r.json()["detail"]["code"] == "e2e_required"
            # the master token is never e2e-only
            assert (await direct.get("/api/profile", headers=AUTH)).status_code == 200
            devices = (await direct.get("/api/devices", headers=AUTH)).json()["devices"]
            assert devices[0]["e2e"] is True

    for secret in (TOKEN, token, out["code"], SECRET_TEXT, SECRET_REPLY, "Pixel", "kelo.example"):
        assert not proxy.holds(secret), secret
    assert not proxy.holds(b"agent_name") and not proxy.holds(b"/api/talk") and not proxy.holds(b"/api/pair\"")
    assert proxy.holds(b"POST /e2e") and proxy.holds(b"/api/e2e/info")   # what stays visible: the outer path


async def test_a_streamed_upload_goes_through_in_frames(tmp_path):
    app = app_for(tmp_path)
    async with Running(app) as srv, Recorder(srv.port) as proxy, httpx.AsyncClient(base_url=proxy.url, timeout=30) as http:
        info = (await http.get("/api/e2e/info")).json()
        client = E2EClient(base64.urlsafe_b64decode(info["pk"] + "=" * (-len(info["pk"]) % 4)))
        sealed, frames = client.seal_stream("PUT", "/api/uploads/report.pdf", {"authorization": f"Bearer {TOKEN}",
                                                                                "content-type": "application/pdf"}, SECRET_FILE)
        assert len(frames) == 4   # 200 KB in 64 KiB frames

        async def body():
            yield sealed.envelope
            for f in frames:
                yield f
        r = await http.post("/e2e", content=body(), headers={"content-type": e2e.CONTENT_TYPE})
        head, answer = e2e.open_response(sealed.response_key(), r.content)
        assert head["s"] == 200, answer
        assert json.loads(answer)["ok"] is True
        assert (tmp_path / "home" / json.loads(answer)["path"]).read_bytes() == SECRET_FILE
    assert not proxy.holds(b"file-secret-c4e2") and not proxy.holds(b"report.pdf")


async def test_errors_before_and_after_the_envelope_opens(tmp_path, monkeypatch):
    # a server that demands 0.9.0, with an android 0.9.x really released (the server ignores a minimum above the record)
    from assistant import version as rv
    from assistant.app_releases import AppReleases
    monkeypatch.setattr(rv, "current", lambda: rv.Release("0.9.3", 15, "0.9.0", "0.9.0"))
    released = AppReleases.parse({p: [{"version": "0.9.3", "build": 600, "channel": "download", "date": "2026-11-13"}]
                                  for p in ("android", "ios", "desktop")})
    app = app_for(tmp_path, app_releases=released)
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, timeout=30) as http:
        info = (await http.get("/api/e2e/info")).json()
        client = E2EClient(base64.urlsafe_b64decode(info["pk"] + "=" * (-len(info["pk"]) % 4)))
        # unknown kid: plaintext 409 with the code at the top level
        sealed = client.seal("GET", "/api/profile", kid=bytes(8))
        r = await http.post("/e2e", content=sealed.envelope, headers={"content-type": e2e.CONTENT_TYPE})
        assert r.status_code == 409 and r.json()["code"] == "e2e_key_changed"
        # does not open: plaintext 400, no detail
        bad = bytearray(client.seal("GET", "/api/profile").envelope)
        bad[-1] ^= 1
        r = await http.post("/e2e", content=bytes(bad), headers={"content-type": e2e.CONTENT_TYPE})
        assert r.status_code == 400 and r.content == b""
        assert (await http.get("/e2e")).status_code == 400
        # an old clock: SEALED 400 {"code": "e2e_clock", "now"} (5.13)
        head, body, _ = await call(http, client, "GET", "/api/profile", {"authorization": f"Bearer {TOKEN}"}, ts=int(time.time()) - 900)
        assert head["s"] == 400 and json.loads(body)["code"] == "e2e_clock" and abs(json.loads(body)["now"] - time.time()) < 5
        # a replay: SEALED 400 {"code": "e2e_replay"}
        sealed = client.seal("GET", "/api/profile", {"authorization": f"Bearer {TOKEN}"})
        for expect in (200, 400):
            r = await http.post("/e2e", content=sealed.envelope, headers={"content-type": e2e.CONTENT_TYPE})
            head, body = e2e.open_response(sealed.response_key(), r.content)
            assert head["s"] == expect
            sealed.opener = e2e.FrameOpener(sealed.response_key())
        assert json.loads(body) == {"code": "e2e_replay"}
        # an app error inside: its own status in frame 0, code at the top level
        head, body, _ = await call(http, client, "GET", "/api/profile")
        assert head["s"] == 401
        # a too old app inside KE2E: 426 from the version check, sealed
        head, body, _ = await call(http, client, "GET", "/api/profile", {"authorization": f"Bearer {TOKEN}",
                                                                         "x-kelo-app": "android/0.0.1+1"})
        assert head["s"] == 426 and json.loads(body)["code"] == "app_too_old"


async def test_rotating_the_key_makes_every_device_pair_again(tmp_path):
    app = app_for(tmp_path)
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, timeout=30) as http:
        old = (await http.get("/api/e2e/info")).json()
        assert (await http.post("/api/e2e/rotate")).status_code == 401
        new = (await http.post("/api/e2e/rotate", headers=AUTH)).json()
        assert new["kid"] != old["kid"] and new["pair_again"] is True
        assert (await http.get("/api/e2e/info")).json()["kid"] == new["kid"]
        client = E2EClient(base64.urlsafe_b64decode(old["pk"] + "=" * (-len(old["pk"]) % 4)))
        r = await http.post("/e2e", content=client.seal("GET", "/api/profile").envelope, headers={"content-type": e2e.CONTENT_TYPE})
        assert r.status_code == 409 and r.json()["code"] == "e2e_key_changed"
    # the key survives a restart: the same file
    assert (tmp_path / "state" / "e2e" / "server.key").exists()
    app2 = app_for(tmp_path)
    async with Running(app2) as srv, httpx.AsyncClient(base_url=srv.url) as http:
        assert (await http.get("/api/e2e/info")).json()["kid"] == new["kid"]


def test_the_websocket_gateway_seals_both_ways_and_sends_a_head_first(tmp_path):
    inner = FastAPI()

    @inner.websocket("/echo")
    async def echo(ws: WebSocket):
        await ws.accept()
        while True:
            msg = await ws.receive()
            if msg["type"] == "websocket.disconnect":
                return
            if msg.get("text") is not None:
                await ws.send_text("echo " + msg["text"])
            else:
                await ws.send_bytes(b"echo " + msg["bytes"])

    @inner.websocket("/refuse")
    async def refuse(ws: WebSocket):
        await ws.close(code=1008)

    key = e2e.ServerKey.load_or_create(tmp_path)
    app = E2EGateway(inner, e2e.E2EServer(key))
    client = E2EClient(key.public_bytes)
    with TestClient(app) as tc:
        sealed = client.seal("GET", "/echo")
        ch = sealed.ws_channel()
        with tc.websocket_connect("/e2e/ws") as ws:
            ws.send_bytes(sealed.envelope)
            assert json.loads(ch.open(ws.receive_bytes())) == {"s": 101, "h": {}}
            ws.send_bytes(ch.seal("hello"))
            assert ch.open(ws.receive_bytes()) == "echo hello"
            ws.send_bytes(ch.seal(b"\xff\xd8jpeg"))
            assert ch.open(ws.receive_bytes()) == b"echo \xff\xd8jpeg"
        # refused by the app: an error head, then 4401
        sealed = client.seal("GET", "/refuse")
        ch = sealed.ws_channel()
        with tc.websocket_connect("/e2e/ws") as ws:
            ws.send_bytes(sealed.envelope)
            assert json.loads(ch.open(ws.receive_bytes()))["s"] == 401
            msg = ws.receive()
            assert msg["type"] == "websocket.close" and msg["code"] == e2e.WS_CLOSE_UNAUTHORIZED
        # unknown kid -> 4409, junk -> 4400
        for env, code in ((client.seal("GET", "/echo", kid=bytes(8)).envelope, e2e.WS_CLOSE_KEY_CHANGED),
                          (b"junk", e2e.WS_CLOSE_BAD_ENVELOPE)):
            with tc.websocket_connect("/e2e/ws") as ws:
                ws.send_bytes(env)
                msg = ws.receive()
                assert msg["type"] == "websocket.close" and msg["code"] == code


def test_the_inner_path_is_decoded_like_any_asgi_path():
    """A path segment with an escaped character (a job's tab "task:w1" sent as task%3Aw1) reaches the route decoded, as it does
    without KE2E (2026-11-11: the live view of a job's tab said "closed" because it looked for "task%3Aw1")."""
    from assistant.api.e2e_gate import inner_scope
    inner = e2e.InnerRequest(method="GET", path="/api/browser/sessions/task%3Aw1/frame?after=0", headers={}, ts=0, nonce=b"", body=b"")
    for ws in (False, True):
        scope = inner_scope({"type": "http", "headers": []}, inner, "kid", ws=ws)
        assert scope["path"] == "/api/browser/sessions/task:w1/frame"
        assert scope["raw_path"] == b"/api/browser/sessions/task%3Aw1/frame" and scope["query_string"] == b"after=0"


def test_the_inner_request_keeps_the_outer_cf_ray():
    """Through Cloudflare the outer POST /e2e carries CF-Ray, and Cloudflare's 100 MB limit applies to that envelope: the inner upload
    must see CF-Ray too, or the server would allow one request of any size and Cloudflare would refuse it (#72). An inner request
    cannot add CF-Ray of its own (only e2e.INNER_HEADERS pass), so a client cannot lower or raise its limit through KE2E."""
    from assistant.api.e2e_gate import inner_scope
    inner = e2e.InnerRequest(method="PUT", path="/api/uploads/a.mp4", headers={}, ts=0, nonce=b"", body=b"")
    scope = inner_scope({"type": "http", "headers": [(b"cf-ray", b"8abc-ICN"), (b"x-other", b"no")]}, inner, "kid")
    names = [k for k, _ in scope["headers"]]
    assert b"cf-ray" in names and b"x-other" not in names
    assert b"cf-ray" not in [k for k, _ in inner_scope({"type": "http", "headers": []}, inner, "kid")["headers"]]


async def test_a_streamed_body_is_taken_in_only_as_the_app_reads_it(tmp_path):
    """0x02 (how the apps send a big phone snapshot): past the envelope head the gateway reads the outer body only when the app asks
    for its next piece. A request the app refuses before reading its body (no valid token) costs the head and nothing more, and a
    slow reader holds the sender back instead of the gateway filling memory ahead of it."""
    key = e2e.ServerKey.load_or_create(tmp_path)
    client = E2EClient(key.public_bytes)
    sealed, frames = client.seal_stream("PUT", "/api/phone/contacts", {"content-type": "application/json"}, b"x" * (20 * 65536))
    outer = [sealed.envelope, *frames]
    taken = 0

    async def receive():
        nonlocal taken
        if taken < len(outer):
            taken += 1
            return {"type": "http.request", "body": outer[taken - 1], "more_body": taken < len(outer)}
        await asyncio.Event().wait()                     # the client never hangs up in this test

    async def refuses_first(scope, receive, send):       # what the app does without a valid token: it answers before reading
        await asyncio.sleep(0.05)                        # (the token check runs in a worker thread)
        await send({"type": "http.response.start", "status": 401, "headers": [(b"content-type", b"application/json")]})
        await send({"type": "http.response.body", "body": b'{"detail": "invalid or missing bearer token"}'})

    sent = []

    async def send(msg):
        sent.append(msg)

    scope = {"type": "http", "method": "POST", "path": "/e2e", "query_string": b"", "headers": []}
    await E2EGateway(refuses_first, e2e.E2EServer(key))(scope, receive, send)
    assert taken == 1                                    # the envelope head only: not one body frame was read
    head, _ = e2e.open_response(sealed.response_key(), b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body"))
    assert head["s"] == 401


async def test_a_streamed_body_reaches_the_app_piece_by_piece_and_whole(tmp_path):
    """The same gateway hands the app every piece in order and then the end, however the outer chunks are cut."""
    key = e2e.ServerKey.load_or_create(tmp_path)
    client = E2EClient(key.public_bytes)
    body = bytes(range(256)) * 1000
    sealed, frames = client.seal_stream("PUT", "/api/phone/contacts", {}, body)
    wire = sealed.envelope + b"".join(frames)
    cuts = [wire[i:i + 7777] for i in range(0, len(wire), 7777)]
    got = bytearray()

    async def receive():
        if cuts:
            piece = cuts.pop(0)
            return {"type": "http.request", "body": piece, "more_body": bool(cuts)}
        return {"type": "http.disconnect"}

    async def reads_all(scope, receive, send):
        while True:
            msg = await receive()
            assert msg["type"] == "http.request"
            got.extend(msg.get("body", b""))
            if not msg.get("more_body"):
                break
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    async def send(msg):
        pass

    scope = {"type": "http", "method": "POST", "path": "/e2e", "query_string": b"", "headers": []}
    await E2EGateway(reads_all, e2e.E2EServer(key))(scope, receive, send)
    assert bytes(got) == body
