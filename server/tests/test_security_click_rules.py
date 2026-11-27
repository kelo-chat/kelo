"""A browser step judged "security" (tools/commits.py: changes how an account is protected or issues an official document) ALWAYS asks:
no "allow on this site" rule, no earlier allow in the same run, no "keep allowing in this scheduled job" rule, no task grant or order
covers it, and its card offers no way to remember it. Card p-security-click-site-rule.

Real path: create_app (permission Gate, turn_engine.settle / card, POST /api/approvals) with a browser_click whose auto_approve is the
real tools/browser.step_decider. Only the click judge's verdict is fixed (BrowserSession.judge records it as the real one does)."""

from __future__ import annotations

import asyncio
import json

import httpx

from assistant.agent import Tool
from assistant.effects import effect_of
from assistant.providers import Done, ToolCall
from assistant.schedule_grants import action_of
from assistant.server import create_app
from assistant.tools.browser import BrowserSession, browser_owner, step_decider, step_key

from test_server import AUTH, Running, follow
from test_watching import model, say, settings, until

SITE = "https://www.shop.example.com/account"
KINDS = {"#send": "send", "#pw": "security", "#pw2": "security"}


def judged_session() -> BrowserSession:
    """A browser session on SITE whose click judge says KINDS[selector] (recorded where settle reads it, as BrowserSession.judge does)."""
    sess = BrowserSession(connect=None)
    sess.current_url = lambda: SITE
    sess.current_host = lambda: "www.shop.example.com"

    async def judge(tool, args):
        sel = step_key(tool, args)
        kind = KINDS.get(sel, "")
        sess._judged[browser_owner.get()] = (sel, kind, False)
        sess._judged_info[browser_owner.get()] = {"tag": "button", "text": sel}
        return kind
    sess.judge = judge
    return sess


def click_tool(sess, ran):
    async def handler(args):
        ran.append(args["selector"])
        return "clicked"
    return Tool("browser_click", "Click", {"type": "object", "properties": {"selector": {"type": "string"}}}, handler,
                requires_approval=True, auto_approve=step_decider(sess, "browser_click"))


def clicking(plan: dict[str, list[str]]):
    """A fake model: the owner's message names a plan (a key of `plan`); each tool result is followed by the plan's next click."""
    def script(req, n):
        msgs = req.messages
        last_user = max(i for i, m in enumerate(msgs) if m.get("role") == "user")
        text = str(msgs[last_user].get("content"))
        done = sum(1 for m in msgs[last_user:] if m.get("role") == "tool")
        steps = next((v for k, v in plan.items() if k in text), [])
        if done < len(steps):
            return [ToolCall(f"c{done}-{steps[done]}", "browser_click", json.dumps({"selector": steps[done]})), Done("tool_calls")]
        return say("ok")
    return model(script)


async def turn(c, text, answers):
    """One chat turn; each card is answered with the next of `answers`. Returns (cards, answers given back)."""
    tid = (await c.post("/api/turns", json={"text": text})).json()["id"]
    cards, got, after, todo = [], [], 0, list(answers)
    for _ in range(300):
        r = (await c.get(f"/api/turns/{tid}", params={"after": after, "wait": 2})).json()
        after = r["next"]
        for ev in r["events"]:
            if ev["type"] == "approval_request":
                cards.append(ev)
                got.append((await c.post(f"/api/approvals/{ev['approval_id']}", json=todo.pop(0) if todo else {"approve": False})).json())
        if r["done"]:
            return cards, got
    raise AssertionError("turn never ended")


ONCE = {"approve": True}
SITE_RULE = {"approve": True, "remember": "site"}


# ---------------------------------------------------------------- (a) a saved "allow on this site" rule
async def test_a_security_click_asks_although_the_site_has_an_allow_on_this_site_rule(tmp_path):
    sess, ran = judged_session(), []
    fn = clicking({"보내": ["#send"], "보안": ["#pw"]})
    async with Running(create_app(settings(tmp_path, browser_worker=False), tools=[click_tool(sess, ran)], stream_fn=fn, browser=sess)) as srv, \
            httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        cards, got = await turn(c, "보내 눌러", [SITE_RULE])
        assert got[0]["decision"] == "allowed_always" and got[0]["rule"]["site"] == "shop.example.com"   # the site rule exists
        cards, got = await turn(c, "보안 눌러", [ONCE])
        hist = [h["decision"] for h in (await c.get("/api/approvals/history")).json()["items"]]
        print("security click with a site rule: cards =", [(x["name"], x.get("commit")) for x in cards], "ran =", ran, "history =", hist)
        assert [x.get("commit") for x in cards] == ["security"], "a security click passed by the site rule without a card"


# ---------------------------------------------------------------- (b) the security card offers no remember choice
async def test_a_security_card_offers_no_allow_on_this_site_and_remember_site_is_refused(tmp_path):
    sess, ran = judged_session(), []
    fn = clicking({"보안": ["#pw"]})
    async with Running(create_app(settings(tmp_path, browser_worker=False), tools=[click_tool(sess, ran)], stream_fn=fn, browser=sess)) as srv, \
            httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        cards, got = await turn(c, "보안 눌러", [SITE_RULE])
        print("security card can_remember =", cards[0]["can_remember"], " answer =", got[0])
        assert cards[0]["commit"] == "security"
        assert cards[0]["can_remember"] is False and got[0]["remembered"] is False
        assert (await c.get("/api/approvals/rules")).json()["items"] == []


# ---------------------------------------------------------------- an earlier allow in the same run
async def test_a_security_click_asks_after_an_ordinary_click_on_the_site_was_allowed_in_this_run(tmp_path):
    sess, ran = judged_session(), []
    fn = clicking({"둘 다": ["#send", "#pw"]})
    async with Running(create_app(settings(tmp_path, browser_worker=False), tools=[click_tool(sess, ran)], stream_fn=fn, browser=sess)) as srv, \
            httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        cards, got = await turn(c, "둘 다 눌러", [ONCE, ONCE])
        print("send then security in one run: cards =", [x.get("commit") for x in cards])
        assert [x.get("commit") for x in cards] == ["send", "security"]


async def test_a_second_security_click_asks_after_the_first_was_allowed_once_in_this_run(tmp_path):
    sess, ran = judged_session(), []
    fn = clicking({"보안 두": ["#pw", "#pw2"]})
    async with Running(create_app(settings(tmp_path, browser_worker=False), tools=[click_tool(sess, ran)], stream_fn=fn, browser=sess)) as srv, \
            httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        cards, got = await turn(c, "보안 두 개 눌러", [ONCE, ONCE])
        print("security then security in one run: cards =", [x.get("commit") for x in cards])
        assert [x.get("commit") for x in cards] == ["security", "security"]


async def test_an_allowed_security_click_teaches_the_run_nothing_about_the_site(tmp_path):
    """After a security click allowed once, the run's memory must not have learned "browser_action on this host" from it."""
    sess, ran = judged_session(), []
    fn = clicking({"순서": ["#pw", "#send"]})
    async with Running(create_app(settings(tmp_path, browser_worker=False), tools=[click_tool(sess, ran)], stream_fn=fn, browser=sess)) as srv, \
            httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        cards, got = await turn(c, "순서대로 눌러", [ONCE, ONCE])
        print("security then send in one run: cards =", [x.get("commit") for x in cards])
        assert [x.get("commit") for x in cards] == ["security", "send"]


# ---------------------------------------------------------------- "keep allowing in this scheduled job"
async def _sched_run(c, sid, answers):
    run = (await c.post(f"/api/schedules/{sid}/run")).json()
    cards, got, todo = [], [], list(answers)

    async def watch():
        items = (await c.get("/api/approvals/pending")).json()["items"]
        for p in items:
            if p["approval_id"] not in {x["approval_id"] for x in cards}:
                cards.append(p)
                got.append((await c.post(f"/api/approvals/{p['approval_id']}", json=todo.pop(0) if todo else {"approve": False})).json())
        r = (await c.get(f"/api/turns/{run['turn_id']}", params={"after": 0})).json()
        return r["done"]
    await until(watch, tries=600)
    events = await follow(c, run["turn_id"])
    for _ in range(100):
        if not (await c.get(f"/api/schedules/{sid}")).json()["running"]:
            break
        await asyncio.sleep(0.02)
    return cards, got, events


async def test_a_security_click_in_a_scheduled_run_asks_although_the_job_has_a_keep_allowing_rule(tmp_path):
    sess, ran = judged_session(), []
    plan = {"주간점검": ["#send"], "보안점검": ["#pw"]}
    fn = clicking(plan)
    async with Running(create_app(settings(tmp_path, browser_worker=False), tools=[click_tool(sess, ran)], stream_fn=fn, browser=sess, with_schedule_tools=True)) as srv, \
            httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        s = (await c.post("/api/schedules", json={"name": "점검", "prompt": "주간점검", "cron": "0 9 * * 1"})).json()
        # run 1: an ordinary click, kept for this job ("keep allowing in this scheduled job")
        cards, got, _ = await _sched_run(c, s["id"], [{"approve": True, "remember": "schedule"}])
        rules = (await c.get(f"/api/schedules/{s['id']}/rules")).json()["items"]
        print("run 1 cards:", [(x.get("commit"), x["can_remember_schedule"]) for x in cards], "rules:", [(r["tool"], r["site"]) for r in rules])
        assert [(r["tool"], r["site"]) for r in rules] == [("browser_click", "shop.example.com")]
        # run 2 of the same job: a security click on that site must still ask
        plan["주간점검"] = ["#pw"]
        cards2, got2, _ = await _sched_run(c, s["id"], [ONCE])
        print("run 2 (security click, job rule on the site) cards:", [x.get("commit") for x in cards2])
        assert [x.get("commit") for x in cards2] == ["security"], "a security click passed by the scheduled job's rule"


async def test_a_security_card_in_a_scheduled_run_offers_no_keep_allowing(tmp_path):
    sess, ran = judged_session(), []
    fn = clicking({"보안점검": ["#pw"]})
    async with Running(create_app(settings(tmp_path, browser_worker=False), tools=[click_tool(sess, ran)], stream_fn=fn, browser=sess, with_schedule_tools=True)) as srv, \
            httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        s = (await c.post("/api/schedules", json={"name": "보안", "prompt": "보안점검", "cron": "0 9 * * 1"})).json()
        cards, got, _ = await _sched_run(c, s["id"], [{"approve": True, "remember": "schedule"}])
        print("scheduled security card: can_remember_schedule =", cards[0]["can_remember_schedule"], "can_remember =", cards[0]["can_remember"],
              "answer =", (got[0]["decision"], got[0]["remembered"]))
        assert cards[0]["commit"] == "security"
        assert cards[0]["can_remember_schedule"] is False and cards[0]["can_remember"] is False and got[0]["remembered"] is False
        assert (await c.get(f"/api/schedules/{s['id']}/rules")).json()["items"] == []

# ---------------------------------------------------------------- the other covers, at their own level
async def test_task_grants_orders_and_standing_permissions_never_cover_a_security_click():
    sess = judged_session()

    class Grants:   # a task grant that would cover anything
        def use(self, *a, **kw):
            return True

    class Orders:
        def covers(self, *a, **kw):
            return True

        def start_implicit(self, *a, **kw):
            return None
    sess.use_purchase_action = lambda: True   # even inside a purchase window
    decide = step_decider(sess, "browser_click", grants=Grants(), orders=Orders())
    assert await decide({"selector": "#pw"}) is False
    assert await decide({"selector": "#send"}) is True    # the same grant does cover an ordinary click (the check is real)
    # a schedule's task_allow permission (schedule_grants.action_check -> action_of) sees nothing it could cover
    assert effect_of("browser_click", {"selector": "#pw"}, site="shop.example.com", commit="security") is None
    assert action_of("browser_click", {"selector": "#pw"}, site="shop.example.com", commit="security") is None


def test_a_phone_step_judged_security_or_unknown_is_seen_by_settle():
    """settle reads the phone tap's kind through judged_kind: a "keep allowing in this scheduled job" rule (schedule_rule_ok("android_tap")
    is true) must not cover a security or unknown tap, so settle has to know it (android/tools.py decides "always asks")."""
    from assistant.effects import ALWAYS_ASKS
    from assistant.turn_engine import judged_kind
    class Phone:
        def __init__(self, kind):
            self.kind = kind

        def judge(self, tool, args):
            if self.kind is None:
                raise RuntimeError("no screen")
            return self.kind
    for kind, want in (("security", True), ("unknown", True), (None, True), ("send", False), ("", False), ("setup", False)):
        assert (judged_kind(None, Phone(kind), "android_tap", {"ref": "n1"}) in ALWAYS_ASKS) is want, kind
    assert judged_kind(None, Phone("security"), "browser_click", {}) == ""   # a page step is the browser's to say
    sess = judged_session()
    sess._judged[browser_owner.get()] = ("#pw", "security", False)
    assert judged_kind(sess, None, "browser_click", {"selector": "#pw"}) == "security"
    assert judged_kind(sess, None, "browser_click", {"selector": "#other"}) == ""   # judged for another element: not this one
    assert ALWAYS_ASKS == {"unknown", "security", "pay"}   # "pay": owner 2026-11-26 (test_schedule_ordered_purchase.py)
