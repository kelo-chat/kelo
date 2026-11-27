"""GET /api/providers answers from the kept claude / agy status and never waits on a slow sidecar; sign-in, sign-out and other CLI
changes still show at once. Only fakes: no CLI runs and no sidecar is called. A slow sidecar is one held shut (FakeCli.hold) until the
test lets it answer, so "did not wait for it" is seen in what came back, never in how long it took."""

import asyncio

import httpx

from assistant import i18n
from assistant.providers import cli_manage, cli_remote
from assistant.providers.cli_status_cache import CliStatusCache
from assistant.server import Settings, create_app

from test_server import AUTH, TOKEN, Running, scripted


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class FakeCli:
    """A CLI status that takes `delay` seconds to answer and counts the calls. hold(): every check from now on waits until
    let_go() (a sidecar too busy to answer: nothing that waits for it can come back before the test lets it)."""

    def __init__(self, delay=0.0, **st):
        self.delay, self.calls, self.held = delay, 0, None
        self.st = {"installed": True, "installable": False, "logged_in": True, "account": "a@b.c", "version": "1.0", "hint": "", **st}

    def hold(self):
        self.held = asyncio.Event()

    def let_go(self):
        self.held.set()

    async def __call__(self, name, **_):
        self.calls += 1
        if self.held is not None:
            await self.held.wait()
        if self.delay:
            await asyncio.sleep(self.delay)
        return dict(self.st)


async def settle():
    for _ in range(5):
        await asyncio.sleep(0)


async def answered_at_once(look):
    """Starts `look` and lets the loop turn a few times: it is done only if it never waited for a check (a held one never ends)."""
    task = asyncio.ensure_future(look)
    await settle()
    assert task.done(), "it waited for the sidecar"
    return task.result()


# ---- the cache itself

async def test_answers_from_the_cache_within_the_ttl_and_refreshes_in_the_background_after():
    fake, clock = FakeCli(), Clock()
    cache = CliStatusCache(fake, ttl=45, clock=clock)
    first = await cache.get("claude")          # nothing known yet: waits for the first check (it is quick)
    assert first["logged_in"] is True and first["checked_at"] and fake.calls == 1
    clock.now += 30
    assert (await cache.get("claude"))["checked_at"] == first["checked_at"] and fake.calls == 1   # fresh: no new check
    clock.now += 20                            # older than the TTL: answered from the cache, checked again behind it
    fake.st["version"] = "2.0"
    old = await cache.get("claude")
    assert old["version"] == "1.0"
    await settle()
    assert fake.calls == 2 and (await cache.get("claude"))["version"] == "2.0"
    await cache.close()


async def test_a_slow_sidecar_is_never_waited_for_once_something_is_known():
    fake, clock = FakeCli(), Clock()
    cache = CliStatusCache(fake, ttl=45, clock=clock)
    await cache.get("agy")
    fake.hold()                                # the machine is busy now: no check answers
    clock.now += 100
    for _ in range(5):
        st = await answered_at_once(cache.get("agy"))
    assert st["installed"] is True
    await settle()
    assert fake.calls == 2                     # one background check, not one per look
    await cache.close()


async def test_nothing_known_and_a_slow_sidecar_waits_at_most_the_cold_wait():
    fake = FakeCli()
    fake.hold()                                # the check never answers: only the cold wait ends the look
    cache = CliStatusCache(fake, cold_wait=0)
    st = await answered_at_once(cache.get("claude"))
    assert st["checking"] is True and st["checked_at"] is None and st["logged_in"] is None and st["installable"] is False
    await cache.close()


async def test_forget_status_makes_the_next_look_wait_for_the_new_state():
    fake, clock = FakeCli(), Clock()
    cache = CliStatusCache(fake, clock=clock)
    assert (await cache.get(cli_manage.CLAUDE))["logged_in"] is True
    fake.st.update(logged_in=False, account=None)          # signed out somewhere (a sidecar's own sign-out, an update ...)
    cli_manage.forget_status(cli_manage.CLAUDE)            # what every sign-in / sign-out / update / install path calls
    st = await cache.get(cli_manage.CLAUDE)
    assert st["logged_in"] is False and st["account"] is None and fake.calls == 2
    await cache.close()


async def test_an_older_check_never_replaces_a_newer_one():
    fake = FakeCli(delay=0.3)
    cache = CliStatusCache(fake)
    slow = asyncio.ensure_future(cache.get("x"))
    await asyncio.sleep(0.05)
    fake.delay, fake.st["logged_in"] = 0.0, False
    cache.invalidate("x")
    assert (await cache.refresh("x"))["logged_in"] is False
    await slow
    await asyncio.sleep(0.4)
    assert cache.peek("x")["logged_in"] is False
    await cache.close()


async def test_the_saved_copy_is_served_after_a_restart_and_checked_again():
    saved = {}
    fake = FakeCli()
    first = CliStatusCache(fake, load=saved.get, save=saved.__setitem__)
    await first.get("agy")
    await first.close()
    assert saved["agy"]["st"]["logged_in"] is True
    fake.hold()
    fake.st["version"] = "9.9"
    second = CliStatusCache(fake, load=saved.get, save=saved.__setitem__)
    st = await answered_at_once(second.get("agy"))
    assert st["version"] == "1.0" and st["checked_at"] == saved["agy"]["checked_at"]
    await second.close()


async def test_hints_are_written_in_each_requests_language():
    async def sidecar(name):   # what cli_remote.status answers for a running sidecar (in the language of the check)
        return {"installed": True, "logged_in": True, "remote": True, "hint_kind": "ok", **cli_remote.hints(name, "ok")}

    cache = CliStatusCache(sidecar)
    en = await cache.get(cli_manage.CLAUDE)
    assert en["update_hint"] == "Claude can't be updated from the app here." and "hint_kind" not in en
    tok = i18n.use("ko")
    try:
        ko = await cache.get(cli_manage.CLAUDE)
    finally:
        i18n.reset(tok)
    assert ko["update_hint"] == "여기서는 앱으로 Claude을(를) 업데이트할 수 없어요."
    await cache.close()


# ---- the endpoint

def app_for(tmp_path):
    return create_app(Settings(token=TOKEN, provider="openai", model="m", cdp_host=None, db_path=str(tmp_path / "s.db"),
                               unofficial_providers=True), tools=[], stream_fn=scripted())


async def test_providers_answer_at_once_with_a_slow_sidecar_and_say_when_each_cli_was_checked(tmp_path, monkeypatch):
    fake = FakeCli()
    monkeypatch.setattr(cli_manage, "cli_status", fake)
    app = app_for(tmp_path)
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        rows = {p["name"]: p for p in (await c.get("/api/providers")).json()}
        for name in (cli_manage.CLAUDE, cli_manage.AGY):
            assert rows[name]["cli"]["checked_at"] and rows[name]["signed_in"] is True and rows[name]["cli"]["installed"] is True
        fake.hold()                                          # the sidecar stops answering ...
        app.state.cli_statuses.cold_wait = None              # (a look that waited for it would never come back)
        for name in (cli_manage.CLAUDE, cli_manage.AGY):     # ... and the kept answers are old
            app.state.cli_statuses._entries[name]["at"] -= 3600
        calls = fake.calls
        try:
            for _ in range(3):
                assert (await c.get("/api/providers")).status_code == 200
            assert fake.calls == calls + 2                   # one background check per CLI at a time, still held
        finally:
            fake.let_go()                                    # (also when it failed: the server's stop waits for its requests)


async def test_sign_out_and_sign_in_show_at_once(tmp_path, monkeypatch):
    fake = FakeCli()
    monkeypatch.setattr(cli_manage, "cli_status", fake)

    async def fake_logout(name):
        fake.st.update(logged_in=False, account=None)
        return {"removed": True, "still_signed_in": False}

    monkeypatch.setattr(cli_manage, "cli_logout", fake_logout)
    async with Running(app_for(tmp_path)) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        row = next(p for p in (await c.get("/api/providers")).json() if p["name"] == cli_manage.AGY)
        assert row["signed_in"] is True and row["account"] == "a@b.c"
        assert (await c.delete("/api/providers/agy/login")).status_code == 200
        row = next(p for p in (await c.get("/api/providers")).json() if p["name"] == cli_manage.AGY)
        assert row["signed_in"] is False and row["account"] is None
        # signed in again on the sidecar (its sign-in flow calls forget_status when it finishes)
        fake.st.update(logged_in=True, account="new@b.c")
        cli_manage.forget_status(cli_manage.AGY)
        row = next(p for p in (await c.get("/api/providers")).json() if p["name"] == cli_manage.AGY)
        assert row["signed_in"] is True and row["account"] == "new@b.c"


async def test_a_restarted_server_starts_from_the_saved_status(tmp_path, monkeypatch):
    fake = FakeCli()
    monkeypatch.setattr(cli_manage, "cli_status", fake)
    async with Running(app_for(tmp_path)) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        first = next(p for p in (await c.get("/api/providers")).json() if p["name"] == cli_manage.CLAUDE)
    fake.hold()                                              # after the restart the sidecar does not answer
    calls = fake.calls
    app = app_for(tmp_path)
    app.state.cli_statuses.cold_wait = None                  # a look that waited for the check would never come back
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        try:
            row = next(p for p in (await c.get("/api/providers")).json() if p["name"] == cli_manage.CLAUDE)
            assert row["signed_in"] is True and row["cli"]["checked_at"] == first["cli"]["checked_at"]
            assert fake.calls == calls + 2                   # checked again behind it (one per CLI), still held
        finally:
            fake.let_go()                                    # (also when it failed: the server's stop waits for its requests)
