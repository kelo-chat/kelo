"""Keeping a reply from saying the same thing twice: only the very same text, never text that is merely alike.

Some models write their message, call a tool (quick_replies, await_reply, ...), then write the very same message again as their final
answer. Both runs of text belong to one reply, so the user would read it twice. What counts as "the same": the same text in its form
(form), which is what the owner sees: a bubble break is a blank line; white space that is never shown (at the start and end, around
a bubble break, at the end of a line: the apps and the stored rows trim each bubble) is set aside, and several blank lines are one.
Every other character counts, line breaks and indentation included: two code blocks or lists that differ only in indentation, or a
row folded onto one line, are different texts. A copy that differs in one letter, digit, mark, word, line break or indentation (a
corrected time, a changed number, an added "not", other words, other nesting) is not the same, and both are kept: whether two
different texts say the same thing is for the model to judge, never for a likeness score here. A copy is words: a marks-only double is never cut (what decides: code, by the definition of "words said again"; it only keeps more
text), and the same holds for emoji-only and punctuation-only doubles ("----", "**", "!?!?", two emoji): all kept. Every step below is one pass over the text (string methods), so its cost grows with the text's length,
never with its square, and with the number of runs of text only as a sorted list's search does. Two guards:

RepeatGuard   sits on a turn's event stream. After a tool call, text that is still the start of an earlier run of text of the same turn
              is held back; once it is anything else it is let through unchanged (an exact copy of an earlier run at its start, with
              more after it, is taken out first); if a run of text ends (a tool call, the end of the turn, a stop) while it is that whole
              earlier run again, it is dropped; anything else held is let through.
collapse_repeat
              the same for a whole stored message: "A X X" (the second X the very same as the first, X starting the message or a
              paragraph) becomes "A X".
"""

from __future__ import annotations

import re
from bisect import bisect_left, bisect_right, insort
from operator import itemgetter
from typing import Any

_BREAK = re.compile(r"<message_break\s*/?>")
_BREAK_ON = re.compile(r"<message_break\s*/?>\s*")    # a bubble break and the white space after it: a bubble starts trimmed
_BREAK_LAST = re.compile(r"<message_break\s*/?>\s*\Z")   # text that ends with one: white space that follows is the bubble's start
_TAG = "<message_break"
_TAG_OPEN = re.compile(r"<message_break\s*/?")
_BLANKS = re.compile(r"\n\n\n+")                     # more than one blank line in a row
_GAP = re.compile(r"\s*")
_INDENT = re.compile(r"[^\S\n]*")                   # white space within one line
_WORD = re.compile(r"[^\W_]")                        # a letter or a digit: a copy is words said again, never marks alone ("----")
_PARAGRAPH = re.compile(r"\n\n")                     # in a form: where a paragraph starts
# in a piece of held text, the places a copy of an earlier run may end: a word's end before white space or a "<", or after a mark
_COPY_END = re.compile(r"(?<=\S)(?=[\s<])|(?<=[^\w\s]|_)(?=\S)")
# letters or digits an earlier run needs before an exact copy of it is taken out of later text ("1." or "**" never is). It only ever
# keeps text. source: c8eba6d42 (2026-11-20, reply split S4); not an owner value (open).
MIN_COPY = 6


def norm(text: str) -> str:
    """The words of text, one space apart (bubble breaks are white space): where a copy ends in raw text (_copy_end)."""
    return re.sub(r"\s+", " ", _BREAK.sub(" ", text or "")).strip()


def _lines(text: str) -> str:
    """text with white space at each line's end left out and several blank lines made one."""
    return _BLANKS.sub("\n\n", "\n".join(map(str.rstrip, text.split("\n"))))


def form(text: str) -> str:
    """What two texts are compared by: what the owner sees. A bubble break is a blank line; white space that is never shown (at the
    start and end of the text, around a bubble break, at a line's end: the apps and the stored rows trim each bubble) is left out;
    several blank lines are one. Everything else is kept as written: line breaks, indentation, white space inside a line, case,
    marks."""
    return _lines(_BREAK_ON.sub("\n\n", text or "")).strip()


def _spaced(raw: str) -> str:
    """raw with every bubble break turned into as many spaces: the same length, so a place in it is the same place in raw, and its
    words (str.split) are norm's words, and form's."""
    return _BREAK.sub(lambda m: " " * len(m.group()), raw)


def _unfinished(text: str) -> int:
    """Where a bubble break still being written begins at the end of text ("<message_br"), else len(text)."""
    at = text.rfind("<")
    if at >= 0 and (_TAG.startswith(text[at:]) or _TAG_OPEN.fullmatch(text, at)):
        return at
    return len(text)


class _CutLengths:
    """len(norm(raw[:at])) and len(norm(raw[at:])) for any cut `at`, from one pass over raw. Nothing in this module uses it: it is
    the reference the tests check _copy_end against (the first cut whose norm length is seg's)."""

    def __init__(self, raw: str) -> None:
        n = len(raw)
        gap = [ch.isspace() for ch in raw]                     # norm's \s is str.isspace (the same characters)
        self.in_break = [False] * (n + 1)                      # a cut here falls inside a bubble break
        for m in _BREAK.finditer(raw):
            gap[m.start():m.end()] = [True] * (m.end() - m.start())
            for i in range(m.start() + 1, m.end()):
                self.in_break[i] = True
        self.letters = [0] * (n + 1)                           # word characters before i
        self.starts = [0] * (n + 1)                            # words that start before i
        self.ends = [0] * (n + 1)                              # words that end at or before i
        for i in range(n):
            word = not gap[i]
            self.letters[i + 1] = self.letters[i] + word
            self.starts[i + 1] = self.starts[i] + (word and (i == 0 or gap[i - 1]))
            self.ends[i + 1] = self.ends[i] + (word and (i + 1 == n or gap[i + 1]))
        self.n = n

    def at(self, cut: int) -> tuple[int, int] | None:
        """(len(norm(raw[:cut])), len(norm(raw[cut:]))), or None for a cut inside a bubble break."""
        if self.in_break[cut]:
            return None
        before = self.starts[cut]
        after = self.ends[self.n] - self.ends[cut]
        first = self.letters[cut] + before - 1 if before else 0
        second = self.letters[self.n] - self.letters[cut] + after - 1 if after else 0
        return first, second


def collapse_repeat(text: str) -> str:
    """The text with a second copy of its end taken off, else unchanged. A second copy: from the text's start or from a paragraph's
    start (after a blank line or a bubble break) to its end, the text is, in its form, the same text twice in a row with only white
    space between ("X X", "X\\nX", "X\\n\\nX") or none ("XX"), as when a model writes its message, calls a tool, and writes the very
    same message again; the first copy is kept. A copy that starts on a new line keeps its indentation and must have the first
    copy's; one that starts inside a line is read from its first character. The second copy starts where a word starts, never inside
    one ("2020" and "haha" stay whole). A later part that differs from the one before it in anything at all (one digit, a "not",
    other words, a line break, an indentation) is no copy: the text is kept whole."""
    raw = text or ""
    whole = form(raw)
    if not whole:
        return text
    size, back = len(whole), whole[::-1]
    gap = (0, 0, 0)                                            # the white space found last: [start, end) in whole, the copy's start
    for start in (0, *(m.end() for m in _PARAGRAPH.finditer(whole))):
        mid = start + (size - start) // 2                      # "X?X": the middle falls in the white space between the copies
        if whole[mid].isspace():
            if not gap[0] <= mid < gap[1]:                     # the middles only move on: each white space is read once
                left, right = size - _GAP.match(back, size - 1 - mid).end(), _GAP.match(whole, mid).end()
                line = size - _INDENT.match(back, size - right).end()   # after the gap's last line end, if it has one
                gap = (left, right, line if line > left else right)     # on a new line: its indentation is the copy's own
            first_end, second = gap[0], gap[2]
        elif (size - start) % 2 or (whole[mid - 1].isalnum() and whole[mid].isalnum()):
            continue                                           # touching copies need an even length and a word's start between
        else:
            first_end = second = mid
        if first_end <= start or first_end - start != size - second:
            continue
        if whole[start] != whole[second] or whole[first_end - 1] != whole[-1] or not whole.startswith(whole[second:], start):
            continue
        if not _WORD.search(whole, start, first_end):           # "----" or "**" is a mark written out, not a message said twice
            continue
        cut = _second_copy(raw, whole[second:], first_end != second)
        if cut is not None:
            return raw[:cut].rstrip()
    return text


def _second_copy(raw: str, copy: str, apart: bool) -> int | None:
    """Where in raw the first copy ends, when raw ends with `copy` twice (form's words; `apart`: white space between the copies);
    None when the second copy would start inside a word."""
    words = copy.split()
    spaced = _spaced(raw)
    if apart:                                                   # the last len(words) words are the second copy
        return len(spaced.rsplit(None, len(words))[0])
    end = len(spaced.rsplit(None, len(words) - 1)[0])          # the copies touch: one word ends the first and starts the second
    cut = end - len(words[0])
    return None if raw[cut - 1].isalnum() and raw[cut].isalnum() else cut


def _copy_end(raw: str, seg: str) -> int | None:
    """The first k with norm(raw[:k]) == seg, else None, for a non-empty seg that norm(raw) starts with. Two places only can be that
    k, both found without a pass over the characters: the end of seg's last word (its place in raw plus that word's length: a cut
    inside raw's word is a cut norm gives too), and, when that last word is itself a piece of a bubble break ("<message_br"), a
    cut inside a break standing between the last two words (the first such break wins, as it comes first)."""
    if not seg or seg != seg.strip():                           # norm gives neither
        return None
    words = seg.split(" ")
    spaced = _spaced(raw)
    rest = spaced.split(None, len(words) - 1)
    if len(rest) < len(words):
        return None
    for count in (2, 1):                                        # the break's piece can hold a space: "<message_break /"
        if count > len(words):
            continue
        piece = " ".join(words[-count:])
        if not (_TAG.startswith(piece) or _TAG_OPEN.fullmatch(piece)):
            continue
        first = len(words) - count                              # words before the piece
        word_at = len(spaced) - len(spaced.split(None, first)[-1])   # where the piece's first word starts in raw
        gap_at = len(spaced[:word_at].rstrip())                 # white space and breaks only, from here to word_at
        found = re.compile(re.escape(piece).replace(r"\ ", r"\s+")).search(raw, gap_at + 1 if first else 0, word_at)
        brk = _BREAK.match(raw, found.start()) if found else None
        if brk and brk.end() > found.end():                     # a break glued to the word before it adds to that word: not here
            return found.end()
    return len(spaced) - len(rest[-1]) + len(words[-1])


def _form_end(raw: str, seg: str) -> int:
    """Where in raw the text whose form is seg ends, for a non-empty seg that form(raw) starts with: form keeps every character but
    white space and bubble breaks, in order and in the same words, so it ends with seg's last word (or its start), at its place."""
    words = seg.split()
    spaced = _spaced(raw)
    rest = spaced.split(None, len(words) - 1)[-1]
    return len(spaced) - len(rest) + len(words[-1])


class RepeatGuard:
    def __init__(self) -> None:
        self.segments: list[str] = []      # earlier runs of text of this turn (form), in the order written, each ended by a tool call
        self.runs: list[str] = []          # the same runs, each once, sorted: those the held text is the start of are one range of it
        self.letters: dict[str, int] = {}  # letters or digits in each run, counted once, when it ends
        self.current: list[str] = []
        self.held: list[dict[str, Any]] = []
        self.holding = False
        self.dropped = ""
        self._hold()

    def _hold(self) -> None:
        """Start holding afresh: nothing read yet, every earlier run still possible."""
        self.size = 0                    # length of the held text's form so far, without the white space after its last word
        self.lines = 0                   # line ends in that white space (more than one: a blank line)
        self.gap: list[str] = []         # that white space after its last line end (all of it when it has none), as written
        self.trim = False                # the held text ends with a bubble break: white space that follows starts a bubble
        self.carry: list[str] = []       # the end of the held text not read yet: a bubble break still being written
        self.open = False                # the carry is "<message_break" and white space so far: only new text can end it
        self.lo, self.hi = 0, len(self.runs)   # the earlier runs the held text is still the start of: runs[lo:hi]
        self.ends: list[str] = []        # the earlier runs the held text has started with whole, shortest first

    def _close_run(self) -> None:
        run = form("".join(self.current))
        if run:
            self.segments.append(run)
            if run not in self.letters:
                self.letters[run] = sum(map(str.isalnum, run))
                insort(self.runs, run)
        self.current = []

    def _white(self, space: str) -> None:
        """White space after the last word read: kept as it came until the next word shows what it is."""
        if "\n" in space:
            self.lines += space.count("\n")
            self.gap = [space[space.rfind("\n") + 1:]]
        elif space:
            self.gap.append(space)

    def _joint(self) -> str:
        """The form of the white space before the next word: none at the start; else a blank line, a line end, or the white space
        inside a line as written, then the next line's indentation as written."""
        lead = "\n\n" if self.lines > 1 else "\n" * self.lines
        joint, self.lines, self.gap = lead + "".join(self.gap) if self.size else "", 0, []
        return joint

    def _read(self, text: str) -> None:
        """Read more held text: only what is new is put in its form and compared, at the place it takes in the earlier runs."""
        if not text:
            return
        if self.open and text.isspace():                        # the break being written goes on: nothing is decided yet
            self.carry.append(text)
            return
        if self.carry:
            text, self.carry, self.open = "".join(self.carry) + text, [], False
        stop = _unfinished(text)
        if stop < len(text):
            self.carry = [text[stop:]]
            self.open = bool(_TAG_OPEN.fullmatch(text, stop)) and not text.endswith("/")
        self._take(text[:stop])

    def _take(self, done: str) -> None:
        if self.trim:                                           # white space at a bubble's start is never shown
            done = done.lstrip()
            if not done:
                return
        self.trim = bool(_BREAK_LAST.search(done))
        spaced = _BREAK_ON.sub("\n\n", done)
        core = spaced.strip()
        if not core:
            self._white(spaced)
            return
        self._white(spaced[:len(spaced) - len(spaced.lstrip())])
        piece = self._joint() + _lines(core)
        self._white(spaced[len(spaced.rstrip()):])
        self._narrow(piece)

    def _narrow(self, piece: str) -> None:
        """Keep the earlier runs the held text is still the start of, piece by piece up to each place a copy may end there; note
        each run the held text has now started with whole."""
        base, at = self.size, 0
        self.size += len(piece)
        if self.lo == self.hi:
            return
        for end in (*(m.start() for m in _COPY_END.finditer(piece)), len(piece)):
            if end == at:
                continue
            part, key = piece[at:end], itemgetter(slice(base + at, base + end))
            self.lo = bisect_left(self.runs, part, self.lo, self.hi, key=key)
            self.hi = bisect_right(self.runs, part, self.lo, self.hi, key=key)
            at = end
            if self.lo == self.hi:
                return
            if len(self.runs[self.lo]) == base + end:          # the shortest run left is the held text so far: a whole run
                self.ends.append(self.runs[self.lo])

    def _settle(self) -> None:
        """The run of held text is over: a break still being written is plain text."""
        if self.carry:
            text, self.carry, self.open = "".join(self.carry), [], False
            self._take(text)

    def _repeats(self) -> bool:
        """Still possibly a repeat: the held text, in its form (a break still being written left out), is the start of an earlier
        run of this turn."""
        return self.lo < self.hi

    def _whole_run(self) -> bool:
        """The held text, read to its end, is a whole earlier run again (or nothing)."""
        self._settle()
        return not self.size or (self.lo < self.hi and len(self.runs[self.lo]) == self.size and self.letters[self.runs[self.lo]] > 0)

    def _release(self) -> list[dict[str, Any]]:
        out, self.held, self.holding = self._without_copy(self.held), [], False
        self.current += [i.get("text", "") for i in out]
        self._hold()
        return out

    def _let_go(self) -> list[dict[str, Any]]:
        """A run of held text ends (a tool call, the end of the turn, a stop): dropped when it is a whole earlier run again, else
        let through (it may end differently: "12" written again as "1")."""
        if not self._whole_run():
            return self._release()
        self.dropped += "".join(str(i.get("text", "")) for i in self.held)
        self.held, self.holding = [], False
        self._hold()
        return []

    def _without_copy(self, items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """The held text without an exact copy of an earlier run of this turn at its start (in its form), when more follows the
        copy: the model wrote its earlier words again and went on. A copy must end where a word ends."""
        if not self.ends:
            return items
        raw = "".join(str(i.get("text", "")) for i in items)
        whole = form(raw)
        for seg in reversed(self.ends):                         # the longest first
            if self.letters[seg] < MIN_COPY or len(whole) <= len(seg):
                continue
            after = whole[len(seg)]
            if not (after.isspace() or after == "<" or not seg[-1].isalnum()):
                continue   # the copy would end inside a word
            rest = raw[_form_end(raw, seg):]
            return [{**items[0], "text": rest}] if rest.strip() else []
        return items

    def feed(self, item: dict[str, Any]) -> list[dict[str, Any]]:
        """The events to pass on now for `item` (none while a possible repeat is held)."""
        kind = item.get("type")
        if kind == "text":
            if self.holding:
                self.held.append(item)
                self._read(str(item.get("text", "")))
                return [] if self._repeats() else self._release()
            self.current.append(str(item.get("text", "")))
            return [item]
        if kind == "tool_started":
            out = self._let_go() if self.held else []
            self._close_run()
            self.holding = bool(self.segments)
            self._hold()
            return [*out, item]
        if kind in ("done", "error", "step_limit"):
            out = self._let_go() if self.held else []
            self.end()
            return [*out, item]
        return [item]

    def stop(self) -> list[dict[str, Any]]:
        """The turn ends without done (a stop, a cancel): what is held is passed on now, unless it is a whole earlier run again."""
        out = self._let_go() if self.held else []
        self.holding = False
        return out

    def end(self) -> str:
        """The turn is over. Returns what was left out as a whole earlier run said again ("" when nothing)."""
        if self.held:                    # only when a stop was not asked first (stop() passes it on)
            self.dropped += "".join(str(i.get("text", "")) for i in self.held)
            self.held = []
        self.holding = False
        return self.dropped
