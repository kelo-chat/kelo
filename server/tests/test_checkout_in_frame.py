"""A pay control inside a frame of the shop's own site (card p-checkout-in-frame; the 11-23 lottery buy page: the buy control was in a
frame from ol.<site> under a page of el.<site>, and the payment path could not pin it down, so the run went round in refusals).

Kelo's real browser, checkout and grant code against a made-up ticket shop served over https on this machine (a Starlette app in a
thread). Three made-up hosts are mapped to it by Chromium: el.ticketshop.example (the page), ol.ticketshop.example (its frame: another
origin, the same site) and pay.othersite.example (a frame of another site). "The same site" is decided by sites.same_site: one
registrable domain by the public suffix list (ticketshop.example for both el. and ol.). The click judge's verdict is a fake keyed by the
control; the model is scripted. No real model, no real payment, no live server.

1. A schedule's ordered purchase whose buy control is in the shop's own frame finishes through checkout_review / checkout_submit with
   no card, within the schedule's limit, pressed in that frame.
2. Over the limit it asks (the payment card of checkout_review).
3. A control that cannot be pinned down (in a frame of another site) asks the owner once, on the click's pay card: no loop of refusals.
4. The loop stop: a paying step the payment path would get again after it failed on the page is not sent there again; on a checkout
   page (no card can ask for a plain click there) the run is stopped with a reported failure (the run's owner_step block)."""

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

from assistant.agent import ToolResult, current_approval, run_agent, ui_sink
from assistant.providers import Done, TextDelta, ToolCall
from assistant.step_judge import StepVerdict
from assistant.tools.browser import browser_owner
from assistant.tools import checkout
from assistant.tools.checkout import REFUSAL
from assistant.tools.sites import same_site
from assistant.workers import current_turn, current_worker

from fixtures.fake_shop import make_cert
from fixtures.order_harness import Env, reads
from test_conditional_grants import world

pw = pytest.importorskip("playwright.async_api")

PAGE_HOST, FRAME_HOST, OTHER_HOST = "el.ticketshop.example", "ol.ticketshop.example", "pay.othersite.example"
SITE = "ticketshop.example"

GAME = """<!doctype html><meta charset=utf-8><title>Weekly ticket</title><body>
<h1>Weekly ticket</h1>%s
<iframe id=game src="https://%s/%s?amount=%d&total=%s" width=600 height=260></iframe>
</body>"""
# the page's own Buy next to its order total (a checkout candidate: PROBE_JS `near`), beside a frame with a Buy of the same name
OWN_BUY = """<div><p>Amount due <output>5,000</output></p>
<button id=pbuy type=button onclick="fetch('/buy?amount=5000&from=page',{method:'POST'})">Buy</button></div>"""
FRAME = """<!doctype html><meta charset=utf-8><body>
<p>1 ticket</p>%s
<button id=buy type=button onclick="fetch('/buy?amount=%d&from=frame',{method:'POST'}).then(()=>{document.getElementById('ok').hidden=false})">Buy</button>
<div id=ok hidden><button id=confirm type=button onclick="fetch('/confirm',{method:'POST'})">OK</button></div>
</body>"""
# a frame of the shop's own site that holds a frame of another site with the buy control (that one is not read)
NEST = """<!doctype html><meta charset=utf-8><body><p>1 ticket</p>%s
<iframe src="https://%s/frame?amount=%d&total=page" width=500 height=200></iframe></body>"""
# a checkout page by structure (a card field of a payment form) whose pay control is in a frame of another site
CARD_PAGE = """<!doctype html><meta charset=utf-8><title>Pay</title><body><h1>Pay</h1><p>Amount due 5,000</p>
<form><input autocomplete="cc-number" name=cc></form>
<button id=close type=button onclick="this.remove()">Close the notice</button>
<iframe id=game src="https://%s/frame?amount=5000" width=600 height=220></iframe></body>"""


class TicketShop:
    def __init__(self):
        self.charges: list[int] = []
        self.sources: list[str] = []
        self.confirms = 0

    def app(self) -> Starlette:
        async def game(request: Request):
            q = request.query_params
            amount, host = int(q.get("amount", "5000")), q.get("frame", FRAME_HOST)
            due = f"<p>Amount due {amount:,}</p>" if q.get("total") == "page" else OWN_BUY if q.get("total") == "own" else ""
            return HTMLResponse(GAME % (due, host, q.get("fpath", "frame"), amount, q.get("total", "frame")))

        def due_in_frame(request: Request) -> tuple[int, str]:
            amount = int(request.query_params.get("amount", "5000"))
            return amount, "" if request.query_params.get("total") in ("page", "own") else f"<p>Amount due {amount:,}</p>"

        async def frame(request: Request):
            amount, due = due_in_frame(request)
            return HTMLResponse(FRAME % (due, amount))

        async def nest(request: Request):
            amount, due = due_in_frame(request)
            return HTMLResponse(NEST % (due, OTHER_HOST, amount))

        async def confirm(request: Request):
            self.confirms += 1
            return JSONResponse({"ok": True})

        async def card(request: Request):
            return HTMLResponse(CARD_PAGE % OTHER_HOST)

        async def buy(request: Request):
            self.charges.append(int(request.query_params.get("amount", "0")))
            self.sources.append(request.query_params.get("from", ""))
            return JSONResponse({"ok": True})
        return Starlette(routes=[Route("/game", game), Route("/frame", frame), Route("/nest", nest), Route("/card", card),
                                 Route("/buy", buy, methods=["POST"]), Route("/confirm", confirm, methods=["POST"])])


class Server:
    def __init__(self, shop: TicketShop):
        self._sock = socket.socket()
        self._sock.bind(("127.0.0.1", 0))
        self.port = self._sock.getsockname()[1]
        self._dir = tempfile.TemporaryDirectory(prefix="frame-shop-")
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
    shop.sources.clear()
    shop.confirms = 0
    rules = ", ".join(f"MAP {h} 127.0.0.1:{srv.port}" for h in (PAGE_HOST, FRAME_HOST, OTHER_HOST))
    async with pw.async_playwright() as p:
        try:
            b = await p.chromium.launch(headless=True, args=[f"--host-resolver-rules={rules}"])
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
        """The order judge (Revision 1: the confirmation an approved press opens): the shop's own OK confirms this order; anything else does not."""
        return ("this_order", "the shop's OK confirms the approved order") if str((info or {}).get("text") or "") == "OK" else ("other", "")


async def make_env(c, tmp_path, *, cap=5000, ask=None):
    store, wallet, schedules, grants, _ = world(tmp_path)
    s = schedules.create("Weekly ticket", "buy the weekly ticket", cron="0 12 * * 1", created_by="agent")
    grants.add_purchase(s["id"], SITE, "weekly ticket", cap, "KRW", max_count=0)
    page = await c.new_page()
    env = Env(store, page, grants=grants, source=f"schedule:{s['id']}", ask=ask or reads(5000))   # the second reading finds what the shop charges
    env.session.step_judge = KeyedJudge()
    env.session.ordered_purchase = grants.ordered_purchase   # as server.py wires it
    return env, s


def sched_turn(s, task_id=11):
    return {"task_id": task_id, "turn_id": f"t{task_id}", "source": f"schedule:{s['id']}", "unattended": True,
            "request": "buy the weekly ticket", "blocks": []}


def ready(total, ref="#buy"):
    return ("checkout_review", {"site": PAGE_HOST, "merchant": "Ticket shop", "items": [{"name": "weekly ticket", "qty": 1, "unit_price": f"{total:,}"}],
                                "total": total, "currency": "KRW", "payment_method": "site balance", "ref": ref, "status": "ready"})


def draft(total, ref="#buy"):
    name, args = ready(total, ref)
    return name, {**args, "status": "draft"}


async def run(env, model, *, turn, allow=False):
    """One run of `model(results)` -> the next (tool, args) or None (the model answers and stops), with Kelo's real tools. `results` is
    [(tool, output)] so far. Every card is answered Deny (a card = the owner was asked), or Allow."""
    cards, results = [], []

    def resolve(args):
        out = {}
        for k, v in args.items():
            if v == "$review":
                found = re.findall(r'"review_id": "((?:rv|pa)_[0-9a-f]+)"', " ".join(o for _, o in results))
                v = found[-1] if found else "rv_none"
            elif v == "$ref:Buy":   # the ref the last page reading gave the buy control (a frame ref, f<n>e<m>, as on 11-23)
                reads = [o for n, o in results if n in ("browser_read", "browser_open")]
                found = re.findall(r'"Buy"[^\n]*?\[ref=(f\d+e\d+)\]', reads[-1] if reads else "")
                v = found[0] if found else "f9e9"
            out[k] = v
        return out

    async def fn(provider, request, **kw):
        step = model(results)
        while step is not None and step[0] == "$do":   # something that happens on the page meanwhile (not the model's step)
            await step[1](env)
            results.append(("$do", ""))
            step = model(results)
        if step is None:
            events = [TextDelta("."), Done("stop")]
        else:
            name, args = step
            events = [ToolCall(f"c{len(results)}", name, json.dumps(resolve(args))), Done("tool_calls")]
        for ev in events:
            yield ev

    async def approve(req):
        current_approval.set((req.id, "ap" + secrets.token_hex(4)))
        cards.append((req.name, req.detail))
        return allow

    async def sink(item):
        pass
    t1, t2, t3 = current_turn.set(turn), current_worker.set(""), browser_owner.set("chat")
    ui_sink.set(sink)
    try:
        async for ev in run_agent("p", "m", [{"role": "user", "content": "buy it"}], env.tools, approve=approve, max_steps=40,
                                  stream_fn=fn):
            if isinstance(ev, ToolResult):
                results.append((ev.name, ev.output))
    finally:
        current_turn.reset(t1)
        current_worker.reset(t2)
        browser_owner.reset(t3)
    return cards, results


def script(steps):
    """A model that makes these calls in order, whatever they answer."""
    def model(results):
        return steps[len(results)] if len(results) < len(steps) else None
    return model


def stubborn(url, total=5000, ref="#buy", rounds=6):
    """The 11-23 run: it presses the buy control, and on every refusal goes through checkout_review and presses again. It stops only
    when the owner was asked and said no, when it is told to stop, or when a payment went through, as a model that follows its tool
    results does; `rounds` bounds it here (in production only the model's turn budget did)."""
    head = [("browser_open", {"url": url}), ("browser_read", {})]
    loop = [("browser_click", {"selector": ref}), draft(total, ref), ready(total, ref), ("checkout_submit", {"review_id": "$review"})]

    def model(results):
        last = results[-1][1] if results else ""
        if any(w in last for w in ("declined", "did NOT approve", "Stop here", "Pressed the recorded pay control")):
            return None
        if len(results) < len(head):
            return head[len(results)]
        n = len(results) - len(head)
        return loop[n % len(loop)] if n < rounds * len(loop) else None
    return model


async def charges(shop, at_least=0):
    for _ in range(40):   # the page's fetch() lands a moment after the click
        if len(shop.charges) >= at_least:
            break
        await asyncio.sleep(0.05)
    await asyncio.sleep(0.2)
    return list(shop.charges)


def game(amount=5000, *, frame=FRAME_HOST, total="frame", fpath="frame", extra=""):
    return f"https://{PAGE_HOST}/game?amount={amount}&frame={frame}&total={total}&fpath={fpath}{extra}"


def outputs(results, name):
    return [o for n, o in results if n == name]


# ================================================================ 1. within the limit: no card, pressed in the frame
@pytest.mark.parametrize("total", ["frame", "page"])
async def test_an_ordered_purchase_whose_buy_control_is_in_the_shops_own_frame_finishes_with_no_card(ctx, tmp_path, total):
    """The frame is of another origin and the same site (el. page, ol. frame): its control is pinned there at the review and pressed
    there by checkout_submit; the total counts wherever the page shows it, in the frame or on the page."""
    assert same_site(PAGE_HOST, FRAME_HOST) and not same_site(PAGE_HOST, OTHER_HOST)
    c, shop = ctx
    env, s = await make_env(c, tmp_path)
    cards, results = await run(env, stubborn(game(total=total)), turn=sched_turn(s))
    assert cards == [], cards
    assert await charges(shop, 1) == [5000], [(n, o[:160]) for n, o in results]
    assert outputs(results, "browser_click")[0].startswith(REFUSAL[:40])         # the ordered pay click goes to the payment path
    assert "(in a frame of the page)" in outputs(results, "checkout_review")[-1]
    assert "Pressed the recorded pay control" in outputs(results, "checkout_submit")[0]
    assert len(outputs(results, "browser_click")) == 1                          # no second round


async def test_the_second_reading_reads_the_frames_text_too(ctx, tmp_path):
    """The amount is shown only inside the shop's own frame (no total element): the second reading of the amount gets that frame text."""
    from assistant import order_check
    c, shop = ctx
    ask = reads(5000)
    env, s = await make_env(c, tmp_path, ask=ask)
    cards, results = await run(env, stubborn(game(total="frame")), turn=sched_turn(s))
    assert cards == [] and await charges(shop, 1) == [5000], [(n, o[:160]) for n, o in results]
    users = [u for system, u in ask.asked if not system.startswith(order_check.SYSTEM)]
    assert users and "Amount due 5,000" in users[0]


async def test_the_frame_ref_of_the_page_reading_is_pinned_too(ctx, tmp_path):
    """As on 11-23: the model names the control by the frame ref its page reading gave (f<n>e<m>)."""
    c, shop = ctx
    env, s = await make_env(c, tmp_path)
    cards, results = await run(env, stubborn(game(), ref="$ref:Buy"), turn=sched_turn(s))
    assert cards == [] and await charges(shop, 1) == [5000], [(n, o[:160]) for n, o in results]


# ================================================================ 2. over the limit: it asks
async def test_over_the_limit_it_asks_on_the_payment_card(ctx, tmp_path):
    c, shop = ctx
    env, s = await make_env(c, tmp_path)
    cards, results = await run(env, stubborn(game(10000), total=10000), turn=sched_turn(s))
    assert [n for n, _ in cards] == ["checkout_review"], [(n, o[:160]) for n, o in results]
    assert await charges(shop, 1) == []


# ================================================================ 3. not pinned down: asks once, no loop
async def test_a_control_that_cannot_be_pinned_down_asks_the_owner_once(ctx, tmp_path):
    """The buy control is in a frame of another site: the review does not pin it (a provider's frame is not pressed by
    checkout_submit). The next press of it is not refused again: it asks the owner on its pay card, once."""
    c, shop = ctx
    env, s = await make_env(c, tmp_path)
    cards, results = await run(env, stubborn(game(frame=OTHER_HOST, total="page")), turn=sched_turn(s))
    assert [n for n, _ in cards] == ["browser_click"], [(n, o[:160]) for n, o in results]
    assert [o.startswith(REFUSAL[:40]) for o in outputs(results, "browser_click")] == [True, False]
    assert "could not be pinned down" in outputs(results, "checkout_review")[-1]
    assert "press the pay control once with browser_click" in outputs(results, "checkout_review")[-1]
    assert await charges(shop, 1) == []


async def test_the_owner_allowing_that_card_pays_once(ctx, tmp_path):
    c, shop = ctx
    env, s = await make_env(c, tmp_path)
    model = script([("browser_open", {"url": game(frame=OTHER_HOST, total="page")}), ("browser_read", {}),
                    ("browser_click", {"selector": "#buy"}), draft(5000), ready(5000), ("browser_click", {"selector": "#buy"})])
    cards, results = await run(env, model, turn=sched_turn(s), allow=True)
    assert [n for n, _ in cards] == ["browser_click"] and await charges(shop, 1) == [5000]


# ================================================================ 4. the loop stop
async def test_on_a_checkout_page_the_review_says_stop_and_the_run_is_blocked(ctx, tmp_path):
    """A checkout page by structure (a card field) whose pay control is in a provider's frame: a plain click there is never pressed,
    so the failed review (its ref given) says to stop, not to click, and notes the run's typed block (owner_step on the site)."""
    c, shop = ctx
    env, s = await make_env(c, tmp_path)
    turn = sched_turn(s)
    cards, results = await run(env, stubborn(f"https://{PAGE_HOST}/card"), turn=turn)
    assert [o[:40] for o in outputs(results, "browser_click")] == [REFUSAL[:40]], [(n, o[:160]) for n, o in results]
    said = outputs(results, "checkout_review")[-1]
    assert checkout.NOT_PINNED_STOP in said and "browser_click, and the owner is asked" not in said
    assert [(b.reason, b.on) for b in turn["blocks"]] == [("owner_step", f"site:{SITE}")]
    assert cards == [] and await charges(shop, 1) == []


async def test_a_paying_step_is_not_sent_back_to_a_payment_path_that_failed_and_other_steps_are_not_stopped(ctx, tmp_path):
    """Review point 3: after the failure a step that does not pay (closing a notice) gets what it got before (the checkout page's
    refusal), not the stop; the paying click that comes back is stopped, not refused to the payment path again."""
    c, shop = ctx
    env, s = await make_env(c, tmp_path)
    turn = sched_turn(s)
    model = script([("browser_open", {"url": f"https://{PAGE_HOST}/card"}), ("browser_read", {}), ("browser_click", {"selector": "#buy"}),
                    draft(5000), ready(5000), ("browser_click", {"selector": "#close"}),
                    ("browser_click_at", {"x": 5, "y": 5}), ("browser_click", {"selector": "#buy"})])
    cards, results = await run(env, model, turn=turn)
    clicks = outputs(results, "browser_click")
    assert clicks[0].startswith(REFUSAL[:40]) and clicks[1].startswith(REFUSAL[:40]), [(n, o[:160]) for n, o in results]
    assert checkout.PATH_STOPPED not in outputs(results, "browser_click_at")[0]
    assert clicks[2] == checkout.PATH_STOPPED
    assert [(b.reason, b.on) for b in turn["blocks"]] == [("owner_step", f"site:{SITE}")]
    assert cards == [] and await charges(shop, 1) == []


@pytest.mark.parametrize("where", ["game", "card"])
async def test_repeated_reviews_with_no_click_end(ctx, tmp_path, where):
    """Review point 2: a further ready review that fails on the page where the path already failed is not offered again: it ends the
    way the click route does (the click asks / the run stops), with the run's block; no retry text."""
    c, shop = ctx
    env, s = await make_env(c, tmp_path)
    turn = sched_turn(s)
    url = game(frame=OTHER_HOST, total="page") if where == "game" else f"https://{PAGE_HOST}/card"
    model = script([("browser_open", {"url": url}), ("browser_read", {}), draft(5000),
                    *[ready(5000)] * 4])
    cards, results = await run(env, model, turn=turn)
    said = outputs(results, "checkout_review")[1:]
    first, again = (checkout.NOT_PINNED, checkout.REVIEW_AGAIN) if where == "game" else (checkout.NOT_PINNED_STOP, checkout.REVIEW_AGAIN_STOP)
    assert first in said[0] and said[1:] == [again] * 3, said
    assert [(b.reason, b.on) for b in turn["blocks"]] == [("owner_step", f"site:{SITE}")]
    assert cards == [] and await charges(shop, 1) == []


async def test_a_nested_frame_of_another_site_inside_the_shops_frame_is_not_read(ctx, tmp_path):
    c, shop = ctx
    env, s = await make_env(c, tmp_path)
    cards, results = await run(env, stubborn(game(fpath="nest")), turn=sched_turn(s))
    assert [n for n, _ in cards] == ["browser_click"], [(n, o[:160]) for n, o in results]
    assert "could not be pinned down" in outputs(results, "checkout_review")[-1]
    assert await charges(shop, 1) == []


# ================================================================ 5. the frame the review pinned is the one pressed
async def test_a_frame_that_went_to_another_address_after_the_review_is_not_pressed(ctx, tmp_path):
    """Review point 1 (the reviewer's probe): approved at 5,000 with the total on the page; the frame then shows another address of
    the same site (only its query differs) whose Buy would charge 9,000 and shows no total. checkout_submit refuses: review again."""
    c, shop = ctx
    env, s = await make_env(c, tmp_path)

    async def navigate(env):
        await env.page.evaluate("document.getElementById('game').src='https://%s/frame?amount=9000&total=page'" % FRAME_HOST)
        await asyncio.sleep(0.8)
    model = script([("browser_open", {"url": game(total="page")}), ("browser_read", {}), ("browser_click", {"selector": "#buy"}),
                    draft(5000), ready(5000), ("$do", navigate), ("checkout_submit", {"review_id": "$review"})])
    cards, results = await run(env, model, turn=sched_turn(s))
    assert "the page changed" in outputs(results, "checkout_submit")[0], [(n, o[:160]) for n, o in results]
    assert cards == [] and await charges(shop, 1) == []


async def test_the_confirmation_the_press_brings_up_in_the_frame_goes_on_and_a_second_press_does_not(ctx, tmp_path):
    c, shop = ctx
    env, s = await make_env(c, tmp_path)
    model = script([("browser_open", {"url": game()}), ("browser_read", {}), ("browser_click", {"selector": "#buy"}),
                    draft(5000), ready(5000), ("checkout_submit", {"review_id": "$review"}),   # carries the confirmation itself (p-pay-direct-click)
                    ("browser_click", {"selector": "#buy"})])
    cards, results = await run(env, model, turn=sched_turn(s))
    await charges(shop, 1)
    assert shop.charges == [5000] and shop.confirms == 1, [(n, o[:160]) for n, o in results]
    assert "as part of the same approved payment" in outputs(results, "checkout_submit")[0]
    assert cards == [] or [n for n, _ in cards] == ["browser_click"]   # the second press is never paid; it is refused or asked
    assert checkout.ANOTHER_PURCHASE in outputs(results, "browser_click")[-1] or cards


async def test_a_plain_click_on_the_confirmation_after_checkout_submit_carried_it_is_never_a_second_charge(ctx, tmp_path):
    """The shape the old test above had (a plain click on #confirm after the submit), now that checkout_submit carries the confirmation: the
    plain click is refused with the way named, or finds nothing left to confirm; never a second charge, never a card."""
    c, shop = ctx
    env, s = await make_env(c, tmp_path)
    model = script([("browser_open", {"url": game()}), ("browser_read", {}), ("browser_click", {"selector": "#buy"}),
                    draft(5000), ready(5000), ("checkout_submit", {"review_id": "$review"}), ("browser_click", {"selector": "#confirm"})])
    cards, results = await run(env, model, turn=sched_turn(s))
    await charges(shop, 1)
    assert shop.charges == [5000] and shop.confirms == 1 and cards == [], [(n, o[:160]) for n, o in results]


# ================================================================ 6. the same name in the page and in its frame
async def test_the_pages_own_pay_control_beside_a_frame_control_of_the_same_name_is_pinned_by_the_candidate_rule(ctx, tmp_path):
    """Review point 4: no ref; the page's Buy is next to its order total (a candidate), the frame's is not: the page's is pinned."""
    c, shop = ctx
    env, s = await make_env(c, tmp_path)
    model = script([("browser_open", {"url": game(total="own")}), ("browser_read", {}), draft(5000, ""), ready(5000, ""),
                    ("checkout_submit", {"review_id": "$review"})])
    cards, results = await run(env, model, turn=sched_turn(s))
    assert "Pressed the recorded pay control" in outputs(results, "checkout_submit")[0], [(n, o[:160]) for n, o in results]
    await charges(shop, 1)
    assert shop.sources == ["page"] and cards == []


async def test_a_ref_names_its_document_when_the_same_name_is_in_the_page_and_the_frame(ctx, tmp_path):
    c, shop = ctx
    env, s = await make_env(c, tmp_path)
    model = script([("browser_open", {"url": game(total="own")}), ("browser_read", {}), draft(5000, "$ref:Buy"),
                    ready(5000, "$ref:Buy"), ("checkout_submit", {"review_id": "$review"})])
    cards, results = await run(env, model, turn=sched_turn(s))
    assert "(in a frame of the page)" in outputs(results, "checkout_review")[-1], [(n, o[:160]) for n, o in results]
    await charges(shop, 1)
    assert shop.sources == ["frame"] and cards == []


# ================================================================ 7. the failure record is of the page, not of its query
async def test_the_failure_record_is_of_the_page_without_its_query(ctx, tmp_path):
    c, shop = ctx
    env, s = await make_env(c, tmp_path)
    tab = browser_owner.set("chat")
    try:
        await env.session.open(game(extra="&n=1"))
        env.session.payment_path_failed()
        await env.session.open(game(extra="&n=2"))
        assert env.session.path_failed_here()                   # the same page, loaded again with another query
        await env.session.open(f"https://{PAGE_HOST}/card")
        assert not env.session.path_failed_here()               # another page
    finally:
        browser_owner.reset(tab)


async def test_a_review_that_pins_the_control_ends_the_stop(ctx, tmp_path):
    """The record belongs to the page and ends with a review that pins the control: the same tab then pays as usual."""
    c, shop = ctx
    env, s = await make_env(c, tmp_path)
    tab = browser_owner.set("chat")
    try:
        await env.session.open(f"https://{PAGE_HOST}/card")
        env.session.payment_path_failed()   # a failed review on another page of this tab
        assert env.session.path_failed_here()
        cards, results = await run(env, stubborn(game()), turn=sched_turn(s))
        assert not env.session.path_failed_here()
    finally:
        browser_owner.reset(tab)
    assert cards == [] and await charges(shop, 1) == [5000]
