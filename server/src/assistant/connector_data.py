"""What came from one connector, for the question Kelo asks when the owner disconnects it: "also delete the N files and M items that came
from it?". Only data whose origin is RECORDED is counted or deleted; nothing is guessed from text.

Traceable today (connector id = the connection's name, e.g. "mail-gmail", as DELETE /api/credentials/{name} uses it):
- files: library files saved by connector_download (deliverables.py keeps `origin` per file in .origins.json). Deleting one moves it to
  the library's trash (kept TRASH_DAYS days, restorable), never destroys it.
- items: proactive_log and proactive_held rows whose key is "mail:<mailbox name>:..." (the alerts and mail decisions made from that
  mailbox). Their text is cleared with the row.
  A Microsoft item (microsoft-api, microsoft-api-2, ...) counts its own mailbox's rows ("mail:outlook-2:..."), and once no Microsoft
  account is connected any more it counts every Outlook mailbox's rows ("mail:outlook:...", "mail:outlook-2:..."): those are the
  alerts of the whole Outlook service, and the keys use the mailbox name, not the item (proactive.py).
  Files of a Microsoft item follow the same rule (its own origin, or every Microsoft origin once none is left).

Not traceable today (counted as 0 and left alone): memory notes (memory/inbox.md lines carry only a chat message id; filed memory
pages have no origin), follow items (source is only "mail" / "calendar" / "order", with no connector), calendar entries and
chat images. "notes" stays in the summary so the apps have a stable shape; it is 0 until a note origin is recorded.
"""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Callable
from typing import Any

from .deliverables import Deliverables
from .home import Home
from .microsoft_accounts import MicrosoftAccounts, is_item, name_of

_OUTLOOK_KEY = re.compile(r"mail:outlook(?:-[0-9]+)?:")


class ConnectorData:
    def __init__(self, store: Any, home: Home | None):
        self.store = store
        self.home = home
        self.library = Deliverables(home) if home is not None else None

    # ------------------------------------------------------------------ what counts
    def _family(self, connector_id: str) -> bool:
        """A Microsoft item once no Microsoft account is connected: the whole Outlook service's data counts."""
        return is_item(connector_id) and not MicrosoftAccounts(self.store).all()

    def _origin_match(self, connector_id: str) -> Callable[[str], bool]:
        if self._family(connector_id):
            return is_item
        return lambda origin: origin == connector_id

    def _key_match(self, connector_id: str) -> Callable[[str], bool]:
        if self._family(connector_id):
            return lambda key: _OUTLOOK_KEY.match(key) is not None
        name = name_of(connector_id) if is_item(connector_id) else connector_id
        prefix = f"mail:{name}:"
        return lambda key: key.startswith(prefix)

    # ------------------------------------------------------------------ counting
    def _file_names(self, connector_id: str) -> list[str]:
        if self.library is None:
            return []
        match = self._origin_match(connector_id)
        return sorted(name for name, cid in self.library.origins().items()
                      if match(cid) and (self.library.dir / name).is_file() and not (self.library.dir / name).is_symlink())

    def _keyed_rows(self, connector_id: str) -> list[tuple[str, int]]:
        """(table, row id) of the alert, held, plan and waiting rows that came from this connector (their keys start "mail:<account>:")."""
        match = self._key_match(connector_id)
        out: list[tuple[str, int]] = []
        for tbl, col in (("proactive_log", "key"), ("proactive_held", "key"), ("mail_plans", "message_key"), ("mail_waiting", "message_key")):
            try:
                rows = self.store._all(f"SELECT rowid AS rid, {col} AS k FROM {tbl} WHERE substr({col}, 1, 4) = 'mail'")
            except sqlite3.OperationalError:   # no such table in this installation yet
                continue
            out += [(tbl, int(r["rid"])) for r in rows if match(str(r["k"]))]
        return out

    def summary(self, connector_id: str) -> dict[str, int]:
        """{"files": n, "notes": n, "items": n}: how much of what came from this connector is still kept. Unknown connector: zeros."""
        cid = str(connector_id or "")
        if not cid:
            return {"files": 0, "notes": 0, "items": 0}
        return {"files": len(self._file_names(cid)), "notes": 0, "items": len(self._keyed_rows(cid))}

    # ------------------------------------------------------------------ deleting
    def forget(self, connector_id: str) -> dict[str, int]:
        """Delete what came from this connector and nothing else. Files go to the library's trash. Returns the counts deleted."""
        cid = str(connector_id or "")
        if not cid:
            return {"files": 0, "notes": 0, "items": 0}
        files = 0
        for name in self._file_names(cid):
            self.library.trash(name)   # moved to the trash (the origin moves with it), restorable for TRASH_DAYS days
            files += 1
        # origins whose file is already gone are dropped too, so the index does not keep a connector's name for nothing
        if self.library is not None:
            match = self._origin_match(cid)
            index = self.library.origins()
            stale = [n for n, c in index.items() if match(c)]
            if stale:
                for n in stale:
                    index.pop(n, None)
                self.library._save_origins(index)
        items = 0
        for tbl, rid in self._keyed_rows(cid):
            try:
                items += self.store._run(f"DELETE FROM {tbl} WHERE rowid = ?", (rid,)).rowcount
            except sqlite3.OperationalError:
                continue
        return {"files": files, "notes": 0, "items": max(items, 0)}
