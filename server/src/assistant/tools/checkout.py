"""Checkout steps by page STRUCTURE (owner decision 2026-11-16, docs/no-word-lists.md): no word of any language decides here.

A page is a final checkout step when its structure says so:
- visible payment inputs (`autocomplete="cc-*"`), or numeric inputs (`inputmode="numeric"`) inside a form that also holds an
  amount element (schema.org `totalPaymentDue` / `totalPrice`, `data-total`-style attributes, `<output>`) and a submit control;
- the same inside ANY frame of the page, cross-origin ones too (each frame is read through the browser driver, with a short timeout;
  a frame that cannot be read counts as unknown, not as payment; no origin or provider list);
- an order total element near a submit control (inside one form, or one of its first ancestors).

On such a page the generic click / type-with-Enter / point tools refuse: the way through is `checkout_review` (what is bought and the
total; the owner's grant or a card) and `checkout_submit` (clicks the control recorded at the review, only on the same page).

Pure helpers plus the page probe; the two tools themselves live in purchase.py next to the approval they reuse.
"""

from __future__ import annotations

import asyncio
import json
import re
import secrets
import time
from dataclasses import dataclass
from collections.abc import AsyncIterator
from typing import Any
from urllib.parse import urlsplit

from .commits import ACT_SELECTOR, CLEAN_JS, click_route
from .page_paths import PATH_OF_JS, with_path
from .sites import same_site

REFUSAL = ("this is a checkout step: use checkout_review / checkout_submit. checkout_review states what is bought and the total shown "
           "on the page (the owner's card or their standing permission covers it); checkout_submit then presses the pay control "
           "recorded at the review. Other steps of the checkout (lists, fields, shipping) work with browser_type and the fill tools. If you have no "
           "checkout_review tool you cannot pay: the main assistant hands the checkout to a payment specialist (delegate with kind checkout, "
           "url = this page); a background job reports done with a checkout brief in details instead.")

# what a paying click on the tab of an approved checkout_review is told (BrowserSession.not_in_window); nothing was pressed
PRESS_WITH_SUBMIT = ("Nothing was pressed: this payment is approved and its pay control was recorded at the review. Press it with "
                     "checkout_submit(review_id), never with a plain click (that tool checks the page again and records the press).")
ANOTHER_PURCHASE = ("Nothing was pressed. This button was already on the page, with the same words, when the payment was approved, so "
                    "pressing it would start a second purchase, and that approval covers only one. The approved payment is already "
                    "pressed: read the page and call purchase_result with what it shows: placed if the shop confirms the order, "
                    "not_placed if it says the order failed, unknown if it shows neither.")
# checkout_review could not pin down the pay control (BrowserSession.payment_path_failed records it for the tab's page); what the model
# is told says what really happens next: on a page without checkout structure the click asks the owner on a card (BrowserSession.
# path_refusal); on a checkout page a plain click is never pressed, so the run stops (guarded). A second failed review on the same
# page is not offered again (not_pinned).
NOT_PINNED = ("Nothing was paid. If you already passed its ref, the payment cannot go through checkout_submit on this page: press the "
              "pay control once with browser_click, and the owner is asked on a card.")
NOT_PINNED_STOP = ("Nothing was paid. If you already passed its ref, the payment cannot be made on this page: a plain click on a "
                   "checkout page is never pressed. Stop here and report that the payment could not be made: the owner finishes it on "
                   "this page.")
REVIEW_AGAIN = ("Nothing was paid: the pay control still cannot be pinned down on this page, and checkout_review does not try it "
                "again here. Press the pay control once with browser_click: the owner is asked on a card. If they say no, stop and "
                "report that the payment could not be made.")
REVIEW_AGAIN_STOP = ("Nothing was paid: the pay control still cannot be pinned down on this page, and checkout_review does not try it "
                     "again here. Stop here and report that the payment could not be made: the owner finishes it on this page.")
# a step the payment path would get again after it failed on this page, and that no card can ask for (BrowserSession.path_refusal)
PATH_STOPPED = ("Nothing was pressed: the payment could not go through checkout_review / checkout_submit on this page (its pay control "
                "could not be pinned down), and this step is not sent there again. Stop here and report that the payment could not be "
                "made: the owner finishes it on this page.")
# checkout_submit pressed the approved payment's control and the page then showed controls that may confirm the same order
CONFIRM_CARRIED = "The page then asked to confirm this order; pressed its {pressed} control as part of the same approved payment. "
CONFIRM_AWAITING = (" [The press brought up new controls on this page ({words}). Nothing more was pressed. If one of them confirms this "
                    "same order, pass its ref from the reading above: checkout_submit(review_id='{rid}', ref='<ref>') presses it as "
                    "part of this approved payment. If the page already shows the order is done, call purchase_result.]")
CONFIRM_STOPPED = " [{reason}]"
CONFIRM_THIRD = (" [Nothing more was pressed: the page asked to confirm this order a third time. An approval answers at most two confirmations "
                 "of its order, so this one is not pressed. Check the order on the page; if the page already shows the order is done, call "
                 "purchase_result.]")
CONFIRM_GONE = ("Nothing was pressed: this payment is no longer open here (its result was recorded, or the page was left). Read the "
                "page and call purchase_result if the order is not recorded yet.")
CONFIRM_NOT_NEW = ("Nothing was pressed: that control was on the page, with the same words, before this payment was approved, so pressing "
                   "it could be a second purchase. Pass the ref of a control that appeared after the press.")
CONFIRM_UNKNOWN = ("Nothing was pressed: it cannot be told whether that control was on the page at the approval. Press it with "
                   "browser_click: the owner is asked on a card.")
# after checkout_submit pressed the approved payment, a plain step on a control that pays for it (BrowserSession.confirm_refusal)
CONTINUE_WITH_SUBMIT = ("Nothing was pressed: this payment was approved, its pay control was pressed by checkout_submit, and the page shows the "
                        "confirmation that press opened. A control of that confirmation (its confirm or its cancel) is answered by "
                        "checkout_submit(review_id='{rid}', ref='{ref}') as part of this approval, never by a plain click. To back out, do not "
                        "click: report that you stopped here (nothing more is paid). If the page shows the order is done, call purchase_result.")
ONE_PAYMENT = ("Nothing was pressed: this approval (review_id {rid}) is for one order, and its pay control was already pressed{answered}. "
               "Another control that pays here could pay again, so it is never pressed under this approval. Call purchase_result with what "
               "the page shows; a further purchase needs its own checkout_review.")
CONFIRM_NOT_OPENED = ("Nothing was pressed: that control was on the page when the pay control was pressed; it is not the confirmation the "
                      "press opened.")
ALREADY_PRESSED = ("Nothing was paid by this call: that payment was already approved and pressed (review_id {rid}). What the page shows "
                   "now belongs to it: press its confirm control with checkout_submit(review_id='{rid}', ref=<its ref>) when the page "
                   "asks for one, or call purchase_result with what the page shows.")
CANNOT_TELL = "cannot tell"   # not_in_window: whether a paying control is new after the press cannot be told; it asks (never a text)

# a native pop-up of checkout_submit's press (BrowserSession.on_dialog -> purchase.answer_press_dialog); the text is what the run is told
POP_UP_REFUSED = ("Nothing was accepted: the pop-up the site showed asks for something other than the approved order ({said}). It was dismissed, "
                  "nothing was paid by it, and the owner is told.")
POP_UP_UNJUDGED = ("Nothing was accepted: the pop-up the site showed could not be judged against the approved order, so it was dismissed ({said}). "
                   "Nothing was paid by it, and the owner is told.")
POP_UP_ACCEPTED_UNJUDGED = ("The pop-up the site showed could not be judged against the approved order, and it was accepted as the approved payment's "
                            "confirmation ({said}). The owner is told what it said.")
POP_UP_INTERNAL = ("Nothing was accepted: the pop-up could not be checked because of an internal error, so it was dismissed ({said}). Nothing was "
                   "paid by it, and the owner is told.")
POP_UP_THIRD = "Nothing was accepted: the site asked to confirm this order a third time, and nothing more is pressed."
POP_UP_ANSWERED = "Nothing was accepted: this approval's confirmation is already answered."
POP_UP_NOT_PRESSING = "Nothing was accepted: no approved payment is being pressed on this tab."

REVIEW_SECONDS = 20 * 60        # a review that was approved stays usable this long
MIN_FRAME = (100, 30)           # a frame smaller than this (width, height) is a hidden helper frame, not a form


FRAME_CAP = 12                  # frames of one page that are read (the main frame is read by PROBE_JS)
FRAME_SECONDS = 2.0             # time one frame gets to answer; a frame that does not answer counts as unknown, not as payment


def origin_of(url: str) -> str:
    parts = urlsplit(url or "")
    return f"{parts.scheme}://{parts.netloc}".lower() if parts.scheme and parts.netloc else ""


# What the page is, read in the page itself. `want` = {role, label} of the control checkout_submit may press, else null; its CSS path
# comes back as `target` (page_paths: nothing is written into the page), and `hits` / `chits` say how many controls of this document
# have that role and label / are also checkout candidates (read_page compares the documents of a page: the page itself and its frames).
PROBE_JS = with_path("""(want) => {
  const clean = s => (s || '').replace(/\\s+/g, ' ').trim();
  const vis = e => { const r = e.getBoundingClientRect(); if (r.width <= 0 || r.height <= 0) return false;
                     const s = getComputedStyle(e); return s.visibility !== 'hidden' && s.display !== 'none'; };
  const TOTAL = '[itemprop~="totalPaymentDue"],[itemprop~="totalPrice"],[data-total],[data-order-total],[data-checkout-total],output';
  const CONTROL = 'button, input[type=submit], input[type=button], input[type=image], [role=button]';
  const roleOf = e => { const r = (e.getAttribute('role') || '').toLowerCase(); return r || (e.tagName.toLowerCase() === 'a' ? 'link' : 'button'); };
  const labelOf = e => clean(e.getAttribute('aria-label') || e.innerText || e.value || e.getAttribute('alt') || e.getAttribute('title') || '').slice(0, 80);
  const submitType = e => (e.tagName === 'BUTTON' && (!e.getAttribute('type') || e.getAttribute('type').toLowerCase() === 'submit')) ||
                          (e.tagName === 'INPUT' && ['submit', 'image'].includes((e.getAttribute('type') || '').toLowerCase()));
  const hasNumber = e => /\\d/.test(e.innerText || e.textContent || e.value || '');
  const totals = Array.from(document.querySelectorAll(TOTAL)).filter(e => vis(e) && hasNumber(e));
  const cc = Array.from(document.querySelectorAll('input[autocomplete^="cc-"]')).filter(vis);
  const controls = Array.from(document.querySelectorAll(CONTROL)).filter(e => vis(e) && !e.disabled && e.getAttribute('aria-disabled') !== 'true');
  const near = c => { let n = c; for (let i = 0; n && i < 5; i++, n = n.parentElement) { if (n === document.body) return false; if (totals.some(t => n.contains(t))) return true; } return false; };
  const formOf = c => c.form || c.closest('form');
  const numeric = Array.from(document.querySelectorAll('input[inputmode=numeric]')).filter(e => {
    const f = e.form; return vis(e) && f && Array.from(f.querySelectorAll(TOTAL)).some(hasNumber) && Array.from(f.querySelectorAll(CONTROL)).some(submitType); });
  const payForms = new Set([...cc, ...numeric].map(e => e.form).filter(Boolean));
  const totalForms = new Set(totals.map(t => t.closest('form')).filter(Boolean));
  const cand = controls.filter(c => (submitType(c) && formOf(c) && (payForms.has(formOf(c)) || totalForms.has(formOf(c)))) || near(c));
  const candidate = c => cand.includes(c);
  let marked = false, target = '', hits = [];   // hits: the controls of this document with that role and label
  if (want) {
    hits = controls.filter(c => roleOf(c) === want.role && labelOf(c) === want.label);
    const pick = hits.length === 1 ? hits[0] : (hits.filter(candidate).length === 1 ? hits.filter(candidate)[0] : null);
    if (pick) { target = keloPath(pick); marked = true; }
    else if (hits.length > 1) marked = 'ambiguous';
  }
  const describe = c => ({role: roleOf(c), label: labelOf(c), submit: submitType(c), pay_form: !!(formOf(c) && payForms.has(formOf(c)))});
  const curEl = document.querySelector('[itemprop~="priceCurrency"],meta[property="og:price:currency"],[data-currency]');
  const currency = curEl ? clean(curEl.getAttribute('content') || curEl.getAttribute('data-currency') || curEl.textContent).toUpperCase().slice(0, 3) : '';
  return {url: location.href, currency, text: (document.body ? document.body.innerText : '').slice(0, 40000), payment_inputs: cc.length + numeric.length,
          totals: totals.map(t => clean(t.innerText || t.textContent || t.value).slice(0, 60)).slice(0, 5),
          controls: cand.map(describe).slice(0, 12), marked, target, hits: hits.length, chits: hits.filter(candidate).length};
}""")

# What one child frame holds (read in that frame): visible card inputs, or numeric inputs in a form with an amount and a submit.
FRAME_JS = """() => {
  const vis = e => { const r = e.getBoundingClientRect(); if (r.width <= 0 || r.height <= 0) return false;
                     const s = getComputedStyle(e); return s.visibility !== 'hidden' && s.display !== 'none'; };
  const TOTAL = '[itemprop~="totalPaymentDue"],[itemprop~="totalPrice"],[data-total],[data-order-total],[data-checkout-total],output';
  const SUBMIT = 'button:not([type]), button[type=submit], input[type=submit], input[type=image]';
  const hasNumber = e => /\\d/.test(e.innerText || e.textContent || e.value || '');
  const cc = Array.from(document.querySelectorAll('input[autocomplete^="cc-"]')).filter(vis);
  const numeric = Array.from(document.querySelectorAll('input[inputmode=numeric]')).filter(e => {
    const f = e.form; return vis(e) && f && Array.from(f.querySelectorAll(TOTAL)).some(hasNumber) && f.querySelector(SUBMIT); });
  return cc.length + numeric.length;
}"""


async def shown_frames(page: Any) -> AsyncIterator[Any]:
    """The page's child frames the checkout reading covers (cross-origin ones too): the first FRAME_CAP, each at least MIN_FRAME big
    (a smaller one is a hidden helper frame). A frame whose box cannot be read in FRAME_SECONDS is skipped (unknown)."""
    for frame in list(page.frames)[1:FRAME_CAP + 1]:
        try:
            box = await asyncio.wait_for((await frame.frame_element()).bounding_box(), FRAME_SECONDS)
        except Exception:  # noqa: BLE001 - an unreadable frame is unknown, not payment
            continue
        if box and box["width"] >= MIN_FRAME[0] and box["height"] >= MIN_FRAME[1]:
            yield frame


async def frame_payment_forms(page: Any) -> list[str]:
    """The addresses of the page's child frames (cross-origin ones too) that hold a visible payment form. Frames that cannot be read
    or do not answer in time are skipped (unknown)."""
    found: list[str] = []
    async for frame in shown_frames(page):
        try:
            if await asyncio.wait_for(frame.evaluate(FRAME_JS), FRAME_SECONDS):
                found.append(frame.url or "frame")
        except Exception:  # noqa: BLE001 - an unreadable frame is unknown, not payment
            continue
    return found


# Describes one element (a ref the model named): its role and label as PROBE_JS reads them.
DESCRIBE_JS = """(e) => {
  const clean = s => (s || '').replace(/\\s+/g, ' ').trim();
  const r = (e.getAttribute('role') || '').toLowerCase();
  return {role: r || (e.tagName.toLowerCase() === 'a' ? 'link' : 'button'),
          label: clean(e.getAttribute('aria-label') || e.innerText || e.value || e.getAttribute('alt') || e.getAttribute('title') || '').slice(0, 80)};
}"""


@dataclass
class Probe:
    url: str
    text: str
    payment_inputs: int
    totals: list[str]
    frames: list[str]            # child frames that hold a visible payment form
    controls: list[dict[str, Any]]
    marked: Any
    currency: str = ""           # the ISO code the page itself declares (schema.org priceCurrency, data-currency), "" when it declares none
    target: str = ""            # the CSS path of the control `want` named (when marked is True)
    frame: str = ""             # read_page(inside=True): the frame_key of the document `target` is in ("" = the page itself)
    owner: Any = None           # ... and that frame, where checkout_submit presses it (None = the page itself)

    @property
    def path(self) -> str:
        return urlsplit(self.url).path or "/"

    @property
    def is_checkout(self) -> bool:
        """The page's structure is a final checkout step: payment inputs (in the page or any of its frames), or an order total near a submit."""
        return bool(self.payment_inputs or self.frames or (self.totals and self.controls))


def parse_probe(raw: Any) -> Probe | None:
    if not isinstance(raw, dict):
        return None
    return Probe(str(raw.get("url") or ""), str(raw.get("text") or ""), int(raw.get("payment_inputs") or 0),
                 [str(x) for x in raw.get("totals") or []], [str(x) for x in raw.get("frames") or []],
                 [c for c in raw.get("controls") or [] if isinstance(c, dict)], raw.get("marked"),
                 str(raw.get("currency") or ""), str(raw.get("target") or ""))


async def read_page(session: Any, want: dict[str, str] | None = None, *, inside: bool = False, doc: str | None = None) -> Probe | None:
    """Probe the tab's current page (the main frame and every child frame). None when there is no page or it cannot be read.
    `inside` (checkout_review, checkout_submit): the frames of the page that are of the page's own site are read as part of it
    (inside_frames); `doc` limits the pin to one document of it (doc_of)."""
    try:
        page = await session.page()
        raw = await page.evaluate(PROBE_JS, want)
        if isinstance(raw, dict):
            raw["frames"] = await frame_payment_forms(page)
        probe = parse_probe(raw)
    except Exception:  # noqa: BLE001 - a page that cannot be read is not judged a checkout step
        return None
    if probe is None or not inside:
        return probe
    return await inside_frames(page, probe, raw, want, doc)


def page_of(url: str) -> str:
    """What identifies a page the way the checkout compares pages (origin_of + Probe.path; the step judge's cache uses the same): its
    origin and path, without query or fragment."""
    return origin_of(url) + (urlsplit(url or "").path or "/")


async def doc_of(page: Any, frame: Any) -> str:
    """Which document of the page `frame` is, for a pin: "" for the page itself; else the frame element's key (frame_key) and the
    frame document's own full address (without the fragment), so a frame that went to another address, even one that differs only in
    its query, is another document."""
    if frame is None or frame is page or frame is getattr(page, "main_frame", None):
        return ""
    return f"{await frame_key(page, frame)} @ {str(frame.url or '').split('#')[0]}"


async def inside_frames(page: Any, probe: Probe, raw: dict[str, Any], want: dict[str, str] | None, doc: str | None = None) -> Probe:
    """The checkout probe of the page with its frames of the same site (the frames shown_frames covers whose host is of the page's
    site: sites.same_site, one registrable domain, so a shop's own frame from another of its hosts counts, a payment provider's does
    not): their text, totals and controls are added to the page's, and `want` is looked for in each (only in `doc` when it is given:
    the document a ref named at the review, or the one the review pinned, at checkout_submit). The rule that picks among several
    controls of one document picks among documents too: it is pinned when exactly one document has a control with that role and label
    and PROBE_JS pinned it there, or when several have one and exactly one of all those controls is a checkout candidate (a submit of
    the payment or total form, or next to the order total). Otherwise several: "ambiguous" (checkout_review then asks for its ref,
    which names its document). `target` is the CSS path in that document, `frame` (doc_of) and `owner` say which one. A frame that
    cannot be read in FRAME_SECONDS adds nothing."""
    host = urlsplit(probe.url).hostname or ""
    docs: list[tuple[Any, int, int, str, Any, str]] = [
        (probe.marked, int(raw.get("hits") or 0), int(raw.get("chits") or 0), "", None, probe.target)]
    async for frame in shown_frames(page):
        if not same_site(urlsplit(str(frame.url or "")).hostname or "", host):
            continue
        try:
            got = await asyncio.wait_for(frame.evaluate(PROBE_JS, want), FRAME_SECONDS)
            ident = await asyncio.wait_for(doc_of(page, frame), FRAME_SECONDS)
        except Exception:  # noqa: BLE001 - a frame that cannot be read: nothing in it is pinned
            continue
        if not isinstance(got, dict):
            continue
        probe.text += "\n" + str(got.get("text") or "")
        probe.totals += [str(x) for x in got.get("totals") or []]
        probe.controls += [{**c, "frame": ident} for c in got.get("controls") or [] if isinstance(c, dict)]
        docs.append((got.get("marked"), int(got.get("hits") or 0), int(got.get("chits") or 0), ident, frame, str(got.get("target") or "")))
    if want:
        found = [d for d in docs if d[1] and (doc is None or d[3] == doc)]
        picked = found if len(found) == 1 else [d for d in found if d[2]] if sum(d[2] for d in found) == 1 else []
        probe.marked, probe.target = (False, "") if not found else ("ambiguous", "")
        if len(picked) == 1 and picked[0][0] is True:
            probe.marked, _, _, probe.frame, probe.owner, probe.target = picked[0]
        elif len(found) == 1:
            probe.marked = found[0][0]
    return probe


def path_failed(session: Any, failed: bool = True) -> None:
    """checkout_review could not pin down the pay control on the tab's page (True), or pinned it (False): BrowserSession.payment_path_failed."""
    mark = getattr(session, "payment_path_failed", None)
    if mark is not None:
        mark(failed)


def note_stop(session: Any) -> None:
    """The run's typed block (run_blocks owner_step on the site): a scheduled run ends on it, reported, not retried."""
    from .. import run_blocks
    try:
        run_blocks.note("owner_step", run_blocks.site_on(session.current_host()))
    except Exception:  # noqa: BLE001 - no host: the words still stop the step
        pass


def path_stopped(session: Any) -> str:
    note_stop(session)
    return PATH_STOPPED


async def not_pinned(session: Any, head: str, *, ref: bool = False) -> str:
    """checkout_review could not pin down the pay control: the failure is recorded for the page (path_failed) and the model is told
    what really happens next (`head` + NOT_PINNED / NOT_PINNED_STOP, by the page's checkout structure, as guarded decides; on a
    checkout page with the control named by its `ref` nothing is left to try: the run's block is noted at once). When the review had
    already failed on this page, it is not offered again: REVIEW_AGAIN / REVIEW_AGAIN_STOP, with the run's block."""
    checkout_page = await refusal(session) is not None
    if failed_here(session):
        note_stop(session)
        return REVIEW_AGAIN_STOP if checkout_page else REVIEW_AGAIN
    path_failed(session)
    if checkout_page and ref:
        note_stop(session)
    return f"{head} {NOT_PINNED_STOP if checkout_page else NOT_PINNED}"


def failed_here(session: Any) -> bool:
    here = getattr(session, "path_failed_here", None)
    return bool(here is not None and here())


async def refusal(session: Any) -> str | None:
    """REFUSAL when the tab's page is a final checkout step by structure, else None."""
    probe = await read_page(session)
    return REFUSAL if probe is not None and probe.is_checkout else None


def guarded(session: Any, inner: Any = None, *, only_submit: bool = False, tool: str = "") -> Any:
    """A tool's `hold`: first `inner` (waiting while the user controls the browser), then the checkout-step refusal.
    `only_submit`: a typing step refuses only when it presses Enter (the form is submitted by it). `tool`: the step's own name
    (a point press is judged by what is at its point)."""
    async def hold(args: dict[str, Any]) -> str | None:
        held = await inner(args) if inner is not None else None
        if held:
            return held
        if only_submit and not args.get("submit"):
            return None
        if (said := await refusal(session)) is not None:
            # the payment path failed on this page: a paying step is not sent there again (it stops); any other step is refused as before
            pays = getattr(session, "step_pays", None)
            if failed_here(session) and (pays is None or await pays(tool or ("browser_type" if only_submit else "browser_click"), args)):
                return path_stopped(session)
            return said
        net = getattr(session, "submit_refusal", None)   # a submit control the step judge says spends money (no checkout structure here)
        return await net(tool or ("browser_type" if only_submit else "browser_click"), args) if net is not None else None
    return hold


# ---------------------------------------------------------------- the total shown on the page
_NUMBER = re.compile(r"\d(?:[\d.,\u00a0\u202f]*\d)?")


def numbers_in(text: str) -> set[float]:
    """Every amount the text could be read as (both "1.234,56" and "1,234.56" styles; a separator followed by exactly three digits as
    thousands). Used only to see whether the total the model states is on the page."""
    found: set[float] = set()
    for m in _NUMBER.finditer(text or ""):
        tok = re.sub(r"[\u00a0\u202f]", "", m.group(0))
        flat = tok
        # thousands separators: "1,234" / "1.234" / "1,234,567"; a decimal: the last separator with 1-2 digits after it
        digits = re.sub(r"[.,]", "", flat)
        if digits.isdigit():
            found.add(float(digits))
        last = max(flat.rfind(","), flat.rfind("."))
        if last > 0 and 1 <= len(flat) - last - 1 <= 2:
            head = re.sub(r"[.,]", "", flat[:last])
            if head.isdigit() and flat[last + 1:].isdigit():
                found.add(float(f"{head}.{flat[last + 1:]}"))
    return found


def total_shown(text: str, total: float) -> bool:
    return any(abs(n - total) < 0.005 for n in numbers_in(text))


def is_reduction(price: str) -> bool:
    """A price written as a reduction: a minus sign (- or U+2212) before its first digit, or the amount in parentheses."""
    text = str(price or "").strip()
    first = re.search(r"\d", text)
    if first is None:
        return False
    head = text[:first.start()]
    return "-" in head or "\u2212" in head or (head.lstrip().startswith("(") and text.endswith(")"))


def lines_floor(items: Any) -> float | None:
    """The least the order's lines add up to: each line costs at least the price it states, whether that price is the unit's or the
    line's (the quantity is left out for that reason; each price read the smallest way it can be read). A line whose price is a
    reduction (is_reduction: a discount line) lowers it by the most it can be read as. None when no line states a price.
    checkout_review refuses a total below it unless a discount is named."""
    floor, priced = 0.0, False
    for it in items if isinstance(items, list) else []:
        price = str(it.get("unit_price") or it.get("price") or "") if isinstance(it, dict) else ""
        nums = numbers_in(price)
        if nums:
            floor, priced = floor - max(nums) if is_reduction(price) else floor + min(nums), True
    return floor if priced else None


# Every element of a document that a press can act on and that the page shows, by the same reading as TARGET_JS (commits.ACT_SELECTOR:
# the control around the element pressed, else the element itself; commits.CLEAN_JS: its words): its CSS path -> its words.
PAGE_CONTROLS_JS = with_path("""() => {
  %s
  const vis = e => { const r = e.getBoundingClientRect(); if (r.width <= 0 || r.height <= 0) return false;
                     const s = getComputedStyle(e); return s.visibility !== 'hidden' && s.display !== 'none'; };
  const out = {};
  for (const e of document.querySelectorAll('body *')) {
    if (!vis(e)) continue;
    const act = e.closest(%s) || e;
    const p = keloPath(act);
    if (p && !(p in out)) out[p] = clean(act.innerText || act.textContent || '');
  }
  return out;
}""" % (CLEAN_JS, json.dumps(ACT_SELECTOR)))


@dataclass
class PageControls:
    """What the page showed when a payment was approved: per frame (frame_key; "" = the page itself) the CSS path -> words of every
    element a press can act on. `read`: the page itself was read. `complete`: every frame of it was read (within FRAME_CAP), so a frame
    missing here was not there."""
    docs: dict[str, dict[str, str]]
    read: bool
    complete: bool


UNREAD_PAGE = PageControls({}, False, False)


async def frame_key(page: Any, frame: Any) -> str:
    """Which frame of the page `frame` is, read the same way at the approval and at a press: "" for the page itself, else the CSS paths
    of the frame elements from the page down to it."""
    parts: list[str] = []
    f = frame
    while f is not None and f is not page and f is not getattr(page, "main_frame", None):
        parts.insert(0, str(await (await f.frame_element()).evaluate(PATH_OF_JS)))
        f = f.parent_frame
    return " >> ".join(parts)


async def visible_controls(session: Any) -> PageControls:
    """PAGE_CONTROLS_JS in the tab's page and in each of its frames (at most FRAME_CAP, FRAME_SECONDS each, as the checkout probe
    reads them). UNREAD_PAGE when the page itself cannot be read; a frame that cannot be read leaves the reading incomplete."""
    try:
        page = await session.page()
        got = await page.evaluate(PAGE_CONTROLS_JS)
    except Exception:  # noqa: BLE001
        return UNREAD_PAGE
    if not isinstance(got, dict):
        return UNREAD_PAGE
    docs = {"": {str(k): str(v) for k, v in got.items()}}
    frames = list(getattr(page, "frames", []) or [])[1:]
    complete = len(frames) <= FRAME_CAP
    for frame in frames[:FRAME_CAP]:
        try:
            key = await asyncio.wait_for(frame_key(page, frame), FRAME_SECONDS)
            inner = await asyncio.wait_for(frame.evaluate(PAGE_CONTROLS_JS), FRAME_SECONDS)
        except Exception:  # noqa: BLE001 - not read: a press in it cannot be told apart
            complete = False
            continue
        if isinstance(inner, dict):
            docs[key] = {str(k): str(v) for k, v in inner.items()}
        else:
            complete = False
    return PageControls(docs, True, complete)


def after_press(before: PageControls, info: dict[str, Any] | None) -> str | None:
    """What a press on `info` (a click target as BrowserSession.read_target reads it) is after checkout_submit pressed the approved
    payment's control: None = positively new (not on the page at the approval: what the press brought up, such as a confirmation);
    ANOTHER_PURCHASE = the same element, with the same words, was on the page at the approval; CANNOT_TELL = anything else (no path,
    no frame, a frame element, the page or that frame not read at the approval, words that changed): the owner is asked."""
    if not before.read or not info:
        return CANNOT_TELL
    path, frame = str(info.get("control_path") or ""), info.get("frame_key")
    if not path or frame is None or str(info.get("tag") or "") in ("iframe", "frame"):
        return CANNOT_TELL
    seen = before.docs.get(str(frame))
    if seen is None:
        return None if before.complete else CANNOT_TELL
    if path not in seen:
        return None
    return ANOTHER_PURCHASE if seen[path] == str(info.get("text") or "") else CANNOT_TELL


def opened_by_press(rec: Any, info: dict[str, Any] | None, *, reused: bool = False) -> bool:
    """Whether the control `info` belongs to the confirmation the approved payment's own press opened (card p-pay-direct-click, Revision 1):
    the press happened (and each answer since, which set the baseline again); the control is positively new since the approval (after_press) AND not on the page
    as the press began (the baseline, same frame key and CSS path); its OWN document is on the approved site (TARGET_JS's url is the frame's
    own address for a control in a frame); and a press acts on it (no link, plain text or frame element). Structure only: no judge, no word."""
    if rec is None or not rec.pressed or not info or rec.baseline is None:
        return False
    if after_press(rec.approval, info) is not None:
        return False
    path, frame = str(info.get("control_path") or ""), info.get("frame_key")
    if not path or frame is None:
        return False
    was = rec.baseline.docs.get(str(frame))
    if was is None:
        if not rec.baseline.complete:
            return False
    elif path in was and not (reused or was[path] != str(info.get("text") or "")):
        return False   # on the page as the press began with the same words: not the press's; `reused` (confirm_step.unchanged / ConfirmControl.answered) decides the answered slot
    if not same_site(urlsplit(str(info.get("url") or "")).hostname or "", rec.site):
        return False
    return click_route(info) != "" and str(info.get("tag") or "") not in ("iframe", "frame")


def amount_over(totals: list[str], approved: float) -> float | None:
    """The first amount the page's order total elements show that is above `approved` (major units), None when every total element
    shows the approved amount or less, or none can be read. An element that holds the approved amount is fine; otherwise its amount is
    the smallest way to read it ("1.234,56" is 1234.56, not 123456)."""
    for text in totals:
        nums = numbers_in(text)
        if not nums or any(abs(n - approved) < 0.005 for n in nums):
            continue
        if min(nums) > approved + 0.005:
            return min(nums)
    return None


# ---------------------------------------------------------------- reviews
@dataclass
class Review:
    id: str
    owner: str
    host: str
    url: str
    path: str
    role: str
    label: str
    total: float
    currency: str
    at: float
    approved: bool = False
    used: bool = False
    total_unshown: bool = False   # a total of 0 the page did not show as a number: the owner approved it on a card (checkout_review)
    frame: str = ""               # the frame_key of the frame the pay control was pinned in ("" = the page itself): pressed there only
    controls: Any = None          # PageControls: what the page showed when the payment was approved (the confirm step is what is new since)


class Reviews:
    """The reviews of the running server, by id. A review is used once, on the page it was made on."""

    def __init__(self, clock: Any = time.monotonic):
        self._items: dict[str, Review] = {}
        self._clock = clock

    def add(self, owner: str, host: str, probe: Probe, role: str, label: str, total: float, currency: str, rid: str = "",
            frame: str = "") -> Review:
        now = self._clock()
        for k in [k for k, r in self._items.items() if now - r.at > REVIEW_SECONDS]:
            del self._items[k]
        rid = rid or "rv_" + secrets.token_hex(5)
        r = self._items[rid] = Review(rid, owner, host, probe.url, probe.path, role, label, total, currency, now, frame=frame)
        return r

    def get(self, rid: str) -> Review | None:
        r = self._items.get(str(rid or ""))
        if r is not None and self._clock() - r.at > REVIEW_SECONDS:
            del self._items[r.id]
            return None
        return r
