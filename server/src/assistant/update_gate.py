"""Before an update restarts a copy, what runs there is shown and the operator is asked (owner 2026-11-24).

The running server of each copy lists its work (update_work.py, GET /api/server-update/work). When something would be cut or starts
before the restart, it is printed with the reason. When a copy's list cannot be read, that is printed on its own line, and the
update asks the same way. In a terminal the update asks "Update anyway? [y/N]:"; an interrupt (Ctrl-C) or a closed input at that
question is a "no", and `--yes` goes on without asking. Without a terminal the list is printed and the update goes on (owner
decision O2 = c). A copy whose server is not running, and a site-only copy (it runs no assistant), have nothing to ask about.

The check runs twice: before anything is tagged, backed up or built (`first`, with the window of O1 = a: how long an update took
until its restart in past deploys), and right before the restart (`again`), for work that started during the build.
The measure kept in TOOK_FILE is the time from after the first check to just before the second one (preflight, rollback point,
backup and build): the questions and the looks at the work are not in it, and only an update that ran through to its healthy
restart saves one (updates.py).
"""
from __future__ import annotations

import json
import math
import os
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .cli import read_env
from .instances import Instance
from .updates import KEEP_PEAKS, _when

TOOK_FILE = "update-took.json"   # in instances/: seconds from an update's start to its restart, newest KEEP_PEAKS per kind
RESTART_NOTE = ("The restart cuts this work: background jobs and automatic runs go on by themselves afterwards, a chat reply gets a "
                "Continue button, and an open approval card is cancelled and asked again.")
KIND_WORDS = {"chat": "chat reply", "schedule": "automatic run", "background": "background task", "job": "background job",
              "approval": "approval card", "payment": "payment"}


class UpdateTimes:
    """instances/update-took.json: {"build" | "cli" | "no-build" | "release": [seconds, ...]}, newest KEEP_PEAKS (updates.py) each.
    expected(kind) is the longest of them (0.0 when none). Written 0600 through a temporary file; a file that cannot be read or
    written counts as empty and never stops an update."""

    def __init__(self, folder: Path):
        self.folder = folder

    def _data(self) -> dict[str, Any]:
        try:
            data = json.loads((self.folder / TOOK_FILE).read_text())
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    def expected(self, kind: str) -> float:
        vals = self._data().get(kind)
        good = [float(v) for v in vals if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) and v > 0] \
            if isinstance(vals, list) else []
        return max(good) if good else 0.0

    def save(self, kind: str, seconds: float) -> None:
        if not (isinstance(seconds, (int, float)) and math.isfinite(seconds) and seconds > 0):
            return
        data = self._data()
        data[kind] = [*(data.get(kind) if isinstance(data.get(kind), list) else []), round(float(seconds), 1)][-KEEP_PEAKS:]
        try:
            fd, tmp = tempfile.mkstemp(dir=self.folder, prefix=".took-")
            with os.fdopen(fd, "w") as f:
                json.dump(data, f)
            os.chmod(tmp, 0o600)
            os.replace(tmp, self.folder / TOOK_FILE)
        except OSError:
            pass


class WorkGate:
    def __init__(self, u: Any, *, yes: bool, ask: Callable[[str], str] | None, times: UpdateTimes | None = None, what: str = "update"):
        self.u, self.yes, self.ask, self.times = u, yes, ask, times
        self.what = what                          # the word in the texts: "update" (default) or "download" (a CLI's first restart)
        self.seen: dict[str, set[str]] = {}       # copy name -> refs already shown (and answered)

    def read(self, inst: Instance, within: float) -> tuple[list[dict[str, Any]], str | None]:
        """(items, problem): problem is the reason the list could not be read, else None. Nothing to read: [] and None.
        Never prints or returns the token."""
        if getattr(inst, "site_only", False) or "server" not in self.u.running(inst):
            return [], None
        token = read_env(inst.env, "ASSISTANT_TOKEN")
        code, body = self.u.http(f"{inst.local_url}/api/server-update/work?within={int(within)}", {"Authorization": f"Bearer {token}"})
        if code == 200 and isinstance(body, dict) and isinstance(body.get("items"), list):
            return [i for i in body["items"] if isinstance(i, dict)], None
        return [], self.reason(code)

    @staticmethod
    def reason(code: Any) -> str:
        if code == 404:
            return ("the running server is older than this command and has no list of its work (the first update to this version "
                    "meets this), so running work cannot be shown; GET /api/workers and GET /api/schedules on that copy show it")
        if not code:
            return "its server did not answer"
        return f"HTTP {code}"

    def first(self, insts: list[Instance], kind: str) -> bool:
        """Before anything is tagged, backed up or built. True = go on."""
        within = self.times.expected(kind) if self.times is not None else 0.0     # O1 = a: the measured time until the restart
        return self._decide(insts, within, again=False)

    def ask_once(self, insts: list[Instance], within: float) -> bool:
        """One question before a restart the caller starts itself (the terminal download): True = go on."""
        return self._decide(insts, within, again=False)

    def again(self, insts: list[Instance]) -> bool:
        """Right before the restart: only work not shown before is asked about (anything that started during the build)."""
        return self._decide(insts, 0.0, again=True)

    def _decide(self, insts: list[Instance], within: float, again: bool) -> bool:
        shown: list[tuple[Instance, list[str], list[str]]] = []
        for inst in insts:
            items, problem = self.read(inst, within)
            seen = self.seen.setdefault(inst.name, set())
            lines: list[str] = []
            for item in items:
                ref = str(item.get("ref", ""))
                if again and ref in seen:
                    continue
                seen.add(ref)
                lines.append(self.line(item, self.names_shown(inst)))
            problems: list[str] = []
            if problem is not None and (not again or f"problem:{inst.name}" not in seen):
                seen.add(f"problem:{inst.name}")
                problems.append(f"Could not read what runs on {self.u._who(inst)}: {problem}.")
            if lines or problems:
                shown.append((inst, lines, problems))
        if not shown:
            return True                            # nothing to show: the output stays exactly as before
        for inst, lines, problems in shown:
            if lines:
                who = self.u._who(inst)
                who = who[:1].upper() + who[1:]
                head = (f"Since the {self.what} began, work started on {who}:" if again
                        else f"{who} has work that the {self.what}'s restart would cut:")
                self.u.out(head)
                for line in lines:
                    self.u.out(line)
            for line in problems:
                self.u.out(line)
        if any(lines for _, lines, _ in shown):
            self.u.out(RESTART_NOTE)
        if self.yes:
            self.u.out("Going on (--yes).")
            return True
        if self.ask is None:
            self.u.out(f"No terminal to ask on, so the {self.what} goes on.")
            return True
        try:
            answer = self.ask(f"{self.what.capitalize()} anyway? [y/N]: ")
        except (EOFError, KeyboardInterrupt):      # an interrupt or a closed input at the question is a "no" (review fix 1)
            self.u.out("")
            answer = ""
        if answer.strip().lower() in ("y", "yes"):
            return True
        if not again:
            self.u.out(f"Nothing was changed. Run the {self.what} again when the work is done, or add --yes to {self.what} anyway.")
        return False

    def names_shown(self, inst: Instance) -> bool:
        # Owner decision O5 = a: job and schedule names on another person's copy are their own words; only kind, state and time show.
        return inst.is_main

    @staticmethod
    def line(item: dict[str, Any], names: bool) -> str:
        kind = str(item.get("kind", ""))
        word = KIND_WORDS.get(kind, kind)
        name = str(item.get("name") or "")
        named = f' "{name}"' if names and name else ""
        state, at = item.get("state"), _when(item.get("at"))
        if state == "running":
            return f"  - {word}{named}: running since {at}"
        if state == "waiting_owner":
            of = f' (for "{item["of"]}")' if names and item.get("of") else ""
            tail = " - the restart cancels it" if kind == "approval" else ""
            return f"  - {word}{named}: waiting for your answer since {at}{of}{tail}"
        return f"  - {word}{named}: starts {at}, before the restart"
