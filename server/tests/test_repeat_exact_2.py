"""Exact repeats, second pass (Kelo Bot's review of the exact-only change, 2026-12-02). Nothing unique is lost: two texts are the same
only when their form is the same (repeats.form: what the owner sees; a bubble break is a blank line; white space that is never
shown, at the ends of the text, around a bubble break or at a line's end, and extra blank lines aside). A line break, an
indentation, a list's nesting or a table row folded onto one line is content: such texts are both kept, in the stored reply and in
the stream (C). The same run written again right before a tool step is shown once (E). A stopped reply passes on what was held,
unless it is a whole earlier run again (F). Marks alone written twice ("----", "**") are no message said twice and are kept (H). The
work grows with the number of tool steps, and with a bubble break left open over long white space, only linearly: counted in Python
steps in repeats.py, in characters the module's patterns read and in bytes built per event, never timed (A, B). Synthetic texts
only."""

import asyncio
import random
import re
import sys
import tracemalloc

import httpx
import pytest

from assistant import repeats
from assistant.agent import Tool
from assistant.providers import Done, TextDelta, ToolCall
from assistant.repeats import RepeatGuard, collapse_repeat
from assistant.server import create_app

from test_repeat_exact import STEP, rows, streamed
from test_server import AUTH, Running, follow, settings

CODE = "```python\nif ok:\n    run()\n    done()\n```"
CODE_OUT = "```python\nif ok:\n    run()\ndone()\n```"                    # done() no longer under the if
NESTED = "- Fruit\n  - Apple\n  - Pear\n- Bread"
FLAT = "- Fruit\n  - Apple\n- Pear\n- Bread"                                  # Pear one level up
TABLE = "| Day | Train |\n|---|---|\n| Mon | 10:00 |\n| Tue | 11:00 |"
FOLDED = "| Day | Train |\n|---|---|\n| Mon | 10:00 | | Tue | 11:00 |"           # two rows folded onto one line
LINES = "Gate 4\nTerminal 2\nBoarding 9:40"
ONE_LINE = "Gate 4 Terminal 2 Boarding 9:40"
TABS, SPACES = "make:\n\tbuild", "make:\n    build"
DIFFERENT = [(CODE, CODE_OUT), (NESTED, FLAT), (TABLE, FOLDED), (LINES, ONE_LINE), (TABS, SPACES)]
BETWEEN = ["\n\n", "<message_break/>", "\n \n", "\n"]
OPENER = "Here it is."


def text(t: str) -> dict:
    return {"type": "text", "text": t}


def chunks(t: str, size: int = 8) -> list[dict]:
    return [text(t[i:i + size]) for i in range(0, len(t), size)]


def shown(out: list[dict]) -> str:
    return "".join(str(e.get("text", "")) for e in out if e.get("type") == "text")


def form(text: str) -> str:
    return repeats.form(text)   # looked up at the call: main has none, so there each test fails on its own


def chat_only(*passes):
    """The model's passes of the reply, in order; the server's own side calls (a task's name, a check of the reply: purpose not
    "chat", as test_agy_replay.py tells them apart) get nothing."""
    it = iter(passes)

    async def fn(provider, request, **kw):
        if request.purpose != "chat":
            yield Done("stop")
            return
        for ev in next(it):
            yield ev
    return fn


def fed(*events: dict) -> tuple[RepeatGuard, list[dict]]:
    g, out = RepeatGuard(), []
    for ev in events:
        out += g.feed(dict(ev))
    return g, out


# ------------------------------------------------------------------------------------------- C: line structure is content
@pytest.mark.parametrize("first, later", [*DIFFERENT, *[(b, a) for a, b in DIFFERENT]])
def test_texts_that_differ_in_line_breaks_or_indentation_are_both_kept(first, later):
    for brk in BETWEEN:
        said = first + brk + later
        assert collapse_repeat(said) == said, brk
        assert collapse_repeat(OPENER + "\n\n" + said) == OPENER + "\n\n" + said, brk
        assert rows(said, split=False) == [said], brk
    assert rows(first, later) == [first, later]
    for size in (1, 8, 40):
        assert streamed(first, later, size) == (first + later, ""), size
        more = later + "\n\nThat is all."                                    # no copy is cut from its start either
        assert streamed(first, more, size) == (first + more, ""), size


SAME = [("Your train leaves at 10:00.<message_break/>Bring the ticket.", "Your train leaves at 10:00.\n\nBring the ticket."),
        (CODE, CODE.replace("\n", "  \n")),                                 # white space at line ends
        ("Gate 4.\n\nTerminal 2.", "Gate 4.\n\n\n\nTerminal 2."),          # several blank lines are one
        ("Gate 4.\n\nTerminal 2.", "Gate 4.\n   \nTerminal 2."),           # a blank line with spaces on it
        (NESTED, "\n\n" + NESTED + "\n\n"),                                # blank lines at the start and the end
        ("Gate 4.<message_break/>  Terminal 2.", "Gate 4.\n\nTerminal 2.")]   # a bubble starts trimmed (the apps trim each bubble)


@pytest.mark.parametrize("first, later", [*SAME, *[(b, a) for a, b in SAME]])
def test_a_bubble_break_a_blank_line_and_white_space_at_line_ends_are_the_same(first, later):
    for brk in BETWEEN[:3]:
        assert collapse_repeat(first + brk + later) == first.rstrip(), brk
        assert collapse_repeat(OPENER + "\n\n" + first + brk + later) == OPENER + "\n\n" + first.rstrip(), brk
    assert streamed(first, later) == (first, later)                         # the whole earlier run again: left out


def test_the_form_keeps_every_character_but_white_space_and_bubble_breaks():
    rnd = random.Random(3)
    for _ in range(3000):
        t = "".join(rnd.choice(ATOMS) + rnd.choice(WS) for _ in range(rnd.randrange(0, 12)))
        f = form(t)
        assert "".join(f.split()) == "".join(repeats._spaced(t).split()), t      # every word, in order
        assert f == f.strip("\n") and "\n\n\n" not in f and all(line == line.rstrip() for line in f.split("\n")), t
        assert form(re.sub(r"<message_break\s*/?>\s*", "\n\n", t)) == f, t   # a bubble break (and the white space after it) is a blank line


def test_nothing_that_differs_in_its_form_is_ever_taken_out():
    rnd = random.Random(11)
    cut = 0
    for _ in range(3000):
        x = phrase(rnd, rnd.randrange(1, 8))
        for said in (x + rnd.choice(WS + [""]) + x, x + rnd.choice(WS) + variant(rnd, x), OPENER + "\n\n" + x + rnd.choice(WS) + x):
            kept = collapse_repeat(said)
            if kept != said:
                cut += 1
                gone = said[len(kept):]
                assert said.startswith(kept) and form(gone) and form(kept).endswith(form(gone)), (said, kept)
    assert cut > 1000


def test_marks_alone_written_twice_are_kept():
    for said in ("----", "****", "!!", "Hello.\n\n----", "Rules:\n\n--\n\n--", "**\n\n**"):
        assert collapse_repeat(said) == said                                 # "----" is a rule, not "--" said twice
    assert streamed("---", "\n\n---") == ("---\n\n---", "")                  # a mark between two steps: shown each time
    assert collapse_repeat("Done.Done.") == "Done." and collapse_repeat("ok\n\nok") == "ok"   # words said twice still go


def test_emoji_alone_written_twice_is_kept():
    for said in ("😀😀", "👍👍👍👍", "😀\n\n😀", "Hello.\n\n🎉🎉"):
        assert collapse_repeat(said) == said                                 # no letter or digit: a mark written out, not words said twice
    assert streamed("👍", "\n\n👍") == ("👍\n\n👍", "")                      # an emoji between two steps: shown each time


def test_punctuation_alone_written_twice_is_kept():
    for said in ("?!?!", "...", "......", "?\n\n?", "Done.\n\n!!"):
        assert collapse_repeat(said) == said
    assert streamed("?!", "\n\n?!") == ("?!\n\n?!", "")                      # punctuation between two steps: shown each time


# ------------------------------------------------------------------------------------------- E: a copy right before a tool step
LOOK = "Let me look at the timetable for Monday."
LAST = "The last train leaves at 23:40."


def test_the_same_run_written_again_right_before_a_tool_step_is_shown_once():
    g, out = fed(text(LOOK), *STEP, *chunks("\n\n" + LOOK), *STEP, *chunks(LAST), {"type": "done"})
    assert shown(out) == LOOK + LAST and g.end() == "\n\n" + LOOK
    g, out = fed(text("Rooms left: 12"), *STEP, *chunks("Rooms left: 1", 3), *STEP, text("Booked."), {"type": "done"})
    assert shown(out) == "Rooms left: 12Rooms left: 1Booked."             # only the start of an earlier run: shown
    g, out = fed(text(LOOK), *STEP, *chunks(LOOK + "\n\nMonday is a holiday."), *STEP, text(LAST), {"type": "done"})
    assert shown(out) == LOOK + "\n\nMonday is a holiday." + LAST          # a copy with more after it: the copy goes


async def test_a_reply_that_writes_its_run_again_before_a_second_tool_step_stores_it_once(tmp_path):
    async def lookup(args):
        return "found"
    fn = chat_only([TextDelta(LOOK), ToolCall("c1", "lookup", "{}"), Done("tool_calls")],
                  [TextDelta(LOOK), ToolCall("c2", "lookup", '{"page": 2}'), Done("tool_calls")],
                  [TextDelta(LAST), Done("stop")])
    app = create_app(settings(db_path=str(tmp_path / "a.db"), browser_worker=False),
                     tools=[Tool("lookup", "lookup", {"type": "object"}, lookup)], stream_fn=fn)
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        tid = (await c.post("/api/turns", json={"text": "when does the last train leave?"})).json()["id"]
        events = await follow(c, tid)
        stored = [m["content"] for m in (await c.get("/api/messages")).json() if m["role"] == "assistant"]
    assert [e["type"] for e in events].count("tool_started") == 2          # both passes ran
    assert shown(events).count(LOOK) == 1 and LAST in shown(events)
    assert "".join(stored).count(LOOK) == 1 and LAST in "".join(stored)


# ------------------------------------------------------------------------------------------- F: a stop passes on what is held
def test_a_stop_passes_on_what_is_held_unless_it_is_a_whole_earlier_run_again():
    g, out = fed(text("Rooms left: 12"), *STEP, *chunks("Rooms left: 1", 4))
    assert shown(out) == "Rooms left: 12"                                  # held: still the start of the earlier run
    assert shown(g.stop()) == "Rooms left: 1" and g.end() == ""
    g, out = fed(text("Rooms left: 12"), *STEP, *chunks("\nRooms left: 12", 4))
    assert g.stop() == [] and g.end() == "\nRooms left: 12"                # the whole earlier run again: left out
    g, out = fed(text("Rooms left: 12"), *STEP)
    assert g.stop() == [] and g.end() == ""


async def test_a_stopped_reply_still_shows_and_stores_the_text_held_after_a_tool_step(tmp_path):
    written, calls = asyncio.Event(), []

    async def lookup(args):
        return "found"

    async def fn(provider, request, **kw):
        if request.purpose != "chat":                                        # the server's own side calls: nothing
            yield Done("stop")
            return
        calls.append(request)
        if len(calls) == 1:
            for ev in (TextDelta("Rooms left: 12 tonight."), ToolCall("c1", "lookup", "{}"), Done("tool_calls")):
                yield ev
            return
        yield TextDelta("Rooms left: 1 ")                                     # ends with a space: no word is still being written
        written.set()
        await asyncio.Event().wait()                                         # still writing when the owner stops the reply
    app = create_app(settings(db_path=str(tmp_path / "a.db"), browser_worker=False),
                     tools=[Tool("lookup", "lookup", {"type": "object"}, lookup)], stream_fn=fn)
    async with Running(app) as srv, httpx.AsyncClient(base_url=srv.url, headers=AUTH) as c:
        tid = (await c.post("/api/turns", json={"text": "how many rooms are left?"})).json()["id"]
        await written.wait()
        await c.delete(f"/api/turns/{tid}")                                 # the owner stops the reply
        events = await follow(c, tid)
        stored = [m["content"] for m in (await c.get("/api/messages")).json() if m["role"] == "assistant"]
    assert [e["type"] for e in events].count("tool_started") == 1 and len(calls) == 2
    assert shown(events).endswith("Rooms left: 1 ") and shown(events).count("Rooms left: 1") == 2
    assert stored and stored[-1].strip() == "Rooms left: 1"                  # a stopped reply keeps what came after its last step


# ------------------------------------------------------------------------------------------- the plain references
ATOMS = ["mail", "box", "1.", "2.", "**", "-", "오늘", "a", "b", "<", "x<y", "10:00", "not", "if ok:", "run()", "done()", "|", ",",
         "Hi,", "_"]
WS = [" ", "  ", "\n", "\n\n", "\n    ", "\n  ", "  \n", "\t", "\n\n\n", "<message_break/>", "<message_break />", "<message_break>",
      " <message_break/>\n"]


def phrase(rnd, n):
    return "".join(rnd.choice(ATOMS) + (rnd.choice(WS) if rnd.random() < .5 else " ") for _ in range(n)).rstrip(" ")


def variant(rnd, seg):
    """seg again: the same, with more, other line breaks or indentation, other words, cut short, a break half written or left
    open over white space, a lone "<", blank lines around it."""
    k = rnd.randrange(10)
    if k == 0:
        return seg
    if k == 1:
        return seg + rnd.choice(WS) + phrase(rnd, 4)
    if k == 2:
        return seg.replace(" ", rnd.choice(WS), 2)
    if k == 3:
        return seg.replace("\n", "\n  ", 1)
    if k == 4:
        return phrase(rnd, rnd.randrange(1, 12))
    if k == 5:
        return seg[:rnd.randrange(0, len(seg) + 1)]
    if k == 6:
        return seg[:len(seg) // 2] + "<message_br" + seg[len(seg) // 2:]
    if k == 7:
        return seg + " < x"
    if k == 8:
        return "\n\n" + seg + rnd.choice(["", "  ", "\n"])
    return seg + "<message_break" + " " * rnd.randrange(0, 30) + rnd.choice(["/>", ">", "x", "", "/", " /x"]) + phrase(rnd, 2)


def plain_collapse(text):
    """collapse_repeat the plain way: at each paragraph start of the form, every split into a copy, white space, the same copy."""
    raw = text or ""
    whole = form(raw)
    if not whole:
        return text
    n = len(whole)
    for s in [0] + [m.end() for m in re.finditer("\n\n", whole)]:
        for a in range(s + 1, n):
            if whole[a - 1].isspace():
                continue
            b = a
            while b < n and whole[b].isspace():
                b += 1
            if b == n:
                continue
            if b == a:
                if whole[a - 1].isalnum() and whole[a].isalnum():
                    continue
                c = a
            else:
                c = a + whole[a:b].rfind("\n") + 1 if "\n" in whole[a:b] else b
            if whole[s:a] == whole[c:] and any(ch.isalnum() for ch in whole[s:a]):
                k = next(k for k in range(len(raw) + 1) if form(raw[:k]) == whole[:a])
                return raw[:k].rstrip()
    return text


class PlainGuard:
    """What RepeatGuard does, written the plain way: the whole held text put in its form again at every chunk, every earlier run
    compared whole."""

    def __init__(self):
        self.segments, self.current, self.held, self.holding, self.dropped = [], [], [], False, ""

    def _text(self):
        return "".join(i.get("text", "") for i in self.held)

    def _release(self):
        raw, out = self._text(), self.held
        whole = form(raw)
        for seg in sorted(set(self.segments), key=len, reverse=True):
            if sum(ch.isalnum() for ch in seg) < repeats.MIN_COPY or len(whole) <= len(seg) or not whole.startswith(seg):
                continue
            cut = next((k for k in range(1, len(raw) + 1) if form(raw[:k]) == seg), None)
            rest = raw[cut:] if cut is not None else ""
            if cut is None or not (rest[:1].isspace() or rest.startswith("<") or not seg[-1:].isalnum()):
                continue
            out = [{**self.held[0], "text": rest}] if rest.strip() else []
            break
        self.held, self.holding = [], False
        self.current += [i.get("text", "") for i in out]
        return out

    def _let_go(self):
        full = form(self._text())
        if full and (full not in self.segments or not any(ch.isalnum() for ch in full)):
            return self._release()
        self.dropped += self._text()
        self.held, self.holding = [], False
        return []

    def feed(self, item):
        kind = item.get("type")
        if kind == "text":
            if self.holding:
                self.held.append(item)
                t = self._text()
                at = t.rfind("<")
                if at >= 0 and ("<message_break".startswith(t[at:]) or re.fullmatch(r"<message_break\s*/?", t[at:])):
                    t = t[:at]                                               # a bubble break still being written
                buf = form(t)
                return [] if any(seg.startswith(buf) for seg in self.segments) else self._release()
            self.current.append(str(item.get("text", "")))
            return [item]
        if kind == "tool_started":
            out = self._let_go() if self.held else []
            run = form("".join(self.current))
            if run:
                self.segments.append(run)
            self.current, self.holding = [], bool(self.segments)
            return [*out, item]
        if kind in ("done", "error", "step_limit"):
            out = self._let_go() if self.held else []
            self.end()
            return [*out, item]
        return [item]

    def stop(self):
        out = self._let_go() if self.held else []
        self.holding = False
        return out

    def end(self):
        if self.held:
            self.dropped += self._text()
            self.held = []
        self.holding = False
        return self.dropped


def streams(seed: int, count: int):
    rnd = random.Random(seed)
    for _ in range(count):
        events, runs = [], []
        for _ in range(rnd.randrange(1, 4)):
            run = phrase(rnd, rnd.randrange(1, 14)) if not runs or rnd.random() < .6 else variant(rnd, rnd.choice(runs))
            runs.append(run)
            events += [text(run[i:i + 9]) for i in range(0, len(run), 9)] or [text("")]
            events += [{"type": "tool_started", "name": "web_search"}, {"type": "tool_result"}]
        for _ in range(rnd.randrange(1, 3)):
            later, at = variant(rnd, rnd.choice(runs)), 0
            while at < len(later):
                n = rnd.randrange(1, 15)
                events.append(text(later[at:at + n]))
                at += n
            if rnd.random() < .4:
                events.append({"type": "tool_started", "name": "web_search"})
        yield events, rnd.choice(["done", "error", "step_limit", "stop"])


def test_the_guard_passes_on_what_the_plain_guard_passes_on_every_stream():
    held = left_out = 0
    for events, end in streams(5, 1500):
        guard, plain = RepeatGuard(), PlainGuard()
        for ev in events:
            got = guard.feed(dict(ev))
            assert got == plain.feed(dict(ev)), events
            held += not got
        if end == "stop":
            assert guard.stop() == plain.stop(), events
        else:
            assert guard.feed({"type": end}) == plain.feed({"type": end}), events
        assert guard.end() == plain.end(), events
        left_out += bool(plain.dropped)
    assert held > 5000 and left_out > 300                                    # the corpus holds holds and whole copies


def test_collapse_repeat_takes_out_what_the_plain_collapse_takes_out():
    rnd = random.Random(9)
    cut = 0
    for _ in range(1500):
        x = phrase(rnd, rnd.randrange(1, 8))
        for said in (x + rnd.choice(WS + [""]) + x, x + rnd.choice(WS) + variant(rnd, x),
                     OPENER + rnd.choice(["\n\n", "<message_break/>"]) + x + rnd.choice(WS) + x, phrase(rnd, 6)):
            got = collapse_repeat(said)
            assert got == plain_collapse(said), said
            cut += got != said
    assert cut > 1500


# ------------------------------------------------------------------------------------------- A, B: work, counted, never timed
class Work:
    """The work of the code under it: Python lines run in repeats.py, characters its patterns are run over, and the bytes built
    while one event (or one call) is read, summed."""

    def __init__(self):
        self.steps = self.scanned = self.built = 0
        self.patterns = {n: v for n, v in vars(repeats).items() if isinstance(v, re.Pattern)}

    def _line(self, frame, event, arg):
        if event == "line":
            self.steps += 1
        return self._line

    def _call(self, frame, event, arg):
        return self._line if frame.f_code.co_filename == repeats.__file__ else None

    def run(self, fn):
        for name, p in self.patterns.items():
            setattr(repeats, name, Scanned(p, self))
        tracemalloc.start()
        try:
            before = tracemalloc.get_traced_memory()[0]
            tracemalloc.reset_peak()
            sys.settrace(self._call)
            try:
                return fn()
            finally:
                sys.settrace(None)
                self.built += tracemalloc.get_traced_memory()[1] - before
        finally:
            tracemalloc.stop()
            for name, p in self.patterns.items():
                setattr(repeats, name, p)

    def stream(self, events):
        g = RepeatGuard()
        for ev in events:
            self.run(lambda: g.feed(ev))
        return self


class Scanned:
    def __init__(self, pattern, work):
        self.pattern, self.work = pattern, work

    def __getattr__(self, name):
        real = getattr(self.pattern, name)
        if name.startswith("_") or not callable(real):
            return real

        def counted(*args, **kw):
            s, pos = (args[1], 0) if name in ("sub", "subn") else (args[0], args[1] if len(args) > 1 else kw.get("pos", 0))
            self.work.scanned += max(len(s) - pos, 0) if isinstance(s, str) else 0
            return real(*args, **kw)
        return counted


def linear(small: Work, large: Work, times: int) -> None:
    for what in ("steps", "scanned", "built"):
        a, b = getattr(small, what), getattr(large, what)
        assert b <= times * a + a // 2, (what, a, b)                         # `times` the input, about `times` the work


def tool_steps(count: int, runs: str) -> list[dict]:
    """`count` runs of text, a tool step after each: with the same opening, with different openings, or each one starting with
    the one before it, word for word (the copy is taken out, the rest is said)."""
    def page(i):
        return f"Page {i:04d} is read, and it lists the next results."
    events = []
    for i in range(count):
        run = {"same opening": f"Let me check the next page of results, page {i:04d}, and compare it with the last one.",
               "different openings": f"{i:04d} " + "x" * 194,
               "starts with the one before": (page(i - 1) + " " if i else "") + page(i)}[runs]
        events += [*chunks(run), {"type": "tool_started", "name": "web_search"}, {"type": "tool_result"}]
    return events + [{"type": "done"}]


@pytest.mark.parametrize("runs", ["same opening", "different openings", "starts with the one before"])
def test_many_tool_steps_cost_by_their_number_never_its_square(runs):
    linear(Work().stream(tool_steps(100, runs)), Work().stream(tool_steps(400, runs)), 4)
    g, out = fed(*tool_steps(5, runs))
    assert shown(out).count("Page 0003") <= 1                                # a run said again at the start of the next: once


def open_break(spaces: int) -> list[dict]:
    later = "<message_break" + " " * spaces + " more text"
    return [text("Price list:"), *STEP, *[text(later[i:i + 64]) for i in range(0, len(later), 64)], {"type": "done"}]


def test_a_bubble_break_left_open_over_long_white_space_is_read_once():
    linear(Work().stream(open_break(16000)), Work().stream(open_break(64000)), 4)
    g, out = fed(*open_break(64000))
    assert shown(out) == "Price list:<message_break" + " " * 64000 + " more text"   # no break after all: all of it is said


def test_the_white_space_between_two_copies_is_read_once_whatever_the_paragraphs():
    def said(p):
        return "x\n\n" * p + "b" + " " * (50 * p) + "c"
    small, large = Work(), Work()
    small.run(lambda: collapse_repeat(said(2000)))
    large.run(lambda: collapse_repeat(said(8000)))
    linear(small, large, 4)
