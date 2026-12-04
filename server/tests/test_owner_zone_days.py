"""p-server-local-days: the owner's day is the day in his profile zone, not the server's. A container runs in UTC; the owner is in Seoul,
where 00:00-09:00 is still the previous UTC day. Every test here sets a Seoul profile and puts the clock at 03:00 KST on 2026-12-04,
which is 18:00 UTC on 2026-12-03. Also PUT /api/profile with a timezone (the same path as the phone's and the chat's zone)."""

from __future__ import annotations

import shutil
import time
from datetime import datetime
from zoneinfo import ZoneInfo

import httpx
import pytest

from assistant.carried import CarriedLinks
from assistant.follow.items import UpcomingItem
from assistant.follow.store import FollowStore
from assistant.goals import GoalBook
from assistant.server import Settings, create_app
from assistant.situation_offers import OfferBook
from assistant.store import Store

from situation_fake import Rig
from test_nest import EXAMPLES, World, installed
from test_server import AUTH, TOKEN, Running

SEOUL = ZoneInfo("Asia/Seoul")
KST_3AM = datetime(2026, 12, 4, 3, 0, tzinfo=SEOUL).timestamp()   # 2026-12-03 18:00 UTC
OWNER_DAY, SERVER_DAY = "2026-12-04", "2026-12-03"


@pytest.fixture(autouse=True)
def server_in_utc(monkeypatch):
    """The owner's server is a container in UTC: its own local day is the UTC day, whatever zone this machine is in."""
    monkeypatch.setenv("TZ", "UTC")
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


def seoul_store() -> Store:
    store = Store()
    store.set_profile(timezone="Asia/Seoul")
    return store


# ---- 1. situation_offers: the date in front of a declined offer, which the selection step reads
def test_a_declined_offer_is_dated_in_the_owners_day(tmp_path):
    r = Rig(tmp_path, KST_3AM)   # a Seoul profile, and the situation tables
    store = r.store
    store._run("INSERT INTO help_items(key, title, prepared, evidence_json, expires_at, status, created_at, updated_at, pass_at, offer_state, "
               "offer_json) VALUES('k','k','x','[]',?,'told',?,?,?,'no','{\"request\":\"Book a table\"}')",
               (KST_3AM + 86400, KST_3AM, KST_3AM, KST_3AM))
    offers = OfferBook(store, GoalBook(store), lambda: KST_3AM)
    assert offers.declined(KST_3AM + 60) == [f"{OWNER_DAY} · Book a table"]


# ---- 2. store: the day a model call is counted on, and every screen that reads the day
def test_usage_is_counted_on_the_owners_day(monkeypatch):
    store = seoul_store()
    monkeypatch.setattr(time, "time", lambda: KST_3AM)
    store.add_usage_event("chat", input_tokens=5, output_tokens=2)
    assert [r["day"] for r in store.usage_daily("2026-01-01")] == [OWNER_DAY]
    assert store._all("SELECT day FROM usage_events")[0]["day"] == OWNER_DAY
    assert store.usage()["today"] == {"input_tokens": 5, "output_tokens": 2}


def test_the_day_follows_the_zone_and_is_utc_while_none_is_set(monkeypatch):
    monkeypatch.setattr(time, "time", lambda: KST_3AM)
    assert Store().day() == SERVER_DAY
    assert seoul_store().day() == OWNER_DAY


def test_the_switch_adds_a_new_day_and_never_counts_a_call_twice(monkeypatch):
    """A day written under the old (UTC) key stays as it is; calls after the zone is set land on the owner's day. The total is the sum."""
    store = Store()
    monkeypatch.setattr(time, "time", lambda: KST_3AM)
    store.add_usage_event("chat", input_tokens=5)                  # before the zone is known: the UTC day
    store.set_profile(timezone="Asia/Seoul")
    store.add_usage_event("chat", input_tokens=7)                  # after: the owner's day
    assert [(r["day"], r["input_tokens"]) for r in store.usage_daily("2026-01-01")] == [(SERVER_DAY, 5), (OWNER_DAY, 7)]
    assert store.usage()["total"]["input_tokens"] == 12 and store.usage()["today"]["input_tokens"] == 7


async def test_the_usage_screens_read_the_owners_day(tmp_path, monkeypatch):
    s = Settings(token=TOKEN, provider="p", model="m", cdp_host=None, db_path=str(tmp_path / "a.db"), scheduler=False, home_dir=str(tmp_path / "home"))
    async with Running(create_app(s, tools=[])) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        store = srv.server.config.app.state.store
        store.set_profile(timezone="Asia/Seoul")
        monkeypatch.setattr(time, "time", lambda: KST_3AM)
        store.add_usage_event("chat", input_tokens=5)
        got = (await c.get("/api/usage/summary?days=1")).json()
        assert got["since"] == OWNER_DAY and [d["day"] for d in got["days"]] == [OWNER_DAY] and got["total"]["input_tokens"] == 5
        jobs = (await c.get("/api/usage")).json()["jobs"]
        assert jobs["today"]["since"] == OWNER_DAY and jobs["today"]["input_tokens"] == 5 and jobs["month"]["since"] == "2026-12-01"


# ---- 3. carried: the day in a work item's summary when the follow item has no date of its own
def test_a_work_item_made_from_a_follow_item_carries_the_owners_day():
    store = seoul_store()
    book = GoalBook(store)
    fs = FollowStore(store, clock=lambda: KST_3AM)
    links = CarriedLinks(store, fs, book, clock=lambda: KST_3AM)
    book.carried = links
    fs.save_item(UpcomingItem(key="cal:gcal:q", kind="appointment", title="Early call", starts_at=KST_3AM + 3600, ends_at=None, place="",
                              refs={}, source="calendar"))
    wid = links.convert("cal:gcal:q")
    assert store.goal(wid)["summary"] == f"{OWNER_DAY} · calendar"


# ---- 4. nest: {{today}} / {{now}} in a screen and in a stored value
async def test_nest_today_is_the_owners_day(tmp_path):
    world = World(tmp_path)
    world.store.set_profile(timezone="Asia/Seoul")
    world.nest.clock = lambda: KST_3AM
    folder = tmp_path / "habit-copy"
    shutil.copytree(EXAMPLES / "habit-tracker", folder)
    manifest = folder / "kelo-package.json"
    manifest.write_text(manifest.read_text().replace('"caption": {"en": "Last: ', '"caption": {"en": "Today {{today}} {{now}} Last: ', 1))
    await installed(world, folder)
    await world.nest.action("habit-tracker", "check_in", form={"habit": "Walk"})
    card = await world.nest.screen("habit-tracker", "today", lang="en")
    caption = card["components"][0]["caption"]
    assert caption.startswith(f"Today {OWNER_DAY} {OWNER_DAY}T03:00") and f"Walk on {OWNER_DAY}" in caption   # the screen's, and the stored day's


# ---- PUT /api/profile with a timezone
async def test_put_profile_timezone_moves_the_zone_once_and_tells_the_owner(tmp_path):
    s = Settings(token=TOKEN, provider="p", model="m", cdp_host=None, db_path=str(tmp_path / "a.db"), scheduler=False, home_dir=str(tmp_path / "home"))
    async with Running(create_app(s, tools=[])) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        async def zone_notices() -> list[str]:
            return [i.get("body", "") for i in (await c.get("/api/notifications")).json()["items"] if "Your time zone is now" in i.get("body", "")]

        r = await c.put("/api/profile", json={"timezone": "Asia/Seoul"})
        assert r.status_code == 200 and r.json()["timezone"] == "Asia/Seoul"
        assert (await c.get("/api/profile")).json()["timezone"] == "Asia/Seoul"
        assert await zone_notices() == ["Your time zone is now Asia/Seoul. Briefings, notices and scheduled runs follow it."]
        r = await c.put("/api/profile", json={"timezone": "Asia/Seoul", "agent_name": "켈로"})   # the same zone: nothing happens
        assert r.status_code == 200 and r.json()["agent_name"] == "켈로" and len(await zone_notices()) == 1


async def test_put_profile_unknown_timezone_is_an_error_and_changes_nothing(tmp_path):
    s = Settings(token=TOKEN, provider="p", model="m", cdp_host=None, db_path=str(tmp_path / "a.db"), scheduler=False, home_dir=str(tmp_path / "home"))
    async with Running(create_app(s, tools=[])) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        for bad in ("Mars/Olympus", "", "../etc/passwd"):
            r = await c.put("/api/profile", json={"timezone": bad, "agent_name": "Nope"})
            assert r.status_code == 422, bad
        got = (await c.get("/api/profile")).json()
        assert got["timezone"] == "" and got["agent_name"] != "Nope"
