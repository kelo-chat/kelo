"""A button the owner tapped, found from the message it sent (one job). The button's text is Kelo's wording (a model wrote it, or a package
did), so the message is stored as `tapped` and is never the owner's words for any rule. What the tap answers is the owner's own message the
question or comparison replied to (`owner_msg`, kept with the buttons); a tap on a question Kelo asked by itself has none."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .asking_runs import Carried
from .button_text import button_text


@dataclass(frozen=True)
class Tap:
    """What a tap answered: the owner's own message (0: none) and the outside state its question's run had read (asking_runs.py)."""
    owner_msg: int
    carried: Carried


class TapAnswers:
    def __init__(self, goals: Any, comparisons: Any, owner_messages: Any):
        self.goals, self.comparisons, self.owners = goals, comparisons, owner_messages

    def answered(self, text: str, *, marker: bool, button: bool = False) -> Tap | None:
        """None when `text` is not a button's text. Otherwise the tap: the id of the owner's own message the buttons answered (0: none; the
        turn then has no owner words) and what the question's run had read. A quick-reply label counts only when the app sent it as a tap
        (`marker`: an answers entry carries it): the owner typing the same word is his own. A comparison card's sentence counts whoever sends
        it: it is Kelo's own sentence. Buttons from more than one question that disagree about the owner's message give none.
        A button the server itself put in a messenger (`button`) is a tap whatever its text and whatever is open now: the owner may have
        typed since. A tap on a button whose set or card has closed (the owner wrote from another device first) is a tap too, and it
        names no owner message: the question it answered is over, and what it had read is not known (counts as read)."""
        said = button_text(text)
        if not said:
            return Tap(0, Carried.unknown()) if button else None
        marker = marker or button
        found: set[int] = set()
        askers: list[dict[str, Any] | None] = []
        if marker:
            for _mid, qs in self.goals.open_reply_sets():
                for q in qs:
                    if said in [button_text(o) for o in q.get("options") or []]:
                        found.add(int(q.get("owner_msg") or 0))
                        askers.append(q.get("asker") if isinstance(q.get("asker"), dict) else None)
        card = self.comparisons.tapped(said)
        if card is not None:
            found.add(int(card.get("owner_msg") or 0))
            askers.append(card.get("asker") if isinstance(card.get("asker"), dict) else None)
        if not found:
            if button or (marker and self.goals.has_option(said)) or self.comparisons.has_sentence(said):
                return Tap(0, Carried.unknown())
            return None
        owner_msg = found.pop() if len(found) == 1 else 0
        carried = Carried.of(askers)
        return Tap(owner_msg if owner_msg and self.owners.is_owner(owner_msg) else 0, carried)
