"""Guard 2 of the owner's rule "the model judges, code does not decide by shape" (kelo-product, 2026-11-27 / 12-02;
docs/no-word-lists.md "Structure nominates, the model decides"): a static scan of the decision modules.

THE RULE. In a scanned module, no decision is written under a shape condition, outside a cue-only function.
- A decision write (a "sink") is one of:
  W1  `return "<decision word>"`;
  W2  an assignment of a decision word (or an `x if c else y` holding one) to a name, attribute or key in DECISION_NAMES;
  W3  a call keyword in DECISION_NAMES given a decision word (`UpcomingItem(kind="flight")`);
  W4  leaving a thing out: `continue` or a comprehension's `if` (anywhere), or `return None`, `return []` / `()` / `{}` / `""` (in a
      function that returns decision words or builds an UpcomingItem / Candidate), when the condition is
      a shape condition that does not read the clock (a comparison against now / today / a start or end is a read window, which is
      allowed; see "What is not a sink").
- A shape condition is an `if` / `elif` / `while` test, a ternary's test or a comprehension filter that holds:
  C1  an ordering comparison (<, <=, >, >=) with a number or an UPPER_CASE module constant in it (`span >= 2`, `x > MAX_SPAN_DAYS`);
  C2  a regular-expression probe: `re.search/match/fullmatch/findall/finditer(...)`, `<UPPER_CASE>.search(...)` (a compiled pattern) or
      a call of a function in SHAPE_PROBES;
  C3  a shape field: `.get("bulk")`, `["bulk"]`, `.get("all_day")`, `["all_day"]`;
  or a local name assigned (anywhere in the same function, followed to a fixpoint) from an expression holding C1, C2 or C3
  (`flight_no = extract_flight_ref(text)` ... `elif flight_no: kind = "flight"`).
- A cue-only function is a function listed in CUE_ONLY below with its reason: its result is only a candidate set, a fact or a cue that a
  model judge reads before anything is made or dropped (Guard 1, test_judgement_guard.py, checks that behaviourally). Nothing in it is
  reported. A function may be listed only when it returns no decision word at all (the scan checks that too).
- EXEMPT lists the functions of the scanned modules that belong to the audit's C groups (security, parsing, dedup keys, presentation,
  limits, owner-set rules), each with its reason. Modules of those groups are not scanned at all (NOT_SCANNED, with reasons).

WHY A RATCHET (KNOWN) AND NOT XFAIL PER SITE. The scan starts green on main: the sites the audit found are in KNOWN, each with the card
that removes it. The test compares the scan with KNOWN exactly: a new site fails ("a shape decision was added"), and a site a card
removed but left in KNOWN fails too ("delete it from KNOWN"). So each fix card shrinks KNOWN in its own commit, the hygiene set stays
green for every card in flight, and no new site can hide behind an old one in the same function (the comparison is by count).
"""

from __future__ import annotations

import ast
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[1] / "src" / "assistant"

# ------------------------------------------------------------------------------------------------------------------- scope
# The modules that make what the owner sees as Kelo's care: followed items, lead notices, briefing lines, heads-ups, offers, the
# promise check, the "save as skill" button (the audit's A and B areas). test_every_module_that_makes_care_is_scanned keeps it whole.
SCANNED = (
    "big_events.py", "event_kinds.py", "follow/items.py", "follow/runner.py", "follow/plan.py", "follow/upcoming.py",
    "follow/flight_rules.py", "follow/checks.py", "proactive.py", "situation.py", "situation_offers.py", "briefing.py",
    "briefing_sources.py", "mail.py", "microsoft_mail.py", "nest_sources.py", "mail_plans.py", "offers.py", "skill_worth.py",
    "scheduled_runs.py", "reply_text.py", "notify_block.py", "carried.py", "followups.py", "checklist.py", "corrections.py",
    "agent/textcalls.py",
)
NOT_SCANNED = {   # the audit's C groups, whole modules (reason each); a shape rule there is not a care decision
    "secret_guard.py": "security: secret scrubbing", "privacy_guard.py": "security: leak stop", "injection_watch.py": "security: outside text",
    "agent/fence.py": "security: fences around outside text", "keyguard.py": "security: the key lock", "netguard.py": "security: network rules", "egress.py": "security: outbound hosts",
    "outside_rule.py": "security: fenced owner words", "effects.py": "security: approval and payment gates (KIND_RANK)",
    "done_once.py": "security: repeat and outcome checks", "connector_rules.py": "security: per-connector policy",
    "memory_upkeep.py": "security: token, card and IBAN scrubbers", "push.py": "protocol: push token formats",
    "notices.py": "protocol: ids and versions", "repeats.py": "dedup: RepeatGuard", "model_limits.py": "scheduling by origin (DEFER_KINDS)",
    "active_hours.py": "owner-confirmed rule: learned contact hours", "day_types.py": "owner-set rule: weekend and holiday",
    "event_reminders.py": "owner-set rule: the owner's own reminder words and lead, timed events only (a lead before an all-day start has no meaning)",
}

DECISION_NAMES = {"kind", "care", "follow", "is_flight", "urgency", "worth", "important"}
SHAPE_PROBES = {"extract_flight_ref", "find_date", "is_bulk", "ends_with_question", "_due_from", "_until_from"}
SHAPE_FIELDS = {"bulk", "all_day"}
CLOCK_WORDS = ("now", "cur", "today", "tomorrow", "since", "start", "end", "until", "deadline", "due", "at")   # a name made of these is a time


def decision_words() -> set[str]:
    """The words a decision is written in: every kind the server's judges, items and candidates use, read from the code itself."""
    from assistant import event_kinds, mail_plans
    words = {*event_kinds.KINDS, *event_kinds.MAIL_KINDS, *dict(mail_plans.KIND_WORDS)}
    words |= {"days", "flight", "stay", "trip", "train", "dining", "appointment", "parcel", "deadline", "other"}
    words |= {"지금", "오늘", "보통", "drop"}   # proactive urgencies (stored values, proactive.URGENCIES)
    return words


# ------------------------------------------------------------------------------------------------------------------- lists
CUE_ONLY = {   # "module:qualname": why its result is only a candidate, a fact or a cue for a model judge
    "big_events.py:in_window": "the read window of the ahead pass: which events are candidates, never what is done with them",
    "big_events.py:lead_for": "which of the owner's own lead times an event is at (owner-set rule): a fact handed on",
    "big_events.py:first_day": "parsing: the local first date of an event",
    "big_events.py:last_day": "parsing: the local last date of an event",
    "proactive.py:find_date": "parsing: an ISO date in text, handed on as a candidate's day",
    "proactive.py:Proactive.gather": ("candidates for the classifier (_classify_batch decides; audit C 'candidate cues that stay'); "
                                      "an all-day event is no timed alert because it has no hour (the form of a notice, "
                                      "p-follow-only-what-needs-care section 1); Guard 1 proactive-* cases check it"),
}
EXEMPT = {   # "module:qualname" (a whole function), "module:*" (a whole module) or one site key: the audit's C group and why
    "follow/flight_rules.py:*": "owner-confirmed thresholds for status changes of an item that already exists (Kelo Bot Q2, 2026-11-27; audit A7)",
    "mail.py:is_bulk": "parsing: RFC 2369/2919/3834 headers to a fact (leaving mail out by that fact is A5, listed in KNOWN)",
    "mail.py:_folders": "protocol: IMAP LIST lines",
    "microsoft_mail.py:GraphMail.update": "protocol: HTTP status of a Graph batch",
    "checklist.py:with_items": "parsing: markdown checklist lines",
    "followups.py:Followups.match": "parsing: an id written in a reply",
    "scheduled_runs.py:without_notes": "parsing: trailing note lines of a reply",
    "reply_text.py:ReplyText.parts": "presentation: lead-in segments of a reply",
    "reply_text.py:ReplyText.text": "presentation: lead-in segments of a reply",
    "proactive.py:mailbox_names": "presentation: the name a message gives a mailbox",
    "follow/items.py:ItemFinder.find:continue | if new and made >= MAX_BATCH": "limits: new mail plans per pass (BATCH), not importance",
    "follow/items.py:ItemFinder.find:continue | if match_idx >= 0": "dedup: a copy merged into the item it duplicates",
    "follow/upcoming.py:UpcomingExtractor.apply:continue | if not re.match('^\\\\d{4}-\\\\d{2}-\\\\d{2}$', date) or int(date[8:10]) not in numbers":
        "security: a chat item's day must be a number the owner wrote (quote check)",
    "proactive.py:Proactive._classify_batch:continue | if not 0 <= i < len(items) or i in out": "parsing: the model answer's item number",
    "situation.py:SituationResearch._add_leads:continue | if m is None or self._lead_handled(c, now, leads)": "parsing: the entry's [source:N] label",
    "agent/textcalls.py:TextCallFilter._decide:continue | if close is None and '{' not in raw":
        "parsing: a <tool_call> tag with no closing tag and no JSON after it is a mention, not a block",
    "agent/textcalls.py:_loads:filter | if i >= 0": "parsing: the index of the first { or [ of a tool-call block",
}

FOLLOW, BRIEFING, BULK = "p-follow-only-what-needs-care", "p-briefing-judged", "p-mail-bulk-judged"

# HOW TO ADD A SITE (audit findings keep coming): run this file; the failure names the key. Add ONE line below, `"key": (1, CARD),  # finding`,
# with the card that will remove it. Never add to EXEMPT/CUE_ONLY without a reason the owner can read.
# The sites on main ad7ee611d (the audit's A/B rows), each with the card that removes it. Key: "module:qualname:sink | if cond",
# value: (count, card). A card that fixes a site deletes its line here in the same commit; a card that decides a site is legitimate
# moves it to EXEMPT with the owner-visible reason (the reviewer checks it against the owner's rule).
KNOWN: dict[str, tuple[int, str]] = {
    "briefing.py:Briefing._events:continue | if ev.get('all_day') or not now - 900 <= start < end": (1, BRIEFING),   # A3
    "briefing.py:Briefing._missed:continue | if not found": (1, BRIEFING),                                           # A6
    "briefing_sources.py:SelectedMail.unread_since:filter | if not m.get('bulk')": (1, BULK),                     # A5
    "mail.py:Mail._look_sync:filter | if not m['bulk']": (1, BULK),                                               # A5
    "mail.py:Mail._arrival_rows:continue | if kind == 'inbox' and bulk": (1, BULK),                               # A5
    "microsoft_mail.py:GraphMail._list_rows:filter | if not m['bulk']": (1, BULK),                                # A5
    "microsoft_mail.py:GraphMail.arrivals:continue | if kind == 'inbox' and row['bulk']": (1, BULK),              # A5
    "nest_sources.py:NestMail.list:filter | if not m['bulk']": (1, BULK),                                         # A5
    "offers.py:OfferRanker.paused:filter | if len(ds) >= STRIKES and ds[-1].at >= self.now - PAUSE_DAYS * DAY": (1, "p-offers-ranked-by-judgement"),  # B9
    "proactive.py:Proactive._classify_batch:urgency = ('오늘', (reason + t(\" (no sign of a time soon, so moved to 't | if due is None or not now - 900 <= due <= now + NOW_WINDOW":
        (1, "p-urgent-and-promise-shortcuts"),                                                                      # B6
}


# ------------------------------------------------------------------------------------------------------------------- the scan
@dataclass(frozen=True)
class Site:
    module: str
    qualname: str
    sink: str
    line: int
    cond: str = ""

    @property
    def key(self) -> str:
        return f"{self.module}:{self.qualname}:{self.sink}" + (f" | if {self.cond}" if self.cond else "")


def _ident(node: ast.AST) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    if isinstance(node, ast.Subscript) and isinstance(node.slice, ast.Constant) and isinstance(node.slice.value, str):
        return node.slice.value
    return ""


def _upper(name: str) -> bool:
    return len(name) > 1 and name.upper() == name and any(c.isalpha() for c in name)


def _is_clock(node: ast.AST) -> bool:
    """A time read: a name or attribute made of clock words (now, cur_now, today_start, max_start, starts_at ...) or a clock() call."""
    for n in ast.walk(node):
        name = _ident(n) if isinstance(n, (ast.Name, ast.Attribute)) else ""
        if isinstance(n, ast.Call) and _ident(n.func) in ("clock", "time", "now"):
            return True
        if name and any(part in CLOCK_WORDS for part in name.lower().split("_")):
            return True
    return False


class FunctionScan:
    def __init__(self, module: str, qualname: str, fn: ast.AST, words: set[str]) -> None:
        self.module, self.qualname, self.fn, self.words = module, qualname, fn, words
        self.tainted: set[str] = set()
        self.sites: list[Site] = []
        self.returns_word = any(isinstance(n, ast.Return) and self._word(n.value) for n in self._own_nodes())

    def _own_nodes(self):
        """The nodes of this function, not of functions or classes nested in it (they are scanned on their own)."""
        stack = list(ast.iter_child_nodes(self.fn))
        while stack:
            n = stack.pop()
            yield n
            if not isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
                stack.extend(ast.iter_child_nodes(n))

    def _word(self, node: ast.AST | None) -> bool:
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return node.value in self.words
        if isinstance(node, ast.IfExp):
            return self._word(node.body) or self._word(node.orelse)
        if isinstance(node, ast.Tuple):
            return any(self._word(e) for e in node.elts)
        return False

    # ---- conditions
    def _shape(self, test: ast.AST, *, allow_clock: bool) -> bool:
        for n in ast.walk(test):
            if isinstance(n, ast.Compare) and any(isinstance(op, (ast.Lt, ast.LtE, ast.Gt, ast.GtE)) for op in n.ops):
                parts = [n.left, *n.comparators]
                numeric = any(isinstance(x, ast.Constant) and isinstance(x.value, (int, float)) and not isinstance(x.value, bool)
                              for p in parts for x in ast.walk(p))
                constant = any(isinstance(x, ast.Name) and _upper(x.id) for p in parts for x in ast.walk(p))
                if (numeric or constant) and not (allow_clock and any(_is_clock(p) for p in parts)):
                    return True
            if isinstance(n, ast.Call):
                f = n.func
                if isinstance(f, ast.Attribute) and f.attr in ("search", "match", "fullmatch", "findall", "finditer"):
                    owner = _ident(f.value)
                    if owner == "re" or _upper(owner):
                        return True
                if _ident(f) in SHAPE_PROBES:
                    return True
                if isinstance(f, ast.Attribute) and f.attr == "get" and n.args and isinstance(n.args[0], ast.Constant) \
                        and n.args[0].value in SHAPE_FIELDS:
                    return True
            if isinstance(n, ast.Subscript) and isinstance(n.slice, ast.Constant) and n.slice.value in SHAPE_FIELDS:
                return True
            if isinstance(n, ast.Name) and n.id in self.tainted:
                return True
        return False

    def _taint(self) -> None:
        assigns = [n for n in self._own_nodes() if isinstance(n, (ast.Assign, ast.AnnAssign, ast.AugAssign, ast.NamedExpr))]
        changed = True
        while changed:
            changed = False
            for a in assigns:
                value = a.value
                # only a value that IS the probe's or the comparison's result taints (`no = FLIGHT.search(t)`, `long = x >= MIN`);
                # a dict, string or list that merely holds a format check somewhere inside does not
                if not isinstance(value, (ast.Call, ast.Compare, ast.BoolOp, ast.UnaryOp, ast.Name, ast.Subscript, ast.Attribute)) \
                        or not self._shape(value, allow_clock=False):
                    continue
                targets = a.targets if isinstance(a, ast.Assign) else [a.target]
                # plain names only: `refs["flight"] = flight_no` stores a cue in a dict, it does not make the dict a shape result
                for t in targets:
                    for n in (t.elts if isinstance(t, (ast.Tuple, ast.List)) else [t]):
                        if isinstance(n, ast.Name) and n.id not in self.tainted:
                            self.tainted.add(n.id)
                            changed = True

    # ---- sinks
    def _sink(self, stmt: ast.stmt) -> str:
        if isinstance(stmt, ast.Return):
            if self._word(stmt.value):
                return f"return {ast.unparse(stmt.value)}"
            return ""
        if isinstance(stmt, (ast.Assign, ast.AnnAssign)):
            targets = stmt.targets if isinstance(stmt, ast.Assign) else [stmt.target]
            names = [_ident(x) for t in targets for x in (t.elts if isinstance(t, ast.Tuple) else [t])]
            if any(nm in DECISION_NAMES for nm in names) and stmt.value is not None and self._word(stmt.value):
                return f"{'/'.join(n for n in names if n in DECISION_NAMES)} = {ast.unparse(stmt.value)[:60]}"
        for n in ast.walk(stmt) if isinstance(stmt, ast.Expr) else []:
            if isinstance(n, ast.Call):
                for kw in n.keywords:
                    if kw.arg in DECISION_NAMES and self._word(kw.value):
                        return f"{_ident(n.func)}({kw.arg}={ast.unparse(kw.value)[:40]})"
        return ""

    @staticmethod
    def _leaves_out(stmt: ast.stmt) -> str:
        if isinstance(stmt, ast.Continue):
            return "continue"
        if isinstance(stmt, ast.Return) and (stmt.value is None or (isinstance(stmt.value, ast.Constant) and stmt.value.value in (None, "", False))
                                             or (isinstance(stmt.value, (ast.List, ast.Tuple, ast.Dict, ast.Set)) and not getattr(stmt.value, "elts", getattr(stmt.value, "keys", [1])))):
            return f"leave out: {ast.unparse(stmt)}"
        return ""

    def _branch(self, test: ast.AST, body: list[ast.stmt]) -> None:
        put_up = self._shape(test, allow_clock=False)
        leave_out = self._shape(test, allow_clock=True)
        for stmt in body:
            sink = self._sink(stmt) if put_up else ""
            if not sink and leave_out:
                sink = self._leaves_out(stmt)
                if sink == "leave out: return None" or sink.startswith("leave out: return"):
                    sink = sink if (self.returns_word or self._returns_items()) else ""
            if sink:
                self.sites.append(Site(self.module, self.qualname, sink, stmt.lineno, " ".join(ast.unparse(test).split())[:80]))

    def _returns_items(self) -> bool:
        """A function whose leave-out return drops a thing on its way to the owner: it builds an item or a candidate."""
        return any(isinstance(n, ast.Call) and _ident(n.func) in ("UpcomingItem", "Candidate") for n in self._own_nodes())

    def scan(self) -> list[Site]:
        self._taint()
        for n in self._own_nodes():
            if isinstance(n, (ast.If, ast.While)):
                self._branch(n.test, n.body)
                # an `else` holds the opposite of the test: a decision there is under the same shape condition
                if isinstance(n, ast.If) and n.orelse and not (len(n.orelse) == 1 and isinstance(n.orelse[0], ast.If)):
                    self._branch(n.test, n.orelse)
            elif isinstance(n, ast.IfExp) and self._shape(n.test, allow_clock=False) and (self._word(n.body) or self._word(n.orelse)):
                self.sites.append(Site(self.module, self.qualname, f"ternary {' '.join(ast.unparse(n).split())[:80]}", n.lineno))
            elif isinstance(n, ast.comprehension):
                for cond in n.ifs:
                    if self._shape(cond, allow_clock=True):
                        self.sites.append(Site(self.module, self.qualname, "filter", cond.lineno, " ".join(ast.unparse(cond).split())[:80]))
        return self.sites


def functions(tree: ast.Module):
    """(qualname, node) of every function and method, nested ones included."""
    def walk(node: ast.AST, prefix: str):
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                q = f"{prefix}{child.name}"
                yield q, child
                yield from walk(child, q + ".")
            elif isinstance(child, ast.ClassDef):
                yield from walk(child, f"{prefix}{child.name}.")
    yield from walk(tree, "")


def _listed(table: dict[str, str], module: str, qualname: str) -> bool:
    return f"{module}:{qualname}" in table or f"{module}:*" in table or any(
        qualname.startswith(k.split(":", 1)[1] + ".") for k in table if k.startswith(module + ":"))


def scan_source(module: str, source: str, words: set[str]) -> list[Site]:
    out: list[Site] = []
    tree = ast.parse(source)
    for qualname, fn in functions(tree):
        if _listed(CUE_ONLY, module, qualname) or _listed(EXEMPT, module, qualname):
            continue
        out += [s for s in FunctionScan(module, qualname, fn, words).scan() if s.key not in EXEMPT]
    return out


def scan_all() -> list[Site]:
    words = decision_words()
    out: list[Site] = []
    for module in SCANNED:
        out += scan_source(module, (SRC / module).read_text(encoding="utf-8"), words)
    return out


def table(sites: list[Site]) -> str:
    c = Counter(s.key for s in sites)
    return "\n".join(f'    "{k}": ({n}, "<card>"),' for k, n in sorted(c.items()))


# ------------------------------------------------------------------------------------------------------------------- tests
def test_no_shape_decision_outside_the_known_sites() -> None:
    found = Counter(s.key for s in scan_all())
    known = Counter({k: n for k, (n, _card) in KNOWN.items()})
    new = found - known
    gone = known - found
    lines = {s.key: s.line for s in scan_all()}
    assert not new, ("a decision written under a shape condition (owner rule: the model judges; shape may only nominate a candidate "
                     "or be a fact for the model). Make it a cue for a judge, or list a cue-only function with its reason:\n"
                     + "\n".join(f"  {k} (line {lines.get(k)}) x{n}" for k, n in new.items()))
    assert not gone, ("fixed, so delete from KNOWN (the card that fixed it does this in its own commit):\n"
                      + "\n".join(f"  {k} x{n} ({KNOWN[k][1]})" for k, n in gone.items()))


def test_every_known_site_names_its_card_and_every_listed_function_its_reason() -> None:
    for k, (n, card) in KNOWN.items():
        assert n >= 1 and (card.startswith("p-") or card.startswith("OPEN")), k
    for table_ in (CUE_ONLY, EXEMPT, NOT_SCANNED):
        for k, why in table_.items():
            assert len(why.split()) >= 2, f"{k}: say why"


def test_listed_functions_exist_and_cue_only_ones_return_no_decision() -> None:
    words = decision_words()
    raw: set[str] = set()
    for module in SCANNED:   # the scan with nothing exempt: a site key in EXEMPT must still be found, else it is stale
        tree = ast.parse((SRC / module).read_text(encoding="utf-8"))
        raw |= {s.key for q, fn in functions(tree) for s in FunctionScan(module, q, fn, words).scan()}
    for k in [*CUE_ONLY, *EXEMPT]:
        module, rest = k.split(":", 1)
        qual = rest.split(":", 1)[0]
        assert (SRC / module).is_file(), f"{k}: no such module any more; delete the entry"
        names = dict(functions(ast.parse((SRC / module).read_text(encoding="utf-8"))))
        assert qual == "*" or qual in names, f"{k}: no such function any more; delete the entry"
        if ":" in rest:
            assert k in raw, f"{k}: the scan no longer finds this site; delete the entry"
        if k in CUE_ONLY:
            assert not FunctionScan(module, qual, names[qual], words).returns_word, f"{k}: returns a decision word, so it is not cue-only"
    for module in NOT_SCANNED:
        assert (SRC / module).is_file(), f"{module}: gone; delete it from NOT_SCANNED"
    assert not set(NOT_SCANNED) & set(SCANNED)


def test_every_module_that_makes_care_is_scanned() -> None:
    """A module that builds a follow item or a heads-up candidate, or proposes a help item, must be in SCANNED."""
    makers = []
    for path in sorted(SRC.rglob("*.py")):
        rel = path.relative_to(SRC).as_posix()
        if "vendor" in rel or rel in NOT_SCANNED:
            continue
        text = path.read_text(encoding="utf-8")
        tree = ast.parse(text)
        for n in ast.walk(tree):
            if isinstance(n, ast.Call) and _ident(n.func) in ("UpcomingItem", "Candidate", "save_item") or (
                    isinstance(n, ast.Constant) and isinstance(n.value, str) and "INSERT INTO help_items" in n.value):
                makers.append(rel)
                break
    missing = sorted(set(makers) - set(SCANNED))
    assert not missing, f"modules that make what the owner sees as Kelo's care but are not scanned: {missing}"


# ------------------------------------------------------------------------------------------------------------------- red mutants
MUTANTS = {
    "a span threshold makes a kind": (
        "def kind(ev):\n    span = ev['days']\n    if span >= 2:\n        return 'trip'\n    return None\n",
        {"m.py:kind:return 'trip' | if span >= 2"}),
    "a regex makes a kind through a local": (
        "import re\nFLIGHT = re.compile(r'[A-Z]{2}\\d+')\n"
        "def item(ev):\n    no = FLIGHT.search(ev['title'])\n    if no:\n        kind = 'flight'\n    else:\n        kind = None\n    return kind\n",
        {"m.py:item:kind = 'flight' | if no"}),
    "a header flag leaves mail out": (
        "def rows(ms):\n    out = []\n    for m in ms:\n        if m.get('bulk'):\n            continue\n        out.append(Candidate(m))\n    return out\n",
        {"m.py:rows:continue | if m.get('bulk')"}),
    "a constant threshold overrides the model's level": (
        "NOW_WINDOW = 3 * 3600\n"
        "def level(d, due, now):\n    urgency = d['urgency']\n    if due - now > NOW_WINDOW:\n        urgency = '오늘'\n    return urgency\n",
        {"m.py:level:urgency = '오늘' | if due - now > NOW_WINDOW"}),
    "a ternary on a span picks the kind": (
        "def kind(ev):\n    return 'trip' if ev['span'] >= 2 else None\n",
        {"m.py:kind:ternary 'trip' if ev['span'] >= 2 else None"}),
}


@pytest.mark.parametrize("name", list(MUTANTS))
def test_a_planted_shape_decision_is_caught(name: str) -> None:
    source, want = MUTANTS[name]
    got = {s.key for s in scan_source("m.py", source, decision_words())}
    assert want <= got, f"{name}: the scan missed it: {got}"


def test_a_cue_for_the_model_is_not_a_decision() -> None:
    clean = ("import re\nPAIR = re.compile(r'[A-Z]{3}-[A-Z]{3}')\n"
             "def row(ev, now):\n    cues = []\n    if PAIR.search(ev['title']):\n        cues.append('two airport-like codes')\n"
             "    if not (now - 300 <= ev['start'] <= now + 86400):\n        return None\n"
             "    return {'title': ev['title'], 'days': ev['days'], 'cues': cues}\n"
             "def kind(ev, verdicts):\n    v = verdicts.get(ev['id'])\n    return v if v in ('trip', 'flight') else None\n")
    assert scan_source("m.py", clean, decision_words()) == []
