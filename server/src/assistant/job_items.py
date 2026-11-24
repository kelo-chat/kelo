"""The list of a background job: which items it has finished, skipped or left for later, kept by the server (bulk-job-through).

A job that works through a list (every item of a site's list, every order in a request) keeps its own record here, not in its memory:
the record survives stretches, restarts and resumes, so a finished item is never redone or counted away, and the next stretch, resume or
pick-up starts from the last confirmed state (the record line in its note). The owner's report counts from this record, never from the
job's summary. An item recorded done stays done; a skipped or later item may still change its state.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

from .done_once import Record, page_key, phrase_of, shown_target
from .i18n import N_, t

STATES = ("done", "skipped", "later")
# the record line's part for steps that went through after the job's newest record (a stretch can end right after a step and before
# job_progress): English, general
UNRECORDED_NOTE = ("Steps of this job that went through after its last job_progress record: {steps}. Before you go on, check on the site "
                   "which item each one was for and record that item with job_progress: an item that this job's own step finished is "
                   "done, not skipped as already done before. A step that was not for an item of the list needs no record.")
# the owner's report of a job that ended (its details on the job page, in the owner's language): how many of its steps went through after
# its list's last record, so they are not in the counts
UNRECORDED_LINE = N_("Steps that went through after the list's last record and are not in its counts: {n}")

SCHEMA = """
CREATE TABLE IF NOT EXISTS job_items (
    worker_id TEXT NOT NULL, key TEXT NOT NULL, name TEXT NOT NULL, state TEXT NOT NULL,
    note TEXT NOT NULL DEFAULT '', link TEXT NOT NULL DEFAULT '', action_id INTEGER, at REAL NOT NULL,
    PRIMARY KEY (worker_id, key));
"""


def step_words(rec: Record) -> str:
    """One recorded step in short, for a model's note: what it did, on what, at what local time."""
    return f"{phrase_of(rec.tool, rec.kind)} on {shown_target(rec.targets)} at {time.strftime('%H:%M', time.localtime(float(rec.ts)))}"


def _squash(text: str) -> str:
    return " ".join(str(text or "").split())


def item_key(name: str, link: str = "") -> str:
    """The key of one item: its address (host and the page's own query keys, without tracking) when it has one, else its name with the
    spaces squashed and the case folded. The same item named the same way gets the same key."""
    link = str(link or "").strip()
    if link:
        return (urlsplit(link).hostname or "").lower() + page_key(link)
    return _squash(name).casefold()


@dataclass(frozen=True)
class Tally:
    done: int
    skipped: int
    later: int
    total: int

    @property
    def finished(self) -> int:
        return self.done + self.skipped

    @property
    def not_reached(self) -> int:
        return max(0, self.total - self.done - self.skipped - self.later)

    @property
    def left(self) -> int:
        return self.later + self.not_reached

    @property
    def open(self) -> bool:
        return self.left > 0


class JobItems:
    """The items of every job, in the workers database (table job_items)."""

    def __init__(self, store: Any, clock: Callable[[], float] = time.time, total: Callable[[str], int] = lambda _wid: 0):
        self.store, self._clock, self._total = store, clock, total
        with store._lock:
            store._db.executescript(SCHEMA)
            store._db.commit()

    # ------------------------------------------------------------------ storage
    def _row(self, wid: str, key: str) -> dict[str, Any] | None:
        rows = self.store._all("SELECT * FROM job_items WHERE worker_id = ? AND key = ?", (wid, key))
        return rows[0] if rows else None

    def rows(self, wid: str) -> list[dict[str, Any]]:
        return [dict(r) for r in self.store._all("SELECT * FROM job_items WHERE worker_id = ? ORDER BY at, key", (wid,))]

    def kept(self, wid: str) -> bool:
        """The job keeps a list: it told the total, or it has recorded items."""
        if self._total(wid) > 0:
            return True
        return bool(self.store._all("SELECT 1 AS n FROM job_items WHERE worker_id = ? LIMIT 1", (wid,)))

    def tally(self, wid: str, total: int) -> Tally:
        counts = {s: 0 for s in STATES}
        for r in self.store._all("SELECT state, COUNT(*) AS n FROM job_items WHERE worker_id = ? GROUP BY state", (wid,)):
            counts[r["state"]] = int(r["n"])
        return Tally(counts["done"], counts["skipped"], counts["later"], max(0, int(total or 0)))

    def forget(self, wids: set[str]) -> None:
        for wid in wids:
            self.store._run("DELETE FROM job_items WHERE worker_id = ?", (wid,))

    # ------------------------------------------------------------------ recording
    def record(self, wid: str, items: list[dict[str, Any]], evidence: Callable[[], int | None]) -> list[str]:
        """Record what the job says about its items (one line back per item). A key recorded done never changes; a skipped or later item
        moves to any state. `evidence()` is the newest step of this job that went through, kept with a new done item."""
        out: list[str] = []
        for it in items:
            name = _squash(it.get("name"))
            state = str(it.get("state") or "").strip()
            if not name:
                out.append("Not recorded: an item needs a name.")
                continue
            if state not in STATES:
                out.append(f'"{name}": not recorded, state must be done, skipped or later.')
                continue
            link = str(it.get("link") or "").strip()
            key = item_key(name, link)
            old = self._row(wid, key)
            if old is not None and old["state"] == "done":
                out.append(f'"{name}": stays done (recorded {self._hhmm(old["at"])})')
                continue
            action_id = evidence() if state == "done" else None
            note = _squash(it.get("note"))
            self.store._run("INSERT OR REPLACE INTO job_items(worker_id, key, name, state, note, link, action_id, at) VALUES(?,?,?,?,?,?,?,?)",
                            (wid, key, name, state, note, link, action_id, self._clock()))
            out.append(f'"{name}": recorded {state}')
        return out

    def _hhmm(self, at: float) -> str:
        return time.strftime("%H:%M", time.localtime(float(at)))

    def unrecorded(self, wid: str) -> list[Record]:
        """The job's steps that went through (done_once's ledger `actions`, state done, its runs found by tasks.worker_id) after its
        newest record (job_items.at; all of them while it has none), oldest first. [] when the ledger is not there."""
        try:
            rows = self.store._all("SELECT a.* FROM actions a JOIN tasks k ON k.id = a.task_id WHERE k.worker_id = ? AND a.state = 'done' "
                                   "AND a.ts > COALESCE((SELECT MAX(at) FROM job_items WHERE worker_id = ?), 0) ORDER BY a.id", (wid, wid))
        except Exception:  # noqa: BLE001 - the record line goes on without them
            return []
        return [Record.of(r) for r in rows]

    # ------------------------------------------------------------------ what the job and the owner read
    def record_line(self, wid: str, total: int) -> str:
        """For the job's own next note (a stretch, a resume, a pick-up): the record in short, every skip and every item left for later
        with its reason, the newest finished item, and the job's steps that went through after its newest record (UNRECORDED_NOTE)."""
        t = self.tally(wid, total)
        rows = self.rows(wid)
        if total:
            head = f"Server record of this job's list: {t.finished:,} of {t.total:,} finished ({t.done} done, {t.skipped} skipped), {t.left:,} left."
        else:
            head = f"Server record of this job's list: {t.finished:,} finished ({t.done} done, {t.skipped} skipped), {t.later} left for later."
        parts = [head]
        skipped = [r for r in rows if r["state"] == "skipped"]
        later = [r for r in rows if r["state"] == "later"]
        if skipped:
            parts.append("Skipped: " + "; ".join(_quoted(r) for r in skipped) + ".")
        if later:
            parts.append("Left for later: " + "; ".join(_quoted(r) for r in later) + ".")
        done = [r for r in rows if r["state"] == "done"]
        if done:
            parts.append(f'Last finished: "{done[-1]["name"]}".')
        steps = self.unrecorded(wid)
        if steps:
            parts.append(UNRECORDED_NOTE.format(steps="; ".join(self._step(r) for r in steps)))
        return " ".join(parts)

    def _step(self, rec: Record) -> str:
        return step_words(rec)

    def report_lines(self, wid: str, total: int) -> list[str]:
        """For the owner's report (the handoff): every name, no cut, with the counts the server recorded, and how many of the job's
        steps went through after its newest record (unrecorded) and so are not in those counts."""
        t = self.tally(wid, total)
        rows = self.rows(wid)
        done = [r for r in rows if r["state"] == "done"]
        with_step = sum(1 for r in done if r.get("action_id") is not None)
        total_text = f"{t.total:,}" if t.total else "?"
        not_reached = f", {t.not_reached:,} not reached" if t.total else ""
        lines = [f"Items (server record; use these numbers and names, never counts from the summary): {total_text} in the list, "
                 f"{t.done:,} done ({with_step:,} of them with a step that went through), {t.skipped:,} skipped, {t.later:,} left for later"
                 f"{not_reached}."]
        if steps := len(self.unrecorded(wid)):
            lines.append(f"Steps of this job that went through after its last list record and are not in these counts (server ledger): "
                         f"{steps:,}. Which items they were for is not recorded: give the owner this number with the counts, and never "
                         "add these steps to done or skipped.")
        if done:
            lines.append("Done: " + "; ".join(f'"{r["name"]}"' for r in done) + ".")
        skipped = [r for r in rows if r["state"] == "skipped"]
        if skipped:
            lines.append("Skipped: " + "; ".join(_quoted(r) for r in skipped) + ".")
        later = [r for r in rows if r["state"] == "later"]
        if later:
            lines.append("Left for later: " + "; ".join(_quoted(r) for r in later) + ".")
        return lines

    def report_note(self, wid: str) -> str:
        """For the owner's report on the job page (the end of its details), in the owner's language: how many of the job's steps went
        through after its newest record (unrecorded). "" when there is none or the job keeps no list (no counts to set right)."""
        if not self.kept(wid):
            return ""
        steps = len(self.unrecorded(wid))
        return t(UNRECORDED_LINE, n=steps) if steps else ""


def _quoted(row: dict[str, Any]) -> str:
    return f'"{row["name"]}"' + (f" ({row['note']})" if row.get("note") else "")
