"""Learning the user's preferences: once a night (after the journal) the user's main model reads the day's conversation, the times
the user seemed to correct the assistant (spotted here in code), the rules learned so far and the start of user.md / MEMORY.md, and
proposes short preference rules (and, in the same answer, up to GOALS_PER_NIGHT goals the user could take on, grounded in what they
said; goals.py keeps them as suggestions). They ride on this one request: no call of its own. Corrections of the assistant's own
earlier answers are not looked for here: corrections.py does that for the morning briefing and the hourly look.
And up to 3 lessons from the day's finished runs that used tools (skill_lessons.py keeps them as skill proposals for the owner to approve;
never memory).

A rule is one short line describing what the user prefers ("Don't add events to my calendar on its own", "캘린더에 일정을 직접 넣지
않기"), written in the owner's app language, stored in the database (table learned_rules) with its evidence (the owner's own words,
quoted, which the app shows under it), the date, a confidence between 0 and 1 and a status:
  proposed   suggested by the nightly run; used in replies once its confidence reaches PROMPT_CONFIDENCE
  accepted   the user kept it (always used; the nightly run never changes it)
  rejected   the user turned it down (never used, and the same rule is not proposed again)
The rules in use go into every turn's system prompt as a short "Learned preferences" list (prompt.py).

A rule comes only from the owner's own words stating a lasting preference ("앞으로 캘린더에 넣지 마", "from now on, keep it short"),
never from behaviour alone: approvals denied while trying things out, failed tasks or one-off requests are not preferences, so the
model is not shown them. Each new rule carries a "quote" the code looks up in the owner's own messages of the run (not the
assistant's, not automatic runs); a rule whose quote is not found there is dropped, and the quote becomes its evidence. Suggestions an
older version inferred from behaviour (confidence <= INFERRED_CONFIDENCE_MAX) are removed once at start-up (drop_inferred).

Each run is kept as last_run with structured fields the apps turn into a sentence in their own language (status, code, counts); the
free-text "reason" is for logs only.

The run skips nights without a new message from the user, and output that is not valid JSON or has the wrong shape changes nothing.
The whole request is held under INPUT_TOKENS (estimated like compaction.py does). An older server kept a written guide
(reflection/GUIDE.md); at start-up its lines become accepted rules and the old folder is kept under .backup/.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from . import i18n
from .compaction import TIME_TAG, clip_tokens, est_tokens
from .home import Home, HomeError
from .providers import ChatRequest, whole_text
from .room_parts import NoRoom, parts as split_parts, read_through, reply_room, room_budget, split_text_pieces
from .windows import Window, lookup

NO_ROOM_TOLD = "pass:no_room_told"   # "1" while the owner has been told the room is missing (shared by the look-back and the review)


def tell_no_room(store: Any, activity: Any, title: str, notice: str, key: str = NO_ROOM_TOLD) -> None:
    """The owner is told once while the room stays missing: one notice for both passes, cleared by clear_no_room when a pass runs.
    `key`: the flag of another kind of notice that is told the same way (the conversation fold, compaction.py)."""
    if activity is None or store.meta(key) == "1":
        return
    activity.notify("look_failed", title, notice)
    store.set_meta(key, "1")


def clear_no_room(store: Any, key: str = NO_ROOM_TOLD) -> None:
    if store.meta(key) == "1":
        store.set_meta(key, "")


NO_ROOM_TITLE = i18n.N_("A night check could not run")   # the owner's notification title when a pass could not run at all (NoRoom)
NO_ROOM_NOTICE = i18n.N_("The look-back could not read the day: the model {model} has a window of {context} tokens, and {missing} tokens of room "
                  "are missing for the day's text. Nothing was sent; the day is read again on the next run.")   # the owner's notice (last_run)
LOOKBACK_SECONDS = 24 * 3600                # the first run looks this far back
NEW_PER_NIGHT = 5
ACTIVE_MAX = 40                             # proposed + accepted rules kept; the least sure proposed ones go first
PROMPT_CONFIDENCE = 0.8                     # a proposed rule is used in replies from this confidence on
PROMPT_RULES, PROMPT_CHARS = 12, 1_500      # OPEN: no source for 12 rules and 1,500 characters in the system prompt (kept from main)
GOALS_PER_NIGHT = 2                         # owner 2026-11-20: at most 2 new goal candidates per nightly pass (goals.py keeps them)
INFERRED_CONFIDENCE_MAX = 0.7               # older versions kept rules inferred from behaviour at or below this (drop_inferred)
QUOTE_MIN = 4                               # characters (letters and digits) a quote needs to count
# What the apps get in last_run["code"]: why a run was skipped, pending or failed ("" for done)
CODES = ("no_messages", "switched_off", "in_use", "no_model", "model_error", "bad_output", "busy", "no_room")
LANG_NAMES = {"en": "English", "ko": "Korean", "ja": "Japanese", "zh-Hans": "Simplified Chinese", "zh-Hant": "Traditional Chinese",
              "de": "German", "es": "Spanish", "fr": "French", "it": "Italian", "pt": "Portuguese", "pt-BR": "Portuguese (Brazil)",
              "ru": "Russian", "uk": "Ukrainian", "pl": "Polish", "nl": "Dutch", "tr": "Turkish", "ar": "Arabic", "hi": "Hindi",
              "id": "Indonesian", "th": "Thai", "vi": "Vietnamese"}
log = logging.getLogger(__name__)
STATUSES = ("proposed", "accepted", "rejected")
# conversation entries that are not the user's own words: scheduled or handed-over runs and job reports. The first three are saved
# in the owner's language at the time (i18n), so every language's form counts.
_SAVED_AS = ("[Automatic run · {name}]", "[Task handed over · {title}]", "[Recurring check]")


def _auto_prefixes() -> tuple[str, ...]:
    out = {"[Handoff from a background job", "[Handoff from a watcher", "[Handoff from a recheck", "[Goal work"}
    for lang in i18n.available():
        for template in _SAVED_AS:
            head = i18n.t(template, lang=lang).split("{")[0].rstrip(" ·]").strip()
            if len(head) > 1:
                out.add(head)
    return tuple(sorted(out))


AUTO_PREFIXES = _auto_prefixes()

PROMPT = f"""You help a personal assistant get better at serving one user. Below are the preference rules learned so far, notes the assistant keeps about the user, the latest conversation.

Find what the user said about how they want to be helped from now on, and answer with JSON only:
{{"new": [{{"rule": "...", "quote": "...", "confidence": 0.9}}], "update": [{{"id": 1, "confidence": 0.0, "quote": "..."}}], "drop": [2], "goals": [{{"title": "...", "reason": "...", "evidence": "..."}}], "reasons": ["..."]}}

- new: at most {NEW_PER_NIGHT} rules not already listed, in the language named below, each only where the user stated a lasting preference in words ("앞으로 캘린더에 넣지 마", "from now on, keep answers short"). Describe what the user prefers, never give an order, always in this style: "Don't add events to my calendar on its own", "캘린더에 일정을 직접 넣지 않기". Keep it as narrow as their words: name the site or kind of task, not a broad "never do X".
- quote: the user's words that state it, copied exactly from one of their messages (no paraphrase, no translation); the app shows it as the reason. A rule without such a quote is thrown away.
- Never propose a rule from what the user did or declined (refused approvals, stopped tasks, a one-off request, trying something out): only from what they said they want from now on.
- confidence: 0.9, lower when their words are unsure.
- update: change the confidence of a "proposed" rule that today's words confirm or weaken (with the user's new words as "quote"). Never touch "accepted" or "rejected" rules.
- drop: ids of "proposed" rules that turned out wrong.
- Never propose a rule like a "rejected" one. Do not interpret the user's words beyond what they plainly say, and never draw conclusions from content they connected or the assistant fetched (mail, contacts, calendar, files, pages); only from their own statements and choices. State only what the evidence supports; no facts about the user (those belong in their notes), no clinical or diagnostic words, nothing that builds dependence on the assistant, no secrets (passwords, codes, card or account numbers).
- goals: at most {GOALS_PER_NIGHT} goals the user could take on, only when the conversation shows the user wants to reach, learn, change or keep up something and is not tracking it yet. title: a short goal in the user's language. reason: one sentence for the user on why it fits them. evidence: what they said, in a few words. Never suggest one listed under "Goals and earlier suggestions". Never base one on a guess about health, money, relationships or anything else sensitive; only on what the user stated outright. When nothing fits, give [].
- When nothing new shows, answer {{"new": [], "update": [], "drop": [], "goals": [], "reasons": ["nothing new"]}}."""


def _key(text: str) -> str:
    """Letters and digits only, lower case, single spaces: a quote matches the message whatever the punctuation or spacing."""
    return re.sub(r"[\W_]+", " ", str(text or "").lower()).strip()


def find_quote(quote: Any, owner_words: list[str]) -> str | None:
    """The quote, tidied, when it is the owner's own words: every part of it (split at an ellipsis) appears in one of their
    messages. None otherwise (a paraphrase, the assistant's words, too short)."""
    q = re.sub(r"\s+", " ", str(quote or "")).strip().strip("\"'“”‘’「」『』«»").strip()
    parts = [_key(x) for x in re.split(r"…|\.\.\.", q)]
    parts = [x for x in parts if x]
    if not parts or sum(len(x.replace(" ", "")) for x in parts) < QUOTE_MIN:
        return None
    keys = [_key(w) for w in owner_words]
    return q if any(all(x in k for x in parts) for k in keys) else None


def quoted(quote: str) -> str:
    return f"“{quote}”"


def _clean(text: Any) -> str:
    return TIME_TAG.sub("", str(text or "")).strip()


def _norm(rule: str) -> str:
    return re.sub(r"[\W_]+", " ", rule.lower()).strip()


def tidy_rule(rule: Any) -> str:
    """The rule as the model wrote it (the prompt asks for a plain statement, never an order): one line, no closing full stop."""
    return re.sub(r"\s+", " ", str(rule or "")).strip().rstrip(".")


def tidy_evidence(evidence: Any) -> str:
    """The evidence is the owner's own quote (checked against their messages): one line, whole."""
    return re.sub(r"\s+", " ", str(evidence or "")).strip()


_OLD_SUMMARY = re.compile(r"^(\d+) new, (\d+) updated, (\d+) dropped(?:, (\d+) goal)?")


def _old_code(status: str, reason: str) -> str:
    """The code of a run kept by an older server, from its English reason."""
    for words, code in (("no new messages", "no_messages"), ("switched off", "switched_off"), ("in use", "in_use"),
                        ("no model", "no_model"), ("expected form", "bad_output"), ("already going", "busy")):
        if words in reason:
            return code
    return "model_error" if status == "failed" else ""


def run_fields(run: dict[str, Any]) -> dict[str, Any]:
    """A last_run with every structured field, also for one an older server kept (only status and reason)."""
    out = dict(run)
    reason = str(out.get("reason") or "")
    out.setdefault("code", _old_code(str(out.get("status") or ""), reason))
    m = _OLD_SUMMARY.match(reason)
    for key, group in (("added", 1), ("updated", 2), ("dropped", 3), ("goals", 4)):
        out.setdefault(key, int(m.group(group) or 0) if m else 0)
    out.setdefault("held", 0)
    return out


def parse_output(text: str) -> dict[str, Any] | None:
    """The model's JSON reply, read forgivingly (prose or a code fence around it). None when there is no JSON object."""
    m = re.search(r"\{.*\}", text or "", re.DOTALL)
    if not m:
        return None
    try:
        data = json.loads(m.group(0))
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def _confidence(v: Any, default: float = 0.5) -> float:
    try:
        return round(min(1.0, max(0.0, float(v))), 2)
    except (TypeError, ValueError):
        return default


IDLE_BEFORE_RUN = 600.0     # the app must have been left alone this long (seconds) before the nightly run starts
IDLE_POLL = 60.0
IDLE_WAIT_MAX = 3 * 3600.0   # give up for the night after waiting this long


class Reflection:
    def __init__(self, store: Any, home: Home, activity: Any, stream_fn: Callable[..., AsyncIterator[Any]],
                 model: Callable[[], tuple[str, str] | None], key_args: Callable[[str], dict[str, Any]] = lambda _p: {},
                 clock: Callable[[], float] = time.time, last_use: Callable[[], float] = lambda: 0.0,
                 sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
                 window_for: Callable[[str, str], Any] | None = None):
        self.store, self.home, self.activity, self.stream_fn, self.model, self.key_args, self.clock = (
            store, home, activity, stream_fn, model, key_args, clock)
        self.last_use, self.sleep = last_use, sleep      # when the app was last used in the foreground (unix seconds)
        self.window_for = window_for or (lambda p, m: lookup(p, m))
        self.lock = asyncio.Lock()
        self.goals: Any = None   # the goal book (goals.py), set by the server: the run may also suggest goals
        self.offers: Any = None   # offers.OfferExtractor, set by the server: and for offers, grounded in the owner's own words
        self.upcoming: Any = None   # follow/upcoming.UpcomingExtractor, set by the server: and for dated things said in chat (follow items)
        self.lessons: Any = None   # skill_lessons.LessonExtractor, set by the server: and lessons from the day's finished runs that used tools
        self.migrated = self.migrate_guide()
        self.drop_inferred()

    # ------------------------------------------------------------------ on/off
    def enabled(self) -> bool:
        return self.store.meta("reflection:enabled") != "0"

    def set_enabled(self, on: bool) -> dict[str, Any]:
        self.store.set_meta("reflection:enabled", "1" if on else "0")
        return self.public()

    def tz(self) -> ZoneInfo:
        try:
            return ZoneInfo(self.store.profile().get("timezone") or "UTC")
        except Exception:  # noqa: BLE001
            return ZoneInfo("UTC")

    def _today(self) -> str:
        return datetime.fromtimestamp(self.clock(), self.tz()).strftime("%Y-%m-%d")

    # ------------------------------------------------------------------ the rules
    def rules(self, statuses: tuple[str, ...] = STATUSES) -> list[dict[str, Any]]:
        marks = ",".join("?" * len(statuses))
        return self.store._all(f"SELECT id, rule, evidence, date, confidence, status FROM learned_rules WHERE status IN ({marks}) "
                               "ORDER BY CASE status WHEN 'accepted' THEN 0 WHEN 'proposed' THEN 1 ELSE 2 END, confidence DESC, id",
                               statuses)

    def in_use(self) -> list[dict[str, Any]]:
        return [r for r in self.rules(("accepted", "proposed")) if r["status"] == "accepted" or r["confidence"] >= PROMPT_CONFIDENCE]

    def add_rule(self, rule: str, evidence: str = "", confidence: float = 0.5, status: str = "proposed") -> int | None:
        rule = tidy_rule(rule)
        if len(rule) < 4 or status not in STATUSES:
            return None
        if _norm(rule) in {_norm(r["rule"]) for r in self.rules()}:
            return None
        cur = self.store._run("INSERT INTO learned_rules(rule, evidence, date, confidence, status, updated_at) VALUES(?,?,?,?,?,?)",
                              (rule, tidy_evidence(evidence), self._today(), _confidence(confidence), status, self.clock()))
        return int(cur.lastrowid)

    def drop_inferred(self) -> int:
        """Once: suggestions an older version inferred from behaviour (denied approvals, repeats) rather than the owner's words were
        kept at or below INFERRED_CONFIDENCE_MAX; they go, with the rules it held back. The owner's own choices stay."""
        if self.store.meta("reflection:words_only") == "1":
            return 0
        gone = [r["id"] for r in self.rules(("proposed",)) if r["confidence"] <= INFERRED_CONFIDENCE_MAX]
        for rid in gone:
            self.store._run("DELETE FROM learned_rules WHERE id = ?", (rid,))
        self.store.set_meta("reflection:held", "[]")
        self.store.set_meta("reflection:words_only", "1")
        return len(gone)

    def set_status(self, rule_id: int, status: str) -> dict[str, Any]:
        if status not in STATUSES:
            raise HomeError(f"status must be one of {', '.join(STATUSES)}")
        if not self.store._all("SELECT id FROM learned_rules WHERE id = ?", (rule_id,)):
            raise KeyError(rule_id)
        self.store._run("UPDATE learned_rules SET status = ?, updated_at = ? WHERE id = ?", (status, self.clock(), rule_id))
        return next(r for r in self.rules() if r["id"] == rule_id)

    def prompt_section(self) -> str:
        """The rules in use as one system-prompt section ("" when there are none)."""
        lines, used = [], 0
        for r in self.in_use()[:PROMPT_RULES]:
            line = f"- {r['rule']}"
            if used + len(line) > PROMPT_CHARS:
                break
            lines.append(line)
            used += len(line) + 1
        return ("## Learned Preferences\nLearned from earlier conversations with this user. What they say now comes first.\n"
                + "\n".join(lines)) if lines else ""

    # ------------------------------------------------------------------ an older server's written guide
    def migrate_guide(self) -> int:
        """reflection/GUIDE.md (and the nightly notes next to it) from an older server: each bullet line of the guide becomes an
        accepted rule (it was in use already), then the folder is moved to .backup/<time>/reflection. Returns the rules added."""
        d = self.home.root / "reflection"
        if not d.is_dir() or d.is_symlink():
            return 0
        guide = d / "GUIDE.md"
        added, section = 0, ""
        if guide.is_file() and not guide.is_symlink():
            for line in guide.read_text(encoding="utf-8", errors="replace").splitlines():
                if line.startswith("#"):
                    section = line.lstrip("# ").strip()
                elif m := re.match(r"^\s*[-*]\s+(.+)$", line):
                    if self.add_rule(m.group(1), f"from the earlier working guide ({section})" if section else "from the earlier working guide",
                                     0.7, "accepted"):
                        added += 1
        import shutil
        dst = self.home.root / ".backup" / time.strftime("%Y%m%dT%H%M%S") / "reflection"
        dst.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        shutil.move(str(d), str(dst))
        return added

    # ------------------------------------------------------------------ reading
    def last_run(self) -> dict[str, Any] | None:
        try:
            v = json.loads(self.store.meta("reflection:last_run") or "null")
        except ValueError:
            return None
        return run_fields(v) if isinstance(v, dict) else None

    def public(self) -> dict[str, Any]:
        """GET /api/reflection. `guide` is the rules in use as text, for app versions that still show a written guide."""
        return {"enabled": self.enabled(), "rules": self.rules(), "last_run": self.last_run(),
                "guide": "\n".join(f"- {r['rule']}" for r in self.in_use())}

    # ------------------------------------------------------------------ inputs
    def _window(self, provider: str | None = None, model: str | None = None) -> Window:
        if not (provider and model):
            chosen = self.model()
            if chosen:
                provider, model = chosen
        w = self.window_for(provider or "", model or "") if (provider and model) else lookup("", "")
        return w if isinstance(w, Window) else Window(int(w), None, "override")

    def _since(self) -> float:
        now = self.clock()
        try:
            seen = float(self.store.meta("reflection:seen_until") or 0)
        except ValueError:
            seen = 0.0
        return seen or (now - LOOKBACK_SECONDS)

    def messages_since(self, since: float) -> list[dict[str, Any]]:
        from .secret_guard import scrub_rows   # a message sent with a secret in it (after the warning) is read without it
        return scrub_rows(self.store, self.store._all("SELECT id, role, content, created_at, author FROM messages WHERE created_at > ? ORDER BY id", (since,)))

    @staticmethod
    def from_user(m: dict[str, Any]) -> bool:
        """The owner's own message (author owner, owner_messages.py): never a hidden handoff, job report, schedule or nest row."""
        return m.get("author") == "owner"

    def owner_words(self, msgs: list[dict[str, Any]]) -> list[str]:
        """The owner's own messages of a run (not the assistant's, not automatic runs): where a rule's quote must be found."""
        return [_clean(m["content"]).replace("<message_break/>", " ") for m in msgs if self.from_user(m)]

    def _message_line(self, m: dict[str, Any], tz: ZoneInfo) -> str:
        who = "User" if m["role"] == "user" else "Assistant"
        text = re.sub(r"\s+", " ", _clean(m["content"]).replace("<message_break/>", " "))
        return f"{datetime.fromtimestamp(m['created_at'], tz).strftime('%m-%d %H:%M')} {who}: {text}"

    def conversation_text(self, msgs: list[dict[str, Any]], budget: int | None = None) -> str:
        tz, lines, used = self.tz(), [], 0
        seq = reversed(msgs) if budget is not None else msgs
        for m in seq:
            line = self._message_line(m, tz)
            if budget is not None:
                t = est_tokens(line) + 1
                if used + t > budget:
                    break
                used += t
            lines.append(line)
        if budget is not None:
            left = len(msgs) - len(lines)
            return ((f"[{left} earlier messages left out]\n" if left else "") + "\n".join(reversed(lines))).strip()
        return "\n".join(lines).strip()

    def request_plan(self, msgs: list[dict[str, Any]], runs: list[dict[str, Any]] | None = None,
                     window: Window | int | None = None) -> tuple[str, list[str], list[list[tuple[str, Any, str]]]]:
        """The day as requests that each fit the model's room: (system prompt, fixed parts, chunks). Finished runs and messages share
        ONE room (no fraction of it for the runs). Each chunk holds items (kind, ref, text): kind "run" or "msg"; a message too big
        for the room is split at paragraph, line, word or character boundaries, its pieces keep the message as ref.
        Raises room_parts.NoRoom when the fixed text leaves no room."""
        def head(name: str, tokens: int) -> str:
            p = self.home.root / name
            return clip_tokens(p.read_text(encoding="utf-8", errors="replace").strip(), tokens) if p.is_file() else ""   # OPEN: no source for 500/800 tokens of user.md / MEMORY.md (kept from main)

        win = window if isinstance(window, Window) else (Window(int(window), None, "override") if window is not None else self._window())
        current = "\n".join(f"{r['id']}. [{r['status']}, {r['confidence']}] {r['rule']}" for r in self.rules()) or "(none yet)"
        lang = i18n.current()
        parts = [f"Language for rules, evidence and goals: {LANG_NAMES.get(lang, lang)}",
                 f"Rules so far:\n{clip_tokens(current, 1_200)}",   # OPEN: no source for 1,200 tokens of rules so far (kept from main)
                 f"user.md (start):\n{head('user.md', 500) or '(empty)'}",
                 f"MEMORY.md (start):\n{head('MEMORY.md', 800) or '(empty)'}"]
        if self.goals is not None:
            taken = "\n".join(f"- {t}" for t in self.goals.taken_titles()) or "(none)"
            parts.append(f"Goals and earlier suggestions (tracked, accepted or declined):\n{clip_tokens(taken, 500)}")   # OPEN: no source for 500 tokens (kept from main)
        system = (PROMPT
                  + (self.offers.prompt_part() if self.offers is not None else "")
                  + (self.upcoming.prompt_part() if self.upcoming is not None else "")
                  + (self.lessons.prompt_part() if self.lessons is not None else ""))
        if self.offers is not None and (block := self.offers.known_block()):
            parts.append(clip_tokens(block, 400))   # OPEN: no source for 400 tokens of offers already known (kept from main)
        if self.upcoming is not None:
            parts.append(clip_tokens(self.upcoming.known_block(), 400))   # OPEN: no source for 400 tokens of upcoming items already known (kept from main)
        if self.lessons is not None:
            parts.append(clip_tokens(self.lessons.known_block(), 500))   # OPEN: no source for 500 tokens of lessons already known (kept from main)

        tz = self.tz()
        run_texts = self.lessons.run_items(runs) if (self.lessons is not None and runs and hasattr(self.lessons, "run_items")) else (
            [self.lessons.runs_block(runs)] if (self.lessons is not None and runs and self.lessons.runs_block(runs)) else [])
        items: list[tuple[str, Any, str]] = [("run", None, t) for t in run_texts]
        items += [("msg", m, self._message_line(m, tz)) for m in msgs]
        fixed = est_tokens(system) + sum(est_tokens(p) for p in parts) + 200   # OPEN: no source for the 200 tokens of request framing (kept from main)
        # the answer of an earlier part is carried into the next one; it is at most one reply long
        # OPEN (owner's list, no number added): just above the NoRoom threshold a pass needs hundreds of small requests with no bound
        # (Window(3250): 480 requests; 3400: 80; 3800: 20), each mostly the repeated instructions. Whether it should refuse instead is the
        # owner's call; the count is only stored (last_run.requests).
        room = room_budget(win, fixed_tokens=fixed + reply_room(win))

        def split_item(item: tuple[str, Any, str], fits: Callable[[tuple[str, Any, str]], bool]) -> list[tuple[str, Any, str]]:
            kind, ref, text = item
            return [(kind, ref, p) for p in split_text_pieces(text, lambda s: fits((kind, ref, s)))]

        chunks = split_parts(items, lambda chunk: "\n".join(t for _k, _r, t in chunk), room, split_item=split_item) if items else []
        return system, parts, chunks

    def request_for(self, system: str, parts: list[str], chunk: list[tuple[str, Any, str]], carry: str = "") -> tuple[list[dict[str, Any]], dict[str, Any]]:
        """One request: the fixed parts, this chunk's finished runs and conversation lines, and what earlier parts found (carry)."""
        runs = [t for k, _r, t in chunk if k == "run"]
        lines = [t for k, _r, t in chunk if k == "msg"]
        p_list = list(parts)
        if runs:
            p_list.append("Finished runs today:\n" + "\n".join(runs))
        if carry:
            p_list.append("What the earlier part of this day already found (data, already kept; do not repeat it):\n" + carry)
        convo = "\n".join(lines) if lines else "(continued — no more messages)"
        user = "\n\n".join([*p_list, f"Conversation:\n{convo}"])
        messages = [{"role": "system", "content": system}, {"role": "user", "content": user}]
        return messages, {"tokens": est_tokens(system) + est_tokens(user)}

    def build_requests(self, msgs: list[dict[str, Any]], since: float,
                       runs: list[dict[str, Any]] | None = None,
                       window: Window | int | None = None) -> list[tuple[list[dict[str, Any]], dict[str, Any]]]:
        system, parts, chunks = self.request_plan(msgs, runs, window)
        return [self.request_for(system, parts, c) for c in (chunks or [[]])]

    def build_request(self, msgs: list[dict[str, Any]], since: float,
                      runs: list[dict[str, Any]] | None = None) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        return self.build_requests(msgs, since, runs)[0]

    # ------------------------------------------------------------------ the run
    def _record(self, status: str, code: str = "", reason: str = "", changed: bool = False, requests: int = 0, notice: str = "",
                **counts: int) -> dict[str, Any]:
        """Keeps the run as last_run: status, code (CODES, "" when done) and counts for the apps; `reason` is for logs only.
        `requests` is how many model requests the pass made (more than one when the day did not fit one request). `notice` is the
        line the owner reads, already in the owner's language (i18n), when the pass needs them to know something."""
        run = {"at": self.clock(), "status": status, "code": code, "changed": changed, "requests": int(requests),
               **{k: int(counts.get(k, 0)) for k in ("added", "updated", "dropped", "goals", "held")}, "reason": reason}
        if notice:
            run["notice"] = notice
        self.store.set_meta("reflection:last_run", json.dumps(run, ensure_ascii=False))
        log.info("nightly look-back: %s%s · %s", status, f" ({code})" if code else "", reason)
        return run

    def apply_goals(self, out: dict[str, Any]) -> int:
        """Goal suggestions from the model's answer, at most GOALS_PER_NIGHT new ones; a repeat of a goal or an earlier suggestion does not
        count and is skipped."""
        if self.goals is None or not isinstance(out.get("goals"), list):
            return 0
        added = 0
        for item in out["goals"]:
            if added >= GOALS_PER_NIGHT:
                break
            if isinstance(item, dict) and self.goals.suggest(str(item.get("title") or ""), str(item.get("reason") or ""),
                                                             str(item.get("evidence") or ""), "nightly"):
                added += 1
        return added

    def apply(self, out: dict[str, Any], owner_words: list[str] | None = None) -> tuple[int, int, int]:
        """The model's answer -> (added, updated, dropped). A new rule needs a quote found in `owner_words` (the owner's own messages
        the model read); without one it is left out, whatever the model says. Only proposed rules are ever changed or dropped."""
        words = owner_words or []
        proposed = {r["id"]: r for r in self.rules(("proposed",))}
        added = updated = dropped = 0
        known = {_norm(r["rule"]) for r in self.rules()}
        for item in (out.get("new") if isinstance(out.get("new"), list) else [])[:NEW_PER_NIGHT]:
            if not isinstance(item, dict):
                continue
            rule, quote = tidy_rule(item.get("rule")), find_quote(item.get("quote"), words)
            if len(rule) < 4 or _norm(rule) in known:
                continue
            if quote is None:
                log.info("nightly look-back: left out %r, not backed by the owner's own words", rule[:80])
                continue
            if self.add_rule(rule, quoted(quote), _confidence(item.get("confidence"), 0.9)):
                added += 1
                known.add(_norm(rule))
        for item in out.get("update") if isinstance(out.get("update"), list) else []:
            if isinstance(item, dict) and isinstance(item.get("id"), int) and item["id"] in proposed:
                r = proposed[item["id"]]
                quote = find_quote(item.get("quote"), words)
                self.store._run("UPDATE learned_rules SET confidence = ?, evidence = ?, updated_at = ? WHERE id = ?",
                                (_confidence(item.get("confidence"), r["confidence"]), quoted(quote) if quote else r["evidence"],
                                 self.clock(), r["id"]))
                updated += 1
        for rid in out.get("drop") if isinstance(out.get("drop"), list) else []:
            if isinstance(rid, int) and rid in proposed:
                self.store._run("DELETE FROM learned_rules WHERE id = ?", (rid,))
                dropped += 1
        active = self.rules(("accepted", "proposed"))
        extra = len(active) - ACTIVE_MAX
        if extra > 0:   # keep the list short: the least sure proposed rules go
            for r in sorted((r for r in active if r["status"] == "proposed"), key=lambda r: r["confidence"])[:extra]:
                self.store._run("DELETE FROM learned_rules WHERE id = ?", (r["id"],))
                dropped += 1
        return added, updated, dropped

    async def run(self, *, force: bool = False) -> dict[str, Any]:
        """One run. Returns {"at", "status": done|skipped|failed|pending|busy, "reason", "changed"} (also kept as last_run).
        `force` (the app's "now" button) looks at least at the last day even when it was read already."""
        if self.lock.locked():
            return run_fields({"at": self.clock(), "status": "busy", "code": "busy", "reason": "a run is already going", "changed": False})
        async with self.lock:
            return await self._run(force)

    async def _run(self, force: bool) -> dict[str, Any]:
        since = self._since()
        if force:
            since = min(since, self.clock() - LOOKBACK_SECONDS)
        msgs = self.messages_since(since)
        if not any(self.from_user(m) for m in msgs):
            return self._record("skipped", "no_messages", "no new messages from the user since the last run")
        chosen = self.model()
        if not chosen:
            return self._record("pending", "no_model", "no model is set")
        provider, model = chosen
        runs = self.lessons.runs_since(since, self.clock()) if self.lessons is not None else []
        win = self._window(provider, model)
        try:
            system, parts, chunks = self.request_plan(msgs, runs, win)
        except NoRoom as e:
            notice = i18n.t(NO_ROOM_NOTICE, model=f"{provider} {model}", context=e.context, missing=e.missing)
            tell_no_room(self.store, self.activity, i18n.t(NO_ROOM_TITLE), notice)   # the pass could not run at all: told once while it lasts
            return self._record("failed", "no_room", f"{provider} {model}: {e}; nothing was sent, the day is read again next run",
                                notice=notice)
        chunks = chunks or [[]]
        words = self.owner_words(msgs)
        added = updated = dropped = suggested = offered = upcoming = lessons = 0
        reasons: list[str] = []
        carry = ""           # what the earlier parts of this day answered: fed to the next part as data
        requests = 0
        for idx, chunk in enumerate(chunks):
            messages, _info = self.request_for(system, parts, chunk, carry)
            req = ChatRequest(model=model, messages=messages, tools=[], extra={})
            requests += 1
            try:
                text = await whole_text(self.stream_fn(provider, req, **self.key_args(provider)))   # a cut part raises: it is a failed part
            except Exception as e:  # noqa: BLE001
                return self._record("failed", "model_error", f"part {idx + 1} of {len(chunks)}: {type(e).__name__}: {str(e)[:160]}; "
                                    "the parts before it are kept", requests=requests)
            out = parse_output(text)
            if out is None or not any(isinstance(out.get(k), list) for k in ("new", "update", "drop", "goals", "offers", "upcoming", "upcoming_drop", "lessons")):
                return self._record("failed", "bad_output", f"part {idx + 1} of {len(chunks)}: the model did not answer in the expected form; "
                                    "that part changed nothing, the parts before it are kept", requests=requests)
            # each part is applied as it arrives (its messages are then done): a later failure keeps what is already applied
            a, u, d = self.apply(out, words)
            added, updated, dropped = added + a, updated + u, dropped + d
            suggested += self.apply_goals(out)
            offered += self.offers.apply(out, words) if self.offers is not None else 0
            upcoming += self.upcoming.apply(out, words) if self.upcoming is not None else 0
            lessons += self.lessons.apply(out, runs) if self.lessons is not None else 0
            raw = out.get("reasons")
            reasons.extend(str(r).strip() for r in (raw if isinstance(raw, list) else [raw]) if r is not None and str(r).strip())
            if (upto := read_through(msgs, chunks, idx)) is not None:   # a message is read only with its last piece
                self.store.set_meta("reflection:seen_until", repr(upto))
            carry = json.dumps({k: out.get(k) for k in ("new", "update", "drop", "goals") if out.get(k) is not None}, ensure_ascii=False)
        summary = (f"{added} new, {updated} updated, {dropped} dropped" + (f", {suggested} goal(s) suggested" if suggested else "")
                   + (f", {offered} offer(s) made" if offered else "")
                   + (f", {upcoming} upcoming kept" if upcoming else "") + (f", {lessons} lesson(s) kept" if lessons else ""))
        if requests > 1:
            reasons.insert(0, f"{requests} model requests: the day did not fit one request")
        clear_no_room(self.store)
        return self._record("done", "", "; ".join([summary, *reasons]), bool(added or updated or dropped or suggested or offered or upcoming or lessons),
                            requests=requests, added=added, updated=updated, dropped=dropped, goals=suggested)

    async def wait_idle(self) -> bool:
        """Waits until the app has been left alone for IDLE_BEFORE_RUN seconds; False after IDLE_WAIT_MAX of waiting (the night is skipped)."""
        waited = 0.0
        while self.clock() - self.last_use() < IDLE_BEFORE_RUN:
            if waited >= IDLE_WAIT_MAX:
                return False
            await self.sleep(IDLE_POLL)
            waited += IDLE_POLL
        return True

    async def nightly(self) -> dict[str, Any]:
        """The nightly job: only when switched on, and only once the app has not been used for IDLE_BEFORE_RUN seconds (waits up to
        IDLE_WAIT_MAX for that; a night the user keeps using the app is skipped)."""
        if not self.enabled():
            return self._record("skipped", "switched_off", "switched off")
        if not await self.wait_idle():
            return self._record("skipped", "in_use", "the app was in use the whole time")
        return await self.run()
