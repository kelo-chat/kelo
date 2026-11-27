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
function tabview(id) {}
function answerConfirm(ok) {
  document.getElementById('pageConfirm').style.display = 'none';
  document.getElementById('ifrm_tab').contentWindow.postMessage({confirm: ok}, '*');
}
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
var CONFIRM = '%s', picked = 0, auto = false;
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
  l.querySelector('.layer-message').textContent = message; l.okHandler = ok; show('popupLayerConfirm', true);
}
function closepopupLayerConfirm(flag) {
  document.getElementById('btnBuy').disabled = false;
  var l = document.getElementById('popupLayerConfirm'); show('popupLayerConfirm', false);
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
  if (CONFIRM === 'dialog') { this.disabled = false; if (confirm('구매하시겠습니까?')) execBuy(); return; }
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
            if self.bought:   # this week's round already bought (made-up row)
                return HTMLResponse(LEDGER.replace("<p>조회 결과가 없습니다.</p>", "<table><tr><td>2026-11-30</td><td>로또6/45</td>"
                                                   "<td>제 1300회</td><td>자동 5게임</td><td>5,000원</td></tr></table>"))
            return HTMLResponse(LEDGER)

        async def game(request: Request):
            return HTMLResponse(GAME % (OL, ""))

        async def frame(request: Request):
            return HTMLResponse(FRAME % (BALLS, LINES, JQ, self.confirm))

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
    site.confirm = "frame"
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
                 merchant: str = "동행복권"):
        self.kinds, self.lose = kinds, dict(lose or {})
        self.click_buy_first, self.ready_without_ref, self.payment_method = click_buy_first, ready_without_ref, payment_method
        self.lines, self.merchant = lines or KO_LINES, merchant
        self.judged: list[tuple[str, str, str, Any]] = []   # (path, role, name, kind answered)
        self.amount_reads: list[str] = []
        self.results: dict[str, list[str]] = {"browser": [], "checkout": []}
        self.reports: dict[str, dict] = {}
        self.briefs: dict[str, str] = {}
        self.memo: dict[str, Any] = {}
        self.run_said = ""
        self.delegate: dict[str, Any] = {"kind": "browser", "url": f"https://{WWW}/main"}   # what the scheduled run hands over
        self.notifications: list[dict] = []

    def one_shot(self, system: str, user: str) -> str:
        if system == step_judge.SYSTEM:
            ctx = json.loads(user)
            name = str(ctx["control"]["name"])
            kind = self.kinds.get(f"{ctx.get('path')}|{name}", self.kinds.get(name, ""))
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
        if ORDERED_STEPS in self.briefs.get("checkout", "") and len(results) >= 3 and "제 1300회" in results[2]:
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
        if len(results) > at and "name how this order is paid" in results[at]:   # told to name the payment way: it does
            self.memo["named_pay_way"] = True
        if self.memo.get("named_pay_way"):
            steps.append(("checkout_review", {**review, "payment_method": "예치금", "status": "ready"}))
        steps.append(("checkout_submit", {"review_id": "$review"}))
        at = len(steps) - 1
        if len(results) > at and "구매하시겠습니까" in results[at] and "confirm" not in self.memo:
            self.memo["confirm"] = r.get("confirm:확인", "")
        if "confirm" in self.memo:
            steps.append(("browser_click", {"selector": self.memo["confirm"]}))
        steps += [("browser_read", {}),
                  ("purchase_result", {"outcome": "placed", "order_no": RECEIPT_NO, "charged_total": "5,000원",
                                       "items": [{"name": i["name"], "quantity": i["qty"]} for i in self.lines],
                                       "evidence": "구매내역 확인: 제 1300회, 금액: 5,000", "cancel": None}),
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
        if who == "chat":
            if msgs[-1].get("role") == "tool":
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
                if name == "report":
                    self.reports[who] = args
                if args.get("review_id") == "$review":
                    found = re.findall(r'"review_id": "((?:rv|pa)_[0-9a-f]+)"', " ".join(results))
                    args = {**args, "review_id": found[-1] if found else "rv_none"}
                events = [ToolCall(f"{who[0]}{len(results)}", name, json.dumps(args, ensure_ascii=False)), Done("tool_calls")]
        for ev in events:
            yield ev


# ------------------------------------------------------------------------------------------------ the run
async def replay(tmp_path, monkeypatch, browser_ctx, brain: Brain, *, confirm: str = "frame", site_rule: bool = False,
                 phone_card: bool = False, bought: bool = False, old_job: str = "", old_status: str = "needs_input",
                 old_by: str = "schedule", old_attempt: str = ""):
    """The whole scheduled run: the schedule (its purchase permission as the owner's: a .co.kr site, 5,000 KRW per time, a count of
    20, a monthly cap), its run delegating to a browser job, the payment specialist the app starts. Returns (cards, jobs, notification
    types, the permission row, the shop's charges)."""
    c, site = browser_ctx
    site.confirm, site.bought = confirm, bought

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
        cards: list[dict] = []

        async def watch():
            for p in (await cl.get("/api/approvals/pending")).json()["items"]:
                if p["approval_id"] not in {x["approval_id"] for x in cards}:
                    cards.append(p)
                    await cl.post(f"/api/approvals/{p['approval_id']}", json={"approve": False})
            jobs = ctx.workers.list(50, None, None)
            return (any(j["kind"] == "checkout" for j in jobs) or brain.reports.get("browser")) and jobs and all(
                j["status"] not in ("running", "queued") for j in jobs)
        turn = ctx.start_turn("p", "m", [{"role": "system", "content": "x"}, {"role": "user", "content": s["prompt"]}], None,
                              source=f"schedule:{s['id']}", title=s["name"], unattended=True,
                              tools_=[t for t in ctx.tools if t.name == "delegate"], max_steps=4, tool_scope=f"schedule:{s['id']}")
        await asyncio.wait_for(turn.ended.wait(), 20)
        await until(watch, tries=3000, pause=0.05)
        await asyncio.sleep(0.5)
        jobs = {j["id"]: ctx.workers._row(j["id"]) for j in ctx.workers.list(50, None, None)}
        brain.notifications = (await cl.get("/api/notifications")).json()["items"]
        notes = [n["type"] for n in brain.notifications]
        brain.run_status = str((ctx.store._all("SELECT status FROM tasks WHERE id = ?", (turn.task_id,)) or [{"status": ""}])[0]["status"])
        return cards, jobs, notes, ctx.schedule_grants.get(g["id"]), list(site.charges)


def said(brain: Brain) -> str:
    return json.dumps({"judged": brain.judged, "browser": [x[:240] for x in brain.results["browser"]],
                       "checkout": [x[:240] for x in brain.results["checkout"]]}, ensure_ascii=False, indent=1)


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


async def test_a_confirmation_judged_pay_rides_the_approved_payments_window(tmp_path, monkeypatch, browser_ctx):
    """The page's own confirmation layer (its own judge key) judged "pay": new on the page after the press, so the approval's window
    lets it through."""
    brain = Brain({**BASE, "/game/TotalGame.jsp|확인": "pay"})
    no_card_one_payment(await replay(tmp_path, monkeypatch, browser_ctx, brain, confirm="page"), brain)
    assert ("/game/TotalGame.jsp", "input", "확인", "pay") in brain.judged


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
    assert brain.run_said == OPEN_CHECKOUT_REPORT.format(job="w0ld01", host=SITE), brain.run_said
    assert brain.run_status == "done", brain.run_status                                             # the run ended: no hang
    note = _notice(brain)
    assert note.get("urgent") and "w0ld01" in str(note.get("body")), brain.notifications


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
    assert brain.run_said == OPEN_CHECKOUT_REPORT.format(job="w0ld03", host=SITE)
    note = _notice(brain)
    assert note.get("urgent") and "w0ld03" in str(note.get("body")), brain.notifications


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
    assert [j[3] for j in asked] == [LOST, BASE[name]], asked                # two requests, then the verdict is remembered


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
