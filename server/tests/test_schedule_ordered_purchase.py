"""Payment clicks always ask, with ONE exception: the payment of a purchase a schedule ordered (owner 2026-11-26, item 22:
"없애기: 결제 클릭은 매번 묻고, 예약이 시킨 구매만 예외 (저장된 로또 사이트 규칙도 지움)"). Card p-schedule-ordered-purchase-click.

1. A page click or a phone step judged "pay" always asks: no saved "allow on this site" rule (old ones included), no earlier allow in
   the run, no "keep allowing in this scheduled job" rule and no task permission covers it, and its card offers nothing to remember.
   The payment's own approval (checkout_review / confirm_purchase, by the owner or by a standing permission) still finishes it: its
   purchase window lets the final click through, as before.
2. The exception: in a run of a schedule whose own purchase permission names this site and still has its purchase left (the run, or a
   job the run handed its work to), a click judged "pay" is not carded. It gets the payment path's refusal instead, so the payment goes
   through checkout_review / checkout_submit, where the permission covers it within its limits with no card (a finder job hands the
   checkout to the payment specialist, which works under the same schedule). Another schedule, a chat, another site: asks as in 1.

Real path where it matters: create_app (permission Gate, turn_engine.settle / card, POST /api/approvals, notifications) with a
browser_click whose auto_approve is the real tools/browser.step_decider and whose hold is the real checkout guard. Only the click
judge's verdict and the page are fakes. Sites are example hosts; nothing from a real account is used."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import httpx

from assistant.agent import Tool
from assistant.effects import ALWAYS_ASKS
from assistant.providers import Done, ToolCall
from assistant.server import Settings, create_app
from assistant.tools import checkout_handover
from assistant.tools.checkout import REFUSAL, Probe, guarded
from assistant.tools.browser import BrowserSession, browser_owner, step_decider, step_key
from assistant.workers import current_turn, current_worker

from test_conditional_grants import world
from test_security_click_rules import _sched_run, turn
from test_server import AUTH, TOKEN, Running
from test_watching import model, say, settings, until
from test_workers import Brain, call

SHOP = "www.shop.example.com"
KINDS = {"#send": "send", "#buy": "pay", "#buy2": "pay"}
ONCE = {"approve": True}
SITE_RULE = {"approve": True, "remember": "site"}


class Verdict(SimpleNamespace):
    pass


def judged_session(kinds: dict[str, str] | None = None, host: list[str] | None = None) -> BrowserSession:
    """A browser session whose click judge says kinds[selector] (recorded where settle reads it, as BrowserSession.judge does) and whose
    step judge (the refusal net's) says the same; the page itself cannot be read (no checkout structure)."""
    kinds = KINDS if kinds is None else kinds
    where = host if host is not None else [SHOP]
    sess = BrowserSession(connect=None)
    sess.current_host = lambda: where[0]
    sess.current_url = lambda: f"https://{where[0]}/page"

    async def judge(tool, args):
        sel = step_key(tool, args)
        kind = kinds.get(sel, "")
        sess._judged[browser_owner.get()] = (sel, kind, False)
        sess._judged_info[browser_owner.get()] = {"tag": "button", "text": sel}
        return kind
    sess.judge = judge

    async def read_target(selector):
        return {"tag": "button", "text": selector}
    sess.read_target = read_target

    class StepJudge:
        async def web(self, info, **kw):
            kind = kinds.get(str(info.get("text") or ""), "")
            return None if kind == "unknown" else Verdict(kind=kind, spends_money=kind == "pay")
    sess.step_judge = StepJudge()

    async def no_page():
        raise RuntimeError("no page in this test")
    sess.page = no_page
    return sess


def click_tool(sess, ran, moves: dict[str, str] | None = None):
    async def handler(args):
        ran.append(args["selector"])
        return "clicked"
    return Tool("browser_click", "Click", {"type": "object", "properties": {"selector": {"type": "string"}}}, handler,
                requires_approval=True, auto_approve=step_decider(sess, "browser_click"), hold=guarded(sess, tool="browser_click"))


def clicking(plan: dict[str, list[str]], results: list[str] | None = None):
    """A fake model: the owner's message (or the schedule's prompt) names a plan; each tool result is followed by the plan's next click."""
    def script(req, n):
        msgs = req.messages
        last_user = max(i for i, m in enumerate(msgs) if m.get("role") == "user")
        text = str(msgs[last_user].get("content"))
        tools = [m for m in msgs[last_user:] if m.get("role") == "tool"]
        if results is not None and tools:
            results.append(str(tools[-1].get("content")))
        steps = next((v for k, v in plan.items() if k in text), [])
        if len(tools) < len(steps):
            return [ToolCall(f"c{len(tools)}-{steps[len(tools)]}", "browser_click", json.dumps({"selector": steps[len(tools)]})), Done("tool_calls")]
        return say("ok")
    return model(script)


def grants_of(app):
    return app.state.appctx.schedule_grants


async def notes(c):
    return [n["type"] for n in (await c.get("/api/notifications")).json()["items"]]


# ================================================================ 1. a "pay" click always asks
async def test_a_pay_click_asks_although_the_site_has_an_allow_on_this_site_rule(tmp_path):
    """The saved rule of 11-23 was made by "always allow" on a pay card; it is kept in the database, and from now on it no longer covers a
    pay click (no data change: the rule is simply not consulted for one)."""
    sess, ran = judged_session(), []
    fn = clicking({"보내": ["#send"], "결제": ["#buy"]})
    async with Running(create_app(settings(tmp_path, browser_worker=False), tools=[click_tool(sess, ran)], stream_fn=fn, browser=sess)) as srv, \
            httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        cards, got = await turn(c, "보내 눌러", [SITE_RULE])
        assert got[0]["decision"] == "allowed_always" and got[0]["rule"]["site"] == "shop.example.com"   # a site rule exists
        cards, got = await turn(c, "결제 눌러", [ONCE])
        assert [x.get("commit") for x in cards] == ["pay"], "a pay click passed by the site rule without a card"
        assert (await c.get("/api/approvals/rules")).json()["items"][0]["site"] == "shop.example.com"   # the rule itself is untouched


async def test_a_pay_card_offers_no_remember_and_remember_site_is_refused(tmp_path):
    sess, ran = judged_session(), []
    fn = clicking({"결제": ["#buy"]})
    async with Running(create_app(settings(tmp_path, browser_worker=False), tools=[click_tool(sess, ran)], stream_fn=fn, browser=sess)) as srv, \
            httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        cards, got = await turn(c, "결제 눌러", [SITE_RULE])
        assert cards[0]["commit"] == "pay" and cards[0]["can_remember"] is False
        assert got[0]["remembered"] is False and ran == ["#buy"]   # allowed once: it ran
        assert (await c.get("/api/approvals/rules")).json()["items"] == []


async def test_a_pay_click_asks_after_an_ordinary_click_on_the_site_was_allowed_in_this_run(tmp_path):
    sess, ran = judged_session(), []
    fn = clicking({"둘 다": ["#send", "#buy"]})
    async with Running(create_app(settings(tmp_path, browser_worker=False), tools=[click_tool(sess, ran)], stream_fn=fn, browser=sess)) as srv, \
            httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        cards, _ = await turn(c, "둘 다 눌러", [ONCE, ONCE])
        assert [x.get("commit") for x in cards] == ["send", "pay"]


async def test_a_second_pay_click_asks_after_the_first_was_allowed_once_in_this_run(tmp_path):
    sess, ran = judged_session(), []
    fn = clicking({"결제 두": ["#buy", "#buy2"]})
    async with Running(create_app(settings(tmp_path, browser_worker=False), tools=[click_tool(sess, ran)], stream_fn=fn, browser=sess)) as srv, \
            httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        cards, _ = await turn(c, "결제 두 번 눌러", [ONCE, ONCE])
        assert [x.get("commit") for x in cards] == ["pay", "pay"]


async def test_an_allowed_pay_click_teaches_the_run_nothing_about_the_site(tmp_path):
    sess, ran = judged_session(), []
    fn = clicking({"순서": ["#buy", "#send"]})
    async with Running(create_app(settings(tmp_path, browser_worker=False), tools=[click_tool(sess, ran)], stream_fn=fn, browser=sess)) as srv, \
            httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        cards, _ = await turn(c, "순서대로 눌러", [ONCE, ONCE])
        assert [x.get("commit") for x in cards] == ["pay", "send"]


async def test_a_pay_click_in_a_scheduled_run_asks_although_the_job_has_a_keep_allowing_rule(tmp_path):
    """A schedule WITHOUT a purchase permission: its "keep allowing" rule for the site never covers a pay click."""
    sess, ran = judged_session(), []
    plan = {"주간점검": ["#send"]}
    fn = clicking(plan)
    async with Running(create_app(settings(tmp_path, browser_worker=False), tools=[click_tool(sess, ran)], stream_fn=fn, browser=sess,
                                  with_schedule_tools=True)) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        s = (await c.post("/api/schedules", json={"name": "점검", "prompt": "주간점검", "cron": "0 9 * * 1"})).json()
        await _sched_run(c, s["id"], [{"approve": True, "remember": "schedule"}])
        assert [(r["tool"], r["site"]) for r in (await c.get(f"/api/schedules/{s['id']}/rules")).json()["items"]] == [("browser_click", "shop.example.com")]
        plan["주간점검"] = ["#buy"]
        cards, _, _ = await _sched_run(c, s["id"], [ONCE])
        assert [x.get("commit") for x in cards] == ["pay"], "a pay click passed by the scheduled job's rule"


async def test_a_pay_card_in_a_scheduled_run_offers_no_keep_allowing(tmp_path):
    sess, ran = judged_session(), []
    fn = clicking({"결제점검": ["#buy"]})
    async with Running(create_app(settings(tmp_path, browser_worker=False), tools=[click_tool(sess, ran)], stream_fn=fn, browser=sess,
                                  with_schedule_tools=True)) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        s = (await c.post("/api/schedules", json={"name": "결제", "prompt": "결제점검", "cron": "0 9 * * 1"})).json()
        cards, got, _ = await _sched_run(c, s["id"], [{"approve": True, "remember": "schedule"}])
        assert cards[0]["commit"] == "pay"
        assert cards[0]["can_remember_schedule"] is False and cards[0]["can_remember"] is False and got[0]["remembered"] is False
        assert (await c.get(f"/api/schedules/{s['id']}/rules")).json()["items"] == []


async def test_task_permissions_and_orders_never_cover_a_pay_click_and_the_payments_own_window_still_does():
    """The decider's other covers: a task permission (request_task_permission) has no kind that holds "pay", an order covers only the
    steps that prepare it; the purchase window an approved payment opens (checkout_review / confirm_purchase) finishes it, as before."""
    from assistant.tools.order import Orders
    from assistant.tools.task_permission import KINDS as TASK_KINDS
    assert all("pay" not in kinds for kinds in TASK_KINDS.values())
    sess = judged_session()
    orders = Orders(scope=lambda: "turn:t1")
    orders.start("shop.example.com", "a blue mug")   # an order going on here: it covers its preparing steps, never the payment
    decide = step_decider(sess, "browser_click", orders=orders)
    assert await decide({"selector": "#buy"}) is False
    sess.use_purchase_action = lambda: True   # the window of a payment the owner (or the schedule's permission) approved
    assert await decide({"selector": "#buy"}) is True


def test_a_phone_step_judged_pay_is_seen_by_settle_tap_swipe_and_enter():
    """settle reads every phone step that acts like a tap: a tap, a swipe that is a tap ("slide to pay"), Enter on a control or a field.
    A pay one is never covered by a "keep allowing in this scheduled job" rule (schedule_rule_ok is true for every android_* tool)."""
    from assistant.android.screen import Item, Screen
    from assistant.android.tools import AndroidSession
    from assistant.turn_engine import judged_kind
    assert ALWAYS_ASKS == {"unknown", "security", "pay"}
    phone = AndroidSession(None)
    owner, app = browser_owner.get(), "com.shop.example/.Pay"
    phone._screens[owner] = Screen(app=app, size=(1000, 2000), items=[
        Item("n1", "button", text="Pay", bounds=(0, 0, 400, 200), clickable=True, focused=True),
        Item("n2", "edit", hint="code", bounds=(0, 300, 400, 400), editable=True)])
    phone._net[(owner, "n1", app)] = "pay"
    assert judged_kind(None, phone, "android_tap", {"ref": "n1"}) == "pay"
    assert judged_kind(None, phone, "android_swipe", {"x1": 10, "y1": 10, "x2": 12, "y2": 11}) == "pay"
    assert judged_kind(None, phone, "android_swipe", {"direction": "up"}) == ""            # a real swipe only moves the screen
    assert judged_kind(None, phone, "android_key", {"key": "enter"}) == "pay"             # Enter presses the focused control
    assert judged_kind(None, phone, "android_key", {"key": "back"}) == ""
    phone._screens[owner] = Screen(app=app, size=(1000, 2000), items=[
        Item("n2", "edit", hint="code", bounds=(0, 300, 400, 400), editable=True, focused=True)])
    phone._net[(owner, "n2", app + "|enter")] = "pay"
    assert judged_kind(None, phone, "android_key", {"key": "enter"}) == "pay"             # Enter in a field that pays


def test_a_messenger_never_offers_buttons_for_a_pay_card():
    from assistant.channels.manager import needs_app
    assert needs_app({"commit": "pay"}) is True


# ================================================================ 2. the exception: the purchase a schedule ordered
def _ordered(store, schedules, grants, *, site="shop.example.com"):
    s = schedules.create("Weekly ticket", "buy the weekly ticket", cron="0 12 * * 6", created_by="agent")
    g = grants.add_purchase(s["id"], site, "weekly ticket", 5000, "KRW", max_count=0)
    return s, g


class as_turn:
    def __init__(self, turn, worker=""):
        self.turn, self.worker = turn, worker

    def __enter__(self):
        self.a, self.b = current_turn.set(self.turn), current_worker.set(self.worker)

    def __exit__(self, *a):
        current_turn.reset(self.a)
        current_worker.reset(self.b)


def test_the_ordered_purchase_is_that_schedules_on_that_site_only(tmp_path):
    store, wallet, schedules, grants, _ = world(tmp_path)
    s, g = _ordered(store, schedules, grants)
    other = schedules.create("Other", "look at the shop", cron="0 9 * * 1", created_by="agent")
    run = {"task_id": 11, "turn_id": "t1", "source": f"schedule:{s['id']}", "unattended": True}
    with as_turn(run):
        assert grants.ordered_purchase(SHOP) is True
        assert grants.ordered_purchase("el.shop.example.com") is True            # the permission's site covers its subdomains
        assert grants.ordered_purchase("www.garden.example.net") is False         # another site
    with as_turn({**run, "source": f"schedule:{other['id']}"}):
        assert grants.ordered_purchase(SHOP) is False                            # another schedule on the same site
    with as_turn({**run, "source": "chat", "unattended": False}):
        assert grants.ordered_purchase(SHOP) is False                            # a chat
    # the job the run handed its work to, known by its persistent parent link (a restart empties the in-memory link_job)
    with as_turn({"task_id": 12, "turn_id": "t2", "source": "worker", "parent_source": f"schedule:{s['id']}", "unattended": True}, "w1a2b3"):
        assert grants.ordered_purchase(SHOP) is True
        assert grants.purchase_check(SHOP, 5000, "KRW", "weekly ticket x1").grant is not None   # its payment is covered there too
    with as_turn({"task_id": 13, "turn_id": "t3", "source": "worker", "parent_source": "chat", "unattended": True}, "w9"):
        assert grants.ordered_purchase(SHOP) is False                            # a job the chat started


def test_the_ordered_purchase_keeps_the_permissions_limits(tmp_path):
    """Nothing about the permission's limits changes: per time, the item, once per run, the count (schedule_grants.purchase_check)."""
    store, wallet, schedules, grants, _ = world(tmp_path)
    s, g = _ordered(store, schedules, grants)
    with as_turn({"task_id": 21, "turn_id": "t1", "source": "worker", "parent_source": f"schedule:{s['id']}", "unattended": True}, "wc0"):
        assert grants.purchase_check(SHOP, 6000, "KRW", "weekly ticket").reason == "task_over_cap"
        assert grants.purchase_check(SHOP, 5000, "KRW", "a garden hose").reason == "task_other_item"
        assert grants.purchase_check(SHOP, 5000, "USD", "weekly ticket").reason == "task_currency"
        ok = grants.purchase_check(SHOP, 5000, "KRW", "weekly ticket")
        grants.use_purchase(ok.grant, SHOP, 5000, "KRW")
        assert grants.purchase_check(SHOP, 5000, "KRW", "weekly ticket").reason == "task_again"
        assert grants.ordered_purchase(SHOP) is False   # its one purchase of this run is made: a further pay click asks
    g1 = grants.add_purchase(s["id"], "shop.example.com", "weekly ticket", 5000, "KRW", max_count=1)
    store._run("UPDATE schedule_grants SET uses = 1 WHERE id = ?", (g1["id"],))
    with as_turn({"task_id": 22, "turn_id": "t2", "source": f"schedule:{s['id']}", "unattended": True}):
        assert grants.ordered_purchase(SHOP) is False   # the count the owner allowed is used up


async def _scheduled_click(tmp_path, kinds, plan, *, ordered=True, site="shop.example.com", host=None, answers=()):
    sess, ran, results = judged_session(kinds, host), [], []
    fn = clicking(plan, results)
    app = create_app(settings(tmp_path, browser_worker=False), tools=[click_tool(sess, ran)], stream_fn=fn, browser=sess, with_schedule_tools=True)
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        prompt = next(iter(plan))
        s = (await c.post("/api/schedules", json={"name": "주간 구매", "prompt": prompt, "cron": "0 12 * * 6"})).json()
        if ordered:
            grants_of(app).add_purchase(s["id"], site, "weekly ticket", 5000, "KRW")
        cards, got, events = await _sched_run(c, s["id"], list(answers))
        return cards, ran, results, await notes(c), sess


async def test_a_schedule_ordered_purchase_click_raises_no_card_and_no_push(tmp_path):
    cards, ran, results, kinds_of_notes, sess = await _scheduled_click(tmp_path, KINDS, {"주간구매": ["#buy"]})
    assert cards == [] and "approval_waiting" not in kinds_of_notes
    assert ran == []                                   # not pressed as a plain click: it goes through the payment path
    assert REFUSAL in results[0]                       # checkout_review / checkout_submit, where the permission covers it
    assert not sess.purchase_active()                  # the exception opens no purchase window by itself


async def test_another_schedule_on_the_same_site_asks(tmp_path):
    cards, ran, _, kinds_of_notes, _ = await _scheduled_click(tmp_path, KINDS, {"주간점검": ["#buy"]}, ordered=False, answers=[ONCE])
    assert [x.get("commit") for x in cards] == ["pay"] and "approval_waiting" in kinds_of_notes and ran == ["#buy"]


async def test_a_schedule_ordering_on_another_site_asks_here(tmp_path):
    cards, ran, _, _, _ = await _scheduled_click(tmp_path, KINDS, {"주간구매": ["#buy"]}, site="garden.example.net", answers=[ONCE])
    assert [x.get("commit") for x in cards] == ["pay"]


async def test_a_chat_pay_click_on_the_ordered_site_asks(tmp_path):
    sess, ran = judged_session(), []
    fn = clicking({"결제": ["#buy"]})
    app = create_app(settings(tmp_path, browser_worker=False), tools=[click_tool(sess, ran)], stream_fn=fn, browser=sess, with_schedule_tools=True)
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        s = (await c.post("/api/schedules", json={"name": "주간 구매", "prompt": "주간구매", "cron": "0 12 * * 6"})).json()
        grants_of(app).add_purchase(s["id"], "shop.example.com", "weekly ticket", 5000, "KRW")
        cards, _ = await turn(c, "결제 눌러", [ONCE])
        assert [x.get("commit") for x in cards] == ["pay"]


# ---------------------------------------------------------------- the lotto case of 11-23 (example hosts, fake judge, fake pages)
LOTTO_HOME, LOTTO_GAME = "www.lotto.example.com", "el.lotto.example.com"
CHECKOUT_PAGE = f"https://{LOTTO_GAME}/game"


def _lotto_brain(seen):
    """The scheduled run hands the purchase to a browser job; the job presses the game button on the home page, then the buy button on
    the game page; the payment specialist the app starts reports at once (its own run is test_checkout_handover / test_pay_attempts)."""
    def chat(req, n):
        if req.messages[-1].get("role") == "tool":
            return [*say("맡겼어요.")]
        return call("delegate", {"task": "Buy this week's ticket on lotto.example.com", "kind": "browser"})

    def worker(req, n):
        first = str(next(m for m in req.messages if m.get("role") == "user").get("content"))
        if "Checkout page" in first:   # the payment specialist the app started
            seen.append(dict(current_turn.get() or {}))
            return call("report", {"status": "done", "summary": "paid"})
        done = [m for m in req.messages if m.get("role") == "tool"]
        seen.append(str(done[-1].get("content")) if done else "")
        steps = ["#game", "#buy"]
        if len(done) < len(steps):
            return call("browser_click", {"selector": steps[len(done)]}, cid=f"c{len(done)}")
        return call("report", {"status": "done", "summary": "handed over"})
    return Brain(chat=chat, worker=worker)


async def _lotto_run(tmp_path, monkeypatch, game_kind, answers=()):
    host = [LOTTO_HOME]
    kinds = {"#game": game_kind, "#buy": "pay"}
    sess, ran, seen = judged_session(kinds, host), [], []

    def moved(sel):
        if sel == "#game":
            host[0] = LOTTO_GAME   # the game button opens the purchase page
    tool = click_tool(sess, ran)
    inner = tool.handler

    async def handler(args):
        out = await inner(args)
        moved(args["selector"])
        return out
    tool = Tool(tool.name, tool.description, tool.parameters, handler, requires_approval=True, auto_approve=tool.auto_approve, hold=tool.hold)

    async def page_probe(session, want=None):
        return Probe(f"https://{host[0]}/game", "this week's ticket 5,000", 0, [], [], [], None)
    monkeypatch.setattr(checkout_handover, "read_page", page_probe)
    app = create_app(Settings(token=TOKEN, provider="p", model="m", cdp_host=None, db_path=str(tmp_path / "a.db"), scheduler=False,
                              home_dir=str(tmp_path / "home"), browser_worker=True),
                     tools=[tool], stream_fn=_lotto_brain(seen), browser=sess, with_worker_tools=True)
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        assert (await c.put("/api/ai-consent", json={"accepted": True})).status_code == 200
        ctx = app.state.appctx
        s = ctx.schedules.create("Weekly ticket", "buy this week's ticket", cron="0 12 * * 6", created_by="agent")
        grants_of(app).add_purchase(s["id"], "lotto.example.com", "weekly ticket", 5000, "KRW")
        cards, todo = [], list(answers)

        async def watch():
            for p in (await c.get("/api/approvals/pending")).json()["items"]:
                if p["approval_id"] not in {x["approval_id"] for x in cards}:
                    cards.append(p)
                    await c.post(f"/api/approvals/{p['approval_id']}", json=todo.pop(0) if todo else {"approve": False})
            jobs = ctx.workers.list(50, None, None)
            return any(j["kind"] == "checkout" for j in jobs) and all(j["status"] != "running" for j in jobs)
        turn = ctx.start_turn("p", "m", [{"role": "system", "content": "x"}, {"role": "user", "content": "y"}], None, source=f"schedule:{s['id']}",
                              title="t", unattended=True, tools_=[t for t in ctx.tools if t.name == "delegate"], max_steps=4,
                              tool_scope=f"schedule:{s['id']}")
        await asyncio.wait_for(turn.ended.wait(), 10)
        await until(watch, tries=600)
        jobs = {j["id"]: j for j in ctx.workers.list(50, None, None)}
        rows = {wid: ctx.workers._row(wid) for wid in jobs}
        return cards, ran, seen, rows, await notes(c)


async def test_the_lotto_case_of_11_23_the_buy_button_asks_nothing(tmp_path, monkeypatch):
    """The game button judged nothing (as in the resumed job): no card at all. The buy button (judged pay) is refused and the checkout
    goes to a payment specialist that belongs to the same schedule run (parent_source schedule:<id>), with no card and no push."""
    cards, ran, seen, rows, kinds_of_notes = await _lotto_run(tmp_path, monkeypatch, "")
    assert cards == [] and "approval_waiting" not in kinds_of_notes
    assert ran == ["#game"]                                                  # the buy button was not pressed as a plain click
    assert any(REFUSAL in x for x in seen if isinstance(x, str))
    checkout = [r for r in rows.values() if r["kind"] == "checkout"]
    assert len(checkout) == 1 and checkout[0]["parent_source"].startswith("schedule:")
    spec = next(x for x in seen if isinstance(x, dict))
    assert spec["parent_source"].startswith("schedule:")                    # its checkout_review is covered by the schedule's permission


async def test_the_lotto_case_of_11_23_a_game_button_judged_pay_is_handed_over_too(tmp_path, monkeypatch):
    """Judged "pay" on the home page (the judge's mistake of the first job): refused and handed to the payment specialist, no card."""
    cards, ran, seen, rows, kinds_of_notes = await _lotto_run(tmp_path, monkeypatch, "pay")
    assert cards == [] and "approval_waiting" not in kinds_of_notes and "#game" not in ran
    assert [r["kind"] for r in rows.values()].count("checkout") == 1


async def test_the_lotto_case_of_11_23_a_game_button_judged_unknown_still_asks(tmp_path, monkeypatch):
    """"unknown" always asks (p-security-click-site-rule); until p-click-judge-open-not-commit lands this card can still appear. The buy
    button after it still asks nothing."""
    cards, ran, seen, rows, kinds_of_notes = await _lotto_run(tmp_path, monkeypatch, "unknown", answers=[ONCE])
    assert [(x["name"], x.get("commit")) for x in cards] == [("browser_click", "unknown")]
    assert ran == ["#game"] and [r["kind"] for r in rows.values()].count("checkout") == 1
