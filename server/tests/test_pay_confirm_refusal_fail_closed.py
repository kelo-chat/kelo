"""After the answer, with no step judge, a plain click on a paying control is refused (fail closed); the judge saying "not paying" is the only
ordinary click (p-pay-direct-click, coordinator must-fix on 93012b3ee: browser.confirm_refusal)."""
from __future__ import annotations

from assistant.tools.browser import BrowserSession, PayPress, browser_owner
from assistant.tools.checkout import PageControls

PAYING = {"tag": "button", "type": "submit", "role": "button", "text": "결제하기", "words": "", "url": "https://shop.example.org/pay",
          "control_path": "#pay", "frame_key": "", "submits": True, "handler_src": "", "in_form": True, "form_personal": 0, "form_message": 0}


def _answered_session(step_judge):
    s = BrowserSession()
    s.step_judge = step_judge
    key = "tab-fail-closed"
    s._pay_press[key] = PayPress("pa_test", "shop.example.org", PageControls({}, True, True), pressed=True, answered="carry", answers=1)
    return s, key


async def test_after_the_answer_without_a_step_judge_a_paying_control_is_refused():
    s, key = _answered_session(None)
    token = browser_owner.set(key)
    try:
        got = await s.confirm_refusal(dict(PAYING))
    finally:
        browser_owner.reset(token)
    assert got is not None and "is for one order" in got, got   # ONE_PAYMENT: never an ordinary click with no judge
