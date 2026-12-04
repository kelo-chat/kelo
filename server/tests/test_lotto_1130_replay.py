"""Replay of the 2026-11-30 failed weekly purchase (owner direction: the purchase must GO THROUGH). The scheduled run, its specialist job and the
fake site are the ones of test_scheduled_purchase_replay (real Chromium, a made-up site with the real site's structure: a home page, a game window
that is a second tab with a frame inside, changing refs). The one difference is the 905 transcript's wrong turn: in the game window the model
presses the purchase-history link, which opens a THIRD tab. With the tab note the result lists the open tabs and the way back, the model (a script
that reads only the result text) goes back to the game tab, and the run BUYS: auto-select, confirm, buy, once, with no card. Every request of the run
is also held to the no-prefill rule (never ends with an assistant message)."""

from __future__ import annotations

import re

import pytest

import test_scheduled_purchase_replay as rig
from test_scheduled_purchase_replay import BASE, Brain, browser_ctx, no_card_one_payment, replay, said, site_server  # noqa: F401
from assistant.workers import ORDERED_STEPS

pw = pytest.importorskip("playwright.async_api")

HISTORY_LINK = f'<a id=hist href="https://{rig.WWW}/mypage/mylotteryledger" target=_blank>구매내역</a>'


class WrongTurn(Brain):
    """The specialist of the replay, with the 905 wrong turn after it opened the game window: it presses the history link of the game page
    (a third tab), then does what the RESULT tells it (it finds the game tab in the listed tabs and switches to it), then the usual steps."""

    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        self.tab_words: list[str] = []

    def checkout_job(self, results):
        k = 4 if ORDERED_STEPS in self.briefs.get("checkout", "") else 1      # the index of the click that opens the game window
        if len(results) <= k:
            return super().checkout_job(results)
        if len(results) == k + 1:
            return ("browser_click", {"selector": "a#hist"})                  # the history link inside the game window: a new tab
        if len(results) == k + 2:
            opened = results[k + 1]
            self.tab_words.append(opened)
            game = re.search(r"^[ *]\s*(t\d+): .*TotalGame\.jsp", opened, re.M)
            if game is None:      # nothing in the result says where the game is: the 905 run was lost from here (it went on in circles)
                return ("report", {"status": "failed", "summary": "lost between the tabs"})
            return ("browser_tabs", {"action": "switch", "tab": game.group(1)})
        # the switch's own reading stands where the game window's click result was: the refs of its frame are the ones to use
        return super().checkout_job(results[:k] + [results[k + 2]] + results[k + 3:])

    async def __call__(self, provider, request, **kw):
        assert request.messages[-1]["role"] != "assistant", "a request ended with an assistant message (HTTP 400 on a model without prefill)"
        async for ev in super().__call__(provider, request, **kw):
            yield ev


async def test_the_run_that_follows_the_history_link_into_a_third_tab_goes_back_to_the_game_tab_and_buys(tmp_path, monkeypatch, browser_ctx):
    monkeypatch.setattr(rig, "GAME", rig.GAME.replace("<nav>", "<nav>" + HISTORY_LINK, 1))
    brain = WrongTurn(dict(BASE))
    got = await replay(tmp_path, monkeypatch, browser_ctx, brain)
    no_card_one_payment(got, brain)                                            # no card, one payment of 5,000, one checkout job done, the grant used once
    assert got[4] == [5000], said(brain)                                       # the fake site recorded the purchase
    assert brain.tab_words, said(brain)
    opened = brain.tab_words[0]
    assert "Open tabs (* = the one you act in)" in opened and "browser_tabs with action switch" in opened      # the way back, from the result alone
    assert "TotalGame.jsp" in opened and "mylotteryledger" in opened                                          # both tabs, with their addresses
    from assistant.agent.fence import all_inside, outside   # p-tab-title-fence: the page's words (a tab's address) are inside a fence, the way back outside
    assert "TotalGame.jsp" in all_inside(opened) and "TotalGame.jsp" not in outside(opened)
    assert any("(in a frame of the page)" in x for x in brain.results["checkout"]), said(brain)
