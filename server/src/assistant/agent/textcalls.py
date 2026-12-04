"""Tool calls the text-call provider (agy) wrote into its reply text.

agy is the one provider whose protocol puts tool calls in the reply text: the model is asked to write `<tool_call>{json}</tool_call>`
blocks (providers/vendor/antigravity/prompt.py). The plugin passes all text on; this module is the one reader. `TextCallFilter`
(agent/loop.py, only for a provider whose calls come as text: providers.registry.calls_in_text) shows the words before the first
`<tool_call>` tag as they come and holds the rest of the step. When the step's text is complete, CommonMark decides (`calls_at`,
markdown-it-py): a tag in a code block or a code span is text and is shown; a tag in prose opens a block, which is collected and read.
Every other provider's text is never read, and no other wrapper is the protocol. `read_blocks` turns a block into calls of known tools;
light damage (stray words before a closing brace, junk after the object, trailing commas, missing closing braces) is mended, but
arguments are never made up. `strip_text_calls` removes such blocks from stored text, so markup is never shown again or replayed.
"""

from __future__ import annotations

import html
import json
import re
import threading
from dataclasses import dataclass, field
from typing import Any

from markdown_it import MarkdownIt

# an opening tag: <tool_call>, <tool_call id="1"> (\b keeps <tool_calls> out)
_OPEN = re.compile(r"<tool_call\b[^<>]*>", re.IGNORECASE)
_CLOSE = re.compile(r"</tool_call\s*>", re.IGNORECASE)
# what a held tail may be the start of: "<", "<tool_c"
_STARTS = ("<tool_call",)


def has_call_tag(text: str) -> bool:
    """Whether `text` holds an opening call tag (only to note it in the log: a provider with a call channel of its own sends its calls there)."""
    return _OPEN.search(text) is not None


def _maybe_start(tail: str) -> bool:
    """`tail` (text after the last '<') could still grow into an opening tag."""
    low = tail.lower()
    if not low.startswith("<") or ">" in low or "\n" in low or len(low) > 48:
        return False
    return any(x.startswith(low) or low.startswith(x) for x in _STARTS)


# CommonMark, the Markdown models write. Raw HTML is not recognised: Kelo's apps never render HTML (the owner reads it as prose), and
# markdown-it-py's inline HTML rule takes time growing with the square of a paragraph's length. Block structure is parsed for the whole
# text; inline structure only where a tag is (calls_at).
_MD = MarkdownIt("commonmark", {"html": False}).disable("inline")
_WORD = "tool_call"
# where a block was taken out of the shown text (TextCallFilter.feed_parts); never part of what is shown
_CUT = "\x00"


def _marks(text: str, n: int) -> list[str]:
    """`n` words to stand in for the tag's word while Markdown reads the text: letters and digits around one "_", like "tool_call", so
    every line reads as before. The part after "_" is in no form of `text` (entities and backslash escapes decoded), so each word is found
    only where it was put."""
    seen = text.lower()
    seen += html.unescape(seen).replace("\\", "")
    salt = 0
    while f"_{salt:04x}" in seen:
        salt += 1
    return [f"t{k:04x}_{salt:04x}" for k in range(n)]


def calls_at(text: str) -> list[bool]:
    """For each opening tag in `text`, in order: True when CommonMark puts it in the reply's prose (a text token of a paragraph, heading or
    list item), False when it is in code (a fenced or indented code block, a code span) or anywhere else that is not prose (a link title,
    an image description, a link reference definition, containers nested past the parser's depth)."""
    starts = [m.start() for m in _OPEN.finditer(text)]
    if not starts:
        return []
    marks = _marks(text, len(starts))
    parts, last = [], 0
    for at, mark in zip(starts, marks):
        parts += [text[last:at + 1], mark]
        last = at + 1 + len(_WORD)
    parts.append(text[last:])
    env: dict[str, Any] = {}
    prose: list[str] = []
    for tok in _MD.parse("".join(parts), env):
        if tok.type == "inline" and any(m in tok.content for m in marks):
            kids: list[Any] = []
            _MD.inline.parse(tok.content, _MD, env, kids)
            prose += [k.content for k in kids if k.type == "text"]
    found = "\n".join(prose)
    return [m in found for m in marks]


@dataclass
class TextCallFilter:
    """Feed it the text deltas of one model reply; it returns what may be shown now and keeps the tool-call blocks in `blocks`.

    Words before the first `<tool_call>` tag are shown as they come. From the tag on, the step's text is held until `finish_parts`,
    which decides tag by tag (calls_at) on the whole step. `drop_after_call`: words written after a call in the step are not shown
    (agy's protocol ends a step at its calls; what follows is an invented continuation); `left_out` says some were."""
    blocks: list[str] = field(default_factory=list)
    drop_after_call: bool = False
    left_out: bool = False
    _text: list[str] = field(default_factory=list)   # everything fed this step (without cut marks)
    _buf: str = ""        # fed and not yet shown
    _held: bool = False   # a tag has come: nothing more is shown until the step is complete
    _done: list[str] | None = None
    _lock: Any = field(default_factory=threading.Lock)   # a stop may ask for the decision while the loop's own thread is making it

    def feed(self, text: str) -> str:
        return "".join(self.feed_parts(text))

    def finish(self) -> str:
        return "".join(self.finish_parts())

    def feed_parts(self, text: str) -> list[str]:
        """What may be shown now (one part)."""
        text = text.replace(_CUT, "")
        self._text.append(text)
        self._buf += text
        if self._held:
            return [""]
        m = _OPEN.search(self._buf)
        if m is not None:
            self._held = True
            cut = m.start()
        else:
            cut = len(self._buf)
            j = self._buf.rfind("<")
            if j >= 0 and _maybe_start(self._buf[j:]):
                cut = j
        shown, self._buf = self._buf[:cut], self._buf[cut:]
        return [shown]

    def carries(self) -> bool:
        """The text so far ends inside a call written as text that is not closed yet, or in what may be the start of one (`<tool_c`): when the
        step was cut by the output limit, this filter goes on with the next step's text instead of deciding now. Deciding now would show
        the rest of the call, written in the next step, as plain words."""
        if self._done is not None or not self._buf:
            return False
        if not self._held:
            return True   # only what may be the start of a tag is pending
        last = None
        for last in _OPEN.finditer(self._buf):
            pass
        if last is not None and _CLOSE.search(self._buf, last.end()) is None:
            return True   # the last tag has not been closed yet
        j = self._buf.rfind("<")
        return j >= 0 and _maybe_start(self._buf[j:])   # or a new tag may be starting

    def finish_parts(self) -> list[str]:
        """What is shown once the step's text is complete, split where a tool-call block was taken out (the text after a block was written
        apart from the text before it, so a reader joins the parts as separate paragraphs). Decided once: asking again gives the same."""
        with self._lock:
            if self._done is None:
                self._done = self._decide()
            return list(self._done)

    def _decide(self) -> list[str]:
        if not self._held:
            rest, self._buf = self._buf, ""
            return [rest]
        full = "".join(self._text)
        pos = len(full) - len(self._buf)
        # Whether a tag is a call is decided here, on the step's complete text, by CommonMark (calls_at): a tag in a code block or code span
        # is text. Known limits: `<tool_call-x>` and `<tool_call:x>` open a block (word boundary); a tag in raw HTML is prose (Kelo's apps
        # do not render HTML); every call read still passes validate, the gate, the card and done_once.
        flags = calls_at(full)
        out: list[str] = []
        taken: list[str] = []
        called = False
        for k, m in enumerate(_OPEN.finditer(full)):
            if m.start() < pos or not flags[k]:
                continue   # inside a block already taken, in text already shown, or in code
            close = _CLOSE.search(full, m.end())
            end = close.end() if close else len(full)   # never closed: models often leave the closing tag out
            raw = full[m.start():end]
            if close is None and "{" not in raw:
                continue   # "<tool_call>" mentioned in prose with nothing after it that could be a call
            self._show(out, full[pos:m.start()], called)
            out.append(_CUT)
            taken.append(raw)
            called, pos = True, end
        self._show(out, full[pos:], called)
        self.blocks += taken
        self._buf = ""
        return "".join(out).split(_CUT)

    def _show(self, out: list[str], words: str, after_call: bool) -> None:
        if after_call and self.drop_after_call:
            self.left_out = self.left_out or bool(words.strip())
        else:
            out.append(words)


# ---------------------------------------------------------------- reading a block

def _mend(text: str) -> list[str]:
    """`text` and lightly mended versions of it, most faithful first."""
    out = [text]
    s = re.sub(r'(["\d}\]el])\s+[A-Za-z_][\w-]*\s*(?=[}\]])', r"\1", text)   # stray words before a closing brace: ..." function}}
    s = re.sub(r",\s*(?=[}\]])", "", s)                                          # trailing commas
    out.append(s)
    depth, quoted, esc = [], False, False
    for ch in s:
        if quoted:
            esc = (ch == "\\") and not esc
            if ch == '"' and not esc:
                quoted = False
            continue
        if ch == '"':
            quoted = True
        elif ch in "{[":
            depth.append("}" if ch == "{" else "]")
        elif ch in "}]" and depth:
            depth.pop()
    if depth and not quoted:
        out.append(s + "".join(reversed(depth)))   # missing closing braces at the end
    return out


def _loads(text: str) -> Any:
    """The first JSON value in `text` (junk after it is ignored), lightly mended; raises ValueError when there is none."""
    start = min((i for i in (text.find("{"), text.find("[")) if i >= 0), default=-1)
    if start < 0:
        raise ValueError("no JSON")
    dec = json.JSONDecoder()
    for cand in _mend(text[start:]):
        try:
            return dec.raw_decode(cand)[0]
        except ValueError:
            continue
    raise ValueError("unreadable JSON")


def _body(raw: str) -> str:
    """The inside of a block."""
    raw = re.sub(r"^\s*<[^<>]*>", "", raw)
    return re.sub(r"</[\w]+\s*>\s*$", "", raw)


def _call_of(obj: Any) -> tuple[str, Any] | None:
    """(name, arguments) from the shapes models use, or None."""
    if not isinstance(obj, dict):
        return None
    fn = obj.get("function") if isinstance(obj.get("function"), dict) else None
    src = fn or obj
    name = src.get("name") or obj.get("tool") or obj.get("tool_name") or obj.get("name")
    if not isinstance(name, str) or not name.strip():
        return None
    for key in ("arguments", "parameters", "args", "input"):
        if key in src:
            return name.strip(), src[key]
        if key in obj:
            return name.strip(), obj[key]
    return name.strip(), {}


def _arguments(value: Any) -> str | None:
    """Arguments as a JSON object string, or None when they cannot be read (never guessed)."""
    if isinstance(value, dict):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, str):
        if not value.strip():
            return "{}"
        try:
            obj = _loads(value)
        except ValueError:
            return None
        return json.dumps(obj, ensure_ascii=False) if isinstance(obj, dict) else None
    return None


@dataclass
class BlockReading:
    calls: list[tuple[str | None, str, str]] = field(default_factory=list)   # (id the model gave, name, arguments JSON)
    unreadable: int = 0      # blocks (or calls in them) that could not be read
    unknown: list[str] = field(default_factory=list)                        # names that are not tools


def read_blocks(blocks: list[str], known: set[str] | frozenset[str]) -> BlockReading:
    out = BlockReading()
    for raw in blocks:
        try:
            obj = _loads(_body(raw))
        except ValueError:
            out.unreadable += 1
            continue
        for item in obj if isinstance(obj, list) else [obj]:
            got = _call_of(item)
            if got is None:
                out.unreadable += 1
                continue
            name, value = got
            args = _arguments(value)
            if args is None:
                out.unreadable += 1
            elif name not in known:
                out.unknown.append(name)
            else:
                ident = item.get("id") if isinstance(item, dict) and isinstance(item.get("id"), str) else None
                out.calls.append((ident, name, args))
    return out


def strip_text_calls(text: str) -> str:
    """`text` without tool-call markup (for stored replies: never shown again, never sent back to a model)."""
    if not text or "<" not in text:
        return text
    f = TextCallFilter()
    kept = f.feed(text) + f.finish()
    return re.sub(r"\n{3,}", "\n\n", kept).strip() if f.blocks else text
