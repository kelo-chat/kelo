"""Database persistence for follow-through: upcoming items, checks, readings, and source usage."""

from __future__ import annotations

import json
import re
import sqlite3
import time
from collections.abc import Iterable
from datetime import date
from typing import Any

from .items import UpcomingItem, from_row, own_when, same_thing

SCHEMA = """
CREATE TABLE IF NOT EXISTS follow_items (
    key TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    title TEXT NOT NULL,
    starts_at REAL NOT NULL,
    ends_at REAL,
    place TEXT NOT NULL DEFAULT '',
    refs TEXT NOT NULL DEFAULT '{}',
    source TEXT NOT NULL DEFAULT '',
    state TEXT NOT NULL DEFAULT 'planned',
    plan TEXT NOT NULL DEFAULT '{}',
    prep TEXT NOT NULL DEFAULT '[]',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    aliases TEXT NOT NULL DEFAULT '[]',
    outside_title TEXT NOT NULL DEFAULT '',
    outside_place TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS follow_checks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    item_key TEXT NOT NULL REFERENCES follow_items(key) ON DELETE CASCADE,
    kind TEXT NOT NULL,
    refs TEXT NOT NULL DEFAULT '{}',
    fields TEXT NOT NULL DEFAULT '[]',
    from_offset TEXT NOT NULL DEFAULT '-3h',
    until_offset TEXT NOT NULL DEFAULT '+30m',
    window_start REAL NOT NULL,
    window_end REAL NOT NULL,
    every_minutes INTEGER NOT NULL DEFAULT 10,
    next_at REAL NOT NULL,
    last_at REAL,
    state TEXT NOT NULL DEFAULT 'active',
    consecutive_errors INTEGER NOT NULL DEFAULT 0,
    last_error TEXT NOT NULL DEFAULT '',
    told TEXT NOT NULL DEFAULT '{}',
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_follow_checks_item ON follow_checks(item_key);
CREATE INDEX IF NOT EXISTS idx_follow_checks_due ON follow_checks(state, next_at);
CREATE TABLE IF NOT EXISTS follow_readings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    check_id INTEGER NOT NULL REFERENCES follow_checks(id) ON DELETE CASCADE,
    at REAL NOT NULL,
    ok INTEGER NOT NULL DEFAULT 1,
    fields TEXT NOT NULL DEFAULT '{}',
    detail TEXT NOT NULL DEFAULT '',
    page TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_follow_readings_check ON follow_readings(check_id, at);
CREATE TABLE IF NOT EXISTS follow_removed (
    key TEXT NOT NULL,
    starts_at REAL NOT NULL,
    removed_at REAL NOT NULL,
    own_when TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (key, starts_at)
);
CREATE TABLE IF NOT EXISTS follow_series_off (
    series TEXT PRIMARY KEY,
    removed_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS follow_usage (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source TEXT NOT NULL,
    month TEXT NOT NULL,
    calls INTEGER NOT NULL DEFAULT 0,
    notified_allowance INTEGER NOT NULL DEFAULT 0,
    UNIQUE(source, month)
);
"""


ITEM_COLS = ("key", "kind", "title", "starts_at", "ends_at", "place", "refs", "source", "state", "plan", "prep", "created_at", "updated_at", "aliases", "status_page", "outside_title", "outside_place", "series", "judged")
CHECK_COLS = ("id", "item_key", "kind", "refs", "fields", "from_offset", "until_offset", "window_start", "window_end", "every_minutes", "next_at", "last_at", "state", "consecutive_errors", "last_error", "told", "created_at")
READING_COLS = ("id", "check_id", "at", "ok", "fields", "detail", "page")


def _to_dict(row: Any, cols: tuple[str, ...]) -> dict[str, Any]:
    if isinstance(row, dict):
        return dict(row)
    if hasattr(row, "keys"):
        return {k: row[k] for k in row.keys()}
    if isinstance(row, (tuple, list)):
        return {cols[i]: row[i] for i in range(min(len(cols), len(row)))}
    return {}


def _day_of_key(key: str) -> str:
    """The own day in the two all-day ids Kelo builds from the event's day (phone, CalDAV), else "". Only ids Kelo builds from an all-day
    event's own day: a Nest id or a provider id is never read as a day."""
    m = re.fullmatch(r"cal:phone:(\d{4}-\d{2}-\d{2}):[0-9a-f]{10}", key) or re.fullmatch(r"cal:caldav:[0-9a-f]{10}:(\d{4}-\d{2}-\d{2})", key)
    if not m:
        return ""
    try:
        return date.fromisoformat(m.group(1)).isoformat()
    except ValueError:
        return ""


class FollowStore:
    def __init__(self, db_or_store: Any, clock: Any = time.time):
        self.clock = clock
        self.on_saved: Any = None     # carried.py: a NEW item was saved (its key); the server sets it
        self.on_removed: Any = None   # carried.py: an item is gone (its key); its link goes with it
        if isinstance(db_or_store, sqlite3.Connection):
            self._db = db_or_store
            self._store = None
        else:
            self._store = db_or_store
            self._db = getattr(db_or_store, "_db", db_or_store)

        self._lock = getattr(self._store, "_lock", _DummyLock())
        with self._lock:
            self._db.row_factory = sqlite3.Row
            self._db.executescript(SCHEMA)
            self._db.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
            cols = [r[1] for r in self._db.execute("PRAGMA table_info(follow_items)").fetchall()]
            if "aliases" not in cols:   # a database from before the aliases column
                self._db.execute("ALTER TABLE follow_items ADD COLUMN aliases TEXT NOT NULL DEFAULT '[]'")
            for col in ("outside_title", "outside_place"):   # a database from before the words someone else wrote were kept apart
                if col not in cols:
                    self._db.execute(f"ALTER TABLE follow_items ADD COLUMN {col} TEXT NOT NULL DEFAULT ''")
            if "status_page" not in cols:   # a database from before the status page column: the flight's found status page address
                self._db.execute("ALTER TABLE follow_items ADD COLUMN status_page TEXT NOT NULL DEFAULT ''")
            for col, default in (("series", "'[]'"), ("judged", "''")):   # series: the calendar series ids; judged: "" before the judge's care call, "care" or "kept"
                if col not in cols:
                    self._db.execute(f"ALTER TABLE follow_items ADD COLUMN {col} TEXT NOT NULL DEFAULT {default}")
            check_cols = [r[1] for r in self._db.execute("PRAGMA table_info(follow_checks)").fetchall()]
            if "told" not in check_cols:   # a database from before the told column: the last value told of each watched field
                self._db.execute("ALTER TABLE follow_checks ADD COLUMN told TEXT NOT NULL DEFAULT '{}'")
            reading_cols = [r[1] for r in self._db.execute("PRAGMA table_info(follow_readings)").fetchall()]
            if "page" not in reading_cols:   # a database from before the trip card: which page a reading came from
                self._db.execute("ALTER TABLE follow_readings ADD COLUMN page TEXT NOT NULL DEFAULT ''")
            removed_cols = [r[1] for r in self._db.execute("PRAGMA table_info(follow_removed)").fetchall()]
            if "own_when" not in removed_cols:   # a database from before tombstones kept the event's own day
                self._db.execute("ALTER TABLE follow_removed ADD COLUMN own_when TEXT NOT NULL DEFAULT ''")
                for key, starts_at in self._db.execute("SELECT key, starts_at FROM follow_removed").fetchall():
                    day = _day_of_key(key)
                    if day:
                        self._db.execute("UPDATE follow_removed SET own_when = ? WHERE key = ? AND starts_at = ?", (day, key, starts_at))
            self._db.commit()
            from .event_keys import migrate as migrate_event_keys   # local: the migration reads items.py (which imports this package)
            migrate_event_keys(self._db)   # once per database: event keys without title words (p-follow-outside-titles)
        self.merge_duplicates()

    def _run(self, sql: str, params: tuple[Any, ...] = ()) -> sqlite3.Cursor:
        with getattr(self._store, "_lock", _DummyLock()):
            cur = self._db.execute(sql, params)
            self._db.commit()
            return cur

    def _all(self, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        with getattr(self._store, "_lock", _DummyLock()):
            cur = self._db.execute(sql, params)
            cols = [c[0] for c in cur.description] if cur.description else []
            return [dict(zip(cols, row, strict=False)) for row in cur.fetchall()]

    def _one(self, sql: str, params: tuple[Any, ...] = ()) -> dict[str, Any] | None:
        with getattr(self._store, "_lock", _DummyLock()):
            cur = self._db.execute(sql, params)
            cols = [c[0] for c in cur.description] if cur.description else []
            row = cur.fetchone()
            return dict(zip(cols, row, strict=False)) if row else None

    # ---- one-time flags (the same meta table the server keeps its settings in) ----
    def has_flag(self, key: str) -> bool:
        return self._one("SELECT 1 AS x FROM meta WHERE key = ?", (key,)) is not None

    def set_flag(self, key: str) -> None:
        self._run("INSERT INTO meta(key, value) VALUES(?, '1') ON CONFLICT(key) DO UPDATE SET value = '1'", (key,))

    # ---- items -----------------------------------------------------------------
    def save_item(self, item: UpcomingItem, plan: dict[str, Any] | None = None, state: str = "planned",
                  prep: list[dict[str, Any]] | None = None) -> None:
        now = self.clock()
        is_new = self._one("SELECT 1 AS x FROM follow_items WHERE key = ?", (item.key,)) is None
        plan_json = json.dumps(plan or {})
        prep_json = json.dumps(prep or [])
        refs_json = json.dumps(item.refs or {})
        before = self._one("SELECT refs, status_page, series FROM follow_items WHERE key = ?", (item.key,))
        series_json = json.dumps(sorted({*json.loads((before or {}).get("series") or "[]"), *item.series}))   # the union: a series id is never forgotten
        self._run(
            "INSERT INTO follow_items(key, kind, title, starts_at, ends_at, place, refs, source, state, plan, prep, created_at, updated_at, "
            "outside_title, outside_place, series) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(key) DO UPDATE SET kind=excluded.kind, title=excluded.title, starts_at=excluded.starts_at, "
            "ends_at=excluded.ends_at, place=excluded.place, refs=excluded.refs, source=excluded.source, state=excluded.state, "
            "plan=excluded.plan, prep=excluded.prep, updated_at=excluded.updated_at, outside_title=excluded.outside_title, "
            "outside_place=excluded.outside_place, series=excluded.series",
            (item.key, item.kind, item.title, item.starts_at, item.ends_at, item.place, refs_json, item.source,
             state, plan_json, prep_json, now, now, item.outside_title, item.outside_place, series_json),
        )
        if before is not None and before["status_page"] and self._flight_of(before["refs"]) != self._flight_of(refs_json):
            self.clear_status_page(item.key)   # another flight or date: the kept status page is the old flight's
        if item.aliases:
            self.add_aliases(item.key, list(item.aliases))
        if is_new and self.on_saved is not None:
            self.on_saved(item.key)

    @staticmethod
    def _flight_of(refs: Any) -> tuple[str, str]:
        """(flight, date) of a stored refs JSON or dict: what a status page belongs to."""
        d = json.loads(refs) if isinstance(refs, str) else (refs or {})
        return str(d.get("flight") or ""), str(d.get("date") or "")

    def set_status_page(self, key: str, url: str) -> None:
        """Keeps the https address of the flight's status page with the item (found by search, or the operator's template)."""
        self._run("UPDATE follow_items SET status_page = ? WHERE key = ?", (url, key))

    def clear_status_page(self, key: str) -> None:
        self._run("UPDATE follow_items SET status_page = '' WHERE key = ?", (key,))

    def get_item(self, key: str) -> dict[str, Any] | None:
        row = self._one("SELECT * FROM follow_items WHERE key = ?", (key,))
        return self._item_dict(row) if row else None

    def list_items(self, state: str | None = None) -> list[dict[str, Any]]:
        if state:
            rows = self._all("SELECT * FROM follow_items WHERE state = ? ORDER BY starts_at", (state,))
        else:
            rows = self._all("SELECT * FROM follow_items ORDER BY starts_at")
        return [self._item_dict(r) for r in rows]

    def add_aliases(self, key: str, aliases: list[str]) -> None:
        """Other sources' keys for this same item: a later sync from any of them reaches the same item."""
        row = self._one("SELECT aliases FROM follow_items WHERE key = ?", (key,))
        if row is None:
            return
        have = json.loads(row["aliases"] or "[]")
        new = [a for a in aliases if a and a != key and a not in have]
        if new:
            self._run("UPDATE follow_items SET aliases = ? WHERE key = ?", (json.dumps(have + new), key))

    def find_same(self, item: UpcomingItem) -> dict[str, Any] | None:
        """The stored item that is the same real-world thing as this one (by key or alias first, then by structure)."""
        mine = {item.key, *item.aliases}
        stored = self.list_items()
        for s in stored:
            if mine & {s["key"], *s.get("aliases", [])}:
                return s
        for s in stored:
            if same_thing(item, from_row(s)):
                return s
        return None

    def delete_item(self, key: str) -> None:
        for ch in self.list_checks(item_key=key):
            self._run("DELETE FROM follow_readings WHERE check_id = ?", (ch["id"],))
        self._run("DELETE FROM follow_checks WHERE item_key = ?", (key,))
        self._run("DELETE FROM follow_items WHERE key = ?", (key,))
        if self.on_removed is not None:
            self.on_removed(key)

    def remove_item(self, key: str) -> bool:
        """The owner takes the item off the list for good: it and its checks go, and its keys (and its aliases') are tombstoned so
        the calendar and the nightly look-back do not put it back. Returns False for an unknown key."""
        it = self.get_item(key)
        if it is None:
            return False
        now = self.clock()
        own = own_when(it.get("refs") or {})
        for k in [key, *it.get("aliases", [])]:
            self._run("INSERT OR REPLACE INTO follow_removed(key, starts_at, removed_at, own_when) VALUES(?, ?, ?, ?)",
                      (k, float(it["starts_at"]), now, own))
        self.delete_item(key)
        return True

    def series_off(self, series: str | Iterable[str] | None) -> bool:
        """True when the owner took any of these calendar series off the list (taking one date off takes all its dates off)."""
        ids = [series] if isinstance(series, str) else [x for x in (series or ()) if x]
        return bool(ids) and any(self._one("SELECT 1 AS hit FROM follow_series_off WHERE series = ?", (x,)) for x in ids if x)

    def set_series_off(self, ids: Iterable[str]) -> None:
        for x in ids:
            if x:
                self._run("INSERT OR IGNORE INTO follow_series_off(series, removed_at) VALUES(?, ?)", (x, self.clock()))

    def is_removed(self, key: str, starts_at: float, own: str = "") -> bool:
        """True when the owner removed this key for this event. An item whose time is written without a zone (an all-day day, a time
        said in chat) is the same event on the same own day (and time), wherever its midnight was put. Anything else is the same event
        when it starts within ten minutes (the same tolerance as items.same_thing). An event that moved to another day or start is new again."""
        row = self._one("SELECT 1 AS hit FROM follow_removed WHERE key = ? AND "
                        "CASE WHEN own_when != '' AND ? != '' THEN own_when = ? ELSE ABS(starts_at - ?) <= 600 END",
                        (key, own, own, float(starts_at)))
        return row is not None

    def _history(self, key: str) -> int:
        row = self._one("SELECT (SELECT COUNT(*) FROM follow_checks WHERE item_key = ?) + "
                        "(SELECT COUNT(*) FROM follow_readings WHERE check_id IN (SELECT id FROM follow_checks WHERE item_key = ?)) AS n",
                        (key, key))
        return int(row["n"]) if row else 0

    def merge_duplicates(self) -> int:
        """Folds items that are one real-world thing into the one with the most history (checks and readings); returns how many were
        dropped. The other's keys become aliases, its checks move over (a check the kept item already has is dropped, its readings
        move to the kept one's), then the duplicate row is deleted."""
        items = self.list_items()
        groups: list[list[dict[str, Any]]] = []
        for it in items:
            me = from_row(it)
            for g in groups:
                if any(same_thing(me, from_row(o)) or {it["key"], *it["aliases"]} & {o["key"], *o["aliases"]} for o in g):
                    g.append(it)
                    break
            else:
                groups.append([it])
        dropped = 0
        for g in groups:
            if len(g) < 2:
                continue
            keep = max(g, key=lambda i: (self._history(i["key"]), -float(i.get("created_at") or 0)))
            for dup in g:
                if dup["key"] == keep["key"]:
                    continue
                self.add_aliases(keep["key"], [dup["key"], *dup["aliases"]])
                have = {(c["kind"], json.dumps(c["refs"], sort_keys=True), tuple(c["fields"])): c
                        for c in self.list_checks(item_key=keep["key"])}
                for ch in self.list_checks(item_key=dup["key"]):
                    twin = have.get((ch["kind"], json.dumps(ch["refs"], sort_keys=True), tuple(ch["fields"])))
                    if twin is None:
                        self._run("UPDATE follow_checks SET item_key = ? WHERE id = ?", (keep["key"], ch["id"]))
                    else:
                        self._run("UPDATE follow_readings SET check_id = ? WHERE check_id = ?", (twin["id"], ch["id"]))
                        self._run("DELETE FROM follow_checks WHERE id = ?", (ch["id"],))
                self._run("DELETE FROM follow_items WHERE key = ?", (dup["key"],))
                dropped += 1
        return dropped

    def update_item_state(self, key: str, state: str) -> bool:
        cur = self._run("UPDATE follow_items SET state = ?, updated_at = ? WHERE key = ?", (state, self.clock(), key))
        return cur.rowcount > 0

    def update_item(self, key: str, **fields: Any) -> bool:
        if not fields:
            return False
        sets = []
        params = []
        for k, v in fields.items():
            sets.append(f"{k} = ?")
            if k in ("refs", "plan", "prep"):
                params.append(json.dumps(v))
            else:
                params.append(v)
        params.append(self.clock())
        params.append(key)
        cur = self._run(f"UPDATE follow_items SET {', '.join(sets)}, updated_at = ? WHERE key = ?", tuple(params))
        return cur.rowcount > 0

    def _item_dict(self, row: Any) -> dict[str, Any]:
        d = _to_dict(row, ITEM_COLS)
        d["refs"] = json.loads(d["refs"] or "{}") if isinstance(d.get("refs"), str) else (d.get("refs") or {})
        d["plan"] = json.loads(d["plan"] or "{}") if isinstance(d.get("plan"), str) else (d.get("plan") or {})
        d["prep"] = json.loads(d["prep"] or "[]") if isinstance(d.get("prep"), str) else (d.get("prep") or [])
        d["aliases"] = json.loads(d.get("aliases") or "[]") if isinstance(d.get("aliases"), str) else (d.get("aliases") or [])
        d["series"] = json.loads(d.get("series") or "[]") if isinstance(d.get("series"), str) else (d.get("series") or [])
        return d

    # ---- checks ----------------------------------------------------------------
    def save_check(self, item_key: str, kind: str, refs: dict[str, str], fields: list[str],
                   from_offset: str, until_offset: str, window_start: float, window_end: float,
                   every_minutes: int, next_at: float, state: str = "active") -> int:
        now = self.clock()
        cur = self._run(
            "INSERT INTO follow_checks(item_key, kind, refs, fields, from_offset, until_offset, window_start, window_end, "
            "every_minutes, next_at, state, created_at) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (item_key, kind, json.dumps(refs or {}), json.dumps(fields or []), from_offset, until_offset,
             window_start, window_end, every_minutes, next_at, state, now),
        )
        return int(cur.lastrowid or 0)

    def get_check(self, check_id: int) -> dict[str, Any] | None:
        row = self._one("SELECT * FROM follow_checks WHERE id = ?", (check_id,))
        return self._check_dict(row) if row else None

    def list_checks(self, item_key: str | None = None, state: str | None = None) -> list[dict[str, Any]]:
        sql = "SELECT * FROM follow_checks WHERE 1=1"
        params: list[Any] = []
        if item_key:
            sql += " AND item_key = ?"
            params.append(item_key)
        if state:
            sql += " AND state = ?"
            params.append(state)
        sql += " ORDER BY id"
        return [self._check_dict(r) for r in self._all(sql, tuple(params))]

    def due_checks(self, now: float) -> list[dict[str, Any]]:
        rows = self._all(
            "SELECT * FROM follow_checks WHERE state = 'active' AND window_start <= ? AND window_end >= ? AND next_at <= ? "
            "ORDER BY next_at",
            (now, now, now),
        )
        return [self._check_dict(r) for r in rows]

    def expired_checks(self, now: float) -> list[dict[str, Any]]:
        rows = self._all("SELECT * FROM follow_checks WHERE state = 'active' AND window_end < ?", (now,))
        return [self._check_dict(r) for r in rows]

    def update_check(self, check_id: int, **fields: Any) -> bool:
        if not fields:
            return False
        sets = []
        params = []
        for k, v in fields.items():
            sets.append(f"{k} = ?")
            if k in ("refs", "fields", "told"):
                params.append(json.dumps(v))
            else:
                params.append(v)
        params.append(check_id)
        cur = self._run(f"UPDATE follow_checks SET {', '.join(sets)} WHERE id = ?", tuple(params))
        return cur.rowcount > 0

    def delete_checks_for_item(self, item_key: str) -> None:
        self._run("DELETE FROM follow_checks WHERE item_key = ?", (item_key,))

    def _check_dict(self, row: Any) -> dict[str, Any]:
        d = _to_dict(row, CHECK_COLS)
        d["refs"] = json.loads(d["refs"] or "{}") if isinstance(d.get("refs"), str) else (d.get("refs") or {})
        d["fields"] = json.loads(d["fields"] or "[]") if isinstance(d.get("fields"), str) else (d.get("fields") or [])
        d["told"] = json.loads(d["told"] or "{}") if isinstance(d.get("told"), str) else (d.get("told") or {})
        return d

    def stop_item(self, key: str) -> bool:
        cur = self._run("UPDATE follow_items SET state = 'stopped', updated_at = ? WHERE key = ?", (self.clock(), key))
        if cur.rowcount > 0:
            self._run("UPDATE follow_checks SET state = 'stopped' WHERE item_key = ? AND state = 'active'", (key,))
            return True
        return False

    # ---- readings --------------------------------------------------------------
    def save_reading(self, check_id: int, at: float, ok: bool, fields: dict[str, Any], detail: str = "", page: str = "") -> int:
        """`page`: the status page the reading came from (a reading from another flight source has none): the trip card names a host only from it."""
        cur = self._run(
            "INSERT INTO follow_readings(check_id, at, ok, fields, detail, page) VALUES(?, ?, ?, ?, ?, ?)",
            (check_id, at, 1 if ok else 0, json.dumps(fields or {}), detail, page),
        )
        return int(cur.lastrowid or 0)

    def last_reading(self, check_id: int, ok_only: bool = True) -> dict[str, Any] | None:
        sql = "SELECT * FROM follow_readings WHERE check_id = ?"
        if ok_only:
            sql += " AND ok = 1"
        sql += " ORDER BY at DESC, id DESC LIMIT 1"
        row = self._one(sql, (check_id,))
        if not row:
            return None
        d = _to_dict(row, READING_COLS)
        d["fields"] = json.loads(d["fields"] or "{}") if isinstance(d.get("fields"), str) else (d.get("fields") or {})
        d["ok"] = bool(d["ok"])
        return d

    # ---- usage -----------------------------------------------------------------
    def count_usage(self, source: str, month: str) -> int:
        self._run(
            "INSERT INTO follow_usage(source, month, calls) VALUES(?, ?, 1) "
            "ON CONFLICT(source, month) DO UPDATE SET calls = calls + 1",
            (source, month),
        )
        return self.get_usage(source, month)

    def get_usage(self, source: str, month: str) -> int:
        row = self._one("SELECT calls FROM follow_usage WHERE source = ? AND month = ?", (source, month))
        if not row:
            return 0
        if isinstance(row, dict):
            return int(row.get("calls", 0))
        return int(row[0]) if isinstance(row, (tuple, list)) else int(row["calls"])

    def notified_allowance(self, source: str, month: str) -> bool:
        row = self._one("SELECT notified_allowance FROM follow_usage WHERE source = ? AND month = ?", (source, month))
        if not row:
            return False
        if isinstance(row, dict):
            return bool(row.get("notified_allowance", 0))
        return bool(row[0]) if isinstance(row, (tuple, list)) else bool(row["notified_allowance"])

    def set_notified_allowance(self, source: str, month: str, notified: bool = True) -> None:
        self._run(
            "INSERT INTO follow_usage(source, month, calls, notified_allowance) VALUES(?, ?, 0, ?) "
            "ON CONFLICT(source, month) DO UPDATE SET notified_allowance = excluded.notified_allowance",
            (source, month, 1 if notified else 0),
        )

    def credentials(self) -> list[dict[str, Any]]:
        if self._store is not None and hasattr(self._store, "credentials"):
            return self._store.credentials()
        has_table = bool(self._all("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'credentials'"))
        if has_table:
            rows = self._all("SELECT * FROM credentials ORDER BY created_at")
            out = []
            for r in rows:
                col_keys = r.keys() if hasattr(r, "keys") else ()
                keyring = bool(r["keyring"]) if "keyring" in col_keys else False
                has_sec = bool(r["secret"]) or keyring
                raw_hosts = r["hosts"] if "hosts" in col_keys else "[]"
                try:
                    hosts = json.loads(raw_hosts) if isinstance(raw_hosts, str) else list(raw_hosts or [])
                except Exception:
                    hosts = []
                out.append({
                    "name": r["name"] if "name" in col_keys else "",
                    "label": r["label"] if "label" in col_keys else "",
                    "kind": r["kind"] if "kind" in col_keys else "",
                    "hosts": hosts,
                    "has_secret": has_sec,
                })
            return out
        return []


class _DummyLock:
    def __enter__(self) -> None:
        pass

    def __exit__(self, *args: Any) -> None:
        pass
