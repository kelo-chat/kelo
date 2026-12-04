"""Only the very same words said again are taken out of a reply (scripted-decisions audit 2026-12-02, A1). A correction, a changed
number or time, an added "not", or the same message in other words is kept, in the stored reply and in the stream; an exact copy
(in its form: bubble breaks, white space at line ends and extra blank lines aside; test_repeat_exact_2.py) is still one copy,
as main stored it. The work is counted in steps (Python lines run in
repeats.py), never timed: it grows with the text's length. Synthetic sentences only."""

import ast
import random
import re
import sys
from difflib import SequenceMatcher
from pathlib import Path

import pytest

from assistant import repeats
from assistant.repeats import RepeatGuard, collapse_repeat, norm
from assistant.reply_text import ReplyText

FLIGHT = "Your flight leaves at 10:00 from gate 4 in terminal 2, so please be at the airport early and bring your passport."
CORRECTED = "Correction: your flight leaves at 11:00 from gate 4 in terminal 2, so please be at the airport early and bring your passport."
TABLETS = "Take 1 tablet after breakfast and 1 tablet after dinner, with a full glass of water, for the next five days."
PARCEL = "The parcel comes today between 14:00 and 16:00, so someone needs to be at home to sign for it."
BREAKS = ["\n\n", " ", "<message_break/>", "\n \n"]
STEP = [{"type": "tool_started", "name": "web_search", "id": "t1"}, {"type": "tool_result", "id": "t1", "output": "found"}]


def streamed(first: str, later: str, size: int = 8, end: str = "done") -> tuple[str, str]:
    """What the guard passes on for `first`, a tool step, then `later` in chunks of `size`; and what it left out."""
    guard, out = RepeatGuard(), []
    events = [{"type": "text", "text": first}, *STEP, *[{"type": "text", "text": later[i:i + size]} for i in range(0, len(later), size)],
              {"type": end}]
    for ev in events:
        out += guard.feed(ev)
    return "".join(str(e.get("text", "")) for e in out if e.get("type") == "text"), guard.dropped


def rows(*texts: str, split: bool = True) -> list[str]:
    """What the conversation stores (ReplyText.rows, main's call site) for these texts, a shown tool step between each two."""
    r = ReplyText()
    for i, t in enumerate(texts):
        if i:
            r.feed({"type": "tool_started", "name": "web_search", "id": f"t{i}"})
            r.feed({"type": "tool_result", "id": f"t{i}", "output": "found"})
        r.feed({"type": "text", "text": t})
    r.feed({"type": "done"})
    return r.rows(split)


def pairs_that_differ() -> list[tuple[str, str]]:
    """(message, the message said again with one thing changed): a correction, a time, a number, a negation."""
    return [
        (FLIGHT, CORRECTED),
        (FLIGHT, FLIGHT.replace("10:00", "11:00")),
        (TABLETS, TABLETS.replace("Take 1 tablet", "Take 2 tablets")),
        (TABLETS, TABLETS.replace("five", "seven")),
        (PARCEL, PARCEL.replace("needs to be", "does not need to be")),
        ("Leaves at 10:00.", "Correction: leaves at 11:00."),
    ]


@pytest.mark.parametrize("brk", BREAKS)
def test_a_correction_said_after_the_message_is_stored_with_it(brk):
    for first, later in pairs_that_differ():
        said = first + brk + later
        assert collapse_repeat(said) == said, (first, later)
        assert rows(said, split=False) == [said]
        assert rows(first, later) == [first, later]                                   # one row per shown part


def test_a_correction_after_a_tool_step_is_passed_on_while_it_streams():
    for first, later in pairs_that_differ():
        for size in (1, 8, 40):
            passed, left_out = streamed(first, later, size)
            assert passed == first + later and not left_out, (first, later, size)


def test_the_start_of_an_earlier_run_that_ends_differently_is_passed_on():
    for end in ("done", "error", "step_limit"):
        assert streamed("Rooms left: 12", "Rooms left: 1", 3, end) == ("Rooms left: 12Rooms left: 1", "")
    assert streamed("You can pick Friday or Saturday", "You can pick Friday", 5) == (
        "You can pick Friday or SaturdayYou can pick Friday", "")


def test_text_after_a_lone_angle_bracket_is_compared_and_passed_on():
    assert streamed("Price list:", "Price list: < 5 left", 40) == ("Price list: < 5 left", "")   # the copy goes, "< 5 left" is said
    assert streamed("Price list:", "Price list: <message_br", 40) == ("Price list: <message_br", "")   # cut short: shown, the copy goes


def test_the_same_message_in_other_words_is_kept():
    other = FLIGHT.replace("so please be", "so be").replace("bring your passport", "have your passport with you")
    assert collapse_repeat(FLIGHT + "\n\n" + other) == FLIGHT + "\n\n" + other
    assert streamed(FLIGHT, other) == (FLIGHT + other, "")


@pytest.mark.parametrize("brk", ["\n\n", "\n \n", " ", ""])
def test_an_exact_copy_is_still_one_copy(brk):
    for first in (FLIGHT, CORRECTED, TABLETS, PARCEL):
        assert collapse_repeat(first + brk + first) == first
        assert rows(first, first) == [first]
    passed, left_out = streamed(FLIGHT, "\n\n" + FLIGHT + "  \n")
    assert passed == FLIGHT and left_out == "\n\n" + FLIGHT + "  \n"                 # the whole earlier run again: left out
    spaced = "\n" + FLIGHT.replace(" ", "  ", 4)                                  # other spaces inside the line: another text
    assert streamed(FLIGHT, spaced) == (FLIGHT + spaced, "")


OPENER = "Let me check the timetable for you."


@pytest.mark.parametrize("brk", ["\n\n", "<message_break/>"])
def test_an_exact_copy_of_the_answer_after_an_opener_is_still_one_copy(brk):
    for first in (FLIGHT, CORRECTED, TABLETS, PARCEL):
        assert collapse_repeat(OPENER + brk + first + brk + first) == OPENER + brk + first
        assert rows(OPENER, first + brk + first) == [OPENER, first]


def test_a_correction_after_an_opener_and_the_answer_is_kept():
    for first, later in pairs_that_differ():
        for brk in BREAKS:
            said = OPENER + "\n\n" + first + brk + later
            assert collapse_repeat(said) == said, (first, later, brk)
    assert collapse_repeat(OPENER + "\n\n" + FLIGHT + "\n\n" + FLIGHT + "\n\n" + FLIGHT) == OPENER + "\n\n" + FLIGHT + "\n\n" + FLIGHT


def test_a_copy_that_goes_on_with_a_short_new_line_passes_the_new_line_on():
    assert streamed(FLIGHT, FLIGHT + "\n\nGate 4 is open now.") == (FLIGHT + "\n\nGate 4 is open now.", "")


def test_an_exact_copy_after_a_bubble_break_is_one_copy_and_one_with_other_line_breaks_is_kept():
    for first in (FLIGHT, CORRECTED, TABLETS, PARCEL):
        for brk in BREAKS + [""]:
            other = first + brk + first.replace(" ", "\n", 3) + "\n"               # the copy's words on other lines: another text
            assert collapse_repeat(other) == other
        for brk in ("\n\n", "<message_break/>  ", "\n \n", "\n"):                   # white space never shown: at the start, after a
            assert collapse_repeat("  " + first + brk + first + "  \n") == "  " + first   # bubble break, at a line's end
        assert collapse_repeat(first + "<message_break/>" + first) == first           # the break between the copies goes with the copy


def test_a_short_exact_copy_is_one_copy_too():
    for first in ("Leaves at 10:00.", "Done.", "ok"):
        for brk in BREAKS:
            assert collapse_repeat(first + brk + first) == first
    assert collapse_repeat("Done.Done.") == "Done."                                   # the copy starts after a mark: a word starts there


def test_a_doubling_inside_a_word_or_a_third_copy_is_kept():
    for said in ("2020", "haha", "4040 4040 4040", FLIGHT + " " + FLIGHT + " " + FLIGHT):
        assert collapse_repeat(said) == said


def corpus() -> list[str]:
    rnd = random.Random(7)
    atoms = ["ha", "a", "x y", " ", "\n", "\n\n", "<message_break/>", "<message_br", "1.", "**", "받은", "Done.", "10:00", "11:00",
             "not", ".", ","]
    texts = []
    for _ in range(3000):
        x = "".join(rnd.choice(atoms) for _ in range(rnd.randint(1, 12)))
        sep = rnd.choice(["", " ", "\n\n", "<message_break/>", "\n \n"])
        y = list(x)
        y[rnd.randrange(len(y))] = rnd.choice("0123456789xz.")
        texts += [x + sep + x, x + sep + "".join(y), x + sep + x + sep + x, x, x + "\n\n" + "".join(y) + sep + "".join(y)]
    return texts


def test_only_words_that_are_exactly_the_end_of_what_is_kept_are_ever_taken_out():
    cut = 0
    for said in corpus():
        kept = collapse_repeat(said)
        if kept != said:
            cut += 1
            assert said.startswith(kept) and norm(said[len(kept):]) and norm(kept).endswith(norm(said[len(kept):])), (said, kept)
    assert cut   # the corpus holds exact copies


def test_the_repeat_code_has_no_likeness_score():
    tree = ast.parse(Path(repeats.__file__).read_text(encoding="utf-8"))
    imported = {a.name.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
    imported |= {(n.module or "").split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
    assert "difflib" not in imported
    floats = [n.value for n in ast.walk(tree) if isinstance(n, ast.Constant) and isinstance(n.value, float)]
    assert not floats, floats
    for gone in ("SIMILAR", "HEAD", "similar", "restates"):
        assert not hasattr(repeats, gone), gone


# ------------------------------------------------------------------------------------------------------------ what main stored
def main_collapse_repeat(text: str) -> str:
    """collapse_repeat as it was on main before A1 (af5162a89, the same results as main 95839478e's, test_repeat_cost before A1),
    verbatim, with its likeness helpers: the reference for exact copies only."""
    def norm_(t):
        return re.sub(r"\s+", " ", re.sub(r"<message_break\s*/?>", " ", t or "")).strip()

    def similar(a, b):
        return SequenceMatcher(None, a, b, autojunk=False).ratio()

    def paragraphs(t):
        return [p for p in (norm_(x) for x in re.split(r"\n\s*\n|<message_break\s*/?>", t or "")) if p]

    def contained(a, b):
        short, long = sorted((a, b), key=len)
        if len(short) < 24:
            return similar(a, b)
        return sum(block.size for block in SequenceMatcher(None, short, long, autojunk=False).get_matching_blocks()) / len(short)

    def restates(later, earlier):
        later_paras, earlier_paras = paragraphs(later), paragraphs(earlier)
        total = sum(len(p) for p in later_paras)
        if not later_paras or not earlier_paras or total < 48:
            return False
        best = [max(contained(p, q) for q in earlier_paras) for p in later_paras]
        same = sum(len(p) for p, b in zip(later_paras, best) if b >= 0.8)
        return same * 2 >= total or (best[0] >= 0.6 and best[-1] >= 0.8)

    raw = text or ""
    head = norm_(raw)[:24]
    if len(norm_(raw)) < 48:
        return text
    probe = raw.lstrip()[:12]
    at = raw.find(probe, len(raw) - len(raw.lstrip()) + 1)
    while at > 0:
        first, second = norm_(raw[:at]), norm_(raw[at:])
        if first.startswith(head[:12]) and len(second) >= 0.6 * len(first) and similar(first, second) >= 0.8:
            return raw[:at].rstrip()
        at = raw.find(probe, at + 1)
    for brk in re.finditer(r"\n\s*\n|<message_break\s*/?>", raw):
        if restates(raw[brk.end():], raw[:brk.start()]):
            return raw[:brk.start()].rstrip()
    return text


def exact_cases():
    """(said, what one copy is): an opener or none, a message of one or two paragraphs, then the same message again."""
    rnd = random.Random(21)
    words = ("mail box read new old send reply date range sender subject archive find today later week folder label draft spam "
             "calendar meeting invite moved note list price order track store 10:00 11:00 not 받은 메일 1. **").split()

    def sentence(n):
        return " ".join(rnd.choice(words) for _ in range(n)).capitalize() + "."
    for _ in range(3000):
        x = sentence(rnd.randrange(1, 40))
        if rnd.random() < .5:
            x += rnd.choice(["\n\n", "<message_break/>", " "]) + sentence(rnd.randrange(1, 20))
        opener = rnd.choice(["", "", "Let me check that for you." + rnd.choice(["\n\n", "<message_break/>"])])
        yield opener + x + rnd.choice(["\n\n", "<message_break/>", "\n \n", " ", "\n"]) + x, opener + x


def test_an_exact_copy_is_stored_as_main_stored_it_where_main_kept_one_whole_copy():
    same = 0
    for said, one in exact_cases():
        kept = collapse_repeat(said)
        assert kept == one, (said, kept)                                             # always one whole copy
        before = main_collapse_repeat(said)
        if norm(before) == norm(one):                                                # main also kept one whole copy
            assert kept == re.sub(r"(?:\s|<message_break\s*/?>)+$", "", before), (said, before)   # main left a break at the end
            same += 1
    assert same > 2000


def test_where_main_cut_into_the_first_copy_the_first_copy_is_now_kept_whole():
    x = "Your flight leaves at 10:00 from gate 4 in terminal 2.\n\nBring your passport."
    said = "Let me check that for you.\n\n" + x + "\n\n" + x
    assert main_collapse_repeat(said) == "Let me check that for you.\n\nYour flight leaves at 10:00 from gate 4 in terminal 2."
    assert collapse_repeat(said) == "Let me check that for you.\n\n" + x


# ------------------------------------------------------------------------------------------------------------ the guard, exactly
class PlainGuard:
    """What RepeatGuard does, written the plain way (the whole held text put in its form again at every chunk): the reference."""

    def __init__(self):
        self.segments, self.current, self.held, self.holding, self.dropped = [], [], [], False, ""

    def _text(self):
        return "".join(i.get("text", "") for i in self.held)

    def _release(self):
        raw, out = self._text(), self.held
        whole = repeats.form(raw)
        for seg in sorted(self.segments, key=len, reverse=True):
            if sum(ch.isalnum() for ch in seg) < repeats.MIN_COPY or len(whole) <= len(seg) or not whole.startswith(seg):
                continue
            cut = next((k for k in range(1, len(raw) + 1) if repeats.form(raw[:k]) == seg), None)
            if cut is None:
                continue
            rest = raw[cut:]
            if not (rest[:1].isspace() or rest.startswith("<") or not seg[-1:].isalnum()):
                continue
            out = [{**self.held[0], "text": rest}] if rest.strip() else []
            break
        self.held, self.holding = [], False
        self.current += [i.get("text", "") for i in out]
        return out

    def feed(self, item):
        kind = item.get("type")
        if kind == "text":
            if self.holding:
                self.held.append(item)
                text = self._text()
                at = text.rfind("<")
                if at >= 0 and ("<message_break".startswith(text[at:]) or re.fullmatch(r"<message_break\s*/?", text[at:])):
                    text = text[:at]                                                 # a bubble break still being written
                buf = repeats.form(text)
                return [] if any(seg.startswith(buf) for seg in self.segments) else self._release()
            self.current.append(str(item.get("text", "")))
            return [item]
        if kind == "tool_started":
            out = self._let_go() if self.held else []                            # a whole earlier run again: left out here too
            run = repeats.form("".join(self.current))
            if run:
                self.segments.append(run)
            self.current, self.holding = [], bool(self.segments)
            return [*out, item]
        if kind in ("done", "error", "step_limit"):
            out = self._let_go() if self.held else []
            self.end()
            return [*out, item]
        return [item]

    def _let_go(self):
        full = repeats.form(self._text())
        if full and (full not in self.segments or not any(ch.isalnum() for ch in full)):
            return self._release()
        self.dropped += self._text()
        self.held, self.holding = [], False
        return []

    def end(self):
        if self.held:
            self.dropped += self._text()
            self.held = []
        self.holding = False
        return self.dropped


def guard_streams(seed: int, count: int):
    rnd = random.Random(seed)
    words = ["mail", "box", "read", "1.", "2.", "**", "-", "오늘", "메일", "a", "b", "<", "x<y", "10:00", "11:00", "not"]
    breaks = ["<message_break/>", "<message_break />", "<message_break>", "\n\n", " ", "\n"]

    def sentence(n):
        return " ".join(rnd.choice(words) for _ in range(n))
    for _ in range(count):
        events, runs = [], []
        for _ in range(rnd.randrange(1, 4)):
            run = sentence(rnd.randrange(1, 30))
            if rnd.random() < .3:
                run = run.replace(" ", rnd.choice(breaks), 2)
            runs.append(run)
            events += [{"type": "text", "text": run}, {"type": "tool_started", "name": "web_search"}, {"type": "tool_result"}]
        seg, k = rnd.choice(runs), rnd.randrange(8)
        later = [seg, seg + rnd.choice(breaks) + sentence(5), seg.replace(" ", rnd.choice(breaks), 3),
                 " ".join(w if rnd.random() > .15 else rnd.choice(words) for w in seg.split(" ")), sentence(rnd.randrange(1, 20)),
                 seg[:rnd.randrange(0, len(seg) + 1)], seg[:len(seg) // 2] + "<message_br" + seg[len(seg) // 2:], seg + " < x"][k]
        at = 0
        while at < len(later):
            n = rnd.randrange(1, 15)
            events.append({"type": "text", "text": later[at:at + n]})
            at += n
        yield events + [{"type": rnd.choice(["done", "done", "error", "step_limit"])}]


def test_the_guard_passes_on_what_the_plain_guard_passes_on_every_stream():
    left_out = 0
    for events in guard_streams(7, 1500):
        plain, guard = PlainGuard(), RepeatGuard()
        for ev in events:
            assert guard.feed(dict(ev)) == plain.feed(dict(ev)), events
        assert guard.end() == plain.end()
        left_out += bool(plain.dropped)
    assert left_out > 100   # the corpus holds exact copies


# ------------------------------------------------------------------------------------------------------------ steps, not seconds
class Steps:
    """Counts the Python lines run in repeats.py; a count past its bound fails at once."""

    def __init__(self, bound: int) -> None:
        self.bound, self.count = bound, 0

    def _local(self, frame, event, arg):
        if event == "line":
            self.count += 1
            if self.count > self.bound:
                raise AssertionError(f"more than {self.bound} steps")
        return self._local

    def _global(self, frame, event, arg):
        return self._local if frame.f_code.co_filename == repeats.__file__ else None

    def run(self, fn):
        before = sys.gettrace()
        sys.settrace(self._global)
        try:
            return fn()
        finally:
            sys.settrace(before)


def counted(fn) -> int:
    steps = Steps(10 ** 9)
    steps.run(fn)
    return steps.count


@pytest.mark.parametrize("n", [4000, 16000])
def test_a_reply_that_says_the_same_words_over_and_over_takes_the_same_steps_whatever_its_length(n):
    assert counted(lambda: collapse_repeat("ha " * n)) == counted(lambda: collapse_repeat("ha " * 1000))


def test_a_long_reply_takes_steps_by_its_paragraphs_never_by_its_length_squared():
    def numbered(p):
        rnd = random.Random(3)
        return "\n\n".join(f"{i + 1}. " + " ".join(rnd.choice("abcdefgh") * 3 for _ in range(10)) for i in range(p))
    small, large = counted(lambda: collapse_repeat(numbered(100))), counted(lambda: collapse_repeat(numbered(400)))
    assert large <= 4 * small + small // 2                                          # 4 times the paragraphs, about 4 times the steps
    one = "\n".join("Your order from the store is on its way: " + "word " * 6 for _ in range(1000))
    assert counted(lambda: collapse_repeat(one)) == counted(lambda: collapse_repeat(one[:len(one) // 4]))   # one paragraph: fixed


def test_the_guard_takes_the_same_steps_per_chunk_whatever_the_length():
    def per_chunk(chars):
        first = ("word " * (chars // 5)).strip()
        events = [{"type": "text", "text": first}, {"type": "tool_started", "name": "web_search"}, {"type": "tool_result"},
                  *[{"type": "text", "text": first[i:i + 8]} for i in range(0, len(first), 8)], {"type": "done"}]
        g = RepeatGuard()
        return counted(lambda: [g.feed(ev) for ev in events]) / len(events)
    assert per_chunk(32000) <= per_chunk(3600) + 1                                  # the held text is never read again


# ------------------------------------------------------------------------------------ _copy_end: where a copy ends near a "<"
def first_cut(raw: str, seg: str):
    """The plain reference: the first k with norm(raw[:k]) == seg (cut by cut)."""
    return next((k for k in range(1, len(raw) + 1) if norm(raw[:k]) == seg), None)


def test_where_a_copy_ends_is_the_first_cut_norm_gives_even_inside_a_bubble_break():
    rnd = random.Random(5)
    atoms = ["ha", "a", "x y", " ", "\n", "<message_break/>", "<message_break />", "<message_break>", "<message_br", "<message_break",
             "<", "<m", "eak/>", "1.", "Done.", "< 5", "<message_break  /", "<message_break\n/>"]
    checked = inside = 0
    for _ in range(4000):
        raw = "".join(rnd.choice(atoms) for _ in range(rnd.randint(1, 14)))
        whole = norm(raw)
        for end in sorted({rnd.randint(1, max(1, len(whole))) for _ in range(3)}):
            seg = whole[:end]
            if not seg or seg != seg.strip():
                continue
            assert repeats._copy_end(raw, seg) == first_cut(raw, seg), (raw, seg)
            checked += 1
            inside += raw[:first_cut(raw, seg)].count("<") > raw[:first_cut(raw, seg)].count("<message_break")
    assert checked > 5000 and inside > 100                                          # many ended inside a break


@pytest.mark.parametrize("shape", ["breaks after the copy", "breaks before a piece of a break", "long text, copy ends in a <"])
def test_finding_where_a_copy_ends_near_a_bracket_takes_one_step_per_break_and_none_per_character(shape):
    def case(n):
        if shape == "breaks after the copy":
            return "Price list: <" + "<message_break/>" * n, "Price list: <", n
        if shape == "breaks before a piece of a break":
            return "<message_break/>" * n + " <message_break /x", "<message_break", n
        return "word " * n + "x <" + " more" * 100, "word " * n + "x <", 0
    small, large = case(1000), case(100000)                                         # 100 times the text
    assert repeats._copy_end(*large[:2]) is not None
    assert counted(lambda: repeats._copy_end(*small[:2])) <= small[2] + 50          # main: 16 steps per break and one per character
    assert counted(lambda: repeats._copy_end(*large[:2])) <= large[2] + 50          # (a break is turned into spaces by one step)


def test_a_long_reply_with_a_copy_ending_in_a_bracket_takes_one_step_per_break_through_the_guard():
    def run(n):
        first = "Price list: <"
        later = first + "<message_break/>" * n + " and more"
        g = RepeatGuard()
        events = [{"type": "text", "text": first}, *STEP[:1], {"type": "text", "text": later}, {"type": "done"}]
        return counted(lambda: [g.feed(ev) for ev in events])
    assert run(1000) <= 1000 + 300 and run(100000) <= 100000 + 300
