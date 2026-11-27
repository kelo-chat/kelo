"""The Microsoft (Outlook) accounts the owner connected, one per address, and the names they are kept under.

Every Graph user goes through this class, so the naming rule lives in one place:
- one vault item per address: the first address keeps "microsoft-api" (mailbox "outlook", calendar "outlook:microsoft-api"), so nothing
  stored before several accounts were possible is renamed;
- each further address gets the lowest free number: "microsoft-api-2" / "outlook-2", "microsoft-api-3" / "outlook-3", and so on;
- signing in again with an address that is already connected replaces only that account's token;
- nothing caps the number of accounts;
- the state of an account is its own: its permission choice ("all" / "read"), its mail numbers, its arrival cursor and its switches
  in the briefing. forget_state() clears what is left when an account is disconnected.
- what makes an account the SAME account is Microsoft's user id (Graph's `id` of GET /v1.0/me). It is unique and does not change when
  the address does (a renamed work account, an alias made primary), so a sign-in with a known id replaces that account, whatever address
  it carries. The address (userPrincipalName) and the mail alias are kept for showing and for naming the account, never for identity.
- the address SHOWN for an account is the one recipients see as From: Graph's `mail` (the mailbox's primary SMTP address) when there is
  one, else userPrincipalName (a personal account; Microsoft's own samples use `user.mail or user.user_principal_name`).
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from typing import Any

from .store import Store

FIRST_ITEM, FIRST_NAME = "microsoft-api", "outlook"
HOST = "graph.microsoft.com"
SCOPE_META = "oauth_scope.microsoft"   # the first account's permission choice, also kept under this key (a rollback reads it)
ID_META = "oauth_account.microsoft"    # + ":<item>": JSON {"id", "upn", "mail"} as Graph's /me gave them (full strings, never cut)
_ITEM = re.compile(r"microsoft-api(?:-([2-9]|[1-9]\d+))?")
_NAME = re.compile(r"outlook(?:-([2-9]|[1-9]\d+))?")


def is_item(name: str) -> bool:
    return _ITEM.fullmatch((name or "").strip().casefold()) is not None


def is_name(name: str) -> bool:
    return _NAME.fullmatch((name or "").strip().casefold()) is not None


def name_of(item: str) -> str:
    """"microsoft-api" -> "outlook", "microsoft-api-3" -> "outlook-3"."""
    return FIRST_NAME + item.removeprefix(FIRST_ITEM)


def item_of(name: str) -> str:
    """"outlook" -> "microsoft-api", "outlook-3" -> "microsoft-api-3"."""
    return FIRST_ITEM + name.removeprefix(FIRST_NAME)


def number(item: str) -> int:
    """1 for the first account, else its number (the sort order)."""
    return 1 if item == FIRST_ITEM else int(item.rsplit("-", 1)[1])


def shown_address(who: dict[str, Any]) -> str:
    """The address a Graph /me answer is shown by: `mail` when there is one (a work or school mailbox sends from it), else the
    userPrincipalName (a personal account has no `mail`; its sign-in name is its address)."""
    return str(who.get("mail") or who.get("userPrincipalName") or "")


def norm(text: Any) -> str:
    """The form every comparison of an id, an address or a typed account reference uses. Nothing else is stripped: dots and plus signs
    are not the same mailbox in Microsoft's eyes either, so they are not removed."""
    return str(text or "").strip().casefold()


@dataclass(frozen=True)
class MsAccount:
    item: str
    name: str
    address: str       # the address recipients see: the stored mail, else the stored userPrincipalName, else the label's address ("" when none)
    problem: bool      # the stored token was refused (last result "rejected")
    id: str = ""       # Microsoft's user id (normalised); "" for an account connected before ids were kept
    aliases: tuple[str, ...] = ()   # every normalised address that names this account: the upn, the mail alias, the label's address
    signin: str = ""   # the sign-in name: the stored userPrincipalName, else the label's address (what a send pin compares, mail_tools)


class MicrosoftAccounts:
    def __init__(self, store: Store) -> None:
        self.store = store

    def all(self) -> list[MsAccount]:
        """Every connected Outlook account, the first first, then by number. A Graph connection of another name is not one of them."""
        out = []
        for c in self.store.credentials():
            if not (is_item(c["name"]) and c["kind"] == "api" and c["has_secret"] and c["hosts"] == [HOST]):
                continue
            label = str(c.get("label") or "")
            label_address = label.split(" · ")[-1] if " · " in label else ""
            ident = self.identity(c["name"])
            aliases = tuple(dict.fromkeys(x for x in (norm(ident["upn"]), norm(ident["mail"]), norm(label_address)) if x))
            out.append(MsAccount(c["name"], name_of(c["name"]), ident["mail"] or ident["upn"] or label_address,
                                 c.get("last_result") == "rejected", norm(ident["id"]), aliases, ident["upn"] or label_address))
        return sorted(out, key=lambda a: number(a.item))

    def identity(self, item: str) -> dict[str, str]:
        """What Microsoft said the account is when it was signed in: {"id", "upn", "mail"} (full strings, "" for what was not kept)."""
        try:
            got = json.loads(self.store.meta(f"{ID_META}:{item}") or "{}")
        except ValueError:
            return {}
        return {k: str(got.get(k) or "") for k in ("id", "upn", "mail")} if isinstance(got, dict) else {}

    def set_identity(self, item: str, who: dict[str, Any]) -> None:
        """Keep the account's identity from a /me answer (this also drops a failed fill-in's mark). The label follows the shown address
        when it changed (the secret stays)."""
        ident = {"id": str(who.get("id") or ""), "upn": str(who.get("userPrincipalName") or ""), "mail": str(who.get("mail") or "")}
        self.store.set_meta(f"{ID_META}:{item}", json.dumps(ident))
        shown = shown_address(who)
        cred = next((c for c in self.store.credentials() if c["name"] == item), None)
        label = str((cred or {}).get("label") or "")
        label_address = label.split(" · ")[-1] if " · " in label else ""
        if cred is not None and shown and label_address != shown:
            self.store.set_credential_label(item, f"Microsoft · {shown}")

    def find(self, ref: str) -> MsAccount | None:
        """The account whose item, name or any address (the upn, the mail alias, the label's) is `ref`, the case not counted, else None."""
        want = norm(ref)
        if not want:
            return None
        return next((a for a in self.all() if want in (norm(a.item), norm(a.name), *a.aliases)), None)

    def item_for(self, who: dict[str, Any], wanted: str = "") -> str:
        """The item a sign-in belongs to, from Microsoft's /me answer `who`, in this order:
        1. the account whose stored id is this one (the same account, even with another address);
        2. an account with NO stored id whose address is this one (a connection from before ids were kept; its id is stored after this);
        3. `wanted`, when it names an account with neither a stored id nor an address (a first account saved without one);
        4. else the lowest free name. An account with a stored id is never matched by address alone."""
        uid = norm(who.get("id"))
        addresses = {norm(who.get("userPrincipalName")), norm(who.get("mail"))} - {""}
        accts = self.all()
        if uid:
            mine = next((a for a in accts if a.id and norm(a.id) == uid), None)
            if mine is not None:
                return mine.item
        legacy = next((a for a in accts if not a.id and addresses & set(a.aliases)), None)
        if legacy is not None:
            return legacy.item
        if wanted:
            named = next((a for a in accts if a.item == wanted and not a.id and not a.address), None)
            if named is not None:
                return named.item
        held = {c["name"] for c in self.store.credentials()}   # any kind of item holds its name
        if FIRST_ITEM not in held:
            return FIRST_ITEM
        n = 2
        while f"{FIRST_ITEM}-{n}" in held:
            n += 1
        return f"{FIRST_ITEM}-{n}"

    def scope(self, item: str) -> str:
        """The permission choice ("all" or "read") the account was connected with; "" when not known."""
        got = self.store.meta(f"{SCOPE_META}:{item}")
        if not got and item == FIRST_ITEM:
            got = self.store.meta(SCOPE_META)
            if not got:   # connections made before the choice was kept: the vault log says "OAuth connection (<id>)"
                rows = self.store._all("SELECT detail FROM vault_log WHERE item = ? AND action = 'saved' ORDER BY id DESC LIMIT 1", (item,))
                m = re.search(r"\(([\w-]+)\)$", (rows[0]["detail"] if rows else "") or "")
                got = m.group(1) if m else ""
        return got

    def set_scope(self, item: str, scope_id: str) -> None:
        self.store.set_meta(f"{SCOPE_META}:{item}", scope_id)
        if item == FIRST_ITEM:   # a rollback to a server from before several accounts reads the first account's choice from this key
            self.store.set_meta(SCOPE_META, scope_id)

    def forget_state(self, item: str) -> None:
        """The account's own state, after its vault item is gone. Its mail numbers stay counted (a number is never handed out twice, so
        a later account under this name can not match the old ledger keys "mail:<name>:<uid>"); its ids, its arrival cursor, its
        permission choice and its briefing switches go."""
        from .briefing_sources import CONFIG_META
        from .proactive import MAIL_CURSOR
        name = name_of(item)
        raw = self.store.meta(f"mail-uids:{name}")
        if raw:
            try:
                n = int(json.loads(raw).get("n") or 0)
            except (ValueError, AttributeError):
                n = 0
            self.store.set_meta(f"mail-uids:{name}", json.dumps({"n": n, "ids": {}}))
        self.store.set_meta(MAIL_CURSOR + name, "")
        self.store.set_meta(f"{SCOPE_META}:{item}", "")
        self.store.set_meta(f"{ID_META}:{item}", "")
        if item == FIRST_ITEM:
            self.store.set_meta(SCOPE_META, "")
        try:
            cfg = json.loads(self.store.meta(CONFIG_META) or "{}")
        except ValueError:
            cfg = {}
        if isinstance(cfg, dict):
            gone = {f"mail:{name}", f"outlook:{item}"}
            changed = False
            for group in cfg.values():
                if isinstance(group, dict) and isinstance(group.get("off"), list):
                    kept = [i for i in group["off"] if i not in gone]
                    changed = changed or len(kept) != len(group["off"])
                    group["off"] = kept
            if changed:
                self.store.set_meta(CONFIG_META, json.dumps(cfg))


async def fill_identity(store: Store, item: str, fetcher: Any, token: str) -> None:
    """An account that has no stored id yet (connected before ids were kept): ask Graph's /me for it with the token a successful call just
    used, once per token. The token's hash is kept with the identity ("asked") before asking, so a failure is not asked again with the same
    token; the next token (the hourly renewal, a new sign-in) asks once more. Once an id is stored this never runs for that account."""
    try:
        kept = json.loads(store.meta(f"{ID_META}:{item}") or "{}")
    except ValueError:
        kept = {}
    kept = kept if isinstance(kept, dict) else {}
    mark = hashlib.sha256(token.encode()).hexdigest()   # never the token itself
    if str(kept.get("id") or "") or kept.get("asked") == mark:
        return
    store.set_meta(f"{ID_META}:{item}", json.dumps({**kept, "asked": mark}))
    try:
        reply = await fetcher("GET", f"https://{HOST}/v1.0/me?$select=id,userPrincipalName,mail", allowed_hosts=[HOST],
                              headers={"Authorization": f"Bearer {token}", "Accept": "application/json"})
        who = json.loads(reply.body) if reply.status == 200 and reply.body else {}
    except Exception:  # noqa: BLE001 - the id is extra: any failure leaves it for the next call
        return
    if isinstance(who, dict) and str(who.get("id") or "").strip():
        MicrosoftAccounts(store).set_identity(item, who)


__all__ = ["FIRST_ITEM", "FIRST_NAME", "HOST", "ID_META", "MicrosoftAccounts", "MsAccount", "SCOPE_META", "fill_identity", "is_item",
           "is_name", "item_of", "name_of", "norm", "number", "shown_address"]
