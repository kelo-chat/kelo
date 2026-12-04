"""The sign-in failure limit (api/auth.py): `cf-connecting-ip` decides the client only when the request comes from the copy's own tunnel
connector (ClientAddress), and a correct token is never refused for failures (only a wrong or missing one is)."""

from __future__ import annotations

import httpx
import pytest
from starlette.requests import Request

from assistant.api.auth import TUNNEL_RESOLVE_EVERY, ClientAddress
from assistant.server import create_app
from assistant.settings import TRUSTED_TUNNELS, Settings

from test_server import AUTH, TOKEN, Running, scripted, settings


def req(peer, header=None):
    scope = {"type": "http", "client": (peer, 1234), "headers": [(b"cf-connecting-ip", header.encode())] if header else []}
    return Request(scope)


def never(names):
    raise AssertionError("no lookup expected")


# ---------------------------------------------------------------------------------------------------------- the address rule
def test_the_header_counts_only_from_a_trusted_tunnel():
    a = ClientAddress(["cloudflared"], resolve=lambda names: {"172.18.0.5"})
    a.wait()
    assert a.of(req("172.18.0.5", "203.0.113.7")) == "203.0.113.7"                    # the tunnel connector
    assert a.of(req("172.18.0.9", "203.0.113.7")) == "172.18.0.9"                     # another container (Caddy): its peer counts
    assert a.of(req("192.168.0.20", "203.0.113.7")) == "192.168.0.20"                 # a LAN client
    assert a.of(req("127.0.0.1", "203.0.113.7")) == "127.0.0.1"                       # loopback is not trusted by default
    assert a.of(req("172.18.0.5", "not-an-ip")) == "172.18.0.5"                       # a trusted peer with a header that is no address
    assert a.of(req("172.18.0.5")) == "172.18.0.5"                                    # no header


def test_literal_addresses_and_networks_in_the_setting_are_trusted_without_lookup():
    a = ClientAddress(["10.0.0.0/8", "127.0.0.1"], resolve=never)
    assert a.of(req("10.1.2.3", "203.0.113.7")) == "203.0.113.7" and a.of(req("127.0.0.1", "203.0.113.8")) == "203.0.113.8"
    assert a.of(req("192.168.1.1", "203.0.113.9")) == "192.168.1.1"


def test_names_are_resolved_again_for_every_request_with_the_header_once_the_window_is_over():
    now, calls = [100.0], []

    def resolve(names):
        calls.append(names)
        return {"172.18.0.5"}
    a = ClientAddress(["cloudflared"], resolve=resolve, clock=lambda: now[0])
    a.wait()
    assert len(calls) == 1                                                            # asked once at the start
    a.of(req("172.18.0.5"))
    a.wait()
    assert len(calls) == 1                                                            # no header: never asks
    a.of(req("172.18.0.5", "203.0.113.7"))
    a.of(req("172.18.0.9", "203.0.113.7"))
    a.wait()
    assert len(calls) == 1                                                            # within the window: the last answer stands
    now[0] += TUNNEL_RESOLVE_EVERY + 1
    a.of(req("172.18.0.5", "203.0.113.7"))                                            # a KNOWN peer with the header asks again too
    a.wait()
    assert len(calls) == 2


def test_a_name_that_does_not_resolve_trusts_nobody():
    a = ClientAddress(["cloudflared"], resolve=lambda names: set())
    a.wait()
    assert a.of(req("172.18.0.5", "203.0.113.7")) == "172.18.0.5"


def test_settings_trusted_proxies_from_env(monkeypatch):
    monkeypatch.setenv("ASSISTANT_TOKEN", "t" * 20)
    monkeypatch.delenv("ASSISTANT_TRUSTED_PROXIES", raising=False)
    assert Settings.from_env().trusted_proxies == TRUSTED_TUNNELS
    monkeypatch.setenv("ASSISTANT_TRUSTED_PROXIES", "a, 10.0.0.1 ,,")
    assert Settings.from_env().trusted_proxies == ("a", "10.0.0.1")
    monkeypatch.setenv("ASSISTANT_TRUSTED_PROXIES", "")
    assert Settings.from_env().trusted_proxies == ()


def test_the_default_names_are_the_compose_tunnel_services():
    import re
    from pathlib import Path
    text = (Path(__file__).resolve().parents[2] / "compose.yml").read_text(encoding="utf-8")
    for name in TRUSTED_TUNNELS:
        block = re.search(rf"^  {re.escape(name)}:\n(.*?)(?=^  \S|\Z)", text, re.S | re.M)
        assert block is not None, f"{name} is no compose service"
        assert re.search(r"networks:\s*\[[^\]]*\bagent\b", block.group(1)), f"{name} is not on the agent network"
    assert "caddy" not in TRUSTED_TUNNELS


# ---------------------------------------------------------------------------------------------------------- a right token passes
LONG = "g" * 60   # as long as a generated key (secrets.token_urlsafe(32) is 43 characters)


async def test_a_right_token_passes_while_its_address_is_blocked(monkeypatch):
    monkeypatch.setattr("assistant.api.auth.AUTH_FAIL_LIMIT", 3)
    app = create_app(Settings(token=LONG, provider="p", model="m", cdp_host=None), tools=[], stream_fn=scripted())
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url) as c:
        device = app.state.store.redeem_pairing(app.state.store.new_pairing(), "phone")[1]
        bad = {"Authorization": "Bearer nope"}
        assert [(await c.get("/api/goals", headers=bad)).status_code for _ in range(4)] == [401, 401, 401, 429]
        assert (await c.get("/api/goals", headers={"Authorization": f"Bearer {LONG}"})).status_code == 200    # a generated-length master token
        assert (await c.get("/api/goals", headers={"Authorization": f"Bearer {device}"})).status_code == 200   # a device token
        assert (await c.get("/api/goals", headers=bad)).status_code == 429                                    # a wrong one is still refused


async def test_failures_from_one_proxy_address_do_not_lock_the_owner_out(monkeypatch):
    monkeypatch.setattr("assistant.api.auth.AUTH_FAIL_LIMIT", 3)
    app = create_app(Settings(token=LONG, provider="p", model="m", cdp_host=None, trusted_proxies=()), tools=[], stream_fn=scripted())
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url) as c:
        bad = {"Authorization": "Bearer nope"}
        codes = [(await c.get("/api/goals", headers={**bad, "CF-Connecting-IP": f"1.1.1.{i}"})).status_code for i in range(5)]
        assert codes == [401, 401, 401, 429, 429]                                                              # the header changes nothing: one peer
        assert (await c.get("/api/goals", headers={"Authorization": f"Bearer {LONG}", "CF-Connecting-IP": "9.9.9.9"})).status_code == 200  # the owner (a generated-length key) is not locked out


async def test_pairing_is_still_throttled_first(monkeypatch):
    monkeypatch.setattr("assistant.api.auth.AUTH_FAIL_LIMIT", 3)
    app = create_app(settings(), tools=[], stream_fn=scripted())
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url) as c:
        for _ in range(3):
            assert (await c.get("/api/goals", headers={"Authorization": "Bearer nope"})).status_code == 401
        code = app.state.store.new_pairing()
        assert (await c.post("/api/pair", json={"code": code, "name": "x"})).status_code == 429               # a blocked address cannot pair, even with a valid code


async def test_operator_link_key_passes_while_blocked(tmp_path, monkeypatch):
    import hashlib
    monkeypatch.setattr("assistant.api.auth.AUTH_FAIL_LIMIT", 3)
    key = "link-" + "k" * 40
    app = create_app(Settings(token=TOKEN, provider="p", model="m", cdp_host=None, db_path=str(tmp_path / "o.db"), site_only=True,
                              operator_link_sha256=hashlib.sha256(key.encode()).hexdigest(), public_url="https://site.example",
                              oauth_broker="https://site.example"), tools=[], stream_fn=scripted())
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url) as c:
        for _ in range(3):
            assert (await c.get("/api/operator/beta", headers={"Authorization": "Bearer nope"})).status_code == 401
        assert (await c.get("/api/operator/beta", headers={"Authorization": f"Bearer {key}"})).status_code == 200      # the right link key is not refused
        assert (await c.get("/api/operator/beta", headers={"Authorization": "Bearer wrong"})).status_code == 429


# ---------------------------------------------------------------------------------------------------------- the name-claim address
def test_the_name_claim_address_follows_the_same_tunnel_rule():
    from assistant.api.operator import claim_ip
    a = ClientAddress(["cloudflared"], resolve=lambda names: {"172.18.0.5"})
    a.wait()
    assert claim_ip(req("172.18.0.5", "203.0.113.7"), a.of) == "203.0.113.7"                         # the tunnel connector
    assert claim_ip(req("172.18.0.3", "203.0.113.7"), a.of) == "172.18.0.3"                          # another container: its own address
    assert claim_ip(req("8.8.4.4", "203.0.113.7"), a.of) == "8.8.4.4"
    assert claim_ip(req("172.18.0.5", "2001:db8:1:2:3:4:5:6"), a.of) == "2001:db8:1:2::/64"           # IPv6 still counts by its /64


# ---------------------------------------------------------------------------------------------------------- Revision 1 (Kelo Bot's review)
async def test_a_short_chosen_master_token_is_checked_only_when_the_address_is_not_blocked(monkeypatch):
    """S1: while blocked, a guess is never answered yes or no: only tokens that cannot be guessed (generated length) pass."""
    monkeypatch.setattr("assistant.api.auth.AUTH_FAIL_LIMIT", 3)
    short = "s" * 20
    app = create_app(Settings(token=short, provider="p", model="m", cdp_host=None), tools=[], stream_fn=scripted())
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url) as c:
        device = app.state.store.redeem_pairing(app.state.store.new_pairing(), "phone")[1]
        assert (await c.get("/api/goals", headers={"Authorization": f"Bearer {short}"})).status_code == 200      # not blocked: as before
        for _ in range(3):
            assert (await c.get("/api/goals", headers={"Authorization": "Bearer nope"})).status_code == 401
        assert (await c.get("/api/goals", headers={"Authorization": f"Bearer {short}"})).status_code == 429     # blocked: no yes/no answer
        assert (await c.get("/api/goals", headers={"Authorization": f"Bearer {device}"})).status_code == 200    # a device token cannot be guessed
        assert (await c.get("/api/goals", headers={"Authorization": f"Bearer {short}x"})).status_code == 429    # a wrong guess answers the same


def test_the_length_that_may_pass_is_the_length_of_a_generated_key():
    import secrets
    from assistant.api.auth import UNGUESSABLE_LENGTH
    assert UNGUESSABLE_LENGTH == len(secrets.token_urlsafe(32))


async def test_the_operator_link_key_passes_while_blocked_even_beside_a_short_master(tmp_path, monkeypatch):
    import hashlib
    monkeypatch.setattr("assistant.api.auth.AUTH_FAIL_LIMIT", 3)
    key = "link-" + "k" * 40
    app = create_app(Settings(token="s" * 20, provider="p", model="m", cdp_host=None, db_path=str(tmp_path / "o.db"), site_only=True,
                              operator_link_sha256=hashlib.sha256(key.encode()).hexdigest(), public_url="https://site.example",
                              oauth_broker="https://site.example"), tools=[], stream_fn=scripted())
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url) as c:
        for _ in range(3):
            await c.get("/api/operator/beta", headers={"Authorization": "Bearer nope"})
        assert (await c.get("/api/operator/beta", headers={"Authorization": f"Bearer {key}"})).status_code == 200


async def test_a_success_is_never_counted_as_a_failure(monkeypatch):
    monkeypatch.setattr("assistant.api.auth.AUTH_FAIL_LIMIT", 3)
    app = create_app(Settings(token=LONG, provider="p", model="m", cdp_host=None), tools=[], stream_fn=scripted())
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url) as c:
        for _ in range(10):
            assert (await c.get("/api/goals", headers={"Authorization": f"Bearer {LONG}"})).status_code == 200
        assert (await c.get("/api/goals", headers={"Authorization": "Bearer nope"})).status_code == 401      # still not blocked after ten successes


async def test_a_failure_while_blocked_does_not_extend_the_block(monkeypatch):
    from assistant.api import auth as auth_mod
    monkeypatch.setattr(auth_mod, "AUTH_FAIL_LIMIT", 3)
    now = [1000.0]
    import time as real_time
    import types
    clock = types.SimpleNamespace(**{k: getattr(real_time, k) for k in dir(real_time) if not k.startswith("_")}) 
    clock.monotonic = lambda: now[0]
    monkeypatch.setattr(auth_mod, "time", clock)                        # only the limiter's clock (the event loop keeps the real one)
    app = create_app(Settings(token=LONG, provider="p", model="m", cdp_host=None), tools=[], stream_fn=scripted())
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url) as c:
        for _ in range(3):
            assert (await c.get("/api/goals", headers={"Authorization": "Bearer nope"})).status_code == 401
        now[0] += auth_mod.AUTH_FAIL_WINDOW - 1
        for _ in range(3):
            assert (await c.get("/api/goals", headers={"Authorization": "Bearer nope"})).status_code == 429   # blocked, and not counted
        now[0] += 2                                                                                          # the first three are now old
        assert (await c.get("/api/goals", headers={"Authorization": "Bearer nope"})).status_code == 401       # no longer blocked


def test_x_forwarded_for_and_garbage_headers_are_never_believed():
    a = ClientAddress(["cloudflared"], resolve=lambda names: {"172.18.0.5"})
    a.wait()
    scope = {"type": "http", "client": ("172.18.0.5", 1), "headers": [(b"x-forwarded-for", b"9.9.9.9"), (b"x-real-ip", b"8.8.8.8")]}
    assert a.of(Request(scope)) == "172.18.0.5"                                       # only cf-connecting-ip from the tunnel counts
    for garbage in ("", " ", "1.2.3.4, 5.6.7.8", "x" * 5000, "999.1.1.1", "1.2.3.4\x00", "<script>", "::ffff:1.2.3.4:80"):
        got = a.of(req("172.18.0.5", garbage))
        assert got == "172.18.0.5" or got.count(".") == 3 or ":" in got                # an address, or the peer: never the garbage itself
        assert len(got) < 100
    assert a.of(Request({"type": "http", "client": None, "headers": []})) == "?"      # no peer at all


def test_the_inner_request_of_the_e2e_routes_counts_by_the_outer_peer_not_a_header_it_carries():
    from assistant import e2e
    from assistant.api.e2e_gate import inner_scope
    a = ClientAddress(["cloudflared"], resolve=lambda names: {"172.18.0.5"})
    a.wait()
    inner = e2e.InnerRequest(method="GET", path="/api/goals", headers={"cf-connecting-ip": "9.9.9.9"}, ts=0, nonce=b"", body=b"")
    outer = {"type": "http", "client": ("203.0.113.9", 1), "headers": [(b"cf-connecting-ip", b"1.2.3.4")]}
    assert a.of(Request(inner_scope(outer, inner, "kid"))) == "203.0.113.9"           # an untrusted peer: nothing it writes is believed
    via_tunnel = {**outer, "client": ("172.18.0.5", 1)}
    assert a.of(Request(inner_scope(via_tunnel, inner, "kid"))) == "1.2.3.4"           # from the tunnel: the OUTER header, never the sealed inner one


def test_a_recycled_tunnel_address_stops_being_trusted_and_the_new_one_is(monkeypatch):
    """S2: the tunnel container was recreated; its old address now belongs to another container."""
    now, table = [0.0], {"names": {"172.18.0.5"}}
    a = ClientAddress(["cloudflared"], resolve=lambda names: set(table["names"]), clock=lambda: now[0])
    a.wait()
    assert a.of(req("172.18.0.5", "1.2.3.4")) == "1.2.3.4"
    table["names"] = {"172.18.0.7"}                                                   # recreated: a new address, the old one recycled
    now[0] += TUNNEL_RESOLVE_EVERY + 1
    a.of(req("172.18.0.5", "1.2.3.4"))                                                # the request that finds the set old asks again, off the loop
    a.wait()
    assert a.of(req("172.18.0.5", "6.6.6.6")) == "172.18.0.5"                         # the recycled address is a plain peer now
    assert a.of(req("172.18.0.7", "1.2.3.4")) == "1.2.3.4"                            # the new one is the tunnel


def test_the_old_set_is_served_only_until_the_new_one_arrives_and_a_slow_lookup_blocks_nobody():
    import threading
    now, gate = [0.0], threading.Event()
    calls = []

    def slow(names):
        calls.append(1)
        if len(calls) > 1:
            gate.wait(5)
        return {"172.18.0.5"}
    a = ClientAddress(["cloudflared"], resolve=slow, clock=lambda: now[0])
    a.wait()
    now[0] += TUNNEL_RESOLVE_EVERY + 1
    assert a.of(req("172.18.0.5", "1.2.3.4")) == "1.2.3.4"                            # served from the old set at once, the lookup runs in a thread
    assert a.of(req("172.18.0.5", "1.2.3.4")) == "1.2.3.4" and len(calls) == 2         # one lookup at a time
    gate.set()
    a.wait()
