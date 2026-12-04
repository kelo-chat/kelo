"""Text for a button (one job): what a tap sends is what the button shows, so the text is cleaned once, by code, wherever a model writes one
(an offer's request, a quick reply's answers, a comparison card's option names)."""

from __future__ import annotations

import unicodedata
from typing import Any

_DROPPED = frozenset({"Cc", "Cs", "Co", "Zl", "Zp"})   # control, surrogate, private use, separators (format and unassigned: see below)
# format characters a script needs: zero-width non-joiner (Persian and other joined words) and zero-width joiner (emoji sequences, Indic
# conjuncts). Every other format character (bidi controls, zero-width space, word joiner, BOM) is still dropped. Unassigned code points
# (a newer emoji on an older Unicode table) are kept: they are not invisible text.
_KEPT_FORMAT = frozenset({0x200C, 0x200D})


def button_text(raw: Any) -> str:
    """Every control, direction and other invisible character removed (the joiners a script needs kept), line breaks and runs of spaces
    folded to single spaces."""
    spaced = "".join(" " if ch.isspace() else ch for ch in str(raw or ""))   # a line break is a space, not nothing
    return " ".join("".join(ch for ch in spaced if ord(ch) in _KEPT_FORMAT or unicodedata.category(ch) not in _DROPPED | {"Cf"}).split())
