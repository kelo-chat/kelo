"""Closing calls kept until the reply has told what it looked up (card p-reply-ends-without-answer).

A closing call (Tool.closes_reply: react, quick_replies, await_reply) made while a fetching call (Tool.fetches) brought something back
that the reply has not told yet is kept, not run and not lost. While something is kept and the facts are still untold, the closing tools
are left out of the tool list the model is shown. Once a step tells (its own words, not stray marks), the kept calls run right after those
words and the run ends there. No count, no cap: the rule is the fact, and what the reply has said.
"""
from __future__ import annotations

from ..providers import ToolCall


class KeptClosers:
    """The closing calls kept for this run, one per tool name (the latest arguments win), in the order they were kept."""

    def __init__(self) -> None:
        self._calls: dict[str, ToolCall] = {}

    def keep(self, call: ToolCall) -> None:
        """Keep a closing call made while facts are untold; an earlier kept call of the same tool is replaced."""
        self._calls.pop(call.name, None)
        self._calls[call.name] = call

    def hides(self) -> bool:
        """True while something is kept. The run hides the closing tools from the model only while the facts are still untold."""
        return bool(self._calls)

    def due(self, step_calls: list[ToolCall]) -> list[ToolCall]:
        """The kept calls to add to a step that has just told, cleared from the keeper. A kept call whose tool the step calls again is
        dropped: the step's own call wins. The caller checks that the step told and that all its calls (none or more) close the reply."""
        again = {c.name for c in step_calls}
        due = [c for name, c in self._calls.items() if name not in again]
        self._calls.clear()
        return due

    def names(self) -> tuple[str, ...]:
        """The tools of the calls still kept (for the run's record: a run that ended with some of them unrun)."""
        return tuple(self._calls)
