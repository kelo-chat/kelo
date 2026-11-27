"""Updating the server from the app (server_updates.py): owner-only routes passed to the updater, what the apps are told, the
notifications, and when the nightly auto-update starts."""

from datetime import datetime
from zoneinfo import ZoneInfo

import httpx
import pytest

from assistant.server_updates import ServerUpdates, UpdaterClient
from test_server import AUTH, Running, scripted, settings

TZ = ZoneInfo("Asia/Seoul")
UTOKEN = "u" * 40


class FakeUpdater:
    """The updater's HTTP side, in memory."""

    def __init__(self):
        self.status = {"mode": "registry", "reason": None, "current": "0.4.0",
                       "latest": {"version": "0.5.0", "date": "2026-11-09T00:00:00Z", "notes": {"en": "Faster.", "ko": "빨라졌어요."}},
                       "update_available": True, "checked_at": 0.0, "job": None,
                       "rollback": {"available": False, "version": None, "created_at": None}}
        self.calls = []
        self.refuse = None
        self.down = False
        self.has_setup_retry = True          # False: an older updater, which answers 404 to the call

    def handler(self, request: httpx.Request) -> httpx.Response:
        if self.down:
            raise httpx.ConnectError("down")
        assert request.headers["authorization"] == f"Bearer {UTOKEN}"
        path = request.url.path
        self.calls.append((request.method, path))
        if request.method == "POST":
            assert request.content in (b"{}", b"")                   # the server never sends parameters
        if path == "/status":
            return httpx.Response(200, json=self.status)
        if path == "/setup-retry" and self.has_setup_retry:
            return httpx.Response(202, json={"asked": True})
        if path == "/check":
            self.status["checked_at"] = 1e12
            return httpx.Response(200, json=self.status)
        if path in ("/update", "/rollback"):
            if self.refuse:
                return httpx.Response(409, json={"detail": "x", "code": self.refuse})
            self.status["job"] = {"id": "j1", "action": path[1:], "state": "running", "step": "preflight", "progress": 5,
                                  "from": "0.4.0", "to": "0.5.0", "error": None, "data_restored": False, "log": ["secret-free line"],
                                  "heartbeat": 1.0, "started_at": 1.0, "finished_at": None}
            return httpx.Response(202, json=self.status)
        return httpx.Response(404, json={})


class Store:
    def __init__(self):
        self.m = {}

    def meta(self, k):
        return self.m.get(k)

    def set_meta(self, k, v):
        self.m[k] = v


def ts(y, mo, d, h, mi):
    return datetime(y, mo, d, h, mi, tzinfo=TZ).timestamp()


def make(fake=None, **kw):
    fake = fake or FakeUpdater()
    notes = []
    store = Store()
    su = ServerUpdates(store, UpdaterClient("http://updater:9400", UTOKEN, transport=httpx.MockTransport(fake.handler)),
                       version=lambda: "0.4.0", notify=lambda *a, **k: notes.append(a), tz=lambda: "Asia/Seoul",
                       quiet_slot=lambda now: (3, 50, "default"), **kw)
    return su, fake, notes, store


async def test_status_for_the_apps_picks_the_owners_language_and_hides_the_log():
    su, fake, notes, store = make()
    st = await su.status()
    assert st["state"] == "ok" and st["current"] == "0.4.0" and st["update_available"] is True and st["latest"]["notes"] == "Faster."
    assert st["auto_update"] is False and st["auto_time"] is None
    code, body = await su.start("update")
    assert code == 202 and body["job"]["state"] == "running" and "log" not in body["job"] and "heartbeat" not in body["job"]
    assert body["job"]["auto"] is False


async def test_local_build_and_no_updater_are_said_plainly():
    su, fake, notes, store = make()
    fake.status.update(mode="local", reason="local_build", update_available=False)
    st = await su.status()
    assert st["state"] == "local" and "kelo update" in st["message"] and st["update_available"] is False
    fake.down = True
    st = await su.status()
    assert st["state"] == "unavailable" and st["current"] == "0.4.0"
    assert (await su.start("update"))[0] == 409
    su2 = ServerUpdates(Store(), UpdaterClient("", ""), version=lambda: "1", notify=lambda *a: None, tz=lambda: None)
    assert (await su2.status())["state"] == "unavailable"


async def test_refusals_come_back_in_words():
    su, fake, notes, store = make()
    for code, word in (("busy", "already running"), ("up_to_date", "up to date"), ("no_rollback", "nothing to go back")):
        fake.refuse = code
        status, body = await su.start("update")
        assert status == 409 and word in body["detail"]


def test_the_auto_update_window_is_at_night_after_the_quiet_slot_outside_contact_hours():
    su, *_ = make(awake=lambda t: datetime.fromtimestamp(t, TZ).hour >= 7)
    su.store.set_meta("nightly:last", "2026-11-09")
    assert su.due(ts(2026, 11, 10, 4, 40)) is True                         # 03:50 + 45 min, nightly jobs done
    assert su.due(ts(2026, 11, 10, 4, 30)) is False                        # too early
    assert su.due(ts(2026, 11, 10, 7, 30)) is False                        # contact hours have begun
    assert su.due(ts(2026, 11, 10, 14, 0)) is False                        # daytime
    su.store.set_meta("nightly:last", "2026-11-08")                         # tonight's nightly jobs have not run yet
    assert su.due(ts(2026, 11, 10, 4, 40)) is False and su.due(ts(2026, 11, 10, 6, 40)) is True
    su.store.set_meta("server_update:auto_night", "2026-11-09")             # once a night
    assert su.due(ts(2026, 11, 10, 6, 40)) is False


def test_auto_update_waits_for_a_quiet_app_and_no_running_chat():
    now = ts(2026, 11, 10, 4, 40)
    busy = [False]
    su, *_ = make(last_use=lambda: now - 5 * 60, busy=lambda: busy[0])
    su.store.set_meta("nightly:last", "2026-11-09")
    assert su.due(now) is False
    su.last_use = lambda: now - 3600
    assert su.due(now) is True
    busy[0] = True
    assert su.due(now) is False


async def test_tick_runs_auto_update_once_and_notifies_the_result_once():
    now = ts(2026, 11, 10, 4, 40)
    su, fake, notes, store = make(clock=lambda: now)
    store.set_meta("nightly:last", "2026-11-09")
    store.set_meta("server_update:auto", "1")
    assert await su.tick(now) == ["auto"]
    assert ("POST", "/update") in fake.calls and store.meta("server_update:auto_job") == "j1"
    assert (await su.status())["job"]["auto"] is True and (await su.status())["auto_time"] == "04:35"
    assert await su.tick(now + 300) == []                                   # running, and once a night anyway
    fake.status["job"].update(state="done", finished_at=now + 400)
    fake.status.update(current="0.5.0", update_available=False)
    assert await su.tick(now + 600) == ["job"]
    assert notes[-1][0] == "server_update" and "0.5.0" in notes[-1][2]
    assert await su.tick(now + 900) == []                                   # told once


async def test_a_new_version_is_announced_once_when_auto_update_is_off_and_failures_are_told():
    su, fake, notes, store = make(clock=lambda: 1e12)
    fake.status["checked_at"] = 1e12
    assert await su.tick(1e12) == ["available"] and "0.5.0" in notes[-1][1]
    assert await su.tick(1e12 + 300) == []
    fake.status["job"] = {"id": "j2", "action": "update", "state": "rolled_back", "from": "0.4.0", "to": "0.5.0", "finished_at": 1e12}
    assert "job" in await su.tick(1e12 + 600)
    assert "0.4.0" in notes[-1][2] and "0.5.0" in notes[-1][2]


async def test_the_release_list_is_read_again_every_few_hours():
    su, fake, notes, store = make()
    fake.status["checked_at"] = 0.0
    await su.tick(1e9)
    assert ("POST", "/check") in fake.calls


# ---------------------------------------------------------------------------------------------------------------- the routes
@pytest.fixture
def fake():
    return FakeUpdater()


async def test_routes_are_owner_only_and_pass_fixed_commands(fake):
    from assistant.server import create_app

    app = create_app(settings(updater_url="http://updater:9400", updater_token=UTOKEN), tools=[], stream_fn=scripted(),
                     updater_transport=httpx.MockTransport(fake.handler))
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url) as c:
        assert (await c.get("/api/server-update")).status_code == 401
        st = (await c.get("/api/server-update", headers={**AUTH, "accept-language": "ko"})).json()
        assert st["state"] == "ok" and st["latest"]["notes"] == "빨라졌어요."
        code = (await c.post("/api/devices/pair", headers=AUTH)).json()["code"]
        phone = {"Authorization": f"Bearer {(await c.post('/api/pair', json={'code': code, 'name': 'p'})).json()['token']}"}
        for method, path in (("GET", "/api/server-update"), ("POST", "/api/server-update/check"), ("POST", "/api/server-update/update"),
                             ("POST", "/api/server-update/rollback")):
            if method == "GET":
                assert (await c.request(method, path, headers=phone)).status_code == 200      # every device has the same rights
        assert (await c.post("/api/server-update/check", headers=AUTH, json={})).status_code == 200
        r = await c.post("/api/server-update/update", headers=AUTH, json={})
        assert r.status_code == 202 and r.json()["job"]["state"] == "running"
        fake.refuse = "busy"
        r = await c.post("/api/server-update/rollback", headers=AUTH, json={})
        assert r.status_code == 409 and r.json()["detail"]
        r = await c.put("/api/server-update/settings", headers=AUTH, json={"auto_update": True})
        assert r.status_code == 200 and r.json()["auto_update"] is True and r.json()["auto_time"]
        assert (await c.put("/api/server-update/settings", headers=AUTH, json={"auto_update": True, "image": "x"})).status_code == 422
    assert all(m in ("GET", "POST") and p in ("/status", "/check", "/update", "/rollback") for m, p in fake.calls)


async def test_a_copy_without_the_updater_says_unavailable():
    from assistant.server import create_app

    app = create_app(settings(), tools=[], stream_fn=scripted())
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url) as c:
        st = (await c.get("/api/server-update", headers=AUTH)).json()
        assert st["state"] == "unavailable"
        assert (await c.post("/api/server-update/update", headers=AUTH, json={})).status_code == 409


async def test_while_the_updater_replaces_itself_the_running_job_stays_visible():
    t = [1000.0]
    su, fake, notes, store = make(clock=lambda: t[0])
    await su.start("update")
    assert (await su.status())["job"]["state"] == "running"
    fake.down = True                                         # the old updater is gone, the new one not up yet
    t[0] += 30
    st = await su.status()
    assert st["state"] == "ok" and st["job"]["state"] == "running"
    t[0] += 600                                              # but not for ever
    assert (await su.status())["state"] == "unavailable"


# ---------------------------------------------------------------- the auto-update asks while work runs (owner decision O3 = a)

WORK = [{"kind": "schedule", "name": "Weekly purchase", "state": "running", "at": 0.0, "ref": "task:1", "of": ""}]


async def test_auto_update_does_not_restart_while_work_runs_and_asks_once_a_night():
    now = ts(2026, 11, 10, 4, 40)
    work = list(WORK)
    su, fake, notes, store = make(clock=lambda: now, work=lambda within: list(work))
    store.set_meta("nightly:last", "2026-11-09")
    store.set_meta("server_update:auto", "1")
    assert await su.tick(now) == ["waiting"]
    assert ("POST", "/update") not in fake.calls
    assert len(notes) == 1 and notes[0][0] == "server_update" and "Weekly purchase" in notes[0][2] and "0.5.0" in notes[0][2]
    assert await su.tick(now + 300) == [] and len(notes) == 1 and ("POST", "/update") not in fake.calls


async def test_auto_update_goes_on_once_the_work_is_done():
    now = ts(2026, 11, 10, 4, 40)
    work = list(WORK)
    su, fake, notes, store = make(clock=lambda: now, work=lambda within: list(work))
    store.set_meta("nightly:last", "2026-11-09")
    store.set_meta("server_update:auto", "1")
    assert await su.tick(now) == ["waiting"]
    work.clear()
    assert await su.tick(now + 600) == ["auto"] and ("POST", "/update") in fake.calls


async def test_the_next_night_asks_again():
    now = ts(2026, 11, 10, 4, 40)
    su, fake, notes, store = make(clock=lambda: now, work=lambda within: list(WORK))
    store.set_meta("nightly:last", "2026-11-09")
    store.set_meta("server_update:auto", "1")
    assert await su.tick(now) == ["waiting"]
    next_night = ts(2026, 11, 11, 4, 40)
    su.clock = lambda: next_night
    store.set_meta("nightly:last", "2026-11-10")
    assert await su.tick(next_night) == ["waiting"] and len(notes) == 2


async def test_an_item_without_a_name_is_told_by_its_kind():
    from assistant.i18n import t
    now = ts(2026, 11, 10, 4, 40)
    su, fake, notes, store = make(clock=lambda: now, work=lambda within: [
        {"kind": "approval", "name": "", "state": "waiting_owner", "at": now, "ref": "approval:a1", "of": ""}])
    store.set_meta("nightly:last", "2026-11-09")
    store.set_meta("server_update:auto", "1")
    assert await su.tick(now) == ["waiting"]
    assert t("Approval") in notes[0][2]


async def test_the_auto_window_is_the_updaters_measured_restart_time():
    """R3.1: the window is the updater's measured time until its restart; a job's own times are not used."""
    now = ts(2026, 11, 10, 4, 40)
    seen = []
    su, fake, notes, store = make(clock=lambda: now, work=lambda within: seen.append(within) or [])
    fake.status["restart_after"] = 600
    store.set_meta("nightly:last", "2026-11-09")
    store.set_meta("server_update:auto", "1")
    await su.tick(now)
    assert seen == [600.0]

    su2, fake2, notes2, store2 = make(clock=lambda: now, work=lambda within: seen.append(within) or [])
    fake2.status["job"] = {"id": "j0", "action": "update", "state": "done", "step": "done", "progress": 100, "from": "0.4.0",
                           "to": "0.5.0", "error": None, "data_restored": False, "started_at": 100.0, "finished_at": 700.0}
    store2.set_meta("server_update:noted_job", "j0")
    store2.set_meta("nightly:last", "2026-11-09")
    store2.set_meta("server_update:auto", "1")
    seen.clear()
    await su2.tick(now)
    assert seen == [0.0]


async def test_a_real_gap_starts_the_update_before_the_last_chance():
    now = ts(2026, 11, 10, 4, 40)
    work = [{"kind": "schedule", "name": "Every few minutes", "state": "starts", "at": now + 60, "ref": "task:2", "of": ""}]
    su, fake, notes, store = make(clock=lambda: now, work=lambda within: list(work))
    store.set_meta("nightly:last", "2026-11-09")
    store.set_meta("server_update:auto", "1")
    assert await su.tick(now) == ["waiting"] and ("POST", "/update") not in fake.calls
    work.clear()
    assert await su.tick(now + 300) == ["auto"] and ("POST", "/update") in fake.calls


async def test_work_that_starts_all_night_holds_the_update_until_the_owner_presses_update():
    """O6 = b: a run that starts every few minutes leaves no gap, so each night only the notice goes out and the update waits."""
    now = ts(2026, 11, 10, 4, 40)
    su, fake, notes, store = make(clock=lambda: now, work=lambda within: [
        {"kind": "schedule", "name": "Every few minutes", "state": "starts", "at": now + 60, "ref": "task:2", "of": ""}])
    fake.status["restart_after"] = 1800
    store.set_meta("nightly:last", "2026-11-09")
    store.set_meta("server_update:auto", "1")
    assert await su.tick(now) == ["waiting"] and len(notes) == 1
    assert await su.tick(ts(2026, 11, 10, 5, 0)) == [] and len(notes) == 1
    assert await su.tick(ts(2026, 11, 10, 7, 31)) == [] and ("POST", "/update") not in fake.calls


async def test_a_local_copy_with_the_updater_on_offers_no_update_and_never_auto_updates():
    from assistant.server import create_app

    fake = FakeUpdater()
    fake.status["mode"] = "local"
    fake.status["latest"] = {"version": "0.5.0", "date": "2026-11-09T00:00:00Z", "notes": {"en": "Faster."}}
    fake.status["update_available"] = True
    fake.refuse = "local"
    now = ts(2026, 11, 10, 4, 40)
    su, fake_su, notes, store = make(fake=fake, clock=lambda: now)
    store.set_meta("server_update:auto", "1")
    store.set_meta("nightly:last", "2026-11-09")
    assert await su.tick(now) == []
    assert ("POST", "/update") not in fake.calls

    app = create_app(settings(updater_url="http://updater:9400", updater_token=UTOKEN), tools=[], stream_fn=scripted(),
                     updater_transport=httpx.MockTransport(fake.handler))
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url) as c:
        st = (await c.get("/api/server-update", headers=AUTH)).json()
        assert st["state"] == "local"
        assert st["update_available"] is False
        r = await c.post("/api/server-update/update", headers=AUTH, json={})
        assert r.status_code == 409
        assert "built from the source files" in r.json()["detail"]


async def test_a_local_copy_with_the_updater_on_offers_no_update_or_rollback_and_never_auto_updates():
    """A copy built from the source files: no update, no rollback, no nightly update, and the app's calls are refused here."""
    now = ts(2026, 11, 10, 4, 40)
    su, fake, notes, store = make(clock=lambda: now)
    fake.status.update(mode="local", reason=None, update_available=True,
                       rollback={"available": True, "version": "0.3.0", "created_at": 1.0})
    store.set_meta("nightly:last", "2026-11-09")
    store.set_meta("server_update:auto", "1")
    st = await su.status()
    assert st["state"] == "local" and st["update_available"] is False
    assert st["rollback"] == {"available": False, "version": None, "created_at": None}
    await su.tick(now)
    assert not any(p == "/update" for _, p in fake.calls)
    code, body = await su.start("update")
    assert code == 409 and "built from the source files" in body["detail"]
    code, body = await su.start("rollback")
    assert code == 409 and "built from the source files" in body["detail"]
    assert not any(p in ("/update", "/rollback") for _, p in fake.calls)


def same_version(fake):
    """The release list has nothing newer than this server, so a tick only does what the setup retry needs."""
    fake.status.update(update_available=False, latest={"version": "0.4.0", "date": None, "notes": {}})


async def test_the_nightly_check_asks_the_updater_to_try_a_rolled_back_setup_upgrade_again_once_a_night():
    """Decision D point 2: the nightly look (auto-update on, at night, idle) asks once; the apps' status is not changed by it."""
    fake = FakeUpdater()
    same_version(fake)
    fake.status["setup_retry_pending"] = True
    now = ts(2026, 11, 10, 4, 40)
    su, fake, notes, store = make(fake, clock=lambda: now)
    store.set_meta("nightly:last", "2026-11-09")
    store.set_meta("server_update:auto", "1")
    assert await su.tick(now) == []
    assert fake.calls.count(("POST", "/setup-retry")) == 1 and ("POST", "/update") not in fake.calls
    assert await su.tick(now + 300) == [] and fake.calls.count(("POST", "/setup-retry")) == 1
    next_night = ts(2026, 11, 11, 4, 40)
    su.clock = lambda: next_night
    store.set_meta("nightly:last", "2026-11-10")
    await su.tick(next_night)
    assert fake.calls.count(("POST", "/setup-retry")) == 2


async def test_the_setup_retry_is_not_asked_by_day_or_while_the_work_or_the_update_runs():
    fake = FakeUpdater()
    same_version(fake)
    fake.status["setup_retry_pending"] = True
    day = ts(2026, 11, 10, 12, 0)
    su, fake, notes, store = make(fake, clock=lambda: day)
    store.set_meta("nightly:last", "2026-11-09")
    store.set_meta("server_update:auto", "1")
    await su.tick(day)
    assert ("POST", "/setup-retry") not in fake.calls
    fake.status["job"] = {"id": "j9", "action": "update", "state": "running", "step": "download", "progress": 10, "from": "0.4.0",
                          "to": "0.4.0", "error": None, "data_restored": False, "started_at": 1.0, "finished_at": None}
    night = ts(2026, 11, 10, 4, 40)
    su.clock = lambda: night
    await su.tick(night)
    assert ("POST", "/setup-retry") not in fake.calls


async def test_no_setup_retry_is_asked_when_auto_update_is_off_or_the_updater_is_down():
    fake = FakeUpdater()
    same_version(fake)
    fake.status["setup_retry_pending"] = True
    now = ts(2026, 11, 10, 4, 40)
    su, fake, notes, store = make(fake, clock=lambda: now)
    store.set_meta("nightly:last", "2026-11-09")
    assert await su.tick(now) == []                                          # auto-update off
    assert ("POST", "/setup-retry") not in fake.calls
    store.set_meta("server_update:auto", "1")
    fake.down = True
    assert await su.tick(now) == [] and ("POST", "/setup-retry") not in fake.calls   # unreachable: no call, no error
    assert (await su.status())["state"] == "unavailable"


async def test_an_older_updater_is_not_asked_without_the_flag_and_one_without_the_route_is_no_error():
    now = ts(2026, 11, 10, 4, 40)
    fake = FakeUpdater()
    same_version(fake)
    su, fake, notes, store = make(fake, clock=lambda: now)                   # no flag: an older updater never says it waits
    store.set_meta("nightly:last", "2026-11-09")
    store.set_meta("server_update:auto", "1")
    assert await su.tick(now) == [] and ("POST", "/setup-retry") not in fake.calls
    fake.status["setup_retry_pending"] = True                                # a flag from an updater that has no such route
    fake.has_setup_retry = False
    assert await su.tick(now) == [] and fake.calls.count(("POST", "/setup-retry")) == 1
    assert await su.tick(now + 300) == []                                    # asked once a night, and no error on the 404
    assert fake.calls.count(("POST", "/setup-retry")) == 1                    # still one ask that night


def test_the_pending_flag_is_not_shown_to_the_apps():
    """An older server (which never asks) reads a status with the new field the same as one without it."""
    fake = FakeUpdater()
    su, fake, notes, store = make(fake, clock=lambda: 1e12)
    raw = dict(fake.status)
    assert su.public(raw) == su.public({**raw, "setup_retry_pending": True})
