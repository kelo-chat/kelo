"""A tool's failure answered as text (p-loop-call-key). A leaf module (no imports) so any tool module can use it."""

from __future__ import annotations


class ToolError(str):
    """A tool's answer that says the call did not do what was asked (a bad argument, a refusal, nothing found to act on). Shown to the
    model exactly like any str result (fenced the same way for an untrusted tool) and marked is_error by the loop. A str, so readers of the
    text (done_once.ResultReader, which decides whether a send happened) see the same words."""
    __slots__ = ()
