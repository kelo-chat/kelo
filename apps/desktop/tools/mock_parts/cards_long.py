"""Approval and pay cards that hold LONG values, for looking at them on a device (apps/shared card rule: every value is shown whole).
Switched on with KELO_MOCK_CARDS_LONG=1 so the other walks stay as they were. No real server, no account, nothing is bought.

- GET /api/approvals/pending: (1) a generic approval with a 70-character site, a long item list, a long amount line, a Korean line,
  Arabic and Hebrew lines (an ALM mark inside the Arabic one) and a hostile line (RLO site, 40 zero-width characters, a folded run of
  blank lines, U+FFFC, a mixed space/TAB run); (2) a purchase approval (confirm_purchase) with a long shop name, long item names and options.
- GET /api/payment-steps: one "approve in another app" step with a long site, a long order summary, amount line and item list.
- POST /api/approvals/{id} answers (nothing happens).
"""

from __future__ import annotations

import re
import time

NOW = time.time()
LONG_SITE = "secure-checkout.account-verification.paypal.com.long-subdomain-name-for-testing.example.org"
ALM = "؜"
ARABIC = "المبلغ المطلوب ٢٥" + ALM + "٬٠٠٠ ريال لشراء جهاز من متجر إلكتروني بعنوان طويل جدا جدا"
HEBREW = "סך התשלום 5‏,000 ש״ח עבור רכישת מוצר מהחנות האינטרנטית"
HOSTILE = "pay 5,000 KRW to shop.example\n" + "\n" * 30 + "​" * 40 + "‮" + "...and 900,000 KRW to evil.example\n￼￼\n" + " \t" * 25 + "end"
KO = "한국어로 아주 긴 값입니다 서울특별시 강남구 테헤란로 123 4층 에이비씨 빌딩 지하 주차장 입구 맞은편 매장 앞 택배함 보관"
ITEMS = [f"{i}. 매우 긴 상품 이름 번호 {i} — Extra-long-product-name-without-spaces-{'x' * 50}-{i}" for i in range(1, 9)]


def _on() -> bool:
    import os
    return os.environ.get("KELO_MOCK_CARDS_LONG") == "1"


def _pending() -> list[dict]:
    generic = {
        "type": "approval_request", "approval_id": "ap-long", "id": "l1", "name": "browser_click", "arguments": {},
        "label": "Send the form on " + LONG_SITE,
        "ask": "Kelo wants to submit a long form on " + LONG_SITE + ". Go ahead?",
        "lines": [
            {"label": "Site", "value": LONG_SITE},
            {"label": "Amount", "value": "Total to pay now: 1,234,567,890 KRW (about 900,000 USD) including tax, shipping, handling and every other fee the shop lists"},
            {"label": "Korean", "value": KO},
            {"label": "Arabic", "value": ARABIC},
            {"label": "Hebrew", "value": HEBREW},
            {"label": "Hostile", "value": HOSTILE},
            {"label": "Mail", "value": "someone.with.a.very.long.address.that.keeps.going@subdomain.of.some.very.long.company.name.example.com"},
        ],
        "items": ITEMS, "site": LONG_SITE, "asked_at": NOW - 60, "source": "chat", "title": "",
    }
    purchase = {
        "type": "approval_request", "approval_id": "ap-buy", "id": "l2", "name": "confirm_purchase", "arguments": {},
        "label": "Pay at " + LONG_SITE,
        "payment": {
            "site": LONG_SITE, "summary": "Wireless noise-cancelling over-ear headphones with a very long product name and more",
            "amount": 1234567.0, "currency": "KRW", "amount_text": "1,234,567원 (배송비 3,000원 포함, 쿠폰 할인 5,000원 적용 후 최종 결제 금액)",
            "items": [
                {"name": "Extra-long-product-name-without-any-spaces-" + "z" * 60, "options": "색상: 미드나이트 블루 / 사이즈: 아주 큰 / 각인: " + "A" * 50, "quantity": 2, "price_text": "1,000,000원"},
                {"name": KO, "options": "", "quantity": 1, "price_text": "234,567원"},
                {"name": ARABIC, "options": HEBREW, "quantity": 1, "price_text": "0원"},
            ],
            "shipping": {"source": "once", "label": "집", "name": "홍길동", "phone": "010-1234-5678",
                         "formatted": "서울특별시 강남구 테헤란로 123, 4층 401호 (아주 긴 건물 이름이 이어지는 빌딩), 06133, 대한민국", "country": "KR"},
            "coupon": "WELCOME-NEW-CUSTOMER-FIFTY-PERCENT-OFF-" + "C" * 40,
        },
        "site": LONG_SITE, "asked_at": NOW - 30, "source": "chat", "title": "",
    }
    return [generic, purchase]


def _step() -> dict:
    return {
        "type": "payment_step", "step_id": "st-long", "kind": "app", "state": "waiting", "site": LONG_SITE,
        "order": {"summary": "Wireless noise-cancelling over-ear headphones with a very long product name and more",
                  "amount_text": "1,234,567원 (배송비 3,000원 포함, 최종 결제 금액)",
                  "pay_with": "아주 긴 이름의 카드 · 생활비와 여행 경비 공동 사용 카드 · 끝자리 4242",
                  "items": [{"name": "Extra-long-product-name-without-any-spaces-" + "z" * 60, "quantity": 2}, {"name": ARABIC, "quantity": 1}, {"name": KO, "quantity": 1}]},
        "opened_at": NOW - 30, "tab": "task:w-mock", "code": "482913", "expires_at": int(NOW) + 3000, "seconds_total": 3000, "can_resend": True,
        "instruction": "Check the number 482 913 in your card app, then approve. Do it only if the shop name above is the one you expect: " + LONG_SITE,
    }


def route(h, method: str, path: str, q: dict, s) -> bool:
    if not _on() or s.fresh:
        return False
    if path.startswith("/api/payment") or path.startswith("/api/approvals"):
        print("cards_long:", method, path, flush=True)
    if path == "/api/agent/status" and method == "GET":
        # the apps look for a payment step while the agent works: say so, so a walk that sends no message still gets the step
        h.send_json({"busy": True, "status": "working", "pending_approvals": 2, "agent_name": "Kelo", "tone": "polite",
                     "unseen_tasks": 0, "unseen_notifications": 0, "avatar_version": 0})
        return True
    if path == "/api/approvals/pending" and method == "GET":
        h.send_json({"items": _pending(), "resolved": []})
        return True
    if re.fullmatch(r"/api/approvals/(ap-long|ap-buy)", path) and method == "POST":
        h.send_json({"ok": True})
        return True
    if path == "/api/payment-steps" and method == "GET":
        h.send_json({"items": [_step()]})
        return True
    return False
