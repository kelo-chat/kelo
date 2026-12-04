"""A name that does not resolve is an outage the server waits out, not a refusal (keyring_service.py, netguard.py, docs/keyring.md).
The server, the REAL key container and the real chat path together; only the provider is fake. Red on main: DNS failures answer
403 address_refused, so a chat turn ends with a plain error and an unattended task fails instead of waiting."""

import asyncio
import socket
import sys
import time
from pathlib import Path

import httpx

from assistant import keyring_service
from assistant.server import create_app

sys.path.insert(0, str(Path(__file__).parent))
from test_keyring_e2e import SECRET, TOKEN, Provider  # noqa: E402
from test_server import AUTH, Running, follow, settings  # noqa: E402

MODEL_DOWN = "The AI model connection dropped, so I stopped"


def flaky(state):
    """The name resolves to state["ip"], or does not resolve at all while state["ip"] is None."""
    def resolve(host, port, *a):
        if state["ip"] is None:
            raise socket.gaierror(socket.EAI_NONAME, "Name or service not known")
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (state["ip"], port))]
    return resolve


def chat_calls(provider):
    return [q for q in provider.seen if q.url.path.endswith("/chat/completions")]


async def until_text(c, text, tries=300):
    for _ in range(tries):
        msgs = (await c.get("/api/messages")).json()
        if msgs and msgs[-1]["content"] == text:
            return msgs
        await asyncio.sleep(0.02)
    raise AssertionError(f"never ended with {text!r}")


async def test_a_name_that_does_not_resolve_is_an_outage_the_chat_waits_out_and_a_private_address_is_still_refused(monkeypatch, tmp_path):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    state = {"ip": None}
    provider = Provider()
    ring = keyring_service.create_app(str(tmp_path / "ring"), TOKEN, resolver=flaky(state), transport=httpx.MockTransport(provider))
    app = create_app(settings(keyring_url="http://keyring:9500", keyring_token=TOKEN, db_path=str(tmp_path / "s.db")), tools=[],
                     keyring_transport=httpx.ASGITransport(app=ring))
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH, timeout=30) as c:
        assert await app.state.appctx.keyring.unlock()
        assert (await c.put("/api/providers/openai/key", json={"api_key": SECRET})).json() == {"ok": True}
        await c.put("/api/profile", json={"provider": "openai", "model": "gpt-x"})

        # 1. the name does not resolve: the chat turn stops with the "connection dropped" line and a Continue button, and waits
        events = await follow(c, (await c.post("/api/turns", json={"text": "hi"})).json()["id"])
        assert not any(e.get("type") == "error" for e in events)
        msgs = (await c.get("/api/messages")).json()
        assert msgs[-1]["content"] == MODEL_DOWN
        assert msgs[-1]["replies"]["questions"] == [{"question": "", "options": ["Continue"]}]
        tasks = (await c.get("/api/tasks")).json()["items"]
        assert tasks[0]["status"] == "waiting_model"

        # 2. the name resolves again: the waiting turn goes on by itself once the model check passes
        state["ip"] = "93.184.216.34"
        assert await app.state.model_wait_tick(time.time() + 61) == {tasks[0]["id"]: "resumed"}
        await until_text(c, "hello through the keyring")
        assert chat_calls(provider) and chat_calls(provider)[-1].headers["authorization"] == f"Bearer {SECRET}"

        # 3. a private address is still refused at once: an error, no waiting, the provider never sees a call
        state["ip"] = "10.0.0.5"
        before = len(chat_calls(provider))
        events = await follow(c, (await c.post("/api/turns", json={"text": "again"})).json()["id"])
        assert any(e.get("type") == "error" and e.get("code") == "failed" for e in events)
        assert len(chat_calls(provider)) == before
        tasks = (await c.get("/api/tasks")).json()["items"]
        assert not any(t["status"] == "waiting_model" for t in tasks)


async def test_the_model_list_shows_the_last_good_one_while_the_name_does_not_resolve(tmp_path):
    state = {"ip": "93.184.216.34"}
    provider = Provider()
    ring = keyring_service.create_app(str(tmp_path / "ring"), TOKEN, resolver=flaky(state), transport=httpx.MockTransport(provider))
    app = create_app(settings(keyring_url="http://keyring:9500", keyring_token=TOKEN, db_path=str(tmp_path / "s.db")), tools=[],
                     keyring_transport=httpx.ASGITransport(app=ring))
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH, timeout=30) as c:
        assert await app.state.appctx.keyring.unlock()
        await c.put("/api/providers/openai/key", json={"api_key": SECRET})
        assert (await c.get("/api/models", params={"provider": "openai"})).json()["models"] == ["gpt-x"]
        state["ip"] = None
        r = await c.get("/api/models", params={"provider": "openai", "refresh": True})
        assert r.status_code == 200 and r.json()["models"] == ["gpt-x"]
