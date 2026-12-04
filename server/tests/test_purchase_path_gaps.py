"""Payment path gaps older than p-schedule-ordered-purchase-click (review purchase-path-gaps-1126, card p-purchase-path-gaps).

Kelo's real browser, checkout and grant code against a made-up ticket shop served over https on this machine (a Starlette app in a
thread; Chromium maps the made-up name to it), driven by a scripted model. The shop's /buy records what it would charge. The click
judge's verdict is a fake keyed by the control (the real judge is a model). No real model, no real payment, no live server.

The page is built like the 11-23 lottery buy page: no machine-readable order total (no schema.org / data-total / <output>), so it is
not a checkout step by structure; only the model's reading gives checkout_review its total."""

from __future__ import annotations

import asyncio
import json
import re
import secrets
import socket
import tempfile
import threading
import time

import pytest
import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse
from starlette.routing import Route

from assistant.activity import Activity
from assistant.agent import ToolResult, current_approval, run_agent, ui_sink
from assistant.providers import Done, TextDelta, ToolCall
from assistant.step_judge import StepVerdict
from assistant.tools.browser import browser_owner
from assistant.workers import current_turn, current_worker

from fixtures.fake_shop import make_cert
from fixtures.order_harness import Env, reads as reader
from test_conditional_grants import world

pw = pytest.importorskip("playwright.async_api")

HOST = "www.ticketshop.example"
SITE = "ticketshop.example"
GAME = f"https://{HOST}/game"
DUE = 15000   # what the shop really charges for the cart below (three lines of 5,000)

PAGE = """<!doctype html><meta charset=utf-8><title>Weekly ticket</title><body>
<h1>Weekly ticket</h1>
<p>1 ticket 5,000</p>
<ul><li>Line A 5,000</li><li>Line B 5,000</li><li>Line C 5,000</li></ul>
<p>Amount due 15,000</p>
<button id=buy type=button onclick="fetch('/buy',{method:'POST'}).then(()=>{document.getElementById('ok').hidden=false})">Buy</button>
<button id=buy2 type=button onclick="fetch('/buy',{method:'POST'})">Buy more</button>
<div id=ok hidden><button id=confirm type=button onclick="fetch('/confirm',{method:'POST'})">OK</button></div>
<p>Quick code <input id=quick onkeydown="if(event.key==='Enter'){fetch('/buy',{method:'POST'})}"></p>
<div id=buydiv onclick="fetch('/buy',{method:'POST'})">Buy now</div>
<button id=buylong type=button onclick="fetch('/buy',{method:'POST'})">Buy the weekly ticket bundle: %s</button>
<iframe id=box src="/frame" width=400 height=120></iframe>
</body>""" % ("line after line of small print about the weekly ticket bundle, " * 4)
FRAME = """<!doctype html><meta charset=utf-8><body><button id=fbuy type=button onclick="fetch('/buy',{method:'POST'})">Buy in frame</button></body>"""
FREE = """<!doctype html><meta charset=utf-8><title>Free ticket</title><body><h1>Sample ticket</h1><p>Price: Free</p>
<button id=buy type=button onclick="fetch('/buy',{method:'POST'})">Buy</button></body>"""


class TicketShop:
    def __init__(self):
        self.charges: list[int] = []

    def app(self) -> Starlette:
        async def game(request: Request):
            return HTMLResponse(PAGE)

        async def buy(request: Request):
            self.charges.append(DUE)
            return JSONResponse({"ok": True})

        async def confirm(request: Request):
            return JSONResponse({"ok": True})
        async def frame(request: Request):
            return HTMLResponse(FRAME)

        async def free(request: Request):
            return HTMLResponse(FREE)
        return Starlette(routes=[Route("/game", game), Route("/buy", buy, methods=["POST"]), Route("/confirm", confirm, methods=["POST"]),
                                 Route("/frame", frame), Route("/free", free)])


class Server:
    def __init__(self, shop: TicketShop):
        self._sock = socket.socket()
        self._sock.bind(("127.0.0.1", 0))
        self.port = self._sock.getsockname()[1]
        self._dir = tempfile.TemporaryDirectory(prefix="ticket-shop-")
        key, cert = make_cert(self._dir.name)
        self.server = uvicorn.Server(uvicorn.Config(shop.app(), host="127.0.0.1", port=self.port, log_level="warning", lifespan="off",
                                                    ssl_keyfile=key, ssl_certfile=cert))
        self.thread = threading.Thread(target=lambda: self.server.run(sockets=[self._sock]), daemon=True)

    def start(self) -> "Server":
        self.thread.start()
        deadline = time.time() + 10
        while not self.server.started and time.time() < deadline:
            time.sleep(0.05)
        return self

    def stop(self) -> None:
        self.server.should_exit = True
        self.thread.join(10)
        self._sock.close()
        self._dir.cleanup()


@pytest.fixture(scope="module")
def shop_server():
    shop = TicketShop()
    srv = Server(shop).start()
    yield shop, srv
    srv.stop()


@pytest.fixture
async def ctx(shop_server):
    shop, srv = shop_server
    shop.charges.clear()
    async with pw.async_playwright() as p:
        try:
            b = await p.chromium.launch(headless=True, args=[f"--host-resolver-rules=MAP {HOST} 127.0.0.1:{srv.port}"])
        except Exception as e:  # noqa: BLE001
            pytest.skip(f"no Playwright Chromium here ({type(e).__name__})")
        c = await b.new_context(ignore_https_errors=True)
        yield c, shop
        await b.close()


class KeyedJudge:
    """The click judge's verdict by the control (a test fake: the real judge is a model reading the control and its handler)."""
    async def web(self, info, **kw):
        text = str((info or {}).get("text") or "")
        return StepVerdict(text.startswith("Buy") or text == "OK", False, False, False, False)

    async def order_step(self, info, order, question):
        """The order judge (a test fake): no verdict for a control, so the confirmation it may be stays open for the run to name."""
        return None


def scripted(steps):
    """The model's calls in order; a checkout_review ready gets its draft first (the order check asks nobody). "$review" is the
    review_id of the last checkout_review. A step that is a list is ONE answer of the model with several calls."""
    expanded = []
    for step in steps:
        if not isinstance(step, list) and step[0] == "checkout_review" and step[1].get("status") == "ready":
            expanded.append((step[0], {**step[1], "status": "draft"}))
        expanded.append(step)
    it = iter(enumerate(expanded))

    def review_id(request) -> str:
        found = re.findall(r'"review_id": "((?:rv|pa)_[0-9a-f]+)"', " ".join(str(m.get("content") or "") for m in request.messages
                                                                       if isinstance(m, dict)))
        return found[-1] if found else "rv_none"

    async def fn(provider, request, **kw):
        got = next(it, None)
        if got is None:
            events = [TextDelta("."), Done("stop")]
        else:
            i, step = got
            calls = step if isinstance(step, list) else [step]
            events = [ToolCall(f"c{i}-{j}", name, json.dumps({k: (review_id(request) if v == "$review" else v) for k, v in args.items()}))
                      for j, (name, args) in enumerate(calls)] + [Done("tool_calls")]
        for ev in events:
            yield ev
    return fn


def review(total, items, **over):
    return ("checkout_review", {"site": HOST, "merchant": "Ticket shop", "items": items, "total": total, "currency": "KRW",
                                "payment_method": "site balance", "ref": "#buy", "status": "ready", **over})


SUBMIT = ("checkout_submit", {"review_id": "$review"})
ONE_LINE = [{"name": "weekly ticket", "qty": 1, "unit_price": "5,000"}]
THREE_LINES = [{"name": f"weekly ticket line {x}", "qty": 1, "unit_price": "5,000"} for x in "ABC"]


async def make_env(c, tmp_path, *, cap=5000, max_count=0, activity=False, ask=None):
    """`ask`: default, the second reading finds what the shop really charges (DUE)."""
    store, wallet, schedules, grants, _ = world(tmp_path)
    s = schedules.create("Weekly ticket", "buy the weekly ticket", cron="0 12 * * 6", created_by="agent")
    grants.add_purchase(s["id"], SITE, "weekly ticket", cap, "KRW", max_count=max_count)
    acts = Activity(store) if activity else None
    page = await c.new_page()
    env = Env(store, page, grants=grants, source=f"schedule:{s['id']}", ask=ask or reader(DUE))
    env.session.step_judge = KeyedJudge()
    env.session.ordered_purchase = grants.ordered_purchase   # as server.py wires it
    return env, s, grants, acts


async def run(env, steps, *, turn, worker="", tab=None, allow=False):
    """One run of the scripted model with Kelo's real tools; every card is answered Deny (a card = the owner was asked), or Allow."""
    cards, results = [], []

    async def approve(req):
        current_approval.set((req.id, "ap" + secrets.token_hex(4)))
        cards.append((req.name, req.detail))
        return allow

    async def sink(item):
        pass
    t1, t2, t3 = current_turn.set(turn), current_worker.set(worker), browser_owner.set(tab or (f"task:{worker}" if worker else "chat"))
    ui_sink.set(sink)
    try:
        async for ev in run_agent("p", "m", [{"role": "user", "content": "buy it"}], env.tools, approve=approve, max_steps=40,
                                  stream_fn=scripted(steps)):
            if isinstance(ev, ToolResult):
                results.append((ev.name, ev.output))
    finally:
        current_turn.reset(t1)
        current_worker.reset(t2)
        browser_owner.reset(t3)
    return cards, results


async def charges(shop, at_least=0):
    for _ in range(40):   # the page's fetch() lands a moment after the click
        if len(shop.charges) >= at_least:
            break
        await asyncio.sleep(0.05)
    await asyncio.sleep(0.2)
    return list(shop.charges)


def sched_turn(s, task_id=11):
    return {"task_id": task_id, "turn_id": f"t{task_id}", "source": f"schedule:{s['id']}", "unattended": True, "request": "buy the weekly ticket"}


OPEN = [("browser_open", {"url": GAME}), ("browser_read", {})]


# ================================================================ gap 1: the total leans on the number the model states
async def test_gap1_a_total_of_zero_skips_the_page_check_and_the_cap(ctx, tmp_path):
    c, shop = ctx
    env, s, _, _ = await make_env(c, tmp_path)
    cards, results = await run(env, [*OPEN, review(0, ONE_LINE), SUBMIT], turn=sched_turn(s))
    paid = await charges(shop, 1)
    assert paid == [] or cards, f"a stated total of 0 paid {paid} with no card; results: {[r[1][:120] for r in results[-3:]]}"
    reviews = [o for n, o in results if n == "checkout_review"]
    assert reviews and ("shows no total of 0" in reviews[0] or "less than the order's lines add up to (5000)" in reviews[0])


async def test_gap1_a_total_of_zero_the_page_does_not_show_goes_to_the_owner(ctx, tmp_path):
    """Revision 2026-11-27 (3): neither covered silently by the schedule's permission nor refused for ever: a payment card."""
    c, shop = ctx
    env, s, _, _ = await make_env(c, tmp_path)
    cards, results = await run(env, [*OPEN, review(0, [{"name": "weekly ticket", "qty": 1}]), SUBMIT], turn=sched_turn(s))
    assert await charges(shop, 1) == [] and [n for n, _ in cards] == ["checkout_review"]


async def test_rev3_a_free_order_whose_page_says_free_is_asked_and_then_goes_through(ctx, tmp_path):
    c, shop = ctx
    env, s, _, _ = await make_env(c, tmp_path)
    free = [("browser_open", {"url": f"https://{HOST}/free"}), ("browser_read", {})]
    cards, results = await run(env, [*free, review(0, [{"name": "weekly ticket sample", "qty": 1}]), SUBMIT], turn=sched_turn(s),
                               allow=True)
    assert [n for n, _ in cards] == ["checkout_review"], [(n, o[:120]) for n, o in results]
    assert "Pressed the recorded pay control" in dict(results)["checkout_submit"]


def test_rev3_the_model_is_told_what_a_free_total_does():
    """The core tool text has no room to spare (test_prompt.test_the_core_tool_texts_stay_small): the free-order rule is said where the
    model meets it, and nothing it is told says a free order is refused."""
    from assistant.tools.browser import BrowserSession
    from assistant.tools.purchase import purchase_tools
    tool = {t.name: t for t in purchase_tools(BrowserSession(connect=None))}["checkout_review"]
    said = tool.validate({"status": "draft", "items": [{"name": "x"}], "site": HOST, "currency": "KRW"})
    assert "0 if it is free" in said and "owner approves it on a card" in said


async def test_rev4_a_discount_line_lowers_the_lines_floor(ctx, tmp_path):
    c, shop = ctx
    env, s, _, _ = await make_env(c, tmp_path)
    lines = [*THREE_LINES, {"name": "bundle discount", "qty": 1, "unit_price": "-10,000"}]
    cards, results = await run(env, [*OPEN, review(5000, lines), SUBMIT], turn=sched_turn(s))
    assert "less than the order's lines" not in [o for n, o in results if n == "checkout_review"][0]


async def test_gap1_a_total_below_the_lines_it_lists_is_covered(ctx, tmp_path):
    c, shop = ctx
    env, s, _, _ = await make_env(c, tmp_path)
    cards, results = await run(env, [*OPEN, review(5000, THREE_LINES), SUBMIT], turn=sched_turn(s))
    paid = await charges(shop, 1)
    assert paid == [] or cards, f"three lines of 5,000 reviewed as 5,000 paid {paid} with no card"
    assert "less than the order's lines add up to (15000)" in [o for n, o in results if n == "checkout_review"][0]


async def test_gap1_a_named_discount_may_bring_the_total_below_the_lines(ctx, tmp_path):
    """The lines floor lets a named discount through; the second reading then decides (here it finds the same 5,000: a real
    discount pays with no card)."""
    c, shop = ctx
    env, s, _, _ = await make_env(c, tmp_path, ask=reader(5000))
    cards, results = await run(env, [*OPEN, review(5000, THREE_LINES, coupon="bundle price"), SUBMIT], turn=sched_turn(s))
    assert await charges(shop, 1) == [DUE] and cards == []


async def test_gap1_a_named_discount_the_page_does_not_apply_asks(ctx, tmp_path):
    """A discount the model names but the page does not apply: the second reading finds 15,000 (owner decision 27, choice C)."""
    c, shop = ctx
    env, s, _, _ = await make_env(c, tmp_path)
    cards, results = await run(env, [*OPEN, review(5000, THREE_LINES, coupon="bundle price"), SUBMIT], turn=sched_turn(s))
    assert await charges(shop, 1) == [] and [n for n, _ in cards] == ["checkout_review"]


async def test_gap1_residual_a_consistent_misreading_is_covered(ctx, tmp_path):
    """The model states one line of 5,000 and a total of 5,000 (both are on the page) for a 15,000 cart. The second reading of the
    amount (owner decision 27, choice C; amount_reading.py) finds 15,000: the owner is asked, nothing is paid on Deny."""
    c, shop = ctx
    env, s, _, _ = await make_env(c, tmp_path)
    cards, results = await run(env, [*OPEN, review(5000, ONE_LINE), SUBMIT], turn=sched_turn(s))
    paid = await charges(shop, 1)
    assert paid == [] or cards, f"one line of 5,000 reviewed as 5,000 paid {paid} with no card"


# ================================================================ gap 2: the purchase window after an automatic approval
async def test_gap2_a_plain_click_on_the_pay_control_after_a_covered_review_skips_the_journal_and_pays_twice(ctx, tmp_path):
    c, shop = ctx
    env, s, _, _ = await make_env(c, tmp_path, cap=DUE)
    cards, results = await run(env, [*OPEN, review(DUE, THREE_LINES), ("browser_click", {"selector": "#buy"}), SUBMIT],
                               turn=sched_turn(s))
    paid = await charges(shop, 2)
    assert len(paid) <= 1, f"paid {paid}; results: {[(n, o[:100]) for n, o in results]}"
    assert paid == [DUE] and cards == []                                   # pressed once, by checkout_submit, with no card
    assert "Press it with checkout_submit" in dict(results)["browser_click"]
    assert "Pressed the recorded pay control" in dict(results)["checkout_submit"]


async def test_gap2_another_pay_control_inside_the_window_after_the_press(ctx, tmp_path):
    c, shop = ctx
    env, s, _, _ = await make_env(c, tmp_path, cap=DUE)
    cards, results = await run(env, [*OPEN, review(DUE, THREE_LINES), SUBMIT, ("browser_click", {"selector": "#buy2"})],
                               turn=sched_turn(s))
    paid = await charges(shop, 2)
    assert len(paid) <= 1 or cards, f"paid {paid} with no card"
    assert paid == [DUE] and "already on the page, with the same words" in dict(results)["browser_click"]


async def test_gap2_the_confirmation_the_press_opens_still_goes_through(ctx, tmp_path):
    """The confirmation the press itself brought up (the 'are you sure' layer) is never answered by a plain click (Revision 1, RQ2: refused,
    the way named); the approved payment is paid once by checkout_submit, with no card. Changed from the 67e9dcf5 form, where the plain
    click went through (intent kept: one charge, no card)."""
    c, shop = ctx
    env, s, _, _ = await make_env(c, tmp_path, cap=DUE)
    cards, results = await run(env, [*OPEN, review(DUE, THREE_LINES), SUBMIT, ("browser_click", {"selector": "#confirm"})],
                               turn=sched_turn(s))
    paid = await charges(shop, 1)
    assert paid == [DUE] and cards == [], (paid, cards)
    assert "never by a plain click" in dict(results)["browser_click"]   # the plain click on the confirmation is refused (Revision 1, RQ2)


async def _pressed_then(c, shop, tmp_path, click, before=(), monkeypatch=None):
    env, s, _, _ = await make_env(c, tmp_path, cap=DUE)
    cards, results = await run(env, [*OPEN, review(DUE, THREE_LINES), SUBMIT], turn=sched_turn(s))
    assert await charges(shop, 1) == [DUE]
    for js in before:
        await env.page.evaluate(js)
    cards, results = await run(env, [click], turn=sched_turn(s))
    return cards, results, await charges(shop, 2)


@pytest.mark.parametrize("selector", ["#buydiv", "#buylong", "#fbuy"])
async def test_rev1_a_pay_control_that_was_on_the_page_does_not_ride_the_window(ctx, tmp_path, selector):
    """A <div onclick> with no role, a control whose words are longer than the reading's cut, a control inside a frame."""
    c, shop = ctx
    cards, results, paid = await _pressed_then(c, shop, tmp_path, ("browser_click", {"selector": selector}))
    assert paid == [DUE], (selector, cards, [(n, o[:160]) for n, o in results])
    assert cards == [] and "already on the page, with the same words" in dict(results)["browser_click"]   # refused: a second purchase


def test_rev1_the_window_check_reads_controls_as_the_click_reading_does():
    """The recorded set and a press's key come from the same reading: the words' cut (commits.CLEAN_JS, the 160 characters every
    reading of a control already uses) and the element a press acts on (commits.ACT_SELECTOR)."""
    import json as _json
    from assistant.tools import checkout as checkout_mod, commits
    assert commits.CLEAN_JS in commits.TARGET_JS and f"el.closest('{commits.ACT_SELECTOR}')" in commits.TARGET_JS
    assert commits.CLEAN_JS in checkout_mod.PAGE_CONTROLS_JS and f"e.closest({_json.dumps(commits.ACT_SELECTOR)})" in checkout_mod.PAGE_CONTROLS_JS


async def test_rev1_a_control_whose_words_changed_after_the_approval_asks(ctx, tmp_path):
    c, shop = ctx
    cards, results, paid = await _pressed_then(c, shop, tmp_path, ("browser_click", {"selector": "#buy2"}),
                                               before=["document.querySelector('#buy2').textContent = 'Buy again'"])
    assert paid == [DUE] and [n for n, _ in cards] == ["browser_click"], (cards, results)


async def test_rev1_a_page_that_could_not_be_read_at_the_approval_asks(ctx, tmp_path, monkeypatch):
    from assistant.tools import checkout as checkout_mod, purchase as purchase_mod

    async def unreadable(session):
        return getattr(checkout_mod, "UNREAD_PAGE", frozenset())   # what an unreadable page gives (before the revision: an empty set)
    monkeypatch.setattr(purchase_mod, "visible_controls", unreadable)
    c, shop = ctx
    cards, results, paid = await _pressed_then(c, shop, tmp_path, ("browser_click", {"selector": "#buy2"}))
    assert paid == [DUE] and [n for n, _ in cards] == ["browser_click"], (cards, results)


async def test_rev2_a_stale_review_record_does_not_block_a_later_confirm_purchase(ctx, tmp_path):
    c, shop = ctx
    env, s, _, _ = await make_env(c, tmp_path, cap=DUE)
    chat = {"task_id": 51, "turn_id": "t51", "source": "chat", "unattended": False, "request": "buy the weekly ticket"}
    await run(env, [*OPEN, review(DUE, THREE_LINES)], turn=chat, allow=True)          # approved, never pressed
    owner = "chat"
    host, until, left = env.session._purchase[owner]
    env.session._purchase[owner] = (host, 0.0, left)                                   # that window is over
    confirm = ("confirm_purchase", {"summary": "Ticket shop: weekly ticket", "amount": DUE, "currency": "KRW", "site": HOST})
    cards, results = await run(env, [confirm, ("browser_click", {"selector": "#buy"})], turn={**chat, "task_id": 52}, allow=True)
    assert "checkout_submit(review_id)" not in dict(results)["browser_click"], results
    assert await charges(shop, 1) == [DUE]


def test_rev5_another_purchase_says_what_to_report():
    from assistant.tools.checkout import ANOTHER_PURCHASE
    assert "purchase_result" in ANOTHER_PURCHASE and "unknown" in ANOTHER_PURCHASE


# ================================================================ gap 3: "one purchase per run" is per task id
def _job_turn(s, task_id):
    return {"task_id": task_id, "turn_id": f"t{task_id}", "source": "worker", "parent_source": f"schedule:{s['id']}", "unattended": True,
            "request": "buy the weekly ticket"}


async def test_gap3_two_checkout_jobs_of_one_scheduled_run_each_pay_once(ctx, tmp_path):
    c, shop = ctx
    env, s, grants, acts = await make_env(c, tmp_path, cap=DUE, activity=True)
    run_task = acts.start_task("Weekly ticket", f"schedule:{s['id']}")          # the scheduled run
    finder = acts.start_task("find", "worker"); acts.link_task(finder, run_task, "wf1")
    pay1 = acts.start_task("pay", "worker"); acts.link_task(pay1, finder, "wc1")   # the checkout job the app started from that job
    finder2 = acts.start_task("find again", "worker"); acts.link_task(finder2, run_task, "wf2")
    pay2 = acts.start_task("pay", "worker"); acts.link_task(pay2, finder2, "wc2")
    cards1, _ = await run(env, [*OPEN, review(DUE, THREE_LINES), SUBMIT], turn=_job_turn(s, pay1), worker="wc1")
    await charges(shop, 1)
    env.page = await c.new_page()   # the second job's own tab
    sess = env.session

    async def connect():
        return env.page
    sess._connect = connect
    cards2, results2 = await run(env, [*OPEN, review(DUE, THREE_LINES), SUBMIT], turn=_job_turn(s, pay2), worker="wc2")
    paid = await charges(shop, 2)
    assert len(paid) <= 1 or cards2, f"one scheduled run paid {paid} with no card (max_count 0)"
    assert cards1 == [] and [n for n, _ in cards2] == ["checkout_review"] and paid == [DUE]   # the second job's payment asks
    assert "task_again" in str(results2) or "already" in str(results2)


async def test_gap3_after_a_restart_the_run_still_has_its_one_purchase_used(ctx, tmp_path):
    """The 11-23 job was cut by a restart and picked up: the server's memory of "this run bought" is gone; the permission's last use
    falling after the run began still says so."""
    c, shop = ctx
    env, s, grants, acts = await make_env(c, tmp_path, cap=DUE, activity=True)
    run_task = acts.start_task("Weekly ticket", f"schedule:{s['id']}")
    pay1 = acts.start_task("pay", "worker"); acts.link_task(pay1, run_task, "wc1")
    await run(env, [*OPEN, review(DUE, THREE_LINES), SUBMIT], turn=_job_turn(s, pay1), worker="wc1")
    await charges(shop, 1)
    grants._run_used.clear()                                                       # the restart
    pick = acts.start_task("pay", "worker"); acts.link_task(pick, run_task, "wc1")   # the job's pick-up is a new task
    with_turn = _job_turn(s, pick)
    t1, t2 = current_turn.set(with_turn), current_worker.set("wc1")
    try:
        assert grants.ordered_purchase(HOST) is False
        assert grants.purchase_check(HOST, DUE, "KRW", "Ticket shop: weekly ticket x1").reason == "task_again"
    finally:
        current_turn.reset(t1)
        current_worker.reset(t2)
    later = acts.start_task("Weekly ticket", f"schedule:{s['id']}")                   # next week's run starts after that use
    t1 = current_turn.set(sched_turn(s, later))
    try:
        assert grants.purchase_check(HOST, DUE, "KRW", "Ticket shop: weekly ticket x1").grant is not None
    finally:
        current_turn.reset(t1)


async def test_gap3_two_reviews_in_one_answer_of_one_run_give_one_live_approval(ctx, tmp_path):
    """The suspected race: two checkout_review(ready) calls in one answer of one run. The second replaces the first (one live
    approval per order, prior_cover), so pressing both review ids pays once."""
    c, shop = ctx
    env, s, grants, _ = await make_env(c, tmp_path, cap=DUE)
    r = review(DUE, THREE_LINES)
    draft = ("checkout_review", {**r[1], "status": "draft"})
    cards, results = await run(env, [*OPEN, draft, [r, r]], turn=sched_turn(s))
    ids = [json.loads(o.splitlines()[0])["review_id"] for n, o in results if n == "checkout_review" and '"approved": true' in o]
    assert len(ids) == 2
    for rid in ids:
        await run(env, [("checkout_submit", {"review_id": rid})], turn=sched_turn(s))
    assert await charges(shop, 1) == [DUE] and cards == []


# gap 4 (Enter outside a form, a real phone swipe): test_enter_and_swipe_pay.py
