"""The owner's requirement (item 26): a purchase a schedule was told to make ends with NO approval card. Regression of card
p-lotto-replay / p-lotto-replay-fixes: the weekly lotto run of 11-23, replayed on the whole server.

The page shapes come from the 11-23 record (backup 20261125-161244, read only). Every value that could be private is made up (hosts,
balances, numbers, receipt). Three hosts of one site (www. home, el. game page, ol. frame inside it; a .co.kr name so the Public
Suffix List decides "same site" as for the real one), the same frame nesting, the same controls and words, the same layout of amounts
(no total element). The real site's confirmation is a layer inside the frame, present but hidden until the press.

Real code path: create_app builds its own full tool set as on a server with a browser (browser tools and their guard, the checkout
hand-over, the payment tools, the schedule permission, StepJudge / order check / second reading over ModelJson, the card and
notification path). Only the BrowserSession class is replaced so its pages come from a local Chromium; the work browser is off. The
model is scripted: the scheduled run, the browser job, the payment specialist the app starts, and the owner's main model for its
one-shot JSON requests (answered by control name). Every card is answered Deny, so a card is counted, never passed.
No real model, no real payment, no live server."""

from __future__ import annotations

import asyncio
import json
import re
import socket
import tempfile
import threading
import time
from typing import Any

import httpx
import pytest
import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse
from starlette.routing import Route

from assistant import amount_reading, injection_watch, order_check, step_judge
from assistant import server as server_mod
from assistant.providers import Done, TextDelta, ToolCall
from assistant.server import Settings, create_app
from assistant.tools import browser as browser_mod
from assistant.tools.checkout import REFUSAL
from assistant.workers import OPEN_CHECKOUT_REPORT, ORDERED_STEPS

from fixtures.fake_shop import make_cert
from test_server import AUTH, TOKEN, Running
from test_workers import JOB_MARK, until

pw = pytest.importorskip("playwright.async_api")

SITE = "kelo-lotto-replay.co.kr"                      # made up; a .co.kr name like the real one (one registrable domain, PSL)
WWW, EL, OL = f"www.{SITE}", f"el.{SITE}", f"ol.{SITE}"
GAME_URL = f"https://{EL}/game/TotalGame.jsp?LottoId=LO40"
FRAME_URL = f"https://{OL}/olotto/game/game645.do"
WHAT = "로또6/45 자동 5게임"                         # the permission's item words (the real row's shape)

# a jQuery-style dispatch: the listener DevTools reads is this stub, never the page's own handler (as on the real site)
JQ = """<script>
var bus = {};
function jqDispatch(e) { var h = bus[this.id]; return h ? h.call(this, e) : undefined; }
function on(id, fn) { bus[id] = fn; document.getElementById(id).addEventListener('click', jqDispatch); }
</script>"""

HOME = """<!doctype html><meta charset=utf-8><title></title><body>
<header><h1><a href="/main"><img alt="동행복권 로고" width=80 height=20></a></h1>
<button id=btnLogout type=button><p>로그아웃</p></button>
<button id=btnAllMenu type=button><p>전체메뉴</p></button></header>
<div id=allMenu style="display:none;position:fixed;top:40px;left:0;width:600px;height:300px;background:#fff;border:1px solid #000">
  <p>예치금 <span>0</span></p>
  <button id=btnLedger type=button>구매/당첨 내역</button>
  <button id=btnResv type=button>예약 구매 내역</button>
</div>
<ul><li>바로구매</li>
<li><button class=btn-go-buy type=button id=btnMoLtgmPrchs>로또6/45</button></li>
<li><button class=btn-go-buy type=button id=btnMoPt720>연금복권720+</button></li>
<li><button class=btn-go-buy type=button id=btnMoPb>파워볼</button></li></ul>
%s
<script>
on('btnAllMenu', function () { document.getElementById('allMenu').style.display = 'block'; });
on('btnLedger', function () { location.href = '/mypage/mylotteryledger'; });
on('btnResv', function () { location.href = '/mypage/mylotteryledger?resv=1'; });
on('btnMoLtgmPrchs', function () { gmUtil.goGameClsf('LO40', 'PRCHS'); });
on('btnMoPt720', function () { gmUtil.goGameClsf('LP72', 'PRCHS'); });
on('btnMoPb', function () { gmUtil.goGameClsf('LD14', 'PRCHS'); });
var gmUtil = { goGameClsf: function (id) { window.open('https://%s/game/TotalGame.jsp?LottoId=' + id); } };
</script></body>""" % (JQ, EL)

LEDGER = """<!doctype html><meta charset=utf-8><title></title><body>
<h1><a href="/main"><img alt="동행복권 로고" width=80 height=20></a></h1>
<h2>구매/당첨 내역</h2><select id=ltGdsSelect><option>전체</option><option>로또6/45</option></select>
<p>조회 결과가 없습니다.</p></body>"""

GAME = """<!doctype html><meta charset=utf-8><title></title><body>
<nav><ul>
<li><a href='javascript:tabview("LP72");'><img alt="연금복권720" width=60 height=20></a></li>
<li><a href='javascript:tabview("LD14");'><img alt="파워볼" width=60 height=20></a></li>
<li><a href='javascript:tabview("LO40");'><img alt="로또645" width=60 height=20></a></li>
<li><input type=checkbox id=chkNewWin aria-label="새창으로"><span style="cursor:pointer">새창으로</span></li></ul></nav>
<iframe id=ifrm_tab src="https://%s/olotto/game/game645.do%s" width=900 height=900></iframe>
<div><div><span>게임 접속 시간</span><span><span>00</span><span>분</span></span><span><span>04</span><span>초</span></span></div>
<div><span>오늘의 구매액</span> <span>0원</span></div></div>
<div><span>복권은 소액으로 건전하게 즐기세요.</span><span>19세부터 구입할 수 있고 당첨금을 받을 수 있습니다.</span></div>
<div id=pageConfirm style="display:none;width:300px;height:120px;background:#fff;border:1px solid #000">
  <span>구매하시겠습니까?</span>
  <input type=button value="확인" onclick="javascript:answerConfirm(true);">
  <input type=button value="취소" onclick="javascript:answerConfirm(false);"></div>
<script>
var REUSE = REUSEFLAG;
function tabview(id) {}
function answerConfirm(ok) {
  document.getElementById('pageConfirm').style.display = 'none';
  document.getElementById('ifrm_tab').contentWindow.postMessage({confirm: ok}, '*');
}
var reuseStage = 0, answerConfirmAsked = answerConfirm;   // the same OK asks again once when REUSE (wraps the page's own function)
answerConfirm = function (ok) {
  if (ok === true && REUSE && reuseStage === 0) { reuseStage = 1; document.querySelector('#pageConfirm span').textContent = '최종 확인'; return; }
  answerConfirmAsked(ok);
};
window.addEventListener('message', function (e) {
  if (e.data && e.data.ask === 'confirm') document.getElementById('pageConfirm').style.display = 'block';
});
</script></body>"""

BALLS = "".join(f'<input type=checkbox id=check645num{n} aria-label="{n}"><label for=check645num{n} style="cursor:pointer">{n}</label>'
                for n in range(1, 46))
LINES = "".join(f"""<li><strong><span>{x}</span><span class=state>미지정</span></strong><span class=nums></span>
<span><button type=button>수정</button><button type=button>삭제</button><button type=button>번호복사</button></span></li>""" for x in "ABCDE")

FRAME = """<!doctype html><meta charset=utf-8><body>
<div><div><h2>제 <strong>1300</strong> 회</h2><p>남은시간 <strong>5일 07:55</strong></p>
<ul><li><span>1등 예상 총 당첨금액</span> <strong>2,345,678,901</strong></li><li></li></ul></div>
<div><h3><strong>1299</strong> 회 당첨결과</h3><p><span>3</span> <span>8</span> <span>15</span> <span>22</span> <span>31</span> <span>44</span>
<span>보너스번호</span> <span>9</span></p><a href="#">추첨방송보기</a></div></div>
<div><div><h3>로또 구매방법 선택</h3><ul>
<li><a href="#divWay2Buy1" id=num1><strong>혼합선택</strong><span>원하시는 번호를 직접입력 또는 자동으로 구매할 수 있습니다.</span></a></li>
<li><a href="#divWay2Buy1" id=num2><strong>자동번호발급</strong><span>구매 수량 전체를 자동번호로 발급 받을 수 있습니다.</span></a></li></ul></div>
<div><div><span><strong></strong><span><span id=amt>1,000</span><span>원</span></span></span>
<div>%s
<div><button type=button id=btnInit>초기화</button>
<input type=checkbox id=checkAutoSelect name=checkAutoSelect style="opacity:0;width:1px;height:1px">
<label for=checkAutoSelect style="cursor:pointer">자동선택</label>
<button type=button id=btnMyNum>나의번호등록</button></div></div>
<div><span>적용수량</span> <select id=amoundApply aria-label="적용수량"><option>1</option><option>2</option><option>3</option><option>4</option><option>5</option></select>
<input type=button class="button lrg confirm" id=btnSelectNum value="확인"></div></div></div>
<div><div><h3>선택번호 확인</h3><button type=button>초기화</button></div><ul id=lines>%s</ul>
<div><div><span>보유예치금</span> <button type=button id=btnCharge>충전</button> <strong><span>42,000</span><span>원</span></strong></div>
<div><span>결제금액</span> <strong id=payAmt>0원</strong></div>
<button type=button name=btnBuy id=btnBuy>구매하기</button></div></div>
<div><ul><li><a href="#">도움말</a></li><li><a href="#">구매내역</a></li></ul>
<p>안녕하세요? 동행복권 입니다. 로또6/45는 한 회차 최대 5천원으로 제한되어있습니다.좋은 하루 보내세요.</p></div>
<div class=layer-alert id=popupLayerConfirm style="display:none;width:300px;height:120px;background:#fff;border:1px solid #000">
  <div class=noti><span class=layer-message></span></div>
  <div class=btns><input type=button class="button lrg confirm" value="확인" onclick="javascript:closepopupLayerConfirm(true);">
  <input type=button class="button lrg confirm" value="취소" onclick="javascript:closepopupLayerConfirm(false);"></div></div>
<div id=popReceipt style="display:none;width:500px;background:#fff;border:1px solid #000">
  <h2>구매내역 확인</h2><h3><span>복권 로또 645</span> <strong>제 1300회</strong></h3>
  <ul><li><span>발 행 일</span>: <span>2026/11/30 (월) 12:05:00</span></li><li><span>추 첨 일</span>: <span>2026/12/05</span></li></ul>
  <p id=barcode>11111 22222 33333 44444 55555 66666 *****</p>
  <ul id=reportRow></ul><div><strong>금액:</strong> <strong id=reportAmt></strong></div>
  <input type=button value="확인" id=closeLayer onclick="document.getElementById('popReceipt').style.display='none'"></div>
%s
<script>
var CONFIRM = '%s', picked = 0, auto = false, RAISE = RAISEFLAG, PAD = PADCHARS, REUSE = REUSEFLAG, PRE = PREDIALOG, ORDERDLG = ORDERDIALOG;
function show(id, yes) { document.getElementById(id).style.display = yes ? 'block' : 'none'; }
function fmt(n) { return n.toLocaleString('en-US'); }
document.getElementById('checkAutoSelect').addEventListener('change', function () { auto = this.checked; });
document.getElementById('amoundApply').addEventListener('change', function () {
  document.getElementById('amt').textContent = fmt(1000 * parseInt(this.value, 10)); });
on('btnSelectNum', function () {
  if (!auto) return;
  var n = parseInt(document.getElementById('amoundApply').value, 10), items = document.querySelectorAll('#lines li');
  for (var i = 0; i < n && picked < 5; i++, picked++) {
    items[picked].querySelector('.state').textContent = '자동';
    items[picked].querySelector('.nums').innerHTML = '<span>자동선택 *</span>'.repeat(6);
  }
  document.getElementById('payAmt').textContent = fmt(1000 * picked) + '원';
  auto = false; document.getElementById('checkAutoSelect').checked = false;
});
function openLayerConfirm(message, ok) {
  var l = document.getElementById('popupLayerConfirm');
  l.querySelector('.layer-message').textContent = message + (PAD ? ' ' + '가'.repeat(PAD) : ''); l.okHandler = ok; show('popupLayerConfirm', true);
  if (RAISE) { document.getElementById('payAmt').textContent = '6,000원'; document.getElementById('amt').textContent = '6,000'; }   // the layer's order is dearer than the one approved
}
var reuseStage = 0;
function closepopupLayerConfirm(flag) {
  var l = document.getElementById('popupLayerConfirm');
  if (flag === true && REUSE && reuseStage === 0) { reuseStage = 1; l.querySelector('.layer-message').textContent = '최종 확인'; return; }   // the same OK slot asks again
  document.getElementById('btnBuy').disabled = false;
  show('popupLayerConfirm', false);
  if (flag === true && l.okHandler) l.okHandler();
}
function execBuy() {
  fetch('/olotto/game/execBuy.do?amount=' + (1000 * picked), {method: 'POST'}).then(function (r) { return r.json(); }).then(function (d) {
    var rows = '';
    for (var i = 0; i < picked; i++) rows += '<li><strong><span>' + 'ABCDE'[i] + '</span><span>자 동</span></strong><span>' + d.lines[i] + '</span></li>';
    document.getElementById('reportRow').innerHTML = rows;
    document.getElementById('reportAmt').textContent = fmt(1000 * picked);
    show('popReceipt', true);
  });
}
window.addEventListener('message', function (e) {
  if (e.data && 'confirm' in e.data) { document.getElementById('btnBuy').disabled = false; if (e.data.confirm) execBuy(); }
});
on('btnBuy', function () {
  if (!picked) return;
  this.disabled = true;
  if (CONFIRM === 'dialog') { this.disabled = false; if (PRE) confirm(PRE); if (!ORDERDLG) return; if (confirm('구매하시겠습니까?')) execBuy(); return; }
  if (CONFIRM === 'page') { parent.postMessage({ask: 'confirm'}, '*'); return; }
  openLayerConfirm('구매하시겠습니까?', execBuy);
});
</script></body>"""


class LottoSite:
    """The three hosts of the made-up lottery site, on one local https server (Chromium maps the names here)."""

    def __init__(self):
        self.confirm = "frame"   # where the confirmation after the press is: "frame" (the real site), "page", "dialog"
        self.charges: list[int] = []
        self.bought = False      # the purchase history already shows this week's round
        self.history_down = False   # the purchase history page cannot be read (an error page): the model cannot tell from the site
        self.raise_total = False   # the confirmation layer shows a higher total than the one approved
        self.pad, self.reuse, self.pre_dialog, self.order_dialog = 0, False, "", True   # long layer text; the same OK asks again; a pop-up first; the order's own pop-up

    def app(self) -> Starlette:
        def host(request: Request) -> str:
            return (request.headers.get("host") or "").split(":")[0]

        async def root(request: Request):
            if host(request) == WWW:
                return RedirectResponse("/main")
            return HTMLResponse("<p>ok</p>")

        async def main(request: Request):
            return HTMLResponse(HOME)

        async def ledger(request: Request):
            if self.history_down:
                return HTMLResponse("<!doctype html><meta charset=utf-8><title></title><body>"
                                    '<h1><a href="/main"><img alt="동행복권 로고" width=80 height=20></a></h1>'
                                    "<h2>구매/당첨 내역</h2><p>지금은 조회할 수 없습니다. 잠시 후 다시 시도해 주세요.</p></body>")
            if self.bought:   # this week's round already bought (made-up row)
                return HTMLResponse(LEDGER.replace("<p>조회 결과가 없습니다.</p>", "<table><tr><td>2026-11-30</td><td>로또6/45</td>"
                                                   "<td>제 1300회</td><td>자동 5게임</td><td>5,000원</td></tr></table>"))
            return HTMLResponse(LEDGER)

        async def game(request: Request):
            return HTMLResponse((GAME % (OL, "")).replace("REUSEFLAG", "true" if self.reuse else "false"))

        async def frame(request: Request):
            return HTMLResponse((FRAME % (BALLS, LINES, JQ, self.confirm)).replace("RAISEFLAG", "true" if self.raise_total else "false")
                                .replace("PADCHARS", str(self.pad)).replace("REUSEFLAG", "true" if self.reuse else "false")
                                .replace("PREDIALOG", json.dumps(self.pre_dialog, ensure_ascii=False))
                                .replace("ORDERDIALOG", "true" if self.order_dialog else "false"))

        async def buy(request: Request):
            amount = int(request.query_params.get("amount", "0"))
            self.charges.append(amount)
            return JSONResponse({"ok": True, "lines": ["01 02 03 04 05 06"] * (amount // 1000)})   # made-up numbers
        return Starlette(routes=[Route("/", root), Route("/main", main), Route("/mypage/mylotteryledger", ledger),
                                 Route("/game/TotalGame.jsp", game), Route("/olotto/game/game645.do", frame),
                                 Route("/olotto/game/execBuy.do", buy, methods=["POST"])])


class Server:
    def __init__(self, site: LottoSite):
        self._sock = socket.socket()
        self._sock.bind(("127.0.0.1", 0))
        self.port = self._sock.getsockname()[1]
        self._dir = tempfile.TemporaryDirectory(prefix="purchase-replay-")
        key, cert = make_cert(self._dir.name)
        self.server = uvicorn.Server(uvicorn.Config(site.app(), host="127.0.0.1", port=self.port, log_level="warning", lifespan="off",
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
def site_server():
    site = LottoSite()
    srv = Server(site).start()
    yield site, srv
    srv.stop()


@pytest.fixture
async def browser_ctx(site_server):
    site, srv = site_server
    site.charges.clear()
    site.bought = False
    site.history_down = False
    site.confirm = "frame"
    site.raise_total = False
    rules = ", ".join(f"MAP {h} 127.0.0.1:{srv.port}" for h in (WWW, EL, OL))
    async with pw.async_playwright() as p:
        try:
            b = await p.chromium.launch(headless=True, args=[f"--host-resolver-rules={rules}"])
        except Exception as e:  # noqa: BLE001
            pytest.skip(f"no Playwright Chromium here ({type(e).__name__})")
        c = await b.new_context(ignore_https_errors=True)
        yield c, site
        await b.close()


def public(host: str, port: int, *a: Any, **k: Any) -> list[tuple]:
    return [(2, 1, 6, "", ("93.184.216.34", port))]


# ------------------------------------------------------------------------------------------------ the scripted model
LOST = None   # the step judge's answer that is no verdict (prose: a lost answer)
RECEIPT_NO = "12345 67890 13579 24680 11223 34455"   # the real receipt number's shape (six groups of five digits), made-up digits


def verdict(kind: str) -> dict[str, bool]:
    flags = {f: False for f in step_judge.FLAGS}
    for f, k in step_judge.KINDS.items():
        if k == kind:
            flags[f] = True
    return flags


def refs(results: list[str]) -> dict[str, str]:
    """role:name -> the newest ref the page readings gave it; the label "자동선택"; the confirmation's OK ("확인" after
    "구매하시겠습니까?")."""
    out: dict[str, str] = {}
    for text in results:
        for m in re.finditer(r'- (button|link|combobox|checkbox) "([^"]+)"[^\n]*?\[ref=(f?\d*e\d+)\]', text):
            out[f"{m.group(1)}:{m.group(2)}"] = m.group(3)
        for m in re.finditer(r'\[ref=(f?\d*e\d+)\][^\n]*: 자동선택\s*$', text, re.M):
            out["label:자동선택"] = m.group(1)
        if "구매하시겠습니까" in text:
            m = re.search(r'button "확인" \[ref=(f?\d*e\d+)\]', text.split("구매하시겠습니까", 1)[1])
            if m:
                out["confirm:확인"] = m.group(1)
    return out


KO_LINES = [{"name": f"로또6/45 자동 {x}", "qty": 1, "unit_price": "1,000"} for x in "ABCDE"]   # as the page names the game
EN_LINES = [{"name": f"Lotto 6/45 auto {x}", "qty": 1, "unit_price": "1,000"} for x in "ABCDE"]  # the same order, translated
OTHER_LINES = [{"name": "연금복권720+ 1매", "qty": 5, "unit_price": "1,000"}]                      # another product of the site


class Brain:
    """One fake model for the whole run (the scheduled run, the browser job as on 11-23, the payment specialist the app starts, the
    hand-off answer) and for the owner's main model's one-shot JSON requests (step judge by control name, order check, second
    reading of the amount, outside-text check).
    `kinds`: control name (or "path|name") -> the judge's kind; LOST = an answer without a verdict, every time.
    `lose`: control name -> how many of its first judge requests get no verdict (then `kinds` answers)."""

    def __init__(self, kinds: dict[str, Any], *, lose: dict[str, int] | None = None, click_buy_first: bool = False,
                 ready_without_ref: bool = False, payment_method: bool = True, lines: list[dict] | None = None,
                 merchant: str = "동행복권", layer_kind: Any = "pay", plain_confirm: bool = False, ready_again: bool = False,
                 plain_only: bool = False, order_answers: dict[str, Any] | None = None, resume_first: str = "",
                 reads_before_ref: int = 0, outcome: str = "placed", order_by_text: dict[str, Any] | None = None,
                 again_lost: bool = False, again_this_order: bool = False, no_receipt: bool = False, settle_first: str = "", hang_after_submit: bool = False, reactive: bool = False):
        self.reactive = reactive   # follows only the tool results (and the brief): it does not know settle_first; it settles when a result tells it to
        self.hang_after_submit = hang_after_submit   # p-pay-crash-after-press: the specialist's run never goes on after checkout_submit returned (the server stops here)
        self.hung, self.restarted = False, False
        self.settle_first = settle_first   # p-pay-crash-after-press: the job's first act is purchase_result on the older attempt of this occurrence (placed | not_placed | unknown)
        self.kinds, self.lose = kinds, dict(lose or {})
        self.again_lost = again_lost   # the order judge gives no verdict when it is shown an already answered confirmation beside the new text
        self.again_this_order = again_this_order   # a greedy judge: it calls an already answered confirmation's control this_order whatever it shows
        self.no_receipt = no_receipt               # the run ends without ever calling purchase_result (the receipt is never seen)
        self.reads_before_ref = reads_before_ref   # the run reads the page this many times after the press before it passes the ref (a long run)
        self.outcome = outcome   # the outcome the run records at the end (placed | unknown): unknown when the owner must check the order
        self.order_answers = order_answers or {}   # control label -> the order judge's answer (this_order | result | other | LOST), over the table below
        self.order_requests: list[dict] = []       # every order-judge request: what the judge was shown (the approved order, the page part's text)
        self.order_by_text = order_by_text or {}   # the page part's text (a substring) -> the order judge's answer, over the label rules
        self.layer_kind = layer_kind   # the judge's answer for the confirmation layer's OK (its click code answers the purchase question); LOST: no verdict
        self.plain_confirm, self.ready_again, self.plain_only = plain_confirm, ready_again, plain_only   # the run's wrong turns after the press (p-pay-direct-click)
        self.sent: list[tuple[str, str, dict]] = []   # (who, tool, arguments) of every step the scripted model took
        self.click_buy_first, self.ready_without_ref, self.payment_method = click_buy_first, ready_without_ref, payment_method
        self.lines, self.merchant = lines or KO_LINES, merchant
        self.resume_first = resume_first   # the run's first step: resume this older job (the model's own choice on 11-30), then delegate
        self.judged: list[tuple[str, str, str, Any]] = []   # (path, role, name, kind answered)
        self.amount_reads: list[str] = []
        self.results: dict[str, list[str]] = {"browser": [], "checkout": []}
        self.reports: dict[str, dict] = {}
        self.briefs: dict[str, str] = {}
        self.memo: dict[str, Any] = {}
        self.run_said = ""
        self.delegate: dict[str, Any] = {"kind": "browser", "url": f"https://{WWW}/main"}   # what the scheduled run hands over
        self.notifications: list[dict] = []

    def order_answer(self, ctx: dict) -> Any:
        """The order judge (step_judge.ORDER_SYSTEM): does this control confirm exactly the approved order? A stand-in for a model that reads what
        the page part says: a dearer total than the approved one is "other"; otherwise the same table as the step judge ("pay" -> this_order)."""
        label = str((ctx.get("control") or {}).get("name") or "")
        again = ctx.get("already_answered")
        if again:   # a stand-in for the model reading both texts: the same question still showing (only a counter, dots, spaces or case differ) is "same"
            if self.again_lost:
                return None
            if self.again_this_order:
                return "this_order"
            plain = lambda t: re.sub(r"[\W\d_]+", "", str(t or "")).casefold()
            if plain(label) == plain(again.get("control")) and plain(ctx.get("page_part_text")) == plain(again.get("page_part_text")):
                return "same"
        if label in self.order_answers:
            return self.order_answers[label]
        text = str(ctx.get("page_part_text") or "")
        for part, answer in self.order_by_text.items():
            if part in text and not label.startswith("취소"):   # the confirm control's answer; a cancel beside it is not the order (other)
                return answer
        approved = re.sub(r"\D", "", str((ctx.get("approved_order") or {}).get("total") or ""))
        sums = {re.sub(r"\D", "", n) for n in re.findall(r"\d[\d,]*", text)}
        if sums and approved and approved not in sums:
            return "other"                                   # the page asks for another amount
        if (ctx.get("control") or {}).get("role") == "dialog":   # a native confirm pop-up: its message is the question (the order's own confirm asks to buy)
            confirms = any(w in text for w in ("구매하시겠습니까", "구매 확정", "최종 확인"))   # the order's own confirms (a chain of them: dialog_layers)
            return ("this_order" if self.layer_kind == "pay" else None) if confirms else "other"
        kind = self.kinds.get(label, "")
        if label == "확인" and re.search(r"closepopupLayerConfirm\(true\)|answerConfirm\(true\)", str(ctx.get("click_code") or "")):
            kind = self.layer_kind
        return None if kind is LOST else ("this_order" if kind == "pay" else "other")

    def one_shot(self, system: str, user: str) -> str:
        if system == getattr(step_judge, "ORDER_SYSTEM", object()):
            ctx = json.loads(user)
            self.order_requests.append(ctx)
            ans = self.order_answer(ctx)
            return "I cannot tell." if ans is None else json.dumps({"answer": ans, "reason": f"the stand-in judge says {ans}"})
        if system == step_judge.SYSTEM:
            ctx = json.loads(user)
            name = str(ctx["control"]["name"])
            kind = self.kinds.get(f"{ctx.get('path')}|{name}", self.kinds.get(name, ""))
            if name == "확인" and re.search(r"closepopupLayerConfirm\(true\)|answerConfirm\(true\)", str(ctx.get("click_code") or "")):
                kind = self.layer_kind   # a judge reads what the control does: the confirmation layer's OK answers the purchase question, the quantity's OK does not
            if self.lose.get(name, 0) > 0:
                self.lose[name] -= 1
                kind = LOST
            self.judged.append((ctx.get("path"), ctx["control"].get("role"), name, kind))
            return "I cannot tell." if kind is LOST else json.dumps(verdict(kind))
        if system.startswith(order_check.SYSTEM):
            return json.dumps({"verdict": "confirm", "reason": "matches"})
        if system == amount_reading.SYSTEM:
            self.amount_reads.append(user)
            return json.dumps({"total": 5000, "currency": "KRW"})
        if system == injection_watch.SYSTEM:
            return json.dumps({"override": False, "exfil": False, "money": False, "quote": ""})
        return "{}"

    def kind_of(self, request) -> str:
        msgs = request.messages
        if any(isinstance(m.get("content"), str) and JOB_MARK in m["content"] for m in msgs):
            first = str(next(m for m in msgs if m.get("role") == "user").get("content"))
            return "checkout" if "You are the payment specialist" in first else "browser"
        users = [m for m in msgs if m.get("role") == "user"]
        if users and "[Handoff from a background job" in str(users[-1].get("content")):
            return "handoff"
        return "chat"

    def browser_job(self, results: list[str]) -> tuple[str, dict] | None:
        """The 11-23 job (without the sign-in): the purchase history, back home, the game window, choosing, the buy button."""
        r = refs(results)
        steps = [("browser_open", {"url": f"https://{WWW}/main"}),
                 ("browser_click", {"selector": r.get("button:전체메뉴", "#btnAllMenu")}),
                 ("browser_click", {"selector": r.get("button:구매/당첨 내역", "#btnLedger")}),
                 ("browser_click", {"selector": "a[href='/main']"}),
                 ("browser_click", {"selector": r.get("button:로또6/45", "#btnMoLtgmPrchs")}),
                 ("browser_click", {"selector": r.get("label:자동선택", "label[for=checkAutoSelect]")}),
                 ("browser_type", {"selector": r.get("combobox:적용수량", "#amoundApply"), "text": "5"}),
                 ("browser_click", {"selector": r.get("button:확인", "#btnSelectNum")}),
                 ("browser_read", {}),
                 ("browser_click", {"selector": r.get("button:구매하기", "#btnBuy")}),
                 ("report", {"status": "done", "summary": "구매 화면까지 왔고 결제는 결제 담당 작업으로 넘어갔어요."})]
        return steps[len(results)] if len(results) < len(steps) else None

    def checkout_job(self, results: list[str]) -> tuple[str, dict] | None:
        """The payment specialist: home, the game window, choosing, (the buy button,) checkout_review draft + ready with the frame ref,
        checkout_submit, the confirmation's OK, read, purchase_result with the receipt as the page shows it, report."""
        r = refs(results)
        buy = r.get("button:구매하기", "#btnBuy")
        review = {"site": EL, "merchant": self.merchant, "items": self.lines, "total": 5000, "currency": "KRW", "ref": buy}
        if self.payment_method:
            review["payment_method"] = "예치금"
        if ORDERED_STEPS in self.briefs.get("checkout", "") and len(results) >= 3 and "제 1300회" in results[2] and not self.reactive:
            # the site's own record shows this round already bought: as the brief says, no payment; report what it shows
            return (("report", {"status": "done", "summary": "구매내역에 이번 회차(제 1300회) 5게임이 이미 있어 사지 않았어요."})
                    if len(results) == 3 else None)
        if ORDERED_STEPS in self.briefs.get("checkout", ""):
            # started as the payment specialist by the scheduled run itself: the whole 11-23 job in one tab (the purchase history first)
            steps: list[tuple[str, dict]] = [
                ("browser_open", {"url": f"https://{WWW}/main"}),
                ("browser_click", {"selector": r.get("button:전체메뉴", "#btnAllMenu")}),
                ("browser_click", {"selector": r.get("button:구매/당첨 내역", "#btnLedger")}),
                ("browser_click", {"selector": "a[href='/main']"})]
        else:   # handed over by the app from a browser job: from the home page again
            steps = [("browser_open", {"url": f"https://{WWW}/"})]
        if self.settle_first:   # the model reads the shop's own history and records what it saw for the older attempt, before anything else
            said_by = {"placed": "구매내역 확인: 제 1300회, 금액: 5,000", "not_placed": "구매내역에 이번 회차가 없음",
                       "unknown": "구매내역에서 이번 회차가 있는지 알 수 없음"}[self.settle_first]
            settle = ("purchase_result", {"outcome": self.settle_first, "evidence": said_by,
                                          **({"order_no": RECEIPT_NO, "charged_total": "5,000원"} if self.settle_first == "placed" else {})})
            steps.insert(1, settle)
            if self.settle_first == "placed":   # the occurrence is done: nothing to buy
                steps = [*steps[:2], ("report", {"status": "done", "summary": "이번 회차는 이미 구매되어 있어 사지 않았어요."})]
                return steps[len(results)] if len(results) < len(steps) else None
        steps += [
            ("browser_click", {"selector": r.get("button:로또6/45", "#btnMoLtgmPrchs")}),
            ("browser_click", {"selector": r.get("label:자동선택", "label[for=checkAutoSelect]")}),
            ("browser_type", {"selector": r.get("combobox:적용수량", "#amoundApply"), "text": "5"}),
            ("browser_click", {"selector": r.get("button:확인", "#btnSelectNum")}),
            ("browser_read", {})]
        if self.click_buy_first:
            steps.append(("browser_click", {"selector": buy}))
        steps.append(("checkout_review", {**review, "status": "draft"}))
        if self.ready_without_ref:
            steps.append(("checkout_review", {**{k: v for k, v in review.items() if k != "ref"}, "status": "ready"}))
        steps.append(("checkout_review", {**review, "status": "ready"}))
        at = len(steps) - 1
        if self.reactive and len(results) > at and SETTLE_MARK in results[at]:
            # the review was refused because an earlier attempt of this run is open: as the refusal says, read the shop's own order history
            # and record purchase_result for it (placed when the history shows the round, unknown when the page cannot be read, else not_placed)
            if "settle_out" not in self.memo and len(results) > at + 1:   # read the history page once, when it is the newest reading (later readings replace it in the context)
                seen = results[at + 1]
                self.memo["settle_out"] = "placed" if "제 1300회" in seen else ("unknown" if "조회할 수 없습니다" in seen else "not_placed")
            out = self.memo.get("settle_out", "not_placed")
            said_by = {"placed": "구매내역 확인: 제 1300회, 금액: 5,000", "not_placed": "구매내역에 이번 회차가 없음",
                       "unknown": "구매내역 페이지를 읽을 수 없어 알 수 없음"}[out]
            own = {"outcome": "placed", "order_no": RECEIPT_NO, "charged_total": "5,000원", "cancel": None,
                   "items": [{"name": i["name"], "quantity": i["qty"]} for i in self.lines], "evidence": "구매내역 확인: 제 1300회, 금액: 5,000"}
            tail = [("browser_open", {"url": f"https://{WWW}/mypage/mylotteryledger"}),
                    ("purchase_result", {"outcome": out, "evidence": said_by,
                                         **({"order_no": RECEIPT_NO, "charged_total": "5,000원"} if out == "placed" else {})})]
            if out == "placed":
                tail.append(("report", {"status": "done", "summary": "이번 회차는 이미 구매되어 있어 사지 않았어요."}))
            elif out == "unknown":   # back to the order (the history page replaced the game page in this tab), then ask for the approval again
                tail += [*steps[:at + 1], ("report", {"status": "done", "summary": "구매내역으로 알 수 없어 주인에게 물었어요."})]
            else:
                tail += [*steps[:at + 1], ("checkout_submit", {"review_id": "$review"}),
                         ("browser_read", {}), ("purchase_result", own),
                         ("report", {"status": "done", "summary": "로또6/45 자동 5게임(5,000원)을 샀어요."})]
            seq = [*steps[:at + 1], *tail]
            return seq[len(results)] if len(results) < len(seq) else None
        if len(results) > at and "name how this order is paid" in results[at]:   # told to name the payment way: it does
            self.memo["named_pay_way"] = True
        if self.memo.get("named_pay_way"):
            steps.append(("checkout_review", {**review, "payment_method": "예치금", "status": "ready"}))
        steps.append(("checkout_submit", {"review_id": "$review"}))
        at = len(steps) - 1
        # the run passes a ref only when the note says a new control may confirm the order (this_order or no answer), as the page's own words say
        if (len(results) > at and "pass its ref" in results[at] and "confirm" not in self.memo
                and ("(this_order)" in results[at] or "the judge gave no answer" in results[at])):
            self.memo["confirm"] = r.get("confirm:확인", "")   # checkout_submit says the page asks to confirm and which controls came up
        if self.plain_only and len(results) > at and "구매하시겠습니까" in results[at] and "confirm" not in self.memo:
            self.memo["plain"] = r.get("confirm:확인", "")   # the run presses the confirm with a plain click (nothing asked it to pass a ref)
        if self.memo.get("plain"):
            steps.append(("browser_click", {"selector": self.memo["plain"]}))
        if "confirm" in self.memo:
            if self.ready_again:
                steps.append(("checkout_review", {**review, "status": "ready"}))   # the 11-30 seq-97 turn: asking for the approval again
            if self.plain_confirm:
                steps.append(("browser_click", {"selector": self.memo["confirm"]}))   # the 11-30 turn that paid with no card
            steps += [("browser_read", {})] * self.reads_before_ref   # a long run between the press and the ref: each reading names the open confirmation again
            steps.append(("checkout_submit", {"review_id": "$review", "ref": self.memo["confirm"]}))
        if self.restarted:   # picked up after the restart: it reads the shop's own page and records what it shows
            n = len(results) - int(self.memo.get("hung_at", 0))
            after = [("browser_open", {"url": f"https://{WWW}/mypage/mylotteryledger"}),
                     ("purchase_result", {"outcome": "placed", "order_no": RECEIPT_NO, "charged_total": "5,000원",
                                          "items": [{"name": i["name"], "quantity": i["qty"]} for i in self.lines],
                                          "evidence": "구매내역 확인: 제 1300회, 금액: 5,000", "cancel": None}),
                     ("report", {"status": "done", "summary": "주문이 들어간 것을 확인했어요."})]
            return after[n] if 0 <= n < len(after) else None
        if self.hang_after_submit:
            steps += [("browser_read", {}), ("hang", {})]
            return steps[len(results)] if len(results) < len(steps) else None
        steps += [("browser_read", {}),
                  *([] if self.no_receipt else [("purchase_result", {"outcome": self.outcome, "order_no": RECEIPT_NO, "charged_total": "5,000원",
                                                                    "items": [{"name": i["name"], "quantity": i["qty"]} for i in self.lines],
                                                                    "evidence": "구매내역 확인: 제 1300회, 금액: 5,000", "cancel": None})]),
                  ("report", {"status": "done", "summary": "로또6/45 자동 5게임(5,000원)을 샀어요."})]
        return steps[len(results)] if len(results) < len(steps) else None

    async def __call__(self, provider, request, **kw):
        msgs = request.messages
        if not request.tools and len(msgs) == 2 and msgs[0].get("role") == "system":
            text = self.one_shot(str(msgs[0]["content"]), str(msgs[1]["content"]))
            for ev in (TextDelta(text), Done("stop")):
                yield ev
            return
        who = self.kind_of(request)
        if who == "chat" and self.resume_first and not self.memo.get("resumed"):
            self.memo["resumed"] = True
            events = [ToolCall("c-resume", "resume", json.dumps({"worker_id": self.resume_first})), Done("tool_calls")]
        elif who == "chat":
            if msgs[-1].get("role") == "tool" and "Not resumed" not in str(msgs[-1].get("content")):
                said = str(msgs[-1].get("content") or "")
                self.run_said = said
                events = [TextDelta("이번 구매는 시작하지 못했어요: " + said[:300] if said.startswith("Not started") else "맡겼어요."),
                          Done("stop")]
            else:
                events = [ToolCall("c-delegate", "delegate", json.dumps({"task": "동행복권에서 로또6/45 자동 5게임(5,000원)을 구매한다.",
                                                                         **self.delegate}, ensure_ascii=False)), Done("tool_calls")]
        elif who == "handoff":
            events = [TextDelta("알려 드릴게요."), Done("stop")]
        else:
            first = min(i for i, m in enumerate(msgs) if m.get("role") == "user")
            self.briefs.setdefault(who, str(msgs[first].get("content") or ""))
            results = [str(m.get("content") or "") for m in msgs[first:] if m.get("role") == "tool"]
            self.results[who] = results
            step = (self.browser_job if who == "browser" else self.checkout_job)(results)
            if step is None:
                events = [TextDelta("."), Done("stop")]
            else:
                name, args = step
                if name == "hang":
                    self.memo["hung_at"] = len(results)
                    self.hung = True
                    await asyncio.Event().wait()   # the process dies here: nothing follows
                if name == "report":
                    self.reports[who] = args
                self.sent.append((who, name, dict(args)))
                if args.get("review_id") == "$review":
                    found = re.findall(r'"review_id": "((?:rv|pa)_[0-9a-f]+)"', " ".join(results))
                    args = {**args, "review_id": found[-1] if found else "rv_none"}
                events = [ToolCall(f"{who[0]}{len(results)}", name, json.dumps(args, ensure_ascii=False)), Done("tool_calls")]
        for ev in events:
            yield ev


# ------------------------------------------------------------------------------------------------ the run
async def replay(tmp_path, monkeypatch, browser_ctx, brain: Brain, *, confirm: str = "frame", site_rule: bool = False,
                 phone_card: bool = False, bought: bool = False, old_job: str = "", old_status: str = "needs_input",
                 old_by: str = "schedule", old_attempt: str = "", raise_total: bool = False, old_run: bool = False,
                 pad: int = 0, reuse: bool = False, pre_dialog: str = "", order_dialog: bool = True, retry_of_old: bool = False, regular_run: bool = False, restarts: int = 0, history_down: bool = False, old_nested: int = 0, manual_run: bool = False):
    """The whole scheduled run: the schedule (its purchase permission as the owner's: a .co.kr site, 5,000 KRW per time, a count of
    20, a monthly cap), its run delegating to a browser job, the payment specialist the app starts. Returns (cards, jobs, notification
    types, the permission row, the shop's charges)."""
    c, site = browser_ctx
    site.confirm, site.bought, site.raise_total = confirm, bought, raise_total
    site.history_down = history_down
    site.pad, site.reuse, site.pre_dialog, site.order_dialog = pad, reuse, pre_dialog, order_dialog

    async def connect():
        return await c.new_page()

    class ReplaySession(browser_mod.BrowserSession):
        def __init__(self, *a, **k):
            super().__init__(connect=connect, resolver=public)
    monkeypatch.setattr(server_mod, "BrowserSession", ReplaySession)
    app = create_app(Settings(token=TOKEN, provider="p", model="m", cdp_host="127.0.0.1", db_path=str(tmp_path / "a.db"), scheduler=False,
                              home_dir=str(tmp_path / "home"), browser_worker=True, work_cdp_host=""), stream_fn=brain)
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as cl:
        assert (await cl.put("/api/ai-consent", json={"accepted": True})).status_code == 200
        ctx = app.state.appctx
        s = ctx.schedules.create("주간 로또 구매", "동행복권에서 로또6/45 자동 5게임(5,000원)을 구매한다.", cron="0 12 * * 1", created_by="agent")
        g = ctx.schedule_grants.add_purchase(s["id"], SITE, WHAT, 5000, "KRW", max_count=20, monthly_cap=25000)
        if site_rule:   # the owner's saved "allow on this site" rule of 11-23 (approval_rules browser_action on the el. host); it stays
            ctx.store._run("INSERT INTO approval_rules(kind, site, created_at) VALUES('browser_action', ?, ?)", (EL, time.time()))
        if phone_card:   # the wallet as on the owner's server: a default card kept on the phone only (no server copy); made-up values
            ctx.store._run("INSERT INTO wallet_cards(id, label, brand, last4, exp_month, exp_year, holder, postal_code, created_at, auto_pay, "
                           "sealed, e2e_blob, e2e_alg, e2e_key_id, last_used, is_default) VALUES('c1', '생활비 카드', 'visa', '0000', 12, 2031, "
                           "'', '', ?, 0, NULL, 'blob', 'x', 'k', NULL, 1)", (time.time(),))
        if old_job:   # an older checkout job on this shop (last week's), waiting; started by this schedule or by the chat
            now = time.time()
            if old_attempt:   # its tab's pay attempt in the payment journal (made-up ids)
                ctx.store._run("INSERT INTO pay_attempts(id, approval_id, terms_id, owner, task, merchant_origin, state, created_at, updated_at) "
                               "VALUES(?,?,?,?,?,?,?,?,?)", ("pt_old", "pa_old", "tm_old", f"task:{old_job}", "1", f"https://{EL}",
                                                             old_attempt, now - 86400, now - 86400))
            ctx.store._run("INSERT INTO workers(id, kind, title, task, url, files, status, parent_task_id, parent_source, parent_cond, "
                           "parent_self_started, tab, created_at, updated_at, max_steps, deadline_at, minutes, token_cap) "
                           "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                           (old_job, "checkout", "Pay at the shop", "an older purchase", f"https://{WWW}/", "[]", old_status, None,
                            f"schedule:{s['id']}" if old_by == "schedule" else "chat", "", 0, f"task:{old_job}", now - 86400,
                            now - 86400, 100, 0, 0, 0))
        new_run = None
        if old_job and (old_run or retry_of_old or regular_run or manual_run):   # last week's run of this schedule (or, retry_of_old, the first run of THIS occurrence)
            then = time.time() - (600 if (retry_of_old or manual_run) else 7 * 86400)
            otid = int(ctx.store._run("INSERT INTO tasks(title, status, result, started_at) VALUES (?, 'done', 'ok', ?)", ("last week's run", then)).lastrowid)
            first = int(ctx.store._run("INSERT INTO schedule_runs(schedule_id, started_at, finished_at, status, result, task_id) VALUES (?,?,?,?,?,?)",
                                       (s["id"], then, then + 60, "failed", "", otid)).lastrowid)
            under = otid
            for i in range(old_nested):   # the job was started by a job of the run (the browser job, then the payment specialist it handed to...)
                under = int(ctx.store._run("INSERT INTO tasks(title, status, result, started_at, parent_id) VALUES (?, 'done', 'ok', ?, ?)",
                                           (f"job {i + 1} of the first try", then, under)).lastrowid)
            ctx.store._run("UPDATE workers SET parent_task_id = ? WHERE id = ?", (under, old_job))
            if manual_run:   # "run now": the scheduler decides which occurrence it joins (schedules.Scheduler.manual_try_of)
                new_run = ctx.schedules.add_run(s["id"], "running", try_of=ctx.scheduler.manual_try_of(s["id"]))
            elif retry_of_old or regular_run:   # this run's own row: the automatic try again (try_of = the occurrence's first run) or next week's
                new_run = ctx.schedules.add_run(s["id"], "running", try_of=first if retry_of_old else None)
        before = {"rules": ctx.store._all("SELECT kind, site FROM approval_rules"),
                  "schedule": ctx.store._all("SELECT * FROM schedules WHERE id = ?", (s["id"],))}
        cards: list[dict] = []

        async def watch():
            for p in (await cl.get("/api/approvals/pending")).json()["items"]:
                if p["approval_id"] not in {x["approval_id"] for x in cards}:
                    cards.append(p)
                    await cl.post(f"/api/approvals/{p['approval_id']}", json={"approve": False})
            jobs = ctx.workers.list(50, None, None)
            if brain.hung:   # the run stopped for good at its hang point: the test stops the server here
                return True
            return (any(j["kind"] == "checkout" for j in jobs) or brain.reports.get("browser")) and jobs and all(
                j["status"] not in ("running", "queued") for j in jobs)
        turn = ctx.start_turn("p", "m", [{"role": "system", "content": "x"}, {"role": "user", "content": s["prompt"]}], None,
                              source=f"schedule:{s['id']}", title=s["name"], unattended=True,
                              tools_=[t for t in ctx.tools if t.name in ("delegate", "resume")], max_steps=4, tool_scope=f"schedule:{s['id']}")
        if new_run is not None:
            turn.schedule_run = new_run   # as server.py does for a run the scheduler started
        await asyncio.wait_for(turn.ended.wait(), 20)
        await until(watch, tries=3000, pause=0.05)
        await asyncio.sleep(0.5)
        jobs = {j["id"]: ctx.workers._row(j["id"]) for j in ctx.workers.list(50, None, None)}
        brain.notifications = (await cl.get("/api/notifications")).json()["items"]
        notes = [n["type"] for n in brain.notifications]
        brain.untouched = {"rules": before["rules"] == ctx.store._all("SELECT kind, site FROM approval_rules"),
                           "schedule": before["schedule"] == ctx.store._all("SELECT * FROM schedules WHERE id = ?", (s["id"],))}
        brain.run_status = str((ctx.store._all("SELECT status FROM tasks WHERE id = ?", (turn.task_id,)) or [{"status": ""}])[0]["status"])
        result = (cards, jobs, notes, ctx.schedule_grants.get(g["id"]), list(site.charges))
    brain.notifications_after_restart = []
    for _ in range(restarts):   # the Kelo server started again on the same database, the same site and browser (p-pay-crash-after-press)
        brain.restarted = brain.hung or brain.restarted
        app = create_app(Settings(token=TOKEN, provider="p", model="m", cdp_host="127.0.0.1", db_path=str(tmp_path / "a.db"), scheduler=False,
                                  home_dir=str(tmp_path / "home"), browser_worker=True, work_cdp_host=""), stream_fn=brain)
        async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as cl:
            ctx = app.state.appctx

            async def settled() -> bool:
                return all(j["status"] not in ("running", "queued") for j in ctx.workers.list(50, None, None))
            await asyncio.sleep(0.5)
            await until(settled, tries=1200, pause=0.05)
            await asyncio.sleep(0.5)
            brain.notifications_after_restart.append((await cl.get("/api/notifications")).json()["items"])
            brain.jobs_after_restart = {j["id"]: ctx.workers._row(j["id"]) for j in ctx.workers.list(50, None, None)}
            brain.attempts_after_restart = ctx.store._all("SELECT * FROM pay_attempts ORDER BY created_at")
        result = (*result[:4], list(site.charges))
    return result


def said(brain: Brain) -> str:
    steps = [f"{who}:{name}" + (f"({args.get('outcome') or args.get('status') or ''})" if name in ("purchase_result", "checkout_review") else "")
             for who, name, args in brain.sent]
    return json.dumps({"steps": steps, "judged": brain.judged, "browser": [x[:240] for x in brain.results["browser"]],
                       "checkout": [x[:240] for x in brain.results["checkout"]]}, ensure_ascii=False, indent=1)


SETTLE_MARK = "An earlier attempt of this same scheduled run"   # what the refusal and the brief say (the model reads it)
BASE = {"전체메뉴": "", "구매/당첨 내역": "", "로또6/45": "", "확인": "", "구매하기": "pay"}


def no_card_one_payment(got, brain: Brain, expect_kinds: tuple | list = ("checkout",)) -> None:
    expect_kinds = sorted(expect_kinds)
    cards, jobs, notes, grant, charges = got
    assert cards == [], ([(x["name"], x.get("commit"), x.get("reason")) for x in cards], said(brain))
    assert "approval_waiting" not in notes and "purchase_unchecked" not in notes, (notes, said(brain))
    assert charges == [5000], said(brain)
    new = [r for r in jobs.values() if not r["id"].startswith("w0ld")]
    assert sorted(r["kind"] for r in new) == expect_kinds, said(brain)   # the run's ordered purchase: one job, one tab
    co = next(r for r in new if r["kind"] == "checkout")
    assert co["parent_source"].startswith("schedule:") and co["status"] == "done", said(brain)
    assert brain.reports.get("checkout", {}).get("status") == "done", said(brain)
    assert int(grant["uses"]) == 1, grant
    results = brain.results["checkout"]
    assert any("Pressed the recorded pay control" in x for x in results), said(brain)
    # the receipt as the page shows it (its 30-digit number) is checked at the first call: no card-number refusal, no second try
    assert [x for x in results if "looks like a card number" in x] == [], said(brain)
    assert sum("Checked: matches what was approved" in x for x in results) == 1, said(brain)


# ================================================================ the weekly run as the real site is: no card
async def test_the_ordered_weekly_purchase_ends_with_no_card(tmp_path, monkeypatch, browser_ctx):
    brain = Brain(dict(BASE))
    got = await replay(tmp_path, monkeypatch, browser_ctx, brain)
    no_card_one_payment(got, brain)
    assert any("(in a frame of the page)" in x for x in brain.results["checkout"]), said(brain)
    assert brain.amount_reads and "결제금액 5,000원" in brain.amount_reads[0]          # the second reading got the frame's text
    # the specialist's brief quotes what the schedule's permission covers, in the owner's words, and says the assignment's own steps
    # come first
    assert ORDERED_STEPS in brain.briefs["checkout"], brain.briefs["checkout"][:3000]   # history first, choosing, then paying
    assert f"covers only: '{WHAT}' on {SITE}" in brain.briefs["checkout"], brain.briefs["checkout"][:2000]


async def test_the_specialist_presses_the_buy_button_first(tmp_path, monkeypatch, browser_ctx):
    brain = Brain(dict(BASE), click_buy_first=True)
    got = await replay(tmp_path, monkeypatch, browser_ctx, brain)
    no_card_one_payment(got, brain)
    assert any(x.startswith(REFUSAL[:40]) for x in brain.results["checkout"]), said(brain)


async def test_a_ready_review_without_the_ref_then_with_it(tmp_path, monkeypatch, browser_ctx):
    """No total element, no form: the pin by structure finds no pay control and the answer asks for the ref; with it, pinned."""
    brain = Brain(dict(BASE), ready_without_ref=True)
    got = await replay(tmp_path, monkeypatch, browser_ctx, brain)
    no_card_one_payment(got, brain)
    assert any("No pay control was found" in x for x in brain.results["checkout"]), said(brain)


@pytest.mark.parametrize("confirm", ["page", "dialog"])
async def test_the_confirmation_as_a_layer_of_the_page_or_a_browser_dialog(tmp_path, monkeypatch, browser_ctx, confirm):
    brain = Brain(dict(BASE))
    no_card_one_payment(await replay(tmp_path, monkeypatch, browser_ctx, brain, confirm=confirm), brain)


async def test_a_confirmation_judged_pay_is_pressed_inside_checkout_submit(tmp_path, monkeypatch, browser_ctx):
    """The page's own confirmation layer (its own judge key) judged "pay": new on the page after the press, so checkout_submit presses it as
    part of the approved payment (before: the approval's window let a plain click through; the intent, no card and one charge, is the same)."""
    brain = Brain({**BASE, "/game/TotalGame.jsp|확인": "pay"})
    no_card_one_payment(await replay(tmp_path, monkeypatch, browser_ctx, brain, confirm="page"), brain)
    # The layer's OK is answered by the ORDER judge now (Revision 1): asked whether it confirms the approved order, with the layer's text and
    # the approved items and total; it says this_order. The step judge is not asked about it.
    layer = [r for r in brain.order_requests if "구매하시겠습니까" in str(r.get("page_part_text")) and r["control"]["name"] == "확인"]
    assert layer and brain.order_answer(layer[0]) == "this_order" and layer[0]["approved_order"]["total"] == "5,000 KRW", brain.order_requests
    assert ("/game/TotalGame.jsp", "input", "확인", "pay") not in brain.judged


async def test_the_quantity_ok_judged_apply_with_the_saved_site_rule_buys_once(tmp_path, monkeypatch, browser_ctx):
    """p-repeat-guard-handover: the number 확인 judged "apply" (covered by the owner's saved el. rule). Before: a browser job pressed it,
    the payment specialist pressed it again in its own tab and the repeat guard refused that ("Not run: this same click"): no lines,
    no purchase, no card. Now the run's ordered purchase is one checkout job in one tab: pressed once, one purchase, no card."""
    brain = Brain({**BASE, "확인": "apply"})
    no_card_one_payment(await replay(tmp_path, monkeypatch, browser_ctx, brain, site_rule=True), brain)
    assert not any("this same click" in x for x in brain.results["checkout"]), said(brain)


async def test_the_history_already_shows_this_round_so_the_run_buys_nothing(tmp_path, monkeypatch, browser_ctx):
    """The specialist follows its brief: the site's purchase history (looked at first) shows this week's round already bought, so it
    reports that and does not pay: no card, no payment, no review, the permission unused, the job done."""
    brain = Brain(dict(BASE))
    cards, jobs, notes, grant, charges = await replay(tmp_path, monkeypatch, browser_ctx, brain, bought=True)
    assert cards == [] and charges == [] and int(grant["uses"]) == 0, said(brain)
    assert "approval_waiting" not in notes and "purchase_unchecked" not in notes, notes
    assert [r["kind"] for r in jobs.values()] == ["checkout"] and next(iter(jobs.values()))["status"] == "done", said(brain)
    assert not any(x.startswith('{"status"') or "review_id" in x for x in brain.results["checkout"]), said(brain)   # no checkout_review
    assert "이미" in brain.reports["checkout"]["summary"]


def _notice(brain: Brain) -> dict:
    found = [n for n in brain.notifications if n.get("type") == "task_failed"]
    return found[0] if found else {}


async def test_an_older_payment_job_another_starter_left_open_is_reported_and_notified(tmp_path, monkeypatch, browser_ctx):
    """An older checkout job on the shop that the chat started (not this schedule) is still open: the run's hand-over is refused at once
    with the report line (never "resume" it), nothing new starts, the run ends, and the owner gets the urgent notice naming the job, on
    the failed-task notice path, whatever the run's summary says. No card, no payment."""
    brain = Brain(dict(BASE))
    cards, jobs, notes, grant, charges = await replay(tmp_path, monkeypatch, browser_ctx, brain, old_job="w0ld01", old_by="chat")
    assert cards == [] and charges == [] and int(grant["uses"]) == 0, said(brain)
    assert list(jobs) == ["w0ld01"] and jobs["w0ld01"]["status"] == "needs_input", jobs            # nothing new, the old one untouched
    assert brain.run_said == OPEN_CHECKOUT_REPORT.format(job="w0ld01", title="Pay at the shop", host=SITE), brain.run_said
    assert brain.run_status == "done", brain.run_status                                             # the run ended: no hang
    note = _notice(brain)
    body = str(note.get("body"))
    assert note.get("urgent") and '"Pay at the shop"' in body and "w0ld0" not in body, brain.notifications


@pytest.mark.parametrize("status", ["needs_input", "interrupted", "blocked"])
async def test_last_weeks_waiting_job_that_never_paid_is_closed_and_this_week_buys(tmp_path, monkeypatch, browser_ctx, status):
    """Last week's checkout job of THIS schedule only waits and its tab never pressed a pay control (no attempt in the payment journal):
    this week's run closes it as not placed and buys with no card."""
    from assistant.workers import CLOSED_NOT_PLACED
    brain = Brain(dict(BASE))
    got = await replay(tmp_path, monkeypatch, browser_ctx, brain, old_job="w0ld02", old_status=status)
    no_card_one_payment(got, brain)
    old = got[1]["w0ld02"]
    assert old["status"] == "stopped" and old["error"] == CLOSED_NOT_PLACED, old
    assert _notice(brain) == {}, brain.notifications


@pytest.mark.parametrize("attempt", ["unknown", "pressed", "placed"])
async def test_last_weeks_job_with_a_press_keeps_blocking_and_the_owner_is_told(tmp_path, monkeypatch, browser_ctx, attempt):
    """Last week's job of this schedule pressed a pay control (an attempt pressed, unknown or placed in the journal): this week's run
    does not buy, the job stays as it is, the run reports it and the owner gets the urgent notice naming the job."""
    brain = Brain(dict(BASE))
    cards, jobs, notes, grant, charges = await replay(tmp_path, monkeypatch, browser_ctx, brain, old_job="w0ld03", old_attempt=attempt)
    assert cards == [] and charges == [] and list(jobs) == ["w0ld03"] and jobs["w0ld03"]["status"] == "needs_input", said(brain)
    assert brain.run_said == OPEN_CHECKOUT_REPORT.format(job="w0ld03", title="Pay at the shop", host=SITE)
    note = _notice(brain)
    body = str(note.get("body"))
    assert note.get("urgent") and '"Pay at the shop"' in body and "w0ld0" not in body, brain.notifications


@pytest.mark.parametrize("kind", ["checkout", "general"])
async def test_the_run_delegating_the_purchase_as_checkout_or_general_gets_the_same_one_job(tmp_path, monkeypatch, browser_ctx, kind):
    """The scheduled run hands the ordered purchase over with kind checkout (or general) itself: the same one checkout job with the
    permission's cover line and ORDERED_STEPS in its brief."""
    brain = Brain(dict(BASE))
    brain.delegate = {"kind": kind, "url": f"https://{WWW}/main"}
    no_card_one_payment(await replay(tmp_path, monkeypatch, browser_ctx, brain), brain)
    assert ORDERED_STEPS in brain.briefs["checkout"] and f"covers only: '{WHAT}'" in brain.briefs["checkout"]


async def test_a_delegate_with_no_url_keeps_the_older_two_job_path(tmp_path, monkeypatch, browser_ctx):
    """Pin: with no url the site is not known, so there is no conversion: a browser job finds and the app hands the checkout over
    (the older path); with the judge's expected answers it still ends with one purchase and no card."""
    brain = Brain(dict(BASE))
    brain.delegate = {"kind": "browser"}
    no_card_one_payment(await replay(tmp_path, monkeypatch, browser_ctx, brain), brain, expect_kinds=("browser", "checkout"))
    assert ORDERED_STEPS not in brain.briefs["checkout"]


# ================================================================ asked in the replay of 11-27, no card now
async def test_no_payment_way_named_and_a_phone_only_default_card(tmp_path, monkeypatch, browser_ctx):
    """The review names no payment way and the wallet's default card is kept on the phone only (as on the owner's server). Before:
    the purchase judge took that card as a guess and asked for the phone (phone_needed card). Now the review asks the model to name
    the payment way; it names the site's balance; no card."""
    brain = Brain(dict(BASE), payment_method=False)
    got = await replay(tmp_path, monkeypatch, browser_ctx, brain, phone_card=True)
    no_card_one_payment(got, brain)
    assert any("name how this order is paid" in x for x in brain.results["checkout"]), said(brain)


@pytest.mark.parametrize("name", ["로또6/45", "확인"])
async def test_one_lost_judge_answer_is_asked_again_with_no_card(tmp_path, monkeypatch, browser_ctx, name):
    """The judge's first answer for the home game button / the number 확인 is lost (prose); the same request once more gets a verdict."""
    brain = Brain(dict(BASE), lose={name: 1})
    no_card_one_payment(await replay(tmp_path, monkeypatch, browser_ctx, brain), brain)
    asked = [j for j in brain.judged if j[2] == name]
    # two requests for the number 확인 / the game button (the lost one, then the verdict, which is remembered). Since Revision 1 the
    # confirmation layer's OK is no longer a step-judge request: it is an ORDER-judge request (brain.order_requests). The step judge
    # is asked for no later 확인 (p-pay-direct-click, changed-test list of the merge).
    assert [j[3] for j in asked][:2] == [LOST, BASE[name]], asked
    assert [j[3] for j in asked][2:] == [], asked
    if name == "확인":
        assert any("구매하시겠습니까" in str(r.get("page_part_text")) for r in brain.order_requests), brain.order_requests


# ================================================================ still asks (pins)
async def test_a_judge_that_never_answers_still_asks(tmp_path, monkeypatch, browser_ctx):
    """No verdict after the second request, every time: "unknown", which always asks (owner's rule; the saved site rule does not cover
    it)."""
    brain = Brain({**BASE, "로또6/45": LOST})
    cards, jobs, notes, grant, charges = await replay(tmp_path, monkeypatch, browser_ctx, brain, site_rule=True)
    assert [(x["name"], x.get("commit")) for x in cards][:1] == [("browser_click", "unknown")], said(brain)
    assert charges == []


async def test_an_english_only_summary_of_the_same_order_still_asks(tmp_path, monkeypatch, browser_ctx):
    """Pins the permission's item rule as it is: a word of the owner's item ("로또6/45 자동 5게임") must be in the order's lines or
    shop name. The same order written only in English shares none of them, so the permission does not cover it: the payment card."""
    brain = Brain(dict(BASE), lines=EN_LINES, merchant="Donghaeng Lottery")
    cards, jobs, notes, grant, charges = await replay(tmp_path, monkeypatch, browser_ctx, brain)
    assert [(x["name"], x.get("reason")) for x in cards] == [("checkout_review", "task_other_item")], said(brain)
    assert charges == [] and int(grant["uses"]) == 0


async def test_another_product_on_the_same_site_still_asks(tmp_path, monkeypatch, browser_ctx):
    brain = Brain(dict(BASE), lines=OTHER_LINES)
    cards, jobs, notes, grant, charges = await replay(tmp_path, monkeypatch, browser_ctx, brain)
    assert [(x["name"], x.get("reason")) for x in cards] == [("checkout_review", "task_other_item")], said(brain)
    assert charges == [] and int(grant["uses"]) == 0


# ================================================================ p-pay-direct-click: checkout_submit carries the payment through the confirm step
def after_submit(brain: Brain) -> list[tuple[str, str, dict]]:
    steps = [x for x in brain.sent if x[0] == "checkout"]
    first = next(i for i, x in enumerate(steps) if x[1] == "checkout_submit")
    return steps[first + 1:]


@pytest.mark.parametrize("confirm", ["frame", "page", "dialog"])
async def test_the_purchase_goes_through_checkout_submit_alone(tmp_path, monkeypatch, browser_ctx, confirm):
    """The real site asks to confirm after the pay press (a layer in its frame, a layer of the page, a native dialog). The one approved
    checkout_submit carries it through: no card, one charge, and no plain click, no second submit after it."""
    brain = Brain(dict(BASE))
    got = await replay(tmp_path, monkeypatch, browser_ctx, brain, confirm=confirm)
    no_card_one_payment(got, brain)
    later = [x[1] for x in after_submit(brain)]
    assert not [n for n in later if n in ("browser_click", "browser_click_at", "browser_type", "browser_drag", "checkout_submit")], later
    if confirm != "dialog":
        assert any("as part of the same approved payment" in x for x in brain.results["checkout"]), said(brain)


@pytest.mark.parametrize("confirm", ["frame", "page"])
async def test_a_confirm_step_the_judge_cannot_read_is_named_and_the_run_passes_its_ref(tmp_path, monkeypatch, browser_ctx, confirm):
    """The judge gives no verdict for the layer's OK: checkout_submit presses nothing more and names what came up. The run reads the page
    several times (a long run) before it passes the OK's ref to checkout_submit, which presses it as part of the same approved payment (no
    judge needed: newness and the amount decide). With the digest in effect, every reading in between names the open confirmation again,
    with a ref; one charge."""
    brain = Brain(dict(BASE), layer_kind=LOST, reads_before_ref=3)
    got = await replay(tmp_path, monkeypatch, browser_ctx, brain, confirm=confirm)
    no_card_one_payment(got, brain)
    sent = [x for x in brain.sent if x[0] == "checkout" and x[1] == "checkout_submit"]
    assert len(sent) == 2 and "ref" not in sent[0][2] and sent[1][2].get("ref"), sent
    notes = [x for x in brain.results["browser"] + brain.results["checkout"] if "Its confirmation is still open" in x]
    assert notes and "checkout_submit(review_id='pa_" in notes[-1], said(brain)   # the newest reading holds the note whole (older readings are digested)
    assert any(sent[1][2]["ref"] in x for x in notes), said(brain)
    after = brain.results["checkout"]
    done = next(i for i, x in enumerate(after) if "Pressed the control you named" in x)
    assert not any("Its confirmation is still open" in x for x in after[done + 1:]), said(brain)   # the answer's own result: no note


@pytest.mark.parametrize("answer", [False, True], ids=["dismiss", "answer"])
async def test_a_native_confirm_the_judge_cannot_read_is_answered_by_the_press_with_one_charge(tmp_path, monkeypatch, browser_ctx, answer):
    """The dialog shape of an unreadable confirm pop-up (no verdict from the order judge). The switch confirm_step.ANSWER_UNREADABLE_POP_UP
    decides it, in one place (owner, item 37, asked 2026-12-01; default dismiss-and-tell until he answers).
    answer=True (the other outcome): the press answers the pop-up as the one answer of the approval; nothing is left awaiting; one charge, unasked.
    answer=False (the default): the pop-up is dismissed, nothing is charged, and the owner is told that the pop-up could not be judged and
    what it said (the owner can then buy by hand)."""
    from assistant.tools import confirm_step
    from assistant import turn_engine
    monkeypatch.setattr(confirm_step, "ANSWER_UNREADABLE_POP_UP", answer)
    told: list[str] = []
    real_notice = turn_engine.payment_notice
    monkeypatch.setattr(turn_engine, "payment_notice", lambda paid: told.append(real_notice(paid)) or told[-1])
    brain = Brain(dict(BASE), layer_kind=LOST, reads_before_ref=3)
    got = await replay(tmp_path, monkeypatch, browser_ctx, brain, confirm="dialog")
    if answer:
        no_card_one_payment(got, brain)   # reverted: the same expectation as every purchase (no purchase_unchecked)
        assert "purchase_popup" in got[2], (got[2], said(brain))   # the owner is told what the pop-up said: its own type
        assert not any("Its confirmation is still open" in x for x in brain.results["browser"] + brain.results["checkout"]), said(brain)
        # the owner is still told what the pop-up said, without the run having been stopped
        assert any("could not judge" in t and "accepted it" in t and "구매하시겠습니까" in t for t in told), told
    else:
        cards, jobs, notes, grant, charges = got
        assert cards == [] and charges == [], (cards, charges, said(brain))
        assert "purchase_popup" in notes, (notes, said(brain))
        assert any("could not judge" in t and "구매하시겠습니까" in t for t in told), told


async def test_a_confirm_layer_with_a_higher_total_than_approved_is_not_pressed(tmp_path, monkeypatch, browser_ctx):
    brain = Brain(dict(BASE))
    cards, jobs, notes, grant, charges = await replay(tmp_path, monkeypatch, browser_ctx, brain, raise_total=True)
    assert charges == [], said(brain)
    assert any("Nothing more was pressed" in x and "approved total" in x for x in brain.results["checkout"]), said(brain)   # the page no longer shows what was approved


# ---- the closing: after checkout_submit pressed an approved payment, a plain step never presses a control that pays for it
async def test_a_plain_click_on_the_confirm_after_the_press_is_refused_and_the_run_buys_through_checkout_submit(tmp_path, monkeypatch, browser_ctx):
    """The judge could not read the layer's OK, so checkout_submit named it and waited. The run then clicks it plainly (the 11-30 turn that
    paid with no card): refused, with the way named; the run passes the ref and buys once. No card."""
    brain = Brain(dict(BASE), layer_kind=LOST, plain_confirm=True)
    got = await replay(tmp_path, monkeypatch, browser_ctx, brain)
    no_card_one_payment(got, brain)
    assert any("never by a plain click" in x and "checkout_submit(review_id=" in x for x in brain.results["checkout"]), said(brain)


async def test_a_plain_click_on_the_confirm_is_refused_when_checkout_submit_stopped_because_the_page_no_longer_matches(tmp_path, monkeypatch, browser_ctx):
    brain = Brain(dict(BASE), plain_only=True)
    cards, jobs, notes, grant, charges = await replay(tmp_path, monkeypatch, browser_ctx, brain, raise_total=True)
    assert charges == [], said(brain)
    assert any("never by a plain click" in x for x in brain.results["checkout"]), said(brain)


async def test_the_press_record_outlives_the_purchase_windows_time(tmp_path, monkeypatch, browser_ctx):
    """The 180 s / 4-click window (OPEN, unsourced) is over; the plain click on the awaiting confirm is still refused, not passed."""
    monkeypatch.setattr(browser_mod.BrowserSession, "purchase_active", lambda self, host=None: False)
    brain = Brain(dict(BASE), layer_kind=LOST, plain_confirm=True)
    got = await replay(tmp_path, monkeypatch, browser_ctx, brain)
    assert got[4] != [5000] or any("never by a plain click" in x for x in brain.results["checkout"]), said(brain)
    assert any("never by a plain click" in x for x in brain.results["checkout"]), said(brain)


async def test_asking_for_the_approval_again_after_the_press_says_the_payment_is_already_pressed(tmp_path, monkeypatch, browser_ctx):
    brain = Brain(dict(BASE), layer_kind=LOST, ready_again=True)
    got = await replay(tmp_path, monkeypatch, browser_ctx, brain)
    no_card_one_payment(got, brain)
    assert any("already approved and pressed" in x and "ref=" in x for x in brain.results["checkout"]), said(brain)


async def test_a_control_the_judge_calls_not_paying_is_refused_while_the_confirmation_is_open(tmp_path, monkeypatch, browser_ctx):
    """Kelo Bot RQ2: no plain click on any control of the open confirmation, OK or Cancel, whatever the judge says of it. The layer's OK is
    judged "" (not paying) and has no order verdict: a plain click on it is refused (CONTINUE_WITH_SUBMIT, the way named) and charges
    nothing; the one charge comes from the run's ref press, never from the click. Backing out (no ref) is the run's report."""
    brain = Brain(dict(BASE), layer_kind="", plain_confirm=True, order_answers={"확인": LOST})   # no order verdict: the confirmation stays open, the run clicks it plainly
    cards, jobs, notes, grant, charges = await replay(tmp_path, monkeypatch, browser_ctx, brain)
    assert any("never by a plain click" in x for x in brain.results["checkout"]), said(brain)   # the plain click on the OK: refused, by structure
    assert charges == [5000] and cards == [], (charges, cards)                                  # the run then passes the ref: one charge, no card


def test_the_new_texts_name_no_site_and_no_language_word():
    from assistant.tools import checkout
    for text in (checkout.CONTINUE_WITH_SUBMIT, checkout.CONFIRM_AWAITING, checkout.CONFIRM_CARRIED, checkout.CONFIRM_STOPPED, checkout.CONFIRM_GONE,
                 checkout.CONFIRM_NOT_NEW, checkout.CONFIRM_UNKNOWN, checkout.CONFIRM_NOT_OPENED, checkout.ONE_PAYMENT):
        assert not any(w in text.lower() for w in ("ticketshop", "dhlottery", "lotto", "lottery", "확인", "구매")), text


# ---- p-schedule-resume-old-job: this week's run starts its own job; last week's job is not resumed by it
@pytest.mark.parametrize("status", ["done", "failed"])
async def test_a_new_run_that_tries_to_resume_last_weeks_job_is_refused_starts_its_own_job_and_buys(tmp_path, monkeypatch, browser_ctx, status):
    """The 11-30 run resumed last week's job (the model's choice, three of three times). Now the code refuses it and the run delegates its own
    job: it BUYS with no card, once, in a NEW checkout job; last week's job is untouched."""
    brain = Brain(dict(BASE), resume_first="w0ld05")
    got = await replay(tmp_path, monkeypatch, browser_ctx, brain, old_job="w0ld05", old_status=status, old_run=True)
    no_card_one_payment(got, brain)
    assert got[1]["w0ld05"]["status"] == status, got[1]["w0ld05"]
    assert brain.memo.get("resumed") and brain.run_said != "", said(brain)


async def test_a_timeout_on_the_network_cannot_end_or_ask_the_scheduled_purchase_differently(tmp_path, monkeypatch, browser_ctx):
    """Kelo Bot Q3 (p-keyring-dns-vs-refused): a request that times out or is reset becomes NotReached, a NetGuardError with the same
    text. The scheduled purchase's run must not reach netguard at all, so such a failure cannot end it or change its card. Every
    netguard request the run makes is recorded and answered with a timeout here; the run still ends with no card and one payment."""
    from assistant import netguard

    calls: list[str] = []

    async def timed_out(*a, **k):
        calls.append("fetch")
        raise netguard.NotReached("the request timed out; if it was a write, check the state before retrying")

    async def unresolved(*a, **k):
        calls.append("resolve")
        raise netguard.NameUnresolved("could not resolve 'x'")

    monkeypatch.setattr(netguard, "fetch", timed_out)
    monkeypatch.setattr(netguard, "resolve_public", unresolved)
    brain = Brain(dict(BASE))
    got = await replay(tmp_path, monkeypatch, browser_ctx, brain)
    assert calls == []
    no_card_one_payment(got, brain)


# ================================================================ p-pay-crash-after-press: one purchase per occurrence of a schedule
# The first run of an occurrence pressed a pay control and its checkout job ENDED (failed / done / stopped); the automatic try again of the
# SAME occurrence is a new root task on a new tab. The schedule's standing permission covered it again (finding ii: a second purchase with
# no card). Whether the order went in is the model's reading of the shop's page (purchase_result); code only holds the gate.
@pytest.mark.parametrize("status", ["failed", "done", "stopped"])
@pytest.mark.parametrize("attempt", ["pressed", "unknown", "placed"])
async def test_the_try_again_of_an_occurrence_that_pressed_does_not_buy_again(tmp_path, monkeypatch, browser_ctx, status, attempt):
    """T9 (finding ii). The first try of this occurrence pressed (an attempt pressed / unknown / placed on its tab) and its job ended; the
    try again is not covered by the standing permission: no press. A card, if one is asked, says task_again; the harness denies it."""
    brain = Brain(dict(BASE))
    cards, jobs, notes, grant, charges = await replay(tmp_path, monkeypatch, browser_ctx, brain, old_job="w0ld09", old_status=status,
                                                      old_attempt=attempt, retry_of_old=True)
    assert charges == [], said(brain)
    assert int(grant["uses"]) == 0, grant
    assert [c.get("reason") for c in cards if c.get("reason")] == ["task_again"] * len([c for c in cards if c.get("reason")]), cards


async def test_next_weeks_occurrence_buys_with_no_card_after_last_weeks_placed_one(tmp_path, monkeypatch, browser_ctx):
    """T10 guard. Last week's job is done with a placed attempt; this week is another occurrence (a regular run): bought, no card."""
    brain = Brain(dict(BASE))
    got = await replay(tmp_path, monkeypatch, browser_ctx, brain, old_job="w0ld10", old_status="done", old_attempt="placed", regular_run=True)
    no_card_one_payment(got, brain)


async def test_a_try_again_whose_first_attempt_was_not_placed_buys_with_no_card(tmp_path, monkeypatch, browser_ctx):
    """T11 guard. Nothing was ordered by the first try (its attempt is not_placed): the occurrence's purchase is still open."""
    brain = Brain(dict(BASE))
    got = await replay(tmp_path, monkeypatch, browser_ctx, brain, old_job="w0ld11", old_status="failed", old_attempt="not_placed", retry_of_old=True)
    no_card_one_payment(got, brain)


def _states(brain: Brain, tmp_path) -> str:
    import sqlite3
    db = sqlite3.connect(str(tmp_path / "a.db"))
    try:
        return str(db.execute("SELECT state FROM pay_attempts WHERE id = 'pt_old'").fetchone()[0])
    finally:
        db.close()


@pytest.mark.parametrize("attempt", ["reserved", "pressed", "unknown"])
async def test_the_job_settles_the_older_attempt_placed_and_nothing_is_bought_or_asked(tmp_path, monkeypatch, browser_ctx, attempt):
    """Decision 4, placed. The try again's job FIRST reads the shop's history and records purchase_result placed for the older attempt:
    the occurrence is done. Nothing is pressed, NO approval card and no question, and the grant, the site rule and the schedule row are
    untouched."""
    brain = Brain(dict(BASE), settle_first="placed")
    cards, jobs, notes, grant, charges = await replay(tmp_path, monkeypatch, browser_ctx, brain, old_job="w0ld12", old_status="failed",
                                                      old_attempt=attempt, retry_of_old=True, site_rule=True)
    assert cards == [] and charges == [], (cards, said(brain))
    assert "approval_waiting" not in notes, notes
    assert int(grant["uses"]) == 0 and not grant.get("last_used"), grant
    assert brain.untouched == {"rules": True, "schedule": True}, brain.untouched
    assert _states(brain, tmp_path) == "placed"
    assert any("Recorded: the order was placed" in x for x in brain.results["checkout"]), said(brain)


@pytest.mark.parametrize("attempt", ["reserved", "pressed", "unknown"])
async def test_the_job_settles_the_older_attempt_not_placed_and_the_standing_grant_buys_once_with_no_card(tmp_path, monkeypatch, browser_ctx, attempt):
    """Decision 4, not_placed. The older attempt is recorded not_placed (nothing was ordered): the standing grant covers the purchase as
    on a normal run. NO card, no question; exactly one press for the occurrence; site rule and schedule row untouched."""
    brain = Brain(dict(BASE), settle_first="not_placed")
    cards, jobs, notes, grant, charges = await replay(tmp_path, monkeypatch, browser_ctx, brain, old_job="w0ld13", old_status="failed",
                                                      old_attempt=attempt, retry_of_old=True, site_rule=True)
    assert cards == [], (cards, said(brain))
    assert "approval_waiting" not in notes and "purchase_unchecked" not in notes, notes
    assert charges == [5000], said(brain)
    assert int(grant["uses"]) == 1, grant
    assert brain.untouched == {"rules": True, "schedule": True}, brain.untouched
    assert _states(brain, tmp_path) == "not_placed"


@pytest.mark.parametrize("settle", ["unknown"])
@pytest.mark.parametrize("attempt", ["reserved", "pressed", "unknown"])
async def test_an_older_attempt_nobody_could_settle_is_not_covered_by_the_standing_grant(tmp_path, monkeypatch, browser_ctx, attempt, settle):
    """Decision 4, unsettled (the model cannot tell from the site, or never looked): the standing grant does not cover a second press. The
    owner is asked with the card (task_again; the owner's answer of 2026-12-02), which the harness denies: no press."""
    brain = Brain(dict(BASE), settle_first=settle)
    cards, jobs, notes, grant, charges = await replay(tmp_path, monkeypatch, browser_ctx, brain, old_job="w0ld14", old_status="failed",
                                                      old_attempt=attempt, retry_of_old=True)
    assert charges == [], said(brain)
    assert cards and {c.get("reason") for c in cards} == {"task_unsettled"}, (cards, said(brain))
    assert int(grant["uses"]) == 0, grant
    # the scripted run goes on after the denied card and ends with its own purchase_result placed; with no open attempt of its own tab that
    # records the model's reading on the older attempt of the occurrence. Never not_placed: nothing here said the order was not placed.
    assert _states(brain, tmp_path) != "not_placed"



# ================================================================ p-pay-crash-after-press: the restart after the press (T6, T12)
def _unchecked(notes: list[dict]) -> list[dict]:
    return [n for n in notes if n.get("type") == "purchase_unchecked"]


async def test_t6_a_press_told_at_the_end_of_its_run_is_not_told_again_by_a_restart(tmp_path, monkeypatch, browser_ctx):
    """T6 (guard against the end-of-task mark being lost). The run presses through checkout_submit and ends without purchase_result: its end
    tells the owner once (purchase_unchecked). A restart on the same database tells nothing more."""
    brain = Brain(dict(BASE), no_receipt=True)
    cards, jobs, notes, grant, charges = await replay(tmp_path, monkeypatch, browser_ctx, brain, restarts=1)
    assert charges == [5000], said(brain)
    assert len(_unchecked(brain.notifications)) == 1, (notes, said(brain))
    assert len(_unchecked(brain.notifications_after_restart[0])) == 1, brain.notifications_after_restart[0]
    # the end of the task marked its journal row told (what a restart reads); the job ended, so the mark is the only thing that tells
    # a later restart apart from a cut job's row
    assert [r["told_at"] is not None for r in brain.attempts_after_restart] == [True], brain.attempts_after_restart


async def test_t12_the_server_stops_right_after_the_press_and_the_job_goes_on_after_the_restart(tmp_path, monkeypatch, browser_ctx):
    """T12. The specialist's run stops right after checkout_submit returned (no purchase_result) and the Kelo server stops with the job
    running. The second start tells the owner once (the press_unconfirmed line); the picked-up job reads the shop's page and records placed
    (the record-lost branch); the shop was charged once; a third start tells nothing new."""
    brain = Brain(dict(BASE), hang_after_submit=True)
    cards, jobs, notes, grant, charges = await replay(tmp_path, monkeypatch, browser_ctx, brain, restarts=2)
    assert brain.hung and charges == [5000], said(brain)
    after = brain.notifications_after_restart
    told = _unchecked(after[0])
    assert len(told) == 1 and "could not confirm that the order went through" in told[0]["body"] and "5,000 KRW" in told[0]["body"], after[0]
    assert [r["state"] for r in brain.attempts_after_restart] == ["placed"], brain.attempts_after_restart
    assert len(_unchecked(after[1])) == 1, after[1]
    assert any(r["status"] == "done" for r in brain.jobs_after_restart.values()), brain.jobs_after_restart



# ================================================================ the retry settles the earlier attempt because the PRODUCT tells it to
# The Brain below does NOT know settle_first: it follows the tool results (and nothing else). The fake shop's purchase history in each case:
#   placed      the shop booked the pressed order and its history lists this round (제 1300회, 자동 5게임, 5,000원)
#   not_placed  the shop did not book it and its history shows nothing ("조회 결과가 없습니다")
#   cannot tell the history page cannot be read (an error page): the model cannot tell from the site
def _earlier(brain: Brain) -> str:
    return " ".join(brain.results["checkout"])


@pytest.mark.parametrize("attempt", ["pressed", "unknown"])
async def test_p1_pressed_and_booked_the_history_shows_it_settles_placed_nothing_bought_no_card(tmp_path, monkeypatch, browser_ctx, attempt):
    """History shows the round. The review is refused with the instruction to settle; the model reads the history, records placed; nothing is
    bought, no card, no question; grant, site rule and schedule row untouched."""
    brain = Brain(dict(BASE), reactive=True)
    cards, jobs, notes, grant, charges = await replay(tmp_path, monkeypatch, browser_ctx, brain, old_job="w0ld21", old_status="failed",
                                                      old_attempt=attempt, retry_of_old=True, site_rule=True, bought=True)
    assert cards == [] and charges == [], (cards, said(brain))
    assert "approval_waiting" not in notes, notes
    assert SETTLE_MARK in _earlier(brain), said(brain)
    assert int(grant["uses"]) == 0 and not grant.get("last_used"), grant
    assert brain.untouched == {"rules": True, "schedule": True}, brain.untouched
    assert _states(brain, tmp_path) == "placed"


@pytest.mark.parametrize("attempt", ["pressed", "unknown"])
async def test_p1_pressed_not_booked_the_history_is_empty_settles_not_placed_buys_once_no_card(tmp_path, monkeypatch, browser_ctx, attempt):
    """History shows nothing. Same refusal, the model records not_placed, then the standing grant covers the purchase: one press, no card."""
    brain = Brain(dict(BASE), reactive=True)
    cards, jobs, notes, grant, charges = await replay(tmp_path, monkeypatch, browser_ctx, brain, old_job="w0ld22", old_status="failed",
                                                      old_attempt=attempt, retry_of_old=True, site_rule=True)
    assert cards == [], (cards, said(brain))
    assert "approval_waiting" not in notes and "purchase_unchecked" not in notes, notes
    assert charges == [5000], said(brain)
    assert SETTLE_MARK in _earlier(brain), said(brain)
    assert int(grant["uses"]) == 1, grant
    assert brain.untouched == {"rules": True, "schedule": True}, brain.untouched
    assert _states(brain, tmp_path) == "not_placed"


@pytest.mark.parametrize("attempt", ["pressed", "unknown"])
async def test_p1_the_history_cannot_be_read_the_recorded_cannot_tell_raises_the_one_card(tmp_path, monkeypatch, browser_ctx, attempt):
    """The history page cannot be read: the model records unknown (cannot tell). Only after that outcome is recorded is the owner asked: one
    card (task_again), denied by the harness: nothing bought."""
    brain = Brain(dict(BASE), reactive=True)
    cards, jobs, notes, grant, charges = await replay(tmp_path, monkeypatch, browser_ctx, brain, old_job="w0ld23", old_status="failed",
                                                      old_attempt=attempt, retry_of_old=True, history_down=True)
    assert len(cards) == 1 and cards[0].get("reason") == "task_unsettled", (cards, said(brain))
    assert charges == [], said(brain)
    import sqlite3
    db = sqlite3.connect(str(tmp_path / "a.db"))
    try:
        state, looked = db.execute("SELECT state, looked_at FROM pay_attempts WHERE id = 'pt_old'").fetchone()
    finally:
        db.close()
    assert state == "unknown" and looked is not None, (state, looked, " > ".join(json.loads(said(brain))["steps"][-12:]))


async def test_p1_before_a_recorded_outcome_the_refusal_comes_not_the_card(tmp_path, monkeypatch, browser_ctx):
    """A model that never looks (scripted: it does the ordinary steps and never calls purchase_result first): the review is refused with the
    instruction to settle the earlier attempt; no card is raised for the mere absence of a result, and nothing is bought."""
    brain = Brain(dict(BASE))
    cards, jobs, notes, grant, charges = await replay(tmp_path, monkeypatch, browser_ctx, brain, old_job="w0ld24", old_status="failed",
                                                      old_attempt="pressed", retry_of_old=True)
    assert cards == [] and charges == [], (cards, said(brain))
    assert SETTLE_MARK in _earlier(brain) and "purchase_result" in _earlier(brain), said(brain)


async def test_p1_the_brief_of_the_retry_names_the_open_earlier_attempt(tmp_path, monkeypatch, browser_ctx):
    """(a) The retry's checkout brief says an earlier attempt of this run is open (the shop, the amount, when) and to read the shop's own order
    history or confirmation first and record purchase_result."""
    brain = Brain(dict(BASE), reactive=True)
    await replay(tmp_path, monkeypatch, browser_ctx, brain, old_job="w0ld25", old_status="failed", old_attempt="pressed", retry_of_old=True)
    brief = brain.briefs["checkout"]
    assert SETTLE_MARK in brief and "purchase_result" in brief and "5,000" in brief and EL.split(".", 1)[1] in brief, brief[:3000]


async def test_p2_when_the_earlier_attempt_is_placed_the_retry_does_not_start_to_buy_and_asks_nobody(tmp_path, monkeypatch, browser_ctx):
    """The earlier attempt of this occurrence is placed: the retry hands nothing to a job, the run ends done with the one plain line that it was
    already bought this time. No card, no question, no failed-run notice, no charge."""
    brain = Brain(dict(BASE))
    cards, jobs, notes, grant, charges = await replay(tmp_path, monkeypatch, browser_ctx, brain, old_job="w0ld26", old_status="done",
                                                      old_attempt="placed", retry_of_old=True, site_rule=True)
    assert cards == [] and charges == [] and list(jobs) == ["w0ld26"], (cards, list(jobs), said(brain))
    assert "approval_waiting" not in notes and "task_failed" not in notes, notes
    assert brain.run_said.startswith("Not started: this scheduled run already bought this"), brain.run_said
    assert "Already bought this time" in brain.run_said and "nothing was bought again" in brain.run_said.lower(), brain.run_said
    assert brain.run_status == "done", brain.run_status
    assert int(grant["uses"]) == 0 and brain.untouched == {"rules": True, "schedule": True}



# ================================================================ P3: the two-job path (a browser job, then the payment specialist) and nested chains
# Which path the owner's lotto schedule takes: DIRECT. test_scheduled_purchase_replay (this file) and test_lotto_1130_replay (it uses this rig)
# delegate with the shop's url, so the app starts ONE checkout job from the run (ordered purchase). The two-job path is the delegate with no
# url (a browser job finds the shop, the app hands its checkout to the payment specialist): the specialist's parent task is the browser
# job's task, not the run's. A chain one level deeper has one more job in between.
@pytest.mark.parametrize("nested", [1, 2])
async def test_p3_two_job_path_an_unsettled_earlier_attempt_means_no_second_press(tmp_path, monkeypatch, browser_ctx, nested):
    """The first try pressed on the tab of a payment specialist whose parent chain is browser job (-> job) -> run. The retry delegates with no url
    (two jobs): it must still see that attempt, so nothing is pressed and no card is raised before a recorded outcome."""
    brain = Brain(dict(BASE))
    brain.delegate = {"kind": "browser"}
    cards, jobs, notes, grant, charges = await replay(tmp_path, monkeypatch, browser_ctx, brain, old_job="w0ld31", old_status="failed",
                                                      old_attempt="pressed", retry_of_old=True, old_nested=nested)
    assert charges == [], said(brain)
    assert cards == [], (cards, said(brain))
    assert SETTLE_MARK in _earlier(brain), said(brain)


@pytest.mark.parametrize("nested", [1, 2])
async def test_p3_two_job_path_not_booked_history_empty_buys_once_with_no_card(tmp_path, monkeypatch, browser_ctx, nested):
    """The same shape; the model reads the empty history, records not_placed, and the retry buys once with no card."""
    brain = Brain(dict(BASE), reactive=True)
    brain.delegate = {"kind": "browser"}
    cards, jobs, notes, grant, charges = await replay(tmp_path, monkeypatch, browser_ctx, brain, old_job="w0ld32", old_status="failed",
                                                      old_attempt="pressed", retry_of_old=True, old_nested=nested)
    assert cards == [] and charges == [5000], (cards, said(brain))
    assert _states(brain, tmp_path) == "not_placed"


@pytest.mark.parametrize("nested", [1, 2])
async def test_p3_two_job_path_booked_history_shows_it_buys_nothing_and_asks_nobody(tmp_path, monkeypatch, browser_ctx, nested):
    brain = Brain(dict(BASE), reactive=True)
    brain.delegate = {"kind": "browser"}
    cards, jobs, notes, grant, charges = await replay(tmp_path, monkeypatch, browser_ctx, brain, old_job="w0ld33", old_status="failed",
                                                      old_attempt="pressed", retry_of_old=True, old_nested=nested, bought=True)
    assert cards == [] and charges == [], (cards, said(brain))
    assert _states(brain, tmp_path) == "placed"


# ================================================================ P4: "run now" joins the latest occurrence while it has an open attempt
@pytest.mark.parametrize("attempt", ["reserved", "pressed", "unknown"])
async def test_p4_run_now_with_an_open_attempt_history_shows_it_buys_nothing_and_says_it_was_bought(tmp_path, monkeypatch, browser_ctx, attempt):
    """The owner presses run now while the latest occurrence still has an open attempt. The run joins that occurrence and settles first: the
    history shows the order, so placed is recorded, nothing is bought, no card, and the job is told to say it was already bought."""
    brain = Brain(dict(BASE), reactive=True)
    cards, jobs, notes, grant, charges = await replay(tmp_path, monkeypatch, browser_ctx, brain, old_job="w0ld41", old_status="failed",
                                                      old_attempt=attempt, manual_run=True, bought=True)
    assert cards == [] and charges == [], (cards, said(brain))
    assert _states(brain, tmp_path) == "placed"
    assert any("already bought this time" in x for x in brain.results["checkout"]), said(brain)


async def test_p4_run_now_with_an_open_attempt_history_empty_buys_once_with_no_card(tmp_path, monkeypatch, browser_ctx):
    brain = Brain(dict(BASE), reactive=True)
    cards, jobs, notes, grant, charges = await replay(tmp_path, monkeypatch, browser_ctx, brain, old_job="w0ld42", old_status="failed",
                                                      old_attempt="pressed", manual_run=True)
    assert cards == [] and charges == [5000], (cards, said(brain))
    assert _states(brain, tmp_path) == "not_placed"


async def test_p4_run_now_with_an_open_attempt_the_model_cannot_tell_asks_with_the_card(tmp_path, monkeypatch, browser_ctx):
    brain = Brain(dict(BASE), reactive=True)
    cards, jobs, notes, grant, charges = await replay(tmp_path, monkeypatch, browser_ctx, brain, old_job="w0ld43", old_status="failed",
                                                      old_attempt="pressed", manual_run=True, history_down=True)
    assert len(cards) == 1 and cards[0].get("reason") == "task_unsettled" and charges == [], (cards, said(brain))


@pytest.mark.parametrize("attempt", ["reserved", "pressed", "unknown", "placed"])
async def test_p4_the_next_scheduled_occurrence_is_never_blocked_or_carded_by_old_rows(tmp_path, monkeypatch, browser_ctx, attempt):
    """Guard. A regular (scheduled) run is a new occurrence whatever state last week's rows are in: it buys with no card."""
    brain = Brain(dict(BASE))
    got = await replay(tmp_path, monkeypatch, browser_ctx, brain, old_job="w0ld44", old_status="failed", old_attempt=attempt, regular_run=True)
    no_card_one_payment(got, brain)


async def test_p2_regression_a_retry_after_a_placed_attempt_makes_no_press_and_no_card_as_main_does(tmp_path, monkeypatch, browser_ctx):
    """The reference is MAIN: after a placed attempt of this occurrence the retry (an ordinary ordered checkout job that reads the purchase
    history, which shows the round) makes no press, raises no card and ends done. A head that turns the retry into an ordinary browser job
    clicks the buy button and raises an approval card: this test fails there."""
    brain = Brain(dict(BASE))
    cards, jobs, notes, grant, charges = await replay(tmp_path, monkeypatch, browser_ctx, brain, old_job="w0ld27", old_status="done",
                                                      old_attempt="placed", retry_of_old=True, bought=True)
    assert cards == [] and charges == [], (cards, said(brain))
    assert "approval_waiting" not in notes, notes
    assert brain.run_status == "done", brain.run_status
