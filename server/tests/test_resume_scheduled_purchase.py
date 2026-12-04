"""The owner's rule (item 26): a purchase a schedule was told to make never asks. A scheduled purchase run that is cut off by a restart
and goes on by itself must ask nothing it did not ask before (card p-resume-outside-state, Revision 1). The whole server as in
test_scheduled_purchase_replay.py (a local Chromium, the scripted model); the run is started as the scheduler starts it (so it can be
resumed), the server is stopped while the run waits for its first model answer, and a second server on the same database goes on."""

from __future__ import annotations

import asyncio
import time

import httpx
import pytest

from assistant import server as server_mod
from assistant.server import Settings, create_app
from assistant.tools import browser as browser_mod

from test_scheduled_purchase_replay import (BASE, EL, SITE, WHAT, Brain, browser_ctx, no_card_one_payment, public, said,  # noqa: F401
                                            site_server)
from test_server import AUTH, TOKEN, Running
from test_workers import until

pw = pytest.importorskip("playwright.async_api")


class HoldingBrain(Brain):
    """The first part of the run: its first model answer never comes (the server goes down meanwhile)."""

    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        self.asked = asyncio.Event()

    async def __call__(self, provider, request, **kw):
        if self.kind_of(request) == "chat" and request.tools:
            self.asked.set()
            await asyncio.Event().wait()
        async for ev in super().__call__(provider, request, **kw):
            yield ev


async def test_a_scheduled_purchase_that_resumes_after_a_restart_asks_nothing_new(tmp_path, monkeypatch, browser_ctx):
    c, site = browser_ctx
    site.confirm, site.bought = "frame", False

    async def connect():
        return await c.new_page()

    class ReplaySession(browser_mod.BrowserSession):
        def __init__(self, *a, **k):
            super().__init__(connect=connect, resolver=public)
    monkeypatch.setattr(server_mod, "BrowserSession", ReplaySession)

    def settings():
        return Settings(token=TOKEN, provider="p", model="m", cdp_host="127.0.0.1", db_path=str(tmp_path / "a.db"), scheduler=False,
                        home_dir=str(tmp_path / "home"), browser_worker=True, work_cdp_host="")

    # part one: the schedule with the owner's purchase permission; its run starts and is cut off before it has done anything
    first = HoldingBrain(dict(BASE))
    app1 = create_app(settings(), stream_fn=first)
    async with Running(app1) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as cl:
        assert (await cl.put("/api/ai-consent", json={"accepted": True})).status_code == 200
        ctx = app1.state.appctx
        s = ctx.schedules.create("주간 로또 구매", "동행복권에서 로또6/45 자동 5게임(5,000원)을 구매한다.", cron="0 12 * * 1", created_by="agent")
        g = ctx.schedule_grants.add_purchase(s["id"], SITE, WHAT, 5000, "KRW", max_count=20, monthly_cap=25000)
        assert ctx.scheduler.start_run(ctx.schedules.get(s["id"]))
        await asyncio.wait_for(first.asked.wait(), 20)

    # part two: a new server on the same database goes on by itself; the purchase happens, with no card and one charge
    brain = Brain(dict(BASE))
    app2 = create_app(settings(), stream_fn=brain)
    cards: list[dict] = []
    async with Running(app2) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as cl:
        ctx = app2.state.appctx

        async def watch():
            for p in (await cl.get("/api/approvals/pending")).json()["items"]:
                if p["approval_id"] not in {x["approval_id"] for x in cards}:
                    cards.append(p)
                    await cl.post(f"/api/approvals/{p['approval_id']}", json={"approve": False})
            jobs = ctx.workers.list(50, None, None)
            return (any(j["kind"] == "checkout" for j in jobs) or brain.reports.get("browser")) and jobs and all(
                j["status"] not in ("running", "queued") for j in jobs)
        await until(watch, tries=3000, pause=0.05)
        await asyncio.sleep(0.5)
        jobs = {j["id"]: ctx.workers._row(j["id"]) for j in ctx.workers.list(50, None, None)}
        notes = [n["type"] for n in (await cl.get("/api/notifications")).json()["items"]]
        got = (cards, jobs, notes, ctx.schedule_grants.get(g["id"]), list(site.charges))
    no_card_one_payment(got, brain)
    assert any("(in a frame of the page)" in x for x in brain.results["checkout"]), said(brain)
