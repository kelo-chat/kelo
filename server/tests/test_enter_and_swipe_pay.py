"""Enter outside a form and a real phone swipe are judged by what they commit (card p-enter-and-swipe-pay; owner 2026-11-26 item 22: a
step that pays always asks; Kelo Bot option B for Enter).

Browser: Kelo's real tools against a made-up shop served over https on this machine (test_purchase_path_gaps.Server), a real Chromium,
a scripted model, and the REAL StepJudge whose one model request is a fake (`ask`): it answers by the code it is shown, never by words of
the page. Phone: the fake bridge and a saved screen (fixtures/android/slide_pay.xml) with a fake step judge. No real model, no payment,
no live server."""

from __future__ import annotations

import logging

import pytest
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse
from starlette.routing import Route

from assistant.step_judge import StepJudge, StepVerdict
from assistant.tools.checkout import REFUSAL
from assistant.turn_engine import judged_kind

from fixtures.order_harness import Env
from test_android_tools import Bridge, make, run as run_phone
from test_conditional_grants import world
from test_purchase_path_gaps import Server, charges, run, sched_turn

pw = pytest.importorskip("playwright.async_api")

HOST = "www.keyshop.example"
URL = f"https://{HOST}/page"
PAGE = """<!doctype html><meta charset=utf-8><title>Key shop</title><body>
<h1>Weekly ticket</h1><p>Amount due 5,000</p>
<p>Quick buy <input id=quick onkeydown="if(event.key==='Enter'){fetch('/buy',{method:'POST'})}"></p>
<p>Search <input id=search onkeydown="if(event.key==='Enter'){fetch('/find?q='+this.value)}"></p>
<p>Chat <input id=chat onkeydown="if(event.key==='Enter'){fetch('/send',{method:'POST'})}"></p>
<p>Note <input id=plain></p>
<form><p>In a form <input id=inform name=q></p><button type=submit onclick="return false">Go</button></form>
</body>"""


class KeyShop:
    def __init__(self):
        self.charges: list[int] = []
        self.sent: list[str] = []

    def app(self) -> Starlette:
        async def page(request: Request):
            return HTMLResponse(PAGE)

        async def buy(request: Request):
            self.charges.append(5000)
            return JSONResponse({"ok": True})

        async def send(request: Request):
            self.sent.append("message")
            return JSONResponse({"ok": True})

        async def find(request: Request):
            return JSONResponse({"items": []})
        return Starlette(routes=[Route("/page", page), Route("/buy", buy, methods=["POST"]), Route("/send", send, methods=["POST"]),
                                 Route("/find", find)])


@pytest.fixture(scope="module")
def key_server():
    shop = KeyShop()
    srv = Server(shop).start()
    yield shop, srv
    srv.stop()


@pytest.fixture
async def ctx(key_server):
    shop, srv = key_server
    shop.charges.clear()
    shop.sent.clear()
    async with pw.async_playwright() as p:
        try:
            b = await p.chromium.launch(headless=True, args=[f"--host-resolver-rules=MAP {HOST} 127.0.0.1:{srv.port}"])
        except Exception as e:  # noqa: BLE001
            pytest.skip(f"no Playwright Chromium here ({type(e).__name__})")
        c = await b.new_context(ignore_https_errors=True)
        yield c, shop
        await b.close()


class CodeAsk:
    """The step judge's one model request (StepJudge.ask), faked: it reads the code it is shown (`click_code`) the way a model would
    read what the code does. `answer=None` is a judge that gives no verdict."""
    def __init__(self, answer="by_code"):
        self.answer, self.calls = answer, []

    async def __call__(self, system, user):
        import json
        ctx = json.loads(user)
        self.calls.append(ctx)
        if self.answer is None:
            return None
        code = str(ctx.get("click_code") or "")
        flags = dict.fromkeys(("spends_money", "sends", "deletes", "account_security", "signs_up", "applies", "opts_out"), False)
        flags["spends_money"] = "/buy" in code
        flags["sends"] = "/send" in code
        return flags


async def make_env(c, tmp_path, *, ordered=False, answer="by_code"):
    store, wallet, schedules, grants, _ = world(tmp_path)
    s = schedules.create("Weekly ticket", "buy the weekly ticket", cron="0 12 * * 6", created_by="agent")
    if ordered:
        grants.add_purchase(s["id"], "keyshop.example", "weekly ticket", 5000, "KRW")
    env = Env(store, await c.new_page(), grants=grants, source=f"schedule:{s['id']}")
    ask = CodeAsk(answer)
    env.session.step_judge = StepJudge(ask)
    env.session.ordered_purchase = grants.ordered_purchase
    return env, s, ask


CHAT = {"task_id": 41, "turn_id": "t41", "source": "chat", "unattended": False, "request": "look at the key shop page"}


def enter(field):
    return ("browser_type", {"selector": f"#{field}", "text": "1", "submit": True})


OPEN = [("browser_open", {"url": URL})]


# ---------------------------------------------------------------- browser: Enter in a field outside any form
async def test_an_enter_that_pays_outside_a_form_asks_and_is_judged_once_per_field(ctx, tmp_path):
    c, shop = ctx
    env, _, ask = await make_env(c, tmp_path)
    cards, results = await run(env, [*OPEN, enter("quick"), enter("quick")], turn=CHAT)
    assert [n for n, _ in cards] == ["browser_type", "browser_type"]           # every time: a pay step is never remembered
    assert await charges(shop) == []                                         # denied: nothing paid
    assert len([x for x in ask.calls if "/buy" in str(x.get("click_code"))]) == 1   # the verdict is cached per field and page
    assert env.session._judged["chat"][1] == "pay"


async def test_a_schedule_ordered_purchase_by_enter_goes_to_the_payment_path(ctx, tmp_path):
    c, shop = ctx
    env, s, _ = await make_env(c, tmp_path, ordered=True)
    cards, results = await run(env, [*OPEN, enter("quick")], turn=sched_turn(s))
    assert cards == [] and await charges(shop) == []
    assert REFUSAL in dict(results)["browser_type"]                          # checkout_review / checkout_submit, as for the click


async def test_a_search_box_and_a_chat_box_outside_a_form_raise_no_card(ctx, tmp_path):
    c, shop = ctx
    env, _, ask = await make_env(c, tmp_path)
    cards, results = await run(env, [*OPEN, enter("search"), enter("chat")], turn=CHAT)
    assert cards == []                                                       # option A (a message sent by Enter asks) is not built
    for _ in range(20):
        if shop.sent:
            break
        await __import__("asyncio").sleep(0.05)
    assert shop.sent == ["message"] and await charges(shop) == []


async def test_a_judge_failure_raises_no_card_and_is_logged(ctx, tmp_path, caplog):
    """Unlike a click (no verdict = "unknown", a card): here no verdict would card every search box while the judge is down."""
    c, shop = ctx
    env, _, ask = await make_env(c, tmp_path, answer=None)
    with caplog.at_level(logging.WARNING):
        cards, _ = await run(env, [*OPEN, enter("quick")], turn=CHAT)
    assert cards == [] and ask.calls
    assert any("Enter in a field outside a form: no verdict" in r.getMessage() for r in caplog.records)


async def test_a_field_with_no_key_code_is_not_sent_to_the_judge_and_enter_in_a_form_is_judged_as_before(ctx, tmp_path):
    c, shop = ctx
    env, _, ask = await make_env(c, tmp_path)
    cards, _ = await run(env, [*OPEN, enter("plain")], turn=CHAT)
    assert cards == [] and ask.calls == []                                   # outside a form Enter does nothing by itself
    cards, _ = await run(env, [*OPEN, enter("inform")], turn=CHAT)
    assert cards == [] and len(ask.calls) == 1                               # in a form: the submit is judged, as before


# ---------------------------------------------------------------- phone: a real swipe that drags a control
SLIDE_APP = "com.example.shop/.SlidePayActivity"


class SlideJudge:
    """A fake step judge (StepJudge.phone): the control described 밀어서 결제 spends money; nothing else does."""
    def __init__(self):
        self.calls = []

    async def phone(self, package, activity, item, screen):
        self.calls.append(item.get("desc") or item.get("text"))
        return StepVerdict(item.get("desc") == "밀어서 결제", False, False, False, False)


async def slide_session():
    bridge, session, tools = make(Bridge("slide_pay", SLIDE_APP))
    session.step_judge = SlideJudge()
    await run_phone(tools, "android_look")
    return bridge, session, tools


async def test_a_real_swipe_that_drags_a_pay_control_asks():
    _, session, tools = await slide_session()
    handle = next(i for i in session.screen().items if i.words == "밀어서 결제")
    drag = {"x1": handle.center[0], "y1": handle.center[1], "x2": 690, "y2": handle.center[1]}
    assert await tools["android_swipe"].auto_approve(drag) is False          # judged as the handle's tap: pay asks
    assert judged_kind(None, session, "android_swipe", drag) == "pay"        # and settle sees it (no rule covers it)
    assert "끌어서" in await tools["android_swipe"].describe(drag) or "Drag" in await tools["android_swipe"].describe(drag)


async def test_scrolling_a_list_and_swiping_on_nothing_need_no_card_and_no_judge():
    _, session, tools = await slide_session()
    judge = session.step_judge
    row = next(i for i in session.screen().items if i.words == "상품 2")
    swipe = tools["android_swipe"]
    assert await swipe.auto_approve({"x1": row.center[0], "y1": row.center[1], "x2": row.center[0], "y2": 200}) is True   # in a list
    assert await swipe.auto_approve({"x1": 360, "y1": 1200, "x2": 360, "y2": 950}) is True    # starts on nothing tappable
    assert await swipe.auto_approve({"direction": "up"}) is True
    assert judge.calls == []
    assert judged_kind(None, session, "android_swipe", {"x1": row.center[0], "y1": row.center[1], "x2": row.center[0], "y2": 200}) == ""
