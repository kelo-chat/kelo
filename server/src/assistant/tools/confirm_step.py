"""The confirmation a shop shows right after its pay control was pressed (a layer "are you sure?", a second button, a dialog of the page).

One approval = one order = one charge (card p-pay-direct-click, briefs/p-pay-direct-click.md "Revision 1" and the Kelo Bot decisions on it,
2026-12-01). checkout_submit presses the recorded pay control once, then ANSWERS the confirmations that press opened, one after another, while the
answers under the approval stay below ANSWER_LIMIT (owner decision item 37, 2026-12-01; may_answer_further). Everything the page shows after
the last answer is the result. Each answer is recorded in the pay ledger (pay_terms.AttemptJournal.answer) before its click.

This module finds, by structure, the controls the press opened (checkout.opened_by_press: new since the approval and since the press began,
on the approved site, a press acts on them), reads the part of the page each one sits in (QUESTION_JS) and gives them to the order judge
(step_judge.order_step: does this control confirm exactly the approved order?). It decides nothing by a word of any language.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Any

from .browser import TARGET_READ_MS   # the time the reading of one control gets: the click reading's own
from .checkout import FRAME_CAP, FRAME_SECONDS, frame_key, opened_by_press, visible_controls
from .commits import TARGET_JS, label_of


@dataclass
class ConfirmControl:
    key: str           # the frame_key of the frame it is in ("" = the page itself)
    path: str          # its CSS path in that frame
    label: str         # what it says (commits.label_of: an input button's value too)
    owner: Any         # the page or the frame to press it in
    info: dict[str, Any]
    answer: str | None = None   # the order judge's answer: this_order | result | other | None (no answer)
    reason: str = ""
    question: str = ""          # the text of the part of the page it sits in (QUESTION_JS), as the judge was shown it
    answered: tuple[str, str] | None = None   # (name, page-part text) of the confirmation answered at this same slot, when its text differs now


# The text of the part of the page a control sits in: the dialog (by role or element) or the outermost fixed layer around it; else the first
# ancestor whose text holds more than the labels of the pressable controls inside it. Whitespace collapsed, digits KEPT (an amount must be
# visible to the judge; TARGET_JS's own `scene` masks them). No length cut of its own: the judge's request bound applies.
QUESTION_JS = r"""(el) => {
  const clean = (s) => (s || '').replace(/\s+/g, ' ').trim();
  let root = el.closest('[role=dialog],[role=alertdialog],[aria-modal=true],dialog');
  if (!root) {
    let f = null;
    for (let x = el; x && x !== document.body && x !== document.documentElement; x = x.parentElement) { if (getComputedStyle(x).position === 'fixed') f = x; }
    root = f;
  }
  if (!root) {
    // only the controls whose words are in innerText count as labels: an input button's value is not in innerText, so counting it would make a
    // short question (a layer's "최종 확인" beside two input buttons) look like the whole page
    const labels = (n) => [...n.querySelectorAll('button,a[href],[role=button]')]
      .map((c) => clean(c.innerText || '')).join(' ');
    for (let x = el.parentElement; x && x !== document.body && x !== document.documentElement; x = x.parentElement) {
      if (clean(x.innerText).length > labels(x).length) { root = x; break; }
    }
  }
  return clean((root || el.ownerDocument.body).innerText);
}"""


ANSWER_LIMIT = 2   # source: owner 2026-12-01 item 37 (answer a second confirmation of the same order)

# A native pop-up of the approved payment's press that the order judge could not read (no verdict): answered OK, as the press itself would
# (one charge), or dismissed with the owner told it could not be judged and what it said. A pop-up the judge reads as another question is
# always dismissed and the owner is told. The answered case is told to the owner too, without stopping the run.
ANSWER_UNREADABLE_POP_UP = True   # source: owner 2026-12-01 item 37 (purchase first)


def may_answer_further(rec: Any, approval: dict[str, Any], info: dict[str, Any] | None) -> bool:
    """The ONE place that says whether one more confirmation of the same order may be answered under this approval: the carry answers a
    confirmation the previous answer opened, and only while fewer than ANSWER_LIMIT answers are made (rec.answers; the ledger refuses the
    same count atomically). Never after a result: the press record ends with purchase_result. The owner decided this number (item 37)."""
    return rec is not None and rec.pressed and rec.answers < ANSWER_LIMIT


async def opened(session: Any, rec: Any) -> list[ConfirmControl]:
    """The controls on the page now that belong to the confirmation the pay press opened (checkout.opened_by_press), read once."""
    if rec is None or not rec.pressed or rec.baseline is None:
        return []
    after = await visible_controls(session)
    if not after.read:
        return []
    page = await session.page()
    frames: dict[str, Any] = {"": page}
    for frame in list(getattr(page, "frames", []) or [])[1:FRAME_CAP + 1]:
        try:
            frames[await asyncio.wait_for(frame_key(page, frame), FRAME_SECONDS)] = frame
        except Exception:  # noqa: BLE001 - a frame that cannot be named cannot be pressed in
            continue
    out: list[ConfirmControl] = []
    for key, controls in after.docs.items():
        if key not in frames:
            continue
        for path in controls:
            if path in (rec.approval.docs.get(key) or {}):
                continue   # on the page at the approval: not what the press opened
            if path in (rec.baseline.docs.get(key) or {}):
                # on the page as the press began: new only when it is not the same confirmation (see unchanged and ConfirmControl.answered)
                info = await read(session, page, frames[key], path)
                if info is None:
                    continue
                cand = ConfirmControl(key, path, label_of(info, ""), frames[key], info)
                if await unchanged(rec, cand):
                    continue   # exactly the words and the question of the one answered: still shown, not pressed again
                if at_slot(rec, cand):
                    cand.answered = (rec.slot[2], rec.slot[3])   # the order judge reads whether it is the same question or a new one
                if opened_by_press(rec, info, reused=True):
                    out.append(cand)
                continue
            info = await read(session, page, frames[key], path)
            if info is not None and opened_by_press(rec, info):
                out.append(ConfirmControl(key, path, label_of(info, ""), frames[key], info))
    return out


def at_slot(rec: Any, cand: ConfirmControl) -> bool:
    """The control sits at the slot the last answer clicked (same frame, same CSS path)."""
    return rec.slot is not None and (cand.key, cand.path) == (rec.slot[0], rec.slot[1])


async def unchanged(rec: Any, cand: ConfirmControl) -> bool:
    """The control at the answered slot shows exactly the words and the question the answer clicked: it is the answered one, still shown, and
    is never pressed again. Any other text at that slot is not decided here: the order judge is given both texts (ConfirmControl.answered) and
    reads whether it is the same question still showing, or a different question of this order that needs its own answer. A question that
    cannot be read now is not unchanged."""
    if not at_slot(rec, cand) or cand.label != rec.slot[2]:   # the words the answer clicked (label_of: an input button's value too)
        return False
    now_question = await question(cand)
    return bool(now_question) and now_question == rec.slot[3]


async def read(session: Any, page: Any, owner: Any, path: str) -> dict[str, Any] | None:
    """What the control at `path` in `owner` is (commits.TARGET_JS, as a click's own reading), or None when it cannot be read."""
    try:
        got = await asyncio.wait_for(owner.locator(path).first.evaluate(TARGET_JS, timeout=TARGET_READ_MS),
                                     TARGET_READ_MS / 1000 + 0.5)
    except Exception:  # noqa: BLE001
        return None
    if not isinstance(got, dict):
        return None
    return await session._with_listeners(got, page, owner)


async def question(c: ConfirmControl) -> str:
    """The text of the part of the page the control sits in (QUESTION_JS); "" when it cannot be read."""
    try:
        return str(await asyncio.wait_for(c.owner.locator(c.path).first.evaluate(QUESTION_JS, timeout=TARGET_READ_MS),
                                          TARGET_READ_MS / 1000 + 0.5) or "")
    except Exception:  # noqa: BLE001
        return ""


async def judge(session: Any, candidates: list[ConfirmControl], order: dict[str, Any]) -> None:
    """Each candidate's answer to "does this control confirm exactly the approved order?" (no judge wired: no answer)."""
    for c in candidates:
        c.question = await question(c)
        if session.step_judge is None:
            got = None
        elif c.answered is not None:
            got = await session.step_judge.order_step(c.info, order, c.question, c.answered)
        else:
            got = await session.step_judge.order_step(c.info, order, c.question)
        c.answer, c.reason = got if got is not None else (None, "")


async def candidate_of(session: Any, info: dict[str, Any]) -> "ConfirmControl | None":
    """A control the run named (read_target's reading of it) as a ConfirmControl: its frame and CSS path, to read its question and press it."""
    page = await session.page()
    frames: dict[str, Any] = {"": page}
    for frame in list(getattr(page, "frames", []) or [])[1:FRAME_CAP + 1]:
        try:
            frames[await asyncio.wait_for(frame_key(page, frame), FRAME_SECONDS)] = frame
        except Exception:  # noqa: BLE001
            continue
    path = str(info.get("control_path") or "")
    if not path:
        return None
    # A ref resolves from the page, frames included, so the reading names the page as its owner even when the control is in a frame
    # (browser.frame_for): the document it is in is then the one whose address is the control's own url (TARGET_JS's url).
    url = str(info.get("url") or "")
    own = [k for k, f in frames.items() if str(getattr(f, "url", "") or "") == url]
    if len(own) != 1:
        return None
    key = own[0]
    return ConfirmControl(key, path, label_of(info, ""), frames[key], info)
