"""A mark of each calendar event Kelo itself added, changed or deleted: its id and its version (the Google etag Google answered, or the
phone's fingerprint of what Kelo wrote), never its content. One row per event (the latest write wins). A later change by someone else
shows as a different version, so `by_kelo` is False for it. Nothing decides on the mark yet; it is kept for 60 days after the event
(disk_limits.py, docs/disk-growth.md), and a phone's marks go when its calendar sharing is turned off.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import Any

from .store import Store

SCHEMA = """
CREATE TABLE IF NOT EXISTS calendar_marks (
    connector TEXT NOT NULL,            -- 'google' | 'phone'
    account TEXT NOT NULL,              -- google: the account's address, lower-case; phone: the snapshot owner (phone_calendar.owner)
    event_id TEXT NOT NULL,             -- google: the event id; phone: the phone's event id, or 'add:<version>' until a snapshot names it
    version TEXT NOT NULL,              -- google: the etag Google answered; phone: fingerprint() of what Kelo wrote; '' for a delete
    op TEXT NOT NULL,                   -- 'add' | 'change' | 'delete'
    written_at REAL NOT NULL,
    ends_at REAL NOT NULL DEFAULT 0,    -- the event's end (unix) as Kelo wrote it; 0 when not known
    PRIMARY KEY (connector, account, event_id));
"""


class CalendarMarks:
    def __init__(self, store: Store, clock: Callable[[], float] = time.time):
        self.store, self.clock = store, clock
        with store._lock:
            store._db.executescript(SCHEMA)
            store._db.commit()

    def wrote(self, connector: str, account: str, event_id: str, version: str, op: str, ends_at: float = 0.0) -> None:
        self.store._run("INSERT INTO calendar_marks(connector, account, event_id, version, op, written_at, ends_at) VALUES(?,?,?,?,?,?,?) "
                        "ON CONFLICT(connector, account, event_id) DO UPDATE SET version = excluded.version, op = excluded.op, "
                        "written_at = excluded.written_at, ends_at = excluded.ends_at",
                        (connector, account, str(event_id), str(version), op, self.clock(), float(ends_at or 0.0)))

    def get(self, connector: str, account: str, event_id: str) -> dict[str, Any] | None:
        rows = self.store._all("SELECT * FROM calendar_marks WHERE connector = ? AND account = ? AND event_id = ?",
                               (connector, account, str(event_id)))
        return rows[0] if rows else None

    def put_back(self, connector: str, account: str, event_id: str, previous: dict[str, Any] | None) -> None:
        """Restore the row that was there before a write that then failed, or remove the row when there was none."""
        if previous is None:
            self.store._run("DELETE FROM calendar_marks WHERE connector = ? AND account = ? AND event_id = ?",
                            (connector, account, str(event_id)))
            return
        self.store._run("INSERT INTO calendar_marks(connector, account, event_id, version, op, written_at, ends_at) VALUES(?,?,?,?,?,?,?) "
                        "ON CONFLICT(connector, account, event_id) DO UPDATE SET version = excluded.version, op = excluded.op, "
                        "written_at = excluded.written_at, ends_at = excluded.ends_at",
                        (connector, account, str(event_id), previous["version"], previous["op"], previous["written_at"],
                         previous["ends_at"]))

    def by_kelo(self, connector: str, account: str, event_id: str, version: str) -> bool:
        """True only when Kelo's row exists, its version is not empty and equals `version`. No row: Kelo never wrote it."""
        row = self.get(connector, account, event_id)
        return bool(row and row["version"] and row["version"] == str(version))

    def bind_phone(self, owner: str, events: list[dict[str, Any]]) -> int:
        """Give each unbound phone add (event_id 'add:<fingerprint>') the id of the first snapshot event with that fingerprint whose id
        no other mark of this phone already uses. Returns how many rows were bound."""
        from .phone_calendar import fingerprint   # a lazy import: phone_calendar imports this module
        pending = self.store._all("SELECT event_id, version FROM calendar_marks WHERE connector = 'phone' AND account = ? "
                                  "AND event_id LIKE 'add:%' ORDER BY written_at", (owner,))
        taken = {r["event_id"] for r in self.store._all("SELECT event_id FROM calendar_marks WHERE connector = 'phone' AND account = ? "
                                                        "AND event_id NOT LIKE 'add:%'", (owner,))}
        bound = 0
        for row in pending:
            match = next((e for e in events if e.get("id") is not None and str(e["id"]) not in taken
                          and fingerprint(e) == row["version"]), None)
            if match is None:
                continue
            new_id = str(match["id"])
            self.store._run("UPDATE calendar_marks SET event_id = ? WHERE connector = 'phone' AND account = ? AND event_id = ?",
                            (new_id, owner, row["event_id"]))
            taken.add(new_id)
            bound += 1
        return bound

    def drop(self, connector: str, account: str) -> int:
        return self.store._run("DELETE FROM calendar_marks WHERE connector = ? AND account = ?", (connector, account)).rowcount
