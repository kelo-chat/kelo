"""Split a background request's input into parts that fit the model's context room, without silent cuts.

Estimates size with `compaction.est_tokens` / `compaction.request_tokens` against `windows.Window` (leaving room for the model's
reply). A single item larger than the room is split at paragraph/line boundaries so nothing is dropped.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import Any, TypeVar

from .compaction import NEXT_TURN_MARGIN, est_tokens, request_tokens
from .windows import Window

T = TypeVar("T")


class NoRoom(Exception):
    """The model's window has no room left for the input: nothing is sent. `context` is the window, `room` the tokens left for the
    input (zero or less), `missing` how many tokens the request is over the room (0 when the room is only just used up)."""

    def __init__(self, context: int, room: int, missing: int = 0):
        self.context, self.room, self.missing = context, room, missing
        super().__init__(f"the model's window is {context} tokens, the fixed text leaves {room} for the input: {missing} tokens "
                         "of room missing; the text is not sent")


def reply_room(window: Window) -> int:
    """Tokens reserved for the model's reply: its own max_output when smaller than half the context, else compaction.NEXT_TURN_MARGIN."""
    if window.max_output and window.max_output < window.context // 2:
        return window.max_output
    # OPEN: no source for half the context as the reply cap when the provider states no max_output (kept as it was on main)
    return min(NEXT_TURN_MARGIN, max(0, window.context // 2))


def room_budget(window: Window | int, fixed_tokens: int = 0) -> int:
    """Available input tokens for a model call given `window` (Window or raw context token count) and `fixed_tokens`.
    Raises NoRoom when nothing is left: a request with no room is refused, never split into tiny requests."""
    if isinstance(window, Window):
        context, avail = window.context, window.context - reply_room(window) - fixed_tokens
    else:
        context, avail = int(window), int(window) - fixed_tokens
    if avail <= 0:
        raise NoRoom(context, avail, -avail)
    return avail


def tokens_of(rendered: str | list[dict[str, Any]]) -> int:
    """Estimate tokens of either a rendered string or a message list."""
    if isinstance(rendered, list):
        return request_tokens(rendered)
    return est_tokens(rendered)


def _split_by_sep(text: str, sep: str, fits: Callable[[str], bool]) -> list[str]:
    units = text.split(sep)
    if len(units) == 1:
        return [text]
    out: list[str] = []
    cur: list[str] = []
    for u in units:
        cand = sep.join([*cur, u])
        if fits(cand):
            cur.append(u)
            continue
        if cur:
            out.append(sep.join(cur))
            cur = []
        if fits(u):
            cur = [u]
        else:
            out.append(u)
    if cur:
        out.append(sep.join(cur))
    return out


def _split_chars(text: str, fits: Callable[[str], bool]) -> list[str]:
    out: list[str] = []
    i = 0
    n = len(text)
    while i < n:
        lo, hi = i + 1, n
        best = i + 1
        while lo <= hi:
            mid = (lo + hi) // 2
            if fits(text[i:mid]):
                best = mid
                lo = mid + 1
            else:
                hi = mid - 1
        out.append(text[i:best])
        i = best
    return out


def split_text_pieces(text: str, fits: Callable[[str], bool]) -> list[str]:
    """Split `text` into pieces that each satisfy `fits(piece)`, trying paragraphs, then lines, then words, then characters."""
    if not text or fits(text):
        return [text] if text else []
    pieces = [text]
    for sep in ("\n\n", "\n", " "):
        next_pieces: list[str] = []
        for p in pieces:
            if fits(p):
                next_pieces.append(p)
            else:
                next_pieces.extend(_split_by_sep(p, sep, fits))
        pieces = next_pieces
    out: list[str] = []
    for p in pieces:
        if fits(p):
            out.append(p)
        else:
            out.extend(_split_chars(p, fits))
    return [p for p in out if p]


def parts(
    items: Sequence[T],
    render: Callable[[list[T]], str | list[dict[str, Any]]],
    room: Window | int,
    *,
    split_item: Callable[[T, Callable[[T], bool]], list[T]] | None = None,
) -> list[list[T]]:
    """Group `items` in order into parts that each fit `room` tokens when passed to `render`.

    A single item larger than `room` is split via `split_item` (or `split_text_pieces` for strings).
    """
    if not items:
        return []
    context = room.context if isinstance(room, Window) else int(room)
    budget = room_budget(room) if isinstance(room, Window) else room_budget(int(room))

    def fits_chunk(chunk: list[T]) -> bool:
        return tokens_of(render(chunk)) <= budget

    def refuse(piece: T) -> NoRoom:
        over = tokens_of(render([piece])) - budget
        return NoRoom(context, budget, over)

    expanded: list[T] = []
    for item in items:
        if fits_chunk([item]):
            expanded.append(item)
        elif split_item is not None:
            expanded.extend(split_item(item, lambda x: fits_chunk([x])))
        elif isinstance(item, str):
            expanded.extend(split_text_pieces(item, lambda s: fits_chunk([s])))  # type: ignore[arg-type]
        else:
            expanded.append(item)
    for piece in expanded:
        if not fits_chunk([piece]):   # even alone it is over the room: refuse rather than send character-sized requests
            raise refuse(piece)

    out: list[list[T]] = []
    cur: list[T] = []
    for item in expanded:
        cand = [*cur, item]
        if fits_chunk(cand):
            cur = cand
        else:
            if cur:
                out.append(cur)
            cur = [item]
    if cur:
        out.append(cur)
    return out


def read_through(msgs: list[dict[str, Any]], chunks: Sequence[Sequence[tuple[str, Any, str]]], idx: int) -> Any:
    """The created_at of the last message (in order) whose pieces are all in chunks[0..idx]. A message split over parts is read only
    with its last piece: until then the next run starts from before it. None when no message is complete yet."""
    last: dict[int, int] = {}
    for i, chunk in enumerate(chunks):
        for kind, ref, _text in chunk:
            if kind == "msg":
                last[id(ref)] = i
    out = None
    for m in msgs:
        if last.get(id(m), -1) > idx:
            break
        out = m["created_at"]
    return out
