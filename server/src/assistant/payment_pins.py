"""Payment PINs: a short number (4-8 digits) some checkouts ask for on an on-page keypad, saved by the user for one site.

Kept like an end-to-end wallet card (wallet.py), never like a vault value:
- the phone encrypts the PIN with its own Keystore key (usable only right after the owner's fingerprint, face or screen lock) and
  uploads only that ciphertext; the server stores the blob and cannot read it;
- for a payment the user approved, the phone opens it after the owner's check and sends it ONCE to a slot bound to that approval
  (`PinDeliveries`: memory only, a few minutes, single use);
- the agent can only have it typed (tools/payment_step.py, browser_type_payment_pin) on that site's checkout, inside the purchase window
  that approval opened, once; the model hears only that a PIN is saved / was typed, never a digit.

Every save, change, release and use is written to the vault log (which the agent cannot read). The keychain lock stops every use.

A task the user allowed at setup to buy on its own (schedule_grants.py) may use the PIN only when the setup said so (`use_pin`), and
even then the phone must release it for that run: the run asks the phone (an urgent `pin_needed` card and notification), the owner
confirms with fingerprint or face, and the PIN goes to that run's slot only. The server never keeps a copy it could reuse for later runs.
"""

from __future__ import annotations

import asyncio
import re
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from .wallet import MAX_BLOB, site_key, site_keys

MIN_DIGITS, MAX_DIGITS = 4, 8
PIN_TTL = 300.0          # seconds a released PIN waits to be typed (and a slot waits for the phone after Allow)

SCHEMA = """
CREATE TABLE IF NOT EXISTS payment_pins (
    id TEXT PRIMARY KEY, site TEXT NOT NULL UNIQUE, label TEXT NOT NULL DEFAULT '', digits INTEGER NOT NULL,
    e2e_blob TEXT NOT NULL, e2e_alg TEXT NOT NULL DEFAULT '', e2e_key_id TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL, updated_at REAL NOT NULL, last_used REAL, uses INTEGER NOT NULL DEFAULT 0);
"""


class PinError(Exception):
    """A refusal whose message is safe for the app and the model (it never contains a PIN). `status` is the HTTP code."""

    def __init__(self, message: str, status: int = 422):
        super().__init__(message)
        self.status = status


def pin_site(value: Any) -> str:
    """The registrable domain a PIN belongs to, from a URL or a host ("https://pay.shop.example.co.kr/x" -> "example.co.kr")."""
    text = str(value or "").strip().lower()
    if "://" in text:
        from urllib.parse import urlsplit
        text = urlsplit(text).hostname or ""
    text = text.split("/")[0].split(":")[0].strip(".")
    if not text or "." not in text or not re.fullmatch(r"[a-z0-9.\-]+", text) or re.fullmatch(r"[\d.]+", text):
        raise PinError("site must be the site's address, e.g. shop.example.com")
    return site_key(text)


def check_pin(value: Any) -> str:
    text = value if isinstance(value, str) else ""
    if not re.fullmatch(r"\d{%d,%d}" % (MIN_DIGITS, MAX_DIGITS), text):
        raise PinError(f"the payment PIN must be {MIN_DIGITS} to {MAX_DIGITS} digits")
    return text


class PinSecret:
    """A PIN in memory on its way onto a keypad. Never printed; wiped once typed."""
    __slots__ = ("_digits",)

    def __init__(self, digits: str):
        self._digits = list(digits)

    def __repr__(self) -> str:
        return f"PinSecret({len(self._digits)} digits)"

    __str__ = __repr__

    def __len__(self) -> int:
        return len(self._digits)

    def digits(self) -> list[str]:
        return list(self._digits)

    def wipe(self) -> None:
        for i in range(len(self._digits)):
            self._digits[i] = "0"
        self._digits = []

    @property
    def empty(self) -> bool:
        return not self._digits


class PaymentPins:
    """The saved PINs, one per site (registrable domain). Only ciphertext made on the phone is kept."""

    def __init__(self, store: Any, clock: Any = time.time):
        self.store, self._clock = store, clock
        with store._lock:
            store._db.executescript(SCHEMA)
            store._db.commit()

    @staticmethod
    def _public(r: dict[str, Any]) -> dict[str, Any]:
        return {"id": r["id"], "site": r["site"], "label": r["label"] or r["site"], "digits": int(r["digits"]),
                "e2e_alg": r["e2e_alg"], "e2e_key_id": r["e2e_key_id"], "created_at": r["created_at"], "updated_at": r["updated_at"],
                "last_used": r["last_used"], "uses": int(r["uses"] or 0)}

    def _row(self, pin_id: str) -> dict[str, Any] | None:
        rows = self.store._all("SELECT * FROM payment_pins WHERE id = ?", (pin_id,))
        return rows[0] if rows else None

    def list(self) -> list[dict[str, Any]]:
        return [self._public(r) for r in self.store._all("SELECT * FROM payment_pins ORDER BY site")]

    def get(self, pin_id: str) -> dict[str, Any] | None:
        r = self._row(pin_id)
        return self._public(r) if r else None

    def for_host(self, host: str) -> dict[str, Any] | None:
        """The PIN saved for the site of `host` (its registrable domain), or None."""
        keys = [k for k in site_keys((host or "").lower()) if k]
        if not keys:
            return None
        rows = self.store._all(f"SELECT * FROM payment_pins WHERE site IN ({','.join('?' * len(keys))})", tuple(keys))
        rows.sort(key=lambda r: r["site"] != keys[0])   # the list's key first; one saved under the old rule still matches
        return self._public(rows[0]) if rows else None

    def blob(self, pin_id: str) -> dict[str, str] | None:
        r = self._row(pin_id)
        return {"blob": r["e2e_blob"], "alg": r["e2e_alg"], "key_id": r["e2e_key_id"]} if r else None

    @staticmethod
    def _e2e(value: Any) -> tuple[str, str, str]:
        if not isinstance(value, dict):
            raise PinError("e2e must be an object: {blob, alg, key_id} (the phone's ciphertext; never the PIN itself)")
        blob, alg, key_id = value.get("blob"), value.get("alg", ""), value.get("key_id", "")
        if not isinstance(blob, str) or not blob or len(blob) > MAX_BLOB or not re.fullmatch(r"[A-Za-z0-9+/=_\-.:]+", blob):
            raise PinError(f"e2e.blob must be the phone's ciphertext as base64 text (at most {MAX_BLOB} characters)")
        if not isinstance(alg, str) or len(alg) > 40 or not isinstance(key_id, str) or len(key_id) > 120:
            raise PinError("e2e.alg (at most 40 characters) and e2e.key_id (at most 120) must be text")
        return blob, alg, key_id

    @staticmethod
    def _digits(value: Any) -> int:
        if isinstance(value, bool) or not isinstance(value, int) or not MIN_DIGITS <= value <= MAX_DIGITS:
            raise PinError(f"digits must be the PIN's length, {MIN_DIGITS} to {MAX_DIGITS}")
        return value

    @staticmethod
    def _label(value: Any) -> str:
        text = " ".join(str(value or "").split())[:60]
        if re.search(r"\d{4,}", text):
            raise PinError("the name must not contain digits that could be the PIN")
        return text

    def save(self, body: dict[str, Any]) -> tuple[dict[str, Any], bool]:
        """Save (or replace) the PIN of a site: {site, label?, digits, e2e}. Returns (the PIN, replaced)."""
        if any(k in body for k in ("pin", "number", "value")):
            raise PinError("send only the phone's ciphertext (e2e), never the PIN itself")
        site = pin_site(body.get("site"))
        digits = self._digits(body.get("digits"))
        blob, alg, key_id = self._e2e(body.get("e2e"))
        label = self._label(body.get("label"))
        now = self._clock()
        old = self.store._all("SELECT id FROM payment_pins WHERE site = ?", (site,))
        if old:
            pid = old[0]["id"]
            self.store._run("UPDATE payment_pins SET label = ?, digits = ?, e2e_blob = ?, e2e_alg = ?, e2e_key_id = ?, updated_at = ? "
                            "WHERE id = ?", (label, digits, blob, alg, key_id, now, pid))
        else:
            pid = "pin_" + secrets.token_hex(8)
            self.store._run("INSERT INTO payment_pins(id, site, label, digits, e2e_blob, e2e_alg, e2e_key_id, created_at, updated_at) "
                            "VALUES(?,?,?,?,?,?,?,?,?)", (pid, site, label, digits, blob, alg, key_id, now, now))
        self.store.add_vault_log(label or site, "pin-replaced" if old else "pin-saved",
                                 f"payment PIN for {site} ({digits} digits, kept on the phone only)")
        return self.get(pid) or {}, bool(old)

    def update(self, pin_id: str, body: dict[str, Any]) -> dict[str, Any]:
        r = self._row(pin_id)
        if r is None:
            raise PinError("no such payment PIN", 404)
        if any(k in body for k in ("pin", "number", "value")):
            raise PinError("send only the phone's ciphertext (e2e), never the PIN itself")
        sets: dict[str, Any] = {}
        if "label" in body:
            sets["label"] = self._label(body.get("label"))
        if "e2e" in body:
            sets["e2e_blob"], sets["e2e_alg"], sets["e2e_key_id"] = self._e2e(body.get("e2e"))
            sets["digits"] = self._digits(body.get("digits"))
        elif "digits" in body:
            raise PinError("a new length comes with a new PIN (e2e)")
        if not sets:
            return self._public(r)
        sets["updated_at"] = self._clock()
        self.store._run(f"UPDATE payment_pins SET {', '.join(k + ' = ?' for k in sets)} WHERE id = ?", (*sets.values(), pin_id))
        self.store.add_vault_log(sets.get("label", r["label"]) or r["site"], "pin-replaced" if "e2e_blob" in sets else "pin-renamed",
                                 f"payment PIN for {r['site']}")
        return self.get(pin_id) or {}

    def delete(self, pin_id: str) -> bool:
        r = self._row(pin_id)
        if r is None:
            return False
        self.store._run("DELETE FROM payment_pins WHERE id = ?", (pin_id,))
        self.store.add_vault_log(r["label"] or r["site"], "pin-deleted", f"payment PIN for {r['site']}")
        return True

    def used(self, pin_id: str, host: str) -> None:
        r = self._row(pin_id)
        if r is None:
            return
        self.store._run("UPDATE payment_pins SET last_used = ?, uses = uses + 1 WHERE id = ?", (self._clock(), pin_id))
        self.store.add_vault_log(r["label"] or r["site"], "pin-typed", f"typed on the keypad of the checkout on {host}")

    def log(self, pin: dict[str, Any], action: str, detail: str, ok: bool = True) -> None:
        self.store.add_vault_log(pin.get("label") or pin.get("site") or "payment PIN", action, detail, ok)


# ---------------------------------------------------------------- one-time release from the phone
@dataclass
class _Slot:
    pin: dict[str, Any]
    host: str
    info: dict[str, Any]
    expires: float
    secret: PinSecret | None = None
    arrived: asyncio.Event = field(default_factory=asyncio.Event)
    taken: bool = False


class PinDeliveries:
    """Where the phone puts a payment PIN for ONE approved payment (or one run of a task allowed to use it). A slot exists only for an
    approval that named a site with a saved PIN; it takes one delivery and one use, and is gone after `ttl` seconds, when the reply
    ends, or when the payment is denied. Nothing here touches the disk."""

    def __init__(self, ttl: float = PIN_TTL, clock: Any = time.monotonic):
        self.ttl, self._clock = ttl, clock
        self._slots: dict[str, _Slot] = {}
        self.on_request: Any = None    # (pin_needed event) -> None: the server's urgent notification for a release nobody asked on a card

    def _sweep(self) -> None:
        now = self._clock()
        for k in [k for k, s in self._slots.items() if s.expires < now]:
            self.discard(k)

    def expect(self, slot_id: str, pin: dict[str, Any], host: str, info: dict[str, Any] | None = None, wait: float | None = None) -> None:
        self._sweep()
        self._slots[slot_id] = _Slot(pin, host, dict(info or {}), self._clock() + (self.ttl if wait is None else wait))

    def started(self, slot_id: str) -> float | None:
        """The payment was approved: the phone now has `ttl` seconds to send the PIN. Returns the wall-clock deadline."""
        slot = self._slots.get(slot_id)
        if slot is None:
            return None
        slot.expires = self._clock() + self.ttl
        return time.time() + self.ttl

    def has(self, slot_id: str) -> bool:
        self._sweep()
        return slot_id in self._slots

    def slot_pin(self, slot_id: str) -> dict[str, Any] | None:
        s = self._slots.get(slot_id)
        return s.pin if s else None

    def arrived(self, slot_id: str) -> bool:
        s = self._slots.get(slot_id)
        return bool(s and s.secret is not None and not s.secret.empty)

    def pending(self) -> list[dict[str, Any]]:
        """Slots still waiting for the phone (what GET /api/payment-pins/deliveries lists): never a PIN."""
        self._sweep()
        now = self._clock()
        return [{"slot_id": k, "approval_id": k, "pin": {f: s.pin.get(f) for f in ("id", "site", "label", "digits")}, "site": s.host,
                 **s.info, "expires_in": max(0, round(s.expires - now))}
                for k, s in self._slots.items() if s.secret is None and not s.taken]

    def deliver(self, slot_id: str, body: dict[str, Any]) -> dict[str, Any]:
        self._sweep()
        slot = self._slots.get(slot_id)
        if slot is None or slot.taken:
            raise PinError("no payment PIN is waiting for that approval (it was used, denied, or timed out)", 404)
        if slot.secret is not None:
            raise PinError("the payment PIN for that approval was already sent", 409)
        if body.get("pin_id") not in (None, slot.pin.get("id")):
            raise PinError("that approval is for another payment PIN", 422)
        pin = check_pin(body.get("pin"))
        if len(pin) != int(slot.pin.get("digits") or len(pin)):
            raise PinError("that PIN does not have the saved length", 422)
        slot.secret = PinSecret(pin)
        del pin
        slot.expires = self._clock() + self.ttl
        slot.arrived.set()
        return slot.pin

    async def wait(self, slot_id: str, timeout: float | None = None) -> PinSecret | None:
        """The delivered PIN, taken out of the slot (single use); None when it does not come in time or was used already."""
        slot = self._slots.get(slot_id)
        if slot is None or slot.taken:
            return None
        if slot.secret is None:
            try:
                await asyncio.wait_for(slot.arrived.wait(), self.ttl if timeout is None else timeout)
            except asyncio.TimeoutError:
                return None
        slot = self._slots.get(slot_id)
        if slot is None or slot.taken or slot.secret is None or slot.secret.empty:
            return None
        slot.taken = True
        secret, slot.secret = slot.secret, None
        return secret

    def discard(self, slot_id: str) -> None:
        slot = self._slots.pop(slot_id, None)
        if slot and slot.secret:
            slot.secret.wipe()
        if slot:
            slot.arrived.set()   # a typing step still waiting wakes up and finds nothing


# ---------------------------------------------------------------- the payment the user approved last, per browser tab
@dataclass
class ApprovedPayment:
    """What the payment-step card shows as the order: written by confirm_purchase when a payment is approved."""
    owner: str
    host: str
    summary: str
    amount_text: str
    items: list[dict[str, Any]]
    pay_with: str
    at: float
    pin_slot: str = ""             # the PinDeliveries slot of this payment ("" when no PIN is saved for the site)
    pin_used: bool = False
    path: str = ""                 # how it is paid, for PaymentPaths: card_form | site_method (the card is typed, or the site's own way)
    amount: float | None = None    # the approved total as a number (amount_text is for showing) and its ISO currency, for purchase_result
    currency: str = ""
    task_id: int | None = None     # the task (reply or run) that paid; its end warns when the receipt was never checked
    preapproved: bool = False      # the owner approved it in advance (a grant, a pre-approval, auto-pay): its one notice comes at the outcome
    payment_id: int | None = None  # the wallet's payment row of that approval, so the apps can link the notice
    state: str = "open"            # purchase_result's check: open (not checked) | closed (checked: it matched, was lower,
                                   # or its difference was reported to the owner)
    warned: bool = False           # the end of the task already said the receipt was not confirmed
    asked_receipt: bool = False    # the reply already had its one more round to check the receipt (turn_engine.receipt_rounds)
    review_id: str = ""            # the checkout_review approval it was approved by (pay_approvals id); the press journal names it
    order_no: str = ""             # the shop's order number its receipt check read; a later look at that order finds it by this
    pressed: bool = True           # its pay control was pressed (or it has no separate press: confirm_purchase used directly); a checkout_review
                                   # approval counts as paid only from checkout_submit's press (PaymentLedger.pressed)
    unconfirmed: bool = False      # checkout_submit pressed the pay control and the confirmation that press opened was left unanswered
    asked_again: bool = False      # a third confirmation was asked after two were answered, and was not pressed (confirm_step.ANSWER_LIMIT)
    answered_more: bool = False    # a second confirmation of the same order was answered by Kelo (the owner is told to check the order)
    pop_up: str = ""               # a native pop-up of the press was refused or accepted without a verdict: what it said ("" = none)
    pop_up_verdict: str = ""       # refused | unjudged_refused | unjudged_answered (turn_engine.payment_notice says which)
    later: bool = False            # its outcome is unknown and the later checks follow it (order_checks.py): it is kept past KEEP for
                                   # them, and the end of the task says nothing about it (the checks tell the owner)

    def order(self) -> dict[str, Any]:
        return {"site": self.host, "summary": self.summary, "amount_text": self.amount_text, "items": self.items, "pay_with": self.pay_with}


def order_key(text: str) -> str:
    """An order number as one key: letters and digits only, case-folded ("#A-1" and "a1" are the same order)."""
    return re.sub(r"[\W_]+", "", text or "").casefold()


# ---- the payments the user approved, per browser tab
class PaymentLedger:
    """The approved payments of each browser tab (memory only). Two things are kept apart: the tab's PAYING approval (the newest
    payment, as long as it is still open: what a payment step or the PIN keypad belongs to; a cancel on its card empties it), and the
    tab's payments waiting for or done with their receipt check (every payment of the task that paid there last, and of earlier tasks
    only those whose check is still open and was not reported yet). A receipt is matched to a payment only by what identifies it.
    An approval that was never pressed is no payment: it is not checked, and the next approval of the tab drops it."""
    KEEP = 1800.0

    def __init__(self, clock: Any = time.time):
        self.clock = clock
        self._paid: dict[str, list[ApprovedPayment]] = {}
        self._paying: dict[str, ApprovedPayment] = {}
        # the end of a task told this payment (turn_engine): called with it; returns the journal's attempt ids it marked told, so the
        # notice and a restart's notice share one key (purchase_tools wires it to pay_terms.AttemptJournal.mark_told_approval)
        self.on_told: Any = lambda p: []

    def record(self, p: ApprovedPayment) -> None:
        kept = [q for q in self._paid.get(p.owner, []) if q.pressed and q.task_id is not None
                and (q.task_id == p.task_id or (q.state != "closed" and not q.warned))]
        self._paid[p.owner] = [*kept, p]
        self._paying[p.owner] = p

    def every(self) -> list[ApprovedPayment]:
        """Every payment still remembered, of every tab, oldest first."""
        return sorted((p for ps in self._paid.values() for p in ps), key=lambda p: p.at)

    def paying(self, owner: str, host: str = "") -> ApprovedPayment | None:
        """The approval a payment step on this tab belongs to: the tab's newest payment while it is still open (not checked), within KEEP
        and on this site; None once it was settled."""
        p = self._paying.get(owner)
        if p is None or p.state != "open" or self.clock() - p.at > self.KEEP:
            return None
        if host and not set(site_keys(host.lower())) & set(site_keys(p.host.lower())):
            return None
        return p

    def link(self, owner: str, review_id: str, *, replaces: str = "") -> None:
        """checkout_review approved `review_id` on this tab: the payment its approval just recorded carries it; `replaces`: the same
        order approved again (a changed total), so the payment of the replaced approval carries the new id."""
        if replaces:
            target = next((p for p in reversed(self._paid.get(owner) or []) if p.review_id == replaces), None)
        else:
            target = self._paying.get(owner)
            target = target if target is not None and not target.review_id else None   # never re-label an older approval's payment
            if target is not None:
                target.pressed = False   # a new approval: not a payment until its press (pressed)
        if target is not None:
            target.review_id = review_id

    def flag(self, owner: str, review_id: str, name: str, value: bool = True) -> None:
        """Mark the payment of approval `review_id` unconfirmed / asked_again / answered_more (what the end of the task tells the owner)."""
        for p in self._paid.get(owner) or []:
            if review_id and p.review_id == review_id and name in ("unconfirmed", "asked_again", "answered_more"):
                setattr(p, name, value)

    def pop_up(self, owner: str, review_id: str, said: str, verdict: str) -> None:
        """Record what a native pop-up of approval `review_id`'s press said and what was done with it (refused | unjudged_refused | unjudged_answered)."""
        for p in self._paid.get(owner) or []:
            if review_id and p.review_id == review_id:
                p.pop_up, p.pop_up_verdict = (" ".join((said or "").split()) or "(no text)"), verdict   # the whole text: the owner is told all of what it said

    def pressed(self, owner: str, review_id: str) -> None:
        """checkout_submit is pressing the approval `review_id`: from now on its payment may have gone through, so it waits for its check."""
        for p in self._paid.get(owner) or []:
            if p.review_id == review_id:
                p.pressed = True

    def waits_later(self, owner: str, review_id: str) -> None:
        """The press of approval `review_id` on this tab became unknown: its payment waits for the later checks (kept past KEEP, and no
        "did not check" line at the end of the task)."""
        for p in self._paid.get(owner) or []:
            if review_id and p.review_id == review_id:
                p.later = True

    def receipt_of(self, owner: str, task_id: int | None, *, any_task: bool = False, review_id: str = "", order_no: str = "",
                   host: str = "", fits: Callable[[ApprovedPayment], bool] = lambda p: False
                   ) -> tuple[ApprovedPayment | None, str]:
        """The payment a receipt check is about, chosen only by what identifies it, never by which came last: (payment, "") or
        (None, "none" | "several"). Only pressed payments count (an approval alone is not a payment). A payment whose later checks follow
        it counts past KEEP.
        1. `review_id` (the approval of the press still waiting for its outcome): that payment of the tab, or none.
        2. `order_no` already read for a payment of this task ON THE PAGE'S SITE (any spelling of the number): that payment.
        3. This task's payments of the tab (`any_task`: a job's tab, every run of that job) within KEEP that wait for their check:
           one -> it; several -> the one on the page's site whose approval `fits` the receipt's total, when exactly one does; else
           none ("several": nothing is compared)."""
        tab = [p for p in self._paid.get(owner) or [] if p.pressed and (p.later or self.clock() - p.at <= self.KEEP)]
        mine = [p for p in tab if any_task or p.task_id == task_id]

        def by_order() -> ApprovedPayment | None:
            key = order_key(order_no)
            same_site = [p for p in mine if host and set(site_keys(host.lower())) & set(site_keys(p.host.lower()))]
            found = [p for p in same_site if key and order_key(p.order_no) == key]
            return found[-1] if found else None
        if review_id:
            found = [p for p in tab if p.review_id == review_id]
            return (found[-1], "") if found else (None, "none")
        if (p := by_order()) is not None:
            return p, ""
        waiting = [p for p in mine if p.state == "open"]
        if len(waiting) <= 1:
            return (waiting[0], "") if waiting else (None, "none")
        narrowed = [p for p in waiting if (not host or set(site_keys(host.lower())) & set(site_keys(p.host.lower()))) and fits(p)]
        return (narrowed[0], "") if len(narrowed) == 1 else (None, "several")

    def cancelled_on_card(self, p: ApprovedPayment) -> None:
        """The user cancelled `p` on its payment card: nothing was paid. It is dropped, and the tab has no paying approval any more
        (as before the list: nothing earlier counts as approved here)."""
        self._drop(p)
        self._paying.pop(p.owner, None)

    def not_placed(self, p: ApprovedPayment) -> None:
        """The press of `p` was recorded as not placed: nothing was paid, so no receipt check, no end-of-reply line, no payment step."""
        self._drop(p)
        if self._paying.get(p.owner) is p:
            self._paying.pop(p.owner, None)

    def _drop(self, p: ApprovedPayment) -> None:
        self._paid[p.owner] = [q for q in self._paid.get(p.owner) or [] if q is not p]

    def unchecked(self, task_id: int | None) -> list[ApprovedPayment]:
        """Pressed payments of that task whose receipt purchase_result never closed, not yet warned about and not followed by later
        checks, oldest first (none without a task)."""
        if not task_id:
            return []
        return [p for p in self.every() if p.pressed and p.state != "closed" and not p.warned and not p.later and p.task_id == task_id]

    def of_task(self, task_id: int | None) -> list[ApprovedPayment]:
        """Every pressed payment of that task still remembered, checked or not, oldest first (none without a task)."""
        if not task_id:
            return []
        return [p for p in self.every() if p.pressed and p.task_id == task_id]


# ---------------------------------------------------------------- which way of paying went through on a site
PATH_WORDS = {
    "card_form": "a wallet card typed into the page's card form (browser_fill_card)",
    "app_approval": "approving the payment in the card or bank app (payment_step_wait)",
    "pin_plain": "the saved payment PIN in a plain PIN box or digit keypad",
    "site_method": "the site's own payment method with its PIN keypad",
}
PATHS_SCHEMA = """
CREATE TABLE IF NOT EXISTS payment_paths (
    site TEXT NOT NULL, path TEXT NOT NULL, outcome TEXT NOT NULL, times INTEGER NOT NULL DEFAULT 1, updated_at REAL NOT NULL,
    PRIMARY KEY (site, path));
"""


class PaymentPaths:
    """Per site (registrable domain), which ways of paying went through without a protected keypad ("smooth") and which met one
    ("protected"), the latest outcome per way. Generic: the ways are kinds of payment, never a site's or card company's own names."""

    def __init__(self, store: Any, clock: Any = time.time):
        self.store, self._clock = store, clock
        with store._lock:
            store._db.executescript(PATHS_SCHEMA)
            store._db.commit()

    def record(self, host: str, path: str, outcome: str) -> None:
        if path not in PATH_WORDS or outcome not in ("smooth", "protected"):
            return
        site = site_key((host or "").lower())
        if not site:
            return
        self.store._run("INSERT INTO payment_paths(site, path, outcome, updated_at) VALUES(?,?,?,?) ON CONFLICT(site, path) DO UPDATE SET "
                        "times = CASE WHEN payment_paths.outcome = excluded.outcome THEN payment_paths.times + 1 ELSE 1 END, "
                        "outcome = excluded.outcome, updated_at = excluded.updated_at", (site, path, outcome, self._clock()))

    def for_site(self, host: str) -> list[dict[str, Any]]:
        keys = site_keys((host or "").lower())
        return self.store._all(f"SELECT path, outcome, times, updated_at FROM payment_paths WHERE site IN ({','.join('?' * len(keys))}) "
                               "ORDER BY updated_at DESC", tuple(keys))

    def hint(self, host: str) -> str:
        """One line for the agent: which way to prefer on this site next time, or ""."""
        rows = self.for_site(host)
        good = [PATH_WORDS[r["path"]] for r in rows if r["outcome"] == "smooth"]
        bad = [PATH_WORDS[r["path"]] for r in rows if r["outcome"] == "protected"]
        if not bad:
            return ""
        site = site_key((host or "").lower())
        line = f"[On {site} before: {'; '.join(bad)} met a keypad the user had to enter by hand."
        if good:
            line += f" What went through without it: {'; '.join(good)}. Prefer that way when the page offers it."
        else:
            line += " If the page offers another way (for example a wallet card in a normal card form, or approval in the card app), prefer it."
        return line + "]"
