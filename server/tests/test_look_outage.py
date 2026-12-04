"""The hourly look and the owner's notice of a failing look (outages.py): the first failed look of an outage tells the owner once, the
first look whose model call got through says it works again, a look without a model call proves nothing, a used-up usage limit is a
skipped look and not an outage, a restart is not an outage, and a notice written before a crash is not written twice.
The server, the real key container and the keyring's name check are real; only the provider and the name resolver are fake."""

from __future__ import annotations

import json
import socket
import sys
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
import pytest

from assistant import keyring_service
from assistant.server import create_app

sys.path.insert(0, str(Path(__file__).parent))
from test_keyring_e2e import SECRET, TOKEN, Provider  # noqa: E402
from test_server import AUTH, Running, settings  # noqa: E402

PHONE_A = "dA1b2C3d4E5:APA91bHUN-" + "a" * 140   # the token format test_push.py registers


class LimitProvider(Provider):
    """The provider says the usage limit is used up, with a reset an hour and more away (not a busy answer)."""

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.seen.append(request)
        if request.url.path.endswith("/chat/completions"):
            return httpx.Response(429, headers={"content-type": "application/json", "retry-after": "7200"},
                                  stream=httpx.ByteStream(b'{"error": {"code": "rate_limit_exceeded", "message": "usage limit"}}'))
        return super().__call__(request)


class Look:
    """One running server with the key container in front of it: the look's model calls can be made to fail by name or limit."""

    def __init__(self, app, client, dns, provider):
        self.app, self.c, self.dns, self.provider = app, client, dns, provider

    @property
    def store(self):
        return self.app.state.appctx.store

    async def run(self) -> dict:
        r = await self.c.post("/api/proactive/run")
        assert r.status_code == 200, r.text
        return r.json()

    def say(self, text: str) -> None:
        self.store.add_message("user", text)   # a new message: the look has something new to look at

    def notes(self, kind: str) -> list[dict]:
        return [n for n in self.store._all("SELECT * FROM notifications ORDER BY id") if n["type"] == kind]

    def passes(self) -> list[str]:
        return [r["status"] for r in self.store._all("SELECT status FROM situation_passes ORDER BY id")]

    def outage_meta(self) -> dict:
        raw = self.store.meta("looks_outage") or ""
        return json.loads(raw) if raw else {}


def _resolver(dns: dict):
    def resolve(host, port, *a):
        if dns["down"]:
            raise socket.gaierror(socket.EAI_NONAME, "Name or service not known")
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]
    return resolve


@asynccontextmanager
async def look(tmp_path, monkeypatch, provider=None, weather_fetcher=None, consent=True):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    dns = {"down": False}
    provider = provider or Provider()
    ring = keyring_service.create_app(str(tmp_path / "ring"), TOKEN, resolver=_resolver(dns), transport=httpx.MockTransport(provider))
    app = create_app(settings(keyring_url="http://keyring:9500", keyring_token=TOKEN, db_path=str(tmp_path / "s.db")), tools=[],
                     keyring_transport=httpx.ASGITransport(app=ring), **({"weather_fetcher": weather_fetcher} if weather_fetcher else {}))
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH, timeout=60) as c:
        assert await app.state.appctx.keyring.unlock()
        assert (await c.put("/api/providers/openai/key", json={"api_key": SECRET})).json() == {"ok": True}
        assert (await c.put("/api/profile", json={"provider": "openai", "model": "gpt-x"})).status_code == 200
        if consent:
            assert (await c.put("/api/ai-consent", json={"accepted": True})).status_code == 200
        assert (await c.put("/api/language", json={"language": "ko"})).status_code == 200
        assert (await c.put("/api/proactive", json={"enabled": True, "research": True})).status_code == 200
        code = (await c.post("/api/devices/pair", headers=AUTH, json={})).json()["code"]   # a phone, as test_push.py pairs one
        got = (await c.post("/api/pair", json={"code": code, "name": "phone"})).json()
        phone = {"Authorization": f"Bearer {got['token']}"}
        assert (await c.post("/api/push/register", headers=phone, json={"token": PHONE_A, "platform": "android"})).json()["ok"] is True
        yield Look(app, c, dns, provider)


# ------------------------------------------------------------------------------------------------ the first failed look tells once
async def test_the_first_failed_look_tells_the_owner_once_and_the_first_good_one_says_it_works_again(tmp_path, monkeypatch):
    async with look(tmp_path, monkeypatch) as lk:
        monkeypatch.setattr(lk.app.state.push, "broker", "https://push-broker.invalid")   # push is on when a broker is set (no key here)
        monkeypatch.setattr(lk.app.state.push, "_kick", lambda: None)   # keep the queued push row here to read it (the sender would send it at once)
        lk.dns["down"] = True
        lk.say("회의 자료 정리해 줘")
        assert (await lk.run())["status"] == "failed"
        downs = lk.notes("look_failed")
        assert len(downs) == 1, "the first failed look tells the owner"
        queued = lk.store._all("SELECT data FROM push_queue")
        # the push row: the wire type "storage" (push.py WIRE_TYPES) and the notice's id, never its text
        assert {"type": "storage", "id": str(downs[0]["id"])} in [json.loads(q["data"]) for q in queued], queued
        from assistant import i18n, outages
        assert downs[0]["title"] == i18n.t(outages.LOOK_DOWN_TITLE, lang="ko")
        assert i18n.written_in(downs[0]["body"], "ko"), downs[0]["body"]   # the owner's language, with the time in it
        print("\n[look_failed]", downs[0]["title"], "|", downs[0]["body"])

        for _ in range(2):   # the same outage: further failed looks tell nothing
            lk.say("다른 메일도 봐 줘")
            assert (await lk.run())["status"] == "failed"
        assert len(lk.notes("look_failed")) == 1
        assert lk.outage_meta()["missed"] == 3 and lk.outage_meta()["told"] is True

        lk.dns["down"] = False
        lk.say("이제 됐어?")
        assert (await lk.run())["status"] == "done"
        backs = lk.notes("look_back")
        assert len(backs) == 1 and "3" in backs[0]["body"], backs
        print("\n[look_back]", backs[0]["title"], "|", backs[0]["body"])
        assert lk.outage_meta() == {}                                            # the outage is over

        await lk.run()                                                           # nothing new since the good look: no notice of any kind
        assert len(lk.notes("look_back")) == 1 and len(lk.notes("look_failed")) == 1


async def test_a_new_outage_after_a_good_look_is_told_again(tmp_path, monkeypatch):
    async with look(tmp_path, monkeypatch) as lk:
        lk.dns["down"] = True
        lk.say("첫 번째")
        await lk.run()
        lk.dns["down"] = False
        lk.say("두 번째")
        await lk.run()
        lk.dns["down"] = True
        lk.say("세 번째")
        await lk.run()
        downs = lk.notes("look_failed")
        assert len(downs) == 2 and downs[0]["id"] != downs[1]["id"]
        assert len(lk.notes("look_back")) == 1


# ------------------------------------------------------------------------------------ a look without a model call is no proof
async def test_a_look_with_no_model_call_does_not_end_the_outage(tmp_path, monkeypatch):
    async with look(tmp_path, monkeypatch) as lk:
        lk.dns["down"] = True
        lk.say("회의 일정")
        await lk.run()
        assert lk.outage_meta()                                                  # the outage is open
        lk.dns["down"] = False
        proactive = lk.app.state.appctx.proactive
        monkeypatch.setattr(proactive, "model", lambda: None)   # no model is set: this look calls none (situation.run_pass: no_model)
        lk.say("모델 없이")
        assert (await lk.run())["status"] == "skipped"
        assert lk.outage_meta(), "a look with no model call must not close the outage"
        assert lk.notes("look_back") == []
        monkeypatch.undo()
        lk.say("이제 진짜")
        assert (await lk.run())["status"] == "done"
        assert len(lk.notes("look_back")) == 1


# -------------------------------------------------------------------------------------- a used-up limit is skipped, not an outage
async def test_a_look_stopped_by_the_usage_limit_is_skipped_and_is_no_outage(tmp_path, monkeypatch):
    from assistant import i18n, model_limits
    async with look(tmp_path, monkeypatch, provider=LimitProvider()) as lk:
        lk.say("한도 테스트")
        out = await lk.run()
        assert out["status"] == "skipped", out
        assert lk.passes()[-1] == "skipped", lk.passes()
        assert lk.outage_meta() == {}
        limit_notes = lk.notes("look_failed")   # the limit is told once per limit period, in the limit's own words (not an outage notice)
        assert len(limit_notes) == 1 and limit_notes[0]["title"] == i18n.t(model_limits.USED_UP, lang="ko"), limit_notes
        assert "down" not in limit_notes[0]["title"].lower()
        await lk.run()
        assert lk.passes()[-1] == "skipped" and len(lk.notes("look_failed")) == 1   # once per limit period


async def test_a_restart_is_not_an_outage(tmp_path, monkeypatch):
    """The start-up sweep marks a pass left "running" by a stopped server as failed: no notice, no outage."""
    async with look(tmp_path, monkeypatch) as lk:
        lk.store._run("INSERT INTO situation_passes(at, kind, status, note) VALUES(?, 'send', 'running', '')", (1.0,))
        lk.store._db.commit()
        lk.store._run("UPDATE situation_passes SET status = 'failed', note = 'the server stopped during the pass' WHERE status = 'running'")
        assert lk.notes("look_failed") == [] and lk.outage_meta() == {}


# ----------------------------------------------------------------------------------------- a crash between telling and saving
async def test_a_crash_between_telling_and_saving_does_not_tell_twice(tmp_path, monkeypatch):
    from assistant import activity, outages
    from assistant.netguard import NameUnresolved

    async with look(tmp_path, monkeypatch) as lk:
        store = lk.store
        act = lk.app.state.appctx.activity
        calls = {"n": 0}

        def crashing_notify(type_, title, body="", **kw):
            nid = act.notify(type_, title, body, **kw)   # the row is written ...
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("the server stopped before the outage was saved")   # ... and then the process dies
            return nid

        o = outages.LookOutage(store, crashing_notify, clock=lambda: 1000.0, tz=lambda: "Asia/Seoul")
        with pytest.raises(RuntimeError):
            o.failed(NameUnresolved("no name"), 1000.0)
        o2 = outages.LookOutage(store, act.notify, clock=lambda: 1000.0, tz=lambda: "Asia/Seoul")
        o2.failed(NameUnresolved("no name"), 1001.0)
        assert len(lk.notes("look_failed")) == 1
        assert o2.state()["told"] is True
        assert isinstance(act, activity.Activity)


# --------------------------------------------------------------------------------------------- the texts are in every catalog
def test_every_look_notice_text_is_in_every_catalog_and_names_no_service():
    import re

    from assistant import i18n, outages

    texts = [outages.LOOK_DOWN_TITLE, outages.LOOK_BACK_TITLE, outages.LOOK_BACK_BODY, *outages.LOOK_DOWN.values()]
    for text in texts:
        assert not re.search(r"openai|gmail|google|outlook|kelo chat|your computer", text, re.I), text
    locales = sorted((Path(i18n.__file__).parent / "locales").glob("*.json"))
    assert len(locales) == 19
    for path in locales:
        cat = json.loads(path.read_text(encoding="utf-8"))
        for text in texts:
            assert cat.get(text), (path.name, text)
        assert list(cat) == sorted(cat), path.name


# ------------------------------------------------------------------------- research off: a pass with no model call closes nothing
async def test_research_off_a_pass_with_no_model_call_does_not_close_the_outage(tmp_path, monkeypatch):
    async with look(tmp_path, monkeypatch) as lk:
        lk.dns["down"] = True
        lk.say("회의 자료")
        await lk.run()                                                          # the outage opens while research is on
        assert lk.outage_meta()
        assert (await lk.c.put("/api/proactive", json={"research": False})).status_code == 200
        lk.dns["down"] = False
        chat_calls = lambda: [q for q in lk.provider.seen if q.url.path.endswith("/chat/completions")]   # noqa: E731
        before = len(chat_calls())
        out = await lk.run()                                                    # the candidate pass: nothing to judge, no model call
        assert len(chat_calls()) == before, "this pass must make no model call"
        assert out["status"] in ("done", "nothing_new")
        assert lk.outage_meta(), "a pass that made no model call does not end the outage"
        assert lk.notes("look_back") == []


# ------------------------------------------------------- a limit with no reset time: one episode, ended by a call that gets through
async def test_a_limit_without_a_reset_time_is_told_once_per_episode(tmp_path, monkeypatch):
    from assistant import outages
    from assistant.providers.types import QuotaExhausted

    async with look(tmp_path, monkeypatch) as lk:
        act = lk.app.state.appctx.activity
        o = outages.LookOutage(lk.store, act.notify, clock=lambda: 1000.0, tz=lambda: "Asia/Seoul")
        o.failed(QuotaExhausted("used up", provider="openai"), 1000.0)          # episode 1 begins
        o.failed(QuotaExhausted("used up", provider="openai"), 1100.0)          # the same episode: not told again
        assert len(lk.notes("look_failed")) == 1
        o.answered()                                                             # a call got through: the episode is over
        o.failed(QuotaExhausted("used up", provider="openai"), 1300.0)          # episode 2: told again
        assert len(lk.notes("look_failed")) == 2
        assert lk.notes("look_failed")[0]["id"] != lk.notes("look_failed")[1]["id"]
        assert lk.outage_meta() == {}                                            # a limit is never an outage


# ------------------------------------------- a look with no model call after an earlier good look does not end the outage
async def test_a_look_with_no_model_call_after_an_earlier_good_look_does_not_tell_back(tmp_path, monkeypatch):
    async with look(tmp_path, monkeypatch) as lk:
        lk.say("처음 좋은 점검")
        assert (await lk.run())["status"] == "done"                              # an earlier look whose model call answered
        lk.dns["down"] = True
        lk.say("실패하는 점검")
        assert (await lk.run())["status"] == "failed"
        assert lk.outage_meta()
        monkeypatch.setattr(lk.app.state.appctx.proactive, "model", lambda: None)   # the next look calls no model (skipped, no_model)
        lk.dns["down"] = False
        lk.say("모델 없이 점검")
        assert (await lk.run())["status"] == "skipped"
        assert lk.outage_meta(), "a look with no model call must not end the outage"
        assert lk.notes("look_back") == [], "no 'works again' without a model call of its own"


# ---------------------------------------------- a crash before the failure was told: the owner hears it before the end, in order
async def test_a_crash_before_the_failure_was_told_tells_it_before_the_end(tmp_path, monkeypatch):
    from assistant import outages
    from assistant.netguard import NameUnresolved

    async with look(tmp_path, monkeypatch) as lk:
        act = lk.app.state.appctx.activity
        calls = {"n": 0}

        def dies_first(type_, title, body="", **kw):
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("the server stopped before the notice was written")
            return act.notify(type_, title, body, **kw)

        o = outages.LookOutage(lk.store, dies_first, clock=lambda: 1000.0, tz=lambda: "Asia/Seoul")
        with pytest.raises(RuntimeError):
            o.failed(NameUnresolved("no name"), 1000.0)
        assert lk.notes("look_failed") == [] and lk.outage_meta()["told"] is False
        o.got_through(1500.0)                                                   # a later look gets through
        types = [r["type"] for r in lk.store._all("SELECT type FROM notifications ORDER BY id")]
        assert types == ["look_failed", "look_back"], types


# ----------------------------------------------- a limit whose reset time moves is told once while the limit is on
async def test_a_limit_whose_reset_time_moves_is_told_once_while_it_is_on(tmp_path, monkeypatch):
    from assistant import outages
    from assistant.providers.types import QuotaExhausted

    async with look(tmp_path, monkeypatch) as lk:
        act = lk.app.state.appctx.activity
        o = outages.LookOutage(lk.store, act.notify, clock=lambda: 1000.0, tz=lambda: "Asia/Seoul")
        o.failed(QuotaExhausted("used up", provider="openai", reset_at=4600.0), 1000.0)
        o.failed(QuotaExhausted("used up", provider="openai", reset_at=8200.0), 1100.0)   # the provider moved its reset: same limit
        o.failed(QuotaExhausted("used up", provider="openai", reset_at=9800.0), 1200.0)
        assert len(lk.notes("look_failed")) == 1
        o.answered()                                                                       # a call got through: the limit is off
        o.failed(QuotaExhausted("used up", provider="openai", reset_at=12000.0), 1300.0)  # a new limit is told again
        assert len(lk.notes("look_failed")) == 2
