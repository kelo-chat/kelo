"""What an unattended run says and asks, for the owner to tell what it checks and why (approval cards in turn_engine.approve).
This is for runs the owner started (a schedule, a background task, a job). A run Kelo starts on its own (turn_engine.SELF_STARTED: a
correction check, a situation look, a checklist pass, an order check, the reply that tells a correction) never asks, announces or notifies:
a step that would need an OK is skipped and the owner hears only its result.

  * RunAsks       per run: the sites (rule kind, host) the owner allowed in this run are not asked again in it (a step whose kind can
                  never be remembered, a payment or a send, is never kept); and the run's one announcement, a chat line in the owner's
                  language before its first card: "Because <reason>, I am going to check <what>.". The reason is only the run's own
                  recorded reason, never its title; a background job's runs share one key, so the line is said once per job (said_key).
  * purpose_lines  the card's first line: "Why: <the run's own reason>" (its record, never page text).
  * purpose_body   the push text: "<title> · <what> · Why: <reason>".
"""

from __future__ import annotations

from typing import Any

from .activity import KEEP_TASKS, host_of
from .i18n import t
from .tools.sites import same_site as one_site


def same_site(a: str, b: str) -> bool:
    """One site by the Public Suffix List (the registrable domain): m.x.com is x.com, but evil.github.io is not github.io."""
    return one_site(host_of(a), host_of(b))


class RunAsks:
    def __init__(self) -> None:
        self._allowed: set[tuple[str, str]] = set()
        self.announced = False

    def allowed_before(self, kind: str, host: str) -> bool:
        """The owner allowed this kind of step on this site (the host or a parent or subdomain of it: m.x.com is x.com) earlier in this run."""
        return bool(kind and host) and any(k == kind and same_site(h, host) for k, h in self._allowed)

    def allow(self, kind: str, host: str) -> None:
        if kind and host:
            self._allowed.add((kind, host))

    def announce(self, reason: str, what: str) -> str:
        """The run's one line before its first card ("" when it was said already, or there is no reason to give)."""
        if self.announced or not reason.strip():
            return ""
        self.announced = True
        return t("Because {reason}, I am going to check {what}.", reason=reason, what=what or "")


class TreeAllows:
    """The sites the owner allowed reading, per job tree (the task a chat reply or job started with, every job it delegated, each stretch of
    a job, a job resumed after needs_input or a restart: activity.root_task). One host is asked once in the tree. Only for a card whose
    sole reason was the outside-text rule's line about reading that host (permissions.Verdict.site_read): a card about content (a
    privacy-guard or data-trail reason, a judged-hostile run) is never kept per host."""

    SCHEMA = """CREATE TABLE IF NOT EXISTS tree_allows (
        root_task INTEGER NOT NULL, kind TEXT NOT NULL, host TEXT NOT NULL, approval_id TEXT NOT NULL DEFAULT '', created_at REAL NOT NULL,
        PRIMARY KEY(root_task, kind, host))"""

    def __init__(self, store: Any, clock: Any = None) -> None:
        import time
        self.store, self._clock = store, clock or time.time
        with store._lock:
            store._db.execute(self.SCHEMA)
            store._db.commit()

    def allowed(self, root: int, kind: str, host: str) -> bool:
        if not root or not kind or not host:
            return False
        return any(same_site(r["host"], host) for r in self.store._all("SELECT host FROM tree_allows WHERE root_task = ? AND kind = ?", (root, kind)))

    def allow(self, root: int, kind: str, host: str, approval_id: str = "") -> None:
        if not root or not kind or not host:
            return
        self.store._run("INSERT OR IGNORE INTO tree_allows(root_task, kind, host, approval_id, created_at) VALUES(?,?,?,?,?)",
                        (root, kind, host, approval_id, self._clock()))
        self.store._run("DELETE FROM tree_allows WHERE root_task <= ? - ?", (root, KEEP_TASKS))   # pruned with the task log


def said_key(worker_id: str, task_id: int) -> str:
    """The key the run's one line is stored under: every run of one background job shares it (a resume after a restart is a new run
    of the same job), so the line is said once per job; any other run says it once per task."""
    return f"run-said:job:{worker_id}" if worker_id else f"run-said:task:{task_id}"


def purpose_lines(why: str, lines: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The card's detail lines with the run's reason first (every line: approval_lines.py)."""
    if not why:
        return lines
    return [{"label": t("Why"), "value": why}, *lines]


def purpose_body(why: str, title: str, what: str) -> str:
    """The push text of an unattended approval: the run's title, what is asked, and why."""
    if not why:
        return what
    return f"{title} · {what} · {t('Why')}: {why}"
