"""A route that needs sign-in checks the caller before it takes the request body from the connection (api/auth_first.py).

FastAPI reads and parses a typed body (a pydantic model) before it solves the route's dependencies, so without AuthBeforeBody a
stranger could make the server wait for, and hold, a body of any size before require_auth refused it. These tests keep:
every signed-in route with a body refuses a stranger before reading a byte of it; a big announced body gets its 401 at once over a
real socket; signed-in calls, public routes and KE2E calls work as before; and the list of public routes changes only on purpose."""

import asyncio
import base64
import json
import re

import httpx
import pytest
from fastapi import Depends, FastAPI, Request
from pydantic import BaseModel

from assistant import e2e
from assistant.api import e2e_gate
from assistant.api import operator as operator_api
from assistant.api.auth import AuthGuard
from assistant.api.auth_first import PUBLIC_BODY_MAX, AuthBeforeBody, route_guards
from assistant.server import Settings, create_app
from assistant.site_only import SiteRoutes

from e2e_client import E2EClient
from test_devices import add_phone, bearer
from test_server import AUTH, TOKEN, Running, scripted

# Every route without a sign-in check (AuthGuard dependency), by (kind, methods, path). A new public route must be added here on
# purpose: it can then be called by anyone, and a typed body on it is read before anything else (see the brief's table).
PUBLIC = {
    ("http", ("GET",), "/healthz"),
    ("http", ("GET",), "/shared/{token}"),
    ("http", ("GET",), "/api/connectors/icons/{name}.png"),
    ("http", ("GET",), "/oauth/relay"),
    ("http", ("GET",), "/oauth/client-metadata.json"),
    ("http", ("GET",), "/oauth/callback"),
    ("http", ("GET",), "/broker/google/client"),
    ("http", ("POST",), "/broker/google/exchange"),
    ("http", ("POST",), "/broker/google/refresh"),
    ("http", ("GET",), "/broker/github/client"),
    ("http", ("POST",), "/broker/github/exchange"),
    ("http", ("POST",), "/broker/github/refresh"),
    ("http", ("GET",), "/broker/tunnel/check"),
    ("http", ("POST",), "/broker/tunnel/claim"),
    ("http", ("POST",), "/broker/tunnel/release"),
    ("http", ("GET",), "/broker/push/status"),
    ("http", ("POST",), "/broker/push/send"),
    ("http", ("POST",), "/broker/push/live"),
    ("http", ("POST",), "/broker/reports"),
    ("http", ("POST",), "/broker/beta"),
    ("http", ("POST",), "/broker/beta/status"),
    ("http", ("POST",), "/api/pair"),
    ("http", ("GET",), "/api/e2e/info"),
    ("http", ("GET",), "/"),
    ("http", ("GET",), "/install"),
    ("http", ("GET",), "/install.sh"),
    ("http", ("GET",), "/install.ps1"),
    ("http", ("GET",), "/install-windows.ps1"),
    ("http", ("GET",), "/privacy"),
    ("http", ("GET",), "/support"),
    ("http", ("GET",), "/download"),
    ("http", ("GET",), "/tester"),
    ("http", ("POST",), "/tester"),
    ("http", ("GET", "HEAD"), "/download/latest.json"),
    ("http", ("GET", "HEAD"), "/download/notices.json"),
    ("http", ("GET", "HEAD"), "/download/{platform}"),
    ("http", ("GET", "HEAD"), "/downloads/{platform}"),
    ("http", ("GET", "HEAD"), "/download/{platform}/{name}"),
    ("http", ("GET",), "/assets/{name:path}"),
    # WebSockets sign in inside the handler (first message / auth_failed), they have no request body
    ("websocket", (), "/api/turns/{turn_id}/ws"),
    ("websocket", (), "/api/browser/sessions/{key}/live"),
    ("websocket", (), "/api/browser/sessions/{key}/vnc"),
}


def full_app(tmp_path, **kw):
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    return create_app(Settings(token=TOKEN, provider="p", model="m", cdp_host=None, db_path=str(tmp_path / "state" / "s.db"),
                               home_dir=str(home), scheduler=False), tools=None, stream_fn=scripted(), **kw)


def minimal_app():
    return create_app(Settings(token=TOKEN, cdp_host=None), tools=[])


# The other kinds of copy: the same create_app, built from the copy's environment at start-up (server.app_factory ->
# Settings.from_env). ASSISTANT_SITE_ONLY: settings.py _site_only_settings + the SiteOnlyGate allowlist (site_only.py), outermost;
# ASSISTANT_REVIEW_MODE: review.py, AuthGuard(review_mode=True).
COPIES = {"server": {}, "site": {"ASSISTANT_SITE_ONLY": "1"}, "review": {"ASSISTANT_REVIEW_MODE": "1"}}


def copy_app(tmp_path, copy):
    env = {"ASSISTANT_TOKEN": TOKEN, "ASSISTANT_HOME": str(tmp_path / copy), "BROWSER_CDP_HOST": "", **COPIES[copy]}
    return create_app(Settings.from_env(env), tools=None, stream_fn=scripted())


def routes(app):
    """(kind, methods, path, the route object FastAPI puts in scope["route"]) for every route, inside included routers too."""
    from fastapi.routing import APIRoute, APIWebSocketRoute, _EffectiveRouteContext, _IncludedRouter

    def walk(items):
        for r in items:
            if isinstance(r, _IncludedRouter):
                yield from walk(r.effective_candidates())
                continue
            path = r.path
            if isinstance(r, _EffectiveRouteContext):
                if isinstance(r.original_route, APIWebSocketRoute):
                    path = r.starlette_route.path
                r = r.original_route
            if isinstance(r, APIRoute):
                yield "http", tuple(sorted(r.methods or ())), path, r
            elif isinstance(r, APIWebSocketRoute):
                yield "websocket", (), path, r
            else:
                yield type(r).__name__, (), path, r
    return list(walk(app.router.routes))


@pytest.mark.parametrize("build", ["minimal", "full", *COPIES])
def test_every_route_without_a_sign_in_check_is_on_the_public_list(tmp_path, build):
    app = minimal_app() if build == "minimal" else full_app(tmp_path) if build == "full" else copy_app(tmp_path, build)
    public = {(kind, methods, path) for kind, methods, path, r in routes(app) if not route_guards(r)}
    assert public - PUBLIC == set(), "a route without a sign-in check: give it require_auth, or add it to PUBLIC on purpose"
    assert PUBLIC - public == set(), "a route on PUBLIC has a sign-in check now (or is gone): take it off the list"


def fill(path):
    return re.sub(r"\{[^}]+\}", "x", path)


async def asgi_call(app, method, path, headers, chunks, client):
    """One HTTP request straight into the ASGI app. Returns (status, how many body chunks the app took)."""
    taken = 0

    async def receive():
        nonlocal taken
        if taken < len(chunks):
            taken += 1
            return {"type": "http.request", "body": chunks[taken - 1], "more_body": taken < len(chunks)}
        await asyncio.Event().wait()          # the caller never hangs up in this test

    sent = []

    async def send(msg):
        sent.append(msg)

    scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": method, "scheme": "http", "path": path,
             "raw_path": path.encode(), "query_string": b"", "root_path": "", "client": (client, 50000), "server": ("kelo", 80),
             "headers": [(b"host", b"kelo"), (b"content-type", b"application/json"), *headers]}
    await asyncio.wait_for(app(scope, receive, send), 5)
    return next(m for m in sent if m["type"] == "http.response.start")["status"], taken


@pytest.mark.parametrize("build", ["full", *COPIES])
async def test_every_signed_in_route_with_a_body_refuses_a_stranger_before_reading_it(tmp_path, build):
    app = full_app(tmp_path) if build == "full" else copy_app(tmp_path, build)
    served = SiteRoutes().allowed if build == "site" else (lambda method, path: True)   # a site copy answers the rest 404 itself
    checked = 0
    for i, (kind, methods, path, r) in enumerate(routes(app)):
        if kind != "http" or not getattr(r, "body_field", None) or not route_guards(r) or not served(methods[0], fill(path)):
            continue
        for j, auth in enumerate(([], [(b"authorization", b"Bearer not-a-token")])):
            status, taken = await asgi_call(app, methods[0], fill(path), auth, [b"{}"], client=f"10.{i // 250}.{i % 250}.{j + 1}")
            assert (status, taken) == (401, 0), (methods, path, auth)
        checked += 1
    assert checked > (0 if build == "site" else 50)     # the sample is the whole route table (a site copy: what it serves)


@pytest.mark.parametrize("method,path", [("POST", "/api/chat"), ("POST", "/api/files/library/x/share"), ("POST", "/api/devices/codes"),
                                         ("PUT", "/api/server-update/settings")])
async def test_a_stranger_announcing_a_huge_body_gets_401_at_once(tmp_path, method, path):
    """The case that was found: 1 GB announced, a little sent. The answer comes while the rest is still unsent."""
    async with Running(full_app(tmp_path)) as srv:
        for auth in (b"", b"Authorization: Bearer not-a-token\r\n"):
            reader, writer = await asyncio.open_connection("127.0.0.1", srv.port)
            try:
                writer.write(method.encode() + b" " + path.encode() + b" HTTP/1.1\r\nHost: kelo\r\n" + auth +
                             b"Content-Type: application/json\r\nContent-Length: " + str(1 << 30).encode() + b"\r\n\r\n")
                writer.write(b'{"messages": [' + b'{"role": "user", "content": "x"},' * 20000)
                await writer.drain()
                status = await asyncio.wait_for(reader.readline(), 5)
                assert status.split(b" ")[1] == b"401", (path, auth, status)
            finally:
                writer.close()


async def test_signed_in_calls_with_a_body_work_as_before(tmp_path):
    async with Running(full_app(tmp_path)) as srv, httpx.AsyncClient(base_url=srv.url) as c:
        r = await c.put("/api/profile", json={"agent_name": "Kelo"}, headers=AUTH)               # the access key
        assert r.status_code == 200, r.text
        _, paired = await add_phone(c)
        phone = bearer(paired.json()["token"])
        r = await c.put("/api/profile", json={"agent_name": "Kelo2"}, headers=phone)              # a paired device
        assert r.status_code == 200, r.text
        assert (await c.get("/api/profile", headers=phone)).json()["agent_name"] == "Kelo2"
        r = await c.post("/api/devices/codes", json={"label": "r"}, headers=phone)                 # signed in, but not the access key
        assert r.status_code == 403
        r = await c.put("/api/profile", json={"agent_name": 5}, headers=AUTH)                      # the body is still validated
        assert r.status_code == 422


class In(BaseModel):
    text: str


def guarded_app(note_use, store, **kw):
    guard = AuthGuard("k" * 32, store, note_use, **kw)
    app = FastAPI()
    app.add_middleware(AuthBeforeBody)

    @app.post("/typed", dependencies=[Depends(guard.require_auth)])
    async def typed(body: In, request: Request):
        return {"text": body.text, "device": request.state.device_id}

    @app.post("/owner", dependencies=[Depends(guard.require_owner)])
    async def owner(body: In):
        return {"text": body.text}

    @app.put("/raw", dependencies=[Depends(guard.require_auth)])
    async def raw(request: Request):
        return {"n": len(await request.body())}
    return app


class Devices:
    def __init__(self):
        self.marked = []

    def device_for_token(self, value):
        return {"id": "d1", "e2e_only": False} if value == "phone-token" else None

    def set_device_e2e_only(self, device_id):
        self.marked.append(device_id)


async def test_the_check_runs_once_per_request_and_before_the_body():
    """A passed check is remembered for the request: note_use (which also moves the "last used" time the briefing reads) runs once,
    whether the check ran before the body (typed body) or as the dependency (no typed body)."""
    used = []
    app = guarded_app(lambda request: used.append(request.url.path), Devices())
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://kelo") as c:
        r = await c.post("/typed", json={"text": "hi"}, headers={"Authorization": "Bearer phone-token"})
        assert r.json() == {"text": "hi", "device": "d1"} and used == ["/typed"]
        r = await c.post("/owner", json={"text": "hi"}, headers={"Authorization": "Bearer " + "k" * 32})
        assert r.status_code == 200 and used == ["/typed", "/owner"]
        r = await c.put("/raw", content=b"abc", headers={"Authorization": "Bearer phone-token"})
        assert r.json() == {"n": 3} and used == ["/typed", "/owner", "/raw"]
        assert (await c.post("/typed", json={"text": "hi"})).status_code == 401
        assert (await c.post("/typed", json={"text": 1}, headers={"Authorization": "Bearer phone-token"})).status_code == 422
        review = guarded_app(lambda request: None, Devices(), review_mode=True)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=review), base_url="http://kelo") as c:
        r = await c.post("/owner", json={"text": "hi"}, headers={"Authorization": "Bearer phone-token"})
        assert r.status_code == 403                                   # require_owner's own refusal, also before the body


async def test_public_routes_read_their_body_as_before(tmp_path):
    async with Running(full_app(tmp_path)) as srv, httpx.AsyncClient(base_url=srv.url) as c:
        assert (await c.get("/healthz")).json() == {"ok": True}
        assert (await c.get("/api/e2e/info")).status_code == 200
        r = await c.post("/api/pair", json={"code": "n" * 16, "name": "x"})         # no sign-in: the pairing code itself is checked
        assert r.status_code == 400
        code, r = await add_phone(c)
        assert r.status_code == 200 and r.json()["token"]


def pk_of(info):
    return base64.urlsafe_b64decode(info["pk"] + "=" * (-len(info["pk"]) % 4))


async def test_ke2e_calls_with_a_body_work_and_a_stranger_is_refused_inside_the_envelope(tmp_path):
    from test_e2e_wire import call
    async with Running(full_app(tmp_path)) as srv, httpx.AsyncClient(base_url=srv.url, timeout=30) as http:
        client = E2EClient(pk_of((await http.get("/api/e2e/info")).json()))
        head, body, _ = await call(http, client, "PUT", "/api/profile", {"authorization": f"Bearer {TOKEN}",
                                                                        "content-type": "application/json"},
                                   json.dumps({"agent_name": "Sealed"}).encode())
        assert head["s"] == 200, body
        head, body, _ = await call(http, client, "PUT", "/api/profile", {"content-type": "application/json"},
                                   json.dumps({"agent_name": "Stranger"}).encode())
        assert head["s"] == 401
        sealed, frames = client.seal_stream("PUT", "/api/profile", {"authorization": f"Bearer {TOKEN}",
                                                                     "content-type": "application/json"},
                                            json.dumps({"agent_name": "Streamed"}).encode())
        r = await http.post("/e2e", content=sealed.envelope + b"".join(frames), headers={"content-type": e2e.CONTENT_TYPE})
        head, answer = e2e.open_response(sealed.response_key(), r.content)
        assert head["s"] == 200, answer
        assert (await http.get("/api/profile", headers=AUTH)).json()["agent_name"] == "Streamed"


@pytest.mark.skipif(not hasattr(e2e_gate, "StreamedBody"), reason="needs the pull-based 0x02 body of p-phone-data-size (StreamedBody)")
async def test_a_streamed_ke2e_body_of_a_stranger_is_not_read(tmp_path):
    """0x02: the gateway reads body frames only as the route reads its body, and the route checks the caller first: a stranger's
    sealed request costs the envelope head only."""
    app = full_app(tmp_path)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://kelo") as c:
        key_info = (await c.get("/api/e2e/info")).json()
    client = E2EClient(pk_of(key_info))
    sealed, frames = client.seal_stream("POST", "/api/chat", {"content-type": "application/json"},
                                        json.dumps({"messages": [{"role": "user", "content": "x" * (20 * 65536)}]}).encode())
    outer = [sealed.envelope, *frames]
    assert len(outer) > 2
    taken = 0

    async def receive():
        nonlocal taken
        if taken < len(outer):
            taken += 1
            return {"type": "http.request", "body": outer[taken - 1], "more_body": taken < len(outer)}
        await asyncio.Event().wait()

    sent = []

    async def send(msg):
        sent.append(msg)

    scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "POST", "scheme": "http", "path": "/e2e",
             "raw_path": b"/e2e", "query_string": b"", "root_path": "", "client": ("10.9.9.9", 50000), "server": ("kelo", 80),
             "headers": [(b"host", b"kelo"), (b"content-type", e2e.CONTENT_TYPE.encode())]}
    await asyncio.wait_for(app(scope, receive, send), 5)
    head, _ = e2e.open_response(sealed.response_key(), b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body"))
    assert head["s"] == 401
    assert taken == 1                                    # the envelope head only: not one body frame was read


async def test_a_public_route_with_a_typed_body_reads_only_up_to_its_bound(tmp_path):
    async with Running(full_app(tmp_path)) as srv, httpx.AsyncClient(base_url=srv.url) as c:
        code, r = await add_phone(c)
        assert r.status_code == 200                                  # a normal pairing still works
        for path in ("/api/pair", "/broker/google/exchange"):
            for head, chunks in ((b"Content-Length: " + str(1 << 30).encode(), [b"x" * 1000]),
                                 (b"Transfer-Encoding: chunked", [b"4000\r\n" + b"x" * 0x4000 + b"\r\n"] * 5)):
                reader, writer = await asyncio.open_connection("127.0.0.1", srv.port)
                try:
                    writer.write(b"POST " + path.encode() + b" HTTP/1.1\r\nHost: kelo\r\nContent-Type: application/json\r\n" + head +
                                 b"\r\n\r\n" + b"".join(chunks))
                    await writer.drain()
                    status = await asyncio.wait_for(reader.readline(), 5)
                    assert status.split(b" ")[1] == b"413", (path, head, status)
                finally:
                    writer.close()


async def test_the_tester_form_reads_no_more_than_its_size_limit(tmp_path, monkeypatch):
    """POST /tester (api/site.py) is public and reads its form raw: a body with no Content-Length (chunked) is refused once it passes
    the form's limit, not after it was read whole."""
    app = full_app(tmp_path)
    monkeypatch.setattr(app.state.appctx.google_web, "is_broker", lambda: True)
    chunks = [b"email=" + b"x" * 1018] * 64                      # 64 KiB, 1 KiB a piece, no Content-Length
    status, taken = await asgi_call(app, "POST", "/tester", [], chunks, client="10.200.0.1")
    assert status == 413 and taken < len(chunks), taken           # stops at the chunk that passes the limit
    status, taken = await asgi_call(app, "POST", "/tester", [(b"content-length", str(1 << 30).encode())], chunks, client="10.200.0.2")
    assert (status, taken) == (413, 0)                           # an announced size over the limit: refused before any of it


def open_broker_gates(app, monkeypatch):
    """A test copy is no Google sign-in broker and beta requests are closed: open both, so /tester and /broker/beta* reach their body."""
    monkeypatch.setattr(app.state.appctx.google_web, "is_broker", lambda: True)
    monkeypatch.setattr(operator_api, "BETA_REQUESTS_OPEN", True)


# The public relay routes of api/operator.py that read their body raw (a Request, no typed body), with the limit each one keeps.
BROKER_RAW = {"/broker/push/send": "PUSH_BODY_MAX", "/broker/push/live": "PUSH_BODY_MAX", "/broker/reports": "BROKER_REPORT_MAX",
              "/broker/beta": "BETA_BODY_MAX", "/broker/beta/status": "BETA_BODY_MAX"}


@pytest.mark.parametrize("path", BROKER_RAW)
async def test_a_broker_relay_route_reads_no_more_than_its_size_limit(tmp_path, monkeypatch, path):
    """A body with no Content-Length (chunked) is refused at the piece that passes the route's limit, not after it was read whole;
    an announced size over the limit is refused before any of it; a body at the limit is still read."""
    app = full_app(tmp_path)
    open_broker_gates(app, monkeypatch)
    piece = b"x" * 1024
    chunks = [piece] * 160                                       # 160 KiB, more than any of the limits
    status, taken = await asgi_call(app, "POST", path, [], chunks, client="10.202.0.1")
    assert status == 413 and taken < len(chunks), taken
    limit = getattr(operator_api, BROKER_RAW[path])
    assert taken == limit // len(piece) + 1                      # exactly the piece that passes the limit
    status, taken = await asgi_call(app, "POST", path, [(b"content-length", str(1 << 30).encode())], chunks, client="10.202.0.2")
    assert (status, taken) == (413, 0)
    whole, rest = divmod(limit, len(piece))
    at_limit = [piece] * whole + [b"x" * rest]
    status, taken = await asgi_call(app, "POST", path, [], at_limit, client="10.202.0.3")
    assert status != 413 and taken == len(at_limit), status      # the limit itself is unchanged: not JSON, refused for that
    status, taken = await asgi_call(app, "POST", path, [], at_limit + [b"x"], client="10.202.0.4")
    assert status == 413, status


BODY_METHODS = {"POST", "PUT", "PATCH", "DELETE"}


@pytest.mark.parametrize("build", ["full", *COPIES])
async def test_no_public_route_reads_a_whole_oversized_body_before_answering(tmp_path, monkeypatch, build):
    """Every route on PUBLIC that takes a body (POST/PUT/PATCH/DELETE) gets a body four times the largest public limit, in 1 KiB
    pieces with no Content-Length (chunked), and the same with an announced Content-Length of 1 GB. It must answer 413 before it has
    pulled every piece, and before any piece when the size is announced. "Reads everything first" = asgi_call counted every piece
    taken from receive() before the answer started. A new public route with a body that fails here: read it with
    api/body_limit.read_capped (raw Request) or give it a typed body (AuthBeforeBody caps it at PUBLIC_BODY_MAX)."""
    app = full_app(tmp_path) if build == "full" else copy_app(tmp_path, build)
    open_broker_gates(app, monkeypatch)
    served = SiteRoutes().allowed if build == "site" else (lambda method, path: True)   # a site copy answers the rest 404 itself
    with_body = sorted((methods, path) for kind, methods, path, r in routes(app)
                       if kind == "http" and not route_guards(r) and BODY_METHODS & set(methods))
    assert set(with_body) == {(m, p) for k, m, p in PUBLIC if k == "http" and BODY_METHODS & set(m)}   # the walk is the whole list
    chunks = [b"x" * 1024] * (4 * PUBLIC_BODY_MAX // 1024)
    bad, walked = [], 0
    for i, (methods, path) in enumerate(with_body):
        method = next(m for m in methods if m in BODY_METHODS)
        if not served(method, fill(path)):
            continue
        for j, head in enumerate(([], [(b"content-length", str(1 << 30).encode())])):
            status, taken = await asgi_call(app, method, fill(path), head, chunks, client=f"10.203.{i}.{j + 1}")
            if status != 413 or taken >= (len(chunks) if not head else 1):
                bad.append((method, path, "chunked" if not head else "announced", status, f"{taken}/{len(chunks)} pieces read"))
        walked += 1
    assert bad == [], "\n".join(map(str, bad))
    assert walked >= (2 if build == "site" else 12)      # site copy: the relay routes and /tester it serves
