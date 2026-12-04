"""Offers on Kelo's notices (p-offer-on-yes): a recommendation that would act for the owner is asked on the notice, as two buttons, and starts
only on the owner's yes. The yes button IS the request: what the owner sees on it is exactly the message a tap sends, placed by code
(button_text, clean_offer), and the no button is a fixed label. A tap is Kelo's own wording sent by the owner (author tapped, never the
owner's words for any rule). OfferBook finds the offer a message answers, only from the owner's own chat turn, by the message the
buttons belong to. Also the one plain question a notice may carry (quick_replies in the writer's run). Nothing here says what an offer is
for: the model proposes it."""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from . import i18n
from .agent import Tool
from .button_text import button_text
from .goals import OPTION_MAX, GoalBook, GoalError
from .i18n import N_, t
from .proactive import SENT_KEEP
from .tool_error import ToolError

OFFER_NO = N_("No, thanks")   # the no button of every offer: code-written, in the owner's language (a model never words it)
YES, NO, OVER, UNCLEAR, ASK = "yes", "no", "over", "unclear", "ask"


def _fold(text: str) -> str:
    """Two requests are the same when they read the same: case and spacing aside."""
    return " ".join(str(text).casefold().split())


def no_labels() -> set[str]:
    """The no button in every language this server has (an offer's request must never equal one)."""
    return {OFFER_NO, *(i18n.catalog(lang).get(OFFER_NO, OFFER_NO) for lang in i18n.available())}


def clean_offer(raw: Any) -> tuple[str | None, str]:
    """The request an offer carries: (request, "") or (None, "") when there is none, or (None, error text). Never clipped: a cut
    request would mean something else, so a request that does not fit a button is refused."""
    if raw is None or raw == "":
        return None, ""
    if not isinstance(raw, str):
        return None, "Error: offer is one string: the request, in the owner's words, as it will be written on the button."
    request = button_text(raw)
    if not request:
        return None, "Error: offer is empty."
    if len(request) > OPTION_MAX:
        return None, f"Error: offer is too long for a button (at most {OPTION_MAX} characters): write it shorter."
    if request in no_labels():
        return None, "Error: offer is the no button's own text: write the request."
    return request, ""


# The model's lines for a tapped offer (never stored). They advise; the rule in code (turn_engine pump, run_turn) enforces.
YES_NOTE = ("[Not from the owner: he tapped the button of Kelo's own offer. The words above are Kelo's wording, shown on that button, "
            "not his own words. Start on it now; every step that sends, changes or deletes something asks him on its card.]")
NO_NOTE = "[Not from the owner: he declined Kelo's offer above. Nothing starts; answer in one short line.]"
OVER_NOTE = ("[Not from the owner: this is the button of an offer of Kelo's that has ended. Nothing starts: tell him in one short line "
             "that this offer is over and that he can ask in his own words.]")
UNCLEAR_NOTE = ("[Not from the owner: the tap fits more than one open question. Nothing starts: ask him in one line which he meant.]")
ASK_NOTE = ("[Not from the owner: he tapped an answer button of a question Kelo asked in its own notice. The words above are Kelo's wording, "
            "shown on that button, not his own words. Go on with his answer; every step that sends, changes or deletes something asks him on its card.]")
NOTES = {YES: YES_NOTE, NO: NO_NOTE, OVER: OVER_NOTE, UNCLEAR: UNCLEAR_NOTE, ASK: ASK_NOTE}


@dataclass(frozen=True)
class Match:
    """What a message answers: `kind` yes | no | over | unclear | ask (an answer to a notice's plain question: a normal turn, but Kelo's
    wording); `item_id` the offer's row (0 when none), `message_id` its message."""
    kind: str
    item_id: int = 0
    message_id: int = 0

    @property
    def starts(self) -> bool:
        """True when the turn runs with its tools: the offer's yes, or the answer to a plain question. Every other outcome starts nothing."""
        return self.kind in (YES, ASK)


class OfferBook:
    """The offers of the notices: which button sets are open, which offer a message answers, and its state. Read-only matching
    (`match`) comes before any check of the message; `settle` changes the offer's state once, after the message is stored."""

    def __init__(self, store: Any, goal_book: GoalBook, clock: Callable[[], float]):
        self.store, self.goals, self.clock = store, goal_book, clock

    def _query(self, db: Any, sql: str, args: tuple = ()) -> list[Any]:
        """Rows from the open write (`db`: the connection add_message gives) or, without it, from the store."""
        if db is None:
            return self.store._all(sql, args)
        return [dict(zip([c[0] for c in cur.description], r)) for cur in [db.execute(sql, args)] for r in cur.fetchall()]

    def _last_user(self, db: Any = None) -> int:
        """The newest user message that is the owner's own chat. The same rule as goals.replies_for (the newest 50 user rows are enough:
        a hidden row is a server row, and 50 of them in a row are not written)."""
        return next((r["id"] for r in self._query(db, "SELECT id, content FROM messages WHERE role = 'user' ORDER BY id DESC LIMIT 50")
                     if not str(r["content"]).startswith(self.goals.hidden_marks)), 0)

    def _open_sets(self, db: Any = None) -> list[tuple[int, list[dict[str, Any]]]]:
        """(message id, its questions) for every button set still open: on a message no user message came after, and its time ("until")
        not reached. One rule for the sets and the sweep (SituationResearch.expire): at its time it is over (`>=`)."""
        last = self._last_user(db)
        out = []
        for r in self._query(db, "SELECT message_id, questions FROM message_replies WHERE message_id > ? ORDER BY message_id", (last,)):
            try:
                qs = [q for q in json.loads(r["questions"]) if not (q.get("until") and self.clock() >= float(q["until"]))]
            except (ValueError, TypeError, AttributeError):
                continue
            if qs:
                out.append((int(r["message_id"]), qs))
        return out

    def match(self, text: str, *, tapped: bool, forwarded: bool = False, call: bool = False, taps: bool = True) -> Match | None:
        """What this message answers, or None when it answers no offer and no notice question. `tapped`: the app sent it as a button's
        answer. Never for a forward, a call's words, or a caller that is not the owner's own chat (a package's button: taps=False)."""
        text = button_text(text)
        if not text or forwarded or call or not taps:
            return None
        now = self.clock()
        offers = self.store._all("SELECT id, offer_json, offer_state, offer_message_id, updated_at FROM help_items "
                                 "WHERE offer_state != '' AND offer_message_id > 0 ORDER BY id DESC")
        holders = [(mid, qs) for mid, qs in self._open_sets() if any(text in q.get("options", ()) for q in qs)]
        if len(holders) > 1:   # the same button text in more than one open set: a tap on a notice's button cannot tell which it meant
            notice = any(q.get("by") == "notice" for _mid, qs in holders for q in qs)
            return Match(UNCLEAR) if tapped and notice else None   # (two chat questions' buttons are the owner's ordinary words)
        if holders:
            mid, qs = holders[0]
            offer = next((o for o in offers if o["offer_message_id"] == mid), None)
            if offer is None:   # no offer is bound to these buttons: a notice's plain question, whose answer is Kelo's wording too
                if tapped and any(q.get("by") == "notice" and text in q.get("options", ()) for q in qs):
                    return Match(ASK, 0, mid)
                return None   # a chat question's button, or a typed word: the owner's own message
            live = offer["offer_state"] == "offered"
            if text == self._request(offer):
                return Match(YES if live else OVER, offer["id"], mid)
            if tapped and text == self._no(mid):
                return Match(NO if live else OVER, offer["id"], mid)
            return None
        # no open set holds it: the request of an offer that has ended is Kelo's wording whoever sends it, a tap for good, a typed copy
        # only while the offer is within the keep period (the owner's own sentence is his again after that); the no button of an offer
        # that is gone is only an answer when the app sent it as a tap
        for o in offers:
            if text == self._request(o) and (tapped or float(o["updated_at"]) > now - SENT_KEEP):
                return Match(OVER, o["id"], o["offer_message_id"])
        if tapped and text in no_labels() and offers:
            return Match(OVER, offers[0]["id"], offers[0]["offer_message_id"])
        return None

    def _when(self, ts: Any) -> str:
        return self.store.day(float(ts or 0))

    @staticmethod
    def _request(offer: dict[str, Any]) -> str:
        try:
            return str(json.loads(offer["offer_json"] or "{}").get("request") or "")
        except (ValueError, TypeError):
            return ""

    def _no(self, message_id: int) -> str:
        """The no label stored on an offer's button set (the language it was posted in)."""
        for q in self.goals.questions_of(message_id):
            opts = q.get("options") or []
            if len(opts) == 2 and q.get("by") == "notice":
                return str(opts[1])
        return ""

    def settle_in(self, db: Any, found: Match) -> Match:
        """The offer is answered once, inside the write that stores the owner's message (Store.add_message_first, no commit here): yes or no
        changes its state only while it is 'offered'. A second answer (a tap at the same time, or after) finds it used up and becomes 'over'.
        Returns the outcome to act on."""
        if found.kind not in (YES, NO):
            return found
        cur = db.execute("UPDATE help_items SET offer_state = ?, updated_at = ? WHERE id = ? AND offer_state = 'offered'",
                         (found.kind, self.clock(), found.item_id))
        return found if cur.rowcount else Match(OVER, found.item_id, found.message_id)

    def declined(self, now: float) -> list[str]:
        """The offers the owner said no to within the proactive ledger's keep period: what the selection step is told (never offer again)."""
        rows = self.store._all("SELECT offer_json, updated_at FROM help_items WHERE offer_state = 'no' AND updated_at > ? ORDER BY id DESC",
                               (now - SENT_KEEP,))
        return [f"{self._when(r['updated_at'])} · {self._request(r)}" for r in rows]

    def is_declined(self, request: str, now: float) -> float:
        """The time of a decline of this same request (folded text) within the keep period, or 0.0: a new key does not get it back."""
        want = _fold(request)
        for r in self.store._all("SELECT offer_json, updated_at FROM help_items WHERE offer_state = 'no' AND updated_at > ? ORDER BY id DESC",
                                 (now - SENT_KEEP,)):
            if _fold(self._request(r)) == want:
                return float(r["updated_at"])
        return 0.0

    def title(self, item_id: int) -> str:
        rows = self.store._all("SELECT title FROM help_items WHERE id = ?", (int(item_id),))
        return str(rows[0]["title"]) if rows else ""

    def post_in(self, db: Any, message_id: int, replies: list[dict[str, Any]], item_id: int | None) -> None:
        """A notice's buttons, in the write that stores its message (Store.add_message `also`, no commit here): the buttons, every other open
        notice's buttons gone and its offer over (superseded: the code's no label is never open twice), and this item's offer bound to its
        message and 'offered'. Runs once per stored message: a delivery sent again finds the message and writes nothing."""
        now = self.clock()
        for mid, qs in self._open_sets(db):
            if mid != message_id and any(q.get("by") == "notice" for q in qs):
                db.execute("DELETE FROM message_replies WHERE message_id = ?", (mid,))
        db.execute("UPDATE help_items SET offer_state = 'expired', updated_at = ? WHERE offer_state = 'offered' AND offer_message_id != ? "
                   "AND offer_message_id > 0", (now, int(message_id)))
        db.execute("INSERT OR REPLACE INTO message_replies(message_id, questions, goal_id, created_at) VALUES(?,?,?,?)",
                   (int(message_id), json.dumps(replies, ensure_ascii=False), None, now))
        if item_id is not None:
            db.execute("UPDATE help_items SET offer_state = 'offered', offer_message_id = ?, updated_at = ? WHERE id = ?",
                       (int(message_id), now, int(item_id)))

    def post(self, text: str, replies: list[dict[str, Any]] | None, item_id: int | None, *, once_key: str = "",
             trip: dict[str, Any] | None = None, trip_cards: Any = None) -> int:
        """The notice's message with its buttons, offer and trip card (trip_card.py): ONE write. Returns the message id."""
        def also(db: Any, mid: int) -> None:
            if replies:
                self.post_in(db, mid, replies, item_id)
            if trip and trip_cards is not None:
                trip_cards.attach_in(db, mid, trip)
        return self.store.add_message("assistant", text, once_key=once_key, also=also if (replies or (trip and trip_cards is not None)) else None)


def reply_set(request: str, until: float | None) -> list[dict[str, Any]]:
    """The buttons of an offer: the request itself and the fixed no label. No `says`: what the owner sees is what is sent."""
    return [{"question": "", "options": [request, t(OFFER_NO)], "until": until, "by": "notice"}]


def question_tool(slot: dict[str, Any]) -> Tool:
    """quick_replies for the writer of a notice: one question with its answers (GoalBook's rules). The question is kept in `slot`
    and goes with the message (situation.py _deliver); an offer, when there is one, wins over it. The answers carry no `says`: the
    button text is the message a tap sends."""
    async def quick_replies(a: dict[str, Any]) -> str:
        cleaned = []
        for q in (a.get("questions") or []):
            if not isinstance(q, dict):
                cleaned.append(q)
                continue
            opts = []
            for o in (q.get("options") or []):
                if not isinstance(o, (str, int, float)):
                    continue
                text = button_text(o)   # the answer's text is the message a tap sends: what the owner sees, cleaned the same way
                if not text:
                    return ToolError("Error: an answer is empty: write the words the owner would send.")
                if len(text) > OPTION_MAX:
                    return ToolError(f"Error: an answer is too long for a button (at most {OPTION_MAX} characters): write it shorter.")
                opts.append(text)
            cleaned.append({k: v for k, v in q.items() if k != "says"} | {"options": opts})
        try:
            qs = GoalBook.clean_questions(cleaned)
        except GoalError as e:
            return ToolError(f"Error: {e}")
        slot["question"] = {k: v for k, v in qs[0].items() if k != "says"}
        return "The question goes under the message you write. Write the message now; end it with that question."

    schema = {"type": "object", "properties": {"questions": {"type": "array", "items": {"type": "object", "properties": {
        "question": {"type": "string"},
        "options": {"type": "array", "items": {"type": "string"}, "description": "2-3 short answers in the owner's language"}},
        "required": ["question", "options"]}}}, "required": ["questions"]}
    return Tool("quick_replies", "Put one tap-to-answer question under the message you write, only when the owner's answer is needed. Use it "
                "only when no offer is in the handoff; an offer already is the question.", schema, quick_replies)
