"""confirm_purchase: the one gate in front of anything that spends the user's money or commits them on a website
(an order, a booking, a sign-up with a fee, a payment). Plus the wallet tools: wallet_cards and browser_fill_card.

The agent prepares the order in the browser up to the last step, then calls this tool with exactly what will be bought and the total.
The user sees an Allow/Deny card (the app's approval broker) with those words and a fresh picture of the page; the call waits for
the answer. Deny, or no answer in time, means no payment. Only after Allow does the final pay/confirm click go through without a
second card (see BrowserSession.allow_purchase), for a few clicks on that same site and for a few minutes; purchase_result ends it
once it records the order's outcome.

Paying with a card from the user's wallet (`card`, see assistant.wallet):
- a card with auto-pay ON whose payment fits the user's rules (limits, a site paid at before, not paused) is approved without asking;
  the chat still shows it (`payment_auto` event) and the app gets a notification;
- otherwise the usual approval card asks, naming the card; for an end-to-end card the Allow also waits for the phone to send that card
  once (`card_needed` event; the phone posts it to /api/wallet/deliveries/{approval_id}).
Then browser_fill_card types the card into the checkout, only on the approved site and only inside that purchase window.
The model never sees a card number: tool texts name the card by label and last 4 digits only.

Inside an order the user asked for (tools/order.py) this is the ONE card of the order, and it shows everything at once: the items with
their options and quantity (`items`), the total, the address it goes to (the order's shipping profile, or the address the site account
already had: `ship_to`), the coupon, the card and the site, with a fresh picture of the page. Once it is approved the order covers
nothing more; a second payment in the same order always asks (reason "order_again"), even with auto-pay. A Deny ends the order.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

from ..agent import Ours, Tool, ToolOutput, approval_of_current_call, approval_timeout, current_box, current_call, emit_ui
from ..agent.fence import data

log = logging.getLogger("assistant.purchase")
from ..button_text import button_text
from ..i18n import N_, t
from ..wallet import CARD_TTL, EXPLAIN, CardDeliveries, CardSecret, Decision, Wallet, WalletError, money_text
from .browser import EXTRA_AUTH_NOTE, PURCHASE_WINDOW_SECONDS, BrowserPolicyError, BrowserSession, browser_owner
from .. import amount_reading, order_check, pay_terms
from ..pay_preapprovals import COVER_SOURCES, SOURCE_ALLOW, SOURCE_PREAPPROVAL, Preapprovals
from . import confirm_step
from .checkout import (ALREADY_PRESSED, ANOTHER_PURCHASE, CANNOT_TELL, CONFIRM_AWAITING, CONFIRM_THIRD, CONFIRM_CARRIED, CONFIRM_GONE, CONFIRM_NOT_NEW, CONFIRM_NOT_OPENED, CONFIRM_STOPPED, ONE_PAYMENT, opened_by_press,
                       CONFIRM_UNKNOWN, after_press, DESCRIBE_JS, Reviews, amount_over, doc_of, lines_floor, not_pinned, origin_of, path_failed, read_page,
                       POP_UP_ACCEPTED_UNJUDGED, POP_UP_ANSWERED, POP_UP_INTERNAL, POP_UP_NOT_PRESSING, POP_UP_REFUSED, POP_UP_THIRD, POP_UP_UNJUDGED,
                       total_shown, visible_controls)
from .page_tree import ref_selector
from .sites import registrable as site_key, same_site
from ..tool_error import ToolError

# a card number: digits in the printed shapes of a card (13-19 digits with single spaces or dashes between groups), caught wherever it
# stands, also when other digits follow it ("4111 1111 1111 1111 5000", two numbers in a row); a longer digit run that is NOT in a
# card's printed shape (a receipt, ticket or tracking number of 20 digits and more in groups of five) is not one.
_DIGIT_RUN = re.compile(r"\d(?:[ -]?\d)*")


class _CardShapes:
    """`search(text)`: a match-like truthy value when `text` holds a card number, else None (the call sites read it like a regex).
    A card number's printed shapes, by its groups: one block of 13-19 digits; groups of four with a shorter last group (4-4-4-4,
    4-4-4-4-3, 4-4-4-1...); the 4-6-5 / 4-6-4 shape. Each digit run is split at its single spaces or dashes, and every run of
    consecutive groups is tried, so a card number with more digits after it is still found."""

    @staticmethod
    def _card(groups: list[str]) -> bool:
        n = sum(len(g) for g in groups)
        if not 13 <= n <= 19:
            return False
        sizes = [len(g) for g in groups]
        return (len(sizes) == 1 or all(x == 4 for x in sizes[:-1]) and 1 <= sizes[-1] <= 4
                or sizes in ([4, 6, 5], [4, 6, 4]))

    def search(self, text: str) -> str | None:
        for m in _DIGIT_RUN.finditer(str(text or "")):
            groups = re.split(r"[ -]", m.group(0))
            for i in range(len(groups)):
                for j in range(i + 1, len(groups) + 1):
                    if self._card(groups[i:j]):
                        return " ".join(groups[i:j])
        return None


CARD_NUMBER = _CardShapes()
MAX_SUMMARY = 400
# source: the apps read an item's quantity as a Kotlin Int (apps/shared/src/commonMain/kotlin/chat/kelo/app/wallet/ShippingModels.kt:357 `val
# quantity: Int`, read at :363 with intOrNull then doubleOrNull.toInt(), which saturates; apps/shared/.../chat/TurnEvents.kt:500 shows 1 when
# intOrNull is null): a larger quantity is refused, never shown as another number
MAX_QUANTITY = 2_147_483_647


def quantity_problem(items: Any) -> str | None:
    """A told refusal for an item quantity the owner's app cannot hold (MAX_QUANTITY); a non-number is left as it has always been."""
    for it in items if isinstance(items, list) else []:
        if not isinstance(it, dict) or it.get("quantity") in (None, ""):
            continue
        try:
            n = int(it["quantity"])
        except (TypeError, ValueError):
            try:
                n = float(it["quantity"])   # a digit string too long for int() is a huge number, not a non-number
            except (TypeError, ValueError):
                continue
        if n > MAX_QUANTITY:
            return (f"an item's quantity is larger than the owner's app can show (at most {MAX_QUANTITY}); "
                    "give the quantity the page shows")
    return None
APPROVAL_WAIT = 300.0   # a floor only: the approval card waits server.APPROVAL_TIMEOUT_SECONDS (the card's 20 min, pay_terms.APPROVAL_SECONDS); a card slot lives that long plus CARD_TTL
DECLINED = ("The user did NOT approve this payment (they said no, or did not answer in time). Do NOT click pay, order, book or confirm and do not call checkout_submit, "
            "and do not try another way to pay. Leave the order unpaid and tell the user plainly; ask what they want to change if anything.")
NO_CARD_SENT = ("The user allowed the payment, but their phone did not send the card in time, so nothing can be paid with it. Do NOT click "
                "pay and do not try another way to pay. Tell the user and ask them to try again (Allow, then confirm with fingerprint/face "
                "on the phone).")


def _host(site: str) -> str:
    text = (site or "").strip()
    host = urlsplit(text if "://" in text else "https://" + text).hostname or ""
    return host.lower().removeprefix("www.")


def _amount(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        cleaned = re.sub(r"[^\d.]", "", value)
        try:
            return float(cleaned) if cleaned else None
        except ValueError:
            return None
    return None


money = money_text


def _brief(card: dict[str, Any]) -> dict[str, Any]:
    return {"id": card["id"], "label": card["label"], "brand": card["brand"], "last4": card["last4"]}


@dataclass
class _Arm:
    """The card of a payment the user (or the auto-pay rules) just approved, ready to be typed on that site for a few minutes.
    An end-to-end card's details sit here in memory only until they are typed once or the time runs out."""
    card_id: str
    host: str
    until: float
    source: str                     # "server" (the sealed auto-pay copy) | "phone" (sent once by the phone)
    secret: CardSecret | None = None

    def live(self) -> bool:
        if time.monotonic() <= self.until:
            return True
        self.wipe()
        return False

    def wipe(self) -> None:
        if self.secret is not None:
            self.secret.wipe()
            self.secret = None


def why_text(decision: Decision | None, note: str = "") -> str:
    """Why a payment asked the user, in words the model can repeat as they are (it must not guess about the user's settings)."""
    if decision is None or decision.auto:
        return ""
    words = note or EXPLAIN.get(decision.reason, decision.text)
    return (f" It needed the user's approval because [{decision.reason}]: {words}. If you explain why it asked, say exactly this "
            "reason and nothing else about the user's settings.")


def clean_items(raw: Any) -> list[dict[str, Any]]:
    """Every line with a name, as the card shows them: [{"name", "options", "quantity", "price_text"}] (bad entries are left out)."""
    out: list[dict[str, Any]] = []
    for it in raw if isinstance(raw, list) else []:
        if not isinstance(it, dict) or not str(it.get("name") or "").strip():
            continue
        try:
            qty = int(it.get("quantity") or 1)
        except (TypeError, ValueError):
            qty = 1
        price = it.get("price")
        out.append({"name": " ".join(str(it["name"]).split()), "options": " ".join(str(it.get("options") or "").split()),
                    "quantity": max(1, qty), "price_text": " ".join(str(price).split()) if price not in (None, "") else ""})
    return out


def purchase_tools(session: BrowserSession | None, wallet: Wallet | None = None, deliveries: CardDeliveries | None = None,
                   *, card_wait: float = CARD_TTL, grants: Any = None, orders: Any = None, pins: Any = None, pin_deliveries: Any = None,
                   ledger: Any = None, paths: Any = None, notify: Any = None, timezone: Any = None, clock: Any = time.time,
                   reviews: Reviews | None = None, pay_ledger: pay_terms.PayLedger | None = None, ask: Any = None,
                   preapprovals: Preapprovals | None = None, notify_unchecked: Any = None) -> list[Tool]:
    """`grants`: the standing permissions of conditional tasks (schedule_grants.ConditionalGrants): a run of a task (a schedule, a
    watcher's hit, a job) the user allowed at setup to buy on its own completes a purchase within its limits without a card.
    `orders`: the order going on (tools/order.Orders). `pins` / `pin_deliveries` (payment_pins.py): a payment PIN saved for the site is
    released by the phone for an approved payment (with the approval's Allow, or a `pin_needed` card when there was none) and kept in
    `pin_deliveries` for one use. `ledger`: the approved payment of each tab (the payment-step card shows it). `paths`: PaymentPaths. `notify(title, body, task_id)`: an urgent notice to the owner (purchase_result: a charge that differs from the approval). `timezone()`: the
    owner's timezone name (a cancel deadline the page gave without one). `pay_ledger`: the order terms and payment approvals
    (pay_terms.py; an in-memory one when none is given). `ask(system, user)` -> dict | None: the order check's one model request
    (model_json.ModelJson.ask; None = no model: every order check ends in open_choice). `preapprovals`: phase P3 (pay_preapprovals.py):
    the owner's one-order pre-approval and a schedule's payment allow cover a payment with no card."""
    arms: dict[str, _Arm] = {}               # device -> the card of the payment approved last on its tab
    # (device, tool call id) -> (the decision taken for it, the covering schedule grant, the reason in words): read back by the handler
    decided: dict[tuple[str, str], tuple[Decision, Any, str]] = {}
    # (device, call id) -> the P3 cover found for the checkout_review being decided: (source, preapproval / allow id)
    covers: dict[tuple[str, str], tuple[str, str]] = {}
    # (device, call id) -> the second reading of the amount due (amount_reading.py) that did not confirm the total a covered
    # checkout_review stated: that payment asks the owner, whatever covered it
    disputed: dict[tuple[str, str], amount_reading.Reading] = {}

    def card_of(args: dict[str, Any]) -> dict[str, Any] | None:
        """The card named in `card`; with neither a card nor another payment way named, the card a task's purchase permission
        names (in its run), else the owner's default card (for a payment)."""
        ref = str(args.get("card") or "").strip()
        if not wallet:
            return None
        if ref:
            return wallet.find(ref)
        if grants is not None and not str(args.get("pay_with") or "").strip() and "summary" in args:
            g = grants.purchase_check(_host(str(args.get("site") or "")), _amount(args.get("amount")) or 0.0,
                                      str(args.get("currency") or "KRW"), _item_text(args)).grant
            if (named := grants.grant_card(g)) is not None and named["usable"] and not named["expired"]:
                return named
        if not str(args.get("pay_with") or "").strip() and (_amount(args.get("amount")) or 0) > 0 and "summary" in args:
            d = wallet.default_card()
            return d if d and d["usable"] and not d["expired"] else None
        return None

    def names() -> str:
        return ", ".join(f"'{c['label']}'" for c in wallet.cards()) if wallet else ""

    def money_args(args: dict[str, Any]) -> tuple[str, float, str]:
        return _host(str(args.get("site") or "")), _amount(args.get("amount")) or 0.0, str(args.get("currency") or "KRW").upper()

    def validate(args: dict[str, Any], summary_check: bool = True) -> str | None:
        summary = str(args.get("summary") or "").strip()
        if not summary:
            return "summary is required: exactly what will be bought or booked (items, options, quantity, date)"
        # OPEN(p-caps-pay-items): no source for 400; the owner decides. Only the model's own summary argument; checkout_review's summary is
        # derived from the cart (_confirm_args) and is never refused here (review_validate passes summary_check=False).
        if summary_check and len(summary) > MAX_SUMMARY:
            return f"summary is too long; keep it under {MAX_SUMMARY} characters"
        amount = _amount(args.get("amount"))
        if amount is None or amount < 0:
            return "amount is required: the total the page shows, as a number (0 if it is free)"
        if not _host(str(args.get("site") or "")):
            return "site is required: the address of the site where the payment happens"
        if any(CARD_NUMBER.search(str(args.get(k) or "")) for k in ("summary", "pay_with", "site", "card", "ship_to", "coupon", "items")):
            return "it contains what looks like a card number. Never put card numbers in a request; name the payment way in words"
        if args.get("items") is not None and not isinstance(args.get("items"), list):
            return "items must be a list of {name, options, quantity, price}"
        if (problem := quantity_problem(args.get("items"))) is not None:
            return problem
        # OPEN(p-caps-pay-items): no source for 300; the owner decides. A told refusal, never a cut.
        if len(str(args.get("ship_to") or "")) > 300:
            return "ship_to is too long; give the address the page shows, at most 300 characters"
        order = orders.current() if orders is not None else None
        if order is not None and site_key(_host(str(args["site"]))) != order.site:
            return (f"the order going on is on {order.site}; a payment on another site is not part of it. Pay there (or end_order "
                    "first if the user wants something else)")
        page_host = session.current_host() if session else ""
        if session and page_host and not _same_site(page_host, _host(str(args["site"]))):
            return f"the browser is on {page_host}, not on {_host(str(args['site']))}. Open the order page of that site first"
        if str(args.get("card") or "").strip():
            if wallet is None:
                return "this app has no wallet; leave out card and pay with what the site holds"
            card = card_of(args)
            if card is None:
                return f"no card {str(args['card'])[:40]!r} in the wallet. Cards: {names() or 'none'} (see wallet_cards). Use one of these labels"
            if card["expired"]:
                return f"the card '{card['label']}' has expired; tell the user (they can update it in the app) or use another card"
            if not card["usable"]:
                return f"the card '{card['label']}' has no stored details yet; ask the user to finish adding it in the app, or use another card"
        return None

    def judge(args: dict[str, Any]) -> tuple[Decision, Any, str]:
        """Whether this payment goes ahead without a card, and if not, why: first a task's standing permission (only in a run of that
        task, only within its limits; a card kept on the phone only still needs the phone; the wallet's pause and the vault lock
        still stop it), then the wallet's auto-pay rules."""
        card = card_of(args)
        host, amount, cur = money_args(args)
        order = orders.current() if orders is not None else None
        if order is not None and order.paid:
            return Decision(False, "order_again"), None, ""   # one payment per order: another one always asks
        if (reading := disputed.get((browser_owner.get(), current_call.get()))) is not None:
            return Decision(False, "amount_reading"), None, reading.explain()   # the owner decides on the card, whatever covers it
        cover = covers.get((browser_owner.get(), current_call.get()))
        if cover is not None:   # the owner's pre-approval or schedule allow (phase P3): the same stops as a task's permission
            if card is not None and not card["server_copy"]:
                return Decision(False, "phone_needed"), None, ""
            if wallet is not None and wallet.paused():
                return Decision(False, "paused"), None, ""
            if wallet is not None and wallet.store.vault_locked():
                return Decision(False, "vault_locked"), None, ""
            return Decision(True, cover[0]), None, ""
        check = grants.purchase_check(host, amount, cur, _item_text(args), card=card) if grants is not None else None
        if check is not None and check.grant is not None:
            if card is not None and not card["server_copy"]:
                return Decision(False, "phone_needed"), None, ""
            if wallet is not None and wallet.paused():
                return Decision(False, "paused"), None, ""     # the wallet's pause and the vault lock stop a task's purchase too
            if wallet is not None and wallet.store.vault_locked():
                return Decision(False, "vault_locked"), None, ""
            return Decision(True, "task_grant"), check.grant, ""
        if check is not None and check.reason:
            return Decision(False, check.reason), None, check.note
        if not wallet or card is None:
            return Decision(False, "no_card"), None, ""
        return wallet.decide(card, host, amount, cur), None, ""

    def auto(args: dict[str, Any]) -> bool:
        """Approved without a card only by the user's own rules: a task's standing permission, or auto-pay for this card."""
        verdict = judge(args)
        if len(decided) > 50:      # entries of calls the user then declined (their handler never ran)
            decided.clear()
        decided[(browser_owner.get(), current_call.get())] = verdict
        return verdict[0].auto

    def confirm_validate(args: dict[str, Any]) -> str | None:
        """confirm_purchase: `validate`, and one case of the default-card guess (card_of) is not taken: a payment a task's standing
        permission would cover with no card, naming no card and no payment way, whose default card is kept on the phone only. That
        guess would turn the covered payment into a phone_needed card although the page may charge something else (the site's own
        balance). Every other use of the default card stays as documented (a chat purchase shows it on the card; a server copy pays)."""
        if (problem := validate(args)) is not None:
            return problem
        if str(args.get("card") or "").strip() or str(args.get("pay_with") or "").strip() or grants is None:
            return None
        guess = card_of(args)
        if guess is None or guess["server_copy"]:
            return None
        host, amount, cur = money_args(args)
        return NO_PAY_WAY_CONFIRM if grants.purchase_check(host, amount, cur, _item_text(args)).grant is not None else None

    async def auto_confirm(args: dict[str, Any]) -> bool:
        """confirm_purchase's auto-approval: what auto() covers (a task's permission, an auto-pay rule) only when the second reading of
        the amount (amount_reading.py) finds the stated total on the tab's page. That path has no check at the press, so it is read
        again whatever the page's structure; no page to read, no model, another or no total: the owner decides on the card."""
        if not auto(args):
            return False
        owner = browser_owner.get()
        for k in [k for k in disputed if k[0] == owner]:   # a new payment of this tab: its earlier second readings are done with
            del disputed[k]
        order = amount_reading.Order.of_confirm(args, money_args(args)[2])
        probe = await read_page(session, inside=True) if session is not None else None
        reading = await amount_reading.read(ask, probe.text if probe is not None else "", order)   # no page: nothing confirms it
        if reading.agrees(order):
            return True
        disputed[(owner, current_call.get())] = reading
        auto(args)   # the decision the card, its answer and a Deny then read (judge: amount_reading)
        return False

    def declined(args: dict[str, Any]) -> str:
        verdict = decided.get((browser_owner.get(), current_call.get()))
        ended = orders.end() if orders is not None else None   # a Deny ends the order: its steps ask again
        return DECLINED + (why_text(verdict[0], verdict[2]) if verdict else "") + (
            f" The order on {ended.site} is closed." if ended is not None else "")

    def shipping_of(args: dict[str, Any]) -> dict[str, Any] | None:
        """Where the order goes, as the card shows it: the order's address (a shipping profile or one given in the form), else the
        address the site account already had (`ship_to`, read from the page)."""
        order = orders.current() if orders is not None else None
        prof = order.profile if order is not None else None
        given = " ".join(str(args.get("ship_to") or "").split())
        if prof:
            from ..address import formatted
            return {"source": order.source or "profile", "label": prof.get("label", ""), "name": prof.get("name", ""),
                    "phone": prof.get("phone", ""), "formatted": formatted(prof, with_name=False), "country": prof.get("country", "")}
        if given:
            return {"source": "site", "label": "", "name": "", "phone": "", "formatted": given, "country": ""}
        return None

    def approval_extra(approval_id: str, args: dict[str, Any]) -> dict[str, Any]:
        """What the approval card shows besides the words: the card, why it asks, and whether the phone must send the card on Allow."""
        host, amount, cur = money_args(args)
        order = orders.current() if orders is not None else None
        out: dict[str, Any] = {"payment": {"site": host, "summary": str(args.get("summary") or "").strip(), "amount": amount,
                                           "currency": cur, "amount_text": money(amount, cur), "items": clean_items(args.get("items")),
                                           "shipping": shipping_of(args), "coupon": " ".join(str(args.get("coupon") or "").split()),
                                           "order": {"what": order.what} if order is not None else None}}
        if (reading := disputed.get((browser_owner.get(), current_call.get()))) is not None:   # every app shows amount_text as the total
            out["payment"]["amount_text"] = read_again_lines(reading, out["payment"]["amount_text"])[1]
        card = card_of(args)
        decision = judge(args)[0]
        if not decision.auto and decision.reason != "no_card":
            out["reason"], out["reason_text"] = decision.reason, decision.text
        pin = pin_for(host)
        if pin is not None and pin_deliveries is not None:   # Allow on the phone also releases the site's payment PIN (fingerprint / face)
            pin_deliveries.expect(approval_id, pin, host, {"amount_text": out["payment"]["amount_text"]},
                                  wait=max(APPROVAL_WAIT, approval_timeout.get()) + pin_deliveries.ttl)
            out["pin"] = {"id": pin["id"], "label": pin["label"], "site": pin["site"], "digits": pin["digits"], "needs_pin": True}
        if wallet and card:
            needs = not card["server_copy"]
            if needs and deliveries is not None:
                deliveries.expect(approval_id, card, out["payment"], wait=max(APPROVAL_WAIT, approval_timeout.get()) + deliveries.ttl)
            out["card"] = {**_brief(card), "auto_pay": card["auto_pay"], "needs_card": needs, "reason": decision.reason,
                           "reason_text": decision.text}
        return out

    async def describe(args: dict[str, Any]) -> str:
        if session:
            await session.card(t("Waiting for payment approval"), force=True)   # the user sees the prepared order page next to the card
        host, amount, cur = money_args(args)
        pay = str(args.get("pay_with") or "").strip()
        line = t("Pay on {host}: {summary} · Total {amount}", host=host, summary=str(args.get('summary')).strip(), amount=money(amount, cur))
        if (reading := disputed.get((browser_owner.get(), current_call.get()))) is not None:
            line = read_again_lines(reading, money(amount, cur))[0] + " · " + line   # both amounts first: the notification is cut at its end
        card = card_of(args)
        if wallet and card:
            line += " · " + t("Card: {card}", card=card['label'])
            line += " " + t("(no auto-pay: {reason})", reason=judge(args)[0].text)
            if not card["server_copy"]:
                line += " · " + t("If you allow it, your phone sends the card details once")
        elif pay:
            line += " · " + t("Payment method: {method}", method=pay)
        ship = shipping_of(args)
        if ship:   # the card's text is kept in the approval history: the nickname, or only the start of the address
            first = ship["formatted"].split("\n")[0]
            line += " · " + t("Ship to: {address}", address=ship["label"] or first)
        return line

    def arm(card: dict[str, Any], host: str, source: str, secret: CardSecret | None) -> None:
        key = browser_owner.get()
        old = arms.pop(key, None)
        if old:
            old.wipe()
        a = arms[key] = _Arm(card["id"], host, time.monotonic() + PURCHASE_WINDOW_SECONDS, source, secret)
        try:   # an unused card does not outlive its window, even if nobody asks again
            asyncio.get_running_loop().call_later(PURCHASE_WINDOW_SECONDS + 1, a.live)
        except RuntimeError:
            pass

    def pin_for(host: str) -> dict[str, Any] | None:
        if pins is None or pin_deliveries is None:
            return None
        if wallet is not None and wallet.store.vault_locked():
            return None
        return pins.for_host(host)

    async def after_ok(args: dict[str, Any], card: dict[str, Any] | None, grant: Any, pre: dict[str, Any] | None = None) -> str:
        """An approved payment: remembered for this tab (the payment-step card, the PIN), and the site's payment PIN released when
        allowed: with the approval's Allow, or (no card was asked) the phone asks the user to confirm with fingerprint / face. A run
        nobody watches gets the PIN only when its task was allowed at setup to use it, and then the phone still has to release it."""
        if ledger is None:
            return ""
        from ..payment_pins import ApprovedPayment
        from ..workers import current_turn
        host, amount_value, cur = money_args(args)
        owner = browser_owner.get()
        unattended = bool((current_turn.get() or {}).get("unattended"))
        pin = pin_for(host)
        slot, say = "", ""
        if pin is not None:
            approval = approval_of_current_call()
            if approval and pin_deliveries.has(approval):
                slot = approval
            elif (grant is not None and grant.get("use_pin")) or (grant is None and not approval and not unattended):
                import secrets as _s
                slot = "pr_" + _s.token_hex(6)
                pin_deliveries.expect(slot, pin, host, {"amount_text": money(amount_value, cur)})
            if slot:
                deadline = pin_deliveries.started(slot) or time.time() + pin_deliveries.ttl
                request = {"type": "pin_needed", "slot_id": slot, "approval_id": slot, "site": host, "amount_text": money(amount_value, cur),
                           "pin": {"id": pin["id"], "label": pin["label"], "site": pin["site"], "digits": pin["digits"]},
                           "expires_at": int(deadline), "urgent": unattended or slot != approval}
                await emit_ui(request)
                if getattr(pin_deliveries, "on_request", None) is not None and slot != approval:
                    try:
                        pin_deliveries.on_request(request)   # the server's urgent notification: the phone has to confirm it
                    except Exception:  # noqa: BLE001
                        pass
                say = (" A payment PIN is saved for this site and the user's phone releases it for this payment: if the checkout asks for "
                       "it, use browser_type_payment_pin (never type a PIN yourself).")
            else:
                say = (" A payment PIN is saved for this site but is not released in this run: if the checkout asks for it, the user "
                       "enters it (browser_pin_keypad_card shows the page's keypad in their card).")
        pay_with = card["label"] if card else str(args.get("pay_with") or "").strip()
        ledger.record(ApprovedPayment(owner, host, str(args.get("summary") or "").strip(), money(amount_value, cur),
                                      clean_items(args.get("items")), pay_with, time.time(), slot, path="card_form" if card else "site_method",
                                      amount=amount_value, currency=cur, task_id=(current_turn.get() or {}).get("task_id"),
                                      preapproved=pre is not None, payment_id=(pre or {}).get("id")))
        hint = paths.hint(host) if paths is not None else ""
        return (say + (" " + hint if hint else "") + " If the page then asks to approve the payment outside it (a code, a QR code, a "
                "countdown, a push, a passkey) call payment_step_wait; if it asks for a PIN on a keypad that hides or scrambles its "
                "digits, never press it: call browser_pin_keypad_card.")

    async def confirm(args: dict[str, Any]) -> str:
        out = await confirm_inner(args)
        if orders is not None:
            orders.mark_paid()   # the order's one payment: from here on its steps are covered by this approval only
        cur = current_box.get()   # the receipt check the result asks for is loaded right away (no find_tools round trip)
        if cur is not None and cur[0] is not None:
            cur[0].activate(["purchase_result"], [t.name for t in cur[1]])
        return out

    def order_extra(args: dict[str, Any]) -> dict[str, Any]:
        return {"items": clean_items(args.get("items")), "shipping": shipping_of(args)}

    async def confirm_inner(args: dict[str, Any]) -> str:
        host, amount_value, cur = money_args(args)
        amount = money(amount_value, cur)
        summary = str(args["summary"]).strip()
        card = card_of(args)
        verdict = decided.pop((browser_owner.get(), current_call.get()), None)
        decision, grant, note = verdict if verdict else (None, None, "")
        # a purchase approved through checkout_review is told once, at its outcome (R3-3); confirm_purchase (the older direct path) keeps its
        # notice at the approval as on main
        from_review = bool(args.get("_from_review"))
        review_state = {"state": "approved"} if from_review else {}
        why = why_text(decision, note)
        after = ("Do not add or change anything: if the total on the page is not exactly this, stop and call checkout_review again with "
                 "the new total. Afterwards read the confirmation page and call purchase_result with what it shows (order number, charged "
                 "total, items, cancel terms); then tell the user.")
        if decision is not None and decision.auto and grant is not None:
            # a run of a task the user allowed at setup to buy this, within its limits: no card; recorded, notified, logged
            payment = wallet.record("auto", card, host, summary, amount_value, cur, grant_id=grant["id"]) if wallet else {}
            via = card["label"] if card else (str(args.get("pay_with") or "").strip() or host)
            granted = {"id": grant["id"], "schedule_id": grant["schedule_id"], "scope": grant["scope"], "scope_ref": grant["scope_ref"],
                       "task_name": grant["task_name"], "via": via}
            await emit_ui({"type": "payment_auto", **review_state, "payment": {**payment, **order_extra(args)}, **({"card": _brief(card)} if card else {}),
                           "schedule_grant": granted, "grant": granted})
            grants.use_purchase(grant, host, amount_value, cur)
            if card:
                arm(card, host, "server", None)
            if session:
                session.allow_purchase(host)
            fill = (f" If the page asks for card details, fill them with browser_fill_card(card={card['label']!r}) (never type a card "
                    "number yourself), then call checkout_submit with the review_id." if card else
                    " Now call checkout_submit with the review_id (it needs no second card).")
            return (f"APPROVED by the standing permission the user gave this task at setup (within its cap of "
                    f"{grant['max_amount_text']} per time): {summary}, total {amount}, on {host}. The user is notified.{fill} "
                    "If anything differs from what was expected (another total, new terms, an extra step that asks for money or an "
                    f"account change), stop and call checkout_review again or ask the user. {after}" + await after_ok(args, card, grant, payment if from_review else None))
        if decision is not None and decision.auto and decision.reason in COVER_SOURCES:
            # the owner's pre-approval of this one order, or the allow they gave this schedule's payments: no card now
            payment = wallet.record("approved", card, host, summary, amount_value, cur) if wallet else {}
            via = card["label"] if card else (str(args.get("pay_with") or "").strip() or host)
            await emit_ui({"type": "payment_auto", **review_state, "payment": {**payment, **order_extra(args)}, **({"card": _brief(card)} if card else {}),
                           "preapproval": {"kind": decision.reason, "via": via}})
            if card:
                arm(card, host, "server", None)
            if session:
                session.allow_purchase(host)
            why_cover = ("the order the user approved in advance (one order, within its maximum)" if decision.reason == SOURCE_PREAPPROVAL
                         else "the Allow the user gave this schedule's payments (same shop, same payment method)")
            fill = (f" If the page asks for card details, fill them with browser_fill_card(card={card['label']!r}) (never type a card "
                    "number yourself), then call checkout_submit with the review_id." if card else
                    " Now call checkout_submit with the review_id (it needs no second card).")
            return (f"APPROVED by {why_cover}: {summary}, total {amount}, on {host}. The user is notified.{fill} If anything differs from "
                    f"what was approved (another total, new terms, an extra step that asks for money), stop and call checkout_review "
                    f"again. {after}" + await after_ok(args, card, None, payment if from_review else None))
        if wallet and card:
            fill = (f"If the page asks for card details, fill them with browser_fill_card(card={card['label']!r}) (never type a card "
                    "number yourself), then call checkout_submit with the review_id.")
            if decision is not None and decision.auto:
                payment = wallet.record("auto", card, host, summary, amount_value, cur)
                await emit_ui({"type": "payment_auto", **review_state, "payment": {**payment, **order_extra(args)}, "card": _brief(card)})
                arm(card, host, "server", None)
                if session:
                    session.allow_purchase(host)
                return (f"APPROVED automatically by the user's auto-pay rules (within their limits, on a site they paid at before): "
                        f"{summary}, total {amount}, on {host}, card '{card['label']}'. The user is notified. {fill} {after}"
                        + await after_ok(args, card, None, payment if from_review else None))
            secret: CardSecret | None = None
            source = "server"
            if not card["server_copy"]:
                approval = approval_of_current_call()
                if deliveries is None or not approval or not deliveries.has(approval):
                    raise WalletError(NO_CARD_SENT)
                deadline = deliveries.started(approval)
                await emit_ui({"type": "card_needed", "approval_id": approval, "card": _brief(card), "site": host, "amount": amount_value,
                               "currency": cur, "amount_text": amount, "expires_at": int(deadline or time.time() + card_wait)})
                if session:
                    await session.card(t("Waiting for card details"), force=True)
                secret = await deliveries.wait(approval, card_wait)
                if secret is None:
                    wallet.store.add_vault_log(card["label"], "card-not-sent", f"payment on {host} allowed, but the phone did not send the card", False)
                    raise WalletError(NO_CARD_SENT)
                source = "phone"
            wallet.record("approved", card, host, summary, amount_value, cur)
            arm(card, host, source, secret)
            if session:
                session.allow_purchase(host)
            return (f"APPROVED by the user: {summary}, total {amount}, on {host}, card '{card['label']}'.{why} {fill} {after}"
                    + await after_ok(args, card, None))
        if wallet:
            wallet.record("approved", None, host, summary, amount_value, cur)
        if session:
            session.allow_purchase(host)
        return (f"APPROVED by the user: {summary}, total {amount}, on {host}.{why} Now call checkout_submit "
                f"with the review_id (it needs no second card). {after}" + await after_ok(args, None, None))

    def pay_label(args: dict[str, Any]) -> str:
        """The payment method of a checkout_review in words: the wallet card's nickname, else the payment way the page showed."""
        card = card_of(args)
        return card["label"] if card else " ".join(str(args.get("pay_with") or "").split())

    def source_of() -> str:
        """What covers the payment being approved now: the task's grant, the auto-pay rule, or the owner's card answer."""
        verdict = decided.get((browser_owner.get(), current_call.get()))
        if verdict is not None and verdict[0].auto:
            if verdict[0].reason in COVER_SOURCES:
                return verdict[0].reason
            return "task_grant" if verdict[1] is not None else "auto_rule"
        return "card"

    tools = [Tool(
        "confirm_purchase",
        "Required right before the final click that pays, orders, books or signs up for something with a cost. Shows the user an "
        "Allow/Deny card with exactly what will be bought and the total. Only when it returns APPROVED may you make that click; if the "
        "user declines or does not answer, never pay.",
        {"type": "object", "properties": {
            "summary": {"type": "string", "description": "what is bought with its options, in the user's language"},
            "amount": {"type": "number", "description": "the total the page shows"}, "currency": {"type": "string", "description": "ISO code"},
            "site": {"type": "string", "description": "the shop's address"},
            "pay_with": {"type": "string", "description": "the payment way in words, never a card number"},
            "items": {"type": "array", "description": "each line of the order as the page shows it", "items": {"type": "object", "properties": {
                "name": {"type": "string"}, "options": {"type": "string"},
                "quantity": {"type": "integer"}, "price": {"type": "string"}}}},
            "ship_to": {"type": "string", "description": "the address the order goes to as the page shows it, when the site account's "
                                                         "saved address is used (leave out after browser_fill_shipping)"},
            "coupon": {"type": "string", "description": "a coupon or code applied, if any"},
            **({"card": {"type": "string", "description": "a wallet card's nickname (default card if neither card nor pay_with)"}} if wallet else {})},
         "required": ["summary", "amount", "site"]},
        confirm, requires_approval=True, describe=describe, validate=confirm_validate, declined=declined,
        auto_approve=auto_confirm if (wallet or grants is not None) else None, approval_extra=approval_extra,
    )]
    if session is not None:
        if pay_ledger is None:
            from ..store import Store
            pay_ledger = pay_terms.PayLedger(Store(":memory:"), clock)
        if ledger is not None:   # the end of a task that told a payment marks its attempt rows told: a restart does not tell it again
            ledger.on_told = lambda p: pay_ledger.attempts.mark_told_approval(p.review_id) if getattr(p, "review_id", "") else []
        if ledger is not None:   # whichever way an attempt becomes unknown (purchase_result, a press cut off, a restart), its payment waits
            pay_ledger.attempts.on_unknown = lambda a: ledger.waits_later(str(a.get("owner") or ""), str(a.get("approval_id") or ""))

        def link_review(review_id: str, *, replaces: str = "") -> None:
            if ledger is not None:
                ledger.link(browser_owner.get(), review_id, replaces=replaces)

        def press_review(review_id: str) -> None:
            if ledger is not None:
                ledger.pressed(browser_owner.get(), review_id)

        def flag_review(review_id: str, name: str, value: bool = True) -> None:   # unconfirmed | asked_again: what the end of the task tells the owner
            if ledger is not None:
                ledger.flag(browser_owner.get(), review_id, name, value)
        session.on_asked_again = lambda rid: flag_review(rid, "asked_again")
        def record_pop_up(review_id: str, said: str, verdict: str) -> None:   # the owner's line at the end of the task (turn_engine.payment_notice)
            if ledger is not None:
                ledger.pop_up(browser_owner.get(), review_id, said, verdict)
        tools.extend(_checkout_tools(session, reviews if reviews is not None else Reviews(), confirm=confirm, validate=validate, auto=auto,
                                     describe=describe, declined=declined, approval_extra=approval_extra, money_args=money_args,
                                     ledger=pay_ledger, ask=ask, source_of=source_of, preapprovals=preapprovals, covers=covers,
                                     pay_label=pay_label, link=link_review, pressed=press_review, flag=flag_review, disputed=disputed,
                                     record_pop_up=record_pop_up, grants=grants))
    if ledger is not None and session is not None:
        tools.append(_result_tool(session, ledger, notify=notify, timezone=timezone, clock=clock, attempts=pay_ledger.attempts, grants=grants, ask=ask,
                                  notify_unchecked=notify_unchecked))
    if wallet is None:
        return tools

    async def wallet_cards(args: dict[str, Any]) -> str:
        cards = wallet.cards()
        if not cards:
            return ("The user's wallet has no cards. Pay with what the site holds for the user, or ask for a card with request_card: a "
                    "secure card entry appears in the chat below your message. Never ask for card numbers in chat.")
        lines = []
        for c in cards:
            if c["expired"]:
                state = "EXPIRED: cannot pay"
            elif not c["usable"]:
                state = "details not finished in the app yet: cannot pay"
            elif c["pays_automatically"]:
                state = ("pays automatically within the user's auto-pay limits; it still asks for the first payment on a new site and "
                         "for a payment over a limit")
            else:
                state = f"ASKS EACH TIME [{c['ask_reason']}]: {EXPLAIN.get(c['ask_reason'], c['ask_reason_text'])}"
            mark = " [DEFAULT card]" if c.get("default") else ""
            lines.append(f"- '{c['label']}' ({c['brand']}, ends {c['last4']}, expires {c['exp_month']:02d}/{c['exp_year']}){mark}: {state}")
        head = "Cards in the user's wallet (by the user's nickname; you never see card numbers):\n"
        default = next((c for c in cards if c.get("default")), None)
        which = (f"Pay with the default card '{default['label']}' unless the user or the task names another card"
                 if default else "Use the card the user named; if they named none and there is more than one, ask which")
        return (head + "\n".join(lines) + f"\n{which}. Pass its nickname as checkout_review(card=...) (leaving card and pay_with out "
                "uses the default card). When you tell the user whether a card pays automatically, repeat only what this list says; "
                "never claim anything else about their settings.")

    def fill_validate(args: dict[str, Any]) -> str | None:
        if CARD_NUMBER.search(str(args.get("card") or "")):
            return "never put a card number in a request; name the card by its label from wallet_cards"
        if session is None:
            return "there is no browser"
        card = card_of(args)
        if card is None:
            return f"no card {str(args.get('card') or '')[:40]!r} in the wallet. Cards: {names() or 'none'}"
        a = arms.get(browser_owner.get())
        if a is None or a.card_id != card["id"] or not a.live():
            return (f"no approved payment with '{card['label']}' is open. Call checkout_review with card={card['label']!r} first; "
                    "the card can be typed only right after that")
        if not session.purchase_active(a.host):
            return "the approval for this payment ran out (time or steps). Call checkout_review again"
        here = session.current_host()
        if not _same_site(here, a.host):
            return f"the browser is on {here or 'a blank page'}, but the payment was approved on {a.host}. Card details go only to that site"
        return None

    async def fill_card(args: dict[str, Any]) -> str:
        card = card_of(args)
        a = arms.get(browser_owner.get())
        assert card is not None and a is not None and session is not None   # checked by fill_validate
        secret = a.secret if a.source == "phone" else wallet.open_secret(card["id"])
        if secret is None or not secret.number:
            return (ToolError("error: the card details are no longer here (a card the phone sends is typed once). Call checkout_review again "
                    "if the payment still needs them"))
        try:
            result = await session.fill_card(secret.number, secret.cvc, card["exp_month"], card["exp_year"], card["holder"], card["postal_code"])
        except BrowserPolicyError as e:
            return ToolError(f"error: {e}")
        finally:
            if a.source == "server":
                secret.wipe()
        typed_number = any(f.startswith("number") for f in result.filled)
        if typed_number and a.source == "phone":
            a.wipe()
        if result.filled:
            if paths is not None and typed_number:
                paths.record(a.host, "card_form", "smooth")   # a protected keypad met later in this payment overrides it
            wallet.touch(card["id"])
            wallet.store.add_vault_log(card["label"], "card-filled", f"typed into the checkout on {session.current_host()}")
        await session.card(t("Card details entered") if result.filled else t("Looking for the card fields"), force=True)
        if not result.filled:
            head = (f"No card fields were found on this page{' or its frames' if result.unreachable else ''}"
                    f"{' (could not reach: ' + ', '.join(result.unreachable) + ')' if result.unreachable else ''}. Nothing was typed. "
                    "Choose card payment on the page first if there is such a choice. If the site sends you to its own payment app or a "
                    "separate window, tell the user what is left for them to do.")
        else:
            head = f"Filled in card ••{card['last4']}: {', '.join(result.filled)}."
            if result.missing:
                head += f" Not found: {', '.join(result.missing)} (they may come on the next step, or the site may not need them)."
            if result.unreachable:
                head += f" Frames that could not be reached: {', '.join(result.unreachable)}."
            head += " Check the page, then call checkout_submit with the review_id."
        if result.auth:
            head += "\n" + EXTRA_AUTH_NOTE.format(words=result.auth)
        return head + "\n\n" + data(result.text)   # only the page is data (fenced by the loop); the lines above are this app's own

    tools.append(Tool("wallet_cards", "List the cards in the user's wallet by nickname and last 4 digits (never a number), which one "
                      "is the default, and whether each pays automatically or needs approval.",
                      {"type": "object", "properties": {}}, wallet_cards, read_only=True))
    tools.append(Tool("browser_fill_card", "Type a wallet card into the checkout form of the page you are on, only right after "
                      "checkout_review approved paying with that card on that site. You never see the values.",
                      {"type": "object", "properties": {"card": {"type": "string", "description": "the card's nickname"}}, "required": ["card"]},
                      fill_card, validate=fill_validate))
    return tools


def _same_site(a: str, b: str) -> bool:
    """One site: the same registrable domain by the Public Suffix List (sites.py), so 'pay.example.co.kr' is the site of
    'www.example.co.kr' and 'badexample.co.kr' is not."""
    return same_site(a, b)


# ---------------------------------------------------------------- checkout_review / checkout_submit (tools/checkout.py, pay_terms.py)
def _item_text(args: dict[str, Any]) -> str:
    """The text a standing purchase permission's item (its `what`) is compared with: the order's ITEM LINES when the args come from
    checkout_review (_confirm_args), never the merchant's name (a word of the shop's name is not an item); else the summary as given."""
    return str(args["item_lines"]) if "item_lines" in args else str(args.get("summary") or "")


def _confirm_args(args: dict[str, Any]) -> dict[str, Any]:
    """checkout_review's arguments in the shape the approval machinery above reads (summary, amount, pay_with, items with quantity)."""
    raw = [{"name": it.get("name"), "options": ", ".join(str(v) for v in it.get("variants") or []) if isinstance(it.get("variants"), list) else it.get("options"),
            "quantity": it.get("qty", it.get("quantity")), "price": it.get("unit_price", it.get("price"))}
           for it in (args.get("items") if isinstance(args.get("items"), list) else []) if isinstance(it, dict)]
    merchant = " ".join(str(args.get("merchant") or "").split())
    lines = ", ".join(f"{i['name']} x{i['quantity']}" for i in clean_items(raw))
    out: dict[str, Any] = {"summary": ": ".join(x for x in (merchant, lines) if x), "item_lines": lines, "amount": args.get("total"),
                           "currency": args.get("currency"), "site": args.get("site"), "pay_with": args.get("payment_method"), "items": raw}
    for key in ("card", "ship_to", "coupon"):
        if key in args:
            out[key] = args[key]
    return out


def current_turn_unattended() -> bool:
    """The run going on is one nobody watches (a schedule, a job)."""
    from ..workers import current_turn
    return bool((current_turn.get() or {}).get("unattended"))


def _task_key() -> str:
    from ..workers import current_turn
    return str((current_turn.get() or {}).get("task_id") or "")


def _job_tab() -> bool:
    """A background job's own tab: its attempts are one checkout across all its runs (pick-ups included)."""
    return browser_owner.get().startswith("task:w")


def _owner_request() -> str:
    """The owner's own request words for this task (its request, or a saved job's request): never outside text."""
    from ..workers import current_turn
    return str((current_turn.get() or {}).get("request") or "")


# a payment that names no way to pay: the wallet's default card is not taken as a guess where it would decide on its own (a ready
# checkout_review; a confirm_purchase a task's standing permission covers). The page may charge the site's own balance, and a default
# card kept on the phone would turn that covered payment into a card (p-lotto-replay-fixes)
NO_PAY_WAY = ("Nothing was approved: name how this order is paid. payment_method: the payment way the page uses, in words (the site's "
              "own balance or points, a card or account saved on the site, a transfer); or card: a wallet card's nickname (wallet_cards "
              "lists them). Then call it again with the same terms.")
NO_PAY_WAY_CONFIRM = NO_PAY_WAY.replace("payment_method:", "pay_with:")


# the line a payment card of a scheduled run adds: what its Allow also covers (phase P3)
SCHEDULE_ALLOW_NOTE = N_("Allow also covers this schedule's later orders from this shop with this payment method")
# a covered payment whose total the second reading (amount_reading.py) did not confirm: the card's line (also the notification's
# text) and its total, with both amounts
READ_AGAIN_FOUND = N_("Total {stated}, but a second reading of the page found {second}")
READ_AGAIN_NONE = N_("Total {stated}, but a second reading found no total on the page")
TOTAL_READ_AGAIN = N_("{stated} (read again: {second})")
TOTAL_NOT_READ_AGAIN = N_("{stated} (read again: no total found)")


def read_again_lines(reading: amount_reading.Reading, stated: str) -> tuple[str, str]:
    """(the card's line, the card's total) for a second reading that did not confirm the stated total; `stated` is that total as text."""
    if reading.total_minor is None:
        return t(READ_AGAIN_NONE, stated=stated), t(TOTAL_NOT_READ_AGAIN, stated=stated)
    second = money(reading.total_minor / 10 ** pay_terms.exponent(reading.currency), reading.currency)
    return t(READ_AGAIN_FOUND, stated=stated, second=second), t(TOTAL_READ_AGAIN, stated=stated, second=second)


# what the model is told for each way the press is refused: nothing was paid, and what to do
PRESS_REFUSALS = {
    pay_terms.ORIGIN: "Nothing was paid: the page is on another site than the one the order was approved for. Go back to the approved shop "
                      "and call checkout_review again.",
    pay_terms.AMOUNT: "Nothing was paid: the amount due on the page is higher than the approved total. Read the page, find out why, and "
                      "call checkout_review again with the total the page really shows (never state a higher total to get it through; "
                      "the owner approves it again).",
    pay_terms.CURRENCY_CHANGED: "Nothing was paid: the page's currency is not the approved one. Call checkout_review again with what the "
                                "page shows now.",
    pay_terms.CONDITIONAL: "Nothing was paid: a conditional charge on the page is higher than approved. Call checkout_review again.",
    pay_terms.EXPIRED: "Nothing was paid: the approval has expired. Call checkout_review again (status ready) to ask again.",
    pay_terms.STATE: "Nothing was paid: that approval is no longer valid (used, declined or revoked). Call checkout_review again.",
    pay_terms.SUPERSEDED: "Nothing was paid: the order terms were changed after the approval. Call checkout_review with status draft for "
                          "the current terms, then ready.",
    pay_terms.DIGEST: "Nothing was paid: the order terms differ from the approved ones. Review the order again.",
    pay_terms.PREAPPROVAL: "Nothing was paid: the owner's advance approval for this order was removed or switched off. Call checkout_review "
                           "again (status ready) to ask for the payment as usual.",
}


# the blocks while an order of this task may have gone through (a press happened and its outcome is not settled)
ORDER_MAY_EXIST = ("An order may already have gone through: a pay control of this task was pressed and its outcome is {state}. "
                   "Find it first (the confirmation page, the shop's order list, the owner's mail), then call purchase_result with the "
                   "outcome and the evidence you saw. ")
# an older job of this same scheduled occurrence pressed pay and nobody recorded its outcome (a retry, or "run now" joining it): settle it first,
# from the shop's own page; nothing is pressed or asked meanwhile. {site}, {amount}, {when} come from the payment journal.
SETTLE_EARLIER = ("An earlier attempt of this same scheduled run pressed a pay control at {site} for {amount} ({when}) and nobody has recorded "
                  "whether the order went through. Nothing was pressed and no approval was asked. First read the shop's own order history or its "
                  "confirmation page, then call purchase_result for that attempt: placed (with the order number and the shop's own words) when "
                  "the shop shows the order; not_placed (with what you saw) when the shop's own history clearly shows no such order; unknown "
                  "only when you truly cannot tell from the site. Then call this again.")
# purchase_result recorded placed for that earlier attempt: the occurrence is done
# purchase_result recorded "cannot tell" for that earlier attempt: Kelo does not buy again on a guess, the owner is asked with the card
UNSETTLED_RECORDED = ("Recorded: you could not tell from the site whether the earlier attempt went through (evidence kept). Kelo does not buy "
                      "again on a guess: continue your assignment as usual with checkout_review; the owner will be asked with a card whether "
                      "to buy again. Press nothing without that approval.")
ALREADY_BOUGHT_RECORDED = ("Recorded: the order was placed (evidence kept): it is the earlier attempt of this run. The order is already in: nothing is bought "
                           "now, do not start or press anything. End the job as done and tell the owner, in one plain sentence, that it was "
                           "already bought this time (the order number and the total the page shows: {total}).")
BLOCK_REVIEW = ORDER_MAY_EXIST + "No new payment approval is asked until it is recorded as not placed, with its evidence."
BLOCK_SUBMIT = ORDER_MAY_EXIST + "Nothing was pressed. A second press or a replacement purchase waits for not_placed with its evidence."
BLOCK_NAVIGATE = ORDER_MAY_EXIST + "This tab is not reloaded or navigated meanwhile: the confirmation may be on it. Read it with browser_read."


def _checkout_tools(session: BrowserSession, store: Reviews, *, confirm: Any, validate: Any, auto: Any, describe: Any, declined: Any,
                    approval_extra: Any, money_args: Any, ledger: pay_terms.PayLedger, ask: Any, source_of: Any,
                    preapprovals: Preapprovals | None = None, covers: dict[tuple[str, str], tuple[str, str]] | None = None,
                    pay_label: Any = None, link: Callable[..., None] = lambda *a, **k: None,
                    pressed: Callable[[str], None] = lambda rid: None,
                    record_pop_up: Callable[[str, str, str], None] = lambda rid, said, verdict: None,
                    flag: Callable[[str, str, bool], None] = lambda rid, name, value=True: None,
                    disputed: dict[tuple[str, str], amount_reading.Reading] | None = None, grants: Any = None) -> list[Tool]:
    """The two tools that replace the final pay click. `link(review_id, replaces=...)`: ties the approval to the payment record that
    confirm just wrote (PaymentLedger.link). `pressed(review_id)`: the press of that approval starts: its payment record now waits for
    its check (PaymentLedger.pressed).

    checkout_review(status=draft) records the order terms and runs the ORDER CHECK (order_check.py); no card. checkout_review(status=ready)
    needs a passed check on the same terms (or a change of only the total after one), then finds cover (the owner's task grant or
    auto-pay rule, else the approval card: a payment card, signed on the phone) and writes the payment approval; its id is the review_id.
    Phase P3 (`preapprovals`, pay_preapprovals.py): a one-order pre-approval the order check matched, or a schedule's payment allow
    (same origin, same payment method), covers the payment with no card; `covers` hands that to the purchase judge.
    checkout_submit re-reads the live page and refuses (nothing pressed) when the approval no longer covers it, then presses the control
    recorded at the review. P2 hook: the attempt journal row is written between the re-check and the press.
    A ready review that would be covered with no card, on a page with no total element, first gets the SECOND READING of its amount
    (amount_reading.py); when it does not confirm the stated total, `disputed` holds it and the owner is asked on the payment card."""
    # (device, call id) -> (page probe, control role, control label, frame_key of the frame the control is in; "" = the page itself)
    found: dict[tuple[str, str], tuple[Any, str, str, str]] = {}
    # (device, call id) of a review whose total is 0 and the page does not show 0 as a number (a page may say "free" in words; no word
    # list reads it): the owner approves it on a card, whatever standing permission there is, and checkout_submit takes that approval
    unshown: set[tuple[str, str]] = set()
    # approval id -> what a native pop-up of its press was not accepted for (the press result tells the run; the owner has the purchase_popup line)
    dialog_said: dict[str, str] = {}
    attempts = ledger.attempts
    covers = covers if covers is not None else {}
    disputed = disputed if disputed is not None else {}

    def open_attempt() -> dict[str, Any] | None:
        return attempts.open(browser_owner.get(), _task_key(), any_task=_job_tab())

    def settle_earlier() -> str | None:
        """SETTLE_EARLIER when an older job of this scheduled occurrence left an attempt open that no purchase_result looked at, else None. The
        card for "cannot tell" comes only after that outcome is recorded, never for the mere absence of a result."""
        a = grants.occurrence_unlooked(browser_owner.get()) if grants is not None else None
        return None if a is None else SETTLE_EARLIER.format(site=a.get("site") or "", amount=a.get("amount_text") or "", when=a.get("when") or "")

    def pop_up(rid: str, said: str, verdict: str) -> None:
        """What the owner is told about a native pop-up of the approved payment's press (refused | unjudged_refused | unjudged_answered)."""
        record_pop_up(rid, said, verdict)

    async def answer_press_dialog(message: str, url: str) -> tuple[str, str]:
        """The pop-up of the press, checked by _check_press_dialog. An internal error in the check dismisses the pop-up: the run is told it was
        dismissed because of the error, and the owner gets a purchase_popup line that the purchase did not go through and what the pop-up said."""
        a = open_attempt() or attempts.reserved(browser_owner.get())
        try:
            got = await check_press_dialog(message, url)
        except Exception:  # noqa: BLE001 - nothing is accepted when the check itself fails (no charge happens on a bug)
            log.exception("the approved payment's pop-up could not be checked: dismissed")
            got = ("cancel", POP_UP_INTERNAL.format(said=data(message)))
            if a is not None and a.get("approval_id"):
                pop_up(str(a["approval_id"]), message, "internal_error")
        if got[0] == "cancel" and a is not None and a.get("approval_id"):
            dialog_said[str(a["approval_id"])] = got[1]   # the press's own result says it (the run is told at once)
        return got

    async def check_press_dialog(message: str, url: str) -> tuple[str, str]:
        """A native pop-up raised while checkout_submit presses the approved payment. The order judge reads its message (the same question as
        a layer's: does this confirm exactly the approved order?). Read as this order: accepted, as the one ledger answer of the approval
        (recorded before it is accepted). Read as another question (other, result): dismissed, and the owner is told what it said. No
        verdict: confirm_step.ANSWER_UNREADABLE_POP_UP decides (owner item 37, purchase first: answered, and the owner is told what it said).
        Past the owner's bound (confirm_step.may_answer_further) nothing is accepted."""
        a = open_attempt() or attempts.reserved(browser_owner.get())   # the press under way is reserved until its click returns
        rec = session.press_record()
        if a is None or rec is None or not rec.pressed or not a.get("approval_id"):
            return "cancel", POP_UP_NOT_PRESSING
        if a.get("state") == "reserved":   # the pop-up is the press's own consequence: the ledger says pressed before its answer is recorded
            attempts.pressed(a["id"])
        rid = str(a["approval_id"])
        if not confirm_step.may_answer_further(rec, {}, None):
            rec.third = True
            flag(rid, "asked_again", True)
            return "cancel", POP_UP_THIRD
        approval = ledger.approval(rid) or {}
        info = {"url": url, "tag": "dialog", "type": "confirm", "role": "dialog", "text": message, "words": "", "handler_src": ""}
        got = await session.step_judge.order_step(info, order_of(approval), message) if session.step_judge is not None else None
        said = data(message)
        if got is not None and got[0] != "this_order":
            pop_up(rid, message, "refused")
            return "cancel", POP_UP_REFUSED.format(said=said)
        if got is None and not confirm_step.ANSWER_UNREADABLE_POP_UP:
            pop_up(rid, message, "unjudged_refused")
            return "cancel", POP_UP_UNJUDGED.format(said=said)
        if not attempts.answer(a["id"], "native dialog", confirm_step.ANSWER_LIMIT):
            return "cancel", POP_UP_ANSWERED
        why = ""
        if got is None:   # answered without a verdict: the owner is told what it said, and the run goes on
            pop_up(rid, message, "unjudged_answered")
            why = POP_UP_ACCEPTED_UNJUDGED.format(said=said)
        if rec.answers >= 1:
            flag(rid, "answered_more", True)
        session.mark_answered("dialog")
        flag(rid, "unconfirmed", False)
        return "ok", why
    session.press_dialog = answer_press_dialog

    def nav_block() -> str | None:
        a = open_attempt()
        if a is None or pay_terms.later_stage(a) != "first":   # a later check has begun: it opens the shop's pages to find the order
            return None
        return BLOCK_NAVIGATE.format(state=a["state"])

    session.nav_block = nav_block

    def key() -> tuple[str, str]:
        return browser_owner.get(), current_call.get()

    async def describe_ref(ref: str) -> dict[str, str] | None:
        """The role and label of the control a ref names, and `doc`: which document of the page it is in (checkout.doc_of), so the
        pin looks there only (a control of the same name in another document does not make it ambiguous)."""
        try:
            page = await session.page()
            owner = await session.frame_for(page, ref)
            found = owner.locator(ref_selector(ref)).first
            got = await found.evaluate(DESCRIBE_JS, timeout=3000)
            handle = await found.element_handle(timeout=3000)
            doc = await doc_of(page, await handle.owner_frame()) if handle is not None else None
        except Exception:  # noqa: BLE001 - a ref that cannot be read is refused below
            return None
        return {**got, "doc": doc} if isinstance(got, dict) and got.get("label") else None

    def is_ready(args: dict[str, Any]) -> bool:
        return str(args.get("status") or "draft") == "ready"

    def schedule_run() -> int | None:
        from ..schedules import current_schedule_id
        return current_schedule_id()

    def my_spec() -> dict[str, Any] | None:
        """The owner's active one-order pre-approval for this schedule's run, or for this task (None: none, or the switch is off)."""
        if preapprovals is None or not preapprovals.enabled():
            return None
        sid = schedule_run()
        return preapprovals.active("schedule", str(sid)) if sid else preapprovals.active("task", _task_key())

    def cover_for(args: dict[str, Any]) -> tuple[str, str] | None:
        """(source, id) when the owner's pre-approval or this schedule's payment allow covers these terms with no card, else None."""
        if preapprovals is None or not preapprovals.enabled() or key() not in found:
            return None
        terms, _ = terms_of(args)
        if terms is None:
            return None
        spec = my_spec()
        if spec is not None and preapprovals.covers(spec, terms):
            return SOURCE_PREAPPROVAL, spec["id"]
        sid = schedule_run()
        if sid and pay_label is not None:
            allow = preapprovals.allow_for(sid, terms.merchant_origin, pay_label(_confirm_args(args)), terms.currency)
            if allow is not None:
                return SOURCE_ALLOW, allow["id"]
        return None

    def set_cover(args: dict[str, Any]) -> None:
        if len(covers) > 50:
            covers.clear()
        found_cover = cover_for(args)
        if found_cover is None:
            covers.pop(key(), None)
        else:
            covers[key()] = found_cover

    async def review_hold(args: dict[str, Any]) -> str | None:
        held = await session.hold_for_user(args)
        if held:
            return held
        total = _amount(args.get("total"))
        if total is None or total < 0:
            return None   # validate names the missing total
        probe = await read_page(session, inside=True)
        if probe is None:
            return "The page could not be read. Open the checkout page and read it, then call checkout_review again."
        unshown.discard(key())
        for k in [k for k in disputed if k[0] == key()[0]]:   # a new review of this tab: its earlier second readings are done with
            del disputed[k]
        if not total_shown(probe.text, total):
            if total:
                return (f"The page shows no total of {args.get('total')}. Read the page and call checkout_review with the total it shows "
                        "(copy it as written), or stop if the page does not show the order's total yet.")
            if len(unshown) > 50:
                unshown.clear()
            unshown.add(key())   # a total of 0 the page does not show as a number: not refused, not covered silently (gate_args)
        if not is_ready(args):   # a draft records the terms; no control is needed yet
            if len(found) > 50:
                found.clear()
            found[key()] = (probe, "", "", "")
            return None
        if (pressed_rid := session.pressed_payment()) is not None:   # a payment of this tab is pressed: this page belongs to it
            a = open_attempt()
            return (BLOCK_REVIEW.format(state=a["state"]) + " " if a is not None else "") + ALREADY_PRESSED.format(rid=pressed_rid)
        ref = str(args.get("ref") or "").strip()
        if ref:
            chosen = await describe_ref(ref)
            if chosen is None:
                return f"The control {ref!r} could not be read on this page. Read the page again and pass the ref of the pay control."
        else:
            submits = [c for c in probe.controls if c.get("submit") and c.get("pay_form")] or [c for c in probe.controls if c.get("submit")] \
                or probe.controls
            if not submits:
                return await not_pinned(session, "No pay control was found by the page's structure (a submit button of the checkout form, "
                                        "or a button next to the order total). Pass `ref`: the ref of the pay control from your last reading.")
            chosen = submits[-1]
        want = {"role": str(chosen.get("role") or ""), "label": str(chosen.get("label") or "")}
        pinned = await read_page(session, want, inside=True, doc=chosen.get("doc"))
        if pinned is None or pinned.marked is not True:
            return await not_pinned(session, "The pay control could not be pinned down: more than one control has the same role and name, "
                                    "or it is not visible, or it is in a frame of another site. Pass `ref` of the one that pays, after "
                                    "reading the page again.", ref=bool(ref))
        path_failed(session, False)
        if len(found) > 50:
            found.clear()
        found[key()] = (probe, want["role"], want["label"], pinned.frame)
        return None

    def terms_of(args: dict[str, Any]) -> tuple[pay_terms.Terms | None, str]:
        probe = found[key()][0]
        return pay_terms.terms_from_args(args, origin_of(probe.url))

    def review_validate(args: dict[str, Any]) -> str | None:
        if str(args.get("status") or "draft") not in ("draft", "ready"):
            return "status must be draft (record the terms and run the order check) or ready (ask for the payment approval)"
        if _amount(args.get("total")) is None or _amount(args.get("total")) < 0:   # type: ignore[operator]
            return ("total is required: the order's total the page shows, as a number (0 if it is free; when the page says it is free "
                    "in words, the owner approves it on a card)")
        if not isinstance(args.get("items"), list) or not args["items"]:
            return "items is required: every line of the order as the page shows it, [{name, qty, unit_price, variants, obligations}]"
        floor = lines_floor(args["items"])
        if floor is not None and _amount(args["total"]) < floor - 0.005 and not str(args.get("coupon") or "").strip():   # type: ignore[operator]
            return (f"the total {args.get('total')} is less than the order's lines add up to ({floor:g}). Read the page again and state "
                    "the total due as it shows it; list a discount as a line with a minus sign (-2,000), or name it in coupon")
        if args.get("merchant") is not None and not str(args.get("merchant")).strip():
            return "merchant must name the shop or leave it out"
        if key() not in found:
            return "the page was not checked: open the checkout page, read it, and call checkout_review again"
        terms, why = terms_of(args)
        if terms is None:
            return why
        if (problem := validate(_confirm_args(args), summary_check=False)) is not None:
            return problem
        if is_ready(args):
            if not str(args.get("card") or "").strip() and not str(args.get("payment_method") or "").strip():
                return NO_PAY_WAY   # never the wallet's default card as a guess (card_of)
            if (a := open_attempt()) is not None:
                return BLOCK_REVIEW.format(state=a["state"])
            if (earlier := settle_earlier()) is not None:
                return earlier
            sid = schedule_run()
            if (preapprovals is not None and sid and preapprovals.enabled() and preapprovals.lapsed("schedule", str(sid))
                    and (current_turn_unattended()) and cover_for(args) is None):
                return ("The owner's pre-approval for this schedule's order has expired and nothing else covers this payment. Nothing was "
                        "paid. Stop here and say so in the run's report; a scheduled run never asks for a new approval.")
            latest = ledger.latest(browser_owner.get(), _task_key())
            if pay_terms.check_needed(latest, terms):
                return ("the order check has not passed for these terms (items, variants, quantities, delivery, dates, address, "
                        "cancellation, other obligations). Call checkout_review with status draft first, act on its answer, then call "
                        "it with status ready and the same terms")
        return None

    async def draft(args: dict[str, Any]) -> str:
        terms, _ = terms_of(args)
        assert terms is not None
        found.pop(key(), None)
        owner, task = browser_owner.get(), _task_key()
        latest = ledger.latest(owner, task)
        spec = my_spec()
        unmatched = spec is not None and (spec["matched_digest"] != terms.digest or spec["matched_origin"] != terms.merchant_origin)
        if not pay_terms.check_needed(latest, terms) and not unmatched:   # only the total (or the payment way) changed after a passed check: a terms update
            ledger.add_terms(owner, task, terms, "draft", float(latest["checked_at"]))   # type: ignore[index]
            return json.dumps({"status": "draft", "verdict": "confirm", "reason": "terms update: only the total changed after a passed "
                               "order check"}) + "\nNow call checkout_review with status ready and the same terms to ask for the payment approval."
        tid = ledger.add_terms(owner, task, terms, "draft", None)
        verdict = await order_check.run(ask, _owner_request(), terms, spec["spec"] if spec is not None else None)
        if verdict["verdict"] == "confirm":
            ledger.mark_checked(tid)
            if spec is not None and verdict.get("within_spec") is True:   # the one place a pre-approved spec is compared to a cart
                preapprovals.matched(spec["id"], terms.digest, terms.merchant_origin)   # type: ignore[union-attr]
            nxt = ("Now call checkout_review with status ready and the same terms to ask for the payment approval. Nothing is paid or "
                   "approved yet.")
        elif verdict["verdict"] == "change":
            nxt = ("The cart does not match the request. Fix the cart as described in `change` (never pay it as it is), read the page, "
                   "and call checkout_review with status draft again.")
        else:
            nxt = ("The request leaves a choice open that only the owner decides: ask the owner in the chat and wait for the answer; in a "
                   "run nobody watches, stop here, leave the order unpaid and name the open choice in your report. Do not pick for them.")
        return json.dumps({"status": "draft", **verdict}, ensure_ascii=False) + "\n" + nxt

    async def ready(args: dict[str, Any]) -> str:
        terms, _ = terms_of(args)
        assert terms is not None
        prior = prior_cover(args)
        replaced = None
        if prior is not None and key() in disputed:   # the second reading did not confirm the total: the owner's card decides
            replaced, prior = prior, None
        probe, role, label, frame = found.pop(key())
        owner, task = browser_owner.get(), _task_key()
        latest = ledger.latest(owner, task)
        if prior is not None:   # only the total (or the payment way) changed and it is within what the owner approved: no new ask
            out = "The approval you already have covers this total; the owner is not asked again."
            tid = ledger.add_terms(owner, task, terms, "ready", float(latest["checked_at"]))   # type: ignore[index]
            pid = ledger.add_approval(terms, tid, owner, task, prior["source"], prior["approval_id"], bool(prior["signed"]),
                                      float(prior["expires_at"]), prior["approved_total_minor"], prior["approved_conditional_minor"])
            link(pid, replaces=str(prior["id"]))
            ledger.set_state(prior["id"], "revoked")   # one live approval per order: the new row replaces it
        else:
            source = source_of()   # task_grant / auto_rule / card, or a P3 cover (preapproval, schedule_allow)
            cover = covers.pop(key(), None) if source in COVER_SOURCES else None
            covers.pop(key(), None)
            out = await confirm({**_confirm_args(args), "_from_review": True})
            tid = ledger.add_terms(owner, task, terms, "ready", float(latest["checked_at"]))   # type: ignore[index]
            card = approval_of_current_call() or None
            expires = ledger.clock() + pay_terms.APPROVAL_SECONDS
            if cover is not None:   # the approval carries the cover's id; a pre-approval lives until the spec's expiry
                card = cover[1]
                if source == SOURCE_PREAPPROVAL and (row := preapprovals.get(cover[1])) is not None:   # type: ignore[union-attr]
                    expires = float(row["expires_at"])
            pid = ledger.add_approval(terms, tid, owner, task, source, card, bool(card) and source == "card", expires)
            link(pid, replaces=str(replaced["id"]) if replaced is not None else "")
            if replaced is not None:
                ledger.set_state(replaced["id"], "revoked")   # one live approval per order: the new row replaces it
            sid = schedule_run()
            if (source == "card" and sid and preapprovals is not None and preapprovals.enabled() and pay_label is not None):
                # the owner's Allow on a scheduled task's payment card also covers its later purchases: same shop, same payment method
                preapprovals.allow_add(sid, terms.merchant_origin, pay_label(_confirm_args(args)), terms.currency, card or "")
        host, total, cur = money_args(_confirm_args(args))
        rv = store.add(owner, host, probe, role, label, total, cur, rid=pid, frame=frame)
        rv.approved, rv.total_unshown = True, key() in unshown
        unshown.discard(key())
        disputed.pop(key(), None)
        at_approval = await visible_controls(session)
        session.await_press(at_approval, rv.id, site_key(urlsplit(str((ledger.approval(pid) or {}).get("merchant_origin") or "")).hostname or ""))   # pressed by checkout_submit only; what the page shows now is not its finish
        rv.controls = at_approval           # ...and what is new on the page after the press is its confirm step (confirm_step.py)
        where = f"{probe.path} (in a frame of the page)" if frame else probe.path
        return (json.dumps({"review_id": pid, "approved": True}) + f"\nRecorded pay control: {role} {label!r} on {where}. "
                f"Pay with checkout_submit(review_id={pid!r}); never with a plain click. " + out)

    async def review(args: dict[str, Any]) -> str:
        return await (ready(args) if is_ready(args) else draft(args))

    def prior_cover(args: dict[str, Any]) -> dict[str, Any] | None:
        """An approval of this task that still covers these (ready) terms: same order, same site and currency, total within it."""
        if key() not in found:
            return None
        terms, _ = terms_of(args)
        prior = ledger.live_approval(browser_owner.get(), _task_key())
        return prior if terms is not None and prior is not None and pay_terms.covers_terms(prior, terms, ledger.clock()) else None

    async def amount_confirmed(args: dict[str, Any], fn: Any) -> bool:
        """A ready review that would be covered with no card: True when the page has a total element (the structure decides at the
        press: checkout_submit, amount_over) or the second reading (amount_reading.py) finds the same total; otherwise it is recorded
        in `disputed`, the purchase judge records why it asks (judge: amount_reading), and False: the owner decides on the card."""
        if key() not in found:
            return False
        probe = found[key()][0]
        if probe.totals:
            return True
        terms, _ = terms_of(args)
        if terms is None:
            return False
        reading = await amount_reading.read(ask, probe.text, terms)
        if reading.agrees(terms):
            return True
        disputed[key()] = reading
        covers.pop(key(), None)
        fn(_confirm_args(args))   # the decision the card, its answer and a Deny then read
        return False

    def gate_args(fn: Any) -> Any:
        # a draft asks for nothing (the approval comes with ready); a ready inside an earlier approval's amounts asks nothing again;
        # a ready the owner's pre-approval or this schedule's allow covers is decided by the purchase judge (covers); every ready that
        # would go with no card is first checked by the second reading of its amount when the page has no total element
        async def gate(args: dict[str, Any]) -> bool:
            if is_ready(args) and key() in unshown:
                return False   # a total of 0 the page does not show as a number: the owner approves it on a card
            if not is_ready(args):
                return True
            if prior_cover(args) is None:
                set_cover(args)
                if not fn(_confirm_args(args)):
                    return False
            return await amount_confirmed(args, fn)
        return gate

    async def describe_review(args: dict[str, Any]) -> str:
        line = await describe(_confirm_args(args))   # a disputed amount's both amounts come first (describe)
        if preapprovals is not None and schedule_run() and preapprovals.enabled():   # the owner is told what Allow also covers
            line += " · " + t(SCHEDULE_ALLOW_NOTE)
        return line

    def review_extra(approval_id: str, args: dict[str, Any]) -> dict[str, Any]:
        return approval_extra(approval_id, _confirm_args(args))   # a disputed amount's total shows both amounts (approval_extra)

    item = {"type": "object", "properties": {
        "name": {"type": "string"}, "qty": {"type": "integer"},
        "unit_price": {"type": "string"},
        "variants": {"type": "array", "items": {"type": "string"}, "description": "size, colour, plan: every choice made for the line"},
        "obligations": {"type": "array", "items": {"type": "string"}, "description": "what the line commits to (a subscription, a deposit)"}},
        "required": ["name"]}
    review_tool = Tool(
        "checkout_review",
        "Required before paying, ordering or booking anything with a cost, in two calls with the same terms. status draft (default): "
        "records the order terms and checks the cart against what the owner asked; answers confirm, change or open_choice; asks nobody. "
        "status ready (only after confirm): asks for the payment approval unless the owner's standing permission or auto-pay covers it; "
        "returns {review_id, approved: true}; then pay with checkout_submit. The page must show the total. A change of items, variants, "
        "quantities, delivery, dates, address or cancellation terms needs a new draft; a higher total, another currency or another site "
        "needs a new approval. On a checkout page the plain click and press tools refuse.",
        {"type": "object", "properties": {
            "status": {"type": "string", "enum": ["draft", "ready"]},
            "site": {"type": "string", "description": "the shop's address"},
            "merchant": {"type": "string", "description": "the shop's name"},
            "items": {"type": "array", "description": "each line as the page writes it (never translated)", "items": item},
            "total": {"type": "number", "description": "the total the page shows (what is due now, with shipping and tax)"},
            "currency": {"type": "string", "description": "ISO 4217 code of the page's currency (never guessed from a symbol)"},
            "conditional_total": {"type": "number", "description": "the most that may be charged later under conditions (a deposit, a fee), if any"},
            "conditional_terms": {"type": "string", "description": "when that conditional charge applies"},
            "delivery": {"type": "string", "description": "the delivery way and speed as the page shows it"},
            "dates": {"type": "string", "description": "dates of the order (delivery, stay, event)"},
            "cancellation": {"type": "string", "description": "the cancellation or return terms as the page shows them"},
            "other_obligations": {"type": "array", "items": {"type": "string"}, "description": "any other commitment the order makes"},
            "payment_method": {"type": "string", "description": "the payment way in words, never a card number"},
            "card": {"type": "string", "description": "a wallet card's nickname (ready needs card or payment_method)"},
            "ship_to": {"type": "string", "description": "the address the order goes to as the page shows it (kept only as a digest)"},
            "coupon": {"type": "string", "description": "a coupon or code applied, if any"},
            "ref": {"type": "string", "description": "only for ready, when the pay control is not the checkout form's submit button: its ref"}},
         "required": ["site", "items", "total", "currency"]},
        review, requires_approval=True, hold=review_hold, validate=review_validate, describe=describe_review, declined=declined_review(declined),
        auto_approve=gate_args(auto), approval_extra=review_extra)

    def submit_validate(args: dict[str, Any]) -> str | None:
        rv = store.get(str(args.get("review_id") or ""))
        if rv is None:
            return "no such review (or it is older than 20 minutes): call checkout_review again"
        if rv.owner != browser_owner.get():
            return "that review belongs to another browser tab"
        if not rv.approved:
            return "that review was not approved"
        if args.get("ref"):   # the confirm step of a payment that was pressed: the same approval, checked in submit
            return None if rv.used else "ref continues a payment that checkout_submit already pressed: call checkout_submit without it first"
        if rv.used:
            return "that review was already submitted: read the confirmation page and call purchase_result"
        if (a := open_attempt()) is not None:
            return BLOCK_SUBMIT.format(state=a["state"])
        return settle_earlier()

    def refused(code: str) -> Any:
        return Ours(PRESS_REFUSALS[code])

    def order_of(approval: dict[str, Any]) -> dict[str, Any]:
        """The approved order as the judge is shown it: the items with their quantities and variants, the total and the currency."""
        terms = ledger.terms(approval["terms_id"]) or {}
        items = [{"name": str(i.get("name") or ""), "qty": i.get("quantity", i.get("qty")), "variants": i.get("variants") or []}
                 for i in (terms.get("items") or []) if isinstance(i, dict)]
        currency = str(approval["currency"])
        return {"items": items, "total": pay_terms.money_minor(int(approval["approved_total_minor"]), currency), "currency": currency}

    async def live_stop(rv: Any, cand: Any = None) -> str | None:
        """Why nothing more of this approved payment may be pressed, read from the page as it is now (the same checks as the first press:
        site, currency, amount due, expiry, the approved total still shown) and, for a chosen control, that its OWN document is on the
        approved site, as the words for the run; None = go on."""
        approval = ledger.approval(rv.id)
        probe = await read_page(session, None, inside=True)
        if approval is None or probe is None:
            return "Nothing more was pressed: the page cannot be read now."
        rec = session.press_record()
        if cand is not None and rec is not None and not same_site(urlsplit(str(cand.info.get("url") or "")).hostname or "", rec.site):
            return PRESS_REFUSALS[pay_terms.ORIGIN].replace("Nothing was paid", "Nothing more was pressed", 1)
        cur = pay_terms.iso_currency(probe.currency)
        over = amount_over(probe.totals, approval["approved_total_minor"] / 10 ** pay_terms.exponent(approval["currency"]))
        amount = pay_terms.minor_units(over, approval["currency"]) if over is not None else None
        code = pay_terms.refusal_code(approval, ledger.terms(approval["terms_id"]), origin=origin_of(probe.url), amount_minor=amount,
                                      currency=cur, conditional_minor=None, now=ledger.clock(), continuing=True)
        if code is not None:
            return PRESS_REFUSALS[code].replace("Nothing was paid", "Nothing more was pressed", 1)
        if not total_shown(probe.text, rv.total) and over is None and not rv.total_unshown:
            return "Nothing more was pressed: the page no longer shows the approved total."
        return None

    def answer_confirmation(rv: Any, aid: str, how: str, control: str, frame: str = "", text: str = "", question: str = "") -> bool:
        """The ONE answer of this approval: the ledger first (atomic: True only for the first), then the tab's record. False = already answered.
        `frame`, `control`: the slot the answer clicked (a site that asks again at it is the next confirmation)."""
        if not attempts.answer(aid, control, confirm_step.ANSWER_LIMIT):
            return False
        if (rec := session.press_record()) is not None and rec.answers >= 1:   # a second answer under the approval: the owner is told to check
            flag(rv.id, "answered_more", True)
        session.mark_answered(how, (frame, control, text, question))
        flag(rv.id, "unconfirmed", False)
        return True

    def one_payment(rv: Any, rec: Any) -> str:
        return ONE_PAYMENT.format(rid=rv.id, answered=" and the confirmation it opened answered" if rec is not None and rec.answered else "")

    def at_answered_slot(rec: Any, c: Any) -> bool:
        """The control sits at the slot the last answer clicked: a site that asks again there is a confirmation, not a result."""
        return rec.slot is not None and (c.key, c.path) == (rec.slot[0], rec.slot[1])

    async def carry(rv: Any, aid: str, text: str) -> tuple[str, str, str]:
        """After the press of the approved payment: the confirmation that press itself opened is answered when exactly one of its controls is
        judged to confirm THIS order; then the confirmation that answer opened (if any) is answered the same way, while the answers under this
        approval stay under confirm_step.may_answer_further (the owner's number, item 37). Every answer is recorded in the ledger before its
        click. What the page shows after the last answer is the result and is never read for pressing. (the page after the last press, what
        was pressed, what is left for the run to say)"""
        rec = session.press_record()
        if rec is None:
            return text, "", ""
        if rec.answered == "dialog":   # the site's own confirm pop-up was OK'd during the press: that answer is in the ledger (answer_press_dialog)
            flag(rv.id, "unconfirmed", False)
            return text, "", CONFIRM_THIRD if rec.third else ""
        approval = ledger.approval(rv.id) or {}
        said = left = ""
        still_open = False
        while True:
            cands = await confirm_step.opened(session, rec)
            if not cands:
                break
            await confirm_step.judge(session, cands, order_of(approval))
            cands = [c for c in cands if c.answer != "same"]   # the question already answered, still showing (the judge read both texts): never pressed
            if not cands:
                break
            yes = [c for c in cands if c.answer == "this_order"]
            if not yes and rec.answers >= 1 and all(c.answer == "result" or (c.answer == "other" and not at_answered_slot(rec, c)) for c in cands):
                # after an answer: controls of the result (a receipt's close) await nothing; controls the judge reads as another question ("other")
                # are not pressed and are not told to the run as awaiting, but a layer of the press still open ends unconfirmed (the owner's line)
                still_open = any(c.answer == "other" for c in cands)
                break
            if not (len(yes) == 1 and all(c.answer in ("this_order", "other") for c in cands)):   # none unread or already a result
                words = ", ".join(f"{button_text(c.label)} ({c.answer or 'the judge gave no answer'})" for c in cands)
                left = CONFIRM_AWAITING.format(words=data(words), rid=rv.id)
                session.set_awaiting(tuple(button_text(c.label) for c in cands if c.answer in (None, "this_order")))   # the note, kept fresh
                break
            c = yes[0]
            if why := await live_stop(rv, c):
                left = CONFIRM_STOPPED.format(reason=why)
                break
            if not confirm_step.may_answer_further(rec, approval, c.info):   # a third confirmation: not pressed, the owner is told
                left = CONFIRM_THIRD
                session.set_awaiting((button_text(c.label),))
                flag(rv.id, "asked_again", True)
                break
            if not answer_confirmation(rv, aid, "carry", c.path, c.key, c.label, c.question):
                left = " [" + one_payment(rv, rec) + "]"
                break
            session.set_baseline(await visible_controls(session))   # the controls just before this answer's click: the next one must be new
            text = await session.click(c.path, frame=c.owner)
            said += CONFIRM_CARRIED.format(pressed=data(button_text(c.label)))
        flag(rv.id, "unconfirmed", bool(left) or still_open)
        return text, said, left

    async def submit_ref(rv: Any, approval: dict[str, Any], ref: str) -> Any:
        """The confirmation the press opened, named by its ref from the reading after the press: answered once, through the same ledger answer
        and the same site rule as the carry, never after the answer or a result."""
        a = open_attempt()
        rec = session.press_record()
        if a is None or a.get("approval_id") != approval["id"] or rec is None or not rec.pressed:
            return Ours(CONFIRM_GONE)
        info = await session.read_target(ref)
        if info is None:
            return Ours("Nothing was pressed: that ref is not on the page now. Read the page and pass the ref of the control that confirms the order.")
        if not same_site(urlsplit(str(info.get("url") or "")).hostname or "", rec.site):   # the control's OWN document, against the approval's site
            return Ours(PRESS_REFUSALS[pay_terms.ORIGIN])
        newness = after_press(rec.approval, info)
        if newness == ANOTHER_PURCHASE:
            return Ours(CONFIRM_NOT_NEW)
        if newness == CANNOT_TELL:
            return Ours(CONFIRM_UNKNOWN)
        if not confirm_step.may_answer_further(rec, approval, info):
            return Ours(one_payment(rv, rec))
        cand = await confirm_step.candidate_of(session, info)
        if cand is None:
            return Ours(CONFIRM_UNKNOWN)
        same_slot = confirm_step.at_slot(rec, cand)
        if same_slot and await confirm_step.unchanged(rec, cand):
            return Ours(one_payment(rv, rec))   # the confirmation already answered, exactly the same words and question: not pressed again
        answered = (rec.slot[2], rec.slot[3]) if same_slot else None   # the order judge reads whether a changed text there is a new question
        if not opened_by_press(rec, info, reused=same_slot):
            return Ours(CONFIRM_NOT_OPENED)
        text_of_part = await confirm_step.question(cand)
        if not text_of_part.strip():   # the part of the page it sits in cannot be read: the order cannot be checked, so nothing is pressed
            return Ours(CONFIRM_UNKNOWN)
        if same_slot and session.step_judge is None:
            return Ours(CONFIRM_UNKNOWN)   # a control at an answered slot is pressed again only on the order judge's reading of both texts
        if session.step_judge is not None:
            got = await session.step_judge.order_step(info, order_of(approval), text_of_part, *([answered] if answered is not None else []))
            if got is not None and got[0] == "same":
                return Ours(one_payment(rv, rec))   # the judge reads it as the question already answered, still showing
            if same_slot and got is None:
                return Ours(CONFIRM_UNKNOWN)   # no verdict, no second press at an answered slot
            if got is not None and got[0] in ("other", "result"):
                return Ours("Nothing was pressed: that control does not confirm the approved order as the page shows it (" + data(got[1] or got[0]) +
                            "). If the page shows the order is done, call purchase_result.")
        if why := await live_stop(rv, cand):
            return Ours(why)
        if not answer_confirmation(rv, a["id"], "ref", info.get("control_path") or ref, str(info.get("frame_key") or ""),
                                   cand.label, text_of_part):
            return Ours(one_payment(rv, rec))
        text = await session.click(ref)
        head = f"Pressed the control you named ({data(button_text(cand.label))}) as part of the same approved payment. "
        return ToolOutput(text=text, head=head,
                          tail=" Read the confirmation page and call purchase_result with the outcome (placed only when the shop's own confirmation "
                               "shows the order; not_placed with what you saw; unknown when neither is clear), then tell the user.")

    async def submit(args: dict[str, Any]) -> Any:
        session.submitting(True)   # only this tool's own press answers a native pop-up of the site OK (BrowserSession.on_dialog)
        try:
            return await submit_inner(args)
        finally:
            session.submitting(False)

    async def submit_inner(args: dict[str, Any]) -> Any:
        rv = store.get(str(args["review_id"]))
        assert rv is not None
        approval = ledger.approval(rv.id)
        if approval is None:
            return Ours("Nothing was paid: no payment approval is recorded for that review. Call checkout_review again.")
        if args.get("ref"):
            return await submit_ref(rv, approval, str(args["ref"]))
        changed = Ours("Nothing was paid: the page changed: review again (call checkout_review once more with what the page shows now)")
        probe = await read_page(session, {"role": rv.role, "label": rv.label}, inside=True, doc=rv.frame)   # the document it was pinned in
        if probe is None:
            return changed
        origin = origin_of(probe.url)
        cur = pay_terms.iso_currency(probe.currency)
        over = amount_over(probe.totals, approval["approved_total_minor"] / 10 ** pay_terms.exponent(approval["currency"]))
        amount = pay_terms.minor_units(over, approval["currency"]) if over is not None else None
        code = pay_terms.refusal_code(approval, ledger.terms(approval["terms_id"]), origin=origin, amount_minor=amount, currency=cur,
                                      conditional_minor=None, now=ledger.clock())   # no page shows a conditional charge in its structure
        if code is not None:
            return refused(code)
        if preapprovals is not None and not preapprovals.still_valid(approval):   # removed, revoked or switched off since the review
            return refused(pay_terms.PREAPPROVAL)
        if probe.path != rv.path or probe.marked is not True or probe.frame != rv.frame or (not total_shown(probe.text, rv.total) and over is None and not rv.total_unshown):
            return changed
        baseline = await visible_controls(session)   # what the page shows as the press begins: what is new after it is the confirm step
        aid = attempts.reserve(approval, browser_owner.get(), _task_key())   # the journal row comes before the press
        pressed(approval["id"])
        session.mark_pressed(baseline)   # from here the confirmation this press opens is the one thing the carry or a ref may answer, once
        if preapprovals is not None and approval["source"] == SOURCE_PREAPPROVAL:
            preapprovals.mark_used(approval["approval_id"])   # one order
        try:
            # in the frame it was pinned in at the review (inside_frames), else where the page has it
            text = await (session.click(probe.target, frame=probe.owner) if probe.owner is not None else session.click(probe.target))
        except BaseException:
            attempts.settle(aid, "unknown", "the press was started and then failed or was cut off: nobody saw whether it went through")
            rv.used = True
            ledger.set_state(approval["id"], "used")
            raise
        attempts.pressed(aid)
        rv.used = True
        ledger.set_state(approval["id"], "used")
        await session.card(t("Placing the order"), force=True)
        text, said_more, left = await carry(rv, aid, text)   # the confirmation this press opened, answered once (confirm_step.py)
        if note := dialog_said.pop(rv.id, ""):   # a native pop-up of this press that was not accepted: the run is told in this result
            left = " [" + note + "]" + left
        return ToolOutput(text=text, head=f"Pressed the recorded pay control ({rv.role} {rv.label!r}). " + said_more,
                          tail=left + " Read the confirmation page and call purchase_result with the outcome (placed only when the shop's own confirmation shows "
                               "the order; not_placed with what you saw; unknown when neither is clear), then tell the user.")

    submit_tool = Tool(
        "checkout_submit", "Press the pay control recorded by an approved checkout_review (status ready). Before it presses, it re-reads the "
        "page and refuses (nothing is paid) when the site, the amount due, the currency or the order terms differ from what was approved, "
        "or the approval expired. Answers the confirmations it opens if they confirm this order. ref: only if the result asks.",
        {"type": "object", "properties": {"review_id": {"type": "string"}, "ref": {"type": "string"}},
         "required": ["review_id"]},
        submit, untrusted=True, source="page", validate=submit_validate, hold=session.hold_for_user)
    return [review_tool, *session.with_deadline([submit_tool])]


def declined_review(declined: Any) -> Any:
    return lambda args: declined(_confirm_args(args))


# ---------------------------------------------------------------- purchase_result: the receipt against what was approved
RESULT_CHECKED = "Checked: matches what was approved."


def _line_text(item: Any) -> str:
    """An approved or receipt line as one phrase, in the page's own words: name, options, quantity."""
    if not isinstance(item, dict):
        return str(item or "")
    qty = item.get("quantity")
    return " ".join(x for x in (str(item.get("name") or "").strip(), str(item.get("options") or "").strip(),
                                f"x{qty}" if qty not in (None, "", 1) else "") if x)


def _result_tool(session: BrowserSession, ledger: Any, *, notify: Any = None, timezone: Any = None, clock: Any = time.time,
                 attempts: Any = None, ask: Any = None, notify_unchecked: Any = None, grants: Any = None) -> Tool:
    """After a payment: the confirmation page's order number, total, items and cancel terms, checked against what was approved
    (assistant.receipt). Owner's rule (2026-11-23): a charge that differs (a higher total, another item, option or quantity) is never
    cancelled by Kelo. The order is recorded as placed with the difference noted, the owner gets one urgent notice, and the report
    names the approved amount, the shop's amount, what differs and the order number, and offers to cancel; cancelling is a separate
    task, done only when the owner asks. Nothing here acts on the shop, so no card is asked. Recording any outcome also ends the
    purchase's click window (end_window)."""
    from ..receipt import MONEY_KINDS, Check, cancel_terms, compare
    from ..receipt_judge import ReceiptJudge

    def pick(args: dict[str, Any]) -> tuple[Any, str]:
        """(the payment this receipt is of, "" | "none" | "several"): PaymentLedger.receipt_of with what the call identifies."""
        from ..receipt import parse_money
        a = result_open()
        total, currencies = parse_money(args.get("charged_total"))

        def fits(p: Any) -> bool:   # the receipt's total is this payment's approved total
            return (total is not None and p.amount is not None and (not currencies or p.currency in currencies)
                    and pay_terms.minor_units(total, p.currency) == pay_terms.minor_units(p.amount, p.currency))
        return ledger.receipt_of(browser_owner.get(), current_task(), any_task=_job_tab(),
                                 review_id=str(a["approval_id"]) if a is not None else "",
                                 order_no=" ".join(str(args.get("order_no") or "").split()),
                                 host=session.current_host(), fits=fits)

    def pay(args: dict[str, Any]) -> Any:
        return pick(args)[0]

    def current_task() -> int | None:
        from ..workers import current_turn
        return (current_turn.get() or {}).get("task_id")

    def tz() -> str:
        try:
            return str(timezone() or "") if timezone is not None else ""
        except Exception:  # noqa: BLE001
            return ""

    def outcome_of(args: dict[str, Any]) -> str:
        return str(args.get("outcome") or "placed")

    def journal_open() -> dict[str, Any] | None:
        """The attempt of this owner/task that still waits for its outcome (pressed or unknown), None when there is none. A job's tab
        counts every run of the job: a picked-up run sees the press of the run it was cut from (job_cuts.py)."""
        return attempts.open(browser_owner.get(), _task_key(), any_task=_job_tab()) if attempts is not None else None

    def result_open() -> dict[str, Any] | None:
        """The attempt purchase_result records an outcome for: this tab's open one, else an open one (reserved, pressed or unknown) of an
        older job of the SAME schedule occurrence (a try again starts a new job on a new tab): the job reads the shop's own page first and
        settles it (never a second press before that). The blocks above keep using journal_open: they are about this tab."""
        a = journal_open()
        if a is None and grants is not None and attempts is not None:
            a = grants.occurrence_open(browser_owner.get())
        return a

    def validate(args: dict[str, Any]) -> str | None:
        out = outcome_of(args)
        if out not in ("placed", "not_placed", "unknown"):
            return "outcome must be placed, not_placed or unknown"
        if out != "placed" and result_open() is None:
            return "no pressed or unknown attempt of this task is waiting for an outcome"
        if out == "placed" and not str(args.get("order_no") or "").strip():
            return "order_no is required: the order, booking or receipt number as the page shows it"
        if out != "placed" or result_open() is not None:
            evidence = " ".join(str(args.get("evidence") or "").split())
            if not evidence:
                return ("evidence is required: for placed, the words of the SHOP's own confirmation (an order number or confirmation "
                        "text on the shop's page; a spinner, an accepted card or a payment provider's success page is not one); for "
                        "not_placed, what you saw that shows nothing was ordered (e.g. the cart is still full, an error on the page); "
                        "for unknown, what you saw")
            if CARD_NUMBER.search(evidence):
                return "it contains what looks like a card number. Never put card numbers in a request"
        if out != "placed":
            return None
        if any(CARD_NUMBER.search(str(args.get(k) or "")) for k in ("order_no", "charged_total", "items", "cancel")):
            return "it contains what looks like a card number. Never put card numbers in a request"
        p, why = pick(args)
        if p is None and why == "several":
            return ("more than one payment of this task waits for its receipt check here and nothing in this call tells which one this "
                    "receipt is of (its order number, site and total match none or several of them): nothing was compared. Do not check "
                    "again; tell the owner each payment you made (amount and what) and that they should look at those orders themselves")
        if p is None and result_open() is not None:   # an open attempt whose payment record is gone (a restart), or an older job's of this occurrence
            return None                          # recorded without a compare (result says so)
        if p is None:
            return ("no approved payment here: purchase_result checks the receipt of a payment that checkout_review approved in this "
                    "task (within the last half hour), on this browser tab")
        if p.state == "closed":
            return None
        from ..receipt import parse_money
        if parse_money(args.get("charged_total"))[0] is None:
            return "charged_total is required: the total the confirmation page shows, as the page writes it (number and currency)"
        if args.get("items") is not None and not isinstance(args.get("items"), list):
            return "items must be a list of {name, options, quantity}"
        if p.items and not clean_items(args.get("items")):
            return "items is required: every line of the receipt (name, options, quantity), copied from the confirmation page"
        if args.get("cancel") is not None and not isinstance(args.get("cancel"), dict):
            return "cancel must be an object {free_until, fee, how} copied from the page, or null when the page gives no cancel terms"
        return None

    async def judge(args: dict[str, Any]) -> tuple[str, Any]:
        """(kind, details): closed | match | lower | unchecked | differs (with the page's cancel terms, only to report them). The money is
        decided in code (receipt.compare); an item, option or quantity the word check could not match goes to the JSON judge
        (receipt_judge.py): not the same -> differs with both wordings; no answer -> unchecked (never an alarm, never a silent match)."""
        p = pay(args)
        if p.state == "closed":
            return "closed", None
        receipt = clean_items(args.get("items"))
        chk = compare(p.amount, p.currency, p.items, args.get("charged_total"), receipt)
        if chk.ok:
            return ("match" if chk.status == "match" else "lower"), chk
        money = [i for i in chk.issues if i.kind in MONEY_KINDS]
        flagged = sorted({i.index for i in chk.issues if i.kind not in MONEY_KINDS})
        verdicts = (await ReceiptJudge(ask).items(p.items, receipt, flagged, approved_total=p.amount_text, charged_total=chk.charged_text,
                                                  currency=p.currency)) if flagged else None
        different = [v for v in verdicts or [] if not v.same]
        if not money and not different:
            if flagged and verdicts is None:
                return "unchecked", chk
            return ("lower" if (chk.difference or 0) < 0 else "match"), chk   # the judge says the same order: no item problem remains
        real = Check("mismatch", chk.charged_text, difference=chk.difference, issues=[i for i in chk.issues if i.kind in MONEY_KINDS])
        real.problems = [x for x in chk.problems if x in ("a higher total", "the charged total could not be read") or x.startswith("another currency")]
        for v in different:
            ap = p.items[v.index] if 0 <= v.index < len(p.items) else {}
            rc = receipt[v.receipt_line] if v.receipt_line is not None and 0 <= v.receipt_line < len(receipt) else None
            real.problems.append(f"{v.what or 'item'} differs: approved {_line_text(ap)}; the receipt shows {_line_text(rc) if rc else 'nothing like it'}"
                                 + (f" ({v.reason})" if v.reason else ""))
            real.notes.append(json.dumps({"what": v.what or "item", "approved": _line_text(ap), "receipt": _line_text(rc) if rc else ""}))
        return "differs", (real, cancel_terms(args.get("cancel"), clock(), tz()))

    def settle(args: dict[str, Any], state: str, note: str = "") -> None:
        """Record the outcome of the open attempt with its evidence (the merchant's confirmation for placed); `note` (a difference
        from the approval) is kept with the receipt."""
        a = result_open()
        if a is None or attempts is None:
            return
        text = " ".join(str(args.get("evidence") or "").split())
        digest = hashlib.sha256(f"{args.get('order_no') or ''}|{args.get('charged_total') or ''}|{text}".encode()).hexdigest()
        attempts.settle(a["id"], state, text, receipt=f"{text} | {note}" if note else text, digest=digest, looked=True)   # a model read the shop's page

    def _diff_text(p: Any, chk: Any) -> str:
        parts = list(chk.problems)
        if chk.difference:
            parts.insert(0, f"{'+' if chk.difference > 0 else '-'}{money(abs(chk.difference), p.currency)}")
        return "; ".join(parts) or "-"

    def items_only(chk: Any) -> bool:
        """Only items, options or quantities differ: the total is within the approval (a true statement for a title that names both amounts)."""
        return bool(chk.notes) and not chk.issues

    def title_of(p: Any, chk: Any) -> str:
        if items_only(chk):
            return t("Order at {site} differs from what you approved", site=p.host)
        return t("Charged {charged} instead of {approved} at {site}", charged=chk.charged_text, approved=p.amount_text, site=p.host)

    def owner_diff(p: Any, chk: Any) -> str:
        """What differs, in the owner's language: the money part as before, each item, option or quantity with both wordings as written."""
        words = {"item": t("Item"), "option": t("Option"), "quantity": t("Quantity")}
        rows = [t("{what}: approved {approved}, receipt {receipt}", what=words.get(d["what"], d["what"]), approved=d["approved"],
                  receipt=d["receipt"] or "-") for d in (json.loads(n) for n in chk.notes)]
        if items_only(chk):
            rows.append(t("Charged {charged} (approved {approved_total})", charged=chk.charged_text, approved_total=p.amount_text))
            return ". ".join(rows)
        return "; ".join([x for x in [_diff_text(p, chk), *rows] if x])

    def sums(p: Any, chk: Any) -> str:
        return f"approved {p.amount_text} ({p.summary}), charged {chk.charged_text}; {_diff_text(p, chk)}"

    def terms_text(terms: Any) -> str:
        """The page's cancel terms in plain words for the report: the owner decides whether to cancel."""
        passed = " (already passed)" if terms.until is not None and not terms.free_now else ""
        bits = [f"free until {terms.until_text}{passed}" if terms.until_text else ("free now" if terms.free_now else ""),
                f"fee {terms.fee}" if terms.fee else "", f"its cancel control: {terms.how}" if terms.how else ""]
        said = "; ".join(b for b in bits if b)
        return f"The page's cancel terms: {said}. " if said else "The page gave no cancel terms. "

    def tell_owner(p: Any, chk: Any, order_no: str) -> None:
        """One urgent notice of the difference (the report says it too; a quiet run has no other way to reach the owner)."""
        if notify is None:
            return
        try:
            notify(title_of(p, chk), owner_diff(p, chk) + (f" · {order_no}" if order_no else ""), current_task())
        except Exception:  # noqa: BLE001 - the notice never stops the report
            pass

    async def record(args: dict[str, Any]) -> str:
        async def announce_bought(p: Any) -> None:   # the order is placed on the run's evidence: only now is it told as bought (R2-3)
            if not getattr(p, "preapproved", False):
                return   # a purchase that asked the owner's approval card keeps what main shows (R3-3)
            try:
                await emit_ui({"type": "payment_auto", "state": "bought", "payment": {**p.order(), "id": p.payment_id}})
            except Exception:  # noqa: BLE001 - the notice never stops the report
                log.exception("could not tell the owner the order was bought")

        if (out := outcome_of(args)) != "placed":
            a = result_open()
            earlier = a is not None and journal_open() is None   # an older job's attempt of this occurrence, recorded from this job
            # the payment of that press, found by its approval id only (never another payment of the tab)
            mine = pay(args) if a is not None and a.get("approval_id") else None
            settle(args, out)
            if earlier and out == "unknown":
                return UNSETTLED_RECORDED
            if out == "not_placed":
                if mine is not None:
                    ledger.not_placed(mine)
                return ("Recorded: the order was NOT placed (evidence kept). A retry is allowed now: call checkout_review again, "
                        "a new payment approval is asked for. Tell the owner what happened.")
            row = attempts.get(a["id"]) if a is not None else None
            if row is None or row["state"] != "unknown":
                return "Recorded."
            stage = pay_terms.later_stage(row)
            if stage == "first":
                return ("Recorded: the outcome is UNKNOWN. Do NOT press again, do NOT buy again and do NOT reload the tab. Kelo looks for "
                        f"this order again in this browser task in about {pay_terms.FIRST_CHECK_SECONDS // 60} minutes, by itself: set up "
                        "nothing. Report three things for the owner: the order was submitted, the shop has not confirmed it yet, and Kelo "
                        "will check again shortly.")
            if stage == "final":
                return ("Recorded: still not confirmed. Do NOT press or buy again. Kelo makes one final check in about "
                        f"{pay_terms.FINAL_CHECK_SECONDS // 60} minutes, by itself: set up nothing. Report what you saw and that one final "
                        "check follows.")
            return ("Recorded: still not confirmed after the final check, and Kelo checks no more. Do NOT press or buy again. Report what "
                    "you saw, and that the owner can look for the shop's confirmation in their email or in their account on the shop's site.")
        p = pay(args)
        if p is None:   # validate let it through: a later check of an unknown order whose payment record is gone (a restart)
            earlier = journal_open() is None   # an older job's attempt of this schedule occurrence, recorded from this job
            facts = attempts.facts(result_open()["id"])   # read before settle: afterwards the attempt is no longer open
            settle(args, "placed")
            if earlier:
                return ALREADY_BOUGHT_RECORDED.format(total=args.get("charged_total") or "not shown")
            approved = (pay_terms.money_minor(int(facts["total_minor"]), str(facts.get("currency") or ""))
                        if facts.get("total_minor") is not None else "not recorded")
            return ("Recorded: the order was placed (evidence kept). Its payment record is gone (the Kelo server restarted since), so the "
                    "charge was not compared with the approval. Report the order number, the total the page shows "
                    f"({args.get('charged_total') or 'not shown'}) and the approved total ({approved}) for the owner. Do not buy again.")
        kind, data = await judge(args)
        if kind == "closed":
            return "This payment's receipt was already checked and closed. Do not check it again; tell the owner the result."
        order_no = " ".join(str(args.get("order_no") or "").split())
        p.order_no = order_no   # a later look at the same order (any spelling) finds this payment as checked
        p.state = "closed"
        if kind == "match":
            settle(args, "placed")
            await announce_bought(p)
            return RESULT_CHECKED + (f" Order {order_no}." if order_no else "") + " Tell the owner the result with the order number."
        if kind == "lower":
            settle(args, "placed")
            await announce_bought(p)
            return (f"Checked: the charge {data.charged_text} is lower than the approved {p.amount_text}; everything else matches. "
                    "That is fine: say so plainly with the order number.")
        if kind == "unchecked":
            settle(args, "placed", note="The items could not be compared with the approval (the judge had no answer)")
            await announce_bought(p)
            if notify_unchecked is not None:
                try:   # one quiet notice (not urgent): the money is within the approval, only the items are unchecked
                    notify_unchecked(t("Paid {amount} at {site}; Kelo could not compare the items with what you approved. Please look at the order.",
                                       amount=data.charged_text, site=p.host),
                                     "; ".join(_line_text(i) for i in clean_items(args.get("items"))) + (f" · {order_no}" if order_no else ""),
                                     current_task())
                except Exception:  # noqa: BLE001 - the notice never stops the report
                    pass
            return (f"Recorded: the order was placed and the charge {data.charged_text} is within the approved {p.amount_text}. The items could "
                    "not be compared with the approval this time (the check had no answer): tell the owner the items as the receipt shows them "
                    "and that Kelo could not compare them; do not call purchase_result again.")
        chk, terms = data
        settle(args, "placed", note=f"Differs from the approval: {sums(p, chk)}")
        await announce_bought(p)
        tell_owner(p, chk, order_no)
        return ("Recorded: the order was placed, and it does NOT match what was approved (" + sums(p, chk) + "). " + terms_text(terms) +
                "Do not cancel, change, return or buy anything on your own. Tell the owner in one plain line: the approved amount, the "
                f"amount {p.host} charged, what differs and the order number" + (f" ({order_no})" if order_no else "") + "; then offer "
                "to cancel it, with the page's cancel terms when it gave any. Cancel only when the owner asks: that is a separate task.")

    def end_window() -> None:
        """An outcome is recorded: the clicks that finished this payment are over, so the purchase's click window ends (a later
        cancel, a return or another purchase asks like any step). Kept only for a newer approval of this tab that is still open and
        not waiting for later checks: that payment's own finishing clicks."""
        newer = ledger.paying(browser_owner.get())
        if newer is None or newer.later:
            session.end_purchase()

    async def result(args: dict[str, Any]) -> str:
        try:
            return await record(args)
        finally:
            end_window()

    return Tool(
        "purchase_result",
        "Right after a payment went through: copy what the confirmation page shows (order number, charged total, items, cancel terms) "
        "and the server checks it against what the owner approved. A charge that differs is recorded and reported to the owner, never "
        "cancelled on your own: cancelling is a separate task, only when the owner asks.",
        {"type": "object", "properties": {
            "order_no": {"type": "string", "description": "the order, booking or receipt number as the page shows it"},
            "charged_total": {"type": "string", "description": "the total charged, as the page writes it (number and currency)"},
            "items": {"type": "array", "description": "each line of the receipt as the page shows it", "items": {"type": "object", "properties": {
                "name": {"type": "string"}, "options": {"type": "string"}, "quantity": {"type": "integer"}}}},
            "cancel": {"type": ["object", "null"], "description": "the cancel terms the page gives, null if none",
                       "properties": {"free_until": {"type": "string", "description": "until when cancelling is free, as an ISO 8601 time (a date alone is fine); leave out when the page gives no deadline"},
                                      "fee": {"type": ["number", "string"], "description": "the cancel fee as an amount, 0 when the page says cancelling costs nothing; leave out when unknown"},
                                      "how": {"type": "string", "description": "the words of the page's cancel button or link"}}},
            "outcome": {"type": "string", "enum": ["placed", "not_placed", "unknown"],
                        "description": "after checkout_submit: placed only when the shop's own confirmation shows the order; not_placed when "
                                       "you saw it was not ordered; unknown when neither is clear (default placed)"},
            "evidence": {"type": "string", "description": "what shows the outcome: the shop's confirmation words, or what you saw"}},
         "required": []},
        result, validate=validate,
    )
