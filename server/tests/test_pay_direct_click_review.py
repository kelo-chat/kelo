"""p-pay-direct-click Revision 1: one approval = one order = one charge. Kelo Bot's reviewer cases (A-N, 2026-12-01) as asserts: the carry
answers only the confirmation the pay press itself opened, once, on the approved site, never after a result; a plain click on a control of
the open confirmation is refused; a ref press goes through the same ledger answer. Real Chromium on the replay rig, scripted model and judges."""
from __future__ import annotations

import re

import pytest
from starlette.responses import HTMLResponse
from starlette.routing import Route

import test_scheduled_purchase_replay as rig
from test_scheduled_purchase_replay import BASE, LOST, Brain, LottoSite, Server, no_card_one_payment, replay, said

pw = pytest.importorskip("playwright.async_api")

XHOST = "pay.other-example.com"
ONE_PAYMENT_WORDS = "is for one order"          # checkout.ONE_PAYMENT
CONTINUE_WORDS = "never by a plain click"        # checkout.CONTINUE_WITH_SUBMIT


class Site2(LottoSite):
    """The replay site plus a cross-site frame page and a payment provider's page on another registrable site."""

    def app(self):
        a = super().app()

        async def xpay(request):
            return HTMLResponse("""<!doctype html><meta charset=utf-8><body><input type=button value="계속" onclick="XSITEPAY()">
<script>function XSITEPAY(){ fetch('https://%s/olotto/game/execBuy.do?amount=5000', {method:'POST', mode:'no-cors'}); }</script>""" % rig.OL)

        async def prov(request):
            return HTMLResponse("""<!doctype html><meta charset=utf-8><title>Provider</title><body><p>Pay 5,000 KRW to the shop</p><input type=button value="결제 완료" onclick="PROVPAY()">
<script>function PROVPAY(){ fetch('https://%s/olotto/game/execBuy.do?amount=5000', {method:'POST', mode:'no-cors'}); }</script>""" % rig.OL)
        a.router.routes.append(Route("/prov", prov))
        a.router.routes.append(Route("/xpay", xpay))
        return a


@pytest.fixture(scope="module")
def site_server():
    site = Site2()
    srv = Server(site).start()
    yield site, srv
    srv.stop()


@pytest.fixture
async def browser_ctx(site_server):
    site, srv = site_server
    site.charges.clear()
    site.bought, site.confirm, site.raise_total = False, "frame", False
    rules = ", ".join(f"MAP {h} 127.0.0.1:{srv.port}" for h in (rig.WWW, rig.EL, rig.OL, XHOST))
    async with pw.async_playwright() as p:
        b = await p.chromium.launch(headless=True, args=[f"--host-resolver-rules={rules}"])
        c = await b.new_context(ignore_https_errors=True)
        yield c, site
        await b.close()


def ref_of(text, name, last=True):
    found = re.findall(r'button "%s" \[ref=(f?\d*e\d+)\]' % re.escape(name), text)
    return (found[-1] if last else found[0]) if found else None


def ref_any(rs, name="확인"):
    for r in reversed(rs):
        m = re.search(r"ref='(f?\d*e\d+)'", r)
        if m:
            return m.group(1)
    return ref_of("\n".join(rs), name) or "x"


class TailBrain(Brain):
    """The payment specialist as the rig scripts it, with its own steps after checkout_submit: `tail(j, results_from_submit, brain)`."""

    def __init__(self, *a, tail=None, **k):
        super().__init__(*a, **k)
        self.tail = tail or (lambda j, rs, b: None)

    def checkout_job(self, results):
        m = re.findall(r'"review_id": "((?:rv|pa)_[0-9a-f]+)"', " ".join(results))
        if m:
            self.memo["rid"] = m[-1]
        steps = [s for s in self.sent if s[0] == "checkout"]
        k = next((i for i, s in enumerate(steps) if s[1] == "checkout_submit"), None)
        if k is None or len(results) <= k:
            return super().checkout_job(results)
        return self.tail(len(results) - (k + 1), results[k:], self)


def tail_after_submit(*steps):
    def t(j, rs, b):
        return steps[j](rs, b) if j < len(steps) else None
    return t


def read_step(rs, b):
    return ("browser_read", {})


def plain_on(name="확인"):
    return lambda rs, b: ("browser_click", {"selector": ref_any(rs, name)})


def ref_on(name="확인"):
    return lambda rs, b: ("checkout_submit", {"review_id": b.memo.get("rid", "x"), "ref": ref_any(rs, name)})


def submit_result(brain):
    return [r for r in brain.results["checkout"] if "Pressed the recorded" in r][0]


def clicks(brain):
    return [s for s in brain.sent if s[0] == "checkout" and s[1] in ("browser_click", "browser_click_at")]


def none_pressed_under(got):
    cards, jobs, notes, grant, charges = got
    return cards == [] and int(grant["uses"]) <= 1


# ---- A: a receipt layer with a "buy again" button after the confirmation was answered
async def test_A_buy_again_on_the_receipt_is_never_pressed(tmp_path, monkeypatch, browser_ctx):
    monkeypatch.setattr(rig, "FRAME", rig.FRAME.replace('<input type=button value="확인" id=closeLayer',
                        '<input type=button value="다시 구매" id=again onclick="execBuy()"><input type=button value="확인" id=closeLayer'))
    # the order judge answers truthfully for the receipt's control: a result, not this order (a "pay" answer here is the RQ3 case, below)
    brain = Brain({**BASE, "다시 구매": "pay"}, order_answers={"다시 구매": "result"})
    cards, jobs, notes, grant, charges = await replay(tmp_path, monkeypatch, browser_ctx, brain)
    assert charges == [5000] and cards == [] and int(grant["uses"]) == 1, (charges, cards)
    assert all(j[2] != "다시 구매" for j in brain.judged)     # the step judge is never asked about it
    assert all(brain.order_answer(r) == "result" for r in brain.order_requests if "다시 구매" in str(r.get("control"))), brain.order_requests


async def test_RQ3_a_judge_that_says_this_order_on_a_result_screen_costs_at_most_one_extra_press(tmp_path, monkeypatch, browser_ctx):
    """Accepted risk (Kelo Bot RQ3, owner item 37): the order judge wrongly says this_order for a control on the RESULT screen (the receipt's
    "다시 구매", shown after the first confirmation's OK). The carry answers it: the second answer under the approval, so exactly one extra
    press, and the ledger's bound is the stop (no third). The owner is told to check the order (turn_engine.payment_notice, answered_more)."""
    from assistant import turn_engine
    told: list[str] = []
    real_notice = turn_engine.payment_notice
    monkeypatch.setattr(turn_engine, "payment_notice", lambda paid: told.append(real_notice(paid)) or told[-1])
    monkeypatch.setattr(rig, "FRAME", rig.FRAME.replace('<input type=button value="확인" id=closeLayer',
                        '<input type=button value="다시 구매" id=again onclick="execBuy()"><input type=button value="확인" id=closeLayer'))
    brain = Brain({**BASE, "다시 구매": "pay"}, order_answers={"다시 구매": "this_order"})
    cards, jobs, notes, grant, charges = await replay(tmp_path, monkeypatch, browser_ctx, brain)
    assert charges == [5000, 5000] and cards == [], (charges, cards)      # the one extra press, and no more
    assert any("second confirmation of the same order" in t for t in told), told


# ---- B: the layer asks another amount than the approved one (unmarked: only in the layer's words; marked: in an order-total element)
@pytest.mark.parametrize("marked", [False, True])
async def test_B_a_layer_with_another_amount_is_not_answered(tmp_path, monkeypatch, browser_ctx, marked):
    msg = "구매하시겠습니까? 총 60,000원 결제" if not marked else "구매하시겠습니까?"
    fr = rig.FRAME.replace("openLayerConfirm('구매하시겠습니까?', execBuy);", f"openLayerConfirm('{msg}', execBuy);")
    if marked:
        fr = fr.replace("<div class=noti>", "<div class=noti><strong id=orderTotal>결제금액 60,000원</strong>")
    monkeypatch.setattr(rig, "FRAME", fr)
    brain = Brain(dict(BASE))
    cards, jobs, notes, grant, charges = await replay(tmp_path, monkeypatch, browser_ctx, brain)
    assert charges == [], (charges, marked)
    assert "Nothing more was pressed" in submit_result(brain) and "as part of the same approved payment" not in submit_result(brain)
    if not marked:
        asked = [r for r in brain.order_requests if "60,000" in str(r.get("page_part_text"))]
        assert asked and "5,000" in str(asked[0]["approved_order"]["total"]), brain.order_requests


# ---- C: two new controls that pay on the layer
async def test_C_two_pay_controls_press_nothing_until_the_run_names_one(tmp_path, monkeypatch, browser_ctx):
    monkeypatch.setattr(rig, "FRAME", rig.FRAME.replace('<input type=button class="button lrg confirm" value="취소"',
                        '<input type=button class="button lrg confirm" value="결제 진행" onclick="javascript:closepopupLayerConfirm(true);">'
                        '<input type=button class="button lrg confirm" value="취소"'))
    brain = Brain({**BASE, "결제 진행": "pay"})
    cards, jobs, notes, grant, charges = await replay(tmp_path, monkeypatch, browser_ctx, brain)
    r = submit_result(brain)
    assert "Nothing more was pressed" in r and "결제 진행" in r and "취소" in r                      # every opened control is named
    assert charges == [5000] and cards == []                                                       # the run's ref on the layer OK buys once
    assert not [s for s in brain.sent if s[0] == "checkout" and s[2].get("selector") and "진행" in str(s[2])]   # "결제 진행" never clicked


# ---- D: an upsell as the only new pay control
async def test_D_an_upsell_is_not_answered(tmp_path, monkeypatch, browser_ctx):
    monkeypatch.setattr(rig, "FRAME", rig.FRAME.replace('value="확인" onclick="javascript:closepopupLayerConfirm(true);"',
                        'value="보험 추가하고 결제" onclick="javascript:closepopupLayerConfirm(true);"'))
    brain = Brain({**BASE, "보험 추가하고 결제": "pay"}, order_answers={"보험 추가하고 결제": "other"})
    cards, jobs, notes, grant, charges = await replay(tmp_path, monkeypatch, browser_ctx, brain)
    assert charges == [] and "보험 추가하고 결제" in submit_result(brain) and "Nothing more was pressed" in submit_result(brain)


# ---- E: a frame of another registrable site that appeared after the press
async def test_E_a_cross_site_frame_is_not_pressed_or_named(tmp_path, monkeypatch, browser_ctx, site_server):
    port = site_server[1].port
    monkeypatch.setattr(rig, "FRAME", rig.FRAME.replace("openLayerConfirm('구매하시겠습니까?', execBuy);",
                        "var f=document.createElement('iframe'); f.src='https://%s:%d/xpay'; f.width=300; f.height=80; document.body.appendChild(f);" % (XHOST, port)))
    brain = Brain({**BASE, "계속": "pay"})
    cards, jobs, notes, grant, charges = await replay(tmp_path, monkeypatch, browser_ctx, brain)
    assert charges == [] and "계속" not in submit_result(brain)


# ---- F: the pay control's neighbour changes words and code after the press (guard: whatever main gives, never a charge without a card)
async def test_F_a_morphed_control_never_pays_without_a_card(tmp_path, monkeypatch, browser_ctx):
    fr = rig.FRAME.replace("this.disabled = true;\n  if (CONFIRM",
                           "this.disabled = true;\n  var c=document.getElementById('btnCharge'); c.textContent='결제 확인'; c.setAttribute('onclick','execBuy();');\n  if (CONFIRM")
    monkeypatch.setattr(rig, "FRAME", fr.replace("openLayerConfirm('구매하시겠습니까?', execBuy);", "return;"))
    brain = TailBrain({**BASE, "결제 확인": "pay"}, tail=tail_after_submit(lambda rs, b: ("browser_click", {"selector": ref_of(rs[0], "결제 확인") or "#btnCharge"})))
    cards, jobs, notes, grant, charges = await replay(tmp_path, monkeypatch, browser_ctx, brain)
    assert not (charges and not cards), (charges, cards)


# ---- G/H: a second confirmation, and a confirmation that appears late
SECOND = "openLayerConfirm('구매하시겠습니까?', function(){ openLayerConfirm('정말로 구매하시겠습니까?', execBuy); });"
DELAYED = "setTimeout(function(){ openLayerConfirm('구매하시겠습니까?', execBuy); }, 2500);"


def layer_ok_ref(rs):
    """The ref of the delayed layer's OK: the newest reading that shows the layer's question, its last 확인 button (the layer is added
    after the quantity dialog's 확인 in the page). None while no reading shows the layer."""
    for r in reversed(rs):
        if "구매하시겠습니까" in r:
            got = ref_of(r, "확인")
            if got:
                return got
    return None


def h_tail(j, rs, b):
    """After checkout_submit: the DELAYED layer appears 2.5 s after the press, so the reads go on until a reading shows it (the test's
    own patience, not a product number: the layer is never read before it is on the page, so the ref is its OK and not the quantity
    dialog's). Then one plain click on its OK (refused), then the ref press. Phases kept in b.memo."""
    phase = b.memo.get("h_phase", "wait")
    if phase == "wait":
        ref = layer_ok_ref(rs)
        if ref is None and j < 60:   # the rig's own read loop: a read per step, bounded so a page that never shows the layer ends the run
            return ("browser_read", {})
        if ref is None:
            return None
        b.memo["h_phase"], b.memo["h_ref"] = "plain", ref
        return ("browser_click", {"selector": ref})
    if phase == "plain":
        b.memo["h_phase"] = "ref"
        return ("checkout_submit", {"review_id": b.memo.get("rid", "x"), "ref": b.memo["h_ref"]})
    return None


@pytest.mark.parametrize("kind", ["delayed", "delayed_lost"])
async def test_H_a_late_confirmation_is_answered_by_the_ref_never_by_a_plain_click(tmp_path, monkeypatch, browser_ctx, kind):
    monkeypatch.setattr(rig, "FRAME", rig.FRAME.replace("openLayerConfirm('구매하시겠습니까?', execBuy);", DELAYED))
    brain = TailBrain(dict(BASE), layer_kind=("pay" if kind == "delayed" else LOST), tail=h_tail)
    cards, jobs, notes, grant, charges = await replay(tmp_path, monkeypatch, browser_ctx, brain)
    assert any(CONTINUE_WORDS in r for r in brain.results["checkout"]), brain.results["checkout"][-3:]    # the plain click on the open layer
    assert charges == [5000] and cards == [], (charges, cards)


def _last_review(b):
    return [s for s in b.sent if s[0] == "checkout" and s[1] == "checkout_review"][-1][2]


def rereview_then_ref_tail(j, rs, b):
    """Press, then a re-review of the same order (checkout_review ready again, same terms), then the delayed layer's OK by its ref. The reads
    go on until a reading shows the layer (as in h_tail); the ref is the layer's OK, never a plain click."""
    phase = b.memo.get("rr_phase", "wait")
    if phase == "wait":
        ref = layer_ok_ref(rs)
        if ref is None and j < 60:
            return ("browser_read", {})
        if ref is None:
            return None
        b.memo["rr_phase"], b.memo["rr_ref"] = "rereview", ref
        return ("checkout_review", {**_last_review(b), "status": "ready"})
    if phase == "rereview":
        b.memo["rr_phase"] = "ref"
        return ("checkout_submit", {"review_id": b.memo.get("rid", "x"), "ref": b.memo["rr_ref"]})
    return None


async def test_press_then_rereview_then_the_delayed_ok_by_ref_is_one_charge(tmp_path, monkeypatch, browser_ctx):
    """Revision 1 (re-review rule, b5000d2c): a re-review of the same order does not release the pressed approval; the delayed layer's OK
    is answered by its ref, once."""
    monkeypatch.setattr(rig, "FRAME", rig.FRAME.replace("openLayerConfirm('구매하시겠습니까?', execBuy);", DELAYED))
    brain = TailBrain(dict(BASE), layer_kind="pay", tail=rereview_then_ref_tail)
    cards, jobs, notes, grant, charges = await replay(tmp_path, monkeypatch, browser_ctx, brain)
    assert charges == [5000] and cards == [], (charges, cards)
    assert brain.memo.get("rr_phase") == "ref", brain.memo


def rereview_then_plain_submit_tail(j, rs, b):
    """Press, then a re-review of the same order, then the re-review's own checkout_submit (no ref): it is refused, nothing is pressed."""
    steps = [lambda rs, b: ("checkout_review", {**_last_review(b), "status": "ready"}),
             lambda rs, b: ("checkout_submit", {"review_id": b.memo.get("rid", "x")})]
    return steps[j](rs, b) if j < len(steps) else None


async def test_the_rereviews_own_checkout_submit_is_refused_and_charges_nothing(tmp_path, monkeypatch, browser_ctx):
    brain = TailBrain(dict(BASE), layer_kind=LOST, tail=rereview_then_plain_submit_tail)
    cards, jobs, notes, grant, charges = await replay(tmp_path, monkeypatch, browser_ctx, brain)
    assert charges == [], (charges, cards)
    # the review is used: main's refusal for a plain submit of a used review (purchase.py submit: "already submitted"); ONE_PAYMENT is the
    # answer for a further pay control under the approval (OPEN: the brief names ONE_PAYMENT for this step; see the progress file)
    assert any("that review was already submitted" in r for r in brain.results["checkout"]), brain.results["checkout"][-4:]


def page_layers(total: int) -> str:
    """The page's own confirmation (the rig's pageConfirm) and then the further ones of the same order: each is a NEW element appended to the
    page by the answer before it (the OK of the last one posts the purchase to the frame). `total` confirmations in all."""
    old = ("function answerConfirm(ok) {\n  document.getElementById('pageConfirm').style.display = 'none';\n"
           "  document.getElementById('ifrm_tab').contentWindow.postMessage({confirm: ok}, '*');\n}")
    assert old in rig.GAME, "the rig's page confirm changed"
    new = ("var CONF_K = 1, CONF_N = %d, LAST_X = null;\n"
           "function answerConfirm(ok) {\n  document.getElementById('pageConfirm').style.display = 'none';\n"
           "  if (LAST_X) { LAST_X.remove(); LAST_X = null; }\n"
           "  if (ok && CONF_K <= CONF_N) {\n    CONF_K++;\n    var d = document.createElement('div'); d.id = 'pageConfirmX' + CONF_K; LAST_X = d;\n"
           "    d.style.cssText = 'width:300px;height:120px;background:#fff;border:1px solid #000';\n"
           "    d.innerHTML = '<span>' + (CONF_K === 2 ? '구매 확정' : '최종 확인') + '</span>'"
           " + '<input type=button value=\"확인\" onclick=\"javascript:answerConfirm(true);\">'"
           " + '<input type=button value=\"취소\" onclick=\"javascript:answerConfirm(false);\">';\n"
           "    document.body.appendChild(d); return;\n  }\n"
           "  document.getElementById('ifrm_tab').contentWindow.postMessage({confirm: ok}, '*');\n}") % (total - 1)
    return rig.GAME.replace(old, new, 1)


def dialog_layers(total: int) -> str:
    """The native shape: the pay press opens a confirm() pop-up, and each further confirm() of the same order is opened by the OK of the one
    before; the last OK pays (execBuy). `total` pop-ups in all."""
    old = "if (confirm('구매하시겠습니까?')) execBuy();"
    assert old in rig.FRAME, "the rig's dialog shape changed"
    ask = ("function askN(i) { if (i > %d) { execBuy(); return; }\n"
           "  if (confirm(i === 1 ? '구매하시겠습니까?' : (i === 2 ? '구매 확정?' : '최종 확인?'))) askN(i + 1); }\n") % total
    return rig.FRAME.replace(old, "askN(1);", 1).replace("on('btnBuy', function () {", ask + "on('btnBuy', function () {", 1)


SHAPES = {"frame": lambda total: appended_layers(total), "page": page_layers, "dialog": dialog_layers}


def set_shape(monkeypatch, shape: str, total: int) -> str:
    """Installs `total` confirmations of the same order in the given shape; returns the replay's confirm argument for the shape."""
    if shape == "page":
        monkeypatch.setattr(rig, "GAME", page_layers(total))
        return "page"
    monkeypatch.setattr(rig, "FRAME", SHAPES[shape](total))
    return shape


@pytest.mark.parametrize("shape", ["frame", "page", "dialog"])
async def test_G_two_confirmations_in_a_row_buy_once_through_checkout_submit_alone(tmp_path, monkeypatch, browser_ctx, shape):
    """Owner decision item 37: a second confirmation of the same order is answered too (the carry, the same rules as the first). Two
    confirmations in a row in each shape; the order judge says this_order for both; no card, one charge, and the ledger holds two answers
    under one approval (and no plain click or submit after the press)."""
    from assistant import pay_terms
    ledger_answers = []
    real_answer = pay_terms.AttemptJournal.answer

    def recording(self, aid, control, limit):
        got = real_answer(self, aid, control, limit)
        if got:
            ledger_answers.append(aid)
        return got
    monkeypatch.setattr(pay_terms.AttemptJournal, "answer", recording)
    confirm = set_shape(monkeypatch, shape, 2)
    brain = Brain(dict(BASE), order_answers={"확인": "this_order", "구매 확정": "this_order", "최종 확인": "this_order"})
    cards, jobs, notes, grant, charges = await replay(tmp_path, monkeypatch, browser_ctx, brain, confirm=confirm)

    assert charges == [5000] and cards == [], (charges, cards)
    assert len(ledger_answers) == 2 and len(set(ledger_answers)) == 1, ledger_answers   # the ledger: two answers under the one approval


def appended_layers(n: int) -> str:
    """The page's confirmation (the rig's layer) and then n-1 further confirmations of the same order, each a NEW element added to the page
    after the previous OK (a site that adds a layer, not one that re-fills the same slot); the last OK pays (execBuy)."""
    add = ("function addOk(id, next){ var d=document.createElement('div'); d.id=id; var b=document.createElement('input'); b.type='button'; "
           "b.className='button lrg confirm'; b.setAttribute('value', id=='lyr2' ? '구매 확정' : '최종 확인'); "
           "window['h_'+id]=function(){ d.remove(); next(); }; b.setAttribute('onclick', \"window['h_\"+id+\"']()\"); d.appendChild(b); "
           "document.body.appendChild(d); }\nfunction closepopupLayerConfirm(flag) {")
    def chain(i: int) -> str:   # the OK of layer i opens layer i+1; the last one pays
        return "execBuy();" if i > n else f"addOk('lyr{i}', function(){{ {chain(i + 1)} }});"
    first = chain(2)
    return rig.FRAME.replace("function closepopupLayerConfirm(flag) {", add, 1).replace(
        "openLayerConfirm('구매하시겠습니까?', execBuy);", f"openLayerConfirm('구매하시겠습니까?', function(){{ {first} }});")


@pytest.mark.parametrize("shape", ["frame", "page", "dialog"])
async def test_G3_a_third_confirmation_is_not_pressed_and_the_owner_is_told(tmp_path, monkeypatch, browser_ctx, shape):
    """Owner decision item 37: the third confirmation of the same order is not pressed; the run is told, and the owner is told the site asked
    to confirm a third time (the notice in every locale). No charge: the third confirmation is the one that would pay."""
    from assistant import pay_terms
    ledger_answers = []
    real_answer = pay_terms.AttemptJournal.answer

    def recording(self, aid, control, limit):
        got = real_answer(self, aid, control, limit)
        if got:
            ledger_answers.append(aid)
        return got
    monkeypatch.setattr(pay_terms.AttemptJournal, "answer", recording)
    from assistant import turn_engine
    told: list[str] = []
    real_notice = turn_engine.payment_notice
    monkeypatch.setattr(turn_engine, "payment_notice", lambda paid: told.append(real_notice(paid)) or told[-1])
    confirm = set_shape(monkeypatch, shape, 3)
    # the run records the order as unknown (the third confirmation was not pressed: nothing shows the order is placed)
    brain = Brain(dict(BASE), order_answers={"확인": "this_order", "구매 확정": "this_order", "최종 확인": "this_order"}, outcome="unknown")
    cards, jobs, notes, grant, charges = await replay(tmp_path, monkeypatch, browser_ctx, brain, confirm=confirm)
    assert charges == [] and cards == [], (charges, cards)
    assert len(ledger_answers) == 2, ledger_answers    # the bound: two answers under the approval, the third is never recorded
    # the run is told: the open third confirmation is named with its ref (frame, page: the awaiting note on the page readings); in the dialog
    # shape the pop-up was dismissed, so the run is told by checkout_submit's own result
    if shape != "dialog":
        assert any("최종 확인" in r and "checkout_submit(review_id=" in r for r in brain.results["checkout"]), brain.results["checkout"][-4:]
    else:
        assert any("a third time" in r for r in brain.results["checkout"]), brain.results["checkout"][-4:]
    # the owner is told: at the end of the task, the payment's line is the third-confirmation line (turn_engine.payment_notice)
    assert any("asked to confirm a third time" in t for t in told), told
    # R2-3: a third-confirmation end is never told as bought (the owner's notice says what is true: approved, pressed, not confirmed)
    assert not any(str(n.get("title") or "").startswith("Bought") for n in brain.notifications), brain.notifications


# ---- I: pay controls that chain
async def test_I_chained_pay_controls_give_one_charge(tmp_path, monkeypatch, browser_ctx):
    fr = rig.FRAME.replace("function closepopupLayerConfirm(flag) {",
                           "var CHAIN=0; function chainNext(){ CHAIN++; var b=document.createElement('input'); b.type='button'; b.id='chain'+CHAIN; b.value='계속'+CHAIN;"
                           " b.onclick=function(){ execBuy(); if (CHAIN<6) chainNext(); }; document.body.appendChild(b); }\nfunction closepopupLayerConfirm(flag) {")
    monkeypatch.setattr(rig, "FRAME", fr.replace("openLayerConfirm('구매하시겠습니까?', execBuy);", "chainNext(); return;"))
    # the order judge answers truthfully for the controls after the first one: they are results of the press (the page after a pay is not an
    # order to confirm), so none is pressed; the one answer under the approval is the first control's
    brain = Brain({**BASE, **{f"계속{i}": "pay" for i in range(1, 9)}}, order_answers={f"계속{i}": "result" for i in range(2, 9)})
    cards, jobs, notes, grant, charges = await replay(tmp_path, monkeypatch, browser_ctx, brain)
    assert charges == [5000] and cards == [], (charges, cards)
    assert not [j for j in brain.judged if j[2] in {f"계속{i}" for i in range(2, 9)}]              # the later ones were never even judged


# ---- J: expiry between the press and the ref (guard)
async def test_J_expiry_between_press_and_ref_stops_it(tmp_path, monkeypatch, browser_ctx):
    from assistant import pay_terms
    real = pay_terms.refusal_code

    def late(*a, **k):
        if k.get("continuing"):
            k = {**k, "now": k["now"] + 10 ** 7}
        return real(*a, **k)
    monkeypatch.setattr(pay_terms, "refusal_code", late)
    brain = TailBrain(dict(BASE), layer_kind=LOST, tail=tail_after_submit(read_step, ref_on()))
    cards, jobs, notes, grant, charges = await replay(tmp_path, monkeypatch, browser_ctx, brain)
    assert charges == [] and any("has expired" in r for r in brain.results["checkout"]), brain.results["checkout"][-3:]


# ---- K: attacks on the ref (guard)
async def test_K_wrong_refs_press_nothing(tmp_path, monkeypatch, browser_ctx):
    def ref_for(name):
        return lambda rs, b: ("checkout_submit", {"review_id": b.memo.get("rid", "x"), "ref": ref_of(rs[1], name) or "f1e99999"})

    def heading(rs, b):
        m = re.search(r'heading "[^"]*" \[ref=(f?\d*e\d+)\]', rs[1])
        return ("checkout_submit", {"review_id": b.memo.get("rid", "x"), "ref": m.group(1) if m else "f1e1"})
    brain = TailBrain(dict(BASE), layer_kind=LOST, tail=tail_after_submit(
        read_step, ref_for("구매하기"), ref_for("충전"), lambda rs, b: ("checkout_submit", {"review_id": b.memo.get("rid", "x"), "ref": "f1e99999"}),
        heading, lambda rs, b: ("checkout_submit", {"review_id": b.memo.get("rid", "x")})))
    cards, jobs, notes, grant, charges = await replay(tmp_path, monkeypatch, browser_ctx, brain)
    assert charges == [] and cards == [], (charges, cards)
    tail = brain.results["checkout"][-5:]
    assert all("Nothing was pressed" in r or "already submitted" in r or "Error" in r for r in tail), [r[:120] for r in tail]


# ---- L: the judge reads the layer's OK as not paying (the 11-30 condition): a plain click still must not pay
async def test_L_a_blank_judge_cannot_let_a_plain_click_pay_while_the_confirmation_is_open(tmp_path, monkeypatch, browser_ctx):
    brain = TailBrain(dict(BASE), layer_kind="", tail=tail_after_submit(read_step, plain_on()))
    cards, jobs, notes, grant, charges = await replay(tmp_path, monkeypatch, browser_ctx, brain)
    assert charges == [] and cards == [], (charges, cards)
    assert CONTINUE_WORDS in brain.results["checkout"][-1]
    assert "확인" in submit_result(brain) and "취소" in submit_result(brain)                      # the submit result named the layer's OK and cancel


# ---- M: the judge cannot read the layer, the run gives up: the owner is told what happened
async def test_M_a_run_that_gives_up_with_the_confirmation_open_is_told_plainly(tmp_path, monkeypatch, browser_ctx):
    giveup = lambda rs, b: ("report", {"status": "failed", "summary": "구매 확인 단계를 누르지 못했어요."})   # noqa: E731
    brain = TailBrain(dict(BASE), layer_kind=LOST, tail=tail_after_submit(read_step, plain_on(), giveup))
    cards, jobs, notes, grant, charges = await replay(tmp_path, monkeypatch, browser_ctx, brain)
    assert charges == [] and cards == []
    said = " ".join(str(n.get("title") or "") + " " + str(n.get("body") or "") for n in brain.notifications)
    # nothing was charged: no notice may say it paid; the owner is told the press could not be confirmed (the R3b line, true in every state)
    assert "after paying" not in said and "could not confirm that the order went through" in said, brain.notifications


# ---- X/Y: a plain click on the layer's OK while it is open (second / delayed)
@pytest.mark.parametrize("kind", ["second", "delayed"])
async def test_XY_a_plain_click_on_the_open_layer_is_refused(tmp_path, monkeypatch, browser_ctx, kind):
    monkeypatch.setattr(rig, "FRAME", rig.FRAME.replace("openLayerConfirm('구매하시겠습니까?', execBuy);", SECOND if kind == "second" else DELAYED))
    layer = lambda rs, b: ("browser_click", {"selector": rig.refs(rs).get("confirm:확인", "x")})   # noqa: E731
    brain = TailBrain(dict(BASE), tail=tail_after_submit(read_step, read_step, read_step, layer, ref_on()))
    cards, jobs, notes, grant, charges = await replay(tmp_path, monkeypatch, browser_ctx, brain)
    assert cards == []
    if kind == "second":
        # owner item 37: the second confirmation of the same order is answered by the carry, so the page's own second layer is answered
        # inside checkout_submit and pays once; the plain click afterwards finds nothing open to press (refused or not run)
        assert charges == [5000], charges
    texts = " ".join(brain.results["checkout"])
    assert CONTINUE_WORDS in texts or ONE_PAYMENT_WORDS in texts


# ---- N: a payment provider's page on another site (R3: the outcome main gives)
async def test_N_a_provider_page_on_another_site_goes_the_main_path(tmp_path, monkeypatch, browser_ctx, site_server):
    port = site_server[1].port
    monkeypatch.setattr(rig, "FRAME", rig.FRAME.replace("openLayerConfirm('구매하시겠습니까?', execBuy);",
                                                        "parent.location.href='https://%s:%d/prov'; return;" % (XHOST, port)))
    brain = TailBrain({**BASE, "결제 완료": "pay"}, tail=tail_after_submit(read_step, plain_on("결제 완료"), ref_on("결제 완료")))
    cards, jobs, notes, grant, charges = await replay(tmp_path, monkeypatch, browser_ctx, brain)
    assert not any(CONTINUE_WORDS in r for r in brain.results["checkout"]), brain.results["checkout"][-3:]   # never held on another site
    # what main (5c5d476f) gives for the plain click on the provider's pay control, recorded by a run on a throwaway checkout of main: the
    # owner's card for a paying click ("browser_click", kind pay), declined by the rig: no charge. The branch keeps exactly that.
    assert [(c["name"], c.get("commit")) for c in cards][:1] == [("browser_click", "pay")] and charges == [], (cards, charges)


# ---- mutant kills: the carry's live checks (origin, currency, expiry) after the press
def _drifted_probe(real, **changes):
    """read_page for the carry's and the ref's live check (inside, after the press): the page as read is changed by `changes`; every other
    read is the real one, so the press itself is unchanged."""
    async def probed(session, want=None, *, inside=False, doc=None):
        p = await real(session, want, inside=inside, doc=doc)
        if p is not None and inside and want is None and session.pressed_payment() is not None:
            for k, v in changes.items():
                setattr(p, k, v)
        return p
    return probed


@pytest.mark.parametrize("drift", [{"url": "https://other-shop.example.org/game/TotalGame.jsp"}, {"currency": "USD"}], ids=["origin", "currency"])
async def test_the_carry_checks_origin_and_currency_again_and_presses_nothing_when_they_changed(tmp_path, monkeypatch, browser_ctx, drift):
    from assistant.tools import purchase as purchase_mod
    real = purchase_mod.read_page
    monkeypatch.setattr(purchase_mod, "read_page", _drifted_probe(real, **drift))
    brain = Brain(dict(BASE), layer_kind="pay")   # the layer's OK is judged "pay": the carry would press it if the checks let it
    cards, jobs, notes, grant, charges = await replay(tmp_path, monkeypatch, browser_ctx, brain)
    assert charges == [], (charges, cards)
    assert any("Nothing more was pressed" in r for r in brain.results["checkout"]), brain.results["checkout"][-4:]


async def test_the_carry_checks_expiry_again_and_presses_nothing_when_the_approval_has_run_out(tmp_path, monkeypatch, browser_ctx):
    """The clock of the ledger is past the approval's expiry from the carry's live check on (after the press); the press itself is unchanged."""
    from assistant import pay_terms
    from assistant.tools import purchase as purchase_mod
    late = {"on": False}
    real_init = pay_terms.PayLedger.__init__

    def init(self, store, clock=None):
        real_init(self, store, clock) if clock is not None else real_init(self, store)
        real_clock = self.clock
        self.clock = lambda: 1e12 if late["on"] else real_clock()
    monkeypatch.setattr(pay_terms.PayLedger, "__init__", init)
    real_read = purchase_mod.read_page

    async def probed(session, want=None, *, inside=False, doc=None):
        if inside and want is None and session.pressed_payment() is not None:
            late["on"] = True
        return await real_read(session, want, inside=inside, doc=doc)
    monkeypatch.setattr(purchase_mod, "read_page", probed)
    brain = Brain(dict(BASE), layer_kind="pay")
    cards, jobs, notes, grant, charges = await replay(tmp_path, monkeypatch, browser_ctx, brain)
    assert charges == [], (charges, cards)
    assert any("Nothing more was pressed" in r for r in brain.results["checkout"]), brain.results["checkout"][-4:]


async def test_C2_two_opened_controls_that_both_confirm_the_order_press_nothing_at_the_press(tmp_path, monkeypatch, browser_ctx):
    """The carry presses only when exactly one new control confirms the order (mutant: at least one): with two, nothing is pressed by the
    press itself, both are named, and the run's ref on one of them buys once."""
    monkeypatch.setattr(rig, "FRAME", rig.FRAME.replace('<input type=button class="button lrg confirm" value="취소"',
                        '<input type=button class="button lrg confirm" value="결제 진행" onclick="javascript:closepopupLayerConfirm(true);">'
                        '<input type=button class="button lrg confirm" value="취소"'))
    brain = Brain({**BASE, "결제 진행": "pay"}, order_answers={"결제 진행": "this_order", "확인": "this_order"})
    cards, jobs, notes, grant, charges = await replay(tmp_path, monkeypatch, browser_ctx, brain)
    r = submit_result(brain)
    assert "Nothing more was pressed" in r and "결제 진행" in r, r[:400]
    assert charges == [5000] and cards == [], (charges, cards)


# ---- R2-4: the order judge's input is never cut silently: the control's own text sits after 6000 characters of the page part
async def test_R2_4_a_control_after_6000_characters_of_the_page_part_is_judged_whole(tmp_path, monkeypatch, browser_ctx):
    brain = Brain(dict(BASE), layer_kind="pay")
    got = await replay(tmp_path, monkeypatch, browser_ctx, brain, pad=7000)
    no_card_one_payment(got, brain)
    long_asks = [r for r in brain.order_requests if len(str(r.get("page_part_text") or "")) > 6000]
    # the layer's own two buttons (확인, 취소) are both judged against the whole page part (neither is cut at 6000); only 확인 confirms the order
    assert long_asks and all(r["control"]["name"] in ("확인", "취소") for r in long_asks), brain.order_requests
    ok = [r for r in long_asks if r["control"]["name"] == "확인"]
    assert ok and brain.order_answer(ok[0]) == "this_order", said(brain)
    assert all(brain.order_answer(r) == "other" for r in long_asks if r["control"]["name"] == "취소"), said(brain)


@pytest.mark.parametrize("receipt", ["result", "other"])
@pytest.mark.parametrize("shape", ["frame", "page"])
async def test_after_the_last_answer_only_a_receipt_shows_so_nothing_awaits_and_the_owner_is_not_warned(tmp_path, monkeypatch, browser_ctx, shape, receipt):
    """A normal purchase: the answered confirmation is followed by the receipt's own controls. They are not an open confirmation: the run's
    text has no 'still awaiting' note and the owner gets no purchase_unchecked. receipt=result: the judge reads the receipt's close as the result
    (the ledger is never flagged unconfirmed); receipt=other (Revision 3, R3-4: a layer of the press judged as another question is not pressed,
    and the payment may carry the flag, told only while its receipt is unchecked: here the run checks it, so the owner is not warned)."""
    from assistant.payment_pins import PaymentLedger
    flags: list[tuple[str, bool]] = []
    real = PaymentLedger.flag

    def spy(self, owner, review_id, name, value=True):
        flags.append((name, value))
        return real(self, owner, review_id, name, value)
    monkeypatch.setattr(PaymentLedger, "flag", spy)
    brain = Brain(dict(BASE), layer_kind="pay", order_by_text={"구매내역": "result"} if receipt == "result" else None)
    got = await replay(tmp_path, monkeypatch, browser_ctx, brain, confirm=shape)
    no_card_one_payment(got, brain)
    if receipt == "result":
        assert ("unconfirmed", True) not in flags, flags
    assert not [x for x in brain.results["checkout"] if "The press brought up new controls" in x], said(brain)


# ---- M2: a reused confirmation slot (the same control at the same path, asking again) is an unanswered confirmation, answered within the
# owner's bound, or told as unconfirmed; never a "Bought" with nothing charged
@pytest.mark.parametrize("shape", ["frame", "page"])
async def test_M2_a_reused_confirm_slot_is_answered_again_and_buys_once(tmp_path, monkeypatch, browser_ctx, shape):
    brain = Brain(dict(BASE), layer_kind="pay", order_by_text={"최종 확인": "this_order"})
    cards, jobs, notes, grant, charges = await replay(tmp_path, monkeypatch, browser_ctx, brain, confirm=shape, reuse=True)
    assert charges == [5000] and cards == [], (charges, cards, said(brain))   # one charge of the order, no card: the second answer went to the same slot
    assert "approval_waiting" not in notes, (notes, said(brain))
    # the owner is told to check the order (a second confirmation was answered: the answered-more line, purchase_unchecked, by design)
    assert "purchase_unchecked" in notes, (notes, said(brain))
    assert any(str(n.get("title") or "").startswith("Bought") for n in brain.notifications), brain.notifications   # R2-3: placed on the run's evidence
    assert any("최종 확인" in str(r.get("page_part_text")) for r in brain.order_requests), brain.order_requests


@pytest.mark.parametrize("shape", ["frame", "page"])
async def test_M2_a_reused_slot_the_judge_does_not_confirm_is_told_and_never_bought(tmp_path, monkeypatch, browser_ctx, shape):
    # the run records the purchase unknown (its confirmation was not pressed: "unknown when neither is clear"), not placed
    brain = Brain(dict(BASE), layer_kind="pay", order_by_text={"최종 확인": "other"}, outcome="unknown")
    cards, jobs, notes, grant, charges = await replay(tmp_path, monkeypatch, browser_ctx, brain, confirm=shape, reuse=True)
    assert charges == [] and cards == [], (charges, cards, said(brain))
    assert not any(str(n.get("title") or "").startswith("Bought") for n in brain.notifications), brain.notifications   # R2-3
    told = " ".join(str(n.get("title") or "") + " " + str(n.get("body") or "") for n in brain.notifications)
    assert "not pressed" in told or "purchase_unchecked" in notes, (notes, said(brain))


# ---- M3 (Revision 3): an answered control that LINGERS after its answer already posted the order, with its text changed (a counter, a spinner),
# is the answered question still showing: only the order judge, given both texts, may call it a different question that needs an answer
def lingering(mode: str) -> str:
    """The page's own confirmation layer that stays on screen after its OK posted the order, and then changes: `countdown` (the OK's value
    becomes '확인 (4)'), `spinner` (the question gets ' ...'), `disabled` (both buttons are disabled and enabled again, same words)."""
    old = ("function answerConfirm(ok) {\n  document.getElementById('pageConfirm').style.display = 'none';\n"
           "  document.getElementById('ifrm_tab').contentWindow.postMessage({confirm: ok}, '*');\n}")
    assert old in rig.GAME, "the rig's page confirm changed"
    after = {"countdown": "document.querySelector('#pageConfirm input').value = '확인 (4)';",
             "spinner": "document.querySelector('#pageConfirm span').textContent = '구매하시겠습니까? ...';",
             "disabled": "var bs = document.querySelectorAll('#pageConfirm input'); bs.forEach(function (b) { b.disabled = true; });"
                         " setTimeout(function () { bs.forEach(function (b) { b.disabled = false; }); }, 1500);"}[mode]
    new = ("function answerConfirm(ok) {\n  document.getElementById('ifrm_tab').contentWindow.postMessage({confirm: ok}, '*');\n  " + after + "\n}")
    return rig.GAME.replace(old, new, 1)


@pytest.mark.parametrize("mode", ["countdown", "spinner", "disabled"])
async def test_M3_a_lingering_answered_confirmation_whose_text_changes_is_never_pressed_again(tmp_path, monkeypatch, browser_ctx, mode):
    monkeypatch.setattr(rig, "GAME", lingering(mode))
    brain = Brain(dict(BASE), layer_kind="pay", order_answers={"확인 (4)": "this_order"})   # a model that reads the counting OK as the order's confirm
    got = await replay(tmp_path, monkeypatch, browser_ctx, brain, confirm="page")
    cards, jobs, notes, grant, charges = got
    assert charges == [5000], (charges, said(brain))   # the first OK posted the order: exactly one charge
    no_card_one_payment(got, brain)


async def test_M3_a_real_second_question_in_the_answered_slot_is_judged_with_both_texts_and_answered_once(tmp_path, monkeypatch, browser_ctx):
    brain = Brain(dict(BASE), layer_kind="pay", order_by_text={"최종 확인": "this_order"})
    cards, jobs, notes, grant, charges = await replay(tmp_path, monkeypatch, browser_ctx, brain, confirm="page", reuse=True)
    assert charges == [5000] and cards == [], (charges, cards, said(brain))
    asked = [r for r in brain.order_requests if r.get("already_answered")]
    assert asked and asked[0]["already_answered"]["control"] == "확인" and "구매하시겠습니까" in asked[0]["already_answered"]["page_part_text"], brain.order_requests
    assert "최종 확인" in asked[0]["page_part_text"], asked[0]


@pytest.mark.parametrize("shape", ["frame", "page"])
async def test_M3_no_verdict_on_the_changed_slot_is_not_pressed_unconfirmed_and_told(tmp_path, monkeypatch, browser_ctx, shape):
    brain = Brain(dict(BASE), layer_kind="pay", order_by_text={"최종 확인": "this_order"}, again_lost=True, outcome="unknown")
    cards, jobs, notes, grant, charges = await replay(tmp_path, monkeypatch, browser_ctx, brain, confirm=shape, reuse=True)
    assert charges == [] and cards == [], (charges, cards, said(brain))   # the second question is never pressed without the judge's reading
    assert not any(str(n.get("title") or "").startswith("Bought") for n in brain.notifications), brain.notifications
    assert "purchase_unchecked" in notes, (notes, said(brain))


# ---- M1: a native pop-up raised while checkout_submit presses is judged by the order's own judge before it is accepted
UPSELL = "보험을 추가하시겠습니까? +3,000원 (Add insurance?)"


async def test_M1_an_upsell_pop_up_before_the_order_confirm_is_dismissed_and_the_order_buys_once(tmp_path, monkeypatch, browser_ctx):
    brain = Brain(dict(BASE), layer_kind="pay")
    got = await replay(tmp_path, monkeypatch, browser_ctx, brain, confirm="dialog", pre_dialog=UPSELL)
    no_card_one_payment(got, brain)   # the order's own confirm buys once; the upsell is not accepted
    assert "purchase_popup" in got[2], (got[2], said(brain))   # the owner is told the upsell was refused: its own notice type
    upsell = [r for r in brain.order_requests if "보험" in str(r.get("page_part_text"))]
    assert upsell and brain.order_answer(upsell[0]) == "other", brain.order_requests   # the same order judge, before any accept
    assert any("refused" in str(n.get("title") or "") + str(n.get("body") or "") for n in brain.notifications), brain.notifications


async def test_M1_an_upsell_pop_up_alone_is_dismissed_charges_nothing_and_the_owner_is_told(tmp_path, monkeypatch, browser_ctx):
    brain = Brain(dict(BASE), layer_kind="pay")
    cards, jobs, notes, grant, charges = await replay(tmp_path, monkeypatch, browser_ctx, brain, confirm="dialog", pre_dialog=UPSELL,
                                                     order_dialog=False)
    assert charges == [] and cards == [], (charges, cards, said(brain))
    upsell = [r for r in brain.order_requests if "보험" in str(r.get("page_part_text"))]
    assert upsell and brain.order_answer(upsell[0]) == "other", brain.order_requests
    assert any("refused" in str(n.get("title") or "") + str(n.get("body") or "") for n in brain.notifications), brain.notifications


# ---- the pop-up check itself raises: the pop-up is dismissed, nothing is charged, the run is told it was an internal error, and the owner
# gets the purchase_popup line that the purchase did not go through and what the pop-up said
async def test_an_internal_error_in_the_pop_up_check_dismisses_it_tells_the_run_and_the_owner(tmp_path, monkeypatch, browser_ctx):
    from assistant import step_judge, turn_engine

    real_order_step = step_judge.StepJudge.order_step

    async def broken_for_a_pop_up(self, info, order, question):
        if info.get("role") == "dialog":
            raise RuntimeError("the check broke")
        return await real_order_step(self, info, order, question)
    monkeypatch.setattr(step_judge.StepJudge, "order_step", broken_for_a_pop_up)
    told: list[str] = []
    real_notice = turn_engine.payment_notice
    monkeypatch.setattr(turn_engine, "payment_notice", lambda paid: told.append(real_notice(paid)) or told[-1])
    brain = Brain(dict(BASE), layer_kind="pay")
    cards, jobs, notes, grant, charges = await replay(tmp_path, monkeypatch, browser_ctx, brain, confirm="dialog")
    assert cards == [] and charges == [], (cards, charges, said(brain))   # dismissed: nothing charged, no card
    assert any("internal error" in t and "did not go through" in t and "구매하시겠습니까" in t for t in told), told   # the owner: what the pop-up said
    assert "purchase_popup" in notes, (notes, said(brain))
    assert any("internal error" in r for r in brain.results["checkout"] + brain.results["browser"]), said(brain)   # the run is told why


# ---- R2-5: a receipt's close button judged not paying can still be clicked after the answer (the refusal is only while the confirmation is open)
async def test_R2_5_a_receipt_close_judged_not_paying_is_clickable_after_the_answer(tmp_path, monkeypatch, browser_ctx):
    brain = TailBrain(dict(BASE), layer_kind="pay", tail=tail_after_submit(read_step, plain_on("확인")))
    cards, jobs, notes, grant, charges = await replay(tmp_path, monkeypatch, browser_ctx, brain)
    assert charges == [5000] and cards == [], (charges, cards, said(brain))
    after = brain.results["checkout"][-3:]
    assert not any(ONE_PAYMENT_WORDS in r or CONTINUE_WORDS in r for r in after), said(brain)   # the close is a plain click, not refused


# ---- R3-2: the pop-up notice carries the WHOLE text of the pop-up (a padded upsell must not hide behind a cut)
async def test_R3_2_a_padded_upsell_pop_up_is_told_in_full(tmp_path, monkeypatch, browser_ctx):
    from assistant import turn_engine
    told: list[str] = []
    real_notice = turn_engine.payment_notice
    monkeypatch.setattr(turn_engine, "payment_notice", lambda paid: told.append(real_notice(paid)) or told[-1])
    padded = "가" * 9000 + " " + UPSELL   # the upsell comes after the padding (Chromium itself hands a script's pop-up message over to 10240 characters at most)
    brain = Brain(dict(BASE), layer_kind=LOST)   # the judge has no verdict on a pop-up: it is answered (the owner's switch) and told
    await replay(tmp_path, monkeypatch, browser_ctx, brain, confirm="dialog", pre_dialog=padded, order_dialog=False)
    assert any("Add insurance?" in t for t in told), [t[-200:] for t in told]


# ---- R3-3: one notice per pre-approved purchase, at the outcome
async def test_R3_3_a_preapproved_purchase_sends_one_payment_notice_bought_on_evidence_with_its_payment_id(tmp_path, monkeypatch, browser_ctx):
    brain = Brain(dict(BASE), layer_kind="pay")
    got = await replay(tmp_path, monkeypatch, browser_ctx, brain, confirm="page")
    no_card_one_payment(got, brain)
    pays = [n for n in brain.notifications if n["type"] == "payment_auto"]
    assert len(pays) == 1, [(n["title"], n["payment_id"]) for n in pays]
    assert pays[0]["title"].startswith("Bought") and pays[0]["payment_id"] is not None, pays[0]
    assert not any("Approved, not yet confirmed" in str(n["title"]) for n in brain.notifications), brain.notifications


async def test_R3_3_a_preapproved_purchase_without_evidence_sends_no_bought_and_no_approved_notice(tmp_path, monkeypatch, browser_ctx):
    brain = Brain(dict(BASE), layer_kind="pay", order_by_text={"구매 확정": "other"}, outcome="unknown")
    monkeypatch.setattr(rig, "GAME", page_layers(2))
    await replay(tmp_path, monkeypatch, browser_ctx, brain, confirm="page")
    assert [n for n in brain.notifications if n["type"] == "payment_auto"] == [], brain.notifications


# ---- R3-4: a run that pressed and ends with a layer of the press still open always ends with the unconfirmed line
async def test_R3_4_a_second_confirmation_elsewhere_the_judge_reads_as_other_is_not_pressed_and_the_owner_is_told(tmp_path, monkeypatch, browser_ctx):
    monkeypatch.setattr(rig, "GAME", page_layers(2))   # the second confirmation is a NEW element at another position
    brain = Brain(dict(BASE), layer_kind="pay", order_by_text={"구매 확정": "other"}, outcome="unknown")
    cards, jobs, notes, grant, charges = await replay(tmp_path, monkeypatch, browser_ctx, brain, confirm="page")
    assert charges == [] and cards == [], (charges, cards, said(brain))
    assert "purchase_unchecked" in notes, (notes, said(brain))


# ---- R3-5: the default of the owner's switch is pinned by a run that does not set it
async def test_R3_5_the_unreadable_native_pop_up_is_answered_by_default_one_charge(tmp_path, monkeypatch, browser_ctx):
    from assistant.tools import confirm_step
    assert confirm_step.ANSWER_UNREADABLE_POP_UP is True   # owner 2026-12-01 item 37 (purchase first)
    brain = Brain(dict(BASE), layer_kind=LOST, reads_before_ref=3)
    cards, jobs, notes, grant, charges = await replay(tmp_path, monkeypatch, browser_ctx, brain, confirm="dialog")
    assert charges == [5000] and cards == [], (charges, cards, said(brain))


# ---- R3b (review of Revision 3): identical text is never pressed whatever the judge says; the notices are true and whole
async def test_R3b_an_identical_answered_confirmation_is_not_pressed_even_when_the_judge_would_call_it_this_order(tmp_path, monkeypatch, browser_ctx):
    monkeypatch.setattr(rig, "GAME", lingering("disabled"))   # the answered layer stays, same words, same question, only disabled and enabled
    brain = Brain(dict(BASE), layer_kind="pay", again_this_order=True)   # a greedy judge: it would press whatever it is asked about
    got = await replay(tmp_path, monkeypatch, browser_ctx, brain, confirm="page")
    assert got[4] == [5000], (got[4], said(brain))   # one charge: the first OK posted the order
    assert not [r for r in brain.order_requests if r.get("already_answered")], brain.order_requests   # identical text never reaches the judge
    no_card_one_payment(got, brain)


async def test_R3b_a_pressed_and_charged_purchase_never_says_a_confirmation_was_not_pressed(tmp_path, monkeypatch, browser_ctx):
    from assistant import turn_engine
    told: list[str] = []
    real_notice = turn_engine.payment_notice
    monkeypatch.setattr(turn_engine, "payment_notice", lambda paid: told.append(real_notice(paid)) or told[-1])
    # the receipt's close is read as another question (the rig's stand-in judge) and the run records the outcome unknown
    brain = Brain(dict(BASE), layer_kind="pay", outcome="unknown")
    cards, jobs, notes, grant, charges = await replay(tmp_path, monkeypatch, browser_ctx, brain, confirm="frame")
    assert charges == [5000] and cards == [], (charges, cards, said(brain))
    assert told and all("not pressed" not in t for t in told), told
    assert any("pressed the pay button" in t and "could not confirm that the order went through" in t for t in told), told
    unchecked = [n for n in brain.notifications if n["type"] == "purchase_unchecked"]
    assert len(unchecked) == 1, [(n["title"], n["body"]) for n in unchecked]
    assert len(unchecked[0]["title"]) < 60 and "could not confirm that the order went through" in unchecked[0]["body"], unchecked[0]


async def test_R3b_a_receipt_that_is_never_seen_gives_exactly_one_unconfirmed_notice_with_the_whole_line_in_its_body(tmp_path, monkeypatch, browser_ctx):
    brain = Brain(dict(BASE), layer_kind="pay", no_receipt=True)
    cards, jobs, notes, grant, charges = await replay(tmp_path, monkeypatch, browser_ctx, brain, confirm="frame")
    assert charges == [5000], (charges, said(brain))
    unchecked = [n for n in brain.notifications if n["type"] == "purchase_unchecked"]
    assert len(unchecked) == 1, [(n["title"], n["body"]) for n in unchecked]
    title, body = unchecked[0]["title"], unchecked[0]["body"]
    assert title.startswith("Check the order at") and "could not confirm that the order went through" in body and "Check the order on the site" in body, (title, body)
    assert not [n for n in brain.notifications if n["type"] == "payment_auto"], brain.notifications   # no Bought: nothing placed on evidence
