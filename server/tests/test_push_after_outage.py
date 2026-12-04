"""After an outage: a wake-up that waited because no outside service could be reached goes out at the first successful outbound call (a
2xx from a public host, or a model's answer), once per phone that had not accepted it. An answer that asks Kelo to wait keeps its wait.

Nothing reaches a real service: Google is FakeGoogle (test_push.py), an outage is a NameUnresolved, every model is a fake stream.
`reach` is imported inside the tests that need it, so on main the other tests fail on their own assertions."""

import asyncio
import json
import logging
import sqlite3
import time
from collections import Counter
from urllib.parse import urlsplit

import httpx

from assistant import netguard
from assistant import push as push_mod
from assistant import server as server_mod
from assistant import usage as usage_meter
from assistant.netguard import NameUnresolved, Reply, fetch
from assistant.providers import ChatRequest, Done, TextDelta
from assistant.push import Apns, Fcm, PushClient, apns_payload
from assistant.store import Store

from test_push import (IPHONE_A, KEY_FILE, PHONE_A, PHONE_B, FakeApple, FakeGoogle, Tick, answering, fcm_error, make_apns, make_app, pair,
                       queued, until)
from test_server import AUTH, Running, follow


class Outage:
    """FakeGoogle that cannot be reached while `down` (no name resolves) or for the phones whose token is in `tokens`."""

    def __init__(self, google):
        self.google, self.down, self.tokens = google, False, set()

    async def fetch(self, method, url, *, allowed_hosts, headers=None, content=None, **kw):
        token = json.loads(content)["message"]["token"] if url.endswith(":send") else None
        if self.down or token in self.tokens:
            raise NameUnresolved(f"could not resolve {urlsplit(url).hostname!r}")
        return await self.google.fetch(method, url, allowed_hosts=allowed_hosts, headers=headers, content=content, **kw)


async def outage_client(tmp_path, outage, clock, phones=((1, PHONE_A),)):
    st = Store(tmp_path / "q.db")
    fcm = Fcm(st, fetcher=outage.fetch, clock=clock)
    await fcm.configure(json.dumps(KEY_FILE))
    client = PushClient(st, fcm, None, fetcher=outage.fetch, clock=clock)
    for dev, tok in phones:
        st._run("INSERT INTO devices(name, token_hash, created_at) VALUES(?,?,0)", (f"p{dev}", f"h{dev}"))
        client.register(dev, tok, "android")
    return st, client


def db_queue(tmp_path, name="a"):
    """push_queue as a separate reader sees it (the server keeps its own connection)."""
    db = sqlite3.connect(tmp_path / f"{name}.db")
    db.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in db.execute("SELECT * FROM push_queue ORDER BY id")]
    finally:
        db.close()


async def test_a_wake_up_parked_while_names_did_not_resolve_goes_out_once_at_the_first_model_answer(tmp_path, monkeypatch):
    google = FakeGoogle()
    outage = Outage(google)
    app = make_app(tmp_path, google, fetcher=outage.fetch, stream_fn=answering("다 했어요."))
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url) as c:
        await c.put("/api/operator/firebase", headers=AUTH, content=json.dumps(KEY_FILE))
        _, phone = await pair(c)
        c.headers.update(phone)
        await c.post("/api/push/register", headers=phone, json={"token": PHONE_A, "platform": "android"})
        outage.down = True
        watched = server_mod.WATCHED_SECONDS
        monkeypatch.setattr("assistant.server.WATCHED_SECONDS", 0.0)
        await c.post("/api/turns", headers=phone, json={"text": "첫 번째"})           # nobody follows: a notification, a push try
        assert await until(lambda: any(r.get("unreached") == 1 for r in db_queue(tmp_path)))
        monkeypatch.setattr("assistant.server.WATCHED_SECONDS", watched)           # the later replies are followed, as in the app
        row = db_queue(tmp_path)[0]
        assert row["tries"] >= 1 and row["send_at"] > time.time()
        parked_id = json.loads(row["data"])["id"]
        assert google.sent == []
        outage.down = False
        await asyncio.sleep(0.05)
        assert google.sent == []                                                     # the back-off holds: no answer has come yet
        # a followed reply: no new notification; its model answer is the first successful outbound call
        await follow(c, (await c.post("/api/turns", headers=phone, json={"text": "두 번째"})).json()["id"])
        assert await until(lambda: len(google.sent) == 1)
        assert google.sent[0]["message"]["data"]["id"] == parked_id      # the wake-up that was parked, ids only
        assert db_queue(tmp_path) == []
        await follow(c, (await c.post("/api/turns", headers=phone, json={"text": "세 번째"})).json()["id"])
        await asyncio.sleep(0.05)
        assert len(google.sent) == 1                                                 # once: a later answer sends nothing more


async def test_a_wake_up_the_service_asked_to_wait_for_keeps_its_wait(tmp_path):
    from assistant import reach

    cases = {
        "retry-after": lambda g: g.custom.__setitem__(PHONE_A, Reply(503, {"content-type": "application/json", "retry-after": "900"},
                                                                     fcm_error(503, "UNAVAILABLE", "UNAVAILABLE").body, False)),
        "rate-limit": lambda g: g.custom.__setitem__(PHONE_A, fcm_error(429, "QUOTA_EXCEEDED", "RESOURCE_EXHAUSTED")),
        "unavailable": lambda g: g.flaky.__setitem__(PHONE_A, 10 ** 6),
    }
    for n, (name, setup) in enumerate(cases.items()):
        google, clock = FakeGoogle(), Tick()
        setup(google)
        st, client = await _queue_client(tmp_path / str(n), google, clock)
        drop = reach.on_reached(client.reached)
        try:
            client.notify({"type": "task_done", "id": "1"})
            await client.drain()
            before = queued(st)[0]
            assert before["send_at"] > clock.t and before.get("unreached") == 0, name
            sent = len(google.sent)
            client.reached()
            reach.reached()
            after = queued(st)[0]
            assert after["send_at"] == before["send_at"], name
            assert len(google.sent) == sent, name
        finally:
            drop()
    # the Retry-After is the wait exactly, as before
    google, clock = FakeGoogle(), Tick()
    cases["retry-after"](google)
    st, client = await _queue_client(tmp_path / "ra", google, clock)
    client.notify({"type": "task_done", "id": "1"})
    await client.drain()
    assert queued(st)[0]["send_at"] - clock.t == 900


async def _queue_client(tmp_path, google, clock):
    tmp_path.mkdir(parents=True, exist_ok=True)
    st = Store(tmp_path / "q.db")
    fcm = Fcm(st, fetcher=google.fetch, clock=clock)
    await fcm.configure(json.dumps(KEY_FILE))
    client = PushClient(st, fcm, None, fetcher=google.fetch, clock=clock)
    st._run("INSERT INTO devices(name, token_hash, created_at) VALUES(?,?,0)", ("p1", "h1"))
    client.register(1, PHONE_A, "android")
    return st, client


async def test_a_phone_that_accepted_is_not_sent_the_wake_up_again(tmp_path):
    from assistant import reach

    google, clock = FakeGoogle(), Tick()
    outage = Outage(google)
    outage.tokens.add(PHONE_B)
    st, client = await outage_client(tmp_path, outage, clock, phones=((1, PHONE_A), (2, PHONE_B)))
    drop = reach.on_reached(client.reached)
    try:
        client.notify({"type": "task_done", "id": "1"})
        await client.drain()
        counts = Counter(m["message"]["token"] for m in google.sent)
        assert counts[PHONE_A] == 1 and counts[PHONE_B] == 0
        assert json.loads(queued(st)[0]["devices"]) == [2]                     # only the phone that did not accept waits
        outage.tokens.clear()
        reach.reached()
        await client.drain()
        counts = Counter(m["message"]["token"] for m in google.sent)
        assert counts[PHONE_B] == 1 and counts[PHONE_A] == 1                   # B gets it once; A's count stays 1
        assert queued(st) == []
    finally:
        drop()


async def test_a_parked_wake_up_survives_a_restart_and_goes_at_the_first_answer(tmp_path):
    google, clock = FakeGoogle(), Tick()
    outage = Outage(google)
    st, first = await outage_client(tmp_path, outage, clock)
    outage.down = True
    first.notify({"type": "task_done", "id": "1"})
    await first.drain()                                                       # no name resolves: parked
    assert queued(st)[0]["unreached"] == 1
    await first.close()
    outage.down = False
    second = PushClient(st, Fcm(st, fetcher=outage.fetch, clock=clock), None, fetcher=outage.fetch, clock=clock)   # a new start
    await second.drain()
    assert google.sent == []                                                  # the back-off holds after the restart
    second.reached()                                                          # the first successful call after it
    await second.drain()
    assert queued(st) == [] and [m["message"]["token"] for m in google.sent] == [PHONE_A]


async def test_only_a_public_answer_or_a_model_answer_counts_as_reached(tmp_path):
    from assistant import reach

    heard: list[int] = []
    drop = reach.on_reached(lambda: heard.append(1))
    try:
        public = lambda host, *a, **k: [(2, 1, 6, "", ("93.184.216.34", 443))]   # noqa: E731 - a public address
        ok = httpx.MockTransport(lambda req: httpx.Response(200, content=b"{}"))
        await fetch("GET", "https://api.example.com/x", allowed_hosts=["api.example.com"], resolver=public, transport=ok)
        assert len(heard) == 1
        for code in (404, 503):
            await fetch("GET", "https://api.example.com/x", allowed_hosts=["api.example.com"], resolver=public,
                        transport=httpx.MockTransport(lambda req, code=code: httpx.Response(code, content=b"{}")))
        assert len(heard) == 1                                                # an answer that is not a success
        await netguard.fetch_local("GET", "http://192.168.1.5:8080/x", origin="http://192.168.1.5:8080",
                                   transport=httpx.MockTransport(lambda req: httpx.Response(200, content=b"{}")))
        assert len(heard) == 1                                                # the owner's own app is not proof of the internet

        async def answers(provider, request, **kw):
            yield TextDelta("네")
            yield Done("stop")

        async def down(provider, request, **kw):
            raise RuntimeError("no connection")
            yield  # noqa: unreachable - makes this a stream

        async def model(name, fn):
            counted = usage_meter.metered(fn, lambda rec: None, lambda: None)()
            async for _ev in counted(name, ChatRequest(model="m", messages=[])):
                pass

        await model("p", answers)
        assert len(heard) == 2                                                # one per model call
        await model("lmstudio", answers)
        await model("custom-home", answers)
        assert len(heard) == 2                                                # owner-typed addresses may be on his own network
        try:
            await model("p", down)
        except RuntimeError:
            pass
        assert len(heard) == 2                                                # a failed call answered nothing
    finally:
        drop()


def test_a_queue_from_before_the_rule_gains_the_column_and_a_parked_row_is_read_at_the_start(tmp_path):   # no loop: nothing is sent
    from assistant.push import Fcm as _Fcm, PushClient as _PushClient

    tmp_path.mkdir(parents=True, exist_ok=True)
    old = sqlite3.connect(tmp_path / "old.db")                 # the queue as it was before this rule (no unreached column)
    old.executescript("""
        CREATE TABLE push_queue (id INTEGER PRIMARY KEY AUTOINCREMENT, data TEXT NOT NULL, devices TEXT NOT NULL, tries INTEGER NOT NULL DEFAULT 0,
            send_at REAL NOT NULL, last_error TEXT NOT NULL DEFAULT '', created_at REAL NOT NULL);
        INSERT INTO push_queue(data, devices, tries, send_at, created_at) VALUES ('{"type": "task_done", "id": "1"}', '[1]', 2, 5000.0, 900.0);
    """)
    old.commit()
    old.close()
    st = Store(tmp_path / "old.db")
    client = _PushClient(st, _Fcm(st), None, clock=lambda: 1000.0)
    assert "unreached" in {r[1] for r in st._db.execute("PRAGMA table_info(push_queue)")}
    row = queued(st)[0]
    assert row["unreached"] == 0 and row["send_at"] == 5000.0 and row["tries"] == 2   # the row keeps its own rows and waits
    client.reached()                                           # nothing parked: the back-off holds
    assert queued(st)[0]["send_at"] == 5000.0
    st._run("UPDATE push_queue SET unreached = 1")             # a parked row, then a start (the flag is read back)
    again = _PushClient(st, _Fcm(st), None, clock=lambda: 1000.0)
    again.reached()
    assert queued(st)[0]["send_at"] == 1000.0


def insert_row(st, data, devices, send_at, unreached=0, tries=1):
    st._run("INSERT INTO push_queue(data, devices, tries, send_at, created_at, last_error, unreached) VALUES(?,?,?,?,?,'',?)",
            (json.dumps(data), json.dumps(devices), tries, send_at, send_at, unreached))


async def test_a_signal_wakes_a_parked_wake_up_once_while_the_service_stays_down(tmp_path):
    from assistant import reach

    google, clock = FakeGoogle(), Tick()
    outage = Outage(google)
    st, client = await outage_client(tmp_path, outage, clock)
    outage.down = True
    drop = reach.on_reached(client.reached)
    try:
        client.notify({"type": "task_done", "id": "1"})
        await client.drain()
        assert queued(st)[0]["tries"] == 1 and queued(st)[0]["unreached"] == 1
        for _ in range(50):                        # 50 successful outside calls while the push service stays down
            reach.reached()
            await client.drain()
        row = queued(st)[0]
        assert row["tries"] == 2                   # one try from the first signal; the other 49 waited for the back-off
        assert row["send_at"] - clock.t <= push_mod.FIRST_WAIT * 4 * (1 + push_mod.JITTER) + 1e-9   # the normal back-off of try 3
        clock.t = row["send_at"]                   # the normal back-off goes on
        await client.drain()
        assert queued(st)[0]["tries"] == 3 and queued(st)[0]["unreached"] == 2
        reach.reached()                            # still no answer: a signal does not wake it again
        await client.drain()
        assert queued(st)[0]["tries"] == 3
        assert google.sent == []
    finally:
        drop()


async def test_a_parked_wake_up_beside_another_phones_retry_after_row_keeps_that_wait(tmp_path):
    from assistant import reach

    google, clock = FakeGoogle(), Tick()
    outage = Outage(google)
    st, _client = await outage_client(tmp_path, outage, clock, phones=((1, PHONE_A), (2, PHONE_B)))
    now = clock.t
    insert_row(st, {"type": "task_done", "id": "1"}, [1], now + 900)                       # phone 1: the service asked to wait
    insert_row(st, {"type": "task_done", "id": "2"}, [2], now + 500, unreached=1)          # phone 2: parked, no answer yet
    client = PushClient(st, Fcm(st, fetcher=outage.fetch, clock=lambda: now), None, fetcher=outage.fetch, clock=lambda: now)   # a start
    drop = reach.on_reached(client.reached)
    try:
        reach.reached()
        rows = {json.loads(r["devices"])[0]: r for r in queued(st)}
        assert rows[1]["send_at"] == now + 900 and rows[1]["unreached"] == 0    # its wait is kept
        assert rows[2]["send_at"] == now and rows[2]["unreached"] == 2          # only the parked one goes now
    finally:
        drop()


async def test_a_row_with_no_key_or_broker_moves_by_first_wait_and_the_sender_yields(tmp_path):
    tmp_path.mkdir(parents=True, exist_ok=True)
    clock = Tick()
    st = Store(tmp_path / "s.db")
    client = PushClient(st, Fcm(st), None, clock=clock)          # no Firebase key, no broker: push is off
    st._run("INSERT INTO devices(name, token_hash, created_at) VALUES(?,?,0)", ("p1", "h1"))
    insert_row(st, {"type": "task_done", "id": "1"}, [1], clock.t - 1)      # due now
    client._kick()
    await asyncio.sleep(0.05)                                    # a sender that spun would never give this back
    assert queued(st)[0]["send_at"] == clock.t + push_mod.FIRST_WAIT
    assert queued(st)[0]["tries"] == 1                           # no try was made, so no try is counted
    await client.close()


async def test_an_apns_attempt_that_gets_an_answer_clears_an_earlier_silence(tmp_path):
    from assistant.netguard import NameUnresolved as _NameUnresolved

    apple = FakeApple()
    apple.flaky[IPHONE_A] = (503, 99)                             # Apple answers "later" every time after the first attempt
    seen = []

    async def fetch(method, url, **kw):
        seen.append(url)
        if len(seen) == 1:
            raise _NameUnresolved("could not resolve 'api.push.apple.com'")   # the first attempt reaches nothing
        return await apple.fetch(method, url, **kw)

    apns = make_apns(tmp_path, apple)
    apns.fetcher = fetch
    s = apns.settings()
    state = {"jwt": apns.provider_token(s), "refreshed": False}
    body = apns_payload({"type": "task_done", "id": "1"})
    got = await apns._one(s, IPHONE_A, "production", body, state, tries=2)
    assert len(seen) == 2
    assert got["retry"] is True and got["error"] == "ServiceUnavailable"
    assert got["unreached"] is False                              # the second attempt answered: the first one's silence does not count


def test_a_listener_failure_is_logged_without_its_text(caplog):
    from assistant import reach

    def leaky():
        raise RuntimeError("token dA1b2C3d4E5:APA91bSECRETSECRET")

    heard = []
    drop_bad = reach.on_reached(leaky)
    drop_ok = reach.on_reached(lambda: heard.append(1))
    try:
        with caplog.at_level(logging.WARNING):
            reach.reached()
    finally:
        drop_bad()
        drop_ok()
    assert heard == [1]                                           # the others still hear it
    assert "reach: a listener failed (RuntimeError)" in caplog.text
    assert "dA1b2C3d4E5" not in caplog.text and "SECRET" not in caplog.text and "Traceback" not in caplog.text
