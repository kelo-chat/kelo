"""Secrets the agent comes across: kept out of the model's context and out of its replies.

Two ways a key could otherwise reach the user's chat (or a stored message): the agent reads one in a tool result (a key it just created
on a provider's dashboard in the browser, one in an email, a file or a connector's answer), or the model writes one into its reply.

- Tool results: external text (an untrusted tool's result, or the parts marked with fence.data) is scanned with secret_guard before it is
  fenced for the model. Each key, token or private key found is replaced by `[secret #N: <kind>, hidden; save it with
  save_found_secret(ref="#N")]`. The real value stays in this module's per-run registry (server memory only, one hour at most) together
  with the page it came from; `save_found_secret` (tools/connect_tools.py) pulls it from there and puts it in the keychain. Cards and
  passwords-with-a-word are not hidden here: a checkout page legitimately shows card text the payment tools work with.
- Replies: `Masker` holds back the unfinished last word of the model's streamed text, hides what secret_guard finds ("[hidden]") and
  lets the rest through; `scrub` does the same for a whole text (job reports, notifications).
  A text that ends without the model's own end (a stop, a failure, the output limit) goes through `stop()`: a held word that could
  still grow into a key is hidden too, never passed on bare (its first letters after a letter of another script are shown, as after an ASCII one).

secret_guard's patterns are used as they are: URLs, e-mail addresses, UUIDs, hex hashes, order and phone numbers are not secrets here.
"""

from __future__ import annotations

import re
import time
import unicodedata
from collections.abc import Callable
from contextvars import ContextVar
from dataclasses import dataclass
from urllib.parse import urlsplit

from .. import secret_guard
from ..tools.sites import registrable
from .fence import _tokens, data, label

TTL = 3600.0
HIDDEN = "[hidden]"
TOOL_KINDS = ("api_key", "token", "private_key")   # what is hidden in tool results (see above)
SAVEABLE = ("api_key", "token")
_URL = re.compile(r"(?m)^URL:\s*(https?://\S+)")
_ANY_URL = re.compile(r"https?://[^\s\"'<>)\]]+")

def registrable_domain(host: str) -> str:
    """"dash.openai.com" -> "openai.com"; "api.example.co.uk" -> "example.co.uk" (Public Suffix List, tools/sites.py); an IP address or
    a single label as it is."""
    return registrable(host)


def host_of(url: str) -> str:
    try:
        return (urlsplit(url).hostname or "").lower()
    except ValueError:
        return ""


@dataclass(slots=True)
class Found:
    ref: str
    value: str
    kind: str
    label: str
    source: str       # the page or service it came from (a URL, a host or "")
    at: float


class FoundSecrets:
    """The secrets one run has come across. Values live here only; every entry is dropped after `TTL`."""

    def __init__(self, clock: Callable[[], float] = time.time):
        self._clock = clock
        self._items: dict[str, Found] = {}
        self._by_value: dict[str, str] = {}
        self._n = 0

    def _sweep(self) -> None:
        now = self._clock()
        for ref in [r for r, f in self._items.items() if now - f.at > TTL]:
            self._by_value.pop(self._items.pop(ref).value, None)

    def add(self, value: str, kind: str, label: str = "", source: str = "") -> str:
        self._sweep()
        ref = self._by_value.get(value)
        if ref and ref in self._items:
            return ref
        self._n += 1
        ref = f"#{self._n}"
        self._items[ref] = Found(ref, value, kind, label, source, self._clock())
        self._by_value[value] = ref
        return ref

    def get(self, ref: str) -> Found | None:
        self._sweep()
        return self._items.get("#" + str(ref).strip().lstrip("#"))

    def forget(self, ref: str) -> None:
        f = self._items.pop("#" + str(ref).strip().lstrip("#"), None)
        if f:
            self._by_value.pop(f.value, None)

    def placeholder(self, ref: str, kind: str) -> str:
        save = f'; save it with save_found_secret(ref="{ref}")' if kind in SAVEABLE else ""
        return f"[secret {ref}: {kind}, hidden{save}]"

    def hide(self, text: str, source: str = "") -> str:
        """`text` with every key, token and private key replaced by its placeholder (the values are kept for save_found_secret)."""
        hits = [h for h in secret_guard.find(text) if h.kind in TOOL_KINDS]
        for h in sorted(hits, key=lambda h: h.start, reverse=True):
            ref = self.add(text[h.start:h.end], h.kind, h.label, source)
            text = text[:h.start] + self.placeholder(ref, h.kind) + text[h.end:]
        return text

    def hide_marked(self, text: str, source: str = "") -> str:
        """The same for a tool's own string that marks its external parts with fence.data(): only the marked parts are scanned."""
        wrap = {"data": data, "label": label}   # a label stays a label (its own budget), a data part stays data
        return "".join(wrap[kind](self.hide(part, source)) if kind else part for kind, part in _tokens(text))


current: ContextVar[FoundSecrets | None] = ContextVar("found_secrets", default=None)


def source_of(text: str, arguments: dict[str, object] | None = None) -> str:
    """Where a tool result came from: the page address its own words give ("URL: ..."), else an address in the call's arguments."""
    m = _URL.search(text or "")
    if m:
        return m.group(1)
    for k in ("url", "site", "endpoint"):
        v = (arguments or {}).get(k)
        if isinstance(v, str) and host_of(v):
            return v
    m = _ANY_URL.search(text or "")
    return m.group(0) if m else ""


# ---- replies -----------------------------------------------------------------------------------------------------------------------
def scrub(text: str) -> str:
    """`text` with everything secret_guard finds replaced by "[hidden]" (a whole text: a job's report, a notification)."""
    if not text:
        return text
    return secret_guard.mask(text, secret_guard.find(text), HIDDEN)


def scrub_all(text: str) -> str:
    """`text` with every candidate by shape replaced by "[hidden]" too (a password restated by the model): no model here, as custom_skills.scrub."""
    if not text:
        return text
    return secret_guard.mask(text, secret_guard.find_all(text), HIDDEN)


_BEGIN = re.compile(r"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY(?: BLOCK)?-----")
_END = re.compile(r"-----END (?:[A-Z0-9]+ )*PRIVATE KEY(?: BLOCK)?-----")
CONTEXT = 80          # characters of what was already passed on, kept so a word like "password:" still gives its value away
MAX_HOLD = 8192       # a held private key block (or an endless word) is let go of at this size


_PREFIXES = ("sk", "pk", "rk", "gh", "github", "glpat", "xox", "akia", "asia", "aiza", "npm", "hf", "xai", "shp", "sg", "eyj", "bearer", "-----")


_KEY_EDGE = secret_guard.KEY_EDGE   # the places where every key shape may start (secret_guard owns the edges)


def _after_letter(word: str, i: int, before: str) -> bool:
    """The character on the left of word[i] (before[-1] at 0) is a letter or a mark of one outside ASCII (Unicode category L or M).
    secret_guard's _B already counts the ASCII letters; an escape's end (_ESC) has an ASCII character on its left, so it stays an edge."""
    ch = word[i - 1] if i else before[-1:]
    return bool(ch) and not ch.isascii() and unicodedata.category(ch)[0] in "LM"


def _could_grow(word: str, before: str = "", ended: bool = False) -> bool:
    """The unfinished last word of a streamed reply: could more letters turn it into a key? (a digit, a dash or underscore, a very long
    word, or the start of a known key shape.) An ordinary word is not held back, so replies stream as before. `before` is the part of the
    same word already passed on: a key start that a letter may stand in front of (secret_guard.KEY_STARTS) counts across both.
    `ended`: the text ends here (a stop): a start's first letters after a letter of any script hold no secret character, as after an ASCII letter."""
    if len(word) >= 16 or re.search(r"[\d_\-]", word) or secret_guard.KEY_STARTS.search(before + word):
        return True
    # a key can start inside the word: secret_guard's KEY_EDGE says where every shape may (after a character outside [A-Za-z0-9_-] or
    # the end of an escape), so the word is read from each such place; a full start that a letter may stand in front of is KEY_STARTS above
    return any(low and (low.startswith(p) or p.startswith(low))
               for low in (word[m.start():].lower() for m in _KEY_EDGE.finditer(word)
                           if not (ended and _after_letter(word, m.start(), before))) for p in _PREFIXES)


class Masker:
    """Streaming `scrub`: feed() takes the next piece of the model's text and returns what may be passed on now; the unfinished last
    word (and an unfinished private key block) is held back until the next piece, so a key split over several pieces is still found.
    finish() returns what is left."""

    def __init__(self) -> None:
        self._held = ""
        self._seen = ""
        self._carry = False   # the held word was carried over a cut (carry()) and nothing has been added to it since

    def _emit(self, region: str) -> str:
        if not region:
            return ""
        ctx = self._seen
        full = ctx + region
        hits = [h for h in secret_guard.find(full) if h.end > len(ctx)]
        out = secret_guard.mask(full, [secret_guard.Hit(max(h.start, len(ctx)), h.end, h.kind) for h in hits], HIDDEN)[len(ctx):] if hits else region
        self._seen = (ctx + out)[-CONTEXT:]
        return out

    def _passed_word(self) -> str:
        """The end of the word already passed on (after its last white space): the held text continues it."""
        return self._seen.rsplit(None, 1)[-1] if self._seen and not self._seen[-1].isspace() else ""

    def feed(self, text: str) -> str:
        buf = self._held + text
        cut = max((i + 1 for i, ch in enumerate(buf) if ch.isspace()), default=0)
        begin = None
        for m in _BEGIN.finditer(buf):
            if not _END.search(buf, m.end()):
                begin = m.start()
        if begin is not None and len(buf) - begin <= MAX_HOLD:
            cut = min(cut, begin)
        if len(buf) - cut > MAX_HOLD:
            cut = len(buf)
        if cut < len(buf) and not _could_grow(buf[cut:], self._passed_word() if cut == 0 else ""):
            cut = len(buf)   # an ordinary last word goes out at once: only what could be the start of a key waits
        self._held = buf[cut:]
        if text:
            self._carry = False   # the next step added to the carried word (or finished it): it is the model's word now, as at the end of an uncut reply
        return self._emit(buf[:cut])

    def finish(self) -> str:
        rest, self._held, self._carry = self._held, "", False
        return self._emit(rest)

    def carry(self) -> None:
        """The step was cut by the output limit and the next one goes on from here: the held word is carried over, still unfinished."""
        self._carry = bool(self._held)

    @property
    def carrying(self) -> bool:
        """The held word is one a cut left unfinished and the step that went on added nothing to it (it ends, calls a tool, or is cut
        again with nothing after): it may be cut in the middle of a key, so it is passed on with stop(), never finish()."""
        return self._carry

    def peek(self) -> str:
        """What finish() would pass on now, without passing it on: the held word stays held (a step cut by the output limit: the model
        is shown its own words, the reader is shown them once the next step tells how the word goes on)."""
        ctx, region = self._seen, self._held
        if not region:
            return ""
        full = ctx + region
        hits = [h for h in secret_guard.find(full) if h.end > len(ctx)]
        return secret_guard.mask(full, [secret_guard.Hit(max(h.start, len(ctx)), h.end, h.kind) for h in hits], HIDDEN)[len(ctx):] if hits else region

    def stop(self) -> str:
        """The text ends here without the model's own end (the reply was stopped, the provider failed, the output limit ended it): the
        held word may be cut in the middle of a key, so it is never passed on bare when it could be the start of one. What secret_guard
        finds is hidden as always; what is left after the last thing found is hidden too when more letters could have made it a key
        (`_could_grow`, the rule that held it back). Only what can start no key (a full stop after a key) is passed on as it is.
        Start letters after a letter or mark outside ASCII are no secret character: they are passed on, as after an ASCII letter."""
        rest, self._held, self._carry = self._held, "", False
        if not rest:
            return ""
        ctx = self._seen
        full = ctx + rest
        hits = [secret_guard.Hit(max(h.start, len(ctx)), h.end, h.kind) for h in secret_guard.find(full) if h.end > len(ctx)]
        last = max((h.end for h in hits), default=len(ctx))
        before = self._passed_word() if last == len(ctx) and not any(ch.isspace() for ch in rest) else ""
        if last < len(full) and _could_grow(full[last:], before, ended=True):
            hits.sort(key=lambda h: h.start)
            if hits and hits[-1].end == last:   # glued to the key found before it: one [hidden] for both
                hits[-1] = secret_guard.Hit(hits[-1].start, len(full), hits[-1].kind)
            else:
                hits.append(secret_guard.Hit(last, len(full), "token"))
        out = secret_guard.mask(full, hits, HIDDEN)[len(ctx):] if hits else rest
        self._seen = (ctx + out)[-CONTEXT:]
        return out
