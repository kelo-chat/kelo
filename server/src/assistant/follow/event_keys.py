"""Event keys without title words (p-follow-outside-titles, MF1, MF4). A key is printed to the owner and to models, so it never carries an
event's words: a phone id and an event without an id are keyed by a digest of the title (items.event_key). The database written before
the change is moved once, when the new code opens it (meta flag): every calendar row and every tombstone and alias that holds an old key
is moved from the key's own text (no row is needed, so a removed event's tombstone and an alias are moved too); the references are moved
with them (checks, work links, goals). A calendar row written by someone else, and kept with an empty outside_title, moves its words to
outside_title and gets the label as its title (fail closed: an event under way is never re-found, so it stays labelled until the finder
sees it again as the owner's own).

A Nest event's id is `nest:<package id>:<digest>` (p-nest-id-key): the id its service gave is outside text, so it never stays in a key. The
rows written before that are moved by a second step with its own flag (_nest), in every place a key is kept: items, checks, work links,
tombstones, aliases, goals, held leads, sent reminders and the calendar snapshots. The two steps rewrite disjoint keys, so either order
(and either deploy order) gives the same database."""

from __future__ import annotations

import json
import re
from typing import Any

from ..calendars import title_digest
from ..mail_plans import clean_refs
from ..nest_sources import nest_event_id
from .items import event_label

FLAG = "event_keys"
FLAG_NEST = "event_keys_nest"
NEST_OLD = re.compile(r"(cal:)?nest:([a-z][a-z0-9_]{0,31}):(.*)", re.S)   # a Nest key or id before the change: the service's own id text is the tail
PHONE_OLD = re.compile(r"cal:phone:(\d+):(?![0-9a-f]{10}$)(.*)", re.S)   # the phone id before the change: the title's first 40 characters (a 10-hex digest is the new form already)
PHONE_HEX = re.compile(r"cal:phone:(\d+):([0-9a-f]{10})")
CALDAV_ID = re.compile(r"cal:caldav:[0-9a-f]{10}:\d+")                 # CalDAV ids carry a digest, never a title
PROVIDER_ID = re.compile(r"cal:(gcal|outlook):[^:]*")                   # Google and Outlook ids: no title, no start time


def _near(key_start: int, starts_at: float | None) -> bool:
    """The key's start is the row's start (or one within the same ten minutes as is_removed and the copies' match), or no start is known."""
    return starts_at is None or abs(key_start - float(starts_at)) <= 600


def key_text_to_new(old: str, starts_at: float | None = None, words: str = "") -> str | None:
    """The key an old key becomes, from the key's own text and the start of the row (or tombstone) that owns it. Only the two old
    title-bearing shapes are rewritten: a phone id whose start is the row's start, and a key without an id whose tail is the start.
    None: any other key (a Google, Outlook, CalDAV or Nest id, a mail key, a key already in the new form, a no-id key of another start)."""
    m = PHONE_OLD.fullmatch(old)
    if m and _near(int(m[1]), starts_at):
        return f"cal:phone:{m[1]}:{title_digest(m[2])}"
    m = PHONE_HEX.fullmatch(old)   # a tail of 10 hex characters is a digest already, unless the row's own words ARE those characters
    if m and words and m[2] == words[:40] and _near(int(m[1]), starts_at):
        return f"cal:phone:{m[1]}:{title_digest(m[2])}"
    if not old.startswith("cal:") or CALDAV_ID.fullmatch(old) or PROVIDER_ID.fullmatch(old) or old.startswith(("cal:n:", "cal:nest:")):
        return None
    head, sep, tail = old[4:].rpartition(":")
    if not sep or not tail.isdigit() or not _near(int(tail), starts_at):
        return None
    return f"cal:n:{title_digest(head.strip())}:{int(tail)}"


def _has_column(db: Any, table: str, column: str) -> bool:
    return any(r[1] == column for r in db.execute(f"PRAGMA table_info({table})").fetchall())


def _has_table(db: Any, table: str) -> bool:
    return db.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)).fetchone() is not None


def nest_key_to_new(old: str) -> str | None:
    """The key (or id, without the "cal:") a Nest key written before the change becomes, from its own text. None: any other key."""
    m = NEST_OLD.fullmatch(old)
    return (m[1] or "") + nest_event_id(m[2], m[3]) if m else None


def migrate(db: Any) -> None:
    """The title step, then the Nest step: each runs once per database (its own meta flag), in one transaction."""
    _titles(db)
    _nest(db)


def _titles(db: Any) -> None:
    if db.execute("SELECT 1 FROM meta WHERE key = ?", (FLAG,)).fetchone():
        return
    db.execute("PRAGMA defer_foreign_keys = ON")
    rows = [dict(r) for r in db.execute("SELECT * FROM follow_items").fetchall()]
    keys = {r["key"] for r in rows}
    mapping: dict[str, str] = {}
    for r in rows:
        new = key_text_to_new(r["key"], r["starts_at"], r["outside_title"] or r["title"])
        if new and new != r["key"] and new not in keys:
            mapping[r["key"]] = new
            keys.add(new)

    def moved(key: str, start: float) -> str:
        return mapping.get(key) or key_text_to_new(key, start) or key

    changed: dict[str, tuple[str, str, str]] = {}    # old key -> (new key, old title, new title) of every row whose title or key moved
    for r in rows:
        if not r["key"].startswith("cal:"):
            continue
        new_key = mapping.get(r["key"], r["key"])
        title, outside_title, outside_place, place = r["title"], r["outside_title"], r["outside_place"], r["place"]
        refs = json.dumps(clean_refs(json.loads(r["refs"] or "{}")), ensure_ascii=False)
        if not outside_title and r["title"]:                  # fail closed: the words move out, the label is the title
            outside_title, outside_place, place = r["title"], r["place"], ""
            title = event_label(r["kind"], clean_refs(json.loads(r["refs"] or "{}")))
        if new_key == r["key"] and (title, outside_title, outside_place, place) == (r["title"], r["outside_title"], r["outside_place"],
                                                                                 r["place"]):
            continue
        db.execute("UPDATE follow_items SET key = ?, title = ?, outside_title = ?, place = ?, outside_place = ?, refs = ? WHERE key = ?",
                   (new_key, title, outside_title, place, outside_place, refs, r["key"]))
        if new_key != r["key"]:
            db.execute("UPDATE follow_checks SET item_key = ? WHERE item_key = ?", (new_key, r["key"]))
            if _has_table(db, "work_follow"):
                db.execute("UPDATE work_follow SET follow_key = ? WHERE follow_key = ?", (new_key, r["key"]))
        changed[r["key"]] = (new_key, str(r["title"]), title)

    for key, starts_at, removed_at in db.execute("SELECT key, starts_at, removed_at FROM follow_removed").fetchall():
        new = mapping.get(key) or key_text_to_new(key, starts_at)   # the owner's removals, with no row left: the key's own text and start
        if new and new != key:
            db.execute("DELETE FROM follow_removed WHERE key = ? AND starts_at = ?", (key, starts_at))
            db.execute("INSERT OR REPLACE INTO follow_removed(key, starts_at, removed_at) VALUES(?, ?, ?)", (new, starts_at, removed_at))

    for key, aliases, starts_at in db.execute("SELECT key, aliases, starts_at FROM follow_items").fetchall():
        try:
            have = json.loads(aliases or "[]")
        except ValueError:
            continue
        now = [moved(a, starts_at) for a in have]   # each alias is judged against the start of the row that owns it
        if now != have:
            db.execute("UPDATE follow_items SET aliases = ? WHERE key = ?", (json.dumps(now, ensure_ascii=False), key))

    if changed and _has_table(db, "goals") and _has_column(db, "goals", "refs"):
        for gid, title, refs_json in db.execute("SELECT id, title, refs FROM goals").fetchall():
            try:
                refs = json.loads(refs_json or "{}")
            except ValueError:
                continue
            old = refs.get("event")
            if old not in changed:
                continue
            new, old_title, new_title = changed[old]
            refs["event"] = new
            db.execute("UPDATE goals SET refs = ?, title = ? WHERE id = ?",
                       (json.dumps(refs, ensure_ascii=False), new_title if title == old_title else title, gid))
    db.execute("INSERT OR REPLACE INTO meta(key, value) VALUES(?, 'done')", (FLAG,))
    db.commit()


def _json_of(text: Any, kind: type) -> Any:
    try:
        got = json.loads(text or "")
    except (TypeError, ValueError):
        return None
    return got if isinstance(got, kind) else None


def _nest(db: Any) -> None:
    """Moves every Nest key kept before the change to the digest form (one transaction)."""
    if db.execute("SELECT 1 FROM meta WHERE key = ?", (FLAG_NEST,)).fetchone():
        return
    db.execute("PRAGMA defer_foreign_keys = ON")
    keys = {r[0] for r in db.execute("SELECT key FROM follow_items").fetchall()}
    for key in sorted(keys):
        new = nest_key_to_new(key) if key.startswith("cal:nest:") else None
        if not new or new == key or new in keys:
            continue
        keys.add(new)
        db.execute("UPDATE follow_items SET key = ? WHERE key = ?", (new, key))
        db.execute("UPDATE follow_checks SET item_key = ? WHERE item_key = ?", (new, key))
        if _has_table(db, "work_follow"):
            db.execute("UPDATE work_follow SET follow_key = ? WHERE follow_key = ?", (new, key))
    for key, aliases in db.execute("SELECT key, aliases FROM follow_items").fetchall():
        have = _json_of(aliases, list)
        now = [nest_key_to_new(a) or a if isinstance(a, str) else a for a in have or []]
        if now != have:
            db.execute("UPDATE follow_items SET aliases = ? WHERE key = ?", (json.dumps(now, ensure_ascii=False), key))
    for key, starts_at in db.execute("SELECT key, starts_at FROM follow_removed WHERE key LIKE 'cal:nest:%'").fetchall():
        new = nest_key_to_new(key)
        if new and new != key:
            db.execute("UPDATE OR REPLACE follow_removed SET key = ? WHERE key = ? AND starts_at = ?", (new, key, starts_at))
    if _has_table(db, "goals") and _has_column(db, "goals", "refs"):
        for gid, refs_json in db.execute("SELECT id, refs FROM goals").fetchall():
            refs = _json_of(refs_json, dict)
            new = nest_key_to_new(refs["event"]) if refs and isinstance(refs.get("event"), str) else None
            if new and new != refs["event"]:
                db.execute("UPDATE goals SET refs = ? WHERE id = ?", (json.dumps({**refs, "event": new}, ensure_ascii=False), gid))
    if _has_table(db, "proactive_held"):
        for key, cand_json in db.execute("SELECT key, cand FROM proactive_held").fetchall():
            cand = _json_of(cand_json, dict)
            extra = cand.get("extra") if cand else None
            new = nest_key_to_new(extra["cal"]) if isinstance(extra, dict) and isinstance(extra.get("cal"), str) else None
            if new and new != extra["cal"]:
                cand["extra"] = {**extra, "cal": new}
                db.execute("UPDATE proactive_held SET cand = ? WHERE key = ?", (json.dumps(cand, ensure_ascii=False), key))
    if _has_table(db, "event_reminders_sent"):
        for key, job_id, starts_at, lead in db.execute("SELECT event_key, job_id, starts_at, lead FROM event_reminders_sent WHERE event_key LIKE 'nest:%'").fetchall():
            new = nest_key_to_new(key)
            if new and new != key:
                db.execute("UPDATE OR REPLACE event_reminders_sent SET event_key = ? WHERE event_key = ? AND job_id = ? AND starts_at = ? AND lead = ?",
                           (new, key, job_id, starts_at, lead))
    for meta in ("situation:calendar", "situation:watch_calendar"):
        row = db.execute("SELECT value FROM meta WHERE key = ?", (meta,)).fetchone()
        snap = _json_of(row[0], dict) if row else None
        if snap is not None:
            moved = {nest_key_to_new(k) or k: v for k, v in snap.items()}
            if moved != snap:
                db.execute("UPDATE meta SET value = ? WHERE key = ?", (json.dumps(moved, ensure_ascii=False), meta))
    db.execute("INSERT OR REPLACE INTO meta(key, value) VALUES(?, 'done')", (FLAG_NEST,))
    db.commit()
