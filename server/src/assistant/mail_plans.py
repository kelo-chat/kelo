"""Plans found in new mail (event_kinds.MailBookings), the mail still waiting to be read for them, and whether a plan has been told.

A plan is a dated fact the mail states (its start and end are verbatim passages of the mail, checked in event_kinds). A plan is the
owner's only when the mail is about the same booking: the same reference, or the same flight number on the same local day (never the
flight number alone). A later mail that matches a known plan with other facts is a claim: it is stored and told as what that mail says,
and it changes the plan only after the owner confirms it (confirm(): the owner's own word, or a status reading of the plan's own flight).
A mail's own Date header is never trusted for order (anyone can forge it): the first mail seen is the plan, later mails are ordered by when Kelo
read them (arrival, then rowid), and a mail is never dropped for being "older": a different mail of a known booking is a claim and is told.
Tell-state (shown_at) is kept apart from the stored plan: a plan or a claim is told once, by a pass that got through."""

from __future__ import annotations

import json
import re
import time
from typing import Any

from .button_text import button_text
from .i18n import N_, t
from .item_labels import GENERAL_WORD, KIND_WORDS, date_text, item_title  # noqa: F401 - the label builders live there (no follow/ import)

SCHEMA = """
CREATE TABLE IF NOT EXISTS mail_plans (
    message_key TEXT PRIMARY KEY,
    account TEXT NOT NULL,
    message_id TEXT NOT NULL DEFAULT '',
    sender TEXT NOT NULL DEFAULT '',
    mail_at REAL NOT NULL,
    status TEXT NOT NULL DEFAULT 'plan',
    of_key TEXT NOT NULL DEFAULT '',
    kind TEXT NOT NULL,
    title TEXT NOT NULL,
    starts_at REAL NOT NULL,
    ends_at REAL,
    start_local TEXT NOT NULL DEFAULT '',
    start_zone TEXT NOT NULL DEFAULT '',
    end_local TEXT NOT NULL DEFAULT '',
    end_zone TEXT NOT NULL DEFAULT '',
    place TEXT NOT NULL DEFAULT '',
    refs_json TEXT NOT NULL DEFAULT '{}',
    changes TEXT NOT NULL DEFAULT '',
    confirmed_by TEXT NOT NULL DEFAULT '',
    confirmed_at REAL,
    shown_at REAL,
    read_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_mail_plans_start ON mail_plans(starts_at);
CREATE INDEX IF NOT EXISTS idx_mail_plans_account_id ON mail_plans(account, message_id);
CREATE INDEX IF NOT EXISTS idx_mail_plans_of ON mail_plans(of_key);
CREATE TABLE IF NOT EXISTS mail_waiting (
    message_key TEXT PRIMARY KEY,
    account TEXT NOT NULL,
    uid TEXT NOT NULL,
    subject TEXT NOT NULL DEFAULT '',
    sender TEXT NOT NULL DEFAULT '',
    snippet TEXT NOT NULL DEFAULT '',
    mail_at REAL NOT NULL,
    step TEXT NOT NULL DEFAULT 'triage',
    tries INTEGER NOT NULL DEFAULT 0,
    added_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_mail_waiting_mail ON mail_waiting(mail_at);
"""

# status of a row: a plan; a repeat of it (SAME), never told; a claim
PLAN, SAME = "plan", "same"
CLAIM = "claim"
SENDER_MAX = 70   # characters of a sender shown anywhere (the address comes first, so a long display name cannot push it out)
SAID_MAX = 160    # characters of the mail's own passage shown anywhere
CANCELS = "cancels"   # what a mail says of its booking when it cancels it (the other value is "changes", or "" for a plain confirmation)
PAST_GRACE = 300   # seconds: a plan that started this long ago is no news
FACT_KEYS = tuple("kind subject starts_at ends_at start_local start_zone end_local end_zone".split())   # the fields a confirmed claim replaces


def address_of(sender: str) -> str:
    """The address part of a From header, lower case. A display name is never part of it (a name proves nothing)."""
    from email.utils import parseaddr
    return parseaddr(str(sender or ""))[1].strip().lower()


def sender_view(sender: str, limit: int = SENDER_MAX) -> str:
    """A sender for people and the model: the address first, then the display name, cut to `limit` (control and direction characters gone)."""
    from email.utils import parseaddr
    name, addr = parseaddr(str(sender or ""))
    addr, name = button_text(addr), button_text(name)
    return (f"{addr} ({name})" if addr and name else addr or name)[:limit]


_DESIGNATOR = re.compile(r"[A-Z0-9]{2} ?[0-9]{1,4}")   # a flight designator and number, as event_kinds states them
def item_label(it: dict[str, Any]) -> str:
    """The line label of a follow item. A title that came from a mail (the model's "what" or the mail's subject) is outside text and is
    never in an always-present prompt line: for a mail item the label is built here (mail_title) from the kind, a flight's designator and
    the day, nothing else, whatever an older row holds as its title. Other items keep their title."""
    if str(it.get("source") or "") != "mail":
        return str(it.get("title") or "")
    return mail_title(str(it.get("kind") or ""), clean_refs(it.get("refs") or {}))


# What a follow item made from a mail may carry as refs: each value only in its own shape (the mail's words are none of these).
_REF_SHAPES = {
    "flight": re.compile(r"[A-Z0-9]{2}[0-9]{1,4}"),
    "date": re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}"),
    "booking": re.compile(r"[A-Z0-9][A-Z0-9-]{3,15}"),   # 4 to 16 characters: airline record locators are 5 to 7 (IATA PNR), hotel and rental confirmations up to about 16; the mail standard's shapes are wider
    "from": re.compile(r"[A-Z]{3}"),
    "to": re.compile(r"[A-Z]{3}"),
    "tracking": re.compile(r"[A-Z0-9][A-Z0-9-]{5,39}"),
    "all_day": re.compile(r"TRUE"),                       # a flag: the mail gave a day and no time (or no zone): never an invented hour
    "time_as_written": re.compile(r"[0-2][0-9]:[0-5][0-9]"),   # the time the mail wrote when its zone is not known
}


def clean_refs(refs: dict[str, Any]) -> dict[str, str]:
    """The refs of a mail plan that have their own shape (a designator, a date, a booking reference, an airport code, a tracking number,
    the all-day flag, a written time), upper case and without spaces (the flag in lower case). Every other key, and a value of another
    shape, is dropped: it is the mail's own wording."""
    out: dict[str, str] = {}
    for key, shape in _REF_SHAPES.items():
        value = re.sub(r"\s+", "", str(refs.get(key) or "")).upper()
        if value and shape.fullmatch(value):
            out[key] = value.lower() if key == "all_day" else value
    return out


def mail_title(kind: str, refs: dict[str, str]) -> str:
    """The title of a follow item made from a mail (or from an event someone else wrote), built by item_labels.item_title: the kind's
    word in the owner's language, the flight's designator (a flight only) and the day. No word of the mail is in it."""
    return item_title(kind, refs)


def _norm(value: Any) -> str:
    return str(value or "").upper().replace(" ", "")


norm_ref = _norm   # how two references (and designators) are compared everywhere: case and spaces do not matter


# The limits are the mail standard's (RFC 5321, 4.5.3.1): a local part of at most 64 characters, a domain of at most 255 (the bound
# of 100 here keeps the whole address within its 254). The top-level label of 2 to 24 letters is Kelo's own bound (no RFC sets it: it
# covers today's longest real labels); a longer or odd address is not shown, it is said in words.
_ADDRESS = re.compile(r"[a-z0-9][a-z0-9._%+\-]{0,63}@[a-z0-9][a-z0-9.\-]{0,100}\.[a-z]{2,24}")


def shown_address(sender: str) -> str:
    """The address of a sender as the owner may be shown it: plain letters, digits and ._%+- on both sides of the @ and at most 90
    characters. A quoted local part, a long or odd one is not shown (it is said in words instead): it could carry text."""
    addr = address_of(sender)
    return addr if len(addr) <= 90 and _ADDRESS.fullmatch(addr) else ""


def _same_facts(old: dict[str, Any], new: dict[str, Any]) -> bool:
    """The facts a repeat would state (start, end, flight, from, to, place). An empty value on either side is no difference."""
    old_refs, new_refs = old.get("refs") or {}, new.get("refs") or {}
    pairs = [
        (old.get("start_local"), new.get("start_local")),
        (old.get("end_local"), new.get("end_local")),
        (old_refs.get("flight"), new_refs.get("flight")),
        (old_refs.get("from"), new_refs.get("from")),
        (old_refs.get("to"), new_refs.get("to")),
        (old.get("place"), new.get("place")),
    ]
    return all(not a or not b or a == b for a, b in pairs)


def when_text(row: dict[str, Any], local: Any) -> str:
    """When a plan is, said for the owner: the owner's local time, or the time as written when its zone is not known."""
    def part(stamp: float, text: str, zone: str) -> str:
        return local(stamp) if zone or not text else f"{text} ({t('time zone not known')})"
    start = part(row["starts_at"], row.get("start_local") or "", row.get("start_zone") or "")
    if row.get("ends_at") is None:
        return start
    return f"{start} -> {part(row['ends_at'], row.get('end_local') or '', row.get('end_zone') or '')}"


class MailPlans:
    """Stores the plans of new mail, the waiting mail (mail_waiting) and the tell-state of each plan."""

    def __init__(self, store: Any) -> None:
        self.store = store
        with self.store._lock:
            self.store._db.executescript(SCHEMA)
            self.store._db.commit()

    # ------------------------------------------------------------------------------------------------ plans
    def _row_to_dict(self, r: dict[str, Any]) -> dict[str, Any]:
        try:
            refs = json.loads(r.get("refs_json") or "{}")
        except ValueError:
            refs = {}
        if not isinstance(refs, dict):
            refs = {}
        return {
            "id": r["message_key"],
            "account": r["account"],
            "kind": r["kind"],
            "subject": r["title"],
            "starts_at": float(r["starts_at"]),
            "ends_at": float(r["ends_at"]) if r.get("ends_at") is not None else None,
            "start_local": r.get("start_local") or "",
            "start_zone": r.get("start_zone") or "",
            "end_local": r.get("end_local") or "",
            "end_zone": r.get("end_zone") or "",
            "place": r.get("place") or "",
            "body": "",
            "refs": refs,
            "changes": r.get("changes") or "",
            "sender": r.get("sender") or "",
            "message_id": r.get("message_id") or "",
            "mail_at": float(r["mail_at"]),
            "status": r.get("status") or PLAN,
            "of_key": r.get("of_key") or "",
            "confirmed_by": r.get("confirmed_by") or "",
            "shown_at": float(r["shown_at"]) if r.get("shown_at") is not None else None,
            "read_at": float(r["read_at"]),
        }

    def _confirmed_claims(self, plan_key: str) -> list[dict[str, Any]]:
        """The claims of a plan the owner (or a status reading) has confirmed, in the order the owner confirmed them (never by the mail's own date)."""
        rows = self.store._all("SELECT * FROM mail_plans WHERE of_key = ? AND status = ? AND confirmed_by != '' ORDER BY confirmed_at, rowid",
                               (plan_key, CLAIM))
        return [self._row_to_dict(r) for r in rows]

    def _open_claims(self, plan_key: str) -> list[dict[str, Any]]:
        rows = self.store._all("SELECT * FROM mail_plans WHERE of_key = ? AND status = ? AND confirmed_by = '' ORDER BY rowid",
                               (plan_key, CLAIM))
        return [self._row_to_dict(r) for r in rows]

    @staticmethod
    def _fold(plan: dict[str, Any], confirmed: list[dict[str, Any]]) -> dict[str, Any]:
        """The plan as it stands: the plan's own facts, with the newest confirmed claim's facts in place of them (a confirmed cancellation
        gives "changes": "cancels"). The plan's own row and the earlier facts stay in the table. "fact_at" is the date of the mail that
        gave the facts now in force."""
        out = dict(plan)
        out["refs"] = dict(plan["refs"])
        out["changes"] = ""
        if not confirmed:
            return out
        c = confirmed[-1]
        out["confirmed_by"] = c["confirmed_by"]
        if c["changes"] == CANCELS:
            out["changes"] = CANCELS   # the plan's facts stay as they were: what is cancelled is that booking
            return out
        for k in FACT_KEYS:
            out[k] = c[k]
        out["place"] = c["place"] or plan["place"]
        out["refs"].update({k: v for k, v in c["refs"].items() if v not in (None, "")})
        for k in ("all_day", "time_as_written"):   # how the time is written belongs to the facts now in force: a stale one must not survive
            if k not in c["refs"]:
                out["refs"].pop(k, None)
        if out["start_local"]:
            out["refs"]["date"] = out["start_local"][:10]
        return out

    def _known(self, plan: dict[str, Any]) -> dict[str, Any] | None:
        """The plan (as it stands) this mail is about: the same booking reference, or the same flight number on the same local day (the
        day it was booked for or the day it stands for now). Never the flight number alone (two bookings of one flight on two days are two plans)."""
        refs = plan.get("refs") or {}
        ref = _norm(refs.get("booking"))
        flight = _norm(refs.get("flight"))
        day = str(plan.get("start_local") or "")[:10]
        for r in self.store._all("SELECT * FROM mail_plans WHERE status = ? ORDER BY rowid", (PLAN,)):   # the first mail seen is the plan
            own = self._row_to_dict(r)
            known = self._fold(own, self._confirmed_claims(own["id"]))
            if ref and _norm(known["refs"].get("booking")) == ref:
                return known
            if flight and day and _norm(known["refs"].get("flight")) == flight and day in (own["start_local"][:10], known["start_local"][:10]):
                have = _norm(known["refs"].get("booking"))
                if ref and have and ref != have:
                    continue   # a different, given booking reference: another booking, its own plan (never a claim on this one)
                return known
        return None

    def add(self, key: str, account: str, plan: dict[str, Any], *, message_id: str, sender: str, mail_at: float, read_at: float) -> str:
        """Stores what one mail gives. Returns the status:
        "plan"  a new plan, told once;
        "same"  the mail repeats the plan as it stands: never told;
        "claim" a change or cancellation, or other facts, of a plan (or a cancellation with no known plan): kept and told as what that mail
                says. A claim never changes its plan: only confirm() does, and only on the owner's word or a status reading;
        "dup"   the same Message-ID in this account under another UID or UIDVALIDITY: the same mail, nothing stored."""
        if message_id and self.store._all("SELECT 1 FROM mail_plans WHERE account = ? AND message_id = ? LIMIT 1", (account, message_id)):
            return "dup"
        says = plan.get("changes") or ""
        mail_at = min(float(mail_at), float(read_at))   # a Date later than the time Kelo read the mail is not trusted
        sender = button_text(sender)
        known = self._known(plan)
        if known is None:
            status = CLAIM if says else PLAN   # a change with no plan to change: told as a claim, nothing is applied
            of_key = ""
        else:
            of_key = known["id"]
            if says != CANCELS and known["changes"] != CANCELS and _same_facts(known, plan):
                status = SAME
            else:
                status = CLAIM
        shown = None if status in (PLAN, CLAIM) else read_at   # a plan or a claim is news; a repeat or an older mail is kept and never told
        refs = dict(plan.get("refs") or {})
        if "said" in refs:
            refs["said"] = button_text(refs["said"])
        self.store._run(
            "INSERT OR IGNORE INTO mail_plans (message_key, account, message_id, sender, mail_at, status, of_key, kind, title, starts_at, "
            "ends_at, start_local, start_zone, end_local, end_zone, place, refs_json, changes, shown_at, read_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (key, account, message_id or "", sender, float(mail_at), status, of_key, plan.get("kind") or "trip", plan["what"],
             float(plan["starts_at"]), float(plan["ends_at"]) if plan.get("ends_at") is not None else None,
             plan.get("start_local") or "", plan.get("start_zone") or "", plan.get("end_local") or "", plan.get("end_zone") or "",
             plan.get("place") or "", json.dumps(refs, ensure_ascii=False), says, shown, float(read_at)),
        )
        return status

    # ------------------------------------------------------------------------------------------------ claims
    def claim_for(self, plan_key: str, mail: str) -> dict[str, Any] | None:
        """The open claim of this plan that the mail id names (the id a told entry shows: the mail's UID in its mailbox). None when no claim
        matches, or when two claims of this plan share that id (the caller says so: it must not guess)."""
        wanted = str(mail or "").strip()
        if not wanted:
            return None
        hits = [c for c in self._open_claims(plan_key) if c["id"].rsplit(":", 1)[-1] == wanted or c["id"] == wanted]
        return hits[0] if len(hits) == 1 else None

    def open_claims_of(self, plan_key: str) -> list[dict[str, Any]]:
        """The claims of a plan nobody has confirmed, oldest mail first: {"id", "says", "sender", "mail_at", "start_local", "start_zone", "said"}."""
        return [self._claim_view(c) for c in self._open_claims(plan_key)]

    @staticmethod
    def _claim_view(c: dict[str, Any]) -> dict[str, Any]:
        return {"id": c["id"], "says": c["changes"] or "changes", "sender": c["sender"], "mail_at": c["mail_at"], "start_local": c["start_local"],
                "start_zone": c["start_zone"], "said": str(c["refs"].get("said") or "")[:SAID_MAX], "account": c["account"]}

    def confirm(self, claim_key: str, by: str, now: float | None = None) -> bool:
        """Takes the claim's facts into its plan: `by` says who confirmed ("owner", or the status source). Only a claim of a known plan
        can be confirmed, once. The plan's own row and its earlier facts stay. Returns whether a claim was confirmed."""
        who = str(by or "").strip()
        if not who:
            return False
        cur = self.store._run(
            "UPDATE mail_plans SET confirmed_by = ?, confirmed_at = ? WHERE message_key = ? AND status = ? AND of_key != '' AND confirmed_by = '' "
            "AND EXISTS (SELECT 1 FROM mail_plans p WHERE p.message_key = mail_plans.of_key AND p.status = ?)",
            (who, float(time.time() if now is None else now), claim_key, CLAIM, PLAN))
        return bool(cur.rowcount)

    def plan_now(self, plan_key: str) -> dict[str, Any] | None:
        """The plan as it stands (its confirmed claims folded in), or None."""
        rows = self.store._all("SELECT * FROM mail_plans WHERE message_key = ? AND status = ?", (plan_key, PLAN))
        return self._fold(self._row_to_dict(rows[0]), self._confirmed_claims(plan_key)) if rows else None

    def plan_key_of(self, item_keys: list[str]) -> str:
        """The plan an item of the follow list stands for: its key or one of its aliases, `mail:<plan key>`. "" when none is a plan."""
        for k in item_keys:
            if k.startswith("mail:") and self.store._all("SELECT 1 FROM mail_plans WHERE message_key = ? AND status = ?", (k[5:], PLAN)):
                return k[5:]
        return ""

    # ---------------------------------------------------------------------------------------------- reading
    def upcoming(self, now: float | None = None, days: int = 14) -> list[dict[str, Any]]:
        """The plans as they stand, starting between `now - 300` and `now + days`, soonest first. A plan's confirmed claims are folded
        in (the newest mail's facts win; a confirmed cancellation gives "changes": "cancels"); its open claims are under "claims". The
        id is always the plan's own key, and the reading time decides nothing."""
        cur = time.time() if now is None else float(now)
        out = []
        for r in self.store._all("SELECT * FROM mail_plans WHERE status = ? ORDER BY starts_at, rowid", (PLAN,)):
            plan = self._fold(self._row_to_dict(r), self._confirmed_claims(r["message_key"]))
            if not (cur - PAST_GRACE <= plan["starts_at"] <= cur + days * 86400):
                continue
            plan["claims"] = [self._claim_view(c) for c in self._open_claims(r["message_key"])]
            out.append(plan)
        out.sort(key=lambda p: p["starts_at"])
        return out

    def unshown(self, now: float) -> list[dict[str, Any]]:
        """The plans and claims no pass has been given yet. One whose start has passed is not news: it is marked shown here, at once. A
        claim carries "known": the plan it is about as it stands (None when no plan matches it)."""
        self.store._run("UPDATE mail_plans SET shown_at = ? WHERE status IN (?, ?) AND shown_at IS NULL AND starts_at < ?",
                        (float(now), PLAN, CLAIM, float(now) - PAST_GRACE))
        rows = self.store._all("SELECT * FROM mail_plans WHERE status IN (?, ?) AND shown_at IS NULL ORDER BY rowid", (PLAN, CLAIM))
        out = []
        for r in rows:
            d = self._row_to_dict(r)
            if d["status"] == CLAIM:
                base = self.store._all("SELECT * FROM mail_plans WHERE message_key = ?", (d["of_key"],)) if d["of_key"] else []
                d["known"] = self._fold(self._row_to_dict(base[0]), self._confirmed_claims(d["of_key"])) if base else None
            out.append(d)
        return out

    def mark_shown(self, keys: list[str], now: float) -> None:
        """Marks plans as told: called by a pass that got through (situation._done) for the plans its pack held."""
        for k in keys:
            self.store._run("UPDATE mail_plans SET shown_at = ? WHERE message_key = ? AND shown_at IS NULL", (float(now), k))

    def cleanup(self, now: float) -> int:
        """Removes the plans that ended more than KEEP_DAYS ago (the same 90 days as help_items: situation.KEEP_DAYS). A plan
        without an end time counts from its start. Called by SituationResearch.cleanup (daily). Returns the rows removed."""
        from .situation import KEEP_DAYS   # situation imports this module: the constant is read at call time
        cut = now - KEEP_DAYS * 86400
        cur = self.store._run("DELETE FROM mail_plans WHERE COALESCE(ends_at, starts_at) < ?", (cut,))
        return int(cur.rowcount or 0)

    # ---------------------------------------------------------------------------------------- waiting mail
    def add_waiting(self, rows: list[dict[str, Any]], now: float) -> int:
        """Puts new mail on the list to be read for bookings (triage). A mail that already has a plan is not put back. Returns the rows added."""
        added = 0
        for r in rows:
            cur = self.store._run(
                "INSERT OR IGNORE INTO mail_waiting (message_key, account, uid, subject, sender, snippet, mail_at, step, tries, added_at) "
                "SELECT ?, ?, ?, ?, ?, ?, ?, 'triage', 0, ? WHERE NOT EXISTS (SELECT 1 FROM mail_plans WHERE message_key = ?)",
                (r["message_key"], r["account"], r["uid"], r.get("subject") or "", r.get("sender") or "", r.get("snippet") or "",
                 float(r["mail_at"]), float(now), r["message_key"]),
            )
            added += int(cur.rowcount or 0)
        return added

    def waiting(self, step: str) -> list[dict[str, Any]]:
        return [dict(r) for r in self.store._all("SELECT * FROM mail_waiting WHERE step = ? ORDER BY added_at, rowid", (step,))]

    def waiting_count(self) -> int:
        return int(self.store._all("SELECT COUNT(*) AS n FROM mail_waiting")[0]["n"])

    def set_step(self, key: str, step: str) -> None:
        self.store._run("UPDATE mail_waiting SET step = ? WHERE message_key = ?", (step, key))

    def bump(self, key: str) -> int:
        """One more try for a waiting mail; returns the tries it has now."""
        self.store._run("UPDATE mail_waiting SET tries = tries + 1 WHERE message_key = ?", (key,))
        rows = self.store._all("SELECT tries FROM mail_waiting WHERE message_key = ?", (key,))
        return int(rows[0]["tries"]) if rows else 0

    def drop(self, key: str) -> None:
        self.store._run("DELETE FROM mail_waiting WHERE message_key = ?", (key,))

    def trim_waiting(self, limit: int) -> int:
        """Keeps the newest `limit` waiting mails (by when they arrived); returns how many older ones were dropped."""
        extra = self.waiting_count() - int(limit)
        if extra <= 0:
            return 0
        keys = [r["message_key"] for r in self.store._all("SELECT message_key FROM mail_waiting ORDER BY added_at, rowid LIMIT ?", (extra,))]
        for k in keys:
            self.drop(k)
        return len(keys)

    def cleanup_waiting(self, now: float) -> int:
        from .situation import KEEP_DAYS
        cur = self.store._run("DELETE FROM mail_waiting WHERE mail_at < ?", (now - KEEP_DAYS * 86400,))
        return int(cur.rowcount or 0)
