"""A click that only opens another page or a view commits nothing; the committing step is the one that submits or pays
(docs/click-judge.md step 3, 2026-11-26: a lottery site's home-page menu button that only opens the game page raised a payment card).

Real Chromium on fake pages served locally (skipped without it). The step judge is the real one (step_judge.StepJudge) on a scripted fake
model: ModelJson with a fake stream, or an `ask` that answers from a recorded table by the control's name. No real model is called.

What these tests can prove: the judge is asked with the page's evidence (the controls around the one pressed, the structural facts of
its code, the code itself, a link's destination) and with instructions that state the principle; the verdict a model gives is turned
into the right kind and card; every failure of the model asks the owner ("unknown") and is not remembered. What they cannot prove: that
a real model now answers "nothing committed" for such a button. That needs recorded real answers (see the brief's recorded-case check)."""

from __future__ import annotations

import asyncio
import json

import pytest

from assistant.model_json import ModelJson
from assistant.providers import TextDelta
from assistant.step_judge import FLAGS, SYSTEM, StepJudge
from assistant.tools.checkout import REFUSAL

from test_grant_only_commits import PAGES, TITLES, asks, ctx, setup, turn  # noqa: F401  (ctx, turn: fixtures)

HOME = "https://lotto.example.com/"
GAME = "https://game.lotto.example.com/game"
CART = "https://shop.example.com/cart"
# the home page: a "buy now" list of games whose buttons only open the game page (a listener calls the page's own function, as a page
# built with a script library does: only a short wrapper is readable), and an older-style menu entry whose inline code first tells the
# server the visitor is not signed in and then opens the game window
_GO = ("<script>var site = {go: function(id) { if (!window.signedIn) { var x = new XMLHttpRequest(); x.open('GET', '/account/signed-in'); "
       "x.send(); location.href = '/login'; return; } window.open('https://game.lotto.example.com/game?id=' + id, 'game', 'width=900'); }};"
       "document.querySelectorAll('.go').forEach(function (b) { b.addEventListener('click', function () { site.go(b.id); }); });</script>")
PAGES.update({
    HOME: "<h1>Lotto</h1><section><h2>Buy now</h2><ul>"
          "<li><button type=button class=go id=g645>Game 6/45</button></li>"
          "<li><button type=button class=go id=g720>Pension 720</button></li>"
          "<li><button type=button class=go id=gpb>Powerball</button></li></ul></section>"
          "<nav><a id=old href='javascript:void(0)' onclick=\"site.go('g645')\">Game 6/45 game page</a>"
          "<a id=results href='/results'>Results</a></nav>" + _GO,
    # the purchase page: numbers to choose, the amount, and the buy button whose code posts the order
    GAME: "<h1>Game 6/45</h1><div id=sheet>"
          "<label><input type=checkbox id=n1> 1</label><label><input type=checkbox id=n2> 2</label>"
          "<label><input type=checkbox id=n3> 3</label><button type=button id=auto>Auto pick</button>"
          "<p>Amount: 1,000 KRW</p><button type=button id=buy>Buy</button></div>"
          "<script>document.getElementById('buy').addEventListener('click', function () { fetch('/buy', {method: 'POST'}); });</script>",
    # an order form whose submit carries the amount
    CART: "<form action=/order method=post><select name=qty><option>1</option><option>2</option></select>"
          "<p>Total 12,000 KRW</p><button type=submit id=order>Place order 12,000 KRW</button></form>",
})
TITLES.update({HOME: "Lotto", GAME: "Lotto game", CART: "Cart"})

NONE = {f: False for f in FLAGS}


class Recorded:
    """A scripted fake model: the answer recorded for a control's name (a dict, or an exception to raise); every request is kept."""

    def __init__(self, answers: dict[str, object]) -> None:
        self.answers, self.calls = answers, []

    async def ask(self, system: str, user: str) -> object:
        self.calls.append((system, user))
        got = self.answers[json.loads(user)["control"]["name"]]
        if isinstance(got, Exception):
            raise got
        return got

    def context(self, n: int = -1) -> dict:
        return json.loads(self.calls[n][1])


def judged_by(s, answers: dict[str, object]) -> Recorded:
    model = Recorded(answers)
    s.step_judge = StepJudge(model.ask)
    return model


# ---- the judge sees what the control is among, what its code does and where a link goes
async def test_a_menu_button_that_only_opens_the_game_page_is_judged_with_the_controls_around_it(ctx, turn):
    s, _p, click = await setup(ctx)
    model = judged_by(s, {"Game 6/45": NONE})
    await s.open(HOME)
    assert not await asks(click, "#g645") and s.judged("#g645") == ""          # nothing committed: no card
    got = model.context()
    assert "Pension ###" in got["nearby_controls"] and "Powerball" in got["nearby_controls"]   # one entry of a list of games
    assert got["structure"] == {"submits_form": False, "code_sends_request": False, "code_opens_page_or_window": False,
                                "click_code_read": True}
    assert "site.go" in got["click_code"]                                        # the code the press runs, as far as it can be read
    assert got["page_asks_for_card_details"] is False


async def test_a_menu_entry_whose_code_checks_then_opens_a_window_shows_both_facts_to_the_judge(ctx, turn):
    s, _p, click = await setup(ctx)
    model = judged_by(s, {"Game 6/45 game page": NONE})
    await s.open(HOME)
    assert not await asks(click, "#old")
    got = model.context()
    assert got["structure"]["code_sends_request"] is True and got["structure"]["code_opens_page_or_window"] is True
    assert "window.open" in got["click_code"]
    assert list(got)[-1] == "click_code"            # the code goes last: the request's size limit cuts the code, never the facts


def test_the_judges_instructions_say_a_click_that_only_opens_a_page_commits_nothing():
    text = " ".join(SYSTEM.split())
    assert "only takes the owner to another page or opens a view" in text
    assert "When unsure whether activating it would itself complete a payment" in text
    assert "When unsure whether it spends money, answer true." not in text     # the old rule made any product-named button a payment


# ---- the committing steps still ask
async def test_the_buy_button_on_the_purchase_page_is_still_judged_pay(ctx, turn):
    s, _p, click = await setup(ctx)
    model = judged_by(s, {"Buy": {**NONE, "spends_money": True}})
    await s.open(GAME)
    assert await asks(click, "#buy") and s.judged("#buy") == "pay"
    got = model.context()
    assert got["structure"]["code_sends_request"] is True and "Auto pick" in got["nearby_controls"]


async def test_an_order_submit_with_an_amount_is_still_judged_pay_and_refused_off_checkout(ctx, turn):
    s, _p, click = await setup(ctx)
    model = judged_by(s, {"Place order 12,000 KRW": {**NONE, "spends_money": True}})
    await s.open(CART)
    assert await asks(click, "#order") and s.judged("#order") == "pay"
    assert await s.submit_refusal("browser_click", {"selector": "#order"}) == REFUSAL   # paying goes through the checkout tools
    assert model.context()["structure"]["submits_form"] is True and len(model.calls) == 1   # asked once (cached per control)


async def test_a_real_link_asks_nothing_and_calls_no_model(ctx, turn):
    s, _p, click = await setup(ctx)
    model = judged_by(s, {})
    await s.open(HOME)
    assert not await asks(click, "#results") and model.calls == []


# ---- the unknown fallback: every failure of the model asks the owner, and is not remembered
def _stream(*texts: str, hang: bool = False, error: bool = False):
    async def stream(provider, req, **_k):
        if error:
            raise RuntimeError("provider refused")
        if hang:
            await asyncio.sleep(3600)
        for t in texts:
            yield TextDelta(t)
    return stream


@pytest.mark.parametrize("model", [
    ModelJson(_stream(hang=True), lambda: ("p", "m"), timeout=0.05),                     # timed out
    ModelJson(_stream(error=True), lambda: ("p", "m")),                                  # the provider failed
    ModelJson(_stream("It only opens the game page."), lambda: ("p", "m")),              # prose, no JSON object
    ModelJson(_stream('{"spends_money": false, "sends": false'), lambda: ("p", "m")),    # cut off
    ModelJson(_stream(json.dumps({**NONE, "opts_out": None})), lambda: ("p", "m")),     # a flag missing or not a boolean
    ModelJson(_stream(json.dumps(NONE)), lambda: None),                                  # no model chosen
], ids=["timeout", "error", "prose", "cut-off", "bad-flag", "no-model"])
async def test_every_failure_of_the_model_is_unknown_and_asks(ctx, turn, model):
    s, _p, click = await setup(ctx)
    s.step_judge = StepJudge(model.ask)
    await s.open(HOME)
    assert await asks(click, "#g645") and s.judged("#g645") == "unknown"


async def test_a_failed_answer_is_not_remembered_and_the_next_step_asks_the_model_again(ctx, turn):
    s, _p, click = await setup(ctx)
    model = judged_by(s, {"Game 6/45": RuntimeError("timed out")})
    await s.open(HOME)
    assert await asks(click, "#g645") and s.judged("#g645") == "unknown"
    model.answers["Game 6/45"] = NONE
    assert not await asks(click, "#g645") and s.judged("#g645") == ""
    assert len(model.calls) == 3   # the failed step's request and its one retry, then the next step's (p-lotto-replay-fixes)


async def test_no_verdict_is_logged_with_its_reason(caplog):
    async def prose(system, user):
        return None

    with caplog.at_level("WARNING", logger="assistant.step_judge"):
        assert await StepJudge(prose).web({"url": HOME, "tag": "button", "text": "Game 6/45"}) is None
    assert any("no verdict" in r.getMessage() for r in caplog.records)
