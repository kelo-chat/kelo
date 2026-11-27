"""Which connector a name means, from what each connector declares about itself: its id, its catalog name (catalog.py), an installed
package's name (packages.py), and the name of the sign-in or mail provider that serves it (oauth_connect.PROVIDERS, mail.PROVIDERS).
No other names are kept here: a name the declarations do not hold matches nothing, and connect_service then lists the ids."""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

from .catalog import BY_ID
from .mail import PROVIDERS as MAIL
from .oauth_connect import PROVIDERS as DEVICE


def _norm(text: str) -> str:
    """Case, spaces, dashes and underscores do not matter: "Outlook-Mail", "outlook_mail" and "Outlook Mail" are the same words."""
    return " ".join(re.sub(r"[\W_]+", " ", str(text or "").casefold()).split())


class ConnectorNames:
    def __init__(self, ways: Mapping[str, Mapping[str, Any]], registry: Any = None) -> None:
        packages = {p.id: p for p in registry.installed("connector")} if registry is not None else {}
        self._shown: dict[str, str] = {}
        self._names: dict[str, set[str]] = {}
        for cid in ways:
            shown = BY_ID[cid].name if cid in BY_ID else (packages[cid].name if cid in packages else cid)
            self._shown[cid] = shown
            self._names[cid] = {n for n in (_norm(cid), _norm(shown)) if n}
        for p in DEVICE.values():
            for cid in p.serves:
                if cid in self._names:
                    self._names[cid] |= {_norm(p.id), _norm(p.name)}
        for m in MAIL.values():
            for cid in m.connectors:
                if cid in self._names:
                    self._names[cid] |= {_norm(m.id), _norm(m.name)}

    def shown(self, cid: str) -> str:
        """The connector's own name, for an error the model reads."""
        return self._shown.get(cid, cid)

    def match(self, said: str) -> list[str]:
        """The connector ids `said` names: every one with that exact name, else every one whose name starts with those words."""
        q = _norm(said)
        if not q:
            return []
        exact = sorted(c for c, names in self._names.items() if q in names)
        if exact:
            return exact
        words = q.split()
        return sorted(c for c, names in self._names.items() if any(n.split()[:len(words)] == words for n in names))
